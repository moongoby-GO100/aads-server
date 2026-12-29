"""A large Codex prompt must not become an OS argv or a broken HTTP stream."""

import asyncio
import errno
import json
from unittest.mock import AsyncMock

import pytest

from scripts import claude_relay_server as relay


class FakeLease:
    def __init__(self, *args):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def attach_proc(self, *args):
        pass


class FakeResponse:
    def __init__(self, *args, **kwargs):
        self.prepared = True


class FakeStdin:
    def __init__(self):
        self.writes = []
        self.closed = False

    def write(self, value):
        self.writes.append(value)

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self):
        self.pid = 123
        self.returncode = 0
        self.stdin = FakeStdin()
        self.stdout = object()
        self.stderr = None


def setup_relay(monkeypatch):
    monkeypatch.setattr(relay, "_SemaphoreLease", FakeLease)
    monkeypatch.setattr(relay, "_resolve_cli_command", lambda *_: {"argv": ["codex"], "mode": "test"})
    monkeypatch.setattr(relay, "_preflight_cli_command", lambda *_: {"ok": True})
    monkeypatch.setattr(relay, "_load_mcp_template", lambda *_: {"mcpServers": {}})
    monkeypatch.setattr(
        relay, "_resolve_aads_tools_cfg",
        AsyncMock(return_value=({"command": "true"}, {"path_mode": "test"}, [])),
    )
    monkeypatch.setattr(relay, "_build_codex_home", lambda *args, **kwargs: "/tmp")
    monkeypatch.setattr(relay, "_resolve_codex_cwd", lambda *_: "/tmp")
    monkeypatch.setattr(relay, "_materialize_codex_image_attachments", lambda *args: [])
    monkeypatch.setattr(relay, "_OS_TIMEOUT_ENABLED", False)
    monkeypatch.setattr(relay.web, "StreamResponse", FakeResponse)
    monkeypatch.setattr(relay, "_stream_prepare", AsyncMock())
    writer = AsyncMock()
    eof = AsyncMock()
    monkeypatch.setattr(relay, "_stream_write", writer)
    monkeypatch.setattr(relay, "_stream_write_eof", eof)
    return writer, eof


@pytest.mark.asyncio
async def test_large_prompt_is_sent_via_stdin_not_argv(monkeypatch):
    setup_relay(monkeypatch)
    process = FakeProcess()
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)

    async def lines(*args, **kwargs):
        yield json.dumps({"type": "turn.completed", "usage": {}}).encode()

    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    prompt = "가" * 50000
    request = AsyncMock()
    request.json.return_value = {"model": "gpt-6-astra", "messages_text": prompt, "session_id": "test-session"}

    response = await relay.handle_codex_stream(request)

    assert isinstance(response, FakeResponse)
    assert spawn.call_args.args[-1] == "-"
    assert prompt not in spawn.call_args.args
    assert prompt.encode() in process.stdin.writes[0]
    assert process.stdin.closed


@pytest.mark.asyncio
async def test_spawn_error_after_stream_prepare_returns_ndjson_not_second_http_response(monkeypatch):
    writer, eof = setup_relay(monkeypatch)
    monkeypatch.setattr(
        relay.asyncio, "create_subprocess_exec",
        AsyncMock(side_effect=OSError(errno.E2BIG, "Argument list too long")),
    )
    request = AsyncMock()
    request.json.return_value = {"messages_text": "test", "session_id": "test-session"}

    response = await relay.handle_codex_stream(request)

    assert isinstance(response, FakeResponse)
    event = json.loads(writer.call_args.args[1])
    assert event["type"] == "error"
    assert event["error_type"] == "codex_relay_internal_error"
    eof.assert_awaited_once()


@pytest.mark.asyncio
async def test_codex_idle_limit_resets_with_heartbeat_and_tool_output(monkeypatch):
    writer, eof = setup_relay(monkeypatch)
    process = FakeProcess()
    graceful_finish = {"type": "turn.completed", "usage": {}}
    tool_start = {"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "read"}}
    reads = iter([{"type": "heartbeat"}, tool_start, graceful_finish])

    class ProgressStream:
        async def read(self, _size):
            event = next(reads, None)
            if event is None:
                return b""
            await asyncio.sleep(0.10)
            return json.dumps(event).encode() + b"\n"

    process.stdout = ProgressStream()
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(relay, "_CODEX_IDLE_TIMEOUT_SEC", 0.25)
    request = AsyncMock()
    request.json.return_value = {"messages_text": "test"}

    await relay.handle_codex_stream(request)

    events = [json.loads(call.args[1]) for call in writer.await_args_list]
    assert [event["type"] for event in events] == ["heartbeat", "tool_use", "result"]
    assert events[-1]["turn_completed"] is True
    eof.assert_awaited_once()

    with pytest.raises(asyncio.TimeoutError):
        await anext(relay._iter_ndjson_lines(asyncio.StreamReader(), relay._CODEX_IDLE_TIMEOUT_SEC))


@pytest.mark.asyncio
async def test_codex_eof_preserves_unfinished_text_and_maps_gpt_6_2_sol(monkeypatch, caplog):
    writer, _ = setup_relay(monkeypatch)
    spawn = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)

    async def lines(*args, **kwargs):
        yield b'{"type":"message.delta","delta":"partial answer"}'

    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    request = AsyncMock()
    request.json.return_value = {"model": "gpt-6.2-sol", "messages_text": "test"}

    await relay.handle_codex_stream(request)

    args = spawn.call_args.args
    assert args[args.index("-m") + 1] == "gpt-6.2-sol"
    assert "codex_model_unmapped_passthrough" not in caplog.text
    result = json.loads(writer.await_args.args[1])
    assert result["type"] == "result"
    assert result["result"] == "partial answer"
    assert result["turn_completed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["model_not_found", "unsupported_model", "usage_limit_reached"])
async def test_reserved_cli_failure_emits_only_safe_code(monkeypatch, code):
    writer, _ = setup_relay(monkeypatch)
    monkeypatch.setenv("CODEX_HOME", "/unrelated")
    spawn = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)

    async def lines(*args, **kwargs):
        yield json.dumps({"type": "turn.failed", "error": {"code": code, "message": "private"}}).encode()

    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    request = AsyncMock()
    request.json.return_value = {"messages_text": "test", "strict_account": True, "account_order": ["only"]}
    await relay.handle_codex_stream(request)
    assert spawn.call_args.kwargs["env"]["CODEX_HOME"] == "/tmp/.codex"
    expected = "quota_exhausted" if code == "usage_limit_reached" else code
    assert json.loads(writer.call_args.args[1]) == {"type": "error", "error_code": expected, "content": expected}


def test_reserved_home_rejects_missing_account_and_link_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "_CODEX_HOME_ROOT", tmp_path / "homes")
    monkeypatch.setattr(relay, "_codex_accounts", lambda: [])
    with pytest.raises(relay._ReservedAccountUnavailable):
        relay._build_codex_home("test", account_order=["only"], strict_account=True)
    account = tmp_path / "only" / "fixture"
    account.parent.mkdir()
    account.touch()
    monkeypatch.setattr(relay, "_codex_accounts", lambda: [(1, "only", account)])

    def fail_link(*args):
        raise OSError

    monkeypatch.setattr(relay.Path, "symlink_to", fail_link)
    with pytest.raises(relay._ReservedAccountUnavailable):
        relay._build_codex_home("test", account_order=["only"], strict_account=True)
