from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from app.services import model_selector
from app.services.model_selector import _classify_relay_tool_result
from app.services.model_selector import _is_internal_cli_command_tool
from app.services.model_selector import _normalize_codex_project as _normalize_model_selector_codex_project
from app.services.pipeline_runner_client import (
    get_pipeline_runner_api_url,
    get_pipeline_runner_base_url,
)
from app.services.tool_executor import _project_from_settings, _project_from_workspace_name


def _load_claude_relay_module():
    module_path = Path(__file__).resolve().parents[2] / "scripts" / "claude_relay_server.py"
    if "aiohttp" not in sys.modules and importlib.util.find_spec("aiohttp") is None:
        aiohttp_stub = types.ModuleType("aiohttp")
        aiohttp_stub.web = types.SimpleNamespace()
        sys.modules["aiohttp"] = aiohttp_stub
    spec = importlib.util.spec_from_file_location("claude_relay_server_test", module_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pipeline_runner_internal_url_defaults_to_8080(monkeypatch) -> None:
    monkeypatch.delenv("PIPELINE_RUNNER_INTERNAL_BASE_URL", raising=False)
    monkeypatch.delenv("AADS_API_INTERNAL_URL", raising=False)
    assert get_pipeline_runner_base_url() == "http://localhost:8080"
    assert get_pipeline_runner_api_url("jobs") == "http://localhost:8080/api/v1/pipeline/jobs"


def test_pipeline_runner_internal_url_respects_override(monkeypatch) -> None:
    monkeypatch.setenv("PIPELINE_RUNNER_INTERNAL_BASE_URL", "http://runner.internal:19090/")
    assert get_pipeline_runner_base_url() == "http://runner.internal:19090"
    assert get_pipeline_runner_api_url("/jobs/batch") == "http://runner.internal:19090/api/v1/pipeline/jobs/batch"


def test_python_direct_mcp_cfg_keeps_python_args() -> None:
    relay = _load_claude_relay_module()
    cfg = {
        "command": "python3.11",
        "args": ["-m", "mcp_servers.aads_tools_bridge"],
        "env": {},
    }
    updated = relay._inject_session_into_cfg(cfg, "session-1234")
    assert updated["args"] == ["-m", "mcp_servers.aads_tools_bridge"]
    assert updated["env"]["AADS_SESSION_ID"] == "session-1234"


def test_codex_home_uses_ops_sandbox_defaults(tmp_path, monkeypatch) -> None:
    relay = _load_claude_relay_module()
    monkeypatch.setattr(relay, "_CODEX_HOME_ROOT", tmp_path)
    monkeypatch.setattr(relay, "_CODEX_SANDBOX_MODE", "danger-full-access")
    monkeypatch.setattr(relay, "_CODEX_APPROVAL_POLICY", "never")

    home = relay._build_codex_home(
        "session-1234",
        mcp_cfg={
            "mcpServers": {
                "aads-tools": {
                    "command": "python3.11",
                    "args": ["-m", "mcp_servers.aads_tools_bridge"],
                    "env": {"AADS_SESSION_ID": "session-1234"},
                }
            }
        },
    )

    config_text = (Path(home) / ".codex" / "config.toml").read_text()
    assert 'approval_policy = "never"' in config_text
    assert 'sandbox_mode = "danger-full-access"' in config_text


def test_relay_reservation_keeps_minimum_slots_for_other_providers(monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_RELAY_MIN_AVAILABLE_BY_RELAY", raising=False)
    relay = _load_claude_relay_module()

    relay._ACTIVE_LEASES.update({"claude": 0, "codex": 6, "antigravity": 0})

    assert relay._reserved_slots_needed_for_others("codex") == 2
    assert relay._reserved_slots_needed_for_others("claude") == 1


def test_relay_acquire_metrics_report_actual_wait_success_rate(monkeypatch) -> None:
    relay = _load_claude_relay_module()
    relay._RELAY_ACQUIRE_METRICS.clear()
    monkeypatch.setattr(relay, "_WAIT_OBSERVED_THRESHOLD_SEC", 0.05)

    for _ in range(3):
        relay._record_relay_acquire_attempt("codex")
    relay._record_relay_acquire_success("codex", 0.001)
    relay._record_relay_acquire_success("codex", 2.0)
    relay._record_relay_acquire_timeout("codex", 45.0)

    metrics = relay._relay_acquire_metrics_payload()["codex"]
    assert metrics["attempts"] == 3
    assert metrics["successes"] == 2
    assert metrics["timeouts"] == 1
    assert metrics["success_rate_pct"] == 66.7
    assert metrics["wait_attempts"] == 2
    assert metrics["waited_successes"] == 1
    assert metrics["wait_success_rate_pct"] == 50.0
    assert metrics["avg_success_wait_sec"] == 2.0
    assert metrics["max_wait_sec"] == 45.0


def test_model_selector_resolves_codex_project_from_workspace_settings() -> None:
    assert _normalize_model_selector_codex_project(
        "[GO100] 백억이",
        '{"project_key": "GO100", "workdir": "/root/kis-autotrade-v4"}',
    ) == "GO100"
    assert _normalize_model_selector_codex_project("[NAS] Image", {}) == "NAS"
    assert _normalize_model_selector_codex_project("unknown workspace", {}) == "AADS"


def test_tool_executor_resolves_all_chat_projects() -> None:
    assert _project_from_settings({"project_key": "NAS"}) == "NAS"
    assert _project_from_settings({"active_project": "KAKAOBOT"}) == "KAKAOBOT"
    assert _project_from_workspace_name("[NAS] Image") == "NAS"
    assert _project_from_workspace_name("[KAKAOBOT] 카카오톡 메시지 자동화") == "KAKAOBOT"


def test_codex_relay_cwd_falls_back_to_default(tmp_path, monkeypatch) -> None:
    relay = _load_claude_relay_module()
    monkeypatch.setattr(relay, "_CODEX_DEFAULT_CWD", str(tmp_path))
    monkeypatch.setattr(relay, "_CODEX_CWD_MAP", {"KIS": "/missing/kis"})

    assert relay._resolve_codex_cwd("KIS") == str(tmp_path)


def test_codex_relay_preserves_current_codex_model_ids() -> None:
    relay = _load_claude_relay_module()

    assert relay._CODEX_MODEL_MAP["gpt-6-astra"] == "gpt-6-astra"
    assert relay._CODEX_MODEL_MAP["gpt-5.6-sol"] == "gpt-5.6-sol"
    assert relay._CODEX_MODEL_MAP["gpt-5.6-terra"] == "gpt-5.6-terra"
    assert relay._CODEX_MODEL_MAP["gpt-5.6-luna"] == "gpt-5.6-luna"


def test_codex_command_execution_is_not_emitted_as_bash_tool() -> None:
    relay = _load_claude_relay_module()

    started = relay._parse_codex_tool_event(
        {
            "type": "item.started",
            "item": {
                "id": "cmd-1",
                "type": "command_execution",
                "command": "git status --short",
            },
        },
        session_id="session-1234",
    )
    completed = relay._parse_codex_tool_event(
        {
            "type": "item.completed",
            "item": {
                "id": "cmd-1",
                "type": "command_execution",
                "exit_code": 0,
                "aggregated_output": " M app/services/model_selector.py",
            },
        },
        session_id="session-1234",
    )

    assert started["type"] == "thinking"
    assert completed["type"] == "thinking"
    assert started.get("tool_name") is None
    assert completed.get("tool_name") is None
    assert "bash" not in str(started).lower()
    assert "unknown_tool" not in str(completed)


def test_model_selector_filters_internal_cli_command_tool_names() -> None:
    assert _is_internal_cli_command_tool("bash") is True
    assert _is_internal_cli_command_tool(" shell ") is True
    assert _is_internal_cli_command_tool("command_execution") is True
    assert _is_internal_cli_command_tool("pipeline_runner_status") is False


def test_relay_tool_result_cancel_is_reclassified_to_session_scope() -> None:
    classified = _classify_relay_tool_result(
        "user cancelled MCP tool call",
        session_id="12345678-1234-1234-1234-123456789abc",
        relay_name="claude",
        tool_name="read_remote_file",
    )
    assert classified["is_error"] is True
    assert classified["error_type"] == "session_cancelled_mcp_tool_call"
    assert classified["cancel_scope"] == "session"
    assert "relay=claude" in classified["content"]


def test_relay_tool_result_connection_closed_is_not_db_failure() -> None:
    classified = _classify_relay_tool_result(
        "Connection closed",
        session_id="12345678-1234-1234-1234-123456789abc",
        relay_name="claude",
        tool_name="query_project_database",
    )

    assert classified["is_error"] is True
    assert classified["error_type"] == "relay_transport_closed"
    assert classified["cancel_scope"] == "relay"
    assert "direct fallback" in classified["content"]


@pytest.mark.parametrize("path", ["codex", "claude_user", "claude_direct"])
@pytest.mark.parametrize(
    "fields, expected_type, expected_scope",
    [
        ({}, "", ""),
        ({"is_error": False}, "", ""),
        ({"is_error": True}, "relay_transport_closed", "relay"),
        ({"is_error": True, "content": "user cancelled MCP tool call"},
         "session_cancelled_mcp_tool_call", "session"),
        ({"is_error": True, "error_type": "explicit_error", "cancel_scope": "tool",
          "raw_error": "original error"}, "explicit_error", "tool"),
    ],
)
@pytest.mark.asyncio
async def test_relay_tool_result_conversion_preserves_success_and_errors(
    monkeypatch, path, fields, expected_type, expected_scope,
) -> None:
    content = fields.get("content", "handover_search exit=0: connection closed in historical log")
    incoming = {"type": "tool_result", "tool_name": "handover_search", "tool_use_id": "t1",
                "content": content, **fields}
    if path == "codex":
        class Response:
            status_code = 200

            async def aiter_lines(self):
                yield json.dumps(incoming)
                yield json.dumps({"type": "result", "result": "done"})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

        class Client:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def get(self, *_args, **_kwargs):
                return Response()

            def stream(self, *_args, **_kwargs):
                return Response()

        async def project(_session_id):
            return "AADS"

        async def account_order(_project):
            return None

        monkeypatch.setattr(model_selector, "_resolve_codex_project", project)
        monkeypatch.setattr(model_selector, "_codex_account_order_for_project", account_order)
        monkeypatch.setattr(model_selector, "_relay_turn_execution_id", lambda: "test-execution")
        monkeypatch.setattr(model_selector, "_CODEX_MODEL_DISPLAY", {})
        monkeypatch.setattr(model_selector, "_load_relay_shared_secret", lambda: "")
        monkeypatch.setattr(model_selector.httpx, "AsyncClient", Client)
        events = [event async for event in model_selector._stream_codex_relay_once(
            "gpt-6.1-sol", "", [{"role": "user", "content": "hi"}], session_id="test-session",
        )]
        result = next(event for event in events if event["type"] == "tool_result")
    elif path == "claude_user":
        block = {**incoming}
        for key in ("error_type", "cancel_scope", "raw_error"):
            if key in block:
                block["aads_" + key] = block.pop(key)
        result = model_selector._map_cli_event(
            {"type": "user", "message": {"content": [block]}},
            session_id="test-session", tool_names={"t1": "handover_search"},
        )[0]
    else:
        result = model_selector._map_cli_event(incoming, session_id="test-session")[0]

    assert result["is_error"] is bool(fields.get("is_error"))
    assert result["error_type"] == expected_type
    assert result["cancel_scope"] == expected_scope
    if not expected_type or expected_type == "explicit_error":
        assert result["content"] == content
    if expected_type == "explicit_error":
        assert result["raw_error"] == "original error"
