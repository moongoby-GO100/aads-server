"""Tenant-fenced, bounded session approval grants. Unknown actions fail closed."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

DEFAULT_EXCLUSIONS = ("production_deploy", "db_write", "live_trading", "cost_over_5", "external_send")
GOAL_WORK_CATEGORY = "goal_work_registration"
GOAL_WORK_TOOLS = ("work_item_create", "work_item_bind_job")
OPT_IN_CATEGORIES = ("runner_push_only", "doc_draft", GOAL_WORK_CATEGORY)
OPT_IN_MARKER = "opt_in:v1"
OPT_IN_V2_MARKER = "opt_in:v2"
# Pre-existing v2 grants did not offer goal work, even when they allowed all categories.
_GOAL_WORK_OPT_IN_MARKER = "opt_in:goal_work_registration"
REACTION_MARKER = "[session_policy_approval] "
SELECTABLE_CATEGORIES = {
    "production_deploy": ("운영 배포", "high"),
    "db_write": ("데이터베이스 쓰기", "high"),
    "live_trading": ("실매매", "high"),
    "cost_over_5": ("5달러 초과 비용", "high"),
    "external_send": ("외부 발송", "high"),
    "runner_push_only": ("러너 푸시 전용", "medium"),
    "doc_draft": ("문서 초안", "medium"),
    GOAL_WORK_CATEGORY: ("목표 업무 등록", "medium"),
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
_NEXT_STEP_ELEVATED_CATEGORIES = frozenset({
    "production_deploy", "db_write", "runner_push_only", "cost_over_5", GOAL_WORK_CATEGORY,
})
_NEXT_STEP_BLOCKED_TOOLS = frozenset({
    "write_remote_file", "patch_remote_file", "run_remote_command", "pc_execute", "device_command",
})
_DB_WRITE_TOOLS = frozenset(tool for tool, category in CATEGORY_ACTIONS.items() if category == "db_write")

_RECIPIENT_POLICIES = """
SELECT p.tenant_id, p.session_id, p.enabled, p.expires_at, p.max_count, p.used_count,
       p.excluded_categories
  FROM unnest($1::uuid[], $2::uuid[]) AS r(tenant_id, session_id)
  JOIN session_auto_approve_policies p USING (tenant_id, session_id)
"""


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


def _approval_scope(card):
    scope = card.get("approval_scope") or {}
    if isinstance(scope, str):
        try:
            scope = json.loads(scope)
        except (ValueError, TypeError):
            return None
    return scope if isinstance(scope, dict) else None


def _goal_work_review(card, scope):
    from app.services.next_step_proposals import has_goal_change_blocker

    execution = scope.get("approval_execution")
    if (scope.get("goal_work_source_blocked")
            or scope.get("exec_tool") not in (None, scope["policy_tool_raw"])
            or (execution is not None and (not isinstance(execution, dict) or execution.get("direct_allowed")))):
        return None
    fields = {"action_summary": card.get("action_summary") or ""}
    for key in ("exec", "exec_input", "tool_input"):
        if key in scope:
            fields[f"approval_scope.{key}"] = scope[key]
    if any(has_goal_change_blocker(text) for text in fields.values()):
        return None
    return {"scanned_fields": list(fields), "match_count": 0}


def _next_step_category(scope, card=None):
    tool, reason = scope.get("policy_tool_raw"), scope.get("policy_class_reason")
    if not isinstance(tool, str) or not isinstance(reason, str) or tool in _NEXT_STEP_BLOCKED_TOOLS:
        return None
    if reason == "goal_state_change" or reason.startswith("goal_state_change:"):
        if card is not None and tool in GOAL_WORK_TOOLS and _goal_work_review(card, scope) is not None:
            return GOAL_WORK_CATEGORY
        return None
    if tool == "pipeline_runner_approve":
        if reason not in {"deploy_restart", "tool=pipeline_runner_approve"}:
            return None
        runner = scope.get("runner_approval")
        if (isinstance(runner, dict) and isinstance(runner.get("job_id"), str)
                and runner["job_id"] and runner.get("push_only") is True):
            return "runner_push_only"
        return "production_deploy"
    if reason in {"deploy_restart", "tool=deploy_safe"}:
        return "production_deploy"
    if reason == "db_write" or (tool in _DB_WRITE_TOOLS and reason in {f"tool={tool}", "destructive_or_db_write"}):
        return "db_write"
    if reason == "cost_payment":
        return "cost_over_5"
    if reason == "auto_class" and tool in READ_ACTIONS:
        return "read_only"
    return None


def _card_categories(card):
    risk = card.get("risk_level")
    if card.get("tier") != "approve" or risk not in {"low", "medium", "high"}:
        return ("unknown",)
    action, gate = card.get("action_type"), card.get("gate_source")
    scope = _approval_scope(card)
    if scope is None:
        return ("unknown",)

    next_step = gate == "next_step" and action == "next_step"
    opt_in_card = False
    if next_step:
        raw_tool = scope.get("policy_tool_raw")
        opt_in_card = raw_tool in OPT_IN_TOOLS and scope.get("policy_class_reason") == f"tool={raw_tool}"
        category = _next_step_category(scope, card)
        if risk == "high" and category not in _NEXT_STEP_ELEVATED_CATEGORIES:
            return ("unknown",)
        # Older read-only cards predate the raw tool/reason fields.
        legacy_tool = scope.get("policy_tool")
        if ("policy_tool_raw" not in scope and "policy_class_reason" not in scope
                and isinstance(legacy_tool, str) and legacy_tool in READ_ACTIONS):
            category = "read_only"
    elif risk == "high":
        return ("unknown",)
    elif gate == "live_trading":
        category = gate
    elif action in CATEGORY_ACTIONS:
        category = CATEGORY_ACTIONS[action]
    elif gate in DEFAULT_EXCLUSIONS:
        category = gate
    elif gate == "general":
        category = "read_only" if action in READ_ACTIONS else CATEGORY_ACTIONS.get(action)
    else:
        return ("unknown",)

    estimate = scope.get("estimated_cost_usd")
    if estimate is not None or (category == "cost_over_5" and not next_step):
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
    if not opt_in_card:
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
    if _GOAL_WORK_OPT_IN_MARKER not in exclusions:
        exclusions.add(GOAL_WORK_CATEGORY)
    if OPT_IN_V2_MARKER not in exclusions:
        exclusions.update(DEFAULT_EXCLUSIONS)
        if OPT_IN_MARKER not in exclusions:
            exclusions.update(OPT_IN_CATEGORIES)
    return exclusions


def _allowed_category(card, exclusions):
    categories = _card_categories(card)
    if card.get("risk_level") == "high" and OPT_IN_V2_MARKER not in exclusions:
        return None
    if categories[0] == "unknown" or _effective_exclusions(exclusions).intersection(categories):
        return None
    return categories[0]


def is_excluded(card, exclusions):
    return _allowed_category(card, exclusions) is None


async def disable_spent(conn, tenant_id, session_id):
    # A reserved direct card can use the final approval while the grant remains
    # enabled. consume_policy still refuses any new reservation at the cap.
    await conn.execute(
        """UPDATE session_auto_approve_policies AS p
           SET enabled=false, disabled_at=now(),
               disabled_reason=CASE WHEN expires_at IS NOT NULL AND expires_at <= now()
                                    THEN 'expired' ELSE 'count_exhausted' END
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND enabled
             AND ((expires_at IS NOT NULL AND expires_at <= now())
                  OR (max_count IS NOT NULL AND used_count >= max_count AND NOT EXISTS (
                      SELECT 1 FROM agent_permission_requests a
                      WHERE a.tenant_id = p.tenant_id AND a.requested_by = p.session_id::text
                        AND a.decided_by = 'policy:' || p.id::text AND a.decision = 'approved'
                        AND a.expires_at > now()
                        AND a.approval_scope->'approval_execution'->>'direct_allowed' = 'true'
                        AND a.approval_scope->'approval_execution'->>'status' IN ('pending', 'claimed', 'retry')
                  )))""",
        tenant_id, session_id,
    )


async def consume_policy(conn, tenant_id, policy_id):
    """Reserve one approval atomically; callers commit it with the card decision."""
    return await conn.fetchrow(
        """UPDATE session_auto_approve_policies SET used_count=used_count+1
           WHERE tenant_id=$1::uuid AND id=$2::uuid AND enabled
             AND (expires_at IS NULL OR expires_at > now())
             AND (max_count IS NULL OR used_count < max_count)
           RETURNING *""", tenant_id, policy_id,
    )


async def apply_policy(conn, request_id, tenant_id, session_id, *, retroactive_policy_id=None):
    """Approve a card and debit its policy in one transaction.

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
                 AND (expires_at IS NULL OR expires_at > now())
                 AND (max_count IS NULL OR used_count < max_count)""",
            tenant_id, session_id,
        )
        if not policy or (retroactive_policy_id is not None and policy["id"] != retroactive_policy_id):
            return None
        category = _allowed_category(card, policy["excluded_categories"])
        if category is None:
            return None
        policy = await consume_policy(conn, tenant_id, policy["id"])
        if not policy:
            return None
        scope = _approval_scope(card)
        goal_work = category == GOAL_WORK_CATEGORY
        # Goal operations are reinjected. A pipeline job cannot certify their completion.
        review = {
            "category": category,
            "tool": scope.get("policy_tool_raw", scope.get("policy_tool") or card["action_type"]),
            "class_reason": scope.get("policy_class_reason"),
            "risk": card["risk_level"],
            "block_keyword_check": (_goal_work_review(card, scope) if goal_work else
                                    {"scanned_fields": [], "match_count": 0}),
            "policy_id": str(policy["id"]),
            "remaining_count": _policy_status(policy, datetime.now(timezone.utc))[1],
            "retroactive": retroactive_policy_id is not None,
        }
        row = await conn.fetchrow(
            """UPDATE agent_permission_requests
               SET decision='approved', decided_by=$3, decided_at=now(), updated_at=now(),
                   reason=COALESCE(reason,'') || $4::text,
                   approval_scope=jsonb_set(CASE
                       WHEN $7::boolean THEN approval_scope - 'handoff_pipeline_target'
                       WHEN gate_source = 'next_step' AND action_type = 'next_step'
                            AND approval_scope->>'exec_tool' IS NOT NULL
                           THEN jsonb_set(approval_scope, '{approval_execution}', $5::jsonb)
                       ELSE COALESCE(approval_scope, '{}'::jsonb) END, '{policy_review}', $6::jsonb)
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND decision='pending'
               RETURNING *""", request_id, tenant_id, "policy:" + str(policy["id"]),
            f" 자동승인(정책:{category})",
            json.dumps({"status": "pending", "direct_allowed": True, "attempt_count": 0}),
            json.dumps(review), goal_work,
        )
        if not row:
            # A trigger or a future writer must not leave a charged, unapproved card.
            raise RuntimeError("policy approval lost its locked pending card")
        if retroactive_policy_id is not None:
            from app.services.next_step_proposals import enqueue_retroactive_approval

            await enqueue_retroactive_approval(conn, row, tenant_id, session_id)
        await disable_spent(conn, tenant_id, session_id)
        return dict(row)


def _policy_status(row, now):
    if row is None:
        return False, 0, 0
    expires_at, max_count = row["expires_at"], row["max_count"]
    seconds = None if expires_at is None else max(0, int((expires_at - now).total_seconds()))
    remaining = None if max_count is None else max(0, max_count - row["used_count"])
    enabled = bool(row["enabled"] and (seconds is None or seconds > 0)
                   and (remaining is None or remaining > 0))
    return enabled, remaining, seconds


def _selectable_allowed_categories(exclusions):
    effective_exclusions = _effective_exclusions(exclusions)
    return [category for category in SELECTABLE_CATEGORIES if category not in effective_exclusions]


async def read_active_policies(conn, recipients):
    """Read the active grant scopes for the given (tenant_id, session_id) pairs."""
    tenant_ids, session_ids = zip(*recipients)
    rows = await conn.fetch(_RECIPIENT_POLICIES, tenant_ids, session_ids)
    now = datetime.now(timezone.utc)
    return {
        (row["tenant_id"], row["session_id"]): _selectable_allowed_categories(row["excluded_categories"])
        for row in rows if _policy_status(row, now)[0]
    }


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
    allowed = _selectable_allowed_categories(exclusions)
    enabled, remaining, seconds = _policy_status(row, datetime.now(timezone.utc))
    result.update(
        enabled=enabled,
        unlimited=remaining is None,
        unlimited_time=seconds is None,
        remaining_count=remaining, remaining_seconds=seconds,
        excluded_categories=[category for category in exclusions
                             if category not in (OPT_IN_MARKER, OPT_IN_V2_MARKER, _GOAL_WORK_OPT_IN_MARKER)],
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
    if GOAL_WORK_CATEGORY not in exclusions:
        exclusions.add(_GOAL_WORK_OPT_IN_MARKER)
    exclusions = sorted(exclusions | {OPT_IN_V2_MARKER})
    async with conn.transaction():
        await conn.execute(
            """INSERT INTO session_auto_approve_policies
               (tenant_id, session_id, enabled, expires_at, max_count, created_by,
                excluded_categories, disabled_at, disabled_reason)
               VALUES ($1::uuid,$2::uuid,$3,
                       CASE WHEN $4::int IS NULL THEN NULL ELSE now()+make_interval(hours => $4::int) END,
                       $5,$6,$7::text[],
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


async def apply_policy_to_pending(conn, tenant_id, session_id, grant):
    """Apply a committed grant from the authenticated human PUT route only."""
    remaining = grant["remaining_count"]
    limit = 50 if remaining is None else min(remaining, 50)
    if not grant["enabled"] or not limit:
        return grant
    cards = await conn.fetch(
        """SELECT id FROM agent_permission_requests
           WHERE tenant_id=$1::uuid AND requested_by=$2 AND decision='pending' AND expires_at > now()
           ORDER BY created_at, id LIMIT $3""", tenant_id, str(session_id), limit,
    )
    for card in cards:
        try:
            await apply_policy(conn, card["id"], tenant_id, session_id, retroactive_policy_id=grant["id"])
        except Exception as exc:
            logging.getLogger(__name__).warning("session_policy_retroactive_failed request=%s error_type=%s",
                                               card["id"], type(exc).__name__)
    return await read_policy(conn, tenant_id, session_id)


async def delete_policy(conn, tenant_id, session_id):
    await conn.execute(
        """UPDATE session_auto_approve_policies
           SET enabled=false, disabled_at=now(), disabled_reason='manual'
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid""", tenant_id, session_id,
    )
    return await read_policy(conn, tenant_id, session_id)


async def reaction_reason(conn, session_id, message, *, next_step_reason=None):
    """Respect the existing card revoke path before delivering a queued action."""
    ids = [line[len(REACTION_MARKER):] for line in message.splitlines() if line.startswith(REACTION_MARKER)]
    if not ids:
        return next_step_reason
    from uuid import UUID

    try:
        request_id = UUID(ids[0]) if len(ids) == 1 else None
    except ValueError:
        request_id = None
    if request_id is None:
        return "invalid_policy_approval"
    card = await conn.fetchrow(
        """SELECT r.tenant_id::text AS tenant_id, r.action_type, r.gate_source, r.action_summary,
                  r.risk_level, r.tier, r.approval_scope
           FROM agent_permission_requests r
           JOIN chat_sessions s ON s.tenant_id=r.tenant_id AND s.id=$2::uuid
           WHERE r.id=$1::uuid AND r.tenant_id=s.tenant_id AND r.requested_by=$3
             AND r.decision='approved' AND r.expires_at > now() AND r.decided_by LIKE 'policy:%'""",
        request_id, session_id, str(session_id),
    )
    if not card:
        return "policy_approval_revoked"
    if not next_step_reason:
        return None
    if card["gate_source"] != "next_step" or card["action_type"] != "next_step":
        return next_step_reason
    category = excluded_category(card)
    scope = _approval_scope(card)
    if category not in _NEXT_STEP_ELEVATED_CATEGORIES or _next_step_category({
        **scope, "policy_class_reason": next_step_reason,
    }, card) != category:
        return next_step_reason
    if category == "runner_push_only":
        from app.services.next_step_proposals import _runner_approval_is_push_only

        if not await _runner_approval_is_push_only(conn, card["tenant_id"], scope["runner_approval"]["job_id"]):
            return "runner_approval_policy_changed"
    return None
