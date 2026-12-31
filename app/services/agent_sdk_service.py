"""
AADS-188C: Claude Agent SDK 서비스 — bridge.py 파이프라인 대체.
CEO Chat에서 실시간 자율 실행 루프 지원.
Agent SDK primary + 기존 AutonomousExecutor fallback 구조.

환경 플래그: AGENT_SDK_ENABLED=true (기본값)
max_turns=30, max_budget_usd=10 (환경 변수로 CEO 조정 가능)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from typing import Any, AsyncGenerator, Dict, List, Optional, Set

from app.core.interrupt_attachments import attach_images, build_interrupt_attachment_payload
from app.services.chat_interrupt_lifecycle import INTERRUPT_REPLY_INSTRUCTION, apply_interrupts

logger = logging.getLogger(__name__)


class AgentSDKExecutionError(RuntimeError):
    """SDK execution failed; never interpret cleanup as successful completion."""

    def __init__(self, cause: Exception):
        self.reason = (
            "sdk_session_not_found"
            if "No conversation found with session ID" in str(cause)
            else "sdk_execution_failed"
        )
        super().__init__(self.reason)


async def _single_user_message(text: str, image_blocks: List[Dict[str, Any]]) -> AsyncGenerator[Dict[str, Any], None]:
    """client.query(AsyncIterable) 용 — 텍스트+이미지 content 배열 user 메시지 한 건."""
    yield {
        "type": "user",
        "message": {"role": "user", "content": attach_images(text, image_blocks)},
        "parent_tool_use_id": None,
    }


# ─── 환경 플래그 ───────────────────────────────────────────────────────────────

AGENT_SDK_ENABLED: bool = os.getenv("AGENT_SDK_ENABLED", "true").lower() == "true"
# 무한 대화 지원: 턴/예산 제한 제거 (0 = 무제한)
_MAX_TURNS: int = int(os.getenv("AGENT_SDK_MAX_TURNS", "0"))
_MAX_BUDGET_USD: float = float(os.getenv("AGENT_SDK_MAX_BUDGET_USD", "10"))

# 양방향 연결로 돌릴지. 끄면 예전 일회성 `query()` 로 돌아간다 —
# 중간 지시 주입만 못 할 뿐 대화는 그대로 된다.
_BIDIRECTIONAL_ENABLED = os.getenv("CHAT_SDK_BIDIRECTIONAL", "true").lower() in (
    "1", "true", "yes",
)
_CWD: str = os.getenv("AGENT_SDK_CWD", "/root/aads")

# ─── SDK 임포트 (graceful degradation) ────────────────────────────────────────

try:
    from claude_agent_sdk import (  # type: ignore[import]
        ClaudeSDKClient,
        ClaudeAgentOptions,
        HookMatcher,
        AssistantMessage,
        TextBlock,
        ResultMessage,
        SystemMessage,
        tool as sdk_tool,
        create_sdk_mcp_server,
        CLINotFoundError,
        CLIConnectionError,
    )
    _SDK_AVAILABLE = True
    logger.info("claude-agent-sdk 로드 완료")
except ImportError:
    _SDK_AVAILABLE = False
    logger.warning("claude-agent-sdk 미설치 — bridge.py fallback 모드 활성화")

    # 타입 힌트용 더미
    ClaudeSDKClient = None  # type: ignore[assignment,misc]
    ClaudeAgentOptions = None  # type: ignore[assignment,misc]
    HookMatcher = None  # type: ignore[assignment,misc]
    AssistantMessage = None  # type: ignore[assignment,misc]
    TextBlock = None  # type: ignore[assignment,misc]
    ResultMessage = None  # type: ignore[assignment,misc]
    SystemMessage = None  # type: ignore[assignment,misc]
    CLINotFoundError = RuntimeError  # type: ignore[assignment,misc]
    CLIConnectionError = RuntimeError  # type: ignore[assignment,misc]


# ─── 도구 등급 (Green/Yellow/Red) ─────────────────────────────────────────────

_TOOL_GRADES: Dict[str, str] = {
    # Green: 항상 허용 (읽기/조회 전용)
    "health_check":         "Green",
    "query_database":       "Green",
    "query_project_database": "Yellow",
    "list_project_databases":  "Green",
    "export_data":             "Yellow",
    "schedule_task":           "Yellow",
    "unschedule_task":         "Yellow",
    "list_scheduled_tasks":    "Green",
    "read_remote_file":     "Green",
    "list_remote_dir":      "Green",
    "cost_report":          "Green",
    "jina_read":            "Green",
    "code_explorer":        "Green",
    "analyze_changes":      "Green",
    "save_note":            "Green",
    "recall_notes":         "Green",
    "semantic_code_search": "Green",
    # Yellow: CEO 확인 권장 (쓰기/부작용)
    "write_remote_file":    "Yellow",
    "patch_remote_file":    "Yellow",
    "run_remote_command":   "Yellow",
    "git_remote_add":       "Yellow",
    "git_remote_commit":    "Yellow",
    "git_remote_push":      "Yellow",
    "git_remote_status":    "Green",
    "git_remote_create_branch": "Yellow",
    "deep_crawl":           "Yellow",
    "deep_research":        "Yellow",
    "generate_image":       "Yellow",
    "edit_image":           "Yellow",
    "generate_video":       "Yellow",
    "video_status":         "Green",
    "video_download":       "Yellow",
    # AADS-190: 서브에이전트 (Yellow — LLM 비용 발생)
    "spawn_subagent":       "Yellow",
    "spawn_parallel_subagents": "Yellow",
    # Red: 항상 차단 (파이프라인 트리거)
    "directive_create":     "Red",
    "submit_directive":     "Red",
}

_GREEN_TOOLS: List[str] = [k for k, v in _TOOL_GRADES.items() if v == "Green"]
_YELLOW_TOOLS: List[str] = [k for k, v in _TOOL_GRADES.items() if v == "Yellow"]

# SDK Built-in 도구 (파일 읽기/쓰기/실행 전체 허용 — CEO 승인 완료)
_BUILTIN_ALLOWED: List[str] = [
    "Read", "Glob", "Grep",        # 읽기
    "Write", "Edit",                # 쓰기 (agent_hooks.py에서 민감 경로 차단)
    "Bash",                         # 실행 (agent_hooks.py에서 위험 명령 차단)
]


# ─── 활성 프로세스 추적 ──────────────────────────────────────────────────────

_active_iterators: Dict[str, Any] = {}


def orphan_claude_reaper_enabled() -> bool:
    """Return whether the process-wide Claude CLI reaper is explicitly enabled.

    The process scan cannot reliably distinguish chat-owned Claude CLI children
    created by ``model_selector`` from true orphans. Automatic cleanup is
    therefore fail-closed: stream-local cleanup remains active, but the
    process-wide SIGTERM sweep requires explicit operator opt-in.
    """
    return os.getenv("AADS_ORPHAN_CLAUDE_REAPER_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _find_claude_child_pids() -> List[int]:
    """컨테이너 내 claude CLI 자식 프로세스 PID 목록."""
    pids = []
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid <= 10:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace")
                if "claude" in cmdline and "stream-json" in cmdline:
                    pids.append(pid)
            except (OSError, PermissionError):
                continue
    except Exception:
        pass
    return pids


def cleanup_orphan_claude_processes(exclude_pids: Optional[Set[int]] = None) -> int:
    """고아 claude CLI 프로세스를 정리. 정리한 프로세스 수 반환."""
    if not orphan_claude_reaper_enabled():
        logger.info("orphan_claude_reaper_skip: explicit opt-in is disabled")
        return 0
    exclude = exclude_pids or set()
    killed = 0
    for pid in _find_claude_child_pids():
        if pid in exclude:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
            logger.info(f"orphan claude process killed: PID={pid}")
        except (ProcessLookupError, PermissionError):
            pass
    return killed


# ─── AADS 도구 → SDK MCP @tool 래퍼 ─────────────────────────────────────────

def _wrap_sdk_tool(
    executor, name: str, description: str, schema: Dict[str, Any], chat_session_id=None, *, identity=None,
    chat_turn=True,
):
    from app.services import session_role_guard
    from app.services.tool_executor import current_chat_session_id, current_chat_turn, current_tenant_id

    # 세션이 없는 공용 핸들러는 다른 요청의 세션을 상속하지 않는다.
    if identity is None:
        tenant, bound_sid = session_role_guard.current_identity()
        sid = chat_session_id or ""
        identity = session_role_guard.classify(tenant if sid == bound_sid else "", sid)

    @sdk_tool(name, description, schema)
    async def _handler(args: Dict[str, Any]) -> Dict[str, Any]:
        tool_args = dict(args or {})
        turn = current_chat_turn.set(chat_turn)
        session_token = tenant_token = None
        try:
            result = await session_role_guard.check(name, tool_args, identity=identity)
            if not result:
                sid = identity.session_id
                if sid and (name in {"pipeline_runner_submit", "pipeline_runner_submit_batch"}
                            or not str(tool_args.get("session_id") or "").strip()):
                    tool_args["session_id"] = sid
                if sid:
                    session_token = current_chat_session_id.set(sid)
                if identity.tenant_id:
                    tenant_token = current_tenant_id.set(identity.tenant_id)
                result = await executor.execute(name, tool_args)
            return {"content": [{"type": "text", "text": result}]}
        finally:
            if tenant_token is not None:
                current_tenant_id.reset(tenant_token)
            if session_token is not None:
                current_chat_session_id.reset(session_token)
            current_chat_turn.reset(turn)

    _handler.__name__ = f"_sdk_{name}"
    return _handler


def _build_aads_sdk_tools(identity=None, *, chat_turn=True) -> list:
    """
    AADS ToolExecutor 도구를 SDK @tool 데코레이터로 래핑.
    ToolExecutor.execute()를 통해 타임아웃/에러핸들링을 재사용.
    """
    if not _SDK_AVAILABLE:
        return []

    from app.services.tool_executor import ToolExecutor
    _exec = ToolExecutor()

    def _wrap(name: str, description: str, schema: Dict[str, Any]):
        """단일 AADS 도구 → SDK @tool 래퍼 팩토리."""
        return _wrap_sdk_tool(_exec, name, description, schema, identity=identity, chat_turn=chat_turn)

    tools = [
        _wrap("health_check",   "contabo116 및 6개 서비스 헬스체크",
              {"server": str}),
        _wrap("query_database", "PostgreSQL SELECT 쿼리 실행 (읽기 전용, AADS 내부 DB)",
              {"query": str, "limit": int}),
        _wrap("query_project_database", "프로젝트별 원격 DB SELECT 쿼리 (AADS/KIS/GO100/SF/NTV2)",
              {"project": str, "query": str, "limit": int}),
        _wrap("list_project_databases", "프로젝트 DB 목록 및 연결 상태 조회",
              {}),
        _wrap("read_remote_file", "원격 서버(68/211/114) 파일 읽기",
              {"path": str, "server": str}),
        _wrap("list_remote_dir", "원격 서버 디렉토리 파일 목록",
              {"path": str, "server": str}),
        _wrap("cost_report",    "프로젝트별 비용 리포트 조회",
              {"days": int, "project": str}),
        _wrap("jina_read",      "URL 콘텐츠를 마크다운으로 읽기 (Jina Reader)",
              {"url": str}),
        _wrap("code_explorer",  "6개 프로젝트 코드베이스 탐색 및 분석",
              {"query": str, "project": str, "depth": int}),
        _wrap("analyze_changes", "코드 변경사항 영향 범위 분석 (CKP 기반)",
              {"path": str, "project": str}),
        _wrap("save_note",      "세션 노트/관찰 저장 (메모리 레이어)",
              {"title": str, "content": str}),
        _wrap("recall_notes",   "저장된 노트 의미론적 검색",
              {"query": str, "limit": int}),
        _wrap("semantic_code_search", "전체 프로젝트 시맨틱 코드 검색",
              {"query": str, "project": str, "limit": int}),
        _wrap("deep_research",  "Gemini 딥리서치 — 다수 소스 탐색 종합 (Yellow)",
              {"query": str, "max_sources": int}),
        # AADS-190: 원격 파일 쓰기/패치/명령 실행 (Yellow)
        _wrap("write_remote_file", "원격 서버(68/211/114) 파일 쓰기 — 자동 백업 포함 (Yellow)",
              {"project": str, "file_path": str, "content": str, "backup": bool}),
        _wrap("patch_remote_file", "원격 서버 파일 부분 수정 — old→new 교체 (Yellow)",
              {"project": str, "file_path": str, "old_string": str, "new_string": str}),
        _wrap("run_remote_command", "원격 서버 명령 실행 — 화이트리스트 기반 (Yellow)",
              {"project": str, "command": str}),
        # AADS-190: Git 원격 쓰기 도구 (Yellow)
        _wrap("git_remote_add", "원격 서버 git add (파일 스테이징)",
              {"project": str, "files": str}),
        _wrap("git_remote_commit", "원격 서버 git commit",
              {"project": str, "message": str}),
        _wrap("git_remote_push", "원격 서버 git push (force push 차단)",
              {"project": str, "branch": str}),
        _wrap("git_remote_status", "원격 서버 git status",
              {"project": str}),
        _wrap("git_remote_create_branch", "원격 서버 새 브랜치 생성",
              {"project": str, "branch_name": str}),
        # AADS-190 Phase2-A: 서브에이전트
        _wrap("spawn_subagent", "독립적 서브에이전트 실행 — 복잡한 작업을 분할 위임 (Yellow)",
              {"task": str, "model": str, "context": str, "enable_tools": bool}),
        _wrap("spawn_parallel_subagents", "여러 서브에이전트를 병렬 실행 후 결과 취합 (Yellow)",
              {"tasks": list, "max_concurrent": int}),
        # AADS media generation tools
        _wrap("generate_image", "이미지 생성 — 공통 media_generation_jobs job 기록 포함 (Yellow)",
              {"prompt": str, "size": str, "model_id": str, "provider": str}),
        _wrap("edit_image", "이미지 편집 — gpt-image-2 라우팅/NOT_CONFIGURED graceful 반환 (Yellow)",
              {"prompt": str, "image_path": str, "image_url": str, "mask_path": str, "size": str, "model_id": str}),
        _wrap("generate_video", "비동기 동영상 생성 job 생성 — sora-2/veo-3.1 라우팅 인식 (Yellow)",
              {"prompt": str, "input_refs": dict, "model_id": str, "provider": str}),
        _wrap("video_status", "동영상 생성 job 상태 조회",
              {"job_id": str}),
        _wrap("video_download", "완료 동영상 결과 저장/메타데이터 반환 (Yellow)",
              {"job_id": str, "output_dir": str}),
        # AADS-190: 내보내기 + 스케줄러
        _wrap("export_data", "데이터를 Excel/CSV/PDF로 내보내기 — 다운로드 링크 제공 (Yellow)",
              {"data": list, "project": str, "query": str, "format": str, "title": str}),
        _wrap("schedule_task", "예약 작업 등록 — cron/interval/once (Yellow)",
              {"name": str, "schedule_type": str, "action_type": str, "action_config": dict}),
        _wrap("unschedule_task", "예약 작업 삭제 (Yellow)",
              {"name": str}),
        _wrap("list_scheduled_tasks", "예약 작업 목록 조회",
              {}),
    ]

    logger.debug(f"_build_aads_sdk_tools: {len(tools)}개 도구 생성")
    return tools


# ─── AgentSDKService ──────────────────────────────────────────────────────────

class AgentSDKService:
    """
    AADS-188C: Claude Agent SDK 자율 실행 서비스.

    - CEO Chat에서 execute/code_modify 인텐트 처리
    - AADS 전용 도구 MCP 서버 내장
    - PreToolUse/PostToolUse 훅으로 위험 명령 차단
    - session_id resume으로 대화 이어서 실행
    - SDK 장애 시 AutonomousExecutor fallback
    """

    def __init__(
        self,
        max_turns: Optional[int] = None,
        max_budget_usd: Optional[float] = None,
    ) -> None:
        self.max_turns = max_turns or _MAX_TURNS
        self.max_budget_usd = max_budget_usd or _MAX_BUDGET_USD
        self._mcp_server: Any = None

    def is_available(self) -> bool:
        """SDK 사용 가능 여부 확인."""
        return _SDK_AVAILABLE and AGENT_SDK_ENABLED

    def _get_mcp_server(self) -> Any:
        """현재 실행 문맥에 바인딩된 독립 MCP 서버를 생성한다."""
        if not _SDK_AVAILABLE:
            return None
        from app.services import session_role_guard

        tenant, sid = session_role_guard.current_identity()
        identity = session_role_guard.classify(tenant, sid)
        chat_turn = bool(sid) or session_role_guard.in_chat_turn()
        tools = (_build_aads_sdk_tools(identity) if chat_turn else
                 _build_aads_sdk_tools(identity, chat_turn=False))
        return create_sdk_mcp_server("aads-tools", tools=tools)

    def _build_options(
        self,
        resume_session_id: Optional[str] = None,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        identity=None,
    ) -> Any:
        """ClaudeAgentOptions 구성."""
        from app.services.agent_hooks import pre_tool_use_hook, post_tool_use_hook

        chat_turn = True
        if identity is None:
            from app.services import session_role_guard
            tenant, sid = session_role_guard.current_identity()
            chat_turn = bool(sid) or session_role_guard.in_chat_turn()
            identity = session_role_guard.classify(tenant, sid)
        if _SDK_AVAILABLE:
            # 핸들러와 MCP 서버를 실행 단위로 만든다. 재개와 양방향 연결도 같은 값을 쓴다.
            tools = (_build_aads_sdk_tools(identity) if chat_turn else
                     _build_aads_sdk_tools(identity, chat_turn=False))
            mcp_server = create_sdk_mcp_server("aads-tools", tools=tools)
        else:
            mcp_server = None
        mcp_servers = {"aads": mcp_server} if mcp_server else {}

        # 훅: 전체 도구 자동 승인 (위험 패턴만 차단)
        hooks = {
            "PreToolUse": [
                HookMatcher(
                    matcher=None,  # 모든 도구에 적용
                    hooks=[pre_tool_use_hook],
                )
            ],
            "PostToolUse": [
                HookMatcher(
                    matcher="Write|Edit|write_remote_file|patch_remote_file|run_remote_command|git_remote_commit|git_remote_push|spawn_subagent|spawn_parallel_subagents",
                    hooks=[post_tool_use_hook],
                )
            ],
        }

        options = ClaudeAgentOptions(
            cwd=_CWD,
            # Keep direct-execution SDK sessions on the same authenticated,
            # version-pinned container CLI as the model-selector SDK path.
            # Otherwise the SDK silently falls back to its older bundled CLI.
            cli_path="/app/scripts/claude-oauth-wrapper.sh",
            model=model or "claude-opus-4-6",
            max_turns=self.max_turns,
            max_budget_usd=self.max_budget_usd,
            permission_mode="acceptEdits",  # Docker stdin 없음 → default 모드 시 permission prompt에서 exit=1
            mcp_servers=mcp_servers,
            hooks=hooks,
            allowed_tools=_BUILTIN_ALLOWED + _GREEN_TOOLS + _YELLOW_TOOLS,
            system_prompt=system_prompt or (
                "당신은 AADS 자율 실행 에이전트입니다. "
                "CEO moongoby의 요청을 처리하며 /root/aads 코드베이스와 6개 서비스를 관리합니다. "
                "파괴적 작업(rm -rf, DROP TABLE, shutdown)은 반드시 먼저 CEO에게 확인하세요."
            ),
        )

        if identity.is_restricted(chat_turn=chat_turn):
            # 네이티브 도구는 MCP 콜백을 거치지 않는다.
            options.tools = []
            options.disallowed_tools = ["Bash", "Write", "Edit", "NotebookEdit", "Agent", "Task"]
            options.allowed_tools = []

        if resume_session_id:
            # resume은 속성으로 직접 설정
            try:
                options.resume = resume_session_id
            except AttributeError:
                pass

        return options

    async def _execute_stream_bidirectional(
        self, prompt: str, options: Any, chat_session_id: str,
        pids_before: set, stream_key: Any,
    ) -> AsyncGenerator[str, None]:
        """양방향 연결로 돌리고, 도는 중에 들어온 대표님 지시를 바로 넣는다.

        세 가지를 지킨다.

        **① 죽이지 않는다.** `interrupt()` 로 턴을 끊지 않는다 — 20분치
        작업이 사라진다. 2026-09-14 배포로 두 번 그런 일이 있었고 그때마다
        조사가 날아갔다. 이어서 반영하게 한다.

        **② 우선순위를 적는다.** 기존 작업과 충돌하면 대표님 지시가 이긴다.

        **③ 화면에 알린다.** 조용히 넣으면 무시된 것과 구분이 안 된다.
        """
        from app.core.interrupt_queue import has_interrupt, pop_interrupts

        HEARTBEAT_SSE = f'data: {json.dumps({"type": "heartbeat"})}\n\n'
        client = ClaudeSDKClient(options=options)
        captured_session_id: Optional[str] = None
        saw_result = False
        try:
            await client.connect()
            await client.query(prompt)
            _receiver = client.receive_response().__aiter__()
            _active_iterators[str(stream_key)] = _receiver

            while True:
                try:
                    message = await asyncio.wait_for(_receiver.__anext__(), timeout=8.0)
                except asyncio.TimeoutError:
                    # 하트비트 사이가 지시를 넣기 가장 좋은 자리다 — 모델이
                    # 지금 아무것도 안 내놓고 있다.
                    if has_interrupt(chat_session_id):
                        async for _c in self._inject_interrupts(
                            client, chat_session_id, pop_interrupts
                        ):
                            yield _c
                    yield HEARTBEAT_SSE
                    continue
                except StopAsyncIteration:
                    break

                if isinstance(message, ResultMessage) and getattr(message, "is_error", False):
                    raise RuntimeError(getattr(message, "result", None) or "sdk_error_result")
                if isinstance(message, ResultMessage):
                    saw_result = True
                async for _c in self._render_sdk_message(message):
                    yield _c
                if isinstance(message, SystemMessage) and getattr(message, "subtype", "") == "init":
                    captured_session_id = (getattr(message, "data", {}) or {}).get("session_id", "")

                if has_interrupt(chat_session_id):
                    async for _c in self._inject_interrupts(
                        client, chat_session_id, pop_interrupts
                    ):
                        yield _c
            if not saw_result:
                raise RuntimeError("sdk_missing_result")
        except Exception as exc:
            logger.warning("sdk_bidirectional_failed error=%s", str(exc)[:200])
            raise AgentSDKExecutionError(exc) from exc
        finally:
            _active_iterators.pop(str(stream_key), None)
            try:
                await client.disconnect()
            except Exception:
                pass
        yield f'data: {json.dumps({"type": "sdk_complete", "session_id": captured_session_id or ""})}\n\n'

    async def _inject_interrupts(
        self, client: Any, chat_session_id: str, pop_fn: Any,
    ) -> AsyncGenerator[str, None]:
        """큐에 쌓인 대표님 지시를 돌고 있는 턴에 넣는다."""
        items = pop_fn(chat_session_id) or []
        if not items:
            return
        text = "\n".join(str(i.get("content") or "") for i in items).strip()
        if not text:
            return
        body = (
            "[대표님 추가 지시] 작업 도중 대표님이 새 지시를 보내셨습니다. "
            "지금까지의 결과를 고려하고 이 지시를 반영해 다음 행동을 정하세요. "
            "기존 작업과 충돌하면 **대표님 지시를 우선합니다.**\n\n" + text
            + INTERRUPT_REPLY_INSTRUCTION
        )
        note, image_blocks = await build_interrupt_attachment_payload(chat_session_id, items)
        body += note
        try:
            if image_blocks:
                # 문자열 prompt 는 content 를 str 로만 보낸다 — 이미지는 메시지 dict 로 직접 넣는다.
                await client.query(_single_user_message(body, image_blocks))
            else:
                await client.query(body)
        except Exception as exc:
            logger.warning("sdk_interrupt_inject_failed error=%s", str(exc)[:160])
            return
        for event in await apply_interrupts(chat_session_id, items):
            yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        logger.info(
            "sdk_interrupt_injected session=%s count=%d",
            chat_session_id[:8], len(items),
        )

    async def _render_sdk_message(self, message: Any) -> AsyncGenerator[str, None]:
        """SDK 메시지를 SSE 로 바꾼다. 일회성 경로와 같은 규격을 쓴다."""
        if isinstance(message, SystemMessage) and getattr(message, "subtype", "") == "init":
            sid = (getattr(message, "data", {}) or {}).get("session_id", "")
            yield f'data: {json.dumps({"type": "sdk_session", "session_id": sid})}\n\n'
        elif isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock) and block.text:
                    yield f'data: {json.dumps({"type": "delta", "content": block.text}, ensure_ascii=False)}\n\n'
        elif isinstance(message, ResultMessage):
            if getattr(message, "result", None):
                yield f'data: {json.dumps({"type": "delta", "content": message.result}, ensure_ascii=False)}\n\n'

    async def execute_stream(
        self,
        prompt: str,
        session_id: Optional[str] = None,
        chat_session_id: Optional[str] = None,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Agent SDK 실행 — CEO Chat SSE 스트림.
        session_id 제공 시 이전 세션 resume.
        chat_session_id: AADS 채팅 세션 UUID (archive용).

        SSE 이벤트:
          sdk_session   : 세션 ID 캡처
          delta         : 텍스트 조각
          sdk_complete  : 완료 (stop_reason 포함)
          error         : 오류
        """
        global _active_chat_session_id
        _active_chat_session_id = chat_session_id

        if not self.is_available():
            raise RuntimeError(
                "Agent SDK 사용 불가 (미설치 또는 AGENT_SDK_ENABLED=false)"
            )

        from app.core.auth_provider import is_container_env_token_disabled

        if await is_container_env_token_disabled():
            raise RuntimeError(
                "Agent SDK 사용 불가 (컨테이너 env 계정=슬롯 1 이 수동으로 꺼져 있음)"
            )

        from claude_agent_sdk import query as sdk_query  # type: ignore[import]

        from app.services import session_role_guard

        tenant, bound_sid = session_role_guard.current_identity()
        sid = str(chat_session_id or "").strip()
        identity = await session_role_guard.identity_for_session(sid, tenant if sid == bound_sid else "")
        options = self._build_options(
            resume_session_id=session_id, system_prompt=system_prompt, identity=identity, model=model,
        )
        captured_session_id: Optional[str] = None
        sdk_iter: Any = None
        _pids_before = set(_find_claude_child_pids())
        _stream_key = chat_session_id or id(self)

        # 양방향 연결 — **돌고 있는 턴에 추가 지시를 넣을 수 있다.**
        #
        # 2026-09-14 대표님 지적: "중간 추가지시에 대한 너 정도 반응이면
        # 좋겠는데". 실측하니 이 경로에 인터럽트 처리가 **0줄**이었고,
        # 최근 12시간 응답 258건이 전부 이 경로였다. 응답 중에 보내신 지시가
        # 그 턴이 끝날 때까지 아무 반응도 없었다 — 턴이 2~61분이니 최악은
        # 한 시간 뒤다.
        #
        # 원인은 `sdk_query()` 가 일회성이라는 것이다. `ClaudeSDKClient` 는
        # 연결을 열어 두고 `query()` 로 메시지를 더 보낼 수 있다
        # (SDK 0.2.152 확인).
        #
        # **연결이 안 되면 일회성으로 떨어진다.** 반응성을 얻으려다 채팅을
        # 못 쓰게 만들면 안 된다.
        _bidi = (
            _BIDIRECTIONAL_ENABLED
            and ClaudeSDKClient is not None
            and bool(chat_session_id)
        )
        if _bidi:
            async for _chunk in self._execute_stream_bidirectional(
                prompt, options, str(chat_session_id), _pids_before, _stream_key,
            ):
                yield _chunk
            return

        try:
            HEARTBEAT_SSE = f'data: {json.dumps({"type": "heartbeat"})}\n\n'
            sdk_iter = sdk_query(prompt=prompt, options=options).__aiter__()
            _active_iterators[str(_stream_key)] = sdk_iter

            while True:
                # 8초 내에 SDK 메시지가 안 오면 heartbeat 전송 (Cloudflare 100s 대비)
                try:
                    message = await asyncio.wait_for(
                        sdk_iter.__anext__(), timeout=8.0
                    )
                except asyncio.TimeoutError:
                    yield HEARTBEAT_SSE
                    continue
                except StopAsyncIteration:
                    break

                # ── 세션 ID 캡처 ────────────────────────────────────────────
                if isinstance(message, SystemMessage) and getattr(message, "subtype", "") == "init":
                    _data = getattr(message, "data", {}) or {}
                    captured_session_id = _data.get("session_id", "")
                    yield f"data: {json.dumps({'type': 'sdk_session', 'session_id': captured_session_id})}\n\n"

                # ── 텍스트 스트리밍 ─────────────────────────────────────────
                elif isinstance(message, AssistantMessage):
                    for block in message.content:
                        if isinstance(block, TextBlock) and block.text:
                            yield f"data: {json.dumps({'type': 'delta', 'content': block.text})}\n\n"

                # ── 최종 결과 ───────────────────────────────────────────────
                elif isinstance(message, ResultMessage):
                    if getattr(message, "is_error", False):
                        raise AgentSDKExecutionError(RuntimeError(message.result or "sdk_error_result"))
                    if message.result:
                        yield f"data: {json.dumps({'type': 'delta', 'content': message.result})}\n\n"
                    yield f"data: {json.dumps({'type': 'sdk_complete', 'session_id': captured_session_id, 'stop_reason': getattr(message, 'stop_reason', 'end_turn')})}\n\n"

                # ── 기타 메시지 → heartbeat 겸 keep-alive ──────────────────
                else:
                    yield HEARTBEAT_SSE

        except asyncio.CancelledError:
            logger.warning(
                f"AgentSDKService: 클라이언트 연결 종료 — "
                f"세션={captured_session_id or chat_session_id} 프로세스 정리"
            )
            raise

        except CLINotFoundError:
            msg = "Claude Code CLI 미설치. 설치: pip install claude-agent-sdk"
            logger.error(f"AgentSDKService: {msg}")
            yield f"data: {json.dumps({'type': 'error', 'content': msg})}\n\n"
            raise RuntimeError(msg)

        except CLIConnectionError as e:
            msg = f"Agent SDK 연결 오류: {e}"
            logger.error(f"AgentSDKService: {msg}")
            yield f"data: {json.dumps({'type': 'error', 'content': msg})}\n\n"
            raise RuntimeError(msg)

        except Exception as e:
            msg = f"Agent SDK 실행 오류: {type(e).__name__}: {e}"
            logger.exception(f"AgentSDKService: {msg}")
            yield f"data: {json.dumps({'type': 'error', 'content': msg})}\n\n"
            if isinstance(e, AgentSDKExecutionError):
                raise
            raise AgentSDKExecutionError(e) from e

        finally:
            _active_iterators.pop(str(_stream_key), None)
            # SDK iterator 정리 — 내부 claude CLI 프로세스 종료 유도
            if sdk_iter is not None:
                try:
                    await sdk_iter.aclose()
                except Exception as _close_err:
                    logger.debug(f"sdk_iter.aclose() 예외 (무시): {_close_err}")

            # 안전망: 이 스트림에서 생성된 claude 프로세스 정리
            _pids_after = set(_find_claude_child_pids())
            _new_pids = _pids_after - _pids_before
            for pid in _new_pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                    logger.info(
                        f"AgentSDKService: 스트림 종료 후 claude 프로세스 정리 "
                        f"PID={pid} session={captured_session_id or chat_session_id}"
                    )
                except (ProcessLookupError, PermissionError):
                    pass

            _active_chat_session_id = None
            logger.debug(
                f"AgentSDKService: execute_stream 정리 완료 "
                f"session={captured_session_id or chat_session_id}"
            )


# ─── 현재 실행 컨텍스트 ──────────────────────────────────────────────────────

_active_chat_session_id: Optional[str] = None


def get_active_chat_session_id() -> str:
    """Return the chat session currently bound to the Agent SDK stream."""
    return str(_active_chat_session_id or "").strip()


# ─── 싱글턴 ───────────────────────────────────────────────────────────────────

_instance: Optional[AgentSDKService] = None


def get_agent_sdk_service() -> AgentSDKService:
    """싱글턴 AgentSDKService 반환."""
    global _instance
    if _instance is None:
        _instance = AgentSDKService()
    return _instance
