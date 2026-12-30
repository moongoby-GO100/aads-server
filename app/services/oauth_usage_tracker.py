"""
OAuth 사용량 추적 모듈 — AADS-192.

Anthropic API 응답 헤더에서 rate-limit 정보를 추출하고,
5시간/1주일 롤링 윈도우 사용량을 DB에 기록·조회.

사용:
    from app.services.oauth_usage_tracker import log_usage, get_usage_stats
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time as _time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.core.db_pool import get_pool
from app.core.auth_provider import get_oauth_tokens, get_token_labels

logger = logging.getLogger(__name__)

from app.core.auth_provider import LAST_RESORT_SLOTS as _LAST_RESORT_SLOTS

KST = timezone(timedelta(hours=9))
USAGE_LOG_FLUSH_BATCH_SIZE = 10
USAGE_LOG_FLUSH_INTERVAL_SEC = 30.0
# 적재 실패분 재시도 버퍼 상한. 무한 재시도로 메모리가 늘어나는 것을 막는다.
USAGE_LOG_BUFFER_MAX = 5000

_USAGE_LOG_BUFFER: List[Dict[str, Any]] = []
_USAGE_LOG_LOCK = asyncio.Lock()
_USAGE_LOG_FLUSH_TASK: Optional[asyncio.Task] = None
_USAGE_LOG_COLUMNS: Tuple[str, ...] = (
    "account_slot",
    "token_prefix",
    "model",
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "cost_usd",
    "rl_requests_limit",
    "rl_requests_remaining",
    "rl_requests_reset",
    "rl_tokens_limit",
    "rl_tokens_remaining",
    "rl_tokens_reset",
    "rl_input_tokens_limit",
    "rl_input_tokens_remaining",
    "rl_input_tokens_reset",
    "rl_output_tokens_limit",
    "rl_output_tokens_remaining",
    "rl_output_tokens_reset",
    "call_source",
    "session_id",
    "error_code",
    "duration_ms",
    "unified_status",
    "unified_5h_status",
    "unified_5h_utilization",
    "unified_5h_reset",
    "unified_7d_status",
    "unified_7d_utilization",
    "unified_7d_reset",
    "unified_fallback",
    "unified_fallback_pct",
    "tenant_id",
    # AADS-LLM-M9-COST-BASIS: 비용 출처와 러너 작업 귀속.
    # migrations/20260930_oauth_usage_cost_basis.sql 이 추가한다.
    "cost_source",
    "job_id",
)
# 위 두 컬럼이 없던 스키마(마이그레이션 적용 전)용 열 목록.
_USAGE_LOG_LEGACY_COLUMNS: Tuple[str, ...] = tuple(
    c for c in _USAGE_LOG_COLUMNS if c not in ("cost_source", "job_id")
)
# 스키마에 cost-basis 컬럼이 없음을 확인하면 한동안 옛 열 목록으로 적는다.
# 한 번의 스키마 불일치가 모든 사용량 기록을 막았던 2026-09-12 사고를 반복하지 않는다.
# 영구히 꺼 두지 않는다(rework 1, 리뷰 지적 5): 운영 중에 마이그레이션을 적용하면
# 재시작 없이 _COST_BASIS_RECHECK_SEC 안에 새 열로 돌아온다. 열(cost_source·job_id)과
# 정가 함수(llm_catalog_cost_usd·cost_usd_catalog)는 따로 판정한다 — 함수만 빠진
# 부분 적용 상태에서 cost_source·job_id 까지 잃지 않기 위함이다.
# 값은 "이 시각(monotonic) 전까지는 없다고 본다" 이다. 0 이면 있다고 본다.
_COST_BASIS_RECHECK_SEC = 300.0
_COST_BASIS_COLUMNS_MISSING_UNTIL = 0.0
_COST_BASIS_CATALOG_MISSING_UNTIL = 0.0

# ── 토큰 → 슬롯 매핑 ──────────────────────────────────────────────────

def _token_slot(token: str) -> str:
    """토큰이 primary인지 fallback인지 판별."""
    tokens = get_oauth_tokens()
    if not tokens:
        return "unknown"
    if token and len(tokens) > 0 and token[:20] == tokens[0][:20]:
        return "primary"
    if token and len(tokens) > 1 and token[:20] == tokens[1][:20]:
        return "fallback"
    return "unknown"


def _token_prefix(token: str) -> str:
    return token[:12] + "..." if token else ""


# ── 헤더 파싱 ────────────────────────────────────────────────────────────

def parse_ratelimit_headers(headers: Any) -> Dict[str, Any]:
    """Anthropic API 응답 헤더에서 rate-limit 정보 추출."""
    if headers is None:
        return {}

    def _int(key: str) -> Optional[int]:
        val = headers.get(key)
        if val is not None:
            try:
                return int(val)
            except (ValueError, TypeError):
                pass
        return None

    def _ts(key: str) -> Optional[datetime]:
        val = headers.get(key)
        if val:
            try:
                return datetime.fromisoformat(val.replace("Z", "+00:00"))
            except Exception:
                pass
        return None

    def _float(key: str) -> Optional[float]:
        val = headers.get(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
        return None

    def _epoch(key: str) -> Optional[datetime]:
        val = headers.get(key)
        if val is not None:
            try:
                return datetime.fromtimestamp(int(val), tz=timezone.utc)
            except (ValueError, TypeError, OSError):
                pass
        return None

    return {
        "rl_requests_limit": _int("anthropic-ratelimit-requests-limit"),
        "rl_requests_remaining": _int("anthropic-ratelimit-requests-remaining"),
        "rl_requests_reset": _ts("anthropic-ratelimit-requests-reset"),
        "rl_tokens_limit": _int("anthropic-ratelimit-tokens-limit"),
        "rl_tokens_remaining": _int("anthropic-ratelimit-tokens-remaining"),
        "rl_tokens_reset": _ts("anthropic-ratelimit-tokens-reset"),
        "rl_input_tokens_limit": _int("anthropic-ratelimit-input-tokens-limit"),
        "rl_input_tokens_remaining": _int("anthropic-ratelimit-input-tokens-remaining"),
        "rl_input_tokens_reset": _ts("anthropic-ratelimit-input-tokens-reset"),
        "rl_output_tokens_limit": _int("anthropic-ratelimit-output-tokens-limit"),
        "rl_output_tokens_remaining": _int("anthropic-ratelimit-output-tokens-remaining"),
        "rl_output_tokens_reset": _ts("anthropic-ratelimit-output-tokens-reset"),
        "unified_status": headers.get("anthropic-ratelimit-unified-status"),
        "unified_5h_status": headers.get("anthropic-ratelimit-unified-5h-status"),
        "unified_5h_utilization": _float("anthropic-ratelimit-unified-5h-utilization"),
        "unified_5h_reset": _epoch("anthropic-ratelimit-unified-5h-reset"),
        "unified_7d_status": headers.get("anthropic-ratelimit-unified-7d-status"),
        "unified_7d_utilization": _float("anthropic-ratelimit-unified-7d-utilization"),
        "unified_7d_reset": _epoch("anthropic-ratelimit-unified-7d-reset"),
        "unified_fallback": headers.get("anthropic-ratelimit-unified-representative-claim"),
        "unified_fallback_pct": _float("anthropic-ratelimit-unified-fallback-percentage"),
    }


def parse_cli_rate_limit_info(rate_limit_info: Any) -> Dict[str, Any]:
    """CLI `rate_limit_event.rate_limit_info` 를 unified_* 컬럼 값으로 옮긴다.

    CLI 릴레이 경로에는 HTTP 헤더가 없다. 대신 CLI 가 같은 한도 정보를
    rate_limit_event 로 준다(`unifiedWindows.five_hour/seven_day` 의
    utilization 0~1·resetsAt epoch, status). 이것을 헤더 경로와 같은 단위로
    옮겨야 oauth_usage_log 한 표에서 한도를 읽을 수 있다 — 2026-09-29 기준
    cli_relay 1,010행 전부 unified_* 가 NULL 이었다.

    OAuth 구독은 tokens-* 한도를 주지 않으므로 rl_tokens_* 는 만들지 않는다.
    """
    if not isinstance(rate_limit_info, dict) or not rate_limit_info:
        return {}
    windows = rate_limit_info.get("unifiedWindows") or {}
    if not isinstance(windows, dict):
        windows = {}

    def _window(name: str) -> Dict[str, Any]:
        value = windows.get(name)
        return value if isinstance(value, dict) else {}

    def _fraction(value: Any) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number < 0:
            return None
        # 헤더 경로와 같이 0~1 비율로 저장한다. 방어적으로 0~100 입력도 받는다.
        return round(number / 100.0, 4) if number > 1.0 else number

    def _reset(value: Any) -> Optional[datetime]:
        if value in (None, ""):
            return None
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None

    five = _window("five_hour")
    seven = _window("seven_day")
    parsed: Dict[str, Any] = {
        "unified_status": rate_limit_info.get("status") or None,
        "unified_5h_utilization": _fraction(five.get("utilization")),
        "unified_5h_reset": _reset(five.get("resetsAt")),
        "unified_7d_utilization": _fraction(seven.get("utilization")),
        "unified_7d_reset": _reset(seven.get("resetsAt")),
        "unified_fallback": rate_limit_info.get("rateLimitType") or None,
    }
    return {key: value for key, value in parsed.items() if value is not None}


# ── DB 기록 (fire-and-forget) ─────────────────────────────────────────

def _usage_log_values(entry: Dict[str, Any]) -> Tuple[Any, ...]:
    rl = entry["rl"]
    return (
        entry["account_slot"],
        entry["token_prefix"],
        entry["model"],
        entry["input_tokens"],
        entry["output_tokens"],
        entry["cache_creation_tokens"],
        entry["cache_read_tokens"],
        None if entry["cost_usd"] is None else float(entry["cost_usd"]),
        rl.get("rl_requests_limit"),
        rl.get("rl_requests_remaining"),
        rl.get("rl_requests_reset"),
        rl.get("rl_tokens_limit"),
        rl.get("rl_tokens_remaining"),
        rl.get("rl_tokens_reset"),
        rl.get("rl_input_tokens_limit"),
        rl.get("rl_input_tokens_remaining"),
        rl.get("rl_input_tokens_reset"),
        rl.get("rl_output_tokens_limit"),
        rl.get("rl_output_tokens_remaining"),
        rl.get("rl_output_tokens_reset"),
        entry["call_source"],
        entry["session_id"],
        entry["error_code"],
        entry["duration_ms"],
        rl.get("unified_status"),
        rl.get("unified_5h_status"),
        rl.get("unified_5h_utilization"),
        rl.get("unified_5h_reset"),
        rl.get("unified_7d_status"),
        rl.get("unified_7d_utilization"),
        rl.get("unified_7d_reset"),
        rl.get("unified_fallback"),
        rl.get("unified_fallback_pct"),
        entry.get("tenant_id"),
        entry.get("cost_source") or "unknown",
        entry.get("job_id") or None,
    )


def _build_usage_insert(
    entries: List[Dict[str, Any]],
    columns: Tuple[str, ...],
    *,
    with_catalog: bool,
) -> Tuple[str, List[Any]]:
    """INSERT 문과 인자를 만든다.

    with_catalog 이면 cost_usd_catalog 를 **DB 함수로** 채운다 —
    llm_catalog_cost_usd(model, input, output). 앱이 넘긴 cost_usd 를 이 칸에
    복사하지 않는다. 정가 추산과 실보고를 같은 칸에 섞지 않기 위함이다.
    """
    column_count = len(columns)
    column_sql = ", ".join(columns) + (", cost_usd_catalog" if with_catalog else "")
    model_idx = columns.index("model")
    in_idx = columns.index("input_tokens")
    out_idx = columns.index("output_tokens")
    values_sql: List[str] = []
    args: List[Any] = []
    for row_index, entry in enumerate(entries):
        base = row_index * column_count
        # tenant_id 는 NOT NULL 이고 컬럼 기본값이 aads_internal_tenant_id()
        # 인데, NULL 을 명시적으로 넘기면 기본값이 적용되지 않고 제약 위반으로
        # 배치 전체가 깨진다. 실패한 배치는 버퍼로 되돌아가 무한 재시도되므로
        # 한 건의 tenant_id 누락이 모든 사용량 기록을 영구히 막는다
        # (2026-09-12: CLI 릴레이 적재가 이 이유로 한 건도 남지 않았다).
        # tenant_id 자리만 COALESCE 로 감싼다.
        placeholders = ", ".join(
            (
                f"COALESCE(${base + column_index + 1}, aads_internal_tenant_id())"
                if columns[column_index] == "tenant_id"
                else f"${base + column_index + 1}"
            )
            for column_index in range(column_count)
        )
        if with_catalog:
            # 같은 파라미터가 열(varchar·integer)에도 쓰이므로 열 타입으로 먼저 고정한 뒤 함수 인자 타입으로 바꾼다(2026-12-03 inconsistent types 장애).
            placeholders += (
                f", llm_catalog_cost_usd(${base + model_idx + 1}::varchar::text, "
                f"${base + in_idx + 1}::integer::bigint, ${base + out_idx + 1}::integer::bigint)"
            )
        values_sql.append(f"({placeholders})")
        values = _usage_log_values(entry)
        args.extend(values[: column_count])
    sql = f"INSERT INTO oauth_usage_log ({column_sql}) VALUES {', '.join(values_sql)}"
    return sql, args


# 스키마 부재 판정은 오류 문구가 아니라 SQLSTATE 로 한다(rework 2, 리뷰 지적 4).
# 문구는 lc_messages·서버 버전에 따라 바뀌지만 SQLSTATE 는 바뀌지 않는다.
_SQLSTATE_UNDEFINED_COLUMN = "42703"
_SQLSTATE_UNDEFINED_FUNCTION = "42883"
_SQLSTATE_UNDEFINED_TABLE = "42P01"
_SQLSTATE_NOT_NULL_VIOLATION = "23502"
_CATALOG_GAP_SQLSTATES = frozenset({
    _SQLSTATE_UNDEFINED_COLUMN,
    _SQLSTATE_UNDEFINED_FUNCTION,
    _SQLSTATE_UNDEFINED_TABLE,
})


def _cost_basis_schema_gap(exc: Exception, *, with_catalog: bool) -> Optional[str]:
    """cost-basis 스키마 부재면 'catalog' 또는 'columns', 아니면 None.

    어느 부분이 없는지는 오류 문구가 아니라 **어떤 시도에서 났는가**로 정한다.
    - 정가 함수를 넣은 시도의 42703/42883/42P01 → 'catalog'. 함수가 없거나
      (42883), 함수 본문이 읽는 llm_models 열·테이블이 없거나(42703/42P01 —
      "column m.provider does not exist" 도 여기 든다), cost_usd_catalog 열이
      없는 경우다. 다음 시도는 정가 함수만 빼고 cost_source·job_id 는 유지한다.
      새 열 자체가 없어서 난 것이면 그다음 시도에서 'columns' 로 다시 잡힌다.
    - 정가 함수 없이 새 열만 넣은 시도의 42703 → 'columns'.
    그 밖의 오류(연결 끊김 등)는 None — 호출자가 올려 보내 버퍼 재시도에 맡긴다.
    """
    sqlstate = getattr(exc, "sqlstate", None)
    if with_catalog:
        return "catalog" if sqlstate in _CATALOG_GAP_SQLSTATES else None
    return "columns" if sqlstate == _SQLSTATE_UNDEFINED_COLUMN else None


def _is_cost_usd_not_null_violation(exc: Exception) -> bool:
    """cost_usd 에 NOT NULL 이 걸린 스키마(마이그레이션 미적용 환경)에서 NULL 을 넣은 경우.

    2026-09-30 운영 DB 실측으로는 cost_usd 는 nullable 이고, 마이그레이션도
    DROP NOT NULL 을 보증한다. 그래도 이 오류가 나면 재시도해도 영원히 실패하므로
    버퍼로 되돌리지 않는다 — 2026-09-12 tenant_id 사고의 무한 재시도를 반복하지 않는다.
    판정은 SQLSTATE 23502 와 서버가 채워 주는 column_name 으로 한다(문구 비교 없음).
    """
    return (
        getattr(exc, "sqlstate", None) == _SQLSTATE_NOT_NULL_VIOLATION
        and getattr(exc, "column_name", None) == "cost_usd"
    )


class _UsageBatchNotRetryable(Exception):
    """재시도해도 같은 이유로 실패할 배치. 버퍼로 되돌리지 않는다."""


def _cost_basis_available(until: float) -> bool:
    return _time.monotonic() >= until


async def _insert_usage_batch(entries: List[Dict[str, Any]]) -> None:
    """배치 INSERT."""
    global _COST_BASIS_COLUMNS_MISSING_UNTIL, _COST_BASIS_CATALOG_MISSING_UNTIL
    if not entries:
        return

    pool = get_pool()
    async with pool.acquire() as conn:
        chunk_size = 100
        for chunk_start in range(0, len(entries), chunk_size):
            chunk = entries[chunk_start:chunk_start + chunk_size]
            # 시도 순서: (새 열 + 정가 함수) → (새 열) → (옛 열). 없다고 판정된 것은 건너뛴다.
            attempts: List[Tuple[Tuple[str, ...], bool]] = []
            if _cost_basis_available(_COST_BASIS_COLUMNS_MISSING_UNTIL):
                if _cost_basis_available(_COST_BASIS_CATALOG_MISSING_UNTIL):
                    attempts.append((_USAGE_LOG_COLUMNS, True))
                attempts.append((_USAGE_LOG_COLUMNS, False))
            attempts.append((_USAGE_LOG_LEGACY_COLUMNS, False))
            for columns, with_catalog in attempts:
                if columns is _USAGE_LOG_COLUMNS and not _cost_basis_available(
                    _COST_BASIS_COLUMNS_MISSING_UNTIL
                ):
                    continue
                sql, args = _build_usage_insert(chunk, columns, with_catalog=with_catalog)
                try:
                    await conn.execute(sql, *args)
                    break
                except Exception as e:
                    if _is_cost_usd_not_null_violation(e):
                        logger.error(
                            "oauth_usage_cost_usd_not_null: %s — 미측정 비용(NULL)을 받을 수 없는 "
                            "스키마다. migrations/20260930_oauth_usage_cost_basis.sql 을 적용하라. "
                            "이 배치 %d건은 재시도하지 않는다.",
                            str(e)[:160], len(chunk),
                        )
                        raise _UsageBatchNotRetryable(str(e)) from e
                    gap = (
                        _cost_basis_schema_gap(e, with_catalog=with_catalog)
                        if columns is _USAGE_LOG_COLUMNS
                        else None
                    )
                    if gap is None:
                        raise
                    until = _time.monotonic() + _COST_BASIS_RECHECK_SEC
                    if gap == "catalog":
                        _COST_BASIS_CATALOG_MISSING_UNTIL = until
                    else:
                        _COST_BASIS_COLUMNS_MISSING_UNTIL = until
                    logger.warning(
                        "oauth_usage_cost_basis_schema_missing: part=%s %s — %.0f초 동안 %s "
                        "(migrations/20260930_oauth_usage_cost_basis.sql 미적용/부분 적용)",
                        gap, str(e)[:120], _COST_BASIS_RECHECK_SEC,
                        "cost_usd_catalog 없이 기록한다" if gap == "catalog" else "옛 열 목록으로 기록한다",
                    )


async def _drain_usage_buffer() -> List[Dict[str, Any]]:
    async with _USAGE_LOG_LOCK:
        if not _USAGE_LOG_BUFFER:
            return []
        entries = list(_USAGE_LOG_BUFFER)
        _USAGE_LOG_BUFFER.clear()
        return entries


async def _flush_usage_buffer() -> None:
    entries = await _drain_usage_buffer()
    if not entries:
        return

    try:
        await _insert_usage_batch(entries)
    except _UsageBatchNotRetryable:
        return
    except Exception as e:
        # 실패분을 무한히 되돌리면 한 번의 스키마 불일치가 버퍼를 영원히 키운다.
        # 되돌리되 상한을 두고, 넘치면 오래된 것부터 버린다. 사용량 기록은
        # 참고 자료이지 손실되면 안 되는 원장이 아니다.
        async with _USAGE_LOG_LOCK:
            _USAGE_LOG_BUFFER[:0] = entries
            if len(_USAGE_LOG_BUFFER) > USAGE_LOG_BUFFER_MAX:
                _dropped = len(_USAGE_LOG_BUFFER) - USAGE_LOG_BUFFER_MAX
                del _USAGE_LOG_BUFFER[:_dropped]
                logger.warning("oauth_usage_buffer_overflow_dropped: %d", _dropped)
        logger.warning("oauth_usage_batch_insert_failed: %s", str(e)[:120])


async def _usage_flush_loop() -> None:
    try:
        while True:
            await asyncio.sleep(USAGE_LOG_FLUSH_INTERVAL_SEC)
            await _flush_usage_buffer()
    except asyncio.CancelledError:
        await _flush_usage_buffer()
        raise


def _ensure_flush_task() -> None:
    global _USAGE_LOG_FLUSH_TASK

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    if _USAGE_LOG_FLUSH_TASK and not _USAGE_LOG_FLUSH_TASK.done():
        task_loop = _USAGE_LOG_FLUSH_TASK.get_loop()
        if task_loop is loop:
            return

    _USAGE_LOG_FLUSH_TASK = loop.create_task(_usage_flush_loop())


async def _enqueue_usage(entry: Dict[str, Any]) -> None:
    _ensure_flush_task()

    entries_to_flush: List[Dict[str, Any]] = []
    async with _USAGE_LOG_LOCK:
        _USAGE_LOG_BUFFER.append(entry)
        if len(_USAGE_LOG_BUFFER) >= USAGE_LOG_FLUSH_BATCH_SIZE:
            entries_to_flush = list(_USAGE_LOG_BUFFER)
            _USAGE_LOG_BUFFER.clear()

    if entries_to_flush:
        try:
            await _insert_usage_batch(entries_to_flush)
        except _UsageBatchNotRetryable:
            pass
        except Exception as e:
            async with _USAGE_LOG_LOCK:
                _USAGE_LOG_BUFFER[:0] = entries_to_flush
            logger.warning("oauth_usage_batch_insert_failed: %s", str(e)[:120])


def log_usage(
    token: str,
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    cost_usd: Optional[float] = None,
    headers: Any = None,
    call_source: str = "",
    session_id: str = "",
    error_code: Optional[str] = None,
    duration_ms: int = 0,
    tenant_id: Optional[str] = None,
    account_slot: Optional[str] = None,
    rate_limit_info: Optional[Dict[str, Any]] = None,
    cost_source: Optional[str] = None,
    job_id: Optional[str] = None,
) -> None:
    """사용량 기록 (buffered fire-and-forget). LLM 호출 직후 호출.

    account_slot 은 토큰 없이 슬롯을 아는 호출자를 위한 것이다. CLI 릴레이
    경로는 토큰을 릴레이 서버가 들고 있어 앱에는 슬롯 번호("1"/"2")만
    있으므로, _token_slot(token) 으로는 항상 "unknown" 이 된다.

    rate_limit_info 는 헤더가 없는 CLI 경로가 받은 rate_limit_event 본문이다.
    헤더 값이 있으면 헤더가 우선한다.

    cost_source 는 cost_usd 의 출처다(relay_reported / catalog_estimated /
    unknown). 밝히지 않으면 unknown 이고, 값이 없으면 NULL 로 적힌다 — 측정하지
    않은 비용을 0 달러로 적지 않는다. 정가 재계산값(cost_usd_catalog)은 DB 가
    기록 시점 llm_models 로 따로 채운다. job_id 는 러너 실행 컨텍스트의
    pipeline_jobs.job_id 다 (llm_cost_basis 참조).
    """
    from app.services.llm_cost_basis import resolve_cost_fields

    cost_value, cost_source_value = resolve_cost_fields(cost_usd, cost_source)
    rl = parse_ratelimit_headers(headers)
    for _key, _value in parse_cli_rate_limit_info(rate_limit_info).items():
        if rl.get(_key) is None:
            rl[_key] = _value
    slot = (account_slot or "").strip() or _token_slot(token)
    prefix = _token_prefix(token)

    # 선제적 계정 전환 경고
    remaining = rl.get("rl_tokens_remaining")
    if remaining is not None and remaining < 10000:
        logger.warning(
            "oauth_usage_low_tokens: slot=%s remaining=%d — 선제적 전환 권장",
            slot, remaining,
        )

    entry = {
        "account_slot": slot,
        "token_prefix": prefix,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cost_usd": cost_value,
        "cost_source": cost_source_value,
        "rl": rl,
        "call_source": call_source,
        "session_id": session_id or "",
        "error_code": error_code,
        "duration_ms": duration_ms,
        "tenant_id": tenant_id,
        "job_id": (str(job_id).strip()[:100] or None) if job_id else None,
    }

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("oauth_usage_log_skipped_no_running_loop: model=%s source=%s", model, call_source)
        return

    _ensure_flush_task()
    loop.create_task(_enqueue_usage(entry))


# ── 조회: 5시간/1주일 롤링 윈도우 ─────────────────────────────────────

async def get_usage_stats() -> Dict[str, Any]:
    """5시간/1주일 사용량 통계 + 최신 rate-limit 상태."""
    ensure_claude_max_poller_running()
    pool = get_pool()
    async with pool.acquire() as conn:
        # 5시간 윈도우
        rows_5h = await conn.fetch("""
            SELECT account_slot,
                   COUNT(*) as calls,
                   COALESCE(SUM(input_tokens), 0) as total_input,
                   COALESCE(SUM(output_tokens), 0) as total_output,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tokens,
                   COALESCE(SUM(cost_usd), 0) as total_cost
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NULL
            GROUP BY account_slot
            ORDER BY account_slot
        """)

        # 1주일 윈도우
        rows_1w = await conn.fetch("""
            SELECT account_slot,
                   COUNT(*) as calls,
                   COALESCE(SUM(input_tokens), 0) as total_input,
                   COALESCE(SUM(output_tokens), 0) as total_output,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tokens,
                   COALESCE(SUM(cost_usd), 0) as total_cost
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '7 days'
              AND error_code IS NULL
            GROUP BY account_slot
            ORDER BY account_slot
        """)

        # 모델별 5시간 사용량
        rows_model = await conn.fetch("""
            SELECT model, account_slot,
                   COUNT(*) as calls,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tokens
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NULL
            GROUP BY model, account_slot
            ORDER BY total_tokens DESC
        """)

        # 최신 rate-limit 상태 (계정별 마지막 기록)
        rows_latest_rl = await conn.fetch("""
            SELECT DISTINCT ON (account_slot)
                   account_slot, token_prefix, model,
                   rl_requests_limit, rl_requests_remaining, rl_requests_reset,
                   rl_tokens_limit, rl_tokens_remaining, rl_tokens_reset,
                   rl_input_tokens_limit, rl_input_tokens_remaining, rl_input_tokens_reset,
                   rl_output_tokens_limit, rl_output_tokens_remaining, rl_output_tokens_reset,
                   created_at
            FROM oauth_usage_log
            WHERE rl_requests_remaining IS NOT NULL
            ORDER BY account_slot, created_at DESC
        """)

        # 시간대별 사용 추이 (최근 5시간, 30분 단위)
        rows_hourly = await conn.fetch("""
            SELECT date_trunc('hour', created_at) +
                   INTERVAL '30 min' * FLOOR(EXTRACT(MINUTE FROM created_at) / 30) as time_bucket,
                   account_slot,
                   COUNT(*) as calls,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tokens
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NULL
            GROUP BY time_bucket, account_slot
            ORDER BY time_bucket DESC
        """)

        # 에러 카운트 (최근 5시간)
        rows_errors = await conn.fetch("""
            SELECT account_slot, error_code, COUNT(*) as cnt
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NOT NULL
            GROUP BY account_slot, error_code
            ORDER BY cnt DESC
        """)

        latest_unified_stats = await conn.fetchrow("""
            SELECT unified_5h_status, unified_5h_utilization,
                   unified_5h_reset, unified_7d_status,
                   unified_7d_utilization, unified_7d_reset
            FROM oauth_usage_log
            WHERE unified_5h_utilization IS NOT NULL
            ORDER BY id DESC LIMIT 1
        """)

    def _row_to_dict(r):
        d = dict(r)
        for k, v in d.items():
            if isinstance(v, datetime):
                d[k] = v.astimezone(KST).isoformat()
            elif hasattr(v, '__float__'):
                d[k] = float(v)
        return d

    token_labels = get_token_labels()

    # Claude Max utilization — 실제 API 우선, 폴백으로 DB 추정
    import os as _os
    plan_limit_5h = int(_os.getenv("CLAUDE_MAX_5H_TOKEN_LIMIT", "5000000"))
    plan_limit_1w = int(_os.getenv("CLAUDE_MAX_1W_TOKEN_LIMIT", "50000000"))
    tok_5h = sum(int(r.get("total_tokens", 0)) for r in rows_5h)
    tok_1w = sum(int(r.get("total_tokens", 0)) for r in rows_1w)
    db_pct_5h = round(min(tok_5h / plan_limit_5h, 1.0) * 100, 1) if plan_limit_5h else 0
    db_pct_1w = round(min(tok_1w / plan_limit_1w, 1.0) * 100, 1) if plan_limit_1w else 0

    # 1순위: claude.ai API (실시간), 2순위: anthropic_header, 3순위: DB 추정
    try:
        real_usage = await fetch_claude_ai_usage()
    except Exception as _e:
        logger.warning("fetch_claude_ai_usage failed in stats: %s", str(_e)[:100])
        real_usage = None

    if real_usage:
        u5 = real_usage["five_hour"]["utilization"]
        u7 = real_usage["seven_day"]["utilization"]
        used_pct_5h = round(u5 * 100, 1) if u5 <= 1.0 else round(u5, 1)
        used_pct_1w = round(u7 * 100, 1) if u7 <= 1.0 else round(u7, 1)
        resets_at_5h = real_usage["five_hour"].get("resets_at")
        resets_at_1w = real_usage["seven_day"].get("resets_at")
        usage_source = "claude_ai_api"
    elif latest_unified_stats and latest_unified_stats["unified_5h_utilization"] is not None:
        used_pct_5h = round(latest_unified_stats["unified_5h_utilization"] * 100, 1)
        used_pct_1w = round((latest_unified_stats["unified_7d_utilization"] or 0) * 100, 1)
        resets_at_5h = latest_unified_stats["unified_5h_reset"].astimezone(KST).isoformat() if latest_unified_stats["unified_5h_reset"] else None
        resets_at_1w = latest_unified_stats["unified_7d_reset"].astimezone(KST).isoformat() if latest_unified_stats["unified_7d_reset"] else None
        usage_source = "anthropic_header"
    else:
        used_pct_5h = db_pct_5h
        used_pct_1w = db_pct_1w
        resets_at_5h = None
        resets_at_1w = None
        usage_source = "db_estimate"

    # 계정별 쿼터 — 기존 단수 claude_max 는 호환을 위해 유지하고 배열을 추가한다.
    try:
        claude_slots = await get_slot_usage_all()
    except Exception as _slot_err:
        logger.warning("claude_slots build failed: %s", str(_slot_err)[:160])
        claude_slots = []

    return {
        "token_labels": token_labels,
        "claude_slots": claude_slots,
        "window_5h": [_row_to_dict(r) for r in rows_5h],
        "window_1w": [_row_to_dict(r) for r in rows_1w],
        "by_model_5h": [_row_to_dict(r) for r in rows_model],
        "latest_ratelimit": [_row_to_dict(r) for r in rows_latest_rl],
        "hourly_trend": [_row_to_dict(r) for r in rows_hourly],
        "errors_5h": [_row_to_dict(r) for r in rows_errors],
        "claude_max": {
            "plan_type": _os.getenv("CLAUDE_MAX_PLAN_TYPE", "max_20x"),
            "source": usage_source,
            "primary": {
                "used_percent": used_pct_5h,
                "window_minutes": 300,
                "total_tokens": tok_5h,
                "resets_at": resets_at_5h,
            },
            "secondary": {
                "used_percent": used_pct_1w,
                "window_minutes": 10080,
                "total_tokens": tok_1w,
                "resets_at": resets_at_1w,
            },
            "plan_limits": {"token_5h": plan_limit_5h, "token_1w": plan_limit_1w},
        },
        "generated_at": datetime.now(KST).isoformat(),
    }


async def get_claude_max_usage() -> Dict[str, Any]:
    """Claude Max 5h/1w 사용량 — Codex 호환 포맷.

    내부 oauth_usage_log 기반 실측 + unified_5h/7d 컬럼 활용.
    DB 스냅샷 우선 + 백그라운드 폴러 lazy-start.
    """
    import os
    # 폴러가 안돌고 있으면 자동 시작 (hot-reload 호환)
    ensure_claude_max_poller_running()
    pool = get_pool()
    now = datetime.now(timezone.utc)
    now_kst = now.astimezone(KST)

    async with pool.acquire() as conn:
        row_5h = await conn.fetchrow("""
            SELECT COUNT(*) as calls,
                   COALESCE(SUM(input_tokens), 0) as input_tok,
                   COALESCE(SUM(output_tokens), 0) as output_tok,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tok,
                   COALESCE(SUM(cost_usd), 0) as cost
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NULL
        """)
        row_1w = await conn.fetchrow("""
            SELECT COUNT(*) as calls,
                   COALESCE(SUM(input_tokens), 0) as input_tok,
                   COALESCE(SUM(output_tokens), 0) as output_tok,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tok,
                   COALESCE(SUM(cost_usd), 0) as cost
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '7 days'
              AND error_code IS NULL
        """)
        latest_unified = await conn.fetchrow("""
            SELECT unified_5h_status, unified_5h_utilization,
                   unified_5h_reset, unified_7d_status,
                   unified_7d_utilization, unified_7d_reset
            FROM oauth_usage_log
            WHERE unified_5h_utilization IS NOT NULL
            ORDER BY id DESC LIMIT 1
        """)
        by_model = await conn.fetch("""
            SELECT model, COUNT(*) as calls,
                   COALESCE(SUM(input_tokens + output_tokens), 0) as total_tok
            FROM oauth_usage_log
            WHERE created_at >= NOW() - INTERVAL '5 hours'
              AND error_code IS NULL
            GROUP BY model ORDER BY total_tok DESC LIMIT 10
        """)

    plan_limit_5h = int(os.getenv("CLAUDE_MAX_5H_TOKEN_LIMIT", "5000000"))
    plan_limit_1w = int(os.getenv("CLAUDE_MAX_1W_TOKEN_LIMIT", "50000000"))

    tok_5h = int(row_5h["total_tok"])
    tok_1w = int(row_1w["total_tok"])
    db_pct_5h = round(min(tok_5h / plan_limit_5h, 1.0) * 100, 1) if plan_limit_5h else 0
    db_pct_1w = round(min(tok_1w / plan_limit_1w, 1.0) * 100, 1) if plan_limit_1w else 0

    # 1순위: claude.ai API (실시간), 2순위: anthropic_header, 3순위: DB 추정
    try:
        real_usage = await fetch_claude_ai_usage()
    except Exception as _e:
        logger.warning("fetch_claude_ai_usage failed: %s", str(_e)[:100])
        real_usage = None

    if real_usage:
        u5 = real_usage["five_hour"]["utilization"]
        u7 = real_usage["seven_day"]["utilization"]
        used_pct_5h = round(u5 * 100, 1) if u5 <= 1.0 else round(u5, 1)
        used_pct_1w = round(u7 * 100, 1) if u7 <= 1.0 else round(u7, 1)
        resets_at_5h_iso = real_usage["five_hour"].get("resets_at")
        resets_at_1w_iso = real_usage["seven_day"].get("resets_at")
        try:
            r5 = datetime.fromisoformat(resets_at_5h_iso) if resets_at_5h_iso else now + timedelta(hours=5)
            r1w = datetime.fromisoformat(resets_at_1w_iso) if resets_at_1w_iso else now + timedelta(days=7)
        except Exception:
            r5 = now + timedelta(hours=5)
            r1w = now + timedelta(days=7)
        usage_source = "claude_ai_api"
    elif latest_unified and latest_unified["unified_5h_utilization"] is not None:
        used_pct_5h = round(latest_unified["unified_5h_utilization"] * 100, 1)
        used_pct_1w = round((latest_unified["unified_7d_utilization"] or 0) * 100, 1)
        r5_reset = latest_unified["unified_5h_reset"]
        r1w_reset = latest_unified["unified_7d_reset"]
        r5 = r5_reset if r5_reset else now + timedelta(hours=5)
        r1w = r1w_reset if r1w_reset else now + timedelta(days=7)
        resets_at_5h_iso = r5.isoformat()
        resets_at_1w_iso = r1w.isoformat()
        usage_source = "anthropic_header"
    else:
        used_pct_5h = db_pct_5h
        used_pct_1w = db_pct_1w
        r5 = now + timedelta(hours=5)
        r1w = now + timedelta(days=7)
        resets_at_5h_iso = r5.isoformat()
        resets_at_1w_iso = r1w.isoformat()
        usage_source = "db_estimate"

    unified = {}
    if latest_unified:
        try:
            unified = {
                "source": "anthropic_header",
                "status_5h": latest_unified["unified_5h_status"],
                "utilization_5h": latest_unified["unified_5h_utilization"],
                "reset_5h": latest_unified["unified_5h_reset"].astimezone(KST).isoformat() if latest_unified["unified_5h_reset"] else None,
                "status_7d": latest_unified["unified_7d_status"],
                "utilization_7d": latest_unified["unified_7d_utilization"],
                "reset_7d": latest_unified["unified_7d_reset"].astimezone(KST).isoformat() if latest_unified["unified_7d_reset"] else None,
            }
        except Exception:
            pass

    return {
        "ok": True,
        "source": usage_source,
        "plan_type": os.getenv("CLAUDE_MAX_PLAN_TYPE", "max_20x"),
        "limits": [{
            "limit_id": "claude_max",
            "plan_type": os.getenv("CLAUDE_MAX_PLAN_TYPE", "max_20x"),
            "primary": {
                "used_percent": used_pct_5h,
                "window_minutes": 300,
                "resets_at_epoch": int(r5.timestamp()),
                "resets_at_iso": resets_at_5h_iso,
                "resets_in_sec": max(0, int(r5.timestamp() - now.timestamp())),
                "calls": int(row_5h["calls"]),
                "total_tokens": tok_5h,
                "cost_usd": float(row_5h["cost"]),
            },
            "secondary": {
                "used_percent": used_pct_1w,
                "window_minutes": 10080,
                "resets_at_epoch": int(r1w.timestamp()),
                "resets_at_iso": resets_at_1w_iso,
                "resets_in_sec": max(0, int(r1w.timestamp() - now.timestamp())),
                "calls": int(row_1w["calls"]),
                "total_tokens": tok_1w,
                "cost_usd": float(row_1w["cost"]),
            },
        }],
        "by_model_5h": [{"model": r["model"], "calls": int(r["calls"]), "tokens": int(r["total_tok"])} for r in by_model],
        "plan_limits": {"token_5h": plan_limit_5h, "token_1w": plan_limit_1w},
        "last_anthropic_unified": unified or None,
        "fetched_at": now_kst.isoformat(),
    }


async def should_switch_account(current_token: str) -> bool:
    """현재 토큰의 남은 한도가 임계값 이하인지 확인 → True면 전환 권장."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT rl_tokens_remaining, rl_requests_remaining
            FROM oauth_usage_log
            WHERE account_slot = $1
              AND rl_tokens_remaining IS NOT NULL
            ORDER BY created_at DESC
            LIMIT 1
        """, _token_slot(current_token))

    if row is None:
        return False

    tokens_remaining = row["rl_tokens_remaining"]
    requests_remaining = row["rl_requests_remaining"]

    if tokens_remaining is not None and tokens_remaining < 5000:
        return True
    if requests_remaining is not None and requests_remaining < 3:
        return True
    return False


# ── Claude.ai 실시간 사용량 API ──────────────────────────────────────
_CLAUDE_AI_USAGE_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_CLAUDE_AI_USAGE_TTL = 30  # 메모리 캐시 30초


async def get_latest_claude_max_snapshot(max_age_sec: int = 300) -> Optional[Dict[str, Any]]:
    """DB에 저장된 가장 최근 Claude Max 사용량 스냅샷 조회.

    max_age_sec 이내의 스냅샷만 반환 (그보다 오래되면 None).
    """
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT fetched_at, source, plan_type,
                       five_hour_utilization, five_hour_resets_at,
                       seven_day_utilization, seven_day_resets_at, raw_data
                FROM claude_max_usage_snapshot
                WHERE account_slot = $2
                  AND fetched_at >= NOW() - ($1 || ' seconds')::INTERVAL
                ORDER BY fetched_at DESC LIMIT 1
            """, str(max_age_sec), os.getenv("CLAUDE_SESSION_ACCOUNT_SLOT", ""))
        if not row:
            return None
        return {
            "five_hour": {
                "utilization": float(row["five_hour_utilization"]) if row["five_hour_utilization"] is not None else 0.0,
                "resets_at": row["five_hour_resets_at"].isoformat() if row["five_hour_resets_at"] else None,
            },
            "seven_day": {
                "utilization": float(row["seven_day_utilization"]) if row["seven_day_utilization"] is not None else 0.0,
                "resets_at": row["seven_day_resets_at"].isoformat() if row["seven_day_resets_at"] else None,
            },
            "source": "db_snapshot",
            "fetched_at": row["fetched_at"].astimezone(KST).isoformat(),
            "snapshot_age_sec": int((datetime.now(timezone.utc) - row["fetched_at"]).total_seconds()),
        }
    except Exception as e:
        logger.warning("get_latest_claude_max_snapshot failed: %s", str(e)[:120])
        return None


async def _save_claude_max_snapshot(
    data: Dict[str, Any], account_slot: str = "", fetched_at: Optional[datetime] = None,
    raw_data: Optional[Dict[str, Any]] = None,
) -> bool:
    """claude.ai 실측 데이터를 DB에 영속 저장."""
    import os
    import json as _json
    try:
        five = data.get("five_hour") or {}
        seven = data.get("seven_day") or {}
        five_reset = None
        if five.get("resets_at"):
            try:
                five_reset = datetime.fromisoformat(five["resets_at"].replace("Z", "+00:00"))
            except Exception:
                five_reset = None
        seven_reset = None
        if seven.get("resets_at"):
            try:
                seven_reset = datetime.fromisoformat(seven["resets_at"].replace("Z", "+00:00"))
            except Exception:
                seven_reset = None
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO claude_max_usage_snapshot
                    (fetched_at, source, plan_type, five_hour_utilization, five_hour_resets_at,
                     seven_day_utilization, seven_day_resets_at, raw_data, account_slot)
                VALUES ($9, $1, $2, $3, $4, $5, $6, $7::jsonb, $8)
            """,
                "claude_ai_api",
                os.getenv("CLAUDE_MAX_PLAN_TYPE", "max_20x"),
                float(five.get("utilization") or 0),
                five_reset,
                float(seven.get("utilization") or 0),
                seven_reset,
                _json.dumps(raw_data if raw_data is not None else data, default=str),
                account_slot,
                fetched_at or datetime.now(timezone.utc),
            )
        return True
    except Exception as e:
        logger.warning("_save_claude_max_snapshot failed: %s", type(e).__name__)
        return False


async def fetch_claude_ai_usage(prefer_db: bool = True) -> Optional[Dict[str, Any]]:
    """claude.ai/api/organizations/{org_id}/usage 실시간 조회.

    DB 우선 (5분 이내 스냅샷) → 메모리 캐시 (30초) → 외부 API 직접 호출 (실패 시 DB로 폴백).
    조회 성공 시 자동으로 DB에 스냅샷 저장.
    """
    import os
    import time as _t
    import httpx

    now = _t.time()

    # 1) DB 스냅샷 우선 (5분 이내)
    if prefer_db:
        snap = await get_latest_claude_max_snapshot(max_age_sec=int(os.getenv("CLAUDE_MAX_DB_TTL", "60")))
        if snap:
            return snap

    # 2) 메모리 캐시
    cached = _CLAUDE_AI_USAGE_CACHE.get("data")
    if cached and (now - _CLAUDE_AI_USAGE_CACHE["ts"]) < _CLAUDE_AI_USAGE_TTL:
        return cached

    session_key = os.getenv("CLAUDE_SESSION_KEY", "")
    org_id = os.getenv("CLAUDE_ORG_ID", "")
    if not session_key or not org_id:
        try:
            from dotenv import dotenv_values
            for p in ("/app/.env", "/root/aads/aads-server/.env"):
                if os.path.exists(p):
                    env = dotenv_values(p)
                    break
            else:
                env = {}
            session_key = session_key or env.get("CLAUDE_SESSION_KEY", "")
            org_id = org_id or env.get("CLAUDE_ORG_ID", "")
        except Exception:
            pass
    if not session_key or not org_id:
        # 인증 정보 없음 → DB 스냅샷 폴백 (TTL 24h)
        snap = await get_latest_claude_max_snapshot(max_age_sec=86400)
        return snap

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0)) as client:
            resp = await client.get(
                f"https://claude.ai/api/organizations/{org_id}/usage",
                cookies={"sessionKey": session_key, "lastActiveOrg": org_id},
                headers={
                    "accept": "application/json",
                    "anthropic-client-platform": "web",
                    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                },
            )
        if resp.status_code != 200:
            logger.warning("claude_ai_usage_fetch_failed: %d", resp.status_code)
            # 외부 API 실패 → DB 스냅샷 폴백
            snap = await get_latest_claude_max_snapshot(max_age_sec=86400)
            return snap or cached

        data = resp.json()
        five_h = data.get("five_hour") or {}
        seven_d = data.get("seven_day") or {}
        result = {
            **data,
            "five_hour": {
                **five_h,
                "utilization": five_h.get("utilization", 0),
                "resets_at": five_h.get("resets_at"),
            },
            "seven_day": {
                **seven_d,
                "utilization": seven_d.get("utilization", 0),
                "resets_at": seven_d.get("resets_at"),
            },
            "source": "claude_ai_api",
            "fetched_at": datetime.now(KST).isoformat(),
        }
        _CLAUDE_AI_USAGE_CACHE["data"] = result
        _CLAUDE_AI_USAGE_CACHE["ts"] = now
        # DB 영속 저장 (실패해도 호출은 성공으로 처리)
        await _save_claude_max_snapshot(
            result, os.getenv("CLAUDE_SESSION_ACCOUNT_SLOT", ""), raw_data=data,
        )
        return result
    except Exception as e:
        logger.warning("claude_ai_usage_error: %s", str(e)[:120])
        # 예외 발생 → DB 스냅샷 폴백
        snap = await get_latest_claude_max_snapshot(max_age_sec=86400)
        return snap or cached


_ACCOUNT_USAGE_ATTEMPTS: Dict[str, float] = {}
_ACCOUNT_USAGE_LOCK = asyncio.Lock()
_SEVEN_DAY_LIMIT_EVIDENCE = """
                  AND EXISTS (
                      SELECT 1 FROM claude_max_usage_snapshot s
                      WHERE s.source = 'cli_rate_limit_event' AND s.account_slot = $3
                        AND s.fetched_at BETWEEN llm_api_keys.updated_at - INTERVAL '10 minutes'
                                             AND llm_api_keys.updated_at
                        AND s.raw_data->>'status' = 'rejected'
                        AND s.raw_data->>'rateLimitType' = 'seven_day')
                  AND NOT EXISTS (
                      SELECT 1 FROM claude_max_usage_snapshot s
                      WHERE s.source = 'cli_rate_limit_event' AND s.account_slot = $3
                        AND s.fetched_at >= NOW() - INTERVAL '5 hours'
                        AND s.raw_data->>'status' = 'rejected'
                        AND (COALESCE(s.raw_data->>'rateLimitType', '') NOT LIKE 'seven_day%'
                             OR s.five_hour_utilization >= 100))
"""


async def _clear_recovered_oauth_limit(key_name: str, data: Dict[str, Any], fetched_at: datetime, account_slot: str = "") -> bool:
    """Clear only with fresh, complete evidence newer than the last key mutation.

    updated_at is also advanced by mark_key_rate_limited. The atomic UPDATE
    rechecks it after any concurrent 429; unknown timestamps never qualify.
    If five_hour is unreported, stored CLI events must prove a seven_day
    rejection before the limit and no recent five_hour or untyped rejection.
    """
    try:
        age = (datetime.now(timezone.utc) - fetched_at).total_seconds()
        if not 0 <= age <= 1800:
            return False
        five = data.get("five_hour")
        five_reported = isinstance(five, dict) and five.get("utilization") is not None
        if not five_reported and not account_slot:
            return False
        for window in ("five_hour", "seven_day") if five_reported else ("seven_day",):
            value = float(data[window]["utilization"])
            if not 0 <= value < 100:
                return False
        async with get_pool().acquire() as conn:
            query = """
                UPDATE llm_api_keys
                SET rate_limited_until = NULL, updated_at = NOW()
                WHERE key_name = $1 AND provider = 'anthropic' AND is_active = TRUE
                  AND rate_limited_until IS NOT NULL
                  AND updated_at IS NOT NULL AND updated_at < $2
                  AND $2 >= NOW() - INTERVAL '30 minutes' AND $2 <= NOW()
            """
            args = [key_name, fetched_at]
            if not five_reported:
                query += _SEVEN_DAY_LIMIT_EVIDENCE
                args.append(account_slot)
            row = await conn.fetchrow(query + " RETURNING key_name", *args)
        if not row:
            return False
        from app.core.llm_key_provider import invalidate_key_cache
        from app.services.model_registry import invalidate_registry_cache
        invalidate_key_cache(key_name)
        invalidate_registry_cache()
        return True
    except (KeyError, TypeError, ValueError):
        return False
    except Exception as exc:
        logger.warning("oauth_limit_clear_failed type=%s", type(exc).__name__)
        return False


async def collect_account_oauth_usage() -> None:
    """Independent OAuth snapshots; never changes the cookie usage result."""
    import httpx
    from app.core.auth_provider import get_oauth_key_records_async

    async with _ACCOUNT_USAGE_LOCK:
        records = await get_oauth_key_records_async(include_rate_limited=True)
        for record in records:
            slot, key_name = record.get("slot"), record.get("key_name")
            token = record.get("value")
            if not slot or not key_name or not token:
                continue
            now = _time.monotonic()
            if now - _ACCOUNT_USAGE_ATTEMPTS.get(key_name, float("-inf")) < 60:
                continue
            _ACCOUNT_USAGE_ATTEMPTS[key_name] = now
            # Use request start, so a 429 arriving during the request wins too.
            fetched_at = datetime.now(timezone.utc)
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=3.0)) as client:
                    response = await client.get(
                        "https://api.anthropic.com/api/oauth/usage",
                        headers={"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"},
                    )
                if response.status_code != 200:
                    logger.warning("account_usage_fetch_failed slot=%s status=%s", slot, response.status_code)
                    continue
                data = response.json()
                if await _save_claude_max_snapshot(data, str(slot), fetched_at, raw_data=data):
                    await _clear_recovered_oauth_limit(key_name, data, fetched_at, str(slot))
            except Exception as exc:
                logger.warning("account_usage_fetch_failed slot=%s type=%s", slot, type(exc).__name__)


async def claude_max_usage_poller(interval_sec: int = 60) -> None:
    """백그라운드 폴러: 사용자 접속과 무관하게 주기적으로 claude.ai 사용량을 DB에 적재."""
    logger.info("claude_max_usage_poller started (interval=%ds)", interval_sec)
    while True:
        try:
            await collect_account_oauth_usage()
            await fetch_claude_ai_usage(prefer_db=False)
        except Exception as e:
            logger.warning("claude_max_usage_poller iter failed: %s", str(e)[:120])
        await asyncio.sleep(interval_sec)


_CLAUDE_MAX_POLLER_TASK: Optional[asyncio.Task] = None


def ensure_claude_max_poller_running(interval_sec: Optional[int] = None) -> bool:
    """폴러 task가 실행 중이 아니면 시작 (lazy, idempotent).

    /ops/usage-stats 호출 등에서 자동 트리거되어 hot-reload만으로도 활성화.
    """
    global _CLAUDE_MAX_POLLER_TASK
    import os
    try:
        if _CLAUDE_MAX_POLLER_TASK is not None and not _CLAUDE_MAX_POLLER_TASK.done():
            return False
        iv = interval_sec or int(os.getenv("CLAUDE_MAX_POLL_INTERVAL_SEC", "60"))
        loop = asyncio.get_event_loop()
        _CLAUDE_MAX_POLLER_TASK = loop.create_task(claude_max_usage_poller(interval_sec=iv))
        logger.info("claude_max_usage_poller_lazy_started interval=%ds", iv)
        return True
    except Exception as e:
        logger.warning("ensure_claude_max_poller_running failed: %s", str(e)[:120])
        return False


# ─── 슬롯별 주간/5시간 쿼터 스냅샷 (AADS-RELAY-OAUTH-RESILIENCE §7) ──────────
#
# CLI가 매 호출마다 내보내는 rate_limit_event 는 그 호출에 쓰인 계정의 실측값이다.
# 외부 API를 다시 부르지 않고 이것만 받아 적으면 계정별 사용량이 실시간으로 쌓인다.
# (2026-09-12: 이 이벤트를 버리고 있었던 탓에 naver 계정이 한 시간 만에
#  11%→100%로 소진되는 동안 아무도 보지 못했다.)

_SLOT_ALERT_THRESHOLDS = (90, 70)
_SLOT_ALERT_STATE: Dict[str, int] = {}


def _utilization_to_percent(value: Any) -> Optional[float]:
    """CLI는 0~1 비율로 주지만 방어적으로 0~100 입력도 허용한다."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return round(v * 100, 1) if v <= 1.0 else round(v, 1)


async def record_slot_rate_limit(
    slot: str,
    label: str,
    rate_limit_info: Dict[str, Any],
) -> None:
    """CLI rate_limit_event 를 슬롯별 스냅샷으로 저장하고 임계치 경보를 낸다."""
    slot = str(slot or "").strip()
    if not slot:
        return
    windows = (rate_limit_info or {}).get("unifiedWindows") or {}
    five = windows.get("five_hour") or {}
    seven = windows.get("seven_day") or {}
    pct_5h = _utilization_to_percent(five.get("utilization"))
    pct_7d = _utilization_to_percent(seven.get("utilization"))
    if pct_5h is None and pct_7d is None:
        return

    def _reset(window: Dict[str, Any]):
        epoch = window.get("resetsAt")
        if not epoch:
            return None
        try:
            return datetime.fromtimestamp(float(epoch), timezone.utc)
        except (TypeError, ValueError, OSError):
            return None

    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO claude_max_usage_snapshot
                    (source, account_slot, account_label, plan_type,
                     five_hour_utilization, five_hour_resets_at,
                     seven_day_utilization, seven_day_resets_at, raw_data)
                VALUES ('cli_rate_limit_event', $1, $2, NULL, $3, $4, $5, $6, $7::jsonb)
                """,
                slot, label or "", pct_5h, _reset(five), pct_7d, _reset(seven),
                json.dumps(rate_limit_info, ensure_ascii=False),
            )
    except Exception as e:
        logger.warning("record_slot_rate_limit failed slot=%s: %s", slot, str(e)[:160])
        return

    await _maybe_alert_slot_quota(slot, label, pct_7d, seven, rate_limit_info)
    await prune_usage_snapshots()


async def _maybe_alert_slot_quota(
    slot: str,
    label: str,
    pct_7d: Optional[float],
    seven: Dict[str, Any],
    rate_limit_info: Dict[str, Any],
) -> None:
    """주간 사용량이 임계치를 넘으면 경보. 같은 단계는 한 번만 울린다."""
    if pct_7d is None:
        return
    crossed = next((t for t in _SLOT_ALERT_THRESHOLDS if pct_7d >= t), 0)
    previous = _SLOT_ALERT_STATE.get(slot, 0)
    if crossed <= previous:
        # 소진 후 리셋되어 임계치 아래로 내려오면 다시 울릴 수 있게 초기화
        if crossed == 0:
            _SLOT_ALERT_STATE[slot] = 0
        return
    _SLOT_ALERT_STATE[slot] = crossed

    resets_at = seven.get("resetsAt")
    when = "-"
    if resets_at:
        try:
            when = datetime.fromtimestamp(float(resets_at), KST).strftime("%m-%d %H:%M KST")
        except (TypeError, ValueError, OSError):
            when = "-"
    rejected = str((rate_limit_info or {}).get("status", "")).lower() == "rejected"
    severity = "CRITICAL" if (crossed >= 90 or rejected) else "WARNING"
    try:
        from app.services.alert_manager import Alert, get_alert_manager

        await get_alert_manager().send_alert(Alert(
            severity=severity,
            category="claude_quota",
            title=f"Claude 주간 쿼터 {pct_7d:.0f}% — slot{slot} {label or ''}".strip(),
            message=(
                f"slot{slot} ({label or 'unknown'}) 주간 사용량 {pct_7d:.1f}% "
                f"(임계 {crossed}%). 리셋 {when}."
                + (" 현재 요청이 거부되고 있습니다." if rejected else "")
            ),
            extra={"slot": slot, "label": label, "seven_day_percent": pct_7d,
                   "threshold": crossed, "resets_at": when, "rejected": rejected},
        ))
    except Exception as e:
        logger.warning("slot quota alert failed slot=%s: %s", slot, str(e)[:160])


def _effective_usage_window(
    utilization: Any,
    resets_at: datetime | None,
    window_minutes: int,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a display/routing-safe view of a usage window.

    Claude CLI only emits a new ``rate_limit_event`` while it is making a
    request.  When an exhausted account sits idle across its reset boundary,
    the newest DB row therefore still says 100% even though the new window is
    fully available.  Keep the historical row intact, but expire its value at
    the provider-supplied reset time for every live consumer.

    ``last_reset_at`` preserves the evidence behind the normalization while
    ``resets_at`` is cleared so the UI does not present an already elapsed time
    as the *next* reset.  A later CLI event replaces the estimate with a fresh
    measured window.
    """
    used_percent = float(utilization) if utilization is not None else None
    effective_now = now or datetime.now(timezone.utc)
    reset_elapsed = bool(resets_at and resets_at <= effective_now)
    if reset_elapsed:
        return {
            "used_percent": 0.0,
            "window_minutes": window_minutes,
            "resets_at": None,
            "last_reset_at": resets_at.isoformat(),
            "reset_elapsed": True,
            "estimated_after_reset": True,
        }
    return {
        "used_percent": used_percent,
        "window_minutes": window_minutes,
        "resets_at": resets_at.isoformat() if resets_at else None,
        "last_reset_at": None,
        "reset_elapsed": False,
        "estimated_after_reset": False,
    }


async def get_slot_usage_all() -> List[Dict[str, Any]]:
    """슬롯별 최신 쿼터 스냅샷. UsageBar 가 계정 수만큼 렌더하는 데 쓴다."""
    try:
        from app.core.auth_provider import get_oauth_key_records_async
        records = await get_oauth_key_records_async(include_rate_limited=True)
    except Exception:
        records = []

    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (account_slot)
                       account_slot, account_label, source, fetched_at,
                       five_hour_utilization, five_hour_resets_at,
                       seven_day_utilization, seven_day_resets_at
                FROM claude_max_usage_snapshot
                WHERE account_slot <> ''
                ORDER BY account_slot, fetched_at DESC
                """
            )
    except Exception as e:
        logger.warning("get_slot_usage_all failed: %s", str(e)[:160])
        rows = []

    by_slot = {r["account_slot"]: r for r in rows}
    now = datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    known = [(str(r.get("slot", "")), r.get("label", "")) for r in records if r.get("slot")]
    for slot in sorted({s for s, _ in known} | set(by_slot)):
        label = next((lb for s, lb in known if s == slot), "")
        row = by_slot.get(slot)
        entry: Dict[str, Any] = {
            "slot": slot,
            "label": label or (row["account_label"] if row else ""),
            # 최후 수단 슬롯은 화면에서 구분되어야 한다. 남의 계정 한도를
            # 쓰는 것이므로 눌러서 1순위로 올리는 일이 없어야 하고, 대표님이
            # 그 막대를 볼 때 "이건 우리 것이 아니다" 를 바로 알아야 한다.
            "last_resort": slot in _LAST_RESORT_SLOTS,
            # 최후 수단 슬롯은 대표님이 켠 동안에만 쓰인다. 화면이 스위치를
            # 그리려면 지금 상태를 알아야 한다.
            "enabled": True,
            "source": row["source"] if row else "none",
            "sampled_at": row["fetched_at"].isoformat() if row else None,
            "primary": {"used_percent": None, "window_minutes": 300, "resets_at": None},
            "secondary": {"used_percent": None, "window_minutes": 10080, "resets_at": None},
        }
        if row:
            entry["primary"] = _effective_usage_window(
                row["five_hour_utilization"], row["five_hour_resets_at"], 300, now=now,
            )
            entry["secondary"] = _effective_usage_window(
                row["seven_day_utilization"], row["seven_day_resets_at"], 10080, now=now,
            )
        # 토큰이 살아 있나. 자동 갱신이 안 되는 슬롯은 이것이 유일한 신호다.
        try:
            from app.services.slot_token_health import snapshot as _token_snapshot

            health = _token_snapshot().get(slot) or {}
            if health:
                entry["token_alive"] = bool(health.get("alive"))
                entry["token_checked_at"] = health.get("checked_at")
                entry["token_status"] = health.get("status")
        except Exception:
            pass

        if entry["last_resort"]:
            from app.services.slot_gate import state as _gate_state

            gate = await _gate_state(slot)
            entry["enabled"] = bool(gate.get("enabled"))
            entry["gate_changed_at"] = gate.get("changed_at")
            entry["gate_changed_by"] = gate.get("changed_by")
        out.append(entry)
    return out


# ─── 스냅샷 보존 정책 ────────────────────────────────────────────────────────
#
# claude_max_usage_snapshot 은 폴러가 계속 적재하는데 정리 주체가 없어
# 2026-09-12 기준 518,915행 / 238MB 까지 자랐다. rate_limit_event 적재가
# 더해지므로 상한을 둔다. 시간당 한 번, 배치 삭제로 잠금 시간을 짧게 유지한다.

_SNAPSHOT_RETENTION_DAYS = int(os.getenv("CLAUDE_MAX_SNAPSHOT_RETENTION_DAYS", "30"))
_SNAPSHOT_PRUNE_BATCH = int(os.getenv("CLAUDE_MAX_SNAPSHOT_PRUNE_BATCH", "20000"))
_SNAPSHOT_PRUNE_INTERVAL_SEC = 3600
_snapshot_last_prune = 0.0


async def prune_usage_snapshots(force: bool = False) -> int:
    """보존 기간이 지난 스냅샷을 배치로 삭제. 삭제 행 수를 반환한다."""
    global _snapshot_last_prune
    now = _time.time()
    if not force and (now - _snapshot_last_prune) < _SNAPSHOT_PRUNE_INTERVAL_SEC:
        return 0
    _snapshot_last_prune = now
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            # execute()는 "DELETE <n>" 상태 문자열을 돌려준다. fetchval은 RETURNING의
            # 첫 행만 주므로 삭제 건수 집계에 쓸 수 없다.
            status = await conn.execute(
                """
                WITH doomed AS (
                    SELECT id FROM claude_max_usage_snapshot
                    WHERE fetched_at < NOW() - ($1 || ' days')::interval
                    ORDER BY id
                    LIMIT $2
                )
                DELETE FROM claude_max_usage_snapshot s
                USING doomed d WHERE s.id = d.id
                """,
                str(_SNAPSHOT_RETENTION_DAYS), _SNAPSHOT_PRUNE_BATCH,
            )
            deleted = status.rsplit(" ", 1)[-1] if status else 0
    except Exception as e:
        logger.warning("prune_usage_snapshots failed: %s", str(e)[:160])
        return 0
    try:
        count = int(deleted or 0)
    except (TypeError, ValueError):
        count = 0
    if count:
        logger.info("usage_snapshot_pruned rows=%d retention_days=%d",
                    count, _SNAPSHOT_RETENTION_DAYS)
    return count


async def get_exhausted_slots() -> Dict[str, str]:
    """주간 한도를 다 쓴 슬롯 → 리셋 시각(ISO). 사전 슬롯 선택에 쓴다.

    DB의 rate_limited_until 은 429마다 300초로 덮이고 복구 잡이 1분 뒤 지워
    신호로 쓰기 어렵다. CLI가 준 실측 주간 사용률을 대신 본다.
    """
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (account_slot)
                       account_slot, seven_day_utilization, seven_day_resets_at
                FROM claude_max_usage_snapshot
                WHERE account_slot <> ''
                ORDER BY account_slot, fetched_at DESC
                """
            )
    except Exception as e:
        logger.warning("get_exhausted_slots failed: %s", str(e)[:160])
        return {}

    now = datetime.now(timezone.utc)
    blocked: Dict[str, str] = {}
    for r in rows:
        util = r["seven_day_utilization"]
        resets = r["seven_day_resets_at"]
        if util is None or float(util) < 100.0:
            continue
        # 리셋 시각이 지났으면 더 이상 막힌 것으로 보지 않는다.
        if resets and resets <= now:
            continue
        blocked[r["account_slot"]] = resets.isoformat() if resets else ""
    return blocked
