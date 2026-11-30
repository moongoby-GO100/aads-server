"""
AADS-170: CEO Chat-First 시스템 — Pydantic 모델
chat_workspaces / chat_sessions / chat_messages / chat_artifacts /
chat_drive_files / research_archive 에 대응하는 요청/응답 스키마.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ─── Workspace ───────────────────────────────────────────────────────────────

class WorkspaceCreate(BaseModel):
    name: str = Field(..., max_length=100)
    system_prompt: Optional[str] = None
    files: List[Any] = Field(default_factory=list)
    settings: Dict[str, Any] = Field(default_factory=dict)
    color: str = Field(default="#6366F1", max_length=7)
    icon: str = Field(default="💬", max_length=10)


class WorkspaceUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=100)
    # 표시용 별칭. name 은 프로젝트 키를 담은 식별용이라 함부로 바꾸면 안 된다.
    display_name: Optional[str] = Field(None, max_length=100)
    system_prompt: Optional[str] = None
    files: Optional[List[Any]] = None
    settings: Optional[Dict[str, Any]] = None
    color: Optional[str] = Field(None, max_length=7)
    icon: Optional[str] = Field(None, max_length=10)


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str
    project_key: Optional[str] = None
    display_name: Optional[str] = None
    system_prompt: Optional[str]
    files: List[Any]
    settings: Dict[str, Any]
    color: str
    icon: str
    created_at: datetime
    updated_at: datetime


# ─── Session ─────────────────────────────────────────────────────────────────

class SessionCreate(BaseModel):
    workspace_id: uuid.UUID
    title: Optional[str] = Field(None, max_length=200)
    current_model: Optional[str] = Field(None, max_length=50)
    role_key: Optional[str] = Field(None, max_length=40)


class SessionUpdate(BaseModel):
    title: Optional[str] = Field(None, max_length=200)
    pinned: Optional[bool] = None
    summary: Optional[str] = None
    tags: Optional[List[str]] = None
    current_model: Optional[str] = Field(None, max_length=50)
    expected_updated_at: Optional[datetime] = None
    role_key: Optional[str] = Field(None, max_length=40)


class SessionOut(BaseModel):
    model_selection_guard: bool = False
    id: uuid.UUID
    workspace_id: uuid.UUID
    title: Optional[str]
    summary: Optional[str]
    message_count: int
    cost_total: Decimal
    pinned: bool
    tags: List[str] = Field(default_factory=list)
    current_model: Optional[str] = None
    role_key: Optional[str] = None
    current_execution_id: Optional[uuid.UUID] = None
    effort_mode: str = "auto"
    effort_manual: Optional[str] = None
    effort_pending: Optional[Dict[str, Any]] = None
    effort: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime


class SessionEffortUpdate(BaseModel):
    """PUT /chat/sessions/{id}/effort 요청. mode=auto 이면 level 은 비운다."""

    mode: Literal["auto", "manual"]
    level: Optional[Literal["medium", "high", "xhigh"]] = None


class SessionEffortModelSupport(BaseModel):
    """판정 불가이면 supported=True 와 reason 을 함께 반환한다(미지원 단정 금지)."""

    model: Optional[str] = None
    path: Optional[str] = None
    supported: bool
    supported_levels: List[str] = Field(default_factory=list)
    selectable_levels: List[str] = Field(default_factory=list)
    clamped: Dict[str, str] = Field(default_factory=dict)
    reason: Optional[str] = None


class SessionEffortOut(BaseModel):
    mode: str
    level: Optional[str] = None
    pending: Optional[Dict[str, Any]] = None
    status: Optional[str] = None
    policy_version: str
    latest_execution: Optional[Dict[str, Any]] = None
    model_support: Optional[SessionEffortModelSupport] = None


class SessionAttentionOut(BaseModel):
    """좌측 통합 작업함에 표시할 세션 상태."""

    session_id: uuid.UUID
    workspace_id: uuid.UUID
    workspace_name: str
    workspace_icon: Optional[str] = None
    project_key: Optional[str] = None
    title: Optional[str] = None
    role_key: Optional[str] = None
    current_model: Optional[str] = None
    message_count: int = 0
    pinned: bool = False
    tags: List[str] = Field(default_factory=list)
    state: Literal["working", "completed_unread"]
    execution_id: Optional[uuid.UUID] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class SessionAttentionSummaryOut(BaseModel):
    items: List[SessionAttentionOut] = Field(default_factory=list)
    working_count: int = 0
    completed_unread_count: int = 0


class SessionAttentionAckOut(BaseModel):
    acknowledged: bool
    session_id: uuid.UUID
    execution_id: Optional[uuid.UUID] = None
    acknowledged_at: datetime


# ─── Message ─────────────────────────────────────────────────────────────────

# ─── 메시지별 접속 환경 (client_env) ─────────────────────────────────────────
# 데이터 최소 수집: 원문 User-Agent·IP·기기 모델명은 받지도 저장하지도 않는다.
# 잘못된 값은 거절(422)하지 않고 안전한 값으로 정규화한다 — 접속 환경은 부가 정보라
# 이것 때문에 메시지 전송이 막히면 안 된다.

CLIENT_ENV_OS_FAMILIES = ("windows", "macos", "ios", "android", "linux", "chromeos", "other")
CLIENT_ENV_BROWSER_FAMILIES = ("chrome", "safari", "edge", "firefox", "samsung", "other")
_CLIENT_ENV_DEVICE_CLASSES = ("pc", "mobile", "tablet", "unknown")
_CLIENT_ENV_ORIENTATIONS = ("portrait", "landscape")
_CLIENT_ENV_SOURCES = ("client_hints", "user_agent", "user_set", "unknown")
_CLIENT_ENV_VIEWPORT_MAX = 10000


def _enum_or(value: Any, allowed: tuple, fallback: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in allowed:
            return lowered
    return fallback


class ClientEnv(BaseModel):
    """한 메시지를 보낸 시점의 접속 환경. 알 수 없는 키는 버린다(extra=ignore)."""

    device_class: Literal["pc", "mobile", "tablet", "unknown"] = "unknown"
    viewport_w: Optional[int] = None
    viewport_h: Optional[int] = None
    orientation: Optional[Literal["portrait", "landscape"]] = None
    os_family: Optional[str] = None
    browser_family: Optional[str] = None
    source: Literal["client_hints", "user_agent", "user_set", "unknown"] = "unknown"
    user_override: bool = False
    env_uncertain: bool = False

    @field_validator("user_override", "env_uncertain", mode="before")
    @classmethod
    def _norm_bool(cls, v: Any) -> bool:
        return v if isinstance(v, bool) else False

    @field_validator("device_class", mode="before")
    @classmethod
    def _norm_device_class(cls, v: Any) -> Any:
        return _enum_or(v, _CLIENT_ENV_DEVICE_CLASSES, "unknown")

    @field_validator("viewport_w", "viewport_h", mode="before")
    @classmethod
    def _norm_viewport(cls, v: Any) -> Optional[int]:
        if isinstance(v, bool):
            return None
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        if not isinstance(v, int):
            return None
        return v if 1 <= v <= _CLIENT_ENV_VIEWPORT_MAX else None

    @field_validator("orientation", mode="before")
    @classmethod
    def _norm_orientation(cls, v: Any) -> Any:
        return _enum_or(v, _CLIENT_ENV_ORIENTATIONS, None)

    @field_validator("os_family", mode="before")
    @classmethod
    def _norm_os(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return _enum_or(v, CLIENT_ENV_OS_FAMILIES, "other")

    @field_validator("browser_family", mode="before")
    @classmethod
    def _norm_browser(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        return _enum_or(v, CLIENT_ENV_BROWSER_FAMILIES, "other")

    @field_validator("source", mode="before")
    @classmethod
    def _norm_source(cls, v: Any) -> Any:
        return _enum_or(v, _CLIENT_ENV_SOURCES, "unknown")


_CLIENT_ENV_KEYS = frozenset(ClientEnv.model_fields)


def _client_env_input_is_clean(raw: Dict[Any, Any]) -> bool:
    """범위 밖 키·잘못된 타입·허용 목록 밖 열거값이 하나도 없으면 True."""
    if any(not isinstance(k, str) or k not in _CLIENT_ENV_KEYS for k in raw):
        return False
    enums = {
        "device_class": _CLIENT_ENV_DEVICE_CLASSES,
        "orientation": _CLIENT_ENV_ORIENTATIONS,
        "source": _CLIENT_ENV_SOURCES,
    }
    for key, value in raw.items():
        if value is None:
            continue
        if key in enums:
            if not (isinstance(value, str) and value.strip().lower() in enums[key]):
                return False
        elif key in ("viewport_w", "viewport_h"):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _CLIENT_ENV_VIEWPORT_MAX:
                return False
        elif key in ("os_family", "browser_family"):
            if not isinstance(value, str):
                return False
        elif not isinstance(value, bool):
            return False
    return True


def coerce_client_env(value: Any) -> Optional[ClientEnv]:
    """요청 본문의 client_env 를 ClientEnv 로. 거절하지 않는다.

    None/빈 문자열은 구 클라이언트로 보고 None. 값이 있는데 객체가 아니거나 범위 밖이면
    버리고 env_uncertain=True 로 표기한다.
    """
    if isinstance(value, ClientEnv):
        return value
    if value is None or value == "":
        return None
    if not isinstance(value, dict):
        return ClientEnv(env_uncertain=True)
    try:
        env = ClientEnv(**{k: v for k, v in value.items() if isinstance(k, str)})
    except Exception:
        return ClientEnv(env_uncertain=True)
    if not _client_env_input_is_clean(value):
        env.env_uncertain = True
    return env


class MessageSendRequest(BaseModel):
    session_id: uuid.UUID
    content: str
    attachments: List[Any] = Field(default_factory=list)
    model_override: Optional[str] = None
    response_mode: str = Field(default="quality", max_length=20)
    reply_to_id: Optional[uuid.UUID] = None
    idempotency_key: Optional[str] = Field(None, max_length=64)
    client_env: Optional[ClientEnv] = None

    @field_validator("client_env", mode="before")
    @classmethod
    def _coerce_client_env(cls, v: Any) -> Optional[ClientEnv]:
        return coerce_client_env(v)


class MessageUpdateRequest(BaseModel):
    content: str = Field(..., min_length=1)


class BranchCreateRequest(BaseModel):
    """특정 메시지 시점에서 새로운 분기 생성 요청."""
    content: str = Field(..., min_length=1)
    model_override: Optional[str] = None
    response_mode: str = Field(default="quality", max_length=20)
    attachments: List[Any] = Field(default_factory=list)
    client_env: Optional[ClientEnv] = None

    @field_validator("client_env", mode="before")
    @classmethod
    def _coerce_client_env(cls, v: Any) -> Optional[ClientEnv]:
        return coerce_client_env(v)


class MessageOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    execution_id: Optional[uuid.UUID] = None
    role: str
    content: str
    model_used: Optional[str]
    intent: Optional[str]
    cost: Decimal
    tokens_in: int
    tokens_out: int
    bookmarked: bool
    attachments: List[Any]
    sources: List[Any]
    artifact_id: Optional[uuid.UUID]
    edited_at: Optional[datetime] = None
    reply_to_id: Optional[uuid.UUID] = None
    branch_id: Optional[uuid.UUID] = None
    branch_point_id: Optional[uuid.UUID] = None
    client_env: Optional[Dict[str, Any]] = None
    created_at: datetime


class MessageSearchOut(BaseModel):
    messages: List[MessageOut]
    total: int


class ExecutionOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    user_message_id: Optional[uuid.UUID] = None
    assistant_message_id: Optional[uuid.UUID] = None
    requested_model: Optional[str] = None
    actual_model: Optional[str] = None
    status: str
    retry_count: int = 0
    last_event_id: Optional[str] = None
    error_message: Optional[str] = None
    interrupt_category: Optional[str] = None
    interruption_diagnostics: Dict[str, Any] = Field(default_factory=dict)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class StreamingStatusOut(BaseModel):
    is_streaming: bool = False
    just_completed: bool = False
    recovered: bool = False
    stream_status: str = "completed"
    stream_status_label: str = "완료"
    auto_resume_seconds: Optional[int] = None
    content_length: int = 0
    token_count: int = 0
    tool_count: int = 0
    last_tool: str = ""
    partial_content: Optional[str] = None
    last_message_id: Optional[str] = None
    execution_id: Optional[str] = None
    last_event_id: Optional[str] = None
    placeholder_message_id: Optional[str] = None
    placeholder_ready: bool = False
    message_revision: Optional[str] = None
    placeholder_revision: Optional[str] = None
    artifact_revision: Optional[str] = None
    completion_token: Optional[str] = None
    final_message_id: Optional[str] = None
    final_message_ready: bool = False
    effort: Optional[Dict[str, Any]] = None
    # Advertised chat protocol capabilities; clients only switch adapters when
    # "chat.protocol.v2" is present, so an empty/legacy list keeps v1 behaviour.
    capabilities: List[str] = Field(default_factory=list)
    # 추가 지시 상태 스냅샷: id/state/wait_reason/summary/received_at/applied_at/done_at ...
    interrupts: List[Dict[str, Any]] = Field(default_factory=list)


class ChatEventEnvelopeV2(BaseModel):
    """Runtime-validated shape advertised for negotiated chat SSE v2."""

    schema_version: Literal[2] = 2
    event_id: Optional[str] = None
    session_id: Optional[uuid.UUID] = None
    execution_id: Optional[uuid.UUID] = None
    owner_epoch: Optional[str] = Field(None, pattern=r"^\d+$")
    generation_id: Optional[uuid.UUID] = None
    segment_id: Optional[uuid.UUID] = None
    sequence: Optional[str] = Field(None, pattern=r"^\d+$")
    type: str
    occurred_at: datetime
    payload: Dict[str, Any] = Field(default_factory=dict)


class ChatProtocolCapabilitiesOut(BaseModel):
    """Additive protocol discovery; unversioned stream requests remain v1."""

    contract_version: Literal[2] = 2
    default_contract_version: Literal[1] = 1
    supported_contract_versions: List[int] = Field(default_factory=lambda: [1, 2])
    event_schema_version: Literal[2] = 2
    production_ready: bool = False
    activation_requires: List[str] = Field(default_factory=list)
    activation_gates: Dict[str, bool] = Field(default_factory=dict)
    pending_activation_requires: List[str] = Field(default_factory=list)
    capabilities: List[str] = Field(default_factory=list)
    event_envelope: Dict[str, Any] = Field(default_factory=dict)
    resume_cursor: Dict[str, Any] = Field(default_factory=dict)
    snapshot: Dict[str, Any] = Field(default_factory=dict)
    read_model: Dict[str, Any] = Field(default_factory=dict)
    command_lifecycle: Dict[str, Any] = Field(default_factory=dict)
    legacy_compatibility: Dict[str, Any] = Field(default_factory=dict)


class ChatStreamSnapshotOut(BaseModel):
    """A DB snapshot paired with coverage, not with the Redis watermark."""

    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    session_id: uuid.UUID
    session_revision: str
    execution_id: Optional[uuid.UUID] = None
    generation_id: Optional[uuid.UUID] = None
    segment_id: Optional[uuid.UUID] = None
    message_id: Optional[uuid.UUID] = None
    content_version: Optional[str] = Field(None, pattern=r"^\d+$")
    content_completeness: Literal["full", "partial", "preview"] = "full"
    content: str = ""
    intent: Optional[str] = None
    tools_called: List[Any] = Field(default_factory=list)
    execution_phase: str = "idle"
    owner_epoch: Optional[str] = Field(None, pattern=r"^\d+$")
    covers_through_event_id: Optional[str] = None
    server_high_watermark: Optional[str] = None
    first_available_event_id: Optional[str] = None
    retention_trimmed: Optional[bool] = None
    max_deleted_event_id: Optional[str] = None
    last_applied_event_id: str = "0"
    resume_from_event_id: str = "0"
    snapshot_required: bool = False
    replay_required: bool = False
    replay_status: str
    coverage_mismatch: bool = False


class ChatMessageProjectionV2(BaseModel):
    """Versioned message projection shared by minimal/render/full responses."""

    model_config = ConfigDict(extra="allow")

    id: uuid.UUID
    session_id: uuid.UUID
    execution_id: Optional[uuid.UUID] = None
    role: str
    content: str
    model_used: Optional[str] = None
    intent: Optional[str] = None
    created_at: datetime
    edited_at: Optional[datetime] = None
    content_version: str = Field(pattern=r"^\d+$")
    content_completeness: Literal["full", "partial", "preview"] = "full"
    generation_id: Optional[uuid.UUID] = None
    segment_id: uuid.UUID


class ChatMessagePageInfoV2(BaseModel):
    direction: Literal["before", "after"] = "before"
    has_more: bool = False
    next_cursor: Optional[str] = None
    previous_cursor: Optional[str] = None


class ChatMessagesPageV2Out(BaseModel):
    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    session_id: uuid.UUID
    projection: Literal["minimal", "render", "full"]
    session_revision: str = Field(pattern=r"^\d+$")
    message_revision: str = Field(pattern=r"^\d+$")
    messages: List[ChatMessageProjectionV2] = Field(default_factory=list)
    page: ChatMessagePageInfoV2


class ChatRevisionSetV2(BaseModel):
    session: str = Field(pattern=r"^\d+$")
    message: str = Field(pattern=r"^\d+$")
    artifact: str = Field(pattern=r"^\d+$")
    execution: str = Field(pattern=r"^\d+$")


class ChatExecutionProjectionV2(BaseModel):
    id: uuid.UUID
    phase: str
    owner_epoch: str = Field(pattern=r"^\d+$")


class ChatExecutionCheckpointV2(BaseModel):
    execution_id: uuid.UUID
    generation_id: Optional[uuid.UUID] = None
    segment_id: Optional[uuid.UUID] = None
    content_version: Optional[str] = Field(None, pattern=r"^\d+$")
    covers_through_event_id: Optional[str] = None
    updated_at: Optional[datetime] = None


class ChatSessionViewV2Out(BaseModel):
    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    production_ready: bool = False
    snapshot_at: datetime
    session_id: uuid.UUID
    title: Optional[str] = None
    revisions: ChatRevisionSetV2
    execution: Optional[ChatExecutionProjectionV2] = None
    checkpoint: Optional[ChatExecutionCheckpointV2] = None
    server_high_watermark: Optional[str] = None
    messages: ChatMessagesPageV2Out


class ChatChangeV2(BaseModel):
    event_id: uuid.UUID
    revision: str = Field(pattern=r"^\d+$")
    type: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    occurred_at: datetime


class ChatChangesV2Out(BaseModel):
    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    session_id: uuid.UUID
    after_revision: str = Field(pattern=r"^\d+$")
    current_revision: str = Field(pattern=r"^\d+$")
    next_after_revision: str = Field(pattern=r"^\d+$")
    snapshot_required: bool = False
    has_more: bool = False
    changed_message_ids: List[uuid.UUID] = Field(default_factory=list)
    tombstones: List[uuid.UUID] = Field(default_factory=list)
    changes: List[ChatChangeV2] = Field(default_factory=list)


class ChatProjectionRepairRequest(BaseModel):
    execution_id: uuid.UUID
    reason: str = Field(default="explicit_projection_repair", max_length=200)


class ChatProjectionRepairOut(BaseModel):
    session_id: uuid.UUID
    execution_id: uuid.UUID
    claimed_owner_epoch: str = Field(pattern=r"^\d+$")
    repaired: int = 0
    archived: int = 0
    status: Literal["repaired", "noop"]


# ─── WP05 durable command lifecycle ──────────────────────────────────────────


class ChatCommandRequest(BaseModel):
    """Durable submission of one chat command.

    ``payload`` is forwarded verbatim to the existing handler for that command
    type, and is also what the idempotency fingerprint is computed over.
    """

    command_type: Literal["send", "interrupt", "resume", "retry", "stop"]
    payload: Dict[str, Any] = Field(default_factory=dict)


class ChatCommandOut(BaseModel):
    """Durable state of one chat command; ``replayed`` marks an idempotent hit."""

    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    command_id: uuid.UUID
    session_id: uuid.UUID
    command_type: Literal["send", "interrupt", "resume", "retry", "stop"]
    idempotency_key: str
    status: Literal["accepted", "running", "succeeded", "failed", "superseded"]
    terminal: bool = False
    replayed: bool = False
    execution_id: Optional[uuid.UUID] = None
    generation_id: Optional[uuid.UUID] = None
    owner_epoch: str = Field(pattern=r"^\d+$")
    attempt: int = 0
    result: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class ChatGenerationOut(BaseModel):
    """Stable generation identity keyed by (execution_id, owner_epoch)."""

    schema_version: Literal[2] = 2
    contract_version: Literal[2] = 2
    generation_id: uuid.UUID
    execution_id: uuid.UUID
    session_id: uuid.UUID
    owner_epoch: str = Field(pattern=r"^\d+$")
    attempt: int = 1
    status: Literal["active", "superseded", "completed", "failed"]
    owner_instance: Optional[str] = None
    command_id: Optional[uuid.UUID] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    superseded_by_epoch: Optional[str] = Field(None, pattern=r"^\d+$")


class ChatCommandRecoveryOut(BaseModel):
    """Result of one explicit orphaned-command sweep."""

    scanned: int = 0
    recovered_succeeded: int = 0
    recovered_failed: int = 0
    skipped: int = 0
    inactive_slot_skipped: int = 0
    schema_unavailable: int = 0


# ─── Session Todo ────────────────────────────────────────────────────────────

class ChatTodoItemOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    message_id: Optional[uuid.UUID] = None
    execution_id: Optional[uuid.UUID] = None
    title: str
    status: str
    sort_order: int
    source: str
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None


class ChatTodoListItemOut(BaseModel):
    """목록 응답 전용 — `metadata` 를 뺀다.

    2026-09-14 실측: `GET /chat/sessions/{id}/todos` 가 하루 24,092회 호출되며
    응답 평균이 116KB, 그중 약 93KB 가 `metadata` 였다. 24시간 2,674MB.

    프론트가 todo 에서 읽는 필드는 `id`/`status`/`title`/`updated_at`/
    `created_at` 뿐이고 `item.metadata` 참조는 0회다(page.tsx 실측).
    `metadata` 는 `audit`(평균 382바이트)·`message_excerpt`(343바이트) 같은
    내부 기록이라 화면에 쓸 데가 없다.

    필요하면 `?include_metadata=true` 로 예전 응답을 그대로 받는다. 단건
    조회/생성/수정 응답(`ChatTodoItemOut`)은 바꾸지 않는다 — 내부 파이썬
    호출자(`tool_executor`, `chat_service`)는 이 모델을 거치지 않고 전체 dict 를
    받으므로 영향이 없다.
    """

    id: uuid.UUID
    session_id: uuid.UUID
    message_id: Optional[uuid.UUID] = None
    execution_id: Optional[uuid.UUID] = None
    title: str
    status: str
    sort_order: int
    source: str
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None


class ChatTodoCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    status: str = Field(default="pending", description="pending | in_progress")
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ChatTodoUpdateRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=300)
    status: Optional[str] = Field(
        None,
        description="pending | in_progress | completed | failed | skipped",
    )
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ChatTodoBulkActionRequest(BaseModel):
    statuses: List[str] = Field(
        default_factory=list,
        description="삭제/정리 대상 상태 목록. 비우면 completed/failed/skipped.",
    )


class ChatTodoBulkActionOut(BaseModel):
    affected: int
    statuses: List[str] = Field(default_factory=list)


# ─── AADS-188D: Diff 승인 ────────────────────────────────────────────────────

class ApproveDiffRequest(BaseModel):
    """코드 수정 diff 승인/거부 (Monaco DiffEditor UI → API)."""
    session_id: uuid.UUID
    tool_use_id: str = Field(..., min_length=1)
    action: str = Field(..., description="approve | reject")


class ApproveDiffOut(BaseModel):
    success: bool
    action: str
    message: Optional[str] = None


# ─── Artifact ────────────────────────────────────────────────────────────────

class ArtifactUpdate(BaseModel):
    title: Optional[str] = Field(None, max_length=200)
    content: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None


class ArtifactOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_name=True)

    id: uuid.UUID
    session_id: uuid.UUID
    workspace_id: Optional[uuid.UUID] = None
    artifact_type: str = Field(..., alias="type")
    title: Optional[str]
    content: str
    metadata: Dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ArtifactExportRequest(BaseModel):
    format: str = Field(..., description="pdf | md | html")


# ─── Drive ───────────────────────────────────────────────────────────────────

class DriveFileOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    filename: str
    file_path: str
    file_type: Optional[str]
    file_size: int
    uploaded_by: str
    metadata: Dict[str, Any]
    created_at: datetime


# ─── Research Archive ────────────────────────────────────────────────────────

class ResearchOut(BaseModel):
    id: uuid.UUID
    topic: str
    query: str
    sources: List[Any]
    summary: str
    full_report: Optional[str]
    model_used: Optional[str]
    cost: Optional[Decimal]
    session_id: Optional[uuid.UUID]
    created_at: datetime


# ─── Prompt Template ────────────────────────────────────────────────────────

class TemplateCreate(BaseModel):
    title: str = Field(..., max_length=200)
    content: str = Field(..., min_length=1)
    category: str = Field(default="일반", max_length=50)


class TemplateOut(BaseModel):
    id: uuid.UUID
    title: str
    content: str
    category: str
    usage_count: int
    created_at: datetime
    updated_at: datetime
