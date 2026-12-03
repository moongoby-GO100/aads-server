"""llmops_tool_calls.input_summary — run_remote_command 2,000자 / db_safe_write JSON 1,000자 (R4)."""
import json

import pytest

from app.core.secret_redact import redact_text
from app.services.llmops_chat_hook import pair_tool_calls


def _row(tool_name, tool_input):
    rows = pair_tool_calls([{"type": "tool_use", "tool_name": tool_name,
                             "tool_use_id": "1", "tool_input": tool_input}])
    return rows[0]


def _summary(tool_name, tool_input):
    return _row(tool_name, tool_input).get("input_summary")


def test_query_and_sql_both_present():
    s = _summary("db_safe_write", {"query": "UPDATE a SET x=1", "sql": "DELETE FROM b", "project": "AADS"})
    assert "UPDATE a SET x=1" in s
    assert "DELETE FROM b" in s


def test_key_order_query_sql_project_then_rest_sorted():
    s = _summary("db_safe_write", {"zeta": 1, "alpha": 2, "project": "P", "sql": "S", "query": "Q", "mid": 3})
    assert list(json.loads(s).keys()) == ["query", "sql", "project", "alpha", "mid", "zeta"]


def test_run_remote_command_body_is_unchanged_contract():
    assert _summary("run_remote_command", {"command": "ls -la /tmp", "project": "AADS"}) == "ls -la /tmp"


def test_non_string_command_serializes_all_keys():
    s = _summary("run_remote_command", {"command": ["ls", "-la"], "sql": "S", "query": "Q"})
    data = json.loads(s)
    assert list(data.keys()) == ["query", "sql", "command"]
    assert data["command"] == ["ls", "-la"]


def test_other_tools_not_recorded():
    assert "input_summary" not in _row("other", {"command": "hello", "query": "q"})


@pytest.mark.parametrize("n", [1, 6, 7, 8, 64])
def test_bearer_token_any_length_masked(n):
    token = "a" * (n - 1) + "Z"
    for text in (f"curl -H 'Authorization: Bearer {token}' http://x", f"bearer {token}"):
        out = redact_text(text)
        assert token not in out
        assert "Bearer ***" in out


@pytest.mark.parametrize("n", [1, 6, 7, 8, 64])
def test_bearer_token_masked_in_summaries(n):
    token = "b" * (n - 1) + "Q"
    cmd = _summary("run_remote_command", {"command": f"curl -H 'Authorization: Bearer {token}'"})
    db = _summary("db_safe_write", {"sql": "SELECT 1", "note": f"Authorization: Bearer {token}"})
    assert token not in cmd
    assert token not in db


def test_bearer_already_masked_is_stable():
    assert redact_text("Bearer ***") == "Bearer ***"


def test_secrets_masked_before_summary():
    cmd = _summary("run_remote_command", {"command": "echo sk-ant-abcdefghijk password=hunter123"})
    assert "sk-ant-abcdefghijk" not in cmd and "hunter123" not in cmd
    db = _summary("db_safe_write", {"sql": "x", "db_password": "hunter123", "token": "tok12345"})
    assert "hunter123" not in db and "tok12345" not in db


def test_run_remote_command_limit_2000_exact():
    s = _summary("run_remote_command", {"command": "x" * 5000})
    assert len(s) == 2000
    assert s.endswith("[truncated]")
    assert len(_summary("run_remote_command", {"command": "x" * 2000})) == 2000
    assert _summary("run_remote_command", {"command": "x" * 2000}) == "x" * 2000


def test_run_remote_command_non_string_limit_2000():
    s = _summary("run_remote_command", {"command": ["x" * 5000]})
    assert len(s) <= 2000 and s.endswith("[truncated]")


def test_db_safe_write_limit_1000_exact():
    s = _summary("db_safe_write", {"sql": "y" * 5000})
    assert len(s) <= 1000
    assert len(s) == 1000
    assert s.endswith("[truncated]")


def test_db_safe_write_short_is_valid_json_not_truncated():
    s = _summary("db_safe_write", {"sql": "SELECT 1"})
    assert json.loads(s) == {"sql": "SELECT 1"}


# ── R5: Bearer/Basic 이 이름=값 패턴(_ENV_RE)보다 먼저 가려져야 한다 ─────────────────
_R5_BEARER_CASES = [
    ("access_token: Bearer abcdefg", "abcdefg"),
    ("access_token: Bearer Z", "Z"),
    ("curl -H 'X-API-Key: Bearer abcdefg' https://example.invalid", "abcdefg"),
    ('{"Authorization": "Bearer abcdefg"}', "abcdefg"),
    (json.dumps('{"Authorization": "Bearer abcdefg"}'), "abcdefg"),
    (json.dumps({"headers": json.dumps({"Authorization": "Bearer abcdefg"})}), "abcdefg"),
    ("api_key=Bearer abcdefg", "abcdefg"),
    ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("curl -H 'X-Auth: Basic dXNlcjpwYXNz'", "dXNlcjpwYXNz"),
]


@pytest.mark.parametrize("text,raw", _R5_BEARER_CASES)
def test_r5_auth_scheme_after_name_value_is_masked(text, raw):
    assert raw not in redact_text(text)


def test_r5_auth_scheme_replacement_form():
    assert redact_text("Authorization: Bearer abcdefg") == "Authorization: Bearer ***"
    assert redact_text("Authorization: Basic dXNlcjpwYXNz") == "Authorization: Basic ***"
    assert redact_text("Basic ***") == "Basic ***"


@pytest.mark.parametrize("text,raw", _R5_BEARER_CASES)
def test_r5_run_remote_command_summary_has_no_raw_token(text, raw):
    out = _summary("run_remote_command", {"command": text})
    assert raw not in out


@pytest.mark.parametrize("text,raw", _R5_BEARER_CASES[:4])
def test_r5_db_safe_write_summary_has_no_raw_token(text, raw):
    out = _summary("db_safe_write", {"sql": "SELECT 1", "note": text})
    assert raw not in out
