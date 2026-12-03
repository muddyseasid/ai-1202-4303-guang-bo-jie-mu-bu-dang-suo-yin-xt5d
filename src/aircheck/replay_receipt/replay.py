"""已签发检索签的重放。

重放只读原签单（``served_requests`` 中的 response 永不被重放覆盖），按原签排名
锚定旧候选：仍可用的旧音轨保持原先后顺序与原排名证据；当前目录重查得到的新候选
只补入剩余名额，绝不挤掉仍可用的旧候选。停播、撤回、收权或超出播出窗口的旧签
候选一律不放行，并在 ``replay`` 对账块中给出处置原因。
"""

from collections import Counter
from dataclasses import asdict, dataclass, replace

from ..airplay_cuts.service import head as edition_head
from ..continuity_review.contracts import DubbingQuery
from ..continuity_review.review_rules import evaluate, recording_timebase, verify_need
from ..continuity_review.service import decide as decide_candidates
from ..dubbing_query.service import prepare as prepare_terms
from ..primitives import Problem, RequestFrame, integer, key, moment, record
from ..rights_notices.service import snapshot as signal_snapshot
from ..segment_postings.contracts import Hit
from ..segment_postings.service import retrieve as retrieve_candidates
from .present import operational_view, public_entry, recording_copy
from .service import stored


# 重放处置原因码：前四类对应目录/运营状态，其余沿用业务裁决原因。
CAUSE_STOPPED = 'SERVICE_STOPPED'        # 音轨停播（block 事件）
CAUSE_WITHDRAWN = 'TRACK_WITHDRAWN'      # 目录撤回/切版移除/回滚持续抑制
CAUSE_ACCESS = 'ACCESS_REVOKED'          # 授权范围收窄（access 事件或受众）
CAUSE_EXPIRED = 'TRACK_EXPIRED'          # 播出窗口右端已过（半开区间）
CAUSE_NOT_EFFECTIVE = 'TRACK_NOT_EFFECTIVE'
CAUSE_MARKET = 'MARKET_OUT_OF_SCOPE'
CAUSE_AUDIENCE = 'AUDIENCE_NOT_PERMITTED'


@dataclass(frozen=True)
class ReplayRequest:
    """重放请求。

    ``request`` 是本次重放动作自身的单号（回显于响应）；``ticket`` 指向被重放的
    已签发检索签单号。省略 ``ticket`` 时按“同一单号重放原签”处理，即 ``request``
    本身就是原签单号。``at`` 省略时沿用原签请求时刻，保证状态未变时结果可对账。
    """

    request: str
    ticket: str
    at: int | None
    message: dict

    @classmethod
    def read(cls, message):
        raw = record(message, 'replay')
        run_value = raw.get('request')
        run_id = key(run_value, 'request') if run_value is not None else None
        referenced = raw.get('ticket')
        if referenced is None:
            referenced = raw.get('ticket_request', raw.get('ticket_id', raw.get('receipt', raw.get('sign'))))
        marker = raw.get('replay')
        if isinstance(marker, str) and marker.strip():
            referenced = marker.strip()
        if referenced is None:
            referenced = run_id
        if referenced is None:
            raise Problem('REPLAY_TICKET_REQUIRED', 'ticket', 400)
        ticket_id = key(referenced, 'ticket')
        at_value = raw.get('at')
        replay_at = integer(at_value, 'at') if at_value is not None else None
        return cls(run_id or ticket_id, ticket_id, replay_at, dict(raw))


def owner_of(actor):
    return f'{actor.market}:{actor.role}:{actor.name}'


def visibility_code(row, signal, actor, at):
    """对原签引用的对象修订做当前可见性核验，返回不放行的原因码。"""
    if row is None:
        return CAUSE_WITHDRAWN
    if row.get('market') != actor.market:
        return CAUSE_MARKET
    opens, closes = row['opens'], row['closes']
    if not (opens <= at < closes):
        return CAUSE_EXPIRED if at >= closes else CAUSE_NOT_EFFECTIVE
    if signal is not None:
        if signal.blocked:
            return CAUSE_STOPPED
        if signal.audience is not None and not actor.permits(signal.audience):
            return CAUSE_ACCESS
    audience = row.get('audience') or ()
    if not audience or not actor.permits(audience):
        return CAUSE_AUDIENCE
    return None


def drop_ledger_entry(original, current_row, reason, details, source):
    entry = {
        'key': original['key'],
        'original_rank': original.get('rank'),
        'ticket_revision': original.get('revision'),
        'current_revision': current_row['revision'] if current_row else None,
        'reason': reason,
        'source': source,
    }
    evidence = {name: details[name] for name in ('loss_seconds', 'missing_seconds', 'coverage', 'gaps')
                if name in details}
    if evidence:
        entry['evidence'] = evidence
    return entry


def replay_ticket(connection, actor, message):
    request = ReplayRequest.read(message)
    owner = owner_of(actor)
    ticket = stored(connection, owner, request.ticket)
    if ticket is None:
        raise Problem('REPLAY_TICKET_NOT_FOUND', 'ticket', 404)

    original = ticket['result']
    original_rows = original.get('rows', ())
    envelope = ticket.get('envelope') or {}
    original_at = envelope.get('at')
    if request.at is not None:
        replay_at = request.at
    elif isinstance(original_at, int):
        replay_at = original_at
    else:
        replay_at = moment()

    # 用原签解析后的问题与事实重建请求；follow 上下文已在原签时消解，
    # 因此直接以存储的 question 作为当前重查词，避免跨版 follow 校验。
    frame_message = {
        'request': request.request,
        'query': ticket['question'],
        'facts': envelope.get('facts', {}),
        'limit': envelope.get('limit', 5),
        'at': replay_at,
    }
    frame = RequestFrame.read(frame_message, actor)

    release = edition_head(connection)
    live = signal_snapshot(connection, release, frame.at)
    terms = prepare_terms(frame, release, None)
    retrieval = retrieve_candidates(terms, release, frame, live)
    policy = decide_candidates(retrieval, live, frame, terms)
    requirements = DubbingQuery.read(terms.facts)
    verify_need(requirements)

    allowed_by_key = {decision.hit.row['key']: decision for decision in policy.allowed}
    withheld_by_key = {decision.hit.row['key']: decision for decision in policy.withheld}
    hit_keys = {hit.row['key'] for hit in retrieval.hits}

    carried = []
    dropped = []
    for original_row in original_rows:
        track = original_row['key']
        current_row = release.rows.get(track)
        signal = live.states.get(track)

        decision = allowed_by_key.get(track)
        if decision is not None:
            view = public_entry(decision, 0)
            carried.append({'key': track, 'original': original_row, 'view': view,
                            'ticket_revision': original_row.get('revision'),
                            'current_revision': view['revision'], 'reason': view['reason'],
                            'path': 'current-decision'})
            continue

        refused = withheld_by_key.get(track)
        if refused is not None:
            dropped.append(drop_ledger_entry(original_row, current_row, refused.reason,
                                             dict(refused.details), 'business'))
            continue

        # 该旧候选未进入本次倒排命中（典型：被停播/撤回/收权挡在可见集合外），
        # 先做当前状态核验；仍可见时再按原请求业务规则独立裁决一次。
        code = visibility_code(current_row, signal, actor, frame.at)
        if code is not None:
            dropped.append(drop_ledger_entry(original_row, current_row, code, {}, 'visibility'))
            continue

        anchor_hit = Hit(current_row, 0.0, ('ticket-anchor',),
                         tuple(original_row.get('matched') or ()), release.number)
        verdict = evaluate((anchor_hit,), requirements, frame, live.states, terms)[0]
        if not verdict.eligible:
            dropped.append(drop_ledger_entry(original_row, current_row, verdict.reason,
                                             dict(verdict.details), 'business'))
            continue
        enriched = replace(verdict, details={**verdict.details,
                                             **recording_timebase(verdict.hit, requirements, frame)})
        view = public_entry(enriched, 0)
        carried.append({'key': track, 'original': original_row, 'view': view,
                        'ticket_revision': original_row.get('revision'),
                        'current_revision': view['revision'], 'reason': view['reason'],
                        'path': 'anchor-recheck'})

    # 补位候选来自当前目录的新鲜裁决顺序；旧候选已全部锚定，只占用剩余名额。
    carried_keys = {item['key'] for item in carried}
    dropped_keys = {item['key'] for item in dropped}
    supplement_slots = max(0, frame.size - len(carried))
    supplement_views = []
    supplement_ledger = []
    fresh_rank = 0
    for decision in policy.allowed:
        fresh_rank += 1
        track = decision.hit.row['key']
        if track in carried_keys or track in dropped_keys:
            continue
        if len(supplement_views) >= supplement_slots:
            break
        view = public_entry(decision, 0)
        supplement_views.append(view)
        supplement_ledger.append({
            'key': track,
            'revision': view['revision'],
            'replay_rank': len(carried) + len(supplement_ledger) + 1,
            'fresh_rank': fresh_rank,
            'reason': view['reason'],
            'sources': list(view['sources']),
            'score': view['score'],
        })

    rows = [item['view'] for item in carried] + supplement_views
    for position, view in enumerate(rows, 1):
        view['rank'] = position

    # 计数口径与普通查询一致：倒排池大小、裁决总数、可接受/拒绝二分。
    filters = Counter(decision.reason for decision in policy.withheld)
    orphan_original_keys = [row['key'] for row in original_rows if row['key'] not in hit_keys]
    orphan_carried = sum(1 for item in carried if item['key'] not in hit_keys)
    orphan_dropped = len(orphan_original_keys) - orphan_carried
    for entry in dropped:
        if entry['key'] not in hit_keys:
            filters[entry['reason']] += 1

    eligible = len(policy.allowed) + orphan_carried
    withheld = len(policy.withheld) + orphan_dropped
    considered = len(retrieval.hits) + len(orphan_original_keys)
    if eligible + withheld != considered:
        raise RuntimeError('replay disposition does not reconcile')

    positive = terms.positive
    # 与 present.compile_result 同一口径：每个正向词是否至少被一条结果覆盖。
    probable = sum(any(term in entry['matched'] for entry in rows) for term in positive)
    metrics = {'query_coverage': probable / max(1, len(positive)),
               'withheld': withheld, 'eligible': eligible,
               'rendered': len(rows), 'considered': considered,
               'indexed': retrieval.pool_size}

    time_unchanged = 'at' not in envelope or frame.at == envelope['at']
    unchanged = (release.number == original.get('edition')
                 and release.stamp == original.get('settings_stamp')
                 and live.sequence == original.get('signal_head')
                 and time_unchanged)

    carried_ledger = [{
        'key': item['key'],
        'original_rank': item['original'].get('rank'),
        'ticket_revision': item['ticket_revision'],
        'current_revision': item['current_revision'],
        'group': item['view'].get('group'),
        'reason': item['reason'],
        'path': item['path'],
    } for item in carried]

    query_view = {
        'effective': terms.changed,
        'follows_context': bool(original.get('query', {}).get('follows_context', terms.carried)),
        'changes': [asdict(span) for span in terms.rewrites],
    }

    report = {
        'edition': release.number,
        'settings_stamp': release.stamp,
        'signal_head': live.sequence,
        'request': request.request,
        'status': 'matched' if rows else 'insufficient_evidence',
        'operation': 'replay-recording',
        'rows': rows,
        'metrics': metrics,
        'filters': dict(sorted(filters.items())),
        'query': query_view,
        'business_checks': policy.review,
        'retrieval_paths': retrieval.route_counts,
        'versions': {'terms': terms.edition, 'index': retrieval.edition,
                     'policy': policy.edition, 'receipt': policy.edition},
        'business_result': operational_view(rows, filters, terms),
        'recording_copy': recording_copy(rows, metrics),
        'replay': {
            'ticket': request.ticket,
            'ticket_request': request.ticket,
            'ticket_edition': original.get('edition'),
            'ticket_signal_head': original.get('signal_head'),
            'ticket_rendered': len(original_rows),
            'request': request.request,
            'at': frame.at,
            'edition': release.number,
            'signal_head': live.sequence,
            'rank_policy': 'preserve-ticket-order',
            'unchanged': unchanged,
            'carried': carried_ledger,
            'dropped': dropped,
            'supplemented': supplement_ledger,
            'order': [view['key'] for view in rows],
            'counts': {'ticket_rows': len(original_rows), 'carried': len(carried),
                       'dropped': len(dropped), 'supplemented': len(supplement_views),
                       'rendered': len(rows)},
        },
    }
    return report


# 常见别名：以“重放”命名的模块级入口。
replay = replay_ticket
