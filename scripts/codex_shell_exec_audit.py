"""Best-effort host relay audit for completed Codex shell commands."""

import hmac
import json
import logging
import os
import queue
import re
import secrets
import subprocess
import threading
from datetime import timezone
from uuid import uuid4


logger = logging.getLogger(__name__)

_SUSPECT = re.compile(
    r"token|secret|password|passwd|key|authorization|bearer|cano|acnt|credential|cookie"
    r"|sk-|aiza|ghp_|gho_|github_pat_|xoxb-|xoxp-|akia"
    r"|(?<!\S)eyj[^\s.]*\.[^\s.]*\.",
    re.IGNORECASE,
)
_MARKER = "***MASKED***"
_PROCESS_HMAC_KEY = secrets.token_bytes(32)
_OUTPUT_LIMIT = 4000
_jobs = queue.Queue(maxsize=64)
_worker_lock = threading.Lock()
_worker_started = False
_queue_full_warned = False

# The only dynamic input is one hex COPY data row. psql sees fixed SQL and
# never interprets any part of the command, output or metadata as SQL syntax.
_COPY_START = b"""BEGIN;
SET LOCAL statement_timeout = '3s';
CREATE TEMP TABLE codex_shell_audit_payload (payload text) ON COMMIT DROP;
COPY codex_shell_audit_payload (payload) FROM STDIN;
"""
_INSERT = b"""\\.
INSERT INTO llmops_tool_calls (
    trace_id, tool_name, status, risk_tier, approval_state,
    input_summary, output_summary, latency_ms, metadata
)
SELECT entry.trace_id, entry.tool_name, entry.status, entry.risk_tier, entry.approval_state,
       entry.input_summary, entry.output_summary, entry.latency_ms, entry.metadata
FROM codex_shell_audit_payload AS data
CROSS JOIN LATERAL jsonb_to_record(convert_from(decode(data.payload, 'hex'), 'UTF8')::jsonb)
    AS entry(trace_id text, tool_name text, status text, risk_tier text,
             approval_state text, input_summary text, output_summary text,
             latency_ms integer, metadata jsonb);
COMMIT;
"""


def mask_secrets(text):
    """Mask from the first suspect token on each LF-delimited line."""
    lines = text.split("\n")
    masked_line_count = 0
    mask_next = False
    chained = 0
    for index, line in enumerate(lines):
        following = mask_next
        if following:
            start = len(line) - len(line.lstrip())
            if start < len(line) and not line[start:].startswith(_MARKER):
                carriage_returns = line.count("\r", start)
                lines[index] = line[:start] + _MARKER + "\r" * carriage_returns
                masked_line_count += 1
            chained += 1
        else:
            chained = 0

        match = _SUSPECT.search(line)
        suspect_at = match.start() if match else len(line)
        # Only the last keyword can have a suffix containing delimiters alone:
        # any later keyword would itself be a value for an earlier one.
        last_match = None
        for last_match in _SUSPECT.finditer(line):
            pass
        key_end = last_match.end() if last_match else 0
        while key_end < len(line) and (line[key_end].isascii() and
                                       (line[key_end].isalnum() or line[key_end] in "_-")):
            key_end += 1
        mask_next = bool(last_match and chained < 3 and
                         not line[key_end:].strip(" \t\r\v\f\"':=,{["))

        tokens = list(re.finditer(r"\S+", line))
        has_redis = "redis-cli" in line.lower()
        for position, token in enumerate(tokens):
            value = token.group().lower().strip("\"'")
            if ((value.startswith("-p") and len(value) > 2)
                    or value.startswith(("--pass", "--auth", "--askpass"))
                    or (value.startswith("--user=") and ":" in value[7:])):
                suspect_at = min(suspect_at, token.start())
            elif (value in ("-u", "--user") or (has_redis and value == "-a")) and position + 1 < len(tokens):
                next_token = tokens[position + 1]
                if not next_token.group().startswith(_MARKER) and (
                    value == "-a" or ":" in next_token.group()
                ):
                    suspect_at = min(suspect_at, next_token.start())

        # Only scan earlier URL candidates. Skip the entire token once it
        # has been checked, even if it contains thousands of :// markers.
        url_at = line.find("://", 0, suspect_at)
        while url_at != -1:
            token_end = url_at + 3
            while token_end < len(line) and not line[token_end].isspace():
                token_end += 1
            if line.find("@", url_at + 3, token_end) != -1:
                suspect_at = url_at
                break
            url_at = line.find("://", token_end, suspect_at)

        if suspect_at < len(line) and not following:
            while suspect_at > 0 and not line[suspect_at - 1].isspace():
                suspect_at -= 1
            carriage_returns = line.count("\r", suspect_at)
            lines[index] = line[:suspect_at] + _MARKER + "\r" * carriage_returns
            masked_line_count += 1
    return "\n".join(lines), masked_line_count


def sanitize_for_jsonb(text):
    """Replace NUL and surrogates PostgreSQL cannot store in JSONB or text."""
    return text.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")


def _build_row(session_id, command, exit_code, output, started_at, finished_at, item_id):
    if type(exit_code) is not int:
        exit_code = None
    masked_command, command_lines = mask_secrets(command)
    masked_output, output_lines = mask_secrets(output)
    env_key = os.getenv("CODEX_SHELL_AUDIT_HMAC_KEY")
    hmac_key = env_key.encode("utf-8", "surrogatepass") if env_key else _PROCESS_HMAC_KEY
    command_hmac = hmac.new(hmac_key, command.encode("utf-8", "surrogatepass"), "sha256").hexdigest()

    started_utc = started_at.astimezone(timezone.utc) if started_at is not None else None
    finished_utc = finished_at.astimezone(timezone.utc) if finished_at is not None else None
    latency_ms = None
    if started_utc is not None and finished_utc is not None:
        latency_ms = max(0, int((finished_utc - started_utc).total_seconds() * 1000))

    return {
        "trace_id": "codex_shell:" + uuid4().hex,
        "tool_name": "codex_shell",
        "status": "success" if exit_code == 0 else "error",
        "risk_tier": "execute",
        "approval_state": "not_required",
        "input_summary": sanitize_for_jsonb(masked_command),
        "output_summary": sanitize_for_jsonb(masked_output)[:_OUTPUT_LIMIT],
        "latency_ms": latency_ms,
        "metadata": {
            "session_id": sanitize_for_jsonb(str(session_id)) if session_id is not None else None,
            "exit_code": exit_code,
            "started_at": started_utc.isoformat() if started_utc is not None else None,
            "finished_at": finished_utc.isoformat() if finished_utc is not None else None,
            "command_len_original": len(command),
            "output_len_original": len(output),
            "command_hmac": command_hmac,
            "hmac_scope": "env" if env_key else "process",
            "masked_lines": command_lines + output_lines,
            "item_id": sanitize_for_jsonb(str(item_id)) if item_id is not None else None,
        },
    }


def _insert_row(row):
    payload = json.dumps(row, ensure_ascii=False).encode("utf-8").hex().encode("ascii")
    subprocess.run(
        [
            "docker", "exec", "-i", os.getenv("PG_CONTAINER", "aads-postgres"),
            "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", os.getenv("PGUSER", "aads"), "-d", os.getenv("PGDATABASE", "aads"), "-f", "-",
        ],
        input=_COPY_START + payload + b"\n" + _INSERT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=True,
    )


def _write_records(jobs):
    while True:
        args = jobs.get()
        try:
            _insert_row(_build_row(*args))
        except Exception:
            logger.warning("codex_shell_audit_write_failed")
        finally:
            del args
            jobs.task_done()


def record_command_execution(session_id, command, exit_code, output, started_at=None, finished_at=None, item_id=None):
    """Enqueue an audit record without waiting for redaction or PostgreSQL."""
    global _worker_started, _queue_full_warned
    try:
        with _worker_lock:
            if not _worker_started:
                threading.Thread(
                    target=_write_records, args=(_jobs,), name="codex-shell-audit", daemon=True,
                ).start()
                _worker_started = True
            _jobs.put_nowait((session_id, command, exit_code, output, started_at, finished_at, item_id))
    except queue.Full:
        with _worker_lock:
            warn = not _queue_full_warned
            _queue_full_warned = True
        if warn:
            logger.warning("codex_shell_audit_queue_full")
    except Exception:
        logger.warning("codex_shell_audit_enqueue_failed")
