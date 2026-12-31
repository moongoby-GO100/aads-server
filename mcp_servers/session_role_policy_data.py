"""관리감독 대상과 허용 도구의 단일 정의. 호스트 Python 3.6 표준 라이브러리만 사용한다."""

import os
from enum import Enum
from typing import Any, NamedTuple, Optional
from uuid import UUID

_SUPERVISORS = frozenset({
    ("2d701a8c-9596-4757-8588-faa4f7837112", "8bf0405a-1f22-4ad9-bb09-6e0fce8c6339"),
    ("2d701a8c-9596-4757-8588-faa4f7837112", "009efbfa-d94b-4f25-b511-5d7052deaae9"),
})
_SESSION_IDS = frozenset(sid for _, sid in _SUPERVISORS)
BLOCK_MESSAGE = (
    "이 세션은 관리감독 세션이라 직접 실행할 수 없습니다. "
    "ask_session 으로 담당 세션에 맡기십시오. 대기·실패도 직접 실행 사유가 되지 않습니다."
)

# ToolRegistry, 레거시 실행기 및 MCP의 정규 이름과 별칭을 명시한다.
# 사용자 SQL(SELECT 함수 포함), 임의 명령, 복합 실행 도구는 조회로 간주하지 않는다.
RELAY_TOOLS = frozenset({"ask_session", "session_relay_list", "session_relay_cancel"})
COORDINATION_TOOLS = RELAY_TOOLS | frozenset({
    "todo_write", "handover_write", "handover_search", "handover_export", "propose_next_steps",
    "managed_cards_list", "managed_card_decide", "work_item_change_set_decide",
    "report_milestone_done", "confirm_milestone",
})
_ALLOWED = COORDINATION_TOOLS | frozenset({
    "plan_read_source", "plan_database_status", "plan_database_schema",
    "health_check", "server_status", "get_all_service_status", "dashboard_query",
    "list_project_databases", "google_sheets_read", "inspect_service", "analyze_changes",
    "task_history", "cost_report", "tool_metrics", "llm_response_metrics", "tool_layer_audit",
    "read_file", "read_remote_file", "list_remote_dir", "git_remote_status", "read_uploaded_file",
    "read_github_file", "read_github", "canonical_document_lookup", "braming_lookup",
    "skill_find", "skill_load", "web_search", "web_search_brave", "web_search_naver",
    "web_search_kakao", "web_search_google", "search_searxng", "search_naver_multi",
    "gemini_grounding_search", "gemini_search", "search_naver", "search_kakao",
    "recall_notes", "semantic_code_search", "aag_findings", "aag_brief",
    "check_directive_status", "get_agenda", "list_agendas", "search_agendas",
    "pipeline_runner_status", "pipeline_c_status", "my_milestones",
    "list_scheduled_tasks", "check_task_status", "read_task_logs", "query_timeline",
    "recall_tool_result", "query_decision_graph", "pc_list_agents", "device_list",
    "video_status", "media_job_status", "local_model_queue_status", "search_logs",
    "search_chat_history", "notify_channel", "send_telegram", "send_alert_message",
    "alert_send", "evaluate_alerts", "alert_evaluate",
})


def _uuid(value: Any) -> str:
    try:
        return str(UUID(str(value).strip()))
    except ValueError:
        return ""


def candidate(session_id: str) -> bool:
    """다른 세션의 도구 호출에는 테넌트 조회를 추가하지 않는다."""
    return os.getenv("SESSION_ROLE_GUARD_MODE") != "off" and _uuid(session_id) in _SESSION_IDS


def is_supervisor(tenant_id: str, session_id: str) -> bool:
    return candidate(session_id) and (_uuid(tenant_id), _uuid(session_id)) in _SUPERVISORS


def restricted(tenant_id: str, session_id: str, *, chat_turn: bool = False) -> bool:
    """후보의 소속이 미확인되거나 채팅 턴의 세션 식별자가 사라지면 실행을 제한한다."""
    if os.getenv("SESSION_ROLE_GUARD_MODE") == "off":
        return False
    if not _uuid(session_id):
        return chat_turn
    return candidate(session_id) and (not _uuid(tenant_id) or is_supervisor(tenant_id, session_id))


class LookupStatus(Enum):
    CONFIRMED = "confirmed"
    OTHER_TENANT = "other_tenant"
    FAILED = "failed"


class Identity(NamedTuple):
    tenant_id: Optional[str]
    session_id: str
    status: Optional[LookupStatus]

    def is_restricted(self, *, chat_turn: bool = False) -> bool:
        if self.status is LookupStatus.FAILED:
            return candidate(self.session_id)
        return restricted(self.tenant_id, self.session_id, chat_turn=chat_turn)


def classify(tenant_id: Any, session_id: str) -> Identity:
    """일반 세션은 조회 대상이 아니므로 상태 없이 기존 바인딩만 전달한다."""
    if not candidate(session_id):
        return Identity(tenant_id or None, session_id, None)
    tenant = _uuid(tenant_id)
    if not tenant:
        return Identity(None, session_id, LookupStatus.FAILED)
    status = LookupStatus.CONFIRMED if is_supervisor(tenant, session_id) else LookupStatus.OTHER_TENANT
    return Identity(tenant, session_id, status)


def environment_session_id() -> str:
    return os.getenv("AADS_SESSION_ID", "").strip() or os.getenv("AADS_MCP_CHAT_SESSION_ID", "").strip()


def environment_chat_turn() -> bool:
    return bool(
        environment_session_id() or os.getenv("AADS_EXECUTION_ID", "").strip()
        or os.getenv("AADS_SDK_CHAT_TURN", "").strip()
    )
