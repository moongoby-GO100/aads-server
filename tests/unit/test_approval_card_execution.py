"""Direct approved cards use fenced execution and retain evidence across restarts."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import approval_card_execution as execution
from app.services import next_step_proposals as proposals

CARD = "ab081897-51b9-4a42-b22c-1158b8ac2260"
SESSION = "765160d6-facb-4de4-8b36-8591b9466d68"
TENANT = "2d701a8c-0000-4000-8000-000000000001"
JOB = "runner-aabbccdd"
SUBMISSION = {"project": "AADS", "instruction": "PUSH_ONLY: true\nDEPLOY_POLICY: push_only\nTITLE: 테스트 보강"}
DOCUMENT = {
    "project": "AADS", "document_key": "approval-flow", "kind": "spec",
    "title": "승인 흐름", "content": "# 승인 흐름", "change_summary": "승인 카드의 실행 흐름을 기록",
}
APPROVER = "f1fd4f15-5ad1-4a08-b88e-442759f32b5f"
POLICY = "64b92711-4f78-4380-aac4-84e3b4ccca02"
MEMBER = {"email": "ceo@example.test", "user_role": "ceo", "membership_id": "member-id",
          "membership_role": "owner", "tenant_kind": "internal"}
ACTOR = {"tenant": {"id": TENANT}, "user": {"user_id": APPROVER}, "membership": {"role": "owner"}}


@pytest.mark.parametrize(("tool", "inputs", "detail", "category", "direct"), [
    ("canonical_document_register", DOCUMENT, "정본 초안 기록", "approve", True),
    ("pipeline_runner_submit", SUBMISSION, "테스트 보강", "approve", True),
    ("pipeline_runner_submit", SUBMISSION, "배포", "release", False),
    ("pipeline_runner_submit", {**SUBMISSION, "instruction": "TITLE: 테스트 보강"}, "테스트 보강", "approve", False),
    ("pipeline_runner_approve", {"job_id": JOB, "action": "approve"}, "작업 승인", "ceo", True),
    ("pipeline_runner_approve", {"job_id": JOB, "action": "reject"}, "작업 거부", "ceo", False),
    ("canonical_document_register", {**DOCUMENT, "approve": True}, "정본 초안 기록", "approve", False),
    ("deploy_safe", {"project": "AADS"}, "배포", "release", False),
    ("db_safe_write", {"sql": "UPDATE demo SET x=1"}, "DB 변경", "ceo", False),
    ("set_flag", {"flag_key": "test", "enabled": True}, "플래그 변경", "auto", False),
])
def test_direct_payload_uses_registry_and_preserves_approval_class(tool, inputs, detail, category, direct):
    step = proposals._normalize({"title": "테스트", "tool": tool, "tool_input": inputs, "detail": detail}, 0)
    assert proposals.approval_class(step)[0] == category
    metadata = proposals._card_policy_metadata(step)
    if tool == "pipeline_runner_approve":
        metadata["runner_approval"] = {"push_only": True, "job_id": JOB}
    payload = execution.direct_payload(step, metadata)
    assert payload == ({"exec_tool": tool, "exec_input": inputs} if direct else {})


class ApprovalStore:
    """Emulate the SQL fencing, membership lookup and terminal TODO write."""

    def __init__(self, *, tool="pipeline_runner_submit", direct_allowed=True):
        self.state = "pending"
        self.lease = None
        self.expired = False
        self.active = True
        self.receipt = None
        self.tool = tool
        self.inputs = SUBMISSION
        self.direct_allowed = direct_allowed
        self.attempts = 0
        self.time = 0
        self.deadline = 0
        self.state_fields = {}
        self.renewed = asyncio.Event()
        self.member = MEMBER
        self.decided_by = APPROVER
        self.policy_created_by = APPROVER

    @asynccontextmanager
    async def acquire(self):
        yield self

    transaction = acquire

    async def fetchrow(self, sql, *args):
        if "FROM tenant_memberships" in sql:
            assert args == (TENANT, APPROVER)
            assert "m.status = 'active'" in sql and "u.deleted_at IS NULL" in sql
            return self.member
        assert sql == execution._CLAIM
        card, tenant, token = args
        assert "lease_expires_at')::timestamptz <= clock_timestamp()" in sql
        assert (card, tenant) == (CARD, TENANT)
        if not self.direct_allowed:
            return None
        if self.state != "pending" and not (
            self.state in {"claimed", "retry"} and (self.expired or self.time >= self.deadline)
        ):
            return None
        self.state, self.lease, self.expired = "claimed", token, False
        self.deadline = self.time + 120
        return {
            "id": CARD, "requested_by": SESSION, "decided_by": self.decided_by,
            "action_summary": "승인 카드 테스트", "decided_at": None, "active": self.active,
            "scope_json": json.dumps({
                "exec_tool": self.tool, "exec_input": self.inputs,
                "approval_execution": {**self.state_fields, "attempt_count": self.attempts,
                                       "actor": ACTOR, "direct_allowed": self.direct_allowed},
                "approval_receipt": self.receipt,
            }),
        }

    async def fetch(self, sql):
        assert "lease_expires_at')::timestamptz <= clock_timestamp()" in sql
        return [{"id": CARD, "tenant_id": TENANT}]

    async def fetchval(self, sql, *args):
        if sql == execution._RECEIPT:
            assert args == (CARD, TENANT)
            return json.dumps(self.receipt)
        if sql == execution._START_ATTEMPT:
            assert args == (CARD, self.lease, 3)
            assert self.attempts < args[-1]
            self.attempts += 1
            return self.attempts
        if "FROM session_auto_approve_policies" in sql:
            assert args == (POLICY, TENANT, SESSION)
            assert "AND enabled" in sql and "expires_at > clock_timestamp()" in sql
            return self.policy_created_by
        assert "FOR UPDATE" in sql
        assert args == (CARD, TENANT, SESSION, self.tool, self.lease, self.decided_by)
        return self.time < self.deadline

    async def execute(self, sql, card, token, outcome=None):
        assert sql in (execution._RENEW, execution._FINISH)
        assert "->>'lease_token' = $2" in sql
        if card != CARD or token != self.lease or self.state != "claimed":
            return "UPDATE 0"
        if sql == execution._RENEW:
            self.deadline = self.time + 120
            self.renewed.set()
        else:
            self.state_fields = json.loads(outcome)
            self.state = self.state_fields["status"]
            self.lease = None
        return "UPDATE 1"


@pytest.fixture
def finish_todo(monkeypatch):
    from app.services import runner_todo_sync

    sync = AsyncMock()
    monkeypatch.setattr(runner_todo_sync, "finish_direct_approval_todo", sync)
    return sync


@pytest.mark.asyncio
async def test_dispatch_failure_is_retried_after_backoff(monkeypatch, finish_todo):
    store = ApprovalStore()
    dispatch = AsyncMock(side_effect=[RuntimeError("temporary"), {"job_id": JOB}])
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "retry"}
    assert store.state == "retry"
    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "note_only"}
    store.expired = True
    await execution.recover_approved_cards()
    assert store.state == "done"
    assert dispatch.await_count == 2
    assert finish_todo.await_args.kwargs["receipt"] == {"job_id": JOB}


@pytest.mark.asyncio
async def test_process_loss_recovers_expired_claim_without_repeating_committed_action(monkeypatch, finish_todo):
    store = ApprovalStore()

    async def interrupted(card, inputs):
        assert card.card_id == CARD and card.lease_token == store.lease
        store.receipt = {"job_id": JOB, "commit": "a" * 40}
        raise asyncio.CancelledError

    dispatch = AsyncMock(side_effect=interrupted)
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    with pytest.raises(asyncio.CancelledError):
        await execution.execute_approved_card(CARD, TENANT)
    assert store.state == "claimed"
    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "note_only"}
    store.expired = True
    await execution.recover_approved_cards()
    assert store.state == "done"
    dispatch.assert_awaited_once()
    assert finish_todo.await_args.kwargs["receipt"] == store.receipt


@pytest.mark.asyncio
async def test_process_loss_before_commit_dispatches_again_on_expiry(monkeypatch, finish_todo):
    store = ApprovalStore()
    dispatch = AsyncMock(side_effect=[asyncio.CancelledError, {"job_id": JOB}])
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    with pytest.raises(asyncio.CancelledError):
        await execution.execute_approved_card(CARD, TENANT)
    first_token = store.lease
    store.expired = True
    await execution.recover_approved_cards()
    assert store.state == "done"
    assert dispatch.await_args.args[0].lease_token != first_token


@pytest.mark.asyncio
async def test_stale_worker_cannot_write_tool_effect():
    class Conn:
        async def fetchval(self, sql, *args):
            assert "FOR UPDATE" in sql
            assert "->>'lease_token' = $5" in sql
            assert "jsonb_typeof(approval_scope->'approval_receipt') IS DISTINCT FROM 'object'" in sql
            assert args == (CARD, TENANT, SESSION, "pipeline_runner_submit", "stale", APPROVER)
            return None

    card = execution.DirectExecution(CARD, TENANT, SESSION, APPROVER, "pipeline_runner_submit", "stale")
    with pytest.raises(execution.HTTPException, match="approval_card_claim_lost"):
        await execution.lock_direct_execution(Conn(), card)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["deploy_safe", "db_safe_write", "set_flag", None])
async def test_session_card_skips_direct_execution(monkeypatch, tool):
    store = ApprovalStore(tool=tool, direct_allowed=False)
    dispatch = AsyncMock()
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "note_only"}
    dispatch.assert_not_awaited()
    assert store.attempts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("receipt", "status", "reason"), [
    ({"job_id": JOB, "commit": "a" * 40}, "in_progress", f"검증 대기 · 작업 {JOB}"),
    ({"job_id": JOB, "submission_status": "reused"}, "in_progress", f"검증 대기 · 작업 {JOB}"),
    ({"document_key": "approval-flow", "revision_id": "revision-1"}, "completed", "실행 근거 · 문서 approval-flow"),
    ({"document_key": "approval-flow"}, "pending", ""),
    (None, "pending", ""),
])
async def test_receipt_records_effect_at_its_verified_stage(monkeypatch, receipt, status, reason):
    from app.services import runner_todo_sync

    monkeypatch.setattr(runner_todo_sync, "_lock", AsyncMock())
    save = AsyncMock()
    monkeypatch.setattr(runner_todo_sync, "_save", save)
    await runner_todo_sync.finish_direct_approval_todo(
        object(), SESSION, {"id": CARD, "action_summary": "승인 테스트"}, receipt=receipt,
    )
    save.assert_awaited_once()
    todo = save.await_args.kwargs
    assert (todo["value"], todo["status"], todo["source"]) == (CARD, status, "approved_card")
    assert todo["metadata"]["reason"] == reason


@pytest.mark.asyncio
async def test_expired_grant_retires_claim_without_dispatch(monkeypatch):
    store = ApprovalStore()
    store.state, store.expired, store.active = "claimed", True, False
    dispatch = AsyncMock()
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    await execution.recover_approved_cards()
    assert store.state == "expired"
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_endpoint_dispatches_committed_card_without_waiting_for_siblings(monkeypatch):
    from app.api import project_docs
    from app.core import db_pool
    from app.services import approval_card_withdraw

    succeeded = {"status": "succeeded", "tool": "pipeline_runner_submit", "job_id": JOB}

    class Pool:
        def acquire(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def fetchrow(self, sql, *args):
            if sql.startswith("SELECT id FROM"):
                return {"id": CARD}
            if "WITH cur AS" in sql:
                assert "'approval_execution', jsonb_build_object(" in sql
                return {
                    "id": CARD, "action_type": "next_step", "decision": "approved", "max_executions": 1,
                    "scope": "single", "requested_by": SESSION, "action_summary": "배포 승인",
                    "gate_source": "next_step", "tenant_id": TENANT,
                    "scope_json": '{"approval_execution": {"direct_allowed": true}}',
                }
            return None

        async def execute(self, sql, *args):
            if "INSERT INTO chat_messages" in sql:
                assert f"실행 근거 · 작업 {JOB}" in args[1]

        async def fetch(self, sql, *args):
            assert "approval_execution" in sql
            return [{"id": "sibling", "decision": "pending", "active": True, "source_message_id": "bubble"}]

    monkeypatch.setattr(db_pool, "get_pool", Pool)
    monkeypatch.setattr(approval_card_withdraw, "check_before_approval", AsyncMock(return_value=None))
    monkeypatch.setattr(project_docs, "_sync_changeset_card", AsyncMock(return_value=None))
    dispatch = AsyncMock(return_value=succeeded)
    monkeypatch.setattr(execution, "execute_approved_card", dispatch)
    response = await project_docs.approvals_decide(
        CARD, "approved", "", "single", 2, 1, False,
        {"tenant": {"id": TENANT}, "user": {"user_id": "admin"}, "membership": {"role": "owner"}},
        None,
    )
    dispatch.assert_awaited_once_with(CARD, TENANT)
    assert response["reaction_dispatch"] == succeeded


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pipeline_runner_submit", "pipeline_runner_approve", "canonical_document_register"])
async def test_dispatch_uses_registered_tool_and_bound_context(monkeypatch, tool):
    from app.api import pipeline_runner
    from app.services import (
        canonical_document_tools,
        direction_guard,
        go100_prod_tree_guard,
        live_trading_guard,
        tenant_usage_limits,
        tool_executor,
    )

    card = execution.DirectExecution(CARD, TENANT, SESSION, APPROVER, tool, "lease", ACTOR)
    receipt = {"document_key": DOCUMENT["document_key"]} if tool == "canonical_document_register" else {"job_id": JOB}

    for module in (direction_guard, live_trading_guard):
        monkeypatch.setattr(module, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(go100_prod_tree_guard, "check", Mock(return_value=None))
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    pool = SimpleNamespace(fetchval=AsyncMock(return_value=json.dumps(receipt)))
    monkeypatch.setattr(execution, "get_pool", lambda: pool)

    submit = AsyncMock(return_value=pipeline_runner.JobSubmitResponse(job_id=JOB, status="queued", message="queued"))
    approve = AsyncMock(return_value={"job_id": JOB, "action": "approve"})
    register = AsyncMock(return_value={"registered": True, **receipt})
    forbidden_api = AsyncMock(side_effect=AssertionError("HTTP handler should not be called"))
    monkeypatch.setattr(pipeline_runner, "submit_job", forbidden_api)
    monkeypatch.setattr(pipeline_runner, "approve_or_reject", forbidden_api)
    monkeypatch.setattr(pipeline_runner, "submit_runner_job", submit)
    monkeypatch.setattr(pipeline_runner, "decide_runner_job", approve)
    monkeypatch.setattr(canonical_document_tools, "register_document", register)
    inputs = {
        "pipeline_runner_submit": SUBMISSION,
        "pipeline_runner_approve": {"job_id": JOB, "action": "approve"},
        "canonical_document_register": DOCUMENT,
    }[tool]

    assert await execution._dispatch(card, inputs) == receipt
    forbidden_api.assert_not_awaited()
    assert execution.current_direct_execution.get() is None
    assert tool_executor.current_chat_session_id.get() == ""
    assert tool_executor.current_tenant_id.get() == ""
    if tool == "pipeline_runner_submit":
        req, context = submit.await_args.args
        assert req.session_id == SESSION and req.instruction == SUBMISSION["instruction"]
        assert context["membership"]["role"] == "owner"
    elif tool == "pipeline_runner_approve":
        job_id, req, context = approve.await_args.args
        assert job_id == JOB and req.action == "approve" and context["tenant"]["id"] == TENANT
    else:
        assert register.await_args.kwargs["tenant_id"] == TENANT
        assert register.await_args.kwargs["session_id"] == SESSION


@pytest.mark.asyncio
async def test_heartbeat_keeps_dispatch_valid_past_original_lease(monkeypatch, finish_todo):
    store = ApprovalStore()

    async def long_dispatch(card, inputs):
        for current_time in (30, 60, 90, 120, 150):
            store.renewed.clear()
            store.time = current_time
            await asyncio.wait_for(store.renewed.wait(), timeout=1)
        assert await execution.execute_approved_card(CARD, TENANT) == {"status": "note_only"}
        await execution.lock_direct_execution(store, card)
        return {"job_id": JOB}

    monkeypatch.setattr(execution, "_HEARTBEAT_SECONDS", 0.001)
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", long_dispatch)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result["status"] == "succeeded"
    finish_todo.assert_awaited_once()


@pytest.mark.asyncio
async def test_expired_worker_cannot_renew_or_finish_new_claim():
    store = ApprovalStore()
    await store.fetchrow(execution._CLAIM, CARD, TENANT, "old")
    store.expired = True
    await store.fetchrow(execution._CLAIM, CARD, TENANT, "new")
    assert await store.execute(execution._RENEW, CARD, "old") == "UPDATE 0"
    assert await store.execute(execution._FINISH, CARD, "old", '{"status":"failed"}') == "UPDATE 0"
    assert store.lease == "new" and store.state == "claimed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("response", "reason"), [
    ({"status": 409, "detail": {"code": "title_conflict"}}, "title_conflict"),
    ({"status": "blocked_dependency", "message": "dependency not ready"}, "blocked_dependency: dependency not ready"),
    ({"error": "invalid_input", "message": "bad schema"}, "invalid_input: bad schema"),
    ({"error": "permission_denied"}, "permission_denied"),
])
async def test_permanent_tool_error_finishes_without_retry(monkeypatch, finish_todo, response, reason):
    from app.services import tool_executor

    store = ApprovalStore()
    execute = AsyncMock(return_value=response)
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", execute)
    assert await execution.execute_approved_card(CARD, TENANT) == {"status": "failed", "reason": reason}
    assert store.attempts == 1 and store.state_fields["error_type"] == "ToolResultError"
    assert store.state_fields["error_message"] == reason
    finish_todo.assert_awaited_once()
    assert finish_todo.await_args.kwargs["failure"] == reason
    store.expired = True
    await execution.recover_approved_cards()
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_persisted_schema_fails_without_dispatch(monkeypatch, finish_todo):
    store = ApprovalStore()
    store.inputs = {"project": "AADS"}
    dispatch = AsyncMock()
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)
    assert await execution.execute_approved_card(CARD, TENANT) == {
        "status": "failed", "reason": "approval_card_invalid_input",
    }
    dispatch.assert_not_awaited()
    assert store.attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("crashed", [False, True])
async def test_three_attempts_exhaust_recovery_budget(monkeypatch, finish_todo, crashed):
    store = ApprovalStore()
    error = RuntimeError("x" * 700)
    dispatch = AsyncMock(side_effect=asyncio.CancelledError if crashed else error)
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)
    for attempt in range(3):
        if crashed:
            with pytest.raises(asyncio.CancelledError):
                await execution.execute_approved_card(CARD, TENANT)
        else:
            result = await execution.execute_approved_card(CARD, TENANT)
            assert result["status"] == ("retry" if attempt < 2 else "failed")
            assert store.state_fields["error_type"] == "RuntimeError"
            assert store.state_fields["error_message"] == "x" * 500
        store.expired = True
    await execution.recover_approved_cards()
    assert store.state == "failed"
    assert store.attempts == dispatch.await_count == 3
    finish_todo.assert_awaited_once()
    assert finish_todo.await_args.kwargs["failure"]


@pytest.mark.asyncio
async def test_tool_error_cannot_be_reported_as_success_with_receipt(monkeypatch, finish_todo):
    from app.services import tool_executor

    store = ApprovalStore()

    async def tool_returned_error(*args):
        store.receipt = {"job_id": JOB}
        return '{"error":"upstream failed"}'

    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(tool_executor.ToolExecutor, "execute", tool_returned_error)
    result = await execution.execute_approved_card(CARD, TENANT)
    assert result == {"status": "failed", "reason": "upstream failed"}
    assert finish_todo.await_args.kwargs == {"receipt": None, "failure": "upstream failed"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("policy", "policy_creator", "member", "expected"), [
    (False, None, None, "approval_card_permission_changed"),
    (False, None, {**MEMBER, "membership_role": "viewer"}, "approval_card_permission_changed"),
    (True, APPROVER, {**MEMBER, "user_role": "member"}, "approval_card_permission_changed"),
    (True, None, MEMBER, "approval_card_policy_disabled_or_expired"),
    (True, APPROVER, MEMBER, None),
])
async def test_authority_is_reloaded_after_approval(monkeypatch, finish_todo, policy, policy_creator, member, expected):
    store = ApprovalStore()
    if policy:
        store.decided_by = "policy:" + POLICY
    store.policy_created_by, store.member = policy_creator, member
    dispatch = AsyncMock(return_value={"job_id": JOB})
    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", dispatch)

    result = await execution.execute_approved_card(CARD, TENANT)
    if expected:
        assert result == {"status": "failed", "reason": expected}
        assert store.state_fields["error_type"] == "HTTPException"
        dispatch.assert_not_awaited()
    else:
        assert result["status"] == "succeeded"
        assert dispatch.await_args.args[0].context["user"]["user_id"] == APPROVER


@pytest.mark.asyncio
async def test_revocation_during_dispatch_is_checked_again_before_effect(monkeypatch, finish_todo):
    store = ApprovalStore()

    async def interrupted(card, inputs):
        store.member = None
        await execution.lock_direct_execution(store, card)
        pytest.fail("effect would run after membership was revoked")

    monkeypatch.setattr(execution, "get_pool", lambda: store)
    monkeypatch.setattr(execution, "_dispatch", interrupted)
    assert await execution.execute_approved_card(CARD, TENANT) == {
        "status": "failed", "reason": "approval_card_permission_changed",
    }


@pytest.mark.asyncio
async def test_failed_todo_stores_reason(monkeypatch):
    from app.services import runner_todo_sync

    monkeypatch.setattr(runner_todo_sync, "_lock", AsyncMock())
    save = AsyncMock()
    monkeypatch.setattr(runner_todo_sync, "_save", save)
    await runner_todo_sync.finish_direct_approval_todo(
        object(), SESSION, {"id": CARD, "action_summary": "승인 테스트"}, failure="permission changed",
    )
    assert save.await_args.kwargs["status"] == "failed"
    assert save.await_args.kwargs["source"] == "approved_card"
    assert save.await_args.kwargs["metadata"]["reason"] == "permission changed"


# PostgreSQL 은 `a->'k' - 'x'` 를 `a->('k' - 'x')` 로 묶지 않고 연산자 모호성 오류를 낸다
# (operator is not unique: unknown - unknown). 반드시 `(a->'k') - 'x'` 로 묶어야 한다.
_BARE_JSON_MINUS = re.compile(r"->>?\s*'[^'\n]*'\s*-\s*['$]")


def test_jsonb_minus_after_arrow_is_parenthesized_in_sql():
    source = Path(execution.__file__).read_text(encoding="utf-8")
    assert _BARE_JSON_MINUS.search(source) is None
    assert "((approval_scope->'approval_execution') - 'lease_token')" in execution._FINISH


def test_bare_jsonb_minus_detector_flags_unparenthesized_form():
    assert _BARE_JSON_MINUS.search("approval_scope->'approval_execution' - 'lease_token'")
    assert _BARE_JSON_MINUS.search("approval_scope->>'approval_execution' - $3")
    assert _BARE_JSON_MINUS.search("(approval_scope->'approval_execution') - 'lease_token'") is None
