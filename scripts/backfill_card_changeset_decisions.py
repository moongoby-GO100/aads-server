"""승인 카드 백필: 변경안별 원자적 적용 및 보수적 복원 (R4)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:  # 표준입력(python3 -)으로 실행하면 __file__ 이 없다 — 이때는 cwd(/app) 를 쓴다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
except NameError:  # pragma: no cover
    sys.path.insert(0, os.getcwd())

from fastapi import HTTPException

from app.services.goal_work_hierarchy import resolve_actor_scope
from app.services.goal_workflow_approval import decide_change_set, is_ceo_approval_actor

EVENT_TYPE = "card_decision_backfilled"
RESTORE_EVENT_TYPE = "card_decision_backfill_restored"
ATTESTATION_GATE_SOURCE = "card_backfill_attestation"
ATTESTATION_ACTION_TYPE = "card_changeset_backfill_attestation"
SKIP_REASONS = (
    "card_rejected", "card_not_approved", "decided_after_expiry", "route_missing",
    "route_not_pending", "decider_missing", "decider_is_tenant_id", "decider_not_tenant_owner",
    "actor_session_not_found", "attestation_tenant_mismatch",
)

CANDIDATE_SQL = """
SELECT a.id::text AS card_id, a.tenant_id::text AS tenant_id, a.decision AS card_decision,
       a.decided_by AS card_decided_by, a.decided_at AS card_decided_at,
       a.expires_at AS card_expires_at,
       c.id::text AS change_set_id, c.project AS project, c.state AS change_set_state,
       c.base_version AS base_version, c.requested_by::text AS requested_by,
       r.id::text AS route_id, r.state AS route_state, r.required_role AS required_role
  FROM agent_permission_requests a
  JOIN work_item_change_sets c
    ON c.tenant_id = a.tenant_id AND c.state = 'pending'
   AND (c.approval_request_id = a.id OR EXISTS (
          SELECT 1 FROM work_item_change_set_approval_routes x
           WHERE x.tenant_id = a.tenant_id AND x.approval_request_id = a.id
             AND x.change_set_id = c.id))
  LEFT JOIN work_item_change_set_approval_routes r
    ON r.tenant_id = a.tenant_id AND r.approval_request_id = a.id AND r.change_set_id = c.id
 WHERE a.tenant_id=$3::uuid AND a.gate_source = 'goal_workflow' AND a.decision <> 'pending'
   AND ($1::text IS NULL OR upper(c.project) = upper($1))
   AND ($2::uuid IS NULL OR c.id = $2::uuid)
 ORDER BY c.project, c.id, CASE r.required_role WHEN 'ceo' THEN 1 WHEN 'project_lead' THEN 2 ELSE 3 END, a.id
"""

# 확인 카드 조회. 적용 트랜잭션 안에서는 FOR SHARE 를 붙여 다시 본다(만료·결정 변경 방지).
ATTESTATION_SQL = """
SELECT a.id::text AS id, a.tenant_id::text AS tenant_id, a.decision AS decision,
       a.decided_by AS decided_by, a.decided_at AS decided_at, a.expires_at AS expires_at,
       a.gate_source AS gate_source, (a.expires_at > now()) AS unexpired
  FROM agent_permission_requests a WHERE a.id = $1::uuid"""

CHANGE_SET_LOCK_SQL = (
    "SELECT * FROM work_item_change_sets WHERE id=$1::uuid AND tenant_id=$2::uuid FOR UPDATE"
)


class AttestationError(Exception):
    """확인 카드가 조건을 만족하지 않는다 — 아무것도 적용하지 않고 끝낸다."""


@dataclass(frozen=True)
class Attestation:
    card_id: str
    tenant_id: str
    decided_by: str
    decided_at: Any
    expires_at: Any


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _txt(value: Any) -> str | None:
    return None if value is None else str(value)


def _parse_ts(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def _same_ts(a: Any, b: Any) -> bool:
    try:
        return _parse_ts(a) == _parse_ts(b)
    except TypeError:
        return False


def classify(row: Any) -> str | None:
    """제외 사유를 돌려준다. 적용 대상이면 None."""
    decision = row["card_decision"]
    if decision == "rejected":
        return "card_rejected"
    if decision != "approved":
        return "card_not_approved"
    decided_at, expires_at = row["card_decided_at"], row["card_expires_at"]
    if decided_at is None or expires_at is None or decided_at > expires_at:
        return "decided_after_expiry"
    if row["route_id"] is None:
        return "route_missing"
    if row["route_state"] != "pending":
        return "route_not_pending"
    return None


async def find_candidates(conn: Any, *, project: str | None = None, limit: int | None = None,
                          change_set_id: str | None = None, tenant_id: str) -> tuple[list[Any], list[tuple[Any, str]]]:
    rows = await conn.fetch(CANDIDATE_SQL, project, change_set_id, tenant_id)
    eligible: list[Any] = []
    skipped: list[tuple[Any, str]] = []
    for row in rows:
        reason = classify(row)
        if reason:
            skipped.append((row, reason))
        else:
            eligible.append(row)
    if limit is not None:
        ids = list(dict.fromkeys(row["change_set_id"] for row in eligible))[:limit]
        eligible = [row for row in eligible if row["change_set_id"] in ids]
    return eligible, skipped


async def _is_tenant_owner(conn: Any, tenant_id: str, user_id: str) -> bool:
    return bool(await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM tenant_memberships
             WHERE tenant_id=$1::uuid AND user_id=$2 AND role='owner'
               AND status='active' AND deleted_at IS NULL)""", tenant_id, user_id,
    ))


async def _owned_sessions(conn: Any, tenant_id: str, user_id: str) -> list[Any]:
    return await conn.fetch(
        "SELECT s.id::text AS session_id FROM chat_sessions s "
        "WHERE s.tenant_id=$1::uuid AND s.user_id=$2 ORDER BY s.id", tenant_id, user_id,
    )


# ── 확인 카드 ────────────────────────────────────────────────────────

def _attestation_problem(row: Any, *, tenant_id: str | None = None,
                         decided_by: str | None = None) -> str | None:
    if row is None:
        return "attestation_card_not_found"
    if row["decision"] != "approved":
        return f"attestation_card_not_approved ({row['decision']})"
    if not row["unexpired"]:
        return "attestation_card_expired"
    if row["gate_source"] != ATTESTATION_GATE_SOURCE:
        return f"attestation_gate_source_mismatch ({row['gate_source']})"
    if not str(row["decided_by"] or "").strip():
        return "attestation_decider_missing"
    if tenant_id is not None and str(row["tenant_id"]) != tenant_id:
        return "attestation_tenant_changed"
    if decided_by is not None and str(row["decided_by"]) != decided_by:
        return "attestation_decider_changed"
    return None


async def validate_attestation(conn: Any, card_id: str) -> Attestation:
    """확인 카드가 조건을 모두 만족하는지 본다. 하나라도 어긋나면 AttestationError."""
    try:
        row = await conn.fetchrow(ATTESTATION_SQL, card_id)
    except Exception as exc:
        raise AttestationError(f"attestation_lookup_failed: {type(exc).__name__}: {str(exc)[:120]}") from exc
    problem = _attestation_problem(row)
    if problem:
        raise AttestationError(problem)
    tenant_id, decided_by = str(row["tenant_id"]), str(row["decided_by"]).strip()
    if decided_by == tenant_id:
        raise AttestationError("attestation_decider_is_tenant_id")
    if not await _is_tenant_owner(conn, tenant_id, decided_by):
        raise AttestationError("attestation_decider_not_active_owner")
    verified = False
    for session in await _owned_sessions(conn, tenant_id, decided_by):
        try:
            actor = await resolve_actor_scope(
                conn, tenant_id=tenant_id, user_id=decided_by,
                actor_session_id=session["session_id"], internal_admin=False,
            )
        except Exception as exc:
            raise AttestationError(f"attestation_actor_unresolvable: {type(exc).__name__}") from exc
        if actor.owner_verified:
            verified = True
            break
    if not verified:
        raise AttestationError("attestation_owner_not_verified")
    return Attestation(card_id=str(row["id"]), tenant_id=tenant_id, decided_by=decided_by,
                       decided_at=row["decided_at"], expires_at=row["expires_at"])


# ── 행위자 ───────────────────────────────────────────────────────────

async def resolve_decider_actor(conn: Any, cand: Any, cache: dict,
                                attestation: Attestation | None = None) -> tuple[Any | None, str | None]:
    """결정자로 행위자를 만든다. (actor, 건너뛴 사유).

    기본은 카드의 decided_by, ``attestation`` 이 있으면 그 확인 카드의 decided_by 다.
    owner 를 추정해 고르지 않는다.
    """
    tenant_id, role = cand["tenant_id"], cand["required_role"]
    if attestation is not None:
        if attestation.tenant_id != tenant_id:
            return None, "attestation_tenant_mismatch"
        decided_by = attestation.decided_by
    else:
        decided_by = str(cand["card_decided_by"] or "").strip()
        if not decided_by:
            return None, "decider_missing"
        if decided_by == tenant_id:  # 2026-12-03 이전 approvals_decide 가 tenant id 를 기록했다
            return None, "decider_is_tenant_id"
    # 역할에 따라 쓸 세션이 다르다 — 캐시 키에도 넣는다.
    key = (tenant_id, decided_by, role, cand["project"] if role == "independent_reviewer" else "")
    if key in cache:
        return cache[key]
    result: tuple[Any | None, str | None]
    if not await _is_tenant_owner(conn, tenant_id, decided_by):
        result = (None, "decider_not_tenant_owner")
    else:
        result = (None, "actor_session_not_found")
        for session in await _owned_sessions(conn, tenant_id, decided_by):
            actor = await resolve_actor_scope(
                conn, tenant_id=tenant_id, user_id=decided_by,
                actor_session_id=session["session_id"], internal_admin=False,
            )
            if not actor.owner_verified:
                continue
            if role == "independent_reviewer":
                reviewer = await conn.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM project_role_assignments
                         WHERE tenant_id=$1::uuid AND project=$2 AND session_id=$3::uuid AND active
                           AND lower(role_key) IN ('qa','reviewer','independent_reviewer','independent reviewer'))""",
                    tenant_id, cand["project"], actor.session_id,
                )
                if reviewer:
                    result = (actor, None)
                    break
            elif is_ceo_approval_actor(actor):  # ceo / project_lead(CEO 상향) 경로
                result = (actor, None)
                break
    cache[key] = result
    return result



# All snapshots and their completion markers are committed with the decisions.
SNAPSHOT_EVENT = 'card_backfill_changeset_snapshot_v4'
APPLIED_EVENT = 'card_backfill_changeset_applied_v4'
RESTORED_EVENT = 'card_backfill_changeset_restored_v4'
ALL_ROUTES_SQL = '''SELECT * FROM work_item_change_set_approval_routes
    WHERE tenant_id=$1::uuid AND change_set_id=$2::uuid ORDER BY id FOR UPDATE'''
PREVIEW_ROUTES_SQL = ALL_ROUTES_SQL.replace(' FOR UPDATE', '')
ALL_DECISIONS_SQL = '''SELECT * FROM work_item_change_set_approval_decisions
    WHERE tenant_id=$1::uuid AND change_set_id=$2::uuid ORDER BY id'''
RUN_EVENTS_SQL = '''SELECT aggregate_id::text AS change_set_id, project, event_type, payload
    FROM work_item_events WHERE tenant_id=$1::uuid AND aggregate_type='change_set'
    AND event_type=ANY($2::text[]) AND payload->>'backfill_run_id'=$3
    ORDER BY created_at, id'''
CARD_LOCK_SQL = '''SELECT decision, decided_by, decided_at, expires_at, gate_source FROM agent_permission_requests
    WHERE tenant_id=$1::uuid AND id=$2::uuid FOR SHARE'''


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, ensure_ascii=False, sort_keys=True))


def _failure_code(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return f'{type(exc).__name__}: {str(exc)[:160]}'


class SameSessionMultiRoute(ValueError):
    def __init__(self, route_ids: list[str]):
        super().__init__('same_session_multi_route')
        self.route_ids = route_ids


def _check_distinct_sessions(resolved: list[tuple[Any, Any]]) -> None:
    sessions: dict[str, list[str]] = {}
    for candidate, actor in resolved:
        sessions.setdefault(str(actor.session_id), []).append(str(candidate['route_id']))
    duplicates = sorted(route for routes in sessions.values() if len(routes) > 1 for route in routes)
    if duplicates:
        raise SameSessionMultiRoute(duplicates)


async def _event(conn: Any, tenant_id: str, project: str, change_set_id: str,
                 event_type: str, payload: dict) -> None:
    # Do not use the redacting event helper: a snapshot must retain every field exactly.
    await conn.execute('''INSERT INTO work_item_events
        (tenant_id,project,aggregate_type,aggregate_id,event_type,payload,correlation_id)
        VALUES($1::uuid,$2,'change_set',$3::uuid,$4,$5::jsonb,$6::uuid)''',
        tenant_id, project, change_set_id, event_type,
        json.dumps(payload, ensure_ascii=False, sort_keys=True), str(uuid.uuid4()))


async def _locked_state(conn: Any, tenant_id: str, change_set_id: str) -> dict | None:
    cs = await conn.fetchrow(CHANGE_SET_LOCK_SQL, change_set_id, tenant_id)
    if not cs:
        return None
    routes = await conn.fetch(ALL_ROUTES_SQL, tenant_id, change_set_id)
    decisions = await conn.fetch(ALL_DECISIONS_SQL, tenant_id, change_set_id)
    return _jsonable({'change_set': dict(cs), 'routes': [dict(r) for r in routes],
                      'decisions': [dict(d) for d in decisions]})


async def apply_change_set(conn: Any, candidates: list[Any], run_id: str,
                           attestation: Attestation | None = None) -> None:
    first = candidates[0]
    tenant, cs_id, project = first['tenant_id'], first['change_set_id'], first['project']
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant)
        before = await _locked_state(conn, tenant, cs_id)
        if not before or before['change_set']['state'] != 'pending':
            raise ValueError('change_set_no_longer_pending')
        routes = {str(r['id']): r for r in before['routes']}
        if len({str(c['route_id']) for c in candidates}) != len(candidates):
            raise ValueError('duplicate_candidate_route')
        if attestation:
            att_row = await conn.fetchrow(ATTESTATION_SQL + ' FOR SHARE', attestation.card_id)
            problem = _attestation_problem(att_row, tenant_id=attestation.tenant_id,
                                           decided_by=attestation.decided_by)
            if problem:
                raise ValueError(problem)
        # Resolve every actor before the first decision; any failure aborts this change set.
        resolved, cache = [], {}
        for cand in candidates:
            route = routes.get(str(cand['route_id']))
            if (not route or route['state'] != 'pending' or
                    str(route['approval_request_id']) != str(cand['card_id'])):
                raise ValueError('route_changed')
            card = await conn.fetchrow(CARD_LOCK_SQL, tenant, cand['card_id'])
            if (not card or card['decision'] != 'approved' or card['gate_source'] != 'goal_workflow' or
                card['decided_by'] != cand['card_decided_by'] or
                card['decided_at'] != cand['card_decided_at'] or
                card['expires_at'] != cand['card_expires_at'] or
                card['decided_at'] is None or card['expires_at'] is None or
                card['decided_at'] > card['expires_at']):
                raise ValueError('card_changed_or_ineligible')
            actor, reason = await resolve_decider_actor(conn, cand, cache, attestation)
            if reason or not actor:
                raise ValueError(f'actor_resolution_failed: {reason}')
            resolved.append((cand, actor))
        _check_distinct_sessions(resolved)
        payload = {'backfill_run_id': run_id, 'change_set_id': cs_id, 'before': before}
        await _event(conn, tenant, project, cs_id, SNAPSHOT_EVENT, payload)
        for cand, actor in resolved:
            reason = json.dumps({'backfill': EVENT_TYPE, 'backfill_run_id': run_id,
                'card_id': cand['card_id'], 'decider_user_id': actor.user_id,
                'card_decided_at': _iso(cand['card_decided_at']),
                'attestation_card_id': attestation.card_id if attestation else None}, ensure_ascii=False)
            await decide_change_set(conn, tenant_id=tenant, change_set_id=cs_id, actor=actor,
                                    approve=True, reason=reason,
                                    approval_request_id=cand['card_id'], human_card=True)
        after = await _locked_state(conn, tenant, cs_id)
        new_ids = {d['id'] for d in after['decisions']} - {d['id'] for d in before['decisions']}
        new_decisions = [d for d in after['decisions'] if d['id'] in new_ids]
        expected = {(str(c['route_id']), str(a.session_id)) for c, a in resolved}
        actual = {(str(d['route_id']), str(d['actor_session_id'])) for d in new_decisions}
        after_routes = {str(r['id']): r for r in after['routes']}
        if len(new_ids) != len(candidates) or actual != expected or any(
            after_routes[str(c['route_id'])]['state'] != 'approved' for c in candidates
        ):
            raise ValueError('decision_or_route_missing_after_apply')
        await _event(conn, tenant, project, cs_id, APPLIED_EVENT,
                     {'backfill_run_id': run_id, 'change_set_id': cs_id,
                      'after': after, 'decision_ids': sorted(new_ids)})


async def run_backfill(conn: Any, *, tenant_id: str, apply: bool = False,
                       project: str | None = None, limit: int | None = None,
                       change_set_id: str | None = None, attestation_card: str | None = None) -> dict:
    run_id = str(uuid.uuid4())
    async with conn.transaction(readonly=True):
        await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant_id)
        attestation = await validate_attestation(conn, attestation_card) if attestation_card else None
        eligible, skipped = await find_candidates(conn, tenant_id=tenant_id, project=project,
                                                  limit=limit, change_set_id=change_set_id)
    groups: dict[str, list] = {}
    for cand in eligible:
        groups.setdefault(str(cand['change_set_id']), []).append(cand)
    summary: dict[str, Any] = {'mode': 'apply' if apply else 'dry-run', 'backfill_run_id': run_id,
        'candidate_change_sets': len(groups), 'candidate_routes': len(eligible),
        'candidates': [{'change_set_id': key, 'project': rows[0]['project'],
                        'routes': [{'route_id': r['route_id'], 'card_id': r['card_id'],
                                    'required_role': r['required_role']} for r in rows]}
                       for key, rows in groups.items()],
        'excluded': dict(Counter(reason for _, reason in skipped)),
        'applied': 0, 'failed': 0, 'failures': []}
    for cs_id, candidates in groups.items():
        try:
            if apply:
                await apply_change_set(conn, candidates, run_id, attestation)
                summary['applied'] += 1
            else:
                async with conn.transaction(readonly=True):
                    await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant_id)
                    cache, resolved = {}, []
                    for cand in candidates:
                        actor, reason = await resolve_decider_actor(conn, cand, cache, attestation)
                        if reason or not actor:
                            raise ValueError(f'actor_resolution_failed: {reason}')
                        resolved.append((cand, actor))
                    _check_distinct_sessions(resolved)
                    routes = await conn.fetch(PREVIEW_ROUTES_SQL, tenant_id, cs_id)
                    target_ids = {str(c['route_id']) for c in candidates}
                    predicted = 'approved' if routes and all(
                        r['state'] == 'approved' or
                        (r['state'] == 'pending' and str(r['id']) in target_ids)
                        for r in routes) else 'pending'
                    preview = next(c for c in summary['candidates'] if c['change_set_id'] == cs_id)
                    preview['expected_change_set_state'] = predicted
                    preview['expected_route_state'] = 'approved'
        except Exception as exc:  # noqa: BLE001 -- isolate failures to this change set
            summary['failed'] += 1
            failure = {'change_set_id': cs_id, 'reason': _failure_code(exc)}
            if isinstance(exc, SameSessionMultiRoute):
                failure.update(reason='same_session_multi_route', route_ids=exc.route_ids)
            summary['failures'].append(failure)
    return summary


async def restore_change_set(conn: Any, tenant_id: str, change_set_id: str, project: str,
                             run_id: str, before: dict, after: dict,
                             *, dry_run: bool = False) -> str:
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant_id)
        current = await _locked_state(conn, tenant_id, change_set_id)
        if current != after:
            return 'state_or_decisions_changed'
        if dry_run:
            return 'restored'
        for route in before['routes']:
            status = await conn.execute('''UPDATE work_item_change_set_approval_routes SET state=$3,decided_at=$4
                WHERE tenant_id=$1::uuid AND id=$2::uuid AND change_set_id=$5::uuid''',
                tenant_id, route['id'], route['state'], _parse_ts(route['decided_at']), change_set_id)
            if status != 'UPDATE 1':
                raise ValueError('route_restore_failed')
        cs = before['change_set']
        status = await conn.execute('''UPDATE work_item_change_sets SET state=$3,decided_by=$4::uuid,
            decided_at=$5,updated_at=$6 WHERE tenant_id=$1::uuid AND id=$2::uuid''',
            tenant_id, change_set_id, cs['state'], cs['decided_by'],
            _parse_ts(cs['decided_at']), _parse_ts(cs['updated_at']))
        if status != 'UPDATE 1':
            raise ValueError('change_set_restore_failed')
        restored = await _locked_state(conn, tenant_id, change_set_id)
        if (restored['change_set'] != before['change_set'] or
                restored['routes'] != before['routes'] or
                restored['decisions'] != after['decisions']):
            raise ValueError('restored_state_mismatch')
        await _event(conn, tenant_id, project, change_set_id, RESTORED_EVENT,
                     {'backfill_run_id': run_id, 'change_set_id': change_set_id})
        return 'restored'


async def restore_run(conn: Any, *, tenant_id: str, run_id: str, dry_run: bool = False) -> dict:
    async with conn.transaction(readonly=True):
        await conn.execute("SELECT set_config('app.current_tenant_id',$1,true)", tenant_id)
        events = await conn.fetch(RUN_EVENTS_SQL, tenant_id,
                                  [SNAPSHOT_EVENT, APPLIED_EVENT, RESTORED_EVENT], run_id)
    groups: dict[str, dict] = {}
    for event in events:
        group = groups.setdefault(str(event['change_set_id']), {'project': event['project']})
        payload = event['payload']
        group.setdefault(event['event_type'], []).append(json.loads(payload) if isinstance(payload, str) else payload)
    result: dict[str, Any] = {'mode': 'restore-dry-run' if dry_run else 'restore',
        'backfill_run_id': run_id, 'restored': 0, 'skipped': [], 'failed': 0, 'failures': []}
    for cs_id, group in groups.items():
        try:
            if group.get(RESTORED_EVENT):
                outcome = 'already_restored'
            elif len(group.get(SNAPSHOT_EVENT, [])) != 1 or len(group.get(APPLIED_EVENT, [])) != 1:
                outcome = 'snapshot_or_applied_marker_missing_or_duplicated'
            else:
                pre, post = group[SNAPSHOT_EVENT][0], group[APPLIED_EVENT][0]
                if pre.get('change_set_id') != cs_id or post.get('change_set_id') != cs_id:
                    outcome = 'snapshot_identity_mismatch'
                else:
                    outcome = await restore_change_set(conn, tenant_id, cs_id, group['project'], run_id,
                                                       pre['before'], post['after'], dry_run=dry_run)
            if outcome == 'restored':
                result['restored'] += 1
            else:
                result['skipped'].append({'change_set_id': cs_id, 'reason': outcome})
        except Exception as exc:  # noqa: BLE001 -- isolate failures to this change set
            result['failed'] += 1
            result['failures'].append({'change_set_id': cs_id, 'reason': _failure_code(exc)})
    result['skipped_count'] = len(result['skipped'])
    if not groups:
        result['skipped'].append({'change_set_id': None, 'reason': 'run_not_found'})
        result['skipped_count'] = 1
    return result


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('1 이상의 정수가 필요합니다')
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='승인 카드 변경안 백필 (기본 dry-run)')
    parser.add_argument('--tenant-id', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    parser.add_argument('--restore', action='store_true')
    parser.add_argument('--run-id')
    parser.add_argument('--project')
    parser.add_argument('--limit', type=positive_int, help='변경안 수 제한')
    parser.add_argument('--change-set-id')
    parser.add_argument('--attestation-card')
    args = parser.parse_args(argv)
    if args.restore:
        if not args.run_id or args.apply or args.project or args.limit or args.change_set_id or args.attestation_card:
            parser.error('--restore 에는 --run-id 와 선택적 --dry-run 만 허용됩니다')
        try:
            uuid.UUID(args.run_id)
        except ValueError:
            parser.error('--run-id 는 UUID 여야 합니다')
    elif args.run_id:
        parser.error('--run-id 는 --restore 와 함께 사용해야 합니다')
    return args


async def main(args: argparse.Namespace) -> int:
    import asyncpg
    dsn = os.environ.get('DATABASE_URL')
    conn = await (asyncpg.connect(dsn, timeout=10) if dsn else asyncpg.connect(timeout=10))
    try:
        if args.restore:
            result = await restore_run(conn, tenant_id=args.tenant_id, run_id=args.run_id,
                                       dry_run=args.dry_run)
        else:
            result = await run_backfill(conn, tenant_id=args.tenant_id, apply=args.apply,
                project=args.project, limit=args.limit, change_set_id=args.change_set_id,
                attestation_card=args.attestation_card)
        print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
        return 1 if result['failed'] else (3 if result.get('skipped_count') else 0)
    except AttestationError as exc:
        print(json.dumps({'error': 'attestation_invalid', 'detail': str(exc)}, ensure_ascii=False))
        return 1
    finally:
        await conn.close()


if __name__ == '__main__':
    sys.exit(asyncio.run(main(parse_args())))
