"""
AADS-190: 동적 스케줄러 도구.
CEO 채팅에서 예약 작업을 추가/삭제/조회.

동작 방식:
- APScheduler (main.py에서 기동) 인스턴스를 공유
- 작업 유형: cron(반복), interval(주기), once(1회)
- 실행 내용: run_remote_command 기반 원격 명령 또는 URL 헬스체크
- 결과는 Telegram 및 연결된 채팅 세션으로 알림
- API 프로세스 밖(MCP 브리지)에서는 스케줄러를 만들지 않고 API 의 내부 엔드포인트
  (app/api/internal_scheduler.py)에 위임한다 — 영속 jobstore 는 API 프로세스에만 있다.
"""
from __future__ import annotations

import copy
import asyncio
import functools
import hashlib
import json
import logging
import os
import re
import regex
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.services.schedule_readonly_classifier import is_readonly_remote_command

logger = logging.getLogger(__name__)

# main.py에서 설정되는 전역 scheduler 참조
_scheduler = None


def set_scheduler(sched):
    """main.py에서 호출하여 스케줄러 인스턴스 등록."""
    global _scheduler
    _scheduler = sched


def get_scheduler():
    return _scheduler


def _execute_scheduled_job_sync(job_id: str, action_type: str, action_config: Dict[str, Any]):
    asyncio.run(_execute_scheduled_job(job_id, action_type, action_config))


RESTORE_INTENT_KEYWORDS = (
    "restore", "release", "revert", "rollback", "unpin", "unhold",
    "원복", "복구", "해제",
)
_READBACK_NAME_MARKERS = ("check", "verify", "readout")
_WRITE_SQL_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|merge|copy|call)\b",
    re.IGNORECASE,
)


def _is_pure_select(query: str) -> bool:
    q = (query or "").strip().rstrip(";").strip()
    if not re.match(r"(?i)^(select|with)\b", q) or ";" in q:
        return False
    return not _WRITE_SQL_RE.search(q)


def check_restore_via_readonly_db_query(
    name: str, action_type: str, action_config: Optional[Dict[str, Any]]
) -> Optional[str]:
    """원복성 예약이 SELECT 전용 db_query 로 등록되면 거부 사유를, 아니면 None 을 반환."""
    if action_type != "db_query":
        return None
    name_l = (name or "").lower()
    query = str((action_config or {}).get("query") or "")
    haystack = f"{name_l}\n{query.lower()}"
    if not any(k in haystack for k in RESTORE_INTENT_KEYWORDS):
        return None
    if any(m in name_l for m in _READBACK_NAME_MARKERS) and _is_pure_select(query):
        return None
    return (
        "db_query 는 SELECT 전용이라 원복을 실행하지 못한다. remote_command 로 등록하거나 "
        "원복 시각에 db_safe_write 로 직접 수행하라 "
        "(오류 사전 ops.scheduled_restore_is_readonly_db_query)"
    )


PERSISTENT_JOBSTORE = "persistent"
PERSISTENT_MISFIRE_GRACE_SECONDS = 3600


def _raw_add_job(scheduler):
    """main.py 가 덮어쓴 클로저 래퍼(pickle 불가)를 우회하는 원본 add_job."""
    main_mod = sys.modules.get("app.main")
    state = getattr(getattr(main_mod, "app", None), "state", None)
    raw = getattr(state, "scheduler_add_job_raw", None)
    if raw is not None and getattr(state, "scheduler", None) is scheduler:
        return raw
    cls_add_job = getattr(type(scheduler), "add_job", None)
    if cls_add_job is not None:
        return functools.partial(cls_add_job, scheduler)
    return scheduler.add_job


def _jsonable(value: Any) -> Any:
    """pickle/JSON 안전한 순수 값만 남긴다."""
    return json.loads(json.dumps(value, default=str))


def _persisted_job_ids(scheduler) -> set:
    try:
        return {job.id for job in scheduler.get_jobs(jobstore=PERSISTENT_JOBSTORE)}
    except Exception as exc:
        logger.warning("list_scheduled_tasks_persistent_lookup_failed: %s", type(exc).__name__)
        return set()


def _ensure_scheduler():
    """API 프로세스의 스케줄러를 반환한다. 없으면(브리지 등) None — 로컬로 만들지 않는다.

    브리지가 만든 BackgroundScheduler 는 메모리 전용이라 세션이 끝나면 예약이 사라졌다.
    """
    global _scheduler
    if _scheduler:
        return _scheduler

    main_mod = sys.modules.get("app.main")
    scheduler = getattr(getattr(getattr(main_mod, "app", None), "state", None), "scheduler", None)
    if scheduler:
        _scheduler = scheduler
        return _scheduler
    return None


SCHEDULER_DELEGATE_PREFIX = "/api/v1/internal/scheduler"
_DELEGATE_TIMEOUT_SECONDS = 15.0


def _delegate_failure(reason: str) -> Dict[str, Any]:
    logger.error("scheduler_delegate_failed: %s", reason)
    return {
        "error": f"예약 작업을 API 스케줄러에 위임하지 못했습니다 ({reason}). 등록/변경되지 않았습니다.",
        "persisted": False,
        "persisted_reason": f"scheduler_delegate_failed: {reason}",
        "delegated": False,
    }


async def _delegate_to_api(method: str, op: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """브리지 → API 프로세스 내부 엔드포인트 호출. 실패해도 메모리 스케줄러로 떨어지지 않는다."""
    import httpx

    monitor_key = os.getenv("AADS_MONITOR_KEY", "").strip()
    if not monitor_key:
        return _delegate_failure("AADS_MONITOR_KEY_missing")
    base = os.getenv("AADS_API_BASE", "http://localhost:8080").rstrip("/")
    url = f"{base}{SCHEDULER_DELEGATE_PREFIX}/{op}"
    try:
        async with httpx.AsyncClient(timeout=_DELEGATE_TIMEOUT_SECONDS) as client:
            resp = await client.request(
                method, url, json=payload if method != "GET" else None,
                headers={"x-monitor-key": monitor_key},
            )
    except Exception as exc:
        return _delegate_failure(f"{type(exc).__name__}: {str(exc)[:120]}")
    if resp.status_code != 200:
        return _delegate_failure(f"http_{resp.status_code}: {resp.text[:120]}")
    try:
        data = resp.json()
    except ValueError:
        return _delegate_failure("invalid_json_response")
    if not isinstance(data, dict):
        return _delegate_failure("unexpected_response_shape")
    data["delegated"] = True
    return data


def _bridge_session_id() -> str:
    try:
        from app.services.tool_executor import current_chat_session_id

        ctx = str(current_chat_session_id.get("") or "").strip()
    except Exception:
        ctx = ""
    return ctx or str(os.getenv("AADS_SESSION_ID", "") or "").strip()


def _job_report_session_id(job) -> str:
    args = getattr(job, "args", None) or ()
    if len(args) >= 3 and isinstance(args[2], dict):
        return str(args[2].get("report_session_id") or "").strip()
    return ""


_REPORT_WHEN_MAX_LEN = 200
_REPORT_WHEN_MAX_TARGET = 64 * 1024
_REPORT_WHEN_TIMEOUT_SEC = 0.5
_REPORT_WHEN_TIMEOUT_NOTE = "report_when 판정 시간 초과/오류"
_TOOL_ERROR_RE = re.compile(r"""^\s*(?:\[(?:ERROR|BLOCKED)\b|\{\s*['"]error['"])""")


def validate_report_when(report_when: Any) -> str:
    """등록 시 report_when 검증. 오류 문자열을 반환하고, 정상이면 빈 문자열.

    주의: 휴리스틱 정적 검사(_node_is_risky, _NESTED_QUANT_RE 등)는 우회 가능하므로
    판정 안전성의 근거로 쓰지 않는다. ReDoS(지수 백트래킹) 방지와 안전성은
    regex.search(..., timeout=0.5, concurrent=True)가 런타임에 보장한다.
    여기서는 200자 상한과 regex.compile 문법 검증만 수행한다.
    """
    if report_when in (None, ""):
        return ""
    if not isinstance(report_when, str):
        return "report_when 은 문자열(정규식)이어야 합니다"
    if len(report_when) > _REPORT_WHEN_MAX_LEN:
        return f"report_when 은 {_REPORT_WHEN_MAX_LEN}자 이하여야 합니다"
    try:
        regex.compile(report_when, flags=regex.MULTILINE)
    except Exception as exc:
        return f"report_when 정규식 오류: {exc}"
    return ""


def _is_tool_error_result(result: Any) -> bool:
    """도구 오류 결과 여부: [ERROR]/[BLOCKED] 접두, {'error': ...} dict/JSON 문자열."""
    if isinstance(result, dict):
        return "error" in result
    text = str(result if result is not None else "")
    if _TOOL_ERROR_RE.match(text):
        return True
    if text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return False
        return isinstance(obj, dict) and "error" in obj
    return False


def _regex_search_sync(pattern: str, body: str) -> bool:
    """regex.search 로 timeout=0.5초, concurrent=True 로 정규식 판정.

    concurrent=True 는 GIL 을 release 하여 판정 중에도 이벤트 루프가 계속 동작한다.
    지수 백트래킹 발생 시 timeout=0.5초에 TimeoutError 로 중단된다.
    """
    return regex.search(
        pattern, body, flags=regex.MULTILINE, timeout=_REPORT_WHEN_TIMEOUT_SEC, concurrent=True
    ) is not None


async def _should_report_with_note(
    job_id: str, report_when: str, result: Any, target: Optional[str]
) -> Tuple[bool, Optional[str]]:
    """(should_report, note) 반환. False 일 때만 보고를 억제한다.
    판정 불가·오류·초과는 모두 True(fail-open).
    TimeoutError 또는 기타 판정 예외 시 note="report_when 판정 시간 초과/오류" 를 반환한다.

    target: 정규식을 적용할 문자열. None 이면 억제 금지 결과(항상 보고).
    """
    if not report_when or target is None or _is_tool_error_result(result):
        return True, None
    if len(target) > _REPORT_WHEN_MAX_TARGET:
        logger.warning("scheduled_job_report_when_too_large: job=%s len=%d", job_id, len(target))
        return True, None
    try:
        matched = await asyncio.to_thread(_regex_search_sync, report_when, target)
    except (TimeoutError, Exception) as exc:
        logger.warning("scheduled_job_report_when_error: job=%s err=%r", job_id, exc)
        return True, _REPORT_WHEN_TIMEOUT_NOTE
    if not matched:
        logger.info("scheduled_job_report_suppressed job=%s report_when=%s", job_id, report_when[:80])
    return matched, None


async def _should_report(job_id: str, report_when: str, result: Any, target: Optional[str]) -> bool:
    """하위 호환 및 단위 테스트용 bool 반환 헬퍼."""
    should, _ = await _should_report_with_note(job_id, report_when, result, target)
    return should


def _schedule_guard_scope(job_id: str, action_config: Dict[str, Any]) -> Dict[str, Any]:
    """요청 시점과 실행 시점에 동일하게 계산하는 예약 승인 바인딩."""
    return {
        "job_id": job_id,
        "project": action_config.get("project", "GO100"),
        "command_sha256": hashlib.sha256(
            str(action_config.get("command") or "").encode("utf-8")
        ).hexdigest(),
        "schedule": action_config.get("guard_schedule"),
    }


async def _scheduled_guard_reason(
    job_id: str, action_config: dict[str, Any], session_id: str, *, notify: bool = False,
):
    from app.services import live_trading_guard as guard
    from app.services.runner_repeat_guard import record_automatic_tier

    tool_input = {
        "project": action_config.get("project", "GO100"),
        "command": action_config.get("command", ""),
    }
    audit_input = {**tool_input, "session_id": session_id, "tenant_id": action_config.get("tenant_id")}
    readonly, readonly_reason = is_readonly_remote_command(tool_input["command"])
    if readonly:
        if notify:
            await record_automatic_tier("run_remote_command", audit_input, "pass", schedule_id=job_id)
        logger.info(
            "scheduled_guard_passed: job=%s phase=%s reason=%s",
            job_id, "execution" if notify else "registration", readonly_reason,
        )
        return "", ""
    tier, risk, reason = await guard.classify_execution_tier("run_remote_command", tool_input)
    if notify and tier in (guard.TIER_PASS, guard.TIER_NOTIFY):
        await record_automatic_tier("run_remote_command", audit_input, tier or "pass", schedule_id=job_id)
    if tier == guard.TIER_NOTIFY and notify:
        await guard.notify_only(
            "run_remote_command", tool_input, reason, session_id=session_id,
            tenant_id=str(action_config.get("tenant_id") or ""), gate_source="scheduled_job",
            risk_level=risk,
        )
    if tier != guard.TIER_APPROVE:
        return "", risk
    approved = await guard.is_approved(
        "run_remote_command", tool_input, session_id, risk,
        approval_request_id=str(action_config.get("guard_approval_id") or ""),
        scheduled_scope=_schedule_guard_scope(job_id, action_config),
    )
    return ("" if approved else reason or "실매매 승인 필요"), risk


_GUARD_AUDIT_SEEN: Dict[str, bool] = {}


def _kst_today() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()


def _kst_hhmm() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%H:%M")


async def _mark_once(key: str) -> bool:
    """Redis 우선 일일 중복 방지. 저장소가 모두 실패하면 보고를 허용한다."""
    try:
        from app.services.redis_stream import _get_redis

        redis = await _get_redis()
        return bool(await redis.set(key, "1", nx=True, ex=26 * 60 * 60))
    except Exception as exc:
        logger.warning("scheduled_guard_audit_redis_failed: key=%s err=%s", key, exc)

    try:
        today_suffix = f":{_kst_today()}"
        for old_key in tuple(_GUARD_AUDIT_SEEN):
            if not old_key.endswith(today_suffix):
                del _GUARD_AUDIT_SEEN[old_key]
        if key in _GUARD_AUDIT_SEEN:
            return False
        _GUARD_AUDIT_SEEN[key] = True
        return True
    except Exception as exc:
        logger.warning("scheduled_guard_audit_memory_failed: key=%s err=%s", key, exc)
        return True


async def _post_guard_audit_notice(
    job_id: str, project: str, guard_note: str, report_session_id: str, command_sha256: str
):
    """실행 결과 보고와 독립된 감사 알림. 실패해도 예약 명령은 계속 실행한다."""
    try:
        if not report_session_id:
            logger.warning("scheduled_guard_audit_no_session: %s", guard_note)
            return
        key = f"sched_guard_audit:{job_id}:{command_sha256}:{_kst_today()}"
        if not await _mark_once(key):
            logger.warning("scheduled_guard_audit_already_sent: %s", guard_note)
            return
        from app.services.session_reporter import post_session_report

        await post_session_report(
            session_id=report_session_id,
            title=f"[게이트 미통과 예약작업] {job_id}",
            body=guard_note,
            status="warning",
            source="schedule_guard_audit",
            project=project,
            metadata={"job_id": job_id, "command_sha256": command_sha256},
            intent="auto_report",
            trigger_reaction=False,
        )
    except Exception as exc:
        logger.warning("scheduled_guard_audit_notice_failed: job=%s err=%s", job_id, exc)


async def _execute_scheduled_job(job_id: str, action_type: str, action_config: Dict[str, Any]):
    """예약 작업 실행 핸들러."""
    report_session_id = ""
    report_enabled = True
    trigger_session_reaction = False
    report_when = ""
    judge_target: Optional[str] = None  # report_when 판정 대상. None=억제 금지
    guard_blocked = False
    action_config = dict(action_config or {})
    callback_meta = {
        "job_id": job_id,
        "action_type": action_type,
        "schedule_callback": True,
    }
    try:
        result = ""
        report_session_id = str(
            action_config.pop("report_session_id", "")
            or action_config.pop("session_report_session_id", "")
            or action_config.pop("chat_session_id", "")
        ).strip()
        report_enabled = bool(action_config.pop("report_to_session", True))
        trigger_session_reaction = bool(
            action_config.pop("trigger_session_reaction", False)
            or action_config.pop("react_to_session_report", False)
        )
        report_when = str(action_config.pop("report_when", "") or "")

        if action_type == "remote_command":
            project = action_config.get("project", "GO100")
            command = action_config.get("command", "")
            guard_reason, _ = await _scheduled_guard_reason(
                job_id, action_config, report_session_id, notify=True,
            )
            if guard_reason:
                guard_blocked = os.getenv("SCHEDULE_GUARD_ENFORCE", "0") == "1"
                mode = "강제 모드: 실행하지 않음" if guard_blocked else "감사 모드: 실행 계속"
                guard_note = f"[게이트 미통과 예약작업] {job_id} {project}: {guard_reason} ({mode})"
                logger.warning("scheduled_guard_unapproved: %s", guard_note)
                command_sha256 = _schedule_guard_scope(job_id, action_config)["command_sha256"]
                if not guard_blocked:
                    await _post_guard_audit_notice(
                        job_id, project, guard_note, report_session_id, command_sha256
                    )
            if guard_blocked:
                key = f"sched_guard_audit:{job_id}:{command_sha256}:{_kst_today()}"
                result = (
                    guard_note if await _mark_once(key)
                    else f"[게이트 차단 반복] {job_id} KST {_kst_hhmm()}"
                )
                report_enabled = True
                report_when = ""
                callback_meta.update(schedule_guard_passed=False, schedule_guard_enforced=True)
            elif report_when:
                # 구조화 결과의 stdout 에만 판정한다 — 명령 에코는 대상에 없다.
                from app.api.ceo_chat_tools import run_remote_command_structured
                rc = await run_remote_command_structured(project, command)
                result = rc["text"]
                judge_target = rc["stdout"] if rc["exit_code"] == 0 else None
            else:
                from app.api.ceo_chat_tools import tool_run_remote_command
                result = await tool_run_remote_command(project, command)

        elif action_type == "health_check":
            from app.services.tool_executor import ToolExecutor
            executor = ToolExecutor()
            result = await executor.execute("health_check", {"server": "all"})

        elif action_type == "db_query":
            from app.api.ceo_chat_tools_db import query_project_database
            project = action_config.get("project", "GO100")
            query = action_config.get("query", "")
            r = await query_project_database(project, query, limit=10)
            result = str(r)

        elif action_type == "url_check":
            import httpx
            url = action_config.get("url", "")
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(url)
                result = f"URL {url} → {r.status_code} ({len(r.content)} bytes)"

        elif action_type == "automation_run":
            from app.services.automation_draft_flow import run_scheduled
            result = await run_scheduled(action_config)

        if action_type != "remote_command":
            judge_target = str(result if result is not None else "")
        should_report, report_note = await _should_report_with_note(
            job_id, report_when, result, judge_target
        )
        if not should_report:
            logger.info(f"scheduled_job_executed: job={job_id} type={action_type}")
            return
        if report_note:
            result = f"{report_note}\n{result}"

        if report_enabled and report_session_id:
            try:
                from app.services.session_reporter import post_session_report

                await post_session_report(
                    session_id=report_session_id,
                    title=f"예약 작업 {'차단' if guard_blocked else '완료'}: {job_id}",
                    body=str(result)[:4000],
                    status="error" if guard_blocked else "done",
                    source="schedule_task",
                    project=str(action_config.get("project") or "AADS"),
                    metadata=callback_meta,
                    intent="auto_report",
                    trigger_reaction=trigger_session_reaction,
                )
            except Exception as report_err:
                logger.warning("scheduler_session_report_failed: job=%s err=%s", job_id, report_err)

        # 텔레그램 알림
        try:
            from app.services.telegram_bot import get_telegram_bot
            bot = get_telegram_bot()
            if bot and bot.is_ready:
                msg = f"⏰ *예약 작업 {'차단' if guard_blocked else '완료'}*\n\nJob: `{job_id}`\nType: {action_type}\n\n```\n{str(result)[:500]}\n```"
                await bot.send_message(msg)
        except Exception as e:
            logger.debug(f"scheduler_telegram_notify_failed: {e}")

        logger.info(f"scheduled_job_executed: job={job_id} type={action_type}")

    except Exception as e:
        logger.error(f"scheduled_job_failed: job={job_id} error={e}")
        if report_enabled and report_session_id:
            try:
                from app.services.session_reporter import post_session_report

                await post_session_report(
                    session_id=report_session_id,
                    title=f"예약 작업 실패: {job_id}",
                    body=str(e)[:4000],
                    status="error",
                    source="schedule_task",
                    project=str(action_config.get("project") or "AADS"),
                    metadata=callback_meta,
                    intent="auto_report",
                    trigger_reaction=trigger_session_reaction,
                )
            except Exception as report_err:
                logger.warning("scheduler_session_report_error_failed: job=%s err=%s", job_id, report_err)
        # 실패도 알림
        try:
            from app.services.telegram_bot import get_telegram_bot
            bot = get_telegram_bot()
            if bot and bot.is_ready:
                await bot.send_message(f"🔴 *예약 작업 실패*\n\nJob: `{job_id}`\nError: {str(e)[:300]}")
        except Exception:
            pass


async def schedule_task(
    name: str,
    schedule_type: str,
    action_type: str,
    action_config: Dict[str, Any],
    schedule_config: Optional[Dict[str, Any]] = None,
    report_session_id: str = "",
    report_to_session: bool = True,
    trigger_session_reaction: bool = True,
    report_when: str = "",
) -> Dict[str, Any]:
    """예약 작업 등록. API 프로세스면 직접, 브리지면 API 에 위임한다."""
    scheduler = _ensure_scheduler()
    if scheduler:
        return await schedule_task_on(
            scheduler, name, schedule_type, action_type, action_config, schedule_config,
            report_session_id, report_to_session, trigger_session_reaction,
            report_when=report_when,
        )
    rw_err = validate_report_when(report_when)
    if rw_err:
        return {"error": rw_err}
    action_config = action_config or {}
    session_id = str(
        report_session_id
        or action_config.get("report_session_id")
        or action_config.get("session_report_session_id")
        or action_config.get("chat_session_id")
        or _bridge_session_id()
    ).strip()
    return await _delegate_to_api("POST", "schedule", {
        "name": name,
        "schedule_type": schedule_type,
        "action_type": action_type,
        "action_config": action_config,
        "schedule_config": schedule_config,
        "report_session_id": session_id,
        "report_to_session": report_to_session,
        "trigger_session_reaction": trigger_session_reaction,
        "report_when": report_when or "",
    })


async def schedule_task_on(
    scheduler,
    name: str,
    schedule_type: str,
    action_type: str,
    action_config: Dict[str, Any],
    schedule_config: Optional[Dict[str, Any]] = None,
    report_session_id: str = "",
    report_to_session: bool = True,
    trigger_session_reaction: bool = True,
    replace_same_session: bool = False,
    report_when: str = "",
) -> Dict[str, Any]:
    """
    예약 작업 등록.

    Args:
        name: 작업 이름 (고유 ID로 사용)
        schedule_type: cron, interval, once
        action_type: remote_command, health_check, db_query, url_check
        action_config: 실행 설정 (project, command, query, url 등)
        schedule_config: 스케줄 설정
            - cron: {hour, minute, day_of_week} (시각과 요일 모두 KST 기준, 범위 예: hour='9-15')
            - interval: {minutes} 또는 {hours}
            - once: {delay_minutes} (지금부터 N분 후 1회)
        report_session_id: 실행 결과를 자동 보고할 chat_sessions.id
        report_to_session: False면 세션 자동보고 비활성화
        trigger_session_reaction: 세션 자동보고 후 해당 세션 AI 후속 반응 트리거
        report_when: 비어 있지 않으면 remote_command 는 stdout, 그 외는 결과 전체에 이 정규식이 매치될 때만 보고
        replace_same_session: 같은 report_session_id 가 만든 동명 작업이면 교체(위임 재시도 멱등용)
    """
    if not name or not name.strip():
        return {"error": "name은 필수입니다"}

    # 유효성 검사
    valid_actions = ("remote_command", "health_check", "db_query", "url_check", "automation_run")
    if action_type not in valid_actions:
        return {"error": f"action_type은 {valid_actions} 중 하나여야 합니다"}

    rw_err = validate_report_when(report_when)
    if rw_err:
        return {"error": rw_err}

    restore_guard = check_restore_via_readonly_db_query(name, action_type, action_config)
    if restore_guard:
        return {"error": restore_guard}

    valid_schedules = ("cron", "interval", "once")
    if schedule_type not in valid_schedules:
        return {"error": f"schedule_type은 {valid_schedules} 중 하나여야 합니다"}

    job_id = f"user_{name.strip().replace(' ', '_')}"
    schedule_config = schedule_config or {}
    try:
        effective_action_config = _jsonable(copy.deepcopy(action_config or {}))
    except (TypeError, ValueError) as exc:
        return {"error": f"action_config 는 JSON 직렬화 가능해야 합니다: {exc}"}
    effective_report_session_id = str(
        report_session_id
        or effective_action_config.get("report_session_id")
        or effective_action_config.get("session_report_session_id")
        or effective_action_config.get("chat_session_id")
        or ""
    ).strip()
    if effective_report_session_id:
        effective_action_config["report_session_id"] = effective_report_session_id
    effective_report_to_session = bool(report_to_session and effective_report_session_id)
    effective_trigger_session_reaction = bool(
        effective_report_to_session and trigger_session_reaction
    )
    effective_action_config["report_to_session"] = effective_report_to_session
    effective_action_config["trigger_session_reaction"] = effective_trigger_session_reaction
    if report_when:
        effective_action_config["report_when"] = report_when
    else:
        effective_action_config.pop("report_when", None)

    if action_type == "remote_command":
        # 외부에서 제출한 guard_schedule 대신 실제 등록 조건으로 덮어쓴다.
        effective_action_config["guard_schedule"] = _jsonable({
            "type": schedule_type, "config": schedule_config,
        })
        try:
            reason, risk = await _scheduled_guard_reason(
                job_id, effective_action_config, effective_report_session_id
            )
            if reason:
                from app.services.live_trading_guard import request_approval

                end = "1회 실행 후 종료" if schedule_type == "once" else "작업 삭제 또는 승인 철회까지 반복 (별도 종료 시각 없음)"
                summary = (
                    f"{reason}\n승인 범위: 예약 작업 전체 기간. 작업={job_id}, "
                    f"주기={schedule_type} {json.dumps(schedule_config, ensure_ascii=False, sort_keys=True)} "
                    f"(cron은 KST), 종료 조건={end}."
                )
                request_id = await request_approval(
                    "run_remote_command",
                    {"project": effective_action_config.get("project", "GO100"),
                     "command": effective_action_config.get("command", "")},
                    summary, session_id=effective_report_session_id,
                    tenant_id=str(effective_action_config.get("tenant_id") or ""),
                    gate_source="scheduled_job", risk_level=risk or "high", label="예약 실매매",
                    scheduled_scope=_schedule_guard_scope(job_id, effective_action_config),
                )
                return {"error": "live_trading_approval_required", "reason": summary,
                        "approval_request_id": request_id, "persisted": False}
        except Exception as exc:
            logger.exception("schedule_guard_registration_failed: job=%s", job_id)
            return {"error": "schedule_guard_unavailable", "reason": type(exc).__name__, "persisted": False}

    # 기존 작업 중복 체크
    existing = scheduler.get_job(job_id)
    replace = False
    if existing:
        if (
            replace_same_session
            and effective_report_session_id
            and _job_report_session_id(existing) == effective_report_session_id
        ):
            replace = True
            if getattr(existing, "_jobstore_alias", PERSISTENT_JOBSTORE) != PERSISTENT_JOBSTORE:
                scheduler.remove_job(job_id)
        else:
            return {"error": f"이름 '{name}'의 작업이 이미 존재합니다. 삭제 후 다시 등록하세요."}

    persisted = False
    persist_error = ""

    def _register(job_func, *trigger_args, **job_kwargs):
        """persistent 에 먼저 등록하고, 실패하면 메모리로 폴백하되 사유를 남긴다."""
        nonlocal persisted, persist_error
        args = [job_id, action_type, effective_action_config]
        try:
            _raw_add_job(scheduler)(
                job_func,
                *trigger_args,
                args=args,
                id=job_id,
                jobstore=PERSISTENT_JOBSTORE,
                replace_existing=replace,
                misfire_grace_time=PERSISTENT_MISFIRE_GRACE_SECONDS,
                **job_kwargs,
            )
            persisted = True
            return
        except Exception as exc:
            persist_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            logger.error(
                "schedule_task_persist_failed: job=%s reason=%s", job_id, persist_error
            )
        scheduler.add_job(job_func, *trigger_args, args=args, id=job_id, **job_kwargs)

    try:
        job_func = _execute_scheduled_job
        if schedule_type == "cron":
            from apscheduler.triggers.cron import CronTrigger
            hour = schedule_config.get("hour", 9)
            minute = schedule_config.get("minute", 0)
            day_of_week = schedule_config.get("day_of_week", "mon-fri")
            kst = ZoneInfo("Asia/Seoul")
            trigger = CronTrigger(
                hour=hour, minute=minute, day_of_week=day_of_week, timezone=kst
            )
            now = datetime.now(kst)
            previous = None
            next_runs = []
            for _ in range(3):
                previous = trigger.get_next_fire_time(previous, now)
                if previous is None:
                    break
                next_runs.append(previous.strftime("%Y-%m-%d (%a) %H:%M KST"))
                now = previous
            _register(job_func, trigger)
            desc = f"cron: {day_of_week} {hour}:{minute} KST; 다음 실행: {', '.join(next_runs)}"

        elif schedule_type == "interval":
            minutes = schedule_config.get("minutes", 0)
            hours = schedule_config.get("hours", 0)
            if not minutes and not hours:
                return {"error": "interval에는 minutes 또는 hours가 필요합니다"}

            _register(
                job_func,
                "interval",
                minutes=minutes if minutes else hours * 60,
            )
            desc = f"interval: {'매 ' + str(minutes) + '분' if minutes else '매 ' + str(hours) + '시간'}"

        elif schedule_type == "once":
            delay = schedule_config.get("delay_minutes", 1)
            run_time = datetime.now(ZoneInfo("Asia/Seoul")) + timedelta(minutes=delay)

            _register(job_func, "date", run_date=run_time)
            desc = f"once: {run_time.strftime('%Y-%m-%d %H:%M KST')}"

        logger.info(f"schedule_task: registered | job={job_id} {desc} persisted={persisted}")
        result = {
            "status": "registered",
            "job_id": job_id,
            "name": name,
            "schedule": desc,
            "action_type": action_type,
            "action_config": effective_action_config,
            "report_session_id": effective_report_session_id,
            "report_to_session": effective_report_to_session,
            "trigger_session_reaction": effective_trigger_session_reaction,
            "report_when": report_when or "",
            "persisted": persisted,
        }
        if schedule_type == "cron":
            result["next_runs"] = next_runs
        if not persisted:
            result["persisted_reason"] = persist_error
        return result

    except Exception as e:
        return {"error": f"스케줄 등록 실패: {str(e)}"}


async def unschedule_task(name: str) -> Dict[str, Any]:
    """예약 작업 삭제. API 프로세스면 직접, 브리지면 API 에 위임한다."""
    scheduler = _ensure_scheduler()
    if scheduler:
        return await unschedule_task_on(scheduler, name)
    return await _delegate_to_api("POST", "unschedule", {"name": name})


async def unschedule_task_on(scheduler, name: str) -> Dict[str, Any]:
    job_id = f"user_{name.strip().replace(' ', '_')}"
    job = scheduler.get_job(job_id)
    if not job:
        return {"error": f"작업 '{name}' (id={job_id})을 찾을 수 없습니다"}

    scheduler.remove_job(job_id)
    logger.info(f"unschedule_task: removed | job={job_id}")
    return {"status": "removed", "job_id": job_id, "name": name}


async def list_scheduled_tasks() -> Dict[str, Any]:
    """등록된 예약 작업 목록 조회. API 프로세스면 직접, 브리지면 API 에 위임한다."""
    scheduler = _ensure_scheduler()
    if scheduler:
        return await list_scheduled_tasks_on(scheduler)
    return await _delegate_to_api("GET", "jobs")


async def list_scheduled_tasks_on(scheduler) -> Dict[str, Any]:
    jobs = scheduler.get_jobs()
    persisted_ids = _persisted_job_ids(scheduler)
    result = []
    for job in jobs:
        next_run = job.next_run_time
        result.append({
            "job_id": job.id,
            "name": job.id.replace("user_", "") if job.id.startswith("user_") else job.id,
            "trigger": str(job.trigger),
            "next_run": next_run.astimezone(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST") if next_run else "N/A",
            "is_user_job": job.id.startswith("user_"),
            "persisted": job.id in persisted_ids,
        })

    return {
        "total": len(result),
        "system_jobs": len([j for j in result if not j["is_user_job"]]),
        "user_jobs": len([j for j in result if j["is_user_job"]]),
        "jobs": result,
    }
