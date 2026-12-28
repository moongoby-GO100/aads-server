"""
deploy_lock.py — 3단계 동시 작업 잠금 시스템
1단계: 프로젝트별 작업 잠금 (Work Lock)
2단계: 파일별 잠금 (File Lock)
3단계: 배포 잠금 (Deploy Lock)

전 서버/전 서비스 적용. Redis 장애 시 graceful degradation (잠금 없이 진행).
"""
from __future__ import annotations

import logging
import os
import re
import time
from contextlib import contextmanager
from typing import Optional

import redis as redis_lib

from app.config import settings

logger = logging.getLogger(__name__)

# ─── Redis 연결 ───────────────────────────────────────────────
_redis_client: Optional[redis_lib.Redis] = None


def _get_redis() -> Optional[redis_lib.Redis]:
    """Redis 클라이언트 반환. 연결 실패 시 None (graceful degradation)."""
    global _redis_client
    if _redis_client is not None:
        try:
            _redis_client.ping()
            return _redis_client
        except Exception:
            _redis_client = None

    try:
        url = getattr(settings, "UPSTASH_REDIS_URL", None) or "redis://aads-redis:6379/0"
        # Docker 내부에서는 aads-redis:6379, 외부에서는 localhost:6379
        if "localhost:6380" in url:
            url = "redis://aads-redis:6379/0"
        _redis_client = redis_lib.from_url(
            url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
        )
        _redis_client.ping()
        logger.info("[deploy_lock] Redis 연결 성공: %s", url)
        return _redis_client
    except Exception as e:
        logger.warning("[deploy_lock] Redis 연결 실패 — 잠금 없이 진행: %s", e)
        _redis_client = None
        return None


# ─── 1단계: 프로젝트 작업 잠금 (Work Lock) ─────────────────────

PROJECTS = ("AADS", "KIS", "GO100", "SF", "NTV2", "NAS")


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def _work_lock_max_concurrent(project: str) -> int:
    """Keep Redis work lock limits aligned with the shell/API runner limit."""
    project_key = re.sub(r"[^A-Z0-9_]", "_", (project or "").upper())
    if project_key:
        override = os.getenv(f"MAX_CONCURRENT_PER_PROJECT_{project_key}")
        if override:
            return _env_int(f"MAX_CONCURRENT_PER_PROJECT_{project_key}", 1)
    if project_key == "NAS":
        return _env_int("MAX_CONCURRENT_PER_PROJECT_NAS", 1)
    return _env_int("MAX_CONCURRENT_PER_PROJECT", 6)


WORK_LOCK_MAX_CAP = 50

# 종료 상태 집합은 pipeline_cleanup 의 것을 그대로 쓴다 — 두 벌로 두면 한쪽이 낡는다.
from app.services.pipeline_cleanup import _TERMINAL_STATUSES as TERMINAL_JOB_STATUSES  # noqa: E402


def _project_specific_cap(project: str) -> Optional[int]:
    """프로젝트 전용 env(MAX_CONCURRENT_PER_PROJECT_<P>) 와 NAS 직렬 정책은 호출자 max 로도 못 넘는 천장."""
    project_key = re.sub(r"[^A-Z0-9_]", "_", (project or "").upper())
    if project_key and os.getenv(f"MAX_CONCURRENT_PER_PROJECT_{project_key}"):
        return _env_int(f"MAX_CONCURRENT_PER_PROJECT_{project_key}", 1)
    if project_key == "NAS":
        return 1
    return None


def _resolve_work_lock_limit(project: str, max_concurrent: Optional[int] = None) -> int:
    """호출자가 상한(max)을 넘기면 min(max, 50), 1 미만/None 이면 env 기반 기본값."""
    if max_concurrent is not None:
        try:
            requested = int(max_concurrent)
        except (TypeError, ValueError):
            requested = 0
        if requested >= 1:
            limit = min(requested, WORK_LOCK_MAX_CAP)
            cap = _project_specific_cap(project)
            return min(limit, cap) if cap is not None else limit
    return _work_lock_max_concurrent(project)


def _work_lock_key(project: str, scope: str = "") -> str:
    clean_scope = re.sub(r"[^A-Za-z0-9_.:-]", "_", (scope or "").strip())
    return f"work_lock:{project}:{clean_scope}" if clean_scope else f"work_lock:{project}"


def acquire_work_lock(
    project: str,
    session_id: str,
    timeout: int = 7200,
    scope: str = "",
    max_concurrent: Optional[int] = None,
) -> dict:
    """
    프로젝트 작업 잠금 획득.
    max_concurrent 가 주어지면(1 이상) min(max_concurrent, 50) 을 이 호출의 상한으로 쓴다.
    반환: {"acquired": bool, "holder": str|None, "queue_position": int}
    """
    r = _get_redis()
    if r is None:
        return {"acquired": True, "holder": None, "queue_position": 0}

    key = _work_lock_key(project, scope)
    max_concurrent = _resolve_work_lock_limit(project, max_concurrent)

    try:
        # 현재 활성 세션 수 확인
        active = r.hgetall(key)
        # 만료된 세션 정리
        now = time.time()
        for sid, ts in list(active.items()):
            if now - float(ts) > timeout:
                r.hdel(key, sid)
                logger.info("[work_lock] 만료 세션 정리: %s/%s", project, sid)

        active = r.hgetall(key)
        if len(active) >= max_concurrent and session_id not in active:
            holders = list(active.keys())
            return {"acquired": False, "holder": holders[0], "queue_position": len(active)}

        # 잠금 획득
        r.hset(key, session_id, str(time.time()))
        r.expire(key, timeout)
        logger.info(
            "[work_lock] 획득: %s/%s scope=%s (활성: %d/%d)",
            project, session_id, scope or "project", len(active) + 1, max_concurrent,
        )
        return {"acquired": True, "holder": None, "queue_position": 0, "scope": scope or ""}
    except Exception as e:
        logger.warning("[work_lock] Redis 오류 — 잠금 없이 진행: %s", e)
        return {"acquired": True, "holder": None, "queue_position": 0}


def list_work_lock_holders(project: str, scope: str = "") -> list[str]:
    """현재 작업 잠금을 쥔 session_id 목록. Redis 불가/오류 시 빈 목록."""
    r = _get_redis()
    if r is None:
        return []
    try:
        return list(r.hgetall(_work_lock_key(project, scope)).keys())
    except Exception as e:
        logger.warning("[work_lock] 보유자 조회 실패: %s", e)
        return []


def reclaim_terminal_work_lock_holders(
    project: str, statuses: dict[str, str], scope: str = ""
) -> list[str]:
    """종료 상태(pipeline_jobs.status)인 보유자의 잠금만 제거하고 제거한 id 를 돌려준다.

    statuses 는 session_id -> status. 모르는(없는) id 는 건드리지 않는다.
    """
    r = _get_redis()
    if r is None:
        return []
    reclaimed: list[str] = []
    key = _work_lock_key(project, scope)
    for holder, status in statuses.items():
        if status not in TERMINAL_JOB_STATUSES:
            continue
        try:
            if r.hdel(key, holder):
                reclaimed.append(holder)
                logger.info("work_lock_reclaimed holder=%s status=%s", holder, status)
        except Exception as e:
            logger.warning("[work_lock] 종료 보유자 회수 실패 %s: %s", holder, e)
    return reclaimed


def release_work_lock(project: str, session_id: str, scope: str = "") -> bool:
    """프로젝트 작업 잠금 해제."""
    r = _get_redis()
    if r is None:
        return True
    try:
        r.hdel(_work_lock_key(project, scope), session_id)
        logger.info("[work_lock] 해제: %s/%s scope=%s", project, session_id, scope or "project")
        return True
    except Exception as e:
        logger.warning("[work_lock] 해제 실패: %s", e)
        return False


# ─── 2단계: 파일별 잠금 (File Lock) ───────────────────────────


def acquire_file_lock(
    project: str, file_path: str, session_id: str, timeout: int = 3600
) -> dict:
    """
    파일 잠금 획득.
    반환: {"acquired": bool, "holder": str|None}
    """
    r = _get_redis()
    if r is None:
        return {"acquired": True, "holder": None}

    key = f"file_lock:{project}:{file_path}"
    try:
        existing = r.get(key)
        if existing and existing != session_id:
            # 만료 확인
            ttl = r.ttl(key)
            if ttl > 0:
                return {"acquired": False, "holder": existing}

        r.set(key, session_id, ex=timeout)
        logger.info("[file_lock] 획득: %s:%s → %s", project, file_path, session_id)
        return {"acquired": True, "holder": None}
    except Exception as e:
        logger.warning("[file_lock] Redis 오류 — 잠금 없이 진행: %s", e)
        return {"acquired": True, "holder": None}


def release_file_lock(project: str, file_path: str, session_id: str) -> bool:
    """파일 잠금 해제. 본인 잠금만 해제 가능."""
    r = _get_redis()
    if r is None:
        return True
    try:
        key = f"file_lock:{project}:{file_path}"
        existing = r.get(key)
        if existing == session_id:
            r.delete(key)
            logger.info("[file_lock] 해제: %s:%s", project, file_path)
        return True
    except Exception as e:
        logger.warning("[file_lock] 해제 실패: %s", e)
        return False


def release_all_file_locks(project: str, session_id: str) -> int:
    """세션의 모든 파일 잠금 일괄 해제."""
    r = _get_redis()
    if r is None:
        return 0
    try:
        pattern = f"file_lock:{project}:*"
        count = 0
        for key in r.scan_iter(match=pattern, count=100):
            if r.get(key) == session_id:
                r.delete(key)
                count += 1
        if count:
            logger.info("[file_lock] 일괄 해제: %s/%s — %d건", project, session_id, count)
        return count
    except Exception as e:
        logger.warning("[file_lock] 일괄 해제 실패: %s", e)
        return 0


# ─── 3단계: 배포 잠금 (Deploy Lock) ──────────────────────────


def acquire_deploy_lock(
    project: str, session_id: str, timeout: int = 600
) -> dict:
    """
    배포 잠금 획득. 프로젝트당 1건만 배포 가능.
    반환: {"acquired": bool, "holder": str|None, "wait_seconds": int}
    """
    r = _get_redis()
    if r is None:
        return {"acquired": True, "holder": None, "wait_seconds": 0}

    key = f"deploy_lock:{project}"
    try:
        acquired = r.set(key, session_id, nx=True, ex=timeout)
        if acquired:
            logger.info("[deploy_lock] 획득: %s/%s", project, session_id)
            return {"acquired": True, "holder": None, "wait_seconds": 0}

        holder = r.get(key)
        ttl = r.ttl(key)
        logger.info("[deploy_lock] 대기: %s — holder=%s, ttl=%ds", project, holder, ttl)
        return {"acquired": False, "holder": holder, "wait_seconds": max(ttl, 0)}
    except Exception as e:
        logger.warning("[deploy_lock] Redis 오류 — 잠금 없이 진행: %s", e)
        return {"acquired": True, "holder": None, "wait_seconds": 0}


def release_deploy_lock(project: str, session_id: str) -> bool:
    """배포 잠금 해제. 본인 잠금만 해제 가능."""
    r = _get_redis()
    if r is None:
        return True
    try:
        key = f"deploy_lock:{project}"
        existing = r.get(key)
        if existing == session_id:
            r.delete(key)
            logger.info("[deploy_lock] 해제: %s/%s", project, session_id)
        return True
    except Exception as e:
        logger.warning("[deploy_lock] 해제 실패: %s", e)
        return False


def renew_deploy_lock(project: str, session_id: str, timeout: int = 600) -> dict:
    """배포 잠금 TTL 갱신. 본인이 쥔 잠금만 연장하고 그 외에는 renewed=False.

    acquire_deploy_lock 은 SET NX 라 홀더가 다시 불러도 TTL 이 늘지 않는다.
    반환: {"renewed": bool, "holder": str|None, "ttl": int, "reason": str}
    """
    r = _get_redis()
    if r is None:
        return {"renewed": True, "holder": None, "ttl": 0, "reason": "redis_unavailable_no_lock"}

    key = f"deploy_lock:{project}"
    try:
        holder = r.get(key)
        if holder is None:
            return {"renewed": False, "holder": None, "ttl": 0, "reason": "expired_or_released"}
        if holder != session_id:
            logger.warning("[deploy_lock] 갱신 거부: %s — holder=%s, 요청=%s", project, holder, session_id)
            return {"renewed": False, "holder": holder, "ttl": max(r.ttl(key), 0), "reason": "not_owner"}
        if not r.expire(key, timeout):
            return {"renewed": False, "holder": None, "ttl": 0, "reason": "expired_or_released"}
        return {"renewed": True, "holder": session_id, "ttl": timeout, "reason": "ok"}
    except Exception as e:
        logger.warning("[deploy_lock] 갱신 실패: %s", e)
        return {"renewed": False, "holder": None, "ttl": 0, "reason": "redis_error"}


@contextmanager
def deploy_lock_context(project: str, session_id: str, timeout: int = 600):
    """배포 잠금 컨텍스트 매니저. with 문으로 사용."""
    result = acquire_deploy_lock(project, session_id, timeout)
    if not result["acquired"]:
        raise RuntimeError(
            f"[deploy_lock] {project} 배포 중 — "
            f"holder={result['holder']}, 대기={result['wait_seconds']}s"
        )
    try:
        yield result
    finally:
        release_deploy_lock(project, session_id)


# ─── 상태 조회 API ────────────────────────────────────────────


def get_all_lock_status() -> dict:
    """전체 잠금 상태 조회. CEO 대시보드/텔레그램 보고용."""
    r = _get_redis()
    if r is None:
        return {"status": "redis_unavailable", "projects": {}}

    result = {}
    projects = list(PROJECTS)
    try:
        for proj in projects:
            proj_status = {
                "work_lock": {},
                "file_locks": [],
                "deploy_lock": None,
            }
            # 작업 잠금
            work = r.hgetall(f"work_lock:{proj}")
            scoped_work = {}
            for key in r.scan_iter(match=f"work_lock:{proj}:*", count=100):
                scope = key.replace(f"work_lock:{proj}:", "", 1)
                scoped_work[scope] = list(r.hgetall(key).keys())
            proj_status["work_lock"] = {
                "active_sessions": list(work.keys()),
                "count": len(work),
                "scoped_sessions": scoped_work,
                "scoped_count": sum(len(items) for items in scoped_work.values()),
                "max": _work_lock_max_concurrent(proj),
            }
            # 파일 잠금
            for key in r.scan_iter(match=f"file_lock:{proj}:*", count=100):
                file_path = key.replace(f"file_lock:{proj}:", "")
                holder = r.get(key)
                ttl = r.ttl(key)
                proj_status["file_locks"].append({
                    "file": file_path, "holder": holder, "ttl": ttl
                })
            # 배포 잠금
            deploy_holder = r.get(f"deploy_lock:{proj}")
            if deploy_holder:
                deploy_ttl = r.ttl(f"deploy_lock:{proj}")
                proj_status["deploy_lock"] = {"holder": deploy_holder, "ttl": deploy_ttl}

            result[proj] = proj_status
        return {"status": "ok", "projects": result}
    except Exception as e:
        logger.warning("[lock_status] 조회 실패: %s", e)
        return {"status": "error", "error": str(e), "projects": {}}


# ─── Shell 스크립트 연동 헬퍼 ──────────────────────────────────


def shell_acquire_work_lock(project: str, job_id: str, scope: str = "") -> bool:
    """pipeline-runner.sh에서 curl로 호출하는 간편 인터페이스."""
    result = acquire_work_lock(project, job_id, scope=scope)
    return result["acquired"]


def shell_acquire_deploy_lock(project: str, job_id: str) -> bool:
    """deploy.sh에서 curl로 호출하는 간편 인터페이스."""
    result = acquire_deploy_lock(project, job_id)
    return result["acquired"]


async def get_project_active_work(project: str) -> dict:
    """프로젝트의 활성 작업(Runner + Chat-Direct + Lock) 통합 조회."""
    import asyncpg
    db_url = os.getenv(
        "DATABASE_URL",
        "",
    )
    result = {
        "project": project,
        "runner_jobs": [],
        "chat_direct_files": [],
        "lock_status": {},
    }
    try:
        if not db_url:
            raise RuntimeError("DATABASE_URL 환경변수가 설정되지 않았습니다")
        conn = await asyncpg.connect(db_url)
        try:
            rows = await conn.fetch(
                "SELECT job_id, status, phase, instruction, updated_at "
                "FROM pipeline_jobs WHERE project=$1 AND status=ANY($2) "
                "ORDER BY updated_at DESC LIMIT 20",
                project,
                ["queued", "running", "awaiting_approval", "deploying", "verifying"],
            )
            result["runner_jobs"] = [
                {
                    "job_id": r["job_id"],
                    "status": r["status"],
                    "phase": r["phase"],
                    "summary": (r["instruction"] or "")[:100],
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]
            ledger = await conn.fetch(
                "SELECT session_id, file_path, source_tool, updated_at "
                "FROM chat_workspace_change_ledger "
                "WHERE project=$1 AND status='dirty' "
                "AND updated_at > NOW() - INTERVAL '24 hours' "
                "ORDER BY updated_at DESC LIMIT 50",
                project,
            )
            result["chat_direct_files"] = [
                {
                    "session_id": r["session_id"],
                    "file": r["file_path"],
                    "tool": r["source_tool"],
                    "updated_at": str(r["updated_at"]),
                }
                for r in ledger
            ]
        finally:
            await conn.close()
    except Exception as e:
        logger.warning("[active_work] DB 조회 실패: %s", e)
    result["lock_status"] = get_all_lock_status().get("projects", {}).get(project, {})
    return result
