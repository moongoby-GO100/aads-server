from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import pc_agent
from app.core import db_pool


ONLINE_AGENTS = [
    {"agent_id": "local-a", "status": "online"},
    {"agent_id": "local-b", "status": "online"},
]


def make_request(headers=None, host="172.18.0.1"):
    return SimpleNamespace(headers=headers or {}, cookies={}, client=SimpleNamespace(host=host))


class _Connection:
    async def fetch(self, _query):
        return []


class _Acquire:
    async def __aenter__(self):
        return _Connection()

    async def __aexit__(self, *_exc_info):
        return None


class _Pool:
    def acquire(self):
        return _Acquire()


@pytest.fixture
def diagnostics_mocks(monkeypatch):
    monkeypatch.delenv("AADS_MONITOR_KEY", raising=False)
    monkeypatch.setattr(pc_agent, "_resolve_requester_auth_payload", Mock(return_value=None))
    monkeypatch.setattr(pc_agent, "_request_peer_fallback_json", AsyncMock(return_value=None))
    monkeypatch.setattr(pc_agent, "_flush_pending_reload_disconnects", AsyncMock())
    monkeypatch.setattr(pc_agent.pc_agent_manager, "list_agent_statuses", Mock(return_value=ONLINE_AGENTS))
    pool_getter = Mock(return_value=_Pool())
    monkeypatch.setattr(db_pool, "get_pool", pool_getter)
    return pool_getter


@pytest.mark.asyncio
@pytest.mark.parametrize("forward_header", pc_agent._PROXY_FORWARD_HEADERS)
async def test_forwarded_regular_user_is_forbidden_before_diagnostics_work(
    diagnostics_mocks, forward_header
):
    pc_agent._resolve_requester_auth_payload.return_value = {"sub": "user-a"}

    with pytest.raises(HTTPException) as exc_info:
        await pc_agent.pc_agent_diagnostics(make_request({forward_header: "203.0.113.10"}))

    assert exc_info.value.status_code == 403
    diagnostics_mocks.assert_not_called()
    pc_agent._flush_pending_reload_disconnects.assert_not_awaited()
    pc_agent._request_peer_fallback_json.assert_not_awaited()
    pc_agent.pc_agent_manager.list_agent_statuses.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_headers",
    [
        {},
        {
            pc_agent._PEER_FALLBACK_HEADER: "1",
            pc_agent._PEER_OWNER_HEADER: "user-a",
        },
    ],
)
async def test_forwarded_request_without_login_is_unauthorized(diagnostics_mocks, extra_headers):
    with pytest.raises(HTTPException) as exc_info:
        await pc_agent.pc_agent_diagnostics(
            make_request({"x-forwarded-for": "203.0.113.10", **extra_headers})
        )

    assert exc_info.value.status_code == 401
    diagnostics_mocks.assert_not_called()
    pc_agent._request_peer_fallback_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_direct_request_without_login_is_unauthorized(diagnostics_mocks):
    with pytest.raises(HTTPException) as exc_info:
        await pc_agent.pc_agent_diagnostics(make_request(host="203.0.113.10"))

    assert exc_info.value.status_code == 401
    diagnostics_mocks.assert_not_called()


@pytest.mark.asyncio
async def test_forwarded_admin_receives_full_diagnostics(diagnostics_mocks):
    pc_agent._resolve_requester_auth_payload.return_value = {"sub": "admin-a", "is_admin": True}

    result = await pc_agent.pc_agent_diagnostics(make_request({"x-forwarded-for": "203.0.113.10"}))

    assert result["online_agents"] == ONLINE_AGENTS
    diagnostics_mocks.assert_called_once_with()
    pc_agent._request_peer_fallback_json.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "internal_request",
    [
        make_request(host="127.0.0.1"),
        make_request({pc_agent._PEER_FALLBACK_HEADER: "1"}),
    ],
)
async def test_direct_internal_request_receives_full_diagnostics(diagnostics_mocks, internal_request):
    result = await pc_agent.pc_agent_diagnostics(internal_request)

    assert result["online_agents"] == ONLINE_AGENTS
    diagnostics_mocks.assert_called_once_with()
    pc_agent._request_peer_fallback_json.assert_awaited_once()
