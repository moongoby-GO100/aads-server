import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from app.services import runner_repeat_guard as guard

TENANT = "00000000-0000-4000-8000-000000000001"
SESSION = "00000000-0000-4000-8000-000000000002"
EXECUTION = "00000000-0000-4000-8000-000000000003"
INSTRUCTION = "TASK_ID: AADS-TEST\nTITLE: 러너 확인"
CONTEXT = {"tenant_id": TENANT, "project": "AADS", "session_id": SESSION}


class Connection:
    def __init__(self, *, active=(), history=(), manual=None):
        self.active = active
        self.history = history
        self.fetchval = AsyncMock(return_value=manual)
        self.execute = AsyncMock()
        self.queries = []

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        if sql == guard._ACTIVE_SQL:
            return self.active
        assert sql == guard._HISTORY_SQL
        return self.history


def attempt(job_id, detail="timeout: worker A", *, status="error", phase="error",
            command=None, instruction=INSTRUCTION, parent_id=None):
    return {
        "job_id": job_id, "error_detail": detail, "status": status, "phase": phase,
        "self_verify_command_key": command, "instruction": instruction, "parent_id": parent_id,
    }


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("APPROVAL_MIN_REPEAT_GUARD", "true")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", guard.REUSE_STATUSES)
async def test_reuses_active_job_by_task_id(enabled, status):
    conn = Connection(active=[attempt("runner-11111111", status=status)])
    outcome = await guard.check_submission(conn, instruction=INSTRUCTION, **CONTEXT)

    assert outcome["job_id"] == "runner-11111111"
    assert outcome["status"] == status
    assert outcome["reused"] is True
    assert outcome["reason"] == "same_task_id"
    assert conn.queries[0][1][:4] == ("AADS", TENANT, "aads-test", "")
    assert conn.execute.await_args.args[4] == guard.REUSED


@pytest.mark.asyncio
async def test_title_fallback_uses_existing_normalizer_and_no_match_submits(enabled):
    conn = Connection(active=[
        attempt("runner-other", instruction="TITLE: 다른 작업"),
        attempt("runner-match", instruction="TITLE: ＡＡＤＳ   보고"),
    ])
    outcome = await guard.check_submission(conn, instruction="TITLE: aads 보고", **CONTEXT)
    assert outcome["job_id"] == "runner-match"
    assert outcome["reason"] == "same_normalized_title"
    assert await guard.check_submission(Connection(), instruction=INSTRUCTION, **CONTEXT) is None


@pytest.mark.asyncio
async def test_rework_marker_skips_active_reuse(enabled):
    conn = Connection(active=[attempt("runner-11111111", status="running")])
    assert await guard.check_submission(
        conn, instruction=f"REWORK_OF: runner-11111111\n{INSTRUCTION}", **CONTEXT,
    ) is None
    assert [sql for sql, _ in conn.queries] == [guard._HISTORY_SQL]


@pytest.mark.asyncio
async def test_third_attempt_is_blocked_after_same_failure_and_recorded(enabled):
    conn = Connection(history=[
        attempt("runner-22222222", "timeout: worker B"),
        attempt("runner-11111111"),
    ])
    outcome = await guard.check_submission(conn, instruction=INSTRUCTION, **CONTEXT)

    assert outcome["blocked"] is True
    assert "job_id" not in outcome
    assert outcome["evidence_job_ids"] == ["runner-22222222", "runner-11111111"]
    audit, chat = conn.execute.await_args_list
    assert audit.args[4] == guard.BLOCKED
    assert chat.args[1:4] == (SESSION, TENANT, outcome["message"])
    assert chat.args[4].startswith("runner-repeat:")
    assert outcome["message"].startswith(guard.BLOCK_MESSAGE)
    assert "\n" not in outcome["message"]


@pytest.mark.asyncio
async def test_rework_marker_requires_a_human_ceo_submission_for_override(enabled):
    proof = [attempt("runner-22222222"), attempt("runner-11111111")]
    instruction = f"REWORK_OF: runner-22222222\n{INSTRUCTION}"

    agent = Connection(history=proof)
    outcome = await guard.check_submission(agent, instruction=instruction, **CONTEXT)
    assert outcome["blocked"] is True

    ceo = Connection(history=proof, manual=True)
    assert await guard.check_submission(
        ceo, instruction=instruction, context={"user": {"user_role": "ceo", "user_id": "human"}},
        **CONTEXT,
    ) is None
    ceo.execute.assert_not_awaited()

    ceo_chat = Connection(history=proof, manual="REWORK_OF: runner-22222222")
    context = {"source_execution_id": EXECUTION}
    assert await guard.check_submission(ceo_chat, instruction=instruction, context=context, **CONTEXT) is None
    assert ceo_chat.fetchval.await_args.args[-1] == UUID(EXECUTION)
    automatic = await guard.check_submission(
        ceo_chat, instruction=instruction, context=context, automatic_rework=True, **CONTEXT,
    )
    assert automatic["blocked"] is True

    system_turn = Connection(history=proof, manual="REWORK_OF: runner-33333333")
    assert (await guard.check_submission(
        system_turn, instruction=instruction, context=context, **CONTEXT,
    ))["blocked"] is True


@pytest.mark.parametrize("reason", ["blocked_dependency: parent failed", "retry_execution_milestone_missing", "worktree_create_failed"])
def test_pre_model_failures_do_not_count_or_break_streak(reason):
    excluded = attempt("runner-before", reason)
    first = attempt("runner-first")
    second = attempt("runner-second")
    assert guard.repeated_failure([excluded, first]) == []
    assert guard.repeated_failure([first, excluded, second]) == ["runner-first", "runner-second"]


def test_success_different_class_and_different_self_verify_commands_break_streak():
    first = attempt("runner-first")
    second = attempt("runner-second", "git_conflict: other")
    done = attempt("runner-done", None, status="done")
    assert guard.repeated_failure([first, second]) == []
    assert guard.repeated_failure([first, done, attempt("runner-older")]) == []
    original_verify = attempt("runner-first", "self_verify_failed", command="command-a")
    separate_verify = attempt("runner-other", "self_verify_failed", command="command-b")
    same_verify = attempt("runner-second", "self_verify_failed", command="command-a")
    archive_without_command = attempt("runner-archive", "self_verify_failed")
    assert guard.repeated_failure([original_verify, separate_verify, same_verify]) == []
    assert guard.repeated_failure([original_verify, archive_without_command, same_verify]) == []
    assert guard.repeated_failure([original_verify, same_verify]) == ["runner-first", "runner-second"]


@pytest.mark.asyncio
async def test_linked_task_id_variants_count_as_family(enabled):
    prior = [
        attempt("runner-other", instruction="TASK_ID: OTHER"),
        attempt("runner-22222222", instruction="TASK_ID: AADS-TEST-R2", parent_id="runner-11111111"),
        attempt("runner-11111111"),
    ]
    outcome = await guard.check_submission(
        Connection(history=prior), instruction="TASK_ID: AADS-TEST-R3\nRESUBMIT_OF: runner-22222222", **CONTEXT,
    )
    assert outcome["evidence_job_ids"] == ["runner-22222222", "runner-11111111"]


@pytest.mark.asyncio
async def test_switch_off_skips_guard_and_report_io(monkeypatch):
    monkeypatch.delenv("APPROVAL_MIN_REPEAT_GUARD", raising=False)
    conn = Connection(active=[attempt("runner-11111111", status="running")])
    assert await guard.check_submission(conn, instruction=INSTRUCTION, **CONTEXT) is None
    await guard.send_daily_report()
    assert conn.queries == []
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_tier_without_identity_does_not_acquire_pool(enabled, monkeypatch):
    from app.core import db_pool
    from app.services.tool_executor import current_chat_session_id

    get_pool = Mock()
    monkeypatch.setattr(db_pool, "get_pool", get_pool)
    token = current_chat_session_id.set("")
    try:
        await guard.record_automatic_tier("read", {}, "pass")
    finally:
        current_chat_session_id.reset(token)
    get_pool.assert_not_called()


@pytest.mark.asyncio
async def test_tier_uses_context_session_to_record(enabled, monkeypatch):
    from app.core import db_pool
    from app.services.tool_executor import current_chat_session_id

    conn = Connection(manual=TENANT)

    @asynccontextmanager
    async def acquire(*, timeout):
        assert timeout == 1
        yield conn

    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=acquire))
    token = current_chat_session_id.set(SESSION)
    try:
        await guard.record_automatic_tier("read", {}, "pass")
    finally:
        current_chat_session_id.reset(token)
    assert conn.fetchval.await_args.args[1] == SESSION
    assert conn.execute.await_count == 1
    assert conn.execute.await_args.args[1:5] == (f"approval:{SESSION}", TENANT, "AADS", guard.AUTO_HANDLED)


@pytest.mark.asyncio
async def test_check_switch_off_creates_no_task_or_pool(monkeypatch):
    from app.core import db_pool
    from app.services import live_trading_guard

    monkeypatch.delenv("APPROVAL_MIN_REPEAT_GUARD", raising=False)
    get_pool = Mock()
    create_task = Mock()
    monkeypatch.setattr(db_pool, "get_pool", get_pool)
    monkeypatch.setattr(guard.asyncio, "create_task", create_task)
    monkeypatch.setattr(live_trading_guard, "classify_execution_tier", AsyncMock(return_value=("", "", "")))
    assert await live_trading_guard.check("read", {}) is None
    create_task.assert_not_called()
    get_pool.assert_not_called()


@pytest.mark.asyncio
async def test_check_does_not_wait_for_tier_record(enabled, monkeypatch):
    from app.services import live_trading_guard

    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_record(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(guard, "record_automatic_tier", delayed_record)
    monkeypatch.setattr(live_trading_guard, "classify_execution_tier", AsyncMock(return_value=("", "", "")))
    assert await asyncio.wait_for(live_trading_guard.check("read", {}), timeout=0.5) is None
    await asyncio.wait_for(started.wait(), timeout=0.5)
    tasks = set(guard._tier_record_tasks)
    assert len(tasks) == 1
    release.set()
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)
    assert not guard._tier_record_tasks


@pytest.mark.asyncio
async def test_report_window_uses_half_open_kst_day_and_reuses_cost_ledger(enabled):
    start, end = guard.report_window(datetime(2026, 12, 4, 0, 0, tzinfo=UTC))
    assert start.isoformat() == "2026-12-03T09:00:00+09:00"
    assert end.isoformat() == "2026-12-04T09:00:00+09:00"
    assert guard.report_window(datetime(2026, 12, 3, 23, 59, tzinfo=UTC))[1] == start

    conn = Connection()
    conn.fetchrow = AsyncMock(side_effect=[
        {"auto_handled": 3, "reused": 4, "blocked": 5},
        {"cost_usd": Decimal("93.125"), "unmeasured": 2},
    ])
    counts = await guard.collect_report(conn, TENANT, start, end)
    assert counts == {"auto_handled": 3, "reused": 4, "blocked": 5, "cost_usd": Decimal("93.125"), "unmeasured": 2}
    counters, costs = conn.fetchrow.await_args_list
    for call in (counters, costs):
        assert call.args[1:4] == (start, end, TENANT)
        assert ">= $1" in call.args[0] and "< $2" in call.args[0]
    assert "oauth_usage_log" in costs.args[0]
    assert "SUM(cost_usd)" in costs.args[0]
    assert await guard.check_submission(conn, instruction=INSTRUCTION, **CONTEXT) is None
    assert conn.fetchrow.await_count == 2  # Submission never consulted the cost ledger.


@pytest.mark.asyncio
async def test_daily_report_targets_ceo_and_uses_one_deduplication_key(enabled, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.core import db_pool
    from app.services import session_reporter

    conn = Connection()
    conn.fetchrow = AsyncMock(return_value={"session_id": SESSION, "tenant_id": TENANT})

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(db_pool, "get_pool", lambda: SimpleNamespace(acquire=acquire))
    collector = AsyncMock(return_value={
        "auto_handled": 3, "reused": 4, "blocked": 5, "cost_usd": Decimal("93.125"), "unmeasured": 2,
    })
    monkeypatch.setattr(guard, "collect_report", collector)
    post = AsyncMock()
    monkeypatch.setattr(session_reporter, "post_session_report", post)

    await guard.send_daily_report(datetime(2026, 12, 4, 0, 0, tzinfo=UTC))
    await guard.send_daily_report(datetime(2026, 12, 4, 0, 2, tzinfo=UTC))

    reports = [call.kwargs for call in post.await_args_list]
    assert len(reports) == 2
    assert reports[0] == reports[1]
    assert reports[0]["session_id"] == SESSION
    assert reports[0]["idempotency_key"] == "runner-repeat-report:2026-12-04"
    assert "93.125000" in reports[0]["body"]
    assert "비용 미측정 호출 2건" in reports[0]["body"]


@pytest.mark.asyncio
async def test_runner_auto_rework_stops_before_insert(enabled, monkeypatch):
    from contextlib import asynccontextmanager

    from app.services import pipeline_auto_rework

    newer = attempt("runner-22222222", "review_failed: verdict=REQUEST_CHANGES score=0.68", phase="review_failed")
    older = attempt("runner-11111111", "review_failed: verdict=REQUEST_CHANGES score=0.69", phase="review_failed")
    conn = Connection(history=[newer, older])
    conn.fetchrow = AsyncMock(side_effect=[
        {**newer, "project": "AADS", "tenant_id": TENANT, "chat_session_id": SESSION, "max_cycles": 3},
        None,
    ])

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    monkeypatch.setenv("PIPELINE_AUTO_REWORK", "1")
    outcome = await pipeline_auto_rework.maybe_submit_auto_rework(conn, newer["job_id"])

    assert outcome["skipped"] == guard.BLOCKED
    assert outcome["evidence_job_ids"] == [newer["job_id"], older["job_id"]]
    assert all("INSERT INTO pipeline_jobs" not in call.args[0] for call in conn.execute.await_args_list)
