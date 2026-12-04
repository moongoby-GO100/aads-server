"""승인해도 실행할 수 없거나 이미 처리된 대기 카드를 회수한다."""
from __future__ import annotations

import json
import logging
import re
from uuid import UUID

logger = logging.getLogger(__name__)
_RUNNER_JOB_ID = re.compile(r'\brunner-[0-9a-f]{8}\b', re.ASCII)
PENDING_CARD_COLUMNS = """id, tenant_id, decision, created_at, approval_scope,
                          gate_source, risk_level, tier, action_type, work_key, action_summary"""


def extract_target(title=None, detail=None, tool_input=None, *, proposal_key=None,
                   document_id=None, gate_source=None):
    """자유 본문 언급은 대상이 아니다. 추출 실패는 카드 생성을 막지 않는다."""
    try:
        title, detail, tool_input = (str(v) for v in (title, detail, tool_input))
        if str(gate_source) not in ('next_step', 'document'):
            return None
        text = title + '\n' + detail
        ids = set(re.findall(
            r'(?m)^\s*(?:실패한 job id|RETRY_OF_LINK):[ \t]*(runner-[0-9a-f]{8})\b', text))
        if len(ids) > 1:
            return None
        if ids:
            return {'kind': 'runner_retry', 'id': ids.pop()}
        if document_id is not None:
            return {'kind': 'document', 'id': str(document_id)}
        if proposal_key is not None and not str(proposal_key).startswith('release:'):
            return {'kind': 'proposal_key', 'id': str(proposal_key)}
    except Exception:
        return None
    return None


async def _targeted_candidate(conn, row, tenant_id, target):
    kind, value = target.get('kind'), target.get('id')
    if not isinstance(value, str) or not value:
        return None, None
    reason = None
    if kind == 'runner_retry' and re.fullmatch(r'runner-[0-9a-f]{8}', value):
        job = await conn.fetchrow(
            r"""SELECT job_id FROM pipeline_jobs
                WHERE tenant_id=$1::uuid AND created_at > $2
                  AND status IN ('queued','running','done')
                  AND instruction ~ $3
                ORDER BY created_at DESC LIMIT 1""",
            tenant_id, row['created_at'],
            r'(?m)^\s*(REWORK_OF|RETRY_OF_LINK):[ \t]*' + value + r'\M')
        if job:
            reason = f"{job['job_id']} 가 이미 재작업 중/완료"
    elif kind == 'proposal_key':
        exists = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM agent_permission_requests
               WHERE tenant_id=$1::uuid AND id <> $2::uuid
                 AND (work_key=$3 OR approval_scope->'target'->>'id'=$3
                      AND approval_scope->'target'->>'kind'='proposal_key')
                 AND (created_at > $4 OR decision='approved'))""",
            tenant_id, row['id'], value, row['created_at'])
        if exists:
            reason = '같은 제안이 이미 처리됐거나 새 카드가 있음'
    elif kind == 'document':
        exists = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM project_document_events
               WHERE tenant_id=$1::uuid AND head_id=$2::uuid
                 AND action IN ('approved','archived'))""", tenant_id, value)
        if exists:
            reason = '문서 결정이 이미 내려짐'
    return (kind, reason) if reason else (None, None)


async def _goal_workflow_candidate(conn, row, tenant_id, scope):
    try:
        change_set_id = UUID(str(scope['change_set_id']))
        target_id = UUID(str(scope['target_id']))
        base_version = int(str(scope['base_version']))
    except (KeyError, ValueError):
        logger.warning('approval_card_withdraw_invalid_goal_scope id=%s tenant=%s', row['id'], tenant_id)
        return None, None
    target = await conn.fetchrow(
        """SELECT c.state, c.base_version, w.status, w.version
           FROM work_item_change_sets c
           JOIN work_items w ON w.id=c.target_id AND w.tenant_id=c.tenant_id
           WHERE c.tenant_id=$1::uuid AND c.id=$2::uuid AND w.id=$3::uuid""",
        tenant_id, str(change_set_id), str(target_id))
    if target is None or target['base_version'] != base_version:
        logger.warning('approval_card_withdraw_goal_lookup_mismatch id=%s tenant=%s change_set=%s target=%s',
                       row['id'], tenant_id, change_set_id, target_id)
        return None, None
    if target['status'] in {'cancelled', 'completed'}:
        return 'goal_terminal', f"대상 업무가 이미 종료됨({target['status']})"
    if target['version'] > base_version:
        return 'goal_version', f"대상 업무 버전이 바뀌어 실행 불가(base {base_version} → 현재 {target['version']})"
    if target['state'] != 'pending':
        return 'goal_processed', f"변경안이 이미 처리됨({target['state']})"
    return None, None


async def _untargeted_candidate(conn, row, tenant_id, scope):
    if row['gate_source'] == 'goal_workflow':
        criterion, reason = await _goal_workflow_candidate(conn, row, tenant_id, scope)
        if reason:
            return criterion, reason

    if row['work_key'] and await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM agent_permission_requests
           WHERE tenant_id=$1::uuid AND id <> $2::uuid AND work_key=$3
             AND (created_at > $4 OR decision='approved'))""",
        tenant_id, row['id'], row['work_key'], row['created_at'],
    ):
        return 'work_key', '같은 작업의 새 카드/처리 완료'

    job_ids = _RUNNER_JOB_ID.findall(row['action_summary'] or '')
    if len(job_ids) == 1 and await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pipeline_jobs
           WHERE tenant_id=$1::uuid AND job_id=$2 AND status IN ('done','cancelled')
             AND completed_at > $3)""",
        tenant_id, job_ids[0], row['created_at'],
    ):
        return 'runner_finished', f'러너 {job_ids[0]} 이미 종료'
    return None, None


async def evaluate_pending_card(conn, row, tenant_id):
    """회수 기준과 사유를 읽기 전용으로 판정한다. 제외에는 회수 사유가 없다."""
    if row['decision'] != 'pending':
        return None, None
    if row['gate_source'] == 'live_trading':
        return 'excluded_live_trading', None
    if (row['risk_level'] or '').lower() == 'critical':
        return 'excluded_critical', None
    if ((row['tier'] or '').lower() == 'approve'
            and (row['action_type'] or '').startswith('run_remote_command')):
        return 'excluded_remote_command', None

    scope = row['approval_scope']
    if isinstance(scope, str):
        scope = json.loads(scope)
    if not isinstance(scope, dict):
        scope = {}
    target = scope.get('target')
    if isinstance(target, dict):
        return await _targeted_candidate(conn, row, tenant_id, target)
    return await _untargeted_candidate(conn, row, tenant_id, scope)


async def _withdraw(conn, row, tenant_id):
    criterion, reason = await evaluate_pending_card(conn, row, tenant_id)
    if not reason:
        return None
    changed = await conn.fetchval(
        """UPDATE agent_permission_requests SET decision='expired', expires_at=now(),
           updated_at=now(), reason=COALESCE(reason,'') || $3
           WHERE id=$1::uuid AND tenant_id=$2::uuid AND decision='pending'
           RETURNING id""", row['id'], tenant_id, f' [자동 회수: {reason}]')
    if changed:
        logger.info('approval_card_auto_withdrawn id=%s kind=%s reason=%s', row['id'], criterion, reason)
        return reason
    return None


async def check_before_approval(conn, request_id, tenant_id):
    """다른 테넌트·비대기 카드는 노출하지 않고, 검사 오류 시 기존 승인을 계속한다."""
    try:
        row = await conn.fetchrow(
            f"""SELECT {PENDING_CARD_COLUMNS}
               FROM agent_permission_requests
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND decision='pending'""",
            request_id, tenant_id)
        if row is not None:
            return await _withdraw(conn, row, tenant_id)
    except Exception as exc:
        logger.warning('approval_card_withdraw_check_failed id=%s err=%s', request_id, exc)
    return None


async def withdraw_pending_cards(pool):
    # 테넌트 목록만 전역 조회하고 카드 접근은 항상 그 테넌트로 제한한다.
    tenants = await pool.fetch(
        """SELECT t.id AS tenant_id FROM tenants t
           WHERE EXISTS (SELECT 1 FROM agent_permission_requests r
                         WHERE r.tenant_id=t.id AND r.decision='pending')
           ORDER BY t.id""")
    count = processed = 0
    for targeted in (True, False):
        for tenant in tenants:
            rows = await pool.fetch(
                """SELECT id FROM agent_permission_requests
                   WHERE tenant_id=$1::uuid AND decision='pending'
                     AND COALESCE(jsonb_typeof(approval_scope->'target')='object', false)=$3
                   ORDER BY updated_at, id LIMIT $2""",
                tenant['tenant_id'], 200 - processed, targeted)
            for row in rows:
                count += bool(await check_before_approval(pool, row['id'], tenant['tenant_id']))
                processed += 1
            if processed >= 200:
                return count
    return count
