from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.api import pc_agent


LOCAL_AGENTS = [
    {"agent_id": "local-a", "user_id": "user-a", "status": "online"},
    {"agent_id": "local-b", "user_id": "user-b", "status": "online"},
]
PEER_AGENTS = [
    {"agent_id": "peer-a", "user_id": "user-a", "status": "online"},
    {"agent_id": "peer-b", "user_id": "user-b", "status": "online"},
]


def make_request(headers=None, host="172.18.0.1"):
    return SimpleNamespace(headers=headers or {}, cookies={}, client=SimpleNamespace(host=host))


@pytest.fixture
def scope_mocks(monkeypatch):
    monkeypatch.delenv("AADS_MONITOR_KEY", raising=False)
    monkeypatch.setattr(pc_agent, "_resolve_requester_auth_payload", Mock(return_value=None))
    peer = AsyncMock(return_value={"agents": PEER_AGENTS, "online_count": 2})
    monkeypatch.setattr(pc_agent, "_request_peer_fallback_json", peer)
    monkeypatch.setattr(pc_agent.pc_agent_manager, "list_agent_statuses", Mock(return_value=LOCAL_AGENTS))
    monkeypatch.setattr(pc_agent.pc_agent_manager, "list_agents", Mock(return_value=[]))
    monkeypatch.setattr(pc_agent, "_flush_pending_reload_disconnects", AsyncMock())
    monkeypatch.setattr(pc_agent, "_ensure_offline_monitor", Mock())
    return peer


@pytest.mark.asyncio
async def test_status_scopes_both_slots_to_user(scope_mocks):
    pc_agent._resolve_requester_auth_payload.return_value = {"sub": "user-a"}
    result = await pc_agent.pc_agent_status(make_request({"x-real-ip": "203.0.113.1"}))
    assert [agent["agent_id"] for agent in result["agents"]] == ["local-a", "peer-a"]
    assert result["online_count"] == 2
    assert scope_mocks.await_args.kwargs["owner_user_id"] == "user-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_available", [False, True])
async def test_status_for_user_without_agents(scope_mocks, peer_available):
    pc_agent._resolve_requester_auth_payload.return_value = {"sub": "user-c"}
    if not peer_available:
        scope_mocks.return_value = None
    result = await pc_agent.pc_agent_status(make_request({"x-real-ip": "203.0.113.1"}))
    assert result["agents"] == []
    assert result["online_count"] == 0
    assert result["total_count"] == 0
    assert result["status"] == "offline"


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_headers", [
    {},
    {pc_agent._PEER_FALLBACK_HEADER: "1"},
    {pc_agent._PEER_OWNER_HEADER: "user-a"},
    {pc_agent._PEER_FALLBACK_HEADER: "1", pc_agent._PEER_OWNER_HEADER: "user-a"},
])
async def test_status_for_unauthenticated_forwarded_request(scope_mocks, extra_headers):
    result = await pc_agent.pc_agent_status(make_request({"x-real-ip": "203.0.113.1", **extra_headers}))
    assert result["agents"] == []
    assert result["online_count"] == 0
    assert scope_mocks.await_args.kwargs["owner_user_id"] == ""


@pytest.mark.asyncio
async def test_status_for_admin_includes_both_slots(scope_mocks):
    pc_agent._resolve_requester_auth_payload.return_value = {"sub": "admin", "is_admin": True}
    result = await pc_agent.pc_agent_status(make_request({"x-forwarded-for": "203.0.113.1"}))
    assert [agent["agent_id"] for agent in result["agents"]] == ["local-a", "local-b", "peer-a", "peer-b"]
    assert result["online_count"] == 4
    assert scope_mocks.await_args.kwargs["owner_user_id"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("owner, expected", [
    ("", ["local-a", "local-b", "peer-a", "peer-b"]),
    ("user-a", ["local-a", "peer-a"]),
])
async def test_status_for_direct_internal_request(scope_mocks, owner, expected):
    headers = {pc_agent._PEER_FALLBACK_HEADER: "1", pc_agent._PEER_OWNER_HEADER: owner} if owner else {}
    result = await pc_agent.pc_agent_status(make_request(headers))
    assert [agent["agent_id"] for agent in result["agents"]] == expected
    assert scope_mocks.await_args.kwargs["owner_user_id"] == owner


@pytest.mark.asyncio
@pytest.mark.parametrize("header", pc_agent._PROXY_FORWARD_HEADERS)
@pytest.mark.parametrize("peer_header", [False, True])
async def test_health_for_forwarded_request(scope_mocks, header, peer_header):
    headers = {header: "present"}
    if peer_header:
        headers[pc_agent._PEER_FALLBACK_HEADER] = "1"
    pc_agent.pc_agent_manager.list_agents.return_value = [object(), object()]
    assert await pc_agent.pc_agent_health(make_request(headers)) == {"connected": 2}
    scope_mocks.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("header", pc_agent._PROXY_FORWARD_HEADERS)
@pytest.mark.parametrize("peer_header", [False, True])
async def test_health_for_forwarded_request_with_peer_result(scope_mocks, header, peer_header):
    headers = {header: "present"}
    if peer_header:
        headers[pc_agent._PEER_FALLBACK_HEADER] = "1"
    scope_mocks.return_value = {"connected": "3", "agents": [{"agent_id": "peer-a"}]}
    assert await pc_agent.pc_agent_health(make_request(headers)) == {"connected": 3}


@pytest.mark.asyncio
async def test_health_for_public_direct_request(scope_mocks):
    pc_agent.pc_agent_manager.list_agents.return_value = [object()]
    assert await pc_agent.pc_agent_health(make_request(host="203.0.113.1")) == {"connected": 1}
    pc_agent.pc_agent_manager.list_agents.return_value = []
    scope_mocks.return_value = {"connected": 2, "agents": [{"agent_id": "peer-a"}]}
    assert await pc_agent.pc_agent_health(make_request(host="203.0.113.1")) == {"connected": 2}


@pytest.mark.asyncio
async def test_health_for_direct_internal_request_keeps_details(scope_mocks):
    heartbeat = datetime(2026, 1, 1, tzinfo=timezone.utc)
    pc_agent.pc_agent_manager.list_agents.return_value = [
        SimpleNamespace(agent_id="local-a", hostname="host-a", last_heartbeat=heartbeat)
    ]
    assert await pc_agent.pc_agent_health(make_request(host="127.0.0.1")) == {
        "connected": 1,
        "agents": [{"agent_id": "local-a", "hostname": "host-a", "last_heartbeat": heartbeat.isoformat()}],
    }
