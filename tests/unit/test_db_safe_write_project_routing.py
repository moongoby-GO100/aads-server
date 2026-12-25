"""db_safe_write project 라우팅 + 승인 게이트 엄격도 유지 회귀 테스트.

2026-10-01: GO100 accounts UPDATE 가 AADS DB 에 고정돼 `relation "accounts" does not exist`
로 실패했다. project 라우팅을 추가하되, (1) 지원 외 project 는 AADS 로 폴백하지 않고 차단,
(2) 가드 체인은 AADS 경로와 동일, (3) live_trading_guard 는 db_safe_write 를 계속
프로젝트 미상으로 취급해 goal/project 자동승인이 걸리지 않아야 한다.

2026-12-25: GO100/KIS(contabo14) 쓰기는 DB 연결 전에 차단한다. 기존 라우팅은
DB_SAFE_WRITE_ALLOW_GO100=1 일 때만 살아 있다.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import live_trading_guard as guard
from app.services.tool_executor import ToolExecutor

GO100_CONFIG = {"host": "h", "port": "5432", "database": "kisautotrade", "user": "u", "password": "p"}
UPDATE_SQL = "UPDATE accounts SET active = false WHERE id = 1"
ALLOW_ENV = "DB_SAFE_WRITE_ALLOW_GO100"
BLOCKED_MESSAGE = (
    "db_safe_write 는 contabo14(GO100/KIS) DB 에 쓰지 않습니다. "
    "14번 쓰기는 GO100 담당이 14번에서 승인 카드를 거쳐 직접 실행하십시오."
)


@pytest.fixture(autouse=True)
def _block_switch_unset(monkeypatch):
    monkeypatch.delenv(ALLOW_ENV, raising=False)


@pytest.fixture
def allow_go100(monkeypatch):
    monkeypatch.setenv(ALLOW_ENV, "1")


class _Row:
    def __init__(self, data):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Stmt:
    def __init__(self, conn, sql):
        self._conn, self._sql = conn, sql

    async def fetch(self, *args):
        self._conn.executed.append((self._sql, args))
        return []

    def get_statusmsg(self):
        return "UPDATE 8"


class _Conn:
    def __init__(self, pre_count=8):
        self._pre = pre_count
        self.executed: list = []
        self.tx_entered = 0

    async def fetchrow(self, query, *args):
        return _Row({"cnt": self._pre})

    async def fetch(self, query, *args):
        return []  # 뷰 조회 — 뷰 없음

    def transaction(self):
        self.tx_entered += 1
        return _Tx()

    async def execute(self, query, *args):
        return "OK"

    async def prepare(self, sql):
        return _Stmt(self, sql)


class _Acquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *args):
        return False


class _Pool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _Acquire(self._conn)


def _borrow_factory(conn, calls):
    @asynccontextmanager
    async def _borrow(project):
        calls.append(project)
        yield _Pool(conn)

    return _borrow


def _aads_pool_must_not_be_used():
    return patch("app.core.db_pool.get_pool", side_effect=AssertionError("AADS 풀로 폴백됨"))


@pytest.mark.asyncio
async def test_no_project_uses_aads_pool():
    conn = _Conn()
    with patch("app.core.db_pool.get_pool", return_value=_Pool(conn)) as get_pool:
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL})
    get_pool.assert_called_once()
    assert result["success"] is True
    assert result["project"] == "AADS"


@pytest.mark.asyncio
async def test_explicit_aads_uses_aads_pool():
    conn = _Conn()
    with patch("app.core.db_pool.get_pool", return_value=_Pool(conn)) as get_pool:
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": "aads"})
    get_pool.assert_called_once()
    assert result["project"] == "AADS"


async def _assert_blocked_before_connect(inp):
    borrow = MagicMock()
    connect = MagicMock()
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", borrow),
        patch("app.services.tool_executor._db_safe_write_conn", connect),
        _aads_pool_must_not_be_used() as get_pool,
    ):
        result = await ToolExecutor()._db_safe_write(inp)
    connect.assert_not_called()
    borrow.assert_not_called()
    get_pool.assert_not_called()
    assert result == {"error": BLOCKED_MESSAGE, "blocked": True, "project": inp["project"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,expected_alias", [("GO100", "GO100"), ("go100", "GO100"), ("KIS", "GO100")])
async def test_go100_and_kis_route_to_project_pool(name, expected_alias):
    """기본(스위치 미설정)은 라우팅하지 않고 차단한다."""
    await _assert_blocked_before_connect({"sql": UPDATE_SQL, "project": name})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["GO100", "go100", " go100 ", "KIS", "kis"])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_go100_and_kis_blocked_for_real_and_dry_run(name, dry_run):
    await _assert_blocked_before_connect({"sql": UPDATE_SQL, "project": name, "dry_run": dry_run})


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "0", "true"])
async def test_only_exact_one_opens_go100(monkeypatch, value):
    monkeypatch.setenv(ALLOW_ENV, value)
    await _assert_blocked_before_connect({"sql": UPDATE_SQL, "project": "GO100"})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["GO100", "go100", "KIS"])
async def test_switch_on_keeps_go100_routing(allow_go100, name):
    conn = _Conn()
    calls: list = []
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", _borrow_factory(conn, calls)),
        _aads_pool_must_not_be_used() as get_pool,
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": name})
    assert calls == ["GO100"]  # KIS 는 _PROJECT_ALIAS 로 GO100 해석
    get_pool.assert_not_called()
    assert result["success"] is True
    assert result["project"] == "GO100"
    assert result["table"] == "accounts"
    assert conn.tx_entered == 1  # 트랜잭션 강제
    assert conn.executed and conn.executed[0][0] == UPDATE_SQL


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "AADS"])
async def test_switch_on_does_not_change_aads_path(allow_go100, name):
    conn = _Conn()
    with patch("app.core.db_pool.get_pool", return_value=_Pool(conn)) as get_pool:
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": name})
    get_pool.assert_called_once()
    assert result["project"] == "AADS"
    assert result["success"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["SF", "NTV2", "ACCT", "NOPE", "sf", "AADS2"])
async def test_unsupported_project_is_blocked_without_aads_fallback(name):
    borrow = MagicMock()
    with (
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", borrow),
        _aads_pool_must_not_be_used() as get_pool,
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": name})
    get_pool.assert_not_called()
    borrow.assert_not_called()
    assert result["blocked"] is True
    assert result["project"] == name
    assert "error" in result and "success" not in result


@pytest.mark.asyncio
async def test_non_string_project_is_blocked():
    with _aads_pool_must_not_be_used() as get_pool:
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": ["GO100"]})
    get_pool.assert_not_called()
    assert result["blocked"] is True


@pytest.mark.asyncio
async def test_missing_project_config_is_blocked_without_fallback(allow_go100):
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=None),
        _aads_pool_must_not_be_used() as get_pool,
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": "GO100"})
    get_pool.assert_not_called()
    assert result["blocked"] is True
    assert result["project"] == "GO100"
    assert "접속 정보 미설정" in result["error"]


@pytest.mark.asyncio
async def test_pool_failure_does_not_fall_back_to_aads(allow_go100):
    @asynccontextmanager
    async def _boom(project):
        raise ValueError("프로젝트 GO100 DB 설정 없음")
        yield  # pragma: no cover

    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", _boom),
        _aads_pool_must_not_be_used() as get_pool,
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": "GO100"})
    get_pool.assert_not_called()
    assert "DB 설정 없음" in result["error"] and "success" not in result
    assert result["project"] == "GO100"


@pytest.mark.asyncio
async def test_go100_dry_run_does_not_execute():
    """기본(스위치 미설정)은 dry_run 도 차단한다."""
    await _assert_blocked_before_connect({"sql": UPDATE_SQL, "project": "GO100", "dry_run": True})


@pytest.mark.asyncio
async def test_switch_on_go100_dry_run_does_not_execute(allow_go100):
    conn = _Conn(pre_count=8)
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", _borrow_factory(conn, [])),
        _aads_pool_must_not_be_used(),
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": "GO100", "dry_run": True})
    assert result["dry_run"] is True
    assert result["project"] == "GO100"
    assert result["pre_count"] == 8
    assert conn.executed == []
    assert conn.tx_entered == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "DROP TABLE accounts",
    "UPDATE accounts SET a = 1; DELETE FROM accounts",
    "UPDATE accounts SET a = 1; DROP TABLE x",
    "TRUNCATE accounts",
])
async def test_go100_guards_still_block_ddl_and_multi_statement(allow_go100, sql):
    conn = _Conn()
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", _borrow_factory(conn, [])),
        _aads_pool_must_not_be_used(),
    ):
        result = await ToolExecutor()._db_safe_write({"sql": sql, "project": "GO100"})
    assert "error" in result and "success" not in result
    assert result["error"] != BLOCKED_MESSAGE
    assert conn.executed == []


@pytest.mark.asyncio
async def test_go100_still_runs_vault_view_guard(allow_go100):
    """가드 체인 보존: 쓰기 대상이 뷰이면 GO100 경로에서도 차단된다."""
    from app.services.vault_cleanup_guard import VaultLoginProtected

    conn = _Conn()
    guard_mock = AsyncMock(side_effect=VaultLoginProtected("view blocked"))
    with (
        patch("app.api.ceo_chat_tools_db._get_project_db_config", return_value=GO100_CONFIG),
        patch("app.api.ceo_chat_tools_db._borrow_pg_pool", _borrow_factory(conn, [])),
        patch("app.services.vault_cleanup_guard.assert_target_not_view", guard_mock),
        _aads_pool_must_not_be_used(),
    ):
        result = await ToolExecutor()._db_safe_write({"sql": UPDATE_SQL, "project": "GO100"})
    guard_mock.assert_awaited_once()
    assert result["blocked"] is True
    assert result["project"] == "GO100"
    assert conn.executed == []


def test_registry_schema_has_optional_project():
    from app.services.tool_registry import _TOOLS

    schema = _TOOLS["db_safe_write"]["input_schema"]
    assert schema["properties"]["project"]["type"] == "string"
    assert "project" not in schema["required"]


# ── 승인 게이트 엄격도 유지 ────────────────────────────────────────────────


def test_approval_project_ignores_db_safe_write_project():
    for proj in ("GO100", "KIS", "AADS", ""):
        assert guard._approval_project("db_safe_write", {"project": proj, "sql": "x"}) == ""
    # 다른 도구는 그대로 project 를 본다.
    assert guard._approval_project("patch_remote_file", {"project": "go100"}) == "GO100"


class _RecPool:
    def __init__(self):
        self.fetchrow_args = None
        self.fetch_args = None

    async def fetchrow(self, query, *args):
        self.fetchrow_args = args
        return None

    # goal_policy_allows 는 2026-10-15 부터 후보 목표를 여러 개 읽는다(fetch).
    async def fetch(self, query, *args):
        self.fetch_args = args
        return []

    async def execute(self, *a, **k):
        return "OK"


@pytest.mark.asyncio
async def test_goal_policy_never_gets_project_for_db_safe_write():
    pool = _RecPool()
    with patch("app.core.db_pool.get_pool", return_value=pool):
        out = await guard.goal_policy_allows(
            "sess-1", "db_safe_write", {"project": "GO100", "sql": UPDATE_SQL}, "high",
        )
    assert out is None
    assert pool.fetch_args[2] == ""  # $3 = '' → `$3 <> ''` 로 자동승인 불가


@pytest.mark.asyncio
async def test_goal_policy_still_uses_project_for_other_tools():
    pool = _RecPool()
    with patch("app.core.db_pool.get_pool", return_value=pool):
        await guard.goal_policy_allows("sess-1", "patch_remote_file", {"project": "go100"}, "high")
    assert pool.fetch_args[2] == "GO100"


@pytest.mark.asyncio
async def test_is_approved_project_scope_and_wide_scopes_stay_closed_for_go100_write():
    pool = _RecPool()
    with (
        patch("app.core.db_pool.get_pool", return_value=pool),
        patch.object(guard, "_active_goal_ids", AsyncMock(return_value=["goal-1"])),
    ):
        ok = await guard.is_approved(
            "db_safe_write", {"project": "GO100", "sql": UPDATE_SQL}, "sess-1", "high",
        )
    assert ok is False
    work_key, session_id, tool, goal_ids, target_key, wide_ok, target_project, _fp = pool.fetchrow_args
    assert target_project == ""  # $7 = '' → project 범위 불가
    assert wide_ok is False      # session 범위 불가
    assert goal_ids == [""]      # goal 범위 불가


@pytest.mark.asyncio
async def test_is_approved_aads_default_path_unchanged():
    pool = _RecPool()
    with (
        patch("app.core.db_pool.get_pool", return_value=pool),
        patch.object(guard, "_active_goal_ids", AsyncMock(return_value=["goal-1"])),
    ):
        await guard.is_approved("db_safe_write", {"sql": UPDATE_SQL}, "sess-1", "high")
    _wk, _s, _t, goal_ids, _tk, wide_ok, target_project, _fp = pool.fetchrow_args
    assert wide_ok is True and goal_ids == ["goal-1"] and target_project == ""


@pytest.mark.asyncio
async def test_request_approval_records_empty_project_for_db_safe_write():
    import json

    class _Acquire:
        # 9afa3d57(2026-12-03) 이후 request_approval 은 INSERT 뒤 `pool.acquire()` 로 커넥션을 열어
        # 세션 자동승인 정책을 적용한다. acquire 가 없으면 INSERT 가 성공해도 바깥 try 에 걸려 None 이 된다.
        async def __aenter__(self):
            return "conn"

        async def __aexit__(self, *exc):
            return False

    class _P:
        def __init__(self):
            self.scope_json = None

        def acquire(self):
            return _Acquire()

        async def fetchval(self, query, *args):
            if "INSERT INTO agent_permission_requests" in query:
                self.scope_json = args[5]
                return "req-1"
            if "chat_sessions" in query:
                return "00000000-0000-0000-0000-000000000001"
            return None

    pool = _P()
    apply_policy = AsyncMock(return_value=None)
    with (
        patch("app.core.db_pool.get_pool", return_value=pool),
        patch("app.services.next_step_proposals._current_bubble_id", AsyncMock(return_value=None)),
        # 정책 적용은 이 시험의 대상이 아니다(전용 시험: test_session_auto_approve_policy.py).
        patch("app.services.session_auto_approve_policy.try_apply_policy", apply_policy),
    ):
        rid = await guard.request_approval(
            "db_safe_write", {"project": "GO100", "sql": UPDATE_SQL}, "reason",
            session_id="00000000-0000-0000-0000-0000000000aa",
            tenant_id="00000000-0000-0000-0000-000000000001",
        )
    assert rid == "req-1"
    assert json.loads(pool.scope_json)["project"] == ""
    # 만든 카드 id 로 정책 적용을 시도했다 — 승인 카드 생성 계약이 이 시험에서도 지켜진다.
    apply_policy.assert_awaited_once_with(
        "conn", "req-1", "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-0000000000aa",
    )
