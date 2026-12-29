"""Offline reservation-to-Codex-HOME integration regression tests."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import model_roles, model_selector as ms
from app.services import patrol_model_routing as routing
from app.services import subscription_quota as quota
from scripts import claude_relay_server as relay


class Lease:
    def __init__(self, *args):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def attach_proc(self, *args):
        pass


class Response:
    def __init__(self, *args, **kwargs):
        self.prepared = True
        self.data = []


class Process:
    pid = 1
    returncode = 0
    stdout = object()
    stderr = None

    def __init__(self):
        self.stdin = self

    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bound", "missing", "invalid", "legacy"])
async def test_reservation_reaches_exact_cli_account(monkeypatch, tmp_path, case):
    accounts = tmp_path / "accounts"
    for name in ("default", "reserved"):
        home = accounts / name
        home.mkdir(parents=True)
        (home / "auth.json").write_text('{}')
    if case == "missing":
        (accounts / "reserved" / "auth.json").unlink()
    monkeypatch.setattr(relay, "_CODEX_ACCOUNTS_ROOT", accounts)
    monkeypatch.setattr(relay, "_CODEX_HOME_ROOT", tmp_path / "homes")
    monkeypatch.setattr(relay, "_SemaphoreLease", Lease)
    monkeypatch.setattr(relay, "_resolve_cli_command", lambda *_: {"argv": ["dummy"]})
    monkeypatch.setattr(relay, "_preflight_cli_command", lambda *_: {"ok": True})
    monkeypatch.setattr(relay, "_load_mcp_template", lambda *_: {"mcpServers": {}})
    monkeypatch.setattr(relay, "_resolve_aads_tools_cfg", AsyncMock(return_value=({"command": "dummy"}, {}, [])))
    monkeypatch.setattr(relay, "_resolve_codex_cwd", lambda *_: str(tmp_path))
    monkeypatch.setattr(relay, "_materialize_codex_image_attachments", lambda *_: [])
    monkeypatch.setattr(relay, "_OS_TIMEOUT_ENABLED", False)
    monkeypatch.setattr(relay, "_turn_env", lambda *_: {})
    monkeypatch.setattr(ms, "_log_oauth_usage", lambda *args, **kwargs: None)
    monkeypatch.setattr(relay.web, "StreamResponse", Response)
    monkeypatch.setattr(relay, "_stream_prepare", AsyncMock())
    monkeypatch.setattr(relay, "_stream_write_eof", AsyncMock())

    async def write(response, data):
        response.data.append(data)

    async def lines(*args, **kwargs):
        yield b'{"type":"message.delta","delta":"ok"}'
        yield b'{"type":"turn.completed","usage":{}}'

    monkeypatch.setattr(relay, "_stream_write", write)
    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    spawn = AsyncMock(return_value=Process())
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)
    requests = []

    async def transport(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"codex_strict_account": case != "legacy"})
        body = json.loads(request.content)
        requests.append(body)
        req = AsyncMock()
        req.json.return_value = body
        response = await relay.handle_codex_stream(req)
        return httpx.Response(200, content=b"".join(response.data))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw))
    monkeypatch.setattr(ms, "_CLAUDE_RELAY_URL", "http://relay.invalid")
    monkeypatch.setattr(ms, "_load_relay_shared_secret", lambda: "")
    monkeypatch.setattr(ms, "_resolve_codex_project", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_codex_account_order_for_project", AsyncMock(return_value=["default", "reserved"]))
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_roles, "role_map_list", lambda _: {})
    model = "gpt-6.3-astra"
    row = {"provider": "codex", "model_id": model, "metadata": {"execution_backend": "codex_cli"},
           "is_active": True, "is_executable": True, "verification_status": "verified"}
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=[row]))
    monkeypatch.setattr(routing, "_catalog", AsyncMock(return_value={model}))
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)
    windows = [quota.WindowObservation(period=period, used_percent=20, collected_at=now)
               for period in ("weekly", "five-hour")]
    group = quota.resolve_model_group("codex", model)[0]
    observations = [quota.AccountObservation(provider="codex", account_ref="codex:" + name,
                    priority=priority, state="ok", groups={group: windows}, observed_at=now, source="mock")
                    for priority, name in enumerate(("reserved", "default"), 1)]

    class Provider:
        async def fetch(self, provider, *, now):
            return observations

    manager = quota.SubscriptionQuotaManager(observation_provider=Provider(),
                store=quota.InMemoryReservationStore(), clock=lambda: now)
    reservations = []

    async def reserve(**kwargs):
        result = await manager.reserve_subscription(**kwargs)
        reservations.append((kwargs, result.copy()))
        if case == "invalid" and result["allowed"]:
            result["account_ref"] = "codex:invalid"
        return result

    finish = AsyncMock(wraps=manager.finish_subscription)
    monkeypatch.setattr(quota, "reserve_subscription", reserve)
    monkeypatch.setattr(quota, "finish_subscription", finish)
    events = [e async for e in routing.stream_patrol(model, "codex", "system", [{"role": "user", "content": "test"}], None, "session", pinned=True)]
    assert reservations[0][1]["account_ref"] == "codex:reserved"
    if case == "missing" and spawn.await_count:
        assert [request["account_order"] for request in requests] == [["reserved"], ["default"]]
        home = Path(spawn.await_args.kwargs["env"]["CODEX_HOME"])
        assert (home / "auth.json").resolve() == accounts / "default" / "auth.json"
    if case != "bound":
        spawn.assert_not_awaited()
    finish.assert_awaited_once()
    assert finish.await_args.kwargs["reservation_id"] == reservations[0][1]["reservation_id"]
    assert reservations[0][0]["allowed_accounts"] == frozenset({"codex:default", "codex:reserved"})
    if case == "bound":
        assert len(requests) == 1
        assert requests[0]["account_order"] == ["reserved"] and requests[0]["strict_account"] is True
        spawn.assert_awaited_once()
        codex_home = Path(spawn.await_args.kwargs["env"]["CODEX_HOME"])
        assert (codex_home / "auth.json").is_symlink()
        assert (codex_home / "auth.json").resolve() == accounts / "reserved" / "auth.json"
        assert finish.await_args.kwargs["outcome"] == "consumed"
        assert events[-1]["type"] == "done"
    else:
        spawn.assert_not_awaited()
        assert events[-1]["type"] == "error"
        if case == "missing":
            assert requests[0]["account_order"] == ["reserved"] and requests[0]["strict_account"] is True
        else:
            assert requests == []
        assert finish.await_args.kwargs["outcome"] == "cancelled"


@pytest.mark.asyncio
async def test_weekly_only_observation_blocks_codex_and_selects_next(monkeypatch):
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)
    monkeypatch.setattr(quota, "_llm_keys_helpers", lambda: (lambda *args: "ok", None, lambda *args: False))
    row = {"key_name": "reserved", "is_active": True, "priority": 1, "used_percent": 20,
           "window_minutes": 10080, "snapshot_at": now, "resets_at": now + timedelta(days=1)}
    usage = {"fetched_at": int(now.timestamp()), "accounts": [{"key_name": "reserved", "ok": True,
             "limits": [{"limit_id": "codex", "primary": {"window_minutes": 10080, "used_percent": 20,
                        "resets_at_epoch": int((now + timedelta(days=1)).timestamp())}}]}]}
    observations = quota.adapt_codex_observations([row], relay_usage=usage, now=now)

    class Provider:
        async def fetch(self, provider, *, now):
            return observations

    manager = quota.SubscriptionQuotaManager(observation_provider=Provider(), store=quota.InMemoryReservationStore(), clock=lambda: now)
    monkeypatch.setattr(ms, "_session_project_key", AsyncMock(return_value="AADS"))
    monkeypatch.setattr(ms, "_codex_account_order_for_project", AsyncMock(return_value=["reserved"]))
    monkeypatch.setattr(model_roles, "_snapshot", {})
    monkeypatch.setattr(model_roles, "_snapshot_expires", float("inf"))
    monkeypatch.setattr(model_roles, "role_map_list", lambda _: {})
    codex, next_model = "gpt-6.3-astra", "gemini-4-neon-medium"
    rows = [{"provider": p, "model_id": m, "metadata": {"execution_backend": b}, "is_active": True,
             "is_executable": True, "verification_status": "verified"} for p, m, b in
            [("codex", codex, "codex_cli"), ("antigravity", next_model, "antigravity_cli")]]
    monkeypatch.setattr(ms, "_list_registered_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(routing, "_catalog", AsyncMock(side_effect=[{codex}, {next_model}]))
    # The second candidate is a synthetic provider; no external execution occurs.
    async def accounts(provider, project):
        return {"codex:reserved"} if provider == "codex" else {"antigravity:host"}

    monkeypatch.setattr(routing, "_accounts", accounts)
    results = []

    async def reserve_next(**kwargs):
        if kwargs["provider"] == "codex":
            result = await manager.reserve_subscription(**kwargs)
            results.append(result)
            return result
        return {"allowed": True, "account_ref": "antigravity:host", "reservation_id": "next", "group": quota.resolve_model_group("antigravity", next_model)[0]}

    async def next_stream(*args, **kwargs):
        yield {"type": "done"}

    monkeypatch.setattr(quota, "reserve_subscription", reserve_next)
    finish = AsyncMock()
    monkeypatch.setattr(quota, "finish_subscription", finish)
    monkeypatch.setattr(ms, "_stream_antigravity_relay_once", next_stream)
    codex_call = AsyncMock()
    monkeypatch.setattr(ms, "_stream_codex_relay_once", codex_call)
    events = [e async for e in routing.stream_patrol(codex, "codex", "system", [], None, "session", pinned=False)]
    assert not results[0]["allowed"] and results[0]["reason"] == "incomplete_codex_limit"
    codex_call.assert_not_called()
    finish.assert_awaited_once_with(reservation_id="next", outcome="consumed")
    assert events[-1]["type"] == "done"
