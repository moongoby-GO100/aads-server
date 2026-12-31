"""Single-card decisions delegated to the CEO and GO100 management sessions."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from uuid import UUID

from fastapi import HTTPException

from app.core.project_config import resolve_project
from app.services import approval_card_execution as execution
from app.services import session_auto_approve_policy as policy

_TRADING_PROJECTS = {"GO100", "KIS"}
_DIRECT_CATEGORIES = {"doc_draft", "runner_push_only"}
_REVIEW_FIRST = "independent_review_first: 독립 검수가 끝난 뒤 다시 결정하세요"


def _pending_cards(*, lock, approved=False):
    # Keep orphaned cards visible for human review, but only lock a decision
    # when the requesting session and its workspace both resolve in this tenant.
    join = "JOIN" if lock else "LEFT JOIN"
    decision = "approved" if approved else "pending"
    sql = f"""
        SELECT a.*, w.project_key AS workspace_project, w.name AS workspace_name, w.display_name
          FROM agent_permission_requests a
          {join} chat_sessions s ON s.tenant_id=a.tenant_id AND s.id::text=a.requested_by
          {join} chat_workspaces w ON w.tenant_id=s.tenant_id AND w.id=s.workspace_id
         WHERE a.tenant_id=$1::uuid AND a.decision='{decision}' AND a.expires_at > clock_timestamp()
    """
    if lock:
        return sql + " AND a.id=$2::uuid FOR UPDATE OF a FOR SHARE OF s,w"
    if approved:
        return sql + " AND a.id=$2::uuid"
    return sql + " ORDER BY a.created_at, a.id"


async def manager_authority(conn, tenant_id, manager_session_id, *, lock, policy_id=None):
    """Check the live grant and its human owner. A reserved execution needs no second debit."""
    try:
        session_id = str(UUID(str(manager_session_id)))
    except (TypeError, ValueError):
        raise HTTPException(403, "approval_card_policy_disabled_or_expired") from None
    grant = await conn.fetchrow(
        """SELECT p.*, upper(btrim(w.project_key)) AS manager_project, s.role_key,
                  $3::text = ANY(p.excluded_categories) AS manager_enabled
           FROM session_auto_approve_policies p
           JOIN chat_sessions s ON s.tenant_id=p.tenant_id AND s.id=p.session_id
           JOIN chat_workspaces w ON w.tenant_id=s.tenant_id AND w.id=s.workspace_id
           WHERE p.tenant_id=$1::uuid AND p.session_id=$2::uuid AND p.enabled
             AND ((upper(btrim(w.project_key))='CEO'
                   AND '[CEO] 통합지시' IN (btrim(w.name), btrim(w.display_name)))
                  OR (upper(btrim(w.project_key))='GO100' AND s.role_key='CEO'
                      AND '[GO100] 백억이' IN (btrim(w.name), btrim(w.display_name))))
             AND p.expires_at > clock_timestamp() AND p.max_count > 0
             AND (($4::text IS NULL AND p.used_count < p.max_count)
                  OR (p.id::text=$4 AND p.used_count BETWEEN 1 AND p.max_count))"""
        + (" FOR UPDATE OF p FOR SHARE OF s,w" if lock else ""),
        tenant_id, session_id, policy.MANAGER_DECIDE_MARKER, policy_id,
    )
    if not grant:
        raise HTTPException(403, "approval_card_policy_disabled_or_expired")
    if not grant["manager_enabled"]:
        raise HTTPException(403, policy.MANAGER_DECIDE_MARKER)
    context = await execution.approver_context(
        conn, tenant_id, grant["created_by"], policy_approval=True, lock=lock,
    )
    return grant, context


def _project(value):
    return resolve_project(value) if isinstance(value, str) else None


def _project_block(card, scope, manager_project):
    workspace = _project(card["workspace_project"])
    project = _project(scope.get("project"))
    labels = {_project(card["workspace_name"]), _project(card["display_name"])} - {None}
    trading = manager_project == "GO100"
    if any((key in _TRADING_PROJECTS) != trading for key in {workspace, project, *labels} - {None}):
        return "protected_project"
    if not workspace or not project or workspace != project or labels - {project}:
        return "unknown_project"
    for key in ("exec_input", "tool_input", "runner_policy", "handoff_pipeline_target", "doc_auto_resolve",
                "schedule_guard", "runner_approval"):
        data = scope.get(key)
        if isinstance(data, dict) and "project" in data:
            target = _project(data["project"])
            if target and (target in _TRADING_PROJECTS) != trading:
                return "protected_project"
            if target != project:
                return "unknown_project"
    return None


def _risk_block(card, scope):
    action, gate = card["action_type"], card["gate_source"]
    if gate == "scheduled_job" or "schedule_guard" in scope:
        # The scheduler checks the same card at registration and on every run.
        return "scheduled_job"
    if reason := policy.human_only_reason(card, scope):
        return reason
    if gate != "goal_workflow" and ("required_role" in scope or "change_set_id" in scope):
        return "goal_workflow"
    kinds = scope.get("policy_manual_kinds", [])
    if not isinstance(kinds, list) or any(
        not isinstance(k, str) or k not in policy._ALWAYS_MANUAL_CATEGORIES for k in kinds
    ):
        return "unclassified"
    if "estimated_cost_usd" in scope:
        try:
            cost = Decimal(str(scope["estimated_cost_usd"]))
        except InvalidOperation:
            return "unknown_cost"
        if not cost.is_finite() or cost < 0:
            return "unknown_cost"
    risks = {"low", "medium", "high", "critical"}
    if gate == "goal_workflow":
        risks.update({"a0", "a1", "a2", "a3"})
    if card["tier"] != "approve" or card["risk_level"] not in risks:
        return "unclassified"
    if scope.get("scope", "single_call") not in ("single_call", "single") or any(
        key in scope for key in ("approval_execution", "approval_receipt", "manager_session_id")
    ):
        return "unclassified"
    if any(key in scope and not isinstance(scope[key], str)
           for key in ("policy_tool_raw", "policy_tool", "exec_tool", "policy_class_reason")):
        return "unclassified"
    return None


async def _document_block(conn, card, scope):
    from app.services import doc_auto_resolve

    binding = scope["doc_auto_resolve"]
    summary = card["action_summary"] or ""
    if (not isinstance(binding, dict) or binding.get("option") != "revise"
            or summary.count(doc_auto_resolve.CARD_PREFIX) != 1
            or doc_auto_resolve.parse_card_marker(summary) != binding
            or scope.get("policy_tool_raw") != "" or scope.get("policy_class_reason") != "auto_class"
            or card["risk_level"] != "medium" or "exec_tool" in scope or "exec_input" in scope
            or "tool_input" in scope or scope.get("policy_tool") not in (None, "")):
        return "unclassified"
    current = await conn.fetchval(
        """SELECT 1 FROM project_document_heads
            WHERE tenant_id=$1::uuid AND project_key=$2 AND document_key=$3
              AND latest_revision_id::text=$4""",
        card["tenant_id"], binding["project"], binding["document_key"], binding["revision_id"],
    )
    return None if current else "stale_document"


async def _direct_block(conn, card, scope):
    from app.services.next_step_proposals import _runner_policy_metadata, approval_class

    tool, inputs = scope.get("exec_tool"), scope.get("exec_input")
    if (tool not in execution._DIRECT_TOOLS or tool != scope.get("policy_tool_raw")
            or not isinstance(inputs, dict)):
        return "unclassified"
    step = {"tool": tool, "tool_input": inputs, "risk": card["risk_level"]}
    step["approval_class"] = approval_class(step)[0]
    if not execution.direct_payload(step, scope):
        return "unclassified"
    if tool == "pipeline_runner_approve":
        # A job id alone cannot authorize a different candidate or project.
        if not all(inputs.get(k) for k in ("expected_commit_sha", "expected_diff_sha256", "review_id")):
            return "unbound_runner"
        job = await conn.fetchrow(
            """SELECT project, instruction FROM pipeline_jobs
               WHERE tenant_id=$1::uuid AND job_id=$2 AND chat_session_id::text=$3""",
            card["tenant_id"], inputs["job_id"], card["requested_by"],
        )
        from app.services.runner_approval_continuation import continuation_instruction_check

        if (not job or _project(job["project"]) != _project(scope["project"])
                or not continuation_instruction_check(job["instruction"] or "")[0]
                or _runner_policy_metadata(dict(job))["mentions_migration"]):
            return "unbound_runner"
    elif not inputs.get("project"):
        return "unknown_project"
    return None


async def _block_reason(conn, card, grant, *, goal=None, approval_reason=None):
    """Only server-classified actions can pass. A summary can veto a card, never grant it."""
    scope = policy._approval_scope(card)
    if card["gate_source"] == "goal_workflow" and not (scope or {}).get("project"):
        return "approval_route_mismatch"
    reason = _project_block(card, scope or {}, grant["manager_project"])
    if reason:
        return reason
    if str(card["requested_by"]) == str(grant["session_id"]):
        return "self_request: session_auto_approve_policy"
    if reason := _risk_block(card, scope):
        return reason
    action, gate = card["action_type"], card["gate_source"]
    if gate == "goal_workflow":
        from app.services.changeset_card_decision import managed_route_block

        if blocked := managed_route_block(card, scope, goal, executing=card["decision"] == "approved"):
            return blocked
    elif goal:
        return "approval_route_mismatch"
    elif (action, gate) == ("next_step", "next_step") and "doc_auto_resolve" in scope:
        if blocked := await _document_block(conn, card, scope):
            return blocked
    elif "DOC_AUTO_RESOLVE_CARD:" in (card["action_summary"] or ""):
        return "unclassified"
    kinds, categories, unknown = policy.manager_permissions(dict(card), scope, goal=goal)
    direct = bool(categories & _DIRECT_CATEGORIES)
    if direct or "exec_tool" in scope or "exec_input" in scope:
        if (action, gate) != ("next_step", "next_step") or not direct:
            return "unclassified"
        if blocked := await _direct_block(conn, card, scope):
            return blocked
    read_only = policy.excluded_category(card) == "read_only"
    if read_only:
        if any(key in scope for key in ("exec_tool", "exec_input", "tool_input", "runner_policy",
                                        "runner_approval", "doc_auto_resolve", "handoff_pipeline_target")):
            return "unclassified"
        tool = scope.get("policy_tool_raw") if gate == "next_step" else action
        if tool not in policy.READ_ACTIONS or scope.get("policy_tool") not in (None, "", tool):
            return "unclassified"
        if gate == "next_step" and scope.get("policy_class_reason") != "auto_class":
            return "unclassified"
        if gate == "general" and ("policy_tool_raw" in scope or (
            "policy_class_reason" in scope and not (kinds or categories)
        )):
            return "unclassified"
    return _permission_block(grant, kinds, categories, unknown, approval_reason, risk=card["risk_level"])


def _permission_block(grant, kinds, categories, unknown, approval_reason, *, risk):
    # The original manager grant covers bound document and push-only cards.
    # An explicit exclusion still blocks them on a newer policy.
    exclusions = set(grant["excluded_categories"])
    if not exclusions & {policy.OPT_IN_MARKER, policy.OPT_IN_V2_MARKER}:
        categories -= _DIRECT_CATEGORIES - exclusions
    if blocked := policy.manager_permission_block(exclusions, kinds, categories, unknown=unknown):
        return blocked
    if approval_reason is not None and (
        risk == "high" or kinds & {"critical_risk", "live_trading_order", "destructive_delete"}
        or "production_deploy" in categories
    ) and not _structured_reason(approval_reason):
        return "structured_reason_required: target, impact, rollback"
    return None


def _structured_reason(reason):
    try:
        fields = json.loads(reason)
    except ValueError:
        return False
    return isinstance(fields, dict) and all(
        isinstance(fields.get(key), str) and fields[key].strip() for key in ("target", "impact", "rollback")
    )


async def list_managed_cards(conn, tenant_id, manager_session_id):
    """Use only the manager identity supplied by trusted server execution context."""
    from app.services.changeset_card_decision import managed_route

    grant, _ = await manager_authority(conn, tenant_id, manager_session_id, lock=False)
    result = {"decidable": [], "needs_ceo": []}
    for card in await conn.fetch(_pending_cards(lock=False), tenant_id):
        goal = None
        if card["gate_source"] == "goal_workflow":
            goal = await managed_route(conn, tenant_id, card["id"], lock=False, check_reviews=True)
        reason = await _block_reason(conn, card, grant, goal=goal)
        if not reason and goal and goal.get("review_pending") != 0:
            reason = _REVIEW_FIRST
        if reason == "protected_project":
            continue
        item = {"id": str(card["id"]), "action_type": card["action_type"], "reason": reason}
        if not reason:
            item.update(requested_by=card["requested_by"], action_summary=card["action_summary"])
        if goal and goal["project"] == goal["route_project"] == (policy._approval_scope(card) or {}).get("project"):
            item.update(target_name=goal["target_name"], action=goal["action"], patch=goal["patch"],
                        rationale=goal["rationale"], expected_effect=goal["expected_effect"],
                        rollback_plan=goal["rollback_plan"], required_role=goal["required_role"])
        result["needs_ceo" if reason else "decidable"].append(item)
    return result


def _denied(reason):
    return {"status": "needs_ceo", "reason": reason}


async def recheck_managed_execution(conn, tenant_id, card_id, *, lock, manager_session_id=None,
                                    expected_decider=None, direct=None):
    """Read the original card and the funding grant again at the effect boundary."""
    denied = HTTPException(403, "approval_card_policy_disabled_or_expired")
    card = await conn.fetchrow(_pending_cards(lock=lock, approved=True), tenant_id, card_id)
    if (not card or not str(card["decided_by"]).startswith("manager:") or card["max_executions"] != 1
            or (expected_decider and card["decided_by"] != expected_decider)):
        raise denied
    scope = policy._approval_scope(card)
    if (not scope or scope.get("scope") != "single"
            or (manager_session_id and scope.get("manager_session_id") != manager_session_id)):
        raise denied
    if direct and (not manager_session_id or card["requested_by"] != direct.session_id
                   or scope.get("exec_tool") != direct.tool):
        raise denied
    grant, context = await manager_authority(
        conn, tenant_id, scope.get("manager_session_id"), lock=lock,
        policy_id=card["decided_by"].removeprefix("manager:"),
    )
    # Decision metadata is added by the server, after the pending-card checks.
    original = dict(scope)
    for key in ("manager_session_id", "approval_execution", "approval_receipt"):
        original.pop(key, None)
    goal = None
    if card["gate_source"] == "goal_workflow":
        from app.services.changeset_card_decision import managed_route

        goal = await managed_route(conn, tenant_id, card_id, lock=lock)
    if blocked := await _block_reason(
        conn, {**card, "approval_scope": original}, grant, goal=goal, approval_reason=card["reason"],
    ):
        raise HTTPException(403, blocked)
    return context


async def _sync_goal(conn, card, grant, decision, reason):
    from app.services.changeset_card_decision import sync_card_decision
    from app.services.goal_work_hierarchy import ActorScope

    integrated = grant["manager_project"] == "CEO"
    actor = ActorScope(
        tenant_id=str(card["tenant_id"]), session_id=str(grant["session_id"]),
        role_key=grant["role_key"] or "", project="CEO" if integrated else policy._approval_scope(card)["project"],
        workspace_kind="ceo_integrated" if integrated else "project",
        user_id=str(grant["created_by"]),
    )
    return await sync_card_decision(
        conn, tenant_id=actor.tenant_id, request_id=str(card["id"]), decision=decision,
        actor=actor, user_id=actor.user_id, reason=reason, delegated_by_policy=str(grant["id"]),
    )


async def decide_managed_card(conn, tenant_id, manager_session_id, card_id, decision, reason):
    """Decide a pending card once. The caller must pass the authenticated execution
    context's tenant and session, never a session id supplied by a tool or user.
    Call on an idle connection so the transaction commits before shared effects.
    """
    from app.api.project_docs import finish_card_decision
    from app.services.changeset_card_decision import managed_route

    if decision not in ("approved", "rejected"):
        raise ValueError("invalid decision")
    if conn.is_in_transaction():
        raise ValueError("managed decisions require an idle connection")
    manager_session_id = str(UUID(str(manager_session_id)))
    if isinstance(reason, dict):
        reason = json.dumps(reason, ensure_ascii=False)
    if not isinstance(reason, str) or len("".join(reason.split())) < 10 or len(reason) > 500 or "\x00" in reason:
        raise ValueError("reason must contain at least 10 non-whitespace characters and at most 500 characters")
    reason = reason.strip()
    change_set = None
    async with conn.transaction():
        goal = await managed_route(conn, tenant_id, card_id, lock=True, check_reviews=decision == "approved")
        # A requester can move between workspaces. Hold both identity rows
        # through commit as well as the card and the manager's grant.
        card = await conn.fetchrow(_pending_cards(lock=True), tenant_id, card_id)
        if not card:
            return _denied("not_pending_or_unavailable")
        try:
            grant, _ = await manager_authority(conn, tenant_id, manager_session_id, lock=True)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            return _denied(exc.detail)
        if blocked := await _block_reason(
            conn, card, grant, goal=goal, approval_reason=reason if decision == "approved" else None,
        ):
            return _denied(blocked)
        if decision == "approved" and goal and goal.get("review_pending") != 0:
            return _denied(_REVIEW_FIRST)
        scope = policy._approval_scope(card)
        audit = {"scope": "single", "used": 0, "manager_session_id": manager_session_id, "manager_reason": reason}
        if goal:
            audit.update(delegated_by_policy=True, policy_id=str(grant["id"]))
        if decision == "approved" and scope.get("exec_tool"):
            audit["approval_execution"] = {"status": "pending", "direct_allowed": True, "attempt_count": 0}
        row = await conn.fetchrow(
            """UPDATE agent_permission_requests
                  SET decision=$3, decided_by=$4, reason=$5, approval_scope=approval_scope || $6::jsonb,
                      max_executions=1, decided_at=clock_timestamp(), updated_at=clock_timestamp(),
                      expires_at=CASE WHEN $3='approved' THEN LEAST(expires_at, $7::timestamptz,
                                                   clock_timestamp()+interval '2 hours')
                                      ELSE clock_timestamp() END
                WHERE tenant_id=$1::uuid AND id=$2::uuid AND decision='pending'
                  AND expires_at > clock_timestamp() AND $7::timestamptz > clock_timestamp()
                RETURNING id::text, requested_by, action_type, action_summary, gate_source,
                          decision, decided_by, approval_scope::text AS scope_json""",
            tenant_id, card_id, decision, "manager:" + str(grant["id"]), reason,
            json.dumps(audit, ensure_ascii=False), grant["expires_at"],
        )
        if not row:
            return _denied("expired")
        if goal:
            change_set = await _sync_goal(conn, card, grant, decision, reason)
        if decision == "approved" and not await policy.consume_policy(conn, tenant_id, grant["id"]):
            raise RuntimeError("locked manager policy lost its reservation")

    reaction = await finish_card_decision(
        row, tenant_id=str(tenant_id), effective_scope="single", grant_executions=1, hours=2, manager_conn=conn,
    )
    result = {"status": decision, "id": str(row["id"]), "decision": decision, "scope": "single",
              "decided_by": row["decided_by"], "reaction_dispatch": reaction}
    if change_set:
        result["change_set"] = change_set
    return result
