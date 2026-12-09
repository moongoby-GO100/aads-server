from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from app.api import pipeline_runner as runner
from app.services.document_refs import with_rdoc_block

SESSION_ID = "11111111-1111-1111-1111-111111111111"
TENANT_ID = "22222222-2222-2222-2222-222222222222"
CONTEXT = {"tenant": {"id": TENANT_ID}}
WARNING_CODE = "runner.instruction_requires_forbidden_git_worktree"
GUIDANCE = "RUNNER_RULE_2: 규칙 2에 따라 git worktree 대신 git archive를 사용하라.\n"
COMMAND = "비교본을 만들도록 `GiT \tWORKTREE  ADD /tmp/base HEAD`를 실행하세요."
PLAIN = "기준본과 수정본의 결과를 비교하세요."


@pytest.fixture
def queue(monkeypatch):
    from app.core import db_pool
    from app.services import goal_autolink, goal_failure_retry, goal_submit_gate, spec_ref

    @asynccontextmanager
    async def connection():
        yield conn

    conn = SimpleNamespace(
        transaction=connection, fetchval=AsyncMock(return_value=TENANT_ID),
        fetchrow=AsyncMock(return_value=None), execute=AsyncMock(),
    )
    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=connection))
    monkeypatch.setattr(goal_submit_gate, "evaluate_submit_goal_pair", AsyncMock(return_value=SimpleNamespace(
        allowed=True, goal_id=None, milestone_id=None, warning=None, bind_source=None,
    )))
    monkeypatch.setattr(goal_autolink, "enforce_submission_binding", AsyncMock())
    monkeypatch.setattr(goal_autolink, "autolink_job", AsyncMock(return_value=SimpleNamespace(
        linked=False, work_item_binding=None, as_dict=lambda: {"linked": False},
    )))
    monkeypatch.setattr(goal_failure_retry, "check_resubmit_cap", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(goal_failure_retry, "record_resubmit_override", AsyncMock())
    monkeypatch.setattr(spec_ref, "bind_runner_specs", AsyncMock(return_value=None))
    monkeypatch.setattr(spec_ref, "check_spec_warning", AsyncMock(return_value=None))
    monkeypatch.setattr(runner.runner_repeat_guard, "repeat_guard_enabled", lambda: False)
    monkeypatch.setattr(runner, "_enforce_owner_resolved_gate", lambda *args: None)
    for name, result in {
        "_run_mockup_gate": {"allowed": True}, "_run_batch_mockup_gate": None,
        "acquire_title_locks": None, "find_cross_session_title_conflict": None,
        "_find_active_file_conflict": None, "_find_active_duplicate": None,
        "_cleanup_dead_local_runner_processes": None, "_store_runner_effort": None,
        "check_project_lock": False, "_get_model_for_size": "test-model",
        "_resolve_milestone_order": None, "_relink_superseded_orphans": [],
    }.items():
        monkeypatch.setattr(runner, name, AsyncMock(return_value=result))
    return conn


async def submit(project, instruction):
    req = runner.JobSubmitRequest(project=project, session_id=SESSION_ID, instruction=instruction)
    return (await runner.submit_job(req, CONTEXT)).model_dump()


def inserts(conn):
    return [call.args[1:] for call in conn.execute.await_args_list if "INSERT INTO pipeline_jobs" in call.args[0]]


@pytest.mark.parametrize("project", ["AADS", "GO100", "SF", "NTV2"])
async def test_submission_queues_with_warning_and_worker_guidance(queue, project):
    with capture_logs() as events:
        result = await submit(project, COMMAND)

    assert result["status"] == "queued"
    assert result["instruction_warning"]["code"] == WARNING_CODE
    event = next(event for event in events if event["event"] == WARNING_CODE)
    assert (event["log_level"], event["project"], event["job_id"]) == ("warning", project, result["job_id"])
    [(job_id, _, instruction, instruction_hash, *rest)] = inserts(queue)
    assert instruction == GUIDANCE + with_rdoc_block(COMMAND, job_id)
    assert instruction_hash == runner._compute_instruction_hash(project, COMMAND)


@pytest.mark.parametrize("instruction", [
    PLAIN,
    "배포 스크립트에는 `git worktree add`로 작업 폴더를 만드는 단계가 있습니다.",
    "과거에는 `git worktree add`로 기준본을 만들어 비교했습니다.",
    "> 과거 지시 인용: Run `git worktree add /tmp/base HEAD`.",
    "Do not run `git worktree add /tmp/base HEAD`.",
])
async def test_submission_omits_warning_and_preserves_body_without_request(queue, instruction):
    result = await submit("AADS", instruction)

    assert result["status"] == "queued"
    assert "instruction_warning" not in result
    [(job_id, _, stored, *rest)] = inserts(queue)
    assert stored == with_rdoc_block(instruction, job_id)


@pytest.mark.parametrize("stored_prefix", ["", GUIDANCE])
async def test_retry_preserves_stored_body_and_adds_guidance_once(queue, stored_prefix):
    stored = with_rdoc_block(COMMAND, "runner-old") + "\n이전 작업 메모"
    queue.fetchrow.return_value = {"job_id": "runner-old", "instruction": stored_prefix + stored}

    result = await submit("GO100", COMMAND)

    assert result["status"] == "retrying"
    assert result["instruction_warning"]["code"] == WARNING_CODE
    [update] = [call for call in queue.execute.await_args_list if call.args[0].startswith("UPDATE pipeline_jobs")]
    assert update.args[1:] == ("runner-old", TENANT_ID, GUIDANCE + stored)


async def test_batch_warns_only_for_the_affected_job(queue):
    req = runner.BatchSubmitRequest(project="NTV2", session_id=SESSION_ID, jobs=[
        {"key": "comparison", "instruction": "1. `git worktree add /tmp/base HEAD`"},
        {"key": "other", "instruction": PLAIN},
    ])
    result = await runner.submit_batch(req, CONTEXT)

    comparison, other = result["jobs"]
    assert comparison["instruction_warning"]["code"] == WARNING_CODE
    assert "instruction_warning" not in other
    assert [row[2] for row in inserts(queue)] == [
        GUIDANCE + with_rdoc_block(req.jobs[0].instruction, comparison["job_id"]),
        with_rdoc_block(PLAIN, other["job_id"]),
    ]


async def test_tool_db_fallback_enqueues_with_the_same_warning(queue):
    from app.services.tool_executor import ToolExecutor

    result = await ToolExecutor()._pipeline_runner_submit_db_fallback({
        "project": "SF", "session_id": SESSION_ID, "instruction": COMMAND, "_mockup_gate_checked": True,
    }, "http_401")

    assert result["status"] == "queued"
    assert result["instruction_warning"]["code"] == WARNING_CODE
    [(job_id, project, stored, instruction_hash, *rest)] = inserts(queue)
    assert job_id == result["job_id"]
    assert stored == GUIDANCE + COMMAND
    assert instruction_hash == runner._compute_instruction_hash(project, COMMAND)


async def test_api_submit_routes_explicit_none_through_shared_policy(queue):
    from app.services import goal_autolink, goal_submit_gate

    instruction = "GOAL_LINK: none\n목표와 연결하지 않는 작업"
    result = await submit("AADS", instruction)

    assert result["status"] == "queued"
    goal_submit_gate.evaluate_submit_goal_pair.assert_awaited_once()
    assert goal_submit_gate.evaluate_submit_goal_pair.await_args.kwargs["instruction"] == instruction
    goal_autolink.enforce_submission_binding.assert_awaited_once()
    assert goal_autolink.enforce_submission_binding.await_args.kwargs["instruction"] == instruction
    goal_autolink.autolink_job.assert_awaited_once()
    assert goal_autolink.autolink_job.await_args.kwargs["instruction"] == instruction


async def test_tool_db_fallback_records_explicit_none_reason(queue):
    from app.services.tool_executor import ToolExecutor

    instruction = "GOAL_LINK: none\n목표와 연결하지 않는 작업"
    result = await ToolExecutor()._pipeline_runner_submit_db_fallback({
        "project": "AADS", "session_id": SESSION_ID, "instruction": instruction,
        "_mockup_gate_checked": True,
    }, "http_401")

    assert result["status"] == "queued"
    audit = next(call for call in queue.execute.await_args_list
                 if "reason', 'explicit_none'" in call.args[0])
    assert audit.args[2] == TENANT_ID
