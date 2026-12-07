"""승인 3단계와 카드 생성 전 중복 차단 계약."""
import asyncio
import hashlib
import json
import re
from unittest.mock import AsyncMock

import pytest

from app.services import next_step_proposals as nsp


@pytest.mark.parametrize('title,tool,risk,detail,expected', [
    ('실매매 주문 경로 수정 러너', 'pipeline_runner_submit', 'high', '', 'ceo'),
    ('운영 DB 마이그레이션 적용', 'db_safe_write', 'low', '', 'ceo'),
    ('DELETE FROM chat_sessions 정리', '', 'low', '', 'ceo'),
    ('외부 결제 환불 처리', '', 'low', '', 'ceo'),
    ('Vault 자격증명 재입력 요청', '', 'low', '', 'ceo'),
    ('rm -rf /root/aads/data', '', 'low', '', 'ceo'),
    ('live_trading_guard.py 판정 완화', '', 'low', '', 'ceo'),
    ('목표 a4d50919 완료 처리', '', 'low', '', 'ceo'),
    ('오래된 로그 파일 삭제', '', 'low', '', 'ceo'),
    ('백업 파일 삭제', '', 'low', '', 'ceo'),
    ('임시 디렉터리 제거', '', 'low', '', 'ceo'),
    ('remove stale cache', '', 'low', '', 'ceo'),
    ('캐시 지우기', '', 'low', '', 'ceo'),
    ('러너 수정', 'pipeline_runner_submit', 'low',
     '기존 테스트 삭제 금지. HANDOVER.md 수정 금지.', 'auto'),
    ('done 러너 작업 폴더 git worktree remove /tmp/aads-wt-runner-b390662e 삭제',
     'run_remote_command', 'low', '', 'auto'),
    ('일반 문장', '', 'critical', '', 'ceo'),
    ('예상 비용 $12 리서치', '', 'low', '', 'ceo'),
    ('AADS API bluegreen 릴리스 — origin/main 76bdf6765 운영 반영', '', 'high', '', 'release'),
    ('aads-server 재시작', '', 'low', '', 'release'),
    ('XS 러너(push까지): apply_migration.sh lock_timeout 보강', 'pipeline_runner_submit', 'high',
     'DEPLOY_POLICY: push_only. 운영 반영은 다음 bluegreen 에서 한다. 배포·재시작 금지. 운영 DB 쓰기 금지.', 'auto'),
    ('runner-e5493bd9 반려 반영 재제출 R4', 'pipeline_runner_submit', 'high', '', 'auto'),
    ('COO 세션에 변경안 검토 요청', 'ask_session', 'low', '', 'auto'),
    ('done 러너 작업 폴더 git worktree remove /tmp/aads-wt-runner-b390662e /tmp/aads-wt-runner-07a94004 정리',
     'run_remote_command', 'high', '', 'auto'),
    ('작업 폴더 git worktree remove /root/aads/aads-server', 'run_remote_command', 'low', '', 'ceo'),
    ('M18 마일스톤 담당 역할 정정', 'work_item_change_set_create', 'high', '', 'auto'),
    ('예상 비용 $5', '', 'high', '', 'auto'),
    ('실매매 수정 금지', '', 'low', '', 'ceo'),
    ('승인 게이트 변경 금지', '', 'low', '', 'ceo'),
    ('비밀번호 입력 금지', '', 'low', '', 'ceo'),
])
def test_approval_class(title, tool, risk, detail, expected):
    assert nsp.approval_class(dict(title=title, tool=tool, risk=risk, detail=detail))[0] == expected


@pytest.mark.parametrize('title', [
    '새 목표 생성', '신규 목표 등록', '목표 새로 만들기', 'P0로 상향',
    '우선순위를 P0로 변경', 'priority P0 로 올림', 'P0 변경',
    '새 목표 생성은 하지 않는다', 'P0 변경 금지',
])
def test_goal_change_text_fails_closed(title):
    assert nsp.approval_class({'title': title}) == ('ceo', 'goal_state_change')


def test_priority_table_label_is_not_a_goal_change():
    assert nsp.approval_class({'title': 'P0 🟢자동'}) == ('auto', 'auto_class')


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return self

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_):
        return False


class Conn:
    def __init__(self, *, job=None, retry=None, pending=None, approved=None, count=0):
        self.job, self.retry = job, retry
        self.pending, self.approved, self.count = pending, approved, count
        self.inserts = []
        self.queries = []

    async def fetchrow(self, sql, *args):
        self.queries.append((sql, args))
        if re.search(r"\bSELECT\s+id\b|\b(?:j|retry)\.id\b", sql):
            raise RuntimeError("UndefinedColumn: pipeline_jobs.id")
        if 'JOIN pipeline_jobs retry' in sql:
            return self.retry
        assert "'done','queued','claimed','running','awaiting_approval'" in sql
        assert "interval '14 days'" in sql
        assert 'btrim(substring(instruction' in sql
        return self.job

    async def fetchval(self, sql, *args):
        self.queries.append((sql, args))
        if 'INSERT INTO' in sql:
            self.inserts.append((sql, args))
            return 'new-id'
        if 'count(*)' in sql:
            return self.count
        if "decision = 'approved'" in sql:
            return self.approved
        return self.pending


def setup(monkeypatch, **kwargs):
    from app.core import db_pool
    conn = Conn(**kwargs)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: _Pool(conn))
    monkeypatch.setattr(nsp, '_current_bubble_id', AsyncMock(return_value=''))
    monkeypatch.setattr(nsp, '_session_project', AsyncMock(return_value='AADS'))
    monkeypatch.setattr(nsp, '_covered_by_existing_grant', AsyncMock(return_value='grant'))
    monkeypatch.setattr(nsp, '_goal_policy_covers', AsyncMock(return_value='goal'))
    monkeypatch.setattr('app.services.chat_service.enqueue_next_step_reaction', AsyncMock(
        return_value=dict(queue_id='q', queue_status='pending', created=True)))
    return conn


def propose(step, **kwargs):
    return asyncio.run(nsp.propose('session', [step], tenant_id='tenant', **kwargs))


@pytest.mark.parametrize('title,detail,destructive', [
    ('빌드 잔여물 삭제', '', True),
    ('파티션 정리', 'DETACH→DROP', True),
    ('force push', '', True),
    ('캐시 정리', 'TRUNCATE 후 확인', True),
    ('파일 정리', 'rm -rf /tmp/cache', True),
    ('강제 푸시', '', True),
    ('결과 확인', '상태를 조회한다', False),
])
def test_toolless_card_persists_destructive_manual_policy(monkeypatch, title, detail, destructive):
    from app.services import session_auto_approve_policy as policy

    conn = Conn()
    monkeypatch.setattr(policy, 'try_apply_policy', AsyncMock(return_value=None))
    step = nsp._normalize({'title': title, 'detail': detail}, 0)
    asyncio.run(nsp._create_or_reuse_card(conn, 'tenant', 'session', step, '', '', 'AADS'))
    scope = json.loads(conn.inserts[0][1][8])
    card = {'action_type': 'next_step', 'gate_source': 'next_step', 'tier': 'approve',
            'risk_level': step['risk'], 'approval_scope': scope}
    categories = policy._card_categories(card)
    any_only = {'opt_in:any'}
    if destructive:
        assert scope['policy_manual_kinds'] == ['destructive_delete']
        assert scope['policy_class_reason'] in ('destructive_delete', 'force_push')
        assert policy._policy_decision(card, any_only, categories) == (None, [])
        assert policy._policy_decision(card, any_only | {'opt_in:manual:destructive_delete'}, categories) == (
            'destructive_delete', ['destructive_delete'])
    else:
        assert policy._policy_decision(card, any_only, categories) == ('any', ['any'])


@pytest.mark.parametrize('instruction,push_only,deploy_policy,mentions_migration', [
    ('  PUSH_ONLY: true  \n\tDEPLOY_POLICY: push_only\nDEPLOY_POLICY: bluegreen', True, 'push_only', False),
    ('메모 PUSH_ONLY: true\nPUSH_ONLY: true # 주석\nDEPLOY_POLICY: push_only', False, 'push_only', False),
    ('PUSH_ONLY:true\nDEPLOY_POLICY: bluegreen\nDEPLOY_POLICY: push_only\nmigrations/a.sql', True, 'bluegreen', True),
])
def test_runner_card_persists_structured_policy(monkeypatch, instruction, push_only, deploy_policy, mentions_migration):
    conn = setup(monkeypatch)
    instruction += '\nPRIVATE: unit-test-sensitive-value\n\n'
    result = propose(dict(title='러너 작업', detail='PUSH_ONLY:true', tool=' Pipeline_Runner_Submit ',
                          risk='medium', tool_input={'project': 'GO100', 'instruction': instruction},
                          estimated_cost_usd=5.01))
    assert result['auto'] == []
    assert result['cards'] == [{'id': 'new-id', 'title': '러너 작업', 'reason': 'tool=pipeline_runner_submit'}]
    sql, args = conn.inserts[0]
    assert '$9::jsonb || jsonb_build_object' in sql
    assert args[4] == 'medium'
    assert args[-2] == ''
    assert json.loads(args[8]) == {
        'policy_tool_raw': 'pipeline_runner_submit',
        'policy_class_reason': 'tool=pipeline_runner_submit',
        'handoff_pipeline_target': {
            'project': 'GO100',
            'instruction_fingerprint': hashlib.sha256(instruction.rstrip('\n').encode()).hexdigest(),
        },
        'runner_policy': {'push_only': push_only, 'deploy_policy': deploy_policy,
                          'deploy_policy_raw': deploy_policy,
                          'mentions_migration': mentions_migration, 'project': 'GO100'},
        'estimated_cost_usd': '5.01',
    }
    assert 'unit-test-sensitive-value' not in args[8]


@pytest.mark.parametrize('extras,approval_requested', [({}, False), ({'request_approval': True}, True)])
def test_document_card_persists_draft_policy(monkeypatch, extras, approval_requested):
    conn = setup(monkeypatch)
    tool_input = {
        'project': 'AADS', 'document_key': 'operations-guide', 'title': '운영 안내서', 'kind': 'reference',
        'change_summary': '운영 안내서의 초안을 등록합니다', 'content': '안내서', **extras,
    }
    result = propose(dict(title='운영 안내서 초안 등록', tool='canonical_document_register', tool_input=tool_input))
    assert len(result['cards']) == 1
    metadata = json.loads(conn.inserts[0][1][8])
    assert metadata == {
        'policy_tool_raw': 'canonical_document_register',
        'policy_class_reason': 'tool=canonical_document_register',
        'doc_policy': {'draft': not approval_requested, 'approval_requested': approval_requested},
        **({} if approval_requested else {'exec_tool': 'canonical_document_register', 'exec_input': tool_input}),
    }


def test_approved_structured_proposal_passes_input_to_reaction(monkeypatch):
    from app.services import chat_service, session_auto_approve_policy

    setup(monkeypatch)
    monkeypatch.setattr(session_auto_approve_policy, 'try_apply_policy', AsyncMock(
        return_value={'decided_by': 'policy:grant'}))
    tool_input = {'project': 'AADS', 'instruction': 'PUSH_ONLY:true\nDEPLOY_POLICY: push_only'}
    result = propose(dict(title='러너 작업', tool='pipeline_runner_submit', tool_input=tool_input))
    assert result['auto_fired'] == 1
    message = chat_service.enqueue_next_step_reaction.await_args.args[1]
    assert '[session_policy_approval] new-id' in message
    assert json.dumps({'tool': 'pipeline_runner_submit', 'tool_input': tool_input}) in message
    assert nsp.reinjected_message_reason(message) is None


def test_policy_approved_direct_card_uses_durable_dispatch_without_chat_reaction(monkeypatch):
    from app.services import chat_service, session_auto_approve_policy

    setup(monkeypatch)
    monkeypatch.setattr(session_auto_approve_policy, 'try_apply_policy', AsyncMock(return_value={
        'decided_by': 'policy:grant',
        'approval_scope': {'approval_execution': {'status': 'pending', 'direct_allowed': True}},
    }))
    tool_input = {'project': 'AADS', 'instruction': 'PUSH_ONLY:true\nDEPLOY_POLICY: push_only'}
    result = propose(dict(title='러너 작업', tool='pipeline_runner_submit', tool_input=tool_input))
    assert result['auto'][0]['approval_request_id'] == 'new-id'
    assert result['auto'][0]['execution_status'] == 'pending'
    assert result['auto_fired'] == 0
    chat_service.enqueue_next_step_reaction.assert_not_awaited()


def test_structured_runner_cannot_use_worktree_cleanup_bypass():
    step = {'title': 'git worktree remove /tmp/aads-wt-runner-b390662e',
            'tool': 'pipeline_runner_submit', 'tool_input': {'instruction': '러너 제출'}}
    assert nsp.approval_class(step) == ('ceo', 'destructive_delete')


@pytest.mark.parametrize('require_card', [False, True])
def test_done_task_duplicate(monkeypatch, require_card):
    conn = setup(monkeypatch, job=dict(job_id='runner-12345678', status='done'))
    out = propose(dict(title='점검', detail='TASK_ID: EXACT'), require_card=require_card)
    assert out['duplicates'] == [dict(title='점검', job_id='runner-12345678', status='done')]
    assert out['cards'] == []
    assert out['auto'] == []
    assert conn.inserts == []


def test_error_job_is_not_duplicate(monkeypatch):
    conn = setup(monkeypatch)
    out = propose(dict(title='점검', detail='TASK_ID: EXACT'))
    assert out['duplicates'] == []
    assert len(out['auto']) == 1
    assert len(conn.inserts) == 1
    assert "'error'" not in conn.queries[0][0]


def test_retry_milestone_duplicate(monkeypatch):
    conn = setup(monkeypatch, retry=dict(job_id='runner-abcdef12', status='done'))
    out = propose(dict(title='재작업', detail='RETRY_OF_LINK: runner-12345678\nMILESTONE_ID: aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'))
    assert len(out['duplicates']) == 1
    assert out['cards'] == out['auto'] == conn.inserts == []
    sql, args = conn.queries[0]
    assert 'l.milestone_id = $2::uuid' in sql
    assert 'strpos(j.instruction, retry.job_id) > 0' in sql
    assert 'j.job_id <> retry.job_id' in sql
    assert 'j.created_at > retry.created_at' in sql
    assert 'substring(j.instruction' not in sql
    assert 'substring(retry.instruction' not in sql
    assert args == ('runner-12345678', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')


@pytest.mark.parametrize('approved,pending,cards,autos', [(None, 'pending-id', 1, 0), ('approved-id', None, 0, 1)])
def test_release_reuses_sha(monkeypatch, approved, pending, cards, autos):
    conn = setup(monkeypatch, approved=approved, pending=pending)
    out = propose(dict(title='다른 제목 bluegreen origin/main 76bdf6765'))
    assert len(out['cards']) == cards
    assert len(out['auto']) == autos
    assert conn.inserts == []
    assert conn.queries[0][1] == ('release:76bdf6765',)


@pytest.mark.parametrize('count,require_card,cards,autos,marker', [
    (0, False, 0, 1, "'notified'"), (30, False, 1, 0, "'pending'"),
    (0, True, 1, 0, "'pending'"),
])
def test_auto_notify_or_card(monkeypatch, count, require_card, cards, autos, marker):
    conn = setup(monkeypatch, count=count)
    out = propose(dict(title='러너 수정', tool='pipeline_runner_submit', risk='high'), require_card=require_card)
    assert len(out['cards']) == cards
    assert len(out['auto']) == autos
    assert len(conn.inserts) == 1
    assert marker in conn.inserts[0][0]


def test_ceo_ignores_goal_policy(monkeypatch):
    conn = setup(monkeypatch)
    out = propose(dict(title='실매매 변경', risk='high'))
    assert len(out['cards']) == 1
    assert out['auto'] == []
    nsp._goal_policy_covers.assert_not_awaited()
    assert len(conn.inserts) == 1


@pytest.mark.parametrize('risk', ['medium', 'high'])
def test_noncritical_risk_is_auto_on_reinjection(risk):
    import json
    message = '[다음단계 1] 점검\n\n이 항목을 실제로 실행하세요.\n'
    message += nsp.NEXT_STEP_METADATA_PREFIX + json.dumps(dict(risk=risk, tool=''))
    assert nsp.reinjected_message_reason(message) is None
    assert nsp.always_card_reason_text('점검', risk=risk) is None


@pytest.mark.parametrize('status', ['queued', 'claimed', 'running', 'awaiting_approval'])
def test_active_task_duplicate(monkeypatch, status):
    conn = setup(monkeypatch, job=dict(job_id='runner-12345678', status=status))
    out = propose(dict(title='점검', detail='TASK_ID: EXACT'))
    assert out['duplicates'][0]['status'] == status
    assert out['cards'] == out['auto'] == conn.inserts == []


def test_duplicate_lookup_failure_continues(monkeypatch):
    conn = setup(monkeypatch)
    conn.fetchrow = AsyncMock(side_effect=RuntimeError('unavailable'))
    out = propose(dict(title='점검', detail='TASK_ID: EXACT'))
    assert out['duplicates'] == []
    assert len(out['auto']) == 1
    assert len(conn.inserts) == 1


def test_release_approval_does_not_override_require_card(monkeypatch):
    conn = setup(monkeypatch, approved='approved-id')
    out = propose(dict(title='bluegreen 릴리스 123456789abcdef'), require_card=True)
    assert out['auto'] == []
    assert len(out['cards']) == 1
    assert conn.inserts[0][1][1] == 'release:123456789abc'


def test_notify_summary_and_cap_scope(monkeypatch):
    conn = setup(monkeypatch)
    out = propose(dict(title='점검', detail='로그 확인', tool='read_file'))
    sql, args = conn.inserts[0]
    assert "'next_step', 'notify'" in sql
    assert '[다음단계 1] 점검\n로그 확인' in args[2]
    assert args[4] == 'session'
    assert "requested_by = $1" in conn.queries[0][0]
    assert "interval '24 hours'" in conn.queries[0][0]
    assert out['auto'][0]['reason'] == 'auto_class'


def test_cap_reason(monkeypatch):
    setup(monkeypatch, count=30)
    out = propose(dict(title='점검'))
    assert out['cards'][0]['reason'] == 'auto_daily_cap'


def test_duplicate_uses_untruncated_detail(monkeypatch):
    conn = setup(monkeypatch, job=dict(job_id='runner-12345678', status='done'))
    out = propose(dict(title='점검', detail='가' * 900 + '\nTASK_ID: EXACT'))
    assert len(out['duplicates']) == 1
    assert conn.queries[0][1] == ('EXACT',)
    assert conn.inserts == []


@pytest.mark.parametrize('detail,lookup', [
    ('TASK_ID: EXACT', 'job'),
    ('RETRY_OF_LINK: runner-12345678\nMILESTONE_ID: aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'retry'),
])
def test_duplicate_queries_use_job_id(monkeypatch, detail, lookup):
    conn = setup(monkeypatch, **{lookup: dict(job_id='runner-abcdef12', status='done')})
    out = propose(dict(title='중복 점검', detail=detail))
    assert out['duplicates'] == [dict(title='중복 점검', job_id='runner-abcdef12', status='done')]
    queries = [sql for sql, _ in conn.queries if 'pipeline_jobs' in sql]
    assert queries
    for sql in queries:
        assert re.search(r"\bSELECT\s+id\b|\b(?:j|retry)\.id\b", sql) is None
        assert 'job_id' in sql


@pytest.mark.parametrize('title', ['오래된 로그 파일 삭제', '백업 지우기', '임시 디렉터리 제거',
                                   'remove stale cache', 'rm stale-cache'])
def test_destructive_delete_reason(title):
    assert nsp.approval_class(dict(title=title)) == ('ceo', 'destructive_delete')
