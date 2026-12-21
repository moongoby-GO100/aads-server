"""Goal Control P0 무결성 — 명시적 바인딩 / 종료 상태 전파 / 재조정 / 승계.

DB 없이 도는 테스트다. 정규화·바인딩 파싱·재조정 계획은 순수 함수라 직접 호출하고,
GoalStateMachine / _auto_link_job_to_goal 은 최소 가짜 커넥션으로 검증한다.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.services.goal_binding import (
    BIND_SOURCE_EXPLICIT_API,
    BIND_SOURCE_EXPLICIT_DIRECTIVE,
    LINK_STATE_DETACHED,
    LINK_STATE_ORPHAN,
    is_terminal_job_state,
    normalize_job_state,
    normalize_job_state_for_project,
    parse_goal_binding,
)
from app.services.goal_link_reconciler import plan_actions, summarize
from app.services.goal_manager import GoalStateMachine, stale_block_recovery_status

ROOT = Path(__file__).resolve().parents[2]

GOAL_A = "1a00d8d3-1126-4a6e-8ed2-8a43f5502250"
GOAL_B = "380c796f-2524-4bfc-b9d8-a382a20096e9"
MILESTONE_A = "8519fd43-7070-49b0-8d85-1d053046cc1d"


# ─── 상태 정규화 (요구사항 A) ───────────────────────────────────────────────
@pytest.mark.parametrize(
    "status,phase,expected",
    [
        ("done", "done", "completed"),
        ("approved", None, "completed"),
        ("deployed", None, "completed"),
        ("error", "error", "failed"),
        ("rejected_done", "rejected_done", "failed"),
        ("rejected", None, "failed"),
        ("cancelled", "blocked_dependency", "failed"),
        ("error", "review_failed", "failed"),
        # terminate_task 는 status='error' 를 쓰지만 phase 로 terminated 를 남긴다.
        ("error", "terminated", "failed"),
        ("running", "terminated", "failed"),
        # 재검수로 되살아날 수 있는 보류는 실패가 아니다 — 마일스톤을 막지 않는다.
        ("review_hold", "review_hold", "action_required"),
        ("awaiting_approval", "awaiting_approval", "action_required"),
        ("queued", "queued", "queued"),
        ("running", "running", "running"),
        (None, None, "pending"),
    ],
)
def test_terminal_status_aliases_normalize_once(status, phase, expected):
    assert normalize_job_state(status, phase) == expected


def test_review_hold_is_terminal_for_reconciliation_but_not_a_failure():
    """review_hold 는 재조정 트리거 대상이면서도 마일스톤을 막지 않아야 한다."""
    assert is_terminal_job_state("review_hold") is True
    assert normalize_job_state("review_hold") == "action_required"


def test_running_job_is_not_terminal():
    assert is_terminal_job_state("running", "claude_code_work") is False
    assert is_terminal_job_state("queued", "queued") is False


@pytest.mark.parametrize("status", ["approved", "done", "deployed", "completed"])
def test_aads_done_states_wait_for_release_certification(status):
    assert normalize_job_state(status) == "completed"
    assert normalize_job_state_for_project(status, None, "AADS") == "pending"
    assert normalize_job_state_for_project(status, "release_certified", "AADS") == "completed"


def test_release_gate_preserves_other_projects_and_failed_phases():
    assert normalize_job_state_for_project("approved", None, "GO100") == "completed"
    assert normalize_job_state_for_project("approved", "review_failed", "AADS") == "failed"


def test_reconciler_downgrades_only_uncertified_aads_completion():
    base = {
        "link_id": "link-1",
        "task_id": "runner-1",
        "goal_id": GOAL_A,
        "milestone_id": MILESTONE_A,
        "task_type": "pipeline_job",
        "link_state": "active",
        "bind_source": BIND_SOURCE_EXPLICIT_API,
        "job_status": "approved",
        "job_phase": "approved",
        "job_project": "AADS",
        "goal_project": "AADS",
        "link_status": "completed",
    }
    uncertified = plan_actions([{**base, "release_deploy_run_id": None}])
    assert any(a.get("kind") == "stale" and a.get("to_status") == "pending" for a in uncertified)
    assert plan_actions([{**base, "release_deploy_run_id": 42}]) == []


# ─── 명시적 바인딩 (요구사항 B) ─────────────────────────────────────────────
def test_unrelated_same_project_job_has_no_binding():
    """프로젝트만 같은 무관한 작업은 어떤 목표에도 붙지 않는다 (핵심 회귀)."""
    instruction = (
        "TASK_ID: runner-a16e637f\n"
        "TITLE: Complete and deploy AADS OHVIS authenticated trace ingest receiver\n"
        "PRIORITY: P0-CRITICAL\n"
    )
    binding = parse_goal_binding(instruction)
    assert binding.is_explicit is False
    assert binding.goal_id is None


def test_directive_metadata_binds_goal_and_milestone():
    instruction = f"TASK_ID: runner-1\nGOAL_ID: {GOAL_A}\nMILESTONE_ID: {MILESTONE_A}\n"
    binding = parse_goal_binding(instruction)
    assert binding.goal_id == GOAL_A
    assert binding.milestone_id == MILESTONE_A
    assert binding.source == BIND_SOURCE_EXPLICIT_DIRECTIVE


def test_explicit_api_fields_take_priority_over_directive_metadata():
    instruction = f"MILESTONE_ID: {MILESTONE_A}\n"
    binding = parse_goal_binding(instruction, goal_id=GOAL_A)
    assert binding.goal_id == GOAL_A
    assert binding.milestone_id == MILESTONE_A
    assert binding.source == BIND_SOURCE_EXPLICIT_API


def test_api_goal_conflicting_with_directive_goal_binds_nothing():
    """인자와 지시서의 GOAL_ID 가 다르면 어느 쪽도 고르지 않는다 (제출 게이트가 먼저 422)."""
    binding = parse_goal_binding(f"GOAL_ID: {GOAL_B}\n", goal_id=GOAL_A)
    assert binding.is_explicit is False and binding.milestone_id is None


def test_malformed_goal_id_is_ignored_rather_than_guessed():
    assert parse_goal_binding("GOAL_ID: not-a-uuid\n").is_explicit is False
    assert parse_goal_binding(None, goal_id="12345").is_explicit is False
    # goal_id 없이 milestone_id 만 있으면 연결하지 않는다.
    assert parse_goal_binding(f"MILESTONE_ID: {MILESTONE_A}\n").is_explicit is False


def test_milestone_from_other_goal_is_dropped_not_guessed():
    binding = parse_goal_binding(None, goal_id=GOAL_A, milestone_id="bogus")
    assert binding.goal_id == GOAL_A
    assert binding.milestone_id is None


# ─── 바인딩 검증: 프로젝트/활성 상태 (요구사항 B) ───────────────────────────
class _FakeConn:
    """goals/milestones 조회만 답하는 최소 가짜 커넥션."""

    def __init__(self, goal_row=None, milestone_owned=True, milestone_status="in_progress", job_tenant="00000000-0000-0000-0000-000000000001"):
        self._goal_row = goal_row
        self._milestone_owned = milestone_owned
        self._milestone_status = milestone_status
        self._job_tenant = job_tenant
        self.executed = []

    def transaction(self):
        class _Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return _Transaction()

    async def fetchrow(self, query, *args):
        if "FROM goals" in query:
            return self._goal_row
        return None

    async def fetchval(self, query, *args):
        if "FROM milestones" in query:
            assert args[3] == self._goal_row["project"]
            return self._milestone_status if self._milestone_owned else None
        if "FROM pipeline_jobs" in query:
            return self._job_tenant
        return None

    async def fetch(self, query, *args):
        return []

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1" if "UPDATE pipeline_jobs" in query else "INSERT 0 1"


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def _run_auto_link(monkeypatch, goal_row, **kwargs):
    from app.services import pipeline_runner_service as prs

    linked: dict = {}
    if goal_row is not None and "tenant_id" not in goal_row:
        goal_row = {**goal_row, "tenant_id": "00000000-0000-0000-0000-000000000001"}
    job_tenant = kwargs.pop("job_tenant", "00000000-0000-0000-0000-000000000001")
    conn = _FakeConn(
        goal_row,
        milestone_owned=kwargs.pop("milestone_owned", True),
        milestone_status=kwargs.pop("milestone_status", "in_progress"),
        job_tenant=job_tenant,
    )

    class _FakeMachine:
        async def _pool(self):
            return _FakePool(conn)

    import app.services.goal_manager as gm

    monkeypatch.setattr(gm, "goal_state_machine", _FakeMachine())
    result = asyncio.run(prs._link_job_to_goal_explicit("runner-test", "AADS", **kwargs))
    for query, args in conn.executed:
        if "INSERT INTO goal_task_links" in query:
            linked.update({
                "tenant_id": args[0], "goal_id": args[1], "milestone_id": args[2],
                "task_id": args[3], "bind_source": args[4],
            })
    return result, linked


def test_explicit_valid_binding_creates_link(monkeypatch):
    goal_row = {"id": GOAL_A, "tenant_id": "00000000-0000-0000-0000-000000000001", "project": "AADS", "status": "active"}
    result, linked = _run_auto_link(
        monkeypatch, goal_row, goal_id=GOAL_A, milestone_id=MILESTONE_A,
    )
    assert result.goal_id == GOAL_A
    assert linked["goal_id"] == GOAL_A
    assert linked["task_id"] == "runner-test"
    assert linked["bind_source"] == BIND_SOURCE_EXPLICIT_API


def test_aads_job_explicitly_links_acct_goal_and_milestone(monkeypatch, caplog):
    import logging

    goal_row = {"id": GOAL_A, "tenant_id": "00000000-0000-0000-0000-000000000001", "project": "ACCT", "status": "active"}
    with caplog.at_level(logging.INFO):
        result, linked = _run_auto_link(monkeypatch, goal_row, goal_id=GOAL_A, milestone_id=MILESTONE_A)
    assert result == (GOAL_A, MILESTONE_A)
    assert linked["milestone_id"] == MILESTONE_A
    assert "goal_link_host_project job=runner-test job_project=AADS goal_project=ACCT" in caplog.text


def test_aads_job_rejects_go100_goal(monkeypatch):
    result, linked = _run_auto_link(monkeypatch, {"id": GOAL_A, "project": "GO100", "status": "active"}, goal_id=GOAL_A)
    assert result is None
    assert linked == {}


def test_acct_job_rejects_aads_goal(monkeypatch):
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    conn = _FakeConn({"id": GOAL_A, "tenant_id": "00000000-0000-0000-0000-000000000001", "project": "AADS", "status": "active"})

    class _Machine:
        async def _pool(self):
            return _FakePool(conn)

    monkeypatch.setattr(gm, "goal_state_machine", _Machine())
    assert asyncio.run(prs._link_job_to_goal_explicit("runner-test", "ACCT", goal_id=GOAL_A)) is None
    assert not any("UPDATE pipeline_jobs" in query for query, _ in conn.executed)


FOOD_GOAL = "f00d0916-0916-4a01-9a01-000000000001"
FOOD_MILESTONE = "f00d0916-0916-4a01-9a01-000000000011"
_TENANT_1 = "00000000-0000-0000-0000-000000000001"
_FOOD_DIRECTIVE = f"GOAL_ID: {FOOD_GOAL}\nMILESTONE_ID: {FOOD_MILESTONE}\n본문\n"


def _food_goal(**over):
    return {"id": FOOD_GOAL, "tenant_id": _TENANT_1, "project": "FOOD", "status": "active", **over}


def test_aads_job_explicitly_links_food_goal_with_same_milestone_and_tenant(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        result, linked = _run_auto_link(monkeypatch, _food_goal(), instruction=_FOOD_DIRECTIVE)
    assert result == (FOOD_GOAL, FOOD_MILESTONE)
    assert linked["goal_id"] == FOOD_GOAL and linked["milestone_id"] == FOOD_MILESTONE
    assert linked["tenant_id"] == _TENANT_1
    assert linked["bind_source"] == BIND_SOURCE_EXPLICIT_DIRECTIVE
    assert "goal_link_host_project job=runner-test job_project=AADS goal_project=FOOD" in caplog.text


def test_aads_job_links_food_goal_via_explicit_arguments(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _food_goal(), goal_id=FOOD_GOAL, milestone_id=FOOD_MILESTONE,
    )
    assert result == (FOOD_GOAL, FOOD_MILESTONE)
    assert linked["bind_source"] == BIND_SOURCE_EXPLICIT_API


def test_food_link_does_not_touch_goal_milestone_or_release_state(monkeypatch):
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    conn = _FakeConn(_food_goal())

    class _Machine:
        async def _pool(self):
            return _FakePool(conn)

    monkeypatch.setattr(gm, "goal_state_machine", _Machine())
    asyncio.run(prs._link_job_to_goal_explicit("runner-test", "AADS", instruction=_FOOD_DIRECTIVE))
    writes = [q for q, _ in conn.executed]
    assert any("INSERT INTO goal_task_links" in q for q in writes)
    assert not any("UPDATE goals" in q or "UPDATE milestones" in q for q in writes)
    assert not any("dispatch_blocked_at" in q or "release_deploy_run_id" in q for q in writes)
    link_sql = next(q for q in writes if "INSERT INTO goal_task_links" in q)
    assert "'pending'" in link_sql and "'completed'" not in link_sql


def test_food_job_rejects_aads_goal_reverse_direction(monkeypatch):
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    conn = _FakeConn(_food_goal(project="AADS"))

    class _Machine:
        async def _pool(self):
            return _FakePool(conn)

    monkeypatch.setattr(gm, "goal_state_machine", _Machine())
    assert asyncio.run(prs._link_job_to_goal_explicit("runner-test", "FOOD", goal_id=FOOD_GOAL)) is None
    assert not any("UPDATE pipeline_jobs" in query for query, _ in conn.executed)


@pytest.mark.parametrize("job_project", ["ACCT", "GO100", "KIS"])
def test_non_host_projects_cannot_link_food_goal(monkeypatch, job_project):
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    conn = _FakeConn(_food_goal())

    class _Machine:
        async def _pool(self):
            return _FakePool(conn)

    monkeypatch.setattr(gm, "goal_state_machine", _Machine())
    assert asyncio.run(prs._link_job_to_goal_explicit(
        "runner-test", job_project, instruction=_FOOD_DIRECTIVE)) is None
    assert conn.executed == []


def test_aads_job_rejects_food_goal_of_other_tenant(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _food_goal(tenant_id="00000000-0000-0000-0000-000000000002"),
        instruction=_FOOD_DIRECTIVE,
    )
    assert result is None and linked == {}


def test_aads_job_food_goal_with_foreign_milestone_does_not_guess(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _food_goal(), instruction=_FOOD_DIRECTIVE, milestone_owned=False,
    )
    assert result == (FOOD_GOAL, None)
    assert linked["milestone_id"] is None


def test_aads_job_without_goal_context_links_nothing(monkeypatch):
    result, linked = _run_auto_link(monkeypatch, _food_goal(), instruction="FOOD 관련 작업만 있음")
    assert result is None and linked == {}


def test_policy_is_directional_and_keeps_acct():
    from app.services.goal_link_policy import is_goal_project_allowed

    assert is_goal_project_allowed("AADS", "AADS")
    assert is_goal_project_allowed("AADS", "ACCT")
    assert is_goal_project_allowed("AADS", "FOOD")
    assert not is_goal_project_allowed("FOOD", "AADS")
    assert not is_goal_project_allowed("ACCT", "FOOD")
    assert not is_goal_project_allowed("AADS", "GO100")
    assert not is_goal_project_allowed("AADS", None)
    assert not is_goal_project_allowed(None, "FOOD")


def test_cross_tenant_goal_is_rejected(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch,
        {"id": GOAL_A, "tenant_id": "00000000-0000-0000-0000-000000000002", "project": "ACCT", "status": "active"},
        goal_id=GOAL_A,
    )
    assert result is None
    assert linked == {}


_BLOCKED_GOAL = {
    "id": GOAL_A,
    "tenant_id": "00000000-0000-0000-0000-000000000001",
    "project": "AADS",
    "status": "blocked",
}
_BLOCKED_DIRECTIVE = f"GOAL_ID: {GOAL_A}\nMILESTONE_ID: {MILESTONE_A}\n"


def test_blocked_goal_remediation_still_links(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _BLOCKED_GOAL,
        instruction=_BLOCKED_DIRECTIVE + "REMEDIATION_PURPOSE: restore-goal-control-loop\n",
    )
    assert result.goal_id == GOAL_A
    assert linked["milestone_id"] == MILESTONE_A


@pytest.mark.parametrize("status", ["pending", "in_progress", "blocked"])
def test_blocked_goal_open_milestone_links_without_remediation(monkeypatch, status, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        result, linked = _run_auto_link(
            monkeypatch, _BLOCKED_GOAL, instruction=_BLOCKED_DIRECTIVE, milestone_status=status,
        )
    assert result == (GOAL_A, MILESTONE_A)
    assert linked["goal_id"] == GOAL_A
    assert linked["milestone_id"] == MILESTONE_A
    assert "goal_linked_blocked_explicit_milestone" in caplog.text


def test_blocked_goal_link_updates_job_but_never_goal_or_milestone_state(monkeypatch):
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    conn = _FakeConn(_BLOCKED_GOAL)

    class _Machine:
        async def _pool(self):
            return _FakePool(conn)

    monkeypatch.setattr(gm, "goal_state_machine", _Machine())
    asyncio.run(prs._link_job_to_goal_explicit(
        "runner-test", "AADS", instruction=_BLOCKED_DIRECTIVE,
    ))
    writes = [q for q, _ in conn.executed]
    assert any("UPDATE pipeline_jobs" in q for q in writes)
    assert any("INSERT INTO goal_task_links" in q for q in writes)
    assert not any("UPDATE goals" in q or "UPDATE milestones" in q for q in writes)


@pytest.mark.parametrize("status", ["completed", "cancelled", "archived", "superseded"])
def test_blocked_goal_closed_milestone_is_not_linked(monkeypatch, status):
    result, linked = _run_auto_link(
        monkeypatch, _BLOCKED_GOAL, instruction=_BLOCKED_DIRECTIVE, milestone_status=status,
    )
    assert result is None
    assert linked == {}


def test_blocked_goal_closed_milestone_is_not_linked_even_with_remediation(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _BLOCKED_GOAL,
        instruction=_BLOCKED_DIRECTIVE + "REMEDIATION_PURPOSE: x\n", milestone_status="completed",
    )
    assert result is None
    assert linked == {}


def test_blocked_goal_with_other_goals_milestone_is_not_linked(monkeypatch):
    result, linked = _run_auto_link(
        monkeypatch, _BLOCKED_GOAL, instruction=_BLOCKED_DIRECTIVE, milestone_owned=False,
    )
    assert result is None
    assert linked == {}


def test_blocked_goal_without_milestone_is_not_linked(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        result, linked = _run_auto_link(
            monkeypatch, _BLOCKED_GOAL, instruction=f"GOAL_ID: {GOAL_A}\n",
        )
    assert result is None
    assert linked == {}
    assert "goal_link_rejected_milestone_required" in caplog.text


@pytest.mark.parametrize("status", ["completed", "cancelled", "archived", "paused"])
def test_other_inactive_goals_are_not_linked_even_with_open_milestone(monkeypatch, status):
    goal_row = {**_BLOCKED_GOAL, "status": status}
    result, linked = _run_auto_link(
        monkeypatch, goal_row,
        instruction=_BLOCKED_DIRECTIVE + "REMEDIATION_PURPOSE: x\n",
    )
    assert result is None
    assert linked == {}


def test_cross_project_binding_is_rejected(monkeypatch):
    """GO100 목표에 AADS 작업을 붙이려 하면 연결하지 않는다."""
    goal_row = {"id": GOAL_A, "project": "GO100", "status": "active"}
    result, linked = _run_auto_link(monkeypatch, goal_row, goal_id=GOAL_A)
    assert result is None
    assert linked == {}


def test_completed_goal_binding_is_rejected(monkeypatch):
    goal_row = {"id": GOAL_A, "project": "AADS", "status": "completed"}
    result, linked = _run_auto_link(monkeypatch, goal_row, goal_id=GOAL_A)
    assert result is None
    assert linked == {}


def test_missing_goal_binding_is_rejected(monkeypatch):
    result, linked = _run_auto_link(monkeypatch, None, goal_id=GOAL_A)
    assert result is None
    assert linked == {}


def test_no_explicit_context_never_touches_the_database(monkeypatch):
    """근거가 없으면 목표 조회조차 하지 않고 조용히 건너뛴다."""
    import app.services.goal_manager as gm
    from app.services import pipeline_runner_service as prs

    class _Exploding:
        async def _pool(self):
            raise AssertionError("명시적 근거 없이 목표를 조회하면 안 된다")

    monkeypatch.setattr(gm, "goal_state_machine", _Exploding())
    assert asyncio.run(
        prs._link_job_to_goal_explicit("runner-x", "AADS", instruction="TITLE: 무관한 작업\n")
    ) is None


def test_milestone_not_owned_by_goal_falls_back_for_active_goal(monkeypatch):
    goal_row = {"id": GOAL_A, "tenant_id": "00000000-0000-0000-0000-000000000001", "project": "AADS", "status": "active"}
    result, linked = _run_auto_link(
        monkeypatch, goal_row, goal_id=GOAL_A, milestone_id=MILESTONE_A, milestone_owned=False,
    )
    assert result.goal_id == GOAL_A
    assert linked["goal_id"] == GOAL_A
    assert linked["milestone_id"] is None
    assert result.milestone_id is None


# ─── 제출 API 가 방금 기록한 milestone_id 를 NULL 로 덮어쓰던 결함 ─────────────────
def _submit_like(monkeypatch, goal_row, *, req_goal=None, req_milestone=None, instruction=""):
    """제출 API(create_job) 의 목표 연결 3줄을 그대로 재현하고, pipeline_jobs 에 마지막으로
    기록된 (goal_id, milestone_id) 와 goal_task_links.milestone_id 를 돌려준다."""
    from app.api import pipeline_runner as api
    from app.services import pipeline_runner_service as prs

    goal_row = {**goal_row, "tenant_id": "00000000-0000-0000-0000-000000000001"}
    conn = _FakeConn(goal_row, milestone_owned=True)

    class _FakeMachine:
        async def _pool(self):
            return _FakePool(conn)

    import app.services.goal_manager as gm

    monkeypatch.setattr(gm, "goal_state_machine", _FakeMachine())

    async def _go():
        link = await prs._link_job_to_goal_explicit(
            "runner-test", "AADS", instruction=instruction,
            goal_id=req_goal, milestone_id=req_milestone,
        )
        if link:
            await api._persist_job_goal_context(
                _FakePool(conn), "runner-test", link.goal_id, link.milestone_id,
            )
        return link

    link = asyncio.run(_go())
    job_rows = [a for q, a in conn.executed if "UPDATE pipeline_jobs" in q]
    link_rows = [a for q, a in conn.executed if "INSERT INTO goal_task_links" in q]
    persisted = job_rows[-1] if job_rows else None
    return link, persisted, (link_rows[-1][2] if link_rows else None)


_ACTIVE_GOAL = {"id": GOAL_A, "project": "AADS", "status": "active"}


def test_directive_only_milestone_survives_submit_persist(monkeypatch):
    """지시서 MILESTONE_ID 만 준 제출 — 마지막 UPDATE 가 milestone 을 NULL 로 덮으면 안 된다."""
    instruction = f"GOAL_ID: {GOAL_A}\nMILESTONE_ID: {MILESTONE_A}\n"
    link, persisted, link_milestone = _submit_like(
        monkeypatch, _ACTIVE_GOAL, instruction=instruction,
    )
    assert link.milestone_id == MILESTONE_A
    assert persisted[2] == MILESTONE_A
    assert persisted[2] == link_milestone


def test_api_field_milestone_is_still_used(monkeypatch):
    link, persisted, link_milestone = _submit_like(
        monkeypatch, _ACTIVE_GOAL, req_goal=GOAL_A, req_milestone=MILESTONE_A,
    )
    assert link.milestone_id == MILESTONE_A
    assert persisted[1] == GOAL_A
    assert persisted[2] == MILESTONE_A == link_milestone


def test_goal_only_directive_keeps_goal_and_null_milestone(monkeypatch):
    link, persisted, link_milestone = _submit_like(
        monkeypatch, _ACTIVE_GOAL, instruction=f"GOAL_ID: {GOAL_A}\n",
    )
    assert link.goal_id == GOAL_A
    assert link.milestone_id is None
    assert persisted[1] == GOAL_A
    assert persisted[2] is None
    assert link_milestone is None


def test_persist_goal_context_touches_updated_at():
    from app.api import pipeline_runner as api

    conn = _FakeConn({"id": GOAL_A, "project": "AADS", "status": "active"})
    asyncio.run(api._persist_job_goal_context(_FakePool(conn), "runner-t", GOAL_A, MILESTONE_A))
    query, _ = conn.executed[-1]
    assert "updated_at = NOW()" in query


def test_submit_call_sites_never_persist_request_milestone():
    """호출부가 요청 필드(req.milestone_id)를 persist 에 다시 넘기면 지시서 값이 NULL 로 덮인다."""
    import ast

    src = (ROOT / "app/api/pipeline_runner.py").read_text(encoding="utf-8")
    calls = [
        n for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_persist_job_goal_context"
    ]
    assert len(calls) >= 2
    for call in calls:
        for arg in call.args:
            assert "req.milestone_id" not in ast.get_source_segment(src, arg)


# ─── 재조정 계획 (요구사항 C) ───────────────────────────────────────────────
def _link(**overrides):
    row = {
        "link_id": "11111111-1111-1111-1111-111111111111",
        "goal_id": GOAL_A,
        "milestone_id": MILESTONE_A,
        "task_type": "pipeline_job",
        "task_id": "runner-a16e637f",
        "link_status": "queued",
        "link_state": "active",
        "bind_source": BIND_SOURCE_EXPLICIT_API,
        "superseded_by": None,
        "job_status": "error",
        "job_phase": "terminated",
        "job_project": "AADS",
        "goal_project": "AADS",
        "goal_status": "active",
    }
    row.update(overrides)
    return row


def test_stale_link_after_termination_is_planned_for_repair():
    """runner-a16e637f: terminated 인데 링크가 queued 로 남은 실제 사례."""
    actions = plan_actions([_link()])
    assert summarize(actions) == {"stale": 1}
    assert actions[0]["from_status"] == "queued"
    assert actions[0]["to_status"] == "failed"


def test_orphan_link_is_quarantined_not_deleted():
    actions = plan_actions([_link(job_status=None, job_phase=None, job_project=None)])
    assert actions[0]["kind"] == "orphan"
    assert actions[0]["new_link_state"] == LINK_STATE_ORPHAN
    assert "delete" not in str(actions[0]).lower()


def test_cross_project_link_is_detached_with_evidence():
    actions = plan_actions([_link(job_project="GO100")])
    assert actions[0]["kind"] == "misbound"
    assert actions[0]["new_link_state"] == LINK_STATE_DETACHED
    assert "cross_project" in actions[0]["reason"]


def test_aads_hosted_acct_goal_link_survives_reconciliation():
    row = _link(job_project="AADS", goal_project="ACCT")
    assert all(action["kind"] != "misbound" for action in plan_actions([row]))


def test_aads_hosted_food_goal_link_survives_reconciliation():
    row = _link(job_project="AADS", goal_project="FOOD")
    assert all(action["kind"] != "misbound" for action in plan_actions([row]))


def test_food_reconciliation_does_not_complete_unreleased_aads_job():
    row = _link(job_project="AADS", goal_project="FOOD", job_status="done", job_phase="done",
                link_status="pending")
    assert all(action["kind"] != "stale" for action in plan_actions([row]))


def test_reverse_and_unrelated_food_links_are_still_detached():
    for job_project, goal_project in (("FOOD", "AADS"), ("ACCT", "FOOD"), ("GO100", "FOOD")):
        actions = plan_actions([_link(job_project=job_project, goal_project=goal_project)])
        assert actions[0]["kind"] == "misbound", (job_project, goal_project)


def test_unlisted_cross_project_link_is_still_detached():
    row = _link(job_project="ACCT", goal_project="AADS")
    actions = plan_actions([row])
    assert actions[0]["kind"] == "misbound"


def test_legacy_auto_links_are_reported_but_not_detached_by_default():
    """프로젝트만 보고 붙었다는 사실만으로 자동 분리하지 않는다 (데이터 훼손 방지)."""
    actions = plan_actions([_link(bind_source="legacy_auto_project")])
    kinds = summarize(actions)
    assert kinds["legacy_unverified"] == 1
    assert "legacy_detach" not in kinds
    legacy = [a for a in actions if a["kind"] == "legacy_unverified"][0]
    assert legacy["report_only"] is True


def test_legacy_links_detach_only_when_operator_opts_in():
    actions = plan_actions([_link(bind_source="legacy_auto_project")], detach_legacy=True)
    assert summarize(actions) == {"legacy_detach": 1}
    assert actions[0]["new_link_state"] == LINK_STATE_DETACHED


def test_already_detached_or_orphan_links_are_left_alone():
    """멱등성: 이미 처리된 행은 두 번째 실행에서 계획에 잡히지 않는다."""
    assert plan_actions([_link(link_state="detached")]) == []
    assert plan_actions([_link(link_state="orphan")]) == []


def test_correct_link_produces_no_action():
    assert plan_actions([_link(link_status="failed")]) == []
    assert plan_actions([_link(
        link_status="completed",
        job_status="done",
        job_phase="done",
        release_deploy_run_id=42,
    )]) == []


def test_reconciliation_plan_is_idempotent_for_the_repaired_state():
    """1회차 계획을 적용한 뒤의 행으로 다시 계획하면 아무 조치도 남지 않는다."""
    row = _link()
    first = plan_actions([row])
    assert len(first) == 1
    row["link_status"] = first[0]["to_status"]
    assert plan_actions([row]) == []


def test_stale_block_recovers_to_in_progress_after_quarantine():
    assert stale_block_recovery_status(
        milestone_status="blocked",
        goal_status="active",
        is_next_open=True,
        has_failed_links=False,
    ) == "in_progress"


def test_stale_block_recovers_later_milestone_to_pending():
    assert stale_block_recovery_status(
        milestone_status="blocked",
        goal_status="blocked",
        is_next_open=False,
        has_failed_links=False,
    ) == "pending"


@pytest.mark.parametrize("goal_status", ["paused", "completed", "cancelled"])
def test_stale_block_does_not_reactivate_paused_or_terminal_goal(goal_status):
    assert stale_block_recovery_status(
        milestone_status="blocked",
        goal_status=goal_status,
        is_next_open=True,
        has_failed_links=False,
    ) is None


def test_stale_block_remains_when_effective_failure_exists():
    assert stale_block_recovery_status(
        milestone_status="blocked",
        goal_status="active",
        is_next_open=True,
        has_failed_links=True,
    ) is None


def test_stale_block_recovery_persists_milestone_and_goal_state():
    class _RecoveryConn:
        def __init__(self):
            self.executed = []

        def transaction(self):
            return _FakeConn().transaction()

        async def fetchrow(self, query, *args):
            if "FOR UPDATE" in query:  # 감사용 old_status 조회
                return {"status": "blocked", "tenant_id": None}
            return {
                "goal_id": GOAL_A,
                "milestone_status": "blocked",
                "goal_status": "blocked",
                "is_next_open": True,
            }

        async def execute(self, query, *args):
            self.executed.append((query, args))

    conn = _RecoveryConn()
    result = asyncio.run(
        GoalStateMachine()._recover_stale_milestone_block(
            conn,
            MILESTONE_A,
            has_failed_links=False,
        )
    )

    assert result == "in_progress"
    assert len(conn.executed) == 3
    assert "UPDATE milestones" in conn.executed[0][0]
    assert conn.executed[0][1] == (MILESTONE_A, "in_progress")
    assert "set_config" in conn.executed[1][0]
    assert conn.executed[1][1][0] == "milestone_unblock"
    assert "UPDATE goals" in conn.executed[2][0]


def test_one_action_per_link_no_duplicate_plans():
    rows = [_link(), _link(link_id="22222222-2222-2222-2222-222222222222")]
    actions = plan_actions(rows)
    assert len(actions) == len({a["link_id"] for a in actions}) == 2


# ─── 승계/재시도 의미론 (요구사항 D) ────────────────────────────────────────
def test_superseded_failures_are_excluded_from_milestone_evaluation():
    source = (ROOT / "app" / "services" / "goal_manager.py").read_text(encoding="utf-8")

    # 승계 판정은 완료 판정보다 **먼저** 돌아야 한다.
    body = source.split("async def check_milestone_completion", 1)[1]
    assert "_mark_superseded_failures" in body.split("links = await conn.fetch", 1)[0]
    assert "superseded_link_predicate" in body

    # 승계 근거는 "같은 instruction_hash 로 나중에 성공한 작업" 하나뿐이다.
    supersede = source.split("async def _mark_superseded_failures", 1)[1].split(
        "\n    async def ", 1
    )[0]
    assert "instruction_hash = failed_job.instruction_hash" in supersede
    assert "r.created_at > failed_job.created_at" in supersede
    assert "l.status = 'failed'" in supersede
    # 승계되지 않은 실패는 그대로 남아 마일스톤을 막는다.
    assert "l.superseded_by IS NULL" in supersede


def test_unsuperseded_failure_still_blocks_the_milestone():
    source = (ROOT / "app" / "services" / "goal_manager.py").read_text(encoding="utf-8")
    body = source.split("async def update_task_status_with_phase", 1)[1].split(
        "\n    async def ", 1
    )[0]
    assert "status = 'blocked'" in body
    # 승계된 경우에만 blocked 를 건너뛴다.
    assert "superseded_by IS NOT NULL" in body


def test_existing_goal_and_runner_call_signatures_are_preserved():
    """기존 호출자가 쓰는 공개/공용 함수 시그니처를 변경하지 않는다."""
    goal_source = (ROOT / "app" / "services" / "goal_manager.py").read_text(encoding="utf-8")
    runner_source = (
        ROOT / "app" / "services" / "pipeline_runner_service.py"
    ).read_text(encoding="utf-8")
    api_source = (ROOT / "app" / "api" / "pipeline_runner.py").read_text(encoding="utf-8")

    assert "async def update_task_status(self, task_type: str, task_id: str, status: str)" in goal_source
    assert "def _normalize_task_status(self, status: str)" in goal_source
    assert 'async def _update_linked_goal_state(job_id: str, status: str = "done")' in runner_source
    assert "async def _auto_link_job_to_goal(job_id: str, project: str)" in runner_source
    assert "async def cascade_cleanup_orphans(conn, failed_job_id: str) -> int" in api_source


# ─── 종료 전파 배선 (요구사항 A/E) ─────────────────────────────────────────
def test_every_out_of_band_terminal_write_reconciles_goal_links():
    source = (ROOT / "app" / "services" / "pipeline_runner_service.py").read_text(encoding="utf-8")

    assert "async def _reconcile_job_goal_links" in source
    # 복구 스윕 / 폴링 재개 / watchdog / 강제취소 / 결과수거 경로 전부.
    assert source.count("await _reconcile_job_goal_links(") >= 8
    # 정규화는 goal_binding 단일 출처를 쓴다.
    assert "is_terminal_job_state," in source
    assert "parse_goal_binding," in source
    # 종료가 아닌 상태는 목표 그래프를 건드리지 않는다.
    assert "if not is_terminal_job_state(row[\"status\"], row[\"phase\"]):" in source


def test_terminate_task_propagates_to_goal_links():
    source = (ROOT / "app" / "services" / "tool_executor.py").read_text(encoding="utf-8")
    body = source.split("async def _terminate_task", 1)[1].split("\n    async def ", 1)[0]
    assert "_reconcile_job_goal_links" in body


def test_notify_endpoint_propagates_all_terminal_states_not_only_done():
    source = (ROOT / "app" / "api" / "pipeline_runner.py").read_text(encoding="utf-8")

    # 회귀 방지: 예전에는 done 일 때만 목표를 갱신했다.
    assert 'await _update_linked_goal_state_with_phase(job_id, status, row["phase"])' in source
    assert 'if status == "done":\n            try:\n                from app.services.pipeline_runner_service import _update_linked_goal_state' not in source
    # cascade 로 취소된 의존 작업들도 반영한다.
    assert "for orphan_job_id in orphaned_job_ids:" in source


def test_submit_api_stays_backwards_compatible_with_optional_goal_fields():
    source = (ROOT / "app" / "api" / "pipeline_runner.py").read_text(encoding="utf-8")

    # 새 필드는 선택이고 기본값이 빈 문자열이라 기존 클라이언트가 그대로 동작한다.
    assert 'goal_id: str = Field("",' in source
    assert 'milestone_id: str = Field("",' in source
    # 프로젝트만 보고 첫 active 목표를 고르던 쿼리는 사라져야 한다.
    runner = (ROOT / "app" / "services" / "pipeline_runner_service.py").read_text(encoding="utf-8")
    assert "WHERE project = $1 AND status = 'active' ORDER BY created_at LIMIT 1" not in runner


def test_no_premature_auto_advance_criteria_change():
    """다음 마일스톤/목표 개시 기준은 그대로여야 한다 (완료 판정 통과 시에만)."""
    source = (ROOT / "app" / "services" / "goal_manager.py").read_text(encoding="utf-8")

    advance = source.split("async def _advance_after_milestone", 1)[1].split(
        "\n    async def ", 1
    )[0]
    assert "sequence_order > $2 AND status = 'pending'" in advance
    assert "next_ms[\"auto_advance\"]" in advance

    progress = source.split("async def _update_goal_progress", 1)[1].split("\n    async def ", 1)[0]
    assert "if total > 0 and total == completed:" in progress
    assert "WHERE project = $1 AND status = 'draft'" in progress


# ─── 마이그레이션 (요구사항 G) ──────────────────────────────────────────────
def test_migration_is_idempotent_and_never_deletes_rows():
    sql = (ROOT / "migrations" / "166_goal_link_binding_provenance.sql").read_text(encoding="utf-8")

    for column in (
        "bind_source", "link_state", "superseded_by", "superseded_at",
        "detach_reason", "last_job_status", "reconciled_at",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql

    assert "ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS goal_id UUID" in sql
    assert "ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS milestone_id UUID" in sql
    assert sql.count("CREATE INDEX IF NOT EXISTS") >= 3

    # 행을 지우지 않는다 — 회수는 link_state 로만 표현한다.
    assert "DELETE FROM" not in sql.upper()
    assert "DROP TABLE" not in sql.upper()
    assert "TRUNCATE" not in sql.upper()

    # 재실행해도 기존 bind_source 를 덮어쓰지 않는다.
    assert "WHERE bind_source IS NULL" in sql


def test_goal_manager_tolerates_pre_migration_schema():
    """migration 166 이전 이미지에서도 죽지 않아야 한다 (블루/그린 과도기)."""
    source = (ROOT / "app" / "services" / "goal_manager.py").read_text(encoding="utf-8")
    assert "async def link_optional_columns" in source
    assert "information_schema.columns" in source
    assert "if \"link_state\" not in columns:" in source
