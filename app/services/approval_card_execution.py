"""Execute a directly approved next-step card with a fenced lease and durable receipt."""
from __future__ import annotations

import asyncio
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any
from uuid import uuid4

import structlog
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.db_pool import get_pool

logger = structlog.get_logger(__name__)

_DIRECT_TOOLS = {"pipeline_runner_submit", "pipeline_runner_approve", "canonical_document_register"}
MAX_ATTEMPTS = 3
_HEARTBEAT_SECONDS = 30
_MAX_INPUT_BYTES = 272 * 1024  # A 256 KiB canonical document and its metadata.
_SECRET_KEY = re.compile(r"password|passwd|passphrase|token|secret|apikey|credential|privatekey|authorization")
_DEPLOY_HEADER = re.compile(r"(?im)^[ \t]*(DEPLOY_ONLY|DEPLOY_POLICY|DEPLOY|PUSH_ONLY)[ \t]*:[ \t]*([^\r\n]*)")
_SAFE_HEADERS = {
    "DEPLOY_ONLY": {"false"}, "DEPLOY_POLICY": {"push_only", "none", "block"},
    "DEPLOY": {"false"}, "PUSH_ONLY": {"true"},
}


def push_only_instruction(instruction: str) -> bool:
    from app.services.e2e_verify import instruction_is_push_only

    headers = [(name.upper(), value.strip().lower()) for name, value in _DEPLOY_HEADER.findall(instruction)]
    return (
        any((name, value) in {("PUSH_ONLY", "true"), ("DEPLOY_POLICY", "push_only")} for name, value in headers)
        and all(value in _SAFE_HEADERS[name] for name, value in headers)
        and instruction_is_push_only(instruction)
    )


def _contains_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _SECRET_KEY.search(re.sub(r"[^a-z]", "", key.lower())) or _contains_secret(nested)
            for key, nested in value.items()
        )
    if isinstance(value, list):
        return any(_contains_secret(item) for item in value)
    return False


def direct_payload(step: dict, metadata: dict) -> dict:
    """Keep only bound, registry-validated inputs for directly executable cards."""
    tool, inputs = metadata["policy_tool_raw"], step.get("tool_input")
    if tool not in _DIRECT_TOOLS or not isinstance(inputs, dict):
        return {}

    from app.services.next_step_proposals import approval_class

    try:
        encoded = json.dumps(inputs, ensure_ascii=False, allow_nan=False)
        if (
            len(encoded.encode("utf-8")) > _MAX_INPUT_BYTES
            or _contains_secret(inputs)
            or not _valid_tool_input(tool, inputs)
        ):
            return {}
    except (AttributeError, TypeError, ValueError, RecursionError):
        return {}

    if tool == "pipeline_runner_submit" and (
        step.get("approval_class") != "approve"
        or approval_class({**step, "detail": inputs["instruction"]})[0] != "approve"
        or metadata["runner_policy"]["mentions_migration"]
        or not push_only_instruction(inputs["instruction"])
    ):
        return {}
    if tool == "pipeline_runner_approve":
        runner_meta = metadata.get("runner_approval")
        if inputs["action"] != "approve" or not isinstance(runner_meta, dict):
            return {}
        if runner_meta.get("job_id") and runner_meta.get("job_id") != inputs.get("job_id"):
            return {}
        from app.services.runner_approval_continuation import (
            normalize_commit_sha,
            normalize_diff_sha256,
            normalize_review_id,
        )

        binding_keys = ("expected_commit_sha", "expected_diff_sha256", "review_id")
        has_binding = (
            runner_meta.get("auto_continue") is True
            or any(key in inputs for key in binding_keys)
            or any(key in runner_meta for key in binding_keys)
        )
        if has_binding:
            sha = normalize_commit_sha(inputs.get("expected_commit_sha"))
            diff_hash = normalize_diff_sha256(inputs.get("expected_diff_sha256"))
            review_id = normalize_review_id(inputs.get("review_id"))
            if not (sha and diff_hash and review_id):
                return {}
            meta_pairs = (
                ("expected_commit_sha", sha, normalize_commit_sha),
                ("expected_diff_sha256", diff_hash, normalize_diff_sha256),
                ("review_id", review_id, normalize_review_id),
            )
            for key, normalized, normalizer in meta_pairs:
                if key in runner_meta and normalizer(runner_meta.get(key)) != normalized:
                    return {}
            inputs = {
                **inputs,
                "expected_commit_sha": sha,
                "expected_diff_sha256": diff_hash,
                "review_id": review_id,
            }
    if tool == "canonical_document_register" and step.get("approval_class") != "approve":
        return {}
    return {"exec_tool": tool, "exec_input": inputs}


def _valid_tool_input(tool: str, inputs: Any) -> bool:
    from jsonschema import Draft202012Validator

    from app.services.tool_registry import _TOOLS

    schema = _TOOLS[tool]["input_schema"]
    return Draft202012Validator({**schema, "additionalProperties": False}).is_valid(inputs)


@dataclass(frozen=True)
class DirectExecution:
    card_id: str
    tenant_id: str
    session_id: str
    decided_by: str
    tool: str
    lease_token: str
    context: dict | None = None
    manager_session_id: str | None = None


current_direct_execution: ContextVar[DirectExecution | None] = ContextVar(
    "current_direct_approval_execution", default=None
)


async def _execution_context(conn, card: DirectExecution, *, lock: bool = False) -> dict:
    """Reconstruct the approver from the live tenant membership and user rows."""
    if card.decided_by.startswith("manager:"):
        from app.services.approval_card_manager import recheck_managed_execution

        # The last reservation may have spent the entire budget. Check the
        # exact grant that funded it, including at the effect/receipt lock.
        return await recheck_managed_execution(
            conn, card.tenant_id, card.card_id, lock=lock, manager_session_id=card.manager_session_id,
            expected_decider=card.decided_by, direct=card,
        )
    policy_approval = card.decided_by.startswith("policy:")
    user_id = card.decided_by
    if policy_approval:
        user_id = await conn.fetchval(
            """
            SELECT created_by FROM session_auto_approve_policies
            WHERE id::text = $1 AND tenant_id = $2::uuid AND session_id = $3::uuid
              AND enabled AND (expires_at IS NULL OR expires_at > clock_timestamp())
            """ + (" FOR SHARE" if lock else ""),
            user_id.removeprefix("policy:"), card.tenant_id, card.session_id,
        )
        if not user_id:
            raise HTTPException(403, "approval_card_policy_disabled_or_expired")

    return await approver_context(conn, card.tenant_id, user_id, policy_approval=policy_approval, lock=lock)


async def approver_context(conn, tenant_id, user_id, *, policy_approval, lock):
    from app.auth import ADMIN_EMAIL, TenantRole, _is_internal_tenant_principal, tenant_role_allows
    from app.services.work_recipe.registration import is_human_principal

    row = await conn.fetchrow(
        """
        SELECT u.email, u.role AS user_role, m.id::text AS membership_id,
               m.role AS membership_role, t.kind AS tenant_kind
        FROM tenant_memberships m
        JOIN saas_users u ON u.id = m.user_id
        JOIN tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = $1::uuid AND m.user_id = $2
          AND m.status = 'active' AND m.deleted_at IS NULL
          AND COALESCE(u.status, 'active') = 'active' AND u.deleted_at IS NULL
          AND t.status = 'active' AND t.deleted_at IS NULL
        """ + (" FOR SHARE OF m, u, t" if lock else ""),
        tenant_id, user_id,
    )
    denied = HTTPException(403, "approval_card_permission_changed")
    if not row:
        raise denied

    email, user_role = row["email"], row["user_role"]
    membership_role, tenant_kind = row["membership_role"], row["tenant_kind"]
    internal = tenant_kind == "internal"
    is_admin = bool(ADMIN_EMAIL and str(email).strip().lower() == ADMIN_EMAIL.strip().lower())
    internal_principal = _is_internal_tenant_principal(email, user_role)
    context = {
        "tenant": {"id": tenant_id, "kind": tenant_kind},
        "user": {"user_id": user_id, "email": email, "user_role": user_role,
                 "is_admin": is_admin, "is_internal_admin": internal_principal},
        "membership": {"id": row["membership_id"], "role": membership_role, "user_id": user_id},
    }
    if not is_human_principal(context) or not tenant_role_allows(
        membership_role, TenantRole.ADMIN if internal or policy_approval else TenantRole.MEMBER,
    ):
        raise denied
    if internal and not internal_principal:
        raise denied
    if policy_approval and not (is_admin or user_role in {"ceo", "admin"}):
        raise denied
    return context


# The effect and its receipt share the transaction that holds these locks.
async def lock_direct_execution(conn, card: DirectExecution, *, binding: dict | None = None) -> None:
    match = ""
    args = (card.card_id, card.tenant_id, card.session_id, card.tool, card.lease_token, card.decided_by)
    if binding is not None:
        match = "AND approval_scope->'exec_input' @> $7::jsonb"
        args += (json.dumps(binding),)
    if card.decided_by.startswith("manager:"):
        args += (card.manager_session_id,)
        match += f" AND approval_scope->>'manager_session_id' = ${len(args)} AND approval_scope->>'scope' = 'single'"
    if not await conn.fetchval(
        f"""
        SELECT 1 FROM agent_permission_requests
        WHERE id = $1::uuid AND tenant_id = $2::uuid AND requested_by = $3
          AND gate_source='next_step' AND action_type='next_step'
          AND approval_scope->>'exec_tool' = $4 AND decided_by = $6
          AND approval_scope->'approval_execution'->>'direct_allowed' = 'true'
          AND approval_scope->'approval_execution'->>'lease_token' = $5
          AND approval_scope->'approval_execution'->>'status' = 'claimed'
          AND (approval_scope->'approval_execution'->>'lease_expires_at')::timestamptz > clock_timestamp()
          AND decision = 'approved' AND expires_at > clock_timestamp()
          AND jsonb_typeof(approval_scope->'approval_receipt') IS DISTINCT FROM 'object'
          {match}
        FOR UPDATE
        """,
        *args,
    ):
        raise HTTPException(409, "approval_card_claim_lost")
    await _execution_context(conn, card, lock=True)


async def record_receipt(conn, card: DirectExecution, **reference: str) -> None:
    # A heartbeat can be waiting on this transaction's row lock. Give the
    # worker time to check the tool result after committing the effect.
    updated = await conn.execute(
        f"""
        UPDATE agent_permission_requests
        SET approval_scope = jsonb_set(approval_scope, '{{approval_execution,lease_expires_at}}',
            to_jsonb(clock_timestamp() + interval '2 minutes'))
            || jsonb_build_object('approval_receipt', $3::jsonb)
        WHERE {_LEASE_OWNER}
        """,
        card.card_id, card.lease_token, json.dumps(reference),
    )
    if updated != "UPDATE 1":
        raise HTTPException(409, "approval_card_claim_lost")


_READY = """
    a.gate_source = 'next_step' AND a.action_type = 'next_step' AND a.decision = 'approved'
    AND a.approval_scope->'approval_execution'->>'direct_allowed' = 'true'
    AND (a.approval_scope->'approval_execution'->>'status' = 'pending'
        OR (a.approval_scope->'approval_execution'->>'status' IN ('claimed', 'retry')
            AND (a.approval_scope->'approval_execution'->>'lease_expires_at')::timestamptz <= clock_timestamp()))
"""
_CLAIM = f"""
    UPDATE agent_permission_requests a
    SET approval_scope = jsonb_set(a.approval_scope, '{{approval_execution}}',
        a.approval_scope->'approval_execution' || jsonb_build_object(
            'status', 'claimed', 'lease_token', $3::text,
            'lease_expires_at', clock_timestamp() + interval '2 minutes')),
        updated_at = now()
    FROM chat_sessions s
    WHERE a.id = $1::uuid AND a.tenant_id = $2::uuid AND s.tenant_id = a.tenant_id
      AND s.id::text = a.requested_by AND {_READY}
    RETURNING a.id::text, a.requested_by, a.action_summary, a.decided_by, a.decided_at,
              a.expires_at > clock_timestamp() AS active, a.approval_scope::text AS scope_json
"""
_LEASE_OWNER = """
    id = $1::uuid AND approval_scope->'approval_execution'->>'lease_token' = $2
    AND approval_scope->'approval_execution'->>'status' = 'claimed'
"""
_RENEW = f"""
    UPDATE agent_permission_requests
    SET approval_scope = jsonb_set(approval_scope, '{{approval_execution,lease_expires_at}}',
        to_jsonb(clock_timestamp() + interval '2 minutes'))
    WHERE {_LEASE_OWNER}
"""
_START_ATTEMPT = f"""
    UPDATE agent_permission_requests
    SET approval_scope = jsonb_set(approval_scope, '{{approval_execution,attempt_count}}',
        to_jsonb(COALESCE((approval_scope->'approval_execution'->>'attempt_count')::int, 0) + 1))
    WHERE {_LEASE_OWNER}
      AND COALESCE((approval_scope->'approval_execution'->>'attempt_count')::int, 0) < $3
      AND (approval_scope->'approval_execution'->>'lease_expires_at')::timestamptz > clock_timestamp()
    RETURNING (approval_scope->'approval_execution'->>'attempt_count')::int
"""
_FINISH = f"""
    UPDATE agent_permission_requests
    SET approval_scope = jsonb_set(approval_scope, '{{approval_execution}}',
        ((approval_scope->'approval_execution') - 'lease_token') || $3::jsonb
        || jsonb_build_object('lease_expires_at', clock_timestamp() + interval '1 minute')),
        updated_at = now()
    WHERE {_LEASE_OWNER}
"""
_RECEIPT = """
    SELECT (approval_scope->'approval_receipt')::text
    FROM agent_permission_requests WHERE id = $1::uuid AND tenant_id = $2::uuid
"""


class ToolResultError(RuntimeError):
    def __init__(self, message: str, *, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


_PERMANENT_TOOL_CODES = {
    "invalid_input", "invalid_argument", "validation_error", "schema_error",
    "title_conflict", "dependency_blocked", "blocked_dependency",
    "permission_denied", "forbidden", "unauthorized", "access_denied",
    "missing_tenant_id", "tenant_access_denied", "tenant_membership_inactive",
    "plan_mode_blocked", "approval_card_claim_lost", "approval_card_permission_changed",
    "approval_card_policy_disabled_or_expired", "approval_card_job_scope_changed",
    "approval_card_candidate_binding_missing", "approval_card_auto_continue_ineligible",
}


def _check_tool_result(tool: str, result: Any) -> None:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            raise ToolResultError(result or "approval_card_tool_result_missing") from None
    if not isinstance(result, dict):
        raise ToolResultError("approval_card_tool_result_invalid")

    status = result.get("status") or result.get("status_code")
    detail = result.get("error") or result.get("detail")
    code = result.get("error_code") or result.get("reason_code") or detail or status
    if isinstance(detail, dict):
        code = detail.get("code") or code
    numeric_status = int(status) if str(status).isdigit() else 0
    if (detail or result.get("error_code") or result.get("blocked")
            or result.get("success") is False or result.get("ok") is False
            or numeric_status >= 400
            or str(status) in _PERMANENT_TOOL_CODES | {"error", "failed", "dedup_blocked"}):
        message = result.get("message") or (detail.get("message") if isinstance(detail, dict) else detail)
        raise ToolResultError(
            f"{code}: {message}" if message and message != code else str(code or "tool_blocked"),
            permanent=(str(code) in _PERMANENT_TOOL_CODES or str(status) in _PERMANENT_TOOL_CODES
                       or bool(result.get("blocked"))
                       or 400 <= numeric_status < 500 and numeric_status not in {408, 425, 429}),
        )
    success = {
        "pipeline_runner_submit": lambda: result.get("job_id") and (
            status in {"queued", "running", "retrying"} or result.get("reused") is True
        ),
        "pipeline_runner_approve": lambda: result.get("job_id") and result.get("action") == "approve",
        "canonical_document_register": lambda: result.get("registered") is True and result.get("document_key"),
    }
    if not success[tool]():
        raise ToolResultError("approval_card_tool_success_unconfirmed")


async def _dispatch(card: DirectExecution, inputs: dict) -> dict:
    from app.services import tool_executor

    with_context = (
        (current_direct_execution, card),
        (tool_executor.current_chat_session_id, card.session_id),
        (tool_executor.current_tenant_id, card.tenant_id),
    )
    tokens = [(var, var.set(value)) for var, value in with_context]
    try:
        result = await tool_executor.ToolExecutor().execute(card.tool, inputs)
        _check_tool_result(card.tool, result)
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
    receipt = await _read_receipt(get_pool(), card)
    if receipt is None:
        raise RuntimeError("approval_card_receipt_missing")
    return receipt


async def _read_receipt(pool, card: DirectExecution) -> dict | None:
    raw = await pool.fetchval(_RECEIPT, card.card_id, card.tenant_id)
    return json.loads(raw) if raw else None


async def _heartbeat(pool, card: DirectExecution) -> None:
    while True:
        await asyncio.sleep(_HEARTBEAT_SECONDS)
        try:
            if await pool.execute(_RENEW, card.card_id, card.lease_token) != "UPDATE 1":
                return
        except Exception as exc:
            logger.warning("approval_card_lease_renewal_failed", card_id=card.card_id,
                           error_type=type(exc).__name__)


async def _finish(pool, card: DirectExecution, row: dict, outcome: dict) -> bool:
    from app.services.runner_todo_sync import finish_direct_approval_todo

    state = {key: value for key, value in outcome.items() if key != "receipt"}
    async with pool.acquire() as conn, conn.transaction():
        if await conn.execute(_FINISH, card.card_id, card.lease_token, json.dumps(state)) != "UPDATE 1":
            return False
        if outcome["status"] in {"failed", "done"}:
            await finish_direct_approval_todo(conn, card.session_id, row,
                                            receipt=outcome.get("receipt"), failure=outcome.get("reason"))
    return True


def _failure_outcome(exc: Exception, attempts: int, *, committed: bool) -> dict:
    from app.core.secret_redact import redact_text

    status_code = exc.status_code if isinstance(exc, HTTPException) else 0
    detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
    message = redact_text(str(detail)).replace("\x00", "")[:500] or type(exc).__name__
    permanent = (
        isinstance(exc, ValidationError)
        or isinstance(exc, ToolResultError) and exc.permanent
        or 400 <= status_code < 500 and status_code not in {408, 425, 429}
    )
    state = "failed" if permanent or committed or attempts >= MAX_ATTEMPTS else "retry"
    result = {"status": state, "error_type": type(exc).__name__, "error_message": message}
    if state == "failed":
        result["reason"] = message
    return result


async def execute_approved_card(card_id: str, tenant_id: str) -> dict:
    """Claim a direct card or leave it to the active slot's recovery cycle."""
    pool = get_pool()
    token = str(uuid4())
    claim = await pool.fetchrow(_CLAIM, card_id, tenant_id, token)
    if claim is None:
        return {"status": "note_only"}
    row = dict(claim)
    scope = json.loads(row["scope_json"])
    tool, inputs = scope.get("exec_tool"), scope.get("exec_input")
    card = DirectExecution(card_id, tenant_id, row["requested_by"], row["decided_by"] or "", tool, token,
                           manager_session_id=scope.get("manager_session_id"))
    execution = scope["approval_execution"]
    receipt = scope.get("approval_receipt")
    attempts = execution.get("attempt_count", 0)

    heartbeat = asyncio.create_task(_heartbeat(pool, card))
    try:
        if receipt is not None:
            outcome = {"status": "done", "receipt": receipt}
        elif attempts >= MAX_ATTEMPTS:
            outcome = _failure_outcome(
                RuntimeError(execution.get("error_message") or "승인 카드 실행 시도 3회 소진"),
                attempts, committed=False,
            )
            if execution.get("error_type"):
                outcome["error_type"] = execution["error_type"]
        elif not row["active"]:
            outcome = {"status": "expired"}
        else:
            attempts = await pool.fetchval(_START_ATTEMPT, card_id, token, MAX_ATTEMPTS)
            if attempts is None:
                return {"status": "note_only"}
            try:
                if not isinstance(tool, str) or tool not in _DIRECT_TOOLS or not _valid_tool_input(tool, inputs):
                    raise ToolResultError("approval_card_invalid_input", permanent=True)
                card = replace(card, context=await _execution_context(pool, card))
                if tool == "pipeline_runner_submit" and not push_only_instruction(inputs["instruction"]):
                    raise ToolResultError("approval_card_job_scope_changed", permanent=True)
                if tool == "pipeline_runner_approve":
                    if inputs["action"] != "approve":
                        raise ToolResultError("approval_card_job_scope_changed", permanent=True)
                    runner_meta = scope.get("runner_approval")
                    if isinstance(runner_meta, dict) and runner_meta.get("job_id") not in (None, inputs.get("job_id")):
                        raise ToolResultError("approval_card_job_scope_changed", permanent=True)
                    if card.decided_by.startswith(("policy:", "manager:")) or (
                        isinstance(runner_meta, dict) and runner_meta.get("auto_continue") is True
                    ):
                        from app.services.runner_approval_continuation import (
                            normalize_commit_sha,
                            normalize_diff_sha256,
                            normalize_review_id,
                        )

                        sha = normalize_commit_sha(inputs.get("expected_commit_sha"))
                        diff_hash = normalize_diff_sha256(inputs.get("expected_diff_sha256"))
                        review_id = normalize_review_id(inputs.get("review_id"))
                        if not (sha and diff_hash and review_id):
                            raise ToolResultError("approval_card_candidate_binding_missing", permanent=True)
                        if isinstance(runner_meta, dict):
                            for key, normalized, normalizer in (
                                ("expected_commit_sha", sha, normalize_commit_sha),
                                ("expected_diff_sha256", diff_hash, normalize_diff_sha256),
                                ("review_id", review_id, normalize_review_id),
                            ):
                                if key in runner_meta and normalizer(runner_meta.get(key)) != normalized:
                                    raise ToolResultError("approval_card_job_scope_changed", permanent=True)
                        inputs = {
                            **inputs,
                            "expected_commit_sha": sha,
                            "expected_diff_sha256": diff_hash,
                            "review_id": review_id,
                        }
                receipt = await _dispatch(card, inputs)
                outcome = {"status": "done", "receipt": receipt}
            except Exception as exc:
                receipt = await _read_receipt(pool, card)
                outcome = _failure_outcome(exc, attempts, committed=receipt is not None)
        if outcome["status"] in {"retry", "failed"}:
            logger.warning("approval_card_execution_error", card_id=card_id, tool=tool,
                           attempt_count=attempts, **outcome)
        if not await _finish(pool, card, row, outcome):
            return {"status": "note_only"}
        if outcome["status"] == "done":
            return {"status": "succeeded", "tool": tool, **receipt}
        return {key: outcome[key] for key in ("status", "reason") if key in outcome}
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def recover_approved_cards() -> None:
    pool = get_pool()
    rows = await pool.fetch(
        f"""
        SELECT a.id::text AS id, a.tenant_id::text AS tenant_id
        FROM agent_permission_requests a
        JOIN chat_sessions s ON s.id::text = a.requested_by AND s.tenant_id = a.tenant_id
        WHERE {_READY}
        ORDER BY a.updated_at, a.id LIMIT 10
        """
    )
    for row in rows:
        try:
            await execute_approved_card(row["id"], row["tenant_id"])
        except Exception as exc:
            logger.warning("approval_card_recovery_failed", card_id=row["id"],
                           error_type=type(exc).__name__)


def evidence_reason(receipt: dict) -> str:
    fields = (("작업", "job_id"), ("커밋", "commit"), ("문서", "document_key"))
    return "실행 근거 · " + " · ".join(f"{label} {receipt[key]}" for label, key in fields if receipt.get(key))
