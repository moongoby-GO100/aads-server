from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api.pc_agent import _event_metadata_dict
from app.browser_bridge import aads_adapter
from app.browser_bridge.models import BrowserEndpoint, BrowserEndpointKind, BrowserBridgeSession
from app.browser_bridge.registry import SessionRegistry
from app.browser_bridge.service import BrowserBridgeService


ROOT = Path(__file__).resolve().parents[2]


def _load_shell_module():
    spec = importlib.util.spec_from_file_location(
        "pc_agent_shell_recovery_test", ROOT / "pc_agent" / "commands" / "shell.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_shell_command_wait_is_offloaded_from_websocket_loop(monkeypatch) -> None:
    shell = _load_shell_module()
    calls: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    async def fake_to_thread(func, *args, **kwargs):  # noqa: ANN001
        calls.append((func, args, kwargs))
        await asyncio.sleep(0)
        return SimpleNamespace(stdout="ok", stderr="", returncode=0)

    monkeypatch.setattr(shell.asyncio, "to_thread", fake_to_thread)

    result = await shell.execute({"command": "echo ok"})

    assert result["status"] == "success"
    assert result["data"]["output"] == "ok"
    assert calls[0][0] is shell._run_shell_command
    assert calls[0][1][0] == "echo ok"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"worker_connected": True}, {"worker_connected": True}),
        ('{"worker_connected": false}', {"worker_connected": False}),
        ("not-json", {"raw": "not-json"}),
        (None, {}),
    ],
)
def test_event_metadata_dict_accepts_jsonb_dict_or_string(raw, expected) -> None:  # noqa: ANN001
    assert _event_metadata_dict(raw) == expected


@pytest.mark.asyncio
async def test_work_session_failure_never_uses_headless_fallback(monkeypatch) -> None:
    headless_calls = []

    class FakeService:
        sessions = SimpleNamespace(find_by_work_key=lambda key: None)

        async def ensure_work_session(self, **_kwargs):
            raise RuntimeError("PC_AGENT_OFFLINE")

        async def _headless_fallback_context(self):
            headless_calls.append(True)

    monkeypatch.setattr(aads_adapter, "get_browser_bridge_service", FakeService)

    context, error = await aads_adapter.acquire_browser_context(
        browser_work_key="auth-recovery",
        url="https://aads.newtalk.kr/login",
        browser_lane="pc",
    )

    assert context is None
    assert "PC_AGENT_OFFLINE" in error
    assert headless_calls == []


@pytest.mark.asyncio
async def test_url_only_browser_context_bypasses_active_local_agent(monkeypatch) -> None:
    headless_context = object()

    class FakeService:
        async def _headless_fallback_context(self):
            return headless_context

        async def _evict_idle_headless_work_contexts(self, _ttl):
            return None

        async def _headless_work_context(self, _scope_key):
            return headless_context

        def _mark_headless_work_context_used(self, _scope_key):
            return None

        async def acquire_playwright_context(self, **_kwargs):
            raise AssertionError("URL-only capture must not select the active Browser Bridge session")

    monkeypatch.setattr(aads_adapter, "get_browser_bridge_service", FakeService)

    context, error = await aads_adapter.acquire_browser_context(prefer_headless=True)

    assert context is headless_context
    assert error is None


@pytest.mark.asyncio
async def test_explicit_browser_context_identifiers_keep_bridge_routing(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class FakeService:
        sessions = SimpleNamespace(get=lambda sid: None, find_by_work_key=lambda key: None, touch=lambda session: None)

        async def acquire_playwright_context(self, **kwargs):
            calls.append(kwargs)
            return object(), None

        async def ensure_work_session(self, **_kwargs):
            return SimpleNamespace(session_id="bb-work", endpoint=SimpleNamespace(metadata={}))

    monkeypatch.setattr(aads_adapter, "get_browser_bridge_service", FakeService)

    session_context, session_error = await aads_adapter.acquire_browser_context(
        browser_session_id="bb-explicit",
        prefer_headless=True,
    )
    from app.services.tool_executor import current_chat_session_id

    token = current_chat_session_id.set("chat-pc")
    try:
        work_context, work_error = await aads_adapter.acquire_browser_context(
            browser_work_key="explicit-work",
            prefer_headless=True,
            browser_lane="pc",
            tenant_id="tenant-pc",
        )
    finally:
        current_chat_session_id.reset(token)

    assert session_context is not None
    assert session_error is None
    assert work_context is not None
    assert work_error is None
    assert calls == [{"session_id": "bb-explicit"}, {"session_id": "bb-work"}]


def test_offline_local_agent_session_is_not_reused(monkeypatch) -> None:
    monkeypatch.setattr(BrowserBridgeService, "_active_api_ports", lambda: [])
    session = BrowserBridgeSession(
        session_id="bb-offline",
        label="offline PC",
        endpoint=BrowserEndpoint(
            kind=BrowserEndpointKind.LOCAL_AGENT,
            url="local-agent://ceo-pc/9222",
            metadata={"agent_id": "ceo-pc", "port": 9222},
        ),
        registered_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        "app.services.pc_agent_manager.pc_agent_manager.get_agent",
        lambda _agent_id: None,
    )

    assert BrowserBridgeService._local_agent_online(session) is False


@pytest.mark.asyncio
async def test_work_session_recreates_when_bound_agent_differs(tmp_path, monkeypatch) -> None:
    service = BrowserBridgeService(sessions=SessionRegistry(state_dir=tmp_path))
    work_key = "yeoljeong-bank-shinhan-business-mia"
    old_session = BrowserBridgeSession(
        session_id="bb-old",
        label="old DESKTOP bank session",
        endpoint=BrowserEndpoint(
            kind=BrowserEndpointKind.LOCAL_AGENT,
            url=None,
            metadata={
                "agent_id": "desktop-agent",
                "port": "9555",
                "last_url": "https://bank.shinhan.com/rib/easy/index.jsp#210000000000",
                "work_key": work_key,
            },
        ),
        registered_at=datetime.now(timezone.utc),
        work_key=work_key,
    )
    service.sessions.register(old_session)
    monkeypatch.setattr(service, "_session_reusable", lambda _session: True)

    captured: dict[str, object] = {}

    async def fake_ensure_pc_agent_cdp_session(**kwargs):
        captured.update(kwargs)
        new_session = BrowserBridgeSession(
            session_id="bb-new",
            label=str(kwargs["label"]),
            endpoint=BrowserEndpoint(
                kind=BrowserEndpointKind.LOCAL_AGENT,
                url=None,
                metadata={
                    "agent_id": kwargs["agent_id"],
                    "port": str(kwargs["preferred_port"]),
                    "last_url": kwargs["url"],
                    "work_key": kwargs["work_key"],
                },
            ),
            registered_at=datetime.now(timezone.utc),
            work_key=str(kwargs["work_key"]),
        )
        return service.sessions.register(new_session)

    monkeypatch.setattr(service, "ensure_pc_agent_cdp_session", fake_ensure_pc_agent_cdp_session)

    session = await service.ensure_work_session(
        work_key=work_key,
        label="신한은행 기업 간편계좌 미아점",
        agent_id="danharoo-agent",
        url="https://bank.shinhan.com/rib/easy/index.jsp#210000000000",
        preferred_port=9333,
    )

    assert session.session_id == "bb-new"
    assert captured["agent_id"] == "danharoo-agent"
    assert captured["work_key"] == work_key
    retired = service.sessions.get("bb-old")
    assert retired is not None
    assert retired.work_key == ""
    assert retired.endpoint.metadata["stale"] is True
    assert retired.endpoint.metadata["stale_reason"] == "agent_mismatch"
