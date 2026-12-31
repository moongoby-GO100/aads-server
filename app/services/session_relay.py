"""세션 간 협업 — 담당끼리 묻고 답한다.

2026-09-14. 담당 다섯을 세워도 서로 물어볼 방법이 없었다. 파동엔진이
"진입을 당기자" 할 때 실매매엔진의 슬리피지 의견을 받을 길이 없으면
한 담당의 개선이 다른 담당의 지표를 깎는 것을 아무도 못 잡는다.

**세션에 메시지를 넣고 답을 받는 경로는 이미 돈다** — 파이프라인 러너가
쓰는 길이다(7일 501건 주입 → 483건 응답, 96%). 여기서는 그 경로를 도구로
노출하고, **답이 물어본 쪽으로 돌아오게** 한다.

## 왜 비동기인가

오늘 실측한 응답 시간이 2분~61분이다. 물어본 쪽이 기다리면 먼저 죽는다 —
`llm_first_response_timeout` 이 정확히 그 증상이었다. 영수증만 주고
답은 나중에 새 메시지로 넣는다.

## 루프를 막지 못하면 만들면 안 된다

A→B→A→B 가 끝없이 돌 수 있다. 사람이 안 보는 사이 수백 번이다. 오늘
resume 자동 재시도가 시간당 1,256회까지 간 것이 같은 종류의 사고다.

세 겹으로 막는다 — 홉 수, 같은 쌍 중복, 자기 자신.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
import os
import re
import unicodedata
import uuid
from typing import Any, Dict, Optional

import structlog

logger = structlog.get_logger(__name__)

MAX_HOP = int(os.getenv("SESSION_RELAY_MAX_HOP", "30"))
CONTEXT_LIMIT = int(os.getenv("SESSION_RELAY_CONTEXT_CHARS", "4000"))
QUESTION_LIMIT = int(os.getenv("SESSION_RELAY_QUESTION_CHARS", "8000"))
ANSWER_LIMIT = int(os.getenv("SESSION_RELAY_ANSWER_CHARS", "6000"))

# 물어본 쪽이 응답 중이면 기다린다. 진행 중인 응답에 새 user 메시지가 들어가면
# 그 응답이 통째로 버려진다.
_DELIVER_WAIT_TRIES = int(os.getenv("SESSION_RELAY_DELIVER_WAIT_TRIES", "20"))
_DELIVER_WAIT_SEC = float(os.getenv("SESSION_RELAY_DELIVER_WAIT_SEC", "30"))
_REPLY_DECISION_TIMEOUT_SEC = float(os.getenv("SESSION_RELAY_REPLY_DECISION_TIMEOUT_SEC", "20"))

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# 백그라운드 태스크 참조를 붙든다.
#
# `asyncio.create_task` 결과를 버리면 가비지 컬렉터가 중간에 거둬 간다.
# 2026-09-14 에 `chat_messages.embedding` 이 정확히 그 방식으로 소리 없이
# 실패하고 있었다 — assistant 메시지의 9.6% 만 임베딩돼 있었다.
_running: set[asyncio.Task] = set()
# 질문 실행과 회신 배달을 모두 추적한다. 다른 프로세스의 배달권은 DB에서 확인한다.
_active_relays: set[str] = set()
_recovering_origins: set[str] = set()


_GOAL_MARKER = re.compile(r"\bGOAL_ID:\s*([^\s,;]*)", re.IGNORECASE)
_CEO_WORKSPACE = """(w.name = '[CEO] 통합지시' OR
    (upper(btrim(w.project_key)) = 'CEO' AND btrim(w.display_name) = '[CEO] 통합지시'))"""


def _goal_error(error: str, goal_id: str | None) -> dict[str, Any]:
    return {
        "sent": False, "error": error, "goal_id": goal_id, "correction_required": True,
        "message": "발신자에게 목표 ID와 발신·수신 세션의 목표 소속을 확인하고 정정해 달라고 요청하세요.",
    }


def _explicit_goal(question: str, context: str, goal_id: str | None) -> str | None | dict[str, Any]:
    values = [] if goal_id is None else [str(goal_id).strip()]
    for text in (question, context):
        values.extend(_GOAL_MARKER.findall(text or ""))
    if not values:
        return None
    if len({value.lower() for value in values}) > 1:
        return _goal_error("goal_id_conflict", values[0])
    if not _UUID_RE.fullmatch(values[0]):
        return _goal_error("invalid_goal_id", values[0])
    return values[0].lower()


async def _relay_goal(origin_session_id: str, target_session_id: str, question: str = "",
                      context: str = "", goal_id: str | None = None, *,
                      conn: Any = None) -> str | None | dict[str, Any]:
    """명시한 목표만 검증한다. 공통 연결은 질문의 목표를 추론하는 근거가 아니다."""
    from app.core.db_pool import get_pool

    explicit = _explicit_goal(question, context, goal_id)
    if not isinstance(explicit, str):
        return explicit
    row = await (conn or get_pool()).fetchrow(
        f"""
        SELECT g.tenant_id::text AS goal_tenant, o.tenant_id::text AS origin_tenant,
               t.tenant_id::text AS target_tenant, {_CEO_WORKSPACE} AS origin_ceo,
               (g.owner_session_id = o.id OR EXISTS (
                   SELECT 1 FROM goal_task_links l
                    WHERE l.goal_id = g.id AND l.task_type = 'chat_session'
                      AND l.link_state = 'active' AND l.task_id = o.id::text
               )) AS origin_linked,
               (g.owner_session_id = t.id OR EXISTS (
                   SELECT 1 FROM goal_task_links l
                    WHERE l.goal_id = g.id AND l.task_type = 'chat_session'
                      AND l.link_state = 'active' AND l.task_id = t.id::text
               )) AS target_linked
          FROM goals g
          LEFT JOIN chat_sessions o ON o.id = $2::uuid
          LEFT JOIN chat_sessions t ON t.id = $3::uuid
          LEFT JOIN chat_workspaces w ON w.id = o.workspace_id AND w.tenant_id = o.tenant_id
         WHERE g.id = $1::uuid
        """,
        explicit, origin_session_id, target_session_id,
    )
    if not row:
        return _goal_error("goal_not_found", explicit)
    tenant = row["goal_tenant"]
    if not tenant or tenant != row["origin_tenant"] or tenant != row["target_tenant"]:
        return _goal_error("goal_tenant_mismatch", explicit)
    if not row["target_linked"]:
        return _goal_error("goal_target_mismatch", explicit)
    if not (row["origin_linked"] or row["origin_ceo"]):
        return _goal_error("goal_access_denied", explicit)
    return explicit


async def _relay_pause_reason(goal_id: str | None, relay_id: str) -> str:
    if not goal_id:
        return ""
    from app.services.orchestration_limits import goal_paused

    paused, why = await goal_paused(goal_id)
    if paused:
        logger.info("session_relay_goal_paused", goal=goal_id, milestone=None,
                    relay=relay_id, why=why)
        return why or "목표가 일시 정지되었습니다."
    return ""


async def _relay_paused(goal_id: Optional[str], relay_id: str) -> bool:
    return bool(await _relay_pause_reason(goal_id, relay_id))


_CANDIDATE_LIMIT = 10
_CANDIDATE_ACTIVE_DAYS_DEFAULT = 7


def _candidate_active_days() -> int:
    """후보로 인정할 최근 활동 기간(일). `RELAY_CANDIDATE_ACTIVE_DAYS`, 기본 7, 최소 1."""
    try:
        days = int(os.getenv("RELAY_CANDIDATE_ACTIVE_DAYS", str(_CANDIDATE_ACTIVE_DAYS_DEFAULT)))
    except ValueError:
        days = _CANDIDATE_ACTIVE_DAYS_DEFAULT
    return max(1, days)


def _is_recent(ts: Any, days: int) -> bool:
    from datetime import datetime, timedelta, timezone

    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= datetime.now(timezone.utc) - timedelta(days=days)


def _pick(stage: str, target: str, rows: list) -> Optional[Dict[str, Any]]:
    """후보 0건 → None(다음 단계), 1건 → 그 세션, 2건 이상 → 모호 결과.

    2건 이상이면 **고르지 않는다.** 2026-09-30 17:17 같은 워크스페이스에
    role_key='CTO' 세션이 둘(모멘텀 전략가·#119 전략관리자) 있었는데
    `ORDER BY updated_at DESC LIMIT 1` 이 최근에 쓰인 쪽을 골라 지시가
    엉뚱한 세션에 도착했다. 가장 최근 세션이 맞는 담당이라는 보장은 없다.

    2건 이상일 때는 먼저 최근 활동(`updated_at`) 세션만 남긴다 — 한 달 전에 끝난
    세션이 후보에 섞여 되묻기 목록을 흐리고 불필요한 되묻기를 만든다.
    최근 활동이 0건이면 필터를 풀고 전체로 판정하며 `stale_only` 로 표시한다.
    """
    if not rows:
        return None
    if len(rows) == 1:
        return dict(rows[0])
    days = _candidate_active_days()
    recent = [r for r in rows if _is_recent(r.get("updated_at"), days)]
    stale_only = not recent
    cands = rows if stale_only else recent
    if len(cands) == 1:
        return dict(cands[0])
    out: Dict[str, Any] = {
        "ambiguous": True,
        "stage": stage,
        "target": target,
        "candidates": [dict(r) for r in cands],
    }
    if stale_only:
        out["stale_only"] = True
        out["active_days"] = days
    return out


async def _resolve_target(target: str, origin_session_id: str) -> Optional[Dict[str, Any]]:
    """담당 이름 또는 세션 id 로 대상 세션을 찾는다.

    세션 id 를 외우게 하면 아무도 안 쓴다. 역할 키로 부를 수 있어야 한다.
    같은 워크스페이스 안에서만 찾는다 — 프로젝트를 넘어 부르면 맥락이 섞인다.

    반환:
      - None                     못 찾음
      - 세션 dict(id 있음)        정확히 1건
      - {"ambiguous": True, ...} 한 단계에서 2건 이상 — 호출자가 발신 쪽에 되묻는다.
        하위 단계로 내려가지 않는다(다른 세션을 골라 버리는 우회 방지).
    발신 세션 자신은 후보에서 제외한다. UUID 직접 지정은 그대로 그 세션이다.
    후보가 여럿이면 최근 활동(`RELAY_CANDIDATE_ACTIVE_DAYS`) 세션만 남기고, 없으면 전체(`stale_only`).
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    t = (target or "").strip()
    if not t:
        return None

    if _UUID_RE.match(t):
        row = await pool.fetchrow(
            "SELECT id::text, title, role_key, workspace_id::text FROM chat_sessions WHERE id = $1::uuid",
            t,
        )
        return dict(row) if row else None

    # 1) 역할 키 정확히 일치
    rows = await pool.fetch(
        """
        SELECT s.id::text, s.title, s.role_key, s.workspace_id::text, s.updated_at
        FROM chat_sessions s
        WHERE s.role_key = $1
          AND s.id <> $2::uuid
          AND s.workspace_id = (SELECT workspace_id FROM chat_sessions WHERE id = $2::uuid)
        ORDER BY s.updated_at DESC LIMIT $3
        """,
        t, origin_session_id, _CANDIDATE_LIMIT,
    )
    hit = _pick("role_key", t, rows)
    if hit:
        return hit

    # 2) 한글 별칭 — `prompt_assets.role_scope` 에 같이 등록돼 있다.
    #
    #    role_scope = {DataEngineOwner, 데이터엔진담당, DataEngineLead}
    #
    # 프롬프트는 담당을 한글로 부르는데("데이터엔진담당") 세션의 role_key 는
    # 영문이다. 2026-09-14 실측에서 `ask_session(target="데이터엔진담당")` 이
    # 그대로 실패했다 — 주도가 프롬프트에 적힌 이름으로 불렀는데 못 찾는다.
    rows = await pool.fetch(
        """
        SELECT s.id::text, s.title, s.role_key, s.workspace_id::text, s.updated_at
        FROM chat_sessions s
        WHERE s.workspace_id = (SELECT workspace_id FROM chat_sessions WHERE id = $2::uuid)
          AND s.id <> $2::uuid
          AND s.role_key IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM prompt_assets a
              WHERE a.enabled AND a.role_scope @> ARRAY[$1]::text[]
                AND a.role_scope @> ARRAY[s.role_key]::text[]
          )
        ORDER BY s.updated_at DESC LIMIT $3
        """,
        t, origin_session_id, _CANDIDATE_LIMIT,
    )
    hit = _pick("alias", t, rows)
    if hit:
        return hit

    # 3) 세션 제목 — 사람은 "데이터관리자" 처럼 화면에 보이는 이름으로 부른다.
    rows = await pool.fetch(
        """
        SELECT s.id::text, s.title, s.role_key, s.workspace_id::text, s.updated_at
        FROM chat_sessions s
        WHERE s.workspace_id = (SELECT workspace_id FROM chat_sessions WHERE id = $2::uuid)
          AND s.id <> $2::uuid
          AND s.role_key IS NOT NULL
          AND s.title ILIKE '%' || $1 || '%'
        ORDER BY s.updated_at DESC LIMIT $3
        """,
        t, origin_session_id, _CANDIDATE_LIMIT,
    )
    return _pick("title", t, rows)


def _kst(ts: Any) -> str:
    """후보 목록에 보이는 최근 사용 시각 — KST 문자열."""
    from datetime import datetime, timedelta, timezone

    if not isinstance(ts, datetime):
        return "-"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")


def _ambiguous_response(amb: Dict[str, Any]) -> Dict[str, Any]:
    """모호한 대상 → 릴레이를 만들지 않고 발신 세션에 되묻는 응답."""
    cands = amb.get("candidates") or []
    roles = sorted({c.get("role_key") for c in cands if c.get("role_key")})
    label = roles[0] if len(roles) == 1 else str(amb.get("target") or "")
    lines = [
        f"- {c.get('title') or '(제목 없음)'} · id={c['id']} · 최근 사용 {_kst(c.get('updated_at'))}"
        for c in cands
    ]
    stale_note = (
        f"최근 {amb.get('active_days') or _candidate_active_days()}일 내 활동이 없습니다. "
        if amb.get("stale_only") else ""
    )
    return {
        "sent": False,
        "error": "ambiguous_target",
        "status": "ambiguous_target",
        "target": amb.get("target"),
        "candidates": [
            {"id": c["id"], "title": c.get("title"), "role_key": c.get("role_key"),
             "updated_at": _kst(c.get("updated_at"))}
            for c in cands
        ],
        "message": f"같은 역할({label}) 세션이 {len(cands)}개 있습니다. "
                   + stale_note +
                   "세션 id 로 다시 지정해 주세요. 지시는 아직 아무에게도 전달되지 않았습니다.\n"
                   + "\n".join(lines),
        **({"stale_only": True} if amb.get("stale_only") else {}),
    }


async def _target_is_busy(target_session_id: str, *, strict: bool = False) -> bool:
    """대상이 이미 응답을 만들고 있으면 끼어들지 않는다.

    진행 중인 작업에 끼어들면 그 작업이 깨진다. 오늘 세션 5090a247 에서
    `stale_superseded_by_newer_user_message` 로 54,301자짜리 진행 중
    응답이 버려지는 것을 봤다.
    """
    from app.core.db_pool import get_pool

    try:
        n = await get_pool().fetchval(
            "SELECT count(*) FROM chat_turn_executions "
            "WHERE session_id = $1::uuid AND status IN ('running','retrying')",
            target_session_id,
        )
        return bool(n)
    except Exception:
        if strict:
            raise
        return False


@asynccontextmanager
async def _pair_guard(pool: Any, origin: str, target: str, *, conn: Any = None):
    """등록과 배달을 같은 무방향 쌍의 DB 트랜잭션으로 직렬화한다."""
    key = ":".join(sorted((origin, target)))
    async with AsyncExitStack() as stack:
        if conn is None:
            conn = await stack.enter_async_context(pool.acquire())
            await stack.enter_async_context(conn.transaction())
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)
        # 긴급 소비는 이미 행 잠금을 잡았다. 쌍 잠금을 먼저 잡은 배달기와 서로 기다리지 않는다.
        elif not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", key):
            conn = None
        yield conn


_PAIR_QUEUE_LIMIT = 5
# 고아 회수는 6시간 초과 pending 을 건드리지 않는다. 오래된 잔존 행이 새
# 질문과 배달을 영구히 막지 않도록 등록과 drainer 모두 기존 2시간 창을 쓴다.
_PAIR_RECENT_SQL = "created_at > now() - interval '2 hours'"
_PAIR_SQL = """((origin_session_id=$1::uuid AND target_session_id=$2::uuid)
             OR (origin_session_id=$2::uuid AND target_session_id=$1::uuid))"""
_PENDING_QUESTION_SQL = f"status='pending' AND pending_reply IS NULL AND {_PAIR_RECENT_SQL}"
_GOAL_RUNNING_SQL = """NOT EXISTS (SELECT 1 FROM goals g WHERE g.id = session_relay.goal_id
                                   AND g.paused_at IS NOT NULL)"""
_READY_QUESTION_SQL = f"status='queued' AND {_GOAL_RUNNING_SQL}"


async def _pair_delivery_blocked(conn: Any, origin: str, target: str, relay_id: str) -> bool:
    """양방향 pending과 같은 방향의 선행 질문을 배달기와 동일하게 보호한다."""
    return bool(await conn.fetchval(
        f"""SELECT count(*) FROM session_relay
             WHERE ({_PENDING_QUESTION_SQL} AND {_PAIR_SQL})
                OR ({_READY_QUESTION_SQL} AND origin_session_id=$1::uuid
                    AND target_session_id=$2::uuid
                    AND (created_at, id) < (SELECT created_at, id FROM session_relay
                                             WHERE id=$3::uuid))""",
        origin, target, relay_id,
    ))


async def _pair_in_flight(origin: str, target: str, conn: Any = None) -> bool:
    from app.core.db_pool import get_pool

    db = conn if conn is not None else get_pool()
    # 답을 선점한 뒤에는 발신 세션으로의 회신만 남는다. 유효한 대기 질문은
    # 2시간이 지나도 만료 전까지 새 지시보다 먼저 배달한다.
    return bool(await db.fetchval(
        f"""SELECT count(*) FROM session_relay WHERE {_PAIR_SQL}
              AND (({_PENDING_QUESTION_SQL}) OR
                   ({_READY_QUESTION_SQL} AND created_at > now() - ($3::int * interval '1 hour')))""",
        origin, target, _RELAY_QUEUE_MAX_AGE_HOURS,
    ))


# 질문·회신 끝에 붙이는 표식. 이 턴이 어느 relay 줄기에서 왔는지 DB 에서 되짚는 열쇠다.
_RELAY_TAG_RE = re.compile(r"\(relay_id=([0-9a-fA-F-]{36})\)")
# 표식이 없는 옛 형식(배포 전 이미 들어간 메시지)이 relay 메시지처럼 보이는지 판별한다.
_RELAY_QUESTION_HEAD_RE = re.compile(r"^\s*\[[^\]\n]*에게 — .*\([0-9a-f]{8}\)의 질문\]")
_RELAY_REPLY_HEAD_RE = re.compile(r"^\s*📨 \*\*.*의 답이 도착했습니다\*\*")
# 판별 불가일 때 보수 경로가 보는 진행 중 relay 의 최대 나이(분).
_HOP_FALLBACK_MIN = max(1, int(os.getenv("SESSION_RELAY_HOP_FALLBACK_MIN", "90")))


def _relay_tag(relay_id: str) -> str:
    return f"\n\n(relay_id={relay_id})" if relay_id else ""


def _relay_id_from(content: str) -> Optional[str]:
    """메시지 안의 마지막 relay 표식. 답 본문이 표식을 인용해도 꼬리의 것이 우리 것이다."""
    found = _RELAY_TAG_RE.findall(content or "")
    return found[-1].lower() if found else None


def _looks_like_relay(content: str) -> bool:
    return bool(_RELAY_QUESTION_HEAD_RE.match(content or "") or _RELAY_REPLY_HEAD_RE.match(content or ""))


async def _turn_trigger_content(pool: Any, session_id: str) -> Optional[str]:
    """이 세션이 지금 처리 중인 턴을 촉발한 user 메시지 본문.

    진행 중(running/retrying) 실행의 user_message 를 먼저 본다. 실행 행이 없으면
    가장 최근 user 메시지로 대신한다.
    """
    content = await pool.fetchval(
        "SELECT m.content FROM chat_turn_executions te "
        "JOIN chat_messages m ON m.id = te.user_message_id "
        "WHERE te.session_id = $1::uuid AND te.status IN ('running','retrying') "
        "ORDER BY te.created_at DESC LIMIT 1",
        session_id,
    )
    if content is not None:
        return str(content)
    content = await pool.fetchval(
        "SELECT content FROM chat_messages "
        "WHERE session_id = $1::uuid AND role = 'user' "
        "ORDER BY created_at DESC LIMIT 1",
        session_id,
    )
    return None if content is None else str(content)


async def _conservative_hop(pool: Any, session_id: str, reason: str) -> tuple[int, str]:
    """판별 불가일 때: 최근 진행 중(pending) relay 의 최대 hop.

    이 세션이 대상(질문에 답하는 중)이거나 발신자(회신을 받는 중)인 pending relay 를
    본다. 판별을 못 했다고 0 으로 열어 주면 relay 줄기 안에서 hop 제한이 풀려 루프가
    생길 수 있다. 반대로 6시간 max 처럼 오래된 이력까지 보면 직접 지시한 협의가 막힌다
    (2026-10-02). 그래서 `_HOP_FALLBACK_MIN` 분 안의 pending 만 본다 — 발신자 쪽이 방금
    보낸 질문까지 잡혀 과하게 막을 수 있으나, 이 경로는 판별 실패 때만 타므로 감수한다.
    """
    try:
        h = await pool.fetchval(
            "SELECT max(hop) FROM session_relay "
            "WHERE status = 'pending' AND hop > 0 "
            "AND created_at > now() - ($2::int * interval '1 minute') "
            "AND (target_session_id = $1::uuid OR origin_session_id = $1::uuid)",
            session_id, _HOP_FALLBACK_MIN,
        )
    except Exception as exc:
        return 0, f"{reason}+fallback_error:{type(exc).__name__}"
    h = int(h or 0)
    if h:
        return h, f"{reason}:fallback_pending_relay_hop{h}"
    return 0, f"{reason}:no_pending_relay"


async def _hop_basis(origin_session_id: str) -> tuple[int, str]:
    """턴을 시작한 질문과 같은 실행에 추가된 질문 중 더 깊은 줄기를 따른다."""
    from app.core.db_pool import get_pool

    pool = get_pool()
    hop, basis = await _trigger_hop_basis(pool, origin_session_id)
    if hop >= MAX_HOP:
        return hop, basis
    try:
        applied = await pool.fetchval(
            """SELECT max(r.hop) FROM chat_turn_executions te
               JOIN session_relay r ON r.target_execution_id = te.id
                                    AND r.target_session_id = te.session_id
               WHERE te.id = (SELECT id FROM chat_turn_executions
                               WHERE session_id=$1::uuid AND status IN ('running','retrying')
                               ORDER BY created_at DESC LIMIT 1)""",
            origin_session_id,
        )
    except Exception as exc:
        fallback = await _conservative_hop(pool, origin_session_id, f"lookup_error:{type(exc).__name__}")
        return fallback if fallback[0] > hop else (hop, basis)
    if isinstance(applied, int) and applied > hop:
        return applied, f"relay_execution:hop{applied}"
    return hop, basis


async def _trigger_hop_basis(pool: Any, origin_session_id: str) -> tuple[int, str]:
    """지금 이 세션이 답하는 질문 줄기의 hop 과 그 판별 기준.

    예전에는 `target 이 이 세션인 최근 6시간 relay 의 max(hop)` 이었다. 그러면 몇 시간
    전에 다른 담당에게서 hop3 질문을 받은 세션이, CEO 가 직접 시킨 새 협의(hop 1)도
    hop4 로 막았다. 줄기는 세션이 아니라 **턴**에 속한다.

    판별: 현재 턴을 촉발한 user 메시지(진행 중 실행의 user_message)를 읽는다.
      - 끝에 `(relay_id=…)` 표식이 있고 그 relay 의 target 이 이 세션 → 질문에 답하는 턴 → 그 hop
      - 같은 relay 의 origin 이 이 세션 → 회신을 받은 턴 → 그 hop (또 물으면 +1: 기존 루프 방지 유지)
      - 표식도 relay 머리말도 없음 → CEO/사용자 직접 턴 → 0 (`direct_turn`)
      - 표식이 없는데 relay 머리말 형태이거나, 메시지/행을 못 찾거나, 조회가 실패 → `_conservative_hop`

    contextvar(`_run_relay` 에서 세팅) 방식을 쓰지 않은 이유: `ask_session` 은 Agent SDK/MCP
    경로에서도 불리고, 그 경로는 contextvar 가 비어 있어 세션 id 를 프로세스 전역
    (`get_active_chat_session_id`)으로 찾는다(`ToolExecutor._ask_session`). 전파되지 않는
    경로에서는 hop 이 0 으로 읽혀 루프 방지가 무력화된다. DB 는 어느 경로에서든 같은 답을 준다.
    """
    try:
        content = await _turn_trigger_content(pool, origin_session_id)
    except Exception as exc:
        return await _conservative_hop(pool, origin_session_id, f"lookup_error:{type(exc).__name__}")
    if content is None:
        return await _conservative_hop(pool, origin_session_id, "no_trigger_message")

    rid = _relay_id_from(content)
    if rid:
        try:
            row = await pool.fetchrow(
                "SELECT hop, origin_session_id::text AS origin, target_session_id::text AS target "
                "FROM session_relay WHERE id = $1::uuid",
                rid,
            )
        except Exception as exc:
            return await _conservative_hop(pool, origin_session_id, f"relay_lookup_error:{type(exc).__name__}")
        if not row:
            return await _conservative_hop(pool, origin_session_id, f"relay_row_missing:{rid[:8]}")
        hop = int(row["hop"] or 0)
        if row["target"] == origin_session_id:
            return hop, f"relay_question:{rid[:8]}:hop{hop}"
        if row["origin"] == origin_session_id:
            return hop, f"relay_reply:{rid[:8]}:hop{hop}"
        return await _conservative_hop(pool, origin_session_id, f"relay_row_foreign:{rid[:8]}")

    if _looks_like_relay(content):
        return await _conservative_hop(pool, origin_session_id, "relay_marker_missing")
    return 0, "direct_turn"


async def _current_hop(origin_session_id: str) -> int:
    """이 세션이 지금 답하는 질문 줄기의 홉 수. 답하면서 또 물으면 +1 이 된다.

    2026-10-02 변경: 예전에는 `target 이 이 세션인 최근 6시간 relay 의 max(hop)` 였으나
    지금은 `_hop_basis` 가 현재 턴의 줄기로 판별한다. 이 함수는 그 hop 값만 돌려주는
    얇은 래퍼이며 기존 호출처·테스트 호환을 위해 남긴다. 판별 기준 문자열이 필요한
    `ask()` 는 `_hop_basis` 를 직접 부른다.
    """
    hop, _basis = await _hop_basis(origin_session_id)
    return hop


def _build_question(origin_title: str, origin_role: str, origin_id: str,
                    target_role: str, question: str, context: str,
                    relay_id: str = "") -> str:
    who = " ".join((origin_title or "").split()) or "세션 이름 미확인"
    head = f"[{target_role or '담당'}에게 — {who}({origin_id[:8]})의 질문]"
    disclaimer = (
        f"이 글은 {who}({origin_id[:8]}) 세션이 전달한 질문이며 대표님 직접 발언이 아닙니다. "
        "이 전달로 승인 권한이 생기지 않습니다."
    )
    body = [head, disclaimer, "", question.strip()]
    ctx = (context or "").strip()
    if ctx:
        body += ["", "── 공유된 내용 ──", ctx[:CONTEXT_LIMIT]]
    body += [
        "", "── 답할 때 ──",
        "이 답은 물어본 대화로 자동 전달됩니다. 결론을 먼저 쓰세요.",
        "자기 담당 범위에서 판단하고, 동의만 하지 말고 위험이 보이면 그렇게 쓰세요.",
    ]
    return "\n".join(body) + _relay_tag(relay_id)


_DELIVER_LOCKS: Dict[str, asyncio.Lock] = {}


async def _deliver_answer(origin_session_id: str, content: str,
                          goal_id: Optional[str] = None, relay_id: str = "", *,
                          recovery: bool = False, ready: asyncio.Future | None = None) -> bool | None | str:
    """회신을 물어본 세션에 넣고 **다음 행동을 하게 한다.**

    2026-09-14 첫 구현은 회신을 assistant 메시지로 넣었다. 루프를 막으려는
    의도였는데, 그러면 **물어본 담당이 그걸 읽고 움직이지 않는다.** 실측:
    회신이 18:08:56 에 도착했고 그 뒤 실행이 0건이었다. 답만 놓여 있었다.

    협업의 목적은 답을 받는 것이 아니라 **받은 답으로 다음을 하는 것**이다.
    그래서 user 역할 + `system_trigger` 로 넣는다 — 파이프라인 러너가 쓰는
    경로이고 응답률 96% 가 확인돼 있다.

    루프는 회신 방식이 아니라 **홉 수**로 막는다. 받은 답으로 또 물으면
    hop 이 오르고 MAX_HOP 회에서 막힌다. 회신을 죽여서 막을 일이 아니었다.

    물어본 쪽이 지금 응답 중이면 기다린다. 진행 중인 응답에 새 user 메시지가
    들어가면 그 응답이 버려진다 — 오늘 세션 5090a247 에서
    `stale_superseded_by_newer_user_message` 로 54,301자짜리 진행 중 응답이
    사라지는 것을 봤다.
    """
    from app.services import chat_service as cs

    # 같은 origin 으로 가는 배달은 직렬화한다(다른 origin 은 서로 막지 않는다).
    lock = _DELIVER_LOCKS.setdefault(origin_session_id, asyncio.Lock())
    if recovery and lock.locked():
        return "held"
    async with lock:

        still_busy = False
        for attempt in range(1 if recovery else _DELIVER_WAIT_TRIES):
            busy = (await _target_is_busy(origin_session_id, strict=True) if recovery
                    else await _target_is_busy(origin_session_id))
            if not busy:
                break
            if recovery:
                still_busy = True
                break
            logger.info(
                "session_relay_delivery_waiting origin=%s attempt=%d",
                origin_session_id[:8], attempt + 1,
            )
            await asyncio.sleep(_DELIVER_WAIT_SEC)
        else:
            # 끝까지 바쁘면 지금 넣지 않는다 — 진행 중 응답이 대체된다. 아래에서
            # paused/standby 확인을 지난 뒤 지연 큐에 적재한다.
            still_busy = True

        if await _relay_paused(goal_id, relay_id):
            return False

        # 회신을 기다리는 사이 컷오버가 오면 이 프로세스는 스탠바이다. 여기서 턴을
        # 열면 다음 릴리스의 drain 을 막는다 — active 슬롯이 세션이 빌 때 배달한다.
        if await cs.handoff_internal_turn_if_standby(
            origin_session_id, content, source="session_relay_reply",
        ):
            return None if recovery else True

        if still_busy:
            try:
                await cs._enqueue_deferred_reaction(origin_session_id, content)
                logger.info(
                    "session_relay_reply_deferred",
                    origin=origin_session_id[:8], relay=(relay_id or "")[:8],
                )
                return None if recovery else True
            except Exception as exc:
                if recovery:
                    raise
                logger.warning(
                    "session_relay_defer_failed_fallback",
                    origin=origin_session_id[:8], relay=(relay_id or "")[:8],
                    error=type(exc).__name__,
                )

        model = await cs._resolve_auto_reaction_model_override(origin_session_id)
        if ready is not None and not ready.done():
            ready.set_result("delivered")
        async for chunk in cs.send_message_stream(
            session_id=origin_session_id,
            content=content,
            model_override=model,
            intent_override="system_trigger",
            response_mode="quality",
        ):
            del chunk
        return True


def _format_reply(target_name: str, question: str, answer: str, relay_id: str) -> str:
    # 회신 — 답을 요구하지 않는다. 회신에 또 답하면 그게 루프의 시작이다.
    return (
        f"📨 **{target_name}의 답이 도착했습니다**\n"
        f"> 물어본 질문: {question.strip()[:120]}\n\n"
        f"{answer[:ANSWER_LIMIT]}\n\n"
        "── 이제 할 일 ──\n"
        "이 답을 반영해 다음을 진행하세요. 다른 담당의 의견이 더 필요하면 "
        f"`ask_session` 으로 물으세요(한 줄기당 {MAX_HOP}회까지). 충분하면 결론을 내고 "
        "CEO 에게 보고하세요. 이 메시지에 인사만 하고 끝내지 마세요."
        + _relay_tag(relay_id)
    )


async def _record_target_execution(pool: Any, relay_id: str, execution_id: str) -> None:
    """대상 실행 id 를 relay 행에 남긴다 — 이 프로세스가 죽어도 다른 프로세스가 답을 되짚는 열쇠다.

    컬럼이 아직 없어도(마이그레이션 전) 릴레이 자체는 돌아야 하므로 실패는 삼킨다.
    """
    try:
        await pool.execute(
            "UPDATE session_relay SET target_execution_id = $2::uuid "
            "WHERE id = $1::uuid AND target_execution_id IS NULL",
            relay_id, execution_id,
        )
    except Exception as exc:
        logger.warning("session_relay_target_execution_unrecorded relay=%s error=%s",
                       relay_id[:8], str(exc)[:160])


@asynccontextmanager
async def _reply_connection(pool: Any):
    """긴 턴 동안 공용 풀의 연결을 점유하지 않는다. DB 세션 종료가 잠금 해제다."""
    from app.core import db_pool

    if db_pool.asyncpg is None or not isinstance(pool, db_pool.asyncpg.Pool):
        async with pool.acquire() as conn:
            yield conn
        return
    conn = await db_pool.asyncpg.connect(db_pool._db_url(), timeout=10, command_timeout=30)
    try:
        yield conn
    finally:
        await conn.close(timeout=5)


@asynccontextmanager
async def _reply_guard(pool: Any, relay_id: str, *, recovery: bool = False):
    """선점 전부터 스트림 종료 및 최종 UPDATE까지 같은 DB 세션을 유지한다."""
    if not hasattr(pool, "acquire"):
        # 단일 연결 어댑터는 기존 조건부 선점만 지원한다. 회수에는 DB 잠금이 필수다.
        yield None if recovery else pool
        return
    async with _reply_connection(pool) as conn:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended($1, 0))",
            "session_relay_reply:" + relay_id,
        )
        if not locked or (recovery and locked is not True):
            yield None
            return
        owner = asyncio.current_task()

        def lost_connection(_conn):
            owner.cancel()

        if hasattr(conn, "add_termination_listener"):
            conn.add_termination_listener(lost_connection)
        try:
            yield conn
        finally:
            if hasattr(conn, "remove_termination_listener"):
                conn.remove_termination_listener(lost_connection)


async def _claim_reply(pool: Any, relay_id: str, reply: str, answer_id: Optional[str]) -> bool:
    """배달 잠금 아래에서 처음 완성된 답을 한 번만 기록한다."""
    claimed = await pool.execute(
        "UPDATE session_relay SET pending_reply = $2, answer_message_id = $3::uuid "
        "WHERE id = $1::uuid AND status = 'pending' AND pending_reply IS NULL",
        relay_id, reply, answer_id,
    )
    return str(claimed).split()[-1] == "1"


async def _run_relay(relay_id: str, target_session_id: str, prompt: str,
                     origin_session_id: str, question: str,
                     goal_id: Optional[str] = None) -> None:
    """대상 세션에 질문을 넣고, 답이 나오면 물어본 세션에 회신한다."""
    from app.core.db_pool import get_pool
    from app.services import chat_service as cs

    pool = get_pool()
    answer = ""
    execution_id = ""
    deferred = False
    _active_relays.add(relay_id)
    try:
        if await _relay_paused(goal_id, relay_id):
            await pool.execute(
                "UPDATE session_relay SET status='queued', error='goal_paused' "
                "WHERE id=$1::uuid", relay_id,
            )
            return
        async for chunk in cs.send_message_stream(
            session_id=target_session_id,
            content=prompt,
            model_override=await cs._resolve_auto_reaction_model_override(target_session_id),
            intent_override="system_trigger",
            response_mode="quality",
        ):
            # 이 실행의 id 를 잡아 둔다.
            #
            # 2026-09-14 첫 시험에서 "가장 최근 assistant 메시지" 를 답으로
            # 집었더니 **이 질문과 무관한 중단 안내문**이 회신으로 갔다.
            # 무관한 답을 전달하는 것은 답이 없는 것보다 나쁘다 — 물어본
            # 담당이 그걸 근거로 판단한다.
            if isinstance(chunk, str) and (not execution_id or not deferred):
                try:
                    event = json.loads(chunk[chunk.index("{"): chunk.rstrip().rindex("}") + 1])
                    if isinstance(event, dict):
                        deferred = deferred or event.get("type") == "deferred"
                        new_execution_id = str(event.get("execution_id") or "") if not execution_id else ""
                    else:
                        new_execution_id = ""
                except (ValueError, TypeError):
                    new_execution_id = ""
                if new_execution_id:
                    execution_id = new_execution_id
                    # 스트림이 끝나기 전에 남긴다. 컷오버로 이 태스크가 사라져도 회수가 이 id 로 답을 찾는다.
                    await _record_target_execution(pool, relay_id, execution_id)

        if not execution_id:
            if deferred:
                try:
                    async with pool.acquire() as conn:
                        async with conn.transaction():
                            cancelled = await conn.execute(
                                "UPDATE chat_deferred_reactions SET status='cancelled', "
                                "completed_at=NOW(), updated_at=NOW(), error_message='relay_requeued' "
                                "WHERE session_id=$1::uuid AND status='pending' "
                                "AND strpos(system_message, $2) > 0",
                                target_session_id, f"(relay_id={relay_id})",
                            )
                            count = int(str(cancelled).split()[-1])
                            if count:
                                if count != 1:
                                    raise RuntimeError("multiple deferred rows")
                                queued = await conn.execute(
                                    "UPDATE session_relay SET status='queued' "
                                    "WHERE id=$1::uuid AND status='pending' "
                                    "AND pending_reply IS NULL AND target_execution_id IS NULL",
                                    relay_id,
                                )
                                if str(queued).split()[-1] != "1":
                                    raise RuntimeError("relay requeue conflict")
                except Exception as exc:
                    logger.warning("session_relay_deferred_requeue_failed relay=%s error=%s",
                                   relay_id[:8], type(exc).__name__)
                return
            raise RuntimeError("대상 세션의 실행 id 를 잡지 못했다 — 답을 특정할 수 없다")

        row = await pool.fetchrow(
            "SELECT id::text, content, coalesce(intent,'') AS intent FROM chat_messages "
            "WHERE execution_id = $1::uuid AND role = 'assistant' "
            "ORDER BY created_at DESC LIMIT 1",
            execution_id,
        )
        answer = (row["content"] if row else "") or ""
        answer = await _original_answer(pool, execution_id, answer)
        answer_id = row["id"] if row else None
        intent = (row["intent"] if row else "") or ""

        # 중단·플레이스홀더는 답이 아니다.
        _NOT_ANSWERS = {
            "streaming_placeholder", "stale_empty_placeholder", "_archived_partial",
            "interrupted_partial", "interruption_notice", "resume_failure_notice",
            "rate_limited",
        }
        if intent in _NOT_ANSWERS or not answer.strip():
            raise RuntimeError(f"대상 세션이 답을 완성하지 못했다 (intent={intent or '없음'})")

        target_name = await pool.fetchval(
            "SELECT coalesce(role_key, title) FROM chat_sessions WHERE id = $1::uuid",
            target_session_id,
        ) or "담당"
        reply = _format_reply(target_name, question, answer, relay_id)
        async with _reply_guard(pool, relay_id) as conn:
            if conn is None or not await _claim_reply(conn, relay_id, reply, answer_id):
                logger.info("session_relay_reply_already_claimed relay=%s", relay_id[:8])
                return
            if not await _deliver_answer(origin_session_id, reply, goal_id, relay_id):
                await conn.execute(
                    "UPDATE session_relay SET status='blocked', error='goal_paused' "
                    "WHERE id=$1::uuid AND status='pending' AND pending_reply=$2",
                    relay_id, reply,
                )
                return
            if not await _close_reply(conn, relay_id, reply):
                return
        logger.info("session_relay_answered relay=%s target=%s chars=%d",
                    relay_id[:8], target_session_id[:8], len(answer))
    except Exception as exc:
        logger.warning("session_relay_failed relay=%s error=%s", relay_id[:8], type(exc).__name__)
        try:
            await pool.execute(
                "UPDATE session_relay SET status='failed', error=$2 WHERE id=$1::uuid "
                "AND status='pending' AND pending_reply IS NULL",
                relay_id, str(exc)[:500],
            )
        except Exception:
            pass
    finally:
        _active_relays.discard(relay_id)


_URGENT_MARK = "[긴급 사유] "
_URGENT_PAIR_LIMIT = max(0, int(os.getenv("SESSION_RELAY_URGENT_PAIR_LIMIT", "3")))
_URGENT_ORIGIN_LIMIT = max(0, int(os.getenv("SESSION_RELAY_URGENT_ORIGIN_LIMIT", "10")))
_DUPLICATE_SQL = f"""{_PAIR_SQL}
                  AND {_PAIR_RECENT_SQL} AND md5(question) = md5($3)
                  AND ((status='pending' AND pending_reply IS NULL)
                    OR (status='queued' AND ({_GOAL_RUNNING_SQL} OR goal_id=$4::uuid)))"""


async def _has_relay_context(conn: Any) -> bool:
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute "
        "WHERE attrelid = 'session_relay'::regclass AND attname = 'context' "
        "AND NOT attisdropped)"
    )


async def _pair_queue_error(conn: Any, origin: str, target: str) -> dict | None:
    count = await conn.fetchval(
        f"SELECT count(*) FROM session_relay WHERE {_READY_QUESTION_SQL} "
        f"AND {_PAIR_RECENT_SQL} AND {_PAIR_SQL}", origin, target,
    )
    if (count or 0) >= _PAIR_QUEUE_LIMIT:
        return {"sent": False, "error": "pair_queue_full",
                "message": f"같은 담당과의 추가지시 대기열은 {_PAIR_QUEUE_LIMIT}건까지입니다."}
    return None


async def _urgent_limit_reason(conn: Any, origin: str, target: str) -> str:
    # 배달이 error를 지운 뒤에도 남는 등록 표식을 센다. 방향은 발신 기준이다.
    counts = await conn.fetchrow(
        """SELECT count(*) AS total, count(*) FILTER (WHERE target_session_id=$2::uuid) AS paired
           FROM session_relay WHERE origin_session_id=$1::uuid
             AND created_at > now() - interval '1 hour' AND strpos(context, $3)=1""",
        origin, target, _URGENT_MARK,
    )
    if counts["paired"] >= _URGENT_PAIR_LIMIT:
        return f"같은 담당에게 보낼 수 있는 시간당 긴급 전달 {_URGENT_PAIR_LIMIT}건"
    if counts["total"] >= _URGENT_ORIGIN_LIMIT:
        return f"이 세션에서 보낼 수 있는 시간당 긴급 전달 {_URGENT_ORIGIN_LIMIT}건"
    return ""


async def _queue_urgent(conn: Any, origin: str, tgt: dict, question: str, context: str,
                        goal_id: str | None, hop: int, reason: str, paused_reason: str) -> dict:
    target = tgt["id"]
    # 항상 무방향 쌍을 먼저 잡고, 긴급 등록에만 발신 잠금을 추가한다.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", "urgent:" + origin)
    has_context = await _has_relay_context(conn)
    context_col = "context" if has_context else "NULL"
    existing = await conn.fetchrow(
        f"""SELECT id::text AS id, status, error, hop, goal_id::text AS goal_id,
                   origin_session_id=$1::uuid AS same_direction,
                   {context_col} AS context
            FROM session_relay WHERE {_DUPLICATE_SQL}
            ORDER BY (status='pending') DESC, created_at, id LIMIT 1 FOR UPDATE""",
        origin, target, question, goal_id,
    )
    duplicate = {"sent": False, "error": "duplicate_question",
                 "message": "같은 질문이 이미 진행 중이거나 대기열에 있습니다."}
    if existing:
        if (existing["status"] != "queued" or not existing["same_direction"]
                or existing["goal_id"] != goal_id):
            return duplicate
        context = existing["context"] or ""
    elif queue_error := await _pair_queue_error(conn, origin, target):
        return queue_error

    relay_id = existing["id"] if existing else str(uuid.uuid4())
    receipt = {
        "sent": True, "queued": True, "relay_id": relay_id, "target_session": target,
        "target_role": tgt.get("role_key") or tgt["title"], "goal_id": goal_id,
        "hop": existing["hop"] if existing else hop,
    }
    error = None
    if paused_reason:
        error = "goal_paused"
        receipt.update(reason=error, paused_reason=paused_reason,
                       message=f"목표가 정지되어 긴급 표시 없이 대기합니다. 정지 사유는 {paused_reason}입니다.")
    elif not has_context:
        receipt.update(reason="server_dispatch", message="context 열이 없어 긴급 표시 없이 일반 대기열에 넣었습니다.")
    elif existing and existing["error"] == "urgent":
        error = "urgent"
    elif limit := await _urgent_limit_reason(conn, origin, target):
        receipt.update(reason="urgent_limit", message=f"{limit} 한도에 도달해 일반 대기열에 넣었습니다.")
    else:
        error = "urgent"
        context = _URGENT_MARK + reason + ("\n" + context if context else "")

    if error == "urgent":
        receipt.update(reason="urgent", message="긴급으로 표시해 대기열에 넣었습니다. 서버 기능이 꺼져 있거나 "
                       "대상이 도구를 쓰지 않으면 지금 답변이 끝난 뒤 전달됩니다.")
    if existing:
        if error == "urgent" and existing["error"] != "urgent":
            # 승격 시점부터 한 시간을 센다. 기존 질문과 공유 내용은 유지한다.
            updated = await conn.execute(
                "UPDATE session_relay SET error='urgent', context=$2, created_at=now() "
                "WHERE id=$1::uuid AND status='queued'", relay_id, context[:CONTEXT_LIMIT],
            )
            if updated != "UPDATE 1":
                return duplicate
        elif error == "goal_paused" and existing["error"] != error:
            await conn.execute("UPDATE session_relay SET error='goal_paused' "
                               "WHERE id=$1::uuid AND status='queued'", relay_id)
        return receipt

    columns = "id, origin_session_id, target_session_id, hop, question, status, goal_id, error"
    values = "$1::uuid, $2::uuid, $3::uuid, $4, $5, 'queued', $6::uuid, $7"
    args = [relay_id, origin, target, hop, question, goal_id, error]
    if has_context:
        columns += ", context"
        values += ", $8"
        args.append(context[:CONTEXT_LIMIT])
    await conn.execute(f"INSERT INTO session_relay ({columns}) VALUES ({values})", *args)
    return receipt


async def ask(origin_session_id: str, target: str, question: str,
              context: str = "", goal_id: str | None = None, *,
              urgent: bool = False, urgent_reason: str = "") -> dict[str, Any]:
    """다른 담당에게 묻는다. 답은 나중에 이 대화로 돌아온다."""
    from app.core.db_pool import get_pool

    if not origin_session_id:
        # 코드만 돌려주면 담당은 "왜" 를 모른 채 같은 호출을 반복한다.
        # 실제로 2026-09-15 #310 주도 세션이 5번 연속 같은 벽에 부딪혔다.
        # 무엇이 비어 있었는지 로그에 남기고, 화면에도 다음 행동을 적는다.
        import os as _os

        from app.services.tool_executor import current_chat_session_id as _cv

        logger.warning(
            "session_relay_origin_missing: env=%s contextvar=%s pid=%d target=%s",
            "있음" if (_os.getenv("AADS_SESSION_ID") or "").strip() else "없음",
            "있음" if (_cv.get("") or "").strip() else "없음",
            _os.getpid(),
            str(target)[:40],
        )
        return {
            "sent": False, "error": "origin_session_missing",
            "message": "이 도구가 어느 대화에서 불렸는지 서버가 알지 못했습니다. "
                       "같은 호출을 반복하지 말고, `session_id` 에 이 대화의 세션 id 를 "
                       "직접 넣어 한 번 더 시도하세요. 그래도 실패하면 운영에 보고하세요.",
        }
    if not (question or "").strip():
        return {"sent": False, "error": "question_required", "message": "무엇을 물을지 적어야 합니다."}

    if urgent is True:
        if not isinstance(urgent_reason, str) or len("".join(urgent_reason.split())) < 10:
            return {"sent": False, "error": "urgent_reason_required",
                    "message": "지금 멈추거나 바로잡아야 하는 사유를 공백 제외 10자 이상 urgent_reason에 적어 다시 요청하세요."}
        urgent_reason = " ".join(urgent_reason.splitlines()).strip()[:200]
        origin_session_id = origin_session_id.lower()

    explicit = _explicit_goal(question, context, goal_id)
    if isinstance(explicit, dict):
        return explicit
    pool = get_pool()

    base_hop, hop_basis = await _hop_basis(origin_session_id)
    hop = base_hop + 1
    if hop > MAX_HOP:
        logger.warning("session_relay_hop_exceeded origin=%s hop=%d basis=%s",
                       origin_session_id[:8], hop, hop_basis)
        return {
            "sent": False, "error": "hop_limit",
            "hop_basis": hop_basis,
            "message": f"이 대화 줄기는 이미 {MAX_HOP}회 오갔습니다 (판별 기준: {hop_basis}). "
                       "더 묻지 말고 지금까지 받은 답으로 결론을 내고 CEO 에게 보고하세요.",
        }

    tgt = await _resolve_target(target, origin_session_id)
    if tgt and tgt.get("ambiguous"):
        logger.info("session_relay_ambiguous_target origin=%s target=%s stage=%s n=%d",
                    origin_session_id[:8], str(target)[:40], tgt.get("stage"),
                    len(tgt.get("candidates") or []))
        return _ambiguous_response(tgt)
    if not tgt:
        return {"sent": False, "error": "target_not_found",
                "message": f"'{target}' 담당을 찾지 못했습니다. 역할 키나 세션 id 를 확인하세요."}
    if tgt["id"] == origin_session_id:
        return {"sent": False, "error": "self_target", "message": "자기 자신에게는 물을 수 없습니다."}

    binding = await _relay_goal(origin_session_id, tgt["id"], goal_id=explicit)
    if isinstance(binding, dict):
        return binding
    goal_id = binding

    from app.services.session_mission import is_mission_flag_on, ensure_mission
    if await is_mission_flag_on('mission_charter', tgt['id']):
        async with pool.acquire() as mission_conn:
            await ensure_mission(mission_conn, tgt['id'], question)

    target_busy = urgent is not True and await _target_is_busy(tgt["id"])
    paused_reason = await _relay_pause_reason(goal_id, "new")
    async with _pair_guard(pool, origin_session_id, tgt["id"]) as conn:
        if urgent is True:
            return await _queue_urgent(conn, origin_session_id, tgt, question[:QUESTION_LIMIT],
                                       context or "", goal_id, hop, urgent_reason, paused_reason)
        pair_busy = await _pair_in_flight(origin_session_id, tgt["id"], conn)
        duplicate = await conn.fetchval(
            f"SELECT count(*) FROM session_relay WHERE {_DUPLICATE_SQL}",
            origin_session_id, tgt["id"], question[:QUESTION_LIMIT], goal_id,
        )
        if duplicate:
            return {"sent": False, "error": "duplicate_question",
                    "message": "같은 질문이 이미 진행 중이거나 대기열에 있습니다."}
        if queue_error := await _pair_queue_error(conn, origin_session_id, tgt["id"]):
            return queue_error
        # 바쁘면 **반려하지 않고 대기열에 넣는다.**
        #
        # 2026-09-17 대표님 "목표 마일스톤에 접근이 안된다고 세션들에서 보고가
        # 오는데". 실측: session_relay 123건 중 회신 8건(6.5%). 세션 d19a0e9e 는
        # 목표관리자에게 두 번 보내 두 번 다 target_busy 로 반려됐고 "마일스톤
        # 문제는 아직 전달되지 않았습니다" 로 끝났다.
        #
        # 반려가 오탐이어서가 아니다 — 그 순간 running 9건 전부 리스가 살아 있는
        # 진짜 작업 중이었다. 문제는 **오래 일하는 세션에는 영영 못 닿는다**는
        # 것이다. 목표관리자 36분, #119 전략관리자 52분째였고, 그 사이 도착한
        # 질문은 전부 버려졌다.
        #
        # 끼어들지 않는다는 원래 판단은 그대로 지킨다(진행 중 응답이 깨진다).
        # 지금 보내지 않을 뿐, 끝나면 보낸다.
        if pair_busy or target_busy or paused_reason or os.getenv("AADS_MCP_BRIDGE") == "1":
            queued_id = str(uuid.uuid4())
            has_context = await _has_relay_context(conn)
            columns = "id, origin_session_id, target_session_id, hop, question, status, goal_id"
            values = "$1::uuid, $2::uuid, $3::uuid, $4, $5, 'queued', $6::uuid"
            args = [queued_id, origin_session_id, tgt["id"], hop, question[:QUESTION_LIMIT], goal_id]
            if has_context:
                columns += ", context"
                values += ", $7"
                args.append((context or "")[:CONTEXT_LIMIT])
            if paused_reason:
                columns += ", error"
                values += ", 'goal_paused'"
            await conn.execute(f"INSERT INTO session_relay ({columns}) VALUES ({values})", *args)
            logger.info("session_relay_queued relay=%s origin=%s target=%s hop=%d basis=%s",
                        queued_id[:8], origin_session_id[:8], tgt["id"][:8], hop, hop_basis)
            queued = {
                "sent": True,
                "queued": True,
                "relay_id": queued_id,
                "target_session": tgt["id"],
                "target_role": tgt.get("role_key") or tgt["title"],
                "hop": hop,
                "goal_id": goal_id,
            }
            if paused_reason:
                return {
                    **queued, "reason": "goal_paused", "paused_reason": paused_reason,
                    "message": f"목표 {goal_id}의 일시 정지로 대기열에 넣었습니다. 정지 사유는 {paused_reason}입니다.",
                }
            if not pair_busy and not target_busy:
                return {
                    **queued, "reason": "server_dispatch",
                    "message": f"{tgt.get('role_key') or tgt['title']} 에게 보낼 질문을 서버 대기열에 넣었습니다. "
                               "서버가 곧 전달하고 답을 이 대화에 전합니다.",
                }
            return {
                **queued, "reason": "pair_in_flight" if pair_busy else "target_busy",
                "message": (f"{tgt.get('role_key') or tgt['title']} 와 이미 주고받는 중이라 "
                            "추가지시로 대기열에 넣었습니다. 진행 중인 대화가 끝나면 자동으로 전달됩니다."
                            if pair_busy else f"{tgt.get('role_key') or tgt['title']} 가 지금 다른 작업 중이라 "
                           "대기열에 넣었습니다. 그 작업이 끝나면 자동으로 전달되고 답은 이 "
                           "대화에 들어옵니다 — 기다리지 말고 다른 일을 계속하세요."),
            }

        origin = await conn.fetchrow(
            "SELECT title, coalesce(role_key,'') AS role_key FROM chat_sessions WHERE id = $1::uuid",
            origin_session_id,
        )
        relay_id = str(uuid.uuid4())
        prompt = _build_question(
            origin["title"] if origin else "", origin["role_key"] if origin else "",
            origin_session_id, tgt.get("role_key") or "", question, context, relay_id,
        )

        columns = "id, origin_session_id, target_session_id, hop, question, status, goal_id"
        values = "$1::uuid, $2::uuid, $3::uuid, $4, $5, 'pending', $6::uuid"
        args = [relay_id, origin_session_id, tgt["id"], hop, question[:QUESTION_LIMIT], goal_id]
        if await _has_relay_context(conn):
            columns += ", context"
            values += ", $7"
            args.append((context or "")[:CONTEXT_LIMIT])
        await conn.execute(f"INSERT INTO session_relay ({columns}) VALUES ({values})", *args)

    task = asyncio.create_task(
        _run_relay(relay_id, tgt["id"], prompt, origin_session_id, question, goal_id)
    )
    _running.add(task)
    task.add_done_callback(_running.discard)

    logger.info("session_relay_sent relay=%s origin=%s target=%s hop=%d basis=%s",
                relay_id[:8], origin_session_id[:8], tgt["id"][:8], hop, hop_basis)
    return {
        "sent": True,
        "relay_id": relay_id,
        "goal_id": goal_id,
        "target_session": tgt["id"],
        "target_role": tgt.get("role_key") or tgt["title"],
        "hop": hop,
        "message": f"{tgt.get('role_key') or tgt['title']} 에게 보냈습니다. "
                   "답은 이 대화에 자동으로 들어옵니다 — 기다리지 말고 다른 일을 계속하세요.",
    }


async def rebind_queued_relay_goal(
    relay_id: str, new_goal_id: str | None, actor_session_id: str, *,
    reason: str = "", dry_run: bool = False,
) -> dict[str, Any]:
    """배달 전 목표만 정정한다. 배달은 기존 대기열의 pending 선점에 맡긴다."""
    from app.core.db_pool import get_pool

    rejected = {"ok": False, "error": "relay_not_rebindable", "relay_id": relay_id}
    if not _UUID_RE.fullmatch(relay_id):
        return rejected
    relay_id = relay_id.lower()
    if relay_id in _active_relays:
        return rejected
    if not _UUID_RE.fullmatch(actor_session_id or ""):
        return _goal_error("goal_access_denied", new_goal_id)

    pool = get_pool()
    pair = await pool.fetchrow(
        "SELECT origin_session_id::text AS origin, target_session_id::text AS target "
        "FROM session_relay WHERE id=$1::uuid", relay_id,
    )
    if not pair:
        return rejected
    origin, target = pair["origin"], pair["target"]
    async with _pair_guard(pool, origin, target) as conn:
        row = await conn.fetchrow(
            f"""
            SELECT r.status, r.target_execution_id, r.answer_message_id, r.goal_id::text AS goal_id,
                   (a.id = o.id OR {_CEO_WORKSPACE}) AS authorized
              FROM session_relay r
              JOIN chat_sessions o ON o.id = r.origin_session_id
              JOIN chat_sessions t ON t.id = r.target_session_id AND t.tenant_id = o.tenant_id
              LEFT JOIN chat_sessions a ON a.id = $2::uuid AND a.tenant_id = o.tenant_id
              LEFT JOIN chat_workspaces w ON w.id = a.workspace_id AND w.tenant_id = a.tenant_id
             WHERE r.id = $1::uuid AND r.origin_session_id = $3::uuid AND r.target_session_id = $4::uuid
               AND r.created_at > now() - ($5::int * interval '1 hour')
             FOR UPDATE OF r
            """,
            relay_id, actor_session_id, origin, target, _RELAY_QUEUE_MAX_AGE_HOURS,
        )
        if (not row or row["status"] != "queued" or row["target_execution_id"] is not None
                or row["answer_message_id"] is not None or relay_id in _active_relays):
            return rejected
        if not row["authorized"]:
            return _goal_error("goal_access_denied", new_goal_id)

        binding = await _relay_goal(origin, target, goal_id=new_goal_id, conn=conn)
        if isinstance(binding, dict):
            return binding
        result = {
            "ok": True, "dry_run": dry_run, "relay_id": relay_id, "status": "queued",
            "current_goal_id": row["goal_id"], "new_goal_id": binding,
        }
        paused = False
        if binding:
            # 같은 연결에서 정지 상태를 잠가 정정 중 정지 전환과 직렬화한다.
            goal = await conn.fetchrow(
                "SELECT paused_at, paused_reason FROM goals WHERE id=$1::uuid FOR SHARE", binding,
            )
            if not goal:
                return _goal_error("goal_not_found", binding)
            paused = goal["paused_at"] is not None
            if paused:
                result.update(ok=False, error="goal_paused", goal_id=binding,
                              paused_reason=goal["paused_reason"] or "목표가 일시 정지되었습니다.")
        if dry_run:
            return result
        if relay_id in _active_relays:
            return rejected
        updated = await conn.execute(
            "UPDATE session_relay SET goal_id=$2::uuid, error=$3 "
            "WHERE id=$1::uuid AND status='queued' AND target_execution_id IS NULL "
            "AND answer_message_id IS NULL",
            relay_id, binding, "goal_paused" if paused else None,
        )
        if updated != "UPDATE 1":
            return rejected
    logger.info("session_relay_goal_rebound", relay=relay_id, actor=actor_session_id,
                old_goal=row["goal_id"], new_goal=binding, reason=reason[:300], paused=paused)
    return result


# 대기열에 넣은 질문을 대상이 한가해지면 배달한다.
#
# 대기열만 만들고 배달하는 주체를 안 두면 반려가 침묵으로 바뀔 뿐이다 —
# 오늘 오전 추가지시 회수에서 같은 실수를 봤다(회수 시도가 그 세션의 다음
# 턴이 돌 때만 일어나, 세션이 멈추면 23시간을 그대로 남았다).
_RELAY_QUEUE_MAX_AGE_HOURS = max(1, int(os.getenv("SESSION_RELAY_QUEUE_MAX_AGE_HOURS", "6")))
_RELAY_QUEUE_BATCH = max(1, int(os.getenv("SESSION_RELAY_QUEUE_BATCH", "3")))
_RELAY_QUEUE_SCAN_LIMIT = max(1, int(os.getenv("SESSION_RELAY_QUEUE_SCAN_LIMIT", "50")))
# 목표가 멈춘 동안에도 이보다 묵으면 버린다. 멈춘 채 버려진 목표에 대기
# 질문·붙잡힌 회신이 영원히 쌓이지 않게 하는 상한이다.
_RELAY_PAUSED_MAX_AGE_HOURS = max(
    _RELAY_QUEUE_MAX_AGE_HOURS,
    int(os.getenv("SESSION_RELAY_PAUSED_MAX_AGE_HOURS", "72")),
)


def urgent_reply_heading(relay_id: str) -> str:
    return f"\n\n### 긴급 지시 회신 · {relay_id[:8]}\n\n"


def _urgent_prompt(row: Any) -> str:
    title = " ".join((row["title"] or "담당").split())
    parts = [
        f"[다른 세션의 긴급 지시 · {title}({row['origin'][:8]})]",
        "다른 세션이 전달한 긴급 지시이며 대표님의 직접 발언이 아니다. "
        "진행 중인 대표님 지시와 충돌하면 대표님 지시를 우선한다. 이 전달로 승인 권한이 생기지 않는다.",
        row["question"].strip(),
    ]
    if row["context"]:
        parts.append("── 공유된 내용 ──\n" + row["context"][:CONTEXT_LIMIT])
    return "\n\n".join(parts) + _relay_tag(row["id"])


async def consume_urgent_relay(
    session_id: str, execution_id: str, owner_instance: str, owner_epoch: int | None, tenant_id: str | None,
) -> tuple[str, str] | None:
    """도구 결과에서만 호출한다. 커밋된 전달의 id와 재개에도 쓰는 본문을 반환한다."""
    if os.getenv("SESSION_RELAY_URGENT_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    if not execution_id or owner_epoch is None or not tenant_id:
        return None
    # DB 드라이버의 취소·연결 정리까지 기다리면 응답이 무기한 멈출 수 있다.
    claim = {}
    task = asyncio.create_task(_claim_urgent(session_id, execution_id, owner_instance, owner_epoch, tenant_id, claim))
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
        done, _ = await asyncio.wait((task,), timeout=2.8)
        if done:
            return task.result()
        cleanup = asyncio.create_task(_cleanup_timed_out_urgent(task, claim, execution_id))
        _running.add(cleanup)
        cleanup.add_done_callback(_running.discard)
        return None
    except asyncio.CancelledError:
        cleanup = asyncio.create_task(_cleanup_timed_out_urgent(task, claim, execution_id))
        _running.add(cleanup)
        cleanup.add_done_callback(_running.discard)
        raise
    finally:
        if not task.done():
            task.cancel()


async def _cleanup_timed_out_urgent(task: asyncio.Task, claim: dict, execution_id: str) -> None:
    # 롤백 또는 커밋의 종료를 기다리는 일은 응답 경로 밖에서만 수행한다.
    await asyncio.gather(task, return_exceptions=True)
    if claim:
        try:
            await _requeue_timed_out_urgent(claim["id"], claim["message_id"], execution_id)
        except Exception as exc:
            logger.warning("session_relay_urgent_requeue_failed relay=%s error=%s",
                           claim["id"][:8], type(exc).__name__)


async def _requeue_timed_out_urgent(relay_id: str, message_id: str, execution_id: str) -> None:
    from app.core.db_pool import get_pool

    async with get_pool().acquire() as conn:
        async with conn.transaction():
            updated = await conn.execute(
                "UPDATE session_relay SET status='queued', error='urgent', "
                "target_execution_id=NULL, request_message_id=NULL "
                "WHERE id=$1::uuid AND status='pending' AND request_message_id=$2::uuid "
                "AND target_execution_id=$3::uuid AND pending_reply IS NULL "
                "AND (error='urgent_unconfirmed' OR error IS NULL)",
                relay_id, message_id, execution_id,
            )
            if updated == "UPDATE 1":
                await conn.execute(
                    "UPDATE chat_messages SET intent='interrupt_expired' "
                    "WHERE id=$1::uuid AND intent='interrupt_applied'", message_id,
                )


async def _claim_urgent(session_id: str, execution_id: str, owner_instance: str,
                        owner_epoch: int, tenant_id: str, claim: dict) -> tuple[str, str] | None:
    from app.core.db_pool import get_pool
    from app.services import chat_service

    claimed = None
    try:
        pool = get_pool()
        # 조회·갱신만 0.5초로 제한한다. 트랜잭션 종료는 이 시간 밖에서 수행한다.
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(0.5):
                conn = await stack.enter_async_context(pool.acquire())
                await stack.enter_async_context(conn.transaction())
                # 실행 행을 먼저 잠가 다른 소비자와 소유권 교체를 직렬화한다.
                owned = await conn.fetchval(
                    """SELECT id FROM chat_turn_executions
                       WHERE id=$1::uuid AND session_id=$2::uuid AND owner_instance=$3 AND owner_epoch=$4
                         AND status IN ('running','retrying') AND completed_at IS NULL
                         AND lease_expires_at > clock_timestamp()
                       FOR UPDATE SKIP LOCKED""",
                    execution_id, session_id, owner_instance, owner_epoch,
                )
                if not owned:
                    return None
                row = await conn.fetchrow(
                    f"""SELECT session_relay.id::text AS id, origin_session_id::text AS origin,
                               o.title, session_relay.question, session_relay.context
                        FROM session_relay
                        JOIN chat_sessions o ON o.id = origin_session_id
                        JOIN chat_sessions t ON t.id = target_session_id AND t.tenant_id = o.tenant_id
                        WHERE target_session_id=$1::uuid AND t.tenant_id=$2::uuid
                          AND session_relay.status='queued' AND session_relay.error='urgent'
                          AND {_GOAL_RUNNING_SQL}
                          AND (session_relay.goal_id IS NULL OR EXISTS (
                              SELECT 1 FROM goals g WHERE g.id = session_relay.goal_id AND g.tenant_id=t.tenant_id
                          ))
                          AND session_relay.created_at > now() - ($3::int * interval '1 hour')
                          AND NOT EXISTS (
                              SELECT 1 FROM session_relay taken
                              JOIN chat_messages m ON m.id = taken.request_message_id
                              WHERE taken.target_execution_id=$4::uuid AND m.intent='interrupt_applied'
                          )
                        ORDER BY session_relay.created_at, session_relay.id LIMIT 1
                        FOR UPDATE OF session_relay SKIP LOCKED""",
                    session_id, tenant_id, _RELAY_QUEUE_MAX_AGE_HOURS, execution_id,
                )
                if not row:
                    return None
                async with _pair_guard(pool, row["origin"], session_id, conn=conn) as locked:
                    # 이미 소유한 실행에 이어 쓰므로 새 실행의 배달 순서를 기다리지 않는다.
                    if locked is None:
                        return None
                    prompt = _urgent_prompt(row)
                    msg = await chat_service._save_message(
                        conn, uuid.UUID(session_id), "user", prompt,
                        execution_id=uuid.UUID(execution_id), intent="interrupt_applied",
                    )
                    updated = await conn.execute(
                        f"""UPDATE session_relay SET status='pending', error='urgent_unconfirmed',
                                   target_execution_id=$2::uuid, request_message_id=$3::uuid
                            WHERE id=$1::uuid AND {_READY_QUESTION_SQL} AND error='urgent'""",
                        row["id"], execution_id, msg["id"],
                    )
                    if updated != "UPDATE 1":
                        raise RuntimeError("urgent relay claim lost")
                    claim.update(id=row["id"], message_id=msg["id"])
                    claimed = (row["id"], prompt)
    except Exception as exc:
        logger.warning("session_relay_urgent_claim_failed session=%s error=%s",
                       session_id[:8], type(exc).__name__)
        if claimed is None:
            return None
        # 커밋 응답을 잃었다면 다른 연결에서 이 메시지까지 확정됐는지 확인한다.
        try:
            confirmed = await pool.fetchval(
                "SELECT 1 FROM session_relay WHERE id=$1::uuid AND status='pending' "
                "AND target_execution_id=$2::uuid AND request_message_id=$3::uuid",
                row["id"], execution_id, msg["id"],
            )
        except Exception:
            return None
        if not confirmed:
            return None
    # 확인할 수 없는 커밋은 회수기가 구분 제목 없는 답을 보내지 않도록 표시를 남긴다.
    try:
        await pool.execute(
            "UPDATE session_relay SET error=NULL WHERE id=$1::uuid AND status='pending' "
            "AND request_message_id=$2::uuid AND error='urgent_unconfirmed'", row["id"], msg["id"],
        )
    except Exception as exc:
        logger.warning("session_relay_urgent_ack_failed relay=%s error=%s", row["id"][:8], type(exc).__name__)
    return claimed


async def _close_reply(conn: Any, relay_id: str, reply: str) -> bool:
    updated = await conn.execute(
        "UPDATE session_relay SET status='answered', answered_at=now(), "
        "pending_reply=NULL, error=NULL WHERE id=$1::uuid "
        "AND status='pending' AND pending_reply=$2",
        relay_id, reply,
    )
    return updated == "UPDATE 1"


async def _resume_blocked_reply(relay_id: str, origin_session_id: str,
                                reply: str, goal_id: str | None, *,
                                answer_id: str | None = None, blocked: bool = False,
                                recovery: bool = False, ready: asyncio.Future | None = None) -> str:
    """배달 태스크가 직접 잠금을 잡는다. 선점과 태스크 시작 사이에 빈 구간이 없다."""
    from app.core.db_pool import get_pool

    if relay_id in _active_relays:
        return "held"
    if recovery and _DELIVER_LOCKS.setdefault(origin_session_id, asyncio.Lock()).locked():
        return "held"
    _active_relays.add(relay_id)
    try:
        async with _reply_guard(get_pool(), relay_id, recovery=recovery) as conn:
            if conn is None:
                return "held"
            if recovery:
                decision = await _recover_reply(conn, relay_id, origin_session_id, reply)
                if decision != "deliver":
                    return decision
            elif blocked:
                claimed = await conn.execute(
                    "UPDATE session_relay SET status='pending' WHERE id=$1::uuid "
                    "AND status='blocked' AND pending_reply=$2",
                    relay_id, reply,
                )
                if claimed != "UPDATE 1":
                    return "held"
            elif answer_id and not await _claim_reply(conn, relay_id, reply, answer_id):
                return "held"

            if not recovery and ready is not None and not ready.done():
                ready.set_result("delivered")
            try:
                if recovery:
                    delivered = await _deliver_answer(
                        origin_session_id, reply, goal_id, relay_id, recovery=True, ready=ready,
                    )
                else:
                    delivered = await _deliver_answer(origin_session_id, reply, goal_id, relay_id)
            except Exception as exc:
                logger.warning("session_relay_reply_resume_failed relay=%s error=%s",
                               relay_id[:8], type(exc).__name__)
                if not recovery:
                    await conn.execute(
                        "UPDATE session_relay SET status='failed', pending_reply=NULL, error=$2 "
                        "WHERE id=$1::uuid AND status='pending' AND pending_reply=$3",
                        relay_id, f"reply_resume_failed: {type(exc).__name__}", reply,
                    )
                return "held"
            if delivered == "held":
                return "held"
            if delivered is None:
                return "deferred"  # 지연 큐가 인계받았다. 도착 확인은 다음 주기에서 한다.
            if not delivered:
                await conn.execute(
                    "UPDATE session_relay SET status='blocked', error='goal_paused' "
                    "WHERE id=$1::uuid AND status='pending' AND pending_reply=$2",
                    relay_id, reply,
                )
                return "blocked"
            if await _close_reply(conn, relay_id, reply):
                logger.info("session_relay_reply_resumed relay=%s origin=%s",
                            relay_id[:8], origin_session_id[:8])
                return "delivered"
            return "held"
    finally:
        _active_relays.discard(relay_id)


async def _start_reply(relay_id: str, origin: str, reply: str, goal_id: str | None, *,
                       answer_id: str | None = None, blocked: bool = False,
                       recovery: bool = False) -> str:
    """판정까지만 기다리고, 발신 세션의 긴 턴은 주기 밖에서 끝낸다."""
    if origin in _recovering_origins or len(_recovering_origins) >= _RELAY_QUEUE_BATCH:
        return "held"
    _recovering_origins.add(origin)
    ready = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(_resume_blocked_reply(
        relay_id, origin, reply, goal_id, answer_id=answer_id, blocked=blocked,
        recovery=recovery, ready=ready,
    ))
    _running.add(task)

    def finished(done: asyncio.Task):
        _running.discard(done)
        _recovering_origins.discard(origin)
        if not done.cancelled() and done.exception() is not None:
            logger.warning("session_relay_reply_task_failed relay=%s error=%s",
                           relay_id[:8], type(done.exception()).__name__)

    task.add_done_callback(finished)
    try:
        await asyncio.wait((task, ready), timeout=_REPLY_DECISION_TIMEOUT_SEC,
                           return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        if not ready.done():
            task.cancel()
        raise
    if ready.done():
        return ready.result()
    if task.done():
        return task.result()
    logger.warning("session_relay_reply_decision_timeout relay=%s", relay_id[:8])
    task.cancel()
    return "held"


# ── 고아 pending 회수 ─────────────────────────────────────────────────────
#
# 2026-10-02 relay 9fe3c45c·b9c0ff35 가 대상 응답을 완성하고도 pending 으로 남아
# 물어본 세션에 회신이 안 갔다. `ask()` 가 띄운 `_run_relay` 는 프로세스 안
# 태스크라 블루그린 컷오버로 사라지고, 대상 응답은 execution_resume 스캐너가 다른
# 프로세스에서 **같은 execution_id 로** 이어 써 완성한다(chat_service
# `_resume_single_stream` → `_save_and_update_session` 이 streaming_placeholder 를
# 같은 execution_id 의 최종 메시지로 UPDATE). 그래서 relay 행에 execution_id 만
# 남겨 두면 어느 프로세스든 완성본을 되짚을 수 있다.
#
# 답은 execution_id 또는 relay_tag 로만 특정한다. "최근 assistant 메시지" 추정은
# 2026-09-14 에 무관한 답을 회신한 사고가 있어 쓰지 않는다.
_ORPHAN_AFTER_SEC = max(30, int(os.getenv("SESSION_RELAY_ORPHAN_AFTER_SEC", "120")))
# 실행 정보를 끝내 못 찾는 행을 포기하는 나이.
_ORPHAN_GIVEUP_SEC = max(_ORPHAN_AFTER_SEC, int(os.getenv("SESSION_RELAY_ORPHAN_GIVEUP_SEC", "1800")))
# 답이 없는 질문은 이 창 안에서만 찾는다. 완성된 회신은 창 밖에서도 도착 확인 후 종결한다.
_ORPHAN_MAX_AGE_HOURS = max(1, int(os.getenv("SESSION_RELAY_ORPHAN_MAX_AGE_HOURS", "6")))
_ORPHAN_BATCH = max(1, int(os.getenv("SESSION_RELAY_ORPHAN_BATCH", "50")))
# `_run_relay` 의 목록과 같아야 한다(tests/unit/test_session_relay.py 가 대조한다).
_NOT_ANSWER_INTENTS = frozenset({
    "streaming_placeholder", "stale_empty_placeholder", "_archived_partial",
    "interrupted_partial", "interruption_notice", "resume_failure_notice",
    "rate_limited",
})
_EXECUTION_IN_PROGRESS = ("running", "retrying")

# 대기열 나이 제한을 통과해 선점한 질문은 응답이 길어져도 회수한다.
_URGENT_REQUEST_SQL = """EXISTS (
    SELECT 1 FROM chat_messages m
    WHERE m.id = session_relay.request_message_id AND m.execution_id = session_relay.target_execution_id
      AND m.role='user' AND m.intent='interrupt_applied' AND m.content LIKE '[다른 세션의 긴급 지시 · %'
)"""
_ORPHAN_SELECT = (
    "SELECT id::text AS id, origin_session_id::text AS origin, "
    "target_session_id::text AS target, goal_id::text AS goal_id, question, "
    "{exec_col} AS target_execution_id, {urgent} AS urgent, created_at, "
    "error='urgent_unconfirmed' AS unconfirmed, "
    "extract(epoch FROM now() - created_at)::int AS age_sec "
    "FROM session_relay "
    "WHERE status = 'pending' AND pending_reply IS NULL "
    "AND created_at <= now() - ($1::int * interval '1 second') "
    "AND (created_at > now() - ($2::int * interval '1 hour') OR {urgent}) "
    "ORDER BY created_at ASC LIMIT $3"
)


async def _orphan_candidates(pool: Any) -> list:
    args = (_ORPHAN_AFTER_SEC, _ORPHAN_MAX_AGE_HOURS, _ORPHAN_BATCH)
    exec_col = "target_execution_id::text"
    try:
        return list(await pool.fetch(
            _ORPHAN_SELECT.format(exec_col=exec_col, urgent=_URGENT_REQUEST_SQL), *args))
    except Exception as exc:
        # 구형 스키마에서도 기록된 실행 id가 있으면 그대로 회수한다.
        if "request_message_id" not in str(exc):
            exec_col = "NULL::text"
        logger.info("session_relay_orphan_legacy_lookup error=%s", str(exc)[:120])
        return list(await pool.fetch(_ORPHAN_SELECT.format(exec_col=exec_col, urgent="FALSE"), *args))


async def _find_tagged_execution(pool: Any, relay: Dict[str, Any]) -> Optional[str]:
    """대상 세션에서 이 relay 의 표식이 붙은 user 메시지가 촉발한 실행 id."""
    rows = await pool.fetch(
        "SELECT m.content, te.id::text AS execution_id "
        "FROM chat_messages m "
        "JOIN chat_turn_executions te ON te.user_message_id = m.id "
        "WHERE m.session_id = $1::uuid AND m.role = 'user' "
        "AND m.created_at >= $2::timestamptz "
        "AND strpos(m.content, $3) > 0 "
        "ORDER BY m.created_at ASC, te.started_at DESC LIMIT 5",
        relay["target"], relay["created_at"], f"(relay_id={relay['id']})",
    )
    for row in rows:
        if _relay_id_from(row["content"]) == relay["id"].lower():
            return row["execution_id"]
    return None


async def _execution_answer(pool: Any, execution_id: str) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """(실행 상태, 답으로 쓸 수 있는 가장 최신 assistant 메시지). 재개 후 완성본도 같은 execution_id 다."""
    status = await pool.fetchval(
        "SELECT status FROM chat_turn_executions WHERE id = $1::uuid", execution_id,
    )
    rows = await pool.fetch(
        "SELECT id::text AS id, content, coalesce(intent,'') AS intent FROM chat_messages "
        "WHERE execution_id = $1::uuid AND role = 'assistant' ORDER BY created_at DESC",
        execution_id,
    )
    for row in rows:
        if (row["intent"] or "") not in _NOT_ANSWER_INTENTS and (row["content"] or "").strip():
            return status, dict(row)
    return status, None


async def _fail_orphan(pool: Any, relay: Dict[str, Any], method: str, detail: str) -> str:
    claimed = await pool.execute(
        "UPDATE session_relay SET status='failed', error='orphaned_no_answer' "
        "WHERE id=$1::uuid AND status='pending' AND pending_reply IS NULL",
        relay["id"],
    )
    if str(claimed).split()[-1] != "1":
        return "skipped"
    logger.warning("session_relay_orphan_failed relay=%s target=%s method=%s detail=%s",
                   relay["id"][:8], relay["target"][:8], method, detail)
    return "failed"


async def _original_answer(pool: Any, execution_id: str, content: str) -> str:
    """같은 실행에 붙은 긴급 회신의 실제 제목 앞까지만 원래 질문에 보낸다."""
    if "### 긴급 지시 회신 · " not in content:
        return content
    urgent_id = await pool.fetchval(
        f"SELECT id::text FROM session_relay WHERE target_execution_id=$1::uuid AND {_URGENT_REQUEST_SQL}",
        execution_id,
    )
    if not urgent_id:
        return content
    lines = content.splitlines(keepends=True)
    heading = urgent_reply_heading(urgent_id).strip()
    for i, line in enumerate(lines):
        if line.rstrip("\r\n") == heading:
            return "".join(lines[:i]).rstrip()
    return content


def _urgent_answer(content: str, relay_id: str, *, require_heading: bool = False) -> str:
    heading = urgent_reply_heading(relay_id).strip()
    lines = content.splitlines()
    if heading in lines:
        return "\n".join(lines[lines.index(heading) + 1:]).strip()
    if require_heading:
        return ""
    warning = "다른 답이 섞여 있을 수 있음\n\n"
    return warning + content[-(ANSWER_LIMIT - len(warning)):]


async def _reconcile_relay(pool: Any, relay: Dict[str, Any]) -> str:
    """고아가 된 pending 한 건을 처리한다. 반환: answered|failed|waiting|skipped."""
    relay_id = relay["id"]
    if relay_id in _active_relays:
        return "skipped"

    method = "execution_id"
    execution_id = relay.get("target_execution_id") or ""
    if not execution_id:
        method = "relay_tag"
        execution_id = await _find_tagged_execution(pool, relay) or ""
        if execution_id:
            await _record_target_execution(pool, relay_id, execution_id)

    if not execution_id:
        # 대상이 질문을 받았는지조차 알 수 없다. 대상이 바쁘면 그 실행일 수 있어 기다린다.
        if relay["age_sec"] >= _ORPHAN_GIVEUP_SEC and not await _target_is_busy(relay["target"]):
            return await _fail_orphan(pool, relay, method, "no_execution_found")
        return "waiting"

    status, found = await _execution_answer(pool, execution_id)
    if status in _EXECUTION_IN_PROGRESS:
        return "waiting"
    if not found:
        return await _fail_orphan(pool, relay, method, f"execution_status={status or 'missing'}")

    answer = found["content"]
    if relay.get("urgent"):
        answer = _urgent_answer(answer, relay_id, require_heading=bool(relay.get("unconfirmed")))
    else:
        answer = await _original_answer(pool, execution_id, answer)
    if not answer:
        return await _fail_orphan(pool, relay, method, "urgent_answer_empty")
    target_name = await pool.fetchval(
        "SELECT coalesce(role_key, title) FROM chat_sessions WHERE id = $1::uuid",
        relay["target"],
    ) or "담당"
    reply = _format_reply(target_name, relay["question"], answer, relay_id)
    outcome = await _start_reply(relay_id, relay["origin"], reply, relay["goal_id"],
                                 answer_id=found["id"])
    if outcome != "delivered":
        return "skipped"
    logger.info("session_relay_orphan_reclaimed relay=%s target=%s method=%s execution=%s chars=%d",
                relay_id[:8], relay["target"][:8], method, execution_id[:8], len(found["content"]))
    return "answered"


_reply_cursors: dict[bool, tuple[Any, str] | None] = {False: None, True: None}
_reply_expired_first = False
_REPLY_MIN_CHARS = 96
_REPLY_END_TAG = re.compile(r"\(relay_id=([0-9a-fA-F-]{36})\)\s*$")
_REPLY_HEADER = re.compile(r"^\s*📨\s+\*\*.*?의\s+답이\s+도착했습니다\*\*", re.DOTALL)


async def _pending_replies(pool: Any, expired: bool) -> list:
    """배달 창 안팎을 각각 순환하며 오래된 회신부터 읽는다."""
    sql = (
        "SELECT id::text AS id, origin_session_id::text AS origin, "
        "goal_id::text AS goal_id, pending_reply, created_at FROM session_relay "
        "WHERE status='pending' AND pending_reply IS NOT NULL "
    )
    # 같은 발신 세션의 연속 후보를 건너뛰어도 다른 세션까지 볼 수 있게 넓게 읽는다.
    sql += ("AND created_at < now() - ($2::int * interval '1 hour') " if expired else
            "AND created_at >= now() - ($2::int * interval '1 hour') ")
    args = [_ORPHAN_BATCH, _ORPHAN_MAX_AGE_HOURS]
    if _reply_cursors[expired]:
        sql += "AND (created_at, id) > ($3::timestamptz, $4::uuid) "
        args.extend(_reply_cursors[expired])
    return await pool.fetch(sql + "ORDER BY created_at, id LIMIT $1", *args)


def _normalized_text(content: str) -> str:
    return "".join(unicodedata.normalize("NFKC", content).split())


def _reply_body(content: str) -> str:
    """고정 머리말, 질문 인용, 다음 행동 안내를 제외한 실제 답만 비교한다."""
    if not _REPLY_HEADER.match(content):
        return ""
    body = re.split(r"\n[ \t]*\n", content, maxsplit=1)[-1]
    return _normalized_text(body).split("──이제할일──", 1)[0]


async def _reply_evidence(conn: Any, relay_id: str, origin: str,
                          reply: str, created_at: Any) -> str:
    # 지연 큐 소비자는 여러 회신을 한 user 메시지로 합칠 수 있다. 각 회신의 끝 표식만 인정한다.
    rows = await conn.fetch(
        "SELECT content, created_at, NULL AS state FROM chat_messages "
        "WHERE session_id=$1::uuid AND role='user' AND created_at >= $2::timestamptz "
        "AND (intent IN ('system_trigger', 'auto_reaction') OR intent IS NULL) "
        "AND content LIKE '%📨%' "
        "UNION ALL SELECT system_message, created_at, status FROM chat_deferred_reactions "
        "WHERE session_id=$1::uuid AND created_at >= $2::timestamptz "
        "AND system_message LIKE '%📨%'",
        origin, created_at,
    )
    untagged = []
    arrived = False
    uncertain = False
    for row in rows:
        for content in re.split(r"\n\n(?=📨 \*\*)", row["content"] or ""):
            if not _REPLY_HEADER.match(content):
                continue
            tag = _REPLY_END_TAG.search(content)
            if tag and tag.group(1).lower() != relay_id:
                continue
            if not tag:
                untagged.append((row, _reply_body(content)))
                continue
            if row["state"] is None:
                arrived = True
            elif row["state"] in ("pending", "claimed"):
                return "held"
            elif row["state"] != "failed":
                uncertain = True
    if arrived:
        return "closed"
    body = _reply_body(reply)
    if not body:
        return "held"
    for row, prefix in untagged:
        if not prefix or not body.startswith(prefix[:_REPLY_MIN_CHARS]):
            continue
        if len(prefix) < _REPLY_MIN_CHARS:
            uncertain = True
            continue
        if row["state"] is not None:
            uncertain |= row["state"] != "failed"
            continue
        peers = await conn.fetch(
            "SELECT r.pending_reply, m.content FROM session_relay r "
            "LEFT JOIN chat_messages m ON m.id=r.answer_message_id "
            "WHERE r.origin_session_id=$1::uuid AND r.id<>$2::uuid "
            "AND r.created_at <= $3::timestamptz "
            "AND (r.pending_reply IS NOT NULL OR m.id IS NOT NULL)",
            origin, relay_id, row["created_at"],
        )
        for peer in peers:
            other = (_reply_body(peer["pending_reply"]) if peer["pending_reply"]
                     else _normalized_text(peer["content"] or ""))
            if other.startswith(prefix[:_REPLY_MIN_CHARS]):
                return "held"
        arrived = True
    if arrived:
        return "closed"
    return "held" if uncertain else "deliver"


async def _recover_reply(conn: Any, relay_id: str, origin: str, reply: str) -> str:
    """잠금 뒤 최신 행을 확인한다. 이전 슬롯이 이미 닫은 후보는 건너뛴다."""
    row = await conn.fetchrow(
        "SELECT created_at, goal_id::text AS goal_id, "
        "created_at < now() - ($4::int * interval '1 hour') AS expired "
        "FROM session_relay WHERE id=$1::uuid AND status='pending' "
        "AND origin_session_id=$2::uuid AND pending_reply=$3",
        relay_id, origin, reply, _ORPHAN_MAX_AGE_HOURS,
    )
    if not row:
        return "held"
    evidence = await _reply_evidence(conn, relay_id, origin, reply, row["created_at"])
    if evidence == "closed":
        return "closed" if await _close_reply(conn, relay_id, reply) else "held"
    if evidence == "held":
        return "held"
    if await _relay_paused(row["goal_id"], relay_id):
        result = await conn.execute(
            "UPDATE session_relay SET status='blocked', error='goal_paused' "
            "WHERE id=$1::uuid AND status='pending' AND pending_reply=$2",
            relay_id, reply,
        )
        return "blocked" if result == "UPDATE 1" else "held"
    if row["expired"]:
        result = await conn.execute(
            "UPDATE session_relay SET status='failed', error='reply_expired_undelivered' "
            "WHERE id=$1::uuid AND status='pending' AND pending_reply=$2",
            relay_id, reply,
        )
        return "expired" if result == "UPDATE 1" else "held"
    return "deliver"


async def _reconcile_pending_replies(pool: Any, used_origins: set[str]) -> dict[str, int]:
    global _reply_expired_first
    counts = {"closed": 0, "delivered": 0, "expired": 0, "held": 0, "blocked": 0, "deferred": 0}
    groups = {expired: await _pending_replies(pool, expired) for expired in (False, True)}
    # 끝에 도달한 순환은 같은 주기에서 처음부터 다시 읽는다.
    for expired in (False, True):
        if not groups[expired] and _reply_cursors[expired] is not None:
            _reply_cursors[expired] = None
            groups[expired] = await _pending_replies(pool, expired)
    remaining = max(0, _RELAY_QUEUE_BATCH - len(used_origins))
    first = _reply_expired_first
    order = (first, not first)
    positions = {False: 0, True: 0}
    frozen = {False: False, True: False}
    expired_processed = False
    while any(positions[group] < len(groups[group]) for group in order):
        for group in order:
            index = positions[group]
            if index >= len(groups[group]):
                continue
            row = groups[group][index]
            positions[group] += 1
            rid = row["id"]
            origin = row["origin"]
            outcome = "held"
            if origin not in used_origins and len(used_origins) < _RELAY_QUEUE_BATCH:
                try:
                    outcome = await _start_reply(rid, origin, row["pending_reply"], row["goal_id"],
                                                 recovery=True)
                except Exception as exc:
                    logger.warning("session_relay_reply_recovery_error relay=%s error=%s",
                                   rid[:8], type(exc).__name__)
                used_origins.add(origin)
                expired_processed |= group
                if not frozen[group]:
                    _reply_cursors[group] = (row["created_at"], row["id"])
            else:
                # 건너뛴 첫 후보를 다음 주기에 다시 본다.
                frozen[group] = True
            counts[outcome] += 1
            logger.info("session_relay_reply_recovery relay=%s outcome=%s", rid[:8], outcome)
    for group in order:
        if not frozen[group] and len(groups[group]) < _ORPHAN_BATCH:
            _reply_cursors[group] = None
    if remaining and groups[False] and groups[True]:
        _reply_expired_first = not expired_processed
    if any(counts.values()):
        logger.info("session_relay_reply_recovery_summary", **counts)
    return counts


# Separate cursors keep the existing delivery recovery ordering unchanged.
_BACKLOG_BATCH = min(5, max(1, int(os.getenv("SESSION_RELAY_BACKLOG_BATCH", "5"))))
_BACKLOG_BUDGET_SEC = min(5.0, max(0.1, float(os.getenv("SESSION_RELAY_BACKLOG_BUDGET_SEC", "5"))))
_BACKLOG_ROW_TIMEOUT_SEC = max(0.01, float(os.getenv("SESSION_RELAY_BACKLOG_ROW_TIMEOUT_SEC", "1")))
_backlog_cursors: dict[str, tuple[Any, str] | None] = {"arrived": None, "unlinked": None}
_backlog_unlinked_first = False


async def _backlog_candidates(pool: Any, kind: str) -> list:
    cursor = _backlog_cursors[kind]
    condition = ("pending_reply IS NOT NULL" if kind == "arrived" else
                 "pending_reply IS NULL AND answer_message_id IS NULL "
                 "AND created_at < now() - ($2::int * interval '1 hour') "
                 f"AND coalesce(error, '') <> 'urgent_unconfirmed' AND NOT ({_URGENT_REQUEST_SQL}) "
                 f"AND {_GOAL_RUNNING_SQL}")
    args = [_BACKLOG_BATCH, _ORPHAN_MAX_AGE_HOURS]
    after = ""
    if cursor:
        after = " AND (created_at, id) > ($3::timestamptz, $4::uuid)"
        args.extend(cursor)
    # The unused age argument is still referenced for both query shapes.
    if kind == "arrived":
        condition += " AND $2::int > 0"
    return list(await pool.fetch(
        "SELECT id::text AS id, origin_session_id::text AS origin, "
        "target_session_id::text AS target, target_execution_id::text AS target_execution_id, "
        "pending_reply, created_at FROM session_relay WHERE status='pending' AND "
        + condition + after + " ORDER BY created_at, id LIMIT $1", *args))


def _has_reply_end_marker(content: str, relay_id: str) -> bool:
    for part in re.split(r"\n\n(?=📨 \*\*)", content or ""):
        tag = _REPLY_END_TAG.search(part)
        if _REPLY_HEADER.match(part) and tag and tag.group(1).lower() == relay_id.lower():
            return True
    return False


async def _marked_reply_arrived(conn: Any, relay_id: str, origin: str, created_at: Any) -> bool:
    marker = f"(relay_id={relay_id})"
    # Pending queue entries take precedence over a persisted message, as in _reply_evidence.
    held = await conn.fetch(
        "SELECT system_message AS content FROM chat_deferred_reactions "
        "WHERE session_id=$1::uuid AND created_at >= $2::timestamptz "
        "AND status IN ('pending', 'claimed') AND system_message LIKE $3",
        origin, created_at, f"%{marker}%",
    )
    if any(_has_reply_end_marker(row["content"], relay_id) for row in held):
        return False
    for recent in (True, False):
        bound = ("AND created_at < $2::timestamptz + interval '6 hours' " if recent else
                 "AND created_at >= $2::timestamptz + interval '6 hours' ")
        rows = await conn.fetch(
            "SELECT content FROM chat_messages WHERE session_id=$1::uuid AND role='user' "
            "AND created_at >= $2::timestamptz " + bound +
            "AND (intent IN ('system_trigger', 'auto_reaction') OR intent IS NULL) "
            "AND content LIKE $3", origin, created_at, f"%{marker}%",
        )
        if any(_has_reply_end_marker(row["content"], relay_id) for row in rows):
            return True
    return False


async def _close_arrived_backlog_row(pool: Any, row: Any) -> str:
    rid = row["id"]
    if rid in _active_relays:
        return "skipped"
    async with _reply_guard(pool, rid, recovery=True) as conn:
        if conn is None or rid in _active_relays:
            return "skipped"
        async with conn.transaction():
            current = await conn.fetchrow(
                "SELECT created_at FROM session_relay WHERE id=$1::uuid "
                "AND status='pending' AND origin_session_id=$2::uuid AND pending_reply=$3",
                rid, row["origin"], row["pending_reply"],
            )
            if not current:
                return "skipped"
            arrived = await _marked_reply_arrived(conn, rid, row["origin"], current["created_at"])
            if arrived and await _close_reply(conn, rid, row["pending_reply"]):
                return "arrived"
            return "skipped"


async def _close_unlinked_backlog_row(pool: Any, row: Any) -> str:
    rid = row["id"]
    if rid in _active_relays:
        return "skipped"
    async with _reply_guard(pool, rid, recovery=True) as conn:
        if conn is None or rid in _active_relays:
            return "skipped"
        async with conn.transaction():
            current = await conn.fetchrow(
                "SELECT id::text AS id, target_session_id::text AS target, "
                "target_execution_id::text AS target_execution_id, goal_id::text AS goal_id, "
                "created_at FROM session_relay "
                "WHERE id=$1::uuid AND status='pending' AND pending_reply IS NULL "
                "AND answer_message_id IS NULL "
                "AND created_at < now() - ($2::int * interval '1 hour') "
                f"AND coalesce(error, '') <> 'urgent_unconfirmed' AND NOT ({_URGENT_REQUEST_SQL}) "
                f"AND {_GOAL_RUNNING_SQL}",
                rid, _ORPHAN_MAX_AGE_HOURS,
            )
            if not current:
                return "skipped"
            current = dict(current)
            execution = current["target_execution_id"] or await _find_tagged_execution(conn, current)
            answer = None
            if execution:
                status, answer = await _execution_answer(conn, execution)
                if status in _EXECUTION_IN_PROGRESS:
                    return "skipped"
            elif await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM chat_turn_executions WHERE session_id=$1::uuid "
                "AND started_at >= $2::timestamptz "
                "AND started_at <= $2::timestamptz + ($3::int * interval '1 hour') "
                "AND status IN ('running', 'retrying'))",
                current["target"], current["created_at"], _ORPHAN_MAX_AGE_HOURS,
            ):
                return "skipped"
            if current.get("goal_id") and await conn.fetchval(
                "SELECT paused_at IS NOT NULL FROM goals WHERE id=$1::uuid FOR SHARE",
                current["goal_id"],
            ):
                return "skipped"
            result = await conn.execute(
                "UPDATE session_relay SET status='failed', error=$2, answer_message_id=$3::uuid "
                "WHERE id=$1::uuid AND status='pending' AND pending_reply IS NULL "
                "AND answer_message_id IS NULL "
                "AND coalesce(error, '') <> 'urgent_unconfirmed' "
                f"AND NOT ({_URGENT_REQUEST_SQL}) AND {_GOAL_RUNNING_SQL}",
                rid, "reply_expired_undelivered" if answer else "orphan_expired_unlinked",
                answer["id"] if answer else None,
            )
            return ("with_answer" if answer else "no_answer") if result == "UPDATE 1" else "skipped"


async def _finish_row_task(task):
    # Re-cancelling during asyncpg close can leave the connection and its lock open.
    # Wait for the first cancellation's cleanup even if the caller is cancelled.
    if not task.done():
        task.cancel()
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
    if not task.cancelled():
        task.exception()
    if interrupted:
        raise asyncio.CancelledError


async def _reconcile_recovery_backlog(pool: Any) -> dict[str, int]:
    global _backlog_unlinked_first
    counts = {"arrived": 0, "no_answer": 0, "with_answer": 0, "skipped": 0, "timeout": 0}
    order = ("unlinked", "arrived") if _backlog_unlinked_first else ("arrived", "unlinked")
    _backlog_unlinked_first = not _backlog_unlinked_first
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BACKLOG_BUDGET_SEC
    try:
        async with asyncio.timeout_at(deadline):
            for kind in order:
                try:
                    rows = await _backlog_candidates(pool, kind)
                    if not rows and _backlog_cursors[kind] is not None:
                        _backlog_cursors[kind] = None
                        rows = await _backlog_candidates(pool, kind)
                except Exception as exc:
                    logger.warning("session_relay_backlog_scan_error kind=%s error=%s",
                                   kind, type(exc).__name__)
                    continue
                for row in rows:
                    # Advance before starting: a timeout or lost connection must not pin the cursor.
                    _backlog_cursors[kind] = (row["created_at"], row["id"])
                    operation = (_close_arrived_backlog_row(pool, row) if kind == "arrived"
                                 else _close_unlinked_backlog_row(pool, row))
                    task = asyncio.create_task(operation)
                    try:
                        timeout = min(_BACKLOG_ROW_TIMEOUT_SEC, _BACKLOG_BUDGET_SEC / 2)
                        done, _ = await asyncio.wait({task}, timeout=timeout)
                        if not done:
                            counts["timeout"] += 1
                        elif task.cancelled():
                            counts["skipped"] += 1
                        else:
                            counts[task.result()] += 1
                    except Exception as exc:
                        counts["skipped"] += 1
                        logger.warning("session_relay_backlog_row_error relay=%s error=%s",
                                       row["id"][:8], type(exc).__name__)
                    finally:
                        await _finish_row_task(task)
    except TimeoutError:
        counts["timeout"] += 1
    except Exception as exc:
        logger.warning("session_relay_backlog_scan_error error=%s", type(exc).__name__)
    logger.info("session_relay_backlog_summary", **counts)
    return counts


async def reconcile_orphan_relays() -> dict[str, int]:
    """실행 태스크가 사라진 pending relay 를 대상 실행의 답으로 회신하거나 실패로 닫는다."""
    from app.core.db_pool import get_pool
    from app.services import chat_service

    pool = get_pool()
    counts = {"answered": 0, "failed": 0, "waiting": 0, "skipped": 0}
    used_origins: set[str] = set()
    if not chat_service._is_local_active_api_slot():
        return {**counts, "closed": 0, "delivered": 0, "expired": 0, "held": 0,
                "blocked": 0, "deferred": 0}
    for relay in await _orphan_candidates(pool):
        try:
            if relay["origin"] in used_origins or len(used_origins) >= _RELAY_QUEUE_BATCH:
                counts["skipped"] += 1
                continue
            outcome = await _reconcile_relay(pool, dict(relay))
            counts[outcome] += 1
            if outcome == "answered":
                used_origins.add(relay["origin"])
        except Exception as exc:
            # 한 건의 실패로 나머지 회수가 멈추면 안 된다.
            logger.warning("session_relay_orphan_error relay=%s error=%s",
                           str(relay["id"])[:8], type(exc).__name__)
    counts.update(await _reconcile_pending_replies(pool, used_origins))
    await _reconcile_recovery_backlog(pool)
    return counts


async def dispatch_queued_relays() -> Dict[str, int]:
    """대상이 한가해진 대기 질문을 배달한다.

    한 번에 여러 건을 같은 대상에 보내지 않는다 — 배달하는 순간 그 대상은
    바빠지고, 두 번째 건이 진행 중인 답변을 밀어낸다. 대상당 한 건만 집는다.
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    sent = 0
    expired = 0

    # 너무 묵은 것은 버린다. 여섯 시간 전 질문을 지금 보내면 맥락이 달라져
    # 엉뚱한 답이 온다 — 답이 없는 것보다 나쁘다.
    #
    # 목표 멈춤(2026-09-29)으로 멈춰 둔 것도 같은 기준이다. 멈춘 **동안만**
    # 만료를 미루고, 풀리는 순간 나이가 넘은 것은 배달하기 전에 여기서
    # 버린다(이 UPDATE 가 배달보다 먼저 돈다). 멈춘 채 버려진 목표에 쌓이지
    # 않도록 `_RELAY_PAUSED_MAX_AGE_HOURS` 를 넘으면 멈춤과 무관하게 버린다.
    # 멈춤으로 붙잡아 둔 회신(`blocked` + `pending_reply`)도 같은 규칙이다.
    exp = await pool.execute(
        "UPDATE session_relay r SET status='failed', pending_reply=NULL, "
        "error = CASE WHEN r.status='blocked' "
        "  THEN 'reply_expired: 목표 멈춤 동안 회신이 오래 묵음' "
        "  ELSE 'queue_expired: 대상이 오래 바빠 배달 못 함' END "
        "WHERE r.status IN ('queued', 'blocked') "
        "AND ((r.created_at <= now() - ($1::int * interval '1 hour') "
        "      AND NOT EXISTS (SELECT 1 FROM goals g WHERE g.id = r.goal_id "
        "                      AND g.paused_at IS NOT NULL)) "
        "     OR r.created_at <= now() - ($2::int * interval '1 hour'))",
        _RELAY_QUEUE_MAX_AGE_HOURS, _RELAY_PAUSED_MAX_AGE_HOURS,
    )
    try:
        expired = int(str(exp).split()[-1])
    except (ValueError, IndexError):
        expired = 0

    # 멈춤이 풀린 목표의 회신을 질문 재실행 없이 재개한다.
    #
    # 멈춘 목표는 SQL 에서 거른다 — 루프에서 거르면 같은 조회를 회신마다
    # 한 번 더 한다. 물어본 세션당 한 건씩만 집어, 멈춤이 풀린 순간 한
    # 세션에 회신이 몰려 들어가지 않게 한다. 배달은 스트림이 끝날 때까지
    # 걸리므로 사이클에서 기다리지 않고 따로 띄운다(`_resume_blocked_reply`).
    replies = await pool.fetch(
        """
        SELECT DISTINCT ON (r.origin_session_id)
               r.id::text AS id, r.origin_session_id::text AS origin,
               r.goal_id::text AS goal_id, r.pending_reply
          FROM session_relay r
         WHERE r.status = 'blocked' AND r.pending_reply IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM goals g WHERE g.id = r.goal_id
                           AND g.paused_at IS NOT NULL)
         ORDER BY r.origin_session_id, r.created_at ASC
         LIMIT $1
        """,
        _RELAY_QUEUE_BATCH,
    )
    for reply in replies:
        try:
            if await _target_is_busy(reply["origin"]):
                continue
            outcome = await _start_reply(
                reply["id"], reply["origin"], reply["pending_reply"], reply["goal_id"],
                blocked=True,
            )
            if outcome == "delivered":
                sent += 1
        except Exception as exc:
            # 한 건의 실패로 사이클 전체(만료·대기열 배달)가 멈추면 안 된다.
            logger.warning("session_relay_reply_resume_error relay=%s error=%s",
                           reply["id"][:8], type(exc).__name__)

    # 멈춘 목표의 질문은 SQL 에서 거른다. 루프에서 `continue` 로 건너뛰면
    # DISTINCT ON 이 대상당 가장 오래된 한 건만 집으므로, 멈춘 목표의 질문
    # 한 건이 그 대상에게 가는 다른 목표·목표 없는 질문을 전부 막는다.
    rows = await pool.fetch(
        f"""
        SELECT id, origin, target, question, context, goal_id FROM (
            SELECT DISTINCT ON (target_session_id)
                   id::text AS id, origin_session_id::text AS origin, target_session_id::text AS target,
                   question, to_jsonb(session_relay)->>'context' AS context, goal_id::text AS goal_id,
                   created_at, id AS sort_id
              FROM session_relay
             WHERE status = 'queued'
               AND {_GOAL_RUNNING_SQL}
             ORDER BY target_session_id, created_at ASC, id ASC
        ) candidates
        ORDER BY created_at ASC, sort_id ASC
        LIMIT $1
        """,
        _RELAY_QUEUE_SCAN_LIMIT,
    )
    questions_sent = 0
    for r in rows:
        if questions_sent >= _RELAY_QUEUE_BATCH:
            break
        if await _target_is_busy(r["target"]):
            continue
        async with _pair_guard(pool, r["origin"], r["target"]) as conn:
            # ask 와 같은 2시간 창의 pending 만 보호한다. 반대 방향도 같은 쌍이다.
            if await _pair_delivery_blocked(conn, r["origin"], r["target"], r["id"]):
                continue
            # 후보 조회 후 정정된 목표는 다음 주기에 다시 선별한다.
            claimed = await conn.execute(
                "UPDATE session_relay SET error=NULL, status='pending' WHERE id=$1::uuid AND status='queued' "
                f"AND goal_id IS NOT DISTINCT FROM $2::uuid AND {_GOAL_RUNNING_SQL}",
                r["id"], r["goal_id"],
            )
            if str(claimed).split()[-1] != "1":
                continue

        origin = await pool.fetchrow(
            "SELECT title, coalesce(role_key,'') AS role_key FROM chat_sessions WHERE id = $1::uuid",
            r["origin"],
        )
        tgt_role = await pool.fetchval(
            "SELECT coalesce(role_key,'') FROM chat_sessions WHERE id = $1::uuid", r["target"]
        )
        prompt = _build_question(
            origin["title"] if origin else "", origin["role_key"] if origin else "",
            r["origin"], tgt_role or "", r["question"], r.get("context") or "", r["id"],
        )
        task = asyncio.create_task(
            _run_relay(r["id"], r["target"], prompt, r["origin"], r["question"], r["goal_id"])
        )
        _running.add(task)
        task.add_done_callback(_running.discard)
        sent += 1
        questions_sent += 1
        logger.info("session_relay_queue_dispatched relay=%s target=%s",
                    r["id"][:8], r["target"][:8])

    # 위에서 띄운 태스크가 `_active_relays` 에 오른 뒤 보도록 맨 끝에 둔다.
    reclaimed = 0
    orphan_failed = 0
    try:
        orphans = await reconcile_orphan_relays()
        reclaimed, orphan_failed = orphans["answered"], orphans["failed"]
    except Exception as exc:
        logger.warning("session_relay_orphan_sweep_error error=%s", type(exc).__name__)

    if sent or expired or reclaimed or orphan_failed:
        logger.info("session_relay_queue_swept sent=%d expired=%d reclaimed=%d orphan_failed=%d",
                    sent, expired, reclaimed, orphan_failed)
    return {"sent": sent, "expired": expired, "reclaimed": reclaimed, "orphan_failed": orphan_failed}


# ── 단방향 알림 ────────────────────────────────────────────────────────────
#
# 2026-09-29 CEO 지시: 텔레그램을 알림에서 빼고 담당 세션이 알림을 받아
# 조치하게 한다. 그런데 들어갈 길이 `ask()` 하나뿐이었다 — 왕복(질문→답변
# 완성) 모델이라 답이 완성되지 않으면 failed 로 남는다. 실측 530건 중
# failed 234 / pending 232 / answered 61(11.5%). 알림은 답이 필요 없는데
# 이 길에 태우면 영구히 failed/pending 으로 쌓인다.
#
# 그래서 길을 따로 낸다. `_run_relay`(답 대기·hop 증가)를 타지 않고,
# 넣는 방식만 `_deliver_answer` 를 그대로 쓴다(대상이 응답 중이면 기다림).
#
# 외부 cron 에는 발신 세션이 없다. `origin_session_id` NOT NULL 은 그대로
# 두고 워크스페이스마다 시스템 발신 세션 하나를 확보해 재사용한다.

NOTIFY_SENDER_ROLE_KEY = "SystemNotifier"
NOTIFY_SENDER_TITLE = "시스템 알림 발신"
NOTIFY_SEVERITIES = ("info", "warn", "critical")
NOTIFY_DEDUP_MIN = max(1, int(os.getenv("SESSION_NOTIFY_DEDUP_MIN", "30")))
NOTIFY_BODY_LIMIT = max(200, int(os.getenv("SESSION_NOTIFY_BODY_CHARS", "4000")))

# 지시서는 'delivered' 를 원했지만 DB 에 `session_relay_status_chk`
# (queued|pending|answered|failed|blocked) 가 걸려 있어 그 값은 INSERT 가
# 거부된다. 스키마 변경은 이번 범위에서 금지라 기존 종결 상태 'answered'
# 로 기록하고, 알림 행은 hop=0 · 발신자 SystemNotifier · 질문 머리
# "[알림:" 으로 구분한다. 제약을 넓히면 이 상수만 바꾸면 된다.
NOTIFY_STATUS_DELIVERED = os.getenv("SESSION_NOTIFY_STATUS_DELIVERED", "answered")


def _notify_question(severity: str, title: str, body: str, source: str,
                     dedup_key: Optional[str]) -> str:
    text = f"[알림:{severity}] {title.strip()}\n{(body or '').strip()[:NOTIFY_BODY_LIMIT]}\n(source={source.strip()})"
    if dedup_key:
        # 중복 판정 표식. 본문을 자른 뒤에 붙여서 잘려 나가지 않게 한다.
        text += f"\n(dedup={dedup_key.strip()})"
    return text


def _notify_content(question: str) -> str:
    return (
        f"{question}\n\n"
        "── 이 알림은 단방향입니다 ──\n"
        "발신자는 답을 기다리지 않습니다. 담당 범위에서 확인하고 필요한 조치를 하세요. "
        "조치가 필요 없다고 판단하면 그 이유를 한 줄로 남기세요."
    )


async def _notify_workspace(target: str, workspace_id: Optional[str],
                            tenant_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """알림을 넣을 워크스페이스를 정한다. (workspace_id, 실패 사유) 를 돌려준다.

    `_resolve_target` 은 발신 세션의 워크스페이스 안에서만 찾으므로 발신
    세션을 고르기 전에 워크스페이스가 정해져 있어야 한다.
    """
    from app.core.db_pool import get_pool

    pool = get_pool()
    tenant = (tenant_id or "").strip() or None
    t = (target or "").strip()

    if workspace_id:
        ws = await pool.fetchval(
            "SELECT id::text FROM chat_workspaces WHERE id = $1::uuid "
            "AND ($2::uuid IS NULL OR tenant_id = $2::uuid)",
            workspace_id, tenant,
        )
        return (ws, None) if ws else (None, "workspace_not_found")

    if _UUID_RE.match(t):
        ws = await pool.fetchval(
            "SELECT workspace_id::text FROM chat_sessions WHERE id = $1::uuid "
            "AND ($2::uuid IS NULL OR tenant_id = $2::uuid)",
            t, tenant,
        )
        return (ws, None) if ws else (None, "target_not_found")

    # 역할 키 또는 한글 별칭을 가진 세션이 있는 워크스페이스가 하나뿐이면 그것.
    # 여럿이면 고르지 않는다 — 다른 프로젝트 담당에게 알림이 가는 것이
    # 안 가는 것보다 나쁘다.
    rows = await pool.fetch(
        """
        SELECT DISTINCT s.workspace_id::text AS workspace_id
        FROM chat_sessions s
        WHERE s.role_key IS NOT NULL
          AND s.role_key <> $3
          AND ($2::uuid IS NULL OR s.tenant_id = $2::uuid)
          AND (
              s.role_key = $1
              OR EXISTS (
                  SELECT 1 FROM prompt_assets a
                  WHERE a.enabled AND a.role_scope @> ARRAY[$1]::text[]
                    AND a.role_scope @> ARRAY[s.role_key]::text[]
              )
          )
        """,
        t, tenant, NOTIFY_SENDER_ROLE_KEY,
    )
    ids = [r["workspace_id"] for r in rows]
    if len(ids) == 1:
        return ids[0], None
    if len(ids) > 1:
        return None, "workspace_ambiguous"
    return None, "target_not_found"


async def _system_sender_session(workspace_id: str) -> str:
    """워크스페이스의 시스템 발신 세션을 확보한다. 있으면 재사용한다."""
    from app.core.db_pool import get_pool

    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 동시에 두 요청이 와도 한 행만 만든다.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                f"session_notify_sender:{workspace_id}",
            )
            sid = await conn.fetchval(
                "SELECT id::text FROM chat_sessions WHERE workspace_id = $1::uuid "
                "AND role_key = $2 ORDER BY created_at ASC LIMIT 1",
                workspace_id, NOTIFY_SENDER_ROLE_KEY,
            )
            if sid:
                return sid
            return await conn.fetchval(
                "INSERT INTO chat_sessions (workspace_id, title, role_key) "
                "VALUES ($1::uuid, $2, $3) RETURNING id::text",
                workspace_id, NOTIFY_SENDER_TITLE, NOTIFY_SENDER_ROLE_KEY,
            )


async def _run_notify(relay_id: str, target_session_id: str, content: str) -> None:
    """대상 인박스에 넣는다. 답은 기다리지 않는다 — 회신도, hop 증가도 없다."""
    from app.core.db_pool import get_pool

    try:
        await _deliver_answer(target_session_id, content)
    except Exception as exc:
        logger.warning("session_notify_failed relay=%s error=%s", relay_id[:8], str(exc)[:200])
        try:
            await get_pool().execute(
                "UPDATE session_relay SET status='failed', error=$2 WHERE id=$1::uuid",
                relay_id, str(exc)[:500],
            )
        except Exception:
            pass


async def notify(target: str, title: str, body: str, severity: str, source: str,
                 dedup_key: Optional[str] = None, workspace_id: Optional[str] = None,
                 tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """담당 세션에 단방향 알림을 넣는다.

    대상을 못 찾아도 예외를 던지지 않는다 — 호출자(cron)가 로그로 알 수
    있게 `delivered=False` 와 사유를 돌려준다.
    """
    from app.core.db_pool import get_pool

    result: Dict[str, Any] = {"delivered": False, "target_session_id": None,
                              "relay_id": None, "reason": None}
    if severity not in NOTIFY_SEVERITIES:
        result["reason"] = "invalid_severity"
        return result

    ws, why = await _notify_workspace(target, workspace_id, tenant_id)
    if not ws:
        result["reason"] = why or "target_not_found"
        return result

    sender = await _system_sender_session(ws)
    tgt = await _resolve_target(target, sender)
    if tgt and tgt.get("ambiguous"):
        # 알림을 아무 쪽에나 보내지 않는다 — 호출자(cron)가 로그로 알 수 있게 사유만 남긴다.
        logger.warning("session_notify_ambiguous_target target=%s stage=%s n=%d",
                       str(target)[:40], tgt.get("stage"), len(tgt.get("candidates") or []))
        result["reason"] = "ambiguous_target"
        return result
    if not tgt or tgt.get("workspace_id") != ws:
        result["reason"] = "target_not_found"
        return result
    if tgt["id"] == sender:
        # 발신 세션 자신이 걸리면 알림이 허공에 간다.
        result["reason"] = "target_not_found"
        return result
    result["target_session_id"] = tgt["id"]

    question = _notify_question(severity, title, body, source, dedup_key)
    marker = f"\n(dedup={dedup_key.strip()})" if dedup_key else None

    pool = get_pool()
    relay_id = str(uuid.uuid4())
    async with pool.acquire() as conn:
        async with conn.transaction():
            if marker:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"session_notify_dedup:{tgt['id']}:{dedup_key}",
                )
                dup = await conn.fetchval(
                    "SELECT id::text FROM session_relay "
                    "WHERE origin_session_id = $1::uuid AND target_session_id = $2::uuid "
                    "AND hop = 0 AND status <> 'failed' "
                    "AND created_at > now() - ($3::int * interval '1 minute') "
                    "AND right(question, length($4)) = $4 "
                    "ORDER BY created_at DESC LIMIT 1",
                    sender, tgt["id"], NOTIFY_DEDUP_MIN, marker,
                )
                if dup:
                    logger.info("session_notify_deduplicated relay=%s target=%s key=%s",
                                dup[:8], tgt["id"][:8], dedup_key[:60])
                    result["relay_id"] = dup
                    result["reason"] = "deduplicated"
                    return result
            await conn.execute(
                "INSERT INTO session_relay "
                "(id, origin_session_id, target_session_id, hop, question, status, answered_at) "
                "VALUES ($1::uuid, $2::uuid, $3::uuid, 0, $4, $5, now())",
                relay_id, sender, tgt["id"], question, NOTIFY_STATUS_DELIVERED,
            )

    task = asyncio.create_task(_run_notify(relay_id, tgt["id"], _notify_content(question)))
    _running.add(task)
    task.add_done_callback(_running.discard)

    logger.info("session_notify_sent relay=%s target=%s severity=%s source=%s",
                relay_id[:8], tgt["id"][:8], severity, source[:60])
    result.update(delivered=True, relay_id=relay_id)
    return result
