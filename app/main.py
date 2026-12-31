"""
AADS FastAPI 서버.
lifespan으로 그래프 컴파일 + checkpointer + MCP 초기화.
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import inspect
import os

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from app.logging_config import configure_logging
from app.core.validation_error_redaction import register_validation_error_handler

from app.api import design_intake
from app.api import health, projects, checkpoints, stream, auth, context, visual_qa, mobile_qa, memory, terminal, browser_bridge, design_modifications, google_sheets, obys_finance, obys_notifications, notifications, unni_naengmyeon
from app.api import obys_dashboard, obys_inventory, obys_accounting, obys_ops
from app.api import acct_purchase, acct_sales
from app.api.channels import router as channels_router
from app.api.managers import router as managers_router
from app.api.conversations import router as conversations_router
from app.api.project_dashboard import router as project_dashboard_router
# ceo_chat_router 등록 해제 — /chat (chat_v2_router)으로 통합 완료. ceo_chat.py는 pipeline_c에서 call_llm() 참조용으로 유지
# from app.api.ceo_chat import router as ceo_chat_router
from app.api.directives import router as directives_router
from app.api.watchdog import router as watchdog_router
from app.api.approval import router as approval_router
from app.api.briefing import router as briefing_router
from app.api.documents import router as documents_router
from app.api.governance import router as governance_router
from app.api.ops import router as ops_router
from app.api.internal_token import router as internal_token_router
from app.api.internal_scheduler import router as internal_scheduler_router
from app.api.admin import router as admin_router
from app.api.admin_managed_keys import router as admin_managed_keys_router
from app.api.admin_server_secrets import router as admin_server_secrets_router
from app.api.admin_users import router as admin_users_router
from app.api.admin_web_push_keys import router as admin_web_push_keys_router
from app.api.lessons import router as lessons_router
from app.api.strategy import router as strategy_router
from app.api.plans import router as plans_router
from app.api.debate_logs import router as debate_logs_router
from app.api.artifacts import router as artifacts_router
from app.api.handovers import router as handovers_router
from app.api.task_monitor import router as task_monitor_router
from app.api.qa import router as qa_router
from app.api.image import router as image_router
from app.api.fact_check import router as fact_check_router
from app.api.pipeline_runner import router as pipeline_runner_router
from app.api.code_review import router as code_review_router
from app.api.quality import router as quality_router
from app.api.memory_monitor import router as memory_monitor_router
from app.api.pc_agent import router as pc_agent_router
from app.api.pc_ollama_bridge import router as pc_ollama_bridge_router
from app.api.voice import router as voice_router
from app.api.local_models import router as local_models_router
from app.api.local_media_router import router as local_media_router
from app.api.device import router as device_router
from app.api.kakao_bot import router as kakao_bot_router
from app.api.aag import router as aag_router
from app.api.agenda import router as agenda_router
from app.api.assistant import router as assistant_router
from app.api.hot_reload import router as hot_reload_router
from app.api.credential_vault import router as credential_vault_router
from app.api.clobe_integration import router as clobe_integration_router
from app.api.collection_datasets import router as collection_datasets_router
from app.api.obys_collections import router as obys_collections_router
from app.api.llm_keys import router as llm_keys_router
from app.api.llm_models import router as llm_models_router
from app.api.llm_report import router as llm_report_router
from app.api.llm_admin import router as llm_admin_router
from app.api.user_api_keys import router as user_api_keys_router
from app.api.user_project_servers import router as user_project_servers_router
from app.api.directive_drafts import router as directive_drafts_router
from app.api.braming import router as braming_router
from app.api.project_docs import router as project_docs_router
from app.api.canonical_documents import router as canonical_documents_router
from app.api.mockup_assets import router as mockup_assets_router
from app.api.mockup_reviews import router as mockup_reviews_router
from app.api.inbox import router as inbox_router
from app.api.ohvis_main_chat import router as ohvis_main_chat_router
from app.api.files import router as files_router
from app.api.external_chat import router as external_chat_router
from app.api.ohvis_harness import router as ohvis_harness_router
from app.api.ohvis_llmops import router as ohvis_llmops_router
from app.api.ohvis_tasks import router as ohvis_tasks_router
from app.api.ohvis_console import router as ohvis_console_router
from app.api.ohvis_recipes import router as ohvis_recipes_router
from app.api.browser_site_overlays import router as browser_site_overlays_router
from app.api.loops import router as loops_router
from app.api.browser_tasks import router as browser_tasks_router
from app.api.live_facts import router as live_facts_router
from app.api.learned_artifacts import router as learned_artifacts_router
from app.api.browser_recipes import router as browser_recipes_router
from app.api.automations import router as automations_router
from app.api.automation_drafts import router as automation_drafts_router
from app.api.authenticated_site_collector import router as authenticated_site_collector_router
from app.api.site_knowledge import router as site_knowledge_router
from app.routers.chat import router as chat_v2_router
from app.routers.agent_vault import router as agent_vault_router
from app.routers.goals import router as goals_router
from app.routers.session_notify import router as session_notify_router
from app.routers.work_items import router as work_items_router
from app.config import settings
from app.graph.builder import compile_graph
from app.services.checkpointer import get_checkpointer
from app.mcp.client import MCPClientManager, set_mcp_manager
from app.memory.store import memory_store
from app.core.mcp_server import setup_mcp

logger = structlog.get_logger()

# 전역 그래프 (lifespan에서 초기화)
app_state: dict = {"graph": None, "checkpointer": None, "mcp_manager": None, "memory_store": None}
KST = timezone(timedelta(hours=9))
DEFAULT_BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES = 45
DEFAULT_DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES = 45
DEFAULT_DELIVERY_AUTO_COLLECT_SERVICES = ["coupangeats", "yogiyo", "ddangyo", "baemin"]
DELIVERY_AUTO_COLLECT_OPERATOR_ACTION_ERROR_CODES = {
    "BAEMIN_SECURITY_BLOCKED",
    "COUPANGEATS_SECURITY_BLOCKED",
    "DDANGYO_NUMERIC_CAPTCHA_REQUIRED",
    "MISSING_CREDENTIALS",
    "PC_AGENT_LOGIN_REQUIRED",
    "PC_AGENT_SESSION_REQUIRED",
    "PORTAL_AUTH_CHALLENGE",
    "PORTAL_BLOCKED",
}
# AADS-FOOD-QUEUE-DRAIN-AGENT-ONLINE-MISMATCH-P0: 동일 사유로 연속 스킵될 때 로그 스팸을
# 줄이기 위한 사유별 연속 스킵 카운터. reason -> consecutive skip count.
_PC_AGENT_QUEUE_SKIP_STREAK: dict[str, int] = {}
_PC_AGENT_QUEUE_SKIP_LOG_EVERY = 10


def _is_active_api_container_for_background_jobs() -> bool:
    """Return true only for the published API slot when blue/green is active."""
    override = os.getenv("AADS_BACKGROUND_JOBS_FORCE_OWNER", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False

    expected_container = os.getenv("AADS_CONTAINER_NAME", "").strip()
    active_container_file = os.getenv("AADS_ACTIVE_CONTAINER_FILE", "/app/.active_container")
    if expected_container:
        try:
            with open(active_container_file, "r", encoding="utf-8") as handle:
                active_container = handle.read().strip()
            if active_container:
                return active_container == expected_container
        except OSError:
            pass

    expected_port = os.getenv("AADS_PUBLIC_PORT", "").strip()
    active_port_file = os.getenv("AADS_ACTIVE_PORT_FILE", "/app/.active_port")
    if expected_port:
        try:
            with open(active_port_file, "r", encoding="utf-8") as handle:
                active_port = handle.read().strip()
            if active_port:
                return active_port == expected_port
        except OSError:
            pass

    return True


def _active_only_background_job(job_name: str, func):
    """Prevent standby blue/green slots from running duplicate schedulers."""
    async def _wrapped(*args, **kwargs):
        if not _is_active_api_container_for_background_jobs():
            logger.info(
                "background_job_skip_inactive_api_container",
                job=job_name,
                container=os.getenv("AADS_CONTAINER_NAME", ""),
                port=os.getenv("AADS_PUBLIC_PORT", ""),
            )
            return None
        result = func(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    return _wrapped


def _try_acquire_process_lock(lock_path: str) -> int | None:
    from app.services.bank_collection_lock import try_acquire_bank_lock
    return try_acquire_bank_lock(lock_path)


def _release_process_lock(fd: int | None) -> None:
    if fd is None:
        return
    from app.services.bank_collection_lock import release_bank_lock
    release_bank_lock(fd)


def _process_lock_is_active(lock_path: str) -> bool:
    from app.services.bank_collection_lock import bank_lock_is_active
    return bank_lock_is_active(lock_path)


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name) or "").strip() or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    value = str(os.getenv(name) or "").strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _delivery_auto_collect_services(services: list[str] | None = None) -> list[str]:
    selected = [str(service).strip() for service in (services or DEFAULT_DELIVERY_AUTO_COLLECT_SERVICES) if str(service).strip()]
    priority = ["coupangeats"]
    return [service for service in priority if service in selected] + [
        service for service in selected if service not in priority
    ]


def _delivery_auto_collect_payload(
    agent_id: str = "",
    *,
    services: list[str] | None = None,
    mode: str = "",
    reason: str = "scheduled",
) -> dict:
    selected_services = _delivery_auto_collect_services(services)
    today = datetime.now(KST).date()
    baemin_only = set(selected_services) == {"baemin"}
    force_recreate_portal_sessions = reason in {"pc_agent_catchup", "coupangeats_catchup"} or mode == "full_backfill"
    if baemin_only:
        force_recreate_portal_sessions = _env_bool("YEOLJEONG_BAEMIN_FORCE_RECREATE_SESSIONS", False)
    payload = {
        "services": selected_services,
        "business_id": "all",
        "branch": "전체",
        "all_businesses": True,
        "background": False,
        "prefer_pc_agent": True,
        "require_pc_agent": True,
        "pc_agent_id": str(agent_id or ""),
        "force_recreate_portal_sessions": force_recreate_portal_sessions,
        "close_portal_browser_on_complete": True,
        "skip_financial_accounts": True,
        "sync_job_id": f"delivery-auto-{reason}-{today.isoformat()}",
    }
    if mode:
        payload["mode"] = mode
    if mode == "full_backfill" and "baemin" in selected_services:
        payload.update(
            {
                "date_from": os.getenv("YEOLJEONG_BAEMIN_BACKFILL_FROM", "2024-01-01"),
                "date_to": today.isoformat(),
                "max_orders": _env_int("YEOLJEONG_BAEMIN_BACKFILL_MAX_ORDERS", 20),
                "max_reviews": _env_int("YEOLJEONG_BAEMIN_BACKFILL_MAX_REVIEWS", 20),
                "window_days": _env_int("YEOLJEONG_BAEMIN_BACKFILL_WINDOW_DAYS", 1),
                "max_backfill_runs": _env_int("YEOLJEONG_BAEMIN_BACKFILL_BATCH_LIMIT", 1),
            }
        )
    return payload


def _delivery_auto_collect_count_total(row: dict) -> int:
    counts = row.get("counts") if isinstance(row.get("counts"), dict) else {}
    return sum(int(counts.get(kind) or 0) for kind in ("sales", "settlements", "reviews", "ads"))


def _delivery_auto_collect_service_catchup_due(
    statuses: list[dict],
    *,
    service: str,
    expected_scope_count: int = 4,
) -> bool:
    latest: dict[tuple[str, str], dict] = {}
    for row in statuses if isinstance(statuses, list) else []:
        if str(row.get("service") or "") != service:
            continue
        key = (str(row.get("business_id") or ""), str(row.get("branch") or ""))
        current = latest.get(key)
        if current is None or str(row.get("updated_at") or row.get("created_at") or "") > str(
            current.get("updated_at") or current.get("created_at") or ""
        ):
            latest[key] = row
    if service == "baemin" and _delivery_auto_collect_security_block_cooldown_active(list(latest.values())):
        return False
    if len(latest) < expected_scope_count:
        return True
    for row in latest.values():
        status = str(row.get("status") or "").strip()
        if status == "running":
            return False
        if status == "queued":
            return True
        if _delivery_auto_collect_operator_cooldown_active(row):
            return False
        if status in {"failed", "action_required"}:
            return True
        if str(row.get("error_code") or "").strip():
            return True
        if _delivery_auto_collect_count_total(row) <= 0:
            return True
    return False


def _delivery_auto_collect_row_time(row: dict) -> datetime | None:
    for key in ("updated_at", "finished_at", "started_at", "created_at"):
        value = str(row.get(key) or "").strip()
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        return parsed.astimezone(KST)
    return None


def _delivery_auto_collect_parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def _delivery_auto_collect_row_cooldown_until(row: dict) -> datetime | None:
    diagnostics = row.get("diagnostics") if isinstance(row.get("diagnostics"), dict) else {}
    return _delivery_auto_collect_parse_time(row.get("cooldown_until") or diagnostics.get("cooldown_until"))


def _delivery_auto_collect_operator_cooldown_active(row: dict) -> bool:
    error_code = str(row.get("error_code") or "").strip().upper()
    if error_code not in DELIVERY_AUTO_COLLECT_OPERATOR_ACTION_ERROR_CODES:
        return False
    cooldown_until = _delivery_auto_collect_row_cooldown_until(row)
    if cooldown_until:
        return cooldown_until > datetime.now(KST)
    cooldown_minutes = _env_int(
        "YEOLJEONG_DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES",
        DEFAULT_DELIVERY_OPERATOR_ACTION_COOLDOWN_MINUTES,
    )
    if cooldown_minutes <= 0:
        return False
    row_time = _delivery_auto_collect_row_time(row)
    return bool(row_time and row_time >= datetime.now(KST) - timedelta(minutes=cooldown_minutes))


def _delivery_auto_collect_services_in_operator_cooldown(
    statuses: list[dict],
    selected_services: list[str],
) -> set[str]:
    selected = set(selected_services)
    blocked: set[str] = set()
    latest: dict[tuple[str, str, str], dict] = {}
    for row in statuses if isinstance(statuses, list) else []:
        service = str(row.get("service") or "").strip()
        if service not in selected:
            continue
        key = (service, str(row.get("business_id") or ""), str(row.get("branch") or ""))
        current = latest.get(key)
        if current is None or str(row.get("updated_at") or row.get("created_at") or "") > str(
            current.get("updated_at") or current.get("created_at") or ""
        ):
            latest[key] = row
    for row in latest.values():
        if _delivery_auto_collect_operator_cooldown_active(row):
            blocked.add(str(row.get("service") or "").strip())
    return blocked


def _delivery_auto_collect_security_block_cooldown_active(statuses: list[dict]) -> bool:
    cooldown_minutes = _env_int(
        "YEOLJEONG_BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES",
        DEFAULT_BAEMIN_SECURITY_BLOCK_COOLDOWN_MINUTES,
    )
    if cooldown_minutes <= 0:
        return False
    cutoff = datetime.now(KST) - timedelta(minutes=cooldown_minutes)
    for row in statuses if isinstance(statuses, list) else []:
        if str(row.get("service") or "") != "baemin":
            continue
        error_code = str(row.get("error_code") or "").strip().upper()
        if error_code not in {"PORTAL_BLOCKED", "BAEMIN_SECURITY_BLOCKED"}:
            continue
        row_time = _delivery_auto_collect_row_time(row)
        if row_time and row_time >= cutoff:
            return True
    return False


def _delivery_auto_collect_baemin_catchup_due(
    statuses: list[dict],
    *,
    expected_scope_count: int = 4,
) -> bool:
    return _delivery_auto_collect_service_catchup_due(
        statuses,
        service="baemin",
        expected_scope_count=expected_scope_count,
    )


def _delivery_auto_collect_coupangeats_catchup_due(
    statuses: list[dict],
    *,
    expected_scope_count: int = 4,
) -> bool:
    return _delivery_auto_collect_service_catchup_due(
        statuses,
        service="coupangeats",
        expected_scope_count=expected_scope_count,
    )


def _delivery_auto_collect_coupangeats_priority_active(statuses: list[dict]) -> bool:
    if not _env_bool("YEOLJEONG_DELIVERY_COUPANGEATS_PRIORITY_OVER_BAEMIN", True):
        return False
    for row in statuses if isinstance(statuses, list) else []:
        if str(row.get("service") or "") != "coupangeats":
            continue
        if str(row.get("status") or "").strip() in {"running", "queued"}:
            return True
    return _delivery_auto_collect_coupangeats_catchup_due(statuses)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """서버 시작 시 그래프 + checkpointer + MCP 초기화."""
    # 로깅 설정 초기화
    import os
    json_logs = os.getenv("ENVIRONMENT", "development") == "production"
    configure_logging(log_level=settings.LOG_LEVEL, json_format=json_logs)
    logger.info("aads_server_starting", env=settings.ENVIRONMENT, json_logs=json_logs)

    # 모델 역할 표(llm_model_roles) 1회 선적재 — 이후 동기 조회가 루프를 막지 않게 한다. 실패 시 코드 시드.
    try:
        from app.services.model_roles import ensure_loaded as _ensure_model_roles
        await _ensure_model_roles()
    except Exception as _mre:
        logger.warning("model_roles_startup_preload_failed: " + str(_mre))

    # -- 서버 재시작 시 중단된 스트리밍: DB pool 초기화 후 resume (아래 참조) --
    # resume_interrupted_streams는 DB pool 이후에 실행됨 (line ~290)



    # -- [P1-Fix] restart recovery: check done files, set interrupted not error --
    try:
        import os as _os
        from app.core.db_pool import get_pool as _gp2
        _pool2 = _gp2()
        async with _pool2.acquire() as _c2:
            _running_jobs = await _c2.fetch(
                "SELECT job_id FROM pipeline_c_jobs WHERE status='running'"
            )
            _recovered = 0
            _interrupted = 0
            for _row in _running_jobs:
                _jid = _row["job_id"]
                _done_file = "/tmp/pipeline_c_" + _jid + ".done"
                try:
                    if _os.path.exists(_done_file):
                        _exit_code = open(_done_file).read().strip()
                        if _exit_code == "0":
                            await _c2.execute(
                                "UPDATE pipeline_c_jobs SET status='awaiting_approval',"
                                "phase='awaiting_approval',error_msg='recovered after restart'"
                                " WHERE job_id=$1", _jid
                            )
                            _recovered += 1
                        else:
                            await _c2.execute(
                                "UPDATE pipeline_c_jobs SET status='error',"
                                "error_msg='exit=" + str(_exit_code) + "' WHERE job_id=$1", _jid
                            )
                    else:
                        await _c2.execute(
                            "UPDATE pipeline_c_jobs SET status='interrupted',"
                            "error_msg='server restarted, nohup may still run'"
                            " WHERE job_id=$1", _jid
                        )
                        _interrupted += 1
                except Exception as _je:
                    logger.warning("startup_recovery_job_error job=" + _jid + ": " + str(_je))
            if _running_jobs:
                logger.info("startup_recovery total=" + str(len(_running_jobs)) + " recovered=" + str(_recovered) + " interrupted=" + str(_interrupted))
    except Exception as _e:
        logger.warning("startup_pipeline_c_cleanup_failed: " + str(_e))

        # Docker 샌드박스 이미지 사전 풀 (T-015, D-011)
    try:
        from app.services.sandbox import pull_images
        await pull_images()
        logger.info("sandbox_images_pulled")
    except Exception as e:
        logger.warning("sandbox_image_pull_failed_graceful_degradation", error=str(e))

    # AADS-186C: Langfuse 초기화 (optional — graceful degradation)
    try:
        from app.core.langfuse_config import init_langfuse
        lf_enabled = init_langfuse()
        logger.info("langfuse_status", enabled=lf_enabled)
    except Exception as e:
        logger.warning("langfuse_init_failed", error=str(e))

    # AADS-186C: Telegram 봇 초기화 (optional — graceful degradation)
    try:
        from app.services.telegram_bot import init_telegram_bot
        init_telegram_bot()
    except Exception as e:
        logger.warning("telegram_bot_init_failed", error=str(e))

    # AADS-186C: APScheduler 시작 (2분 주기 알림평가 + 09:00 KST 일일요약)
    scheduler = None
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        from app.services.alert_manager import get_alert_manager
        from app.services.telegram_bot import get_telegram_bot

        async def _run_alert_evaluation():
            try:
                mgr = get_alert_manager()
                alerts = await mgr.evaluate_rules()
                for alert in alerts:
                    await mgr.send_alert(alert)
            except Exception as e:
                logger.warning("scheduler_alert_eval_failed", error=str(e))

        async def _run_daily_summary():
            try:
                bot = get_telegram_bot()
                if bot and bot.is_ready:
                    await bot.send_daily_summary()
            except Exception as e:
                logger.warning("scheduler_daily_summary_failed", error=str(e))

        async def _run_weekly_briefing():
            """AADS-186E-3: 주간 CEO 브리핑 — AutonomousExecutor 기반 자율 생성."""
            try:
                from datetime import datetime
                from zoneinfo import ZoneInfo
                from app.services.autonomous_executor import generate_weekly_briefing

                now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
                logger.info("weekly_briefing_started", date=now_kst.strftime("%Y-%m-%d"))

                briefing = await generate_weekly_briefing()

                bot = get_telegram_bot()
                if bot and bot.is_ready:
                    header = f"📊 *AADS 주간 CEO 브리핑* — {now_kst.strftime('%Y-%m-%d')} (월)\n\n"
                    # Telegram 메시지 최대 4096자
                    msg = header + briefing[:3800] + "\n\n🔗 https://aads.newtalk.kr/"
                    await bot.send_message(msg)
                    logger.info("weekly_briefing_sent")
                else:
                    logger.warning("weekly_briefing_telegram_unavailable")
            except Exception as e:
                logger.warning("weekly_briefing_failed", error=str(e))

        async def _run_weekly_goal_progress():
            """Send milestone achievement rates only to the owning AADS sessions."""
            try:
                from app.services.goal_report import report_weekly_goal_progress

                result = await report_weekly_goal_progress(None)
                logger.info("weekly_goal_progress_done", **result)
            except Exception as e:
                logger.warning("weekly_goal_progress_failed", error=str(e)[:200])

        # Unified Healer 초기화
        from app.services.unified_healer import healing_cycle, initialize as healer_init

        async def _run_healing_cycle():
            try:
                await healing_cycle()
            except Exception as e:
                logger.warning("scheduler_healing_cycle_failed", error=str(e))

        async def _run_periodic_model_registry_sync():
            try:
                from app.services.model_registry import sync_model_registry

                result = await sync_model_registry(
                    triggered_by="scheduler",
                    reason="periodic_refresh",
                )
                if result.get("ok"):
                    logger.info(
                        "model_registry_periodic_sync_done",
                        models_synced=result.get("models_synced", 0),
                        normalized_providers=result.get("normalized_providers", {}),
                        review_required_providers=result.get("review_required_providers", []),
                    )
                else:
                    logger.warning(
                        "model_registry_periodic_sync_failed",
                        error=result.get("error", "unknown"),
                    )
            except Exception as e:
                logger.warning("model_registry_periodic_sync_failed", error=str(e))

        async def _run_activation_retry_sync():
            """429/timeout/5xx 로 검증 대기 중인 모델의 backoff 가 끝났을 때만 sync 한다(없으면 호출 0)."""
            try:
                from app.services.model_registry import has_due_activation_retry, sync_model_registry

                if await has_due_activation_retry():
                    await sync_model_registry(triggered_by="scheduler", reason="activation_retry")
            except Exception as e:
                logger.warning("model_activation_retry_failed", error=str(e)[:200])

        # 한 단계가 멎으면 **오케스트레이션 전체가 멎는다.**
        #
        # 2026-09-17 실측. 23:49:21(UTC) 에 시작한 사이클이 담당 세션에 지시를
        # 넣는 `send_message_stream` 에서 돌아오지 않았고, 이 잡은
        # `max_instances=1` 이라 그 뒤 5분 넘게 매 분 이것만 찍었다:
        #
        #     Execution of job ... skipped: maximum number of running instances reached (1)
        #
        # 그 사이 마일스톤 확정(`confirm_milestone`)이 들어왔는데도
        # `goals.progress` 는 0.0 인 채였고 다음 마일스톤도 열리지 않았다 —
        # 그 갱신은 이 사이클 안의 `advance_active_goals` 에서만 일어나기
        # 때문이다. 즉 **담당 한 명의 긴 턴이 전 프로젝트의 목표 진행을 멈춘다.**
        #
        # 그래서 바깥(LLM 스트림)을 기다리는 단계마다 시간 상한을 건다. 상한에
        # 걸리면 그 주기만 거르고 다음 주기에 다시 온다 — 멎은 채로 기다리는
        # 것보다 한 번 거르는 편이 낫다 (R-BG "시간 상한을 건다").
        _GOAL_STAGE_TIMEOUT = float(
            os.getenv("AADS_GOAL_CONTROL_STAGE_TIMEOUT_SECONDS", "120")
        )

        async def _run_goal_control_cycle():
            """Reconcile goal evidence and advance active AADS goals.

            The scheduler wrapper below executes this only on the routed API slot.
            The reconciler is idempotent and never deletes links; the state machine
            remains the single authority for milestone completion and advancement.
            """
            lock_conn = None
            lock_acquired = False
            try:
                import asyncio

                from app.core.db_pool import get_pool
                from app.services.goal_link_reconciler import reconcile
                from app.services.goal_manager import goal_state_machine
                from app.services.release_evidence import reconcile_release_links

                # Active-slot routing is the first fence. A PostgreSQL advisory
                # lock is the second fence so a cutover overlap cannot mutate the
                # same goal timeline from two API processes.
                lock_conn = await get_pool().acquire()
                lock_acquired = bool(
                    await lock_conn.fetchval(
                        "SELECT pg_try_advisory_lock(hashtext('aads_goal_control_cycle'))"
                    )
                )
                if not lock_acquired:
                    logger.info("goal_control_cycle_skipped_lock_held")
                    return

                # 여기도 프로젝트를 박아 두면 안 된다 — 아래 advance 와
                # 같은 이유다. 링크가 재조정되지 않으면 목표가 전진할 근거가
                # 만들어지지 않는다.
                reconciled = await reconcile(
                    None,
                    dry_run=False,
                    limit=200,
                    detach_legacy=False,
                    actor="goal_control_scheduler",
                )
                # Release evidence runs inside the same advisory-lock fence and
                # reads only DB state (no git in the container).  It promotes a
                # link to completed solely when the job's commit is recorded as
                # exact/ancestor provenance of a certified deploy_run, then hands
                # milestone completion back to the state machine below.
                released = await reconcile_release_links(
                    None,
                    dry_run=False,
                    limit=200,
                    actor="goal_control_scheduler",
                )
                # 프로젝트를 박아 두면 나머지가 통째로 방치된다.
                #
                # 2026-09-14 실측. 여기가 `"AADS"` 로 고정돼 있어서 GO100 의
                # #310(일일 누적수익 3%)은 물론이고 NAS·NTV2·SF 의 진행 중
                # 목표들도 스케줄러가 아예 건드리지 않고 있었다. 골
                # 오케스트레이션이 한 프로젝트에서만 돌고 있었던 셈이다.
                # 목표별 실패는 advance_active_goals 안에서 격리된다. 여기서는
                # 목록 조회 같은 전체 실패가 와도 dispatch·triage 가 돌게 한다.
                advanced = {"checked": 0, "advanced": 0, "failed": 0}
                try:
                    advanced = await goal_state_machine.advance_active_goals(None)
                except Exception as e_adv:
                    logger.warning("goal_advance_failed", error=str(e_adv)[:200])

                # 상태만 옮기고 끝내면 담당은 자기 차례가 온 줄 모른다.
                # 착수한 마일스톤의 담당 세션에 실제로 말을 건다.
                dispatched = {"sent": 0, "gave_up": 0}
                try:
                    from app.services.goal_dispatch import dispatch_pending_milestones

                    dispatched = await asyncio.wait_for(
                        dispatch_pending_milestones(None), _GOAL_STAGE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    # 담당의 답이 길어진 것이지 실패가 아니다. 보낸 기록은
                    # 이미 남았으므로 다음 주기가 이어받는다.
                    logger.warning("goal_dispatch_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_disp:
                    logger.warning("goal_dispatch_failed", error=str(e_disp)[:200])

                # 담당 없는 막힘 마일스톤·업무는 주도에게 정리 요청만 보낸다.
                # 상태를 바꾸거나 재착수하지 않는다.
                try:
                    from app.services.goal_dispatch import triage_unowned_milestones

                    await asyncio.wait_for(
                        triage_unowned_milestones(None), _GOAL_STAGE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logger.warning("goal_lead_triage_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_tri:
                    logger.warning("goal_lead_triage_failed", error=str(e_tri)[:200])

                # 재작업 소진 요청의 발송·무응답 판정·대표님 상신은 기록과 분리해 여기서 처리한다.
                try:
                    from app.services.goal_retry_exhaust_triage import sweep_exhaust_requests

                    await asyncio.wait_for(sweep_exhaust_requests(), _GOAL_STAGE_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.warning("goal_retry_exhaust_sweep_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_exh:
                    logger.warning("goal_retry_exhaust_sweep_failed", error=str(e_exh)[:200])

                # 담당이 신고한 완료를 주도에게 확인받는다.
                #
                # 이것이 없으면 마일스톤이 `review` 에서 영원히 멈춘다 —
                # 담당은 끝냈고 주도는 물어본 적이 없으니 아무도 안 움직인다.
                reviewed = {"asked": 0, "escalated": 0}
                try:
                    from app.services.milestone_review import ask_pending_reviews

                    reviewed = await asyncio.wait_for(
                        ask_pending_reviews(None), _GOAL_STAGE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logger.warning("milestone_review_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_rev:
                    logger.warning("milestone_review_failed", error=str(e_rev)[:200])

                # 기한은 알리되 멈추지 않는다 — 자동 중단은 대표님이
                # 모르시는 사이에 목표를 죽인다.
                try:
                    from app.services.orchestration_limits import check_deadlines

                    await check_deadlines(None)
                except Exception as e_dl:
                    logger.warning("deadline_check_failed", error=str(e_dl)[:200])

                try:
                    from app.services.goal_report import triage_blocked_milestones

                    await asyncio.wait_for(triage_blocked_milestones(), _GOAL_STAGE_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.warning("goal_blocked_triage_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_triage:
                    logger.warning("goal_blocked_triage_failed", error=str(e_triage)[:200])

                # 담당에게 일을 시켰으면 결과를 대표님께 알려야 한다.
                # 이게 없으면 대표님이 화면을 직접 열어 확인해야 한다.
                reported = {"reported": 0}
                try:
                    from app.services.goal_report import report_goal_events

                    reported = await asyncio.wait_for(
                        report_goal_events(None), _GOAL_STAGE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    logger.warning("goal_report_timeout", limit=_GOAL_STAGE_TIMEOUT)
                except Exception as e_rep:
                    logger.warning("goal_report_failed", error=str(e_rep)[:200])

                logger.info(
                    "goal_control_cycle_done",
                    repaired=reconciled.get("repaired", 0),
                    release_completed=released.get("completed", 0),
                    checked=advanced.get("checked", 0),
                    advanced=advanced.get("advanced", 0),
                    advance_failed=advanced.get("failed", 0),
                    dispatched=dispatched.get("sent", 0),
                    dispatch_gave_up=dispatched.get("gave_up", 0),
                    review_asked=reviewed.get("asked", 0),
                    review_escalated=reviewed.get("escalated", 0),
                    reported=reported.get("reported", 0),
                )
            except Exception as e:
                logger.warning("goal_control_cycle_failed", error=str(e))
            finally:
                if lock_conn is not None:
                    if lock_acquired:
                        try:
                            await lock_conn.execute(
                                "SELECT pg_advisory_unlock(hashtext('aads_goal_control_cycle'))"
                            )
                        except Exception as unlock_error:
                            logger.warning("goal_control_cycle_unlock_failed", error=str(unlock_error))
                    await get_pool().release(lock_conn)

        async def _run_approval_expiry():
            try:
                from app.services.approval_expiry import expire_stale_pending_approvals

                await expire_stale_pending_approvals()
            except Exception as e:
                logger.warning("approval_expiry_failed: %s", str(e)[:200])

        async def _run_rate_limit_recovery():
            """만료된 rate_limited_until 자동 클리어 + 비활성 키 재활성화 + 모델 재활성화."""
            try:
                from app.core.db_pool import get_pool
                pool = get_pool()
                needs_sync = False
                async with pool.acquire() as conn:
                    cleared = await conn.fetch(
                        """
                        UPDATE llm_api_keys
                        SET rate_limited_until = NULL, updated_at = NOW()
                        WHERE rate_limited_until IS NOT NULL
                          AND rate_limited_until <= NOW()
                        RETURNING id, provider, key_name
                        """
                    )
                    if cleared:
                        key_names = [r["key_name"] for r in cleared]
                        logger.info("rate_limit_recovery: cleared %d expired rate limits: %s", len(cleared), key_names)
                        needs_sync = True

                    reactivated = await conn.fetch(
                        """
                        UPDATE llm_api_keys
                        SET is_active = TRUE, updated_at = NOW()
                        WHERE is_active = FALSE
                          AND manual_disabled = FALSE
                          AND (rate_limited_until IS NULL OR rate_limited_until <= NOW())
                          AND encrypted_value IS NOT NULL
                          AND key_name NOT IN ('OPENAI_API_KEY')
                        RETURNING id, provider, key_name
                        """
                    )
                    if reactivated:
                        reactivated_names = [r["key_name"] for r in reactivated]
                        logger.info("rate_limit_recovery: reactivated %d keys: %s", len(reactivated), reactivated_names)
                        needs_sync = True

                    stale_models = await conn.fetchval(
                        """
                        SELECT COUNT(*) FROM llm_models m
                        WHERE m.provider = 'anthropic'
                          AND m.is_active = FALSE
                          AND m.discovery_source = 'template'
                          AND EXISTS (
                            SELECT 1 FROM llm_api_keys k
                            WHERE k.provider = 'anthropic'
                              AND k.is_active = TRUE
                              AND (k.rate_limited_until IS NULL OR k.rate_limited_until <= NOW())
                          )
                        """
                    )
                    if stale_models and stale_models > 0:
                        logger.info("rate_limit_recovery: %d stale anthropic template models detected, forcing sync", stale_models)
                        needs_sync = True

                if needs_sync:
                    from app.services.model_registry import invalidate_registry_cache, sync_model_registry
                    from app.core.llm_key_provider import invalidate_key_cache
                    invalidate_key_cache()
                    invalidate_registry_cache()
                    await sync_model_registry(
                        triggered_by="rate_limit_recovery",
                        reason="expired_keys_or_stale_models",
                    )
            except Exception as e:
                logger.warning("rate_limit_recovery_failed: %s", str(e)[:200])

        async def _run_stale_execution_cleanup():
            """Auto-retry or settle stale running executions that block sessions."""
            try:
                from app.core.db_pool import get_pool as _sep
                from app.services.chat_service import (
                    _resume_single_stream as _watchdog_resume_single_stream,
                    get_active_bg_tasks as _get_active_bg_tasks,
                    _has_meaningful_partial_content as _has_meaningful_partial_content_watchdog,
                    _strip_streaming_progress_markers as _strip_streaming_progress_markers_watchdog,
                    _EXECUTION_LEASE_SECONDS as _execution_lease_seconds_watchdog,
                    _EXECUTION_OWNER_INSTANCE as _execution_owner_instance_watchdog,
                )
                import asyncio as _watchdog_asyncio

                _pool = _sep()
                _active_sids = {
                    sid for sid, is_active in (_get_active_bg_tasks() or {}).items()
                    if is_active
                }
                async with _pool.acquire() as conn:
                    candidates = await conn.fetch(
                        """
                        SELECT te.id,
                               te.session_id,
                               te.requested_model,
                               te.owner_epoch,
                               te.retry_count,
                               te.error_message,
                               te.status AS execution_status,
                               (
                                 te.status = 'interrupted'
                                 AND te.completed_at IS NOT NULL
                                 AND te.updated_at > NOW() - INTERVAL '6 hours'
                                 AND te.retry_count < 8
                                 AND (
                                   COALESCE(te.error_message, '') = 'recovery_auto_retry_scheduled'
                                   OR COALESCE(te.error_message, '') LIKE 'interrupted_auto_retry_scheduled:%'
                                 )
                                 AND NOT EXISTS (
                                   SELECT 1
                                   FROM chat_turn_executions newer_te
                                   JOIN chat_messages newer_am
                                     ON newer_am.id = newer_te.assistant_message_id
                                   WHERE newer_te.session_id = te.session_id
                                     AND newer_te.started_at > te.started_at
                                     AND newer_te.status = 'completed'
                                     AND COALESCE(newer_am.is_hidden, FALSE) = FALSE
                                 )
                               ) AS stranded_auto_resume,
                               COALESCE(ph.id, te.assistant_message_id) AS assistant_message_id,
                               COALESCE(ph.content, am.content, '') AS partial_content,
                               COALESCE(um.content, '') AS last_user_msg,
                               pj.job_id AS pipeline_job_id,
                               pj.status AS pipeline_job_status,
                               w.name AS workspace_name
                        FROM chat_turn_executions te
                        JOIN chat_sessions s
                          ON s.id = te.session_id
                        JOIN chat_workspaces w
                          ON w.id = s.workspace_id
                        LEFT JOIN chat_messages am
                          ON am.id = te.assistant_message_id
                        LEFT JOIN chat_messages um
                          ON um.id = te.user_message_id
                        LEFT JOIN LATERAL (
                            SELECT job_id, status
                            FROM pipeline_jobs
                            WHERE COALESCE(um.content, '') LIKE '%' || job_id || '%'
                            ORDER BY updated_at DESC
                            LIMIT 1
                        ) pj ON TRUE
                        LEFT JOIN LATERAL (
                            SELECT id, content
                            FROM chat_messages
                            WHERE execution_id = te.id
                              AND intent = 'streaming_placeholder'
                            ORDER BY created_at DESC
                            LIMIT 1
                        ) ph ON TRUE
                        WHERE (
                          te.status IN ('running', 'retrying')
                          AND COALESCE(te.heartbeat_at, te.updated_at, te.started_at) < NOW() - INTERVAL '90 seconds'
                          AND te.started_at < NOW() - INTERVAL '2 minutes'
                        )
                        OR (
                          te.status IN ('running', 'retrying')
                          AND te.started_at < NOW() - INTERVAL '6 hours'
                        )
                        OR (
                          te.status = 'interrupted'
                          AND te.completed_at IS NOT NULL
                          AND te.updated_at > NOW() - INTERVAL '6 hours'
                          AND te.retry_count < 8
                          AND (
                            COALESCE(te.error_message, '') = 'recovery_auto_retry_scheduled'
                            OR COALESCE(te.error_message, '') LIKE 'interrupted_auto_retry_scheduled:%'
                          )
                          AND NOT EXISTS (
                            SELECT 1
                            FROM chat_turn_executions newer_te
                            JOIN chat_messages newer_am
                              ON newer_am.id = newer_te.assistant_message_id
                            WHERE newer_te.session_id = te.session_id
                              AND newer_te.started_at > te.started_at
                              AND newer_te.status = 'completed'
                              AND COALESCE(newer_am.is_hidden, FALSE) = FALSE
                          )
                        )
                        """
                    )
                    _claimable = [
                        r for r in candidates
                        if str(r["session_id"]) not in _active_sids
                    ]
                    def _should_settle_without_retry(row) -> bool:
                        """Do not replay abandoned turns that already preserved useful output."""
                        _err = str(row["error_message"] or "")
                        _user_msg = str(row["last_user_msg"] or "")
                        _pipeline_status = str(row["pipeline_job_status"] or "")
                        _clean = _strip_streaming_progress_markers_watchdog(row["partial_content"] or "")
                        _terminal_pipeline_review = (
                            _user_msg.startswith("[시스템] Pipeline Runner 작업 AI 검수 요청")
                            and _pipeline_status
                            and _pipeline_status not in {
                                "queued",
                                "claimed",
                                "running",
                                "awaiting_approval",
                                "approved",
                                "deploying",
                                "restarting",
                            }
                        )
                        return (
                            (
                                "missing_done_event" in _err
                                and "client_gone=True" in _err
                                and _has_meaningful_partial_content_watchdog(_clean)
                            )
                            or _terminal_pipeline_review
                        )

                    _watchdog_retry_enabled = os.getenv("AADS_WATCHDOG_AUTO_RETRY", "1") == "1"
                    _retry_rows = [
                        r for r in _claimable
                        if (
                            (
                                bool(r["stranded_auto_resume"])
                                and (r["retry_count"] or 0) < 8
                            )
                            or (
                                _watchdog_retry_enabled
                                and (r["retry_count"] or 0) < 2
                                and (r["last_user_msg"] or "").strip()
                                and not _should_settle_without_retry(r)
                            )
                        )
                    ]
                    _retry_ids = [r["id"] for r in _retry_rows]
                    _retry_claimed = []
                    if _retry_ids:
                        _retry_claimed = await conn.fetch(
                            """
                            UPDATE chat_turn_executions
                            SET status = 'retrying',
                                retry_count = retry_count + 1,
                                completed_at = NULL,
                                owner_instance = $2,
                                owner_epoch = owner_epoch + 1,
                                heartbeat_at = NOW(),
                                lease_expires_at = NOW() + ($3::int * INTERVAL '1 second'),
                                updated_at = NOW(),
                                interruption_diagnostics = (
                                    COALESCE(interruption_diagnostics, '{}'::jsonb)
                                    - 'watchdog_settled_without_retry'
                                    - 'auto_resume_scheduled'
                                )
                                    || jsonb_build_object(
                                        'watchdog_auto_retry_scheduled', TRUE,
                                        'auto_resume_scheduled', TRUE,
                                        'watchdog_retry_source', CASE
                                            WHEN status = 'interrupted' THEN 'stranded_interrupted'
                                            ELSE 'stale_running'
                                        END,
                                        'watchdog_retry_previous_status', status,
                                        'watchdog_retry_count_next', retry_count + 1,
                                        'captured_at', NOW()
                                    ),
                                error_message = CASE
                                    WHEN status = 'interrupted' THEN 'watchdog_stranded_interrupted_retry_scheduled'
                                    ELSE 'watchdog_auto_retry_scheduled policy=20m+10m_or_45m+20m'
                                END
                            WHERE id = ANY($1::uuid[])
                              AND (
                                owner_instance IS NULL
                                OR lease_expires_at IS NULL
                                OR lease_expires_at <= NOW()
                              )
                              AND (
                                (
                                  status IN ('running', 'retrying')
                                  AND COALESCE(heartbeat_at, updated_at, started_at) < NOW() - INTERVAL '90 seconds'
                                  AND started_at < NOW() - INTERVAL '2 minutes'
                                )
                                OR (
                                  status IN ('running', 'retrying')
                                  AND started_at < NOW() - INTERVAL '6 hours'
                                )
                                OR (
                                  status = 'interrupted'
                                  AND completed_at IS NOT NULL
                                  AND updated_at > NOW() - INTERVAL '6 hours'
                                  AND retry_count < 8
                                  AND (
                                    COALESCE(error_message, '') = 'recovery_auto_retry_scheduled'
                                    OR COALESCE(error_message, '') LIKE 'interrupted_auto_retry_scheduled:%'
                                  )
                                  AND NOT EXISTS (
                                    SELECT 1
                                    FROM chat_turn_executions newer_te
                                    JOIN chat_messages newer_am
                                      ON newer_am.id = newer_te.assistant_message_id
                                    WHERE newer_te.session_id = chat_turn_executions.session_id
                                      AND newer_te.started_at > chat_turn_executions.started_at
                                      AND newer_te.status = 'completed'
                                      AND COALESCE(newer_am.is_hidden, FALSE) = FALSE
                                  )
                                )
                              )
                            RETURNING id, owner_epoch
                            """,
                            _retry_ids,
                            _execution_owner_instance_watchdog,
                            _execution_lease_seconds_watchdog,
                        )
                    _claimed_epochs = {r["id"]: r["owner_epoch"] for r in _retry_claimed}
                    _claimed_ids = set(_claimed_epochs)
                    for row in _retry_rows:
                        if row["id"] not in _claimed_ids:
                            continue
                        _sid = str(row["session_id"])
                        _eid = str(row["id"])
                        _placeholder_id = row["assistant_message_id"]
                        if not _placeholder_id:
                            _placeholder_id = await conn.fetchval(
                                """
                                INSERT INTO chat_messages (
                                    session_id, execution_id, role, content, intent, model_used, tools_called
                                )
                                VALUES ($1::uuid, $2::uuid, 'assistant', $3, 'streaming_placeholder', 'streaming', '[]'::jsonb)
                                ON CONFLICT (execution_id) WHERE intent = 'streaming_placeholder' AND execution_id IS NOT NULL
                                DO UPDATE SET content = COALESCE(chat_messages.content, EXCLUDED.content), edited_at = NOW()
                                RETURNING id
                                """,
                                _sid,
                                _eid,
                                row["partial_content"] or "",
                            )
                        await conn.execute(
                            """
                            UPDATE chat_turn_executions
                            SET assistant_message_id = $2,
                                updated_at = NOW()
                            WHERE id = $1::uuid
                            """,
                            _eid,
                            _placeholder_id,
                        )
                        await conn.execute(
                            """
                            UPDATE chat_sessions
                            SET current_execution_id = $2,
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            row["session_id"],
                            row["id"],
                        )
                        _resume_task = _watchdog_asyncio.create_task(
                            _watchdog_resume_single_stream(
                                _sid,
                                _placeholder_id,
                                row["partial_content"] or "",
                                row["last_user_msg"] or "",
                                row["workspace_name"] or "CEO",
                                execution_id=_eid,
                                requested_model=row["requested_model"],
                                owner_epoch=_claimed_epochs.get(row["id"]),
                            )
                        )

                        def _on_watchdog_resume_done(
                            _task,
                            _session_id=_sid,
                            _execution_id=_eid,
                        ):
                            if _task.cancelled():
                                logger.warning(
                                    "watchdog_auto_retry_cancelled session=%s execution=%s",
                                    _session_id[:8],
                                    _execution_id[:8],
                                )
                                return
                            _exc = _task.exception()
                            if _exc:
                                logger.error(
                                    "watchdog_auto_retry_escaped session=%s execution=%s error=%s",
                                    _session_id[:8],
                                    _execution_id[:8],
                                    _exc,
                                )

                        _resume_task.add_done_callback(_on_watchdog_resume_done)
                    _settle_ids = [
                        r["id"] for r in _claimable
                        if r["id"] not in set(_retry_ids)
                    ]
                    if not _settle_ids:
                        if _claimed_ids:
                            logger.info(
                                "stale_execution_watchdog: auto-retry scheduled %d executions",
                                len(_claimed_ids),
                            )
                        return
                    settled = await conn.fetch(
                        """
                        UPDATE chat_turn_executions
                        SET status = 'interrupted',
                            completed_at = COALESCE(completed_at, NOW()),
                            updated_at = NOW(),
                            interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb)
                                || jsonb_build_object(
                                    'watchdog_settled_without_retry', TRUE,
                                    'watchdog_settle_reason', COALESCE(error_message, 'auto-settled by stale execution watchdog'),
                                    'watchdog_retry_enabled', $2::boolean,
                                    'captured_at', NOW()
                                ),
                            error_message = COALESCE(error_message, 'auto-settled by stale execution watchdog')
                        WHERE id = ANY($1::uuid[])
                          AND status IN ('running', 'retrying')
                          AND (
                            (
                              COALESCE(last_event_id, '') = ''
                              AND started_at < NOW() - INTERVAL '20 minutes'
                              AND updated_at < NOW() - INTERVAL '10 minutes'
                            )
                            OR (
                              COALESCE(last_event_id, '') <> ''
                              AND started_at < NOW() - INTERVAL '45 minutes'
                              AND updated_at < NOW() - INTERVAL '20 minutes'
                            )
                            OR (
                              started_at < NOW() - INTERVAL '30 minutes'
                              AND COALESCE(actual_model, '') = ''
                            )
                            OR (
                              started_at < NOW() - INTERVAL '90 minutes'
                            )
                          )
                        RETURNING id, session_id
                        """,
                        _settle_ids,
                        _watchdog_retry_enabled,
                    )
                    if settled:
                        _sids = list({r["session_id"] for r in settled})
                        _execution_ids = [r["id"] for r in settled]
                        await conn.execute(
                            """
                            UPDATE chat_messages
                            SET content = CASE
                                    WHEN trim(COALESCE(content, '')) = ''
                                        THEN '⚠️ 응답이 중단되었습니다. 다시 시도해 주세요.'
                                    ELSE regexp_replace(
                                        content,
                                        E'\\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\\s*$',
                                        ''
                                    )
                                END,
                                intent = 'interrupted_partial',
                                model_used = 'interrupted',
                                edited_at = NOW()
                            WHERE execution_id = ANY($1::uuid[])
                              AND intent = 'streaming_placeholder'
                            """,
                            _execution_ids,
                        )
                        await conn.execute(
                            """
                            UPDATE chat_sessions
                            SET current_execution_id = NULL, updated_at = NOW()
                            WHERE id = ANY($1::uuid[])
                              AND current_execution_id IS NOT NULL
                            """,
                            _sids,
                        )
                        logger.info(
                            "stale_execution_watchdog: auto-retry scheduled %d, settled %d executions in %d sessions",
                            len(_claimed_ids), len(settled), len(_sids),
                        )
            except Exception as e:
                logger.warning("stale_execution_watchdog_failed: %s", str(e)[:200])

        # 사용자 예약(user_*) 전용 영속 jobstore. default(메모리)는 그대로 둔다 —
        # 시스템 잡은 _add_active_only_job 클로저라 pickle 불가.
        # 실패해도 startup 을 막지 않고 persistent 없이 기동한다.
        _scheduler_jobstores: dict = {}
        try:
            from app.core.db_urls import to_sync_psycopg_url
            from app.core.persistent_jobstore import (
                PERSISTENT_JOBS_TABLE,
                PERSISTENT_JOBSTORE_ALIAS,
                SlotGatedJobStore,
            )

            _persistent_store = SlotGatedJobStore(
                url=to_sync_psycopg_url(os.getenv("DATABASE_URL", "")),
                tablename=PERSISTENT_JOBS_TABLE,
                engine_options={"connect_args": {"connect_timeout": 5}},
                is_active=_is_active_api_container_for_background_jobs,
            )
            # scheduler.start() 가 여기서 실패하면 시스템 잡 전체가 죽으므로 미리 연결을 확인한다.
            with _persistent_store.engine.connect():
                pass
            _scheduler_jobstores[PERSISTENT_JOBSTORE_ALIAS] = _persistent_store
        except Exception as _js_exc:
            logger.warning(
                "apscheduler_persistent_jobstore_unavailable",
                error_type=type(_js_exc).__name__,
            )

        scheduler = AsyncIOScheduler(jobstores=_scheduler_jobstores)
        _scheduler_add_job = scheduler.add_job
        app.state.scheduler_add_job_raw = _scheduler_add_job

        def _add_active_only_job(func, *args, **kwargs):
            job_name = str(kwargs.get("id") or getattr(func, "__name__", "background_job"))
            return _scheduler_add_job(_active_only_background_job(job_name, func), *args, **kwargs)

        scheduler.add_job = _add_active_only_job
        # 러너 업무/승인 카드 TODO 를 전 세션에 동기화
        from app.services.runner_todo_sync import sync_runner_todos
        scheduler.add_job(sync_runner_todos, "interval", seconds=60,
                          id="runner_todo_sync", max_instances=1, coalesce=True)
        from app.services.approval_card_execution import recover_approved_cards
        scheduler.add_job(recover_approved_cards, "interval", seconds=15,
                          id="approval_card_recovery", max_instances=1, coalesce=True)
        # 결정 없이 만료된 승인을 요청 세션의 [P1] TODO 로 되돌린다 (feature_flags: expired_approval_todos)
        from app.services.expired_approval_todos import sync_expired_approval_todos
        scheduler.add_job(sync_expired_approval_todos, "interval", minutes=5,
                          id="expired_approval_todos", max_instances=1, coalesce=True)
        from app.services.instruction_todo_sync import sync_instruction_todos
        scheduler.add_job(sync_instruction_todos, "interval", seconds=60,
                          id="instruction_todo_sync", max_instances=1, coalesce=True)
        from app.services.todo_nudge import run_todo_nudge_cycle
        scheduler.add_job(run_todo_nudge_cycle, "interval", minutes=30, id="todo_nudge", max_instances=1, coalesce=True)
        from app.services.stuck_work_patrol import run_stuck_work_patrol_cycle
        scheduler.add_job(run_stuck_work_patrol_cycle, "interval", minutes=15,
                          id="stuck_work_patrol", max_instances=1, coalesce=True)
        from app.services.ohvis_system_push import run_ohvis_push_cycle, run_ohvis_push_digest
        scheduler.add_job(run_ohvis_push_cycle, "interval", seconds=60,
                          id="ohvis_system_push", max_instances=1, coalesce=True)
        scheduler.add_job(run_ohvis_push_digest, CronTrigger(hour="9,18", minute=0, timezone="Asia/Seoul"),
                          id="ohvis_system_push_digest", max_instances=1, coalesce=True, misfire_grace_time=3600)
        # 2분마다 규칙 평가
        scheduler.add_job(_run_alert_evaluation, "interval", minutes=2, id="alert_eval")
        # 30초마다 자율복구 사이클
        scheduler.add_job(_run_healing_cycle, "interval", seconds=30, id="healing_cycle")
        # 60초마다 만료된 rate limit 자동 복구 + 모델 재활성화
        scheduler.add_job(_run_rate_limit_recovery, "interval", seconds=60, id="rate_limit_recovery")
        # 90초마다 stale execution 자동 정리 (세션 차단 방지)
        scheduler.add_job(_run_stale_execution_cleanup, "interval", seconds=90, id="stale_execution_watchdog")
        # 기한 지난 승인 대기 카드를 expired 로 닫는다 (approval-system-hardening FR-9).
        scheduler.add_job(
            _run_approval_expiry,
            "interval",
            minutes=5,
            id="approval_expiry",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        # Goal Control Loop: terminal runner status reconciliation and deterministic
        # milestone advancement. max_instances/coalesce prevent overlapping sweeps.
        scheduler.add_job(
            _run_goal_control_cycle,
            "interval",
            seconds=max(30, int(os.getenv("AADS_GOAL_CONTROL_INTERVAL_SECONDS", "60"))),
            id="goal_control_cycle",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        # 최신 LLM catalog 반영 — 기본 6시간 주기
        scheduler.add_job(
            _run_periodic_model_registry_sync,
            "interval",
            hours=max(1, int(os.getenv("LLM_MODEL_REGISTRY_SYNC_HOURS", "6"))),
            id="llm_model_registry_sync",
        )
        scheduler.add_job(
            _run_activation_retry_sync,
            "interval",
            minutes=max(5, int(os.getenv("LLM_MODEL_ACTIVATION_RETRY_CHECK_MINUTES", "10"))),
            id="llm_model_activation_retry",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # 매일 09:00 KST (= UTC 00:00)
        scheduler.add_job(_run_daily_summary, CronTrigger(hour=0, minute=0, timezone="UTC"), id="daily_summary")
        from app.services.runner_repeat_guard import send_daily_report
        scheduler.add_job(send_daily_report, CronTrigger(hour=9, minute=0, timezone="Asia/Seoul"),
                          id="runner_repeat_guard_daily_report", max_instances=1, coalesce=True)
        # 매주 월요일 09:00 KST (= UTC 00:00, day_of_week=mon) — AADS-186D
        scheduler.add_job(
            _run_weekly_briefing,
            CronTrigger(day_of_week="mon", hour=0, minute=0, timezone="UTC"),
            id="weekly_briefing",
        )
        # 목표별 달성률은 외부 알림 없이 각 목표 담당 세션 인박스로만 전달한다.
        scheduler.add_job(
            _run_weekly_goal_progress,
            CronTrigger(day_of_week="mon", hour=0, minute=0, timezone="UTC"),
            id="weekly_goal_progress",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        # F11: 매일 03:00 UTC — ai_observations GC (confidence 감쇠 + 삭제)
        async def _run_memory_gc():
            try:
                from app.core.memory_gc import gc_observations
                from app.core.db_pool import get_pool
                await gc_observations(get_pool())
            except Exception as e:
                logger.warning(f"memory_gc_job_error: {e}")
        scheduler.add_job(_run_memory_gc, CronTrigger(hour=3, minute=0, timezone="UTC"), id="memory_gc")
        # F4: Memory Consolidation — 매일 04:00 UTC (중복 병합, confidence 강화/감쇠)
        async def _run_memory_consolidation():
            try:
                from app.core.memory_gc import consolidate_memory_facts
                from app.core.db_pool import get_pool
                await consolidate_memory_facts(get_pool())
            except Exception as e:
                logger.warning(f"memory_consolidation_job_error: {e}")
        scheduler.add_job(_run_memory_consolidation, CronTrigger(hour=4, minute=0, timezone="UTC"), id="memory_consolidation")
        # C1: Sleep-Time Agent — 매일 05:00 UTC (인사이트 생성 + 프롬프트 최적화)
        async def _run_sleep_time_agent():
            try:
                from app.core.memory_gc import sleep_time_consolidation
                from app.core.db_pool import get_pool
                await sleep_time_consolidation(get_pool())
            except Exception as e:
                logger.warning(f"sleep_time_agent_job_error: {e}")
        scheduler.add_job(_run_sleep_time_agent, CronTrigger(hour=5, minute=0, timezone="UTC"), id="sleep_time_agent")
        # Layer C: Background Session Compaction — 2시간마다 (200건 이상 미압축 세션 자동 압축)
        async def _run_background_compaction():
            try:
                from app.core.memory_gc import background_session_compaction
                await background_session_compaction()
            except Exception as e:
                logger.warning(f"background_compaction_job_error: {e}")
        scheduler.add_job(_run_background_compaction, 'interval', hours=2, id='background_compaction')
        # P2: eval_pipeline — 품질 대시보드 집계 (매일 06:00 UTC, sleep-time 이후)
        async def _run_quality_stats():
            try:
                from app.services.eval_pipeline import aggregate_quality_stats
                from app.core.db_pool import get_pool
                result = await aggregate_quality_stats(get_pool())
                logger.info("eval_pipeline_quality_stats_done", total=result.get("overall", {}).get("total_scored", 0))
            except Exception as e:
                logger.warning(f"eval_pipeline_quality_stats_error: {e}")
        scheduler.add_job(_run_quality_stats, CronTrigger(hour=6, minute=0, timezone="UTC"), id="eval_quality_stats")
        # P2: eval_pipeline — 품질 회귀 감지 (매일 06:30 UTC)
        async def _run_quality_regression():
            try:
                from app.services.eval_pipeline import detect_quality_regression
                from app.core.db_pool import get_pool
                regressions = await detect_quality_regression(get_pool())
                if regressions:
                    logger.warning("eval_pipeline_regression_detected", count=len(regressions))
            except Exception as e:
                logger.warning(f"eval_pipeline_quality_regression_error: {e}")
        scheduler.add_job(_run_quality_regression, CronTrigger(hour=6, minute=30, timezone="UTC"), id="eval_quality_regression")
        # Phase 1: Quality Feedback Loop — 매일 06:45 UTC (eval_pipeline 이후)
        async def _run_quality_feedback():
            try:
                from app.services.quality_feedback_loop import analyze_quality_weaknesses
                from app.core.db_pool import get_pool
                result = await analyze_quality_weaknesses(get_pool())
                if result.get("directives_created", 0) > 0:
                    logger.info("quality_feedback_directives_created", count=result["directives_created"])
            except Exception as e:
                logger.warning(f"quality_feedback_job_error: {e}")
        scheduler.add_job(_run_quality_feedback, CronTrigger(hour=6, minute=45, timezone="UTC"), id="quality_feedback")
        # Phase 2: Autonomous Research Agent — 매일 07:00 UTC (16:00 KST)
        async def _run_research_agent():
            try:
                from app.services.research_agent import run_daily_research
                from app.core.db_pool import get_pool
                result = await run_daily_research(get_pool())
                logger.info("research_agent_done", findings=len(result.get("findings", [])))
            except Exception as e:
                logger.warning(f"research_agent_job_error: {e}")
        scheduler.add_job(_run_research_agent, CronTrigger(hour=7, minute=0, timezone="UTC"), id="research_agent")
        # Phase 3: Experience Learner — 매일 07:30 UTC (연구 에이전트 이후)
        async def _run_experience_learner():
            try:
                from app.services.experience_learner import process_completed_jobs
                from app.core.db_pool import get_pool
                result = await process_completed_jobs(get_pool())
                if result.get("processed", 0) > 0:
                    logger.info("experience_learner_done", processed=result["processed"])
            except Exception as e:
                logger.warning(f"experience_learner_job_error: {e}")
        scheduler.add_job(_run_experience_learner, CronTrigger(hour=7, minute=30, timezone="UTC"), id="experience_learner")
        # Phase 3.5: Project Change Promoter — 중요 변경을 세션 자동인지 메모리로 승격
        async def _run_project_change_promoter():
            try:
                from app.services.project_change_promoter import promote_completed_project_changes
                from app.core.db_pool import get_pool
                result = await promote_completed_project_changes(get_pool(), days=14, limit=30)
                if result.get("inserted", 0) > 0:
                    logger.info("project_change_promoter_done", inserted=result["inserted"], scanned=result["jobs_scanned"])
            except Exception as e:
                logger.warning(f"project_change_promoter_job_error: {e}")
        scheduler.add_job(_run_project_change_promoter, 'interval', minutes=30, id="project_change_promoter")
        # FR-18: 자동화 승인 대기 — 48시간 재알림 1회, 14일 만료 표시 (매시)
        async def _run_automation_approval_sweep():
            try:
                from app.services.work_recipe.approval_notifier import run_sweep
                result = await run_sweep()
                if result.get("reminded") or result.get("expired") or result.get("notified"):
                    logger.info("automation_approval_sweep_done", **result)
            except Exception as e:
                logger.warning(f"automation_approval_sweep_job_error: {e}")
        scheduler.add_job(_run_automation_approval_sweep, 'interval', hours=1, id="automation_approval_sweep", max_instances=1, coalesce=True)
        # P2: eval_pipeline — 주간 품질 리포트 (매주 월요일 07:00 UTC)
        async def _run_weekly_quality_report():
            try:
                from app.services.eval_pipeline import generate_weekly_report
                from app.core.db_pool import get_pool
                report = await generate_weekly_report(get_pool())
                logger.info("eval_pipeline_weekly_report_done", length=len(report))
            except Exception as e:
                logger.warning(f"eval_pipeline_weekly_report_error: {e}")
        scheduler.add_job(
            _run_weekly_quality_report,
            CronTrigger(day_of_week="mon", hour=7, minute=0, timezone="UTC"),
            id="eval_weekly_report",
        )
        # task_logs GC: 매일 03:30 UTC — 7일 이상 된 로그 삭제
        async def _run_task_logs_gc():
            try:
                from app.services.task_logger import gc_old_logs
                await gc_old_logs(7)
            except Exception as e:
                logger.warning(f"task_logs_gc_error: {e}")
        scheduler.add_job(_run_task_logs_gc, CronTrigger(hour=3, minute=30, timezone="UTC"), id="task_logs_gc")
        # P5: 주간 품질 분석 -- 매주 월요일 09:30 KST (= UTC 00:30)
        async def _run_weekly_quality_analysis():
            try:
                from app.services.self_evaluator import weekly_quality_analysis
                from app.core.db_pool import get_pool
                await weekly_quality_analysis(get_pool())
                logger.info("weekly_quality_analysis_done")
            except Exception as e:
                logger.warning(f"weekly_quality_analysis_error: {e}")
        scheduler.add_job(
            _run_weekly_quality_analysis,
            CronTrigger(day_of_week="mon", hour=0, minute=30, timezone="UTC"),
            id="weekly_quality_analysis"
        )
        # Auto-Fix Dispatcher: 5분마다 error_log 스캔 → Pipeline Runner 자동 수정 작업 제출
        async def _run_auto_fix():
            try:
                from app.services.auto_fix_dispatcher import scan_and_dispatch
                result = await scan_and_dispatch()
                if result.get("dispatched", 0) > 0:
                    logger.info(f"auto_fix_dispatched: {result}")
            except Exception as e:
                logger.warning(f"auto_fix_error: {e}")
        scheduler.add_job(_run_auto_fix, 'interval', minutes=5, id='auto_fix_dispatcher')

        # Learning Health Monitor: 3시간마다 대화 vs 학습 비율 체크 → 학습 없으면 자동 재스캔
        async def _run_learning_health_check():
            try:
                from app.core.memory_recall import check_learning_health, rescan_recent_conversations
                health = await check_learning_health(hours=6)
                if health.get("action_needed") == "rescan":
                    logger.info("learning_health_rescan_triggered", messages=health["messages"], learnings=health["learnings"])
                    result = await rescan_recent_conversations(hours=6)
                    logger.info("learning_health_rescan_done", scanned=result["scanned"], extracted=result["extracted"])
            except Exception as e:
                logger.warning(f"learning_health_check_error: {e}")
        scheduler.add_job(_run_learning_health_check, 'interval', hours=3, id='learning_health_check')

        # ──────────────────────────────────────────────
        # AUTH-001: 일일 인증 상태 체크 (매일 09:05 KST)
        # ──────────────────────────────────────────────
        async def _auth_daily_check():
            """인증 토큰 유효성 일일 자동 점검 + 텔레그램 보고"""
            import os, httpx
            from datetime import datetime
            from zoneinfo import ZoneInfo
            from app.core.claude_oauth_credentials import format_auth001_slot
            kst = ZoneInfo("Asia/Seoul")
            now_kst = datetime.now(kst).strftime("%Y-%m-%d %H:%M KST")
            results = []

            # 1) 릴레이가 credential의 만료/refresh 가능 여부와 최근 실제 CLI
            # 검증 결과를 secret-free metadata로 제공한다. env 문자열 prefix는
            # revoked/expired를 구분할 수 없으므로 정상 판정 근거로 쓰지 않는다.
            relay_url = os.environ.get(
                "CLAUDE_RELAY_URL", "http://host.docker.internal:8199"
            ).rstrip("/")
            try:
                from app.api.ops import _load_relay_secret

                async with httpx.AsyncClient(timeout=5) as c:
                    relay_response = await c.get(
                        f"{relay_url}/health",
                        headers={"X-Claude-Relay-Secret": _load_relay_secret()},
                    )
                relay_response.raise_for_status()
                relay_health = relay_response.json()
                slot_auth = relay_health.get("slot_auth") or {}
                for slot in ("1", "2"):
                    status = slot_auth.get(slot)
                    if isinstance(status, dict):
                        results.append(format_auth001_slot(slot, status))
                    else:
                        results.append(
                            f"CLAUDE_SLOT_{slot}: ❌relay credential metadata unavailable"
                        )
            except Exception as e:
                results.extend([
                    "CLAUDE_SLOT_1: ❌relay health unavailable",
                    "CLAUDE_SLOT_2: ❌relay health unavailable",
                ])
                logger.warning(f"auth_daily_check relay health failed: {str(e)[:120]}")

            # 2) LiteLLM 연결 확인
            litellm_url = os.environ.get("LITELLM_BASE_URL", "http://litellm:4000")
            try:
                async with httpx.AsyncClient(timeout=5) as c:
                    r = await c.get(f"{litellm_url}/health")
                    results.append(f"LiteLLM: {'✅OK' if r.status_code == 200 else f'⚠️{r.status_code}'}")
            except Exception as e:
                results.append(f"LiteLLM: ❌{str(e)[:30]}")

            # 3) 텔레그램 보고
            bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
            chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
            msg = f"🔐 [AADS 일일 인증 체크] {now_kst}\n" + "\n".join(f"  {r}" for r in results)
            logger.info(f"auth_daily_check: {results}")
            if bot_token and chat_id:
                try:
                    async with httpx.AsyncClient(timeout=10) as c:
                        await c.post(
                            f"https://api.telegram.org/bot{bot_token}/sendMessage",
                            json={"chat_id": chat_id, "text": msg}
                        )
                except Exception as e:
                    logger.warning(f"auth_daily_check telegram failed: {e}")

        scheduler.add_job(_auth_daily_check, "cron", hour=9, minute=5, timezone="Asia/Seoul", id="auth_daily_check", replace_existing=True)

        # 검토 대기 정본 문서 CEO 일일 요약 (09:00 KST, DB 기록으로 하루 1회)
        async def _run_canonical_review_digest():
            try:
                from app.core.db_pool import get_pool
                from app.services.canonical_review_digest import send_daily_digest
                await send_daily_digest(get_pool())
            except Exception as e:
                logger.warning(f"canonical_review_digest failed: {e}")

        scheduler.add_job(
            _run_canonical_review_digest,
            CronTrigger(hour=9, minute=0, timezone="Asia/Seoul"),
            id="canonical_review_digest",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )

        # 정본 문서 자동 보완 주기 재시도 (30분) — 진행 중 작업 때문에 미뤄졌거나 판본 없이 끝나 멈춘 보완 순환을 다시 판정
        async def _run_doc_auto_fix_retry():
            try:
                from app.core.db_pool import get_pool
                from app.services.doc_auto_fix import retry_stalled_auto_fixes
                await retry_stalled_auto_fixes(get_pool())
            except Exception as e:
                logger.warning(f"doc_auto_fix_retry failed: {e}")

        scheduler.add_job(
            _run_doc_auto_fix_retry,
            "interval",
            minutes=30,
            id="doc_auto_fix_retry",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        # AADS-191: Pipeline Jobs 자동 정리 (1시간 주기)
        async def _run_pipeline_cleanup():
            try:
                from app.services.pipeline_cleanup import run_pipeline_cleanup
                await run_pipeline_cleanup()
            except Exception as e:
                logger.warning(f"pipeline_cleanup failed: {e}")
        scheduler.add_job(_run_pipeline_cleanup, "interval", hours=1, id="pipeline_cleanup", replace_existing=True)

        async def _run_chat_deleted_duplicate_cleanup():
            try:
                from app.services.chat_cleanup_service import cleanup_deleted_duplicate_messages

                result = await cleanup_deleted_duplicate_messages(
                    retention_days=os.getenv("CHAT_DELETED_DUPLICATE_RETENTION_DAYS"),
                    batch_size=os.getenv("CHAT_DELETED_DUPLICATE_CLEANUP_BATCH"),
                    dry_run=os.getenv("CHAT_DELETED_DUPLICATE_CLEANUP_DRY_RUN", "false").lower() == "true",
                )
                if result.get("deleted") or result.get("dry_run"):
                    logger.info("chat_deleted_duplicate_cleanup_result", result=result)
            except Exception as e:
                logger.warning(f"chat_deleted_duplicate_cleanup failed: {e}")
        scheduler.add_job(
            _run_chat_deleted_duplicate_cleanup,
            "interval",
            hours=6,
            id="chat_deleted_duplicate_cleanup",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        # AADS-241: awaiting_approval 자동 notify 폴러 (60초 주기)
        # 211서버 러너의 NOTIFY_AI http=fail 보정 — 채팅 AI가 반드시 검수 트리거되도록
        async def _trigger_pending_approvals():
            try:
                pool = app_state.get("db_pool")
                if not pool:
                    return
                async with pool.acquire() as conn:
                    rows = await conn.fetch(
                        "SELECT job_id FROM pipeline_jobs "
                        "WHERE status='awaiting_approval' "
                        "AND chat_session_id IS NOT NULL "
                        "AND updated_at < NOW() - INTERVAL '90 seconds' "
                        "AND NOT EXISTS ("
                        "  SELECT 1 FROM jsonb_array_elements(COALESCE(logs, '[]'::jsonb)) AS log "
                        "  WHERE log->>'event' = 'notify_ai' "
                        "  AND log->>'status' = 'awaiting_approval'"
                        ") "
                        "ORDER BY updated_at ASC LIMIT 5"
                    )
                for row in rows:
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=10) as client:
                            await client.post(
                                f"http://localhost:8080/api/v1/pipeline/jobs/{row['job_id']}/notify",
                                headers={"x-monitor-key": "internal-pipeline-call"},
                            )
                    except Exception as _ne:
                        logger.debug(f"pending_approval_notify_skip job={row['job_id']}: {_ne}")
            except Exception as e:
                logger.warning(f"pending_approval_trigger_failed: {e}")
        scheduler.add_job(_trigger_pending_approvals, "interval", seconds=60, id="pending_approval_trigger", replace_existing=True)

        async def _mcp_health_check_job():
            """1분마다 MCP 서버 상태 확인 + 끊긴 서버 자동 복구."""
            try:
                from app.mcp.client import get_mcp_manager, _ping_mcp_server
                from app.mcp.config import get_always_on_connections
                mcp_manager = get_mcp_manager()
                if not mcp_manager:
                    return
                all_connections = get_always_on_connections()
                if not all_connections:
                    return
                failed = [
                    name for name, cfg in all_connections.items()
                    if cfg.get("url") and not await _ping_mcp_server(cfg["url"], timeout=3.0)
                ]
                if failed:
                    logger.warning("mcp_health_check_failed", servers=failed)
                    try:
                        await mcp_manager.initialize()
                        logger.info("mcp_health_check_recovered", available=len(mcp_manager.available_servers))
                    except Exception as e:
                        logger.error("mcp_health_check_recovery_failed", error=str(e))
            except Exception as e:
                logger.warning("mcp_health_check_error", error=str(e))
        scheduler.add_job(_mcp_health_check_job, "interval", minutes=1, id="mcp_health_check", max_instances=1, coalesce=True)
        from app.services.review_noresp_alert import register_scheduler_job as _register_review_noresp_alert
        _register_review_noresp_alert(scheduler)

        # OHVIS Loop System: 활성 루프 폴링 (30초 주기)
        async def _run_loop_tick():
            try:
                pool = app_state.get("db_pool")
                if not pool:
                    return
                rows = await pool.fetch(
                    "SELECT id FROM ohvis_loops "
                    "WHERE status = 'active' AND next_run_at IS NOT NULL "
                    "AND next_run_at <= NOW() "
                    "ORDER BY next_run_at ASC LIMIT 3"
                )
                if not rows:
                    return
                from app.services.loop_executor import run_iteration
                for row in rows:
                    try:
                        result = await run_iteration(row["id"])
                        logger.info("loop_tick loop=%d ok=%s", row["id"], result.get("ok"))
                    except Exception as _iter_err:
                        logger.warning("loop_tick_fail loop=%d: %s", row["id"], _iter_err)
            except Exception as e:
                logger.debug("loop_tick_skip: %s", e)
        scheduler.add_job(
            _run_loop_tick, "interval", seconds=30,
            id="loop_tick", replace_existing=True,
            max_instances=1, coalesce=True,
        )

        # P0-2: 배달 자동수집 데몬 — 정시 수집 + 배민 full_backfill catch-up (PC Agent 온라인 시)
        def _delivery_auto_collect_excluded_agent_ids() -> set[str]:
            return {
                item.strip()
                for item in os.getenv("YEOLJEONG_DELIVERY_AUTO_COLLECT_EXCLUDED_AGENT_IDS", "").split(",")
                if item.strip()
            }

        def _bank_auto_collect_excluded_agent_ids() -> set[str]:
            raw = (
                os.getenv("YEOLJEONG_BANK_AUTO_COLLECT_EXCLUDED_AGENT_IDS")
                or os.getenv("YEOLJEONG_DELIVERY_AUTO_COLLECT_EXCLUDED_AGENT_IDS", "")
            )
            return {item.strip() for item in raw.split(",") if item.strip()}

        def _bank_auto_collect_preferred_agent_id() -> str:
            return str(
                os.getenv("YEOLJEONG_BANK_AUTO_COLLECT_AGENT_ID")
                or os.getenv("YEOLJEONG_BANK_BROWSER_AGENT_ID")
                or ""
            ).strip()

        async def _delivery_auto_collect_peer_agent(excluded_agent_ids: set[str] | None = None) -> dict:
            import asyncio
            import json
            import urllib.error
            import urllib.request

            excluded_agent_ids = excluded_agent_ids or set()
            peer_bases = [
                base.strip().rstrip("/")
                for base in os.getenv(
                    "AADS_PC_AGENT_PEER_BASE_URLS",
                    "http://aads-server:8080,http://aads-server-green:8080",
                ).split(",")
                if base.strip()
            ]

            def _lookup() -> dict:
                for base in peer_bases:
                    url = f"{base}/api/v1/pc-agent/agents"
                    req = urllib.request.Request(
                        url,
                        headers={"x-aads-pc-agent-peer-fallback": "1"},
                        method="GET",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            payload = json.loads(resp.read().decode("utf-8"))
                    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                        logger.warning("delivery_auto_collect_peer_agent_lookup_failed url=%s err=%s", url, exc)
                        continue
                    agents = payload.get("agents") if isinstance(payload, dict) else []
                    for agent in agents if isinstance(agents, list) else []:
                        if str(agent.get("status") or "") != "online":
                            continue
                        agent_id = str(agent.get("agent_id") or "").strip()
                        if agent_id and agent_id not in excluded_agent_ids:
                            return {
                                "status": "online",
                                "agent_id": agent_id,
                                "source": payload.get("backend_source") or url,
                            }
                return {"status": "offline", "error_code": "PC_AGENT_OFFLINE"}

            return await asyncio.to_thread(_lookup)

        async def _run_delivery_auto_collect(
            reason: str = "scheduled_delivery",
            services: list[str] | None = None,
            mode: str = "",
        ):
            try:
                from app.services.pc_agent_manager import pc_agent_manager
                from app.services import yeoljeong_finance_service as yjf_svc
                import asyncio
                import json
                import subprocess
                import sys
                from pathlib import Path
                from app.services import delivery_collection_gate as gate_mod

                # 배포 없이 끌 수 있는 정지 스위치. 수집이 잘못 돌고 있다는 걸
                # 알았을 때 20분짜리 배포를 기다리면 그 사이 쓰레기가 쌓인다.
                try:
                    from app.services.collection_pause import (
                        is_collection_paused as _is_paused,
                        pause_reason as _pause_reason,
                    )
                    if await _is_paused("delivery"):
                        logger.info(
                            "delivery_auto_collect_skip: paused reason=%s switch=%s",
                            reason, (await _pause_reason("delivery"))[:80],
                        )
                        return
                except Exception as _pause_err:
                    # 스위치 조회 실패는 멈춤이 아니다. 정상 수집을 막지 않는다.
                    logger.debug("collection_pause_check_failed: %s", str(_pause_err)[:80])

                if not _is_active_api_container_for_background_jobs():
                    logger.info(
                        "delivery_auto_collect_skip: inactive_api_container reason=%s container=%s port=%s",
                        reason,
                        os.getenv("AADS_CONTAINER_NAME", ""),
                        os.getenv("AADS_PUBLIC_PORT", ""),
                    )
                    return

                system_user = {
                    "user_id": "system-daemon",
                    "user_role": "system",
                    "role": "system",
                    "is_internal_admin": True,
                    "name": "자동수집데몬",
                }
                selected_services = _delivery_auto_collect_services(services)
                from app.services.bank_collection_lock import bank_lock_is_active, default_bank_lock_path
                bank_lock_path = os.getenv(
                    "YEOLJEONG_BANK_AUTO_COLLECT_LOCK_PATH",
                    default_bank_lock_path(Path(__file__).resolve().parents[1]),
                )
                if bank_lock_is_active(bank_lock_path):
                    logger.info(
                        "delivery_auto_collect_deferred_due_to_bank_lock reason=%s services=%s",
                        reason,
                        selected_services,
                    )
                    return {
                        "status": "deferred",
                        "diagnostics": {"delivery_deferred_due_to_bank_lock": "1"},
                    }
                statuses: list[dict] | None = None
                if selected_services:
                    statuses = await asyncio.to_thread(yjf_svc.list_collection_status, system_user, None)
                    cooldown_services = _delivery_auto_collect_services_in_operator_cooldown(statuses, selected_services)
                    if cooldown_services:
                        logger.info(
                            "delivery_auto_collect_skip: operator_action_cooldown reason=%s mode=%s services=%s",
                            reason,
                            mode,
                            sorted(cooldown_services),
                        )
                        selected_services = [service for service in selected_services if service not in cooldown_services]
                        if not selected_services:
                            return {
                                "status": "deferred",
                                "diagnostics": {"operator_action_cooldown": ",".join(sorted(cooldown_services))},
                            }
                    user_action_decisions = {
                        service: gate_mod.evaluate_service(service, statuses, agent_online=True)
                        for service in selected_services
                    }
                    user_action_services = {
                        service
                        for service, decision in user_action_decisions.items()
                        if decision.get("state") == gate_mod.GATE_STATE_USER_ACTION
                    }
                    if user_action_services:
                        for service in sorted(user_action_services):
                            await gate_mod.record_gate_state(service, user_action_decisions[service])
                        logger.info(
                            "delivery_auto_collect_skip: user_action_required reason=%s mode=%s services=%s",
                            reason,
                            mode,
                            sorted(user_action_services),
                        )
                        selected_services = [s for s in selected_services if s not in user_action_services]
                        if not selected_services:
                            return {
                                "status": "deferred",
                                "diagnostics": {"user_action_required": ",".join(sorted(user_action_services))},
                            }
                if "baemin" in selected_services:
                    if statuses is None:
                        statuses = await asyncio.to_thread(yjf_svc.list_collection_status, system_user, None)
                    if _delivery_auto_collect_security_block_cooldown_active(statuses):
                        logger.info(
                            "delivery_auto_collect_skip: baemin_security_block_cooldown reason=%s mode=%s",
                            reason,
                            mode,
                        )
                        selected_services = [service for service in selected_services if service != "baemin"]
                        if not selected_services:
                            return
                    if _delivery_auto_collect_coupangeats_priority_active(statuses):
                        logger.info(
                            "delivery_auto_collect_skip: baemin_deferred_for_coupangeats_priority reason=%s mode=%s",
                            reason,
                            mode,
                        )
                        selected_services = [service for service in selected_services if service != "baemin"]
                        if not selected_services:
                            return {
                                "status": "deferred",
                                "diagnostics": {"baemin_deferred_for_coupangeats_priority": "1"},
                            }
                if reason == "pc_agent_catchup" and mode == "full_backfill":
                    if statuses is None:
                        statuses = await asyncio.to_thread(yjf_svc.list_collection_status, system_user, None)
                    if not _delivery_auto_collect_baemin_catchup_due(statuses):
                        logger.info("delivery_auto_collect_catchup_skip: baemin_recent_or_running")
                        return
                if reason == "coupangeats_catchup":
                    if statuses is None:
                        statuses = await asyncio.to_thread(yjf_svc.list_collection_status, system_user, None)
                    if not _delivery_auto_collect_coupangeats_catchup_due(statuses):
                        logger.info("delivery_auto_collect_catchup_skip: coupangeats_recent_or_running")
                        return

                wait_timeout = 45 if reason in {"pc_agent_catchup", "coupangeats_catchup"} else 180
                preferred_agent_id = os.getenv("YEOLJEONG_DELIVERY_AUTO_COLLECT_AGENT_ID", "").strip()
                excluded_agent_ids = _delivery_auto_collect_excluded_agent_ids()
                if preferred_agent_id and preferred_agent_id in excluded_agent_ids:
                    logger.warning(
                        "delivery_auto_collect_skip: preferred_agent_excluded reason=%s agent_id=%s",
                        reason,
                        preferred_agent_id,
                    )
                    return

                use_global_queue = _env_bool("YEOLJEONG_PC_AGENT_GLOBAL_QUEUE_ENABLED", True)
                if use_global_queue:
                    # 큐 적재는 에이전트를 기다리지 않지만, 접속 에이전트가 하나도 없으면 시도하지 않고
                    # 상태 1행만 남긴다 (오프라인 동안 실패 행이 수천 개 쌓이던 경로).
                    gate_agent_online = any(
                        str(agent.get("status") or "") == "online"
                        and str(agent.get("agent_id") or "").strip()
                        and str(agent.get("agent_id") or "").strip() not in excluded_agent_ids
                        and (not preferred_agent_id or str(agent.get("agent_id") or "").strip() == preferred_agent_id)
                        for agent in pc_agent_manager.list_agent_statuses()
                    )
                    if not gate_agent_online and not preferred_agent_id:
                        gate_agent_online = (await _delivery_auto_collect_peer_agent(excluded_agent_ids)).get("status") == "online"
                    if statuses is None and selected_services:
                        statuses = await asyncio.to_thread(yjf_svc.list_collection_status, system_user, None)
                    gate_runnable: list[str] = []
                    for gate_service in selected_services:
                        gate_decision = gate_mod.evaluate_service(
                            gate_service,
                            statuses or [],
                            agent_online=gate_agent_online,
                            failure_cooldown_minutes=_env_int(
                                "YEOLJEONG_DELIVERY_FAILURE_COOLDOWN_MINUTES",
                                gate_mod.DEFAULT_FAILURE_COOLDOWN_MINUTES,
                            ),
                        )
                        if gate_decision["run"]:
                            gate_runnable.append(gate_service)
                        else:
                            await gate_mod.record_gate_state(gate_service, gate_decision)
                    if len(gate_runnable) != len(selected_services):
                        logger.info(
                            "delivery_auto_collect_skip: collection_gate reason=%s mode=%s agent_online=%s skipped=%s",
                            reason,
                            mode,
                            gate_agent_online,
                            sorted(set(selected_services) - set(gate_runnable)),
                        )
                    selected_services = gate_runnable
                    if not selected_services:
                        return {
                            "status": "deferred",
                            "diagnostics": {"collection_gate": "agent_offline" if not gate_agent_online else "blocked"},
                        }
                    wait_result = {
                        "status": "online",
                        "agent_id": preferred_agent_id,
                        "source": "global_queue_enqueue_without_agent_wait",
                    }
                else:
                    wait_result = await pc_agent_manager.wait_for_agent_online(
                        agent_id=preferred_agent_id,
                        timeout=wait_timeout,
                    )
                    if wait_result["status"] == "online" and wait_result.get("agent_id") in excluded_agent_ids:
                        wait_result = {"status": "excluded", "error_code": "PC_AGENT_EXCLUDED"}
                    if wait_result["status"] != "online" and not preferred_agent_id:
                        for agent in pc_agent_manager.list_agent_statuses():
                            agent_id = str(agent.get("agent_id") or "").strip()
                            if str(agent.get("status") or "") == "online" and agent_id and agent_id not in excluded_agent_ids:
                                wait_result = {"status": "online", "agent_id": agent_id, "source": "local_agent_list"}
                                break
                    if wait_result["status"] != "online" and not preferred_agent_id:
                        wait_result = await _delivery_auto_collect_peer_agent(excluded_agent_ids)
                    if wait_result["status"] != "online":
                        logger.info(
                            "delivery_auto_collect_skip: pc_agent_offline reason=%s mode=%s services=%s",
                            reason,
                            mode,
                            selected_services,
                        )
                        return

                payload = _delivery_auto_collect_payload(
                    str(wait_result.get("agent_id") or ""),
                    services=selected_services,
                    mode=mode,
                    reason=reason,
                )
                if mode == "full_backfill":
                    # 백필은 승인된 사업자·매장·기간만. 미승인이면 수집기를 띄우지 않고 이번 회차를 접는다.
                    from fastapi import HTTPException

                    try:
                        await asyncio.to_thread(yjf_svc._require_delivery_backfill_approval, payload)
                    except HTTPException as _approval_err:
                        logger.info(
                            "delivery_auto_collect_skip: backfill_not_approved reason=%s status=%s detail=%s",
                            reason,
                            _approval_err.status_code,
                            _approval_err.detail,
                        )
                        return
                root_dir = Path(__file__).resolve().parents[1]
                timeout_seconds = _env_int(
                    "YEOLJEONG_DELIVERY_AUTO_COLLECT_TIMEOUT_SECONDS",
                    1200 if mode == "full_backfill" else 600,
                )
                cmd = [
                    sys.executable,
                    str(root_dir / "scripts" / "yeoljeong_auto_collect.py"),
                    "--services",
                    ",".join(selected_services),
                    "--business-id",
                    "all",
                    "--branch",
                    "전체",
                    "--date-from",
                    str(payload.get("date_from") or ""),
                    "--date-to",
                    str(payload.get("date_to") or ""),
                    "--browser-agent-id",
                    str(wait_result.get("agent_id") or ""),
                    "--job-id",
                    str(payload.get("sync_job_id") or ""),
                    "--skip-financial-accounts",
                    "--attempt-timeout-seconds",
                    str(timeout_seconds),
                ]
                if use_global_queue:
                    cmd.insert(2, "--global-queue")
                if mode:
                    cmd.extend(["--mode", mode])
                if payload.get("force_recreate_portal_sessions"):
                    cmd.append("--force-recreate-sessions")
                if payload.get("max_orders"):
                    cmd.extend(["--max-orders", str(payload.get("max_orders"))])
                if payload.get("max_reviews"):
                    cmd.extend(["--max-reviews", str(payload.get("max_reviews"))])

                try:
                    completed = await asyncio.to_thread(
                        subprocess.run,
                        cmd,
                        cwd=str(root_dir),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=timeout_seconds + 60,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "delivery_auto_collect_timeout reason=%s mode=%s services=%s agent_id=%s timeout_seconds=%d",
                        reason,
                        mode,
                        selected_services,
                        wait_result.get("agent_id"),
                        timeout_seconds,
                    )
                    return
                output = str(completed.stdout or "").strip()
                try:
                    result = json.loads(output) if output else {}
                except json.JSONDecodeError:
                    result = {"summary": [], "parse_error": "invalid_child_stdout"}
                summary = result.get("summary") if isinstance(result, dict) else []
                logger.info(
                    "delivery_auto_collect_done reason=%s mode=%s agent_id=%s exit=%d summary_count=%d result_keys=%s stderr=%s",
                    reason,
                    mode,
                    wait_result.get("agent_id"),
                    completed.returncode,
                    len(summary) if isinstance(summary, list) else 0,
                    list((result or {}).keys()) if isinstance(result, dict) else [],
                    str(completed.stderr or "").strip()[-500:],
                )
            except Exception as e:
                logger.warning(f"delivery_auto_collect_error: {e}")

        async def _run_bank_auto_collect(
            reason: str = "scheduled_bank",
            force_recreate_bank_browser: bool = False,
        ):
            lock_fd: int | None = None
            try:
                from app.services.pc_agent_manager import pc_agent_manager
                import asyncio
                import json
                import subprocess
                import sys
                from pathlib import Path

                if not _is_active_api_container_for_background_jobs():
                    logger.info(
                        "bank_auto_collect_skip: inactive_api_container reason=%s container=%s port=%s",
                        reason,
                        os.getenv("AADS_CONTAINER_NAME", ""),
                        os.getenv("AADS_PUBLIC_PORT", ""),
                    )
                    return

                # 락 획득 전에 확인한다 — 멈춤 상태에서 .bank_auto_collect.lock 을 건드리지 않는다.
                try:
                    from app.services.collection_pause import (
                        is_collection_paused as _is_paused,
                        pause_reason as _pause_reason,
                    )
                    if await _is_paused("bank"):
                        logger.info(
                            "bank_auto_collect_skip: paused reason=%s pause_reason=%s",
                            reason, (await _pause_reason("bank"))[:80],
                        )
                        return
                except Exception as _pause_err:
                    logger.debug("collection_pause_check_failed: %s", str(_pause_err)[:80])

                root_dir = Path(__file__).resolve().parents[1]
                delivery_lock_path = os.getenv(
                    "YEOLJEONG_DELIVERY_SYNC_LOCK_PATH",
                    str(root_dir / "app" / "data" / "yeoljeong_finance" / ".delivery_sync.lock"),
                )
                if _process_lock_is_active(delivery_lock_path):
                    logger.info(
                        "bank_auto_collect_skip: delivery_sync_running reason=%s lock_path=%s",
                        reason,
                        delivery_lock_path,
                    )
                    return

                lock_path = os.getenv(
                    "YEOLJEONG_BANK_AUTO_COLLECT_LOCK_PATH",
                    str(root_dir / "app" / "data" / "yeoljeong_finance" / ".bank_auto_collect.lock"),
                )
                lock_fd = _try_acquire_process_lock(lock_path)
                if lock_fd is None:
                    logger.info("bank_auto_collect_skip: already_running reason=%s lock_path=%s", reason, lock_path)
                    return

                today = datetime.now(KST).date().isoformat()
                use_global_queue = _env_bool("YEOLJEONG_PC_AGENT_GLOBAL_QUEUE_ENABLED", True)
                preferred_agent_id = _bank_auto_collect_preferred_agent_id()
                excluded_agent_ids = _bank_auto_collect_excluded_agent_ids()
                if preferred_agent_id and preferred_agent_id in excluded_agent_ids:
                    logger.warning(
                        "bank_auto_collect_skip: preferred_agent_excluded reason=%s agent_id=%s",
                        reason,
                        preferred_agent_id,
                    )
                    return
                if use_global_queue:
                    wait_result = {
                        "status": "online",
                        "agent_id": preferred_agent_id,
                        "source": "global_queue_enqueue_without_agent_wait",
                    }
                else:
                    wait_result = await pc_agent_manager.wait_for_agent_online(
                        agent_id=preferred_agent_id,
                        timeout=45,
                    )
                    if wait_result["status"] == "online" and wait_result.get("agent_id") in excluded_agent_ids:
                        wait_result = {"status": "excluded", "error_code": "PC_AGENT_EXCLUDED"}
                    if wait_result["status"] != "online" and not preferred_agent_id:
                        for agent in pc_agent_manager.list_agent_statuses():
                            agent_id = str(agent.get("agent_id") or "").strip()
                            if str(agent.get("status") or "") == "online" and agent_id and agent_id not in excluded_agent_ids:
                                wait_result = {"status": "online", "agent_id": agent_id, "source": "local_agent_list"}
                                break
                    if wait_result["status"] != "online":
                        wait_result = await _delivery_auto_collect_peer_agent(excluded_agent_ids)
                    if wait_result["status"] != "online":
                        logger.info(
                            "bank_auto_collect_skip: pc_agent_offline reason=%s error_code=%s",
                            reason,
                            wait_result.get("error_code") or "",
                        )
                        return

                browser_timeout_seconds = _env_int("YEOLJEONG_BANK_BROWSER_TIMEOUT_SECONDS", 60)
                process_timeout_seconds = _env_int("YEOLJEONG_BANK_AUTO_COLLECT_TIMEOUT_SECONDS", 180)
                cmd = [
                    sys.executable,
                    str(root_dir / "scripts" / "yeoljeong_auto_collect.py"),
                    "--bank-only",
                    "--business-id",
                    "all",
                    "--branch",
                    "전체",
                    "--date-from",
                    today,
                    "--date-to",
                    today,
                    "--browser-agent-id",
                    str(wait_result.get("agent_id") or ""),
                    "--bank-browser-timeout-seconds",
                    str(browser_timeout_seconds),
                    "--attempt-timeout-seconds",
                    "0",
                    "--job-id",
                    f"bank-auto-{reason}-{today}",
                ]
                if use_global_queue:
                    cmd.insert(2, "--global-queue")
                if force_recreate_bank_browser:
                    cmd.append("--force-recreate-bank-browser")

                try:
                    completed = await asyncio.to_thread(
                        subprocess.run,
                        cmd,
                        cwd=str(root_dir),
                        env={**os.environ, "YEOLJEONG_BANK_LOCK_HELD": "1"},
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=process_timeout_seconds,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "bank_auto_collect_timeout reason=%s agent_id=%s timeout_seconds=%d browser_timeout_seconds=%d",
                        reason,
                        wait_result.get("agent_id"),
                        process_timeout_seconds,
                        browser_timeout_seconds,
                    )
                    return

                output = str(completed.stdout or "").strip()
                parsed: dict | None = None
                if output:
                    try:
                        parsed = json.loads(output)
                    except json.JSONDecodeError:
                        parsed = None
                collections = parsed.get("bank_collections") if isinstance(parsed, dict) else []
                collections = collections if isinstance(collections, list) else []
                logger.info(
                    "bank_auto_collect_done reason=%s agent_id=%s exit=%d imported_rows=%d duplicate_rows=%d statuses=%s stderr=%s",
                    reason,
                    wait_result.get("agent_id"),
                    completed.returncode,
                    sum(int(item.get("imported_rows") or 0) for item in collections),
                    sum(int(item.get("duplicate_rows") or 0) for item in collections),
                    [
                        {
                            "bank_account_id": item.get("bank_account_id") or "",
                            "status": item.get("status") or "",
                            "error_code": item.get("error_code") or "",
                        }
                        for item in collections
                    ],
                    str(completed.stderr or "").strip()[-500:],
                )
            except Exception as e:
                logger.warning(f"bank_auto_collect_error: {e}")
            finally:
                _release_process_lock(lock_fd)

        async def _run_pc_agent_global_collection_queue(reason: str = "pc_agent_global_queue_drain"):
            try:
                from app.services.pc_agent_manager import pc_agent_manager
                from app.services.pc_agent_collection_queue import (
                    FINANCIAL_RESOURCE_KEY,
                    queue_snapshot_async,
                )
                import asyncio
                import json
                import subprocess
                import sys
                from pathlib import Path

                if not _is_active_api_container_for_background_jobs():
                    logger.info(
                        "pc_agent_global_collection_queue_skip: inactive_api_container reason=%s container=%s port=%s",
                        reason,
                        os.getenv("AADS_CONTAINER_NAME", ""),
                        os.getenv("AADS_PUBLIC_PORT", ""),
                    )
                    return

                # 큐는 은행(financial_exclusive)·배달 항목을 함께 꺼내므로 둘 다 멈춤일 때만 드레인을 건너뛴다.
                try:
                    from app.services.collection_pause import is_collection_paused as _is_paused
                    if await _is_paused("bank") and await _is_paused("delivery"):
                        logger.info(
                            "pc_agent_global_collection_queue_skip: paused reason=%s",
                            reason,
                        )
                        return
                except Exception as _pause_err:
                    logger.debug("collection_pause_check_failed: %s", str(_pause_err)[:80])

                due_financial_agent_id = ""
                try:
                    now_kst = datetime.now(KST)
                    for item in await queue_snapshot_async(100):
                        if str(item.get("status") or "") != "queued":
                            continue
                        if not str(item.get("resource_key") or "").startswith(f"{FINANCIAL_RESOURCE_KEY}|"):
                            continue
                        next_run_at = _delivery_auto_collect_parse_time(item.get("next_run_at")) or now_kst
                        if next_run_at > now_kst:
                            continue
                        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                        due_financial_agent_id = str(
                            payload.get("required_browser_agent_id")
                            or payload.get("browser_agent_id")
                            or payload.get("pc_agent_id")
                            or ""
                        ).strip()
                        if not due_financial_agent_id:
                            resource_parts = str(item.get("resource_key") or "").split("|")
                            if resource_parts and resource_parts[-1] not in {"", "default"}:
                                due_financial_agent_id = resource_parts[-1].strip()
                        if due_financial_agent_id:
                            logger.info(
                                "pc_agent_global_collection_queue_financial_priority reason=%s agent_id=%s item_id=%s",
                                reason,
                                due_financial_agent_id,
                                item.get("id"),
                            )
                        break
                except Exception as exc:
                    logger.warning(
                        "pc_agent_global_collection_queue_financial_priority_check_failed reason=%s err=%s",
                        reason,
                        exc,
                    )

                preferred_agent_id = due_financial_agent_id or os.getenv("YEOLJEONG_DELIVERY_AUTO_COLLECT_AGENT_ID", "").strip()
                excluded_agent_ids = (
                    _bank_auto_collect_excluded_agent_ids()
                    if due_financial_agent_id
                    else _delivery_auto_collect_excluded_agent_ids()
                )
                wait_result = await pc_agent_manager.wait_for_agent_online(
                    agent_id=preferred_agent_id,
                    timeout=30,
                )
                if wait_result["status"] == "online" and wait_result.get("agent_id") in excluded_agent_ids:
                    wait_result = {"status": "excluded", "error_code": "PC_AGENT_EXCLUDED"}
                if wait_result["status"] != "online":
                    # 판정 소스 통일: /pc-agent/diagnostics가 쓰는 list_agent_statuses()로
                    # 재확인한다. preferred_agent_id가 지정된 경우에도 적용 — wait_for_agent_online()
                    # 이 놓친 경우의 폴백. (AADS-FOOD-QUEUE-DRAIN-AGENT-ONLINE-MISMATCH-P0)
                    prior_error_code = wait_result.get("error_code") or ""
                    for agent in pc_agent_manager.list_agent_statuses():
                        agent_id = str(agent.get("agent_id") or "").strip()
                        if str(agent.get("status") or "") != "online" or not agent_id or agent_id in excluded_agent_ids:
                            continue
                        if preferred_agent_id and agent_id != preferred_agent_id:
                            continue
                        wait_result = {
                            "status": "online",
                            "agent_id": agent_id,
                            "source": "pc_agent_queue_drain_online_fallback",
                        }
                        logger.info(
                            "pc_agent_queue_drain_online_fallback reason=%s agent_id=%s prior_error_code=%s",
                            reason,
                            agent_id,
                            prior_error_code,
                        )
                        break
                if wait_result["status"] != "online" and not preferred_agent_id:
                    wait_result = await _delivery_auto_collect_peer_agent(excluded_agent_ids)
                if wait_result["status"] != "online":
                    streak = _PC_AGENT_QUEUE_SKIP_STREAK.get(reason, 0) + 1
                    _PC_AGENT_QUEUE_SKIP_STREAK[reason] = streak
                    if streak == 1 or streak % _PC_AGENT_QUEUE_SKIP_LOG_EVERY == 0:
                        logger.info(
                            "pc_agent_global_collection_queue_skip: pc_agent_offline reason=%s error_code=%s consecutive_skips=%d",
                            reason,
                            wait_result.get("error_code") or "",
                            streak,
                        )
                    return
                _PC_AGENT_QUEUE_SKIP_STREAK[reason] = 0

                root_dir = Path(__file__).resolve().parents[1]
                iterations = _env_int("YEOLJEONG_PC_AGENT_QUEUE_ITERATIONS", 1)
                timeout_seconds = _env_int("YEOLJEONG_PC_AGENT_QUEUE_DRAIN_TIMEOUT_SECONDS", 1500)
                cmd = [
                    sys.executable,
                    str(root_dir / "scripts" / "yeoljeong_auto_collect.py"),
                    "--drain-global-queue",
                    "--queue-iterations",
                    str(iterations),
                    "--browser-agent-id",
                    str(wait_result.get("agent_id") or ""),
                ]
                try:
                    completed = await asyncio.to_thread(
                        subprocess.run,
                        cmd,
                        cwd=str(root_dir),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=timeout_seconds,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "pc_agent_global_collection_queue_timeout reason=%s agent_id=%s timeout_seconds=%d",
                        reason,
                        wait_result.get("agent_id"),
                        timeout_seconds,
                    )
                    return
                output = str(completed.stdout or "").strip()
                try:
                    result = json.loads(output) if output else {}
                except json.JSONDecodeError:
                    result = {"parse_error": "invalid_child_stdout"}
                logger.info(
                    "pc_agent_global_collection_queue_done reason=%s agent_id=%s exit=%d drained=%s stderr=%s",
                    reason,
                    wait_result.get("agent_id"),
                    completed.returncode,
                    result.get("drained") if isinstance(result, dict) else "",
                    str(completed.stderr or "").strip()[-500:],
                )
            except Exception as e:
                logger.warning(f"pc_agent_global_collection_queue_error: {e}")

        scheduler.add_job(
            _run_delivery_auto_collect,
            CronTrigger(hour="7,12,18", minute=0, timezone="Asia/Seoul"),
            id="delivery_auto_collect",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_delivery_auto_collect,
            CronTrigger(hour="2,14,22", minute=30, timezone="Asia/Seoul"),
            id="delivery_auto_collect_baemin_full_backfill",
            kwargs={"reason": "baemin_full_backfill", "services": ["baemin"], "mode": "full_backfill"},
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_delivery_auto_collect,
            "interval",
            minutes=10,
            id="delivery_auto_collect_pc_agent_catchup",
            kwargs={"reason": "pc_agent_catchup", "services": ["baemin"], "mode": "full_backfill"},
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_delivery_auto_collect,
            "interval",
            minutes=15,
            id="delivery_auto_collect_coupangeats_catchup",
            kwargs={"reason": "coupangeats_catchup", "services": ["coupangeats"]},
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_bank_auto_collect,
            CronTrigger(
                hour=os.getenv("YEOLJEONG_BANK_AUTO_COLLECT_HOURS", "8-23"),
                minute=os.getenv("YEOLJEONG_BANK_AUTO_COLLECT_MINUTE", "10"),
                timezone="Asia/Seoul",
            ),
            id="bank_auto_collect",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_pc_agent_global_collection_queue,
            "interval",
            minutes=_env_int("YEOLJEONG_PC_AGENT_QUEUE_DRAIN_INTERVAL_MINUTES", 3),
            id="pc_agent_global_collection_queue_drain",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        scheduler.start()
        app.state.scheduler = scheduler  # fallback: MCP 도구 경로에서 참조 가능
        await healer_init()
        # AADS-190: 스케줄러 인스턴스를 동적 스케줄 도구에 공유
        try:
            from app.api.ceo_chat_tools_scheduler import set_scheduler
            set_scheduler(scheduler)
        except Exception:
            pass
        # 매월 1일 00:05 KST — LLM 모델 레지스트리 자동 동기화
        try:
            from app.services.model_registry import sync_model_registry as _sync_registry

            async def _monthly_llm_sync_job():
                try:
                    registry_result = await _sync_registry(
                        triggered_by="scheduler",
                        reason="monthly_llm_model_sync",
                    )
                    try:
                        from app.api.llm_report import refresh_static_report

                        report_summary = await refresh_static_report(refresh=True)
                        report_error = report_summary.get("error")
                    except Exception as report_exc:
                        report_error = str(report_exc)
                        report_summary = {}
                    logger.info(
                        "monthly_llm_sync_done",
                        registry_ok=bool(registry_result.get("ok")),
                        registry_models=registry_result.get("models_synced", registry_result.get("total_models")),
                        report_models=report_summary.get("models"),
                        report_providers=report_summary.get("providers"),
                        report_free_models=report_summary.get("free"),
                        report_bytes=report_summary.get("bytes"),
                        report_error=report_error,
                    )
                except Exception as _exc:
                    logger.error("monthly_llm_sync_failed", error=str(_exc))

            scheduler.add_job(
                _monthly_llm_sync_job,
                trigger="cron",
                day=1,
                hour=0,
                minute=5,
                timezone="Asia/Seoul",
                id="monthly_llm_model_sync",
                replace_existing=True,
                name="LLM 모델 레지스트리 월간 자동 동기화",
            )
        except Exception:
            pass
        logger.info("apscheduler_started", jobs=["alert_eval", "healing_cycle", "daily_summary", "weekly_briefing", "monthly_llm_model_sync"])
    except Exception as e:
        logger.warning("apscheduler_start_failed_graceful_degradation", error=str(e))
        scheduler = None

    # DB Connection Pool 초기화 (AADS-CRITICAL-FIX #1)
    # ★ Pipeline Runner 복구보다 먼저 초기화해야 DB 조회 가능
    try:
        from app.core.db_pool import init_pool
        db_pool = await init_pool()
        app_state["db_pool"] = db_pool
        # ── 스키마 자동 검증 + 자동 마이그레이션 ──
        try:
            async with db_pool.acquire() as conn:
                # chat_messages 필수 컬럼 자동 생성
                _auto_columns = [
                    ("chat_messages", "branch_id", "UUID DEFAULT NULL"),
                    ("chat_messages", "intent", "TEXT DEFAULT NULL"),
                    ("chat_messages", "execution_id", "UUID DEFAULT NULL"),
                    ("chat_messages", "is_hidden", "BOOLEAN NOT NULL DEFAULT FALSE"),
                    ("chat_messages", "client_env", "JSONB DEFAULT NULL"),
                    ("chat_sessions", "current_execution_id", "UUID DEFAULT NULL"),
                    ("chat_sessions", "effort_mode", "VARCHAR(10) NOT NULL DEFAULT 'auto'"),
                    ("chat_sessions", "effort_manual", "VARCHAR(10) DEFAULT NULL"),
                    ("chat_sessions", "effort_pending", "JSONB DEFAULT NULL"),
                    ("chat_sessions", "effort_updated_at", "TIMESTAMPTZ DEFAULT NULL"),
                    ("milestones", "dispatch_blocked_at", "TIMESTAMPTZ DEFAULT NULL"),
                    ("milestones", "dispatch_unblock_count", "INTEGER DEFAULT 0"),
                    ("goals", "priority_order", "INTEGER DEFAULT NULL"),
                    ("tool_results_archive", "is_error", "BOOLEAN DEFAULT FALSE"),
                    ("tool_results_archive", "result_summary", "TEXT"),
                    ("tool_results_archive", "latency_ms", "INTEGER DEFAULT 0"),
                    ("tool_results_archive", "success", "BOOLEAN"),
                    ("tool_results_archive", "error_detail", "TEXT"),
                ]
                for _tbl, _col, _type in _auto_columns:
                    await conn.execute(
                        f"ALTER TABLE {_tbl} ADD COLUMN IF NOT EXISTS {_col} {_type}"
                    )
                try:
                    from app.services.goal_priority_order import backfill_priority_order

                    await backfill_priority_order(conn)
                except Exception as _po_exc:
                    logger.warning("goal_priority_order_backfill_failed", error=str(_po_exc)[:200])
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_turn_executions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                        user_message_id UUID NULL REFERENCES chat_messages(id) ON DELETE SET NULL,
                        assistant_message_id UUID NULL REFERENCES chat_messages(id) ON DELETE SET NULL,
                        requested_model VARCHAR(100),
                        actual_model VARCHAR(100),
                        status VARCHAR(32) NOT NULL DEFAULT 'running',
                        retry_count INT NOT NULL DEFAULT 0,
                        owner_instance TEXT,
                        owner_epoch BIGINT NOT NULL DEFAULT 0,
                        heartbeat_at TIMESTAMPTZ,
                        lease_expires_at TIMESTAMPTZ,
                        resume_model_override VARCHAR(100),
                        last_event_id TEXT,
                        error_message TEXT,
                        interrupt_category VARCHAR(50),
                        interruption_diagnostics JSONB NOT NULL DEFAULT '{}'::jsonb,
                        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        completed_at TIMESTAMPTZ NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                await conn.execute(
                    "ALTER TABLE chat_turn_executions "
                    "ADD COLUMN IF NOT EXISTS interrupt_category VARCHAR(50) DEFAULT NULL"
                )
                await conn.execute(
                    "ALTER TABLE chat_turn_executions "
                    "ADD COLUMN IF NOT EXISTS effort_status JSONB DEFAULT NULL"
                )
                await conn.execute(
                    "ALTER TABLE chat_turn_executions "
                    "ADD COLUMN IF NOT EXISTS response_mode VARCHAR(20) DEFAULT NULL"
                )
                await conn.execute(
                    "ALTER TABLE chat_turn_executions "
                    "ADD COLUMN IF NOT EXISTS interruption_diagnostics JSONB NOT NULL DEFAULT '{}'::jsonb"
                )
                for _lease_col, _lease_type in (
                    ("owner_instance", "TEXT"),
                    ("owner_epoch", "BIGINT NOT NULL DEFAULT 0"),
                    ("heartbeat_at", "TIMESTAMPTZ"),
                    ("lease_expires_at", "TIMESTAMPTZ"),
                    ("resume_model_override", "VARCHAR(100)"),
                ):
                    await conn.execute(
                        f"ALTER TABLE chat_turn_executions ADD COLUMN IF NOT EXISTS {_lease_col} {_lease_type}"
                    )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_turn_executions_expired_lease "
                    "ON chat_turn_executions(lease_expires_at, updated_at) "
                    "WHERE status IN ('running', 'retrying') AND completed_at IS NULL"
                )
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_deferred_reactions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        session_id UUID NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                        system_message TEXT NOT NULL,
                        ohvis_task_id TEXT,
                        runner_job_id TEXT,
                        status VARCHAR(20) NOT NULL DEFAULT 'pending',
                        attempts INT NOT NULL DEFAULT 0,
                        claimed_by TEXT,
                        lease_expires_at TIMESTAMPTZ,
                        error_message TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        completed_at TIMESTAMPTZ
                    )
                    """
                )
                await conn.execute(
                    "ALTER TABLE chat_deferred_reactions "
                    "ADD COLUMN IF NOT EXISTS runner_job_id TEXT"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_deferred_reactions_pending "
                    "ON chat_deferred_reactions(status, created_at) "
                    "WHERE status IN ('pending', 'claimed')"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_turn_executions_interrupt_category "
                    "ON chat_turn_executions(interrupt_category, updated_at DESC) "
                    "WHERE status = 'interrupted'"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_turn_executions_session_created "
                    "ON chat_turn_executions(session_id, created_at DESC)"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_turn_executions_session_status "
                    "ON chat_turn_executions(session_id, status)"
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chat_messages_execution "
                    "ON chat_messages(execution_id)"
                )
                await conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_placeholder_per_execution "
                    "ON chat_messages(execution_id) "
                    "WHERE intent = 'streaming_placeholder' AND execution_id IS NOT NULL"
                )
                try:
                    from app.services.chat_todo_service import ensure_chat_todo_schema

                    await ensure_chat_todo_schema(conn)
                except Exception as todo_schema_err:
                    logger.warning("chat_todo_schema_init_failed", error=str(todo_schema_err))
                # INSERT 기능 테스트
                _test_ok = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM information_schema.columns "
                    "WHERE table_name='chat_messages' AND column_name='content')"
                )
                if not _test_ok:
                    logger.error("startup_schema_validation_FAILED: chat_messages.content missing")
                else:
                    logger.info("startup_schema_validation_ok")
                try:
                    from app.api.conversations import ensure_chat_messages_search_index

                    await ensure_chat_messages_search_index(conn)
                    logger.info("chat_messages_trgm_index_ensured")
                except Exception as index_init_err:
                    logger.warning("chat_messages_trgm_index_init_failed", error=str(index_init_err))
        except Exception as e:
            logger.error("startup_schema_migration_failed", error=str(e))

        # ── 필수 환경변수 검증 ──
        _env_warnings = []
        _budget = float(os.environ.get("AGENT_SDK_MAX_BUDGET_USD", "10"))
        if _budget <= 0:
            _env_warnings.append(f"AGENT_SDK_MAX_BUDGET_USD={_budget} (must be >0, defaulting to 10)")
            os.environ["AGENT_SDK_MAX_BUDGET_USD"] = "10"
        if not os.environ.get("JWT_SECRET_KEY"):
            _env_warnings.append("JWT_SECRET_KEY not set")
        if not os.environ.get("DATABASE_URL"):
            _env_warnings.append("DATABASE_URL not set")
        if _env_warnings:
            logger.warning("startup_env_warnings", warnings=_env_warnings)
        else:
            logger.info("startup_env_validation_ok")
    except Exception as e:
        logger.error("db_pool_init_failed", error=str(e))
        app_state["db_pool"] = None

    # Autonomy Gate 스키마 초기화 (T-009)
    try:
        from app.services.autonomy_gate import init_autonomy_schema
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            await init_autonomy_schema(conn)
        logger.info("autonomy_gate_schema_initialized")
    except Exception as e:
        logger.warning(f"autonomy_gate_init_failed: {e}")

    # WoL: 네트워크 정보 테이블 사전 생성 (DB pool 초기화 후)
    try:
        from app.services.wol_service import ensure_network_table
        await ensure_network_table()
        logger.info("wol_network_table_ensured")
    except Exception as e:
        logger.warning("wol_network_table_ensure_failed", error=str(e))

    # 녹화 상태도 슬롯 시작 시 기존 ensure 방식으로 스키마를 보장한다.
    try:
        from app.services.work_recipe.recording_store import ensure_recording_schema
        await ensure_recording_schema()
        logger.info("work_recipe_recording_schema_ensured")
    except Exception as e:
        logger.warning("work_recipe_recording_schema_ensure_failed", error=str(e))

    # Workspace change ledger 테이블 사전 생성
    try:
        from app.services.workspace_change_tracker import ensure_workspace_change_table
        await ensure_workspace_change_table()
        logger.info("workspace_change_ledger_ensured")
    except Exception as e:
        logger.warning("workspace_change_ledger_ensure_failed", error=str(e))

    # AADS-189B: 서버 시작 시 레지스트리 정합성 보정 + 모델 자동반영 재동기화
    try:
        from app.services.model_registry import sync_model_registry

        registry_sync = await sync_model_registry(triggered_by="startup", reason="startup_bootstrap")
        if registry_sync.get("ok"):
            logger.info(
                "model_registry_startup_synced",
                models_synced=registry_sync.get("models_synced", 0),
                normalized_providers=registry_sync.get("normalized_providers", {}),
                review_required_providers=registry_sync.get("review_required_providers", []),
            )
            if registry_sync.get("review_required_providers"):
                logger.warning(
                    "model_registry_review_required",
                    providers=registry_sync.get("review_required_providers", []),
                )
        else:
            logger.warning(
                "model_registry_startup_sync_failed",
                error=registry_sync.get("error", "unknown"),
            )
    except Exception as e:
        logger.warning("model_registry_startup_sync_failed", error=str(e))

    try:
        from app.services.chat_service import (
            cleanup_overlong_running_executions as _startup_cleanup_overlong_running,
            cleanup_stale_streaming_placeholders as _startup_cleanup_stale_placeholders,
            ensure_stale_placeholder_cleanup_task as _ensure_stale_placeholder_cleanup_task,
        )

        await _startup_cleanup_overlong_running()
        await _startup_cleanup_stale_placeholders()
        _ensure_stale_placeholder_cleanup_task()
    except Exception as _e:
        logger.warning(f"startup_placeholder_cleanup_failed: {_e}")

    # 스스로 갱신하지 못하는 슬롯 토큰 감시.
    #
    # 슬롯 1·2 는 keeper 가 리프레시 토큰으로 지킨다. 슬롯 3(진아)에는
    # 리프레시 토큰이 없어 죽는 것을 막을 수 없다 — 대신 죽는 순간 바로
    # 알린다. 한도를 쓰지 않는 호출만 쓴다.
    try:
        import asyncio as _slot_health_asyncio
        from app.services.slot_token_health import slot_token_health_poller

        _slot_health_asyncio.create_task(slot_token_health_poller())
        logger.info("slot_token_health_poller_started")
    except Exception as _e:
        logger.warning(f"slot_token_health_poller_start_failed: {_e}")

    # Claude Max 사용량 백그라운드 폴러 (DB 영속 저장 + 실시간 갱신)
    try:
        import asyncio as _claude_max_asyncio
        from app.services.oauth_usage_tracker import claude_max_usage_poller as _claude_max_poller
        _interval = int(os.getenv("CLAUDE_MAX_POLL_INTERVAL_SEC", "60"))
        _claude_max_asyncio.create_task(_claude_max_poller(interval_sec=_interval))
        logger.info("claude_max_usage_poller_started interval=%ds", _interval)
    except Exception as _e:
        logger.warning(f"claude_max_usage_poller_start_failed: {_e}")

    import asyncio as _startup_asyncio
    import time as _resume_time

    # execution_id 기반 미완료 응답 자동 재개
    from datetime import datetime as _resume_datetime, timezone as _resume_timezone

    _execution_resume_attempts: dict[str, int] = {}
    _execution_resume_started_at = _resume_datetime.now(_resume_timezone.utc)

    def _is_execution_resume_owner() -> bool:
        owner, _source = _resolve_execution_resume_owner()
        return owner

    def _resolve_execution_resume_owner() -> tuple[bool, str]:
        """Only the currently published API container should claim DB resume jobs.

        Blue/green backup instances are healthy and can serve failover traffic, but
        if they claim background stream recovery while nginx still points clients at
        the active slot, the chat UI sees a DB-running stream owned by another
        process. The active container marker is updated by deploy.sh.

        Priority:
          1. .active_container file comparison, with AADS_EXECUTION_RESUME_FORCE_OWNER override
          2. .active_port file comparison as a legacy fallback
          3. /tmp/aads_execution_resume_owner file, written by deploy.sh or startup self-heal
          4. AADS_ENABLE_EXECUTION_RESUME_SCANNER env override
          5. True, preserving the single-container default

        The shared active-slot files are authoritative. The marker under /tmp is
        container-local and can remain ``true`` after a cutover if a best-effort
        ``docker exec`` update is missed. Reading that marker first allowed an old
        active slot to keep claiming recovery leases while it was the standby.
        """
        expected_container = os.getenv("AADS_CONTAINER_NAME", "").strip()
        expected_port = os.getenv("AADS_PUBLIC_PORT", "").strip()

        active_container_file = os.getenv("AADS_ACTIVE_CONTAINER_FILE", "/app/.active_container")
        active_port_file = os.getenv("AADS_ACTIVE_PORT_FILE", "/app/.active_port")
        owner_flag_file = os.getenv("AADS_RESUME_OWNER_FILE", "/tmp/aads_execution_resume_owner")

        if expected_container:
            try:
                with open(active_container_file, "r", encoding="utf-8") as fh:
                    active_container = fh.read().strip()
                if active_container:
                    if active_container == expected_container:
                        return True, "active_file"
                    force_owner = os.getenv("AADS_EXECUTION_RESUME_FORCE_OWNER", "").strip().lower()
                    if force_owner in {"1", "true", "yes", "on"}:
                        return True, "env_force"
                    return False, "active_file"
            except Exception:
                pass

        if expected_port:
            try:
                with open(active_port_file, "r", encoding="utf-8") as fh:
                    active_port = fh.read().strip()
                if active_port:
                    return active_port == expected_port, "active_port"
            except Exception:
                pass

        try:
            with open(owner_flag_file, "r", encoding="utf-8") as fh:
                owner_flag = fh.read().strip().lower()
            if owner_flag:
                return owner_flag in {"1", "true", "yes", "on", "active"}, "marker"
        except Exception:
            pass

        override = os.getenv("AADS_ENABLE_EXECUTION_RESUME_SCANNER")
        if override is not None:
            return override.lower() in {"1", "true", "yes", "on"}, "env_override"

        return True, "default"

    def _selfheal_execution_resume_owner_marker() -> None:
        """Keep the resume owner marker aligned with the active API slot."""
        owner_flag_file = os.getenv("AADS_RESUME_OWNER_FILE", "/tmp/aads_execution_resume_owner")
        active_container_file = os.getenv("AADS_ACTIVE_CONTAINER_FILE", "/app/.active_container")
        expected_container = os.getenv("AADS_CONTAINER_NAME", "").strip()
        marker_written = False

        try:
            is_owner = True
            source = "default"
            if expected_container:
                try:
                    with open(active_container_file, "r", encoding="utf-8") as fh:
                        active_container = fh.read().strip()
                    if active_container:
                        is_owner = active_container == expected_container
                        source = "active_file"
                except Exception:
                    source = "default"

            expected_marker = "true" if is_owner else "false"
            current_marker = None
            try:
                with open(owner_flag_file, "r", encoding="utf-8") as fh:
                    current_marker = fh.read().strip().lower()
            except Exception:
                current_marker = None

            if current_marker != expected_marker:
                with open(owner_flag_file, "w", encoding="utf-8") as fh:
                    fh.write(expected_marker)
                marker_written = True

            owner, source = _resolve_execution_resume_owner()
            logger.info(
                "execution_resume_owner_resolved",
                owner=owner,
                source=source,
                container=expected_container or "(unset)",
                marker_written=marker_written,
            )
        except Exception as exc:
            logger.warning(f"execution_resume_owner_selfheal_failed: {exc}")

    # 한 실행을 몇 번까지 다시 잡을지. 정상 재개는 한 자릿수면 충분하고,
    # 이 값을 넘긴다는 것은 재개해도 같은 자리에서 다시 끝난다는 뜻이다.
    _RESUME_MAX_OWNER_EPOCH = int(os.getenv("AADS_EXECUTION_RESUME_MAX_OWNER_EPOCH", "20"))
    # 시작 후 이 시간이 지난 실행은 재개하지 않고 수거한다.
    #
    # 6시간인 이유 — 2026-09-17 실측. 최근 30일 완료된 턴 4,284건의 지속시간은
    # p99 77.4분, **최대 289.5분(4시간 50분)** 이었다. 2시간으로 잡으면 정상
    # 종료된 긴 턴 8건을 잘랐을 것이다. 관측된 최대값 위에 여유를 둔다.
    _RESUME_MAX_AGE_HOURS = max(1, int(os.getenv("AADS_EXECUTION_MAX_AGE_HOURS", "6")))
    # 수거 전에 "정말 멈췄나"를 한 번 더 본다. 하트비트가 이 시간 이상 멈춰
    # 있어야 수거 대상이다. 장시간 정상 턴 8건은 전부 끝까지 하트비트가
    # 갱신됐다(289.5분 실행 → 289.5분까지 갱신, 2026-09-17 실측).
    _REAP_IDLE_MINUTES = max(5, int(os.getenv("AADS_EXECUTION_REAP_IDLE_MINUTES", "30")))

    async def _resume_pending_executions_once(
        max_rows: int = 5,
        *,
        reclaim_before=None,
        min_stale_seconds: int = 8,
    ):
        try:
            if not _is_execution_resume_owner():
                logger.info(
                    "execution_resume_scan_skipped_inactive",
                    container=os.getenv("AADS_CONTAINER_NAME", ""),
                    port=os.getenv("AADS_PUBLIC_PORT", ""),
                )
                return
            from app.core.db_pool import get_pool as _gp_exec
            from app.services.chat_service import (
                _resume_single_stream as _rss_exec,
                _active_bg_tasks as _abt_exec,
                _execution_generation_alive as _generation_alive_exec,
                _streaming_state as _ss_exec,
                _interrupt_execution_if_newer_user as _ieu_exec,
                _mark_execution_interrupted as _mei_exec,
                _strip_streaming_progress_markers as _strip_streaming_progress_markers_exec,
                _has_meaningful_partial_content as _has_meaningful_partial_content_exec,
                _archive_competing_stream_placeholder as _archive_competing_placeholder_exec,
                _claim_execution_lease as _claim_execution_lease_exec,
                _EXECUTION_OWNER_INSTANCE as _execution_owner_instance_exec,
                _EXECUTION_RESUME_MAX_ATTEMPTS as _execution_resume_max_attempts_exec,
            )
            _pool = _gp_exec()
            async with _pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT te.id::text AS execution_id,
                           te.session_id::text AS session_id,
                           te.requested_model,
                           te.resume_model_override,
                           te.retry_count,
                           EXTRACT(EPOCH FROM (NOW() - te.heartbeat_at)) AS heartbeat_age,
                           COALESCE(te.error_message, '') AS error_message,
                           COALESCE(ph.id, te.assistant_message_id) AS assistant_message_id,
                           EXTRACT(EPOCH FROM (
                               NOW() - GREATEST(
                                   te.updated_at,
                                   COALESCE(ph.edited_at, ph.created_at, te.updated_at)
                               )
                           ))::int AS stale_seconds,
                           COALESCE(ph.content, am.content, '') AS partial_content,
                           COALESCE(um.content, '') AS last_user_msg,
                           w.name AS workspace_name
                    FROM chat_turn_executions te
                    JOIN chat_sessions s
                      ON s.id = te.session_id
                     AND s.current_execution_id = te.id
                    JOIN chat_workspaces w
                      ON w.id = s.workspace_id
                    LEFT JOIN chat_messages am
                      ON am.id = te.assistant_message_id
                    LEFT JOIN chat_messages um
                      ON um.id = te.user_message_id
                    LEFT JOIN LATERAL (
                        SELECT id, content, created_at, edited_at
                        FROM chat_messages
                        WHERE execution_id = te.id
                          AND intent = 'streaming_placeholder'
                        ORDER BY created_at DESC
                        LIMIT 1
                    ) ph ON TRUE
                    WHERE te.status IN ('running', 'retrying')
                      AND te.updated_at > NOW() - INTERVAL '2 hours'
                      -- **시작 시각** 기준 상한. updated_at 만으로는 못 막는다.
                      --
                      -- 2026-09-17 실측. 버려진 실행이 retrying 인 채로 며칠씩
                      -- 남았다(13.7h·42.9h·48.4h·58.2h·65.7h). updated_at 창을
                      -- 벗어나면 스캐너 눈에서 사라질 뿐 행은 그대로 살아 있고,
                      -- 무언가 그 행을 건드려 updated_at 이 갱신되는 순간 다시
                      -- 창 안으로 들어와 5초 주기 재개가 시작된다 — 한 실행이
                      -- 13시간 42분 휴면 뒤 6초 간격으로 12회 되살아났다.
                      --
                      -- owner_epoch 상한(어제 도입)으로는 이런 느린 루프를 못
                      -- 잡는다. 며칠을 버텨도 epoch 는 12~17 에 머물기 때문이다.
                      -- 재개는 시작 후 몇 분 안에 의미가 있지, 이틀 뒤에 되살릴
                      -- 이유가 없다.
                      AND te.started_at > NOW() - ($6::int * INTERVAL '1 hour')
                      -- 더 새 사용자 메시지에 밀려난 턴은 재개 대상이 아니다.
                      -- 재개해봐야 그 자리에서 다시 밀려나고, 스캐너가 5초 뒤
                      -- 또 집어간다. 2026-09-16 실측: 한 실행이 349회·3시간 13분.
                      -- _should_auto_resume_interrupted_reason 이 같은 사유를
                      -- 이미 막고 있는데, 그 검사는 interrupted 경로에만 걸려
                      -- 이 retrying 경로는 그냥 지나갔다.
                      AND COALESCE(te.error_message, '') NOT LIKE '%superseded%'
                      AND COALESCE(te.error_message, '') NOT LIKE '%newer_user%'
                      -- owner_epoch 상한. retry_count 는 이 경로에서 오르지
                      -- 않아 재시도 예산 가드(기본 5)가 영영 발동하지 않는다.
                      -- 사유가 무엇이든 한 실행을 무한히 잡지 않게 못을 박는다.
                      AND COALESCE(te.owner_epoch, 0) < $5::int
                      AND (
                          te.owner_instance IS NULL
                          OR te.lease_expires_at IS NULL
                          OR te.lease_expires_at <= NOW()
                      )
                      -- 살아서 심장이 뛰는 턴은 건드리지 않는다.
                      --
                      -- 위의 lease 가드는 실측상 무력하다 — lease_expires_at 이
                      -- 한 번도 기록되지 않아(2026-09-17 실행 4건 전부 NULL)
                      -- `IS NULL` 가지가 항상 참이 된다. 그래서 판정은 사실상
                      -- updated_at·placeholder edited_at 두 값에만 걸리는데,
                      -- 도구를 오래 도는 턴은 그 둘이 갱신되지 않는 구간이
                      -- 길어 8초 문턱을 그냥 넘는다.
                      --
                      -- 2026-09-17 실측: 응답 중이던 세션 ac5278a7 이
                      -- 18:34~18:39 사이 **1분에 한 번씩** 스캐너에 끌려가
                      -- "보존된 내용이 없습니다" 알림만 남긴 interrupted 실행을
                      -- 5건 만들었다. 24시간 중단 70건 중 superseded 가 36건,
                      -- 그중 23건이 본문 없이 끝났다 — 유실의 최대 원인이다.
                      --
                      -- heartbeat_at 은 스트림을 실제로 돌리는 컨테이너가 계속
                      -- 갱신한다. 그 값이 신선하면 블루/그린 어느 슬롯이 주인이든
                      -- 그 턴은 살아 있는 것이므로 재개 대상이 아니다.
                      -- NULL 이면 예전 동작 그대로 둔다(옛 행 호환).
                      AND (
                          te.heartbeat_at IS NULL
                          OR te.heartbeat_at < NOW() - ($2::int * INTERVAL '1 second')
                      )
                      AND (
                          GREATEST(
                              te.updated_at,
                              COALESCE(ph.edited_at, ph.created_at, te.updated_at)
                          ) < NOW() - ($2::int * INTERVAL '1 second')
                          OR (
                              te.status = 'retrying'
                              AND COALESCE(te.error_message, '') LIKE ANY ($4::text[])
                              AND GREATEST(
                                  te.updated_at,
                                  COALESCE(ph.edited_at, ph.created_at, te.updated_at)
                              ) < NOW() - INTERVAL '5 seconds'
                          )
                          OR (
                              $3::timestamptz IS NOT NULL
                              AND GREATEST(
                                  te.updated_at,
                                  COALESCE(ph.edited_at, ph.created_at, te.updated_at)
                              ) < $3::timestamptz
                          )
                      )
                    ORDER BY te.updated_at DESC
                    LIMIT $1
                    """,
                    max_rows,
                    min_stale_seconds,
                    reclaim_before,
                    [
                        "interrupted_auto_retry_scheduled:%",
                        "interrupted_auto_resume_cancelled:%",
                    ],
                    _RESUME_MAX_OWNER_EPOCH,
                    _RESUME_MAX_AGE_HOURS,
                )

                for row in rows:
                    sid = row["session_id"]
                    execution_id = row["execution_id"]
                    if _generation_alive_exec(execution_id):
                        continue
                    if sid in _abt_exec and not _abt_exec[sid].done():
                        continue
                    _live_state = _ss_exec.get(sid)
                    if _live_state and not _live_state.get("completed"):
                        _state_updated_at = float(
                            _live_state.get("updated_at")
                            or _live_state.get("started_at")
                            or 0
                        )
                        _state_age_sec = (
                            _resume_time.monotonic() - _state_updated_at
                            if _state_updated_at > 0
                            else 999999
                        )
                        if _state_age_sec < max(8, min_stale_seconds):
                            continue
                        logger.warning(
                            "execution_resume_reclaim_stale_memory_state: session=%s execution=%s state_age=%.1fs task_alive=False heartbeat_age=%s",
                            sid[:8],
                            execution_id[:8],
                            _state_age_sec,
                            row.get("heartbeat_age"),
                        )
                    logger.info(
                        "execution_resume_reclaim_candidate: session=%s execution=%s task_alive=False heartbeat_age=%s reason=stale_lease_and_heartbeat",
                        sid[:8], execution_id[:8], row.get("heartbeat_age"),
                    )
                    _stale_sec = int(row["stale_seconds"] or 0)
                    if _stale_sec > 600:
                        await _mei_exec(
                            conn,
                            sid,
                            execution_id,
                            f"force_interrupted_stale_{_stale_sec}s",
                            partial_content=row["partial_content"] or "",
                            placeholder_id=str(row["assistant_message_id"]) if row["assistant_message_id"] else None,
                            delete_empty_placeholder=not bool((row["partial_content"] or "").strip()),
                        )
                        logger.info("stale_force_interrupt: session=%s execution=%s stale=%ds", sid[:8], execution_id[:8], _stale_sec)
                        continue
                    if (row.get("retry_count") or 0) >= _execution_resume_max_attempts_exec:
                        await _mei_exec(
                            conn,
                            sid,
                            execution_id,
                            "execution_resume_attempt_limit_exceeded",
                            partial_content=row["partial_content"] or "",
                            placeholder_id=str(row["assistant_message_id"]) if row["assistant_message_id"] else None,
                            delete_empty_placeholder=False,
                        )
                        continue

                    if await _ieu_exec(
                        conn,
                        sid,
                        execution_id,
                        partial_content=row["partial_content"] or "",
                        placeholder_id=str(row["assistant_message_id"]) if row["assistant_message_id"] else None,
                    ):
                        continue

                    _clean_partial = _strip_streaming_progress_markers_exec(row["partial_content"] or "")
                    if (
                        int(row["stale_seconds"] or 0) > 300
                        and not _has_meaningful_partial_content_exec(_clean_partial)
                    ):
                        await _mei_exec(
                            conn,
                            sid,
                            execution_id,
                            "stale empty execution skipped during startup resume",
                            partial_content="",
                            placeholder_id=str(row["assistant_message_id"]) if row["assistant_message_id"] else None,
                            delete_empty_placeholder=True,
                        )
                        continue

                    owner_epoch = await _claim_execution_lease_exec(
                        conn,
                        execution_id,
                        status="retrying",
                        error_message="resume_claimed_by:" + _execution_owner_instance_exec[:160],
                    )
                    if owner_epoch is None:
                        continue

                    await _archive_competing_placeholder_exec(conn, sid, execution_id)

                    placeholder_id = row["assistant_message_id"]
                    if not placeholder_id:
                        placeholder_id = await conn.fetchval(
                            """
                            INSERT INTO chat_messages (
                                session_id, execution_id, role, content, intent, model_used, tools_called
                            )
                            VALUES ($1::uuid, $2::uuid, 'assistant', $3, 'streaming_placeholder', 'streaming', '[]'::jsonb)
                            ON CONFLICT (execution_id) WHERE intent = 'streaming_placeholder' AND execution_id IS NOT NULL
                            DO UPDATE SET content = COALESCE(chat_messages.content, EXCLUDED.content), edited_at = NOW()
                            RETURNING id
                            """,
                            sid,
                            execution_id,
                            row["partial_content"] or "",
                        )
                    if placeholder_id:
                        await conn.execute(
                            """
                            UPDATE chat_turn_executions
                            SET assistant_message_id = $2,
                                updated_at = NOW()
                            WHERE id = $1::uuid
                            """,
                            execution_id,
                            placeholder_id,
                        )

                    _resume_t = _startup_asyncio.create_task(
                        _rss_exec(
                            sid,
                            placeholder_id,
                            row["partial_content"] or "",
                            row["last_user_msg"] or "",
                            row["workspace_name"] or "CEO",
                            execution_id=execution_id,
                            requested_model=row["requested_model"],
                            resume_model_override=row["resume_model_override"],
                            owner_epoch=owner_epoch,
                        )
                    )
                    def _on_resume_done(_t, _sid=sid, _eid=execution_id, _epoch=owner_epoch):
                        if _t.cancelled():
                            async def _sync_cancelled_status():
                                try:
                                    async with _gp_exec().acquire() as _c:
                                        _ph = await _c.fetchrow(
                                            """
                                            SELECT id::text AS id, content
                                            FROM chat_messages
                                            WHERE execution_id = $1::uuid
                                              AND intent = 'streaming_placeholder'
                                            ORDER BY created_at DESC
                                            LIMIT 1
                                            """,
                                            _eid,
                                        )
                                        _partial = (_ph["content"] if _ph else "") or ""
                                        await _mei_exec(
                                            _c,
                                            _sid,
                                            _eid,
                                            "resume_task_cancelled",
                                            partial_content=_partial,
                                            placeholder_id=_ph["id"] if _ph else None,
                                            delete_empty_placeholder=not bool(_strip_streaming_progress_markers_exec(_partial).strip()),
                                            expected_owner_epoch=_epoch,
                                        )
                                except Exception:
                                    pass
                            _startup_asyncio.ensure_future(_sync_cancelled_status())
                            return
                        _exc = _t.exception()
                        if _exc:
                            logger.error("resume_task_escaped: session=%s execution=%s error=%s", _sid[:8], _eid[:8], _exc)
                            async def _sync_exec_status():
                                try:
                                    async with _gp_exec().acquire() as _c:
                                        _ph = await _c.fetchrow(
                                            """
                                            SELECT id::text AS id, content
                                            FROM chat_messages
                                            WHERE execution_id = $1::uuid
                                              AND intent = 'streaming_placeholder'
                                            ORDER BY created_at DESC
                                            LIMIT 1
                                            """,
                                            _eid,
                                        )
                                        _partial = (_ph["content"] if _ph else "") or ""
                                        await _mei_exec(
                                            _c,
                                            _sid,
                                            _eid,
                                            f"task_escaped: {str(_exc)[:400]}",
                                            partial_content=_partial,
                                            placeholder_id=_ph["id"] if _ph else None,
                                            delete_empty_placeholder=not bool(_strip_streaming_progress_markers_exec(_partial).strip()),
                                            expected_owner_epoch=_epoch,
                                        )
                                except Exception:
                                    pass
                            _startup_asyncio.ensure_future(_sync_exec_status())
                    _resume_t.add_done_callback(_on_resume_done)
                    logger.info(
                        "execution_resume: session=%s execution=%s attempt=%s",
                        sid[:8],
                        execution_id[:8],
                        row.get("retry_count") or 0,
                    )
        except Exception as e:
            logger.warning(f"execution_resume_scan_failed: {e}")

    async def _resume_pending_executions_startup():
        import asyncio as _resume_asyncio
        await _resume_asyncio.sleep(5)
        _startup_stale_seconds = int(os.getenv("AADS_EXECUTION_RESUME_STARTUP_STALE_SECONDS", "8"))
        # P0-3: Rescue interrupted executions from prior shutdown
        try:
            from app.core.db_pool import get_pool as _gp_rescue
            _pool_rescue = _gp_rescue()
            async with _pool_rescue.acquire() as _conn_rescue:
                _rescued_count = await _conn_rescue.execute(
                    "UPDATE chat_turn_executions "
                    "SET status = 'retrying', "
                    "    error_message = COALESCE(error_message, '') || ' [startup_rescue]', "
                    "    updated_at = NOW() "
                    "WHERE status = 'interrupted' "
                    "  AND updated_at > NOW() - INTERVAL '30 minutes' "
                    "  AND (error_message LIKE 'api_shutdown%' "
                    "       OR error_message LIKE 'deploy_shutdown%' "
                    "       OR error_message LIKE 'server_shutdown%' "
                    "       OR error_message LIKE 'shutdown_pending_resume%')"
                )
                _rescued_sessions = await _conn_rescue.fetch(
                    "UPDATE chat_sessions s "
                    "SET current_execution_id = te.id, updated_at = NOW() "
                    "FROM chat_turn_executions te "
                    "WHERE te.session_id = s.id "
                    "  AND te.status = 'retrying' "
                    "  AND te.error_message LIKE '%startup_rescue%' "
                    "  AND s.current_execution_id IS NULL "
                    "RETURNING s.id::text AS session_id"
                )
                if _rescued_sessions:
                    logger.info(f"startup_rescue_interrupted: restored {len(_rescued_sessions)} session(s)")
        except Exception as _rescue_err:
            logger.warning(f"startup_rescue_failed: {_rescue_err}")
        await _resume_pending_executions_once(
            max_rows=10,
            reclaim_before=_execution_resume_started_at,
            min_stale_seconds=_startup_stale_seconds,
        )

    async def _reap_abandoned_executions_once():
        """시작 후 오래된 실행을 종결한다.

        조회에서 제외하는 것만으로는 부족하다. 제외는 "못 본 척" 일 뿐 행은
        retrying 인 채 살아 있고, 무언가 그 행을 건드리면 다시 재개 대상이
        된다 — 2026-09-17 실측: 13시간 42분 휴면 뒤 6초 간격으로 되살아났다.
        누군가 종결을 찍어줘야 끝난다.

        **cancelled 로 내린다.** interrupted 는 _claim_execution_lease 의
        WHERE 에 그대로 들어 있어 2초 만에 다시 집어간다(2026-09-16 실측).

        자리표시자도 함께 정리한다. 내용이 있으면 살리고, 없으면 안내로 바꾼다 —
        지우면 대표님이 "버블이 아예 안 나온다" 고 보시게 된다.

        **나이만으로 자르지 않는다.** 90초 주기 stale_execution_watchdog 이
        이미 같은 일을 하되 `_active_bg_tasks` 에 있는 세션을 건너뛴다. 그
        표는 프로세스 로컬이라 슬롯이 바뀌면 비고, 재개 루프가 계속 태스크를
        새로 띄우면 영원히 건너뛴다 — 살아남은 행들이 그쪽이다. 이 수거기는
        그 표를 보지 않는 대신, DB 에 남는 하트비트로 "정말 멈췄나"를 본다.

        살아 있는 리스를 건드리면 정상 턴을 자른다. 실측(2026-09-17): 2시간을
        넘겨 **정상 완료된** 턴이 최근 30일 8건(최대 289.5분)이었고, 8건 모두
        끝까지 하트비트가 갱신되고 있었다. 그래서 리스 만료 + 하트비트 정지를
        함께 요구한다.
        """
        from app.core.db_pool import get_pool as _gp_reap

        async with _gp_reap().acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE chat_turn_executions
                SET status = 'cancelled',
                    completed_at = COALESCE(completed_at, NOW()),
                    updated_at = NOW(),
                    lease_expires_at = NULL,
                    owner_instance = NULL,
                    error_message = COALESCE(error_message, 'reaped_abandoned_execution')
                -- **running/retrying 만** 수거한다. interrupted 는 이미 표시가
                -- 끝난 과거 기록이고, 전수로 잡으면 5,580건(최고 145일)을
                -- 다시 쓰게 된다(2026-09-17 실측). 문제는 끝나지 않는 쪽이다.
                -- 오래된 interrupted 가 되살아나는 경로는 _claim_execution_lease
                -- 의 나이 상한이 따로 막는다.
                WHERE status IN ('running', 'retrying')
                  AND started_at < NOW() - ($1::int * INTERVAL '1 hour')
                  -- 아직 일하고 있는 턴은 건드리지 않는다. 둘 다 만족해야 한다.
                  AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
                  AND COALESCE(heartbeat_at, updated_at, started_at)
                        < NOW() - ($2::int * INTERVAL '1 minute')
                RETURNING id, session_id, assistant_message_id, owner_epoch
                """,
                _RESUME_MAX_AGE_HOURS,
                _REAP_IDLE_MINUTES,
            )
            if not rows:
                return
            await conn.execute(
                """
                UPDATE chat_messages
                SET model_used = 'interrupted',
                    intent = CASE WHEN length(COALESCE(content, '')) > 50
                                  THEN 'interrupted_partial' ELSE 'interruption_notice' END,
                    content = CASE WHEN length(COALESCE(content, '')) > 50 THEN content
                                   ELSE '응답이 중단되었습니다. 같은 질문을 다시 보내주세요.' END,
                    edited_at = NOW()
                WHERE id = ANY($1::uuid[])
                  AND intent = 'streaming_placeholder'
                """,
                [r["assistant_message_id"] for r in rows if r["assistant_message_id"]],
            )
            logger.warning(
                "execution_reaped count=%d max_age_hours=%d epochs=%s",
                len(rows), _RESUME_MAX_AGE_HOURS,
                sorted({int(r["owner_epoch"] or 0) for r in rows}),
            )

    async def _sweep_stale_interrupts_once():
        """미회수 추가지시를 경과 시간으로 분류한다 (전 세션).

        회수는 지금까지 **그 세션의 다음 턴이 돌 때만** 시도됐다. 세션이
        멈추면 아무도 돌지 않아, 2026-09-17 실측으로 `[CEO 승인 · 배포 지시]`
        가 23시간째 대기 중이었다. 턴을 기다리지 않는 주체를 따로 둔다.

        여기서 실행하지는 않는다 — 분류만 한다. 하루 지난 "배포해" 를 자동
        으로 얹으면 복구가 아니라 사고이므로, 30분을 넘긴 것은 화면에 올려
        대표님이 고르시게 한다(`interrupt_needs_confirm`).
        """
        from app.core.db_pool import get_pool as _gp_sweep
        from app.services.chat_service import sweep_stale_interrupts as _sweep

        async with _gp_sweep().acquire() as conn:
            result = await _sweep(conn)
        if result.get("needs_confirm") or result.get("expired"):
            logger.warning(
                "interrupt_swept needs_confirm=%d expired=%d",
                result.get("needs_confirm", 0), result.get("expired", 0),
            )

    async def _periodic_execution_resume_scanner():
        import asyncio as _prs_asyncio
        _periodic_stale_seconds = int(os.getenv("AADS_EXECUTION_RESUME_STALE_SECONDS", "8"))
        # 수거는 자주 돌 이유가 없다. 재개 주기(5초)와 같이 돌리면 DB 쓰기만 는다.
        _reap_every = max(1, int(os.getenv("AADS_EXECUTION_REAP_EVERY_TICKS", "60")))  # 5초 × 60 = 5분
        _relay_every = max(1, int(os.getenv("AADS_RELAY_QUEUE_EVERY_TICKS", "6")))  # 5초 × 6 = 30초
        await _prs_asyncio.sleep(5)
        _tick = 0
        while True:
            try:
                await _prs_asyncio.sleep(5)
                _tick += 1
                await _resume_pending_executions_once(
                    max_rows=5,
                    min_stale_seconds=_periodic_stale_seconds,
                )
                # 릴레이 대기열은 자주 봐야 한다. 대상이 한가해진 뒤 5분을
                # 더 기다리면 그 사이 새 턴이 시작돼 다시 바빠진다.
                if _tick % _relay_every == 0 and _is_execution_resume_owner():
                    try:
                        from app.services.session_relay import dispatch_queued_relays
                        await dispatch_queued_relays()
                    except Exception as _re:
                        logger.warning(f"session_relay_queue_dispatch_error: {_re}")
                if _tick % _reap_every == 0 and _is_execution_resume_owner():
                    await _reap_abandoned_executions_once()
                    # 같은 5분 주기에 얹는다. 둘 다 "턴을 기다리지 않는 청소"
                    # 이고, 따로 두면 주기가 어긋났을 때 원인을 찾기 어렵다.
                    await _sweep_stale_interrupts_once()
            except Exception as _e:
                logger.warning(f"execution_resume_scanner_error: {_e}")

    async def _run_execution_resume_reclaim_once():
        """APScheduler-backed safety net for retrying executions.

        The standalone resume scanner is intentionally lightweight, but it is
        not visible in the scheduler health logs. Registering the same reclaim
        pass with APScheduler prevents retrying turns from being stranded if the
        standalone task exits or was created before the active-slot marker was
        corrected.
        """
        _periodic_stale_seconds = int(os.getenv("AADS_EXECUTION_RESUME_STALE_SECONDS", "60"))
        try:
            await _resume_pending_executions_once(
                max_rows=5,
                min_stale_seconds=_periodic_stale_seconds,
            )
        except Exception as _e:
            logger.warning(f"execution_resume_reclaim_job_error: {_e}")

    _selfheal_execution_resume_owner_marker()
    if scheduler is not None:
        try:
            scheduler.add_job(
                _run_execution_resume_reclaim_once,
                "interval",
                seconds=30,
                id="execution_resume_reclaim",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            logger.info("execution_resume_reclaim_scheduler_registered")
        except Exception as _e:
            logger.warning(f"execution_resume_reclaim_scheduler_register_failed: {_e}")
    _startup_asyncio.create_task(_run_execution_resume_reclaim_once())
    _startup_asyncio.create_task(_resume_pending_executions_startup())
    _startup_asyncio.create_task(_periodic_execution_resume_scanner())

    async def _periodic_deferred_reaction_handoff():
        from app.services.chat_service import _process_deferred_reactions_once
        await _startup_asyncio.sleep(5)
        while True:
            try:
                started = await _process_deferred_reactions_once(max_rows=3)
                if started:
                    logger.info("deferred_reaction_handoff_started", count=started)
            except Exception as deferred_error:
                logger.warning("deferred_reaction_handoff_failed", error=str(deferred_error))
            await _startup_asyncio.sleep(5)

    _startup_asyncio.create_task(_periodic_deferred_reaction_handoff())

    # 스탠바이 슬롯이 오래 쥐고 있는 실행을 deploy_standby_holds 에 남긴다.
    # 전에는 다음 릴리스가 target_slot_drain 에서 180초를 태우고 실패해야만
    # 알 수 있었다(2026-09-30 #5290~#5292). 기록만 한다 — 끊지 않는다.
    async def _periodic_standby_hold_monitor():
        from app.services.standby_slot_ownership import (
            STANDBY_HOLD_MONITOR_INTERVAL_SECONDS,
            run_standby_hold_monitor_once,
        )
        await _startup_asyncio.sleep(30)
        while True:
            try:
                await run_standby_hold_monitor_once()
            except Exception as hold_error:
                logger.warning("standby_hold_monitor_failed", error=str(hold_error)[:200])
            await _startup_asyncio.sleep(STANDBY_HOLD_MONITOR_INTERVAL_SECONDS)

    _startup_asyncio.create_task(_periodic_standby_hold_monitor())

    # Terminal deploys report back to the chat session that registered them.
    # The poller checks the active-slot marker before every DB claim, so the
    # standby API never starts a duplicate reaction during blue/green overlap.
    try:
        from app.services.deploy_session_callback import deploy_session_callback_poller

        _startup_asyncio.create_task(deploy_session_callback_poller())
        logger.info("deploy_session_callback_poller_started")
    except Exception as _e:
        logger.warning("deploy_session_callback_poller_start_failed", error=str(_e))

    # Pipeline Runner: 재시작 복구 + Watchdog 시작 (DB 풀 초기화 이후)
    try:
        from app.services.pipeline_runner_service import recover_interrupted_jobs, start_watchdog
        await recover_interrupted_jobs()
        await start_watchdog(interval=120)
    except Exception as e:
        logger.warning("pipeline_c_init_failed", error=str(e))

    # 누락 임베딩 백필 (memory_facts에서 embedding IS NULL인 항목)
    async def _backfill_missing_embeddings():
        try:
            from app.services.chat_embedding_service import embed_texts
            from app.core.db_pool import get_pool
            import uuid as _uuid
            pool = get_pool()
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, category, subject FROM memory_facts WHERE embedding IS NULL AND superseded_by IS NULL LIMIT 50"
                )
            if not rows:
                return
            texts = [f"{r['category']}: {r['subject']}" for r in rows]
            embeddings = await embed_texts(texts)
            async with pool.acquire() as conn:
                updated = 0
                for row, emb in zip(rows, embeddings):
                    if emb:
                        await conn.execute("UPDATE memory_facts SET embedding = $1 WHERE id = $2", str(emb), row["id"])
                        updated += 1
                logger.info(f"startup_embedding_backfill: {updated}/{len(rows)} facts embedded")
        except Exception as e:
            logger.warning(f"startup_embedding_backfill_failed: {e}")

    _startup_asyncio.create_task(_backfill_missing_embeddings())

    # missed sleep-time agent 체크 — 24시간 이상 인사이트 미생성 시 즉시 실행
    async def _check_missed_sleep_time():
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as conn:
                latest = await conn.fetchval(
                    "SELECT MAX(created_at) FROM memory_facts WHERE category = 'project_insight'"
                )
            from datetime import datetime, timezone
            if not latest or (datetime.now(timezone.utc) - latest).total_seconds() > 86400:
                logger.info("startup_missed_sleep_time: running catch-up consolidation")
                from app.core.memory_gc import sleep_time_consolidation
                await sleep_time_consolidation(get_pool())
                logger.info("startup_missed_sleep_time: done")
        except Exception as e:
            logger.warning(f"startup_missed_sleep_time_failed: {e}")

    _startup_asyncio.create_task(_check_missed_sleep_time())

    # Rate limit 만료 자동 정리 + model registry 복구 (재발 방지)
    async def _periodic_rate_limit_cleanup():
        import asyncio as _rl_asyncio
        await _rl_asyncio.sleep(30)
        while True:
            try:
                from app.services.model_registry import clear_expired_rate_limits
                result = await clear_expired_rate_limits()
                if result.get("cleared", 0) > 0:
                    logger.info(f"rate_limit_auto_cleanup: {result}")
            except Exception as _e:
                logger.warning(f"rate_limit_auto_cleanup_failed: {_e}")
            await _rl_asyncio.sleep(60)

    _startup_asyncio.create_task(_periodic_rate_limit_cleanup())

    # 고아 claude CLI 프로세스 주기적 정리 (응답 중단 방지)
    async def _periodic_orphan_claude_reaper():
        import asyncio as _reaper_asyncio
        await _reaper_asyncio.sleep(60)
        while True:
            try:
                from app.services.agent_sdk_service import (
                    cleanup_orphan_claude_processes,
                    _active_iterators,
                    _find_claude_child_pids,
                )
                active_count = len(_active_iterators)
                async with db_pool.acquire() as _reaper_conn:
                    db_active_count = int(
                        await _reaper_conn.fetchval(
                            """
                            SELECT COUNT(*)
                            FROM chat_turn_executions
                            WHERE status IN ('running', 'retrying')
                              AND completed_at IS NULL
                              AND owner_instance = $1
                              AND (lease_expires_at IS NULL OR lease_expires_at > NOW())
                            """,
                            os.getenv(
                                "AADS_CONTAINER_NAME",
                                os.getenv("HOSTNAME", "aads"),
                            ),
                        )
                        or 0
                    )
                all_pids = set(_find_claude_child_pids())
                if active_count or db_active_count:
                    logger.debug(
                        "orphan_claude_reaper_skip_active: iterators=%s db=%s pids=%s",
                        active_count,
                        db_active_count,
                        len(all_pids),
                    )
                elif len(all_pids) > 2:
                    killed = cleanup_orphan_claude_processes()
                    if killed:
                        logger.warning(
                            "orphan_claude_reaper: %s개 프로세스 정리 (iterators=%s db=%s)",
                            killed,
                            active_count,
                            db_active_count,
                        )
            except Exception as _e:
                logger.debug(f"orphan_claude_reaper_failed: {_e}")
            await _reaper_asyncio.sleep(120)

    from app.services.agent_sdk_service import orphan_claude_reaper_enabled

    if orphan_claude_reaper_enabled():
        _startup_asyncio.create_task(_periodic_orphan_claude_reaper())
    else:
        logger.info("orphan_claude_reaper_disabled: explicit opt-in required")

    # ohvis_tasks 좀비(running 24h+) 주기적 정리 — P0: 러너 완료 루프 복구
    async def _periodic_ohvis_stale_task_cleanup():
        import asyncio as _stale_asyncio
        await _stale_asyncio.sleep(60)
        stale_hours = int(os.getenv("OHVIS_TASK_STALE_HOURS", "24"))
        while True:
            try:
                from app.services.ohvis_task_manager import mark_stale_running_tasks
                marked = await mark_stale_running_tasks(stale_hours=stale_hours)
                if marked:
                    logger.info(f"ohvis_stale_task_cleanup: marked={marked} threshold_hours={stale_hours}")
            except Exception as _e:
                logger.warning(f"ohvis_stale_task_cleanup_failed: {_e}")
            await _stale_asyncio.sleep(1800)

    _startup_asyncio.create_task(_periodic_ohvis_stale_task_cleanup())

    # Claude Max 사용량 폴러 시작
    try:
        from app.services.oauth_usage_tracker import ensure_claude_max_poller_running
        ensure_claude_max_poller_running()
        logger.info("claude_max_usage_poller_started_at_boot")
    except Exception as e:
        logger.warning(f"claude_max_usage_poller_start_failed: {e}")

    # KakaoBot SaaS 스케줄러 시작
    try:
        from app.services.kakaobot_scheduler import start_scheduler_tasks
        start_scheduler_tasks()
        logger.info("kakaobot_scheduler_started")
    except Exception as e:
        logger.warning(f"kakaobot_scheduler_start_failed: {e}")

    # Memory Store 초기화 (T-011)
    try:
        await memory_store.initialize()
        app_state["memory_store"] = memory_store
        logger.info("memory_store_initialized")
    except Exception as e:
        logger.warning("memory_store_init_failed_graceful_degradation", error=str(e))

    # MCP 매니저 초기화 (graceful degradation — MCP 없이도 동작)
    mcp_manager = MCPClientManager()
    try:
        await mcp_manager.initialize()
        set_mcp_manager(mcp_manager)
        app_state["mcp_manager"] = mcp_manager
        logger.info(
            "mcp_initialized",
            available_servers=mcp_manager.available_servers,
        )
    except Exception as e:
        logger.warning("mcp_init_failed_graceful_degradation", error=str(e))

    async with get_checkpointer() as checkpointer:
        graph = await compile_graph(checkpointer=checkpointer)
        app_state["graph"] = graph
        app_state["checkpointer"] = checkpointer
        logger.info(
            "graph_compiled",
            nodes=list(graph.get_graph().nodes.keys()),
        )
        yield

    # 종료 정리 — PC Agent WebSocket graceful-shutdown (SIGTERM/Docker 재시작 시 code=1012 전송)
    try:
        from app.services.pc_agent_manager import pc_agent_manager
        _pc_closed = await pc_agent_manager.close_all_connections(reason="server_shutdown")
        if _pc_closed:
            logger.info("pc_agent_graceful_shutdown", closed=_pc_closed)
    except Exception as _pc_err:
        logger.warning(f"pc_agent_graceful_shutdown_failed: {_pc_err}")
    if scheduler:
        scheduler.shutdown(wait=False)
        logger.info("apscheduler_stopped")
    try:
        from app.services.chat_service import cancel_stale_placeholder_cleanup_task
        await cancel_stale_placeholder_cleanup_task()
    except Exception as _cleanup_err:
        logger.warning(f"stale_placeholder_cleanup_task_stop_failed: {_cleanup_err}")
    try:
        from app.core.langfuse_config import flush_langfuse
        flush_langfuse()
    except Exception:
        pass
    if mcp_manager:
        await mcp_manager.shutdown()
    await memory_store.close()
    # 활성 스트리밍 태스크 drain (AADS-P0: 배포 시 응답 끊김 방지)
    try:
        import asyncio
        from app.services.chat_service import _active_bg_tasks, preserve_active_streams_for_shutdown
        if _active_bg_tasks:
            _n_tasks = len(_active_bg_tasks)
            logger.info(f"preserving {_n_tasks} active background tasks before pool close...")
            await preserve_active_streams_for_shutdown("api_shutdown_before_process_stop")
            for _sid, _task in list(_active_bg_tasks.items()):
                if not _task.done():
                    _task.cancel()
            await asyncio.wait_for(
                asyncio.gather(*list(_active_bg_tasks.values()), return_exceptions=True),
                timeout=180,
            )
            logger.info(f"drained {_n_tasks} background tasks")
    except asyncio.TimeoutError:
        logger.warning("bg task drain timed out after 180s, proceeding with shutdown")
    except Exception as _drain_err:
        logger.warning(f"bg task drain error: {_drain_err}")
    # DB Connection Pool 종료 (AADS-CRITICAL-FIX #1)
    try:
        from app.core.db_pool import close_pool
        await close_pool()
    except Exception:
        pass
    app_state["graph"] = None
    app_state["checkpointer"] = None
    app_state["mcp_manager"] = None
    app_state["memory_store"] = None
    app_state["db_pool"] = None
    logger.info("aads_server_shutdown")


app = FastAPI(
    title="AADS API",
    version="0.2.1",
    description="Autonomous AI Development System — Phase 2 Dashboard",
    lifespan=lifespan,
)
register_validation_error_handler(app)

# H-07: CORS middleware — restrict to AADS dashboard origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://aads.newtalk.kr",
        "https://kakaobot.newtalk.kr",
        "https://newtalk.kr",
        "https://www.newtalk.kr",
        "https://v2.newtalk.kr",
        "http://localhost:3000",
        "http://localhost:3001",
        "http://5.104.86.116:3100",
        "http://5.104.86.116:8100",
        *[
            origin.strip()
            for origin in os.getenv("AADS_EXTERNAL_CHAT_ALLOWED_ORIGINS", "").split(",")
            if origin.strip()
        ],
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# C-01: JWT 인증 미들웨어 — 인증 없는 외부 접근 차단
import app.auth as _auth_mod

# 인증 불필요 경로 (prefix match)
_AUTH_EXEMPT_PREFIXES = (
    "/health",
    "/api/v1/health",
    "/api/v1/ops/health-check",  # 운영 헬스체크 (정정: -check 포함)
    "/api/v1/auth/register",
    # 로그인 전 아이디 찾기·비밀번호 재설정 요청(라우터가 IP+대상 기준 빈도 제한을 건다).
    "/api/v1/auth/recovery",
    "/api/v1/auth/me",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/api/v1/pc-agent",
    "/api/v1/review",
    "/api/v1/kakao-bot/msgbot/webhook",
    "/api/v1/kakao-bot/respond",
    "/api/v1/kakao-bot/agent",
    "/api/v1/llm-models/report",
    "/api/v1/devices/android/manifest",
    "/api/v1/devices/android/install",
    "/api/v1/devices/android/download",
    "/api/v1/devices/android/auto-register",
    "/api/v1/devices/android/source.zip",
    "/api/v1/browser-bridge/sessions/register",
    "/api/v1/ops/hot-reload",  # 내부 hot-reload (127.0.0.1 전용)
    "/api/v1/ops/active-streams",  # 내부 스트림 drain 감지 (deploy.sh 전용)
    "/api/v1/image/gallery",  # AI 모델 이미지 갤러리 (공개 읽기전용)
    "/api/v1/acct-purchase/ui",  # 매입자료 화면 HTML 셸 (데이터 API 는 인증 유지)
    "/api/v1/ops/usage-stats",  # 사용량 통계 (읽기전용)
    "/api/v1/ops/codex-usage",  # Codex 사용량 (읽기전용)
    "/api/v1/ops/claude-max-usage",  # Claude Max 사용량 (읽기전용)
    "/api/v1/external/chat",  # 외부 서비스 임베드 채팅: 자체 service-token/HMAC 인증
    # 언니냉면·고명희냉면 브랜드 페이지의 공개 문의 폼. 로그인 없는 손님이 쓰는
    # 경로라 인증을 면제하고, 대신 라우터가 IP 레이트리밋(10분 5회)과 honeypot 을 건다.
    "/api/v1/unni-naengmyeon/inquiries",
    "/api/v1/ops/locks",        # 내부 서비스 잠금 API (pipeline-runner.sh 전용)
    "/api/v1/ops/active-work",  # 내부 활성 작업 조회
    # 오비서 서명본 PDF 1회용 링크(앱 안 브라우저는 새 창에서 세션을 잃는다). 토큰이 인증이며 라우터가
    # 해시 대조·5분 만료·1회 사용을 강제한다. 이 접두 아래 라우트는 그 하나뿐이다.
    "/api/v1/yeoljeong-finance/contracts/signed-pdf/t/",
    "/static",  # 정적 파일 (기술문서/보고서/갤러리)
)
# 내부 모니터링 (verify_monitor_key로 별도 인증)
_MONITOR_KEY_PATHS = (
    "/api/v1/context",
    "/api/v1/watchdog",
    "/api/v1/approval",
)


def _is_monitor_key_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _MONITOR_KEY_PATHS)


# External trace ingest has its own scoped, hashed service credential.  Keep
# this exact-path exception narrow so the surrounding LLMOps/admin routes still
# require the normal AADS JWT middleware.
_SERVICE_AUTH_EXACT_PATHS = {
    # 로그인은 이 경로 하나만 면제한다.
    "/api/v1/auth/login",
    "/api/v1/ohvis/llmops/trace-ingest",
    # NTV2 가 AADS DB 의 LLM 토큰을 빌려쓰는 내부 경로. 라우터 자신이
    # X-Internal-Secret 을 검증하므로(app/api/internal_token.py) 여기서는
    # 정확 경로 하나만 면제한다 — prefix 로 넓히면 /internal/* 전체가 열린다.
    "/api/v1/internal/service-token",
    # CEO PC Ollama 브리지. LiteLLM 이 OpenAI 호환 규격으로 부르는 경로이고,
    # 라우터 자신이 PC_OLLAMA_BRIDGE_API_KEY(없으면 LITELLM_MASTER_KEY)로
    # Bearer 를 검증한다(app/api/pc_ollama_bridge.py:_check_auth).
    # JWT 미들웨어가 먼저 401 을 내면 그 검사에 닿지도 못한다 — 2026-09-21 실측.
    # prefix 가 아니라 정확 경로 하나만 면제한다.
    "/pc-ollama/v1/chat/completions",
    # 클로브 MCP OAuth 콜백: 브라우저 리다이렉트라 Bearer 가 없다. 단회·10분 state 검증이
    # 인증을 대신한다(app/services/clobe_mcp_client.py:_consume_state). 정확 경로 하나만 면제.
    "/api/v1/integrations/clobe/oauth/callback",
}

# AAG v2 scanner routes carry an opaque project credential (X-AAG-Scanner-Token)
# that authenticate_scanner() verifies against aag_scanner_credentials (hash,
# expiry, revocation, project binding) and rejects with 403 when it is missing
# or wrong.  Runners and scanners have no JWT, so the middleware used to answer
# 401 before the route ran.  Exempt exactly these (method, path) pairs: no
# prefix, no other method, and never on header presence alone.
_SERVICE_AUTH_EXACT_ROUTES = {
    ("POST", "/api/v1/aag/v2/runner-brief"),
    ("POST", "/api/v1/aag/v2/snapshots"),
}

# Public read-only routes must be listed individually. Never place the
# surrounding project-docs prefix in the broad prefix exemptions above: that
# would also expose /project-docs/scan (multi-project file metadata) and
# /project-docs/content (file bodies).
#
# This is the single canonical set for unauthenticated public routes — do not
# introduce a second one under another name. test_public_readonly_exempt_set_is_single
# fails if a parallel branch merges one in.
_PUBLIC_READONLY_EXACT_PATHS = {
    "/api/v1/project-docs/public-education-index",
    # 오비서 직원 가입 화면(로그인 전)의 사업자·근무지 목록. 이름만 내보낸다.
    "/api/v1/yeoljeong-finance/public/join-workplaces",
    # 로그인 전 가입 화면의 이메일 오타 확인. 부수효과 없는 조회이며, 이메일을 URL·로그에 남기지 않으려고 POST 를 쓴다.
    "/api/v1/yeoljeong-finance/public/join-email-check",
    # 로그인 전 초대 링크 확인. 토큰이 인증이며 라우터가 해시 대조로 검증한다. 정확 경로 하나만 면제(접두 금지); resolve·accept 는 인증 필요.
    "/api/v1/yeoljeong-finance/employees/invites/public-resolve",
}


@app.middleware("http")
async def jwt_auth_middleware(request: Request, call_next):
    path = request.url.path

    # 1) 면제 경로
    if (
        any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES)
        or path in _SERVICE_AUTH_EXACT_PATHS
        or (request.method, path) in _SERVICE_AUTH_EXACT_ROUTES
        or path in _PUBLIC_READONLY_EXACT_PATHS
    ):
        return await call_next(request)

    # 2) 모니터 키 인증 경로 (별도 인증 체계)
    if _is_monitor_key_path(path):
        return await call_next(request)

    # 2-1) 핸드오버 쓰기 전용 키: (POST, 정확 경로) 하나만 통과. 키 검증은 get_current_user 가 한다.
    #      헤더 유무만 보고 넘기므로 다른 경로·메서드는 아래 4)/5) 로 떨어져 401 이다.
    if (
        _auth_mod.is_handover_write_request(request.method, path)
        and request.headers.get(_auth_mod.HANDOVER_WRITE_KEY_HEADER)
    ):
        return await call_next(request)

    # 3) OPTIONS (CORS preflight)
    if request.method == "OPTIONS":
        return await call_next(request)

    # 4) JWT Bearer 토큰 검증
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        cookie_token = _auth_mod.extract_aads_cookie_token(request)
        if cookie_token:
            auth_header = f"Bearer {cookie_token}"
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        payload = _auth_mod.verify_token(token)
        if payload:
            request.state.user = payload
            return await call_next(request)

    # 5) X-Monitor-Key 헤더가 있으면 통과 (내부 서비스 간 호출)
    if request.headers.get("x-monitor-key"):
        return await call_next(request)

    # 인증 실패 — CORS 헤더를 포함해야 브라우저가 401 응답을 읽을 수 있음
    _origin = request.headers.get("origin", "")
    _cors_h: dict = {}
    if _origin and any(_origin == o for o in (
        "https://aads.newtalk.kr", "https://kakaobot.newtalk.kr",
        "https://newtalk.kr", "https://www.newtalk.kr", "https://v2.newtalk.kr",
        "http://localhost:3000", "http://localhost:3001",
    )):
        _cors_h = {"access-control-allow-origin": _origin, "access-control-allow-credentials": "true", "vary": "Origin"}
    return JSONResponse(status_code=401, content={"detail": "인증이 필요합니다. Bearer 토큰을 제공하세요."}, headers=_cors_h)

# 가장 바깥(인증 포함 시간을 재도록 jwt 미들웨어보다 나중에 등록)
from app.core.server_timing import GoalServerTimingMiddleware  # noqa: E402

app.add_middleware(GoalServerTimingMiddleware)

# 글로벌 예외 핸들러
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "Unhandled exception",
        path=request.url.path,
        method=request.method,
        error=str(exc),
        error_type=type(exc).__name__,
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "message": "예기치 않은 오류가 발생했습니다",
            "type": type(exc).__name__,
        },
    )


# 라우터 등록
app.include_router(health.router, prefix="/api/v1", tags=["health"])
app.include_router(project_dashboard_router, prefix="/api/v1", tags=["project-dashboard"])
app.include_router(projects.router, prefix="/api/v1", tags=["projects"])
app.include_router(checkpoints.router, prefix="/api/v1", tags=["checkpoints"])
app.include_router(stream.router, prefix="/api/v1", tags=["stream"])
app.include_router(auth.router, prefix="/api/v1", tags=["auth"])
app.include_router(context.router, prefix="/api/v1", tags=["context"])
app.include_router(visual_qa.router, prefix="/api/v1", tags=["visual-qa"])
app.include_router(mobile_qa.router, prefix="/api/v1", tags=["mobile-qa"])
app.include_router(memory.router, prefix="/api/v1", tags=["memory"])
app.include_router(conversations_router, prefix="/api/v1", tags=["conversations"])
# app.include_router(ceo_chat_router, prefix="/api/v1", tags=["ceo-chat"])  # /chat으로 통합
app.include_router(directives_router, prefix="/api/v1", tags=["directives"])
app.include_router(watchdog_router, prefix="/api/v1", tags=["watchdog"])
app.include_router(approval_router, prefix="/api/v1", tags=["approval"])
app.include_router(documents_router, prefix="/api/v1/documents", tags=["documents"])
app.include_router(channels_router, prefix="/api/v1", tags=["channels"])
app.include_router(managers_router, prefix="/api/v1", tags=["managers"])
app.include_router(ops_router, prefix="/api/v1", tags=["ops"])
app.include_router(internal_token_router, prefix="/api/v1", tags=["internal"])
app.include_router(internal_scheduler_router, prefix="/api/v1")
app.include_router(lessons_router, prefix="/api/v1", tags=["lessons"])
app.include_router(strategy_router, prefix="/api/v1", tags=["strategy"])
app.include_router(plans_router, prefix="/api/v1", tags=["plans"])
app.include_router(debate_logs_router, prefix="/api/v1", tags=["debate-logs"])
app.include_router(artifacts_router, prefix="/api/v1", tags=["artifacts"])
app.include_router(directive_drafts_router, prefix="/api/v1", tags=["directive-drafts"])
app.include_router(handovers_router, prefix="/api/v1", tags=["handovers"])
app.include_router(briefing_router, prefix="/api/v1", tags=["briefing"])
app.include_router(governance_router, prefix="/api/v1", tags=["governance"])
app.include_router(task_monitor_router, prefix="/api/v1", tags=["task-monitor"])
app.include_router(qa_router, prefix="/api/v1", tags=["qa"])
app.include_router(chat_v2_router, prefix="/api/v1", tags=["chat-v2"])
app.include_router(image_router, prefix="/api/v1/image", tags=["image"])
app.include_router(fact_check_router, prefix="/api/v1/fact-check", tags=["fact-check"])
app.include_router(pipeline_runner_router, prefix="/api/v1", tags=["pipeline-runner"])
app.include_router(code_review_router)
app.include_router(quality_router, prefix="/api/v1", tags=["quality"])
app.include_router(memory_monitor_router, prefix="/api/v1", tags=["memory-monitor"])
app.include_router(pc_agent_router, prefix="/api/v1", tags=["pc-agent"])
app.include_router(pc_ollama_bridge_router)
app.include_router(assistant_router, prefix="/api/v1", tags=["assistant"])
app.include_router(voice_router, prefix="/api/v1", tags=["voice"])
app.include_router(local_models_router, prefix="/api/v1", tags=["local-models"])
app.include_router(device_router, prefix="/api/v1", tags=["device"])
app.include_router(kakao_bot_router, prefix="/api/v1", tags=["kakao-bot"])
app.include_router(aag_router, prefix="/api/v1", tags=["aag"])
app.include_router(agenda_router, prefix="/api/v1/agenda", tags=["agenda"])
app.include_router(hot_reload_router, prefix="/api/v1", tags=["hot-reload"])
app.include_router(admin_router, prefix="/api/v1", tags=["admin"])
app.include_router(admin_managed_keys_router, prefix="/api/v1")
app.include_router(admin_server_secrets_router, prefix="/api/v1", tags=["admin-server-secrets"])
app.include_router(admin_users_router, prefix="/api/v1", tags=["admin-users"])
app.include_router(admin_web_push_keys_router, prefix="/api/v1")
app.include_router(design_intake.router, prefix="/api/v1")
app.include_router(design_modifications.router, prefix="/api/v1", tags=["design-modifications"])
app.include_router(obys_finance.router, prefix="/api/v1", tags=["yeoljeong-finance"])
app.include_router(obys_notifications.router, prefix="/api/v1")
app.include_router(obys_finance.public_router, prefix="/api/v1", tags=["yeoljeong-finance-public"])
app.include_router(obys_finance.signed_pdf_link_router, prefix="/api/v1", tags=["yeoljeong-finance-signed-pdf-link"])
app.include_router(unni_naengmyeon.router, prefix="/api/v1", tags=["unni-naengmyeon"])
app.include_router(obys_dashboard.router, prefix="/api/v1", tags=["yeoljeong-dashboard"])
app.include_router(obys_inventory.router, prefix="/api/v1", tags=["yeoljeong-inventory"])
app.include_router(obys_accounting.router, prefix="/api/v1", tags=["yeoljeong-accounting"])
app.include_router(obys_ops.router, prefix="/api/v1", tags=["yeoljeong-ops"])
app.include_router(acct_purchase.router, prefix="/api/v1", tags=["acct-purchase"])
app.include_router(acct_sales.router, prefix="/api/v1", tags=["acct-sales"])
app.include_router(credential_vault_router, prefix="/api/v1", tags=["credential-vault"])
app.include_router(clobe_integration_router, prefix="/api/v1", tags=["clobe-integration"])
app.include_router(obys_collections_router, prefix="/api/v1", tags=["obys-collections"])
app.include_router(collection_datasets_router, prefix="/api/v1")
app.include_router(google_sheets.router, prefix="/api/v1", tags=["google-sheets"])
app.include_router(notifications.router, prefix="/api/v1", tags=["notifications"])
app.include_router(llm_keys_router, prefix="/api/v1", tags=["llm-keys"])
app.include_router(llm_models_router, prefix="/api/v1", tags=["llm-models"])
app.include_router(llm_report_router, prefix="/api/v1", tags=["llm-models"])
app.include_router(llm_admin_router, prefix="/api/v1", tags=["llm-admin"])
app.include_router(user_api_keys_router)
app.include_router(user_project_servers_router)
app.include_router(braming_router)
app.include_router(project_docs_router, prefix="/api/v1", tags=["project-docs"])
app.include_router(canonical_documents_router, prefix="/api/v1")
app.include_router(mockup_reviews_router, prefix="/api/v1")
app.include_router(mockup_assets_router, prefix="/api/v1")
app.include_router(inbox_router, prefix="/api/v1")
app.include_router(ohvis_main_chat_router, prefix="/api/v1")
app.include_router(files_router, prefix="/api/v1", tags=["files"])
app.include_router(terminal.router, prefix="/api/v1", tags=["terminal"])
app.include_router(browser_bridge.router, prefix="/api/v1", tags=["browser-bridge"])
app.include_router(external_chat_router, prefix="/api/v1", tags=["external-chat"])
app.include_router(local_media_router)
app.include_router(ohvis_harness_router, prefix="/api/v1", tags=["ohvis-harness"])
app.include_router(ohvis_llmops_router, prefix="/api/v1", tags=["ohvis-llmops"])
app.include_router(ohvis_tasks_router, prefix="/api/v1", tags=["ohvis-tasks"])
app.include_router(ohvis_console_router, prefix="/api/v1", tags=["ohvis-console"])
app.include_router(ohvis_recipes_router, prefix="/api/v1", tags=["ohvis-recipes"])
app.include_router(browser_site_overlays_router, prefix="/api/v1", tags=["browser-site-overlays"])
app.include_router(loops_router, prefix="/api/v1", tags=["loops"])
app.include_router(browser_tasks_router, prefix="/api/v1", tags=["browser-tasks"])
app.include_router(live_facts_router, prefix="/api/v1", tags=["live-facts"])
app.include_router(learned_artifacts_router, prefix="/api/v1", tags=["browser-learning"])
app.include_router(browser_recipes_router, prefix="/api/v1", tags=["browser-recipes"])
app.include_router(automations_router, prefix="/api/v1", tags=["automations"])
app.include_router(automation_drafts_router, prefix="/api/v1")
app.include_router(authenticated_site_collector_router, prefix="/api/v1", tags=["authenticated-site-collector"])
app.include_router(site_knowledge_router, prefix="/api/v1", tags=["site-knowledge"])
app.include_router(agent_vault_router, prefix="/api/v1", tags=["agent-vault"])
app.include_router(goals_router, prefix="/api/v1", tags=["goals"])
app.include_router(session_notify_router, prefix="/api/v1", tags=["session-notify"])
app.include_router(work_items_router, prefix="/api/v1", tags=["goal-workflow-approval"])

# 루트 /health — 모니터링 도구 호환 (인증 면제)
from fastapi.responses import JSONResponse as _JSONResponse

@app.get("/health", tags=["health"], include_in_schema=False)
async def root_health_check():
    """Fast root health endpoint. Keep Docker/sandbox checks on /api/v1/health/deep."""
    from app.main import app_state
    graph_ready = app_state.get("graph") is not None
    return _JSONResponse({
        "status": "ok" if graph_ready else "initializing",
        "graph_ready": graph_ready,
        "version": "0.2.1",
        "checks": {
            "app": "ok" if graph_ready else "initializing",
            "sandbox": "deferred",
        },
    })# 정적 파일 서빙


@app.get("/health/live", tags=["health"], include_in_schema=False)
async def live_health_check():
    """Container liveness probe. Keep this independent from deep service checks."""
    return _JSONResponse({
        "status": "ok",
        "version": "0.2.1",
    })


@app.get("/api/v1/health/live", tags=["health"], include_in_schema=False)
async def api_live_health_check():
    """API-prefixed liveness probe for Docker/Nginx health checks."""
    return _JSONResponse({
        "status": "ok",
        "version": "0.2.1",
    })


# 정적 파일 서빙
import pathlib as _pathlib
_static_dir = _pathlib.Path(__file__).resolve().parent / "static"
if _static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")# AADS-186C: FastAPI-MCP 마운트 (graceful — MCP_ENABLED=false 시 비활성)
setup_mcp(app)
