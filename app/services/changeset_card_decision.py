"""Bridge human permission-card decisions to their exact workflow route.

The caller owns the transaction. Card updates are committed separately so a
workflow authorization failure never erases the human's card decision.
"""
from __future__ import annotations

import json
import uuid

import structlog
from typing import Any

from app.services.goal_workflow_approval import _error, append_event, decide_change_set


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
        """SELECT decision, expires_at > now() AS unexpired FROM agent_permission_requests
            WHERE tenant_id=$1::uuid AND id=$2::uuid""", tenant_id, request_id,
    )
    if not card or card["decision"] != decision or (decision == "approved" and not card["unexpired"]):
        raise _error(409, "approval_card_not_eligible")
    audit = json.dumps({"decider_user_id": user_id, "requester_session_id": str(route["requested_by"]),
                        "reason": reason, "actor_error": actor_error,
                        "actor_session_id": actor.session_id if actor else None,
                        "prior_state": change_set["state"], "prior_route_state": route["state"]}, ensure_ascii=False)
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
