"""Regression tests for paused goals in patrol, submission and queue claim."""

import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import db_pool
from app.services import goal_submit_gate as gate
from app.services import stuck_work_patrol as patrol

GOAL = "11111111-1111-4111-8111-111111111111"
MILESTONE = "22222222-2222-4222-8222-222222222222"
TENANT = "33333333-3333-4333-8333-333333333333"
PAUSED_AT = datetime(2026, 12, 21, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("query, predicate", [
    (patrol._MILESTONES, "AND g.paused_at IS NULL"),
    (patrol._DOCUMENTS, "AND (g.id IS NULL OR g.paused_at IS NULL)"),
    (patrol._RUNNER_JOBS, "AND (g.id IS NULL OR g.paused_at IS NULL)"),
    (patrol._DEPLOYS, "WHERE (g.id IS NULL OR g.paused_at IS NULL)"),
])
def test_patrol_filters_paused_goals(query, predicate):
    assert predicate in query


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_at, reason, declare_goal", [
    (PAUSED_AT, "운영 점검 중", True),
    (PAUSED_AT, None, True),
    (PAUSED_AT, "운영 점검 중", False),
    (None, None, True),
])
async def test_submit_goal_pair_checks_goal_pause(monkeypatch, paused_at, reason, declare_goal):
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value={
        "milestone_id": MILESTONE, "goal_id": GOAL, "goal_status": "active",
        "paused_at": paused_at, "paused_reason": reason,
    }))

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=acquire))
    instruction = f"MILESTONE_ID: {MILESTONE}\n"
    if declare_goal:
        instruction = f"GOAL_ID: {GOAL}\n{instruction}"

    verdict = await gate.evaluate_submit_goal_pair(
        instruction=instruction, goal_id=None, milestone_id=None, tenant_id=TENANT,
        session_id=None, project="AADS",
    )

    conn.fetchrow.assert_awaited_once()
    query, *params = conn.fetchrow.await_args.args
    assert params == [MILESTONE, TENANT]
    assert "JOIN goals g ON g.id = m.goal_id AND g.tenant_id = m.tenant_id" in query
    assert "g.paused_at, g.paused_reason, g.status AS goal_status" in query
    if paused_at is None:
        assert verdict.allowed
        assert (verdict.goal_id, verdict.milestone_id) == (GOAL, MILESTONE)
    else:
        assert not verdict.allowed
        assert (verdict.code, verdict.status_code) == ("goal_paused", 422)
        assert "일시정지" in verdict.message
        if reason:
            assert reason in verdict.message
        else:
            assert "일시정지 사유" not in verdict.message


@pytest.mark.asyncio
async def test_promote_next_queued_skips_paused_goals_before_limited_selection(monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-only")
    from app.api.pipeline_runner import promote_next_queued

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE goals (id, tenant_id, paused_at);
            CREATE TABLE milestones (id, tenant_id, goal_id);
            CREATE TABLE goal_task_links (tenant_id, goal_id, task_type, task_id, link_state);
            CREATE TABLE pipeline_jobs (job_id, tenant_id, goal_id, milestone_id, project, status,
                                        depends_on, parallel_group, logs, instruction, priority, created_at);
            INSERT INTO goals VALUES ('paused', 'tenant', '2026-12-21'), ('active', 'tenant', NULL),
                                     ('foreign', 'other', '2026-12-21');
            INSERT INTO milestones VALUES ('paused-ms', 'tenant', 'paused'),
                                          ('active-ms', 'tenant', 'active'),
                                          ('foreign-ms', 'other', 'paused');
            INSERT INTO goal_task_links VALUES
                ('tenant', 'paused', 'pipeline_job', 'detached', 'detached'),
                ('other', 'paused', 'pipeline_job', 'foreign-link', 'active'),
                ('tenant', 'paused', 'chat_session', 'other-task-type', 'active');
        """)
        job_insert = """
            INSERT INTO pipeline_jobs VALUES (?, 'tenant', ?, ?, 'AADS', 'queued',
                                              NULL, NULL, '[]', '', ?, ?)
        """
        for i in range(4):
            db.executemany(job_insert, [
                (f"direct-{i}", "paused", "active-ms", 10, i),
                (f"milestone-{i}", "active", "paused-ms", 10, i),
                (f"link-{i}", "active", None, 10, i),
            ])
            db.execute("INSERT INTO goal_task_links VALUES ('tenant', 'paused', 'pipeline_job', ?, 'active')",
                       (f"link-{i}",))
        candidates = [
            ("active-job", "active", "active-ms"), ("unlinked", None, None),
            ("foreign-goal", "foreign", None), ("foreign-milestone", None, "foreign-ms"),
            ("foreign-link", None, None), ("detached", None, None), ("other-task-type", None, None),
        ]
        db.executemany(job_insert, [(*candidate, 0, i) for i, candidate in enumerate(candidates)])

        async def fetch(query, project):
            # Neutralize the PostgreSQL-only sort expressions. All fixtures have empty logs and instructions.
            query = re.sub(r"instruction ~\* '[^']+'|logs @> '[^']+'::jsonb", "0", query)
            return db.execute(query, {"1": project}).fetchall()

        conn = SimpleNamespace(fetch=fetch)
        for job_id, _, _ in candidates:
            assert await promote_next_queued(conn, "AADS") == job_id
            db.execute("UPDATE pipeline_jobs SET status = 'running' WHERE job_id = ?", (job_id,))
        assert await promote_next_queued(conn, "AADS") is None


def test_shell_claim_filters_paused_goals_in_both_branches():
    source = (ROOT / "scripts" / "pipeline-runner.sh").read_text()
    claim = source.split("\n_claim_queued_job() {\n", 1)[1].split("\n}\n", 1)[0]
    candidates = claim.split("SELECT p.job_id FROM pipeline_jobs p")[1:]
    assert len(candidates) == 2
    guard = (
        "AND NOT EXISTS ( SELECT 1 FROM goals g "
        "WHERE g.paused_at IS NOT NULL AND g.tenant_id = p.tenant_id "
        "AND (g.id = p.goal_id OR g.id IN ( SELECT m.goal_id FROM milestones m "
        "WHERE m.id = p.milestone_id AND m.tenant_id = p.tenant_id ) "
        "OR g.id IN ( SELECT l.goal_id FROM goal_task_links l WHERE l.task_type = 'pipeline_job' "
        "AND l.task_id = p.job_id AND l.tenant_id = p.tenant_id AND l.link_state = 'active' )))"
    )
    for candidate in candidates:
        where = candidate.split("ORDER BY", 1)[0]
        assert guard in " ".join(where.split())
