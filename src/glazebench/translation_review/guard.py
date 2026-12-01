"""逐单裁定：用同一套在线查询链路模拟改译上线后的原词检索。

裁定规则（对应任务约定）：

1. 译名规则非法或在裁定时刻未生效 -> ``reject``（数据/时序问题，不放行）。
2. 所约试片在当前档案中仍可领（通过发布时钟裁剪、可见性、停用窗口与执行约束）：
   把该单译名作为对同槽位旧译名的替换（新槽位则追加），用附来的原检索词跑完整
   链路；首个可领建议（优先业务回执的首条试片，否则排序榜首）必须仍是所约试片，
   否则以 ``booked-route-collision`` 拦截——新译名会把工坊引向另一片。
3. 晚到停用记录已生效、所约试片已不可领，而新译名在当前可领档案中召不回任何
   建议、其规范词又指向该停用试片 -> ``recalls-only-deactivated`` 拦截。
4. 其余情况放行；证据里保留基线（现网译名）与候选（本单译名）两侧的排序与渠道。
"""

from dataclasses import dataclass, replace

from ..domain import FiringOperator, GlazeSample, InputError, is_visible, live, read_records, terms
from ..glaze_notation.service import prepare as prepare_query
from ..kiln_readings.service import resolve as resolve_source
from ..pigment_channels.service import retrieve as retrieve_offers
from ..firing_match.service import filter_records
from ..firing_match.contracts import HoldIndex
from ..firing_match.restrictions import allowed as gate_allowed, extra_gate
from ..glaze_order.service import rank as rank_offers
from ..tile_trial.outcome import issue as issue_slip
from ..pigment_channels.contracts import Lexicon
from .contracts import (
    RELEASE, REJECT,
    REASON_COLLISION, REASON_DEAD_ONLY, REASON_BOOKED_UNRESOLVED,
    REASON_BOOKED_UNCLAIMABLE, REASON_INVALID_RULE, REASON_RULE_INACTIVE,
    REASON_GUARD_INVALID, decision_document,
)


@dataclass
class GuardRun:
    query: object
    source: object
    admitted: tuple
    denials: dict
    offers: tuple
    choice: object
    instruction: object


def guard_actor(order):
    # 角色只决定档案可见性；审核授权在 HTTP/CLI 层由凭证与本地库访问权完成。
    return FiringOperator('translation-guard', frozenset(order.roles), False)


def build_candidate_frame(frame, order):
    """当前发布视图 + 本单译名。

    同来源词、同区域的既有规则视为被本单改译替换；其余规则原样保留。
    """
    data = dict(frame.data)
    rules = [row for row in frame.data.get('rules', []) if not order.same_rule_key(row)]
    if order.alias is not None and order.rule_row is not None:
        rules.append(order.rule_row)
    data['rules'] = rules
    return replace(frame, data=data)


def run_chain(order, frame, at, actor):
    raw = dict(order.guard_raw)
    raw['at'] = at
    query = prepare_query(raw, actor, frame, at)
    source = resolve_source(frame, query)
    admitted, denials = filter_records(query, source, frame)
    offers = retrieve_offers(query, source, admitted, frame)
    choice = rank_offers(query, offers, source, frame)
    instruction = issue_slip(query, choice)
    return GuardRun(query, source, admitted, dict(denials), offers, choice, instruction)


def _ranked_trace(run, limit=5):
    trace = []
    for position, hit in enumerate(run.choice.accepted_glazes[:limit], 1):
        trace.append({
            'position': position,
            'record_id': hit.record.key,
            'tile_ref': hit.record.recipe_data.get('tile_ref'),
            'score': round(float(hit.score), 6),
            'routes': list(hit.pigment_routes),
            'matched_terms': list(hit.fit_evidence.get('matched', ())),
        })
    return trace


def _run_trace(run):
    first_actionable = None
    if run.instruction.status == 'substitute-tested-glaze' and run.instruction.items:
        first_actionable = dict(run.instruction.items[0])
    return {
        'rewritten_terms': list(run.query.glaze_keywords),
        'rewrite_notes': list(run.query.glaze_notices),
        'recall_count': len(run.offers),
        'admitted_count': len(run.admitted),
        'denials': run.denials,
        'ranked': _ranked_trace(run),
        'first_actionable': first_actionable,
        'receipt_status': run.instruction.status,
    }


def _first_claimable(run):
    """首个可领建议：优先业务回执的首条可执行试片，否则排序榜首。"""
    if run.instruction.status == 'substitute-tested-glaze' and run.instruction.items:
        item = run.instruction.items[0]
        return {'record_id': item['id'], 'tile_ref': item.get('tile'), 'via': 'trial-receipt'}
    if run.choice.accepted_glazes:
        top = run.choice.accepted_glazes[0]
        return {'record_id': top.record.key,
                'tile_ref': top.record.recipe_data.get('tile_ref'), 'via': 'ranking'}
    return None


def _current_samples(frame):
    samples, _rejected = read_records(frame.data.get('records', []))
    return samples


def _classify_booked(order, frame, store, at, actor, base_run):
    """返回 (claimable, status, reason, target_info)。"""
    samples = _current_samples(frame)
    matches = []
    if order.booked_record_id:
        matches = [sample for sample in samples if sample.key == order.booked_record_id]
    elif order.booked_tile_ref:
        matches = [sample for sample in samples
                   if sample.recipe_data.get('tile_ref') == order.booked_tile_ref]
    admitted_keys = {item.key for item in base_run.admitted}

    if matches:
        for sample in matches:
            if sample.key in admitted_keys:
                return True, 'claimable', None, {'record_id': sample.key,
                                                'tile_ref': sample.recipe_data.get('tile_ref')}
        # 找到记录但未进入可领集合：归因到具体停用/约束环节。
        sample = matches[0]
        if not live(sample, at):
            if at < sample.begin:
                reason = 'record-not-yet-active'
            elif at >= sample.until:
                reason = 'record-window-expired'
            else:
                reason = 'record-updated-in-future'
            return False, 'deactivated', reason, {'record_id': sample.key,
                                                  'tile_ref': sample.recipe_data.get('tile_ref')}
        if not is_visible(sample, actor):
            return False, 'constraint', 'role-not-visible', {'record_id': sample.key,
                                                            'tile_ref': sample.recipe_data.get('tile_ref')}
        holds = HoldIndex.parse(frame.data.get('holds', ()))
        blocked = holds.blocked(sample, base_run.query)
        if blocked:
            return False, 'deactivated', 'active-hold:' + '|'.join(blocked), \
                {'record_id': sample.key, 'tile_ref': sample.recipe_data.get('tile_ref')}
        extra = extra_gate(base_run.query.firing_brief, sample.recipe_data)
        if extra:
            return False, 'constraint', extra, {'record_id': sample.key,
                                                'tile_ref': sample.recipe_data.get('tile_ref')}
        admission = gate_allowed(sample, base_run.query, frame.data.get('config', {}))
        if not admission.allowed:
            return False, 'constraint', ','.join(admission.diagnostics), \
                {'record_id': sample.key, 'tile_ref': sample.recipe_data.get('tile_ref')}
        return False, 'unclaimable', 'not-admitted', {'record_id': sample.key,
                                                      'tile_ref': sample.recipe_data.get('tile_ref')}

    # 当前状态里没有：查历史版本，识别晚到的 withdraw/停用事件。
    raw, view = store.find_record_history(order.booked_record_id, order.booked_tile_ref)
    if raw is not None:
        return False, 'deactivated', 'removed-by-late-deactivation', {
            'record_id': raw.get('id'), 'tile_ref': (raw.get('meta') or {}).get('tile_ref'),
            'last_seen_generation': view}
    return False, 'unknown', 'not-found-in-archive-or-history', {
        'record_id': order.booked_record_id or None, 'tile_ref': order.booked_tile_ref or None}


def _lexical_terms_of_raw(raw):
    try:
        return Lexicon.build(GlazeSample.parse(raw)).sentence_terms()
    except InputError:
        meta = raw.get('meta') if isinstance(raw.get('meta'), dict) else {}
        words = set(terms(raw.get('label', ''))) | set(terms(raw.get('text', '')))
        for tag in raw.get('tags', []):
            words.update(terms(tag))
        words.update(terms(str(meta.get('tile_ref', ''))))
        return words


def _dead_only_recall(order, frame, store, cand_run, booked_info):
    """新译名在当前可领档案中无建议，且规范词指向已停用的约片。"""
    if cand_run.choice.accepted_glazes:
        return False, []
    targets = []
    anchor_raw = None
    if booked_info.get('record_id'):
        anchor_raw, _ = store.find_record_history(booked_info['record_id'], '')
    if anchor_raw is None and booked_info.get('tile_ref'):
        anchor_raw, _ = store.find_record_history('', booked_info['tile_ref'])
    if anchor_raw is not None:
        anchor_terms = _lexical_terms_of_raw(anchor_raw)
        canonical = set(order.alias.canonical) if order.alias is not None else set()
        overlap = sorted(canonical & anchor_terms)
        if overlap:
            targets.append({'record_id': anchor_raw.get('id'),
                            'tile_ref': (anchor_raw.get('meta') or {}).get('tile_ref'),
                            'translation_terms': sorted(canonical),
                            'matched_terms': overlap,
                            'status': 'deactivated'})
    return bool(targets), targets


def adjudicate_order(order, frame, store, at):
    """对一张改译单给出裁定文档（不写库、不发布）。"""
    common_evidence = {'at': at, 'batch_clock': at}
    if order.rule_error:
        return decision_document(order, REJECT, REASON_INVALID_RULE,
                                 f'译名规则无法解析：{order.rule_error}',
                                 {**common_evidence, 'rule_error': order.rule_error})
    if not (order.alias.slot.start <= at < order.alias.slot.stop):
        return decision_document(order, REJECT, REASON_RULE_INACTIVE,
                                 '译名规则在裁定时刻不在生效窗口内，上线后不会参与检索',
                                 {**common_evidence,
                                  'rule_window': [order.alias.slot.start, order.alias.slot.stop]})
    actor = guard_actor(order)
    try:
        base_run = run_chain(order, frame, at, actor)
        candidate_frame = build_candidate_frame(frame, order)
        cand_run = run_chain(order, candidate_frame, at, actor)
    except InputError as error:
        return decision_document(order, REJECT, REASON_GUARD_INVALID,
                                 f'原检索词无法进入查询链路：{error}',
                                 {**common_evidence, 'error': str(error)})

    claimable, booked_status, booked_reason, booked_info = _classify_booked(
        order, frame, store, at, actor, base_run)
    first = _first_claimable(cand_run)
    evidence = {
        **common_evidence,
        'zone': order.rule_zone or order.context.get('zone', ''),
        'booked': {'requested': {'record_id': order.booked_record_id or None,
                                  'tile_ref': order.booked_tile_ref or None},
                   'claimable': claimable, 'status': booked_status, 'reason': booked_reason,
                   'resolved': booked_info},
        'baseline': _run_trace(base_run),
        'candidate': _run_trace(cand_run),
        'first_claimable_after_release': first,
    }

    has_booking = bool(order.booked_record_id or order.booked_tile_ref)

    if has_booking and booked_status == 'claimable':
        expected = {'record_id': order.booked_record_id or booked_info.get('record_id'),
                    'tile_ref': order.booked_tile_ref or booked_info.get('tile_ref')}
        matches = first is not None and (
            not order.booked_record_id or first['record_id'] == order.booked_record_id) and (
            not order.booked_tile_ref or first['tile_ref'] == order.booked_tile_ref)
        evidence['expected_first'] = expected
        evidence['invariant_holds'] = bool(matches)
        if matches:
            return decision_document(
                order, RELEASE, None,
                '约片仍可领：新译名上线后原词首个可领建议仍是所约试片，且可补上跨语漏搜',
                evidence)
        actual = first or {'record_id': None, 'tile_ref': None, 'via': None}
        return decision_document(
            order, REJECT, REASON_COLLISION,
            '新译名会把原检索词的首个可领建议引向另一片，拦截该改译单',
            {**evidence, 'actual_first': actual})

    if has_booking and booked_status == 'deactivated':
        only_dead, dead_targets = _dead_only_recall(order, frame, store, cand_run, booked_info)
        evidence['deactivated_targets'] = dead_targets
        evidence['claimable_recall_after_release'] = len(cand_run.choice.accepted_glazes)
        if only_dead:
            return decision_document(
                order, REJECT, REASON_DEAD_ONLY,
                '晚到停用记录已生效：该译名上线后只能召回已停用试片，拦截',
                evidence)
        return decision_document(
            order, RELEASE, None,
            '所约试片已停用，但新译名在当前可领档案中仍能召回有效建议，准予放行',
            {**evidence, 'guard_note': 'booked-tile-deactivated-but-live-recall'})

    if has_booking and booked_status == 'unknown':
        return decision_document(
            order, REJECT, REASON_BOOKED_UNRESOLVED,
            '所约试片在当前档案与历史版本中均无法定位，无法确认原约定，拦截',
            evidence)

    if has_booking:
        # constraint / unclaimable：试片仍在档案但不满足本次原词上下文的可领条件。
        return decision_document(
            order, REJECT, REASON_BOOKED_UNCLAIMABLE,
            f'所约试片当前不可领（{booked_reason}），守卫不变量无法确认，拦截',
            evidence)

    # 单上没有约片锚点：规则合法且在窗口内即放行（纯词典增补）。
    only_dead, dead_targets = _dead_only_recall(order, frame, store, cand_run, {})
    if only_dead:
        return decision_document(order, REJECT, REASON_DEAD_ONLY,
                                 '该译名只能召回已停用试片，拦截',
                                 {**evidence, 'deactivated_targets': dead_targets})
    return decision_document(order, RELEASE, None, '译名规则有效，准予放行', evidence)
