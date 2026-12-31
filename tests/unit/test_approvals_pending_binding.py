"""승인 목록이 **못 붙는 카드를 팝업으로 되돌리는지** 지킨다.

2026-09-18 CEO 보고 — "승인카드를 올렸다는데 채팅창에서 안보이는데".

화면 규칙은 이렇다. `source_message_id` 가 있으면 그 응답 버블 아래
인라인으로 붙이고, **팝업·하단 카드에서는 뺀다**(같은 것을 두 군데서
물으면 두 번 눌러야 하는 것처럼 보이므로). 그래서 버블이 화면에 없는데
id 만 남아 있으면 카드는 인라인으로도 팝업으로도 뜨지 않는다.

서버가 마지막 방어선이다 — 붙을 메시지가 없거나 숨김/삭제면
`source_message_id` 를 NULL 로 내려 화면이 팝업으로 되돌리게 한다.

실제 DB 를 태우지 않고 SQL 문자열로 지킨다. 이 경로는 asyncpg 풀이 있어야
돌고 유닛 테스트는 DB 없이 돌기 때문이다.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from app.api import project_docs
from app.core import db_pool

SRC = Path(__file__).resolve().parents[2] / "app" / "api" / "project_docs.py"
SESSION = "abcdef01-2345-6789-abcd-ef0123456789"
TENANT = "00000000-0000-0000-0000-000000000001"
CONTEXT = {"tenant": {"id": TENANT}}


def _pending_sql() -> str:
    text = SRC.read_text(encoding="utf-8")
    start = text.index("async def approvals_pending(")
    end = text.index("\n@router", start) if "\n@router" in text[start:] else len(text)
    return text[start:end]


def test_붙을_메시지를_실제로_확인한다():
    sql = _pending_sql()
    assert "LEFT JOIN chat_messages m ON m.id = r.source_message_id" in sql


def test_없거나_숨김이거나_지워졌으면_NULL_로_내린다():
    sql = _pending_sql()
    assert "WHEN m.id IS NULL THEN NULL" in sql
    assert "WHEN m.is_hidden IS TRUE THEN NULL" in sql
    assert "WHEN m.deleted_at IS NOT NULL THEN NULL" in sql


def test_세션_필터와_대기_조건은_그대로다():
    """되돌림 방지 — 다른 세션 카드가 섞이거나 만료 카드가 뜨면 안 된다."""
    sql = _pending_sql()
    assert "r.decision = 'pending' AND r.tier = 'approve'" in sql
    assert "r.expires_at > now()" in sql
    assert "($2 = '' OR r.requested_by = $2)" in sql


def test_세션_조인은_UUID인_경우만_변환하고_같은_테넌트로_제한한다():
    sql = project_docs._APPROVAL_SESSION_JOIN
    assert "LEFT JOIN chat_sessions s" in sql
    assert "ON s.id = CASE" in sql
    assert "AND s.tenant_id = r.tenant_id" in sql
    assert "s.id::text" not in sql
    guard = re.search(r"WHEN r.requested_by ~ '([^']+)'\s+THEN r.requested_by::uuid\s+END", sql)
    assert guard
    assert re.fullmatch(guard[1], SESSION)
    assert re.fullmatch(guard[1], SESSION.upper())
    for invalid in ("", "not-a-uuid", SESSION[:-1], SESSION + "0", SESSION.replace("-", ""), "g" + SESSION[1:]):
        assert not re.fullmatch(guard[1], invalid)


class _Pool:
    def __init__(self, rows):
        self.rows = rows
        self.query = ""
        self.args = ()

    async def fetch(self, query, *args):
        self.query, self.args = query, args
        return self.rows


def _row(requested_by, session_title, **extra):
    return {
        "id": requested_by, "action_type": "tool", "action_summary": "summary",
        "risk_level": "low", "gate_source": "next_step", "tier": "approve",
        "requested_by": requested_by, "session_title": session_title,
        "work_key": "work", "at": "12-31 10:00", "expires_in_min": 10,
        "source_message_id": None, "decision": "pending", **extra,
    }


def test_pending_세션_이름과_제한_전_전체_건수(monkeypatch):
    pool = _Pool([_row(SESSION, "담당 대화", total=5),
                  _row("not-a-uuid", None, total=5)])
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    result = asyncio.run(project_docs.approvals_pending(limit=2, session_id="", context=CONTEXT))
    assert [row["session_title"] for row in result["pending"]] == ["담당 대화", None]
    assert result["count"] == 2 and result["total"] == 5
    sql = pool.query
    assert sql.index("count(*) OVER () AS total") < sql.index("LIMIT $1")
    assert sql.index("LIMIT $1") < sql.index("LEFT JOIN chat_messages") < sql.index("LEFT JOIN chat_sessions")
    assert "NULLIF(s.title, '') AS session_title" in sql
    assert "ORDER BY risk_order, r.created_at DESC, r.id DESC" in sql
    assert "ORDER BY r.risk_order, r.created_at DESC, r.id DESC" in sql
    assert pool.args == (2, "", TENANT)


def test_pending_결과가_없으면_전체_건수도_0(monkeypatch):
    monkeypatch.setattr(db_pool, "get_pool", lambda: _Pool([]))
    result = asyncio.run(project_docs.approvals_pending(limit=1, session_id="missing", context=CONTEXT))
    assert result["count"] == result["total"] == 0


@pytest.mark.parametrize(("include", "predicate"), [
    (False, "r.decision = 'notified'"),
    (True, "r.decision IN ('notified', 'acknowledged')"),
])
def test_notifications_최신_카드만_조인하고_동일_시각에도_정렬한다(monkeypatch, include, predicate):
    first = _row(SESSION, "담당 대화")
    second = _row("not-a-uuid", None)
    first["decision"] = "notified"
    second["decision"] = "acknowledged" if include else "notified"
    pool = _Pool([first, second])
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    result = asyncio.run(project_docs.approvals_notifications(limit=2, include_acknowledged=include, context=CONTEXT))
    assert [row["session_title"] for row in result["notifications"]] == ["담당 대화", None]
    assert [row["decision"] for row in result["notifications"]] == [first["decision"], second["decision"]]
    assert result["notifications"][1]["requested_by"] == "not-a-uuid"
    assert result["count"] == 2
    assert pool.args == (2, TENANT)
    sql = pool.query
    assert f"WHERE r.tier = 'notify' AND {predicate}" in sql
    assert "NULLIF(s.title, '') AS session_title" in sql
    order = "ORDER BY r.created_at DESC, r.id DESC"
    assert sql.index(order) < sql.index("LIMIT $1") < sql.index("LEFT JOIN chat_sessions") < sql.rindex(order)
