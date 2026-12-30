"""End-to-end tests for bound push-only auto-continuation approval execution."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from dataclasses import replace
from uuid import UUID
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator

from app.api import pipeline_runner
from app.services import approval_card_execution as execution
from app.services import next_step_proposals as proposals
from app.services import runner_approval_continuation as continuation
from app.services import runner_approval_precheck as precheck
from app.services.tool_registry import _TOOLS
from app.services.runner_review_evidence import ReviewBinding

CARD = "ab081897-51b9-4a42-b22c-1158b8ac2260"
SESSION = "765160d6-facb-4de4-8b36-8591b9466d68"
OTHER_SESSION = "99999999-facb-4de4-8b36-8591b9466d68"
TENANT = "2d701a8c-0000-4000-8000-000000000001"
OTHER_TENANT = "2d701a8c-0000-4000-8000-000000000099"
APPROVER = "f1fd4f15-5ad1-4a08-b88e-442759f32b5f"
POLICY = "64b92711-4f78-4380-aac4-84e3b4ccca02"
REVIEW_ID = "11111111-2222-4333-8444-555555555555"
OTHER_REVIEW_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
JOB = "runner-aabbccdd"
REQUEST_ID = "25a3401b-1c4e-4d2b-81f7-945be894c314"
SHA = "a" * 40
ALT_SHA = "b" * 40
DIFF = "diff --git a/app/services/helper.py b/app/services/helper.py\n@@ -1 +1 @@\n-x = 0\n+x = 1"
ALT_DIFF = "diff --git a/app/services/helper.py b/app/services/helper.py\n+x = 2\n"
DIFF_SHA = continuation.compute_diff_sha256(DIFF)
ALT_DIFF_SHA = continuation.compute_diff_sha256(ALT_DIFF)

ELIGIBLE_INSTRUCTION = (
    "PUSH_ONLY: true\n"
    "DEPLOY_POLICY: push_only\n"
    "AUTO_CONTINUE_PUSH_ONLY: true\n"
    "TITLE: 안전한 헬퍼 정리\n"
    "TARGET_FILES: app/services/helper.py\n"
)

MEMBER = {
    "email": "ceo@example.test",
    "user_role": "ceo",
    "membership_id": "member-id",
    "membership_role": "owner",
    "tenant_kind": "internal",
}


def _make_job(**overrides):
    job = {
        "job_id": JOB,
        "tenant_id": TENANT,
        "project": "AADS",
        "status": "awaiting_approval",
        "phase": "awaiting_approval",
        "instruction": ELIGIBLE_INSTRUCTION,
        "chat_session_id": SESSION,
        "commit_hash": SHA,
        "review_request_id": UUID(REQUEST_ID),
        "review_verdict": "APPROVE",
        "review_needs_retry": False,
        "review_flag_category": None,
        "runner_host": "test-host",
        "runner_pid": None,
        "started_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "git_diff": DIFF,
        "actual_changed_files": ["app/services/helper.py"],
    }
    job.update(overrides)
    return job


def _make_review(**overrides):
    review = {
        "id": REVIEW_ID,
        "verdict": "APPROVE",
        "score": 0.95,
        "flag_category": None,
        "needs_retry": False,
        "failure_stage": None,
        "feedback": {"summary": "looks good"},
        "binding": ReviewBinding(
            JOB, TENANT, SESSION, REQUEST_ID, REVIEW_ID, SHA, DIFF_SHA,
            continuation.compute_diff_sha256(ELIGIBLE_INSTRUCTION), ("app/services/helper.py",),
        ),
    }
    review.update(overrides)
    return review


def test_unattested_and_incomplete_review_rows_fail_closed():
    review = _make_review()
    del review["binding"]
    review["feedback"].update(trusted_binding=True, commit_sha=SHA, diff_sha256=DIFF_SHA)
    assert continuation.extract_review_evidence(review) is None
    for key in ("id", "verdict", "needs_retry", "flag_category", "feedback"):
        review = _make_review()
        del review[key]
        assert continuation.extract_review_evidence(review) is None
    assert continuation.extract_review_evidence(_make_review(needs_retry=None)) is None


# ── 1. Schema & Structured Input Validation ──────────────────────────────


def test_tool_schema_accepts_full_binding_and_preserves_manual_contract():
    schema = _TOOLS["pipeline_runner_approve"]["input_schema"]
    validator = Draft202012Validator({**schema, "additionalProperties": False})

    # Manual contract preserved
    assert validator.is_valid({"job_id": JOB, "action": "approve"})
    assert validator.is_valid({"job_id": JOB, "action": "reject", "feedback": "no"})

    # Bound auto-continuation contract accepted
    assert validator.is_valid({
        "job_id": JOB,
        "action": "approve",
        "expected_commit_sha": SHA,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    })

    # Short SHA, invalid diff hash, invalid review_id, or unknown fields rejected
    assert not validator.is_valid({
        "job_id": JOB, "action": "approve",
        "expected_commit_sha": "a" * 7,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    })
    assert not validator.is_valid({
        "job_id": JOB, "action": "approve",
        "expected_commit_sha": SHA,
        "expected_diff_sha256": "z" * 64,
        "review_id": REVIEW_ID,
    })
    assert not validator.is_valid({
        "job_id": JOB, "action": "approve",
        "expected_commit_sha": SHA,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": "not-a-uuid",
    })
    assert not validator.is_valid({
        "job_id": JOB, "action": "approve", "unexpected": True,
    })


# ── 2. Candidate Builder & Eligibility Rules ─────────────────────────────


def test_build_continuation_card_candidate_produces_bound_step():
    candidate = continuation.build_continuation_card_candidate(
        job=_make_job(), review=_make_review(),
    )
    assert candidate is not None
    assert candidate["tool"] == "pipeline_runner_approve"
    assert candidate["tool_input"] == {
        "job_id": JOB,
        "action": "approve",
        "expected_commit_sha": SHA,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    }
    assert candidate["runner_approval"] == {
        "job_id": JOB,
        "push_only": True,
        "auto_continue": True,
        "expected_commit_sha": SHA,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    }

    step = proposals._normalize(candidate, 0)
    metadata = proposals._card_policy_metadata(step)
    metadata["runner_approval"] = candidate["runner_approval"]
    payload = execution.direct_payload(step, metadata)
    assert payload == {
        "exec_tool": "pipeline_runner_approve",
        "exec_input": candidate["tool_input"],
    }


@pytest.mark.parametrize("instruction", [
    "DEPLOY_POLICY: push_only\nAUTO_CONTINUE_PUSH_ONLY: true\nTITLE: no push_only",
    "PUSH_ONLY: true\nAUTO_CONTINUE_PUSH_ONLY: true\nTITLE: no deploy_policy",
    "PUSH_ONLY: true\nDEPLOY_POLICY: push_only\nTITLE: no auto_continue",
    ELIGIBLE_INSTRUCTION + "STOP_AT_AWAITING_APPROVAL: true\n",
    ELIGIBLE_INSTRUCTION + "DEPLOY_ONLY: true\n",
    ELIGIBLE_INSTRUCTION + "ALTER TABLE pipeline_jobs ADD COLUMN x text\n",
    ELIGIBLE_INSTRUCTION + "자격증명 vault 수정\n",
])
def test_candidate_builder_excludes_ineligible_instructions(instruction):
    assert continuation.build_continuation_card_candidate(
        job=_make_job(instruction=instruction), review=_make_review(),
    ) is None


@pytest.mark.parametrize("protected_file", [
    "app/services/live_trading_guard.py",
    "app/services/next_step_proposals.py",
    "app/services/approval_card_execution.py",
    "app/api/pipeline_runner.py",
    "app/auth.py",
    "migrations/099_test.sql",
])
def test_candidate_builder_excludes_protected_paths(protected_file):
    assert continuation.build_continuation_card_candidate(
        job=_make_job(actual_changed_files=[protected_file]),
        review=_make_review(),
    ) is None


@pytest.mark.parametrize("review", [
    None,
    _make_review(verdict="FLAG"),
    _make_review(needs_retry=True),
    _make_review(flag_category="CODE_QUALITY"),
    _make_review(binding=None),
    _make_review(binding=replace(_make_review()["binding"], diff_sha256="")),
    _make_review(binding=replace(_make_review()["binding"], commit_sha="")),
    _make_review(binding=replace(_make_review()["binding"], commit_sha=ALT_SHA)),
    _make_review(binding=replace(_make_review()["binding"], diff_sha256=ALT_DIFF_SHA)),
])
def test_candidate_builder_excludes_missing_or_mismatched_review_evidence(review):
    assert continuation.build_continuation_card_candidate(
        job=_make_job(), review=review,
    ) is None


def test_direct_payload_rejects_auto_continue_without_complete_binding():
    step = proposals._normalize({
        "title": "자동 승인",
        "tool": "pipeline_runner_approve",
        "tool_input": {"job_id": JOB, "action": "approve"},
        "detail": "작업 승인",
    }, 0)
    metadata = proposals._card_policy_metadata(step)
    metadata["runner_approval"] = {"job_id": JOB, "push_only": True, "auto_continue": True}
    assert execution.direct_payload(step, metadata) == {}

    # Mismatched metadata vs tool_input also rejected
    step_mismatch = proposals._normalize({
        "title": "자동 승인",
        "tool": "pipeline_runner_approve",
        "tool_input": {
            "job_id": JOB,
            "action": "approve",
            "expected_commit_sha": SHA,
            "expected_diff_sha256": DIFF_SHA,
            "review_id": REVIEW_ID,
        },
        "detail": "작업 승인",
    }, 0)
    metadata_mismatch = proposals._card_policy_metadata(step_mismatch)
    metadata_mismatch["runner_approval"] = {
        "job_id": JOB,
        "push_only": True,
        "auto_continue": True,
        "expected_commit_sha": ALT_SHA,
        "expected_diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    }
    assert execution.direct_payload(step_mismatch, metadata_mismatch) == {}


# ── 3. End-to-End Executor -> decide_runner_job Integration Mock ─────────


class IntegrationStore:
    """In-memory transactional store driving real execute_approved_card -> ToolExecutor -> decide_runner_job."""

    def __init__(self, *, job=None, review=None, inputs=None, runner_approval=None, decided_by=None):
        self.job = _make_job() if job is None else dict(job)
        from tests.unit.test_runner_review_evidence import seeded_projection

        self.projection = seeded_projection(_make_job(), review or _make_review())
        self.db = self.projection.db
        self.card_state = "pending"
        self.lease_token = None
        self.lease_expired = False
        self.card_active = True
        self.receipt = None
        self.attempts = 0
        self.state_fields: dict = {}
        self.decided_by = f"policy:{POLICY}" if decided_by is None else decided_by
        self.policy_enabled = True
        self.policy_expired = False
        self.policy_created_by = APPROVER
        self.member = dict(MEMBER)
        self.inputs = (
            {
                "job_id": JOB,
                "action": "approve",
                "expected_commit_sha": SHA,
                "expected_diff_sha256": DIFF_SHA,
                "review_id": REVIEW_ID,
            }
            if inputs is None
            else dict(inputs)
        )
        self.runner_approval = (
            {
                "job_id": JOB,
                "push_only": True,
                "auto_continue": True,
                "expected_commit_sha": SHA,
                "expected_diff_sha256": DIFF_SHA,
                "review_id": REVIEW_ID,
            }
            if runner_approval is None
            else dict(runner_approval)
        )
        self.on_lock_direct = None
        self.on_job_updated = None
        self.update_calls = 0

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def fetch(self, sql, *args):
        if "FROM agent_permission_requests" in sql:
            ready = (
                self.card_state == "pending"
                or (self.card_state in {"claimed", "retry"} and self.lease_expired)
            )
            return [{"id": CARD, "tenant_id": TENANT}] if ready else []
        return []

    async def fetchrow(self, sql, *args):
        if sql == execution._CLAIM:
            card_id, tenant_id, token = args
            if (card_id, tenant_id) != (CARD, TENANT):
                return None
            if self.card_state != "pending" and not (
                self.card_state in {"claimed", "retry"} and self.lease_expired
            ):
                return None
            self.card_state = "claimed"
            self.lease_token = token
            self.lease_expired = False
            return {
                "id": CARD,
                "requested_by": SESSION,
                "decided_by": self.decided_by,
                "action_summary": "Push-only 후속 승인",
                "decided_at": None,
                "active": self.card_active,
                "scope_json": json.dumps({
                    "exec_tool": "pipeline_runner_approve",
                    "exec_input": self.inputs,
                    "runner_approval": self.runner_approval,
                    "approval_execution": {
                        **self.state_fields,
                        "attempt_count": self.attempts,
                        "direct_allowed": True,
                    },
                    "approval_receipt": self.receipt,
                }),
            }
        if "FROM tenant_memberships" in sql:
            tenant_id, user_id = args
            if tenant_id != TENANT or user_id != APPROVER or not self.member:
                return None
            return self.member
        if "FROM pipeline_jobs" in sql and "FOR UPDATE" in sql:
            job_id, tenant_id = args
            if self.job["job_id"] == job_id and self.job["tenant_id"] == tenant_id:
                return dict(self.job)
            return None
        if "SELECT project FROM pipeline_jobs" in sql:
            job_id, tenant_id = args
            if self.job["job_id"] == job_id and self.job["tenant_id"] == tenant_id:
                return {"project": self.job["project"]}
            return None
        if "FROM code_reviews" in sql or "FROM runner_review_evidence" in sql:
            return await self.projection.fetchrow(sql, *args)
        raise AssertionError(f"Unexpected fetchrow SQL: {sql}")

    async def fetchval(self, sql, *args):
        if sql == execution._RECEIPT:
            return json.dumps(self.receipt) if self.receipt is not None else None
        if sql == execution._START_ATTEMPT:
            card_id, token, limit = args
            if card_id != CARD or token != self.lease_token or self.card_state != "claimed" or self.lease_expired:
                return None
            if self.attempts >= limit:
                return None
            self.attempts += 1
            return self.attempts
        if "FROM session_auto_approve_policies" in sql:
            policy_id, tenant_id, session_id = args
            if (
                policy_id == POLICY
                and tenant_id == TENANT
                and session_id == SESSION
                and self.policy_enabled
                and not self.policy_expired
            ):
                return self.policy_created_by
            return None
        if "SELECT 1 FROM agent_permission_requests" in sql:
            if self.on_lock_direct:
                self.on_lock_direct()
            card_id, tenant_id, session_id, tool, token, decided_by, *binding = args
            ok = (
                card_id == CARD
                and tenant_id == TENANT
                and session_id == SESSION
                and tool == "pipeline_runner_approve"
                and token == self.lease_token
                and decided_by == self.decided_by
                and self.card_state == "claimed"
                and not self.lease_expired
                and self.card_active
                and self.receipt is None
                and (not binding or json.loads(binding[0]) == self.inputs)
            )
            return 1 if ok else None
        if "information_schema.columns" in sql:
            return True
        if "to_regclass" in sql:
            return await self.projection.fetchval(sql, *args)
        raise AssertionError(f"Unexpected fetchval SQL: {sql}")

    async def execute(self, sql, *args):
        if sql == execution._RENEW:
            return "UPDATE 1" if args == (CARD, self.lease_token) and self.card_state == "claimed" else "UPDATE 0"
        if sql == execution._FINISH:
            card_id, token, state_json = args
            if card_id != CARD or token != self.lease_token or self.card_state != "claimed":
                return "UPDATE 0"
            state = json.loads(state_json)
            self.card_state = state["status"]
            self.lease_token = None
            self.state_fields.update(state)
            return "UPDATE 1"
        if "jsonb_build_object('approval_receipt'" in sql:
            card_id, token, receipt_json = args
            if card_id != CARD or token != self.lease_token or self.card_state != "claimed":
                return "UPDATE 0"
            self.receipt = json.loads(receipt_json)
            return "UPDATE 1"
        if "UPDATE runner_review_evidence" in sql:
            return await self.projection.execute(sql, *args)
        if "UPDATE pipeline_jobs" in sql:
            job_id = args[0]
            new_status = args[1]
            tenant_id = args[-1]
            if (
                self.job["job_id"] == job_id
                and self.job["tenant_id"] == tenant_id
                and self.job["status"] == "awaiting_approval"
            ):
                self.job["status"] = new_status
                self.update_calls += 1
                if self.on_job_updated:
                    self.on_job_updated()
                return "UPDATE 1"
            return "UPDATE 0"
        raise AssertionError(f"Unexpected execute SQL: {sql}")


@pytest.fixture()
def patch_integration(monkeypatch):
    from app.core import db_pool
    from app.services import (
        autonomy_gate,
        direction_guard,
        e2e_verify,
        go100_prod_tree_guard,
        live_trading_guard,
        pipeline_runner_service,
        runner_todo_sync,
        spec_ref,
        tenant_usage_limits,
    )

    finish_todo = AsyncMock()
    monkeypatch.setattr(runner_todo_sync, "finish_direct_approval_todo", finish_todo)
    monkeypatch.setattr(direction_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(live_trading_guard, "check", AsyncMock(return_value=None))
    monkeypatch.setattr(go100_prod_tree_guard, "check", Mock(return_value=None))
    monkeypatch.setattr(tenant_usage_limits, "check_tenant_usage_limit", AsyncMock())
    monkeypatch.setattr(e2e_verify, "apply_screen_approval_gate", AsyncMock())
    monkeypatch.setattr(pipeline_runner_service, "_update_linked_goal_state", AsyncMock())
    monkeypatch.setattr(spec_ref, "check_spec_warning", AsyncMock(return_value=None))
    monkeypatch.setattr(autonomy_gate, "record_task_result", AsyncMock())

    def bind(store: IntegrationStore):
        monkeypatch.setattr(execution, "get_pool", lambda: store)
        monkeypatch.setattr(db_pool, "get_pool", lambda: store)
        return finish_todo

    return bind


@pytest.mark.asyncio
async def test_e2e_bound_auto_approval_succeeds(patch_integration):
    store = IntegrationStore()
    finish_todo = patch_integration(store)

    result = await execution.execute_approved_card(CARD, TENANT)

    assert result == {
        "status": "succeeded",
        "tool": "pipeline_runner_approve",
        "job_id": JOB,
        "commit": SHA,
        "diff_sha256": DIFF_SHA,
        "review_id": REVIEW_ID,
    }
    assert store.job["status"] == "approved"
    assert store.card_state == "done"
    assert store.update_calls == 1
    finish_todo.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mutate", "expected_snippet"), [
    (lambda s: s.job.__setitem__("commit_hash", ALT_SHA), "증거가 없습니다"),
    (lambda s: s.job.__setitem__("git_diff", ALT_DIFF), "증거가 없습니다"),
    (lambda s: s.db.execute("UPDATE code_reviews SET id=?", (OTHER_REVIEW_ID,)), "증거가 없습니다"),
    (lambda s: s.db.execute("UPDATE runner_review_evidence SET commit_sha=?", (ALT_SHA,)), "증거가 없습니다"),
    (lambda s: s.db.execute("UPDATE runner_review_evidence SET diff_sha256=?", (ALT_DIFF_SHA,)), "증거가 없습니다"),
    (lambda s: s.db.execute("DELETE FROM runner_review_evidence"), "증거가 없습니다"),
    (lambda s: s.db.execute("DELETE FROM code_reviews"), "AI 리뷰 결과가 없습니다"),
    (lambda s: s.job.__setitem__("instruction", ELIGIBLE_INSTRUCTION + "STOP_AT_AWAITING_APPROVAL: true\n"), "stop_at_awaiting_approval"),
    (lambda s: s.job.__setitem__("actual_changed_files", ["app/services/live_trading_guard.py"]), "protected_path"),
])
async def test_e2e_candidate_swap_or_missing_evidence_rejects_permanently(
    patch_integration, mutate, expected_snippet,
):
    store = IntegrationStore()
    mutate(store)
    patch_integration(store)

    result = await execution.execute_approved_card(CARD, TENANT)

    assert result["status"] == "failed"
    assert expected_snippet in result["reason"]
    assert store.job["status"] == "awaiting_approval"
    assert store.receipt is None
    assert store.update_calls == 0


@pytest.mark.asyncio
async def test_e2e_policy_card_missing_binding_inputs_fails_before_dispatch(patch_integration):
    store = IntegrationStore(inputs={"job_id": JOB, "action": "approve"})
    patch_integration(store)

    result = await execution.execute_approved_card(CARD, TENANT)

    assert result == {"status": "failed", "reason": "approval_card_candidate_binding_missing"}
    assert store.job["status"] == "awaiting_approval"
    assert store.update_calls == 0


@pytest.mark.asyncio
async def test_e2e_policy_revoked_during_dispatch_blocks_in_transaction(patch_integration):
    store = IntegrationStore()
    store.on_lock_direct = lambda: setattr(store, "policy_enabled", False)
    patch_integration(store)

    result = await execution.execute_approved_card(CARD, TENANT)

    assert result == {"status": "failed", "reason": "approval_card_policy_disabled_or_expired"}
    assert store.job["status"] == "awaiting_approval"
    assert store.update_calls == 0


@pytest.mark.asyncio
async def test_e2e_policy_expired_blocks_before_dispatch(patch_integration):
    store = IntegrationStore()
    store.policy_expired = True
    patch_integration(store)

    result = await execution.execute_approved_card(CARD, TENANT)

    assert result == {"status": "failed", "reason": "approval_card_policy_disabled_or_expired"}
    assert store.job["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_e2e_tenant_and_session_mismatch_rejected(patch_integration):
    # Wrong tenant on job
    store_tenant = IntegrationStore(job=_make_job(tenant_id=OTHER_TENANT))
    patch_integration(store_tenant)
    res_tenant = await execution.execute_approved_card(CARD, TENANT)
    assert res_tenant["status"] == "failed"
    assert store_tenant.job["status"] == "awaiting_approval"

    # Wrong session on job
    store_session = IntegrationStore(job=_make_job(chat_session_id=OTHER_SESSION))
    patch_integration(store_session)
    res_session = await execution.execute_approved_card(CARD, TENANT)
    assert res_session == {"status": "failed", "reason": "approval_card_job_scope_changed"}
    assert store_session.job["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_e2e_restart_after_committed_receipt_finishes_without_duplicate_decision(patch_integration):
    store = IntegrationStore()
    finish_todo = patch_integration(store)

    # First run commits job + receipt, then simulates worker crash before _finish
    original_execute = store.execute

    async def crash_on_finish(sql, *args):
        if sql == execution._FINISH:
            raise asyncio.CancelledError("simulated process restart")
        return await original_execute(sql, *args)

    store.execute = crash_on_finish
    with pytest.raises(asyncio.CancelledError):
        await execution.execute_approved_card(CARD, TENANT)

    assert store.job["status"] == "approved"
    assert store.receipt is not None
    assert store.update_calls == 1

    # Restore normal execute, expire lease, run recovery
    store.execute = original_execute
    store.lease_expired = True
    await execution.recover_approved_cards()

    assert store.card_state == "done"
    assert store.update_calls == 1
    finish_todo.assert_awaited_once()


@pytest.mark.asyncio
async def test_e2e_concurrent_duplicate_execution_runs_exactly_once(patch_integration):
    store = IntegrationStore()
    patch_integration(store)

    res1, res2 = await asyncio.gather(
        execution.execute_approved_card(CARD, TENANT),
        execution.execute_approved_card(CARD, TENANT),
    )
    statuses = sorted([res1["status"], res2["status"]])
    assert statuses == ["note_only", "succeeded"]
    assert store.job["status"] == "approved"
    assert store.update_calls == 1


@pytest.mark.asyncio
async def test_manual_approve_preserves_legacy_contract_without_binding(patch_integration):
    legacy_review = {
        "id": REVIEW_ID,
        "verdict": "APPROVE",
        "score": 0.9,
        "flag_category": None,
        "needs_retry": False,
        "feedback": {"summary": "legacy review without commit_sha/diff_sha256"},
    }
    store = IntegrationStore(
        job=_make_job(instruction="TITLE: 일반 배포 작업"),
        review=legacy_review,
    )
    patch_integration(store)

    context = {
        "tenant": {"id": TENANT, "kind": "internal"},
        "user": {"user_id": APPROVER, "email": MEMBER["email"], "user_role": "ceo"},
        "membership": {"role": "owner"},
    }
    req = pipeline_runner.JobApproveRequest(action="approve", feedback="수동 승인")
    response = await pipeline_runner.decide_runner_job(JOB, req, context)

    assert response["job_id"] == JOB
    assert response["action"] == "approve"
    assert store.job["status"] == "approved"


def test_precheck_candidate_binding_rejects_stale_or_missing_evidence():
    review = _make_review()
    ok_checks = precheck.evaluate_approval_gates(
        deploy_only=False,
        git_diff=DIFF,
        commit_hash=SHA,
        changed_files=["app/services/helper.py"],
        review=review,
        expected_commit_sha=SHA,
        expected_diff_sha256=DIFF_SHA,
        expected_review_id=REVIEW_ID,
        require_review_binding=True,
    )
    assert precheck.first_failure(ok_checks) is None

    # Candidate diff changed after review
    bad_checks = precheck.evaluate_approval_gates(
        deploy_only=False,
        git_diff=ALT_DIFF,
        commit_hash=SHA,
        changed_files=["app/services/helper.py"],
        review=review,
        expected_commit_sha=SHA,
        expected_diff_sha256=ALT_DIFF_SHA,
        expected_review_id=REVIEW_ID,
        require_review_binding=True,
    )
    failed = precheck.first_failure(bad_checks)
    assert failed is not None and failed["key"] == "candidate_binding"


@pytest.mark.asyncio
async def test_adjudicate_review_persists_commit_sha_and_diff_sha256_in_code_reviews(monkeypatch):
    from app.core import db_pool

    inserted_feedback = []

    class FakeConn:
        @asynccontextmanager
        async def transaction(self):
            yield self

        async def fetchrow(self, sql, *args):
            if "FROM pipeline_jobs" in sql:
                return {
                    "job_id": JOB,
                    "project": "AADS",
                    "status": "review_hold",
                    "phase": "review_hold",
                    "chat_session_id": SESSION,
        "tenant_id": TENANT,
                    "session_tenant_id": TENANT,
                    "commit_hash": SHA,
                    "git_diff": DIFF,
                    "review_flag_category": "REVIEW_DIFF_TRUNCATED",
                    "review_retry_count": 0,
                    "error_detail": None,
                }
            return None

        async def execute(self, sql, *args):
            if "INSERT INTO code_reviews" in sql:
                inserted_feedback.append(json.loads(args[2]))
            return "UPDATE 1"

    class FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield FakeConn()

    monkeypatch.setattr(db_pool, "get_pool", lambda: FakePool())
    req = pipeline_runner.PipelineReviewAdjudicateRequest(
        caller_session_id=SESSION,
        expected_commit_sha=SHA,
        expected_diff_sha256=DIFF_SHA,
        verdict="APPROVE",
        findings="verified diff",
    )
    context = {"tenant": {"id": TENANT}}
    resp = await pipeline_runner.adjudicate_review_from_origin_session(JOB, req, context)

    assert resp["verdict"] == "APPROVE"
    assert len(inserted_feedback) == 1
    assert inserted_feedback[0]["commit_sha"] == SHA
    assert inserted_feedback[0]["diff_sha256"] == DIFF_SHA
