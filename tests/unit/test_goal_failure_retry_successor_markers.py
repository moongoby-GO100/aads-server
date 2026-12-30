"""find_valid_successor: RETRY_OF_LINK·AUTO_REWORK_OF·REWORK_OF·SUPERSEDES 후속을 승계로 인정한다."""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from app.services.goal_failure_retry import (
    find_lineage_successor,
    find_valid_successor,
    parse_supersede_markers,
)

FAILED = "runner-4e3bab4f"
TENANT = "00000000-0000-0000-0000-000000000001"
MILESTONE = "76b1c939-05d2-4d15-a20b-42beb3b8157d"


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, _query, milestone_id, *_args):
        return [row for row in self.rows if row.get("milestone_id", milestone_id) == milestone_id]


def _row(job_id, instruction, status="running", phase="running", milestone_id=MILESTONE):
    return {"job_id": job_id, "status": status, "phase": phase, "project": "AADS",
            "instruction": instruction, "milestone_id": milestone_id}


def _find(*rows):
    return asyncio.run(find_valid_successor(_Conn(list(rows)), TENANT, MILESTONE, FAILED))


def test_auto_rework_of_running_successor_is_active():
    row = _row("runner-27e0fe43", f"AUTO_REWORK_OF: {FAILED}\nAUTO_REWORK_ROUND: 1/2\n본문")
    assert _find(row) == {"job_id": "runner-27e0fe43", "kind": "active"}


def test_rework_of_uses_first_id_and_ignores_parenthetical_id():
    instruction = f"REWORK_OF: {FAILED} (주석 runner-bbbbbbbb)\n본문"
    row = _row("runner-27e0fe43", instruction)
    assert _find(row) == {"job_id": "runner-27e0fe43", "kind": "active"}
    assert parse_supersede_markers(instruction) == [(FAILED, "rework_of")]


def test_auto_rework_of_is_not_double_parsed_as_rework_of():
    instruction = f"AUTO_REWORK_OF: {FAILED}\n본문"
    assert parse_supersede_markers(instruction) == [(FAILED, "auto_rework_of")]


def test_rework_of_mention_in_body_is_ignored():
    row = _row("runner-27e0fe43", f"작업 설명에서 REWORK_OF: {FAILED} 언급")
    assert _find(row) is None


def test_rework_of_from_different_milestone_is_not_successor():
    row = _row("runner-27e0fe43", f"REWORK_OF: {FAILED}", milestone_id="another-milestone")
    assert _find(row) is None


def test_supersedes_multiple_ids_active():
    row = _row("runner-27e0fe43", f"SUPERSEDES: runner-aaaaaaaa, {FAILED}\n본문")
    assert _find(row) == {"job_id": "runner-27e0fe43", "kind": "active"}


def test_supersedes_id_only_inside_parenthetical_is_not_successor():
    row = _row("runner-27e0fe43", f"SUPERSEDES: runner-aaaaaaaa (참고: {FAILED} 와 유사)\n본문")
    assert _find(row) is None


def test_auto_rework_of_other_job_with_body_mention_is_not_successor():
    row = _row("runner-27e0fe43", f"AUTO_REWORK_OF: runner-bbbbbbbb\n본문에서 {FAILED} 를 언급")
    assert _find(row) is None


def test_retry_of_link_active_regression():
    row = _row("runner-11111111", f"RETRY_OF_LINK: {FAILED}\n본문")
    assert _find(row) == {"job_id": "runner-11111111", "kind": "active"}


def test_retry_of_link_completed_regression():
    row = _row("runner-11111111", f"RETRY_OF_LINK: {FAILED}\n본문", status="done", phase="release_certified")
    assert _find(row) == {"job_id": "runner-11111111", "kind": "completed"}


def test_release_gate_withheld_done_is_still_active():
    row = _row("runner-11111111", f"AUTO_REWORK_OF: {FAILED}", status="done", phase="done")
    assert _find(row) == {"job_id": "runner-11111111", "kind": "active"}


def test_retry_of_link_failed_successor_is_invalid_regression():
    row = _row("runner-11111111", f"RETRY_OF_LINK: {FAILED}\n본문", status="error", phase="failed")
    assert _find(row) is None


def test_auto_rework_failed_successor_is_invalid():
    row = _row("runner-27e0fe43", f"AUTO_REWORK_OF: {FAILED}", status="error", phase="failed")
    assert _find(row) is None


def test_active_wins_over_completed():
    done = _row("runner-22222222", f"RETRY_OF_LINK: {FAILED}", status="done", phase="release_certified")
    active = _row("runner-27e0fe43", f"AUTO_REWORK_OF: {FAILED}")
    assert _find(done, active) == {"job_id": "runner-27e0fe43", "kind": "active"}


class _LineageConn:
    """메모리 DB에서 실제 JOIN과 조상 조회를 실행한다. UUID 캐스트와 위치 인자만 변환한다."""

    def __init__(self, db):
        self.db = db
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE pipeline_jobs (job_id, tenant_id, instruction, status, phase, project, created_at);
            CREATE TABLE goal_task_links (task_id, tenant_id, milestone_id, task_type, link_state);
        """)

    def add(self, job_id, parent, *, status="queued", phase="queued", tenant=TENANT,
            milestone=MILESTONE, link_state="active", task_type="pipeline_job", linked=True):
        self.db.execute(
            "INSERT INTO pipeline_jobs VALUES (?, ?, ?, ?, ?, 'AADS', ?)",
            (job_id, tenant, f"RETRY_OF_LINK: {parent}", status, phase, job_id),
        )
        if linked:
            self.db.execute(
                "INSERT INTO goal_task_links VALUES (?, ?, ?, ?, ?)",
                (job_id, tenant, milestone, task_type, link_state),
            )

    async def fetch(self, query, *args):
        sql = query.replace("::uuid", "")
        return self.db.execute(sql, {"1": args[0], "2": args[1]}).fetchall()

    async def fetchrow(self, query, *args):
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    def find(self):
        return asyncio.run(find_lineage_successor(self, TENANT, MILESTONE, FAILED))


@pytest.fixture
def lineage_conn():
    db = sqlite3.connect(":memory:")
    try:
        yield _LineageConn(db)
    finally:
        db.close()


@pytest.mark.parametrize("kwargs", [
    {"linked": False}, {"link_state": "detached"}, {"link_state": "orphan"},
    {"tenant": "other"}, {"milestone": "other"}, {"task_type": "session"},
    {"status": "failed"}, {"status": "cancelled"}, {"status": "rejected"},
    {"status": "rejected_done"}, {"phase": "review_failed"},
])
def test_lineage_excludes_ineligible_successors(lineage_conn, kwargs):
    lineage_conn.add("runner-11111111", FAILED, **kwargs)
    assert lineage_conn.find() is None


def test_lineage_rejects_cross_tenant_job_and_ancestor(lineage_conn):
    conn = lineage_conn
    conn.add("runner-11111111", FAILED, tenant="other", linked=False)
    conn.add("runner-22222222", "runner-11111111")
    conn.db.execute("INSERT INTO goal_task_links VALUES (?, ?, ?, 'pipeline_job', 'active')",
                    ("runner-11111111", TENANT, MILESTONE))
    assert conn.find() is None


def test_lineage_active_precedes_completed_including_withheld_release(lineage_conn):
    conn = lineage_conn
    conn.add("runner-22222222", FAILED, status="done", phase="release_certified")
    assert conn.find() == {"job_id": "runner-22222222", "kind": "completed"}
    conn.add("runner-11111111", FAILED, status="done", phase="done")
    assert conn.find() == {"job_id": "runner-11111111", "kind": "active"}


@pytest.mark.parametrize("depth,expected", [(5, "active"), (6, None)])
def test_lineage_counts_direct_marker_as_first_hop(lineage_conn, depth, expected):
    parent = FAILED
    for i in range(depth):
        job_id = f"runner-{i:08x}"
        lineage_conn.add(job_id, parent, status="queued" if i == depth - 1 else "failed")
        parent = job_id
    result = lineage_conn.find()
    assert (result["kind"] if result else None) == expected


def test_lineage_ignores_unrelated_and_cyclic_chains(lineage_conn):
    conn = lineage_conn
    conn.add("runner-11111111", "runner-22222222")
    conn.add("runner-22222222", "runner-11111111", status="failed")
    conn.add("runner-33333333", "runner-44444444")
    conn.add(FAILED, FAILED)
    assert conn.find() is None


def test_lineage_rejects_cycle_back_to_candidate(lineage_conn):
    conn = lineage_conn
    conn.add("runner-11111111", FAILED)
    conn.add(FAILED, "runner-11111111", status="failed")
    assert conn.find() is None
