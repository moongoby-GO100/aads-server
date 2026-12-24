"""PC 업무 세션 소유권, 재연결과 실행 시한을 로컬 대역으로 검증한다."""
import asyncio
import io
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import pc_agent.commands.browser_auto as cdp
from app.api import ceo_chat_tools
from app.browser_bridge import aads_adapter, pc_agent_budget
from app.browser_bridge.registry import SessionRegistry
from app.browser_bridge.service import BrowserBridgeError, BrowserBridgeService
from app.services.pc_agent_manager import pc_agent_manager
from app.services.tool_executor import current_chat_session_id, current_tenant_id


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    service = BrowserBridgeService(sessions=SessionRegistry(state_dir=tmp_path))
    monkeypatch.setattr(aads_adapter, "get_browser_bridge_service", lambda: service)
    monkeypatch.setattr(service, "_headless_fallback_context", AsyncMock())
    monkeypatch.setattr(service, "_headless_work_context", AsyncMock())
    monkeypatch.setattr(service, "ensure_pc_agent_cdp_session", AsyncMock())
    monkeypatch.setattr(pc_agent_manager, "get_agent", lambda agent_id: None)
    monkeypatch.setattr(service.__class__, "_active_api_ports", staticmethod(lambda: ["8102"]))
    monkeypatch.setattr(service.__class__, "_active_api_route_urls", staticmethod(lambda port: ["http://active/route-execute"]))
    agents = [
        {"agent_id": "other", "status": "online", "heartbeat_age_seconds": 1},
        {"agent_id": "pc-a", "status": "online", "heartbeat_age_seconds": 2},
    ]

    def status(url, timeout):
        assert url == "http://active/status"
        return io.BytesIO(json.dumps({"agents": agents}).encode())

    monkeypatch.setattr("app.browser_bridge.service.urllib.request.urlopen", status)
    service.register_trusted_session(
        session_id="bb-pc", label="PC", endpoint_kind="local_agent", work_key="orders",
        metadata={"agent_id": "pc-a", "port": "9333"},
    )
    tenant = current_tenant_id.set("")
    chat = current_chat_session_id.set("chat-a")
    try:
        yield service, agents
    finally:
        current_chat_session_id.reset(chat)
        current_tenant_id.reset(tenant)


async def test_mcp_tenant_claim_saved_before_context_and_reused_after_reload(bridge, tmp_path, monkeypatch):
    service, _ = bridge
    owner = ["tenant-a", "chat-a"]

    async def context(session_id):
        saved = SessionRegistry(state_dir=tmp_path).get(session_id)
        assert saved.endpoint.metadata["aads_input_owner"] == owner
        return SimpleNamespace(pages=[]), None

    monkeypatch.setattr(service, "acquire_playwright_context", context)
    params = {"browser_lane": "pc", "browser_work_key": "orders", "tenant_id": "tenant-a"}
    result = await ceo_chat_tools.execute_tool("browser_tab_list", params, dsn="", chat_session_id="chat-a")
    assert "열린 탭 없음" in result
    service.sessions = SessionRegistry(state_dir=tmp_path)
    assert "열린 탭 없음" in await ceo_chat_tools.execute_tool("browser_tab_list", params, dsn="")
    current_chat_session_id.set("chat-b")
    assert await ceo_chat_tools.execute_tool("browser_tab_list", params, dsn="") == "bridge_session_owner_mismatch"
    assert await ceo_chat_tools.tool_browser_tab_list(
        browser_session_id="bb-pc", tenant_id="tenant-a",
    ) == "bridge_session_owner_mismatch"
    assert service.sessions.get("bb-pc").endpoint.metadata["aads_input_owner"] == owner
    service.ensure_pc_agent_cdp_session.assert_not_awaited()


async def test_status_requires_the_bound_agent_online(bridge):
    service, agents = bridge
    session = service.sessions.get("bb-pc")
    assert service._local_agent_online(session)
    agents[1]["status"] = "offline"
    assert not service._local_agent_online(session)


async def test_mcp_read_only_tool_resolves_tenant_from_bound_chat(bridge, monkeypatch):
    service, _ = bridge
    resolve = AsyncMock(return_value="tenant-a")
    monkeypatch.setattr("app.services.tool_executor.resolve_bound_tenant_id", resolve)
    ctx, err = await ceo_chat_tools._acquire_pw_context(browser_work_key="orders", browser_lane="pc")
    assert err is None and ctx is not None
    resolve.assert_awaited_once()
    assert service.sessions.get("bb-pc").endpoint.metadata["aads_input_owner"] == ["tenant-a", "chat-a"]


async def test_owner_save_failure_denies_context(bridge, monkeypatch):
    service, _ = bridge
    session = service.sessions.get("bb-pc")
    monkeypatch.setattr(service.sessions, "touch", Mock(side_effect=OSError("read only")))
    monkeypatch.setattr(service, "ensure_work_session", AsyncMock(return_value=session))
    monkeypatch.setattr(service, "acquire_playwright_context", AsyncMock())
    ctx, error = await aads_adapter.acquire_browser_context(
        browser_work_key="orders", browser_lane="pc", tenant_id="tenant-a",
    )
    assert ctx is None and error == "bridge_session_owner_save_failed"
    assert "aads_input_owner" not in session.endpoint.metadata
    service.acquire_playwright_context.assert_not_awaited()


@pytest.mark.parametrize("params", [
    {"browser_lane": "pc", "browser_work_key": "orders"},
    {"browser_lane": "pc"},
    {"browser_session_id": "missing"},
])
async def test_pc_errors_never_acquire_headless(bridge, monkeypatch, params):
    service, _ = bridge
    monkeypatch.setattr(service, "ensure_work_session", AsyncMock(side_effect=RuntimeError("PC_AGENT_OFFLINE")))
    ctx, error = await aads_adapter.acquire_browser_context(prefer_headless=True, **params)
    assert ctx is None and error
    service._headless_fallback_context.assert_not_awaited()
    service._headless_work_context.assert_not_awaited()


async def test_launch_deadline_crosses_queue_and_timeout_stops_recovery(tmp_path, monkeypatch):
    service = BrowserBridgeService(sessions=SessionRegistry(state_dir=tmp_path))
    monkeypatch.setattr(service, "_route_pc_agent_via_active_api_first", lambda: True)
    route = AsyncMock(return_value={"status": "error", "error_code": "COMMAND_TIMEOUT"})
    monkeypatch.setattr(service, "_execute_pc_agent_route_via_active_api", route)
    budget, token = pc_agent_budget.begin_call_budget(10)
    try:
        with pytest.raises(BrowserBridgeError, match="COMMAND_TIMEOUT"):
            await service.ensure_pc_agent_cdp_session(work_key="orders")
        route.assert_awaited_once()
        params = route.await_args.kwargs["params"]
        assert 0 < params["upper_deadline_seconds"] <= 10
        assert 0 < params["deadline_epoch_seconds"] - time.time() <= 10
        budget.cancel()
        with pytest.raises(pc_agent_budget.PcAgentDeadlineExceeded):
            await service.ensure_pc_agent_cdp_session(work_key="orders")
        route.assert_awaited_once()
    finally:
        pc_agent_budget.end_call_budget(token)


@pytest.mark.parametrize("cancelled", [True, False])
async def test_active_api_never_retries_launch_after_cancel_or_timeout(tmp_path, monkeypatch, cancelled):
    service = BrowserBridgeService(sessions=SessionRegistry(state_dir=tmp_path))
    monkeypatch.setattr(service, "_route_pc_agent_via_active_api_first", lambda: True)
    monkeypatch.setattr(BrowserBridgeService, "_active_api_ports", staticmethod(lambda: ["8102"]))
    monkeypatch.setattr(BrowserBridgeService, "_active_api_route_urls", staticmethod(lambda port: [
        "http://active/route-execute", "http://other/route-execute",
    ]))
    budget, token = pc_agent_budget.begin_call_budget(10)

    def post(request, timeout):
        if cancelled:
            budget.cancel()
            raise OSError("disconnected")
        raise TimeoutError("timed out")

    send = Mock(side_effect=post)
    monkeypatch.setattr("app.browser_bridge.service.urllib.request.urlopen", send)
    try:
        if cancelled:
            with pytest.raises(pc_agent_budget.PcAgentDeadlineExceeded):
                await service.ensure_pc_agent_cdp_session(work_key="orders")
        else:
            with pytest.raises(BrowserBridgeError, match="timed out"):
                await service.ensure_pc_agent_cdp_session(work_key="orders")
        send.assert_called_once()
    finally:
        pc_agent_budget.end_call_budget(token)


@pytest.fixture
def chrome(monkeypatch, tmp_path):
    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(cdp.CDPSessionManager, "_sessions", {})
    monkeypatch.setattr(cdp, "_default_profile_root", lambda: str(tmp_path))
    monkeypatch.setattr(cdp, "_find_free_port", lambda: 9888)
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=ConnectionRefusedError()))
    monkeypatch.setattr(cdp.subprocess, "Popen", Mock(return_value=SimpleNamespace(pid=44)))
    monkeypatch.setattr(cdp, "_probe_cdp_version", AsyncMock(wraps=cdp._probe_cdp_version, return_value={
        "webSocketDebuggerUrl": "ws://127.0.0.1:9888/devtools/browser/fake",
    }))
    processes = []
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        process_iter=lambda fields: processes, NoSuchProcess=ProcessLookupError, CONN_LISTEN="LISTEN",
    ))
    return processes


def process(profile, *, listener=True, port=9888, pid=42):
    return SimpleNamespace(
        info={"name": "chrome.exe"}, pid=pid,
        cmdline=lambda: ["chrome.exe", f"--user-data-dir={profile}", f"--remote-debugging-port={port}"],
        net_connections=lambda kind: [
            SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(ip="127.0.0.1", port=port))
        ] if listener else [],
    )


@pytest.mark.parametrize("key,isolated", [("orders", True), ("extai-fixed-profile", False)])
async def test_reattach_exact_profile_outside_port_pool(chrome, key, isolated):
    params = {"work_key": key, "isolated_profile": isolated, "isolation_id": key}
    profile = cdp._resolve_profile_dir(params)
    chrome.append(process(profile))
    result = await cdp.browser_launch(params)
    assert result["status"] == "success"
    assert result["data"]["port"] == 9888
    assert cdp.CDPSessionManager.get_session(key).pid == 42
    cdp.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("reason", ["other-profile", "other-owner", "no-port", "no-listener", "no-cdp", "bank-host"])
async def test_reject_unverified_or_foreign_chrome(chrome, monkeypatch, reason):
    key = "yeoljeong-bank-shinhan-a" if reason == "bank-host" else "orders"
    params = {"work_key": key, "isolated_profile": True, "isolation_id": key, "port": 9888}
    profile = cdp._resolve_profile_dir(params)
    chrome.append(process(profile + "-other" if reason == "other-profile" else profile, listener=reason != "no-listener"))
    if reason == "no-port":
        chrome[0].cmdline = lambda: ["chrome.exe", f"--user-data-dir={profile}"]
    if reason == "other-owner":
        cdp.CDPSessionManager.register("other", 9888, profile)
    if reason == "no-cdp":
        cdp._probe_cdp_version.return_value = None
    if reason == "bank-host":
        monkeypatch.setattr(cdp, "_bank_work_key_port_matches_url", AsyncMock(return_value=False))
    result = await cdp.browser_launch(params)
    assert result["status"] == "error"
    assert result["data"]["error_code"] == ("CDP_PROFILE_OWNER_MISMATCH" if reason == "other-owner" else "CDP_PROFILE_UNVERIFIED")
    assert cdp.CDPSessionManager.get_session(key) is None
    cdp.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("params", [{"upper_deadline_seconds": 0}, {"deadline_epoch_seconds": 1}, {"command_timeout_seconds": 0}])
async def test_expired_command_never_probes_or_launches(chrome, params):
    result = await cdp.browser_launch({"work_key": "orders", **params})
    assert result["data"]["error_code"] == "COMMAND_TIMEOUT"
    cdp._probe_cdp_version.assert_not_awaited()
    cdp.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_expiry_during_probe_prevents_popen(chrome, monkeypatch, cancel):
    now = [10.0]
    monkeypatch.setattr(cdp, "_monotonic", lambda: now[0])

    async def probe(port):
        if cancel:
            asyncio.current_task().cancel()
        else:
            now[0] += 2

    cdp._probe_cdp_version.side_effect = probe
    task = asyncio.create_task(cdp.browser_launch({"work_key": "orders", "upper_deadline_seconds": 1}))
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert (await task)["data"]["error_code"] == "COMMAND_TIMEOUT"
    cdp._probe_cdp_version.assert_awaited_once()
    cdp.subprocess.Popen.assert_not_called()


async def test_unready_new_process_never_retries_on_another_port(chrome, monkeypatch):
    cdp._probe_cdp_version.return_value = None
    monkeypatch.setattr(cdp, "_wait_cdp_ready", AsyncMock(return_value=None))
    result = await cdp.browser_launch({"work_key": "orders", "dynamic_port": True})
    assert result["data"]["error_code"] == "COMMAND_TIMEOUT"
    cdp.subprocess.Popen.assert_called_once()
    cdp._probe_cdp_version.assert_awaited_once()


@pytest.mark.parametrize("pinned", [True, False])
async def test_recipe_uses_trusted_owner_and_work_key(bridge, pinned, monkeypatch):
    monkeypatch.setattr(BrowserBridgeService, "_local_agent_online", staticmethod(lambda session: True))
    from app.services.work_recipe.executor import BrowserRecipeExecutor

    service, _ = bridge
    session = service.sessions.get("bb-pc")
    if pinned:
        session.endpoint.metadata["aads_input_owner"] = ["tenant-a", "chat-a"]
        service.sessions.touch(session)
    executor = BrowserRecipeExecutor(
        browser_session_id="bb-pc" if pinned else None,
        browser_work_key="orders", tenant_id="tenant-a",
    )
    page = await executor._get_page({
        "context": {"server_access_blocked": True},
        "tenant_id": "untrusted", "browser_work_key": "untrusted",
    })
    assert page is (await service.acquire_playwright_context("bb-pc"))[0].pages[0]
    assert session.endpoint.metadata["aads_input_owner"] == ["tenant-a", "chat-a"]
    service.ensure_pc_agent_cdp_session.assert_not_awaited()
    service._headless_fallback_context.assert_not_awaited()
    service._headless_work_context.assert_not_awaited()


async def test_recipe_acquire_timeout_blocks_late_launch(bridge, monkeypatch):
    from app.services.work_recipe.executor import BrowserRecipeExecutor

    service, _ = bridge
    monkeypatch.setattr(aads_adapter, "PC_AGENT_BROWSER_TOTAL_TIMEOUT_SECONDS", 0.02)
    late_attempt = Mock()

    async def delayed_acquisition(**kwargs):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            with pytest.raises(pc_agent_budget.PcAgentDeadlineExceeded):
                pc_agent_budget.ensure_open("browser_launch")
            late_attempt()
            raise

    monkeypatch.setattr(service, "ensure_work_session", delayed_acquisition)
    executor = BrowserRecipeExecutor(browser_work_key="orders", tenant_id="tenant-a")
    with pytest.raises(BrowserBridgeError, match="pc_agent_browser_timeout"):
        await executor._get_page({"context": {"server_access_blocked": True}})
    late_attempt.assert_called_once()
    assert pc_agent_budget.current_call_budget() is None


async def test_other_profile_busy_port_skipped_after_restart(chrome, monkeypatch):
    params = {"work_key": "orders", "isolated_profile": True, "isolation_id": "orders",
              "preferred_port": 9888, "dynamic_port": True}
    chrome.append(process(cdp._resolve_profile_dir({**params, "isolation_id": "bank"})))
    monkeypatch.setattr(cdp, "_terminate_browser_process", Mock())
    monkeypatch.setattr(cdp, "browser_navigate", AsyncMock())
    cdp._probe_cdp_version.side_effect = lambda port: {"webSocketDebuggerUrl": "ws://fake"} if port == 9888 else None

    async def ready(port, timeout):
        chrome.append(process(cdp._resolve_profile_dir(params), port=port, pid=44))
        return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/new"}

    monkeypatch.setattr(cdp, "_wait_cdp_ready", ready)
    result = await cdp.browser_launch(params)
    assert result["status"] == "success", result
    assert result["data"]["port"] != 9888
    cdp.subprocess.Popen.assert_called_once()
    assert cdp.CDPSessionManager.get_session("orders").pid == 44
    assert cdp.CDPSessionManager.get_by_port(9888) is None
    cdp.subprocess.Popen.reset_mock()
    cdp.CDPSessionManager._sessions.clear()
    cdp._probe_cdp_version.side_effect = None
    cdp._probe_cdp_version.return_value = {
        "webSocketDebuggerUrl": result["data"]["websocket_debugger_url"],
    }
    attached = await cdp.browser_launch(params)
    assert attached["data"]["port"] == result["data"]["port"]
    cdp.subprocess.Popen.assert_not_called()
    cdp._terminate_browser_process.assert_not_called()
    cdp.browser_navigate.assert_not_awaited()


async def test_foreign_listener_after_popen_is_never_adopted(chrome, monkeypatch):
    cdp._probe_cdp_version.return_value = None
    monkeypatch.setattr(cdp, "_wait_cdp_ready", AsyncMock(return_value={"webSocketDebuggerUrl": "ws://foreign"}))
    result = await cdp.browser_launch({"work_key": "orders", "isolated_profile": True, "isolation_id": "orders"})
    assert result["data"]["error_code"] == "CDP_PROFILE_UNVERIFIED"
    cdp.subprocess.Popen.assert_called_once()
    assert not cdp.CDPSessionManager.get_all()


@pytest.mark.parametrize("lookup", ["port", "probe", "process", "listener", "name"])
async def test_access_denied_blocks_launch(chrome, monkeypatch, lookup):
    class AccessDenied(Exception):
        pass

    params = {"work_key": "orders", "isolated_profile": True, "isolation_id": "orders"}
    cdp._probe_cdp_version.return_value = None
    monkeypatch.setattr(cdp, "_wait_cdp_ready", AsyncMock(return_value={"webSocketDebuggerUrl": "ws://new"}))
    if lookup == "port":
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=PermissionError()))
    elif lookup == "probe":
        cdp._probe_cdp_version.side_effect = PermissionError()
    elif lookup == "process":
        sys.modules["psutil"].process_iter = Mock(side_effect=AccessDenied())
    elif lookup == "name":
        chrome.append(SimpleNamespace(info={"name": None}))
    else:
        chrome.append(process(cdp._resolve_profile_dir(params)))
        chrome[0].net_connections = Mock(side_effect=AccessDenied())
    result = await cdp.browser_launch(params)
    assert result["status"] == "error"
    assert result["data"]["error_code"] == "CDP_PROFILE_UNVERIFIED"
    cdp.subprocess.Popen.assert_not_called()
    assert not cdp.CDPSessionManager.get_all()


async def test_denied_cdp_query_keeps_session_and_blocks_launch(chrome, monkeypatch):
    from urllib.error import URLError

    params = {"work_key": "orders", "isolated_profile": True, "isolation_id": "orders"}
    profile = cdp._resolve_profile_dir(params)
    chrome.append(process(profile))
    session = cdp.CDPSessionManager.register("orders", 9888, profile, pid=42)
    from unittest.mock import DEFAULT

    cdp._probe_cdp_version.return_value = DEFAULT
    monkeypatch.setattr(cdp, "_http_get_json", AsyncMock(side_effect=URLError(PermissionError())))
    for command in (cdp.browser_launch, cdp.browser_health):
        result = await command(params)
        assert result["data"]["error_code"] == "CDP_PROFILE_UNVERIFIED"
    assert cdp.CDPSessionManager.get_session("orders") is session
    cdp.subprocess.Popen.assert_not_called()


async def test_launch_without_python311_timeout(chrome, monkeypatch):
    monkeypatch.delattr(asyncio, "timeout", raising=False)
    params = {"work_key": "orders", "isolated_profile": True, "isolation_id": "orders"}
    chrome.append(process(cdp._resolve_profile_dir(params)))
    result = await cdp.browser_launch(params)
    assert result["status"] == "success"
    cdp.subprocess.Popen.assert_not_called()
