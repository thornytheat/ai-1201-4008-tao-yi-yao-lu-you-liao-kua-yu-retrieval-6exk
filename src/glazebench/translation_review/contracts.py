"""改译单契约与解析。

改译单是发布入口的审核单位：一张单描述一条跨语译名（字典规则）的新增或修订，
并附工坊已约试片的原检索词与试片标识。解析只做结构与取值校验；语义裁定在
:mod:`glazebench.translation_review.guard` 中逐单进行，因此单条坏数据只会得到
``reject`` 裁定，不会拖垮整批。
"""

from dataclasses import dataclass, field
from hashlib import sha256
import json

from ..domain import InputError, canonical, integer, object_value, rows, string_set, terms, wording
from ..glaze_notation.interpretation import Alias


RELEASE = 'release'
REJECT = 'reject'

#: 已约试片仍可领，但新译名上线后原词首个可领建议变成另一片。
REASON_COLLISION = 'booked-route-collision'
#: 晚到停用记录已生效，新译名只能召回停用试片。
REASON_DEAD_ONLY = 'recalls-only-deactivated'
#: 档案与历史版本中都找不到所约试片。
REASON_BOOKED_UNRESOLVED = 'booked-tile-unresolved'
#: 所约试片当前不可领（窗口/许可等非停用原因），守卫无法确认原约定。
REASON_BOOKED_UNCLAIMABLE = 'booked-tile-not-claimable'
#: 译名规则本身不合法。
REASON_INVALID_RULE = 'invalid-translation'
#: 译名规则在裁定时刻不在生效窗口内。
REASON_RULE_INACTIVE = 'translation-window-inactive'
#: 附带的原检索词请求无法进入查询链路。
REASON_GUARD_INVALID = 'original-query-invalid'

MAX_ORDERS = 30


def order_fingerprint(payload):
    return sha256(canonical(payload).encode('utf-8')).hexdigest()


def _first(mapping, *keys, default=None):
    for key in keys:
        if key in mapping and mapping[key] not in (None, ''):
            return mapping[key]
    return default


@dataclass(frozen=True)
class RevisionOrder:
    order_id: str
    #: 提交的译名规则原始行（发布时写回 rules 的就是它）。
    rule_row: dict
    #: 归一化后的规则；规则非法时为 None。
    alias: Alias | None
    rule_error: str
    #: 原检索词请求（request 形状）。
    guard_raw: dict
    text: str
    context: dict
    limit: int
    #: 裁定时刻（Unix 秒），规则窗口、档案可见性、停用事件都按它裁剪。
    at: int
    #: 守卫模拟使用的工坊角色（仅用于档案可见性，不参与 HTTP 授权）。
    roles: tuple[str, ...]
    booked_record_id: str
    booked_tile_ref: str
    #: 参与幂等指纹的规范化载荷。
    payload: dict = field(default_factory=dict)

    @property
    def fingerprint(self):
        return order_fingerprint(self.payload)

    @property
    def rule_source(self):
        return self.alias.source if self.alias is not None else terms(self.rule_row.get('from', ''))

    @property
    def rule_zone(self):
        return self.alias.region if self.alias is not None else wording(self.rule_row.get('zone', ''), 'zone', 64)

    def same_rule_key(self, existing):
        """是否与档案中一条既有规则描述同一个译名槽位（同来源词、同区域）。"""
        try:
            source = terms(wording(existing.get('from', ''), 'alias from', 120))
        except InputError:
            source = ()
        zone = wording(existing.get('zone', ''), 'alias zone', 64) if isinstance(existing, dict) else ''
        return source == self.rule_source and zone == self.rule_zone


@dataclass(frozen=True)
class ReviewBatch:
    batch_id: str
    at: int
    expected_cursor: int | None
    orders: tuple[RevisionOrder, ...]
    raw: dict

    @property
    def batch_key(self):
        return order_fingerprint([(order.order_id, order.fingerprint) for order in self.orders])


def _parse_booked(raw):
    booked = _first(raw, 'booked', 'booking', 'booked_tile', 'reservation')
    record_id = ''
    tile_ref = ''
    if isinstance(booked, dict):
        record_id = wording(_first(booked, 'record_id', 'id', 'glaze_id', default=''), 'booked record', 80)
        tile_ref = wording(_first(booked, 'tile_ref', 'tile', 'chip', 'sample_ref', default=''), 'booked tile', 120)
    elif isinstance(booked, str):
        # 裸字符串约定为试片编号（tile_ref）。
        tile_ref = wording(booked, 'booked tile', 120)
    record_id = wording(_first(raw, 'booked_record_id', 'booked_glaze_id', default=record_id), 'booked record', 80)
    tile_ref = wording(_first(raw, 'booked_tile_ref', 'booked_tile', default=tile_ref), 'booked tile', 120)
    return record_id, tile_ref


def _parse_guard(raw, at):
    """把多种常见写法归一为 {text, context, limit, at} 请求。"""
    guard = _first(raw, 'original_query', 'guard_query', 'query', 'search', 'original_search')
    if isinstance(guard, str):
        guard = {'text': guard}
    if guard is None:
        term = _first(raw, 'original_term', 'original_search_term', 'source_term', 'search_term', 'term')
        if term is None:
            raise InputError('revision order requires original query or original term')
        guard = {'text': term}
    guard = object_value(guard, 'original query')
    text = wording(guard.get('text', raw.get('text', '')), 'original search text', 600)
    if not text:
        raise InputError('original search text required')
    context = object_value(guard.get('context', raw.get('context', {})), 'query context')
    limit = integer(guard.get('limit', raw.get('limit', 5)), 'guard limit', 1, 20)
    guard_at = integer(guard.get('at', at), 'guard at')
    return {'text': text, 'context': dict(context), 'limit': limit, 'at': guard_at}, text, dict(context), limit, guard_at


def parse_order(raw, batch_at):
    item = object_value(raw, 'revision order')
    order_id = wording(_first(item, 'id', 'order_id', 'revision_id', 'review_id'), 'order id', 80)
    if not order_id:
        raise InputError('revision order id required')
    rule_row = _first(item, 'rule', 'translation', 'alias', 'dictionary_rule')
    if rule_row is None:
        # 允许把规则字段直接平铺在单上：{id, from, to, ...}
        if 'from' in item and 'to' in item:
            rule_row = {key: value for key, value in item.items()
                        if key in ('from', 'to', 'begin', 'until', 'priority', 'zone')}
        else:
            raise InputError(f'revision order {order_id}: translation rule required')
    rule_row = object_value(rule_row, 'translation rule')
    rule_error = ''
    alias = None
    try:
        alias = Alias.from_row(rule_row)
    except InputError as error:
        rule_error = str(error)
    guard_raw, text, context, limit, _guard_at = _parse_guard(item, batch_at)
    # 守卫检验的是“此刻上线后”的原词检索：原检索词是文本约定，时间锚点统一用
    # 本批裁定时刻，避免把预约时的历史时钟误当成当前可领性。
    guard_raw['at'] = batch_at
    record_id, tile_ref = _parse_booked(item)
    roles = tuple(sorted(string_set(item.get('roles', ['workshop']), 'guard roles')))
    payload = {
        'order_id': order_id,
        'rule': rule_row,
        'guard': guard_raw,
        'booked': {'record_id': record_id, 'tile_ref': tile_ref},
        'roles': list(roles),
        'at': batch_at,
    }
    return RevisionOrder(order_id, dict(rule_row), alias, rule_error, guard_raw, text, context,
                         limit, batch_at, roles, record_id, tile_ref, payload)


def parse_review_batch(envelope, now):
    body = object_value(envelope, 'translation review batch')
    at = integer(_first(body, 'effective', 'at', 'review_at', default=now), 'review effective')
    expected_raw = body.get('expected_cursor')
    expected_cursor = None if expected_raw is None else integer(expected_raw, 'expected_cursor')
    batch_id = wording(_first(body, 'batch_id', 'review_id', 'submission_id', default=''), 'batch id', 120)
    raw_orders = body.get('orders', body.get('revision_orders', body.get('items')))
    if raw_orders is None:
        if any(key in body for key in ('rule', 'translation', 'original_query', 'original_term')):
            raw_orders = [body]
        else:
            raise InputError('translation review requires orders')
    parsed = [parse_order(row, at) for row in rows(raw_orders, 'revision orders', MAX_ORDERS)]
    ids = [order.order_id for order in parsed]
    if len(set(ids)) != len(ids):
        raise InputError('duplicate revision order id in batch')
    if not batch_id:
        batch_id = 'review-' + order_fingerprint([(o.order_id, o.fingerprint) for o in parsed])[:16]
    return ReviewBatch(batch_id, at, expected_cursor, tuple(parsed), body)


def decision_document(order, verdict, reason_code, message, evidence):
    """构造可持久化的裁定文档（全部为 JSON 原生类型）。"""
    return {
        'order_id': order.order_id,
        'verdict': verdict,
        'reason_code': reason_code,
        'message': message,
        'rule': order.rule_row,
        'guard': {
            'text': order.text,
            'context': order.context,
            'limit': order.limit,
            'at': order.at,
            'roles': list(order.roles),
            'booked': {'record_id': order.booked_record_id, 'tile_ref': order.booked_tile_ref},
        },
        'evidence': evidence,
        'cursor': None,
        'batch_id': None,
    }


def dumps_decision(decision):
    return json.dumps(decision, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
