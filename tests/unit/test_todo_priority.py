"""TODO 우선순위 — metadata.priority 해석, 정렬, 프롬프트 표시, 생성 시 부여."""
import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

from app.services import chat_todo_service as svc
from app.services.chat_todo_service import (
    build_todo_prompt_block,
    more_urgent,
    priority_rank,
    todo_priority,
)


def test_todo_priority_from_title_tag():
    assert todo_priority("[작업 중] [P0/XS] 핫픽스 (runner-1234abcd)") == "P0"
    assert todo_priority("[P1] 설계") == "P1"
    assert todo_priority("P0 없음") is None
    assert todo_priority(None) is None
    assert todo_priority("[P4] 범위 밖") is None


def test_todo_priority_metadata_wins_when_valid():
    assert todo_priority("x", {"priority": "p1"}) == "P1"
    assert todo_priority("[P2] y", {"priority": "P9"}) == "P2"
    assert todo_priority("[P3] y", {"priority": "P0"}) == "P0"
    assert todo_priority("x", '{"priority": "P2"}') == "P2"
    assert todo_priority("x", "깨진 json") is None


def test_more_urgent():
    assert more_urgent("P1", None, "P0") == "P0"
    assert more_urgent(None) is None
    assert more_urgent() is None
    assert more_urgent("P3", "P9", "") == "P3"


def test_priority_rank_puts_unmarked_last():
    assert priority_rank({"title": "[P0] a"}) == 0
    assert priority_rank({"title": "a", "metadata": {"priority": "P3"}}) == 3
    assert priority_rank({"title": "a"}) == 4


def test_prompt_block_sorted_by_priority_without_duplicate_tag():
    block = build_todo_prompt_block([
        {"id": "1", "title": "a", "status": "pending"},
        {"id": "2", "title": "[P1] b", "status": "pending"},
        {"id": "3", "title": "c", "status": "pending", "metadata": {"priority": "P0"}},
    ])
    assert block.index("todo_id=3") < block.index("todo_id=2") < block.index("todo_id=1")
    assert "[pending] [P0] c" in block
    assert "[pending] [P1] [P1] b" not in block
    assert "[pending] [P1] b (todo_id=2)" in block
    assert "[pending] a (todo_id=1)" in block
    assert "- 우선순위(P0→P1→P2→P3, 표시 없음은 마지막) 순서로 진행하라." in block
    lines = block.splitlines()
    assert lines.index("- 우선순위(P0→P1→P2→P3, 표시 없음은 마지막) 순서로 진행하라.") == \
        lines.index("- 최종 응답 전 TODO 누락 여부를 다시 점검하라.") + 1


def test_prompt_block_keeps_order_for_equal_priority():
    block = build_todo_prompt_block([
        {"id": str(n), "title": f"t{n}", "status": "pending"} for n in (3, 1, 2)
    ])
    assert block.index("todo_id=3") < block.index("todo_id=1") < block.index("todo_id=2")
    assert "1. [pending] t3 (todo_id=3)" in block


class _Conn:
    """create_todo_items 의 INSERT 인자만 가로채는 가짜 연결."""

    def __init__(self, existing=None):
        self.inserted = []
        self.existing = existing

    @asynccontextmanager
    async def transaction(self):
        yield self

    async def execute(self, sql, *args):
        return None

    async def fetchrow(self, sql, *args):
        if sql.startswith("SELECT id FROM chat_sessions"):
            return {"id": args[0]}
        if sql.startswith("SELECT * FROM chat_todo_items"):
            return self.existing
        if "INSERT INTO chat_todo_items" in sql:
            sid, mid, eid, title, status, sort_order, source, meta = args
            row = {"id": uuid4(), "session_id": sid, "title": title, "status": status,
                   "sort_order": sort_order, "source": source, "metadata": meta}
            self.inserted.append(row)
            return row
        raise AssertionError(sql)


def _create(monkeypatch, titles, *, metadata=None, guarded=False, conn=None):
    async def flag(*args, **kwargs):
        return guarded

    from app.services import session_mission
    monkeypatch.setattr(session_mission, "is_mission_flag_on", flag)
    conn = conn or _Conn()
    rows = asyncio.run(svc.create_todo_items(
        session_id=str(uuid4()), titles=titles, metadata=metadata, conn=conn))
    return conn, rows


def test_create_assigns_priority_per_row(monkeypatch):
    shared = {"requires_tool": True}
    conn, rows = _create(monkeypatch, ["[P0] 급함", "평범", "[P2/S] 나중"], metadata=shared)
    metas = [json.loads(r["metadata"]) for r in conn.inserted]
    assert [m.get("priority") for m in metas] == ["P0", None, "P2"]
    # 호출자가 넘긴 사전은 행마다 복사되어 오염되지 않는다.
    assert "priority" not in shared
    assert [r["metadata"].get("priority") for r in rows] == ["P0", None, "P2"]


def test_create_keeps_explicit_priority(monkeypatch):
    conn, _ = _create(monkeypatch, ["[P0] 급함"], metadata={"priority": "P3"})
    assert json.loads(conn.inserted[0]["metadata"])["priority"] == "P3"


def test_create_assigns_priority_on_guarded_path(monkeypatch):
    conn, _ = _create(monkeypatch, ["[P1] 보호 경로"], guarded=True)
    assert json.loads(conn.inserted[0]["metadata"])["priority"] == "P1"
