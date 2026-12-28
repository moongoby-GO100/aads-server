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
    # 정책 f2e126a9 ① — high 는 카드, 같은 문구의 medium 은 자동(문구 판정 유지).
    ('XS 러너(push까지): apply_migration.sh lock_timeout 보강', 'pipeline_runner_submit', 'high',
     'DEPLOY_POLICY: push_only. 운영 반영은 다음 bluegreen 에서 한다. 배포·재시작 금지. 운영 DB 쓰기 금지.', 'ceo'),
    ('XS 러너(push까지): apply_migration.sh lock_timeout 보강', 'pipeline_runner_submit', 'medium',
     'DEPLOY_POLICY: push_only. 운영 반영은 다음 bluegreen 에서 한다. 배포·재시작 금지. 운영 DB 쓰기 금지.', 'auto'),
    # 정책 f2e126a9 ① — high 는 카드, 같은 문구의 medium 은 자동(문구 판정 유지).
    ('runner-e5493bd9 반려 반영 재제출 R4', 'pipeline_runner_submit', 'high', '', 'ceo'),
    ('runner-e5493bd9 반려 반영 재제출 R4', 'pipeline_runner_submit', 'medium', '', 'auto'),
    ('COO 세션에 변경안 검토 요청', 'ask_session', 'low', '', 'auto'),
    # 정책 f2e126a9 ① — high 는 카드, 같은 문구의 medium 은 자동(문구 판정 유지).
    ('done 러너 작업 폴더 git worktree remove /tmp/aads-wt-runner-b390662e /tmp/aads-wt-runner-07a94004 정리',
     'run_remote_command', 'high', '', 'ceo'),
    ('done 러너 작업 폴더 git worktree remove /tmp/aads-wt-runner-b390662e /tmp/aads-wt-runner-07a94004 정리',
     'run_remote_command', 'medium', '', 'auto'),
    ('작업 폴더 git worktree remove /root/aads/aads-server', 'run_remote_command', 'low', '', 'ceo'),
    # 정책 f2e126a9 ① — high 는 카드, 같은 문구의 medium 은 자동(문구 판정 유지).
    ('M18 마일스톤 담당 역할 정정', 'work_item_change_set_create', 'high', '', 'ceo'),
    ('M18 마일스톤 담당 역할 정정', 'work_item_change_set_create', 'medium', '', 'auto'),
    # 정책 f2e126a9 ① — high 는 카드, 같은 문구의 medium 은 자동(문구 판정 유지).
    ('예상 비용 $5', '', 'high', '', 'ceo'),
    ('예상 비용 $5', '', 'medium', '', 'auto'),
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
    # 하루 상한 판정 시험이다. high 는 정책 f2e126a9 ①로 상한과 무관하게 카드라서 medium 을 쓴다.
    out = propose(dict(title='러너 수정', tool='pipeline_runner_submit', risk='medium'), require_card=require_card)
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


# 정책 f2e126a9 ① — high 는 읽기 전용 도구일 때만 재주입에서도 자동이다.
@pytest.mark.parametrize('risk,tool,expected', [
    ('medium', '', None), ('high', 'query_database', None), ('high', '', 'high_risk_or_decision'),
])
def test_noncritical_risk_is_auto_on_reinjection(risk, tool, expected):
    import json
    message = '[다음단계 1] 점검\n\n이 항목을 실제로 실행하세요.\n'
    message += nsp.NEXT_STEP_METADATA_PREFIX + json.dumps(dict(risk=risk, tool=tool))
    assert nsp.reinjected_message_reason(message) == expected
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


# ─── 정책 f2e126a9: 고위험·결정 안건은 카드, 자동 분류는 승인이 아님 ───

APPROVED_OPENING = '[시스템] 사전 승인 범위에 포함된 다음 단계입니다. 지금 수행하세요.\n\n'
AUTO_NOTICE = '대표님 승인이 아님(자동 분류)'


@pytest.mark.parametrize('risk,tool,expected', [
    ('high', '', ('ceo', 'high_risk_or_decision')),
    ('HIGH ', '', ('ceo', 'high_risk_or_decision')),
    ('severe', '', ('ceo', 'high_risk_or_decision')),
    ('high', 'pipeline_runner_submit', ('ceo', 'high_risk_or_decision')),
    ('high', 'query_database', ('auto', 'auto_class')),
    ('high', ' Read_Remote_File ', ('auto', 'auto_class')),
    ('medium', '', ('auto', 'auto_class')),
])
def test_high_risk_needs_card_unless_read_only(risk, tool, expected):
    assert nsp.approval_class(dict(title='점검', tool=tool, risk=risk)) == expected


@pytest.mark.parametrize('title', [
    '저장소 공개 범위 대표님 결정 요청', 'CEO 승인 요청 정리', '30일 경계 기준 확정',
    '[다음단계 2] W3 기한 결정.\n본문',
])
def test_decision_title_needs_card(title):
    assert nsp.approval_class(dict(title=title)) == ('ceo', 'high_risk_or_decision')
    # 읽기 전용 도구를 적어도 결정 안건은 자동으로 실행하지 않는다.
    assert nsp.approval_class(dict(title=title, tool='query_database')) == ('ceo', 'high_risk_or_decision')


@pytest.mark.parametrize('title,detail', [
    ('문서 정리 (별도 승인)', ''),
    ('대표님 승인 불필요 항목 정리', ''),
    ('대표님 승인 없이 가능한 점검', ''),
    ('확정 수치 재집계', ''),
    ('문서 정리', '대표님 결정'),
    ('[다음단계 1] 문서 정리\n대표님 결정 요청 문구를 모은다\n기준 확정', ''),
])
def test_non_decision_title_stays_auto(title, detail):
    assert nsp.approval_class(dict(title=title, detail=detail)) == ('auto', 'auto_class')


@pytest.mark.parametrize('title,risk,expected', [
    ('aads-server 재시작', 'high', ('release', 'deploy_restart')),
    ('배포 기준 대표님 결정', 'high', ('release', 'deploy_restart')),
    ('일반 문장', 'critical', ('ceo', 'risk=critical')),
])
def test_existing_categories_win_over_auto_block(title, risk, expected):
    assert nsp.approval_class(dict(title=title, risk=risk)) == expected


def test_structured_runner_stays_approve_when_high():
    step = dict(title='러너 수정', tool='pipeline_runner_submit', risk='high', tool_input={})
    assert nsp.approval_class(step) == ('approve', 'tool=pipeline_runner_submit')


def test_reaction_prompt_opening_tells_auto_from_approved():
    summary = '[다음단계 1] 점검'
    message = nsp._next_step_reaction_prompt(summary, '', 'low', auto_classified=True)
    assert message.startswith('[시스템] 자동 분류된 다음 단계입니다. ' + AUTO_NOTICE)
    assert '사전 승인 범위' not in message
    assert nsp.reinjected_message_reason(message) is None
    assert nsp._next_step_reaction_prompt(summary, '', 'low').startswith(APPROVED_OPENING)
    carded = nsp._next_step_reaction_prompt(summary, '', 'low', card_id='card-1', auto_classified=True)
    assert carded.split('\n', 1)[1].startswith(APPROVED_OPENING)
    assert AUTO_NOTICE not in carded


@pytest.mark.parametrize('title,approved,reason,auto_notice', [
    ('점검', None, 'auto_class', True),
    ('bluegreen origin/main 76bdf6765', 'approved-id', 'release_already_approved', False),
])
def test_queued_message_marks_only_auto_classified(monkeypatch, title, approved, reason, auto_notice):
    from app.services import chat_service

    setup(monkeypatch, approved=approved)
    out = propose(dict(title=title))
    assert [item['reason'] for item in out['auto']] == [reason]
    message = chat_service.enqueue_next_step_reaction.await_args.args[1]
    assert (AUTO_NOTICE in message) is auto_notice
    assert message.startswith(APPROVED_OPENING) is not auto_notice


@pytest.mark.parametrize('step,reason', [
    (dict(title='점검', risk='high'), 'high_risk_or_decision'),
    (dict(title='30일 경계 기준 확정', risk='medium'), 'high_risk_or_decision'),
])
def test_policy_approved_card_is_not_returned_to_card(monkeypatch, step, reason):
    """allow-any 로 승인된 카드가 재주입 검사에서 다시 카드가 되는 고리를 막는다."""
    from app.core import db_pool
    from app.services import chat_service, session_auto_approve_policy as policy
    from tests.unit.test_session_auto_approve_policy import DB, SESSION, TENANT

    db = DB()
    asyncio.run(policy.put_policy(db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=20,
                                  excluded_categories=[], allow_any=True))
    stored = {}

    async def insert_card(sql, *args):
        # 가짜 DB 는 카드 INSERT 의 jsonb 결합을 옮기지 못한다. 실제 인자로 같은 행을 만든다.
        if 'INSERT INTO agent_permission_requests' in sql:
            stored['scope'] = json.loads(args[8])
            stored['id'] = db.card(action=args[2], gate=args[6], risk=args[4], scope=stored['scope'])
            return stored['id']
        return None

    setup(monkeypatch)
    monkeypatch.setattr(db, 'fetchval', insert_card)
    monkeypatch.setattr(db_pool, 'get_pool', lambda: _Pool(db))
    out = asyncio.run(nsp.propose(SESSION, [step], tenant_id=TENANT))
    assert out['cards'] == []
    assert out['auto'][0]['approval_request_id'] == stored['id']
    assert stored['scope']['policy_class_reason'] == reason

    message = chat_service.enqueue_next_step_reaction.await_args.args[1]
    assert message.startswith(f'{policy.REACTION_MARKER}{stored["id"]} any\n{APPROVED_OPENING}')
    assert nsp.reinjected_message_reason(message) == reason
    assert asyncio.run(policy.reaction_reason(db, SESSION, message, next_step_reason=reason)) is None
    # 승인할 때와 다른 사유가 나오면 그대로 카드로 돌린다.
    assert asyncio.run(policy.reaction_reason(
        db, SESSION, message, next_step_reason='credentials')) == 'credentials'


@pytest.mark.parametrize('step, reason', [
    (dict(title='30일 경계 기준 확정', risk='medium'), 'high_risk_or_decision'),
    (dict(title='저장소 공개 범위 대표님 결정 요청', risk='low'), 'high_risk_or_decision'),
    (dict(title='점검', risk='high'), 'high_risk_or_decision'),
])
def test_retroactive_reinjection_with_card_risk_keeps_reason(step, reason):
    """소급 자동승인(enqueue_retroactive_approval)은 원래 위험도 대신 카드의 risk_level 을 재주입한다.

    _normalize 가 ceo 범주 카드의 위험도를 high 로 올리므로, 재주입 사유가 저장된
    policy_class_reason 과 달라지면 승인된 카드가 다시 카드로 돌아간다(runner-3bfb2575 리뷰 지적).
    """
    norm = nsp._normalize(step, 0)
    assert norm['risk'] == 'high'
    assert nsp.approval_class(step)[1] == reason
    prompt = nsp._next_step_reaction_prompt(
        f"[다음단계 1] {norm['title']}", norm['tool'], norm['risk'],
        card_id='00000000-0000-0000-0000-000000000001')
    assert nsp.reinjected_message_reason(prompt) == reason


@pytest.mark.parametrize('risk', ['low', 'medium', 'high'])
@pytest.mark.parametrize('tool', ['', 'query_database', 'pipeline_runner_submit'])
@pytest.mark.parametrize('title', [
    '30일 경계 기준 확정', '검토 ' * 70 + '기준 확정', '가' * 198 + '확정', '가' * 199 + '확정', '가' * 200 + '확정',
    '대표님 결정 요청 ' + '가' * 300, '가' * 196 + '대표님 결정 요청', '기준 확정\n둘째 줄',
])
def test_retroactive_approval_never_returns_to_card(title, tool, risk):
    """제목이 잘리고 위험도가 올라가도 소급 승인된 카드는 재주입 검사를 통과한다(runner-989f7f4b 지적)."""
    from app.services import session_auto_approve_policy as policy
    from tests.unit.test_session_auto_approve_policy import DB, SESSION, TENANT

    norm = nsp._normalize(dict(title=title, tool=tool, risk=risk), 0)
    assert (norm['approval_class'], norm['reason']) == ('ceo', 'high_risk_or_decision')
    db = DB()
    scope = nsp._card_policy_metadata(norm)
    card = db.card(action='next_step', gate='next_step', risk=norm['risk'], scope=scope)
    db.db.execute('UPDATE agent_permission_requests SET action_summary=? WHERE id=?',
                  (nsp._summary_of(norm, ''), card))
    asyncio.run(policy.put_policy(db, TENANT, SESSION, 'ceo', enabled=True, hours=1, max_count=20,
                                  excluded_categories=[], allow_any=True))
    if db.state(card)['decision'] != 'approved':
        assert asyncio.run(policy.apply_policy(db, card, TENANT, SESSION))['decision'] == 'approved'
    queued = []

    class QueueConn:
        async def fetchval(self, _sql, *args):
            queued.append(args[2])
            return 'queue-1'

    asyncio.run(nsp.enqueue_retroactive_approval(QueueConn(), db.state(card), TENANT, SESSION))
    reason = nsp.reinjected_message_reason(queued[0])
    assert asyncio.run(policy.reaction_reason(db, SESSION, queued[0], next_step_reason=reason)) is None
