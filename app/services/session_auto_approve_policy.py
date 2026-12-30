"""Tenant-fenced session approval grants with explicit opt-ins for unknown actions."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

DEFAULT_EXCLUSIONS = ("production_deploy", "db_write", "live_trading", "cost_over_5", "external_send")
GOAL_WORK_CATEGORY = "goal_work_registration"
GOAL_WORK_TOOLS = ("work_item_create", "work_item_bind_job")
GOAL_STATE_CATEGORY = "goal_state_verified"
GOAL_STATE_TOOLS = ("goal_update", "milestone_update", "work_item_update", "confirm_milestone", "work_item_review")
OPT_IN_CATEGORIES = ("runner_push_only", "doc_draft", GOAL_WORK_CATEGORY, GOAL_STATE_CATEGORY)
OPT_IN_MARKER = "opt_in:v1"
OPT_IN_V2_MARKER = "opt_in:v2"
_ALLOW_ANY_MARKER = "opt_in:any"
MANAGER_DECIDE_MARKER = "opt_in:manager_decide"
_MANUAL_MARKER_PREFIX = "opt_in:manual:"
_ALWAYS_MANUAL_CATEGORIES = {
    "critical_risk": "최고위험 작업",
    "live_trading_order": "실매매 주문·자금·규칙",
    "destructive_delete": "삭제·force push",
    "credentials": "비밀번호·자격증명",
    "approval_gate_change": "승인 게이트 자체 변경",
}
# Pre-existing v2 grants did not offer goal work, even when they allowed all categories.
_GOAL_WORK_OPT_IN_MARKER = "opt_in:goal_work_registration"
_GOAL_STATE_OPT_IN_MARKER = "opt_in:goal_state_verified"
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
    GOAL_STATE_CATEGORY: ("목표 상태 변경(자동 검증)", "high"),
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
    GOAL_STATE_CATEGORY,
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
        if card is not None and card.get("risk_level") == "high" and _verified_action(scope):
            return GOAL_STATE_CATEGORY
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
    if _GOAL_STATE_OPT_IN_MARKER not in exclusions:
        exclusions.add(GOAL_STATE_CATEGORY)
    if OPT_IN_V2_MARKER not in exclusions:
        exclusions.update(DEFAULT_EXCLUSIONS)
        if OPT_IN_MARKER not in exclusions:
            exclusions.update(OPT_IN_CATEGORIES)
    return exclusions


def _manual_kinds(card, scope):
    reason = scope.get("policy_class_reason")
    stored = scope.get("policy_manual_kinds")
    stored = stored if isinstance(stored, list) else []
    kinds = set()
    if card.get("risk_level") == "critical":
        kinds.add("critical_risk")
    if (card.get("gate_source") == "live_trading"
            or isinstance(reason, str) and reason.startswith("live_trading:")):
        kinds.add("live_trading_order")
    if reason in ("destructive_delete", "force_push") or "destructive_delete" in stored:
        kinds.add("destructive_delete")
    if reason == "credentials":
        kinds.add("credentials")
    if "approval_gate_change" in stored:
        kinds.add("approval_gate_change")
    return [kind for kind in _ALWAYS_MANUAL_CATEGORIES if kind in kinds]


def human_only_reason(card, scope):
    """Recognize the gate's secret binding even when the input was redacted."""
    action = card.get("action_type")
    names = (action, card.get("gate_source"), scope.get("policy_tool_raw"), scope.get("policy_tool"),
             scope.get("exec_tool"), scope.get("policy_class_reason"))
    if "vault_credential_input" in names:
        return "vault_credential_input"
    if "save_browser_credential" in names or any(
        isinstance(value, str) and value.startswith("secret:") for value in (card.get("work_key"), scope.get("target"))
    ):
        return "secret_write_requires_ceo"
    from app.services.secret_write_gate import secret_write_required

    for key, tool in (("tool_input", scope.get("policy_tool_raw") or scope.get("policy_tool") or action),
                      ("exec_input", scope.get("exec_tool"))):
        inputs = scope.get(key)
        if isinstance(tool, str) and isinstance(inputs, dict) and secret_write_required(tool, inputs):
            return "secret_write_requires_ceo"
    return None


def manager_permissions(card, scope, *, goal=None):
    """Collect every applicable permission, including overlaps on high-risk cards.

    The automatic policy classifier deliberately treats high risk as unknown.
    A manager must still check the known action and every stored manual kind.
    """
    from app.services.next_step_proposals import approval_class

    action, gate = card["action_type"], card["gate_source"]
    tool = scope.get("policy_tool_raw") or scope.get("policy_tool") or action
    reason = scope.get("policy_class_reason", "")
    kinds = set(_manual_kinds(card, scope))
    kinds.update(scope.get("policy_manual_kinds") or [])
    classified = set(_card_categories({**card, "risk_level": "medium"}))
    categories = classified - {"unknown", "read_only"}
    for name in (action, gate, tool, reason):
        if not name:
            continue
        category = CATEGORY_ACTIONS.get(name, name)
        if category in DEFAULT_EXCLUSIONS:
            categories.add(category)
        if "credential" in name or name.startswith("vault_") or name == "secret_change":
            kinds.add("credentials")
        if name in ("approval_gate", "approval_gate_change", "approve_work_recipe_registration"):
            kinds.add("approval_gate_change")
        if name in ("delete", "force_push") or name.startswith(("delete_", "remove_")) or name.endswith(
            ("_delete", "_remove")
        ):
            kinds.add("destructive_delete")
        if name == "live_trading_order":
            kinds.add(name)
    if "live_trading" in categories:
        categories.remove("live_trading")
        kinds.add("live_trading_order")

    if action in ("payment", "refund"):
        categories.add("cost_over_5")
    _manager_reason_permissions(reason, kinds, categories)
    unknown = not (kinds or categories or goal or "read_only" in classified or "doc_auto_resolve" in scope)
    # A displayed summary may add restrictions but never grant a known category.
    _, code = approval_class({
        "tool": tool, "detail": card["action_summary"], "tool_input": scope.get("tool_input"),
        "risk": "medium",
    })
    _manager_reason_permissions(code, kinds, categories)
    if Decimal(str(scope.get("estimated_cost_usd", 0))) > 5:
        categories.add("cost_over_5")
    if goal:
        factors = set(goal.get("risk_factors") or ())
        if goal.get("environment") == "production" or factors & {"production_deploy", "routing_cutover"}:
            categories.add("production_deploy")
        if factors & {"database_schema", "bulk_data_change"}:
            categories.add("db_write")
        if "financial" in factors:
            categories.add("cost_over_5")
        if "secret" in factors:
            kinds.add("credentials")
        if "security_policy" in factors:
            kinds.add("approval_gate_change")
        if "destructive" in factors:
            kinds.add("destructive_delete")
    return kinds, categories, unknown


def _manager_reason_permissions(code, kinds, categories):
    if code in ("destructive_delete", "force_push", "destructive_or_db_write"):
        kinds.add("destructive_delete")
    if code in ("approval_gate", "approval_gate_change"):
        kinds.add("approval_gate_change")
    if code == "credentials":
        kinds.add("credentials")
    if code.startswith("live_trading:"):
        kinds.add("live_trading_order")
    if code in ("db_write", "destructive_or_db_write"):
        categories.add("db_write")
    if code == "deploy_restart" and "runner_push_only" not in categories:
        categories.add("production_deploy")
    if code == "cost_payment":
        categories.add("cost_over_5")


def manager_permission_block(exclusions, kinds, categories, *, unknown):
    """Return the first missing opt-in or the category that is still excluded."""
    for kind in _ALWAYS_MANUAL_CATEGORIES:
        marker = _MANUAL_MARKER_PREFIX + kind
        if kind in kinds and marker not in exclusions:
            return marker
    if blocked := categories & _effective_exclusions(exclusions):
        return min(blocked)
    if unknown and _ALLOW_ANY_MARKER not in exclusions:
        return _ALLOW_ANY_MARKER
    return None


def _policy_decision(card, exclusions, categories):
    """Return the representative category and the opt-ins that authorized it."""
    # A secure input requires the human submission. Workflow cards require
    # the route decision and the aggregate state transition in one transaction.
    scope = _approval_scope(card)
    if scope is None or card.get("gate_source") == "goal_workflow" or human_only_reason(card, scope):
        return None, []
    category = categories[0]
    risk = card.get("risk_level")
    if category != "unknown":
        if risk == "high" and OPT_IN_V2_MARKER not in exclusions:
            return None, []
        if _effective_exclusions(exclusions).intersection(categories):
            return None, []
        return category, []

    if card.get("tier") != "approve" or risk not in ("low", "medium", "high", "critical"):
        return None, []
    reason = scope.get("policy_class_reason")
    stored_kinds = scope.get("policy_manual_kinds")
    if not isinstance(stored_kinds, list) and (
        scope.get("scope") == "single_call" and card.get("gate_source") in ("live_trading", "scheduled_job")
    ):
        # Old guard cards can target approval code without recording that fact.
        return None, []
    tools = (
        card.get("action_type"), scope.get("policy_tool_raw"), scope.get("policy_tool"), scope.get("exec_tool"),
    )
    if (isinstance(reason, str) and (reason == "goal_state_change" or reason.startswith("goal_state_change:"))
            or any(isinstance(tool, str) and (
                tool in _NEXT_STEP_BLOCKED_TOOLS or tool in GOAL_WORK_TOOLS + GOAL_STATE_TOOLS
            ) for tool in tools)):
        return None, []

    kinds = _manual_kinds(card, scope)
    if reason == "approval_gate" and "approval_gate_change" not in kinds:
        return None, []
    if kinds:
        if all(_MANUAL_MARKER_PREFIX + kind in exclusions for kind in kinds):
            return kinds[0], kinds
    elif _ALLOW_ANY_MARKER in exclusions:
        return "any", ["any"]
    return None, []


def _allowed_category(card, exclusions):
    return _policy_decision(card, exclusions, _card_categories(card))[0]


def is_excluded(card, exclusions):
    return _allowed_category(card, exclusions) is None


def _renew_payload(row):
    exclusions = list(row["excluded_categories"] or [])
    allowed = _selectable_allowed_categories(exclusions)
    expires, created = row["expires_at"], row["created_at"]
    hours = None if expires is None else round((expires - created).total_seconds() / 3600)
    return {
        "enabled": True, "hours": hours, "max_count": row["max_count"],
        "excluded_categories": [x for x in exclusions if x in SELECTABLE_CATEGORIES or x == "read_only"],
        "allowed_opt_in": allowed + (["manager_decide"] if MANAGER_DECIDE_MARKER in exclusions else []),
        "allow_all": len(allowed) == len(SELECTABLE_CATEGORIES),
        "allow_any": _ALLOW_ANY_MARKER in exclusions,
        "allowed_always_manual": _allowed_always_manual(exclusions),
    }


_PENDING_POLICY_EXECUTION = """(
    (a.decided_by = 'policy:' || p.id::text AND a.requested_by = p.session_id::text)
    OR (a.decided_by = 'manager:' || p.id::text AND a.approval_scope->>'manager_session_id' = p.session_id::text)
)"""


async def sweep_spent_policies(conn, *, limit=50):
    """Find a bounded batch; disable_spent remains the transition authority."""
    rows = await conn.fetch(
        f"""SELECT p.tenant_id, p.session_id FROM session_auto_approve_policies p
           WHERE p.enabled AND ((p.expires_at IS NOT NULL AND p.expires_at <= now())
             OR (p.max_count IS NOT NULL AND p.used_count >= p.max_count AND NOT EXISTS (
                 SELECT 1 FROM agent_permission_requests a
                 WHERE a.tenant_id = p.tenant_id AND {_PENDING_POLICY_EXECUTION} AND a.decision = 'approved'
                   AND a.expires_at > now()
                   AND a.approval_scope->'approval_execution'->>'direct_allowed' = 'true'
                   AND a.approval_scope->'approval_execution'->>'status' IN ('pending', 'claimed', 'retry')
             ))) ORDER BY p.expires_at NULLS LAST, p.id LIMIT $1""",
        limit,
    )
    for row in rows:
        await disable_spent(conn, row['tenant_id'], row['session_id'])


async def disable_spent(conn, tenant_id, session_id):
    # The update and message are one transaction, including when called inside
    # an approval transaction. Only the writer that changes enabled gets a row.
    async with conn.transaction():
        row = await conn.fetchrow(
        f"""UPDATE session_auto_approve_policies AS p
           SET enabled=false, disabled_at=now(),
               disabled_reason=CASE WHEN expires_at IS NOT NULL AND expires_at <= now()
                                    THEN 'expired' ELSE 'count_exhausted' END
           WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND enabled
             AND ((expires_at IS NOT NULL AND expires_at <= now())
                  OR (max_count IS NOT NULL AND used_count >= max_count AND NOT EXISTS (
                      SELECT 1 FROM agent_permission_requests a
                      WHERE a.tenant_id = p.tenant_id AND {_PENDING_POLICY_EXECUTION} AND a.decision = 'approved'
                        AND a.expires_at > now()
                        AND a.approval_scope->'approval_execution'->>'direct_allowed' = 'true'
                        AND a.approval_scope->'approval_execution'->>'status' IN ('pending', 'claimed', 'retry')
                  ))) RETURNING *""",
        tenant_id, session_id,
        )
        if not row:
            return
        payload = _renew_payload(row)
        metadata = {"kind": "auto_approve_expired", "policy_id": str(row["id"]),
                    "reason": row["disabled_reason"],
                    "disabled_at_kst": row["disabled_at"].astimezone(timezone(timedelta(hours=9))).isoformat(),
                    "settings": payload, "renew_payload": payload}
        reason = "만료" if row["disabled_reason"] == "expired" else "횟수 소진"
        posted = await conn.fetchrow(
            """INSERT INTO chat_messages (session_id,tenant_id,role,content,intent,attachments,idempotency_key)
               VALUES ($1::uuid,$2::uuid,'assistant',$3,'runner_notification',$4::jsonb,$5)
               ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING session_id""",
            session_id, tenant_id, f"자동승인이 {reason}되어 꺼졌습니다. 같은 설정으로 다시 켤 수 있습니다.",
            json.dumps([{"type": "auto_approve_card", "metadata": metadata}], ensure_ascii=False),
            f"auto-approve-expired:{row['id']}",
        )
        if posted:
            await conn.execute(
                "UPDATE chat_sessions SET message_count=message_count+1,updated_at=now() WHERE id=$1::uuid AND tenant_id=$2::uuid",
                session_id, tenant_id,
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


def _verified_action(scope):
    tool, inputs = scope.get("policy_tool_raw"), scope.get("tool_input")
    if (tool not in GOAL_STATE_TOOLS or not isinstance(inputs, dict)
            or any(key in scope for key in ("exec_tool", "exec_input", "approval_execution"))):
        return None
    table, id_key = {
        "goal_update": ("goals", "goal_id"), "milestone_update": ("milestones", "milestone_id"),
        "confirm_milestone": ("milestones", "milestone_id"),
        "work_item_update": ("work_items", "item_id"), "work_item_review": ("work_items", "item_id"),
    }[tool]
    try:
        target_id = str(UUID(inputs[id_key]))
    except (ValueError, TypeError, AttributeError, KeyError):
        return None
    fields = {key: value for key, value in inputs.items() if key != id_key}
    reason = fields.pop("reason", "") if tool in {"confirm_milestone", "work_item_review"} else ""
    if not isinstance(reason, str):
        return None
    if (tool == "confirm_milestone" and fields.pop("negative", False) is False
            and fields.keys() == {"ok"} and fields["ok"] is True):
        return table, target_id, "status", "completed"
    if tool == "work_item_review" and fields == {"decision": "accept"}:
        return table, target_id, "status", "completed"
    if tool == "goal_update" and fields == {"priority": "P0"}:
        return table, target_id, "priority", "P0"
    if tool.endswith("_update") and fields in ({"status": "cancelled"}, {"status": "archived"}):
        if table != "work_items" or fields["status"] == "cancelled":
            return table, target_id, "status", fields["status"]
    return None


async def _verified_linked_jobs(conn, tenant_id, goal_id, milestone_id, item_ids):
    ids = await conn.fetch(
        """SELECT DISTINCT l.task_id FROM goal_task_links l
           WHERE l.tenant_id=$1::uuid AND l.task_type='pipeline_job' AND (
             ($2::uuid IS NULL AND (l.goal_id=$3::uuid OR l.milestone_id IN (
               SELECT id FROM milestones WHERE goal_id=$3::uuid AND tenant_id=$1::uuid))) OR
             (l.milestone_id=$2::uuid AND ($4::uuid[] IS NULL OR
               COALESCE(cardinality(l.work_item_ids),0)=0 OR l.work_item_ids && $4::uuid[])))
           UNION SELECT j.job_id FROM pipeline_jobs j WHERE j.tenant_id=$1::uuid
             AND (j.milestone_id=$2::uuid OR ($2::uuid IS NULL AND j.goal_id=$3::uuid))
             AND ($4::uuid[] IS NULL OR NOT EXISTS (SELECT 1 FROM goal_task_links l
                WHERE l.tenant_id=j.tenant_id AND l.milestone_id=j.milestone_id
                  AND l.task_type='pipeline_job' AND l.task_id=j.job_id))
           ORDER BY 1""", tenant_id, milestone_id, goal_id, item_ids,
    )
    refs = [row["task_id"] for row in ids]
    if not refs:
        return []
    jobs = list(await conn.fetch(
        """SELECT job_id,project,status,commit_hash,review_verdict FROM pipeline_jobs
           WHERE tenant_id=$1::uuid AND job_id=ANY($2::text[]) ORDER BY job_id FOR UPDATE""", tenant_id, refs,
    ))
    missing = sorted(set(refs) - {job["job_id"] for job in jobs})
    if missing:
        jobs.extend(await conn.fetch(
            """SELECT job_id,project,status,row_data->>'commit_hash' AS commit_hash,
                      row_data->>'review_verdict' AS review_verdict FROM pipeline_jobs_archive
               WHERE row_data->>'tenant_id'=$1 AND job_id=ANY($2::text[]) FOR SHARE""", str(tenant_id), missing,
        ))
    return jobs if len(jobs) == len(refs) else None


async def _merged_job_proof(conn, jobs):
    import asyncio

    from app.core.project_config import get_workdir, resolve_project
    from app.services.runner_approval_precheck import _run_git

    commits, approved, branches = {}, [], {}
    async with asyncio.timeout(12):
        for job in jobs:
            sha = job["commit_hash"] or ""
            if job["status"] != "done" or not re.fullmatch(r"[a-f0-9]{40}", sha):
                return None
            repo = get_workdir(resolve_project(job["project"] or "") or "")
            if not repo:
                return None
            if repo not in branches:
                rc, branch = await _run_git(repo, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
                if rc or not re.fullmatch(r"[a-f0-9]{40}", branch):
                    return None
                branches[repo] = branch
            rc, _ = await _run_git(repo, "merge-base", "--is-ancestor", sha, branches[repo])
            if rc:
                return None
            commits[job["job_id"]] = {"status": "done", "commit": sha, "origin_main": branches[repo]}
            if job["review_verdict"] == "APPROVE" and await conn.fetchval(
                """SELECT verdict='APPROVE' AND NULLIF(model_used,'') IS NOT NULL
                          AND model_used NOT IN ('origin_session_adjudicator','cto_session_adjudicator','precheck')
                   FROM code_reviews
                   WHERE job_id=$1 AND project=$2 ORDER BY created_at DESC, id DESC LIMIT 1""",
                job["job_id"], job["project"],
            ):
                approved.append(job["job_id"])
    return commits, approved


async def _completion_proof(conn, tenant_id, session_id, milestone_id, item_id, goal_id):
    items = await conn.fetch(
        """WITH RECURSIVE tree(id) AS (
             SELECT id FROM work_items WHERE tenant_id=$1::uuid AND milestone_id=$2::uuid
               AND ($3::uuid IS NULL OR id=$3::uuid)
             UNION
             SELECT c.id FROM work_items c JOIN tree t ON c.parent_id=t.id
              WHERE c.tenant_id=$1::uuid AND c.milestone_id=$2::uuid
           ) SELECT w.id::text,w.type,w.status FROM work_items w JOIN tree t ON t.id=w.id
             WHERE w.tenant_id=$1::uuid ORDER BY w.id FOR UPDATE OF w""", tenant_id, milestone_id, item_id,
    )
    if any(row["status"] != "completed" for row in items if row["id"] != item_id):
        return None
    item_ids = [row["id"] for row in items]
    tasks = {row["id"] for row in items if row["type"] == "task"}
    proofs = await conn.fetch(
        """SELECT e.id::text,e.work_item_id::text,
                  (e.verified AND e.verification_state='verified' AND e.verified_by<>$3::uuid
                   AND e.verified_by<>w.created_by AND e.verified_by<>e.created_by) AS independent
           FROM work_item_evidence e JOIN work_items w ON w.id=e.work_item_id AND w.tenant_id=e.tenant_id
           WHERE e.tenant_id=$1::uuid AND e.work_item_id=ANY($2::uuid[])
             AND COALESCE(e.verification_state,'pending') IN ('pending','verified')
             AND (e.work_item_version IS NULL OR e.work_item_version BETWEEN w.version-2 AND w.version)
           ORDER BY e.id FOR SHARE OF e""", tenant_id, item_ids, session_id,
    )
    if not tasks or not tasks.issubset(row["work_item_id"] for row in proofs):
        return None
    independent = [row["id"] for row in proofs if row["independent"]]
    jobs = await _verified_linked_jobs(conn, tenant_id, goal_id, milestone_id, item_ids if item_id else None)
    merged = await _merged_job_proof(conn, jobs) if jobs is not None else None
    if merged is None or not (independent or merged[1]):
        return None
    return {"task_evidence_ids": [row["id"] for row in proofs], "task_count": len(tasks),
            "open_children": 0, "merged_runners": merged[0], "runner_ai_approvals": merged[1],
            "independent_evidence_ids": independent}


async def _verify_goal_state(conn, tenant_id, session_id, action):
    from app.services.goal_signals import P0_CAP, active_p0_goals, p0_cap_violation
    from app.services.goal_work_hierarchy import resolve_actor_scope
    from app.services.goal_workflow_approval import _review_milestone_status

    table, target_id, field, value = action
    user_id = await conn.fetchval(
        "SELECT user_id::text FROM chat_sessions WHERE id=$1::uuid AND tenant_id=$2::uuid", session_id, tenant_id,
    )
    if not user_id:
        return None
    actor = await resolve_actor_scope(conn, tenant_id=tenant_id, user_id=user_id, actor_session_id=str(session_id))
    if field == "priority":
        for namespace in ("goal-register:", "goal_triage:"):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", namespace + str(tenant_id))
    if table == "work_items":
        from app.core.goal_work_hierarchy_policy import goal_work_hierarchy_enabled, workflow_approval_enabled

        if not goal_work_hierarchy_enabled() or not workflow_approval_enabled():
            return None
        milestone_status = await _review_milestone_status(conn, tenant_id, target_id)
        if not milestone_status or (value == "completed" and milestone_status != "completed"):
            return None
    row = await conn.fetchrow(
        f"SELECT * FROM {table} WHERE id=$1::uuid AND tenant_id=$2::uuid FOR UPDATE", target_id, tenant_id,
    )
    if not row or not actor.may_access(str(row["project"])) or row[field] in (None, value):
        return None
    goal_id = target_id if table == "goals" else row["goal_id"]
    milestone_id = target_id if table == "milestones" else row["milestone_id"] if table == "work_items" else None
    item_id = target_id if table == "work_items" else None
    checks = {"target_table": table, "target_id": target_id, "target_project": row["project"],
              "goal_id": str(goal_id), "field": field, "previous_value": row[field], "new_value": value}
    if field == "priority":
        others = await active_p0_goals(conn, tenant_id, exclude_goal_id=target_id)
        if p0_cap_violation(current_priority=row["priority"], current_status=row["status"], new_priority=value,
                            new_status=row["status"], others=others):
            return None
        checks.update(p0_cap=P0_CAP, other_active_p0_ids=[goal["goal_id"] for goal in others])
    elif value == "completed":
        if row["status"] != ("review" if table == "milestones" else "in_review"):
            return None
        if item_id and row["assignment_id"] and await conn.fetchval(
            "SELECT session_id=$2::uuid FROM project_role_assignments WHERE id=$1::uuid AND tenant_id=$3::uuid",
            row["assignment_id"], session_id, tenant_id,
        ) is not False:
            return None
        completion = await _completion_proof(conn, tenant_id, session_id, milestone_id, item_id, goal_id)
        if completion is None:
            return None
        checks.update(completion)
    else:
        jobs = await _verified_linked_jobs(conn, tenant_id, goal_id, milestone_id, [item_id] if item_id else None)
        terminal = {"done", "completed", "error", "failed", "rejected", "rejected_done", "cancelled", "canceled",
                    "build_fail", "deploy_failed", "review_failed"}
        if jobs is None or any(job["status"] not in terminal for job in jobs):
            return None
        checks.update(active_runners=0, runner_statuses={job["job_id"]: job["status"] for job in jobs})
    return checks, actor


async def _execute_verified_goal_state(conn, tenant_id, action, checks, actor):
    from app.services.goal_workflow_approval import append_event, review_item

    table, target_id, field, value = action
    if table == "work_items" and value == "completed":
        return await review_item(conn, tenant_id=tenant_id, item_id=target_id, actor=actor, accept=True,
                                 reason="세션 정책의 목표 상태 검증 통과")
    sql = f"UPDATE {table} SET {field}=$3, updated_at=clock_timestamp()"
    if table in {"work_items", "milestones"}:
        sql += ", version=version+1"
    if table == "milestones" and value == "completed":
        sql += ", completed_at=clock_timestamp()"
    sql += f" WHERE id=$1::uuid AND tenant_id=$2::uuid AND {field}=$4"
    if table == "goals" and field == "status":
        from app.services.goal_manager import _audited_goal_status_update

        result = await _audited_goal_status_update(
            conn, target_id, value, sql, target_id, tenant_id, value, checks["previous_value"],
            source=GOAL_STATE_CATEGORY, actor=f"chat_session:{actor.session_id}",
        )
    else:
        result = await conn.execute(sql, target_id, tenant_id, value, checks["previous_value"])
    if result != "UPDATE 1":
        raise RuntimeError("goal state update lost its locked target")
    if table == "work_items":
        from uuid import uuid4

        await append_event(conn, tenant_id=tenant_id, project=checks["target_project"], aggregate_type="work_item",
                           aggregate_id=target_id, event_type="work_item_cancelled", actor=actor,
                           payload=checks, correlation_id=str(uuid4()))
    if table == "milestones" and value == "completed":
        from app.services.goal_progress import goal_progress_ratio

        goal_id = checks["goal_id"]
        progress = await goal_progress_ratio(conn, goal_id, tenant_id=tenant_id)
        await conn.execute("UPDATE goals SET progress=$3, updated_at=clock_timestamp() "
                           "WHERE id=$1::uuid AND tenant_id=$2::uuid", goal_id, tenant_id, progress)


async def _finish_verified_approval(conn, card, tenant_id, session_id, prepared):
    action, checks, actor, inbox_id = prepared
    request_id = card["id"]
    outcome = {"status": "done"}
    try:
        async with conn.transaction():
            await _execute_verified_goal_state(conn, tenant_id, action, checks, actor)
    except Exception as exc:
        outcome = {"status": "failed", "error_type": type(exc).__name__}
        await conn.execute(
            """UPDATE session_auto_approve_policies
               SET excluded_categories=array_append(excluded_categories,$3)
               WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND NOT ($3=ANY(excluded_categories))""",
            tenant_id, session_id, GOAL_STATE_CATEGORY,
        )
        await conn.execute(
            """WITH posted AS (
                   INSERT INTO chat_messages (session_id,tenant_id,role,content,intent,idempotency_key)
                   SELECT id, tenant_id, 'assistant', $3, 'runner_notification', $4 FROM chat_sessions
                   WHERE id=$1::uuid AND tenant_id=$2::uuid
                   ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING session_id
               ) UPDATE chat_sessions SET message_count=message_count+1,updated_at=now()
                 WHERE tenant_id=$2::uuid AND id IN (SELECT session_id FROM posted)""",
            inbox_id, tenant_id, f"목표 상태 변경 자동 검증 승인 후 실행에 실패했습니다. "
            f"세션 {session_id}의 해당 분류를 껐습니다. 승인 카드 {request_id}", f"goal-state-failed:{request_id}",
        )
    return await conn.fetchrow(
        """UPDATE agent_permission_requests
           SET approval_scope=jsonb_set(approval_scope,'{policy_review,execution}',$3::jsonb),updated_at=now()
           WHERE id=$1::uuid AND tenant_id=$2::uuid RETURNING *""", request_id, tenant_id, json.dumps(outcome),
    )


async def _prepare_verified_approval(conn, tenant_id, session_id, policy, scope):
    from app.services.chat_service import _is_local_active_api_slot
    from app.services.runner_repeat_guard import _CEO_WORKSPACE

    if not _is_local_active_api_slot():
        return None
    # The caller holds the policy row, so renewals and other approvals cannot race the daily cap.
    used = await conn.fetchval(
        """SELECT count(*) FROM agent_permission_requests
           WHERE tenant_id=$1::uuid AND requested_by=$2 AND decided_by LIKE 'policy:%'
             AND decided_at > now()-interval '24 hours' AND approval_scope->'policy_review'->>'category'=$3""",
        tenant_id, str(session_id), GOAL_STATE_CATEGORY,
    )
    if used >= 20:
        return None
    inbox = await conn.fetchval(
        f"""SELECT s.id FROM chat_sessions s JOIN chat_workspaces w ON w.id=s.workspace_id AND w.tenant_id=s.tenant_id
            WHERE s.tenant_id=$1::uuid AND s.user_id::text=$2 AND {_CEO_WORKSPACE}
            ORDER BY s.updated_at DESC,s.id LIMIT 1""", tenant_id, str(policy["created_by"]),
    )
    if not inbox:
        return None
    action = _verified_action(scope)
    verified = await _verify_goal_state(conn, tenant_id, session_id, action)
    if verified is None or not _is_local_active_api_slot():
        return None
    checks, actor = verified
    checks["approvals_in_last_24h"] = used
    return action, checks, actor, inbox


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
        categories = _card_categories(card)
        if categories[0] == GOAL_STATE_CATEGORY:
            policy = await conn.fetchrow(
                """SELECT * FROM session_auto_approve_policies
                   WHERE tenant_id=$1::uuid AND session_id=$2::uuid AND id=$3::uuid AND enabled
                     AND (expires_at IS NULL OR expires_at > now())
                     AND (max_count IS NULL OR used_count < max_count) FOR UPDATE""",
                tenant_id, session_id, policy["id"],
            )
            if not policy:
                return None
        category, allowances = _policy_decision(card, policy["excluded_categories"], categories)
        if category is None:
            return None
        scope = _approval_scope(card)
        verified = None
        if category == GOAL_STATE_CATEGORY:
            verified = await _prepare_verified_approval(conn, tenant_id, session_id, policy, scope)
            if verified is None:
                return None
        policy = await consume_policy(conn, tenant_id, policy["id"])
        if not policy:
            return None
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
        if allowances:
            review["allowances"] = allowances
        if verified:
            review["verification"] = verified[1]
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
            json.dumps(review), goal_work or bool(verified),
        )
        if not row:
            # A trigger or a future writer must not leave a charged, unapproved card.
            raise RuntimeError("policy approval lost its locked pending card")
        if verified:
            row = await _finish_verified_approval(conn, row, tenant_id, session_id, verified)
        elif retroactive_policy_id is not None:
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


def _allowed_always_manual(exclusions):
    return [key for key in _ALWAYS_MANUAL_CATEGORIES if _MANUAL_MARKER_PREFIX + key in exclusions]


def _validate_policy_limits(exclusions, *, hours, max_count):
    if MANAGER_DECIDE_MARKER in exclusions and (not hours or not max_count or hours < 0 or max_count < 0):
        from fastapi import HTTPException

        raise HTTPException(422, "Manager decisions require positive time and count limits")
    if hours is not None and max_count is not None:
        return
    if (
        _ALLOW_ANY_MARKER in exclusions
        or _allowed_always_manual(exclusions)
        or any(SELECTABLE_CATEGORIES[key][1] == "high" for key in _selectable_allowed_categories(exclusions))
    ):
        from fastapi import HTTPException

        raise HTTPException(
            status_code=422,
            detail="Sensitive permissions require both a time limit and an approval count limit",
        )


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
    manager_decide = bool(enabled and remaining and seconds and MANAGER_DECIDE_MARKER in exclusions)
    result.update(
        policy_id=str(row["id"]) if row else None,
        enabled=enabled,
        unlimited=remaining is None,
        unlimited_time=seconds is None,
        remaining_count=remaining, remaining_seconds=seconds,
        excluded_categories=[category for category in exclusions
                             if category not in (OPT_IN_MARKER, OPT_IN_V2_MARKER, _GOAL_WORK_OPT_IN_MARKER,
                                                 _GOAL_STATE_OPT_IN_MARKER, _ALLOW_ANY_MARKER, MANAGER_DECIDE_MARKER)
                             and not (isinstance(category, str) and category.startswith(_MANUAL_MARKER_PREFIX))],
        manager_decide=manager_decide,
        available_opt_in_categories=list(OPT_IN_CATEGORIES),
        allowed_opt_in=[category for category in OPT_IN_CATEGORIES if category in allowed]
                       + (["manager_decide"] if manager_decide else []),
        selectable_categories=[{"key": key, "label": label, "risk": risk}
                               for key, (label, risk) in SELECTABLE_CATEGORIES.items()],
        allowed_categories=allowed,
        allow_all=len(allowed) == len(SELECTABLE_CATEGORIES),
        supports_allow_any=True,
        supports_unlimited_extended=False,
        allow_any=_ALLOW_ANY_MARKER in exclusions,
        always_manual_categories=[{"key": key, "label": label} for key, label in _ALWAYS_MANUAL_CATEGORIES.items()],
        allowed_always_manual=_allowed_always_manual(exclusions),
        recent_auto_approvals=[dict(item) for item in recent],
    )
    return result


_POLICY_ADVISORY_LOCK_PREFIX = "session_auto_approve_policy:"
_UNSET = object()


def _normalize_lock_uuid(value) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(value).strip().lower()


def _policy_lock_key(tenant_id, session_id) -> str:
    return f"{_POLICY_ADVISORY_LOCK_PREFIX}{_normalize_lock_uuid(tenant_id)}:{_normalize_lock_uuid(session_id)}"


async def _lock_session_policy_key(conn, tenant_id, session_id) -> None:
    """Serialize policy creation, renewal, deletion, and bulk operations per (tenant_id, session_id)."""
    try:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            _policy_lock_key(tenant_id, session_id),
        )
    except Exception as exc:
        if type(exc).__module__.startswith("sqlite3") and "no such function" in str(exc):
            return
        raise


async def put_policy(conn, tenant_id, session_id, user_id, *, enabled, hours, max_count,
                     excluded_categories, allowed_opt_in=(), allow_all=False,
                     allow_any=False, allowed_always_manual=(), expected_policy_id=_UNSET):
    from fastapi import HTTPException

    # The unique session row + per-(tenant,session) advisory lock serialize renewal against count reservations.
    selectable = set(SELECTABLE_CATEGORIES)
    exclusions = set(excluded_categories)
    exclusions.discard(MANAGER_DECIDE_MARKER)
    if "manager_decide" in allowed_opt_in:
        exclusions.add(MANAGER_DECIDE_MARKER)
        _validate_policy_limits(exclusions, hours=hours, max_count=max_count)
    if allow_all:
        exclusions.difference_update(selectable)
    else:
        exclusions.update(selectable.difference(allowed_opt_in))
    if GOAL_WORK_CATEGORY not in exclusions:
        exclusions.add(_GOAL_WORK_OPT_IN_MARKER)
    if GOAL_STATE_CATEGORY not in exclusions:
        exclusions.add(_GOAL_STATE_OPT_IN_MARKER)
    if allow_any:
        exclusions.add(_ALLOW_ANY_MARKER)
    exclusions.update(_MANUAL_MARKER_PREFIX + key for key in allowed_always_manual)
    exclusions = sorted(exclusions | {OPT_IN_V2_MARKER})
    async with conn.transaction():
        await _lock_session_policy_key(conn, tenant_id, session_id)
        if expected_policy_id is not _UNSET:
            existing = await conn.fetchrow(
                "SELECT id FROM session_auto_approve_policies WHERE tenant_id=$1::uuid AND session_id=$2::uuid FOR UPDATE",
                tenant_id, session_id,
            )
            current_id = str(existing["id"]) if existing else None
            expected_id = str(expected_policy_id) if expected_policy_id is not None else None
            if current_id != expected_id:
                raise HTTPException(
                    status_code=409,
                    detail="Policy state changed concurrently; refresh and retry",
                )
        if enabled:
            _validate_policy_limits(exclusions, hours=hours, max_count=max_count)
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


async def delete_policy(conn, tenant_id, session_id, *, user=None):
    async with conn.transaction():
        await _lock_session_policy_key(conn, tenant_id, session_id)
        existing = await conn.fetchrow(
            """SELECT excluded_categories FROM session_auto_approve_policies
               WHERE tenant_id=$1::uuid AND session_id=$2::uuid FOR UPDATE""", tenant_id, session_id,
        )
        if existing and MANAGER_DECIDE_MARKER in (existing["excluded_categories"] or ()):
            require_human_owner(user or {})
        await conn.execute(
            """UPDATE session_auto_approve_policies
               SET id=gen_random_uuid(), enabled=false, disabled_at=now(), disabled_reason='manual'
               WHERE tenant_id=$1::uuid AND session_id=$2::uuid""", tenant_id, session_id,
        )
        return await read_policy(conn, tenant_id, session_id)


async def reaction_reason(conn, session_id, message, *, next_step_reason=None):
    """Respect the existing card revoke path before delivering a queued action."""
    markers = [line[len(REACTION_MARKER):] for line in message.splitlines() if line.startswith(REACTION_MARKER)]
    if not markers:
        return next_step_reason
    if len(markers) != 1:
        return "invalid_policy_approval"
    card_id, separator, marker_allowances = markers[0].partition(" ")
    if separator and not marker_allowances:
        return "invalid_policy_approval"
    try:
        request_id = UUID(card_id)
    except ValueError:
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
    scope = _approval_scope(card) or {}
    review = scope.get("policy_review")
    if not isinstance(review, dict):
        review = {}
    allowances = review.get("allowances", [])
    if (marker_allowances.split(",") if marker_allowances else []) != allowances:
        return "invalid_policy_approval"
    if review.get("category") == GOAL_STATE_CATEGORY:
        return "goal_state_verified_already_processed"
    if not next_step_reason:
        return None
    if card["gate_source"] != "next_step" or card["action_type"] != "next_step":
        return next_step_reason
    category = excluded_category(card)
    if allowances and category == "unknown" and next_step_reason == review.get("class_reason"):
        return None
    if category not in _NEXT_STEP_ELEVATED_CATEGORIES or _next_step_category({
        **scope, "policy_class_reason": next_step_reason,
    }, card) != category:
        return next_step_reason
    if category == "runner_push_only":
        from app.services.next_step_proposals import _runner_approval_is_push_only

        if not await _runner_approval_is_push_only(conn, card["tenant_id"], scope["runner_approval"]["job_id"]):
            return "runner_approval_policy_changed"
    return None
