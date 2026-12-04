import hashlib
import hmac
import json
import queue
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from scripts import claude_relay_server as relay
from scripts import codex_shell_exec_audit as audit
from tests.unit.test_codex_relay_large_prompt import FakeProcess, setup_relay


@pytest.mark.parametrize(
    ("prefix", "template"),
    [
        pytest.param("export ", 'APP_TOKEN=""{}', id="empty-quoted-segment"),
        pytest.param("export ", 'APP_TOKEN="{}""{}"', id="adjacent-quoted-segments"),
        pytest.param("curl ", '--password=""{}', id="password-option-adjacent-value"),
        pytest.param("export ", r"APP_PASSWORD={}\ {}", id="escaped-space"),
        pytest.param("curl ", "https://:{}@example.test", id="empty-url-username"),
        pytest.param("curl ", "https://user:{}@{}@example.test", id="at-in-url-password"),
        pytest.param("run ", 'client_secret=f"{}"', id="f-string"),
        pytest.param("run ", 'client_secret=b"{}"', id="b-string"),
        pytest.param("run ", 'client_secret=r"{}"', id="r-string"),
        pytest.param('bash -lc "printf ok; export ', 'PASSWORD=\'{}\'; echo {}"', id="nested-quotes"),
        pytest.param("emit ", '{{"Authorization": "' + "Bear" + 'er {}"}}', id="json-authorization"),
        pytest.param("emit ", "{{'Authorization': '" + "Bear" + "er {}'}}", id="dict-authorization"),
        pytest.param("send ", "Bear" + "er {}", id="standalone-bearer"),
        pytest.param("use ", "Appkey={}", id="mixed-case-keyword"),
        pytest.param("use ", "APPKEY={}", id="uppercase-keyword"),
        pytest.param("use ", "appkey={}", id="lowercase-keyword"),
    ],
)
def test_masks_suspect_token_through_line_end(prefix, template):
    fragments = ("fixture" + "Alpha", "fixture" + "Beta")
    line = prefix + template.format(*fragments) + " tail"

    result, count = audit.mask_secrets(line)

    assert all(fragment not in result for fragment in fragments)
    assert result == prefix + "***MASKED***"
    assert count == 1


@pytest.mark.parametrize(
    "token",
    [
        "sk-" + "ant-" + "a" * 40,
        "AI" + "za" + "a" * 35,
        "gh" + "p_" + "a" * 36,
        "gh" + "o_" + "a" * 36,
        "github" + "_pat_" + "a" * 40,
        "xox" + "b-" + "1" * 12 + "-" + "2" * 12,
        "xox" + "p-" + "1" * 12 + "-" + "2" * 12,
        "AK" + "IA" + "A" * 16,
        ".".join(("ey" + "J" + "a" * 12, "b" * 14, "c" * 16)),
    ],
    ids=["sk", "aiza", "ghp", "gho", "github-pat", "xoxb", "xoxp", "akia", "jwt"],
)
def test_masks_known_token_prefix(token):
    result, count = audit.mask_secrets("emit " + token + " tail")

    assert token not in result
    assert result == "emit ***MASKED***"
    assert count == 1


def test_masks_only_matching_lines_and_preserves_carriage_returns():
    fragment = "fixture" + "Alpha"
    safe = "http://example.test @example " + "ey" + "Jone.dot"
    original = "plain\r\n" + safe + "\n  set ACNT=" + fragment + "\rtail\r\nlast\n"

    result, count = audit.mask_secrets(original)

    assert fragment not in result
    assert result == "plain\r\n" + safe + "\n  set ***MASKED***\r\r\nlast\n"
    assert count == 1


def test_masks_earliest_suspect_across_url_and_keyword():
    fragment = "fixture" + "Alpha"
    safe_url = "https://example.test"
    credential_url = "ftp://user:" + fragment + "@example.test"
    line = "open " + safe_url + " " + credential_url + " APP_KEY=" + fragment

    result, count = audit.mask_secrets(line)

    assert fragment not in result
    assert result == "open " + safe_url + " ***MASKED***"
    assert count == 1


def test_mask_is_idempotent():
    fragment = "fixture" + "Alpha"
    masked, count = audit.mask_secrets("echo plain\nset COOKIE=" + fragment + "\r\n")

    assert fragment not in masked
    assert masked == "echo plain\nset ***MASKED***\r\n"
    assert count == 1
    assert audit.mask_secrets(masked) == (masked, 0)


def test_large_unmatched_line_with_many_urls_finishes_in_under_a_second():
    line = 'echo "' + "://" * 35_000 + " " + "x:// " * 20_000
    start = time.perf_counter()

    assert audit.mask_secrets(line) == (line, 0)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(("template", "prefix"), [
    ("cu" + "rl -u user:{} https://x", "cu" + "rl -u "),
    ("mysql -uroot -p{} db", "mysql -uroot "),
    ("redis-cli -a {} ping", "redis-cli -a "),
    ("cu" + "rl --user user:{} https://x", "cu" + "rl --user "),
    ("cu" + "rl --user=user:{} https://x", "cu" + "rl "),
    ("cmd --pass={} tail", "cmd "),
    ("cmd --auth {} tail", "cmd "),
    ("sshpass -p{} ssh host", "sshpass "),
    ("cmd --askpass={} tail", "cmd "),
])
def test_masks_option_credentials(template, prefix):
    fragment = "fixture" + "Alpha"
    result, count = audit.mask_secrets(template.format(fragment))
    assert fragment not in result
    assert result == prefix + "***MASKED***"
    assert count == 1
    assert audit.mask_secrets(result) == (result, 0)


def test_masks_next_line_only_and_is_idempotent():
    fragment = "fixture" + "Alpha"
    original = '{\n  "password":\n    "' + fragment + '",\n  "visible": 1\n}'
    result, count = audit.mask_secrets(original)
    assert fragment not in result
    assert result == '{\n  ***MASKED***\n    ***MASKED***\n  "visible": 1\n}'
    assert count == 2
    assert audit.mask_secrets(result) == (result, 0)


@pytest.mark.parametrize("line", [
    "mkdir -p /tmp/x", "ls -la", "git commit -a -m msg", "cu" + "rl -u root https://x",
])
def test_preserves_safe_options(line):
    assert audit.mask_secrets(line) == (line, 0)


def test_keyword_with_same_line_value_does_not_mask_next_line():
    fragment = "fixture" + "Alpha"
    result, count = audit.mask_secrets('{\n  "password": "' + fragment + '",\n  "visible": 1\n}')
    assert fragment not in result
    assert result == '{\n  ***MASKED***\n  "visible": 1\n}'
    assert count == 1


def test_large_line_with_repeated_option_tokens_finishes_in_under_a_second():
    line = ("-p -a -u : " * 20_000)[:200_000]
    start = time.perf_counter()
    result, count = audit.mask_secrets(line)
    assert result == "-p -a -u ***MASKED***"
    assert count == 1
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(("template", "prefix"), [
    ('bash -lc "redis-cli -a {} ping"', 'bash -lc "redis-cli -a '),
    ("sh -c 'redis-cli -a {} ping'", "sh -c 'redis-cli -a "),
    ("/usr/bin/redis-cli -a {} ping", "/usr/bin/redis-cli -a "),
    ("REDIS-CLI '-a' {}", "REDIS-CLI '-a' "),
    ('{\n  "password_value":\n    "{}"\n}', '{\n  ***MASKED***\n    '),
    ('{\n  "api_tokens":\n    "{}"\n}', '{\n  ***MASKED***\n    '),
    ('{\n  "secret":\n  "password":\n    "{}"\n}', '{\n  ***MASKED***\n  ***MASKED***\n    '),
    ('prefix password: value, "secret":\n  "{}"', 'prefix ***MASKED***\n  '),
])
def test_masks_review_cases(template, prefix):
    fragment = "hun" + "ter2" * 3
    result, _ = audit.mask_secrets(template.replace("{}", fragment))
    assert fragment not in result
    assert result.startswith(prefix + "***MASKED***")
    assert audit.mask_secrets(result)[0] == result


def test_chain_is_limited_to_three_following_lines():
    text = '"secret":\n"password":\n"token":\n"key":\nvisible'
    result, count = audit.mask_secrets(text)
    assert result == '***MASKED***\n***MASKED***\n***MASKED***\n***MASKED***\nvisible'
    assert count == 4
    assert audit.mask_secrets(result)[0] == result


def test_large_keyword_chain_finishes_in_under_a_second():
    text = ('"password":\n' * 20_000)[:200_000]
    start = time.perf_counter()
    audit.mask_secrets(text)
    assert time.perf_counter() - start < 1


def test_jsonb_sanitizer_replaces_nul_and_lone_surrogates():
    text = "a\x00\ud800한\udfffz"
    sanitized = audit.sanitize_for_jsonb(text)

    assert sanitized == "a\ufffd?한?z"
    encoded = json.dumps(sanitized)
    assert "\\u0000" not in encoded
    assert "\\ud800" not in encoded
    assert "\\udfff" not in encoded


def _row(command, output="", **kwargs):
    return audit._build_row(
        kwargs.get("session_id", "session-1"), command, kwargs.get("exit_code", 0), output,
        kwargs.get("started_at"), kwargs.get("finished_at"), kwargs.get("item_id", "item-1"),
    )


def test_keeps_entire_10000_character_command():
    command = "c" * 10_000

    row = _row(command)

    assert row["input_summary"] == command
    assert row["metadata"]["command_len_original"] == 10_000


def test_masks_secret_across_output_boundary_before_truncating():
    fragment = "fixture" + "Alpha"
    # The keyword begins beyond the output limit, in a token that starts before it.
    prefix = "a" * 3995 + " "
    output = prefix + fragment + "TOKEN=" + fragment + "\n" + "z" * 4000

    row = _row("echo", output)

    assert row["output_summary"] == prefix + "***M"
    assert fragment not in row["output_summary"]
    assert row["metadata"]["output_len_original"] == len(output)
    assert row["metadata"]["masked_lines"] == 1


def test_process_hmac_is_stable_and_differs_from_sha256(monkeypatch):
    monkeypatch.delenv("CODEX_SHELL_AUDIT_HMAC_KEY", raising=False)
    command = "echo " + "sample"
    first, second = (_row(command)["metadata"] for _ in range(2))

    assert first["hmac_scope"] == second["hmac_scope"] == "process"
    assert first["command_hmac"] == second["command_hmac"]
    assert first["command_hmac"] != hashlib.sha256(command.encode()).hexdigest()


def test_environment_hmac_hashes_original_command(monkeypatch):
    key = "fixture" + "SigningMaterial"
    monkeypatch.setenv("CODEX_SHELL_AUDIT_HMAC_KEY", key)
    command = "set PASSWORD=" + "fixture" + "Alpha"
    row = _row(command)

    assert row["input_summary"] == "set ***MASKED***"
    assert row["metadata"]["hmac_scope"] == "env"
    assert row["metadata"]["command_hmac"] == hmac.new(key.encode(), command.encode(), "sha256").hexdigest()


@pytest.mark.parametrize(("exit_code", "status"), [(0, "success"), (7, "error"), (None, "error")])
def test_stored_row_matches_schema_and_sanitizes_strings(monkeypatch, exit_code, status):
    run = Mock()
    monkeypatch.setattr(audit.subprocess, "run", run)
    monkeypatch.delenv("CODEX_SHELL_AUDIT_HMAC_KEY", raising=False)
    start = datetime(2026, 12, 4, 10, 0, tzinfo=timezone(timedelta(hours=9)))
    row = _row(
        "printf '\\.'\x00\ud800", "first\nsecond\x00\udfff",
        session_id="s\x00\ud800", item_id="i\x00\udfff", exit_code=exit_code,
        started_at=start, finished_at=start + timedelta(milliseconds=250),
    )

    audit._insert_row(row)

    argv = run.call_args.args[0]
    kwargs = run.call_args.kwargs
    _, copy_data = kwargs["input"].split(b"STDIN;\n", 1)
    data, insert = copy_data.split(b"\n", 1)
    payload = json.loads(bytes.fromhex(data.decode("ascii")))
    assert argv[:3] == ["docker", "exec", "-i"]
    assert argv[4] == "psql"
    assert "ON_ERROR_STOP=1" in argv
    assert kwargs["check"] is True and kwargs["timeout"] == 5
    assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    assert insert.startswith(b"\\.\nINSERT INTO llmops_tool_calls (")
    assert UUID(hex=payload.pop("trace_id").split("codex_shell:", 1)[1]).version == 4
    metadata = payload.pop("metadata")
    assert payload == {
        "tool_name": "codex_shell", "status": status, "risk_tier": "execute",
        "approval_state": "not_required", "input_summary": "printf '\\.'\ufffd?",
        "output_summary": "first\nsecond\ufffd?", "latency_ms": 250,
    }
    assert len(metadata.pop("command_hmac")) == 64
    assert metadata == {
        "session_id": "s\ufffd?", "exit_code": exit_code, "started_at": "2026-12-04T01:00:00+00:00",
        "finished_at": "2026-12-04T01:00:00.250000+00:00", "command_len_original": len("printf '\\.'\x00\ud800"),
        "output_len_original": len("first\nsecond\x00\udfff"), "hmac_scope": "process",
        "masked_lines": 0, "item_id": "i\ufffd?",
    }


def test_latency_is_null_without_start_time():
    row = _row("echo", finished_at=datetime(2026, 12, 4, tzinfo=timezone.utc))

    assert row["latency_ms"] is None
    assert row["metadata"]["started_at"] is None
    assert row["metadata"]["finished_at"] == "2026-12-04T00:00:00+00:00"


def test_queue_full_drops_records_and_warns_once(monkeypatch, caplog):
    jobs = queue.Queue(maxsize=1)
    monkeypatch.setattr(audit, "_jobs", jobs)
    monkeypatch.setattr(audit, "_worker_started", True)
    monkeypatch.setattr(audit, "_queue_full_warned", False)
    fragment = "fixture" + "Alpha"

    for _ in range(3):
        audit.record_command_execution("session", "APP_TOKEN=" + fragment, 0, fragment)

    assert jobs.qsize() == 1
    assert caplog.messages == ["codex_shell_audit_queue_full"]
    assert fragment not in caplog.text


def test_worker_start_failure_does_not_propagate(monkeypatch, caplog):
    fragment = "fixture" + "Alpha"
    thread = Mock()
    thread.start.side_effect = RuntimeError(fragment)
    monkeypatch.setattr(audit.threading, "Thread", Mock(return_value=thread))
    monkeypatch.setattr(audit, "_worker_started", False)

    audit.record_command_execution("session", "APP_TOKEN=" + fragment, 0, fragment)

    assert caplog.messages == ["codex_shell_audit_enqueue_failed"]
    assert fragment not in caplog.text


def test_database_failure_is_nonblocking_and_worker_keeps_writing(monkeypatch, caplog):
    fragment = "fixture" + "Alpha"
    writing = threading.Event()
    release_db = threading.Event()
    recovered = threading.Event()
    worker_threads = []

    def insert(row):
        worker_threads.append(threading.current_thread())
        if row["status"] == "error":
            writing.set()
            release_db.wait(3)
            raise subprocess.TimeoutExpired(fragment, timeout=1)
        recovered.set()

    monkeypatch.setattr(audit, "_jobs", queue.Queue(maxsize=2))
    monkeypatch.setattr(audit, "_worker_started", False)
    monkeypatch.setattr(audit, "_insert_row", insert)

    try:
        audit.record_command_execution("session", "APP_TOKEN=" + fragment, 1, fragment)
        assert writing.wait(3)
        audit.record_command_execution("session", "echo ok", 0, "ok")
        assert not recovered.is_set()
    finally:
        release_db.set()

    assert recovered.wait(3)
    assert len(worker_threads) == 2 and worker_threads[0] is worker_threads[1]
    assert worker_threads[0].daemon
    assert caplog.messages == ["codex_shell_audit_write_failed"]
    assert fragment not in caplog.text


def _shell_event(kind, **fields):
    return {"type": "item." + kind, "item": {"type": "command_execution", "id": "item-1", **fields}}


def test_relay_legacy_signature_and_thinking_payload():
    start = relay._parse_codex_tool_event(_shell_event("started", command="c" * 300), "session")
    complete = relay._parse_codex_tool_event(_shell_event("completed", exit_code=1, aggregated_output="o" * 600))

    assert start == {"type": "thinking", "thinking": "[명령 실행 시작] " + "c" * 240}
    assert complete == {"type": "thinking", "thinking": "[명령 실행 실패] exit=1 output=" + "o" * 500}


def test_relay_keeps_thinking_when_audit_module_is_unavailable(monkeypatch):
    monkeypatch.setattr(relay, "codex_shell_exec_audit", None)

    result = relay._parse_codex_tool_event(_shell_event("completed", exit_code=0), "session", shell_starts={})

    assert result == {"type": "thinking", "thinking": "[명령 실행 완료] exit=0 output="}


def test_relay_audit_exception_keeps_thinking_and_does_not_log_input(monkeypatch, caplog):
    fragment = "fixture" + "Alpha"
    record = Mock(side_effect=RuntimeError(fragment))
    monkeypatch.setattr(audit, "record_command_execution", record)

    result = relay._parse_codex_tool_event(
        _shell_event("completed", command="APP_TOKEN=" + fragment, exit_code=0),
        "session", shell_starts={},
    )

    assert result == {"type": "thinking", "thinking": "[명령 실행 완료] exit=0 output="}
    assert record.call_args.args == ("session", "APP_TOKEN=" + fragment, 0, "")
    assert record.call_args.kwargs["started_at"] is None
    assert caplog.messages == ["codex_shell_audit_event_failed"]
    assert fragment not in caplog.text


@pytest.mark.asyncio
async def test_stream_pairs_shell_events_and_audits_full_command_and_output(monkeypatch):
    writer, _ = setup_relay(monkeypatch)
    spawn = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(relay.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("CODEX_SHELL_AUDIT_HMAC_KEY", "fixture" + "SigningMaterial")
    record = Mock()
    monkeypatch.setattr(audit, "record_command_execution", record)
    command = "c" * 300
    output = "o" * 600

    async def lines(*args, **kwargs):
        events = [
            _shell_event("started", input=command),
            _shell_event("started", id="item-2", command="echo other"),
            _shell_event("completed", exit_code=0, aggregated_output=output),
            _shell_event("completed", id="item-2", exit_code=3),
            {"type": "turn.completed", "usage": {}},
        ]
        for event in events:
            yield json.dumps(event).encode()

    monkeypatch.setattr(relay, "_iter_ndjson_lines", lines)
    request = AsyncMock()
    request.json.return_value = {"messages_text": "test", "session_id": "session-1"}

    await relay.handle_codex_stream(request)

    assert "CODEX_SHELL_AUDIT_HMAC_KEY" not in spawn.call_args.kwargs["env"]
    first, second = record.call_args_list
    assert first.args == ("session-1", command, 0, output)
    assert second.args == ("session-1", "echo other", 3, "")
    for call, item_id in [(first, "item-1"), (second, "item-2")]:
        assert call.kwargs["item_id"] == item_id
        assert call.kwargs["started_at"].tzinfo is timezone.utc
        assert call.kwargs["finished_at"].tzinfo is timezone.utc
        assert call.kwargs["started_at"] <= call.kwargs["finished_at"]
    payloads = [json.loads(call.args[1]) for call in writer.call_args_list]
    assert payloads[0] == {"type": "thinking", "thinking": "[명령 실행 시작] " + command[:240]}
    assert payloads[2] == {"type": "thinking", "thinking": "[명령 실행 완료] exit=0 output=" + output[:500]}
