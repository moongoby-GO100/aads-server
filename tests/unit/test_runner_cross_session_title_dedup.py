"""러너 제출 시 다른 세션의 같은 제목 진행 중 작업 차단 (R3).

(AADS-RUNNER-CROSS-SESSION-TITLE-DEDUP-20261203)

R1 반려 사유 재현: 후보 조회가 제목 비교 전에 LIMIT 200 을 걸어, 다른 제목의 활성 작업이
앞쪽 200개를 채우면 201번째의 같은 제목 작업을 놓쳤다. 이 파일의 FakeConn 은 SQL 의 LIMIT 을
**실제로 적용**하고(R1 의 FakeConn 은 적용하지 않아 누락을 못 잡았다), SQL 문자열에 LIMIT 가
없다는 불변식도 따로 검사한다.

R2 반려 사유 재현(R3 수정): 배치가 항목 순서대로 제목 잠금을 잡아 [X,Y] 와 [Y,X] 가 교착했고, 잠금 실패를
삼켜 피해 트랜잭션이 중복 검사 없이 커밋됐다. FakeConn 은 모든 잠금·조회·삽입을 순서대로(`events`) 기록하고
트랜잭션 깊이(바깥=1, SAVEPOINT=2)를 함께 남겨, "잠금은 항목 루프 전에 정렬 순서로 한 번씩, SAVEPOINT 밖에서"
와 "잠금이 실패하면 삽입이 하나도 없다" 를 직접 검사한다.

알려진 한계: 실제 DB 연결 두 개로 교착·직렬화를 재현하는 시험은 이 파일의 범위 밖이다. 여기서는 호출 순서·
깊이·실패 처리만 검증한다.
"""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from asyncpg import exceptions as pg_exc
from fastapi import HTTPException
from structlog.testing import capture_logs

from app.services import runner_title_dedup as rtd

_ACTIVE = ("queued", "claimed", "running", "awaiting_approval", "approved", "deploying", "rolling_back")
_TENANT = "00000000-0000-4000-8000-000000000001"
_SESSION_A = "aaaaaaaa-1111-4222-8333-444444444444"
_SESSION_B = "bbbbbbbb-1111-4222-8333-444444444444"
_TITLE = "[P1/S] 러너 제출 시 같은 제목 차단"
_CTX = {"tenant": {"id": _TENANT}, "user": {"user_id": "u1"}}

_STATUS_RANK = {s: i for i, s in enumerate(
    ("running", "claimed", "awaiting_approval", "approved", "deploying", "rolling_back", "queued"))}


def _instruction(title: Optional[str] = _TITLE, extra: str = "") -> str:
    head = f"TASK_ID: T-1\nTITLE: {title}\n" if title is not None else "TASK_ID: T-1\n"
    return head + "PRIORITY: P1\n" + extra + "본문\n"


def _job(job_id: str, *, title: Optional[str] = _TITLE, session: Optional[str] = _SESSION_A,
         status: str = "running", phase: str = "running", project: str = "AADS",
         tenant: str = _TENANT, session_title: str = "A 세션") -> dict[str, Any]:
    return {
        "job_id": job_id, "project": project, "tenant_id": tenant, "status": status, "phase": phase,
        "chat_session_id": session, "instruction": _instruction(title), "session_title": session_title,
    }


class FakeConn:
    """후보 SQL(CANDIDATE_SQL)의 의미를 흉내 낸다 — 프로젝트·테넌트·상태·다른 세션·TITLE 추출·정렬·LIMIT."""

    def __init__(self, jobs: list[dict[str, Any]], *, fetch_exc: Optional[Exception] = None,
                 lock_exc: Optional[Exception] = None, lock_exc_at: Optional[int] = None):
        self.jobs = jobs
        self.fetch_exc = fetch_exc
        self.lock_exc = lock_exc
        self.lock_exc_at = lock_exc_at  # None 이면 모든 잠금 호출이 실패, 정수면 그 번째(0부터) 호출만 실패
        self.calls: list[tuple[str, str, tuple]] = []
        self.savepoints = {"entered": 0, "exited_with_error": 0}
        self.depth = 0  # 트랜잭션 깊이 — 바깥 트랜잭션 1, SAVEPOINT 2
        self.events: list[tuple] = []  # ("lock", id, depth) / ("fetch", depth) / ("insert",) / ("hash_lock",)

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(s):
                conn.savepoints["entered"] += 1
                conn.depth += 1

            async def __aexit__(s, exc_type, exc, tb):
                conn.depth -= 1
                if exc_type is not None:
                    conn.savepoints["exited_with_error"] += 1
                return False

        return _Tx()

    def lock_ids(self) -> list[int]:
        return [e[1] for e in self.events if e[0] == "lock"]

    async def execute(self, sql: str, *args: Any):
        self.calls.append(("execute", sql, args))
        if "pg_advisory_xact_lock" in sql:
            index = len(self.lock_ids())
            self.events.append(("lock", args[0], self.depth))
            if self.lock_exc and (self.lock_exc_at is None or self.lock_exc_at == index):
                raise self.lock_exc
        elif "INSERT INTO pipeline_jobs" in sql:
            self.events.append(("insert",))
        return None

    async def fetch(self, sql: str, *args: Any):
        self.calls.append(("fetch", sql, args))
        self.events.append(("fetch", self.depth))
        if self.fetch_exc:
            raise self.fetch_exc
        project, tenant, statuses, session = args
        rows = []
        for order, job in enumerate(self.jobs):
            if job["project"] != project or job["tenant_id"] != tenant or job["status"] not in statuses:
                continue
            if not job["chat_session_id"] or job["chat_session_id"].lower() == session.lower():
                continue
            if "TITLE:" not in job["instruction"]:
                continue
            match = re.search(r"^[ \t]*TITLE:[ \t]*([^\n]+)", job["instruction"], re.M)
            rows.append((
                _STATUS_RANK.get(job["status"], 7), order,
                {"job_id": job["job_id"], "status": job["status"], "phase": job["phase"],
                 "session_id": job["chat_session_id"], "title": match.group(1) if match else None,
                 "session_title": job["session_title"]},
            ))
        rows.sort(key=lambda r: (r[0], r[1]))
        out = [r[2] for r in rows]
        limit = re.search(r"\bLIMIT\s+(\d+)", sql, re.I)  # SQL 의 LIMIT 을 실제로 적용한다
        return out[: int(limit.group(1))] if limit else out

    def queries(self, kind: str) -> list[tuple[str, str, tuple]]:
        return [c for c in self.calls if c[0] == kind]


def _find(conn: FakeConn, instruction: str, *, session: str = _SESSION_B, project: str = "AADS"):
    return asyncio.run(rtd.find_cross_session_title_conflict(
        conn, project=project, tenant_id=_TENANT, session_id=session,
        instruction=instruction, active_statuses=_ACTIVE,
    ))


def _acquire(conn: FakeConn, *instructions: str, project: str = "AADS"):
    return asyncio.run(rtd.acquire_title_locks(
        conn, project=project, tenant_id=_TENANT, instructions=list(instructions),
    ))


def _lid(title: str, project: str = "AADS") -> int:
    return rtd.title_lock_id(_TENANT, project, rtd.normalize_title(title))


@pytest.fixture(autouse=True)
def _switch_unset(monkeypatch):
    monkeypatch.delenv(rtd.SWITCH_ENV, raising=False)


# ── 제목 정규화 · 추출 ───────────────────────────────────────────────


def test_normalize_title_applies_nfkc_space_collapse_strip_casefold():
    assert rtd.normalize_title("  ＡＢＣ   Def\t가나  ") == "abc def 가나"
    assert rtd.normalize_title("Straße") == rtd.normalize_title("STRASSE")
    assert rtd.normalize_title(None) == ""


def test_normalize_title_keeps_rework_markers():
    assert rtd.normalize_title("작업 R2") != rtd.normalize_title("작업")
    assert rtd.normalize_title("작업 R2") != rtd.normalize_title("작업 R3")
    assert rtd.normalize_title("작업  r2") == rtd.normalize_title("작업 R2")


def test_extract_title_reads_first_title_line_only():
    assert rtd.extract_title("TASK_ID: X\nTITLE: 첫째\nTITLE: 둘째\n") == "첫째"
    assert rtd.extract_title("  TITLE:   들여쓴 제목 \r\n나머지") == "들여쓴 제목"
    assert rtd.extract_title("본문만 있음") == ""
    assert rtd.extract_title(None) == ""
    # 빈 TITLE 이 다음 줄을 제목으로 삼키지 않는다
    assert rtd.extract_title("TITLE:\nPRIORITY: P1\n") == ""


def test_takeover_job_ids_accepts_multiple_lines_and_separators():
    text = "TAKEOVER_OF: runner-aaaa1111\nTAKEOVER_OF: runner-bbbb2222, runner-cccc3333\n"
    assert rtd.takeover_job_ids(text) == {"runner-aaaa1111", "runner-bbbb2222", "runner-cccc3333"}
    assert rtd.takeover_job_ids("TAKEOVER_OF: 아무거나") == set()
    assert rtd.takeover_job_ids("") == set()


# ── 스위치 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value,expected", [
    (None, True), ("", True), ("1", True), ("true", True), ("on", True),
    ("0", False), ("false", False), ("OFF", False), (" no ", False),
])
def test_switch_default_on_and_off_values(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv(rtd.SWITCH_ENV, value)
    assert rtd.enabled() is expected


def test_switch_is_read_on_every_call(monkeypatch):
    conn = FakeConn([_job("runner-other1")])
    assert _find(conn, _instruction())
    monkeypatch.setenv(rtd.SWITCH_ENV, "off")
    assert _find(conn, _instruction()) is None
    monkeypatch.setenv(rtd.SWITCH_ENV, "1")
    assert _find(conn, _instruction())


def test_switch_off_issues_no_queries(monkeypatch):
    monkeypatch.setenv(rtd.SWITCH_ENV, "0")
    conn = FakeConn([_job("runner-other1")])
    assert _find(conn, _instruction()) is None
    assert _acquire(conn, _instruction()) == []  # 스위치가 꺼지면 잠금도 잡지 않는다
    assert conn.calls == []


# ── 판정 ───────────────────────────────────────────────────────────


def test_blocks_same_title_from_other_session():
    conn = FakeConn([_job("runner-other1", status="queued", phase="queued", session_title="상대 세션")])
    hit = _find(conn, _instruction())
    assert hit == {
        "job_id": "runner-other1", "status": "queued", "phase": "queued",
        "session_id": _SESSION_A, "session_title": "상대 세션", "title": _TITLE,
    }


def test_title_match_is_normalized_not_literal():
    conn = FakeConn([_job("runner-other1", title="[P1/S]  러너 제출 시 같은 제목 차단  ")])
    assert _find(conn, _instruction("[p1/s] 러너 제출 시 같은  제목 차단"))["job_id"] == "runner-other1"


def test_rework_title_is_not_blocked_by_original():
    conn = FakeConn([_job("runner-other1", title=f"{_TITLE} R1")])
    assert _find(conn, _instruction(f"{_TITLE} R2")) is None


def test_other_title_is_not_blocked():
    conn = FakeConn([_job("runner-other1", title="전혀 다른 작업")])
    assert _find(conn, _instruction()) is None


def test_same_session_is_never_blocked():
    conn = FakeConn([_job("runner-mine", session=_SESSION_B)])
    assert _find(conn, _instruction(), session=_SESSION_B) is None
    assert _find(conn, _instruction(), session=_SESSION_B.upper()) is None


def test_jobs_without_session_are_not_cross_session():
    conn = FakeConn([_job("runner-nosess", session=None)])
    assert _find(conn, _instruction()) is None


@pytest.mark.parametrize("status", ["done", "error", "cancelled", "rejected_done", "dedup_blocked", "review_hold"])
def test_inactive_status_does_not_block(status):
    conn = FakeConn([_job("runner-old", status=status)])
    assert _find(conn, _instruction()) is None


def test_other_project_and_other_tenant_do_not_block():
    conn = FakeConn([_job("runner-p", project="KIS"), _job("runner-t", tenant="00000000-0000-4000-8000-000000000002")])
    assert _find(conn, _instruction()) is None
    _, _, args = conn.queries("fetch")[0]
    assert args[0] == "AADS" and args[1] == _TENANT and args[3] == _SESSION_B


def test_no_title_passes_without_any_query():
    conn = FakeConn([_job("runner-other1")])
    assert _find(conn, _instruction(None)) is None
    assert _find(conn, "TITLE:   \n본문") is None
    assert _acquire(conn, _instruction(None), "TITLE:   \n본문") == []  # 제목이 없으면 잠글 대상도 없다
    assert conn.calls == []


def test_takeover_of_the_blocking_job_passes():
    conn = FakeConn([_job("runner-other1")])
    assert _find(conn, _instruction(extra="TAKEOVER_OF: runner-other1\n")) is None


def test_takeover_of_a_different_job_still_blocks():
    conn = FakeConn([_job("runner-other1")])
    hit = _find(conn, _instruction(extra="TAKEOVER_OF: runner-zzzz9999\n"))
    assert hit and hit["job_id"] == "runner-other1"


def test_takeover_must_cover_every_conflicting_job():
    conn = FakeConn([_job("runner-first", status="running"), _job("runner-second", status="queued")])
    hit = _find(conn, _instruction(extra="TAKEOVER_OF: runner-first\n"))
    assert hit and hit["job_id"] == "runner-second"
    assert _find(conn, _instruction(extra="TAKEOVER_OF: runner-first, runner-second\n")) is None


def test_picks_most_advanced_status_first():
    conn = FakeConn([_job("runner-q", status="queued", phase="queued"), _job("runner-r", status="running")])
    assert _find(conn, _instruction())["job_id"] == "runner-r"


# ── R2 수정 1: 후보 누락 제거 ──────────────────────────────────────


def test_same_title_job_after_250_other_active_candidates_is_still_blocked():
    """R1 반려 재현: 다른 제목 활성 250개가 앞(running 우선 정렬)을 채우고 같은 제목 1개가 맨 뒤(queued)."""
    jobs = [_job(f"runner-fill{i:03d}", title=f"다른 작업 {i}", status="running") for i in range(250)]
    jobs.append(_job("runner-target1", status="queued", phase="queued"))
    conn = FakeConn(jobs)
    hit = _find(conn, _instruction())
    assert hit and hit["job_id"] == "runner-target1"
    # 후보 전체가 정렬상 맨 뒤까지 조회됐는지(= 잘리지 않았는지)
    assert len(jobs) == 251


def test_fake_conn_really_applies_limit_so_the_test_above_can_fail():
    """FakeConn 이 LIMIT 을 흉내 내지 못하면 위 시험은 의미가 없다 — 회귀 시 실제로 실패하는지 확인한다."""
    jobs = [_job(f"runner-fill{i:03d}", title=f"다른 작업 {i}", status="running") for i in range(250)]
    jobs.append(_job("runner-target1", status="queued", phase="queued"))
    conn = FakeConn(jobs)
    capped = asyncio.run(conn.fetch(rtd.CANDIDATE_SQL + " LIMIT 200", "AADS", _TENANT, list(_ACTIVE), _SESSION_B))
    assert len(capped) == 200 and all(r["job_id"] != "runner-target1" for r in capped)
    uncapped = asyncio.run(conn.fetch(rtd.CANDIDATE_SQL, "AADS", _TENANT, list(_ACTIVE), _SESSION_B))
    assert len(uncapped) == 251 and uncapped[-1]["job_id"] == "runner-target1"


def test_candidate_sql_has_no_limit_and_does_not_ship_instruction_bodies():
    sql = rtd.CANDIDATE_SQL
    assert not re.search(r"\blimit\b", sql, re.I)
    assert not hasattr(rtd, "CANDIDATE_LIMIT")
    select_list = sql.split("FROM pipeline_jobs pj", 1)[0]
    assert "substring(pj.instruction from" in select_list  # TITLE 줄만 뽑는다
    bare = re.sub(r"substring\(pj\.instruction from '[^']*'\)", "", select_list)
    assert "pj.instruction" not in bare  # 지시서 전문 컬럼은 SELECT 하지 않는다
    for fragment in ("pj.project = $1", "pj.tenant_id = $2::uuid", "pj.status = ANY($3::text[])",
                     "lower(pj.chat_session_id) <> lower($4)", "pj.instruction ~ 'TITLE:'"):
        assert fragment in sql


# ── 후보 조회 실패는 fail-open (R3 에서도 유지) ─────────────────────


def test_candidate_query_failure_passes_and_logs_warning():
    boom = RuntimeError("db down")
    conn = FakeConn([_job("runner-other1")], fetch_exc=boom)
    with capture_logs() as logs:
        assert _find(conn, _instruction()) is None
    warned = [e for e in logs if e["event"] == "runner_title_dedup_failed"]
    assert len(warned) == 1
    assert warned[0]["log_level"] == "warning" and warned[0]["error"] == "db down"
    assert warned[0]["error_type"] == "RuntimeError"
    # 실패는 SAVEPOINT 안에서 일어나 바깥 트랜잭션을 망가뜨리지 않는다
    assert conn.savepoints == {"entered": 1, "exited_with_error": 1}


def test_conn_without_fetch_is_fail_open():
    class NoFetch:
        def transaction(self):
            return FakeConn([]).transaction()

        async def execute(self, *_a, **_k):
            return None

    with capture_logs() as logs:
        assert asyncio.run(rtd.find_cross_session_title_conflict(
            NoFetch(), project="AADS", tenant_id=_TENANT, session_id=_SESSION_B,
            instruction=_instruction(), active_statuses=_ACTIVE)) is None
    assert any(e["event"] == "runner_title_dedup_failed" for e in logs)


# ── 동시 제출 직렬화: 잠금과 조회의 분리 (R3 수정 1) ──────────────────


def test_find_takes_no_lock_and_runs_only_the_candidate_query_in_a_savepoint():
    conn = FakeConn([])
    _find(conn, _instruction())
    assert conn.queries("execute") == []  # 잠금은 find 가 잡지 않는다
    assert [c[0] for c in conn.calls] == ["fetch"]
    assert conn.events == [("fetch", 1)]  # SAVEPOINT 안(깊이 1 — 바깥 트랜잭션 없는 단독 호출이라 1)
    assert conn.savepoints["entered"] == 1


def test_acquire_takes_one_lock_outside_any_savepoint_with_the_title_lock_id():
    conn = FakeConn([])
    assert _acquire(conn, _instruction()) == [_lid(_TITLE)]
    (kind, sql, args), = conn.calls
    assert kind == "execute" and sql == "SELECT pg_advisory_xact_lock($1::bigint)"
    assert args == (_lid(_TITLE),) and isinstance(args[0], int)
    assert conn.savepoints["entered"] == 0  # SAVEPOINT 를 열지 않는다 — ROLLBACK TO SAVEPOINT 로 풀리지 않게
    assert conn.events == [("lock", _lid(_TITLE), 0)]


def test_title_lock_id_is_stable_and_int64():
    # 프로세스·서버가 달라도 같아야 한다(Python hash() 가 아니라 blake2b). 값이 바뀌면 서로 다른 버전의 서버가
    # 같은 제목을 직렬화하지 못한다 — 의도한 변경이 아니면 이 값이 바뀌어서는 안 된다.
    assert _lid(_TITLE) == -8791993260070657293
    for title in ("a", "b", _TITLE, "가" * 300):
        assert -(2**63) <= _lid(title) < 2**63


def test_lock_id_is_same_for_equivalent_titles_and_differs_by_project_tenant_and_title():
    assert _lid("[P1/S]  러너 제출 시 같은 제목 차단") == _lid(_TITLE.upper())
    assert _lid(_TITLE) != _lid(_TITLE, project="KIS")
    assert rtd.title_lock_id(_TENANT, "AADS", "x") != rtd.title_lock_id("00000000-0000-4000-8000-000000000002", "AADS", "x")
    assert _lid("작업 R1") != _lid("작업 R2")


@pytest.mark.parametrize("order", [("X", "Y"), ("Y", "X")])
def test_acquire_locks_in_ascending_order_regardless_of_item_order(order):
    ids = {name: _lid(f"제목 {name}") for name in "XY"}
    conn = FakeConn([])
    got = _acquire(conn, *[_instruction(f"제목 {name}") for name in order])
    assert got == sorted(ids.values())
    assert conn.lock_ids() == sorted(ids.values())  # 실제 execute 호출 순서도 같다


def test_acquire_order_test_is_not_vacuous():
    """위 시험이 항목 순서대로 잠그는 구현(R2)에서는 실패해야 한다 — 두 순서 중 하나는 항목 순서가 정렬 순서가 아니다."""
    x, y = _lid("제목 X"), _lid("제목 Y")
    assert x != y
    assert ([x, y] == sorted([x, y])) != ([y, x] == sorted([y, x]))


def test_acquire_locks_each_distinct_title_once():
    conn = FakeConn([])
    got = _acquire(conn, _instruction("제목 X"), _instruction("제목 Y"), _instruction("제목 X"),
                   _instruction("  제목   x "), _instruction("제목 Y", extra="TAKEOVER_OF: runner-aaaa1111\n"))
    assert len(got) == 2 and conn.lock_ids() == got == sorted(got)


def test_acquire_locks_takeover_items_but_skips_untitled_ones():
    conn = FakeConn([])
    got = _acquire(conn, _instruction("제목 X", extra="TAKEOVER_OF: runner-aaaa1111\n"),
                   _instruction(None), "TITLE:   \n본문")
    assert got == [_lid("제목 X")]


def test_acquire_dedupes_by_lock_id_not_by_title(monkeypatch):
    """서로 다른 제목이 같은 id 로 모여도(해시 충돌) 같은 잠금을 두 번 잡지 않는다 — 정렬 기준은 실제 잠금 자원이다."""
    monkeypatch.setattr(rtd, "title_lock_id", lambda tenant, project, normalized: 42)
    conn = FakeConn([])
    assert _acquire(conn, _instruction("제목 X"), _instruction("제목 Y")) == [42]
    assert conn.lock_ids() == [42]


# ── 잠금 실패는 fail-closed (R3 수정 2) ────────────────────────────


def _lock_errors() -> list[Exception]:
    return [
        pg_exc.DeadlockDetectedError("deadlock detected"),
        pg_exc.LockNotAvailableError("could not obtain lock"),
        pg_exc.QueryCanceledError("canceling statement due to statement timeout"),
        pg_exc.InterfaceError("connection is closed"),
        RuntimeError("anything else"),
    ]


@pytest.mark.parametrize("index", range(5))
def test_lock_failure_is_raised_not_swallowed_and_logged(index):
    boom = _lock_errors()[index]
    conn = FakeConn([_job("runner-other1")], lock_exc=boom)
    with capture_logs() as logs, pytest.raises(rtd.TitleDedupLockError) as info:
        _acquire(conn, _instruction())
    assert info.value.__cause__ is boom
    assert info.value.cause_type == type(boom).__name__
    assert "title_dedup_lock_failed" in str(info.value)
    warned = [e for e in logs if e["event"] == "runner_title_dedup_lock_failed"]
    assert len(warned) == 1 and warned[0]["log_level"] == "warning"
    assert warned[0]["error_type"] == type(boom).__name__ and warned[0]["project"] == "AADS"
    # 조회 실패 경고와 섞이지 않는다
    assert not [e for e in logs if e["event"] == "runner_title_dedup_failed"]
    assert conn.queries("fetch") == []  # 잠금 없이 후보 조회로 넘어가지 않는다


def test_lock_failure_in_the_middle_stops_the_remaining_locks():
    boom = _lock_errors()[0]
    conn = FakeConn([], lock_exc=boom, lock_exc_at=1)
    with pytest.raises(rtd.TitleDedupLockError) as info:
        _acquire(conn, _instruction("제목 X"), _instruction("제목 Y"), _instruction("제목 Z"))
    assert len(conn.lock_ids()) == 2  # 두 번째에서 실패 → 세 번째는 시도하지 않는다
    assert (info.value.lock_index, info.value.lock_count) == (1, 3)


def test_cancelled_error_is_not_converted():
    class Cancelling(FakeConn):
        async def execute(self, sql, *args):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        _acquire(Cancelling([]), _instruction())


# ── 차단 문구 ──────────────────────────────────────────────────────


def test_block_reason_names_job_status_other_session_title_id8_and_takeover_hint():
    reason = rtd.block_reason({
        "job_id": "runner-other1", "status": "running", "phase": "coding",
        "session_id": _SESSION_A, "session_title": "상대 세션", "title": _TITLE,
    })
    assert reason.startswith("dedup_blocked: existing job runner-other1 is running/coding")
    assert "상대 세션" in reason and _SESSION_A[:8] in reason and _SESSION_A not in reason
    assert "TAKEOVER_OF: runner-other1" in reason


def test_block_reason_survives_missing_session_info():
    reason = rtd.block_reason({"job_id": "runner-x", "status": "queued", "phase": "queued",
                               "session_id": "", "session_title": "", "title": "t"})
    assert "runner-x" in reason and "TAKEOVER_OF: runner-x" in reason


# ── 실제 핸들러 배선: submit_job / submit_batch ────────────────────


class HandlerConn(FakeConn):
    def __init__(self, jobs, *, record: list):
        super().__init__(jobs)
        self.record = record

    async def fetchval(self, sql: str, *args: Any):
        return _TENANT

    async def fetchrow(self, sql: str, *args: Any):
        return None  # Step 2(error 재시도)·의존 조회 모두 "없음"

    async def execute(self, sql: str, *args: Any):
        self.record.append((sql, args))
        return await super().execute(sql, *args)


class HandlerPool:
    def __init__(self, jobs):
        self.jobs = jobs
        self.record: list = []
        self.conn = HandlerConn(jobs, record=self.record)

    def acquire(self):
        pool = self

        class _A:
            async def __aenter__(s):
                return pool.conn

            async def __aexit__(s, *exc):
                return False

        return _A()

    def inserts(self) -> list[tuple[str, tuple]]:
        return [r for r in self.record if "INSERT INTO pipeline_jobs" in r[0]]


@pytest.fixture
def env(monkeypatch):
    import app.api.pipeline_runner as pr
    import app.core.db_pool as db_pool
    import app.services.goal_autolink as autolink
    import app.services.goal_submit_gate as gate_mod
    import app.services.spec_ref as spec_ref

    holder = SimpleNamespace(pool=HandlerPool([]), pr=pr, dup_calls=[])

    async def noop(*_a, **_k):
        return None

    async def allowed(**_k):
        return SimpleNamespace(allowed=True, goal_id=None, milestone_id=None, warning="", bind_source="")

    async def mockup_ok(*_a, **_k):
        return {"allowed": True}

    async def not_locked(*_a, **_k):
        return False

    async def model(*_a, **_k):
        return "claude-sonnet"

    async def no_orphans(*_a, **_k):
        return []

    async def order(*_a, **_k):
        return (0, 0, 0)

    async def no_hash_dup(*a, **k):
        holder.dup_calls.append((a, k))
        return None

    async def not_linked(*_a, **_k):
        return SimpleNamespace(linked=False, as_dict=lambda: {"linked": False}, work_item_binding=None)

    def sync_noop(*_a, **_k):
        return None

    async def gated(conn, tenant_id, instruction):
        return instruction, None

    async def no_resubmit_cap(conn, tenant_id, instruction):
        return None, None

    monkeypatch.setattr(gate_mod, "evaluate_submit_goal_pair", allowed)
    monkeypatch.setattr(autolink, "enforce_submission_binding", noop)
    monkeypatch.setattr(autolink, "autolink_job", not_linked)
    monkeypatch.setattr(spec_ref, "bind_runner_specs", noop)
    async def hash_lock(conn, _instruction_hash):
        conn.events.append(("hash_lock",))  # 제목 잠금이 해시 잠금보다 먼저인지 보려고 순서를 남긴다

    monkeypatch.setattr(pr, "_lock_instruction_hash", hash_lock)
    for name in ("_cleanup_dead_local_runner_processes",
                 "_find_active_file_conflict", "_persist_job_goal_context", "_store_runner_effort"):
        monkeypatch.setattr(pr, name, noop)
    for name in ("_enforce_owner_resolved_gate", "_log_write_scope"):
        monkeypatch.setattr(pr, name, sync_noop)
    monkeypatch.setattr(pr, "_find_active_duplicate", no_hash_dup)
    monkeypatch.setattr(pr, "_run_mockup_gate", mockup_ok)
    monkeypatch.setattr(pr, "_run_batch_mockup_gate", noop)
    monkeypatch.setattr(pr, "apply_design_gate", gated)
    monkeypatch.setattr(pr, "check_project_lock", not_locked)
    monkeypatch.setattr(pr, "_get_model_for_size", model)
    monkeypatch.setattr(pr, "_relink_superseded_orphans", no_orphans)
    monkeypatch.setattr(pr, "_resolve_milestone_order", order)
    monkeypatch.setattr("app.services.goal_failure_retry.check_resubmit_cap", no_resubmit_cap)
    monkeypatch.setattr("app.services.goal_failure_retry.record_resubmit_override", noop)
    monkeypatch.setattr(db_pool, "get_pool", lambda: holder.pool)
    return holder


def _submit(env, instruction: str, *, session: str = _SESSION_B):
    req = env.pr.JobSubmitRequest(project="AADS", instruction=instruction, session_id=session)
    return asyncio.run(env.pr.submit_job(req, context=_CTX))


def _batch(env, instructions: dict[str, str], *, session: str = _SESSION_B):
    req = env.pr.BatchSubmitRequest(
        project="AADS", session_id=session,
        jobs=[env.pr.BatchJobItem(key=k, instruction=v) for k, v in instructions.items()],
    )
    return asyncio.run(env.pr.submit_batch(req, context=_CTX))


def test_submit_job_is_blocked_by_other_session_same_title(env):
    env.pool = HandlerPool([_job("runner-other1", status="running", phase="coding", session_title="상대 세션")])
    resp = _submit(env, _instruction())
    assert resp.status == "dedup_blocked"
    for needle in ("runner-other1", "running/coding", "상대 세션", _SESSION_A[:8], "TAKEOVER_OF: runner-other1"):
        assert needle in resp.message
    (sql, args), = env.pool.inserts()
    assert "'dedup_blocked'" in sql and "'cancelled'" in sql
    assert any(isinstance(a, str) and a.startswith("dedup_blocked: existing job runner-other1") for a in args)
    # 지시서 해시 중복 검사(기존)를 먼저 거친 뒤에 제목 검사가 돈다
    assert len(env.dup_calls) == 1


def test_submit_job_passes_with_takeover_or_same_session_or_no_title(env):
    jobs = [_job("runner-other1", status="running")]
    for instruction, session in (
        (_instruction(extra="TAKEOVER_OF: runner-other1\n"), _SESSION_B),
        (_instruction(), _SESSION_A),
        (_instruction(None), _SESSION_B),
    ):
        env.pool = HandlerPool(jobs)
        resp = _submit(env, instruction, session=session)
        assert resp.status == "queued", (instruction, session, resp.message)
        (sql, _), = env.pool.inserts()
        assert "'queued'" in sql


def test_submit_job_switch_off_passes_without_title_queries(env, monkeypatch):
    monkeypatch.setenv(rtd.SWITCH_ENV, "off")
    env.pool = HandlerPool([_job("runner-other1", status="running")])
    assert _submit(env, _instruction()).status == "queued"
    assert env.pool.conn.queries("fetch") == []


def test_submit_job_fails_open_when_candidate_query_raises(env):
    env.pool = HandlerPool([_job("runner-other1", status="running")])
    env.pool.conn.fetch_exc = RuntimeError("db down")
    with capture_logs() as logs:
        resp = _submit(env, _instruction())
    assert resp.status == "queued"
    assert any(e["event"] == "runner_title_dedup_failed" for e in logs)


def test_submit_job_finds_conflict_behind_250_other_title_candidates(env):
    jobs = [_job(f"runner-fill{i:03d}", title=f"다른 작업 {i}", status="running") for i in range(250)]
    jobs.append(_job("runner-target1", status="queued", phase="queued"))
    env.pool = HandlerPool(jobs)
    resp = _submit(env, _instruction())
    assert resp.status == "dedup_blocked" and "runner-target1" in resp.message


def test_submit_batch_blocks_only_the_conflicting_item(env):
    env.pool = HandlerPool([_job("runner-other1", status="running", phase="coding", session_title="상대 세션")])
    out = _batch(env, {"A": _instruction(), "B": _instruction("전혀 다른 작업")})
    by_key = {r["key"]: r for r in out["jobs"]}
    assert by_key["A"]["status"] == "dedup_blocked" and by_key["A"]["skipped"] is True
    assert "runner-other1" in by_key["A"]["reason"] and "TAKEOVER_OF: runner-other1" in by_key["A"]["reason"]
    assert "status" not in by_key["B"] or by_key["B"]["status"] != "dedup_blocked"
    kinds = [("'dedup_blocked'" in sql) for sql, _ in env.pool.inserts()]
    assert kinds.count(True) == 1 and kinds.count(False) == 1


def test_submit_batch_same_titles_inside_one_batch_are_not_cross_session(env):
    env.pool = HandlerPool([])
    out = _batch(env, {"A": _instruction(), "B": _instruction()})
    assert len(out["jobs"]) == 2
    assert all(r.get("status") != "dedup_blocked" for r in out["jobs"])


# ── 핸들러 배선: 잠금 선점 순서 · 위치 · 실패 응답 (R3) ─────────────────


_X, _Y = "[P1/S] 제목 X 작업", "[P1/S] 제목 Y 작업"


def _event_kinds(conn: FakeConn) -> list[str]:
    return [e[0] for e in conn.events]


@pytest.mark.parametrize("order", [(_X, _Y), (_Y, _X)])
def test_submit_batch_locks_sorted_once_before_the_item_loop(env, order):
    """[X,Y] 와 [Y,X] 모두 같은 키 목록을 정렬 순서로, 첫 해시 잠금·후보 조회·삽입보다 먼저, 바깥 트랜잭션에서."""
    env.pool = HandlerPool([])
    _batch(env, {f"k{i}": _instruction(t) for i, t in enumerate(order)})
    conn = env.pool.conn
    expected = sorted([_lid(_X), _lid(_Y)])
    assert conn.lock_ids() == expected
    kinds = _event_kinds(conn)
    assert kinds[:2] == ["lock", "lock"]  # 루프 전에 한꺼번에
    assert kinds.count("lock") == 2  # 한 번씩만 — 항목별 Step 1b 가 다시 잡지 않는다
    first_loop = min(i for i, k in enumerate(kinds) if k in ("hash_lock", "fetch", "insert"))
    assert max(i for i, k in enumerate(kinds) if k == "lock") < first_loop
    assert {e[2] for e in conn.events if e[0] == "lock"} == {1}  # 바깥 트랜잭션(깊이 1) — SAVEPOINT(2) 밖
    assert {e[1] for e in conn.events if e[0] == "fetch"} == {2}  # 후보 조회만 SAVEPOINT 안


def test_submit_batch_lock_lists_are_identical_for_both_item_orders(env):
    seen = []
    for order in ((_X, _Y), (_Y, _X)):
        env.pool = HandlerPool([])
        _batch(env, {f"k{i}": _instruction(t) for i, t in enumerate(order)})
        seen.append(env.pool.conn.lock_ids())
    assert seen[0] == seen[1] and len(seen[0]) == 2


def test_submit_batch_same_title_twice_takes_the_lock_once(env):
    env.pool = HandlerPool([])
    out = _batch(env, {"A": _instruction(_X), "B": _instruction(_X + " "), "C": _instruction(_Y)})
    assert len(out["jobs"]) == 3
    assert env.pool.conn.lock_ids() == sorted([_lid(_X), _lid(_Y)])
    assert _event_kinds(env.pool.conn).count("lock") == 2


def test_submit_batch_still_checks_candidates_per_item_without_relocking(env):
    env.pool = HandlerPool([_job("runner-other1", title=_Y, status="running")])
    out = _batch(env, {"A": _instruction(_X), "B": _instruction(_Y)})
    by_key = {r["key"]: r for r in out["jobs"]}
    assert by_key["B"]["status"] == "dedup_blocked" and "A" in by_key and by_key["A"].get("status") != "dedup_blocked"
    kinds = _event_kinds(env.pool.conn)
    assert kinds.count("fetch") == 2 and kinds.count("lock") == 2


def test_submit_batch_untitled_items_are_not_locked(env):
    env.pool = HandlerPool([])
    out = _batch(env, {"A": _instruction(None), "B": _instruction(_X)})
    assert len(out["jobs"]) == 2
    assert env.pool.conn.lock_ids() == [_lid(_X)]


def test_submit_job_takes_the_single_title_lock_before_the_hash_lock_and_the_query(env):
    env.pool = HandlerPool([])
    assert _submit(env, _instruction(_X)).status == "queued"
    conn = env.pool.conn
    assert conn.lock_ids() == [_lid(_X)]
    kinds = _event_kinds(conn)
    assert kinds.index("lock") < kinds.index("hash_lock") < kinds.index("fetch") < kinds.index("insert")
    assert [e[2] for e in conn.events if e[0] == "lock"] == [1]


def test_single_and_batch_use_the_same_lock_id_for_the_same_title(env):
    env.pool = HandlerPool([])
    _submit(env, _instruction(_X))
    single = env.pool.conn.lock_ids()
    env.pool = HandlerPool([])
    _batch(env, {"A": _instruction(_X)})
    assert single == env.pool.conn.lock_ids() == [_lid(_X)]


def test_switch_off_takes_no_locks_in_either_path(env, monkeypatch):
    monkeypatch.setenv(rtd.SWITCH_ENV, "off")
    env.pool = HandlerPool([_job("runner-other1", status="running")])
    assert _submit(env, _instruction()).status == "queued"
    assert env.pool.conn.lock_ids() == [] and env.pool.conn.queries("fetch") == []
    env.pool = HandlerPool([_job("runner-other1", status="running")])
    _batch(env, {"A": _instruction()})
    assert env.pool.conn.lock_ids() == [] and env.pool.conn.queries("fetch") == []


@pytest.mark.parametrize("index", range(5))
def test_submit_job_lock_failure_is_a_retryable_503_and_inserts_nothing(env, index):
    boom = _lock_errors()[index]
    env.pool = HandlerPool([_job("runner-other1", title=_X, status="running")])  # 충돌이 있어도 검사 없이 통과하면 안 된다
    env.pool.conn.lock_exc = boom
    with capture_logs() as logs, pytest.raises(HTTPException) as info:
        _submit(env, _instruction(_X))
    exc = info.value
    assert exc.status_code == 503
    assert exc.detail == {"code": "title_dedup_lock_failed", "message": "title_dedup_lock_failed — 잠시 후 다시 제출"}
    assert exc.headers == {"Retry-After": "5"}
    assert env.pool.inserts() == []  # 어떤 작업도 삽입되지 않는다
    assert env.pool.conn.queries("fetch") == []  # 잠금 없이 후보 조회로 넘어가지 않는다
    assert env.pool.conn.savepoints["exited_with_error"] == 1  # 바깥 트랜잭션이 예외와 함께 끝났다 = 롤백
    assert any(e["event"] == "runner_title_dedup_lock_failed" for e in logs)
    assert not any(e["event"] == "runner_title_dedup_failed" for e in logs)


@pytest.mark.parametrize("index", range(5))
def test_submit_batch_lock_failure_is_a_retryable_503_and_inserts_nothing(env, index):
    boom = _lock_errors()[index]
    env.pool = HandlerPool([_job("runner-other1", title=_Y, status="running")])
    env.pool.conn.lock_exc = boom
    with capture_logs() as logs, pytest.raises(HTTPException) as info:
        _batch(env, {"A": _instruction(_X), "B": _instruction(_Y)})
    exc = info.value
    assert exc.status_code == 503
    assert exc.detail["code"] == "title_dedup_lock_failed"
    assert "title_dedup_lock_failed — 잠시 후 다시 제출" in exc.detail["message"]
    assert exc.headers == {"Retry-After": "5"}
    assert env.pool.inserts() == []  # 배치 전체가 삽입 0건
    assert env.pool.conn.queries("fetch") == []
    assert env.pool.conn.savepoints["exited_with_error"] == 1
    assert any(e["event"] == "runner_title_dedup_lock_failed" for e in logs)


def test_submit_batch_deadlock_on_the_second_lock_inserts_nothing(env):
    """R2 반려 재현: 첫 잠금은 얻고 두 번째에서 교착 피해자가 된다. R2 는 이를 삼키고 두 번째 항목을 검사 없이 삽입했다."""
    env.pool = HandlerPool([_job("runner-other1", title=_Y, status="running")])
    env.pool.conn.lock_exc = _lock_errors()[0]
    env.pool.conn.lock_exc_at = 1
    with pytest.raises(HTTPException) as info:
        _batch(env, {"A": _instruction(_X), "B": _instruction(_Y)})
    assert info.value.status_code == 503
    assert len(env.pool.conn.lock_ids()) == 2
    assert env.pool.inserts() == []
    assert _event_kinds(env.pool.conn).count("insert") == 0


def test_candidate_query_failure_in_the_batch_stays_fail_open_with_warning(env):
    env.pool = HandlerPool([_job("runner-other1", title=_X, status="running")])
    env.pool.conn.fetch_exc = RuntimeError("db down")
    with capture_logs() as logs:
        out = _batch(env, {"A": _instruction(_X)})
    assert out["jobs"][0].get("status") != "dedup_blocked"
    assert len(env.pool.inserts()) == 1
    assert any(e["event"] == "runner_title_dedup_failed" for e in logs)
    assert not any(e["event"] == "runner_title_dedup_lock_failed" for e in logs)


# ── 기존 호출부 호환: _record_dedup_blocked ────────────────────────


def test_record_dedup_blocked_default_wording_is_unchanged_and_reason_is_optional(env):
    import inspect

    pr = env.pr
    sig = inspect.signature(pr._record_dedup_blocked)
    assert sig.parameters["reason"].default is None
    assert sig.parameters["reason"].kind is inspect.Parameter.KEYWORD_ONLY

    conn = HandlerConn([], record=[])
    req = pr.JobSubmitRequest(project="AADS", instruction=_instruction(), session_id=_SESSION_B)
    existing = {"job_id": "runner-old", "status": "running", "phase": "coding"}
    kwargs = dict(job_id="runner-new", req=req, instruction_hash="h", existing=existing, tenant_id=_TENANT)
    default = asyncio.run(pr._record_dedup_blocked(conn, **kwargs))
    assert default == "dedup_blocked: existing job runner-old is running/coding"
    custom = asyncio.run(pr._record_dedup_blocked(conn, reason="사유 문구", **kwargs))
    assert custom == "사유 문구"
    # INSERT 인자: $10=error_detail, $11=review_feedback 만 달라지고 나머지는 같다
    default_args, custom_args = conn.record[0][1], conn.record[1][1]
    assert default_args[9] == default and custom_args[9] == "사유 문구"
    assert custom_args[10] == "[Runner Guard] 사유 문구; auto_retryable=false"
    assert default_args[:9] == custom_args[:9] and default_args[11:] == custom_args[11:]


@pytest.mark.parametrize("enabled", [False, True])
def test_repeat_guard_single_returns_existing_id_without_creating_a_job(env, monkeypatch, enabled):
    from app.services import runner_repeat_guard as guard

    monkeypatch.setenv("APPROVAL_MIN_REPEAT_GUARD", "on" if enabled else "off")
    existing = _job("runner-11111111", session=_SESSION_B, status="awaiting_approval")
    env.pool = HandlerPool([existing])
    base_fetch = env.pool.conn.fetch

    async def fetch(sql, *args):
        return [existing] if sql == guard._ACTIVE_SQL else await base_fetch(sql, *args)

    monkeypatch.setattr(env.pool.conn, "fetch", fetch)
    response = _submit(env, _instruction(extra="지시서 상세 변경\n")).model_dump()
    if enabled:
        assert response["job_id"] == existing["job_id"]
        assert response["reused"] is True
        assert env.pool.inserts() == []
    else:
        assert response["status"] == "queued"
        assert "reused" not in response
        assert len(env.pool.inserts()) == 1


def test_repeat_guard_batch_links_to_reused_parent_in_forward_reference(env, monkeypatch):
    from app.services import runner_repeat_guard as guard

    monkeypatch.setenv("APPROVAL_MIN_REPEAT_GUARD", "on")
    existing = _job("runner-11111111", status="running")
    env.pool = HandlerPool([existing])
    base_fetch = env.pool.conn.fetch

    async def fetch(sql, *args):
        if sql == guard._ACTIVE_SQL:
            return [existing] if args[2] == "t-1" else []
        if sql == guard._HISTORY_SQL:
            return []
        return await base_fetch(sql, *args)

    monkeypatch.setattr(env.pool.conn, "fetch", fetch)
    req = env.pr.BatchSubmitRequest(
        project="AADS", session_id=_SESSION_B,
        jobs=[
            env.pr.BatchJobItem(key="child", instruction="TASK_ID: T-2\nTITLE: 후속 작업", depends_on_key="parent"),
            env.pr.BatchJobItem(key="parent", instruction=_instruction()),
        ],
    )
    response = asyncio.run(env.pr.submit_batch(req, context=_CTX))
    child, parent = response["jobs"]
    assert child["key"] == "child"
    assert child["depends_on"] == parent["job_id"] == existing["job_id"]
    assert parent["reused"] is True
    assert len(env.pool.inserts()) == 1
