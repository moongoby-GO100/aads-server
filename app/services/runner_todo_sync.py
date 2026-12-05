"""Synchronize durable runner work and approved proposals with session TODOs."""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

from app.core.db_pool import get_pool
from app.services.approval_card_execution import _DIRECT_TOOLS
from app.services.chat_todo_service import _append_audit, _normalize_metadata, more_urgent, todo_priority
from app.services.document_refs import with_rdoc_block

ACTIVE = ('queued', 'running', 'awaiting_approval', 'claude_code_work', 'ai_review',
          'revision', 'deploying', 'verifying')
LINK = re.compile(r'^\s*(?:RETRY_OF_LINK|REWORK_OF|AUTO_REWORK_OF)\s*:\s*(runner-[0-9a-f]{8})\b', re.M)
RUNNER_ID = re.compile(r'\brunner-[0-9a-f]{8}\b')
GOAL = re.compile(r'^\s*GOAL_ID:\s*([0-9a-fA-F-]{36})\s*$', re.M)
POLICY_BROADCAST_EXPIRY_HOURS = float(os.getenv('AADS_POLICY_BROADCAST_EXPIRY_HOURS', '72'))
EXPIRED_APPROVAL_EXPIRY_HOURS = float(os.getenv('AADS_EXPIRED_APPROVAL_EXPIRY_HOURS', '24'))
TASK_ID = re.compile(r'^[ \t]*TASK_ID[ \t]*:[ \t]*([^\s]+)[ \t]*\r?$', re.M)


def goal_id_of(text):
    """지시서의 GOAL_ID 를 소문자 uuid 문자열로. 형식이 틀리면 None (::uuid[] 캐스트 오류 방지)."""
    match = GOAL.search(text or '')
    if not match:
        return None
    try:
        return str(uuid.UUID(match.group(1)))
    except ValueError:
        return None


def enabled():
    return os.getenv('RUNNER_TODO_SYNC_ENABLED', '1').lower() not in ('0', 'false')


def title_of(text, *, limit=None):
    match = re.search(r'^\s*TITLE:\s*(.+)$', text or '', re.M)
    title = match.group(1).strip() if match else next(
        (s.strip() for s in (text or '').splitlines()
         if s.strip() and not s.lstrip().startswith('#')), '러너 업무')[:60]
    return title[:limit] if limit else title


def _base_task_id(text):
    match = TASK_ID.search(text or '')
    return re.sub(r'-R[0-9]+$', '', match.group(1)) if match else None


def _job_state(job):
    phase = job.get('phase')
    return phase if phase in ('push_only_by_directive', 'rejected_done', 'cancelled') else job['status']


def state_of(job, jobs, now, *, completed_successor=None):
    phase = job.get('phase')
    state = _job_state(job)
    reason = ''
    if state in ('done', 'push_only_by_directive'):
        return 'completed', '완료', reason
    if state in ('rejected_done', 'cancelled'):
        return 'skipped', '반려' if state == 'rejected_done' else '취소', state
    if state in ('error', 'review_failed') or phase in ('error', 'review_failed'):
        successor = next((j for j in jobs if j['job_id'] != job['job_id']
                          and str(j['chat_session_id']) == str(job['chat_session_id'])
                          and job['job_id'] in LINK.findall(j.get('instruction') or '')), None)
        if successor:
            reason = f"재작업 {successor['job_id']} 로 이어짐"
            return 'skipped', '검수 실패·결정 필요', reason
        if completed_successor and completed_successor['created_at'] > job['created_at']:
            return 'completed', '완료', f"후속 완료: {completed_successor['job_id']}"
        return ('failed' if now - job['updated_at'] >= timedelta(hours=24) else 'pending',
                '검수 실패·결정 필요', '24시간 결정 없음' if now - job['updated_at'] >= timedelta(hours=24) else '')
    if state == 'queued':
        return 'pending', '대기', reason
    return 'in_progress', '승인 대기' if state == 'awaiting_approval' or phase == 'awaiting_approval' else '작업 중', reason


async def _lock(conn, *, wait=True):
    if not wait:
        return await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtext('runner_todo_sync'))")
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext('runner_todo_sync'))")


async def _save(conn, *, session_id, key, value, title, status, source, metadata, now, heartbeat=False,
                preserve_terminal=False, preserve_manual_terminal=False):
    row = await conn.fetchrow(
        "SELECT * FROM chat_todo_items WHERE session_id=$1 AND metadata->>$2=$3 ORDER BY created_at LIMIT 1 FOR UPDATE",
        uuid.UUID(str(session_id)), key, value)
    old = dict(row) if row else None
    if preserve_terminal and old and old['status'] in ('completed', 'skipped', 'failed'):
        return
    merged = _normalize_metadata(old.get('metadata') if old else {})
    # Runner callers enable this only while the job is inactive; inspect the locked row
    # before merging runner metadata or appending a status-change audit.
    if (preserve_manual_terminal and old and old['status'] in ('completed', 'skipped', 'failed')
            and merged.get('updated_from') == 'todo_write'):
        return
    merged.update(metadata)
    if old and old['status'] != status:
        merged = _append_audit(merged, action='status_change', source='runner_todo_sync',
                               detail={'from': old['status'], 'to': status, 'reason': merged.get('reason', '')})
    if not old:
        await conn.execute(
            "INSERT INTO chat_todo_items(session_id,title,status,source,metadata,completed_at) VALUES($1,$2,$3,$4,$5::jsonb,"
            "CASE WHEN $3::varchar IN ('completed','skipped','failed') THEN NOW() ELSE NULL END)",
            uuid.UUID(str(session_id)), title, status, source, json.dumps(merged, ensure_ascii=False))
        return
    if (old['title'] != title or old['status'] != status or merged != _normalize_metadata(old['metadata'])
            or (heartbeat and now - old['updated_at'] >= timedelta(minutes=30))):
        await conn.execute(
            "UPDATE chat_todo_items SET title=$2,status=$3,metadata=$4::jsonb,updated_at=NOW(), "
            "completed_at=CASE WHEN $3::varchar IN ('completed','skipped','failed') THEN COALESCE(completed_at,NOW()) ELSE NULL END WHERE id=$1",
            old['id'], title, status, json.dumps(merged, ensure_ascii=False))


async def _card_successor(conn, session_id, ids, decided_at, *, existing, card_id=None):
    card_ref = None
    if not ids:
        prefix = str(card_id or '')[:8]
        if not re.fullmatch(r'[0-9a-f]{8}', prefix, re.I):
            return None
        card_ref = re.compile(rf'\b{prefix}\b', re.I)
    before_decision = bool(ids) and existing
    rows = await conn.fetch(
        "SELECT job_id,instruction,status,phase,created_at FROM pipeline_jobs WHERE chat_session_id=$1 "
        "AND created_at " + ('<=' if before_decision else '>') + " $2 ORDER BY created_at,job_id",
        str(session_id), decided_at)
    for row in rows:
        if row['job_id'] in ids:
            continue
        state = _job_state(row)
        if state in ('rejected_done', 'cancelled'):
            continue
        if before_decision and state not in (*ACTIVE, 'done', 'push_only_by_directive'):
            continue
        instruction = row['instruction'] or ''
        linked = card_ref.search(instruction) if card_ref else ids.intersection(LINK.findall(instruction))
        if linked:
            return row['job_id']
    return None


def _handoff_tool(scope):
    scope = _normalize_metadata(scope)
    tool = scope.get('policy_tool_raw')
    execution = _normalize_metadata(scope.get('approval_execution'))
    return tool if isinstance(tool, str) and tool not in _DIRECT_TOOLS and not execution.get('direct_allowed') else None


async def _handoff_evidence(conn, session_id, tool, scope, decided_at, evidence_end):
    if tool == 'db_safe_write':
        fingerprint = scope.get('db_write_fingerprint')
        if not isinstance(fingerprint, str) or not fingerprint:
            return None
        evidence = await conn.fetchrow("""
            SELECT c.id::text AS id FROM llmops_tool_calls c
            JOIN llmops_traces t ON c.trace_id=t.id::text
            WHERE t.session_id=$1::uuid AND c.created_at > $2 AND c.created_at < $3
              AND c.tool_name='db_safe_write' AND c.status='success'
              AND c.metadata->>'confirmed_db_write'=$4
            ORDER BY c.created_at,c.id LIMIT 1
        """, session_id, decided_at, evidence_end, fingerprint)
        if evidence:
            return f"실행 근거 · db_safe_write 감사 {evidence['id']} · 지문 {fingerprint}"
        return None

    if tool == 'deploy_safe':
        target = _normalize_metadata(scope.get('handoff_deploy_target'))
        job_id, sha = target.get('job_id'), target.get('commit')
        if not (job_id or sha):
            return None
        evidence = await conn.fetchrow("""
            SELECT id, runner_job_id, release_sha FROM deploy_runs
            WHERE chat_session_id=$1::uuid AND created_at > $2 AND created_at < $3
              AND project='AADS' AND deploy_type='api_bluegreen'
              AND ($4::text IS NULL OR runner_job_id=$4)
              AND ($5::text IS NULL OR release_sha=$5)
              AND status IN ('queued','awaiting_approval','running','verifying','syncing_standby',
                             'completed','success','success_partial')
            ORDER BY created_at,id LIMIT 1
        """, session_id, decided_at, evidence_end, job_id, sha)
        if evidence:
            return (f"실행 근거 · 배포 {evidence['id']} · 작업 {evidence['runner_job_id'] or '-'}"
                    f" · 커밋 {evidence['release_sha']}")
        return None

    target = _normalize_metadata(scope.get('handoff_pipeline_target'))
    project, instruction = target.get('project'), target.get('instruction')
    if not isinstance(project, str) or not isinstance(instruction, str):
        return None
    if not re.search(rf'(?<!\w){re.escape(tool)}(?!\w)', instruction):
        return None
    from app.api.pipeline_runner import _compute_instruction_hash

    # The column is text. Bind the same UUID as for the other evidence tables
    # and cast the parameter, leaving the indexed session column untouched.
    rows = await conn.fetch("""
        SELECT job_id, instruction FROM pipeline_jobs
        WHERE chat_session_id=$1::uuid::text AND created_at > $2 AND created_at < $3
          AND project=$4 AND (instruction=$5 OR instruction_hash=$6)
          AND status NOT IN ('cancelled','error','review_failed')
          AND COALESCE(phase, '') NOT IN ('cancelled','rejected_done','error','review_failed')
        ORDER BY created_at,job_id
    """, session_id, decided_at, evidence_end, project, instruction, _compute_instruction_hash(project, instruction))
    for row in rows:
        # Runner's DB fallback stores the raw instruction. The API appends a known R-DOC block.
        if row['instruction'] in (instruction, with_rdoc_block(instruction, row['job_id'])):
            return f"실행 근거 · 작업 {row['job_id']}"
    return None


async def _handoff_outcome(conn, card, meta, now):
    """Return None for cards whose TODOs still use the existing successor path."""
    session_id = uuid.UUID(str(card['session_id']))
    row = await conn.fetchrow("""
        SELECT a.decision, a.decided_at, a.expires_at, a.approval_scope,
               successor.id::text AS replacement, successor.created_at AS replacement_at
        FROM agent_permission_requests a
        LEFT JOIN LATERAL (
            SELECT n.id, n.created_at FROM agent_permission_requests n
            WHERE n.tenant_id=a.tenant_id AND n.requested_by=a.requested_by
              AND n.gate_source=a.gate_source AND n.work_key=a.work_key AND n.work_key <> ''
              AND (n.created_at,n.id) > (a.created_at,a.id)
              AND n.created_at <= $3
            ORDER BY n.created_at,n.id LIMIT 1
        ) successor ON true
        WHERE a.id=$1::uuid AND a.requested_by=$2 AND a.gate_source='next_step'
    """, meta['card_id'], str(session_id), now)
    if not row:
        return None
    scope = _normalize_metadata(row['approval_scope'])
    if not scope.get('policy_tool_raw'):
        return await _legacy_card_outcome(conn, card, meta, row, now)
    if not (tool := _handoff_tool(scope)):
        return None
    decided_at = row['decided_at']
    expires_at = row['expires_at']
    evidence_end = min(end for end in (now, expires_at, row['replacement_at']) if end is not None)
    if row['decision'] == 'approved' and decided_at and decided_at < evidence_end:
        reason = await _handoff_evidence(conn, session_id, tool, _normalize_metadata(row['approval_scope']),
                                         decided_at, evidence_end)
        if reason:
            return 'completed', reason
    if row['replacement']:
        return 'skipped', f"새 카드로 대체됨: {row['replacement']}"
    if row['decision'] == 'expired' or (expires_at and expires_at <= now):
        return 'skipped', '승인 카드 만료'
    return card['status'], meta.get('reason', '')


async def _legacy_card_outcome(conn, card, meta, permission, now):
    """Resolve old cards from their explicitly linked jobs, including archived jobs."""
    raw_ids = meta.get('runner_ids')
    valid_ids = isinstance(raw_ids, list) and all(
        isinstance(value, str) and RUNNER_ID.fullmatch(value) for value in raw_ids)
    ids = set(raw_ids) if valid_ids else set()
    jobs = []
    if ids:
        jobs = [dict(row) for row in await conn.fetch(
            "SELECT job_id,status,phase,commit_hash,created_at FROM pipeline_jobs "
            "WHERE chat_session_id=$1 AND job_id=ANY($2::text[])", str(card['session_id']), sorted(ids))]
        missing = ids - {job['job_id'] for job in jobs}
        if missing and await conn.fetchval("SELECT to_regclass('public.pipeline_jobs_archive') IS NOT NULL"):
            jobs.extend(dict(row) for row in await conn.fetch(
                "SELECT job_id,row_data->>'status' AS status,row_data->>'phase' AS phase, "
                "row_data->>'commit_hash' AS commit_hash,row_data->>'created_at' AS created_at "
                "FROM pipeline_jobs_archive WHERE job_id=ANY($1::text[]) "
                "AND row_data->>'chat_session_id'=$2", sorted(missing), str(card['session_id'])))
    complete = valid_ids and len(jobs) == len(ids) and bool(ids)
    if complete and all(_job_state(job) in ('done', 'push_only_by_directive')
                        and job.get('phase') not in ('error', 'review_failed') for job in jobs):
        evidence = ', '.join(f"{job['job_id']} (commit_hash: {job.get('commit_hash') or '없음'})"
                             for job in sorted(jobs, key=lambda item: item['job_id']))
        return 'completed', f'실행 근거 · {evidence}'
    if permission['decision'] == 'expired' or (permission['expires_at'] and permission['expires_at'] <= now):
        if complete and all(_job_state(job) in ('error', 'review_failed', 'rejected', 'rejected_done')
                            for job in jobs):
            last = max(jobs, key=lambda job: (str(job.get('created_at') or ''), job['job_id']))
            return 'skipped', f"카드 만료 · 마지막 작업 {last['job_id']} · 상태 {_job_state(last)}"
        return 'skipped', '카드 만료·실행 근거 없음 — 필요하면 재상정'
    return card['status'], meta.get('reason', '')


async def ensure_approved_card_todos(conn, session_id, rows):
    """Called inside the approval path; annotate rows for the decision prompt."""
    if not enabled():
        return
    now = datetime.now(timezone.utc)
    async with conn.transaction():
        if not await _lock(conn, wait=False):
            return
        for row in rows:
            if row['decision'] != 'approved' or not row['active']:
                continue
            text = str(row['action_summary'])
            decided_at = row.get('decided_at') or now
            ids = set(RUNNER_ID.findall(text))
            successor = None
            if not _handoff_tool(row.get('approval_scope')):
                successor = await _card_successor(conn, session_id, ids, decided_at, existing=True, card_id=row['id'])
            if successor:
                row['already_submitted_job_id'] = successor
            # Preserve a model-completed card on repeated approval callbacks.
            old = await conn.fetchrow(
                "SELECT * FROM chat_todo_items WHERE session_id=$1 AND metadata->>'card_id'=$2 LIMIT 1",
                uuid.UUID(str(session_id)), str(row['id']))
            if old:
                continue
            card_meta = {'card_id': str(row['id']), 'kind': 'approved_card',
                         'runner_ids': sorted(ids), 'decided_at': decided_at.isoformat(),
                         'card_title': title_of(text, limit=60),
                         'reason': f'이미 제출됨: {successor} — 중복 제출 금지' if successor else ''}
            priority = todo_priority(text)
            if priority:
                card_meta['priority'] = priority
            status = 'pending'
            if successor:
                status = 'skipped' if ids else 'completed'
            await _save(conn, session_id=session_id, key='card_id', value=str(row['id']),
                        title=f'[승인됨·미제출] {title_of(text, limit=60)}',
                        status=status, source='approved_card', now=now,
                        metadata=card_meta)


async def finish_direct_approval_todo(conn, session_id, row, *, receipt=None, failure=None):
    """Write the direct execution outcome in the caller's transaction."""
    from app.services.approval_card_execution import evidence_reason

    await _lock(conn)
    now = datetime.now(timezone.utc)
    text = str(row['action_summary'])
    title = title_of(text, limit=60)
    label, status = ('실패', 'failed') if failure else ('완료', 'completed')
    metadata = {'card_id': str(row['id']), 'kind': 'approved_card',
                'runner_ids': sorted(set(RUNNER_ID.findall(text))), 'card_title': title,
                'decided_at': (row.get('decided_at') or now).isoformat(),
                'reason': failure or evidence_reason(receipt)}
    if priority := todo_priority(text):
        metadata['priority'] = priority
    await _save(conn, session_id=session_id, key='card_id', value=str(row['id']),
                title=f'[{label}] {title}', status=status, source='approved_card',
                now=now, metadata=metadata)


FAILED = ('error', 'review_failed')


def is_failed(job):
    """state_of 가 후속 job 을 찾는 대상(실패 job)과 같은 판정."""
    return job['status'] in FAILED or job.get('phase') in FAILED


async def _link_index(conn, jobs):
    """명시적 재작업 링크와 세션·TASK_ID별 최신 완료 job을 한 번에 조회한다.

    실패 job 이 없으면 조회하지 않는다. lookback 제한을 두지 않는다: 후속 job 이 lookback 밖이어도
    찾아야 한다(이 결과로 TODO 를 만들지는 않는다). 링크 행은 created_at, job_id 순으로 유지한다.
    """
    failed = [j for j in jobs if is_failed(j)]
    if not failed:
        return {}, {}
    sessions = sorted({str(j['chat_session_id']) for j in failed})
    parents = sorted({j['job_id'] for j in failed})
    task_ids = sorted({task_id for j in failed if (task_id := _base_task_id(j.get('instruction')))})
    index = {}
    completed = {}
    for row in await conn.fetch(
            r"""
            WITH links AS (
                SELECT j.job_id, j.chat_session_id, m.parts[1] AS parent_job_id,
                       j.status, j.phase, j.created_at
                FROM pipeline_jobs j
                CROSS JOIN LATERAL regexp_matches(j.instruction,
                    '^\s*(?:RETRY_OF_LINK|REWORK_OF|AUTO_REWORK_OF)\s*:\s*(runner-[0-9a-f]{8})(?![[:alnum:]_])', 'gn') AS m(parts)
                WHERE j.chat_session_id = ANY($1::text[])
            ), task_candidates AS (
                SELECT j.job_id, j.chat_session_id, j.status, j.phase, j.created_at,
                       regexp_replace(substring(j.instruction from
                           '(?n)^[ \t]*TASK_ID[ \t]*:[ \t]*([^\s]+)[ \t]*\r?$'), '-R[0-9]+$', '') AS base_task_id
                FROM pipeline_jobs j
                WHERE j.chat_session_id = ANY($1::text[])
                  AND (j.status='done' OR j.phase='push_only_by_directive')
                  AND COALESCE(j.phase, '') NOT IN ('rejected_done', 'cancelled')
            ), completed AS (
                SELECT DISTINCT ON (chat_session_id, base_task_id)
                       job_id, chat_session_id, status, phase, created_at, base_task_id
                FROM task_candidates
                WHERE base_task_id = ANY($3::text[])
                ORDER BY chat_session_id, base_task_id, created_at DESC, job_id DESC
            )
            SELECT job_id, chat_session_id, parent_job_id, status, phase, created_at,
                   NULL::text AS base_task_id
            FROM links WHERE parent_job_id = ANY($2::text[])
            UNION ALL
            SELECT job_id, chat_session_id, NULL::text AS parent_job_id, status, phase, created_at,
                   base_task_id FROM completed
            ORDER BY created_at, job_id
            """, sessions, parents, task_ids):
        row = dict(row)
        session = str(row['chat_session_id'])
        parent = row['parent_job_id']
        if parent:
            # state_of 의 기존 링크 판정에는 추출한 부모 ID만 전달한다.
            row['instruction'] = f'REWORK_OF: {parent}'
            entries = index.setdefault((session, parent), [])
            if not entries or entries[-1]['job_id'] != row['job_id']:
                entries.append(row)
        else:
            completed[session, row['base_task_id']] = row
    return index, completed


async def _expire_stale_todos(conn, now):
    """Close only the two expiring sources, locking each exact TODO row."""
    rows = await conn.fetch("""
        SELECT t.* FROM chat_todo_items t
        WHERE t.source IN ('policy_broadcast','expired_approval')
          AND t.status IN ('pending','in_progress')
        FOR UPDATE OF t
    """)
    if not rows:
        return 0
    # entry_key is unique only within tenant and project. Resolve the project's
    # workspace using the same mapping as the broadcast producer.
    from app.services.chat_service import _workspace_project_key_from_context

    handovers = await conn.fetch("""
        SELECT t.id AS todo_id, h.status, h.project_key, w.name, w.settings
        FROM chat_todo_items t
        JOIN chat_sessions s ON s.id=t.session_id
        JOIN chat_workspaces w ON w.id=s.workspace_id AND w.tenant_id=s.tenant_id
        JOIN project_handover_entries h ON h.tenant_id=s.tenant_id
          AND ((COALESCE(t.metadata->>'handover_entry_id', t.metadata->>'entry_id') IS NOT NULL
                AND h.id::text=COALESCE(t.metadata->>'handover_entry_id', t.metadata->>'entry_id'))
               OR (COALESCE(t.metadata->>'handover_entry_id', t.metadata->>'entry_id') IS NULL
                   AND h.entry_key=COALESCE(t.metadata->>'handover_entry_key', t.metadata->>'entry_key')))
        WHERE t.id=ANY($1::uuid[]) AND t.source='policy_broadcast'
    """, [r['id'] for r in rows])
    handover_status = {r['todo_id']: r['status'] for r in handovers
                       if r['project_key'] == _workspace_project_key_from_context(
                           r['name'], _normalize_metadata(r['settings']))}
    approvals = await conn.fetch("""
        SELECT t.id AS todo_id, a.id::text AS approval_id, a.decision, a.decided_at, a.expires_at
        FROM chat_todo_items t
        JOIN chat_sessions s ON s.id=t.session_id
        JOIN agent_permission_requests a ON a.id::text=t.metadata->>'approval_id'
          AND a.tenant_id=s.tenant_id AND lower(a.requested_by)=lower(s.id::text)
        WHERE t.id=ANY($1::uuid[]) AND t.source='expired_approval'
    """, [r['id'] for r in rows])
    approval_by_todo = {r['todo_id']: r for r in approvals}
    closed = 0
    for row in rows:
        reason = None
        if row['source'] == 'policy_broadcast':
            status = handover_status.get(row['id'])
            if status in ('resolved', 'superseded'):
                reason = f'핸드오버 상태: {status}'
            elif now - row['created_at'] >= timedelta(hours=POLICY_BROADCAST_EXPIRY_HOURS):
                reason = f'정책 영향 확인 기한({POLICY_BROADCAST_EXPIRY_HOURS:g}h) 경과 — 세션 미확인, 필요하면 handover 재확인'
        else:
            approval = approval_by_todo.get(row['id'])
            if approval:
                decision = approval['decision']
                ended_at = (approval['decided_at'] if decision not in ('pending', 'expired')
                            else approval['decided_at'] or approval['expires_at'])
                if ended_at and ended_at <= now - timedelta(hours=EXPIRED_APPROVAL_EXPIRY_HOURS):
                    status = decision if decision != 'pending' else 'expired'
                    reason = f"승인 요청 {approval['approval_id']} 상태 {status} — 기한 경과"
        if reason:
            meta = _normalize_metadata(row['metadata'])
            meta['reason'] = reason
            meta = _append_audit(meta, action='status_change', source='runner_todo_sync',
                                 detail={'from': row['status'], 'to': 'skipped', 'reason': reason})
            await conn.execute("""
                UPDATE chat_todo_items SET status='skipped', metadata=$2::jsonb,
                    updated_at=NOW(), completed_at=COALESCE(completed_at,NOW())
                WHERE id=$1 AND status IN ('pending','in_progress')
            """, row['id'], json.dumps(meta, ensure_ascii=False))
            closed += 1
    return closed


async def sync_runner_todos(*, lookback_hours=48) -> dict:
    if not enabled():
        return {'enabled': False}
    now = datetime.now(timezone.utc)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await _lock(conn)
            await _expire_stale_todos(conn, now)
            jobs = [dict(r) for r in await conn.fetch(
                "SELECT job_id,chat_session_id,instruction,status,phase,updated_at,created_at FROM pipeline_jobs "
                "WHERE chat_session_id IS NOT NULL AND (status=ANY($1::text[]) OR updated_at >= $2)",
                list(ACTIVE), now - timedelta(hours=lookback_hours))]
            # 목표 우선순위는 GOAL_ID 가 하나라도 있을 때만, 전체 job 에 대해 1회 조회한다.
            goal_ids = {gid for gid in (goal_id_of(j.get('instruction')) for j in jobs) if gid}
            goal_priority = {}
            if goal_ids:
                goal_priority = {r['id']: str(r['priority'] or '').strip().upper() for r in await conn.fetch(
                    "SELECT id::text AS id, priority FROM goals WHERE id = ANY($1::uuid[])", sorted(goal_ids))}
            # Successors may be outside the lookback; do not create TODOs for them.
            # job 마다 조회하지 않는다 — 실패 job 의 세션 전체를 사이클당 1회(없으면 0회) 조회해 색인한다.
            link_index, completed_tasks = await _link_index(conn, jobs)
            for job in jobs:
                session = str(job['chat_session_id'])
                linked, successor = [], None
                if is_failed(job):
                    linked = link_index.get((session, job['job_id']), [])
                    successor = completed_tasks.get((session, _base_task_id(job.get('instruction'))))
                status, label, reason = state_of(job, linked, now, completed_successor=successor)
                job_meta = {'runner_job_id': job['job_id'], 'runner_phase': job.get('phase'),
                            'runner_status': job['status'], 'kind': 'runner_job', 'reason': reason}
                # 값이 없으면 키를 넣지 않는다 — 기존 행의 metadata 가 바뀌어 매번 UPDATE 되는 것을 막는다.
                priority = more_urgent(todo_priority(title_of(job.get('instruction'))),
                                       goal_priority.get(goal_id_of(job.get('instruction'))))
                if priority:
                    job_meta['priority'] = priority
                await _save(conn, session_id=job['chat_session_id'], key='runner_job_id', value=job['job_id'],
                            title=f"[{label}] {title_of(job.get('instruction'))} ({job['job_id']})",
                            status=status, source='runner_job', now=now, heartbeat=job['status'] in ACTIVE,
                            metadata=job_meta, preserve_manual_terminal=job['status'] not in ACTIVE)
            cards = await conn.fetch("SELECT * FROM chat_todo_items WHERE source='approved_card' AND status IN ('pending','in_progress')")
            for card in cards:
                meta = _normalize_metadata(card['metadata'])
                decided_at = datetime.fromisoformat(meta['decided_at'])
                label = '승인됨·미제출 2h+' if now - decided_at >= timedelta(hours=2) else '승인됨·미제출'
                status = card['status']
                outcome = await _handoff_outcome(conn, card, meta, now)
                if outcome is not None:
                    status, meta['reason'] = outcome
                    label = {'completed': '완료', 'skipped': '건너뜀'}.get(status, label)
                else:
                    successor = await _card_successor(conn, card['session_id'], set(meta.get('runner_ids') or ()),
                                                      decided_at, existing=False, card_id=meta['card_id'])
                    if successor:
                        status = 'completed'
                        meta['reason'] = f'제출됨: {successor}'
                await _save(conn, session_id=card['session_id'], key='card_id', value=meta['card_id'],
                            title=f"[{label}] {meta['card_title']}", status=status,
                            source='approved_card', metadata=meta, now=now, preserve_terminal=True)
    return {'enabled': True, 'jobs': len(jobs), 'cards': len(cards)}
