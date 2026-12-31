"""Synchronize durable runner work and approved proposals with session TODOs."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone

from app.core.db_pool import get_pool
from app.services.approval_card_execution import (
    _DIRECT_TOOLS,
    evidence_reason,
    push_only_instruction,
)
from app.services.chat_todo_service import _append_audit, _normalize_metadata, more_urgent, todo_priority
from app.services.deploy_adapters.targets import get_execution_target
from app.services.document_refs import RDOC_BLOCK_MARKER, with_rdoc_block
from app.services.release_evidence import build_evidence_index, is_certified_deploy_row, normalize_full_sha

logger = logging.getLogger(__name__)
_lock_busy_count = 0

ACTIVE = ('queued', 'running', 'awaiting_approval', 'claude_code_work', 'ai_review',
          'revision', 'deploying', 'verifying')
LINK = re.compile(r'^\s*(?:RETRY_OF_LINK|REWORK_OF|AUTO_REWORK_OF)\s*:\s*(runner-[0-9a-f]{8})\b', re.M)
RUNNER_ID = re.compile(r'\brunner-[0-9a-f]{8}\b')
GOAL = re.compile(r'^\s*GOAL_ID:\s*([0-9a-fA-F-]{36})\s*$', re.M)
POLICY_BROADCAST_EXPIRY_HOURS = float(os.getenv('AADS_POLICY_BROADCAST_EXPIRY_HOURS', '72'))
EXPIRED_APPROVAL_EXPIRY_HOURS = float(os.getenv('AADS_EXPIRED_APPROVAL_EXPIRY_HOURS', '24'))
TASK_ID = re.compile(r'^[ \t]*TASK_ID[ \t]*:[ \t]*([^\s]+)[ \t]*\r?$', re.M)
SUBMISSION_CLOSURE = (
    r'^(제출됨: runner-[0-9a-f]{8}|이미 제출됨: runner-[0-9a-f]{8} — 중복 제출 금지|'
    r'실행 근거 · 작업 runner-[0-9a-f]{8}( · 커밋 [0-9a-f]{7,40})?|'
    r'실행 근거 · 배포 [0-9]+ · 작업 (runner-[0-9a-f]{8}|-) · 커밋 [0-9a-f]{7,40})$'
)
JOB_FIELDS = 'job_id,instruction,instruction_hash,project,status,phase,commit_hash,created_at,completed_at'
ARCHIVED_JOB_FIELDS = """job_id,project,status,created_at,row_data->>'instruction' AS instruction,
    row_data->>'instruction_hash' AS instruction_hash,row_data->>'phase' AS phase,
    row_data->>'commit_hash' AS commit_hash,(row_data->>'completed_at')::timestamptz AS completed_at"""
CARD_FAILURES = {'error', 'review_failed', 'failed', 'rolling_back', 'rolled_back', 'rollback'}
CARD_CANCELLATIONS = {'rejected', 'rejected_done', 'cancelled'}
COMPLETED_JOB_STATES = ('done', 'push_only_by_directive')
VERIFY_ONLY = re.compile(r'^[ \t]*VERIFY_ONLY[ \t]*:[ \t]*true[ \t\r]*$', re.IGNORECASE | re.MULTILINE)
DEPLOY_REQUEST = re.compile(
    r'^[ \t]*(?:DEPLOY(?:_ONLY)?[ \t]*:[ \t]*true[ \t\r]*$|'
    r'DEPLOY_POLICY[ \t]*:[ \t]*(?:bluegreen|deploy)\b)',
    re.IGNORECASE | re.MULTILINE,
)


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
    if state in COMPLETED_JOB_STATES:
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


def _save_plan(old, *, title, status, source, metadata, now, heartbeat=False,
               preserve_terminal=False, preserve_manual_terminal=False, scanned_card=None):
    merged = _normalize_metadata(old.get('metadata') if old else {})
    if (source == 'approved_card' and old and old['status'] == 'completed'
            and merged.get('manual_override') is True):
        return None
    if (preserve_terminal and old and old['status'] in ('completed', 'skipped', 'failed')
            and (scanned_card is None or merged.get('updated_from') == 'todo_write'
                 or any(old[key] != scanned_card[key] for key in ('status', 'updated_at', 'metadata', 'title')))):
        return None
    if (old and scanned_card and scanned_card['status'] in ('completed', 'skipped', 'failed')
            and old['status'] != scanned_card['status']):
        return None
    # Runner callers enable this only while the job is inactive; inspect the locked row
    # before merging runner metadata or appending a status-change audit.
    if (preserve_manual_terminal and old and old['status'] in ('completed', 'skipped', 'failed')
            and merged.get('updated_from') == 'todo_write'):
        return None
    if scanned_card is not None and 'approval_runner_id' not in metadata:
        scanned_anchor = _normalize_metadata(scanned_card['metadata']).get('approval_runner_id')
        if scanned_anchor and merged.get('approval_runner_id') == scanned_anchor:
            merged.pop('approval_runner_id')
    merged.update(metadata)
    if old and old['status'] != status:
        merged = _append_audit(merged, action='status_change', source='runner_todo_sync',
                               detail={'from': old['status'], 'to': status, 'reason': merged.get('reason', '')})
    if (old and old['title'] == title and old['status'] == status
            and merged == _normalize_metadata(old['metadata'])
            and not (heartbeat and now - old['updated_at'] >= timedelta(minutes=30))):
        return None
    return merged


async def _prefetch_todos(conn, key, values):
    if not values:
        return {}
    rows = await conn.fetch(
        "SELECT * FROM chat_todo_items WHERE metadata->>$1 = ANY($2::text[]) ORDER BY created_at",
        key, sorted(values))
    result = {}
    for row in rows:
        value = _normalize_metadata(row['metadata']).get(key)
        result.setdefault((str(row['session_id']), value), row)
    return result


async def _save(conn, *, session_id, key, value, title, status, source, metadata, now, heartbeat=False,
                preserve_terminal=False, preserve_manual_terminal=False, scanned_card=None, prefetched=None):
    options = dict(title=title, status=status, source=source, metadata=metadata, now=now,
                   heartbeat=heartbeat, preserve_terminal=preserve_terminal,
                   preserve_manual_terminal=preserve_manual_terminal, scanned_card=scanned_card)
    if prefetched is not None:
        old = prefetched.get((str(session_id), value))
        if old and _save_plan(dict(old), **options) is None:
            return
    row = await conn.fetchrow(
        "SELECT * FROM chat_todo_items WHERE session_id=$1 AND metadata->>$2=$3 ORDER BY created_at LIMIT 1 FOR UPDATE",
        uuid.UUID(str(session_id)), key, value)
    old = dict(row) if row else None
    merged = _save_plan(old, **options)
    if merged is None:
        return
    if not old:
        await conn.execute(
            "INSERT INTO chat_todo_items(session_id,title,status,source,metadata,completed_at) VALUES($1,$2,$3,$4,$5::jsonb,"
            "CASE WHEN $3::varchar IN ('completed','skipped','failed') THEN NOW() ELSE NULL END)",
            uuid.UUID(str(session_id)), title, status, source, json.dumps(merged, ensure_ascii=False))
        return
    await conn.execute(
        "UPDATE chat_todo_items SET title=$2,status=$3,metadata=$4::jsonb,updated_at=NOW(), "
        "completed_at=CASE WHEN $3::varchar IN ('completed','skipped','failed') "
        "THEN CASE WHEN source='approved_card' AND $3<>status THEN NOW() "
        "ELSE COALESCE(completed_at,NOW()) END ELSE NULL END WHERE id=$1",
        old['id'], title, status, json.dumps(merged, ensure_ascii=False))


def _eligible_card_reference(instruction, card_ref, historical_ref, *, historical):
    """Match card references outside quoted lists and reproduction sections."""
    declaration = re.compile(
        r'^[ \t]*(APPROVAL_CARD|APPROVAL_CARD_ID|APPROVAL|CEO_APPROVAL|DEPLOY_POLICY|'
        r'DEPLOY_POLICY_REASON|CARD_ID)[ \t]*:', re.IGNORECASE)
    card_label = re.compile(r'카드[ \t]*(?:ID[ \t]*)?[:#]?[ \t]*\(?[ \t]*$', re.IGNORECASE)
    hex_token = re.compile(r'(?<![\w-])[0-9a-f]{8}(?![\w-])', re.IGNORECASE)
    separator = re.compile(r'[·,/\s]+')
    in_reproduction = False
    for line in instruction.splitlines():
        if not line.strip():
            in_reproduction = False
            continue
        key = declaration.match(line)
        reproduction_line = line.lstrip(' \t-*').startswith(('재현', '원인', '증상'))
        if reproduction_line and line.rstrip().endswith(':'):
            in_reproduction = True
        if not key and (in_reproduction or reproduction_line):
            continue

        # Only consecutive runs count; unrelated hex tokens elsewhere do not.
        list_spans = []
        tokens = list(hex_token.finditer(line))
        start = 0
        for index in range(1, len(tokens) + 1):
            if index < len(tokens) and separator.fullmatch(line[tokens[index - 1].end():tokens[index].start()]):
                continue
            if index - start >= 3:
                list_spans.append((tokens[start].start(), tokens[index - 1].end()))
            start = index

        old_refs = list(card_ref.finditer(line))
        for match in historical_ref.finditer(line):
            if not (key and key.group(1).upper() == 'APPROVAL_CARD') and any(
                    start <= match.start() and match.end() <= end for start, end in list_spans):
                continue
            if (key or historical or ('승인' in line and card_label.search(line[:match.start()]))
                    or any(ref.start() <= match.start() and ref.end() == match.end() for ref in old_refs)):
                return True
    return False


async def _card_successor(conn, session_id, permission, ids, evidence_end, *, historical_job=None,
                          allow_card_ref=True, now=None, started_ids=()):
    """Find the latest eligible attempt for each explicitly linked approval target."""
    card_id = re.escape(permission['id'])
    if permission['unique_prefix']:
        card_id += '|' + re.escape(permission['id'][:8])
    card_ref = re.compile(rf'(?:승인[ \t]*카드(?:[ \t]+ID)?|\bAPPROVAL_CARD_ID)[ \t]*[:#]?[ \t]*\(?(?:{card_id})(?![\w-])',
                          re.IGNORECASE)
    historical_ref = re.compile(rf'(?<![\w-])(?:{card_id})(?![\w-])', re.IGNORECASE)
    if not isinstance(historical_job, str) or not RUNNER_ID.fullmatch(historical_job):
        historical_job = None
    decided_at = permission['decided_at']
    rows = list(await conn.fetch(
        f"SELECT {JOB_FIELDS} FROM pipeline_jobs WHERE chat_session_id=$1 AND tenant_id=$2::uuid "
        "AND created_at >= $3 AND created_at < $4 ORDER BY created_at,job_id",
        str(session_id), permission['tenant_id'], decided_at, evidence_end))
    if historical_job and not any(row['job_id'] == historical_job for row in rows):
        rows.extend(row for row in await _jobs_by_ids(conn, session_id, permission['tenant_id'], {historical_job})
                    if decided_at <= row['created_at'] < evidence_end)
    if now and evidence_end < now:
        rows.extend(await _linked_card_jobs(conn, session_id, permission['tenant_id'], evidence_end, now))
    roots = {job_id: job_id for job_id in ids}
    started = set(started_ids)
    successors = {}
    historical_linked = not historical_job or historical_job in ids
    for row in sorted(rows, key=_attempt_order):
        job_id = row['job_id']
        if job_id in roots or row['created_at'] <= decided_at:
            continue
        instruction = row['instruction'] or ''
        in_window = row['created_at'] < evidence_end
        targets = {roots[parent] for parent in LINK.findall(instruction)
                   if parent in roots and (in_window or parent in started)}
        if not targets and in_window and allow_card_ref and len(ids) <= 1 and (
            (ids and (card_ref.search(instruction) or
                      (job_id == historical_job and historical_ref.search(instruction))))
            or (not ids and _eligible_card_reference(instruction, card_ref, historical_ref,
                                                     historical=job_id == historical_job))
        ):
            targets = ids or {None}
        if len(targets) != 1:
            continue
        target, = targets
        roots[job_id] = target
        started.add(job_id)
        historical_linked |= job_id == historical_job
        if target not in successors or not _cancelled_job(row):
            successors[target] = dict(row)
    return successors if historical_linked else {}


def _cancelled_job(job):
    return job['status'] in CARD_CANCELLATIONS or job['phase'] in CARD_CANCELLATIONS


def _handoff_tool(scope):
    scope = _normalize_metadata(scope)
    tool = scope.get('policy_tool_raw')
    execution = _normalize_metadata(scope.get('approval_execution'))
    if not isinstance(tool, str) or execution.get('direct_allowed'):
        return None
    if tool == 'pipeline_runner_submit' and (scope.get('handoff_pipeline_target') or scope.get('exec_tool') == tool):
        return tool
    return tool if tool not in _DIRECT_TOOLS else None


def _attempt_order(job):
    return job['created_at'], job['job_id']


async def _linked_card_jobs(conn, session_id, tenant_id, start, now, *, project=None):
    """Read live and archived links within the approval scope."""
    rows = await conn.fetch(f"""
        SELECT {JOB_FIELDS} FROM pipeline_jobs
        WHERE chat_session_id=$1 AND tenant_id=$2::uuid AND created_at >= $3 AND created_at < $4
          AND ($5::text IS NULL OR project=$5) AND instruction ~ 'RETRY_OF_LINK|REWORK_OF'
    """, str(session_id), tenant_id, start, now, project)
    jobs = {row['job_id']: row for row in rows}
    if await conn.fetchval("SELECT to_regclass('public.pipeline_jobs_archive') IS NOT NULL"):
        for row in await conn.fetch(f"""
            SELECT {ARCHIVED_JOB_FIELDS} FROM pipeline_jobs_archive
            WHERE row_data->>'chat_session_id'=$1 AND row_data->>'tenant_id'=$2
              AND created_at >= $3 AND created_at < $4 AND ($5::text IS NULL OR project=$5)
              AND row_data->>'instruction' ~ 'RETRY_OF_LINK|REWORK_OF'
        """, str(session_id), tenant_id, start, now, project):
            jobs.setdefault(row['job_id'], row)
    return list(jobs.values())


async def _latest_linked_attempt(conn, session_id, tenant_id, root, now):
    project = root['project']
    if not project:
        return root
    children = {}
    for row in await _linked_card_jobs(conn, session_id, tenant_id, root['created_at'], now, project=project):
        for parent in set(LINK.findall(row['instruction'] or '')):
            children.setdefault(parent, []).append(row)
    attempts = {root['job_id']: (root, 0)}
    pending = deque([root['job_id']])
    while pending:
        parent = pending.popleft()
        depth = attempts[parent][1] + 1
        for row in children.get(parent, ()):
            job_id = row['job_id']
            if job_id not in attempts:
                attempts[job_id] = row, depth
                pending.append(job_id)
    # A linked retry takes precedence over its parent when their timestamps tie.
    job, _ = max(attempts.values(),
                 key=lambda entry: (not _cancelled_job(entry[0]), entry[0]['created_at'], entry[1], entry[0]['job_id']))
    return job


async def _deploy_outcome(conn, session_id, tenant_id, job_id, sha, start, end, *, runner_bound=False, project='AADS'):
    if not (job_id or sha) or (runner_bound and not (job_id and sha)):
        return None
    rows = await conn.fetch("""
        SELECT DISTINCT ON (d.component) d.id, d.runner_job_id, d.release_sha, d.status, d.phase,
               d.image_digest, d.standby_digest,
               d.component, d.deploy_type
        FROM deploy_runs d
        WHERE (d.chat_session_id=$1::uuid OR ($7::boolean AND d.chat_session_id IS NULL))
          AND (d.created_at > $2 OR ($7 AND d.created_at=$2)) AND d.created_at < $3
          AND d.project=$8 AND d.target_env='production'
          AND ($7 OR (d.component='api' AND d.deploy_type='api_bluegreen'))
          AND ($4::text IS NULL OR d.runner_job_id=$4)
          AND ($5::text IS NULL OR d.release_sha=$5)
          AND NOT EXISTS (
              SELECT 1 FROM pipeline_jobs j WHERE j.job_id=d.runner_job_id
                AND (j.tenant_id <> $6::uuid OR j.chat_session_id IS DISTINCT FROM $1::uuid::text)
          )
        ORDER BY d.component,d.created_at DESC,d.id DESC
    """, session_id, start, end, job_id, sha, tenant_id, runner_bound, project)
    outcomes = [_deploy_run_outcome(project, row) for row in rows]
    for status in ('failed', 'in_progress', 'skipped'):
        if outcome := next((outcome for outcome in outcomes if outcome[0] == status), None):
            return outcome
    if outcomes:
        return 'completed', ' / '.join(reason for _, reason in outcomes)
    return None


def _deploy_run_outcome(project, row):
    ref = f"배포 {row['id']} · 작업 {row['runner_job_id'] or '-'} · 커밋 {row['release_sha']}"
    if row['status'] in CARD_FAILURES | {'blocked'} or row['phase'] in CARD_FAILURES:
        return 'failed', f"실행 실패 · {ref} · {row['status']}/{row['phase']}"
    if row['status'] == 'cancelled':
        return 'skipped', f'배포 취소 · {ref}'
    # API and dashboard blue/green require the digest-backed certificate.
    # The unified component worker records its final certificate after health passes.
    component, deploy_type = row['component'], row['deploy_type']
    if project == 'AADS' and component in ('api', 'dashboard'):
        allowed_types = ('api_bluegreen',) if component == 'api' else ('bluegreen', 'dashboard_bluegreen')
        certified = deploy_type in allowed_types and is_certified_deploy_row(row)
    else:
        target = get_execution_target(project, component)
        certified = (target and target.deploy_type == deploy_type
                     and row['status'] == 'success' and row['phase'] == 'release_certified')
    if certified:
        return 'completed', f'실행 확인 · {ref} · 릴리스 인증'
    return 'in_progress', f"검증 대기 · {ref} · {row['status']}/{row['phase']}"


async def _included_in_certified_deploy(conn, job, sha, now):
    try:
        async with conn.transaction():
            rows = await conn.fetch("""
                SELECT d.id, d.status, d.phase, d.image_digest, d.standby_digest,
                       d.release_sha AS deploy_release_sha,
                       p.task_sha, p.release_sha, p.relationship
                FROM deploy_runs d
                LEFT JOIN deploy_release_provenance p
                  ON p.deploy_run_id = d.id AND p.project = d.project AND p.task_sha = $1
                 AND (p.release_sha = d.release_sha OR
                      (length(d.release_sha) >= 12 AND d.release_sha ~ '^[0-9a-fA-F]+$'
                       AND p.release_sha LIKE d.release_sha || '%'))
                WHERE d.project = $2 AND d.target_env = 'production'
                  AND d.created_at > $3 AND d.created_at < $4
                  AND (p.task_sha IS NOT NULL OR d.release_sha = $1)
                ORDER BY d.created_at DESC, d.id DESC
            """, sha, job['project'], job['created_at'], now)
            deploys, provenance = [], []
            for row in rows:
                row = dict(row)
                deploys.append(row)
                if row['task_sha']:
                    provenance.append({'deploy_run_id': row['id'], 'task_sha': row['task_sha'],
                                       'release_sha': row['release_sha'], 'relationship': row['relationship']})
                elif normalize_full_sha(row['deploy_release_sha']) == sha:
                    provenance.append({'deploy_run_id': row['id'], 'task_sha': sha,
                                       'release_sha': sha, 'relationship': 'exact'})
            evidence = build_evidence_index(provenance, deploys).get(sha)
            if evidence:
                return 'completed', f"실행 확인 · 작업 {job['job_id']} · 커밋 {sha} · 배포 {evidence['deploy_run_id']} · 릴리스 인증"
    except Exception:
        logger.warning('runner_todo_deploy_evidence_failed', exc_info=True)
    return None


async def _job_outcome(conn, session_id, tenant_id, job, now, *, push_only, verify_only=False):
    job_id, status, phase = job['job_id'], job['status'], job['phase']
    sha = normalize_full_sha(job.get('commit_hash'))
    ref = f'작업 {job_id}' + (f' · 커밋 {sha}' if sha else '')
    if status in CARD_FAILURES or phase in CARD_FAILURES:
        return 'failed', f'실행 실패 · {ref} · {status}/{phase}'
    if _cancelled_job(job):
        return 'skipped', f'작업 종료 · {ref} · {status}/{phase}'
    if status == 'done':
        if phase == 'verify_only_passed' and verify_only:
            return 'completed', f'실행 확인 · {ref} · 검증 통과'
        if phase == 'push_only_by_directive' and push_only and sha and push_only_instruction(job['instruction'] or ''):
            return 'completed', f'실행 확인 · {ref} · 푸시 검증'
        if phase == 'push_only_by_directive' and not push_only and job.get('project') and sha:
            if deploy := await _included_in_certified_deploy(conn, job, sha, now):
                return deploy
    if not push_only and job.get('project') and sha and phase != 'push_only_by_directive':
        deploy = await _deploy_outcome(conn, session_id, tenant_id, job_id, sha, job['created_at'], now,
                                       runner_bound=True, project=job['project'])
        if deploy and (deploy[0] != 'completed' or (status == 'done' and phase in ('done', 'completed', 'deploy_already_present'))):
            return deploy
    return 'in_progress', f'검증 대기 · {ref} · {status}/{phase}'


def _submitted_instruction(job):
    stored = job['instruction'] or ''
    original, separator, _ = stored.partition('\n\n' + RDOC_BLOCK_MARKER)
    if separator and with_rdoc_block(original, job['job_id']) == stored:
        return original
    return stored.rstrip('\n')


async def _handoff_evidence(conn, session_id, tenant_id, tool, scope, decided_at, evidence_end, now, *, known_job=None):
    if tool == 'db_safe_write':
        fingerprint = scope.get('db_write_fingerprint')
        if not isinstance(fingerprint, str) or not fingerprint:
            return None
        evidence = await conn.fetchrow("""
            SELECT c.id::text AS id, c.status FROM llmops_tool_calls c
            JOIN llmops_traces t ON c.trace_id=t.id::text
            WHERE t.session_id=$1::uuid AND c.created_at > $2 AND c.created_at < $3
              AND c.tool_name='db_safe_write'
              AND ((c.status='success' AND c.metadata->>'confirmed_db_write'=$4)
                   OR (c.status='error' AND c.metadata->>'failed_db_write'=$4))
            ORDER BY c.created_at DESC,c.id DESC LIMIT 1
        """, session_id, decided_at, evidence_end, fingerprint)
        if evidence:
            ref = f"db_safe_write 감사 {evidence['id']} · 지문 {fingerprint}"
            return ('failed', f'실행 실패 · {ref}') if evidence['status'] == 'error' else ('completed', f'실행 근거 · {ref}')
        return None

    if tool == 'deploy_safe':
        target = _normalize_metadata(scope.get('handoff_deploy_target'))
        job_id, raw_sha = target.get('job_id'), target.get('commit')
        sha = normalize_full_sha(raw_sha)
        if ((job_id is not None and not RUNNER_ID.fullmatch(str(job_id)))
                or (raw_sha is not None and not sha)):
            return None
        return await _deploy_outcome(conn, session_id, tenant_id, job_id, sha, decided_at, evidence_end)

    target = _normalize_metadata(scope.get('handoff_pipeline_target'))
    if tool == 'pipeline_runner_submit' and not target and scope.get('exec_tool') == tool:
        target = _normalize_metadata(scope.get('exec_input'))
    project, instruction = target.get('project'), target.get('instruction')
    fingerprint = target.get('instruction_fingerprint') if tool == 'pipeline_runner_submit' else None
    if not isinstance(project, str) or not (isinstance(instruction, str) or isinstance(fingerprint, str)):
        return None
    if tool != 'pipeline_runner_submit' and not re.search(rf'(?<!\w){re.escape(tool)}(?!\w)', instruction):
        return None
    rows = list(await conn.fetch(f"""
        SELECT {JOB_FIELDS} FROM pipeline_jobs
        WHERE chat_session_id=$1 AND tenant_id=$2::uuid AND created_at > $3 AND created_at < $4 AND project=$5
    """, str(session_id), tenant_id, decided_at, evidence_end, project))
    if tool == 'pipeline_runner_submit':
        if await conn.fetchval("SELECT to_regclass('public.pipeline_jobs_archive') IS NOT NULL"):
            rows.extend(await conn.fetch(f"""
                SELECT {ARCHIVED_JOB_FIELDS} FROM pipeline_jobs_archive
                WHERE row_data->>'chat_session_id'=$1 AND row_data->>'tenant_id'=$2
                  AND created_at > $3 AND created_at < $4 AND project=$5
            """, str(session_id), tenant_id, decided_at, evidence_end, project))
    elif known_job and not any(row['job_id'] == known_job for row in rows):
        archived = await _jobs_by_ids(conn, session_id, tenant_id, {known_job})
        rows.extend(job for job in archived if job['project'] == project and decided_at < job['created_at'] < evidence_end)
    # The runner can replace instruction_hash with the hash of the instruction including its R-DOC suffix.
    if isinstance(instruction, str):
        matches = [row for row in rows
                   if row['instruction'] in (instruction, with_rdoc_block(instruction, row['job_id']))]
    else:
        from app.services.next_step_proposals import _runner_instruction_fingerprint

        matches = [row for row in rows
                   if _runner_instruction_fingerprint(row['instruction'] or '') == fingerprint
                   or _runner_instruction_fingerprint(_submitted_instruction(row)) == fingerprint]
    if not matches:
        return None
    if tool == 'pipeline_runner_submit':
        roots = sorted(matches, key=_attempt_order)
        root = attempt = roots[0]
        for candidate in roots:
            linked = await _latest_linked_attempt(conn, session_id, tenant_id, candidate, now)
            if not _cancelled_job(linked):
                root, attempt = candidate, linked
                break
    else:
        root = attempt = max(matches, key=lambda row: (not _cancelled_job(row), *_attempt_order(row)))
    if not isinstance(instruction, str):
        instruction = _submitted_instruction(root)
    return await _job_outcome(conn, session_id, tenant_id, attempt, now,
                              push_only=push_only_instruction(instruction) and not DEPLOY_REQUEST.search(instruction),
                              verify_only=bool(VERIFY_ONLY.search(instruction) and not DEPLOY_REQUEST.search(instruction)))


async def _approval_card(conn, session_id, card_id, now):
    return await conn.fetchrow("""
        SELECT a.id::text, a.tenant_id::text, a.action_summary, a.created_at,
               a.decision, a.decided_at, a.expires_at, a.approval_scope,
               NOT EXISTS (
                   SELECT 1 FROM agent_permission_requests n
                   WHERE n.tenant_id=a.tenant_id AND n.requested_by=a.requested_by
                     AND n.gate_source=a.gate_source AND n.id<>a.id
                     AND left(n.id::text,8)=left(a.id::text,8)
               ) AS unique_prefix,
               successor.id::text AS replacement, successor.created_at AS replacement_at
        FROM agent_permission_requests a
        JOIN chat_sessions s ON s.id=$2::uuid AND a.requested_by=s.id::text AND a.tenant_id=s.tenant_id
        LEFT JOIN LATERAL (
            SELECT n.id, n.created_at FROM agent_permission_requests n
            WHERE n.tenant_id=a.tenant_id AND n.requested_by=a.requested_by
              AND n.gate_source=a.gate_source AND n.work_key=a.work_key AND n.work_key <> ''
              AND (n.created_at,n.id) > (a.created_at,a.id)
              AND n.created_at <= $3
            ORDER BY n.created_at,n.id LIMIT 1
        ) successor ON true
        WHERE a.id=$1::uuid AND a.gate_source='next_step'
    """, card_id, str(session_id), now)


async def _jobs_by_ids(conn, session_id, tenant_id, ids):
    if not ids:
        return []
    jobs = [dict(row) for row in await conn.fetch(
        f"SELECT {JOB_FIELDS} FROM pipeline_jobs "
        "WHERE chat_session_id=$1 AND job_id=ANY($2::text[]) AND tenant_id=$3::uuid",
        str(session_id), sorted(ids), tenant_id)]
    missing = ids - {job['job_id'] for job in jobs}
    if missing and await conn.fetchval("SELECT to_regclass('public.pipeline_jobs_archive') IS NOT NULL"):
        jobs.extend(dict(row) for row in await conn.fetch(f"""
            SELECT {ARCHIVED_JOB_FIELDS}
            FROM pipeline_jobs_archive WHERE job_id=ANY($1::text[])
              AND row_data->>'chat_session_id'=$2 AND row_data->>'tenant_id'=$3
        """, sorted(missing), str(session_id), tenant_id))
    return jobs


def _card_push_only(permission, scope):
    if DEPLOY_REQUEST.search(permission['action_summary']):
        return False
    runner_policy = _normalize_metadata(scope.get('runner_policy'))
    if runner_policy.get('deploy_policy') not in (None, '', 'push_only', 'none', 'block'):
        return False
    return (push_only_instruction(permission['action_summary'])
            or runner_policy.get('deploy_policy') == 'push_only'
            or (runner_policy.get('push_only') is True and not runner_policy.get('deploy_policy'))
            or _normalize_metadata(scope.get('runner_approval')).get('push_only') is True)


def _card_targets(text, scope):
    ids = set(RUNNER_ID.findall(text))
    target = _normalize_metadata(scope.get('target'))
    retry = target.get('kind') == 'runner_retry'
    runner_id = _normalize_metadata(scope.get('runner_approval')).get('job_id')
    if runner_id:
        ids = {runner_id} if RUNNER_ID.fullmatch(str(runner_id)) else set()
    elif retry and RUNNER_ID.fullmatch(str(target.get('id') or '')):
        ids.add(target['id'])
    return ids, retry


async def _legacy_card_outcome(conn, session_id, permission, scope, meta, evidence_end, now, *, historical_job=None):
    text = permission['action_summary']
    ids, retry = _card_targets(text, scope)
    tool = scope.get('policy_tool_raw')
    tenant_id = permission['tenant_id']
    push_only = _card_push_only(permission, scope)
    verify_only = bool(VERIFY_ONLY.search(text) and not DEPLOY_REQUEST.search(text))
    approve_job = tool == 'pipeline_runner_approve' and not retry
    saved_anchor = meta.get('approval_runner_id')
    anchor = saved_anchor or historical_job
    jobs = {}
    if not retry and tool != 'pipeline_runner_submit':
        decided_at = permission['decided_at']
        jobs = {job['job_id']: job for job in await _jobs_by_ids(conn, session_id, tenant_id, ids)
                if job['created_at'] < evidence_end
                and (job['created_at'] >= decided_at
                     or (approve_job and (job.get('completed_at') or decided_at) >= decided_at))}
    successors = await _card_successor(conn, session_id, permission, ids, evidence_end,
                                       historical_job=anchor, allow_card_ref=not approve_job,
                                       now=now, started_ids=jobs)
    if saved_anchor and not successors and (not isinstance(saved_anchor, str) or saved_anchor not in ids):
        meta.pop('approval_runner_id')
        meta.update(_append_audit(meta, action='anchor_revalidate', source='anchor_revalidate',
                                  detail={'runner_id': saved_anchor}))
        anchor = historical_job = None
        successors = await _card_successor(conn, session_id, permission, ids, evidence_end,
                                           allow_card_ref=not approve_job, now=now, started_ids=jobs)
    if historical_job and historical_job not in ids and not successors:
        jobs = {}
    for target_id, attempt in successors.items():
        original = jobs.get(target_id)
        if not _cancelled_job(attempt) or original is None or _cancelled_job(original):
            jobs[target_id] = attempt
    if successors and len(ids) <= 1:
        meta['approval_runner_id'] = anchor or next(iter(successors.values()))['job_id']
    outcomes = [await _job_outcome(conn, session_id, tenant_id, job, now,
                                   push_only=push_only, verify_only=verify_only)
                for job in jobs.values()]
    for status in ('failed', 'in_progress'):
        if result := next((outcome for outcome in outcomes if outcome[0] == status), None):
            return result
    if len(outcomes) == max(1, len(ids)):
        for outcome in outcomes:
            if outcome[0] == 'skipped':
                return outcome
        return 'completed', ' / '.join(reason for _, reason in sorted(outcomes))
    return None


async def _approval_covers_commit(conn, job_id, approved, final):
    """True when the final commit is the approved one, or the runner proved it is the same patch.

    A push rebases onto the latest main, so the SHA changes while the content does not. The runner
    records that proof as approval_inherited_same_patch_id. Anything without it stays unverified.
    """
    approved, final = normalize_full_sha(approved), normalize_full_sha(final)
    if approved == final:
        return True
    if not approved or not final:
        return False
    return bool(await conn.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM pipeline_runner_events
             WHERE job_id = $1 AND event_type = 'approval_inherited_same_patch_id'
               AND metadata->>'approved_sha' = $2 AND metadata->>'to' = $3
               AND COALESCE(metadata->>'patch_id', '') <> '')
    """, job_id, approved, final))


async def _direct_card_outcome(conn, session_id, permission, scope, now, *, evidence_end=None):
    receipt = _normalize_metadata(scope.get('approval_receipt'))
    execution = _normalize_metadata(scope.get('approval_execution'))
    if execution.get('status') == 'failed':
        return 'failed', execution.get('error_message') or '승인 카드 실행 실패'
    if execution.get('status') != 'done':
        return None
    tool = scope.get('exec_tool')
    if tool == 'canonical_document_register':
        if receipt.get('document_key') and receipt.get('revision_id'):
            return 'completed', evidence_reason(receipt)
        return None
    job_id = receipt.get('job_id')
    if tool not in _DIRECT_TOOLS or not RUNNER_ID.fullmatch(str(job_id or '')):
        return None
    tenant_id = permission['tenant_id']
    jobs = await _jobs_by_ids(conn, session_id, tenant_id, {job_id})
    if jobs and jobs[0]['created_at'] < (evidence_end or now):
        # The receipt binds the exact job via the transaction that submitted or approved it.
        # Direct runner tools are enabled only for push-only grants.
        job = jobs[0]
        inputs = _normalize_metadata(scope.get('exec_input'))
        instruction = job['instruction'] or ''
        if tool == 'pipeline_runner_submit':
            # The submission deduper can also reuse by title or TASK_ID. Only the
            # approved instruction fingerprint can certify the reused execution.
            from app.api.pipeline_runner import _compute_instruction_hash

            instruction = inputs.get('instruction')
            if not (isinstance(instruction, str) and inputs.get('project') == job['project']
                    and (job['instruction'] in (instruction, with_rdoc_block(instruction, job_id))
                         or job.get('instruction_hash') ==
                         _compute_instruction_hash(job['project'], instruction))):
                return 'in_progress', f'검증 대기 · 작업 {job_id} · 승인 지문 불일치'
        elif inputs.get('job_id') != job_id or inputs.get('action') != 'approve':
            return 'in_progress', f'검증 대기 · 작업 {job_id} · 승인 대상 불일치'
        attempt = await _latest_linked_attempt(conn, session_id, tenant_id, job, now)
        verify_only = bool(VERIFY_ONLY.search(instruction) and not DEPLOY_REQUEST.search(instruction))
        outcome = await _job_outcome(conn, session_id, tenant_id, attempt, now, push_only=True, verify_only=verify_only)
        if (outcome[0] == 'completed' and tool == 'pipeline_runner_approve'
                and attempt['job_id'] == job_id
                and not await _approval_covers_commit(conn, job_id, receipt.get('commit'), job.get('commit_hash'))):
            return 'in_progress', f'검증 대기 · 작업 {job_id} · 승인 커밋 불일치'
        return outcome
    return None


async def _handoff_outcome(conn, card, meta, now):
    session_id = uuid.UUID(str(card['session_id']))
    row = await _approval_card(conn, session_id, meta['card_id'], now)
    if not row:
        return None
    scope = _normalize_metadata(row['approval_scope'])
    execution = _normalize_metadata(scope.get('approval_execution'))
    saved_anchor = meta.get('approval_runner_id')
    decided_at, expires_at = row['decided_at'], row['expires_at']
    evidence_end = min(end for end in (now, expires_at, row['replacement_at']) if end is not None)
    if row['decision'] == 'approved' and decided_at:
        outcome = None
        if execution.get('direct_allowed'):
            outcome = await _direct_card_outcome(conn, session_id, row, scope, now, evidence_end=evidence_end)
        elif decided_at < evidence_end:
            match = RUNNER_ID.search(str(meta.get('reason') or ''))
            if tool := _handoff_tool(scope):
                outcome = await _handoff_evidence(conn, session_id, row['tenant_id'], tool, scope,
                                                  decided_at, evidence_end, now,
                                                  known_job=match.group() if match else None)
            elif scope.get('policy_tool_raw') != 'canonical_document_register':
                historical_job = match.group() if match and card['status'] in ('completed', 'skipped', 'failed') else None
                outcome = await _legacy_card_outcome(conn, session_id, row, scope, meta, evidence_end, now,
                                                     historical_job=historical_job)
        if outcome:
            return outcome
    if (card['status'] in ('completed', 'skipped', 'failed')
            and (not saved_anchor or 'approval_runner_id' in meta)):
        return None
    if row['replacement']:
        return 'skipped', f"새 카드로 대체됨: {row['replacement']}"
    if row['decision'] == 'expired' or (expires_at and expires_at <= now):
        return 'skipped', '승인 카드 만료'
    return None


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
            permission = await _approval_card(conn, session_id, str(row['id']), now)
            if not permission or permission['decision'] != 'approved' or not permission['decided_at']:
                continue
            text = permission['action_summary']
            decided_at = permission['decided_at']
            old = await conn.fetchrow(
                "SELECT * FROM chat_todo_items WHERE session_id=$1 AND metadata->>'card_id'=$2 LIMIT 1",
                uuid.UUID(str(session_id)), str(row['id']))
            successor = None
            scope = _normalize_metadata(permission['approval_scope'])
            ids, retry = _card_targets(text, scope)
            if not _handoff_tool(scope) and scope.get('policy_tool_raw') != 'canonical_document_register':
                evidence_end = min(end for end in (now, permission['expires_at'], permission['replacement_at']) if end is not None)
                anchor = _normalize_metadata(old['metadata']).get('approval_runner_id') if old else None
                attempts = await _card_successor(
                    conn, session_id, permission, ids, evidence_end, historical_job=anchor,
                    allow_card_ref=scope.get('policy_tool_raw') != 'pipeline_runner_approve' or retry)
                job = next(iter(attempts.values()), None) if len(ids) <= 1 else None
                if (job and job['status'] not in CARD_CANCELLATIONS | CARD_FAILURES
                        and job['phase'] not in CARD_CANCELLATIONS | CARD_FAILURES):
                    successor = job['job_id']
            if successor:
                row['already_submitted_job_id'] = successor
            if old:
                continue
            card_meta = {'card_id': str(row['id']), 'kind': 'approved_card',
                         'runner_ids': sorted(ids), 'decided_at': decided_at.isoformat(),
                         'card_title': title_of(text, limit=60),
                         'reason': f'이미 제출됨: {successor} — 중복 제출 금지' if successor else ''}
            if successor:
                card_meta['approval_runner_id'] = successor
            priority = todo_priority(text)
            if priority:
                card_meta['priority'] = priority
            status = 'in_progress' if successor else 'pending'
            label = '제출됨·검증 대기' if successor else '승인됨·미제출'
            await _save(conn, session_id=session_id, key='card_id', value=str(row['id']),
                        title=f'[{label}] {title_of(text, limit=60)}',
                        status=status, source='approved_card', now=now,
                        metadata=card_meta)


async def finish_direct_approval_todo(conn, session_id, row, *, receipt=None, failure=None):
    """Write the direct execution outcome in the caller's transaction."""
    await _lock(conn)
    now = datetime.now(timezone.utc)
    text = str(row['action_summary'])
    title = title_of(text, limit=60)
    receipt = receipt or {}
    if failure:
        label, status, reason = '실패', 'failed', failure
    elif receipt.get('job_id'):
        label, status = '제출됨·검증 대기', 'in_progress'
        reason = f"검증 대기 · 작업 {receipt['job_id']}"
    elif receipt.get('document_key') and receipt.get('revision_id'):
        label, status, reason = '완료', 'completed', evidence_reason(receipt)
    else:
        label, status, reason = '승인됨·미제출', 'pending', ''
    metadata = {'card_id': str(row['id']), 'kind': 'approved_card',
                'runner_ids': sorted(set(RUNNER_ID.findall(text))), 'card_title': title,
                'decided_at': (row.get('decided_at') or now).isoformat(),
                'reason': reason}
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
                JOIN chat_sessions s ON s.id::text=j.chat_session_id AND s.tenant_id=j.tenant_id
                CROSS JOIN LATERAL regexp_matches(j.instruction,
                    '^\s*(?:RETRY_OF_LINK|REWORK_OF|AUTO_REWORK_OF)\s*:\s*(runner-[0-9a-f]{8})(?![[:alnum:]_])', 'gn') AS m(parts)
                WHERE j.chat_session_id = ANY($1::text[])
            ), task_candidates AS (
                SELECT j.job_id, j.chat_session_id, j.status, j.phase, j.created_at,
                       regexp_replace(substring(j.instruction from
                           '(?n)^[ \t]*TASK_ID[ \t]*:[ \t]*([^\s]+)[ \t]*\r?$'), '-R[0-9]+$', '') AS base_task_id
                FROM pipeline_jobs j
                JOIN chat_sessions s ON s.id::text=j.chat_session_id AND s.tenant_id=j.tenant_id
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

    ids, keys = [], []
    for row in rows:
        if row['source'] != 'policy_broadcast':
            continue
        meta = _normalize_metadata(row['metadata'])
        entry_id = meta.get('handover_entry_id')
        if entry_id is None:
            entry_id = meta.get('entry_id')
        if entry_id is not None:
            try:
                parsed = uuid.UUID(str(entry_id))
            except (ValueError, TypeError, AttributeError):
                continue
            # The previous text comparison matched only canonical UUID strings.
            if str(parsed) == str(entry_id):
                ids.append((row['id'], parsed))
        else:
            key = meta.get('handover_entry_key')
            if key is None:
                key = meta.get('entry_key')
            if key is not None:
                keys.append((row['id'], str(key)))

    handovers = []
    for candidates, cast, column in ((ids, 'uuid', 'id'), (keys, 'text', 'entry_key')):
        if not candidates:
            continue
        handovers.extend(await conn.fetch(f"""
            SELECT refs.todo_id, h.status, h.project_key, w.name, w.settings
            FROM unnest($1::uuid[], $2::{cast}[]) AS refs(todo_id, entry_ref)
            JOIN chat_todo_items t ON t.id=refs.todo_id
            JOIN chat_sessions s ON s.id=t.session_id
            JOIN chat_workspaces w ON w.id=s.workspace_id AND w.tenant_id=s.tenant_id
            JOIN project_handover_entries h ON h.tenant_id=s.tenant_id
              AND h.{column}=refs.entry_ref
        """, [item[0] for item in candidates], [item[1] for item in candidates]))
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
    global _lock_busy_count
    from app.services.session_auto_approve_policy import sweep_spent_policies

    async def sweep():
        async with get_pool().acquire() as conn:
            async with conn.transaction():
                await sweep_spent_policies(conn)

    try:
        await asyncio.wait_for(sweep(), timeout=3)
    except Exception:
        logger.warning('auto_approve_expiry_sweep_failed', exc_info=True)
    if not enabled():
        return {'enabled': False}
    now = datetime.now(timezone.utc)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            if not await _lock(conn, wait=False):
                _lock_busy_count += 1
                log = logger.error if _lock_busy_count >= 5 else logger.warning
                log('runner_todo_sync_lock_busy consecutive=%d', _lock_busy_count)
                return {'enabled': True, 'skipped': 'lock_busy'}
            _lock_busy_count = 0
            try:
                async with conn.transaction():
                    await _expire_stale_todos(conn, now)
            except Exception:
                logger.warning('runner_todo_expiry_failed', exc_info=True)
            jobs = [dict(r) for r in await conn.fetch(
                "SELECT j.job_id,j.chat_session_id,j.instruction,j.status,j.phase,j.updated_at,j.created_at "
                "FROM pipeline_jobs j JOIN chat_sessions s ON s.id::text=j.chat_session_id AND s.tenant_id=j.tenant_id "
                "WHERE j.status=ANY($1::text[]) OR j.updated_at >= $2",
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
            job_todos = await _prefetch_todos(conn, 'runner_job_id', {j['job_id'] for j in jobs})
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
                            metadata=job_meta, preserve_manual_terminal=job['status'] not in ACTIVE,
                            prefetched=job_todos)
            cards = await conn.fetch("""
                SELECT * FROM chat_todo_items WHERE source='approved_card' AND (
                    status IN ('pending','in_progress') OR (
                        metadata->>'updated_from' IS DISTINCT FROM 'todo_write' AND (
                            (status='completed' AND metadata->>'reason' ~ $1)
                            OR (status='skipped' AND (metadata->>'reason' LIKE '이미 제출됨: % — 중복 제출 금지'
                                                     OR metadata->>'reason' LIKE '작업 종료 · %'
                                                     OR metadata->>'reason' LIKE '배포 취소 · %'))
                            OR (status='failed' AND metadata->>'reason' LIKE '실행 실패 · %')
                        )
                    )
                )
            """, SUBMISSION_CLOSURE)
            card_todos = await _prefetch_todos(
                conn, 'card_id', {value for c in cards
                                  if (value := _normalize_metadata(c['metadata']).get('card_id'))})
            for card in cards:
                meta = _normalize_metadata(card['metadata'])
                saved_anchor = meta.get('approval_runner_id')
                try:
                    uuid.UUID(meta['card_id'])
                    decided_at = datetime.fromisoformat(meta['decided_at'])
                    if decided_at.tzinfo is None:
                        continue
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
                outcome = await _handoff_outcome(conn, card, meta, now)
                anchor_removed = saved_anchor and 'approval_runner_id' not in meta
                if (outcome and card['status'] == 'completed'
                        and (not saved_anchor or meta.get('approval_runner_id') == saved_anchor)
                        and str(meta.get('reason') or '').startswith('실행 근거 · ')
                        and outcome[0] == 'in_progress'
                        and re.fullmatch(r'검증 대기 · 작업 runner-[0-9a-f]{8}( · 커밋 [0-9a-f]{40})?'
                                         r' · done/(done|completed|deploy_already_present)', outcome[1])):
                    # Historical execution evidence is inconclusive if only the certificate is missing.
                    continue
                if outcome:
                    status, meta['reason'] = outcome
                    label = {'completed': '완료', 'skipped': '건너뜀', 'failed': '실패',
                             'in_progress': '실행·검증 대기'}[status]
                elif card['status'] == 'pending' or anchor_removed:
                    status = 'pending'
                    label = '승인됨·미제출 2h+' if now - decided_at >= timedelta(hours=2) else '승인됨·미제출'
                    if anchor_removed:
                        meta['reason'] = ''
                else:
                    continue
                await _save(conn, session_id=card['session_id'], key='card_id', value=meta['card_id'],
                            title=f"[{label}] {meta.get('card_title') or card['title']}", status=status,
                            source='approved_card', metadata=meta, now=now, preserve_terminal=True, scanned_card=card,
                            prefetched=card_todos)
    return {'enabled': True, 'jobs': len(jobs), 'cards': len(cards)}
