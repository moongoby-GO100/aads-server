"""승인(route) → 서명 판정 발급 → 실행 왕복 시험 (DB 없이 행 데이터를 가진 fake conn)."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

import pytest
from asyncpg.exceptions import DeadlockDetectedError, LockNotAvailableError, UniqueViolationError
from fastapi import HTTPException

from app.services import goal_workflow_approval as gwa
from app.services.goal_policy_foundation import SigningKey, canonical_hash, patch_hash, sign_envelope
from app.services.goal_policy_preconditions import compute_preconditions
from app.services.goal_work_hierarchy import ActorScope

TENANT = "00000000-0000-0000-0000-000000000001"
CHANGE_SET = "00000000-0000-0000-0000-000000000020"
TARGET = "00000000-0000-0000-0000-000000000010"
GOAL = "00000000-0000-0000-0000-000000000011"
MILESTONE = "00000000-0000-0000-0000-000000000012"
REQUESTER = "00000000-0000-0000-0000-000000000003"
LEAD = "00000000-0000-0000-0000-000000000004"
ASSIGNMENT = "00000000-0000-0000-0000-000000000005"
LEAD_ASSIGNMENT = "00000000-0000-0000-0000-000000000006"
ROUTE = "00000000-0000-0000-0000-000000000030"
PARENT = "00000000-0000-0000-0000-000000000013"
NEW_CHANGE_SET = "00000000-0000-0000-0000-000000000021"
CEO = "00000000-0000-0000-0000-000000000078"
SECRET = "unit-test-signing-material-0123456789abcdef"
PATCH = [{"op": "replace", "path": "/title", "value": "after"}]
UUID_COLUMNS = {
    "id", "tenant_id", "principal_session_id", "assignment_id", "target_id",
    "policy_version", "matched_grant_id",
}


def _columns(sql, table):
    return [c.strip() for c in re.search(table + r"\s*\((.*?)\)", sql, re.S)[1].split(",")]


class FakeConn:
    def __init__(self, *, state="pending", risk_tier="A2"):
        self.cs = {
            "id": UUID(CHANGE_SET), "tenant_id": UUID(TENANT), "project": "GO100", "target_type": "epic",
            "target_id": UUID(TARGET), "action": "assign", "base_version": 1, "target_version": 2,
            "patch": json.dumps(PATCH), "patch_hash": patch_hash(PATCH), "risk_factors": [],
            "risk_tier": risk_tier, "environment": "dev", "state": state,
            "requested_by": UUID(REQUESTER), "approval_request_id": None, "execution_key": None,
        }
        self.route = {"id": ROUTE, "required_role": "project_lead", "state": "pending",
                      "approval_request_id": None}
        self.approver = None
        if state == "approved":
            self.route["state"], self.approver = "approved", LEAD
        self.item = {
            "id": TARGET, "tenant_id": TENANT, "project": "GO100", "goal_id": GOAL,
            "milestone_id": MILESTONE, "parent_id": None, "type": "epic", "status": "planned",
            "version": 1, "acceptance_criteria": [{"key": "c1"}], "assignment_id": None,
        }
        self.milestone = {"status": "in_progress", "version": 1}
        self.evidence = [{"id": "e1", "criterion_key": "c1", "artifact_hash": "sha256:a",
                          "state": "verified", "work_item_version": 1}]
        self.reviews: list[dict] = []
        self.review_requirements: list[dict] = []
        self.dependencies: list[dict] = []
        self.assignments = [
            {"id": ASSIGNMENT, "session_id": REQUESTER, "project": "GO100", "active": True,
             "assignment_epoch": 1, "role_key": "planner"},
            {"id": LEAD_ASSIGNMENT, "session_id": LEAD, "project": "GO100", "active": True,
             "assignment_epoch": 7, "role_key": "project_lead"},
        ]
        self.kill_switches: list[dict] = []
        self.ledger: list[dict] = []
        self.snapshots: list[dict] = []
        self.events: list[tuple] = []
        self.policy_hashes: dict[str, str] = {}
        self.outbox: list[tuple] = []
        self.title = "before"
        self.fail_snapshot_insert = False
        self.parent = {"status": "in_progress", "version": 1}
        self.log: list[str] = []
        self.on_query = None

    def _record(self, sql):
        sql = " ".join(sql.split())
        self.log.append(sql)
        if self.on_query:
            self.on_query(sql)

    def new_change_set(self):
        """Same target, patch and base_version under a new id, awaiting approval."""
        self.cs.update(id=UUID(NEW_CHANGE_SET), state="pending", execution_key=None)
        self.route["state"], self.approver = "pending", None

    def switch(self, *, active, goal_id=None):
        """Same rule as the DB trigger: epochs rise per scope, deactivation is a new row."""
        same = [k for k in self.kill_switches if k["goal_id"] == goal_id]
        if not active:
            for row in same:
                row["active"] = False
        epoch = max((k["epoch"] for k in same), default=0) + 1
        self.kill_switches.append({"goal_id": goal_id, "epoch": epoch, "active": active})

    @asynccontextmanager
    async def transaction(self):
        saved = [list(t) for t in (self.ledger, self.snapshots, self.events)]
        try:
            yield
        except BaseException:
            self.ledger[:], self.snapshots[:], self.events[:] = saved
            raise

    async def fetch(self, sql, *args):
        self._record(sql)
        if "FOR SHARE" in sql or "FOR UPDATE" in sql:
            return []
        if "FROM work_item_evidence" in sql:
            return [{k: v for k, v in row.items() if k != "work_item_version"}
                    for row in self.evidence if row["work_item_version"] == args[3]]
        assert "work_item_change_set_approval_routes r" in sql
        return [{"route_id": ROUTE, "required_role": self.route["required_role"],
                 "state": self.route["state"], "actor_session_id": self.approver}]

    async def fetchrow(self, sql, *args):
        self._record(sql)
        if "SELECT status,version FROM work_items" in sql:
            return dict(self.parent)
        if "SELECT * FROM work_item_change_sets WHERE id" in sql:
            return dict(self.cs)
        if "SELECT r.* FROM work_item_change_set_approval_routes" in sql:
            return dict(self.route) if self.route["state"] == "pending" else None
        if "UPDATE work_item_change_sets SET state=$2" in sql:
            self.cs["state"] = args[1]
            return dict(self.cs)
        if "SELECT c.*,w.version" in sql:
            return {**self.cs, "current_target_version": self.item["version"],
                    "target_project": "GO100", "target_goal_id": GOAL,
                    "target_parent_id": self.item["parent_id"], "target_milestone_id": MILESTONE}
        if "AS goal_id,version FROM work_items" in sql:
            return {"goal_id": GOAL, "version": self.item["version"]}
        if "acceptance_criteria" in sql:
            return dict(self.item)
        if "FROM milestones" in sql:
            return dict(self.milestone)
        if "FROM work_item_review_decisions" in sql:
            found = [r for r in self.reviews if r["work_item_version"] == args[3]]
            return dict(found[-1]) if found else None
        if "FROM work_item_dependencies" in sql:
            open_ = [d for d in self.dependencies if d["status"] != "completed"]
            return {"dependencies": sum(d["class"] == "execution" for d in open_),
                    "blockers": sum(d["class"] != "execution" for d in open_)}
        if "FROM goal_precondition_snapshots" in sql:
            return dict(self.snapshots[-1]) if self.snapshots else None
        if "FROM goal_kill_switches" in sql:
            rows = [k for k in self.kill_switches if k["goal_id"] in (None, args[2])]
            if re.search(r"\bAND active\b", sql):
                rows = [k for k in rows if k["active"]]
            active = any(k["active"] for k in rows) if "bool_or(active)" in sql else bool(rows)
            return {"epoch": max((k["epoch"] for k in rows), default=0), "active": active,
                    "history": len(rows)}
        if "extract(epoch FROM created_at)" in sql:
            return None
        if "FROM project_role_assignments" in sql:
            for row in self.assignments:
                if (row["project"] == args[1] and row["active"] and row["session_id"] == args[2]
                        and args[3] in (None, row["id"])):
                    return dict(row)
            return None
        if "SELECT d.* FROM goal_policy_decisions" in sql:
            return self._candidate(sql, args)
        if "FROM goal_auto_approval_uses" in sql:
            return None
        if "FROM server_runtime_secrets" in sql:
            return None
        if "SELECT title,description" in sql:
            return {"title": self.title, "description": "", "status": "planned", "priority": "P1",
                    "progress": 0, "assignment_id": None, "version": self.item["version"]}
        if "UPDATE work_items SET" in sql:
            self.title = args[4]
            return {"id": TARGET}
        raise AssertionError(f"unexpected fetchrow: {sql}")

    def _candidate(self, sql, args):
        rows = [r for r in self.ledger
                if r["target_version"] == args[3] and r["patch_hash"] == args[4]
                and str(r["principal_session_id"]) == str(args[5])]
        marker, snapshot = (args[6], args[7]) if "ANY(d.reason_codes)" in sql else (None, args[6])
        rows.sort(key=lambda r: (marker in r["reason_codes"], r["precondition_snapshot_hash"] == snapshot,
                                 r["decided_at"]), reverse=True)
        return dict(rows[0]) if rows else None

    async def fetchval(self, sql, *args):
        self._record(sql)
        if "FROM chat_turn_executions" in sql:
            return True
        if "FROM goal_approval_policy_versions" in sql:
            return self.policy_hashes[args[1]]
        if "max(snapshot_version)" in sql:
            return len(self.snapshots) + 1
        if "FROM goal_policy_decisions" in sql:
            return any(row["precondition_snapshot_hash"] == args[2] for row in self.ledger)
        if "work_item_review_requirements" in sql:
            return any(r["work_item_version"] == args[3] for r in self.review_requirements)
        if "state='rejected'" in sql:
            return False
        if "state<>'approved'" in sql:
            return self.route["state"] == "approved"
        if "FROM project_role_assignments" in sql:
            return True
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def execute(self, sql, *args):
        self._record(sql)
        if "INSERT INTO goal_policy_decisions" in sql:
            row = dict(zip(_columns(sql, "goal_policy_decisions"), args, strict=True))
            assert isinstance(row["decided_at"], datetime), "asyncpg rejects a str for timestamptz"
            for name in UUID_COLUMNS:
                if row[name] is not None:
                    row[name] = UUID(row[name])
            if any(r["decision_input_hash"] == row["decision_input_hash"] for r in self.ledger):
                raise RuntimeError("unique violation: (tenant_id, decision_input_hash)")
            self.ledger.append(row)
        elif "INSERT INTO goal_precondition_snapshots" in sql:
            row = dict(zip(_columns(sql, "goal_precondition_snapshots"), args, strict=True))
            assert row["assignment_id"], "assignment_id is NOT NULL"
            if self.fail_snapshot_insert:
                raise RuntimeError("snapshot insert refused")
            self.snapshots.append(row)
        elif "INSERT INTO work_item_events" in sql:
            self.events.append(args)
        elif "INSERT INTO goal_approval_policy_versions" in sql:
            assert "'audit_only'" in sql
            self.policy_hashes.setdefault(args[2], "00000000-0000-0000-0000-000000000040")
        elif "INSERT INTO work_item_change_set_approval_decisions" in sql:
            self.approver = args[4]
        elif "UPDATE work_item_change_set_approval_routes" in sql:
            self.route["state"] = args[1]
        elif "SET state='executed'" in sql:
            self.cs["state"], self.cs["execution_key"] = "executed", args[0]
        elif "INSERT INTO goal_workflow_outbox" in sql:
            self.outbox.append(args)
        return "OK"


def _actor(session_id=LEAD, *, owner_verified=True, role_key="project_lead"):
    return ActorScope(tenant_id=TENANT, session_id=session_id, role_key=role_key, project="GO100",
                      workspace_kind="project", user_id="user-1", owner_verified=owner_verified)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("GOAL_WORK_HIERARCHY_ENABLED", "true")
    monkeypatch.setenv("GOAL_WORKFLOW_APPROVAL_ENABLED", "true")
    monkeypatch.setenv("GOAL_POLICY_DECISION_SIGNING_SECRET", SECRET)
    monkeypatch.delenv("GOAL_POLICY_DECISION_SIGNING_KEY_ID", raising=False)
    monkeypatch.delenv("GOAL_POLICY_DECISION_SIGNING_KEY_VERSION", raising=False)
    monkeypatch.delenv("GOAL_POLICY_AUTO_ENABLED", raising=False)
    return monkeypatch


def _approve(conn, actor=None):
    return asyncio.run(gwa.decide_change_set(
        conn, tenant_id=TENANT, change_set_id=CHANGE_SET, actor=actor or _actor(), approve=True, reason="ok",
    ))


def _execute(conn):
    return asyncio.run(gwa.execute_change_set(
        conn, tenant_id=TENANT, change_set_id=CHANGE_SET, execution_key="key-1",
        owner_instance="instance-1", owner_epoch=1, actor=_actor(REQUESTER),
    ))


def _refused(conn) -> tuple[int, str, str]:
    with pytest.raises(HTTPException) as caught:
        _execute(conn)
    assert conn.cs["state"] == "approved" and conn.title == "before" and not conn.outbox
    detail = caught.value.detail
    return caught.value.status_code, detail["code"], detail["message"]


def _approved() -> FakeConn:
    conn = FakeConn()
    assert _approve(conn)["state"] == "approved"
    assert len(conn.ledger) == 1
    return conn


def test_route_approved_change_set_executes():
    conn = _approved()
    row = conn.ledger[0]
    assert row["effective_application_result"] == "APPROVAL_REQUIRED"
    assert "route_approval" in row["reason_codes"] and "remaining_uses" not in row

    assert _execute(conn)["state"] == "executed"
    assert conn.title == "after"
    assert conn.outbox[0][-1] == row["id"]


def test_project_lead_approval_stores_the_real_snapshot_for_the_requester_assignment():
    conn = _approved()
    row, snapshot = conn.ledger[0], conn.snapshots[0]
    expected = asyncio.run(compute_preconditions(
        conn, tenant_id=TENANT, item_id=TARGET, actor=_actor(REQUESTER, role_key="planner"), persist=False,
    ))
    assert row["precondition_snapshot_hash"] == expected["precondition_snapshot_hash"] == snapshot["snapshot_hash"]
    assert str(row["assignment_id"]) == snapshot["assignment_id"] == ASSIGNMENT
    assert snapshot["computed_by"] == LEAD
    evidence = [code for code in row["reason_codes"] if code.startswith("approval_evidence:sha256:")]
    assert len(evidence) == 1 and evidence[0].split(":", 1)[1] != row["precondition_snapshot_hash"]


def test_public_preconditions_still_deny_another_sessions_assignment():
    with pytest.raises(HTTPException) as caught:
        asyncio.run(compute_preconditions(
            FakeConn(), tenant_id=TENANT, item_id=TARGET, actor=_actor(), assignment_id=ASSIGNMENT,
        ))
    assert caught.value.detail["code"] == "project_scope_denied"


def test_approved_change_set_without_decision_is_refused():
    assert _refused(FakeConn(state="approved"))[:2] == (409, "policy_decision_unverifiable")


@pytest.mark.parametrize("value,code", [
    (None, "policy_signing_key_missing"),
    ("", "policy_signing_key_missing"),
    ("short-value-not-a-key", "policy_signing_key_too_short"),
])
def test_missing_or_short_key_is_refused_without_echoing_it(env, value, code):
    conn = _approved()
    if value is None:
        env.delenv("GOAL_POLICY_DECISION_SIGNING_SECRET")
    else:
        env.setenv("GOAL_POLICY_DECISION_SIGNING_SECRET", value)
    status, got, message = _refused(conn)
    assert (status, got) == (503, code)
    assert SECRET not in message and (not value or value not in message)


@pytest.mark.parametrize("field,value", [
    ("signature", "forged"),
    ("risk_tier", "A0"),
    ("reason_codes", ["route_approval", "added"]),
])
def test_forged_or_altered_decision_is_refused(field, value):
    conn = _approved()
    conn.ledger[0][field] = value
    assert _refused(conn)[:2] == (409, "invalid_decision_signature")


def test_decision_signed_with_another_key_is_refused(env):
    conn = _approved()
    env.setenv("GOAL_POLICY_DECISION_SIGNING_SECRET", "another-" + SECRET)
    assert _refused(conn)[:2] == (409, "invalid_decision_signature")


def test_dropping_the_route_marker_does_not_bypass_verification():
    conn = _approved()
    conn.ledger[0]["reason_codes"] = []
    assert _refused(conn)[:2] == (409, "auto_execution_disabled")


def test_changed_approval_evidence_is_refused():
    conn = _approved()
    conn.approver = REQUESTER
    assert _refused(conn)[:2] == (409, "stale_approval_evidence")


PRECONDITION_CHANGES = {
    "parent_version": lambda c: c.milestone.update(version=2),
    "parent_state": lambda c: c.milestone.update(status="blocked"),
    "execution_dependency": lambda c: c.dependencies.append({"class": "execution", "status": "in_progress"}),
    "blocker": lambda c: c.dependencies.append({"class": "external", "status": "planned"}),
    "evidence_changed": lambda c: c.evidence[0].update(artifact_hash="sha256:b"),
    "evidence_rejected": lambda c: c.evidence[0].update(state="rejected"),
    "review_rejected": lambda c: c.reviews.append({"verdict": "changes_requested", "work_item_version": 1}),
    "review_pending": lambda c: c.review_requirements.append({"work_item_version": 1}),
}


@pytest.mark.parametrize("change", PRECONDITION_CHANGES)
def test_precondition_change_after_approval_is_refused(change):
    conn = _approved()
    PRECONDITION_CHANGES[change](conn)
    assert _refused(conn)[:2] == (409, "stale_precondition_snapshot_hash")
    assert len(conn.snapshots) == 1


def test_requester_without_assignment_gets_no_decision_but_keeps_the_approval():
    conn = FakeConn()
    conn.assignments[0]["active"] = False
    assert _approve(conn)["state"] == "approved"
    assert not conn.ledger and not conn.snapshots
    reasons = [json.loads(args[7]).get("reason") for args in conn.events
               if args[4] == "change_set_decision_not_issued"]
    assert reasons == ["requester_assignment_missing"]
    assert _refused(conn)[:2] == (409, "policy_decision_unverifiable")


def test_released_assignment_is_refused():
    conn = _approved()
    conn.assignments[0]["active"] = False
    assert _refused(conn)[:2] == (409, "stale_assignment")


def test_changed_assignment_epoch_is_refused():
    conn = _approved()
    conn.assignments[0]["assignment_epoch"] = 2
    assert _refused(conn)[:2] == (409, "stale_assignment_epoch")


def test_validly_signed_decision_without_assignment_is_refused():
    conn = _approved()
    row = conn.ledger[0]
    row["assignment_id"] = None
    row["decision_input_hash"] = canonical_hash(
        gwa._expected_decision_input(TENANT, conn.cs, gwa._envelope_from_row(row)))
    row["signature"] = sign_envelope(gwa._envelope_from_row(row),
                                     SigningKey("live-trading-gate", 1, SECRET.encode()))
    assert _refused(conn)[:2] == (409, "stale_assignment")


@pytest.mark.parametrize("goal_id", [None, GOAL])
def test_active_kill_switch_is_refused(goal_id):
    conn = _approved()
    conn.switch(active=True, goal_id=goal_id)
    assert _refused(conn)[:2] == (409, "kill_switch_active")


@pytest.mark.parametrize("goal_id", [None, GOAL])
def test_kill_switch_turned_on_and_off_still_refuses_the_old_decision(goal_id):
    conn = _approved()
    conn.switch(active=True, goal_id=goal_id)
    conn.switch(active=False, goal_id=goal_id)
    assert not any(k["active"] for k in conn.kill_switches)
    assert _refused(conn)[:2] == (409, "stale_kill_switch_epoch")


def test_toggle_below_another_scopes_max_epoch_is_still_refused():
    conn = FakeConn()
    for _ in range(3):
        conn.switch(active=True)
        conn.switch(active=False)
    assert _approve(conn)["state"] == "approved"
    conn.switch(active=True, goal_id=GOAL)
    conn.switch(active=False, goal_id=GOAL)
    assert _refused(conn)[:2] == (409, "stale_kill_switch_epoch")


def _toggle(conn):
    conn.switch(active=True)
    conn.switch(active=False)


def _rotate_key(conn):
    # The stored decision keeps the old signature; the autouse fixture restores the env.
    os.environ["GOAL_POLICY_DECISION_SIGNING_SECRET"] = "another-" + SECRET


CHANGES_THEN_NEW_CHANGE_SET = {
    **{name: (change, "stale_precondition_snapshot_hash") for name, change in PRECONDITION_CHANGES.items()},
    "kill_switch_toggled": (_toggle, "stale_kill_switch_epoch"),
    "assignment_epoch": (lambda c: c.assignments[0].update(assignment_epoch=2), "stale_assignment_epoch"),
    "rotated_key": (_rotate_key, "invalid_decision_signature"),
}


@pytest.mark.parametrize("name", CHANGES_THEN_NEW_CHANGE_SET)
def test_stale_approval_needs_a_new_change_set(name):
    change, code = CHANGES_THEN_NEW_CHANGE_SET[name]
    conn = _approved()
    original = dict(conn.ledger[0])
    change(conn)
    _approve(conn)
    assert conn.ledger == [original]
    assert _refused(conn)[:2] == (409, code)

    conn.new_change_set()
    assert _approve(conn)["state"] == "approved"
    assert len(conn.ledger) == 2 and conn.ledger[0] == original
    assert _execute(conn)["state"] == "executed"
    assert conn.outbox[0][-1] == conn.ledger[1]["id"]


def test_identical_new_change_set_gets_its_own_decision_and_executes():
    conn = _approved()
    conn.new_change_set()
    assert _approve(conn)["state"] == "approved"
    first, second = conn.ledger
    assert first["patch_hash"] == second["patch_hash"]
    assert first["precondition_snapshot_hash"] == second["precondition_snapshot_hash"]
    assert first["decision_input_hash"] != second["decision_input_hash"]
    assert _execute(conn)["state"] == "executed"
    assert conn.outbox[0][-1] == second["id"]


@pytest.mark.parametrize("actor", [
    lambda: _actor(),
    lambda: _actor(owner_verified=False),
    lambda: _actor(REQUESTER, role_key="planner"),
    lambda: _actor("00000000-0000-0000-0000-000000000077"),
    lambda: ActorScope(tenant_id=TENANT, session_id=CEO, role_key="ceo", project="GO100",
                       workspace_kind="ceo_integrated", user_id="user-1", owner_verified=True),
], ids=["lead", "unverified_lead", "requester", "stranger", "ceo"])
def test_reapproving_an_approved_change_set_never_creates_a_decision(env, actor):
    env.delenv("GOAL_POLICY_DECISION_SIGNING_SECRET")
    conn = FakeConn()
    assert _approve(conn)["state"] == "approved"
    env.setenv("GOAL_POLICY_DECISION_SIGNING_SECRET", SECRET)

    assert _approve(conn, actor())["state"] == "approved"
    assert not conn.ledger and not conn.snapshots
    assert _refused(conn)[:2] == (409, "policy_decision_unverifiable")


def test_released_former_project_lead_cannot_create_a_decision(env):
    env.delenv("GOAL_POLICY_DECISION_SIGNING_SECRET")
    conn = FakeConn()
    assert _approve(conn)["state"] == "approved"
    env.setenv("GOAL_POLICY_DECISION_SIGNING_SECRET", SECRET)
    conn.assignments[1]["active"] = False

    _approve(conn)
    assert not conn.ledger and not conn.snapshots


LOCKS = (
    "FROM milestones WHERE",
    "SELECT id FROM work_item_dependencies",
    "SELECT id FROM work_items WHERE tenant_id",
    "SELECT id FROM work_item_evidence",
    "SELECT id FROM work_item_review_requirements",
    "SELECT id FROM project_role_assignments",
)


def _is_lock(sql):
    return sql.startswith("SELECT id FROM") and ("FOR SHARE" in sql or "FOR UPDATE" in sql)


def _first(log, needle):
    return next(i for i, sql in enumerate(log) if needle in sql)


@pytest.mark.parametrize("parent_id", [None, PARENT])
def test_rows_are_locked_in_order_before_anything_is_revalidated(parent_id):
    conn = FakeConn()
    conn.item["parent_id"] = parent_id
    assert _approve(conn)["state"] == "approved"
    conn.log.clear()
    assert _execute(conn)["state"] == "executed"

    locks = [(i, sql) for i, sql in enumerate(conn.log) if _is_lock(sql)]
    expected = list(LOCKS)
    if parent_id:
        expected[0] = "FROM work_items WHERE id=$1::uuid"
    assert len(locks) == len(expected)
    for (_, sql), needle in zip(locks, expected, strict=True):
        assert needle in sql and "ORDER BY id" in sql
        assert ("FOR UPDATE" if "review_requirements" in sql else "FOR SHARE") in sql

    assert _first(conn.log, "set_config('lock_timeout','5s',true)") < locks[0][0]
    last_lock = locks[-1][0]
    for read in (
        "work_item_change_set_approval_routes r", "acceptance_criteria", "SELECT status,version FROM",
        "FROM work_item_review_decisions", "SELECT d.* FROM goal_policy_decisions",
        "SELECT id::text AS id,assignment_epoch", "FROM goal_kill_switches",
    ):
        assert _first(conn.log, read) > last_lock, read
    kill_reads = [i for i, sql in enumerate(conn.log) if "FROM goal_kill_switches" in sql]
    assert len(kill_reads) == 1
    patch_start = _first(conn.log, "SELECT title,description")
    between = conn.log[kill_reads[0] + 1:patch_start]
    assert all("goal_approval_policy_versions" in sql for sql in between), between


def test_lock_timeout_is_set_once_before_the_first_row_lock():
    conn = _approved()
    conn.log.clear()
    assert _execute(conn)["state"] == "executed"

    settings = [i for i, sql in enumerate(conn.log) if "lock_timeout" in sql]
    assert [conn.log[i] for i in settings] == ["SELECT set_config('lock_timeout','5s',true)"]
    first_lock = _first(conn.log, "FOR UPDATE OF c,w")
    assert settings[0] == first_lock - 1
    assert not any("FOR UPDATE" in sql or "FOR SHARE" in sql for sql in conn.log[:first_lock])


def _raise_on(needle, error):
    def hook(sql):
        if needle in sql:
            raise error("lock failure")
    return hook


@pytest.mark.parametrize("error", [LockNotAvailableError, DeadlockDetectedError])
@pytest.mark.parametrize("needle", ["FOR UPDATE OF c,w", *LOCKS, "SELECT title,description"])
def test_lock_timeout_and_deadlock_apply_nothing(needle, error):
    conn = _approved()
    conn.on_query = _raise_on(needle, error)
    assert _refused(conn)[:2] == (409, "execution_lock_unavailable")


def test_other_database_errors_are_not_reported_as_lock_failures():
    conn = _approved()
    conn.on_query = _raise_on("SELECT id FROM work_item_evidence", UniqueViolationError)
    with pytest.raises(UniqueViolationError):
        _execute(conn)


@pytest.mark.parametrize("parent_id", [None, PARENT])
def test_parent_version_committed_before_the_lock_is_refused(parent_id):
    conn = FakeConn()
    conn.item["parent_id"] = parent_id
    assert _approve(conn)["state"] == "approved"
    parent = conn.parent if parent_id else conn.milestone

    def commit_while_waiting(sql):
        if _is_lock(sql) and ("FROM milestones" in sql or "FROM work_items WHERE id=$1" in sql):
            parent["version"] = 2

    conn.on_query = commit_while_waiting
    assert _refused(conn)[:2] == (409, "stale_precondition_snapshot_hash")


def test_high_risk_change_set_needs_a_ceo_route():
    conn = FakeConn(risk_tier="A3")
    assert _approve(conn)["state"] == "approved"
    assert not conn.ledger


def test_failed_issue_keeps_the_approval():
    conn = FakeConn()
    conn.fail_snapshot_insert = True
    assert _approve(conn)["state"] == "approved"
    assert not conn.ledger and not conn.snapshots
