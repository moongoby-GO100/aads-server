"""결정 없이 만료된 승인을 요청 세션의 [P1] TODO 로 되돌린다.

승인 카드가 아무 결정 없이 기한을 넘기면 approval_expiry 가 `decision='expired'` 로 닫는다.
그 뒤 요청한 세션에는 흔적이 남지 않아 "그 작업은 어떻게 됐지" 가 조용히 사라진다.
이 주기 작업이 그 만료를 세션의 열린 TODO 로 올린다.

묶기 규칙 (정본)
  * 그룹 키 = (요청 세션, 작업키). 작업키가 비어 있으면 승인 id 로 대체한다 — 키가 없는 승인끼리
    서로 무관하므로 합치지 않는다.
  * 그룹마다 decided_at 이 가장 최근인 만료 1건이 '대표', 나머지는 '대체됨'.
  * 대표보다 뒤에 같은 세션·같은 작업키로 approved/rejected/notified 결정이 났으면 그 그룹은 '해결됨'.
    (빈 작업키 그룹에는 해당 없음.)

TODO 처리
  * 미해결 그룹의 대표: 열린·닫힌 TODO 가 모두 없을 때만 pending 으로 새로 만든다. 이미 있으면 다시
    쓰지 않는다(사람이 바꾼 제목·상태를 덮어쓰지 않는다).
  * 대체된 만료의 열린 TODO, 해결된 그룹의 모든 열린 TODO 는 completed 로 닫는다.
  * 사람이 completed/skipped 로 바꾼 TODO 는 다시 열지 않는다(preserve_terminal).
  * 세션당 열린 TODO 는 per_session_cap 건까지 — 위 두 닫기를 끝낸 뒤 센다.

대상 조회는 사이클당 1회, 상한 없이 한다. 상한으로 먼저 자르면 묶기 전에 오래된 critical 이 빠진다.
범위는 lookback 으로 이미 제한된다. SQL 의 정규식은 거친 필터일 뿐, UUID 최종 판정은 Python 이 한다.

이월 멤버 (lookback 밖 승인에 매달린 열린 TODO)
  * lookback 은 '새로 TODO 를 만들 후보'의 범위다. 이미 열린 TODO 는 그 승인이 lookback 밖이어도 정리 대상이다.
  * 열린 TODO 가 가리키는 승인 중 lookback 후보가 아닌 것을 1회 일괄 조회해(기간 하한·건수 상한 없음) 그룹의
    멤버로 합친다. 대표·대체됨·해결됨 판정은 합친 그룹 기준이다.
  * 이월 멤버만 있는 사이클도 돈다(후보 0건이어도 조기 반환하지 않는다). 'candidates' 는 lookback 후보 수,
    'carried' 는 이월 멤버 수다.
  * 열린 TODO 의 approval_id 가 정규형 UUID 가 아니면 그 TODO 는 건너뛴다 — 섞여도 ::uuid[] 캐스트가 사이클 전체를 죽이지 않는다.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from app.core.db_pool import get_pool
from app.services.approval_expiry import EXPIRED_REASON
from app.services.chat_todo_service import _normalize_metadata
from app.services.runner_todo_sync import _save

logger = logging.getLogger(__name__)

FLAG_KEY = "expired_approval_todos"
SOURCE = "expired_approval"
KIND = "expired_approval"
PRIORITY = "P1"
OPEN_STATUSES = ("pending", "in_progress")
RESOLVING_DECISIONS = ("approved", "rejected", "notified")
EXPIRY_NOTE = "결정 없이 만료됨 — 아직 필요하면 다시 요청하고, 필요 없으면 건너뜀 처리"

_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtext('expired_approval_todos'))"

_FLAG_SQL = "SELECT enabled FROM feature_flags WHERE flag_key = $1"

# 후보: 상한 없음. requested_by 정규식은 거친 필터이고 최종 판정은 Python(uuid.UUID).
_CANDIDATE_SQL = """
SELECT id, requested_by, work_key, action_summary, risk_level, gate_source, decided_at
  FROM agent_permission_requests
 WHERE decision = 'expired'
   AND reason = $1
   AND decided_at >= $2
   AND gate_source <> 'goal_workflow'
   AND requested_by ~ '^[0-9a-fA-F-]{36}$'
 ORDER BY decided_at DESC, id
"""

# 이월 멤버: lookback 밖으로 밀려났지만 열린 TODO 가 매달려 있는 만료 승인. 기간 하한·건수 상한 없음 —
# 범위는 "열린 TODO 가 가리키는 id" 로 이미 제한된다. 열 목록은 _CANDIDATE_SQL 과 같아야
# 같은 헬퍼(_to_candidates)로 후보 dict 가 된다. id 는 정규형 UUID 만 넘긴다(::uuid[] 캐스트 오류 방지).
_CARRIED_SQL = """
SELECT id, requested_by, work_key, action_summary, risk_level, gate_source, decided_at
  FROM agent_permission_requests
 WHERE id = ANY($1::uuid[])
   AND decision = 'expired'
   AND reason = $2
 ORDER BY decided_at DESC, id
"""

_SESSION_SQL = "SELECT id FROM chat_sessions WHERE id = ANY($1::uuid[])"

# 해결 판정용 결정 일괄 조회. 세션·작업키·시각의 정확한 비교는 Python 이 한다.
_RESOLVED_SQL = """
SELECT id, requested_by, work_key, created_at
  FROM agent_permission_requests
 WHERE decision IN ('approved', 'rejected', 'notified')
   AND lower(requested_by) = ANY($1::text[])
   AND created_at > $2
 ORDER BY created_at, id
"""

# 열린 TODO 전부(세션 상한 계산용) + 후보 승인에 매달린 TODO(닫힌 것 포함, 재생성 방지용).
_TODO_SQL = """
SELECT id, session_id, title, status, metadata, created_at
  FROM chat_todo_items
 WHERE source = $1
   AND (status IN ('pending', 'in_progress')
        OR metadata->>'approval_id' = ANY($2::text[]))
 ORDER BY created_at, id
"""


def _empty(**extra) -> dict:
    out = {"enabled": True, "candidates": 0, "carried": 0, "created": 0, "resolved": 0, "superseded": 0,
           "capped": 0}
    out.update(extra)
    return out


def _session_of(raw) -> str | None:
    """requested_by 가 정확한 UUID 문자열이면 소문자 정규형, 아니면 None."""
    text = str(raw or "").strip().lower()
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError, TypeError):
        return None
    # uuid.UUID 는 하이픈 위치가 어긋난 문자열도 받아 준다 — 같은 세션을 두 문자열로 세지 않도록 정규형만 허용.
    return text if str(parsed) == text else None


def _title_of(summary, approval_id: str) -> str:
    lines = str(summary or "").strip().splitlines()
    first = lines[0].strip()[:60] if lines else ""
    return f"[{PRIORITY}] 만료 승인 재판단: {first or '(요약 없음)'} ({approval_id[:8]})"


async def _flag_enabled(conn) -> bool | None:
    """feature_flags 스위치. 행이 없으면 켜짐(True), 조회가 실패하면 None — 켜짐으로 가정하지 않는다."""
    try:
        row = await conn.fetchrow(_FLAG_SQL, FLAG_KEY)
    except Exception as exc:  # noqa: BLE001 — 테이블 없음·연결 오류 모두 이번 사이클을 건너뛴다.
        logger.warning("expired_approval_todos_flag_lookup_failed error=%s", exc)
        return None
    return True if row is None else bool(row["enabled"])


async def _to_candidates(conn, rows) -> list[dict]:
    """만료 승인 행 → 후보 dict. lookback 후보와 이월 멤버가 같은 규칙(세션 정규형·존재 확인·그룹 키)을 쓴다."""
    cands = []
    for row in rows:
        sid = _session_of(row["requested_by"])
        if sid is None or row["decided_at"] is None:
            continue
        work_key = str(row["work_key"] or "")
        approval_id = str(row["id"]).lower()
        cands.append({
            "id": approval_id,
            "sid": sid,
            "work_key": work_key,
            # 빈 작업키는 승인 id 로 대체한다 — 서로 무관한 승인을 합치지 않는다.
            "group": (sid, True, work_key) if work_key.strip() else (sid, False, approval_id),
            "summary": row["action_summary"],
            "risk_level": str(row["risk_level"] or "").strip().lower(),
            "gate_source": row["gate_source"],
            "decided_at": row["decided_at"],
        })
    if not cands:
        return []
    live = {str(r["id"]).lower() for r in await conn.fetch(_SESSION_SQL, sorted({c["sid"] for c in cands}))}
    return [c for c in cands if c["sid"] in live]


async def _load_candidates(conn, *, cutoff) -> list[dict]:
    return await _to_candidates(conn, await conn.fetch(_CANDIDATE_SQL, EXPIRED_REASON, cutoff))


async def _load_carried(conn, approval_ids) -> list[dict]:
    """열린 TODO 가 가리키는 만료 승인을 lookback 과 무관하게 1회 일괄 조회한다.

    approval_id 는 TODO metadata 의 자유 문자열이다. 정규형 UUID 가 아닌 것이 하나라도 섞이면 ``$1::uuid[]``
    캐스트가 쿼리 전체를 실패시키므로, 정규형만 남기고 나머지는 건너뛴다(그 TODO 는 그대로 둔다).
    """
    ids = sorted({sid for sid in map(_session_of, approval_ids) if sid})  # _session_of 는 정규형 UUID 판정
    if not ids:
        return []
    return await _to_candidates(conn, await conn.fetch(_CARRIED_SQL, ids, EXPIRED_REASON))


async def _load_resolutions(conn, groups) -> dict:
    """{(세션, 작업키): [(created_at, 결정 id) …]} — 실제 작업키가 있는 그룹만, 사이클당 1회 조회."""
    real = [(key, members[0]) for key, members in groups.items() if key[1]]
    if not real:
        return {}
    since = min(rep["decided_at"] for _, rep in real)
    index: dict = {}
    for row in await conn.fetch(_RESOLVED_SQL, sorted({key[0] for key, _ in real}), since):
        index.setdefault((str(row["requested_by"]).lower(), str(row["work_key"] or "")), []).append(
            (row["created_at"], str(row["id"]).lower()))
    return index


async def _close(conn, row, *, reason, now) -> None:
    await _save(conn, session_id=row["session_id"], key="approval_id", value=row["approval_id"],
                title=row["title"], status="completed", source=SOURCE, metadata={"reason": reason},
                now=now, preserve_terminal=True)


async def _run_cycle(conn, *, now, lookback_days, per_session_cap) -> dict:
    lookback = await _load_candidates(conn, cutoff=now - timedelta(days=lookback_days))
    in_lookback = {c["id"] for c in lookback}

    todos: dict = {}      # (세션, 승인 id) → 가장 먼저 만든 TODO (_save 가 고르는 행과 같다)
    open_count: dict = {}  # 세션 → 열린 expired_approval TODO 수
    open_approvals: set = set()  # 열린 TODO 가 가리키는 승인 id 중 lookback 후보가 아닌 것 — 이월 대상
    for row in await conn.fetch(_TODO_SQL, SOURCE, sorted(in_lookback)):
        approval_id = str(_normalize_metadata(row["metadata"]).get("approval_id") or "")
        sid = str(row["session_id"]).lower()
        if row["status"] in OPEN_STATUSES:
            open_count[sid] = open_count.get(sid, 0) + 1
            if approval_id and approval_id.lower() not in in_lookback:
                open_approvals.add(approval_id)
        if approval_id:
            todos.setdefault((sid, approval_id.lower()), {
                "session_id": sid, "approval_id": approval_id,
                "title": row["title"], "status": row["status"]})

    # lookback 밖으로 밀려난 승인에 열린 TODO 가 남아 있으면 그 승인도 그룹의 멤버로 이월한다.
    # 그래야 같은 작업의 새 만료가 옛 TODO 를 '대체됨'으로, 뒤늦은 결정이 '해결됨'으로 닫고 세션 상한도 풀린다.
    carried = [c for c in await _load_carried(conn, open_approvals) if c["id"] not in in_lookback]
    if not lookback and not carried:
        return _empty()
    cands = lookback + carried

    # 그룹: 멤버는 decided_at 최근순 — 맨 앞이 대표.
    groups: dict = {}
    for cand in cands:
        groups.setdefault(cand["group"], []).append(cand)
    for members in groups.values():
        members.sort(key=lambda c: (c["decided_at"], c["id"]), reverse=True)
    resolutions = await _load_resolutions(conn, groups)

    resolved = superseded = created = capped = 0
    to_create: dict = {}
    for key, members in groups.items():
        rep = members[0]
        later = [r for r in resolutions.get((key[0], key[2]), []) if r[0] > rep["decided_at"]] if key[1] else []
        decision_id = later[0][1] if later else None  # 가장 먼저 난 결정 — 이후 결정이 쌓여도 사유가 바뀌지 않는다.
        for member in members:
            todo = todos.get((member["sid"], member["id"]))
            is_open = bool(todo) and todo["status"] in OPEN_STATUSES
            if decision_id:
                reason = f"만료 뒤 다시 결정됨: {decision_id[:8]}"
                counter = "resolved"
            elif member is not rep:
                reason = f"같은 작업이 다시 만료됨: {rep['id'][:8]}"
                counter = "superseded"
            else:
                if todo is None:
                    to_create.setdefault(rep["sid"], []).append(rep)
                continue
            if not is_open:
                continue
            await _close(conn, todo, reason=reason, now=now)
            open_count[member["sid"]] = open_count.get(member["sid"], 1) - 1
            if counter == "resolved":
                resolved += 1
            else:
                superseded += 1

    # 상한은 닫은 뒤에 센다. critical 먼저, 그다음 만료가 최근인 순.
    for sid, reps in to_create.items():
        reps.sort(key=lambda c: (c["decided_at"], c["id"]), reverse=True)
        reps.sort(key=lambda c: c["risk_level"] != "critical")  # 안정 정렬 — critical 이 앞, 그 안은 최근순 유지
        slots = max(0, per_session_cap - open_count.get(sid, 0))
        capped += max(0, len(reps) - slots)
        for rep in reps[:slots]:
            await _save(
                conn, session_id=sid, key="approval_id", value=rep["id"],
                title=_title_of(rep["summary"], rep["id"]), status="pending", source=SOURCE, now=now,
                preserve_terminal=True,
                metadata={"kind": KIND, "approval_id": rep["id"], "priority": PRIORITY,
                          "gate_source": rep["gate_source"], "risk_level": rep["risk_level"],
                          "work_key": rep["work_key"], "expired_at": rep["decided_at"].isoformat(),
                          "reason": EXPIRY_NOTE})
            created += 1
    return _empty(candidates=len(lookback), carried=len(carried), created=created, resolved=resolved,
                  superseded=superseded, capped=capped)


async def sync_expired_approval_todos(*, lookback_days=14, per_session_cap=5) -> dict:
    """만료 승인을 세션 TODO 로 동기화한다. 사이클당 한 트랜잭션, advisory lock 으로 단일 실행."""
    now = datetime.now(timezone.utc)
    async with get_pool().acquire() as conn:
        flag = await _flag_enabled(conn)
        if flag is None:
            return {"enabled": None, "skipped": "flag_lookup_failed"}
        if not flag:
            return {"enabled": False}
        async with conn.transaction():
            if not await conn.fetchval(_LOCK_SQL):
                logger.info("expired_approval_todos_cycle skipped=lock_busy")
                return _empty(skipped="lock_busy")
            result = await _run_cycle(conn, now=now, lookback_days=lookback_days,
                                      per_session_cap=per_session_cap)
    logger.info("expired_approval_todos_cycle candidates=%s carried=%s created=%s resolved=%s superseded=%s capped=%s",
                result["candidates"], result["carried"], result["created"], result["resolved"],
                result["superseded"], result["capped"])
    return result
