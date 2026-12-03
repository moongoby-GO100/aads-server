"""대체된 턴 작업 요약 — 기록된 도구 횟수를 삭제/요약 판정 전에 반영 (runner-fae22c82 리뷰 P1-1/P1-2).

상태를 가진 가짜 연결로 ``_mark_execution_interrupted`` 를 직접 호출한다.
GREATEST 병합 SQL 이 실제로 들어 있는지는 가짜가 SQL 을 해석해 반영하므로
병합을 빼면 diagnostics.tool_count 가 덮어써져 테스트가 실패한다.
"""
import json
import re
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import chat_service as svc

_LEGACY_EMPTY = "보존된 내용이 없습니다"


def _tools(n):
    return [{"type": "tool_use", "tool_name": f"t{i}", "tool_use_id": f"u{i}", "tool_input": {}}
            for i in range(n)]


class StatefulConn:
    """chat_turn_executions / chat_messages 를 dict 로 들고 UPDATE·DELETE·SELECT 를 반영한다."""

    def __init__(self, diag_count, tool_uses, results=None, elapsed=None):
        self.eid, self.mid = uuid4(), uuid4()
        diag = {"tool_count": diag_count}
        if elapsed is not None:
            diag["elapsed_sec"] = elapsed
        self.exec = {
            "status": "running", "owner_epoch": 1, "assistant_message_id": self.mid,
            "diag": diag, "interrupt_category": None,
        }
        self.msgs = {self.mid: {
            "content": "⏳ _AI가 응답을 생성 중입니다..._",
            "intent": "streaming_placeholder",
            "tools_called": json.dumps(_tools(tool_uses) + (results or [])),
            "execution_id": self.eid,
        }}

    async def fetch(self, q, *a):
        if "continuation:source" in q:
            if self.exec["status"] != "interrupted" or "turn_continuation" in self.exec["diag"]:
                return []
            message = self.msgs.get(self.mid) or {}
            return [{"id": self.eid, "content": message.get("content", ""),
                     "tools_called": message.get("tools_called", [])}]
        raise AssertionError(f"unexpected fetch: {q[:80]}")

    async def fetchrow(self, q, *a):
        if "lease_valid" in q:
            return {"status": self.exec["status"], "owner_instance": None,
                    "owner_epoch": self.exec["owner_epoch"], "completed_at": None,
                    "lease_valid": False}
        if "tools_called AS tools_called" in q:
            m = self.msgs.get(a[0])
            if not m:
                return None
            return {"tools_called": m["tools_called"], "diag": json.dumps(self.exec["diag"])}
        raise AssertionError(f"unexpected fetchrow: {q[:80]}")

    async def fetchval(self, q, *a):
        if "UPDATE chat_turn_executions" in q and "RETURNING id" in q:
            if self.exec["status"] not in ("running", "retrying"):
                return None
            self.exec["status"] = "interrupted"
            self.exec["interrupt_category"] = a[2]
            return self.eid
        if "SELECT started_at" in q:
            return None
        if "FROM chat_turn_executions" in q and "COALESCE(" in q:
            return self.exec["assistant_message_id"]
        if "SELECT id" in q and "FROM chat_messages" in q:
            return next(iter(self.msgs), None)
        if "INSERT INTO chat_messages" in q:
            return None
        raise AssertionError(f"unexpected fetchval: {q[:80]}")

    async def execute(self, q, *a):
        if "continuation:store" in q:
            self.exec["diag"].update(json.loads(a[1]))
            return "UPDATE 1"
        if "DELETE FROM chat_messages" in q:
            self.msgs.pop(a[0], None)
        elif "UPDATE chat_messages" in q and "SET content = $1" in q:
            m = self.msgs[a[1]]
            m["content"] = a[0]
            if "'interrupted_partial'" in q:
                m["intent"] = "interrupted_partial"
        elif "UPDATE chat_turn_executions" in q and "interruption_diagnostics" in q:
            payload_idx = 3 if "assistant_message_id" in q else 1
            payload = json.loads(a[payload_idx])
            merged = dict(self.exec["diag"])
            merged.update(payload)
            # SQL 에 GREATEST 병합이 있으면 기존 양수 tool_count 를 보존한다.
            if "GREATEST(" in q and "tool_count" in payload:
                merged["tool_count"] = max(int(self.exec["diag"].get("tool_count") or 0),
                                           int(payload["tool_count"] or 0))
            self.exec["diag"] = merged
            if "assistant_message_id" in q:
                self.exec["assistant_message_id"] = (
                    a[1] if a[2] else (a[1] if a[1] is not None else self.exec["assistant_message_id"])
                )
        # 그 외 UPDATE(chat_sessions, quality_details 등)는 상태 영향 없음.


async def _interrupt(monkeypatch, conn, *, mem_tools=0, superseded=True, delete_empty=True):
    sid = uuid4()
    monkeypatch.setattr(svc, "_streaming_state", {
        str(sid): {"content": "", "tool_count": mem_tools, "last_tool": ""}})
    reason = "stale_superseded_by_newer_user_message" if superseded else "client_disconnected"
    await svc._mark_execution_interrupted(
        conn, str(sid), str(conn.eid), reason,
        partial_content="", placeholder_id=str(conn.mid),
        delete_empty_placeholder=delete_empty,
    )


@pytest.mark.asyncio
async def test_a_diag7_memory0_tooluse0_summary_kept(monkeypatch):
    conn = StatefulConn(7, 0)
    await _interrupt(monkeypatch, conn)
    assert conn.mid in conn.msgs, "placeholder 가 삭제됨"
    assert conn.exec["assistant_message_id"] is not None
    text = conn.msgs[conn.mid]["content"]
    assert "도구 7회" in text and _LEGACY_EMPTY not in text


@pytest.mark.asyncio
async def test_b_diag7_memory0_tooluse3_summary_is_7(monkeypatch):
    conn = StatefulConn(7, 3)
    await _interrupt(monkeypatch, conn)
    assert "도구 7회" in conn.msgs[conn.mid]["content"]


@pytest.mark.asyncio
async def test_c_stored_diag_tool_count_stays_7(monkeypatch):
    conn = StatefulConn(7, 0)
    await _interrupt(monkeypatch, conn, mem_tools=0)
    assert conn.exec["diag"]["tool_count"] == 7


@pytest.mark.asyncio
async def test_c2_no_placeholder_lookup_still_keeps_diag_7(monkeypatch):
    """placeholder 를 못 찾아 사전 조회가 불가능해도 GREATEST 병합이 7→0 회귀를 막는다."""
    conn = StatefulConn(7, 0)
    conn.exec["assistant_message_id"] = None
    conn.msgs.clear()
    sid = uuid4()
    monkeypatch.setattr(svc, "_streaming_state", {str(sid): {"content": "", "tool_count": 0, "last_tool": ""}})
    await svc._mark_execution_interrupted(
        conn, str(sid), str(conn.eid), "stale_superseded_by_newer_user_message",
        partial_content="", placeholder_id=None, delete_empty_placeholder=True,
    )
    assert conn.exec["diag"]["tool_count"] == 7


@pytest.mark.asyncio
async def test_d_no_tools_keeps_legacy_delete(monkeypatch):
    conn = StatefulConn(0, 0)
    await _interrupt(monkeypatch, conn)
    assert conn.mid not in conn.msgs  # 기존 동작: 빈 placeholder 삭제
    assert conn.exec["diag"]["tool_count"] == 0


@pytest.mark.asyncio
async def test_d2_no_tools_notice_text_legacy():
    assert _LEGACY_EMPTY in svc._format_stale_placeholder_content(
        "⏳ _AI가 응답을 생성 중입니다..._", superseded=True, tool_count=0)


@pytest.mark.asyncio
async def test_e_secret_masked_in_stored_summary(monkeypatch):
    secret = "sk-ant-oat01-" + "A" * 40
    conn = StatefulConn(
        2, 1, results=[{"type": "tool_result", "tool_name": "t0", "tool_use_id": "u0", "content": f"token={secret}"}])
    await _interrupt(monkeypatch, conn)
    text = conn.msgs[conn.mid]["content"]
    assert secret not in text
    assert "마지막 결과" in text


@pytest.mark.asyncio
async def test_f_result_capped_300(monkeypatch):
    conn = StatefulConn(
        2, 1, results=[{"type": "tool_result", "tool_name": "t0", "tool_use_id": "u0", "content": "가" * 2000}])
    await _interrupt(monkeypatch, conn)
    last = conn.msgs[conn.mid]["content"].splitlines()[-1]
    assert last.startswith("마지막 결과") and len(last) <= 300


@pytest.mark.asyncio
async def test_g_non_superseded_output_unchanged(monkeypatch):
    progress = "⏳ _AI가 응답을 생성 중입니다... (도구 28회 호출 중, 최근: run_remote_command)_"
    out = svc._format_stale_placeholder_content(progress, work_extra={"last_result": "x"})
    assert out == (
        "⚠️ _응답 생성이 중단되어 여기까지 보존된 내용이 없습니다. "
        "같은 질문으로 다시 요청할 수 있습니다._"
    )
    assert svc._superseded_work_summary_notice(3, "a") == (
        "⚠️ _새 지시로 이 턴이 대체되었습니다. 여기까지 도구 3회를 실행했고(최근: a), 생성된 본문은 없습니다._"
    )
    # superseded=False 경로는 작업 요약으로 바뀌지 않는다.
    conn = StatefulConn(7, 0)
    await _interrupt(monkeypatch, conn, superseded=False, delete_empty=True)
    assert "도구 7회" not in (conn.msgs.get(conn.mid) or {}).get("content", "")
