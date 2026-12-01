"""改译批次审核编排：幂等登记、逐单裁定、部分放行、单次发布。

持久化与发布游标沿用 :class:`glazebench.ledger.TileRegister`：一批新单中所有
裁定（含拒绝单）都在同一个立即事务里登记到 ``translation_orders``，放行单的
译名合并进一个新版本（notice 操作记为 ``translation-review``）。同一单号、同一
载荷的重试在登记表层直接命中，返回原裁定且不产生新 notice/版本。
"""

import json
import sqlite3

from ..domain import RevisionConflict
from ..kiln_readings import service as sources
from .contracts import RELEASE, parse_review_batch


def _replay_result(batch, stored_rows):
    """从登记表重建整批的原始放行结果。"""
    decisions = []
    for order in batch.orders:
        row = stored_rows[order.order_id]
        if row['payload_fingerprint'] != order.fingerprint:
            raise RevisionConflict(
                f'改译单 {order.order_id} 已以不同内容提交，单号不可复用')
        decision = json.loads(row['verdict'])
        decision['idempotent_replay'] = True
        decisions.append(decision)
    cursors = [d.get('cursor') for d in decisions if d.get('cursor') is not None]
    cursor = cursors[0] if cursors and len(set(cursors)) == 1 else (max(cursors) if cursors else None)
    return _batch_document(batch, decisions, cursor, replayed=True,
                           generation=None, digest=None)


def _batch_document(batch, decisions, cursor, replayed, generation, digest):
    released = [d['order_id'] for d in decisions if d['verdict'] == RELEASE]
    rejected = {d['order_id']: d.get('reason_code') for d in decisions if d['verdict'] != RELEASE}
    replayed_count = sum(1 for d in decisions if d.get('idempotent_replay'))
    return {
        'review_id': batch.batch_id,
        'status': 'replayed' if replayed else 'adjudicated',
        'idempotent_replay': bool(replayed and replayed_count == len(decisions)),
        'effective': batch.at,
        'cursor': cursor,
        'generation': generation,
        'digest': digest,
        'decisions': decisions,
        'released': released,
        'rejected': rejected,
        'summary': {
            'orders': len(decisions),
            'released': len(released),
            'rejected': len(rejected),
            'replayed': replayed_count,
        },
    }


def review_batch(desk, envelope, actor=None):
    batch = parse_review_batch(envelope, desk.clock())
    store = desk.store
    order_ids = [order.order_id for order in batch.orders]
    existing = store.order_rows(order_ids)

    decisions_by_id = {}
    fresh_orders = []
    for order in batch.orders:
        row = existing.get(order.order_id)
        if row is not None:
            if row['payload_fingerprint'] != order.fingerprint:
                raise RevisionConflict(
                    f'改译单 {order.order_id} 已以不同内容提交，同一改译单重试必须使用原单')
            decision = json.loads(row['verdict'])
            decision['idempotent_replay'] = True
            decisions_by_id[order.order_id] = decision
        else:
            fresh_orders.append(order)

    # 整批（或本次请求的全部单）都已裁定过：原样拿回，不新增生效版本。
    if not fresh_orders:
        return _replay_result(batch, existing)

    # 新单按裁定时刻可见的当前档案逐单模拟（候选译名只作用于本单）。
    frame, _head = store.frame(batch.at)
    fresh_decisions = {order.order_id: _adjudicate_safely(order, frame, store, batch.at)
                       for order in fresh_orders}

    released_orders = [order for order in fresh_orders
                       if fresh_decisions[order.order_id]['verdict'] == RELEASE]
    entries = [{
        'order_id': order.order_id,
        'fingerprint': order.fingerprint,
        'decision': fresh_decisions[order.order_id],
        'released': fresh_decisions[order.order_id]['verdict'] == RELEASE,
    } for order in fresh_orders]

    if not released_orders:
        # 整批没有放行单：只登记裁定，不新增生效版本（拒绝的译名绝不写进档案）。
        try:
            cursor = store.register_review_decisions(batch.at, batch.batch_id, entries)
        except sqlite3.IntegrityError:
            raced = store.order_rows([order.order_id for order in fresh_orders])
            if all(order.order_id in raced and
                   raced[order.order_id]['payload_fingerprint'] == order.fingerprint
                   for order in fresh_orders):
                merged_rows = dict(existing)
                merged_rows.update(raced)
                return _replay_result(batch, merged_rows)
            raise
        for order in batch.orders:
            if order.order_id not in decisions_by_id:
                decisions_by_id[order.order_id] = fresh_decisions[order.order_id]
        ordered = [decisions_by_id[order.order_id] for order in batch.orders]
        return _batch_document(batch, ordered, cursor, False,
                               frame.recipe_revision.generation, frame.recipe_revision.digest)

    expected = batch.expected_cursor
    if expected is None:
        expected = store.status()['cursor']

    def mutate(state):
        rules = list(state.get('rules', []))
        for order in released_orders:
            # 改译替换同槽位旧规则；新译名直接追加。
            rules = [row for row in rules if not order.same_rule_key(row)]
            rules.append(order.rule_row)
        return sources.assemble(state, {'rules': rules}, batch.at)

    try:
        snapshot, point = store.publish_review(
            expected, batch.at, batch.batch_id, entries, mutate)
    except RevisionConflict:
        # 并发的同批提交可能先一步落库：若全部新单都已登记且内容一致，按重试回原结果。
        raced = store.order_rows([order.order_id for order in fresh_orders])
        if all(order.order_id in raced and
               raced[order.order_id]['payload_fingerprint'] == order.fingerprint
               for order in fresh_orders):
            merged_rows = dict(existing)
            merged_rows.update(raced)
            return _replay_result(batch, merged_rows)
        raise

    for order in batch.orders:
        if order.order_id not in decisions_by_id:
            decisions_by_id[order.order_id] = fresh_decisions[order.order_id]
    ordered = [decisions_by_id[order.order_id] for order in batch.orders]
    return _batch_document(batch, ordered, point, False,
                           snapshot.recipe_revision.generation, snapshot.recipe_revision.digest)


def _adjudicate_safely(order, frame, store, at):
    # 裁定函数内部已捕获查询链路的 InputError；这里兜底任何意外，保证坏单只影响自身。
    from .guard import adjudicate_order
    try:
        return adjudicate_order(order, frame, store, at)
    except Exception as error:  # noqa: BLE001 - 批次审核必须逐单出结果
        from .contracts import REJECT, REASON_GUARD_INVALID, decision_document
        return decision_document(order, REJECT, REASON_GUARD_INVALID,
                                 f'裁定过程异常：{type(error).__name__}: {error}',
                                 {'at': at, 'fatal': True})
