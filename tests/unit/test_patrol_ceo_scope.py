"""CEO workspace, AADS patrol evidence, real dispatch and mocked handlers."""
import asyncio
import contextvars
import json
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import stuck_work_patrol as patrol
from tests.unit import test_patrol_owner_dispatch as t
from tests.unit.test_patrol_guard import DOC, DOC_ARGS, JOB, PUSH_ONLY, guard, notice, owned

pytestmark = [pytest.mark.asyncio, pytest.mark.patrol_real]
HAND = "handover_write"
APPROVE = "pipeline_runner_approve"
SUBMIT = "pipeline_runner_submit"
TODO = "todo_write"
DENY = "patrol_target_not_owned"
ARGS = {
    DOC: DOC_ARGS,
    HAND: {"project": "AADS", "title": "mock", "body": "mock"},
    APPROVE: {"job_id": JOB, "action": "approve"},
    SUBMIT: {"project": "AADS", "instruction": PUSH_ONLY, "depends_on": JOB},
    TODO: {"action": "create", "title": "mock"},
}


class ScopeDB(t.Conn):
    def __init__(self, case):
        super().__init__()
        self.session["project_key"] = "CEO"
        self.work = owned()
        self.hand = None
        self.targets[JOB] = owned()
        key, fingerprint = patrol._message_keys({
            "kind": "runner_job", "tenant_id": t.TENANT, "item_id": JOB,
            "evidence_status": "error", "stalled_at": datetime.now(UTC),
        })
        self.key = key
        scope = {"KIS"} if case == "outside" else {"AADS"}
        self.turn["content"] = notice(projects=scope, act=case != "report").replace(
            patrol._history_marker("a" * 64, "b" * 64), patrol._history_marker(key, fingerprint)
        )

    async def fetchrow(self, sql, *args):
        if sql == guard._SCOPE_WORK:
            tenant, session, keys = args
            assert (tenant, session) == (t.TENANT, t.SESSION)
            return self.work if self.key in keys else None
        if sql == guard._HANDOVER_TARGET:
            assert args[0] == t.TENANT
            return self.hand
        return await super().fetchrow(sql, *args)


@pytest.mark.parametrize("tool", [DOC, HAND, APPROVE, SUBMIT, TODO])
@pytest.mark.parametrize("case", ["live", "expired", "handoff", "report", "session", "tenant",
                                  "outside", "mismatch", "no_policy", "no_work", "wrong_key"])
async def test_scope(monkeypatch, case, tool):
    db = ScopeDB(case)
    if case == "session":
        db.work = owned(session_id=t.OTHER_SESSION)
    elif case == "tenant":
        db.work = owned(tenant_id=t.OTHER_TENANT)
    elif case == "no_policy":
        db.grant = None
    elif case == "no_work":
        db.work = None
    elif case == "wrong_key":
        db.key = "0" * 64
    content = db.turn["content"]
    if case == "mismatch":
        db.turn["content"] = notice(projects={"CEO"})
    if case in {"expired", "handoff"}:
        expected = "patrol_owner_lost"
    elif tool == TODO or case == "live":
        expected = "OK"
    elif case == "report":
        expected = "patrol_report_only"
    elif case == "no_policy":
        expected = "patrol_policy_inactive"
    else:
        expected = DENY
    await check_dispatch(monkeypatch, db, content, tool, case, expected)


@pytest.mark.parametrize("tool", [DOC, HAND, APPROVE, SUBMIT])
async def test_foreign_destination(monkeypatch, tool):
    db = ScopeDB("live")
    foreign = owned(session_id=t.OTHER_SESSION)
    db.document = dict(foreign, generation=2)
    db.hand = dict(foreign, revision=1)
    db.targets[JOB] = foreign
    await check_dispatch(monkeypatch, db, db.turn["content"], tool, "foreign", DENY)


@pytest.mark.parametrize("tool", [DOC, SUBMIT, APPROVE])
async def test_excluded_category(monkeypatch, tool):
    db = ScopeDB("live")
    db.grant["excluded_categories"].append(guard._CHANGE_CATEGORIES[tool])
    await check_dispatch(monkeypatch, db, db.turn["content"], tool, "excluded", "patrol_category_not_allowed")


@pytest.mark.parametrize("case", ["wrong_project", "non_system", "forged_scope", "changed_message", "broadcast"])
async def test_bad_evidence_or_broadcast(monkeypatch, case):
    db = ScopeDB(case)
    content = db.turn["content"]
    if case == "wrong_project":
        db.work = owned(project="KIS")
    if case == "non_system":
        db.turn["intent"] = "direct"
    if case == "forged_scope":
        db.turn["content"] = content.replace('"act"', '"report"')
    if case == "changed_message":
        content = content.replace(db.key, "0" * 64)
    if case == "broadcast":
        monkeypatch.setitem(ARGS[HAND], "metadata", {"policy_broadcast": True})
    expected = "patrol_policy_broadcast" if case == "broadcast" else DENY
    await check_dispatch(monkeypatch, db, content, HAND, case, expected)


async def check_dispatch(monkeypatch, db, content, tool, case, expected):
    t._setup_api_and_relay(monkeypatch, db)
    spy = AsyncMock(return_value="OK")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_" + tool, spy)
    with t.bound(content=content):
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        assert owner is not None
        try:
            if case == "expired":
                db.alive = False
            if case == "handoff":
                db.owner = (t.EXECUTION, t.SESSION, t.INSTANCE, 2)
            count = 2 if tool in guard.CHANGE_TOOLS else 1
            results = await asyncio.gather(*(owner.handle_request({
                "dispatch_id": owner.dispatch_id, "session_id": t.SESSION, "execution_id": t.EXECUTION,
                "request_id": f"scope-{i}", "expires_at": time.time()+10, "tool": tool, "arguments": dict(ARGS[tool]),
            }) for i in range(count)))
            codes = [r if r == "OK" else json.loads(r)["reason_code"] for r in results]
            wanted = [expected] * count
            if count == 2 and expected == "OK":
                wanted[1] = "patrol_change_limit"
            assert sorted(codes) == sorted(wanted)
            assert spy.await_count == wanted.count("OK")
        finally:
            await owner.aclose()


@pytest.mark.parametrize("case,expected", [
    ("live", "OK"),
    ("expired", "patrol_owner_lost"),
    ("handoff", "patrol_owner_lost"),
    ("other_session", "patrol_target_not_owned"),
])
async def test_ceo_act_todo_via_bridge(monkeypatch, case, expected):
    db = ScopeDB("live")
    content = notice(projects={"CEO"}, act=True)
    assert '순찰 범위 v1 {"projects":["CEO"],"mode":"act"}' in content.splitlines()
    db.turn["content"] = content
    t._setup_api_and_relay(monkeypatch, db)
    todo = AsyncMock(return_value="OK")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_todo_write", todo)

    async def transport(request):
        status, data = await t._call_relay_handler(
            request.url.path, json.loads(request.content), dict(request.headers),
        )
        return httpx.Response(status, json=data)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw),
    )
    with t.bound(content=content):
        owner = await t.patrol_owner_dispatch.capture(t.SESSION)
        assert owner is not None
        stream = t._QueueStreamResponse()
        relay = t.relay._open_patrol_dispatch(
            {"patrol_dispatch_id": owner.dispatch_id, "execution_id": t.EXECUTION}, t.SESSION, stream,
        )
        assert relay is not None
        monkeypatch.setenv("AADS_PATROL_DISPATCH_ID", owner.dispatch_id)
        monkeypatch.setenv("AADS_SESSION_ID", t.SESSION)
        monkeypatch.setenv("AADS_EXECUTION_ID", t.EXECUTION)
        args = dict(ARGS[TODO], session_id=t.SESSION)
        if case == "expired":
            db.alive = False
        elif case == "handoff":
            db.owner = (t.EXECUTION, t.SESSION, t.INSTANCE, 2)
        elif case == "other_session":
            args["session_id"] = t.OTHER_SESSION

        async with httpx.AsyncClient() as api_client:
            caller = asyncio.create_task(t.bridge.call_tool(TODO, args), context=contextvars.Context())
            try:
                line = await asyncio.wait_for(stream._queue.get(), 2)
                assert t.model_selector._parse_relay_event(line, owner, api_client) is None
                result, = await asyncio.wait_for(caller, 2)
                code = result.text if result.text == "OK" else json.loads(result.text)["reason_code"]
                assert code == expected
                assert db.records == int(case == "live")
                if case == "live":
                    todo.assert_awaited_once_with(dict(args, tenant_id=str(t.TENANT)))
                else:
                    todo.assert_not_awaited()
            finally:
                t.relay._close_patrol_dispatch(relay)
                await owner.aclose()
                caller.cancel()
                await asyncio.gather(caller, return_exceptions=True)


@pytest.mark.parametrize("tool", sorted(guard.CHANGE_TOOLS - ARGS.keys()))
async def test_report_blocks_remaining_change_tools(monkeypatch, tool):
    db = ScopeDB("report")
    db.turn["content"] = notice(projects={"CEO"}, act=False)
    t._setup_api_and_relay(monkeypatch, db)
    handler = AsyncMock(return_value="OK")
    monkeypatch.setattr(t.tool_executor.ToolExecutor, "_" + tool, handler)
    if tool == "work_item_bind_job":
        from app.api import ceo_chat_tools

        monkeypatch.setattr(ceo_chat_tools, "_bind_work_item_job", handler)
    with t.bound(content=db.turn["content"]):
        result = await t.tool_executor.ToolExecutor().execute(tool, {"project": "CEO"})
    assert json.loads(result)["reason_code"] == "patrol_report_only"
    handler.assert_not_awaited()
