"""Bridge permission-card decisions to their exact workflow route.

Human decisions sync after the card commits. Managers sync inside the card transaction.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import structlog

from app.services.goal_workflow_approval import _error, _row_dict, append_event, decide_change_set


async def managed_route(conn, tenant_id, request_id, *, lock, check_reviews=False):
    # Take the change-set lock before the card, matching the workflow tool.
    row = await conn.fetchrow(
        """SELECT c.*, r.project AS route_project, r.state AS route_state, r.required_role,
                  COALESCE(w.title, m.title, g.title) AS target_name
             FROM work_item_change_sets c
             JOIN work_item_change_set_approval_routes r
               ON r.tenant_id=c.tenant_id AND r.change_set_id=c.id
             LEFT JOIN work_items w ON c.target_type IN ('epic','story','task')
               AND w.tenant_id=c.tenant_id AND w.project=c.project AND w.id=c.target_id
             LEFT JOIN milestones m ON c.target_type='milestone'
               AND m.tenant_id=c.tenant_id AND m.project=c.project AND m.id=c.target_id
             LEFT JOIN goals g ON c.target_type='goal'
               AND g.tenant_id=c.tenant_id AND g.project=c.project AND g.id=c.target_id
            WHERE r.tenant_id=$1::uuid AND r.approval_request_id=$2::uuid"""
        + (" FOR UPDATE OF c" if lock else ""), tenant_id, request_id,
    )
    if not row:
        return None
    goal = _row_dict(row)
    # A separate statement observes changes committed while waiting for the
    # change-set lock; workflow route decisions take that same lock first.
    if check_reviews:
        goal["review_pending"] = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM work_item_change_set_approval_routes
                 WHERE tenant_id=$1::uuid AND change_set_id=$2::uuid
                   AND required_role='independent_reviewer'
                   AND (state IS NULL OR state <> 'approved'))""", tenant_id, goal["id"],
        )
    return goal


def managed_route_block(card, scope, goal, *, executing=False):
    role = scope.get("required_role")
    if role == "independent_reviewer" or (goal and goal["required_role"] == "independent_reviewer"):
        return "independent_reviewer: 배정된 검수 세션에서 work_item_change_set_decide로 결정하세요"
    if not goal or role not in ("ceo", "project_lead") or role != goal["required_role"]:
        return "approval_route_not_eligible"
    state = "approved" if executing else "pending"
    if (goal["state"] != state or goal["route_state"] != state
            or goal["route_project"] != goal["project"] or not scope.get("project")
            or goal["project"] != scope.get("project")
            or str(goal["requested_by"]) != str(card["requested_by"])
            or goal["action"] != card["action_type"] or goal["risk_tier"].lower() != card["risk_level"]
            or str(goal["id"]) != scope.get("change_set_id")
            or any(goal[k] != scope.get(k) for k in ("target_type", "target_id", "base_version", "patch_hash"))):
        return "approval_route_mismatch"
    return None


async def card_route(conn: Any, *, tenant_id: str, request_id: str):
    return await conn.fetchrow(
        """SELECT r.*, c.requested_by FROM work_item_change_set_approval_routes r
             JOIN work_item_change_sets c ON c.id=r.change_set_id AND c.tenant_id=r.tenant_id
            WHERE r.tenant_id=$1::uuid AND r.approval_request_id=$2::uuid
""", tenant_id, request_id,
    )


async def sync_card_decision(
    conn: Any, *, tenant_id: str, request_id: str, decision: str,
    actor: Any, user_id: str, reason: str, actor_error: str | None = None,
    delegated_by_policy: str | None = None,
) -> dict:
    route = await card_route(conn, tenant_id=tenant_id, request_id=request_id)
    if not route:
        raise _error(409, "approval_route_not_found")
    # Match the tool path's lock order: change set before route mutation.
    change_set = await conn.fetchrow(
        "SELECT * FROM work_item_change_sets WHERE id=$1::uuid AND tenant_id=$2::uuid FOR UPDATE",
        route["change_set_id"], tenant_id,
    )
    if not change_set:
        raise _error(409, "approval_route_not_found")
    route = await card_route(conn, tenant_id=tenant_id, request_id=request_id)
    if not route:
        raise _error(409, "approval_route_not_found")
    card = await conn.fetchrow(
        """SELECT decision, expires_at > now() AS unexpired, decided_by, approval_scope FROM agent_permission_requests
            WHERE tenant_id=$1::uuid AND id=$2::uuid""", tenant_id, request_id,
    )
    if not card or card["decision"] != decision or (decision == "approved" and not card["unexpired"]):
        raise _error(409, "approval_card_not_eligible")
    evidence = {"decider_user_id": user_id, "requester_session_id": str(route["requested_by"]),
                "reason": reason, "actor_error": actor_error, "actor_session_id": actor.session_id if actor else None,
                "prior_state": change_set["state"], "prior_route_state": route["state"]}
    if delegated_by_policy:
        from app.services.session_auto_approve_policy import _approval_scope

        scope = _approval_scope(card)
        if (not actor or actor.tenant_id != tenant_id or actor.user_id != user_id
                or card["decided_by"] != f"manager:{delegated_by_policy}"
                or scope.get("manager_session_id") != actor.session_id
                or scope.get("required_role") != route["required_role"]
                or str(route["change_set_id"]) != scope.get("change_set_id")
                or route["required_role"] not in ("ceo", "project_lead")
                or route["state"] != "pending" or change_set["state"] != "pending"):
            raise _error(409, "approval_route_not_eligible")
        evidence.update(delegated_by_policy=True, policy_id=delegated_by_policy, manager_session_id=actor.session_id)
        return await decide_change_set(
            conn, tenant_id=tenant_id, change_set_id=str(route["change_set_id"]), actor=actor,
            approve=decision == "approved", reason=json.dumps(evidence, ensure_ascii=False),
            approval_request_id=request_id, delegated_by_policy=delegated_by_policy,
        )
    audit = json.dumps(evidence, ensure_ascii=False)
    if decision == "rejected":
        if change_set["state"] not in {"pending", "approved", "rejected"}:
            error = "change_set_already_executed" if change_set["state"] == "executed" else "change_set_already_terminal"
            structlog.get_logger(__name__).warning(
                "changeset_card_rejection_ignored", request_id=request_id,
                route_id=str(route["id"]), state=change_set["state"], error=error,
            )
            await append_event(
                conn, tenant_id=tenant_id, project=route["project"],
                aggregate_type="change_set", aggregate_id=str(route["change_set_id"]),
                event_type="card_rejection_ignored", actor=actor,
                payload=json.loads(audit), correlation_id=str(uuid.uuid4()),
            )
            return {"state": change_set["state"], "error": error, "actor_error": actor_error}
        actor_session_id = actor.session_id if actor else route["requested_by"]
        prior = await conn.fetchrow(
            """SELECT decision, reason, decided_at FROM work_item_change_set_approval_decisions
               WHERE tenant_id=$1::uuid AND route_id=$2::uuid AND actor_session_id=$3::uuid""",
            tenant_id, route["id"], actor_session_id,
        )
        # Decisions are append-only (w14a trigger). Preserve an earlier decision
        # and record its supersession in the existing append-only event stream.
        if prior:
            body = json.loads(audit)
            body["superseded"] = {"decision": prior["decision"], "reason": prior["reason"],
                                  "decided_at": str(prior["decided_at"])}
            body["decision"] = "rejected"
            await append_event(
                conn, tenant_id=tenant_id, project=route["project"],
                aggregate_type="change_set", aggregate_id=str(route["change_set_id"]),
                event_type="card_decision_superseded", actor=actor,
                payload=body, correlation_id=str(uuid.uuid4()),
            )
        else:
            await conn.execute(
                """INSERT INTO work_item_change_set_approval_decisions
                   (tenant_id,project,change_set_id,route_id,actor_session_id,decision,reason)
                   VALUES($1::uuid,$2,$3::uuid,$4::uuid,$5::uuid,'rejected',$6)
                   ON CONFLICT (tenant_id,route_id,actor_session_id) DO NOTHING""",
                tenant_id, route["project"], route["change_set_id"], route["id"], actor_session_id, audit,
            )
        if change_set["state"] in {"pending", "approved"}:
            await conn.execute(
                """UPDATE work_item_change_set_approval_routes SET state='rejected',decided_at=clock_timestamp()
                    WHERE id=$1::uuid AND tenant_id=$2::uuid AND state IN ('pending','approved')""", route["id"], tenant_id,
            )
            await conn.execute(
                """UPDATE work_item_change_sets SET state='rejected',decided_at=clock_timestamp(),
                   updated_at=clock_timestamp() WHERE id=$1::uuid AND tenant_id=$2::uuid
                   AND state IN ('pending','approved')""", route["change_set_id"], tenant_id,
            )
        return {"state": "rejected", "error": actor_error, "actor_error": actor_error}
    if decision != "approved":
        raise _error(409, "approval_card_not_eligible")
    if actor is None:
        raise _error(403, "approval_actor_required", actor_error)
    if actor.tenant_id != tenant_id or not actor.owner_verified or actor.user_id != user_id:
        raise _error(403, "approval_actor_required")
    result = await decide_change_set(
        conn, tenant_id=tenant_id, change_set_id=str(route["change_set_id"]), actor=actor,
        approve=True, reason=audit, approval_request_id=request_id, human_card=True,
    )

    return {**result, "error": None, "actor_error": actor_error}
