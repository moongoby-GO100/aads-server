"""이미 받아 둔 승인·목표 설정이면 다음 단계 카드를 올리지 않는다.

## 왜 필요한가

2026-09-17 대표님 지적 — "승인 팝업이 목표 진행시에도 계속 뜨는듯한데
목표 승인설정이 되면 자동승인 범위안에서는 자동으로 진행되어야 하는거
아닌가".

두 곳이 어긋나 있었다.

1. 제안 카드의 범위 조회가 `mission`·`goal` 두 개만 보고 있었다. 그 사이
   실행 게이트(`live_trading_guard.is_approved`)에는 `session`·`project`
   가 붙었다. 그래서 "이 프로젝트 전체 100회" 를 눌러 두셔도 다음 단계는
   계속 물었다 — 24시간 next_step 카드 197장(실측).
2. `goals.approval_policy`(목표 승인 설정)를 제안 카드가 아예 보지
   않았다. 목표를 진행하는 내내 "이걸 할까요" 가 떴다.

이 파일이 지키는 것.

- 범위 목록은 실행 게이트와 **같이** 움직인다. 한쪽만 늘리면 그 범위는
  실행만 통과하고 카드는 계속 뜬다.
- 목표 설정은 **읽기만** 한다. 여기서 횟수를 세면 한 번의 일에 두 번
  깎인다 — 소비는 실제 실행 시점의 게이트가 센다.
- 상한이 없으면 설정이 아니라 게이트 해제다. 남은 횟수 조건이 조회에서
  빠지지 않는다.
"""
from __future__ import annotations

import asyncio

from app.services.next_step_proposals import (
    _covered_by_existing_grant,
    _goal_policy_covers,
    _session_project,
)


class _Conn:
    """fetchrow/fetchval 만 흉내 내는 가짜 커넥션."""

    def __init__(self, row=None, val=None, raises: BaseException | None = None):
        self.row = row
        self.val = val
        self.raises = raises
        self.sql = ""
        self.args: tuple = ()
        self.executed: list = []

    async def fetchrow(self, sql, *args):
        self.sql = sql
        self.args = args
        if self.raises is not None:
            raise self.raises
        return self.row

    async def fetchval(self, sql, *args):
        self.sql = sql
        self.args = args
        if self.raises is not None:
            raise self.raises
        return self.val

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


# ─── 승인 범위 ────────────────────────────────────────────────────────


def test_네_범위를_모두_본다():
    """session·project 가 빠지면 대표님이 눌러 둔 승인이 무시된다."""
    conn = _Conn(row={"id": "grant-1"})
    asyncio.run(_covered_by_existing_grant(conn, "sess-1", "run_remote_command", "AADS"))
    sql = conn.sql
    for scope in ("'goal'", "'mission', 'session'", "'project'"):
        assert scope in sql, f"{scope} 범위가 조회에서 빠졌다"


def test_프로젝트를_모르면_project_범위로_통과하지_않는다():
    """무엇을 여는지 모르는 채로 여는 것이 가장 나쁘다."""
    conn = _Conn(row=None)
    asyncio.run(_covered_by_existing_grant(conn, "sess-1", "tool", ""))
    assert conn.args[2] == ""
    assert "$3 <> ''" in conn.sql


def test_프로젝트_키는_대문자로_맞춘다():
    conn = _Conn(row=None)
    asyncio.run(_covered_by_existing_grant(conn, "sess-1", "tool", "aads"))
    assert conn.args[2] == "AADS"


def test_도구가_없어도_조회한다():
    """제안에 도구가 안 적혀 있다고 승인 범위를 안 볼 이유는 없다.

    예전에는 tool 이 비면 즉시 None 이라, 도구를 특정하지 않은 제안은
    범위 승인이 있어도 항상 카드가 됐다."""
    conn = _Conn(row={"id": "grant-2"})
    got = asyncio.run(_covered_by_existing_grant(conn, "sess-1", "", "AADS"))
    assert got == "grant-2"
    # 도구가 비어도 'next_step' 은 남는다 — 제안 카드에 눌러 두신 승인이
    # 그 자리다. 빈 문자열이 섞이면 action_type = '' 에 걸려 아무것도 안 맞는다.
    assert conn.args[1] == ["next_step"]


def test_도구_승인과_제안_승인을_모두_본다():
    """대표님이 제안 카드에 '이 프로젝트 전체' 를 누르면 그 승인의
    action_type 은 도구 이름이 아니라 next_step 이다."""
    conn = _Conn(row=None)
    asyncio.run(_covered_by_existing_grant(conn, "sess-1", "run_remote_command", "AADS"))
    assert conn.args[1] == ["run_remote_command", "next_step"]
    assert "ANY($2::text[])" in conn.sql


def test_남은_횟수가_없으면_덮지_않는다():
    conn = _Conn(row=None)
    asyncio.run(_covered_by_existing_grant(conn, "sess-1", "tool", "AADS"))
    assert "< COALESCE(r.max_executions, 1)" in conn.sql


def test_조회_실패는_카드로_떨어진다():
    """묻는 쪽이 잘못 통과시키는 쪽보다 낫다."""
    conn = _Conn(raises=RuntimeError("relation does not exist"))
    assert asyncio.run(_covered_by_existing_grant(conn, "s", "t", "AADS")) is None


# ─── 목표 승인 설정 ───────────────────────────────────────────────────


def test_목표_설정이_덮으면_목표_id_를_준다():
    conn = _Conn(row={"id": "goal-1", "title": "AAG"})
    got = asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "GO100"))
    assert got == "goal-1"
    assert conn.args == ("sess-1", "auto_approve_high", "GO100")


def test_다른_프로젝트_목표는_덮지_않는다():
    class _GoalProjectConn(_Conn):
        async def fetchrow(self, sql, *args):
            self.sql, self.args = sql, args
            # 가짜 DB의 목표는 GO100 이므로 AADS 세션에는 매칭되지 않는다.
            return {"id": "goal-1"} if args[2].upper() == "GO100" else None

    conn = _GoalProjectConn()
    got = asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "AADS"))
    assert got is None
    assert "UPPER(COALESCE(g.project, '')) = UPPER($3)" in conn.sql
    assert conn.args[2] == "AADS"


def test_세션_프로젝트를_모르면_목표_설정을_보지_않는다():
    conn = _Conn(row={"id": "goal-1"})
    assert asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "")) is None
    assert conn.args == ()


def test_위험도에_따라_보는_필드가_다르다():
    conn = _Conn(row=None)
    asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "GO100"))
    assert conn.args[1] == "auto_approve_high"
    asyncio.run(_goal_policy_covers(conn, "sess-1", "critical", "GO100"))
    assert conn.args[1] == "auto_approve_critical"


def test_목표_설정은_횟수_상한을_본다():
    conn = _Conn(row=None)
    asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "GO100"))
    assert "max_executions" in conn.sql and "'used'" in conn.sql


def test_끝난_목표는_덮지_않는다():
    conn = _Conn(row=None)
    asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "GO100"))
    assert "g.status IN ('draft', 'active', 'blocked')" in conn.sql
    assert "link_state" in conn.sql


def test_목표_설정_조회는_횟수를_세지_않는다():
    """소비는 실제 실행 시점의 게이트가 센다. 여기서 세면 두 번 깎인다."""
    conn = _Conn(row={"id": "goal-1", "title": "AAG"})
    asyncio.run(_goal_policy_covers(conn, "sess-1", "high", "GO100"))
    assert conn.executed == []


def test_세션을_모르면_목표_설정을_보지_않는다():
    conn = _Conn(row={"id": "goal-1", "title": "AAG"})
    assert asyncio.run(_goal_policy_covers(conn, "", "high", "GO100")) is None


def test_승인_게이트_경로는_자동통과_제외목록에_포함된다():
    from app.services.live_trading_guard import is_approval_protected_path

    assert is_approval_protected_path("patch app/services/live_trading_guard.py")
    assert is_approval_protected_path("app/routers/goals.py approval-policy")
    assert not is_approval_protected_path("app/services/reporting.py")


# ─── 세션 프로젝트 ────────────────────────────────────────────────────


def test_세션_프로젝트를_읽는다():
    conn = _Conn(val="AADS")
    assert asyncio.run(_session_project(conn, "sess-1")) == "AADS"


def test_프로젝트를_못_읽으면_빈_문자열():
    """None 을 그대로 주면 project 범위 조회에서 잘못 매칭된다."""
    assert asyncio.run(_session_project(_Conn(val=None), "sess-1")) == ""
    conn = _Conn(raises=RuntimeError("no such column"))
    assert asyncio.run(_session_project(conn, "sess-1")) == ""


# ─── require_card ─────────────────────────────────────────────────────


class _CardConn:
    async def fetchval(self, sql, *args):
        if "INSERT INTO agent_permission_requests" in sql:
            return "22222222-2222-4222-8222-222222222222"
        return None  # 기존 pending 카드 없음


class _Acq:
    async def __aenter__(self):
        return _CardConn()

    async def __aexit__(self, *a):
        return False


class _CardPool:
    def acquire(self):
        return _Acq()


def _setup_propose(monkeypatch, *, grant=None, goal=None):
    from app.core import db_pool
    from app.services import next_step_proposals as nsp

    calls = {"grant": 0, "goal": 0}
    monkeypatch.setattr(db_pool, "get_pool", lambda: _CardPool())

    async def bubble(*_):
        return ""

    async def project(*_):
        return "AADS"

    async def fake_grant(*_):
        calls["grant"] += 1
        return grant

    async def fake_goal(*_):
        calls["goal"] += 1
        return goal

    async def fake_enqueue(*_, **__):
        return {"queue_id": "q", "queue_status": "pending", "created": True}

    monkeypatch.setattr(nsp, "_current_bubble_id", bubble)
    monkeypatch.setattr(nsp, "_session_project", project)
    monkeypatch.setattr(nsp, "_covered_by_existing_grant", fake_grant)
    monkeypatch.setattr(nsp, "_goal_policy_covers", fake_goal)
    monkeypatch.setattr("app.services.chat_service.enqueue_next_step_reaction", fake_enqueue)
    return nsp, calls


_STEP = {"title": "정본 문서 결정", "detail": "결정 필요", "tool": "doc_decision"}


def test_require_card_grant가_덮어도_카드를_만든다(monkeypatch):
    nsp, calls = _setup_propose(monkeypatch, grant="grant-abcdef123")
    out = asyncio.run(nsp.propose("sess", [_STEP], tenant_id="t", require_card=True))
    assert len(out["cards"]) == 1 and not out["auto"]
    assert calls["grant"] == 0


def test_require_card_목표_정책이_덮어도_카드를_만든다(monkeypatch):
    nsp, calls = _setup_propose(monkeypatch, goal="goal-abcdef123")
    out = asyncio.run(nsp.propose("sess", [_STEP], tenant_id="t", require_card=True))
    assert len(out["cards"]) == 1 and not out["auto"]
    assert calls["goal"] == 0


def test_기본값은_기존처럼_grant가_덮으면_auto(monkeypatch):
    nsp, calls = _setup_propose(monkeypatch, grant="grant-abcdef123")
    # _STEP 제목은 '결정' 으로 끝나 정책 f2e126a9 ② 의 카드 대상이다. 기본값 시험은 중립 제목으로 본다.
    out = asyncio.run(nsp.propose("sess", [{**_STEP, "title": "정본 문서 정리"}], tenant_id="t"))
    assert len(out["auto"]) == 1 and not out["cards"]
    out = asyncio.run(nsp.propose("sess", [_STEP], tenant_id="t"))
    assert [card["reason"] for card in out["cards"]] == ["high_risk_or_decision"] and not out["auto"]
    assert calls["grant"] == 0


# ─── 항상 카드 판정 (2026-11-24) ──────────────────────────────────────

import pytest  # noqa: E402


@pytest.mark.parametrize("step,expected", [
    ({"title": "목표 c2e208ee 보관", "detail": "", "tool": "goal_update"}, True),
    ({"title": "마일스톤 DE8 취소", "detail": "", "tool": ""}, True),
    ({"title": "a1d0b5e2 완료 판정", "detail": "", "tool": ""}, True),
    ({"title": "DE11·12 통합", "detail": "", "tool": ""}, True),
    ({"title": "실매매 레인 재기동", "detail": "", "tool": ""}, True),
    ({"title": "서버 배포", "detail": "", "tool": ""}, True),
    ({"title": "정리", "detail": "", "tool": "db_safe_write"}, True),
    ({"title": "정리", "detail": "DELETE FROM goals", "tool": ""}, True),
    ({"title": "점검", "detail": "", "tool": "", "risk": "medium"}, False),
    # 정책 f2e126a9 ① — 고위험은 읽기 전용 도구일 때만 자동으로 남는다.
    ({"title": "점검", "detail": "", "tool": "", "risk": "high"}, True),
    ({"title": "점검", "detail": "", "tool": "query_database", "risk": "high"}, False),
])
def test_상태변경_제안은_grant가_덮어도_카드(monkeypatch, step, expected):
    nsp, calls = _setup_propose(monkeypatch, grant="grant-abcdef123", goal="goal-abcdef123")
    out = asyncio.run(nsp.propose("sess", [step], tenant_id="t"))
    assert bool(out["cards"]) is expected
    assert bool(out["auto"]) is (not expected)
    assert all(item["reason"] for item in out["cards"] + out["auto"])
    assert calls["grant"] == 0 and calls["goal"] == 0


@pytest.mark.parametrize("step", [
    {"title": "로그 조회", "detail": "최근 에러 확인", "tool": "read_file", "risk": "low"},
    {"title": "작업 계획 정리", "detail": "다음 순서 정리", "tool": ""},
])
def test_조회_계획은_기존처럼_auto(monkeypatch, step):
    nsp, _ = _setup_propose(monkeypatch, grant="grant-abcdef123")
    out = asyncio.run(nsp.propose("sess", [step], tenant_id="t"))
    assert len(out["auto"]) == 1 and not out["cards"]


def test_always_card_reason_공용함수():
    from app.services.next_step_proposals import always_card_reason
    assert always_card_reason({"title": "x", "risk": "low"}) is None
    assert always_card_reason({"title": "목표 보관"})


# ─── 우회 표현·재주입 (자동 재작업 라운드 1) ──────────────────────────


@pytest.mark.parametrize("step", [
    {"title": "정리", "detail": "DELETE\nFROM goals", "tool": ""},
    {"title": "정리", "detail": "DROP\tTABLE goals", "tool": ""},
    {"title": "정리", "detail": "drop   table x", "tool": ""},
    {"title": "정리", "detail": "UPDATE goals\nSET status='x'", "tool": ""},
    {"title": "목표 c2e208ee 완료", "detail": "", "tool": "goal_complete"},
    {"title": "점검", "detail": "", "tool": "goal_complete"},
    {"title": "마일스톤 DE9 종료", "detail": "", "tool": ""},
    {"title": "정리", "detail": "", "tool": "milestone_archive"},
])
def test_공백_변형과_완료_표현도_카드(step):
    from app.services.next_step_proposals import always_card_reason
    assert always_card_reason(step)


def test_조회_계획은_판정에_안_걸린다():
    from app.services.next_step_proposals import always_card_reason
    assert always_card_reason({"title": "로그 조회", "detail": "최근 에러 확인",
                               "tool": "read_file", "risk": "low"}) is None




@pytest.mark.parametrize("title,expected", [
    ("목표 보관하", True), ("목표 취소해", True), ("재시작", True),
    ("re-start", True), ("restart", True), ("rm -rf", True),
    ("docker compose", True), ("ＤＯＣＫＥＲ", True), ("백업", False),
    ("kill", True), ("상태 변경", False), ("목표 완료", True), ("마일스톤 통합", True),
])
def test_normalized_variants_always_card(monkeypatch, title, expected):
    nsp, calls = _setup_propose(monkeypatch, grant="grant", goal="goal")
    out = asyncio.run(nsp.propose("sess", [{"title": title}], tenant_id="t"))
    assert bool(out["cards"]) is expected
    assert bool(out["auto"]) is (not expected)
    assert all(item["reason"] for item in out["cards"] + out["auto"])
    assert calls["grant"] == calls["goal"] == 0


@pytest.mark.parametrize("attempts", [1, 8])
@pytest.mark.parametrize("metadata", [None, {"risk": "critical", "tool": ""},
    {"risk": "low", "tool": "db_write"},
    {"risk": "low", "tool": "execute_sql_write"}])
@pytest.mark.parametrize("card_result", [None, {"id": "card-1"}, "exception"])
def test_reinjected_risky_queue_never_executes(monkeypatch, metadata, card_result, attempts):
    import json
    from unittest.mock import AsyncMock
    from app.services import next_step_proposals as nsp
    from tests.unit.test_deferred_reaction_stale_jobs import _QueueFakes, _patch

    msg = "[다음단계 1] 점검\n\n이 항목을 실제로 실행하세요."
    if metadata is not None:
        msg += "\n" + nsp.NEXT_STEP_METADATA_PREFIX + json.dumps(metadata)
    fakes = _QueueFakes(msg, "next_step:auto:s:k", [])
    cs, trigger = _patch(monkeypatch, fakes)
    # Test the actual stored message, including legacy messages without metadata.
    pool = fakes.pool()
    acquire = pool.acquire
    claim_queries = []
    class Pool:
        def acquire(self):
            conn = acquire()
            original_fetch = conn.fetch
            async def fetch(sql, *args):
                claim_queries.append(sql)
                rows = await original_fetch(sql, *args)
                for row in rows:
                    row["system_message"] = msg
                    row["attempts"] = attempts
                return rows
            conn.fetch = fetch
            return conn
    monkeypatch.setattr(cs, "get_pool", Pool)
    ret = AsyncMock(return_value=card_result)
    if card_result == "exception":
        ret.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr(nsp, "return_to_card", ret)
    assert asyncio.run(cs._process_deferred_reactions_once()) == 0
    trigger.assert_not_awaited()
    ret.assert_awaited_once()
    assert len(claim_queries) == 1
    assert "q.updated_at <= NOW() - INTERVAL '1 minute'" in claim_queries[0]
    assert "return_to_card_failed:%" in claim_queries[0]
    update, args = next((q, a) for q, a in fakes.executed if "SET status = $3" in q)
    assert args[2] == ("cancelled" if isinstance(card_result, dict) else ("error" if attempts >= 8 else "pending"))
    if not isinstance(card_result, dict):
        assert "return_to_card_failed" in args[3]
        assert "attempts - 1" not in update



def test_queue_preserves_original_risk_and_tool(monkeypatch):
    from unittest.mock import AsyncMock
    import json
    from app.services import chat_service
    nsp, _ = _setup_propose(monkeypatch, grant="grant")
    enq = AsyncMock(return_value={"queue_id": "q", "queue_status": "pending", "created": True})
    monkeypatch.setattr(chat_service, "enqueue_next_step_reaction", enq)
    out = asyncio.run(nsp.propose("sess", [{"title": "로그 조회", "risk": "low", "tool": "read_file"}], tenant_id="t"))
    msg = enq.call_args.args[1]
    line = next(x for x in msg.splitlines() if x.startswith(nsp.NEXT_STEP_METADATA_PREFIX))
    assert json.loads(line[len(nsp.NEXT_STEP_METADATA_PREFIX):]) == {"risk": "low", "tool": "read_file"}
    assert nsp.reinjected_message_reason(msg) is None
    assert out["auto"][0]["reason"] == "auto_class"


def test_goal_policy_and_plain_cards_have_reason(monkeypatch):
    nsp, _ = _setup_propose(monkeypatch, goal="goal")
    out = asyncio.run(nsp.propose("sess", [{"title": "로그 조회"}], tenant_id="t"))
    assert out["auto"][0]["reason"] == "auto_class"
    nsp, _ = _setup_propose(monkeypatch)
    out = asyncio.run(nsp.propose("sess", [{"title": "로그 조회"}], tenant_id="t"))
    assert out["auto"][0]["reason"] == "auto_class"


@pytest.mark.parametrize("title,tool,card", [
    ("스킬 조회", "skill_find", False),
    ("스킬 조회", "skill_execute", False),
    ("프로세스 kill", "skill_find", True),
    ("kill -9 123", "", True),
    ("pkill worker", "", True),
    ("UPDATE goals\nSET status='x'", "", True),
])
def test_tool_names_and_raw_patterns(monkeypatch, title, tool, card):
    nsp, calls = _setup_propose(monkeypatch, grant="grant", goal="goal")
    out = asyncio.run(nsp.propose("sess", [{"title": title, "tool": tool}], tenant_id="t"))
    assert bool(out["cards"]) is card
    assert bool(out["auto"]) is not card
    if card:
        assert calls["grant"] == calls["goal"] == 0


def test_word_boundary_patterns_preserve_spaces():
    from app.services.next_step_proposals import _ALWAYS_CARD_PATTERNS_COMPILED
    patterns = dict(_ALWAYS_CARD_PATTERNS_COMPILED)
    assert patterns["db_write"].search("update goals\nset status='x'")
    assert not patterns["db_write"].search("updateset")
    assert patterns["process_stop"].search("プロセス kill -9 123")
    assert not patterns["process_stop"].search("skill_find")
