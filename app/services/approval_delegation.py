"""Bounded sensitive approval pre-delegation ledger, kill-switch, revocation, audit, and idempotent execution API.

Option 2 policy contract (CEO decision 8fb5c518-d6e9-411e-8e26-3b6e9f6477c8):
- Sensitive permissions cannot be made unlimited under general session policies; they require
  explicit, bounded pre-delegation grants with mandatory target, action, count, cost, retry, and expiry bounds.
- Self-escalation ('change_policy'), automatic renewal, and sub-delegation are strictly prohibited.
- General session auto-approve policies can never authorize sensitive delegation execution.
- 'secret_change_id' must reference an active, individually human-approved secret/credential change
  in agent_permission_requests (re-verified at both grant time and execution time).
  A reservation holds the reference across grants until release. Consumption holds it permanently.
- Execution requires a registered/connected executor binding and uses idempotent reserve -> consume / release
  under tenant-fenced DB locks and DB-pinned ledger versioning.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from app.core.project_config import DISPLAY_ONLY_PROJECTS, PROJECT_MAP
from app.services.session_auto_approve_policy import _lock_session_policy_key, _normalize_lock_uuid

logger = logging.getLogger(__name__)

ALL_DELEGATION_ACTIONS = (
    "continue_goal",
    "auto_rework",
    "approve_push",
    "change_policy",
    "deploy",
    "rotate_secret",
    "extra_retry",
    "model_fallback",
    "rollback",
)
DelegationAction = Literal[
    "continue_goal",
    "auto_rework",
    "approve_push",
    "change_policy",
    "deploy",
    "rotate_secret",
    "extra_retry",
    "model_fallback",
    "rollback",
]
DelegationMutationAction = Literal["grant", "revoke", "pause", "resume"]

PROHIBITED_DELEGATION_ACTIONS = frozenset({"change_policy"})
GRANTABLE_DELEGATION_ACTIONS = frozenset(set(ALL_DELEGATION_ACTIONS) - PROHIBITED_DELEGATION_ACTIONS)

MAX_DELEGATION_DAYS = 90
MAX_DELEGATION_COUNT = 1000
MAX_DELEGATION_COST_USD = Decimal("1000.0000")
MAX_DELEGATION_RETRY = 10

_PROJECT_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")
_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,18})$")
_FORBIDDEN_WILDCARDS = frozenset({"*", "all", "any"})
_KNOWN_PROJECTS = frozenset(set(PROJECT_MAP) | set(DISPLAY_ONLY_PROJECTS)) - frozenset({"TERM", "TEST"})
_SECRET_CHANGE_ACTIONS = frozenset({"rotate_secret", "secret_change", "vault_credential_input", "credentials"})
_SECRET_CHANGE_GATES = frozenset({"vault_credential_input", "secret_change", "credentials"})
_NON_HUMAN_DECIDER_PREFIXES = ("policy", "delegation", "system", "agent", "auto", "runner", "service", "pipeline")

_LEDGER_LOCK_PREFIX = "approval_delegation_ledger:"
_IDEMPOTENCY_LOCK_PREFIX = "approval_delegation_idem:"
_REFERENCE_LOCK_PREFIX = "approval_delegation_reference:"

# Registry of actually wired action executors. Server re-verifies executor connection at execution time.
_CONNECTED_EXECUTORS: dict[str, str] = {}


def register_delegation_executor(action: str, executor_id: str) -> None:
    """Bind a verified server executor to a grantable delegation action."""
    if action in PROHIBITED_DELEGATION_ACTIONS or action not in GRANTABLE_DELEGATION_ACTIONS:
        raise ValueError(f"Action {action!r} cannot be registered for delegated execution")
    cleaned = executor_id.strip() if isinstance(executor_id, str) else ""
    if not cleaned or not _SERVICE_RE.fullmatch(cleaned):
        raise ValueError("Invalid executor_id")
    existing = _CONNECTED_EXECUTORS.get(action)
    if existing is not None and existing != cleaned:
        raise ValueError(f"Action {action!r} is already bound to executor {existing!r}")
    _CONNECTED_EXECUTORS[action] = cleaned


def unregister_delegation_executor(action: str, executor_id: str | None = None) -> None:
    """Remove an executor binding (used during lifecycle teardown or isolated testing)."""
    current = _CONNECTED_EXECUTORS.get(action)
    if current is None:
        return
    if executor_id is not None and current != executor_id:
        raise ValueError("Executor binding mismatch")
    _CONNECTED_EXECUTORS.pop(action, None)


def get_connected_delegation_actions() -> list[str]:
    """Return actions that currently have a connected server executor."""
    return [action for action in ALL_DELEGATION_ACTIONS if action in _CONNECTED_EXECUTORS]


def _normalize_project_key(raw: Any) -> str:
    return raw.strip().upper() if isinstance(raw, str) else ""


def _parse_uuid_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{field_name} must be a canonical UUID string")
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid UUID") from exc


def _parse_iso_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise ValueError("expires_at must be a non-empty ISO-8601 timestamp")
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("expires_at must be a valid ISO-8601 timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("expires_at must include an explicit timezone offset")
    return dt.astimezone(UTC)


def _parse_cost_decimal(value: Any, field_name: str = "cost_limit_usd") -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{field_name} must be a finite number")  # noqa: TRY004
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} must be a valid decimal number") from exc
    if not dec.is_finite() or dec < 0 or dec > MAX_DELEGATION_COST_USD:
        raise ValueError(f"{field_name} must be between 0 and {MAX_DELEGATION_COST_USD}")
    if dec.as_tuple().exponent < -4:
        raise ValueError(f"{field_name} supports at most 4 decimal places")
    return dec.quantize(Decimal("0.0001"))


def _to_utc_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        return _parse_iso_utc(value)
    return None


def _cost_to_number(value: Any) -> float:
    dec = Decimal(str(value or 0)).quantize(Decimal("0.0001"))
    as_float = float(dec)
    return int(as_float) if dec == dec.to_integral_value() else as_float


class DelegationGrantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: StrictStr | None = None
    project: StrictStr
    session_ids: list[StrictStr] = Field(min_length=1, max_length=100)
    goal_id: StrictStr | None
    actions: list[DelegationAction] = Field(min_length=1, max_length=9)
    service: StrictStr | None
    secret_change_id: StrictStr | None
    retry_limit: StrictInt = Field(ge=0, le=MAX_DELEGATION_RETRY)
    cost_limit_usd: StrictInt | StrictFloat
    models: list[StrictStr] = Field(max_length=20)
    expires_at: StrictStr
    max_count: StrictInt = Field(ge=1, le=MAX_DELEGATION_COUNT)

    @field_validator("id")
    @classmethod
    def _reject_client_grant_id(cls, value: str | None) -> str | None:
        if value is not None:
            raise ValueError("Grant id is server-assigned; existing grants cannot be modified or self-renewed")
        return value

    @field_validator("project")
    @classmethod
    def _validate_project(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned or value != value.strip() or not _PROJECT_RE.fullmatch(cleaned):
            raise ValueError("Invalid project key")
        if cleaned.lower() in _FORBIDDEN_WILDCARDS or cleaned in {"TERM", "TEST"} or cleaned not in _KNOWN_PROJECTS:
            raise ValueError("Project is not eligible for sensitive delegation")
        return cleaned

    @field_validator("session_ids")
    @classmethod
    def _validate_session_ids(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            uid = _parse_uuid_str(raw, "session_ids[]")
            if uid in seen:
                raise ValueError("Duplicate session_id in session_ids")
            seen.add(uid)
            normalized.append(uid)
        return normalized

    @field_validator("goal_id")
    @classmethod
    def _validate_goal_id(cls, value: str | None) -> str | None:
        return None if value is None else _parse_uuid_str(value, "goal_id")

    @field_validator("actions")
    @classmethod
    def _validate_actions(cls, values: list[DelegationAction]) -> list[DelegationAction]:
        seen: set[str] = set()
        for action in values:
            if action in seen:
                raise ValueError("Duplicate action in actions")
            if action in PROHIBITED_DELEGATION_ACTIONS:
                raise ValueError("change_policy cannot be delegated: self-escalation and re-delegation are forbidden")
            seen.add(action)
        return values

    @field_validator("service")
    @classmethod
    def _validate_service(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or value != value.strip() or not _SERVICE_RE.fullmatch(value) or value.lower() in _FORBIDDEN_WILDCARDS:
            raise ValueError("Invalid service identifier")
        return value

    @field_validator("secret_change_id")
    @classmethod
    def _validate_secret_change_id(cls, value: str | None) -> str | None:
        return None if value is None else _parse_uuid_str(value, "secret_change_id")

    @field_validator("cost_limit_usd")
    @classmethod
    def _validate_cost(cls, value: float) -> float:
        _parse_cost_decimal(value, "cost_limit_usd")
        return value

    @field_validator("models")
    @classmethod
    def _validate_models(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in values:
            if not raw or raw != raw.strip() or not _MODEL_RE.fullmatch(raw) or raw.lower() in _FORBIDDEN_WILDCARDS:
                raise ValueError("Invalid or wildcard model identifier")
            if raw in seen:
                raise ValueError("Duplicate model in models")
            seen.add(raw)
            out.append(raw)
        return out

    @field_validator("expires_at")
    @classmethod
    def _validate_expires_at(cls, value: str) -> str:
        _parse_iso_utc(value)
        return value

    @model_validator(mode="after")
    def _validate_action_specific_bounds(self) -> DelegationGrantIn:
        action_set = set(self.actions)
        needs_service = bool(action_set & {"deploy", "rollback"})
        if needs_service and self.service is None:
            raise ValueError("service is required when deploy or rollback is delegated")
        if not needs_service and self.service is not None and "rotate_secret" not in action_set:
            raise ValueError("service is only valid for deploy, rollback, or a service-bound secret change")

        needs_secret_change = "rotate_secret" in action_set
        if needs_secret_change and self.secret_change_id is None:
            raise ValueError("secret_change_id is required when rotate_secret is delegated")
        if not needs_secret_change and self.secret_change_id is not None:
            raise ValueError("secret_change_id is only valid when rotate_secret is delegated")

        if ("extra_retry" in action_set or "auto_rework" in action_set) and self.retry_limit < 1:
            raise ValueError("retry_limit must be >= 1 when extra_retry or auto_rework is delegated")

        if "model_fallback" in action_set and not self.models:
            raise ValueError("models must be non-empty when model_fallback is delegated")
        return self


class DelegationMutationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: StrictStr
    action: DelegationMutationAction
    grant: DelegationGrantIn | None = None
    id: StrictStr | None = None

    @field_validator("expected_version")
    @classmethod
    def _validate_expected_version(cls, value: str) -> str:
        if not _VERSION_RE.fullmatch(value):
            raise ValueError("expected_version must be a canonical non-negative integer string")
        return value

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str | None) -> str | None:
        return None if value is None else _parse_uuid_str(value, "id")

    @model_validator(mode="after")
    def _validate_action_payload(self) -> DelegationMutationIn:
        if self.action == "grant":
            if self.grant is None or self.id is not None:
                raise ValueError("grant action requires grant payload and forbids top-level id")
        elif self.action == "revoke":
            if self.id is None or self.grant is not None:
                raise ValueError("revoke action requires id and forbids grant payload")
        else:
            if self.grant is not None or self.id is not None:
                raise ValueError("pause and resume actions forbid grant and id fields")
        return self


def _ledger_lock_key(tenant_id: Any) -> str:
    return f"{_LEDGER_LOCK_PREFIX}{_normalize_lock_uuid(tenant_id)}"


def _idempotency_lock_key(tenant_id: Any, idempotency_key: str) -> str:
    return f"{_IDEMPOTENCY_LOCK_PREFIX}{_normalize_lock_uuid(tenant_id)}:{idempotency_key}"


async def _lock_advisory_key(conn: Any, key: str) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)


def _decode_array(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return [str(x) for x in parsed]
    return [str(x) for x in raw]


def _serialize_grant_row(row: dict[str, Any]) -> dict[str, Any]:
    expires_dt = _to_utc_datetime(row.get("expires_at"))
    assert expires_dt is not None
    return {
        "id": str(row["id"]),
        "project": str(row["project_key"]),
        "session_ids": _decode_array(row.get("session_ids")),
        "goal_id": str(row["goal_id"]) if row.get("goal_id") is not None else None,
        "actions": _decode_array(row.get("actions")),
        "service": str(row["service"]) if row.get("service") is not None else None,
        "secret_change_id": str(row["secret_change_id"]) if row.get("secret_change_id") is not None else None,
        "retry_limit": int(row["retry_limit"]),
        "cost_limit_usd": _cost_to_number(row["cost_limit_usd"]),
        "models": _decode_array(row.get("models")),
        "expires_at": expires_dt.isoformat(),
        "max_count": int(row["max_count"]),
    }


def _parse_scope_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError, RecursionError):
            return {}
    return {}


def _is_secret_change_card(card: dict[str, Any], scope: dict[str, Any]) -> bool:
    action_type = str(card.get("action_type") or "").strip().lower()
    gate_source = str(card.get("gate_source") or "").strip().lower()
    if action_type in _SECRET_CHANGE_ACTIONS or gate_source in _SECRET_CHANGE_GATES:
        return True
    if str(scope.get("policy_class_reason") or "").strip().lower() == "credentials":
        return True
    manual_kinds = scope.get("policy_manual_kinds")
    if isinstance(manual_kinds, list) and "credentials" in manual_kinds:
        return True
    return scope.get("secret_change") is True


def _approved_secret_change(
    card: dict[str, Any], tenant_id: Any, owner: str, now: datetime,
) -> dict[str, str] | None:
    """Project a single human decision onto the only fields safe to return to the UI."""
    scope = _parse_scope_dict(card["approval_scope"])
    if (
        not _is_secret_change_card(card, scope)
        or card["decision"] != "approved" or card["max_executions"] != 1
        or card["action_type"] not in _SECRET_CHANGE_ACTIONS
        or card["gate_source"] not in _SECRET_CHANGE_GATES
    ):
        return None
    decided_by = card["decided_by"]
    if (
        not decided_by or decided_by != owner or decided_by != decided_by.strip()
        or decided_by.lower() in {"admin", "ceo", "unknown"}
        or ":" in decided_by or decided_by.lower().startswith(_NON_HUMAN_DECIDER_PREFIXES)
        or decided_by.lower().endswith("@aads.internal") or decided_by == str(tenant_id)
    ):
        return None
    expires_at = _to_utc_datetime(card["expires_at"])
    if expires_at is None or expires_at <= now:
        return None
    raw_project = scope.get("project")
    project = _normalize_project_key(raw_project)
    if (
        scope.get("scope") != "single" or project not in _KNOWN_PROJECTS
        or not _PROJECT_RE.fullmatch(raw_project.upper()) or raw_project != raw_project.strip()
        or type(scope.get("used")) is not int or scope["used"] != 0
        or scope.get("mission_key", "") != "" or scope.get("file_fp", "") != ""
        or any(key in scope for key in (
            "session_id", "goal_id", "policy_review", "approval_execution",
            "cancelled", "canceled", "cancelled_at", "canceled_at", "revoked_at", "manual_cancel",
            "approval_receipt", "credential_request_id", "target_credential_id", "target_id",
        ))
    ):
        return None
    # A fingerprint or an unrelated target cannot be interpreted as a service.
    service = scope.get("service")
    target = scope.get("target", "")
    if target != "":
        if not isinstance(target, dict) or target.keys() != {"kind", "id"} or target["kind"] != "service":
            return None
        if "service" in scope and target["id"] != service:
            return None
        service = target["id"]
    if ("service" in scope or target != "") and (
        not isinstance(service, str) or not _SERVICE_RE.fullmatch(service)
        or service.lower() in _FORBIDDEN_WILDCARDS
    ):
        return None
    try:
        card_id = _parse_uuid_str(card["id"], "secret_change_id")
    except ValueError:
        return None
    if card_id != card["id"]:
        return None
    result = {"id": card_id, "project": project}
    if service is not None:
        result["service"] = service
    return result


async def _verify_approved_secret_change(
    conn: Any, tenant_id: Any, project_key: str, secret_change_id: str, grant_owner: str,
    service: str | None,
) -> bool:
    row = await conn.fetchrow(
        """SELECT id::text AS id, action_type, gate_source, decision, decided_by, expires_at,
                  max_executions, approval_scope
             FROM agent_permission_requests
            WHERE id = $1::uuid AND tenant_id = $2::uuid
            FOR SHARE""",
        UUID(secret_change_id),
        tenant_id,
    )
    if not row:
        return False
    # Read the clock after the card lock, which may have waited for a concurrent decision.
    now = _to_utc_datetime(await conn.fetchval("SELECT clock_timestamp()"))
    if now is None:
        return False
    ref = _approved_secret_change(dict(row), tenant_id, grant_owner, now)
    return ref is not None and ref["project"] == project_key and ref.get("service") == service


async def _list_approved_secret_changes(conn: Any, tenant_id: Any, owner: str) -> list[dict[str, str]]:
    rows = await conn.fetch(
        """SELECT c.id::text AS id, c.action_type, c.gate_source, c.decision, c.decided_by,
                  c.expires_at, c.max_executions, c.approval_scope, statement_timestamp() AS server_now
             FROM agent_permission_requests c
            WHERE c.tenant_id = $1::uuid AND c.decision = 'approved' AND c.decided_by = $2
              AND c.expires_at > statement_timestamp() AND c.max_executions = 1
              AND c.action_type = ANY($3::text[]) AND c.gate_source = ANY($4::text[])
              AND NOT EXISTS (
                  SELECT 1 FROM approval_delegation_reservations r
                   WHERE r.tenant_id = c.tenant_id AND r.secret_change_id = c.id
                     AND r.status IN ('reserved', 'consumed')
              )
            ORDER BY c.expires_at DESC, c.id DESC
            LIMIT 100""",
        tenant_id, owner, sorted(_SECRET_CHANGE_ACTIONS), sorted(_SECRET_CHANGE_GATES),
    )
    refs = []
    for row in rows:
        ref = _approved_secret_change(dict(row), tenant_id, owner, row["server_now"])
        if ref is not None:
            refs.append(ref)
    return refs


async def _write_audit(
    conn: Any,
    *,
    tenant_id: Any,
    event_kind: str,
    outcome: str,
    actor: str,
    ledger_version: int | None = None,
    grant_id: str | UUID | None = None,
    reservation_id: str | UUID | None = None,
    reason_code: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    payload = json.dumps(details or {}, ensure_ascii=False, sort_keys=True)
    await conn.execute(
        """INSERT INTO approval_delegation_audit_logs
               (tenant_id, ledger_version, grant_id, reservation_id, event_kind, outcome, actor, reason_code, details)
           VALUES ($1::uuid, $2, $3::uuid, $4::uuid, $5, $6, $7, $8, $9::jsonb)""",
        tenant_id,
        ledger_version,
        UUID(str(grant_id)) if grant_id is not None else None,
        UUID(str(reservation_id)) if reservation_id is not None else None,
        event_kind,
        outcome,
        str(actor),
        reason_code,
        payload,
    )
    logger.info(
        "approval_delegation_audit %s",
        json.dumps(
            {
                "event": event_kind,
                "outcome": outcome,
                "tenant_id": str(tenant_id),
                "ledger_version": ledger_version,
                "grant_id": str(grant_id) if grant_id is not None else None,
                "reservation_id": str(reservation_id) if reservation_id is not None else None,
                "actor": str(actor),
                "reason_code": reason_code,
                "details": details or {},
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
    )


async def _read_ledger_state(conn: Any, tenant_id: Any, owner: str | None) -> dict[str, Any]:
    ledger = await conn.fetchrow(
        "SELECT paused, version_no FROM approval_delegation_ledgers WHERE tenant_id = $1::uuid",
        tenant_id,
    )
    paused = bool(ledger["paused"]) if ledger is not None else False
    version = str(int(ledger["version_no"])) if ledger is not None else "0"
    rows = await conn.fetch(
        """SELECT id::text AS id, project_key, session_ids, goal_id::text AS goal_id, actions,
                  service, secret_change_id::text AS secret_change_id, retry_limit, cost_limit_usd,
                  models, expires_at, max_count
             FROM approval_delegation_grants
            WHERE tenant_id = $1::uuid
              AND revoked_at IS NULL
              AND expires_at > clock_timestamp()
              AND used_count < max_count
            ORDER BY created_at DESC, id DESC""",
        tenant_id,
    )
    connected = get_connected_delegation_actions()
    refs = []
    if owner and not paused and "rotate_secret" in connected:
        refs = await _list_approved_secret_changes(conn, tenant_id, owner)
    return {
        "paused": paused,
        "version": version,
        "connected_actions": connected,
        "approved_secret_changes": refs,
        "items": [_serialize_grant_row(dict(r)) for r in rows],
    }


async def list_delegations(conn: Any, tenant_id: Any, user_id: str | None = None) -> dict[str, Any]:
    """Return the tenant's emergency pause flag, DB-pinned version, and active bounded grants."""
    return await _read_ledger_state(conn, tenant_id, user_id)


async def _upsert_ledger_version(
    conn: Any, tenant_id: Any, *, paused: bool, expected_no: int, new_no: int, actor: str,
) -> None:
    if expected_no == 0:
        row = await conn.fetchrow(
            """INSERT INTO approval_delegation_ledgers (tenant_id, paused, version_no, updated_by, updated_at)
               VALUES ($1::uuid, $2, $3, $4, clock_timestamp())
               ON CONFLICT (tenant_id) DO UPDATE
                   SET paused = EXCLUDED.paused,
                       version_no = EXCLUDED.version_no,
                       updated_by = EXCLUDED.updated_by,
                       updated_at = clock_timestamp()
                 WHERE approval_delegation_ledgers.version_no = 0
               RETURNING version_no""",
            tenant_id,
            paused,
            new_no,
            actor,
        )
    else:
        row = await conn.fetchrow(
            """UPDATE approval_delegation_ledgers
                  SET paused = $2, version_no = $3, updated_by = $4, updated_at = clock_timestamp()
                WHERE tenant_id = $1::uuid AND version_no = $5
               RETURNING version_no""",
            tenant_id,
            paused,
            new_no,
            actor,
            expected_no,
        )
    if not row:
        raise HTTPException(status_code=409, detail="Delegation ledger version mismatch; refresh and retry")


async def mutate_delegations(
    conn: Any, tenant_id: Any, user_id: Any, req: DelegationMutationIn,
) -> dict[str, Any]:
    """Atomically apply grant, revoke, pause, or resume under expected_version optimistic locking."""
    actor = str(user_id)

    async with conn.transaction():
        await _lock_advisory_key(conn, _ledger_lock_key(tenant_id))

        ledger = await conn.fetchrow(
            """SELECT paused, version_no, clock_timestamp() AS server_now
                 FROM approval_delegation_ledgers
                WHERE tenant_id = $1::uuid
                FOR UPDATE""",
            tenant_id,
        )
        if ledger is not None:
            current_paused = bool(ledger["paused"])
            current_version_no = int(ledger["version_no"])
            server_now = _to_utc_datetime(ledger["server_now"]) or datetime.now(UTC)
        else:
            current_paused = False
            current_version_no = 0
            raw_now = await conn.fetchval("SELECT clock_timestamp()")
            server_now = _to_utc_datetime(raw_now) or datetime.now(UTC)

        if req.expected_version != str(current_version_no):
            raise HTTPException(status_code=409, detail="Delegation ledger version mismatch; refresh and retry")

        new_version_no = current_version_no + 1

        if req.action in ("pause", "resume"):
            new_paused = req.action == "pause"
            await _upsert_ledger_version(
                conn, tenant_id, paused=new_paused, expected_no=current_version_no, new_no=new_version_no, actor=actor,
            )
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=new_version_no,
                event_kind="ledger_paused" if new_paused else "ledger_resumed",
                outcome="ok",
                actor=actor,
                details={"previous_paused": current_paused, "paused": new_paused},
            )
            return await _read_ledger_state(conn, tenant_id, actor)

        if req.action == "revoke":
            assert req.id is not None
            grant_uuid = UUID(req.id)
            target_grant = await conn.fetchrow(
                """SELECT id::text AS id, project_key, revoked_at, reserved_count
                     FROM approval_delegation_grants
                    WHERE tenant_id = $1::uuid AND id = $2::uuid
                    FOR UPDATE""",
                tenant_id,
                grant_uuid,
            )
            if not target_grant:
                raise HTTPException(status_code=404, detail="Delegation grant not found")
            if target_grant["revoked_at"] is not None:
                raise HTTPException(status_code=409, detail="Delegation grant already revoked")

            await conn.execute(
                """UPDATE approval_delegation_reservations
                      SET status = 'released', released_at = clock_timestamp(), release_reason = 'grant_revoked'
                    WHERE tenant_id = $1::uuid AND grant_id = $2::uuid AND status = 'reserved'""",
                tenant_id,
                grant_uuid,
            )
            await conn.execute(
                """UPDATE approval_delegation_grants
                      SET revoked_at = clock_timestamp(), revoked_by = $3,
                          reserved_count = 0, reserved_cost_usd = 0
                    WHERE tenant_id = $1::uuid AND id = $2::uuid AND revoked_at IS NULL""",
                tenant_id,
                grant_uuid,
                actor,
            )
            await _upsert_ledger_version(
                conn,
                tenant_id,
                paused=current_paused,
                expected_no=current_version_no,
                new_no=new_version_no,
                actor=actor,
            )
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=new_version_no,
                grant_id=grant_uuid,
                event_kind="grant_revoked",
                outcome="ok",
                actor=actor,
                details={
                    "project": str(target_grant["project_key"]),
                    "released_reservations": int(target_grant["reserved_count"] or 0),
                },
            )
            return await _read_ledger_state(conn, tenant_id, actor)

        assert req.action == "grant" and req.grant is not None
        grant_in = req.grant
        expires_dt = _parse_iso_utc(grant_in.expires_at)
        if expires_dt < server_now + timedelta(seconds=1):
            raise HTTPException(status_code=422, detail="expires_at must be at least 1 second in the future")
        if expires_dt > server_now + timedelta(days=MAX_DELEGATION_DAYS):
            raise HTTPException(
                status_code=422,
                detail=f"expires_at exceeds maximum bounded delegation duration ({MAX_DELEGATION_DAYS} days)",
            )

        ordered_session_uuids = sorted((UUID(s) for s in grant_in.session_ids), key=str)
        for s_uuid in ordered_session_uuids:
            await _lock_session_policy_key(conn, tenant_id, s_uuid)

        session_rows = await conn.fetch(
            """SELECT s.id::text AS session_id, s.workspace_id::text AS workspace_id
                 FROM chat_sessions s
                WHERE s.tenant_id = $1::uuid AND s.id = ANY($2::uuid[])
                ORDER BY s.id ASC FOR SHARE""",
            tenant_id,
            ordered_session_uuids,
        )
        if len(session_rows) != len(ordered_session_uuids):
            raise HTTPException(status_code=422, detail="All session_ids must exist in the caller's tenant")

        workspace_uuids = sorted({UUID(str(r["workspace_id"])) for r in session_rows}, key=str)
        workspace_rows = await conn.fetch(
            """SELECT w.id::text AS workspace_id, w.project_key
                 FROM chat_workspaces w
                WHERE w.tenant_id = $1::uuid AND w.id = ANY($2::uuid[])
                ORDER BY w.id ASC FOR SHARE""",
            tenant_id,
            workspace_uuids,
        )
        ws_project = {str(r["workspace_id"]): _normalize_project_key(r["project_key"]) for r in workspace_rows}
        for s_row in session_rows:
            if ws_project.get(str(s_row["workspace_id"])) != grant_in.project:
                raise HTTPException(
                    status_code=422,
                    detail="All session_ids must belong to workspaces matching the grant project",
                )

        if grant_in.goal_id is not None:
            goal_row = await conn.fetchrow(
                """SELECT id::text AS id, project, status
                     FROM goals
                    WHERE id = $1::uuid AND tenant_id = $2::uuid
                    FOR SHARE""",
                UUID(grant_in.goal_id),
                tenant_id,
            )
            if (
                not goal_row
                or _normalize_project_key(goal_row["project"]) != grant_in.project
                or str(goal_row["status"] or "").strip().lower() != "active"
            ):
                raise HTTPException(
                    status_code=422,
                    detail="goal_id must reference an active goal belonging to the grant project",
                )

        if grant_in.secret_change_id is not None and (
            await _reference_claim(conn, tenant_id, grant_in.secret_change_id)
            or not await _verify_approved_secret_change(
                conn, tenant_id, grant_in.project, grant_in.secret_change_id, actor, grant_in.service,
            )
        ):
            raise HTTPException(
                status_code=422,
                detail="secret_change_id must reference an active, individually human-approved secret change",
            )

        cost_dec = _parse_cost_decimal(grant_in.cost_limit_usd)
        preserve_order_session_uuids = [UUID(s) for s in grant_in.session_ids]
        inserted = await conn.fetchrow(
            """INSERT INTO approval_delegation_grants
                   (tenant_id, ledger_version, project_key, session_ids, goal_id, actions, service,
                    secret_change_id, retry_limit, cost_limit_usd, models, expires_at, max_count, created_by)
               VALUES ($1::uuid, $2, $3, $4::uuid[], $5::uuid, $6::text[], $7,
                       $8::uuid, $9, $10, $11::text[], $12, $13, $14)
               RETURNING id::text AS id""",
            tenant_id,
            new_version_no,
            grant_in.project,
            preserve_order_session_uuids,
            UUID(grant_in.goal_id) if grant_in.goal_id is not None else None,
            list(grant_in.actions),
            grant_in.service,
            UUID(grant_in.secret_change_id) if grant_in.secret_change_id is not None else None,
            grant_in.retry_limit,
            cost_dec,
            list(grant_in.models),
            expires_dt,
            grant_in.max_count,
            actor,
        )
        assert inserted is not None
        await _upsert_ledger_version(
            conn,
            tenant_id,
            paused=current_paused,
            expected_no=current_version_no,
            new_no=new_version_no,
            actor=actor,
        )
        await _write_audit(
            conn,
            tenant_id=tenant_id,
            ledger_version=new_version_no,
            grant_id=inserted["id"],
            event_kind="grant_created",
            outcome="ok",
            actor=actor,
            details={
                "project": grant_in.project,
                "session_ids": list(grant_in.session_ids),
                "goal_id": grant_in.goal_id,
                "actions": list(grant_in.actions),
                "service": grant_in.service,
                "secret_change_id": grant_in.secret_change_id,
                "retry_limit": grant_in.retry_limit,
                "cost_limit_usd": str(cost_dec),
                "models": list(grant_in.models),
                "expires_at": expires_dt.isoformat(),
                "max_count": grant_in.max_count,
            },
        )
        return await _read_ledger_state(conn, tenant_id, actor)


def _denied(code: str, **extra: Any) -> dict[str, Any]:
    reasons = list(extra.pop("reasons", None) or [code])
    return {"ok": False, "code": code, "reasons": reasons, **extra}


def _request_fingerprint(
    *,
    project: str,
    session_id: str,
    goal_id: str | None,
    action: str,
    service: str | None,
    secret_change_id: str | None,
    retry_count: int,
    cost_dec: Decimal,
    model: str | None,
    executor: str,
) -> str:
    canonical = json.dumps(
        {
            "action": action,
            "cost_usd": str(cost_dec),
            "executor": executor,
            "goal_id": goal_id,
            "model": model,
            "project": project,
            "retry_count": retry_count,
            "secret_change_id": secret_change_id,
            "service": service,
            "session_id": session_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_execution_inputs(
    *,
    project: Any,
    session_id: Any,
    action: Any,
    executor: Any,
    goal_id: Any,
    service: Any,
    secret_change_id: Any,
    retry_count: Any,
    cost_usd: Any,
    model: Any,
    source_approval_kind: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if source_approval_kind is not None:
        src = str(source_approval_kind).strip().lower()
        if src in {"session_policy", "general_policy", "auto_approve_policy"} or src.startswith("policy:"):
            return None, _denied("general_policy_cannot_authorize_sensitive")

    if not isinstance(action, str) or action not in ALL_DELEGATION_ACTIONS:
        return None, _denied("invalid_action")
    if action in PROHIBITED_DELEGATION_ACTIONS:
        return None, _denied("self_escalation_forbidden")

    cleaned_exec = executor.strip() if isinstance(executor, str) else ""
    if not cleaned_exec:
        return None, _denied("action_executor_not_connected")

    norm_project = _normalize_project_key(project)
    if not norm_project or norm_project in {"TERM", "TEST"} or norm_project not in _KNOWN_PROJECTS:
        return None, _denied("invalid_project")

    try:
        norm_session = _parse_uuid_str(str(session_id), "session_id")
        norm_goal = None if goal_id is None else _parse_uuid_str(str(goal_id), "goal_id")
        norm_secret = None if secret_change_id is None else _parse_uuid_str(str(secret_change_id), "secret_change_id")
    except ValueError:
        return None, _denied("invalid_target_identifier")

    if isinstance(retry_count, bool) or not isinstance(retry_count, int) or retry_count < 0:
        return None, _denied("invalid_retry_count")
    if action == "extra_retry" and retry_count < 1:
        return None, _denied("invalid_retry_count")

    try:
        cost_dec = _parse_cost_decimal(cost_usd, "cost_usd")
    except ValueError:
        return None, _denied("invalid_cost_usd")

    norm_service: str | None = None
    if service is not None:
        if not isinstance(service, str) or not _SERVICE_RE.fullmatch(service) or service.lower() in _FORBIDDEN_WILDCARDS:
            return None, _denied("invalid_service")
        norm_service = service
    if action in {"deploy", "rollback"} and norm_service is None:
        return None, _denied("service_required")

    norm_model: str | None = None
    if model is not None:
        if not isinstance(model, str) or not _MODEL_RE.fullmatch(model) or model.lower() in _FORBIDDEN_WILDCARDS:
            return None, _denied("invalid_model")
        norm_model = model
    if action == "model_fallback" and norm_model is None:
        return None, _denied("model_required")

    if action == "rotate_secret" and norm_secret is None:
        return None, _denied("secret_change_required")

    return {
        "project": norm_project,
        "session_id": norm_session,
        "goal_id": norm_goal,
        "action": action,
        "executor": cleaned_exec,
        "service": norm_service,
        "secret_change_id": norm_secret,
        "retry_count": retry_count,
        "cost_dec": cost_dec,
        "model": norm_model,
    }, None


def _grant_mismatch_reason(
    grant: dict[str, Any], params: dict[str, Any], server_now: datetime | None, *, reserved: bool = False,
) -> str | None:
    if grant.get("revoked_at") is not None:
        return "delegation_revoked"
    expires_at = _to_utc_datetime(grant.get("expires_at"))
    if expires_at is None or server_now is None or expires_at <= server_now:
        return "delegation_expired"

    if grant["project_key"] != params["project"]:
        return "target_session_project_mismatch"
    actions = _decode_array(grant.get("actions"))
    if params["action"] not in actions or "change_policy" in actions:
        return "action_not_delegated"

    sessions = _decode_array(grant.get("session_ids"))
    if params["session_id"] not in sessions:
        return "session_out_of_scope"

    grant_goal = str(grant["goal_id"]) if grant.get("goal_id") is not None else None
    if grant_goal is not None and params["goal_id"] != grant_goal:
        return "goal_out_of_scope"

    grant_service = str(grant["service"]) if grant.get("service") is not None else None
    if params["action"] in {"deploy", "rollback", "rotate_secret"} and params["service"] != grant_service:
        return "service_out_of_scope"
    if params["action"] in {"deploy", "rollback"} and grant_service is None:
        return "service_out_of_scope"
    if grant_service is not None and params["service"] not in (None, grant_service):
        return "service_out_of_scope"

    grant_secret = str(grant["secret_change_id"]) if grant.get("secret_change_id") is not None else None
    if (params["action"] == "rotate_secret" or params["secret_change_id"] is not None) and (
        grant_secret is None or params["secret_change_id"] != grant_secret
    ):
        return "secret_change_mismatch"

    if params["retry_count"] > int(grant.get("retry_limit") or 0):
        return "retry_limit_exceeded"

    grant_models = _decode_array(grant.get("models"))
    if params["action"] == "model_fallback" and (not grant_models or params["model"] not in grant_models):
        return "model_out_of_scope"
    if grant_models and params["model"] is not None and params["model"] not in grant_models:
        return "model_out_of_scope"

    if reserved:
        return None

    used_count = int(grant.get("used_count") or 0)
    reserved_count = int(grant.get("reserved_count") or 0)
    max_count = int(grant.get("max_count") or 0)
    if used_count + reserved_count >= max_count:
        return "count_exhausted"

    used_cost = Decimal(str(grant.get("used_cost_usd") or 0))
    reserved_cost = Decimal(str(grant.get("reserved_cost_usd") or 0))
    limit_cost = Decimal(str(grant.get("cost_limit_usd") or 0))
    if used_cost + reserved_cost + params["cost_dec"] > limit_cost:
        return "cost_limit_exceeded"

    return None


async def _verify_live_targets(
    conn: Any, tenant_id: Any, params: dict[str, Any],
) -> str | None:
    s_row = await conn.fetchrow(
        """SELECT s.id::text AS session_id, w.project_key
             FROM chat_sessions s
             JOIN chat_workspaces w ON w.id = s.workspace_id AND w.tenant_id = s.tenant_id
            WHERE s.tenant_id = $1::uuid AND s.id = $2::uuid
            FOR SHARE""",
        tenant_id,
        UUID(params["session_id"]),
    )
    if not s_row or _normalize_project_key(s_row["project_key"]) != params["project"]:
        return "target_session_project_mismatch"

    if params["goal_id"] is not None:
        g_row = await conn.fetchrow(
            """SELECT id::text AS id, project, status
                 FROM goals
                WHERE id = $1::uuid AND tenant_id = $2::uuid
                FOR SHARE""",
            UUID(params["goal_id"]),
            tenant_id,
        )
        if (
            not g_row
            or _normalize_project_key(g_row["project"]) != params["project"]
            or str(g_row["status"] or "").strip().lower() != "active"
        ):
            return "goal_out_of_scope"

    return None


async def _verify_action_binding(
    conn: Any, tenant_id: Any, params: dict[str, Any], grant: dict[str, Any],
) -> str | None:
    if params["secret_change_id"] is not None and not await _verify_approved_secret_change(
        conn, tenant_id, params["project"], params["secret_change_id"], grant["created_by"], params["service"],
    ):
        return "secret_change_unapproved"
    if _CONNECTED_EXECUTORS.get(params["action"]) != params["executor"]:
        return "action_executor_not_connected"
    return None


async def _reference_claim(
    conn: Any, tenant_id: Any, reference: str | UUID, *, exclude_id: UUID | None = None, lock: bool = False,
) -> Any:
    """Inspect the tenant's live claim, including consumed rows on expired or revoked grants."""
    sql = """SELECT r.*, g.created_by AS grant_owner, g.expires_at <= clock_timestamp() AS grant_expired
               FROM approval_delegation_reservations r
               JOIN approval_delegation_grants g ON g.id = r.grant_id AND g.tenant_id = r.tenant_id
              WHERE r.tenant_id = $1::uuid AND r.secret_change_id = $2::uuid
                AND r.status IN ('reserved', 'consumed')
                AND ($3::uuid IS NULL OR r.id <> $3::uuid)
              ORDER BY r.status = 'consumed' DESC LIMIT 1"""
    if lock:
        sql += " FOR UPDATE OF r"
    return await conn.fetchrow(sql, tenant_id, UUID(str(reference)), exclude_id)


async def _lock_reservation_by_key(
    conn: Any, tenant_id: Any, cleaned_key: str,
) -> tuple[Any, dict[str, Any] | None]:
    # Mutations lock the ledger before touching grants and reservations. Follow that
    # order so a concurrent revoke cannot wait on a reservation holding up the ledger.
    ledger = await conn.fetchrow(
        "SELECT paused, version_no FROM approval_delegation_ledgers WHERE tenant_id = $1::uuid FOR SHARE",
        tenant_id,
    )
    await _lock_advisory_key(conn, _idempotency_lock_key(tenant_id, cleaned_key))
    row = await conn.fetchrow(
        """SELECT *
             FROM approval_delegation_reservations
            WHERE tenant_id = $1::uuid AND idempotency_key = $2
            FOR UPDATE""",
        tenant_id,
        cleaned_key,
    )
    return ledger, dict(row) if row is not None else None


async def _release_reserved_slot(
    conn: Any, tenant_id: Any, grant_id: Any, reservation_id: Any, reserved_cost: Decimal, release_reason: str,
) -> None:
    await conn.execute(
        """UPDATE approval_delegation_grants
              SET reserved_count = GREATEST(0, reserved_count - 1),
                  reserved_cost_usd = GREATEST(0, reserved_cost_usd - $3)
            WHERE tenant_id = $1::uuid AND id = $2::uuid""",
        tenant_id,
        grant_id,
        reserved_cost,
    )
    await conn.execute(
        """UPDATE approval_delegation_reservations
              SET status = 'released', released_at = clock_timestamp(), release_reason = $3
            WHERE tenant_id = $1::uuid AND id = $2::uuid AND status = 'reserved'""",
        tenant_id,
        reservation_id,
        release_reason,
    )


async def _abort_reservation(
    conn: Any, tenant_id: Any, res: dict[str, Any], ledger: Any, actor: str, code: str, event: str,
) -> dict[str, Any]:
    cost = Decimal(str(res["reserved_cost_usd"])).quantize(Decimal("0.0001"))
    await _release_reserved_slot(conn, tenant_id, res["grant_id"], res["id"], cost, code)
    await _write_audit(
        conn,
        tenant_id=tenant_id,
        ledger_version=int(ledger["version_no"]) if ledger is not None else 0,
        grant_id=res["grant_id"],
        reservation_id=res["id"],
        event_kind=event,
        outcome="denied",
        actor=actor,
        reason_code=code,
        details={"idempotency_key": res["idempotency_key"], "action": res["action"]},
    )
    return _denied(code)


async def _check_new_reference(
    conn: Any, tenant_id: Any, reference: str, ledger: Any, actor: str,
) -> str | None:
    # Serialize even the first claim, when there is no row to lock. Take the
    # reservation lock before grant locks, as in consume and release.
    await _lock_advisory_key(conn, f"{_REFERENCE_LOCK_PREFIX}{_normalize_lock_uuid(tenant_id)}:{reference}")
    claim = await _reference_claim(conn, tenant_id, reference, lock=True)
    if claim is None:
        return None
    if claim["status"] == "consumed":
        return "single_reference_reuse"
    if not await _verify_approved_secret_change(
        conn, tenant_id, claim["project_key"], reference, claim["grant_owner"], claim["service"],
    ):
        await _abort_reservation(
            conn, tenant_id, dict(claim), ledger, actor, "secret_change_unapproved", "reserve_aborted",
        )
        return "secret_change_unapproved"
    if claim["grant_expired"]:
        await _abort_reservation(conn, tenant_id, dict(claim), ledger, actor, "delegation_expired", "reserve_aborted")
        return None
    return "single_reference_reuse"


async def _revalidate_reserved(
    conn: Any, tenant_id: Any, res: dict[str, Any], ledger: Any,
) -> tuple[dict[str, Any], str | None]:
    """Recheck the stored target under locks without charging its already reserved budget again."""
    row = await conn.fetchrow(
        """SELECT * FROM approval_delegation_grants
            WHERE tenant_id = $1::uuid AND id = $2::uuid FOR UPDATE""",
        tenant_id,
        res["grant_id"],
    )
    if not row or ledger is None:
        return {}, "delegation_missing"
    grant = dict(row)
    if ledger["paused"]:
        return grant, "delegations_paused"
    if grant["revoked_at"] is not None:
        return grant, "delegation_revoked"

    target = {
        "project": res["project_key"],
        "session_id": str(res["session_id"]),
        "goal_id": str(res["goal_id"]) if res["goal_id"] is not None else None,
        "action": res["action"],
        "executor": res["executor"],
        "service": res["service"],
        "model": res["model"],
        "retry_count": res["retry_count"],
        "secret_change_id": str(res["secret_change_id"]) if res["secret_change_id"] is not None else None,
    }
    problem = await _verify_live_targets(conn, tenant_id, target)
    if not problem:
        problem = await _verify_action_binding(conn, tenant_id, target, grant)
    if problem:
        return grant, problem
    # Fail closed for conflicting rows from an older ledger. Replays of the
    # current reservation are checked against the other keys only.
    if res["secret_change_id"] is not None and await _reference_claim(
        conn, tenant_id, res["secret_change_id"], exclude_id=res["id"],
    ):
        return grant, "single_reference_reuse"
    # Target locks may have blocked past expiry. Check the current clock after all waits.
    now = _to_utc_datetime(await conn.fetchval("SELECT clock_timestamp()"))
    return grant, _grant_mismatch_reason(grant, target, now, reserved=True)


async def evaluate_delegation(
    conn: Any, *, tenant_id: Any, project: str, session_id: str | UUID, action: str, executor: str,
    goal_id: str | UUID | None = None, service: str | None = None, secret_change_id: str | UUID | None = None,
    retry_count: int = 0, cost_usd: float | Decimal = 0, model: str | None = None,
    source_approval_kind: str | None = None,
) -> dict[str, Any]:
    """Read-only preflight check of whether an execution request matches an active bounded delegation."""
    params, problem = _validate_execution_inputs(
        project=project, session_id=session_id, action=action, executor=executor, goal_id=goal_id,
        service=service, secret_change_id=secret_change_id, retry_count=retry_count, cost_usd=cost_usd,
        model=model, source_approval_kind=source_approval_kind,
    )
    if problem is not None:
        return problem
    assert params is not None
    if _CONNECTED_EXECUTORS.get(action) != params["executor"]:
        return _denied("action_executor_not_connected")

    ledger = await conn.fetchrow(
        "SELECT paused, clock_timestamp() AS server_now FROM approval_delegation_ledgers WHERE tenant_id = $1::uuid",
        tenant_id,
    )
    if ledger is not None and bool(ledger["paused"]):
        return _denied("delegations_paused")
    server_now = (
        (_to_utc_datetime(ledger["server_now"]) if ledger is not None else None)
        or _to_utc_datetime(await conn.fetchval("SELECT clock_timestamp()"))
        or datetime.now(UTC)
    )

    target_problem = await _verify_live_targets(conn, tenant_id, params)
    if target_problem is not None:
        return _denied(target_problem)
    if params["secret_change_id"] is not None:
        claim = await _reference_claim(conn, tenant_id, params["secret_change_id"])
        if claim and (claim["status"] == "consumed" or not claim["grant_expired"]):
            return _denied("single_reference_reuse")

    candidates = await conn.fetch(
        """SELECT *
             FROM approval_delegation_grants
            WHERE tenant_id = $1::uuid AND project_key = $2 AND revoked_at IS NULL
            ORDER BY created_at ASC, id ASC""",
        tenant_id,
        params["project"],
    )
    if not candidates:
        return _denied("delegation_missing")

    reasons: list[str] = []
    for raw in candidates:
        grant = dict(raw)
        mismatch = _grant_mismatch_reason(grant, params, server_now)
        if mismatch is None:
            mismatch = await _verify_action_binding(conn, tenant_id, params, grant)
        if mismatch is None:
            return {"ok": True, "grant_id": str(grant["id"])}
        if mismatch not in reasons:
            reasons.append(mismatch)
    return _denied(reasons[0], reasons=reasons)


async def reserve_delegation(
    conn: Any, *, tenant_id: Any, idempotency_key: str, project: str, session_id: str | UUID,
    action: str, executor: str, goal_id: str | UUID | None = None, service: str | None = None,
    secret_change_id: str | UUID | None = None, retry_count: int = 0, cost_usd: float | Decimal = 0,
    model: str | None = None, source_approval_kind: str | None = None,
) -> dict[str, Any]:
    """Idempotently reserve one count and cost budget from a matching bounded delegation grant."""
    cleaned_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not cleaned_key or idempotency_key != cleaned_key or len(cleaned_key) > 255:
        return _denied("invalid_idempotency_key")

    params, problem = _validate_execution_inputs(
        project=project, session_id=session_id, action=action, executor=executor,
        goal_id=goal_id, service=service, secret_change_id=secret_change_id,
        retry_count=retry_count, cost_usd=cost_usd, model=model, source_approval_kind=source_approval_kind,
    )
    actor = f"executor:{executor.strip()}" if isinstance(executor, str) and executor.strip() else "executor:unknown"
    if problem is not None:
        async with conn.transaction():
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code=problem["code"],
                details={"idempotency_key": cleaned_key, "action": str(action)},
            )
        return problem
    assert params is not None

    fingerprint = _request_fingerprint(
        project=params["project"],
        session_id=params["session_id"],
        goal_id=params["goal_id"],
        action=params["action"],
        service=params["service"],
        secret_change_id=params["secret_change_id"],
        retry_count=params["retry_count"],
        cost_dec=params["cost_dec"],
        model=params["model"],
        executor=params["executor"],
    )

    async with conn.transaction():
        ledger, ex = await _lock_reservation_by_key(conn, tenant_id, cleaned_key)
        if ex is not None:
            if str(ex["request_fingerprint"]) != fingerprint:
                await _write_audit(
                    conn,
                    tenant_id=tenant_id,
                    grant_id=ex["grant_id"],
                    reservation_id=ex["id"],
                    event_kind="execution_denied",
                    outcome="conflict",
                    actor=actor,
                    reason_code="idempotency_key_conflict",
                    details={"idempotency_key": cleaned_key},
                )
                return _denied("idempotency_key_conflict")
            if ex["status"] == "released":
                return _denied("reservation_already_released")
            if ex["status"] == "consumed":
                if _CONNECTED_EXECUTORS.get(action) != params["executor"]:
                    return _denied("action_executor_not_connected")
                return {
                    "ok": True,
                    "status": "consumed",
                    "idempotent_replay": True,
                    "reservation_id": str(ex["id"]),
                    "grant_id": str(ex["grant_id"]),
                }
            _, problem = await _revalidate_reserved(conn, tenant_id, ex, ledger)
            if problem:
                return await _abort_reservation(conn, tenant_id, ex, ledger, actor, problem, "reserve_aborted")
            return {
                "ok": True,
                "status": "reserved",
                "idempotent_replay": True,
                "reservation_id": str(ex["id"]),
                "grant_id": str(ex["grant_id"]),
            }

        if _CONNECTED_EXECUTORS.get(action) != params["executor"]:
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code="action_executor_not_connected",
                details={"idempotency_key": cleaned_key, "action": action},
            )
            return _denied("action_executor_not_connected")
        if ledger is not None and bool(ledger["paused"]):
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=int(ledger["version_no"]),
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code="delegations_paused",
                details={"idempotency_key": cleaned_key, "action": params["action"]},
            )
            return _denied("delegations_paused")

        ledger_version = int(ledger["version_no"]) if ledger is not None else 0

        target_problem = await _verify_live_targets(conn, tenant_id, params)
        if target_problem is None and params["secret_change_id"] is not None:
            target_problem = await _check_new_reference(conn, tenant_id, params["secret_change_id"], ledger, actor)
        if target_problem is not None:
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=ledger_version,
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code=target_problem,
                details={"idempotency_key": cleaned_key, "action": params["action"]},
            )
            return _denied(target_problem)

        candidates = await conn.fetch(
            """SELECT *
                 FROM approval_delegation_grants
                WHERE tenant_id = $1::uuid AND project_key = $2 AND revoked_at IS NULL
                ORDER BY created_at ASC, id ASC
                FOR UPDATE""",
            tenant_id,
            params["project"],
        )
        if ledger is None or not candidates:
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=ledger_version,
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code="delegation_missing",
                details={"idempotency_key": cleaned_key, "action": params["action"], "project": params["project"]},
            )
            return _denied("delegation_missing")

        server_now = _to_utc_datetime(await conn.fetchval("SELECT clock_timestamp()"))
        chosen: dict[str, Any] | None = None
        reasons: list[str] = []
        for raw in candidates:
            grant = dict(raw)
            mismatch = _grant_mismatch_reason(grant, params, server_now)
            if mismatch is None:
                mismatch = await _verify_action_binding(conn, tenant_id, params, grant)
            if mismatch is None:
                chosen = grant
                break
            if mismatch not in reasons:
                reasons.append(mismatch)

        if chosen is None:
            code = reasons[0] if reasons else "delegation_missing"
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=ledger_version,
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code=code,
                details={"idempotency_key": cleaned_key, "action": params["action"], "reasons": reasons},
            )
            return _denied(code, reasons=reasons)

        updated_grant = await conn.fetchrow(
            """UPDATE approval_delegation_grants
                  SET reserved_count = reserved_count + 1,
                      reserved_cost_usd = reserved_cost_usd + $3
                WHERE tenant_id = $1::uuid AND id = $2::uuid
                  AND revoked_at IS NULL
                  AND expires_at > clock_timestamp()
                  AND used_count + reserved_count < max_count
                  AND used_cost_usd + reserved_cost_usd + $3 <= cost_limit_usd
               RETURNING id::text AS id""",
            tenant_id,
            chosen["id"],
            params["cost_dec"],
        )
        if not updated_grant:
            await _write_audit(
                conn,
                tenant_id=tenant_id,
                ledger_version=ledger_version,
                grant_id=chosen["id"],
                event_kind="execution_denied",
                outcome="denied",
                actor=actor,
                reason_code="delegation_expired",
                details={"idempotency_key": cleaned_key, "action": params["action"]},
            )
            return _denied("delegation_expired")

        res_row = await conn.fetchrow(
            """INSERT INTO approval_delegation_reservations
                   (tenant_id, grant_id, idempotency_key, request_fingerprint, project_key, session_id,
                    goal_id, action, service, secret_change_id, retry_count, reserved_cost_usd,
                    model, executor, status)
               VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6::uuid,
                       $7::uuid, $8, $9, $10::uuid, $11, $12,
                       $13, $14, 'reserved')
               RETURNING id::text AS id""",
            tenant_id,
            chosen["id"],
            cleaned_key,
            fingerprint,
            params["project"],
            UUID(params["session_id"]),
            UUID(params["goal_id"]) if params["goal_id"] is not None else None,
            params["action"],
            params["service"],
            UUID(params["secret_change_id"]) if params["secret_change_id"] is not None else None,
            params["retry_count"],
            params["cost_dec"],
            params["model"],
            params["executor"],
        )
        assert res_row is not None
        await _write_audit(
            conn,
            tenant_id=tenant_id,
            ledger_version=ledger_version,
            grant_id=chosen["id"],
            reservation_id=res_row["id"],
            event_kind="reservation_created",
            outcome="ok",
            actor=actor,
            details={
                "idempotency_key": cleaned_key,
                "action": params["action"],
                "project": params["project"],
                "session_id": params["session_id"],
                "reserved_cost_usd": str(params["cost_dec"]),
            },
        )
        return {
            "ok": True,
            "status": "reserved",
            "idempotent_replay": False,
            "reservation_id": str(res_row["id"]),
            "grant_id": str(chosen["id"]),
        }


async def consume_delegation(
    conn: Any,
    *,
    tenant_id: Any,
    idempotency_key: str,
    executor: str,
    actual_cost_usd: float | Decimal | None = None,
) -> dict[str, Any]:
    """Idempotently finalize a reservation into a consumed count & cost debit after re-verifying current targets and authority."""
    cleaned_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not cleaned_key or idempotency_key != cleaned_key or len(cleaned_key) > 255:
        return _denied("invalid_idempotency_key")
    cleaned_exec = executor.strip() if isinstance(executor, str) else ""
    if not cleaned_exec:
        return _denied("action_executor_not_connected")

    settled_override: Decimal | None = None
    if actual_cost_usd is not None:
        try:
            settled_override = _parse_cost_decimal(actual_cost_usd, "actual_cost_usd")
        except ValueError:
            return _denied("invalid_cost_usd")

    actor = f"executor:{cleaned_exec}"

    async with conn.transaction():
        ledger, res = await _lock_reservation_by_key(conn, tenant_id, cleaned_key)
        if res is None:
            return _denied("reservation_not_found")

        action = str(res["action"])
        if str(res["executor"]) != cleaned_exec:
            return _denied("action_executor_not_connected")

        if res["status"] == "consumed":
            if _CONNECTED_EXECUTORS.get(action) != cleaned_exec:
                return _denied("action_executor_not_connected")
            prev_cost = Decimal(str(res["consumed_cost_usd"] or 0)).quantize(Decimal("0.0001"))
            if settled_override is not None and settled_override != prev_cost:
                return _denied("consumed_cost_mismatch")
            return {
                "ok": True,
                "status": "consumed",
                "idempotent_replay": True,
                "reservation_id": str(res["id"]),
                "grant_id": str(res["grant_id"]),
                "consumed_cost_usd": _cost_to_number(prev_cost),
            }

        if res["status"] == "released":
            return _denied("reservation_already_released")

        reserved_cost = Decimal(str(res["reserved_cost_usd"] or 0)).quantize(Decimal("0.0001"))
        settled_cost = reserved_cost if settled_override is None else settled_override

        grant, problem = await _revalidate_reserved(conn, tenant_id, res, ledger)
        if problem:
            return await _abort_reservation(conn, tenant_id, res, ledger, actor, problem, "consume_aborted")
        ledger_version = int(ledger["version_no"])

        used_cost = Decimal(str(grant.get("used_cost_usd") or 0))
        grant_reserved_cost = Decimal(str(grant.get("reserved_cost_usd") or 0))
        limit_cost = Decimal(str(grant.get("cost_limit_usd") or 0))
        if used_cost + (grant_reserved_cost - reserved_cost) + settled_cost > limit_cost:
            return await _abort_reservation(
                conn, tenant_id, res, ledger, actor, "cost_limit_exceeded", "consume_aborted",
            )

        updated_grant = await conn.fetchrow(
            """UPDATE approval_delegation_grants
                  SET reserved_count = reserved_count - 1,
                      used_count = used_count + 1,
                      reserved_cost_usd = reserved_cost_usd - $3,
                      used_cost_usd = used_cost_usd + $4
                WHERE tenant_id = $1::uuid AND id = $2::uuid
                  AND revoked_at IS NULL
                  AND expires_at > clock_timestamp()
                  AND reserved_count >= 1
                  AND used_count < max_count
                  AND used_cost_usd + (reserved_cost_usd - $3) + $4 <= cost_limit_usd
               RETURNING used_count, max_count""",
            tenant_id,
            res["grant_id"],
            reserved_cost,
            settled_cost,
        )
        if not updated_grant:
            return await _abort_reservation(
                conn, tenant_id, res, ledger, actor, "delegation_expired", "consume_aborted",
            )

        await conn.execute(
            """UPDATE approval_delegation_reservations
                  SET status = 'consumed', consumed_cost_usd = $3, consumed_at = clock_timestamp()
                WHERE tenant_id = $1::uuid AND id = $2::uuid AND status = 'reserved'""",
            tenant_id,
            res["id"],
            settled_cost,
        )
        await _write_audit(
            conn,
            tenant_id=tenant_id,
            ledger_version=ledger_version,
            grant_id=res["grant_id"],
            reservation_id=res["id"],
            event_kind="reservation_consumed",
            outcome="ok",
            actor=actor,
            details={
                "idempotency_key": cleaned_key,
                "action": action,
                "consumed_cost_usd": str(settled_cost),
                "used_count": int(updated_grant["used_count"]),
                "max_count": int(updated_grant["max_count"]),
            },
        )
        return {
            "ok": True,
            "status": "consumed",
            "idempotent_replay": False,
            "reservation_id": str(res["id"]),
            "grant_id": str(res["grant_id"]),
            "consumed_cost_usd": _cost_to_number(settled_cost),
        }


async def release_delegation(
    conn: Any,
    *,
    tenant_id: Any,
    idempotency_key: str,
    executor: str,
    reason: str = "cancelled",
) -> dict[str, Any]:
    """Idempotently release an unconsumed reservation; consumed delegations can never be refunded."""
    cleaned_key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not cleaned_key or idempotency_key != cleaned_key or len(cleaned_key) > 255:
        return _denied("invalid_idempotency_key")
    cleaned_exec = executor.strip() if isinstance(executor, str) else ""
    if not cleaned_exec:
        return _denied("action_executor_not_connected")
    cleaned_reason = (reason or "cancelled").strip()[:120] or "cancelled"
    actor = f"executor:{cleaned_exec}"

    async with conn.transaction():
        _, res = await _lock_reservation_by_key(conn, tenant_id, cleaned_key)
        if res is None:
            return _denied("reservation_not_found")

        if str(res["executor"]) != cleaned_exec:
            return _denied("action_executor_not_connected")
        if res["status"] == "released":
            return {
                "ok": True,
                "status": "released",
                "idempotent_replay": True,
                "reservation_id": str(res["id"]),
                "grant_id": str(res["grant_id"]),
            }
        if res["status"] == "consumed":
            return _denied("reservation_already_consumed")

        reserved_cost = Decimal(str(res["reserved_cost_usd"] or 0)).quantize(Decimal("0.0001"))
        await _release_reserved_slot(conn, tenant_id, res["grant_id"], res["id"], reserved_cost, cleaned_reason)
        await _write_audit(
            conn,
            tenant_id=tenant_id,
            grant_id=res["grant_id"],
            reservation_id=res["id"],
            event_kind="reservation_released",
            outcome="ok",
            actor=actor,
            reason_code=cleaned_reason,
            details={"idempotency_key": cleaned_key, "action": str(res["action"])},
        )
        return {
            "ok": True,
            "status": "released",
            "idempotent_replay": False,
            "reservation_id": str(res["id"]),
            "grant_id": str(res["grant_id"]),
        }
