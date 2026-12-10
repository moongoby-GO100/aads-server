"""
AADS-190: 프로젝트별 원격 DB 쿼리 도구.
CEO 채팅에서 GO100/SF/NTV2 등 외부 프로젝트 DB에 SELECT 쿼리 실행.

DB 매핑:
- GO100: PostgreSQL 16 (contabo14, 5.104.86.14:5432, kisautotrade)
- KIS: GO100으로 통합됨 (레거시 별칭, 동일 DB로 리다이렉트)
- SF: MariaDB (cafe24_114, SSH 터널 → localhost:3306, autoda)
- NTV2: MySQL 8.0 Docker (cafe24_114, SSH 터널 → localhost:3307, newtalk_v2)

보안:
- SELECT/WITH/EXPLAIN만 허용 (DML/DDL 전면 차단)
- 세미콜론 다중 쿼리 차단
- 민감 컬럼(password, token, secret, api_key) 마스킹
- 결과 LIMIT 1000, 기본 100
- 쿼리 타임아웃 기본 90초 (환경변수로 조정)
- 연결 풀링 (PostgreSQL: asyncpg pool, MySQL: SSH 터널 + pymysql)
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse, urlsplit, urlunsplit

from app.services.server_registry import get_server_host, get_server_ssh_port

logger = logging.getLogger(__name__)

# ─── 프로젝트별 DB 설정 ──────────────────────────────────────────────────────

_SUPPORTED_PROJECTS = ("AADS", "GO100", "SF", "NTV2", "ACCT")

# KIS는 GO100으로 통합됨 — 레거시 요청 리다이렉트용 별칭 매핑
_PROJECT_ALIAS = {"KIS": "GO100"}

# DB 엔진 타입 (환경변수 {PROJECT}_DB_TYPE으로 오버라이드 가능)
_DEFAULT_DB_TYPE: Dict[str, str] = {
    "AADS": "postgresql",  # 내부 DB (Docker postgres)
    "GO100": "postgresql",
    "GO100_HIST": "postgresql",
    "SF": "mysql",
    "NTV2": "mysql",
    "ACCT": "postgresql",
}

_DEFAULT_DB_ENDPOINT: Dict[str, Tuple[str, str]] = {
    "GO100": (get_server_host("contabo14"), "5432"),
    "SF": ("127.0.0.1", "3306"),
    "NTV2": ("127.0.0.1", "3307"),
    # ACCT의 SSH 원격 DB 주소는 환경설정으로 지정한다.
    # 아래 _SSH_TUNNEL_PROJECTS 참조.
    "ACCT": ("127.0.0.1", "5432"),
}

_LEGACY_DB_HOST_ALIAS: Dict[str, str] = {
    "211.188.51.113": get_server_host("contabo14"),
}

# 프로젝트 이름은 KIS → GO100 으로 통합됐지만 운영 .env 의 접속 정보는 아직
# 레거시 KIS_DB_* 이름으로만 존재한다. 정식 접두사를 먼저 보고, 없으면 레거시로
# 내려간다. 이 폴백이 없으면 GO100/KIS 조회가 "DB 설정 없음" 으로 전부 죽는다.
_LEGACY_ENV_PREFIX: Dict[str, Tuple[str, ...]] = {"GO100": ("KIS",)}


def _env_prefixes(resolved: str) -> Tuple[str, ...]:
    """환경변수 접두사 후보 — 정식 이름 우선, 레거시 이름 폴백."""
    return (resolved.upper(),) + _LEGACY_ENV_PREFIX.get(resolved.upper(), ())


def _env_value(names: Tuple[str, ...], default: str = "") -> str:
    """첫 번째로 설정된 환경변수 값을 반환한다."""
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return default


def _env_int(names: Tuple[str, ...], default: int) -> int:
    """정수 환경변수 파싱. 잘못된 값은 기존 기본값으로 폴백한다."""
    value = _env_value(names, "")
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _get_db_type(project: str) -> str:
    """DB 타입 조회. 별칭 해석 후 환경변수 오버라이드를 적용한다."""
    resolved = _PROJECT_ALIAS.get(project, project)
    if resolved == "GO100_HIST":
        return "postgresql"
    return os.getenv(
        f"{resolved.upper()}_DB_TYPE",
        _DEFAULT_DB_TYPE.get(resolved, "postgresql"),
    )


def _ssh_tunnel_config(
    project: str,
    *,
    ssh_host: str,
    ssh_port: int,
    ssh_user: str,
    ssh_key: str,
    remote_host: str,
    remote_port: int,
) -> Dict[str, Any]:
    """프로젝트별 SSH 설정. 환경변수 없으면 기존 기본값 유지."""
    project = project.upper()
    return {
        "ssh_host": _env_value(
            (f"{project}_SSH_HOST", f"SSH_{project}_HOST", "SSH_HOST"),
            ssh_host,
        ),
        "ssh_port": _env_int(
            (f"{project}_SSH_PORT", f"SSH_{project}_PORT", "SSH_PORT"),
            ssh_port,
        ),
        "ssh_user": _env_value(
            (f"{project}_SSH_USER", f"SSH_{project}_USER", "SSH_USER"),
            ssh_user,
        ),
        "ssh_key": _env_value(
            (
                f"{project}_SSH_KEY_PATH",
                f"SSH_{project}_KEY_PATH",
                f"{project}_SSH_KEY",
                f"SSH_{project}_KEY",
                "SSH_KEY_PATH",
                "SSH_KEY",
            ),
            ssh_key,
        ),
        "remote_host": _env_value(
            (f"{project}_DB_HOST", f"SSH_{project}_REMOTE_HOST", "SSH_REMOTE_HOST"),
            remote_host,
        ),
        "remote_port": _env_int(
            (f"{project}_DB_PORT", f"SSH_{project}_REMOTE_PORT", "SSH_REMOTE_PORT"),
            remote_port,
        ),
    }


# SSH 터널 필요 프로젝트 (MySQL on cafe24_114)
_SSH_TUNNEL_PROJECTS: Dict[str, Dict[str, Any]] = {
    # 보관 DB는 공통 SSH 환경변수로 대상이 바뀌지 않도록 고정한다.
    "GO100_HIST": {
        "ssh_host": get_server_host("contabo92"),
        "ssh_port": get_server_ssh_port("contabo92"),
        "ssh_user": "root",
        "ssh_key": "/root/.ssh/id_ed25519",
        "remote_host": "127.0.0.1",
        "remote_port": 5432,
    },
    "SF": _ssh_tunnel_config(
        "SF",
        ssh_host=get_server_host("cafe24_114"),
        ssh_port=get_server_ssh_port("cafe24_114"),
        ssh_user="root",
        ssh_key="/root/.ssh/id_ed25519_newtalk",
        remote_host="127.0.0.1",
        remote_port=3306,
    ),
    "NTV2": _ssh_tunnel_config(
        "NTV2",
        ssh_host=get_server_host("cafe24_114"),
        ssh_port=get_server_ssh_port("cafe24_114"),
        ssh_user="root",
        ssh_key="/root/.ssh/id_ed25519_newtalk",
        remote_host="127.0.0.1",
        remote_port=3307,
    ),
    # ACCT — cafe24_114로 이전. SSH 호스트에서 도달하는 DB endpoint 확인 전에는
    # 자동 터널을 만들지 않는다. 명시적 SSH 환경설정과 읽기 전용 롤(acct_ro)을 사용한다.
    "ACCT": _ssh_tunnel_config(
        "ACCT",
        ssh_host="",
        ssh_port=get_server_ssh_port("cafe24_114"),
        ssh_user="root",
        ssh_key="/root/.ssh/id_ed25519",
        remote_host="127.0.0.1",
        remote_port=5432,
    ),
}

_SENSITIVE_COLUMNS = re.compile(
    r"(password|passwd|pwd|secret|token|api_key|apikey|private_key|"
    r"access_key|refresh_token|session_key|auth_code|credentials)",
    re.IGNORECASE,
)

_FORBIDDEN_SQL = re.compile(
    r"^\s*(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|"
    r"EXECUTE|EXEC|MERGE|REPLACE|CALL|SET|LOCK|UNLOCK|VACUUM|REINDEX|"
    r"COPY|LOAD|IMPORT)",
    re.IGNORECASE,
)

_ALLOWED_SQL_START = re.compile(
    r"^\s*(SELECT|WITH|EXPLAIN)\b",
    re.IGNORECASE,
)

_INJECTION_PATTERNS = [
    re.compile(r";\s*(SELECT|INSERT|UPDATE|DELETE|DROP)", re.IGNORECASE),
    re.compile(r"--\s*$", re.MULTILINE),
]

# C1: WITH CTE에서 DML 사용 차단
_DML_IN_CTE = re.compile(
    r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE)\b',
    re.IGNORECASE,
)

# ─── 연결 캐시 ───────────────────────────────────────────────────────────────

_pg_pools: Dict[str, Any] = {}       # asyncpg 풀
_pg_pool_refs: Dict[int, int] = {}   # pool.close 전 acquire 대기/사용 중인 요청 수
_pg_pool_closing: set[int] = set()
_SSH_TUNNEL_POOL: Dict[Tuple[str, int, str, int], Dict[str, Any]] = {}
_SSH_TUNNEL_IDLE_SECONDS = 300.0
_MAX_POOL_SIZE = 3
_PG_POOL_CONNECT_TIMEOUT_SECONDS = _env_int(("PROJECT_DB_PG_CONNECT_TIMEOUT_SECONDS",), 15)
_PG_POOL_ACQUIRE_TIMEOUT_SECONDS = _env_int(("PROJECT_DB_PG_ACQUIRE_TIMEOUT_SECONDS",), 20)
_PROJECT_DB_QUERY_TIMEOUT_SECONDS = _env_int(("PROJECT_DB_QUERY_TIMEOUT_SECONDS",), 90)
_MYSQL_CONNECT_TIMEOUT_SECONDS = _env_int(("PROJECT_DB_MYSQL_CONNECT_TIMEOUT_SECONDS",), 15)
_MYSQL_READ_TIMEOUT_SECONDS = _env_int(("PROJECT_DB_MYSQL_READ_TIMEOUT_SECONDS",), 90)
_pool_lock = asyncio.Lock()          # PG 풀 생성/재생성 경쟁 방지
_pool_drain_condition = asyncio.Condition(_pool_lock)
_ssh_tunnel_lock = threading.Lock()  # SSH 터널 생성/정리 경쟁 방지


class ProjectDbTimeoutError(TimeoutError):
    """Project DB timeout with the exact layer that failed."""

    def __init__(self, phase: str, timeout_seconds: int, message: str = "") -> None:
        self.phase = phase
        self.timeout_seconds = timeout_seconds
        super().__init__(message or f"{phase} exceeded {timeout_seconds}s")


# ─── 환경변수에서 DB 설정 조회 ────────────────────────────────────────────────

def _database_url_endpoint(env_name: str = "DATABASE_URL") -> Optional[Tuple[str, str]]:
    """DATABASE_URL 의 (host, port). 파싱 불가·host 없음이면 None. DSN 은 로그에 남기지 않는다."""
    raw = os.getenv(env_name, "")
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    return host, str(port or 5432)


def _get_project_db_config(project: str) -> Optional[Dict[str, str]]:
    """환경변수에서 프로젝트 DB 접속 정보 조회. 별칭 자동 해석."""
    resolved = _PROJECT_ALIAS.get(project, project)
    if resolved == "GO100_HIST":
        database = os.getenv("GO100_HIST_DB_NAME", "")
        user = os.getenv("GO100_HIST_DB_USER", "")
        password = os.getenv("GO100_HIST_DB_PASSWORD", "")
        if database != "go100_history" or not all((user, password)):
            return None
        return {"host": "127.0.0.1", "port": "5432", "database": database,
                "user": user, "password": password, "type": "postgresql"}
    prefix = resolved.upper()
    db_type = _get_db_type(resolved)
    default_host, default_port = _DEFAULT_DB_ENDPOINT.get(
        resolved,
        ("", "5432" if db_type == "postgresql" else "3306"),
    )
    prefixes = _env_prefixes(prefix)
    database = _env_value(tuple(f"{p}_DB_NAME" for p in prefixes), "")
    user = _env_value(tuple(f"{p}_DB_USER" for p in prefixes), "")
    password = _env_value(tuple(f"{p}_DB_PASSWORD" for p in prefixes), "")
    host = _env_value(tuple(f"{p}_DB_HOST" for p in prefixes), "")
    port = _env_value(tuple(f"{p}_DB_PORT" for p in prefixes), default_port)
    if resolved == "AADS":
        # AADS_DB_HOST 가 compose 서비스명(postgres)이면 컨테이너에서 해석되지 않는다.
        # 실제로 앱이 쓰는 DATABASE_URL 의 접속 지점을 우선한다.
        endpoint = _database_url_endpoint()
        if endpoint:
            if host and (host, port) != endpoint:
                logger.info(
                    "query_project_database: AADS host from DATABASE_URL | env_host=%s -> %s",
                    host,
                    endpoint[0],
                )
            host, port = endpoint
    if not host and (database or user or password):
        host = default_host
    if not host:
        return None
    normalized_host = _LEGACY_DB_HOST_ALIAS.get(host, host)
    if normalized_host != host:
        logger.warning(
            "query_project_database: legacy DB host remapped | project=%s host=%s -> %s",
            project,
            host,
            normalized_host,
        )
        host = normalized_host
    return {
        "host": host,
        "port": port,
        "database": database,
        "user": user,
        "password": password,
        "type": db_type,
    }


# ACCT 는 tenant_company 가 FORCE RLS 이고 정책이 acct_current_tenant() 를 부른다.
# 이 함수는 GUC 미설정 시 EXCEPTION 을 던지므로, 스코프 없이 조회하면 무조건 실패한다.
# SET 문은 _FORBIDDEN_SQL 이 막으므로 도구가 트랜잭션 안에서 set_config 로 넣어 준다.
_TENANT_SCOPE_PROJECTS = {"ACCT"}
_TENANT_ID_RE = re.compile(r"^[0-9]{1,18}$")
# RLS 정책·가드 함수(acct_current_tenant())가 읽는 GUC 이름. 두 조회 경로가 같은 이름을 써야 한다.
_ACCT_TENANT_GUC = "acct.tenant_id"


def normalize_tenant_scope(project: str, tenant_id: Any) -> Tuple[Optional[str], Optional[str]]:
    """(정규화된 tenant_id, 오류메시지) 를 돌려준다. 값이 없으면 (None, None)."""
    if tenant_id is None:
        return None, None
    value = str(tenant_id).strip()
    if not value:
        return None, None
    if project not in _TENANT_SCOPE_PROJECTS:
        return None, f"tenant_id 는 {', '.join(sorted(_TENANT_SCOPE_PROJECTS))} 전용입니다 (요청: {project})"
    if not _TENANT_ID_RE.match(value):
        return None, "tenant_id 는 숫자만 허용합니다"
    return value, None


def normalize_acct_tenant_scope(
    project: str,
    tenant_id: Any = None,
    acct_tenant_id: Any = None,
) -> Tuple[Optional[str], Optional[str]]:
    """ACCT 스코프 별칭을 우선하고 전역 tenant UUID는 조용히 무시한다.

    ``normalize_tenant_scope`` 는 기존 공개 계약을 보존한다. 신규 호출은
    ``acct_tenant_id`` 를 명시적으로 검증하고, 없을 때만 숫자 ``tenant_id`` 를
    하위 호환 fallback 으로 사용한다.
    """
    acct_value = str(acct_tenant_id).strip() if acct_tenant_id is not None else ""
    if acct_value:
        return normalize_tenant_scope(project, acct_value)

    tenant_value = str(tenant_id).strip() if tenant_id is not None else ""
    if not tenant_value or not _TENANT_ID_RE.fullmatch(tenant_value):
        return None, None
    return normalize_tenant_scope(project, tenant_value)


# ─── SQL 검증 ────────────────────────────────────────────────────────────────

def validate_query(query: str) -> Optional[str]:
    """SQL 쿼리 검증. 문제 시 에러 메시지, 통과 시 None."""
    q = query.strip()
    if not q:
        return "쿼리가 비어있습니다"
    if len(q) > 10000:
        return "쿼리가 10000자를 초과합니다"
    if not _ALLOWED_SQL_START.match(q):
        return "SELECT, WITH, EXPLAIN 쿼리만 허용됩니다"
    if _FORBIDDEN_SQL.match(q):
        return "INSERT/UPDATE/DELETE/DROP 등 변경 쿼리는 차단됩니다"

    cleaned = re.sub(r"'[^']*'", "", q)
    cleaned = re.sub(r'"[^"]*"', "", cleaned)
    if "\\" in cleaned:
        return "역슬래시 명령은 차단됩니다"
    if cleaned.count(";") > 1:
        return "다중 쿼리(세미콜론 2개 이상)는 차단됩니다"
    if ";" in cleaned:
        after = cleaned.split(";", 1)[1].strip()
        if after:
            return "세미콜론 뒤에 추가 쿼리가 감지되었습니다"

    for pattern in _INJECTION_PATTERNS:
        if pattern.search(q):
            return "잠재적 SQL 인젝션 패턴이 감지되었습니다"

    # C1: string literals 제거 후 DML 키워드 검사 (WITH CTE 악용 차단)
    stripped_for_dml = re.sub(r"'[^']*'", "", cleaned)
    if _DML_IN_CTE.search(stripped_for_dml):
        return "쿼리에 금지된 DML 키워드가 포함되어 있습니다"

    # CEO 지시: self-join / CROSS JOIN / WHERE 강제 제거 — 자유로운 분석 쿼리 허용
    # 안전장치: auto LIMIT은 유지 (쿼리에 없으면 자동 추가)

    return None


# ─── 공통 유틸 ────────────────────────────────────────────────────────────────

def _mask_sensitive_values(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """민감 컬럼 값 마스킹."""
    masked = []
    for row in rows:
        new_row = {}
        for k, v in row.items():
            if _SENSITIVE_COLUMNS.search(k) and v is not None:
                new_row[k] = "****MASKED****"
            else:
                new_row[k] = v
        masked.append(new_row)
    return masked


def _serialize_value(v: Any) -> Any:
    """JSON 직렬화 불가 타입 변환."""
    if v is None:
        return None
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return f"<binary {len(v)} bytes>"
    if isinstance(v, (int, float, str, bool)):
        return v
    try:
        json.dumps(v)
        return v
    except (TypeError, ValueError):
        return str(v)


# ─── PostgreSQL 연결 (asyncpg) ────────────────────────────────────────────────

def _is_pg_pool_open(pool: Any) -> bool:
    """asyncpg Pool이 acquire 가능한 상태인지 확인."""
    return pool is not None and not getattr(pool, "_closed", False)


def _should_recreate_pg_pool(exc: Exception) -> bool:
    """stale pool/connection 계열 오류만 1회 재생성 대상으로 분류."""
    if isinstance(exc, (OSError, ConnectionError, asyncio.TimeoutError)):
        return True

    exc_name = exc.__class__.__name__
    if exc_name in {
        "InterfaceError",
        "InternalClientError",
        "ConnectionDoesNotExistError",
        "CannotConnectNowError",
        "TooManyConnectionsError",
    }:
        return True

    message = str(exc).lower()
    return "pool is closed" in message or "connection is closed" in message


async def _discard_pg_pool(project: str, pool: Any = None) -> None:
    """캐시된 PG 풀을 제거하고 현재 acquire 대기/사용 요청이 빠질 때까지 드레인한다."""
    resolved = _PROJECT_ALIAS.get(project, project)
    pool_to_close = None
    pool_id = None

    async with _pool_drain_condition:
        cached_pool = _pg_pools.get(resolved)
        if pool is None or cached_pool is pool:
            pool_to_close = _pg_pools.pop(resolved, None)
        if not pool_to_close:
            return

        pool_id = id(pool_to_close)
        if pool_id in _pg_pool_closing:
            return

        _pg_pool_closing.add(pool_id)
        while _pg_pool_refs.get(pool_id, 0) > 0:
            await _pool_drain_condition.wait()

    try:
        if pool_to_close and _is_pg_pool_open(pool_to_close):
            await pool_to_close.close()
    except Exception:
        logger.exception(f"query_project_database: PG 풀 종료 실패 | {project}({resolved})")
    finally:
        async with _pool_drain_condition:
            _pg_pool_closing.discard(pool_id)
            _pg_pool_refs.pop(pool_id, None)


async def _get_pg_pool(project: str):
    """PostgreSQL asyncpg 풀 반환 (캐싱). H2: Lock으로 경쟁 방지."""
    import asyncpg

    resolved = _PROJECT_ALIAS.get(project, project)

    async with _pool_lock:
        pool = _pg_pools.get(resolved)
        if _is_pg_pool_open(pool):
            return pool
        _pg_pools.pop(resolved, None)

        config = _get_project_db_config(project)
        if not config or not config["database"]:
            raise ValueError(f"프로젝트 {project} DB 설정 없음")

        host, port = config["host"], config["port"]
        if resolved in _SSH_TUNNEL_PROJECTS:
            # 터널을 타는 PostgreSQL 프로젝트(ACCT). _ensure_ssh_tunnel 은 동기이고
            # 최악 6초를 기다리므로 이벤트 루프에서 직접 부르지 않는다.
            local_port = await asyncio.to_thread(_ensure_ssh_tunnel, resolved)
            host, port = "127.0.0.1", str(local_port)

        try:
            dsn = (
                f"postgresql://{config['user']}:{config['password']}"
                f"@{host}:{port}/{config['database']}"
            )
            pool = await asyncpg.create_pool(
                dsn, min_size=1, max_size=_MAX_POOL_SIZE,
                command_timeout=_PROJECT_DB_QUERY_TIMEOUT_SECONDS,
                timeout=_PG_POOL_CONNECT_TIMEOUT_SECONDS,
            )
        except Exception:
            # H3: DSN에 credentials 포함 — 상세 에러 로그만 남기고 안전한 메시지 반환
            logger.exception(f"query_project_database: PG 풀 생성 실패 | {project}({resolved})")
            raise ConnectionError(f"프로젝트 {resolved} PostgreSQL 연결 실패") from None

        _pg_pools[resolved] = pool
        logger.info(f"query_project_database: PG 풀 생성 | {project}({resolved})")
        return pool


@asynccontextmanager
async def _borrow_pg_pool(project: str):
    """풀 acquire 대기 중인 요청까지 드레인 대상으로 추적한다."""
    resolved = _PROJECT_ALIAS.get(project, project)
    pool = None
    pool_id = None

    while True:
        candidate = await _get_pg_pool(project)
        async with _pool_drain_condition:
            if _pg_pools.get(resolved) is candidate and _is_pg_pool_open(candidate):
                pool = candidate
                pool_id = id(candidate)
                _pg_pool_refs[pool_id] = _pg_pool_refs.get(pool_id, 0) + 1
                break
        await asyncio.sleep(0)

    try:
        yield pool
    finally:
        async with _pool_drain_condition:
            refs = _pg_pool_refs.get(pool_id, 0)
            if refs <= 1:
                _pg_pool_refs.pop(pool_id, None)
            else:
                _pg_pool_refs[pool_id] = refs - 1
            _pool_drain_condition.notify_all()


async def _query_postgresql(
    project: str, q: str, tenant_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """PostgreSQL 쿼리 실행. C2: read-only 트랜잭션으로 안전하게 실행."""
    last_error: Optional[Exception] = None

    for attempt in range(2):
        pool = None
        try:
            async with _borrow_pg_pool(project) as pool:
                if not _is_pg_pool_open(pool):
                    raise ConnectionError("PostgreSQL pool is closed")
                try:
                    conn_cm = pool.acquire(timeout=_PG_POOL_ACQUIRE_TIMEOUT_SECONDS)
                    conn = await conn_cm.__aenter__()
                except asyncio.TimeoutError as exc:
                    raise ProjectDbTimeoutError(
                        "pool_acquire_timeout",
                        _PG_POOL_ACQUIRE_TIMEOUT_SECONDS,
                        "PostgreSQL pool acquire timeout",
                    ) from exc
                try:
                    async with conn.transaction(readonly=True):
                        await conn.execute(
                            "SELECT set_config('statement_timeout', $1, true)",
                            str(max(1, _PROJECT_DB_QUERY_TIMEOUT_SECONDS) * 1000),
                        )
                        if tenant_id:
                            # 숫자 검증 뒤에도 값은 반드시 바인드 파라미터로 전달한다.
                            await conn.execute(
                                f"SELECT set_config('{_ACCT_TENANT_GUC}', $1, true)",
                                tenant_id,
                            )
                        try:
                            rows = await conn.fetch(q, timeout=_PROJECT_DB_QUERY_TIMEOUT_SECONDS)
                        except asyncio.TimeoutError as exc:
                            raise ProjectDbTimeoutError(
                                "query_statement_timeout",
                                _PROJECT_DB_QUERY_TIMEOUT_SECONDS,
                                "PostgreSQL query timeout",
                            ) from exc
                        except Exception as exc:
                            if exc.__class__.__name__ in {"QueryCanceledError", "TimeoutError"}:
                                raise ProjectDbTimeoutError(
                                    "query_statement_timeout",
                                    _PROJECT_DB_QUERY_TIMEOUT_SECONDS,
                                    str(exc),
                                ) from exc
                            raise
                    return [{k: _serialize_value(v) for k, v in dict(r).items()} for r in rows]
                finally:
                    await conn_cm.__aexit__(None, None, None)
        except Exception as exc:
            if attempt == 0 and _should_recreate_pg_pool(exc):
                logger.warning(
                    f"query_project_database: PG 풀 재생성 후 재시도 | {project} "
                    f"error={exc.__class__.__name__}"
                )
                if pool is not None:
                    await _discard_pg_pool(project, pool)
                else:
                    await _discard_pg_pool(project)
                # 터널 프로젝트는 터널이 죽어서 풀이 깨졌을 수 있다. 풀만 버리고
                # 같은 죽은 포트로 다시 붙으면 재시도가 똑같이 실패한다.
                tunnel_target = _PROJECT_ALIAS.get(project, project)
                if tunnel_target in _SSH_TUNNEL_PROJECTS:
                    await asyncio.to_thread(_drop_ssh_tunnel, tunnel_target)
                last_error = exc
                continue
            raise

    if last_error:
        raise last_error
    raise ConnectionError("PostgreSQL pool acquire failed")


# ─── MySQL 연결 (SSH 터널 subprocess + pymysql) ──────────────────────────────


def _find_free_port() -> int:
    """빈 TCP 포트 찾기."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ssh_tunnel_pool_key(tunnel_config: Dict[str, Any]) -> Tuple[str, int, str, int]:
    """SSH 터널 풀 키: SSH endpoint + 원격 DB endpoint."""
    return (
        str(tunnel_config["ssh_host"]),
        int(tunnel_config["ssh_port"]),
        str(tunnel_config["remote_host"]),
        int(tunnel_config["remote_port"]),
    )


def _is_ssh_tunnel_usable(info: Dict[str, Any]) -> bool:
    """프로세스와 로컬 포워드 포트가 모두 살아있는지 확인한다."""
    proc = info.get("process")
    if not proc or proc.poll() is not None:
        return False

    try:
        local_port = int(info.get("local_port", 0))
    except (TypeError, ValueError):
        return False
    if local_port <= 0:
        return False

    try:
        with socket.create_connection(("127.0.0.1", local_port), timeout=1):
            return True
    except OSError:
        return False


# 사용자가 보낸 SQL 자체가 틀린 경우(없는 테이블/컬럼, 문법, 권한). 이 오류는 서버
# 결함이 아니므로 error 가 아닌 warning 으로 기록한다. deploy.sh Phase 7 은 error
# 레벨 로그를 릴리스 실패로 보기 때문에, 채팅 세션의 SQL 오타가 무관한 배포를
# 죽이던 문제(deploy_runs#5440)를 막는다. USER_SQL_ERROR 는 deploy.sh
# MONITOR_EXCLUDE_PATTERN 의 제외 키이므로 문자열을 바꾸지 않는다.
_USER_SQL_ERROR_SIGNATURES = (
    "does not exist",
    "syntax error at or near",
    "permission denied for",
    "unknown column",
    "doesn't exist",
    "no such table",
    "undefined table",
    "undefined column",
)
_USER_SQL_ERROR_CLASS_NAMES = frozenset({
    "UndefinedTableError",
    "UndefinedColumnError",
    "UndefinedFunctionError",
    "SyntaxOrAccessError",
    "InsufficientPrivilegeError",
    "PostgresSyntaxError",
})
# 1146 Table doesn't exist, 1054 Unknown column, 1064 syntax, 1142 table access denied, 1045 access denied
_USER_SQL_MYSQL_ERRNOS = frozenset({1146, 1054, 1064, 1142, 1045})
_NON_SQL_MISSING_OBJECT_RE = re.compile(r"\b(database|role|user|extension)\b[^\n]{0,80}does not exist", re.IGNORECASE)


def _is_user_sql_error(exc: BaseException) -> bool:
    """사용자가 보낸 SQL 이 틀려서 난 오류인지 판정한다 (연결/풀/터널 장애는 False)."""
    if type(exc).__name__ in _USER_SQL_ERROR_CLASS_NAMES:
        return True

    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate:
        # 42 = syntax error or access rule violation. 그 외 SQLSTATE(08 연결, 53 자원,
        # 3D000 DB 없음 등)는 인프라 신호이므로 메시지가 비슷해도 user error 가 아니다.
        return sqlstate.startswith("42")

    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and not isinstance(args[0], bool):
        return args[0] in _USER_SQL_MYSQL_ERRNOS

    text = str(exc).lower()
    if _NON_SQL_MISSING_OBJECT_RE.search(text):
        return False
    return any(sig in text for sig in _USER_SQL_ERROR_SIGNATURES)


def _redact_ssh_key_paths(message: str) -> str:
    """로그/응답에 SSH 키 경로가 노출되지 않도록 치환한다."""
    safe = message or ""
    key_paths = {
        "/root/.ssh/id_ed25519",
        "/root/.ssh/id_rsa",
    }
    for config in _SSH_TUNNEL_PROJECTS.values():
        key_path = str(config.get("ssh_key", ""))
        if key_path:
            key_paths.add(key_path)
            key_paths.add(os.path.expanduser(key_path))
    for key_path in key_paths:
        safe = safe.replace(key_path, "<ssh-key>")
    return safe


def _sanitize_ssh_error(message: str) -> str:
    """SSH 오류 메시지에서 키 경로를 제거한다."""
    return _redact_ssh_key_paths((message or "").strip().replace("\n", " ")[:200])


def _terminate_process(proc: subprocess.Popen) -> None:
    """터널 프로세스를 정상 종료 요청한다."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        logger.warning("query_project_database: SSH 터널 종료 대기 시간 초과")


def _cleanup_idle_ssh_tunnels(now: Optional[float] = None) -> None:
    """5분 이상 미사용 또는 이미 종료된 SSH 터널을 다음 호출에서 정리."""
    now = time.monotonic() if now is None else now
    for pool_key, info in list(_SSH_TUNNEL_POOL.items()):
        proc = info.get("process")
        if not proc or proc.poll() is not None:
            _SSH_TUNNEL_POOL.pop(pool_key, None)
            continue

        last_used = float(info.get("last_used", 0.0))
        if now - last_used > _SSH_TUNNEL_IDLE_SECONDS:
            _SSH_TUNNEL_POOL.pop(pool_key, None)
            _terminate_process(proc)
            logger.info(f"query_project_database: SSH 터널 idle 정리 | key={pool_key}")


def _drop_ssh_tunnel(project: str) -> None:
    """문제 있는 터널을 풀에서 제거한다."""
    tunnel_config = _SSH_TUNNEL_PROJECTS.get(project)
    if not tunnel_config:
        return

    pool_key = _ssh_tunnel_pool_key(tunnel_config)
    with _ssh_tunnel_lock:
        info = _SSH_TUNNEL_POOL.pop(pool_key, None)
        if info and info.get("process"):
            _terminate_process(info["process"])


def _should_recreate_ssh_tunnel(exc: Exception) -> bool:
    """SSH 터널 단절로 볼 수 있는 MySQL 연결 오류만 재시도 대상으로 분류."""
    if isinstance(exc, OSError):
        return True

    code = exc.args[0] if getattr(exc, "args", None) else None
    if code in {2002, 2003, 2006, 2013}:
        return True

    if exc.__class__.__name__ == "InterfaceError":
        return True

    message = str(exc).lower()
    return any(
        phrase in message
        for phrase in (
            "connection refused",
            "can't connect",
            "lost connection",
            "server has gone away",
            "connection reset",
        )
    )


def _ensure_ssh_tunnel(project: str) -> int:
    """SSH 터널 subprocess 시작/재사용. 로컬 포트 반환."""
    tunnel_config = _SSH_TUNNEL_PROJECTS.get(project)
    if not tunnel_config:
        raise ValueError(f"프로젝트 {project}의 SSH 터널 설정 없음")

    if not tunnel_config["ssh_host"]:
        raise ValueError(f"프로젝트 {project}의 검증된 SSH 호스트 설정 필요: {project}_SSH_HOST")

    pool_key = _ssh_tunnel_pool_key(tunnel_config)

    with _ssh_tunnel_lock:
        now = time.monotonic()
        _cleanup_idle_ssh_tunnels(now)

        info = _SSH_TUNNEL_POOL.get(pool_key)
        if info:
            if _is_ssh_tunnel_usable(info):
                info["last_used"] = now
                return int(info["local_port"])
            stale = _SSH_TUNNEL_POOL.pop(pool_key, None)
            if stale and stale.get("process"):
                _terminate_process(stale["process"])

        # SSH 키 찾기
        ssh_key = os.path.expanduser(str(tunnel_config["ssh_key"]))
        if not os.path.exists(ssh_key):
            for alt_key in ["/root/.ssh/id_ed25519", "/root/.ssh/id_rsa"]:
                if os.path.exists(alt_key):
                    ssh_key = alt_key
                    break

        local_port = _find_free_port()
        remote_host = tunnel_config["remote_host"]
        remote_port = tunnel_config["remote_port"]
        ssh_host = tunnel_config["ssh_host"]
        ssh_port = int(tunnel_config["ssh_port"])
        ssh_user = tunnel_config["ssh_user"]

        cmd = [
            "ssh", "-N", "-L",
            f"127.0.0.1:{local_port}:{remote_host}:{remote_port}",
            "-i", ssh_key,
            "-p", str(ssh_port),
            "-o", "StrictHostKeyChecking=no",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ConnectTimeout=10",
            f"{ssh_user}@{ssh_host}",
        ]

        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        # 터널 연결 대기
        for _ in range(20):
            time.sleep(0.3)
            if _is_ssh_tunnel_usable({"process": proc, "local_port": local_port}):
                break
            if proc.poll() is not None:
                stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                safe_stderr = _sanitize_ssh_error(stderr)
                detail = f": {safe_stderr}" if safe_stderr else ""
                raise RuntimeError(f"SSH 터널 시작 실패{detail}")
        else:
            _terminate_process(proc)
            raise RuntimeError("SSH 터널 연결 타임아웃 (6초)")

        _SSH_TUNNEL_POOL[pool_key] = {
            "process": proc,
            "local_port": local_port,
            "last_used": time.monotonic(),
        }
        logger.info(
            f"query_project_database: SSH 터널 생성 | {project} "
            f"local:{local_port} -> {ssh_host}:{ssh_port}/{remote_host}:{remote_port}"
        )
        return local_port


def _query_mysql_sync(project: str, q: str, config: Dict[str, str]) -> List[Dict[str, Any]]:
    """MySQL 쿼리 실행 (동기, SSH 터널 경유)."""
    import pymysql

    for attempt in range(2):
        local_port = _ensure_ssh_tunnel(project)
        try:
            conn = pymysql.connect(
                host="127.0.0.1",
                port=local_port,
                user=config["user"],
                password=config["password"],
                database=config["database"],
                charset="utf8mb4",
                connect_timeout=_MYSQL_CONNECT_TIMEOUT_SECONDS,
                read_timeout=_MYSQL_READ_TIMEOUT_SECONDS,
                cursorclass=pymysql.cursors.DictCursor,
            )
            try:
                with conn.cursor() as cursor:
                    cursor.execute(q)
                    rows = cursor.fetchall()
                    return [{k: _serialize_value(v) for k, v in row.items()} for row in rows]
            finally:
                conn.close()
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError, OSError) as exc:
            if attempt == 0 and _should_recreate_ssh_tunnel(exc):
                logger.warning(f"query_project_database: SSH 터널 재생성 후 재시도 | {project}")
                _drop_ssh_tunnel(project)
                continue
            raise

    raise ConnectionError(f"프로젝트 {project} MySQL 연결 실패")


async def _query_mysql(project: str, q: str, db_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """MySQL 쿼리 실행 (async wrapper). db_name으로 DB 오버라이드 가능."""
    # NTV2에서 autoda(V1 DB) 접근 시 → SF 터널(port 3306, 호스트 MariaDB) 경유
    tunnel_project = project
    if project == "NTV2" and db_name and db_name.lower() == "autoda":
        tunnel_project = "SF"
        config = _get_project_db_config("SF")
        if config:
            config = dict(config)
            config["database"] = db_name
        else:
            raise ValueError("SF DB 설정 없음 (NTV2 V1 autoda 접근용)")
    else:
        config = _get_project_db_config(project)
        if not config or not config["database"]:
            raise ValueError(f"프로젝트 {project} DB 설정 없음")
        if db_name:
            config = dict(config)
            config["database"] = db_name

    return await asyncio.to_thread(_query_mysql_sync, tunnel_project, q, config)


# ─── H1: 셧다운 시 SSH 터널/PG 풀 정리 ────────────────────────────────────────

async def close_all_project_connections():
    """서버 종료 시 모든 프로젝트 DB 연결 및 SSH 터널 정리."""
    for key in list(_pg_pools.keys()):
        try:
            await _discard_pg_pool(key)
        except Exception:
            pass

    for key, info in list(_SSH_TUNNEL_POOL.items()):
        try:
            _terminate_process(info["process"])
        except Exception:
            pass
    _SSH_TUNNEL_POOL.clear()

    logger.info("close_all_project_connections: 모든 프로젝트 DB 연결 정리 완료")


# ─── 메인 쿼리 함수 ──────────────────────────────────────────────────────────

async def query_project_database(
    project: str,
    query: str,
    limit: int = 100,
    db_name: Optional[str] = None,
    tenant_id: Optional[str] = None,
    acct_tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    프로젝트별 원격 DB에 SELECT 쿼리 실행.

    Args:
        project: GO100, SF, NTV2
        query: SELECT SQL 쿼리
        limit: 반환 행 수 (기본 100, 최대 1000)
        db_name: DB 이름 (미지정 시 프로젝트 메인 DB)
        tenant_id: ACCT 스코프 하위 호환 fallback. 전역 UUID는 무시됨.
        acct_tenant_id: ACCT 전용 tenant 스코프(숫자). tenant_company 등 RLS 조회 시 우선 사용.

    Returns:
        {"project": str, "rows": list, "row_count": int, "columns": list}
    """
    project = project.upper().strip()
    project = _PROJECT_ALIAS.get(project, project)  # 레거시 별칭 리다이렉트 (예: KIS→GO100)
    if project not in _SUPPORTED_PROJECTS:
        return {"error": f"지원 프로젝트: {', '.join(_SUPPORTED_PROJECTS)}"}

    error = validate_query(query)
    if error:
        return {"error": error}

    scope, scope_err = normalize_acct_tenant_scope(project, tenant_id, acct_tenant_id)
    if scope_err:
        return {"error": scope_err}

    limit = max(1, min(limit, 1000))
    q = query.strip().rstrip(";")
    if "LIMIT" not in q.upper():
        q += f" LIMIT {limit}"

    try:
        resolved = _PROJECT_ALIAS.get(project, project)
        db_type = _get_db_type(resolved)

        if db_type == "postgresql":
            target = project
            config = _get_project_db_config(project)
            main_db = config["database"] if config else ""
            if project == "GO100" and db_name == "go100_history":
                target = "GO100_HIST"
                if not _get_project_db_config(target):
                    return {"error": "GO100_HIST DB 설정 없음 또는 불일치 (DB_NAME=go100_history 및 USER/PASSWORD 필요)"}
            elif db_name and db_name != main_db:
                supported = [main_db] if main_db else []
                if project == "GO100":
                    supported.append("go100_history")
                return {"error": f"지원 DB 목록 ({project}): {', '.join(supported) or '설정 없음'}"}
            result_rows = await asyncio.wait_for(
                _query_postgresql(target, q, tenant_id=scope),
                timeout=max(1, _PROJECT_DB_QUERY_TIMEOUT_SECONDS + _PG_POOL_ACQUIRE_TIMEOUT_SECONDS + 5),
            )
        else:
            result_rows = await asyncio.wait_for(
                _query_mysql(resolved, q, db_name=db_name),
                timeout=max(1, _MYSQL_CONNECT_TIMEOUT_SECONDS + _MYSQL_READ_TIMEOUT_SECONDS + 10),
            )

        result_rows = _mask_sensitive_values(result_rows)
        columns = list(result_rows[0].keys()) if result_rows else []

        logger.info(
            f"query_project_database: OK | project={project} "
            f"db_type={db_type} rows={len(result_rows)} query={q[:80]}"
        )

        result = {
            "project": project,
            "db_type": db_type,
            "rows": result_rows,
            "row_count": len(result_rows),
            "columns": columns,
            "query": q,
            "timeout_seconds": _PROJECT_DB_QUERY_TIMEOUT_SECONDS if db_type == "postgresql" else _MYSQL_READ_TIMEOUT_SECONDS,
            "tenant_scope": scope,
        }
        if db_type == "postgresql" and target == "GO100_HIST":
            result["database"] = _get_project_db_config(target)["database"]
        return result

    except ProjectDbTimeoutError as e:
        logger.error(
            "query_project_database: TIMEOUT | project=%s phase=%s timeout=%ss query=%s",
            project,
            e.phase,
            e.timeout_seconds,
            q[:80],
        )
        return {
            "error": f"DB 쿼리 시간 초과 ({project}): {e.timeout_seconds}초 초과",
            "error_code": e.phase,
            "project": project,
            "timeout_seconds": e.timeout_seconds,
            "timeout_policy": {
                "tool_executor_timeout_seconds": int(os.getenv("AADS_DATABASE_TOOL_TIMEOUT_SECONDS", "125")),
                "pool_acquire_timeout_seconds": _PG_POOL_ACQUIRE_TIMEOUT_SECONDS,
                "query_statement_timeout_seconds": _PROJECT_DB_QUERY_TIMEOUT_SECONDS,
            },
            "query": q,
            "hint": "조건/기간을 줄이거나 요약 테이블/인덱스를 사용하십시오.",
        }

    except asyncio.TimeoutError:
        timeout_sec = _PROJECT_DB_QUERY_TIMEOUT_SECONDS if _get_db_type(_PROJECT_ALIAS.get(project, project)) == "postgresql" else _MYSQL_READ_TIMEOUT_SECONDS
        logger.error(
            f"query_project_database: TIMEOUT | project={project} timeout={timeout_sec}s query={q[:80]}"
        )
        return {
            "error": f"DB 쿼리 시간 초과 ({project}): {timeout_sec}초 초과",
            "error_code": "tool_executor_or_driver_timeout",
            "project": project,
            "timeout_seconds": timeout_sec,
            "timeout_policy": {
                "tool_executor_timeout_seconds": int(os.getenv("AADS_DATABASE_TOOL_TIMEOUT_SECONDS", "125")),
                "pool_acquire_timeout_seconds": _PG_POOL_ACQUIRE_TIMEOUT_SECONDS,
                "query_statement_timeout_seconds": _PROJECT_DB_QUERY_TIMEOUT_SECONDS,
            },
            "query": q,
            "hint": "조건/기간을 줄이거나 요약 테이블/인덱스를 사용하십시오.",
        }

    except Exception as e:
        # H3: credentials가 포함될 수 있는 에러 메시지는 로그에만 기록
        safe_msg = _redact_ssh_key_paths(str(e))
        if _is_user_sql_error(e):
            logger.warning(
                f"query_project_database: USER_SQL_ERROR | project={project} error={safe_msg}"
            )
        else:
            logger.error(
                f"query_project_database: FAIL | project={project} error={safe_msg}"
            )
        # DSN/credentials 패턴 제거
        if any(kw in safe_msg.lower() for kw in ("password", "postgresql://", "mysql://", "credentials")):
            safe_msg = "연결 오류가 발생했습니다 (상세 내용은 서버 로그 참조)"
        return {"error": f"DB 쿼리 실패 ({project}): {safe_msg}"}


# ─── DB 목록 조회 ─────────────────────────────────────────────────────────────

async def list_project_databases() -> Dict[str, Any]:
    """설정된 프로젝트 DB 목록 및 연결 상태 조회."""
    result = {}
    for project in (*_SUPPORTED_PROJECTS, "GO100_HIST"):
        config = _get_project_db_config(project)
        alias = _PROJECT_ALIAS.get(project)
        db_type = _get_db_type(_PROJECT_ALIAS.get(project, project))
        history_info = {
            "usage": "project=GO100, db_name=go100_history",
            "ssh_host": _SSH_TUNNEL_PROJECTS["GO100_HIST"]["ssh_host"],
        } if project == "GO100_HIST" else {}

        if not config or not config["host"]:
            result[project] = {"status": "not_configured", **history_info}
            continue

        info = {
            "host": config["host"],
            "port": config["port"],
            "database": config["database"],
            "db_type": db_type,
            **history_info,
        }
        if alias:
            info["alias_of"] = alias

        try:
            if db_type == "postgresql":
                async with _borrow_pg_pool(project) as pool:
                    async with pool.acquire(timeout=10) as conn:
                        version = await conn.fetchval("SELECT version()")
                info["status"] = "connected"
                info["version"] = version[:60] if version else "unknown"
            else:
                # MySQL: 간단한 연결 테스트
                rows = await _query_mysql(
                    _PROJECT_ALIAS.get(project, project),
                    "SELECT version() as v"
                )
                info["status"] = "connected"
                info["version"] = rows[0]["v"][:60] if rows else "unknown"
        except Exception as e:
            info["status"] = "error"
            info["error"] = _redact_ssh_key_paths(str(e))[:150]

        result[project] = info
    return result


# ─── ACCT 전용 신규 도구 (acct_app 커넥션, FORCE RLS 테이블 조회) ─────────────

def _dsn_host_port(dsn: str) -> str:
    """DSN 에서 '호스트:포트' 만 뽑는다. 사용자·비밀번호·DB명은 노출하지 않는다."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(dsn)
        host = parts.hostname or "?"
        port = parts.port or 5432
    except ValueError:
        return "<unparsable-dsn>"
    return f"{host}:{port}"


# 전표·원천(journal_entry/journal_line/source_file/atom_record)이 들어 있는 ACCT DB 이름.
# cafe24_114 acct-pg 에는 obys/obys_auth/acct 3개 DB 가 있고 전표 테이블은 acct 에만 있다.
# ACCT_DB_NAME/DSN 의 DB(obys)는 다른 용도라 acct_purchase·acct_sales 는 이 키로 DB 를 따로 고른다.
_ACCT_LEDGER_DB_ENV = "ACCT_LEDGER_DB_NAME"
_DEFAULT_ACCT_LEDGER_DB = "acct"
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,63}$")


def acct_ledger_database_name() -> str:
    """전표 조회가 붙을 DB 이름. 환경변수 ACCT_LEDGER_DB_NAME, 없으면 acct."""
    name = (os.getenv(_ACCT_LEDGER_DB_ENV) or "").strip() or _DEFAULT_ACCT_LEDGER_DB
    if not _DB_NAME_RE.match(name):
        raise ValueError(f"{_ACCT_LEDGER_DB_ENV} 형식이 올바르지 않습니다")
    return name


def _dsn_with_database(dsn: str, database: str) -> str:
    """DSN 의 DB 이름(경로)만 바꾼다. 사용자·비밀번호·호스트·쿼리는 그대로 둔다."""
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, parts.fragment))


def _resolve_acct_connection() -> Dict[str, Optional[str]]:
    """query_acct_database 의 접속 경로를 고른다 (우선순위 순).

    1. ACCT_APP_DATABASE_URL — 운영 ACCT(cafe24_114 acct-pg) 직결 DSN
    2. ACCT_DATABASE_URL     — 하위 호환 DSN
    3. ACCT_DB_APP_USER/PASSWORD + SSH 터널(_SSH_TUNNEL_PROJECTS["ACCT"],
       자동 SSH 호스트 기본값 없음; 검증된 ACCT_SSH_HOST/ACCT_SSH_PORT 설정 필요)

    반환 target 은 로그용 '호스트:포트' 이며 자격증명을 포함하지 않는다.
    """
    app_user = os.getenv("ACCT_DB_APP_USER") or None
    app_password = os.getenv("ACCT_DB_APP_PASSWORD") or None

    for name in ("ACCT_APP_DATABASE_URL", "ACCT_DATABASE_URL"):
        dsn = (os.getenv(name) or "").strip()
        if dsn:
            return {
                "mode": name,
                "dsn": dsn,
                "app_user": app_user,
                "app_password": app_password,
                "target": _dsn_host_port(dsn),
            }

    if app_user and app_password:
        tunnel = _SSH_TUNNEL_PROJECTS["ACCT"]
        return {
            "mode": "ssh_tunnel",
            "dsn": None,
            "app_user": app_user,
            "app_password": app_password,
            "target": (
                f"ssh {tunnel['ssh_host']}:{tunnel['ssh_port']} -> "
                f"{tunnel['remote_host']}:{tunnel['remote_port']}"
            ),
        }

    return {
        "mode": "unconfigured",
        "dsn": None,
        "app_user": None,
        "app_password": None,
        "target": "-",
    }

async def query_acct_database(
    sql: str, acct_tenant_id: Optional[str] = None, database: Optional[str] = None
) -> Dict[str, Any]:
    """
    ACCT DB를 acct_app 전용 커넥션으로 조회한다.

    tenant_company/company/source_file 등 FORCE ROW LEVEL SECURITY 테이블은
    query_project_database 가 쓰는 acct_ro 풀로는 정책을 통과하지 못한다.
    이 도구는 acct_app 자격증명으로 기존 ACCT SSH 터널을 재사용해 연결하고,
    acct.tenant_id GUC를 세팅한 뒤 SELECT만 실행한다.
    접속 경로는 _resolve_acct_connection() 이 고른다
    (ACCT_APP_DATABASE_URL > ACCT_DATABASE_URL > SSH 터널).

    Args:
        sql: SELECT/WITH/EXPLAIN 쿼리
        acct_tenant_id: 숫자 tenant id. 주어지면 SET LOCAL acct.tenant_id 로 스코프 적용
        database: 주어지면 DSN/ACCT_DB_NAME 의 DB 대신 이 DB 로 접속(전표는 acct DB)

    Returns:
        {"rows": list[dict], "columns": list[str], "row_count": int}
    """
    import asyncpg

    error = validate_query(sql)
    if error:
        return {"error": error}
    if database is not None and not _DB_NAME_RE.match(database):
        return {"error": "database 이름 형식이 올바르지 않습니다"}

    tenant_value: Optional[str] = None
    if acct_tenant_id is not None:
        tenant_value = str(acct_tenant_id).strip() or None
        if tenant_value and not _TENANT_ID_RE.match(tenant_value):
            return {"error": "acct_tenant_id 는 숫자만 허용합니다"}

    route = _resolve_acct_connection()
    dsn = route["dsn"]
    app_user = route["app_user"]
    app_password = route["app_password"]
    if route["mode"] == "unconfigured":
        return {
            "error": (
                "ACCT_APP_DATABASE_URL (또는 ACCT_DB_APP_USER / "
                "ACCT_DB_APP_PASSWORD) 환경변수가 설정되지 않았습니다"
            )
        }

    q = sql.strip().rstrip(";")
    connect_dsn = _dsn_with_database(dsn, database) if dsn and database else dsn

    try:
        if connect_dsn:
            conn = await asyncpg.connect(
                connect_dsn,
                timeout=_PG_POOL_CONNECT_TIMEOUT_SECONDS,
            )
        else:
            local_port = await asyncio.to_thread(_ensure_ssh_tunnel, "ACCT")
            conn = await asyncpg.connect(
                host="127.0.0.1",
                port=local_port,
                database=database or os.getenv("ACCT_DB_NAME"),
                user=app_user,
                password=app_password,
                timeout=_PG_POOL_CONNECT_TIMEOUT_SECONDS,
            )
    except Exception:
        logger.exception(
            "query_acct_database: 연결 실패 | mode=%s target=%s",
            route["mode"],
            route["target"],
        )
        return {"error": "ACCT DB 연결 실패 (상세 내용은 서버 로그 참조)"}

    try:
        async with conn.transaction(readonly=True):
            await conn.execute(
                "SELECT set_config('statement_timeout', $1, true)",
                str(max(1, _PROJECT_DB_QUERY_TIMEOUT_SECONDS) * 1000),
            )
            if tenant_value:
                # 검증된 숫자값도 바인드 파라미터로만 전달한다.
                await conn.execute(
                    f"SELECT set_config('{_ACCT_TENANT_GUC}', $1, true)",
                    tenant_value,
                )
            rows = await conn.fetch(q, timeout=_PROJECT_DB_QUERY_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.error(f"query_acct_database: TIMEOUT | query={q[:80]}")
        return {"error": f"DB 쿼리 시간 초과: {_PROJECT_DB_QUERY_TIMEOUT_SECONDS}초 초과"}
    except Exception as exc:
        safe_msg = _redact_ssh_key_paths(str(exc))
        for secret in (dsn, connect_dsn, app_user, app_password):
            if secret:
                safe_msg = safe_msg.replace(secret, "<redacted>")
        if any(kw in safe_msg.lower() for kw in ("password", "postgresql://", "credentials")):
            safe_msg = "쿼리 실행 오류가 발생했습니다 (상세 내용은 서버 로그 참조)"
        if _is_user_sql_error(exc):
            logger.warning(f"query_acct_database: USER_SQL_ERROR | error={safe_msg}")
        else:
            logger.error(f"query_acct_database: FAIL | error={safe_msg}")
        return {"error": f"ACCT DB 쿼리 실패: {safe_msg}"}
    finally:
        await conn.close()

    result_rows = [{k: _serialize_value(v) for k, v in dict(r).items()} for r in rows]
    result_rows = _mask_sensitive_values(result_rows)
    columns = list(result_rows[0].keys()) if result_rows else []

    logger.info(f"query_acct_database: OK | rows={len(result_rows)} query={q[:80]}")

    return {
        "rows": result_rows,
        "columns": columns,
        "row_count": len(result_rows),
    }
