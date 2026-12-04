"""Tenant-fenced, bounded session approval grants. Unknown actions fail closed."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

DEFAULT_EXCLUSIONS = ("production_deploy", "db_write", "live_trading", "cost_over_5", "external_send")
OPT_IN_CATEGORIES = ("runner_push_only", "doc_draft")
OPT_IN_MARKER = "opt_in:v1"
OPT_IN_V2_MARKER = "opt_in:v2"
SELECTABLE_CATEGORIES = {
    "production_deploy": ("운영 배포", "high"),
    "db_write": ("데이터베이스 쓰기", "high"),
    "live_trading": ("실매매", "high"),
    "cost_over_5": ("5달러 초과 비용", "high"),
    "external_send": ("외부 발송", "high"),
    "runner_push_only": ("러너 푸시 전용", "medium"),
    "doc_draft": ("문서 초안", "medium"),
}
OPT_IN_TOOLS = ("pipeline_runner_submit", "canonical_document_register")
# These names denote tools whose implementation cannot deploy, write DB rows,
# place orders or send messages. Generic shell/browser/proposal text is unknown.
READ_ACTIONS = frozenset({
    "read_file", "read_remote_file", "search_code", "list_remote_dir",
    "git_remote_status", "web_search", "query_database", "query_db",
})
CATEGORY_ACTIONS = {
    "deploy_safe": "production_deploy", "bluegreen": "production_deploy",
    "deploy.sh": "production_deploy", "reload-api": "production_deploy",
    "db_safe_write": "db_write", "db_write": "db_write", "migration": "db_write",
    "execute_sql_write": "db_write", "kis_order": "live_trading", "go100_order": "live_trading",
    "send_telegram": "external_send", "send_email": "external_send",
    "external_send": "external_send", "paid_action": "cost_over_5",
}


async def try_apply_policy(conn, request_id, tenant_id, session_id):
    """An unavailable policy store leaves the existing card pending."""
    try:
        return await apply_policy(conn, request_id, tenant_id, session_id)
    except Exception:
        logging.getLogger(__name__).warning("session_policy_unavailable request=%s", request_id)
        return None


def policy_tool_for_step(step):
    from app.services.next_step_proposals import approval_class

    return step["tool"] if approval_class(step)[0] == "auto" else ""


def require_human_owner(user):
    """Only the authenticated human CEO/admin can create or renew a grant."""
    from fastapi import HTTPException

    if (user.get("auth_type") != "human_session" or not user.get("is_admin")
            or not user.get("user_id") or str(user["user_id"]).startswith(("system:", "agent:"))):
        raise HTTPException(status_code=403, detail="Human CEO authentication required")


def excluded_category(card):
    """Use persisted structural fields; free-form summaries never establish safety."""
    return _card_categories(card)[0]


def _card_categories(card):
    if card.get("tier") != "approve" or card.get("risk_level") not in {"low", "medium"}:
        return ("unknown",)
    action, gate = card.get("action_type"), card.get("gate_source")
    scope = card.get("approval_scope") or {}
    if isinstance(scope, str):
        try:
            scope = json.loads(scope)
        except (ValueError, TypeError):
            return ("unknown",)
    if not isinstance(scope, dict):
        return ("unknown",)

    next_step = gate == "next_step" and action == "next_step"
    raw_tool = scope.get("policy_tool_raw")
    opt_in_card = next_step and raw_tool in OPT_IN_TOOLS
    if gate == "live_trading":
        category = gate
    elif action in CATEGORY_ACTIONS:
        category = CATEGORY_ACTIONS[action]
    elif gate in DEFAULT_EXCLUSIONS:
        category = gate
    else:
        # A next-step envelope is classified by its server-persisted tool.
        if next_step:
            action = scope.get("policy_tool")
        elif gate != "general":
            return ("unknown",)
        category = "read_only" if action in READ_ACTIONS else CATEGORY_ACTIONS.get(action)

    estimate = scope.get("estimated_cost_usd")
    if estimate is not None or category == "cost_over_5":
        try:
            cost = Decimal(str(estimate))
        except (InvalidOperation, ValueError):
            return ("unknown",)
        if not cost.is_finite() or cost < 0:
            return ("unknown",)
        if cost > 5:
            # A price cannot classify an otherwise unknown action or widen
            # the existing low-cost runner and document grants.
            if opt_in_card or category is None:
                return ("unknown",)
            if category == "read_only":
                return ("cost_over_5", "read_only")
            if category != "cost_over_5":
                return (category, "cost_over_5")
    if category:
        return (category,)
    if not opt_in_card or scope.get("policy_class_reason") != f"tool={raw_tool}":
        return ("unknown",)
    if raw_tool == "pipeline_runner_submit":
        runner = scope.get("runner_policy")
        if (isinstance(runner, dict) and runner.get("push_only") is True
                and runner.get("deploy_policy") == "push_only"
                and runner.get("mentions_migration") is False):
            return ("runner_push_only",)
    else:
        doc = scope.get("doc_policy")
        if (isinstance(doc, dict) and doc.get("draft") is True
                and doc.get("approval_requested") is False):
            return ("doc_draft",)
    return ("unknown",)


def _effective_exclusions(exclusions):
    exclusions = set(exclusions)
    if OPT_IN_V2_MARKER not in exclusions:
        exclusions.update(DEFAULT_EXCLUSIONS)
        if OPT_IN_MARKER not in exclusions:
            exclusions.update(OPT_IN_CATEGORIES)
    return exclusions


def _allowed_category(card, exclusions):
    categories = _card_categories(card)
    if categories[0] == "unknown" or _effective_exclusions(exclusions).intersection(categories):
        return None
    return categories[0]


def is_excluded(card, exclusions):
    return _allowed_category(card, exclusions) is None


async def disable_spent(conn, tenant_id, session_id):
    await conn.execute(
        """UPDATE session_auto_approve_policies
           SET enabled=false, disabled_at=now(),
               disabled_reason=CASE WHEN expires_at <= now() THEN 'expired' ELSE 'count_exhausted' END
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND enabled
             AND (expires_at <= now() OR (max_count IS NOT NULL AND used_count >= max_count))""",
        tenant_id, session_id,
    )


async def consume_policy(conn, tenant_id, policy_id):
    """Reserve one approval atomically; callers commit it with the card decision."""
    return await conn.fetchrow(
        """UPDATE session_auto_approve_policies SET used_count=used_count+1
           WHERE tenant_id=$1::uuid AND id=$2::uuid AND enabled AND expires_at > now()
             AND (max_count IS NULL OR used_count < max_count)
           RETURNING *""", tenant_id, policy_id,
    )


async def apply_policy(conn, request_id, tenant_id, session_id):
    """Approve a newly created card and debit its policy in one transaction.

    Lock the card first so retries of a producer cannot debit a grant twice.
    Every policy lookup and write is scoped to the caller's tenant.
    """
    async with conn.transaction():
        await disable_spent(conn, tenant_id, session_id)
        card = await conn.fetchrow(
            """SELECT * FROM agent_permission_requests
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND requested_by=$3
                 AND decision='pending' AND expires_at > now() FOR UPDATE""",
            request_id, tenant_id, str(session_id),
        )
        if not card:
            return None
        policy = await conn.fetchrow(
            """SELECT * FROM session_auto_approve_policies
               WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND enabled
                 AND expires_at > now() AND (max_count IS NULL OR used_count < max_count)""",
            tenant_id, session_id,
        )
        if not policy:
            return None
        category = _allowed_category(card, policy["excluded_categories"])
        if category is None:
            return None
        policy = await consume_policy(conn, tenant_id, policy["id"])
        if not policy:
            return None
        row = await conn.fetchrow(
            """UPDATE agent_permission_requests
               SET decision='approved', decided_by=$3, decided_at=now(), updated_at=now(),
                   reason=COALESCE(reason,'') || $4::text
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND decision='pending'
               RETURNING *""", request_id, tenant_id, "policy:" + str(policy["id"]),
            f" 자동승인(정책:{category})",
        )
        if not row:
            # A trigger or a future writer must not leave a charged, unapproved card.
            raise RuntimeError("policy approval lost its locked pending card")
        await disable_spent(conn, tenant_id, session_id)
        return dict(row)


async def read_policy(conn, tenant_id, session_id):
    await disable_spent(conn, tenant_id, session_id)
    row = await conn.fetchrow(
        """SELECT * FROM session_auto_approve_policies
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid""", tenant_id, session_id,
    )
    recent = await conn.fetch(
        """SELECT id::text, action_type, action_summary, decided_at, decided_by
           FROM agent_permission_requests
           WHERE tenant_id=$1::uuid AND requested_by=$2 AND decided_by LIKE 'policy:%'
           ORDER BY decided_at DESC, id DESC LIMIT 10""", tenant_id, str(session_id),
    )
    result = dict(row) if row else {}
    exclusions = result.get("excluded_categories", DEFAULT_EXCLUSIONS)
    effective_exclusions = _effective_exclusions(exclusions)
    allowed = [category for category in SELECTABLE_CATEGORIES if category not in effective_exclusions]
    seconds = max(0, int((result["expires_at"] - datetime.now(timezone.utc)).total_seconds())) if row else 0
    unlimited = row is not None and result["max_count"] is None
    remaining = 0
    if row:
        remaining = None if unlimited else max(0, result["max_count"] - result["used_count"])
    result.update(
        enabled=bool(result.get("enabled") and seconds > 0 and (remaining is None or remaining > 0)),
        unlimited=unlimited,
        remaining_count=remaining, remaining_seconds=seconds,
        excluded_categories=[category for category in exclusions
                             if category not in (OPT_IN_MARKER, OPT_IN_V2_MARKER)],
        available_opt_in_categories=list(OPT_IN_CATEGORIES),
        allowed_opt_in=[category for category in OPT_IN_CATEGORIES if category in allowed],
        selectable_categories=[{"key": key, "label": label, "risk": risk}
                               for key, (label, risk) in SELECTABLE_CATEGORIES.items()],
        allowed_categories=allowed,
        allow_all=len(allowed) == len(SELECTABLE_CATEGORIES),
        recent_auto_approvals=[dict(item) for item in recent],
    )
    return result


async def put_policy(conn, tenant_id, session_id, user_id, *, enabled, hours, max_count,
                     excluded_categories, allowed_opt_in=(), allow_all=False):
    # The unique session row serializes renewal against count reservations.
    selectable = set(SELECTABLE_CATEGORIES)
    exclusions = set(excluded_categories)
    if allow_all:
        exclusions.difference_update(selectable)
    else:
        exclusions.update(selectable.difference(allowed_opt_in))
    exclusions = sorted(exclusions | {OPT_IN_V2_MARKER})
    async with conn.transaction():
        await conn.execute(
            """INSERT INTO session_auto_approve_policies
               (tenant_id, session_id, enabled, expires_at, max_count, created_by,
                excluded_categories, disabled_at, disabled_reason)
               VALUES ($1::uuid,$2::uuid,$3,now()+make_interval(hours => $4::int),$5,$6,$7::text[],
                       CASE WHEN $3 THEN NULL ELSE now() END,
                       CASE WHEN $3 THEN NULL ELSE 'manual' END)
               ON CONFLICT (tenant_id,session_id) DO UPDATE
               SET id=gen_random_uuid(), enabled=EXCLUDED.enabled, expires_at=EXCLUDED.expires_at,
                   max_count=EXCLUDED.max_count, used_count=0, created_by=EXCLUDED.created_by,
                   created_at=now(), excluded_categories=EXCLUDED.excluded_categories,
                   disabled_at=EXCLUDED.disabled_at, disabled_reason=EXCLUDED.disabled_reason""",
            tenant_id, session_id, enabled, hours, max_count, str(user_id), exclusions,
        )
        return await read_policy(conn, tenant_id, session_id)


async def delete_policy(conn, tenant_id, session_id):
    await conn.execute(
        """UPDATE session_auto_approve_policies
           SET enabled=false, disabled_at=now(), disabled_reason='manual'
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid""", tenant_id, session_id,
    )
    return await read_policy(conn, tenant_id, session_id)


async def reaction_reason(conn, session_id, message):
    """Respect the existing card revoke path before delivering a queued action."""
    marker = "[session_policy_approval] "
    ids = [line[len(marker):] for line in message.splitlines() if line.startswith(marker)]
    if not ids:
        return None
    from uuid import UUID

    try:
        request_id = UUID(ids[0]) if len(ids) == 1 else None
    except ValueError:
        request_id = None
    if request_id is None:
        return "invalid_policy_approval"
    valid = await conn.fetchval(
        """SELECT r.id FROM agent_permission_requests r
           JOIN chat_sessions s ON s.tenant_id=r.tenant_id AND s.id=$2::uuid
           WHERE r.id=$1::uuid AND r.tenant_id=s.tenant_id AND r.requested_by=$3
             AND r.decision='approved' AND r.expires_at > now() AND r.decided_by LIKE 'policy:%'""",
        request_id, session_id, str(session_id),
    )
    return None if valid else "policy_approval_revoked"
