"""러너 플랫폼 결함 세 가지의 회귀 시험 (운영 DB 없이 실행)."""
import asyncio
import sys
import types

import pytest

from app.services import code_reviewer as cr
from app.services import goal_failure_retry as retry
from tests.unit.test_code_reviewer_scope_unicode import _diff
from tests.unit.test_goal_failure_retry import FakeConn, GOAL_ID, MILESTONE_ID
from tests.unit.test_next_step_grant_coverage import _setup_propose

PATH = 'backend/app/services/go100/live_trading/live_engine.py'
# 운영 원문 조회 불가: 사용자 제공 장애 발췌 기반의 최소 재현이며 원문 fixture 가 아니다.
INSTRUCTION = f'TASK_ID: GO100-310\n## 허용 파일\n\n1. `{PATH}`\n\n## 검증\npytest tests/unit/test_live_engine.py'


@pytest.mark.parametrize('heading', ['## 허용 파일', '허용 파일', '변경 허용'])
@pytest.mark.parametrize('prefix', ['1. ', '- ', '* '])
def test_numbered_allowed_files(heading, prefix):
    instruction = f'{heading}\n\n{prefix}`{PATH}`\n## 검증\npytest tests/unit/test_live_engine.py'
    assert PATH in cr._extract_explicit_scope_paths(instruction)
    assert cr._precheck_preservation_gate(_diff(PATH, False), instruction, None) is None


def test_glob_allowed_files():
    assert cr._precheck_preservation_gate(
        _diff(PATH, False), '허용 파일: backend/app/services/go100/**/*.py', None,
    ) is None
    assert cr._precheck_preservation_gate(
        _diff('app/no.py', False), '허용 파일: backend/app/services/go100/**/*.py', None,
    ) is not None


def test_full_path_mention_is_allowed():
    instruction = f'허용 파일: app/other.py\n\n수정 대상 전체 경로 `{PATH}`'
    assert cr._precheck_preservation_gate(_diff(PATH, False), instruction, None) is None


def test_public_symbol_deletion_remains_flagged():
    diff = f'diff --git a/{PATH} b/{PATH}\n--- a/{PATH}\n+++ b/{PATH}\n@@ -1,2 +1 @@\n-def execute_trade():\n-    pass\n+# removed\n'
    verdict = cr._precheck_preservation_gate(diff, INSTRUCTION, None)
    assert verdict is not None and verdict.flag_category == 'PRESERVATION_HARD_GATE'
    assert verdict.feedback['deleted_symbols']


@pytest.mark.parametrize('status', ['queued', 'running', 'awaiting_approval', 'done'])
def test_unlinked_human_rework_suppresses_retry(status):
    class Conn(FakeConn):
        async def fetch(self, query, *args):
            if 'FROM pipeline_jobs p' in query and 'goal_task_links' not in query:
                return [{'job_id': 'human', 'status': status, 'phase': status, 'project': 'GO100',
                         'instruction': 'REWORK_OF: runner-32709486'}]
            return await super().fetch(query, *args)
    conn = Conn()
    result = asyncio.run(retry.ensure_retry_candidate(conn, milestone_id=MILESTONE_ID,
        goal_id=GOAL_ID, failed_task_id='runner-32709486', reason='failed'))
    assert result['why'].startswith('successor_')
    assert any('pipeline_runner_events' in q and 'successor' in str(args) for q, args in conn.calls)


def test_retry_preserves_original_instruction(monkeypatch):
    from app.services import next_step_proposals
    conn = FakeConn()
    conn.job_instructions['job-1'] = INSTRUCTION
    submitted = []
    async def propose(**kwargs):
        assert kwargs['preserve_detail'] is True
        submitted.append(kwargs['steps'][0])
        return {'cards': [{'id': 'card-1'}]}
    monkeypatch.setattr(next_step_proposals, 'propose', propose)
    result = asyncio.run(retry.ensure_retry_candidate(conn, milestone_id=MILESTONE_ID,
        goal_id=GOAL_ID, failed_task_id='job-1', reason='failed'))
    assert result['created']
    assert INSTRUCTION in submitted[0]['detail']
    assert '실패 마일스톤' not in submitted[0]['title']
    assert any('pipeline_runner_events' in q for q, _ in conn.calls)


@pytest.mark.parametrize('detail', [
    'rm -rf /var/log/old', 'git worktree remove /tmp/old',
    'journald.conf SystemMaxUse=500M', 'TRUNCATE TABLE orders',
    'DROP TABLE orders', 'systemd 설정 변경', '서비스 재시작', '파일 삭제',
])
def test_cleanup_proposals_create_cards(monkeypatch, detail):
    import app.services
    chat = types.SimpleNamespace(enqueue_next_step_reaction=None)
    monkeypatch.setitem(sys.modules, 'app.services.chat_service', chat)
    monkeypatch.setattr(app.services, 'chat_service', chat, raising=False)
    nsp, calls = _setup_propose(monkeypatch, grant='grant-7a0e0918', goal='goal-1')
    out = asyncio.run(nsp.propose('sess', [{'title': '디스크 정리', 'detail': detail,
        'tool': 'execute_command', 'risk': 'high'}], tenant_id='t'))
    assert len(out['cards']) == 1 and not out['auto']
    assert calls == {'grant': 0, 'goal': 0}


def test_retry_normalization_preserves_long_instruction():
    from app.services.next_step_proposals import _normalize, _summary_of
    detail = 'TASK_ID: GO100-310\n' + '원래 범위\n' * 300 + INSTRUCTION
    normalized = _normalize({'title': '재시도', 'detail': detail}, 0, preserve_detail=True)
    assert normalized['detail'] == detail
    assert detail in _summary_of(normalized, '')


def test_same_trading_tool_and_target_remain_covered(monkeypatch):
    """실거래 도구·대상은 기존 grant 가 있어도 승인 카드 보호 범위에 남는다(remain covered).

    c1a024c7(2026-11-30, 다음 단계 자동 실행 차단 R4)이 실거래 표지(account)를
    grant 조회 전에 카드로 보내도록 바꿨다. 그 전 기대값은 grant 로 자동 실행이었다.
    """
    import app.services
    chat = types.SimpleNamespace(enqueue_next_step_reaction=None)
    monkeypatch.setitem(sys.modules, 'app.services.chat_service', chat)
    monkeypatch.setattr(app.services, 'chat_service', chat, raising=False)
    nsp, calls = _setup_propose(monkeypatch, grant='grant-7a0e0918')
    out = asyncio.run(nsp.propose('sess', [{'title': '예약 실행',
        'detail': 'GO100 account A', 'tool': 'execute_trade', 'risk': 'high'}], tenant_id='t'))
    assert len(out['cards']) == 1 and not out['auto']
    assert calls == {'grant': 0, 'goal': 0}


@pytest.mark.parametrize('detail', ['rm /var/log/old', 'git worktree remove /tmp/old', 'journald 설정'])
def test_goal_policy_rejects_cleanup_without_query(detail):
    from app.services.next_step_proposals import _goal_policy_covers
    assert asyncio.run(_goal_policy_covers(object(), 'sess', 'high', 'GO100',
        {'title': '정리', 'detail': detail, 'tool': 'execute_command'})) is None


def test_approved_retry_prompt_preserves_original_instruction():
    from app.api.project_docs import _next_step_decision_prompt
    instruction = 'REMEDIATION_PURPOSE: failed_link_retry\n' + '원래 범위\n' * 400 + INSTRUCTION
    prompt = _next_step_decision_prompt([{'decision': 'approved', 'active': True,
        'action_summary': instruction}])
    assert instruction in prompt


def test_glob_single_star_does_not_authorize_nested_directories():
    assert cr._precheck_preservation_gate(
        _diff('app/nested/private.py', False), '허용 파일: app/*.py', None,
    ) is not None


def test_recursive_glob_includes_zero_directories():
    assert cr._precheck_preservation_gate(
        _diff('app/direct.py', False), '허용 파일: app/**/*.py', None,
    ) is None
