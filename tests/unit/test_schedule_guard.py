"""예약 원격 명령의 등록 승인·실행 재판정 및 읽기 전용 감사 회귀 검사."""
import asyncio
import hashlib
import json
import logging
import pickle
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.api import ceo_chat_tools_scheduler as scheduler
from app.services import live_trading_guard as guard
from scripts import audit_scheduled_guard as audit
from tests.unit.test_schedule_readonly_classifier import FALLBACK_REGRESSIONS, READONLY_REGRESSIONS

COMMAND = "systemctl restart go100-kiwoom-scalping.service"
READ_COMMAND = "systemctl list-units go100-kiwoom-scalping*"
APPROVAL_ID = "d68ab558-3338-42f5-ae54-989fcd88619f"
SESSION_ID = "b0d3f969-4744-4822-abfc-a401fc181610"


class FakeScheduler:
    def __init__(self):
        self.calls = []

    def get_job(self, job_id):
        return None

    def add_job(self, *args, **kwargs):
        self.calls.append(kwargs)


class ApprovalPool:
    def __init__(self):
        self.record = None
        self.queries = []

    async def fetchval(self, sql, *args):
        self.queries.append((sql, args))
        record = self.record
        if not record:
            return False
        # 서버 DB에서만 온 승인 행과 현재 입력의 바인딩 비교.
        return (str(args[0]) == record["id"] and record["decision"] == "approved"
                and record["expires_at"] > datetime.now(timezone.utc)
                and record["gate_source"] == "scheduled_job"
                and args[1] == "run_remote_command"
                and args[2] == record["session_id"]
                and json.loads(args[3]) == record["binding"])


@pytest.fixture
def env(monkeypatch):
    from app.core import db_pool

    pool = ApprovalPool()
    request = AsyncMock(return_value=APPROVAL_ID)
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(guard, "request_approval", request)
    monkeypatch.setattr(guard, "_ENABLED", True)
    monkeypatch.delenv("APPROVAL_MIN_LIVETRADING_RELAX", raising=False)
    monkeypatch.delenv("SCHEDULE_GUARD_ENFORCE", raising=False)
    sched = FakeScheduler()
    return sched, pool, request


def register(env, command=COMMAND, **changes):
    sched, _, _ = env
    kwargs = dict(scheduler=sched, name="guard", schedule_type="interval",
                  schedule_config={"minutes": 5}, action_type="remote_command",
                  action_config={"project": "GO100", "command": command},
                  report_session_id=SESSION_ID)
    kwargs.update(changes)
    return asyncio.run(scheduler.schedule_task_on(**kwargs))


def approve(env, command=COMMAND):
    cfg = {"project": "GO100", "command": command, "guard_approval_id": APPROVAL_ID,
           "guard_schedule": {"type": "interval", "config": {"minutes": 5}}}
    env[1].record = {"id": APPROVAL_ID, "decision": "approved", "session_id": SESSION_ID,
                      "gate_source": "scheduled_job",
                      "expires_at": datetime.max.replace(tzinfo=timezone.utc),
                      "binding": scheduler._schedule_guard_scope("user_guard", cfg)}
    return cfg


def test_registration_rejects_and_creates_card(env):
    result = register(env)
    assert result["error"] == "live_trading_approval_required"
    assert result["approval_request_id"] == APPROVAL_ID
    assert not env[0].calls
    request = env[2]
    request.assert_awaited_once()
    assert request.call_args.args[:2] == ("run_remote_command", {"project": "GO100", "command": COMMAND})
    assert "예약 작업 전체 기간" in request.call_args.args[2]
    assert "5" in request.call_args.args[2]
    assert "종료 조건=작업 삭제 또는 승인 철회까지" in request.call_args.args[2]
    assert request.call_args.kwargs["scheduled_scope"]["command_sha256"] == hashlib.sha256(COMMAND.encode()).hexdigest()


def test_matching_approval_registers_without_consuming_count(env):
    cfg = approve(env)
    result = register(env, action_config=cfg)
    assert result["status"] == "registered"
    assert result["persisted"]
    assert env[0].calls[0]["args"][2]["guard_approval_id"] == APPROVAL_ID
    env[2].assert_not_awaited()
    sql, args = env[1].queries[0]
    assert "id = $1::uuid" in sql and "expires_at > now()" in sql
    assert "approval_scope->'schedule_guard' = $4::jsonb" in sql
    assert "requested_by = $3" in sql and "decision = 'approved'" in sql
    assert "gate_source = 'scheduled_job'" in sql
    assert args[0] == uuid.UUID(APPROVAL_ID)
    assert not any("UPDATE" in query for query, _ in env[1].queries)


@pytest.mark.parametrize("change", ["command", "project", "id", "schedule", "session", "pending", "expired", "ordinary"])
def test_approval_cannot_be_reused_for_different_request(env, change):
    cfg = approve(env)
    options = {}
    if change == "command":
        cfg["command"] += " --no-block"
    elif change == "project":
        cfg["project"] = "KIS"
    elif change == "id":
        cfg["guard_approval_id"] = str(uuid.uuid4())
    elif change == "schedule":
        options["schedule_config"] = {"minutes": 1}
    elif change == "session":
        options["report_session_id"] = "other-session"
    elif change == "pending":
        env[1].record["decision"] = "pending"
    elif change == "expired":
        env[1].record["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    elif change == "ordinary":
        env[1].record["gate_source"] = "live_trading"
    result = register(env, action_config=cfg, **options)
    assert result["error"] == "live_trading_approval_required"
    assert not env[0].calls


def test_full_command_hash_includes_suffix_beyond_summary(env):
    command = COMMAND + " # " + "x" * 500
    cfg = approve(env, command)
    assert register(env, command, action_config=cfg)["status"] == "registered"
    cfg["command"] += "y"
    assert register(env, action_config=cfg)["error"] == "live_trading_approval_required"


def test_once_card_explains_end(env):
    register(env, schedule_type="once", schedule_config={"delay_minutes": 10})
    summary = env[2].call_args.args[2]
    assert "1회 실행 후 종료" in summary and "10" in summary


def test_read_only_command_passes(env):
    assert guard.classify_tier("run_remote_command", {"project": "GO100", "command": READ_COMMAND})[0] == guard.TIER_PASS
    assert register(env, READ_COMMAND)["status"] == "registered"
    env[2].assert_not_awaited()


@pytest.fixture
def audit_storage(monkeypatch):
    from app.services import redis_stream

    monkeypatch.setattr(scheduler, "_GUARD_AUDIT_SEEN", {})
    monkeypatch.setattr(scheduler, "_kst_today", lambda: "2026-12-04")
    monkeypatch.setattr(scheduler, "_kst_hhmm", lambda: "06:17")
    monkeypatch.setattr(redis_stream, "_get_redis", AsyncMock(side_effect=RuntimeError("Redis unavailable")))


@pytest.fixture
def execution(monkeypatch, audit_storage):
    run = AsyncMock(return_value="ok")
    structured = AsyncMock(return_value={"text": "ok", "stdout": "ok", "exit_code": 0})
    post = AsyncMock()
    # 원격 명령, 세션 보고, Telegram은 모두 격리한다.
    monkeypatch.setitem(sys.modules, "app.api.ceo_chat_tools", types.SimpleNamespace(
        tool_run_remote_command=run, run_remote_command_structured=structured))
    monkeypatch.setitem(sys.modules, "app.services.session_reporter", types.SimpleNamespace(post_session_report=post))
    monkeypatch.setitem(sys.modules, "app.services.telegram_bot", types.SimpleNamespace(get_telegram_bot=lambda: None))
    return run, structured, post


@pytest.mark.parametrize("command", READONLY_REGRESSIONS)
@pytest.mark.parametrize("enforce", ["0", "1"])
def test_readonly_allowlist_passes_registration_and_execution(env, execution, monkeypatch, caplog, command, enforce):
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", enforce)
    verdict = (guard.TIER_APPROVE, "high", "승인 필요")
    monkeypatch.setattr(guard, "classify_tier", lambda *args, **kwargs: verdict)
    classify_execution = AsyncMock(return_value=verdict)
    monkeypatch.setattr(guard, "classify_execution_tier", classify_execution)

    with caplog.at_level(logging.INFO, logger=scheduler.__name__):
        result = register(env, command)
        assert result["status"] == "registered" and result["persisted"]
        job_id, action_type, config = env[0].calls[0]["args"]
        asyncio.run(scheduler._execute_scheduled_job(job_id, action_type, config))

    classify_execution.assert_not_awaited()
    env[2].assert_not_awaited()
    execution[0].assert_awaited_once_with("GO100", command)
    assert not posted_reports(execution, "schedule_guard_audit")
    assert "phase=registration reason=readonly_allowlist" in caplog.text
    assert "phase=execution reason=readonly_allowlist" in caplog.text


def test_quoted_search_text_does_not_trigger_an_approval_card(env):
    command = f"grep '{COMMAND}' /var/log/service.log"
    tool_input = {"project": "GO100", "command": command}
    assert guard.classify_tier("run_remote_command", tool_input)[0] == guard.TIER_APPROVE
    assert register(env, command)["status"] == "registered"
    env[2].assert_not_awaited()


@pytest.mark.parametrize("command", FALLBACK_REGRESSIONS)
@pytest.mark.parametrize("enforce", ["0", "1"])
def test_allowlist_fallback_preserves_approval_for_one_off_and_legacy_jobs(env, execution, monkeypatch, command, enforce):
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", enforce)
    verdict = (guard.TIER_APPROVE, "high", "승인 필요")
    classify_execution = AsyncMock(return_value=verdict)
    monkeypatch.setattr(guard, "classify_execution_tier", classify_execution)

    result = register(env, command, schedule_type="once", schedule_config={"delay_minutes": 5})
    assert result["error"] == "live_trading_approval_required"
    assert result["approval_request_id"] == APPROVAL_ID
    assert not env[0].calls
    env[2].assert_awaited_once()
    assert env[2].call_args.kwargs["scheduled_scope"]["schedule"]["type"] == "once"

    execute_legacy(command=command)
    assert classify_execution.await_count == 2
    assert execution[0].await_count == int(enforce == "0")
    assert len(posted_reports(execution, "schedule_guard_audit")) == int(enforce == "0")


@pytest.mark.parametrize("command", FALLBACK_REGRESSIONS[:2])
def test_known_change_commands_still_require_approval(env, command):
    assert register(env, command)["error"] == "live_trading_approval_required"


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("structured", [False, True])
def test_execution_rechecks_audit_and_enforce(env, execution, monkeypatch, caplog, enforce, structured):
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1" if enforce else "0")
    cfg = {"project": "GO100", "command": COMMAND, "report_session_id": SESSION_ID,
           "report_to_session": False}
    if structured:
        cfg["report_when"] = "never_matches"
    with caplog.at_level(logging.WARNING):
        asyncio.run(scheduler._execute_scheduled_job("user_legacy", "remote_command", cfg))
    assert execution[0].await_count == int(not enforce and not structured)
    assert execution[1].await_count == int(not enforce and structured)
    assert "[게이트 미통과 예약작업]" in caplog.text
    execution[2].assert_awaited_once()
    report = execution[2].call_args.kwargs
    assert "[게이트 미통과 예약작업]" in report["body"]
    assert report["status"] == ("error" if enforce else "warning")
    assert report["source"] == ("schedule_task" if enforce else "schedule_guard_audit")


@pytest.mark.parametrize("relax", [False, True])
def test_unset_enforce_defaults_to_audit(env, execution, monkeypatch, caplog, relax):
    if relax:
        monkeypatch.setenv("APPROVAL_MIN_LIVETRADING_RELAX", "on")
    with caplog.at_level(logging.WARNING):
        asyncio.run(scheduler._execute_scheduled_job("user_old", "remote_command", {
            "command": COMMAND, "report_session_id": SESSION_ID}))
    execution[0].assert_awaited_once()
    assert "감사 모드: 실행 계속" in caplog.text


def test_approved_job_executes_repeatedly_in_enforce(env, execution, monkeypatch):
    cfg = approve(env)
    cfg["report_session_id"] = SESSION_ID
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1")
    for _ in range(2):
        asyncio.run(scheduler._execute_scheduled_job("user_guard", "remote_command", cfg))
    assert execution[0].await_count == 2
    assert all("게이트 미통과" not in call.kwargs["body"] for call in execution[2].call_args_list)


def test_changed_rules_are_rechecked(env, execution, monkeypatch):
    cfg = {"command": READ_COMMAND, "report_session_id": SESSION_ID}
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1")
    monkeypatch.setattr(guard, "classify_execution_tier", AsyncMock(
        return_value=(guard.TIER_APPROVE, "high", "새 규칙"),
    ))
    asyncio.run(scheduler._execute_scheduled_job("user_old", "remote_command", cfg))
    execution[0].assert_not_awaited()
    assert "새 규칙" in execution[2].call_args.kwargs["body"]


def test_execution_rejects_changed_command_with_existing_approval(env, execution, monkeypatch):
    cfg = approve(env)
    cfg.update(command=COMMAND + " --no-block", report_session_id=SESSION_ID)
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1")
    asyncio.run(scheduler._execute_scheduled_job("user_guard", "remote_command", cfg))
    execution[0].assert_not_awaited()


@pytest.mark.parametrize("report_enabled", [False, True])
def test_audit_warning_survives_remote_execution_failure(env, execution, report_enabled):
    execution[0].side_effect = RuntimeError("remote failed")
    asyncio.run(scheduler._execute_scheduled_job("user_old", "remote_command", {
        "command": COMMAND, "report_session_id": SESSION_ID, "report_to_session": report_enabled}))
    notice, = posted_reports(execution, "schedule_guard_audit")
    assert notice["status"] == "warning"
    assert "[게이트 미통과 예약작업]" in notice["body"]
    results = posted_reports(execution, "schedule_task")
    assert len(results) == int(report_enabled)
    if report_enabled:
        assert results[0]["status"] == "error"
        assert results[0]["body"] == "remote failed"


def execute_legacy(**changes):
    cfg = {"project": "GO100", "command": COMMAND, "report_session_id": SESSION_ID,
           "report_to_session": False}
    cfg.update(changes)
    asyncio.run(scheduler._execute_scheduled_job("user_legacy", "remote_command", cfg))


def posted_reports(execution, source):
    return [call.kwargs for call in execution[2].call_args_list if call.kwargs["source"] == source]


def test_audit_notice_once_per_day(env, execution, caplog):
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            execute_legacy()
    notice, = posted_reports(execution, "schedule_guard_audit")
    assert notice["title"] == "[게이트 미통과 예약작업] user_legacy"
    assert notice["status"] == "warning"
    assert notice["session_id"] == SESSION_ID and notice["project"] == "GO100"
    assert notice["trigger_reaction"] is False
    assert not posted_reports(execution, "schedule_task")
    assert execution[0].await_count == 2
    assert "scheduled_guard_audit_already_sent" in caplog.text


@pytest.mark.parametrize("trigger_reaction", [False, True])
def test_audit_keeps_unconditional_result_reports(env, execution, trigger_reaction):
    for _ in range(2):
        execute_legacy(report_to_session=True, trigger_session_reaction=trigger_reaction)
    notice, = posted_reports(execution, "schedule_guard_audit")
    results = posted_reports(execution, "schedule_task")
    assert len(results) == 2
    for report in results:
        assert report["body"] == "ok" and notice["body"] not in report["body"]
        assert report["status"] == "done"
        assert report["trigger_reaction"] is trigger_reaction
        assert report["metadata"] == {
            "job_id": "user_legacy", "action_type": "remote_command", "schedule_callback": True}
    assert execution[0].await_count == 2
    execution[1].assert_not_awaited()


@pytest.mark.parametrize("matches", [False, True])
def test_audit_keeps_report_when_filter_and_telegram(env, execution, monkeypatch, matches):
    bot = types.SimpleNamespace(is_ready=True, send_message=AsyncMock())
    monkeypatch.setitem(sys.modules, "app.services.telegram_bot", types.SimpleNamespace(get_telegram_bot=lambda: bot))
    # 결과 text 에는 매치 문자열이 있어도 판정 대상은 원래 stdout 이어야 한다.
    execution[1].return_value = {"text": "ALERT original result", "stdout": "ALERT" if matches else "ok", "exit_code": 0}
    for _ in range(2):
        execute_legacy(report_to_session=True, report_when="ALERT", trigger_session_reaction=True)
    assert len(posted_reports(execution, "schedule_guard_audit")) == 1
    results = posted_reports(execution, "schedule_task")
    assert len(results) == (2 if matches else 0)
    assert bot.send_message.await_count == (2 if matches else 0)
    assert execution[1].await_count == 2
    execution[0].assert_not_awaited()
    for report in results:
        assert report["body"] == "ALERT original result" and report["trigger_reaction"] is True
    for call in bot.send_message.call_args_list:
        assert "게이트 미통과" not in call.args[0]


def test_audit_notice_resumes_next_kst_day(env, execution, monkeypatch):
    execute_legacy()
    old_keys = set(scheduler._GUARD_AUDIT_SEEN)
    assert len(old_keys) == 1
    monkeypatch.setattr(scheduler, "_kst_today", lambda: "2026-12-05")
    execute_legacy()
    execute_legacy()
    assert len(posted_reports(execution, "schedule_guard_audit")) == 2
    assert old_keys.isdisjoint(scheduler._GUARD_AUDIT_SEEN)
    assert all(key.endswith(":2026-12-05") for key in scheduler._GUARD_AUDIT_SEEN)


def test_audit_notice_resumes_for_changed_command(env, execution):
    # 요약 길이를 넘긴 접미사까지 전체 명령 해시에 포함한다.
    command = COMMAND + " # " + "x" * 500
    execute_legacy(command=command)
    execute_legacy(command=command + "y")
    execute_legacy(command=command)
    notices = posted_reports(execution, "schedule_guard_audit")
    assert len(notices) == 2
    assert {n["metadata"]["command_sha256"] for n in notices} == {
        hashlib.sha256(c.encode()).hexdigest() for c in (command, command + "y")}


def test_audit_notice_redis_set_nx(env, execution, monkeypatch):
    from app.services import redis_stream

    redis = types.SimpleNamespace(set=AsyncMock(side_effect=[True, None]))
    monkeypatch.setattr(redis_stream, "_get_redis", AsyncMock(return_value=redis))
    execute_legacy()
    execute_legacy()
    assert len(posted_reports(execution, "schedule_guard_audit")) == 1
    key = f"sched_guard_audit:user_legacy:{hashlib.sha256(COMMAND.encode()).hexdigest()}:2026-12-04"
    assert redis.set.await_count == 2
    for call in redis.set.call_args_list:
        assert call.args == (key, "1")
        assert call.kwargs == {"nx": True, "ex": 26 * 60 * 60}
    assert scheduler._GUARD_AUDIT_SEEN == {}


@pytest.mark.parametrize("failure", ["connect", "set"])
def test_audit_redis_failure_uses_memory(env, execution, monkeypatch, failure):
    from app.services import redis_stream

    if failure == "set":
        redis = types.SimpleNamespace(set=AsyncMock(side_effect=RuntimeError("SET failed")))
        monkeypatch.setattr(redis_stream, "_get_redis", AsyncMock(return_value=redis))
    execute_legacy()
    execute_legacy()
    assert len(posted_reports(execution, "schedule_guard_audit")) == 1
    assert len(scheduler._GUARD_AUDIT_SEEN) == 1
    assert execution[0].await_count == 2


@pytest.mark.parametrize("failure", ["iterate", "delete", "lookup", "write"])
def test_audit_memory_failure_still_reports(env, execution, monkeypatch, failure):
    class BrokenStore(dict):
        def __iter__(self):
            if failure == "iterate":
                raise RuntimeError("iteration failed")
            return super().__iter__()

        def __delitem__(self, key):
            if failure == "delete":
                raise RuntimeError("delete failed")
            return super().__delitem__(key)

        def __contains__(self, key):
            if failure == "lookup":
                raise RuntimeError("lookup failed")
            return super().__contains__(key)

        def __setitem__(self, key, value):
            if failure == "write":
                raise RuntimeError("write failed")
            return super().__setitem__(key, value)

    monkeypatch.setattr(scheduler, "_GUARD_AUDIT_SEEN", BrokenStore({"old:2026-12-03": True}))
    execute_legacy()
    execute_legacy()
    assert len(posted_reports(execution, "schedule_guard_audit")) == 2
    assert execution[0].await_count == 2


def test_enforce_reports_full_note_then_one_line(env, execution, monkeypatch):
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1")
    for _ in range(2):
        execute_legacy(report_when="never_matches")
    execution[0].assert_not_awaited()
    execution[1].assert_not_awaited()
    assert not posted_reports(execution, "schedule_guard_audit")
    first, repeated = posted_reports(execution, "schedule_task")
    assert first["body"].startswith("[게이트 미통과 예약작업] user_legacy GO100:")
    assert "강제 모드: 실행하지 않음" in first["body"]
    assert first["body"].count("[게이트 미통과 예약작업]") == 1
    assert repeated["body"] == "[게이트 차단 반복] user_legacy KST 06:17"
    assert first["body"] not in repeated["body"] and "\n" not in repeated["body"]
    assert all(r["status"] == "error" for r in (first, repeated))


def test_audit_notice_without_session_only_logs(env, execution, caplog):
    with caplog.at_level(logging.WARNING):
        execute_legacy(report_session_id="")
    execution[0].assert_awaited_once()
    execution[2].assert_not_awaited()
    assert scheduler._GUARD_AUDIT_SEEN == {}
    assert "scheduled_guard_audit_no_session" in caplog.text


def test_audit_notice_failure_does_not_block_result(env, execution, caplog):
    execution[2].side_effect = [RuntimeError("notice failed"), None]
    with caplog.at_level(logging.WARNING):
        execute_legacy(report_to_session=True)
    execution[0].assert_awaited_once()
    result, = posted_reports(execution, "schedule_task")
    assert result["body"] == "ok" and result["status"] == "done"
    assert "scheduled_guard_audit_notice_failed" in caplog.text


def test_real_request_persists_binding_and_full_hash_dedup(monkeypatch):
    from app.core import db_pool

    pool = types.SimpleNamespace(fetchval=AsyncMock(side_effect=[None, APPROVAL_ID, None, APPROVAL_ID]))
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)

    async def request(command):
        cfg = {"command": command, "project": "GO100", "guard_schedule": {"type": "once", "config": {"delay_minutes": 1}}}
        return await guard.request_approval(
            "run_remote_command", {"command": command, "project": "GO100"},
            "예약 작업 전체 기간 · 1회 실행 후 종료", tenant_id=SESSION_ID,
            gate_source="scheduled_job", scheduled_scope=scheduler._schedule_guard_scope("user_x", cfg))

    command = COMMAND + " # " + "x" * 500
    assert asyncio.run(request(command)) == APPROVAL_ID
    assert asyncio.run(request(command + "y")) == APPROVAL_ID
    calls = pool.fetchval.call_args_list
    assert calls[0].args[1] != calls[2].args[1]
    scope = json.loads(calls[1].args[6])
    assert scope["schedule_guard"]["command_sha256"] == hashlib.sha256(command.encode()).hexdigest()
    assert "예약 작업 전체 기간" in calls[1].args[4]


def test_internal_api_registration_uses_same_guard(env, monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-secret-not-for-production")
    from app.api import internal_scheduler

    req = internal_scheduler.ScheduleRequest(
        name="guard", schedule_type="interval", schedule_config={"minutes": 5},
        action_type="remote_command", action_config={"command": COMMAND, "project": "GO100"},
        report_session_id=SESSION_ID)
    http_request = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(scheduler=env[0])))
    result = asyncio.run(internal_scheduler.schedule(req, http_request))
    assert result["approval_request_id"] == APPROVAL_ID
    assert not env[0].calls


def test_human_approval_preserves_schedule_and_reports_lifetime(monkeypatch):
    from contextlib import asynccontextmanager
    from app.core import db_pool

    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-secret-not-for-production")
    from app.api import project_docs
    from app.services import approval_card_withdraw

    row = {"id": APPROVAL_ID, "action_type": "run_remote_command", "decision": "approved",
           "max_executions": 1, "scope": "scheduled_job", "requested_by": SESSION_ID,
           "action_summary": "예약 작업 전체 기간", "gate_source": "scheduled_job",
           "tenant_id": SESSION_ID, "scope_json": "{}"}
    pool = types.SimpleNamespace(fetchrow=AsyncMock(side_effect=[{"id": APPROVAL_ID}, None, row]))

    @asynccontextmanager
    async def acquire():
        yield pool

    pool.acquire = acquire
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(approval_card_withdraw, "check_before_approval", AsyncMock(return_value=None))
    monkeypatch.setattr(project_docs, "_sync_changeset_card", AsyncMock(return_value=None))
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(project_docs, "_notify_chat_of_approval_decision", notify)
    result = asyncio.run(project_docs.approvals_decide(
        APPROVAL_ID, decision="approved", reason="", scope="single", hours=2,
        max_executions=1, confirm_high_risk=False, context={"tenant": {"id": SESSION_ID}},
        chat_session_id=None))
    assert result["scope"] == "scheduled_job"
    assert result["valid_hours"] is None and result["max_executions"] is None
    assert notify.call_args.kwargs["scope"] == "scheduled_job"
    query = pool.fetchrow.call_args_list[-1].args[0]
    assert "'schedule_guard', a.approval_scope->'schedule_guard'" in query
    assert "THEN 'infinity'::timestamptz" in query


def test_audit_reads_only_user_remote_commands_without_restoring_jobs():
    def row(job_id, action, command):
        return {"id": job_id, "job_state": pickle.dumps({
            "args": (job_id, action, {"project": "GO100", "command": command}),
            "next_run_time": datetime.now(timezone.utc)})}
    result = audit.classify_rows([
        row("user_change", "remote_command", COMMAND),
        row("user_read", "remote_command", READ_COMMAND),
        row("system_job", "remote_command", COMMAND),
        row("user_url", "url_check", ""),
    ])
    assert [r[0] for r in result] == ["user_change", "user_read"]
    assert [r[2] for r in result] == [guard.TIER_APPROVE, "PASS"]


def test_audit_does_not_execute_pickle_globals():
    class Unsafe:
        def __reduce__(self):
            return (eval, ("1 / 0",))
    data = pickle.dumps({"args": ("user_x", "remote_command", {"command": READ_COMMAND}), "trigger": Unsafe()})
    assert audit.classify_rows([{"id": "user_x", "job_state": data}])[0][2] == "PASS"


def test_audit_reports_unreadable_rows():
    assert audit.classify_rows([{"id": "user_bad", "job_state": b"bad pickle"}])[0][2] == "ERROR"


def test_audit_can_read_real_persisted_trigger():
    from apscheduler.triggers.cron import CronTrigger

    state = {"trigger": CronTrigger(hour=9, timezone="Asia/Seoul"),
             "args": ("user_real", "remote_command", {"project": "GO100", "command": READ_COMMAND})}
    rows = audit.classify_rows([{"id": "user_real", "job_state": pickle.dumps(state)}])
    assert rows[0][2] == "PASS"


def test_audit_db_access_is_readonly(monkeypatch):
    from contextlib import asynccontextmanager
    import asyncpg

    transactions = []

    @asynccontextmanager
    async def transaction(**options):
        transactions.append(options)
        yield

    connection = types.SimpleNamespace(transaction=transaction, fetch=AsyncMock(return_value=[]), close=AsyncMock())
    monkeypatch.setenv("DATABASE_URL", "postgresql://unit-only.invalid/aads")
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=connection))
    assert asyncio.run(audit.read_persisted_jobs()) == []
    assert transactions == [{"isolation": "repeatable_read", "readonly": True}]
    assert connection.fetch.call_args.args[0].startswith("SELECT id, job_state FROM apscheduler_jobs")
    connection.close.assert_awaited_once()


def test_relaxed_restart_notifies_at_execution_only(env, execution, monkeypatch):
    monkeypatch.setenv("APPROVAL_MIN_LIVETRADING_RELAX", "true")
    monkeypatch.setattr(guard, "_is_after_hours", lambda now: True)
    notify = AsyncMock()
    monkeypatch.setattr(guard, "notify_only", notify)
    command = "systemctl restart go100-frontend-blue.service"
    assert register(env, command=command)["persisted"]
    notify.assert_not_awaited()

    asyncio.run(scheduler._execute_scheduled_job("user_guard", "remote_command", {
        "command": command, "report_session_id": SESSION_ID,
    }))
    notify.assert_awaited_once()
    assert notify.call_args.kwargs["gate_source"] == "scheduled_job"
    execution[0].assert_awaited_once()


def test_relaxed_restart_can_be_blocked_when_schedule_runs_during_market(env, execution, monkeypatch):
    monkeypatch.setenv("APPROVAL_MIN_LIVETRADING_RELAX", "true")
    monkeypatch.setenv("SCHEDULE_GUARD_ENFORCE", "1")
    command = "systemctl restart go100-frontend-blue.service"
    monkeypatch.setattr(guard, "_is_after_hours", lambda now: True)
    assert register(env, command=command)["persisted"]

    monkeypatch.setattr(guard, "_is_after_hours", lambda now: False)
    asyncio.run(scheduler._execute_scheduled_job("user_guard", "remote_command", {
        "command": command, "report_session_id": SESSION_ID,
    }))
    execution[0].assert_not_awaited()
