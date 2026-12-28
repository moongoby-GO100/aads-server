#!/usr/bin/env python3
"""Claude Code 터미널 대화를 AADS 채팅 자원으로 적재한다.

SessionEnd 훅이 stdin 으로 넘기는 JSON({session_id, transcript_path, cwd})을 읽어
트랜스크립트 JSONL 을 chat_sessions / chat_messages / external_chat_sessions 에 넣는다.

자격증명 마스킹이 전제조건이다. 터미널 대화에는 psql 명령의 PGPASSWORD, 릴레이
공유 시크릿, OAuth 토큰이 그대로 남는다(2026-09-12 실측: 한 세션에서 DB 비밀번호
76행, 릴레이 시크릿 63행, Anthropic 토큰 2행). 마스킹 없이 넣으면 채팅 검색으로
비밀번호가 조회되어 R-KEY 규칙을 정면으로 위반한다.

수동 실행: import_claude_code_session.py <transcript.jsonl> [session_id]
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 터미널 대화 전용 워크스페이스([TERM] 터미널 대화).
# 이전에는 [CEO] 통합지시로 들어가, 실제 지시 세션 25건 사이에 자동 적재된
# 터미널 기록 40건이 섞여 목록을 덮었다. 성격이 다른 자료이므로 분리한다.
WORKSPACE_ID = os.getenv("AADS_IMPORT_WORKSPACE_ID", "ce8e8bd2-9105-4fb7-914e-a62a236c0ac3")
TENANT_ID = os.getenv("AADS_IMPORT_TENANT_ID", "2d701a8c-9596-4757-8588-faa4f7837112")
PG_CONTAINER = os.getenv("AADS_PG_CONTAINER", "aads-postgres")
PG_USER = os.getenv("AADS_PG_USER", "aads")
PG_DB = os.getenv("AADS_PG_DB", "aads")
PG_PASSWORD = os.getenv("AADS_PG_PASSWORD", "")
PSQL_IN_CONTAINER = ("sh", "-c", 'PGPASSWORD="${PGPASSWORD:-$POSTGRES_PASSWORD}" exec psql "$@"', "psql")


def _db_password_for_redaction() -> str:
    value = PG_PASSWORD or os.getenv("POSTGRES_PASSWORD", "")
    if value:
        return value
    try:
        for line in (Path(__file__).resolve().parents[1] / ".env").read_text(encoding="utf-8").splitlines():
            key, _, val = line.strip().partition("=")
            if key == "POSTGRES_PASSWORD":
                return val.strip().strip("\"'")
    except OSError:
        pass
    return ""


# 본문에 실려서는 안 되는 값들. 값 자체를 지우고 무엇이었는지만 남긴다.
REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"sk-ant-o[ar]t01-[A-Za-z0-9_\-]{20,}"), "[REDACTED:anthropic-oauth]"),
    (re.compile(r"sk-ant-api\d{2}-[A-Za-z0-9_\-]{20,}"), "[REDACTED:anthropic-api]"),
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "[REDACTED:api-key]"),
    (re.compile(r"(PGPASSWORD=)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(://[^:/@\s]*:)[^@/\s]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(X-Claude-Relay-Secret:\s*)\S+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(password[\"'\s:=]+)([^\s\"',;)]{6,})"), r"\1[REDACTED]"),
    (re.compile(r"\b(ghp_|gho_|github_pat_)[A-Za-z0-9_]{20,}"), "[REDACTED:github]"),
    # 텔레그램 봇 토큰. 2026-09-14 .env 를 화면에 출력하다 그대로 노출됐고,
    # 기존 패턴 어느 것에도 걸리지 않아 평문으로 적재될 뻔했다.
    (re.compile(r"\b\d{8,12}:AA[A-Za-z0-9_\-]{30,}"), "[REDACTED:telegram-bot]"),
    # 슬랙·디스코드도 같은 형태로 새어나간다.
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack]"),
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/\S+"), "[REDACTED:discord-webhook]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[REDACTED:private-key]"),
]
# 알려진 평문 비밀번호는 정규식으로 못 잡는 자리에도 나오므로 문자열로 한 번 더 훑는다.
LITERAL_SECRETS = [s for s in (_db_password_for_redaction(), os.getenv("AADS_EXTRA_SECRET", "")) if len(s) >= 6]


def redact(text: str) -> str:
    if not text:
        return text
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    for literal in LITERAL_SECRETS:
        text = text.replace(literal, "[REDACTED]")
    return text


def _blocks_to_text(content) -> tuple[str, list[dict]]:
    """message.content → (본문 텍스트, 도구 이벤트)."""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return "", []
    parts: list[str] = []
    tools: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(str(block.get("text") or ""))
        elif btype == "thinking":
            continue  # 사고 과정은 검색 가치가 낮고 양이 크다
        elif btype == "tool_use":
            tools.append({
                "type": "tool_use",
                "tool_name": str(block.get("name") or ""),
                "tool_use_id": str(block.get("id") or ""),
            })
        elif btype == "tool_result":
            tools.append({
                "type": "tool_result",
                "tool_use_id": str(block.get("tool_use_id") or ""),
                "is_error": bool(block.get("is_error")),
            })
    return "\n".join(p for p in parts if p), tools


def parse_codex_transcript(path: Path) -> list[dict]:
    """Codex rollout-*.jsonl. Claude Code 와 형식이 다르다.

    엔트리는 {type, payload} 이고 대화는 type="response_item",
    payload.type="message" 에 담긴다. role="developer" 는 스킬 안내와
    "Approved command prefix saved" 같은 시스템 주입이라 대화가 아니다.
    """
    rows: list[dict] = []
    for line in path.open(encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue
        if entry.get("type") != "response_item":
            continue
        payload = entry.get("payload") or {}
        if payload.get("type") != "message":
            continue
        role = payload.get("role")
        if role not in ("user", "assistant"):
            continue
        blocks = payload.get("content")
        parts: list[str] = []
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") in ("input_text", "output_text", "text"):
                    parts.append(str(block.get("text") or ""))
        text = redact("\n".join(p for p in parts if p).strip())
        # 환경 컨텍스트 주입은 사용자가 쓴 말이 아니다
        if not text or text.startswith("<environment_context>"):
            continue
        rows.append({
            "role": role,
            "content": text,
            "model": "codex" if role == "assistant" else "",
            "tools": [],
            "ts": entry.get("timestamp") or "",
        })
    return rows


def detect_format(path: Path) -> str:
    """첫 유효 엔트리로 형식을 판별한다."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except (ValueError, TypeError):
                continue
            if entry.get("type") in ("session_meta", "response_item", "event_msg"):
                return "codex"
            return "claude-code"
    return "claude-code"


def parse_transcript(path: Path) -> list[dict]:
    """대화만 추린다. mode/bridge-session 같은 런타임 메타는 버린다."""
    rows: list[dict] = []
    for line in path.open(encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue
        role = entry.get("type")
        if role not in ("user", "assistant"):
            continue
        message = entry.get("message") or {}
        text, tools = _blocks_to_text(message.get("content"))
        text = redact(text.strip())
        if not text:
            continue
        rows.append({
            "role": role,
            "content": text,
            "model": str(message.get("model") or "") if role == "assistant" else "",
            "tools": tools,
            "ts": entry.get("timestamp") or "",
        })
    return rows


def psql(sql: str, *, capture: bool = True) -> str:
    effective_pw = PG_PASSWORD or os.environ.get("PGPASSWORD", "")
    cmd = ["docker", "exec", "-i"]
    env = dict(os.environ)
    if effective_pw:
        cmd.extend(["-e", "PGPASSWORD"])
        env["PGPASSWORD"] = effective_pw
    cmd.extend([PG_CONTAINER, *PSQL_IN_CONTAINER, "-U", PG_USER, "-d", PG_DB, "-At", "-f", "-"])
    proc = subprocess.run(cmd, input=sql, text=True, capture_output=capture, timeout=180, env=env)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "")[:400])
    return (proc.stdout or "").strip()


def sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def existing_import(session_id: str) -> tuple[str, int] | None:
    """이미 적재된 세션이면 (AADS 세션 id, 적재된 행 수)를 돌려준다.

    예전에는 적재 여부만 bool 로 돌려주고 호출부가 곧바로 반환했다. 그래서 진행
    중인 세션을 주기 스캔이 한 번 집어가면, 그 뒤에 오간 대화는 SessionEnd 훅이
    돌아도 "already imported" 로 막혀 **영원히 들어오지 못했다.** 이어붙이려면
    어디까지 넣었는지를 알아야 한다.
    """
    out = psql(
        "SELECT aads_session_id::text, coalesce((metadata->>'entries')::int, 0) "
        "FROM external_chat_sessions "
        f"WHERE provider IN ('claude-code','codex') AND external_user_id={sql_literal(session_id)} "
        "ORDER BY created_at LIMIT 1;"
    ).strip()
    if not out:
        return None
    parts = out.split("|")
    if len(parts) < 2 or not parts[0]:
        return None
    try:
        return parts[0], int(parts[1] or 0)
    except ValueError:
        return parts[0], 0


def _parse_ts(value) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def assign_timestamps(rows: list[dict], path: Path) -> None:
    """각 행에 created_at 을 박는다.

    예전에는 DB 기본값 now() 에 맡겼다. 한 트랜잭션의 now() 는 모든 행이 같은
    값이고 앱은 created_at 으로 정렬하므로(보조키는 랜덤 uuid), **한 번에 넣은
    대화가 통째로 순서를 잃었다.** 2026-09-13 검증에서 질문보다 답변이 앞서는
    것으로 드러났다.

    트랜스크립트에 있는 실제 시각을 쓴다. 없거나 거꾸로 가면 바로 앞 행에서
    1밀리초씩 밀어 순서만은 지킨다.
    """
    try:
        fallback = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        fallback = datetime.now(timezone.utc)
    last: datetime | None = None
    for row in rows:
        ts = _parse_ts(row.get("ts"))
        if ts is None or (last is not None and ts <= last):
            ts = (last or fallback) + timedelta(milliseconds=1)
        last = ts
        row["created_at"] = ts.isoformat()


# 사용자가 쓴 말이 아닌 첫 행들. 제목으로 뽑으면 세션을 구분할 수 없다.
_NOT_USER_SPEECH = (
    "<local-command", "<command-name>", "<command-message>", "<command-args>",
    "<environment_context>", "<system-reminder>", "Caveat:",
    "This session is being continued", "<user-prompt-submit-hook>",
    "<task-notification>", "[SYSTEM NOTIFICATION",
)


def pick_title(rows: list[dict]) -> str:
    """세션 제목을 고른다. 사람이 실제로 한 말 중 첫 줄이다.

    예전에는 role=user 인 첫 행을 그대로 썼다. 그런데 터미널 세션의 첫 user
    행은 거의 항상 슬래시 명령 에코나 caveat 블록이라, 목록이 전부
    "<local-command-caveat>Caveat: The messag..." 로 찍혀 세션을 구분할 수
    없었다(2026-09-13 실측: 402건 중 상위가 전부 이 형태).
    """
    for row in rows:
        if row.get("role") != "user":
            continue
        text = str(row.get("content") or "").strip()
        if not text or text.startswith(_NOT_USER_SPEECH):
            continue
        line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        if line:
            return line[:120]
    return "terminal session"


def message_inserts(aads_session: str, rows: list[dict]) -> list[str]:
    return [
        "INSERT INTO chat_messages "
        "(session_id, role, content, model_used, intent, tools_called, created_at) VALUES ("
        f"{sql_literal(aads_session)}::uuid, {sql_literal(row['role'])}, "
        f"{sql_literal(row['content'])}, "
        f"{sql_literal(row['model']) if row['model'] else 'NULL'}, "
        "'claude_code_terminal', "
        f"{sql_literal(json.dumps(row['tools'], ensure_ascii=False))}::jsonb, "
        f"{sql_literal(row['created_at'])}::timestamptz);"
        for row in rows
    ]


def main() -> int:
    payload: dict = {}
    if not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except (ValueError, TypeError):
            payload = {}

    transcript = sys.argv[1] if len(sys.argv) > 1 else payload.get("transcript_path") or ""
    session_id = sys.argv[2] if len(sys.argv) > 2 else str(payload.get("session_id") or "")

    if not transcript and session_id:
        hits = sorted(Path("/root/.claude/projects").glob(f"*/{session_id}.jsonl"))
        if hits:
            transcript = str(hits[0])
    if not transcript:
        print("no transcript path", file=sys.stderr)
        return 0  # 훅은 세션 종료를 막으면 안 된다

    path = Path(transcript)
    if not path.is_file():
        print(f"transcript missing: {path}", file=sys.stderr)
        return 0
    session_id = session_id or path.stem

    try:
        fmt = detect_format(path)
        rows = parse_codex_transcript(path) if fmt == "codex" else parse_transcript(path)
        if not rows:
            print("no conversational rows")
            return 0
        assign_timestamps(rows, path)

        # 이미 적재된 세션이면 늘어난 만큼만 이어붙인다.
        #
        # 트랜스크립트는 append-only 이고 파서의 필터링은 결정적이므로, 앞부분
        # 행은 다시 읽어도 그대로다. 따라서 개수 차이가 곧 새로 생긴 대화다.
        # 이 덕분에 주기 스캔과 SessionEnd 훅이 겹쳐 돌아도 안전하다 —
        # 훅은 마지막 남은 분량을 넣는 한 번의 호출이 될 뿐이다.
        existing = existing_import(session_id)
        if existing:
            aads_session, imported_count = existing
            if len(rows) <= imported_count:
                print(f"already imported: {session_id} ({imported_count} rows)")
                return 0
            new_rows = rows[imported_count:]
            stmts = ["BEGIN;"]
            stmts.extend(message_inserts(aads_session, new_rows))
            stmts.append(
                f"UPDATE chat_sessions SET message_count={len(rows)}, updated_at=NOW() "
                f"WHERE id={sql_literal(aads_session)}::uuid;"
            )
            stmts.append(
                "UPDATE external_chat_sessions SET metadata = metadata || "
                f"jsonb_build_object('entries', {len(rows)}, 'last_appended_at', NOW()::text) "
                "WHERE provider IN ('claude-code','codex') "
                f"AND external_user_id={sql_literal(session_id)};"
            )
            stmts.append("COMMIT;")
            psql("\n".join(stmts))
            print(f"appended {len(new_rows)} messages -> {aads_session}")
            return 0

        aads_session = str(uuid.uuid4())
        title = pick_title(rows)

        stmts = [
            "BEGIN;",
            "INSERT INTO chat_sessions (id, workspace_id, tenant_id, title, message_count) VALUES ("
            f"{sql_literal(aads_session)}::uuid, {sql_literal(WORKSPACE_ID)}::uuid, "
            f"{sql_literal(TENANT_ID)}::uuid, {sql_literal(title)}, {len(rows)});",
        ]
        stmts.extend(message_inserts(aads_session, rows))
        meta = json.dumps({
            "source_file": str(path),
            "format": fmt,
            "cwd": payload.get("cwd") or "",
            "entries": len(rows),
            "redacted": True,
        }, ensure_ascii=False)
        stmts.append(
            "INSERT INTO external_chat_sessions "
            "(provider, service, external_user_id, display_name, aads_session_id, tenant_id, metadata) VALUES ("
            f"{sql_literal(fmt)}, 'terminal', {sql_literal(session_id)}, "
            f"{sql_literal('Codex CLI' if fmt == 'codex' else 'Claude Code')}, "
            f"{sql_literal(aads_session)}::uuid, {sql_literal(TENANT_ID)}::uuid, {sql_literal(meta)}::jsonb);"
        )
        stmts.append("COMMIT;")
        psql("\n".join(stmts))
        print(f"imported {len(rows)} messages -> {aads_session}")
    except Exception as exc:  # 훅은 어떤 경우에도 세션 종료를 방해하지 않는다
        print(f"import failed: {str(exc)[:300]}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
