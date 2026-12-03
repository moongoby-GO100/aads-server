"""compaction_service R2 — 요약 모델, 실패 시 압축 중단, UPDATE 형태. DB·LLM 전부 mock."""
import asyncio
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import compaction_service as cs

SID = "12345678-1234-1234-1234-123456789012"


def _msgs(n=30):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(n)]


def _llm_reply(text):
    return types.SimpleNamespace(content=[types.SimpleNamespace(text=text)])


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _conn(existing=None, cutoff="CUT"):
    c = MagicMock()
    row = {"summary": existing, "content": existing} if existing else None
    c.fetchrow = AsyncMock(return_value=row)
    c.fetchval = AsyncMock(side_effect=lambda sql, *a: cutoff if "OFFSET" in sql else None)
    c.execute = AsyncMock()
    c.transaction = MagicMock(return_value=_Tx())
    return c


def _fake_pool(monkeypatch):
    obs_conn = MagicMock()
    obs_conn.fetchrow = AsyncMock(return_value=None)
    obs_conn.execute = AsyncMock()

    class _Acq:
        async def __aenter__(self):
            return obs_conn

        async def __aexit__(self, *a):
            return False

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Acq())
    getter = MagicMock(return_value=pool)
    monkeypatch.setattr("app.core.db_pool.get_pool", getter)
    return getter, obs_conn


def test_success_path(monkeypatch):
    llm = AsyncMock(return_value=_llm_reply("## CEO 주요 지시사항\n1. 테스트\n\n## 다음\nx"))
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", llm)
    getter, obs_conn = _fake_pool(monkeypatch)
    sync = AsyncMock()
    monkeypatch.setattr(cs, "_sync_to_observations", sync)
    conn = _conn()
    out = asyncio.run(cs.check_and_compact(SID, _msgs(), conn))
    assert llm.call_args.kwargs["model"] == cs._COMPACTION_MODEL == "qwen-flash"
    sqls = [c.args[0] for c in conn.execute.call_args_list]
    assert any("INSERT INTO session_notes" in q and "'compaction'" in q for q in sqls)
    assert any("UPDATE chat_messages" in q for q in sqls)
    getter.assert_called_once()
    sync.assert_awaited_once()
    assert sync.call_args.args[0] is obs_conn
    assert out[0]["content"].startswith("[SYSTEM")


def test_summary_failure_aborts(monkeypatch):
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", AsyncMock(side_effect=RuntimeError("404")))
    getter, _ = _fake_pool(monkeypatch)
    conn = _conn()
    msgs = _msgs()
    out = asyncio.run(cs.check_and_compact(SID, msgs, conn))
    # 요약 실패 시: [안내 메시지] + recent를 반환 (DB 미변경)
    assert len(out) == cs.COMPACTION_KEEP_RECENT + 1
    assert out[0]["role"] == "user"
    assert out[0]["content"].startswith("[SYSTEM: 이전")
    assert "요약에 실패해" in out[0]["content"]
    # 최근 메시지들이 뒤따름
    expected_recent = msgs[-cs.COMPACTION_KEEP_RECENT:]
    assert out[1:] == expected_recent
    conn.execute.assert_not_called()
    getter.assert_not_called()


def test_empty_summary_aborts(monkeypatch):
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", AsyncMock(return_value=_llm_reply("  ")))
    getter, _ = _fake_pool(monkeypatch)
    conn = _conn()
    msgs = _msgs()
    out = asyncio.run(cs.check_and_compact(SID, msgs, conn))
    # 빈 요약 시: [안내 메시지] + recent를 반환 (DB 미변경)
    assert len(out) == cs.COMPACTION_KEEP_RECENT + 1
    assert out[0]["role"] == "user"
    assert out[0]["content"].startswith("[SYSTEM: 이전")
    assert "요약에 실패해" in out[0]["content"]
    # 최근 메시지들이 뒤따름
    expected_recent = msgs[-cs.COMPACTION_KEEP_RECENT:]
    assert out[1:] == expected_recent
    conn.execute.assert_not_called()
    getter.assert_not_called()


def test_error_placeholder_not_merged(monkeypatch):
    llm = AsyncMock(return_value=_llm_reply("새 요약"))
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", llm)
    _fake_pool(monkeypatch)
    merge = AsyncMock(return_value="merged")
    monkeypatch.setattr(cs, "_merge_summaries", merge)
    monkeypatch.setattr(cs, "_sync_to_observations", AsyncMock())
    conn = _conn(existing="[압축 오류, 원본 3개 메시지]")
    out = asyncio.run(cs.check_and_compact(SID, _msgs(), conn))
    merge.assert_not_called()
    assert llm.await_count == 1
    assert "새 요약" in out[0]["content"]
    assert "[압축 오류" not in out[0]["content"]


def test_update_sql_uses_created_at_not_not_in(monkeypatch):
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", AsyncMock(return_value=_llm_reply("요약")))
    _fake_pool(monkeypatch)
    monkeypatch.setattr(cs, "_sync_to_observations", AsyncMock())
    conn = _conn()
    asyncio.run(cs.check_and_compact(SID, _msgs(), conn))
    upd = [c for c in conn.execute.call_args_list if "UPDATE chat_messages" in c.args[0]]
    assert len(upd) == 1
    assert "NOT IN" not in upd[0].args[0]
    assert "created_at <" in upd[0].args[0]
    assert upd[0].args[2] == "CUT"


def test_no_update_when_few_messages(monkeypatch):
    monkeypatch.setattr(cs, "call_llm_messages_with_fallback", AsyncMock(return_value=_llm_reply("요약")))
    _fake_pool(monkeypatch)
    monkeypatch.setattr(cs, "_sync_to_observations", AsyncMock())
    conn = _conn(cutoff=None)
    asyncio.run(cs.check_and_compact(SID, _msgs(), conn))
    assert not any("UPDATE chat_messages" in c.args[0] for c in conn.execute.call_args_list)


def test_no_compression_when_no_to_compress(monkeypatch):
    """to_compress가 비어있으면 원본 메시지 반환 (압축 대상이 없음)."""
    getter, _ = _fake_pool(monkeypatch)
    conn = _conn()
    # COMPACTION_KEEP_RECENT 이하의 메시지만 전달
    few_msgs = _msgs(cs.COMPACTION_KEEP_RECENT - 1)
    out = asyncio.run(cs.check_and_compact(SID, few_msgs, conn))
    # 압축할 메시지가 없으므로 원본 반환
    assert out == few_msgs
    conn.execute.assert_not_called()
    getter.assert_not_called()
