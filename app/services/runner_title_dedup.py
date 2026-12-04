"""러너 제출 시 다른 세션의 같은 제목 진행 중 작업 차단.

(AADS-RUNNER-CROSS-SESSION-TITLE-DEDUP-20261203, R2)

기존 중복 차단(`_find_active_duplicate`)은 **지시서 전문 해시**가 같을 때만 동작한다.
세션 A 가 낸 작업이 아직 진행 중인데 세션 B 가 같은 제목의 작업을 (문구를 조금 바꿔)
다시 내면 해시가 달라 그대로 통과했고, 두 세션이 같은 일을 동시에 했다.

규칙
  - 같은 tenant · 같은 project 에서, **다른 chat_session** 이 같은 제목(TITLE)으로 낸 작업이
    진행 중(`active_statuses`)이면 새 제출을 막는다.
  - 제목 비교는 NFKC → 공백 1칸 → strip → casefold. `R2`/`R3` 같은 재작업 표시는 지우지 않는다
    (그래서 `... R1` 과 `... R2` 는 다른 제목이다).
  - 지시서에 `TAKEOVER_OF: <그 job_id>` 가 있으면 그 작업은 막지 않는다(의도적 인수).
  - 같은 세션의 제출, TITLE 이 없는 지시서는 이 규칙을 적용하지 않는다.
  - 스위치 `RUNNER_CROSS_SESSION_TITLE_BLOCK` — 미설정이면 켜짐, 0/false/off/no 이면 꺼짐.
    호출할 때마다 읽는다.

후보 조회에는 **LIMIT 이 없다.** 제목을 비교하기 전에 행 수를 자르면, 다른 제목의 활성 작업이
앞쪽을 채웠을 때 뒤에 있는 같은 제목 작업을 놓친다(R1 반려 사유). 대신 지시서 전문을 가져오지 않고
SQL 에서 TITLE 줄만 뽑아 전송량을 줄인다. 비교는 Python 의 `normalize_title` 로 한다.

동시 제출 직렬화와 실패 처리 (R3)

  - **잠금과 조회는 분리돼 있다.** `acquire_title_locks` 가 제목 단위 `pg_advisory_xact_lock` 을
    **바깥 트랜잭션**에서 잡고(SAVEPOINT 밖 — `ROLLBACK TO SAVEPOINT` 로 풀리지 않는다), 잠금은 호출자의
    트랜잭션이 끝날 때 풀린다. `find_cross_session_title_conflict` 는 후보 조회만 한다.
  - **배치는 잠금을 정렬 순서로 한 번씩만 먼저 잡는다.** 항목 순서대로 잡으면 서로 다른 세션이 제목
    [X,Y] 와 [Y,X] 를 동시에 낼 때 교착이 난다(R2 반려 사유). 모든 항목의 제목을 모아 잠금 id 의 오름차순으로
    중복 없이 잡으면 어느 쪽도 순환 대기를 만들 수 없다. 단일 제출은 제목이 하나라 같은 함수로 하나만 잡는다.
  - 잠금 id 는 Python 에서 계산한 int64 다(`title_lock_id`). 정렬 기준이 실제 잠금 자원과 정확히 같아야
    하므로 Postgres `hashtext` 에 맡기지 않는다(문자열 순서와 해시 순서가 달라 순서가 어긋날 수 있다).
  - **잠금 실패는 fail-closed 다.** 잠금 획득 중 예외(DeadlockDetectedError, LockNotAvailableError,
    QueryCanceledError …)는 삼키지 않고 `TitleDedupLockError` 로 올린다. 호출자는 바깥 트랜잭션을 롤백하고
    재시도 가능한 오류로 응답한다. R2 는 이를 삼키고 "충돌 없음" 으로 돌려, 교착 피해 트랜잭션이 중복 검사 없이
    삽입·커밋됐다.
  - **후보 조회 실패만 fail-open 이다.** 중복 방지 장치의 조회 오류가 모든 제출을 막으면 안 되므로, 조회가
    실패하면 통과시키고 `runner_title_dedup_failed` 경고를 남긴다. 이 조회만 SAVEPOINT 안에서 돌아 바깥
    트랜잭션을 망가뜨리지 않는다.
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from typing import Any, Iterable, Optional

import structlog

logger = structlog.get_logger(__name__)

SWITCH_ENV = "RUNNER_CROSS_SESSION_TITLE_BLOCK"
_OFF_VALUES = frozenset({"0", "false", "off", "no"})

# 줄 머리의 `TITLE:` 한 줄. SQL(`substring(... from <같은 패턴>)`)과 같은 규칙으로 읽는다.
# `\s*` 대신 `[ \t]*` 를 쓰는 이유: `TITLE:` 뒤 빈 값이 다음 줄을 제목으로 삼키지 않게 한다.
_TITLE_PATTERN = r"^[ \t]*TITLE:[ \t]*([^\n]+)"
_TITLE_RE = re.compile(_TITLE_PATTERN, re.MULTILINE)
TASK_ID_PATTERN = r"^[ \t]*TASK_ID:[ \t]*([^\n]+)"
_TASK_ID_RE = re.compile(TASK_ID_PATTERN, re.MULTILINE)
_TAKEOVER_RE = re.compile(r"^[ \t]*TAKEOVER_OF:[ \t]*([^\n]+)", re.MULTILINE)
_JOB_ID_TOKEN_RE = re.compile(r"runner-[0-9A-Za-z_-]+")
_SPACES_RE = re.compile(r"\s+")

# 후보 조회 SQL. 주의: LIMIT 을 붙이지 않는다(모듈 docstring 참고). 시험이 이 불변식을 검사한다.
CANDIDATE_SQL = r"""
SELECT pj.job_id,
       pj.status,
       pj.phase,
       pj.chat_session_id AS session_id,
       substring(pj.instruction from '(?m)^[ \t]*TITLE:[ \t]*([^\n]+)') AS title,
       cs.title AS session_title
  FROM pipeline_jobs pj
  LEFT JOIN chat_sessions cs ON cs.id::text = pj.chat_session_id
 WHERE pj.project = $1
   AND pj.tenant_id = $2::uuid
   AND pj.status = ANY($3::text[])
   AND pj.chat_session_id IS NOT NULL
   AND lower(pj.chat_session_id) <> lower($4)
   AND pj.instruction ~ 'TITLE:'
 ORDER BY
   CASE pj.status
     WHEN 'running' THEN 0
     WHEN 'claimed' THEN 1
     WHEN 'awaiting_approval' THEN 2
     WHEN 'approved' THEN 3
     WHEN 'deploying' THEN 4
     WHEN 'rolling_back' THEN 5
     WHEN 'queued' THEN 6
     ELSE 7
   END,
   pj.created_at ASC,
   pj.job_id ASC
"""

# 잠금 id 는 Python 에서 계산한 int64 를 그대로 넘긴다(`title_lock_id`). 시험이 이 SQL 의 모양을 고정한다.
_LOCK_SQL = "SELECT pg_advisory_xact_lock($1::bigint)"


class TitleDedupLockError(Exception):
    """제목 잠금을 얻지 못했다. 이 제출을 중복 검사 없이 통과시키면 안 된다(fail-closed).

    호출자는 바깥 트랜잭션을 롤백하고 재시도 가능한 오류로 응답해야 한다.
    원인 예외(asyncpg 의 DeadlockDetectedError 등)는 `__cause__` 에 있다.
    """

    def __init__(self, message: str, *, cause_type: str = "", lock_index: int = 0, lock_count: int = 0):
        super().__init__(message)
        self.cause_type = cause_type
        self.lock_index = lock_index
        self.lock_count = lock_count


def enabled() -> bool:
    """스위치 상태. 호출할 때마다 환경변수를 읽는다(재시작 없이 끄고 켠다)."""
    return os.getenv(SWITCH_ENV, "").strip().lower() not in _OFF_VALUES


def repeat_guard_enabled() -> bool:
    return os.getenv("APPROVAL_MIN_REPEAT_GUARD", "").strip().lower() in {"1", "true", "on", "yes"}


def task_id(instruction: str) -> str:
    match = _TASK_ID_RE.search(instruction)
    return match.group(1).strip().lower() if match else ""


def extract_title(instruction: Optional[str]) -> str:
    """지시서의 첫 `TITLE:` 줄 값. 없으면 빈 문자열."""
    match = _TITLE_RE.search(instruction or "")
    return match.group(1).strip() if match else ""


def normalize_title(title: Optional[str]) -> str:
    """NFKC → 공백 1칸 → strip → casefold. `R2`/`R3` 표시는 지우지 않는다."""
    text = unicodedata.normalize("NFKC", str(title or ""))
    return _SPACES_RE.sub(" ", text).strip().casefold()


def takeover_job_ids(instruction: Optional[str]) -> set[str]:
    """지시서의 `TAKEOVER_OF:` 줄에 적힌 job_id 들(여러 줄·쉼표·공백 구분 허용)."""
    found: set[str] = set()
    for match in _TAKEOVER_RE.finditer(instruction or ""):
        found.update(_JOB_ID_TOKEN_RE.findall(match.group(1)))
    return found


def _lock_key(tenant_id: str, project: str, normalized: str) -> str:
    return f"pipeline_title:{tenant_id}:{project}:{normalized}"


def title_lock_id(tenant_id: str, project: str, normalized: str) -> int:
    """제목 하나의 advisory lock id (부호 있는 int64).

    키 문자열 `pipeline_title:{tenant_id}:{project}:{normalized}` 의 blake2b(8바이트) 다.
    프로세스·서버가 달라도 같은 값이 나온다(Python `hash()` 는 프로세스마다 달라 쓸 수 없다).
    단일 제출과 배치 제출이 이 함수를 같이 쓴다 — 같은 정규화·같은 키여야 서로를 직렬화한다.
    """
    digest = hashlib.blake2b(_lock_key(tenant_id, project, normalized).encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def title_lock_ids(tenant_id: str, project: str, instructions: Iterable[str]) -> list[int]:
    """지시서들의 제목 잠금 id — **중복 제거 후 오름차순**. 제목이 없는 지시서는 잠글 대상이 아니다.

    TAKEOVER_OF 가 있는 지시서도 포함한다(그 작업만 면제될 뿐 다른 충돌은 여전히 조회한다).
    같은 id 로 모이는 서로 다른 제목(해시 충돌)도 한 번만 잡는다 — 정렬 기준이 실제 잠금 자원이다.
    """
    ids: set[int] = set()
    titles_enabled = enabled()
    repeat_enabled = repeat_guard_enabled()
    for instruction in instructions:
        normalized = normalize_title(extract_title(instruction))
        if normalized and (titles_enabled or repeat_enabled):
            ids.add(title_lock_id(tenant_id, project, normalized))
        if repeat_enabled and (identifier := task_id(instruction)):
            ids.add(title_lock_id(tenant_id, project, f"task_id:{identifier}"))
    return sorted(ids)


async def acquire_title_locks(
    conn,
    *,
    project: str,
    tenant_id: str,
    instructions: Iterable[str],
) -> list[int]:
    """제목 잠금을 **정렬 순서로 한 번씩** 잡는다. 잡은 id 목록(없으면 [])을 돌려준다.

    호출 위치 규칙
      - 호출자의 **바깥 트랜잭션** 안에서, 항목 루프에 들어가기 **전에** 한 번 부른다.
        SAVEPOINT 안에서 잡으면 `ROLLBACK TO SAVEPOINT` 가 잠금을 풀어 버린다.
      - 항목별 Step 1b(`find_cross_session_title_conflict`)는 잠금을 다시 잡지 않는다.
      - 단일 제출은 지시서 하나를 넘긴다(같은 함수, 같은 키).

    **실패는 삼키지 않는다.** 잠금 획득 중 예외(교착·잠금 타임아웃·취소 …)는 `TitleDedupLockError` 로
    올린다. 통과시키면 중복 검사를 건너뛴 채 삽입·커밋된다. 스위치가 꺼져 있으면 아무것도 하지 않는다.
    `asyncio.CancelledError` 는 `Exception` 이 아니라서 그대로 전파된다.
    """
    if not (enabled() or repeat_guard_enabled()):
        return []
    ids = title_lock_ids(tenant_id, project, instructions)
    for index, lock_id in enumerate(ids):
        try:
            await conn.execute(_LOCK_SQL, lock_id)
        except Exception as exc:  # noqa: BLE001 — 아래에서 TitleDedupLockError 로 바꿔 다시 올린다
            logger.warning(
                "runner_title_dedup_lock_failed",
                error=str(exc),
                error_type=type(exc).__name__,
                project=project,
                lock_index=index,
                lock_count=len(ids),
            )
            raise TitleDedupLockError(
                f"title_dedup_lock_failed: {type(exc).__name__}: {exc}",
                cause_type=type(exc).__name__,
                lock_index=index,
                lock_count=len(ids),
            ) from exc
    return ids


async def find_cross_session_title_conflict(
    conn,
    *,
    project: str,
    tenant_id: str,
    session_id: str,
    instruction: str,
    active_statuses: Iterable[str],
) -> Optional[dict[str, Any]]:
    """다른 세션이 같은 제목으로 진행 중인 작업을 찾는다. 없거나 면제이면 None.

    반환: ``{job_id, status, phase, session_id, session_title, title}``.

    **후보 조회만 한다 — 잠금은 잡지 않는다.** 호출자가 같은 트랜잭션에서 먼저
    `acquire_title_locks` 로 잠금을 잡아 둬야 동시 제출이 직렬화된다.
    조회 실패는 fail-open(None + `runner_title_dedup_failed` 경고)이다.
    """
    if not enabled():
        return None
    title = extract_title(instruction)
    normalized = normalize_title(title)
    if not normalized:
        return None
    takeover = takeover_job_ids(instruction)
    try:
        # 중첩 트랜잭션(= SAVEPOINT): 조회가 DB 오류를 내도 바깥 트랜잭션이 aborted 상태로
        # 남지 않아야 fail-open 이 실제로 성립한다. 잠금은 이 SAVEPOINT 와 무관하다(바깥에서 이미 잡음).
        async with conn.transaction():
            rows = await conn.fetch(
                CANDIDATE_SQL, project, tenant_id, list(active_statuses), session_id,
            )
    except Exception as exc:  # noqa: BLE001 — 조회 오류가 제출을 막으면 안 된다(fail-open)
        logger.warning(
            "runner_title_dedup_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            project=project,
            session_id=session_id,
        )
        return None
    for row in rows or ():
        if normalize_title(row["title"]) != normalized:
            continue
        if row["job_id"] in takeover:
            continue
        return {
            "job_id": row["job_id"],
            "status": row["status"],
            "phase": row["phase"],
            "session_id": str(row["session_id"] or ""),
            "session_title": str(row["session_title"] or ""),
            "title": title,
        }
    return None


def block_reason(conflict: dict[str, Any]) -> str:
    """차단 사유 문구 — `_record_dedup_blocked(reason=...)` 와 응답 message 에 쓴다."""
    other = (conflict.get("session_id") or "")[:8] or "알 수 없음"
    other_title = (conflict.get("session_title") or "").strip() or "제목 없음"
    return (
        f"dedup_blocked: existing job {conflict['job_id']} "
        f"is {conflict['status']}/{conflict['phase']} — "
        f"다른 세션(\"{other_title}\", id {other})이 같은 제목 \"{conflict['title']}\" 의 작업을 진행 중입니다. "
        f"의도적으로 이어받으려면 지시서에 `TAKEOVER_OF: {conflict['job_id']}` 줄을 넣어 다시 제출하세요."
    )
