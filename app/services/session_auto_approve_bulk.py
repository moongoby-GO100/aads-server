"""Tenant-scoped session auto-approve policy listing and transactional general-unlimited bulk actions.

Option 2 policy contract (CEO decision 8fb5c518-d6e9-411e-8e26-3b6e9f6477c8):
- General bulk unlimited preserves existing general allowed scope and used_count.
- Unset sessions, when explicitly included via include_inactive=true, are created as read-only unlimited.
- Sensitive permissions (high-risk selectable categories, allow_any, or any allowed_always_manual)
  MUST NEVER be converted to unlimited via bulk general policy (422 regardless of confirm_sensitive);
  sensitive automation requires bounded pre-delegation grants (/chat/auto-approve-delegations).
- Inactive targets without include_inactive=true return 422; manually revoked or concurrently changed
  targets return 409. No retroactive execution of pending approval cards is performed.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.services.session_auto_approve_policy import (
    _ALLOW_ANY_MARKER,
    _GOAL_STATE_OPT_IN_MARKER,
    _GOAL_WORK_OPT_IN_MARKER,
    _MANUAL_MARKER_PREFIX,
    DEFAULT_EXCLUSIONS,
    OPT_IN_MARKER,
    OPT_IN_V2_MARKER,
    SELECTABLE_CATEGORIES,
    _allowed_always_manual,
    _lock_session_policy_key,
    _policy_status,
    _selectable_allowed_categories,
    _validate_policy_limits,
)

logger = logging.getLogger(__name__)
PolicyScope = Literal["work", "term", "test"]
BulkPolicyAction = Literal["unlimited", "disable"]

_INTERNAL_MARKERS = frozenset({
    OPT_IN_MARKER, OPT_IN_V2_MARKER, _GOAL_WORK_OPT_IN_MARKER, _GOAL_STATE_OPT_IN_MARKER, _ALLOW_ANY_MARKER,
})
_READ_ONLY_EXCLUDED_CATEGORIES = sorted(set(SELECTABLE_CATEGORIES) | {OPT_IN_V2_MARKER})
_REACTIVATABLE_SPENT_REASONS = frozenset({"expired", "count_exhausted"})
_SCOPE_SQL = {
    "work": "UPPER(TRIM(COALESCE(w.project_key, ''))) NOT IN ('TERM', 'TEST')",
    "term": "UPPER(TRIM(COALESCE(w.project_key, ''))) = 'TERM'",
    "test": "UPPER(TRIM(COALESCE(w.project_key, ''))) = 'TEST'",
}
# Matches _policy_status(): int((expires_at - now).total_seconds()) > 0 means >= 1s remaining.
_EFFECTIVE_ENABLED_AT_CLOCK_SQL = (
    "(COALESCE(enabled, false)"
    " AND (expires_at IS NULL OR expires_at >= clock_timestamp() + interval '1 second')"
    " AND (max_count IS NULL OR COALESCE(used_count, 0) < max_count))"
)


class BulkAutoApproveTargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: UUID
    policy_id: UUID | None
    enabled: StrictBool
    used_count: StrictInt = Field(ge=0)


class BulkAutoApprovePoliciesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: PolicyScope
    action: BulkPolicyAction
    targets: list[BulkAutoApproveTargetIn] = Field(min_length=1, max_length=500)
    include_inactive: StrictBool = False
    confirm_sensitive: StrictBool = False

    @field_validator("targets")
    @classmethod
    def _reject_duplicate_sessions(cls, targets: list[BulkAutoApproveTargetIn]) -> list[BulkAutoApproveTargetIn]:
        seen: set[UUID] = set()
        for target in targets:
            if target.session_id in seen:
                raise ValueError("Duplicate session_id in targets")
            seen.add(target.session_id)
        return targets


def _normalize_project_key(project_key: Any) -> str:
    return project_key.strip().upper() if isinstance(project_key, str) else ""


def _matches_scope(project_key: Any, scope: PolicyScope) -> bool:
    normalized = _normalize_project_key(project_key)
    if scope == "term":
        return normalized == "TERM"
    if scope == "test":
        return normalized == "TEST"
    return normalized not in {"TERM", "TEST"}


def _public_excluded_categories(exclusions: list[str] | tuple[str, ...]) -> list[str]:
    return [
        c for c in exclusions
        if c not in _INTERNAL_MARKERS and not (isinstance(c, str) and c.startswith((_MANUAL_MARKER_PREFIX, "opt_in:")))
    ]


def _is_manually_revoked(p_row: dict[str, Any]) -> bool:
    if bool(p_row.get("enabled")):
        return False
    return str(p_row.get("disabled_reason") or "") not in _REACTIVATABLE_SPENT_REASONS


def _to_utc_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    return None


def _iso_or_none(value: Any) -> str | None:
    dt = _to_utc_datetime(value)
    return dt.isoformat() if dt is not None else None


def _effective_policy_view(row: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    if row is None or (row.get("policy_id") is None and row.get("id") is None):
        raw = list(DEFAULT_EXCLUSIONS)
        return {
            "policy_id": None, "enabled": False, "used_count": 0, "expires_at": None, "max_count": None,
            "allowed_categories": _selectable_allowed_categories(raw),
            "excluded_categories": _public_excluded_categories(raw),
            "allow_any": False, "allowed_always_manual": [],
        }
    policy_id = row.get("policy_id") if "policy_id" in row else row.get("id")
    expires_at = _to_utc_datetime(row.get("expires_at"))
    used_count = int(row.get("used_count") or 0)
    max_count = row.get("max_count")
    raw = list(row.get("excluded_categories") or [])
    enabled, _, _ = _policy_status(
        {"enabled": bool(row.get("enabled")), "expires_at": expires_at, "max_count": max_count, "used_count": used_count},
        now,
    )
    return {
        "policy_id": str(policy_id), "enabled": enabled, "used_count": used_count,
        "expires_at": _iso_or_none(expires_at), "max_count": max_count,
        "allowed_categories": _selectable_allowed_categories(raw),
        "excluded_categories": _public_excluded_categories(raw),
        "allow_any": _ALLOW_ANY_MARKER in raw, "allowed_always_manual": _allowed_always_manual(raw),
    }


def _audit_snapshot(view: dict[str, Any], *, stored_enabled: bool) -> dict[str, Any]:
    return {
        "policy_id": view["policy_id"], "enabled": view["enabled"], "stored_enabled": stored_enabled,
        "used_count": view["used_count"], "expires_at": view["expires_at"], "max_count": view["max_count"],
        "allowed_categories": view["allowed_categories"], "allow_any": view["allow_any"],
        "allowed_always_manual": view["allowed_always_manual"],
    }


async def list_auto_approve_policies(
    conn, tenant_id, *, scope: PolicyScope = "work", limit: int = 100, after: UUID | None = None,
) -> dict[str, Any]:
    """Read-only, single-query keyset listing of tenant sessions and effective policies."""
    args: list[Any] = [tenant_id]
    after_sql = ""
    if after is not None:
        args.append(after)
        after_sql = f"AND s.id > ${len(args)}::uuid"
    args.append(limit + 1)
    rows = await conn.fetch(
        f"""SELECT s.id::text AS session_id, s.title, s.workspace_id::text AS workspace_id,
                   w.name AS workspace_name, w.project_key, p.id::text AS policy_id, p.enabled,
                   p.used_count, p.expires_at, p.max_count, p.excluded_categories,
                   clock_timestamp() AS server_now
              FROM chat_sessions s
              JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
              LEFT JOIN session_auto_approve_policies p ON p.tenant_id = s.tenant_id AND p.session_id = s.id
             WHERE s.tenant_id = $1::uuid AND {_SCOPE_SQL[scope]} {after_sql}
             ORDER BY s.id ASC LIMIT ${len(args)}""",
        *args,
    )
    has_more = len(rows) > limit
    items: list[dict[str, Any]] = []
    fallback_now = datetime.now(UTC)
    for raw in rows[:limit]:
        row = dict(raw)
        now = _to_utc_datetime(row.get("server_now")) or fallback_now
        policy_view = _effective_policy_view(row if row.get("policy_id") is not None else None, now)
        items.append({
            "session_id": str(row["session_id"]), "title": row.get("title"),
            "workspace_id": str(row["workspace_id"]), "workspace_name": row.get("workspace_name") or "",
            "project_key": row.get("project_key"), **policy_view,
        })
    return {"items": items, "next_after": items[-1]["session_id"] if has_more and items else None}


async def bulk_update_auto_approve_policies(
    conn, tenant_id, user_id, req: BulkAutoApprovePoliciesIn,
) -> dict[str, int]:
    """Atomically apply general unlimited or disable across explicit tenant-owned work sessions.

    Deterministic lock order (consistent with put_policy, renew, delete_policy, and disable_spent):
      1. pg_advisory_xact_lock per (tenant_id, session_id) in sorted UUID order
      2. session_auto_approve_policies FOR UPDATE (ORDER BY session_id ASC)
      3. chat_sessions FOR SHARE (ORDER BY s.id ASC)
      4. chat_workspaces FOR SHARE (ORDER BY w.id ASC) + post-lock clock_timestamp()
    Each write statement re-checks effective enabled state at clock_timestamp().
    """
    ordered_targets = sorted(req.targets, key=lambda item: str(item.session_id))
    session_ids = [t.session_id for t in ordered_targets]
    actor = str(user_id)
    audit_changes: list[dict[str, Any]] = []
    changed = unchanged = 0

    if req.scope != "work":
        raise HTTPException(status_code=422, detail="Bulk changes are limited to work sessions")

    async with conn.transaction():
        for target in ordered_targets:
            await _lock_session_policy_key(conn, tenant_id, target.session_id)

        policy_rows = await conn.fetch(
            """SELECT id::text AS id, session_id::text AS session_id, enabled, expires_at,
                      max_count, used_count, excluded_categories, disabled_reason
                 FROM session_auto_approve_policies
                WHERE tenant_id = $1::uuid AND session_id = ANY($2::uuid[])
                ORDER BY session_id ASC FOR UPDATE""",
            tenant_id, session_ids,
        )
        policies_by_session = {str(r["session_id"]): dict(r) for r in policy_rows}

        session_rows = await conn.fetch(
            """SELECT s.id::text AS session_id, s.workspace_id::text AS workspace_id
                 FROM chat_sessions s
                WHERE s.tenant_id = $1::uuid AND s.id = ANY($2::uuid[])
                ORDER BY s.id ASC FOR SHARE""",
            tenant_id, session_ids,
        )
        sessions_by_id = {str(r["session_id"]): dict(r) for r in session_rows}
        if len(sessions_by_id) != len(ordered_targets):
            raise HTTPException(status_code=409, detail="Target session list or scope changed; refresh and retry")

        workspace_ids = sorted({UUID(str(r["workspace_id"])) for r in session_rows}, key=str)
        workspace_rows = await conn.fetch(
            """SELECT w.id::text AS workspace_id, w.project_key, clock_timestamp() AS server_now
                 FROM chat_workspaces w
                WHERE w.tenant_id = $1::uuid AND w.id = ANY($2::uuid[])
                ORDER BY w.id ASC FOR SHARE""",
            tenant_id, workspace_ids,
        )
        workspaces_by_id = {str(r["workspace_id"]): dict(r) for r in workspace_rows}

        check_now = (
            (_to_utc_datetime(workspace_rows[-1].get("server_now")) if workspace_rows else None)
            or datetime.now(UTC)
        )

        verified: list[tuple[BulkAutoApproveTargetIn, dict[str, Any] | None, dict[str, Any]]] = []
        for target in ordered_targets:
            sid = str(target.session_id)
            s_row = sessions_by_id.get(sid)
            w_row = workspaces_by_id.get(str(s_row["workspace_id"])) if s_row is not None else None
            if w_row is None or not _matches_scope(w_row.get("project_key"), req.scope):
                raise HTTPException(status_code=409, detail="Target session list or scope changed; refresh and retry")
            p_row = policies_by_session.get(sid)
            view = _effective_policy_view(p_row, check_now)
            expected_pid = str(target.policy_id) if target.policy_id is not None else None
            if (
                view["policy_id"] != expected_pid
                or view["enabled"] is not target.enabled
                or view["used_count"] != target.used_count
            ):
                raise HTTPException(status_code=409, detail="Target policy state changed concurrently; refresh and retry")
            verified.append((target, p_row, view))

        plans: list[tuple[str, BulkAutoApproveTargetIn, dict[str, Any] | None, dict[str, Any]]] = []
        for target, p_row, view in verified:
            if req.action == "disable":
                if p_row is None or not bool(p_row.get("enabled")):
                    plans.append(("unchanged", target, p_row, view))
                else:
                    plans.append(("update_disable", target, p_row, view))
                continue

            # R6: Inactive target without explicit include_inactive consent MUST return 422 before revoked/409 check.
            if not view["enabled"] and not req.include_inactive:
                raise HTTPException(
                    status_code=422,
                    detail="include_inactive confirmation required to enable unset or inactive policies",
                )

            if p_row is None:
                plans.append(("insert_readonly", target, None, view))
                continue

            if _is_manually_revoked(p_row):
                raise HTTPException(status_code=409, detail="Revoked or manually disabled policy requires an individual grant")

            # Option 2: Sensitive permissions MUST NEVER be converted to unlimited via general bulk policy.
            _validate_policy_limits(p_row.get("excluded_categories") or [], hours=None, max_count=None)

            if view["enabled"] and p_row.get("expires_at") is None and p_row.get("max_count") is None:
                plans.append(("unchanged", target, p_row, view))
                continue

            plans.append(("update_unlimited", target, p_row, view))

        for op, target, p_row, before_view in plans:
            if op == "unchanged":
                unchanged += 1
                continue
            before_stored = bool(p_row.get("enabled")) if p_row is not None else False
            if op == "insert_readonly":
                inserted = await conn.fetchrow(
                    """INSERT INTO session_auto_approve_policies
                           (tenant_id, session_id, enabled, expires_at, max_count, used_count,
                            created_by, excluded_categories, disabled_at, disabled_reason)
                       VALUES ($1::uuid, $2::uuid, true, NULL, NULL, 0, $3, $4::text[], NULL, NULL)
                       ON CONFLICT (tenant_id, session_id) DO NOTHING RETURNING id::text AS id""",
                    tenant_id, target.session_id, actor, list(_READ_ONLY_EXCLUDED_CATEGORIES),
                )
                if not inserted:
                    raise HTTPException(status_code=409, detail="Target policy created concurrently; refresh and retry")
                after_view = {
                    "policy_id": str(inserted["id"]), "enabled": True, "used_count": 0, "expires_at": None,
                    "max_count": None, "allowed_categories": [],
                    "excluded_categories": _public_excluded_categories(_READ_ONLY_EXCLUDED_CATEGORIES),
                    "allow_any": False, "allowed_always_manual": [],
                }
                after_stored = True
            elif op == "update_unlimited":
                assert p_row is not None
                updated = await conn.fetchrow(
                    f"""UPDATE session_auto_approve_policies
                           SET id = gen_random_uuid(), enabled = true, expires_at = NULL, max_count = NULL,
                               created_by = $5, created_at = clock_timestamp(), disabled_at = NULL, disabled_reason = NULL
                         WHERE tenant_id = $1::uuid AND session_id = $2::uuid AND id = $3::uuid
                           AND COALESCE(used_count, 0) = $4
                           AND {_EFFECTIVE_ENABLED_AT_CLOCK_SQL} = $6::boolean
                           AND (enabled = true OR COALESCE(disabled_reason, '') IN ('expired', 'count_exhausted'))
                        RETURNING id::text AS id""",
                    tenant_id, target.session_id, p_row["id"], int(p_row["used_count"] or 0), actor, target.enabled,
                )
                if not updated:
                    raise HTTPException(status_code=409, detail="Target policy state changed concurrently; refresh and retry")
                after_view = {
                    **before_view, "policy_id": str(updated["id"]), "enabled": True,
                    "expires_at": None, "max_count": None,
                }
                after_stored = True
            else:
                assert op == "update_disable" and p_row is not None
                updated = await conn.fetchrow(
                    f"""UPDATE session_auto_approve_policies
                           SET id = gen_random_uuid(), enabled = false,
                               disabled_at = clock_timestamp(), disabled_reason = 'manual'
                         WHERE tenant_id = $1::uuid AND session_id = $2::uuid AND id = $3::uuid
                           AND enabled = true AND COALESCE(used_count, 0) = $4
                           AND {_EFFECTIVE_ENABLED_AT_CLOCK_SQL} = $5::boolean
                        RETURNING id::text AS id""",
                    tenant_id, target.session_id, p_row["id"], int(p_row["used_count"] or 0), target.enabled,
                )
                if not updated:
                    raise HTTPException(status_code=409, detail="Target policy state changed concurrently; refresh and retry")
                after_view = {**before_view, "policy_id": str(updated["id"]), "enabled": False}
                after_stored = False

            changed += 1
            audit_changes.append({
                "session_id": str(target.session_id),
                "before": _audit_snapshot(before_view, stored_enabled=before_stored),
                "after": _audit_snapshot(after_view, stored_enabled=after_stored),
            })

    logger.info(
        "session_auto_approve_bulk_audit %s",
        json.dumps(
            {
                "event": "session_auto_approve_bulk", "actor": actor, "tenant_id": str(tenant_id),
                "scope": req.scope, "action": req.action, "include_inactive": req.include_inactive,
                "confirm_sensitive": req.confirm_sensitive, "target_count": len(ordered_targets),
                "changed": changed, "unchanged": unchanged, "changes": audit_changes,
            },
            ensure_ascii=False, sort_keys=True,
        ),
    )
    return {"changed": changed, "unchanged": unchanged}
