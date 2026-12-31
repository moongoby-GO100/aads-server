"""
AADS-170: CEO Chat-First 시스템 — 채팅 서비스 레이어
DB CRUD, 메시지 전송(SSE 스트리밍), 파일 업로드/다운로드 비즈니스 로직.
AADS-188C: Claude Agent SDK 통합 (execute/code_modify 인텐트 → SDK primary, bridge fallback).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Iterable, List, Optional

import asyncpg
from anthropic import APIStatusError
from app.config import Settings
from app.core.anthropic_client import get_client
from app.core.db_pool import get_pool
from app.services import patrol_guard as _patrol_guard
from app.services import plan_mode_guard as _plan_mode_guard
from app.services import session_role_guard as _session_role_guard
from app.services import chat_interrupt_lifecycle as _interrupt_lifecycle
from app.services.client_env import (
    client_env_json,
    client_env_prompt_block,
    interrupt_env_lines,
    normalize_client_env,
)
from app.core import interrupt_attachments as _interrupt_attachments
from app.services.model_switch_banner import (
    build_switch_banner as _build_switch_banner,
    classify_failure_reason as _classify_failure_reason,
)
from app.core.project_config import normalize_project_label, resolve_project, get_display_name

logger = logging.getLogger(__name__)


def _log_interrupt_first_text(session_id: str, event: dict, started: float) -> None:
    elapsed = time.monotonic() - started
    try:
        applied_at = datetime.fromisoformat(event.get("applied_at") or "")
        if applied_at.tzinfo is not None:
            elapsed = (datetime.now(timezone.utc) - applied_at).total_seconds()
    except ValueError:
        pass
    logger.info(
        "interrupt_first_text_ms session=%s message_id=%s ms=%d",
        session_id[:8], event.get("message_id", ""), max(0, int(elapsed * 1000)),
    )


async def _interrupt_first_text_stream(
    events: AsyncGenerator[dict, None], session_id: str, applied_events: Iterable[dict] = (),
) -> AsyncGenerator[dict, None]:
    """Give the caller a public ACK before advancing a tool-first provider stream."""
    pending = [(event, time.monotonic()) for event in applied_events]
    async with aclosing(events):
        async for event in events:
            kind = event.get("type")
            if kind == "interrupt_applied" and not event.get("relay_wait"):
                pending.append((event, time.monotonic()))
            elif pending and (
                kind == "tool_use" or (kind == "delta" and str(event.get("content") or "").strip())
            ):
                for applied, started in pending:
                    _log_interrupt_first_text(session_id, applied, started)
                if kind == "tool_use":
                    summary = _interrupt_lifecycle.build_summary(pending[-1][0].get("content"))[:40]
                    ack = _interrupt_lifecycle.INTERRUPT_SERVER_ACK_PREFIX
                    if summary:
                        ack = f"{ack} — {summary}"
                    yield {"type": "interrupt_server_ack", "content": ack}
                pending.clear()
            yield event


def _interrupt_ack_delta(event: dict, response: str) -> str:
    prefix = "\n\n" if response.strip() else ""
    return f"{prefix}{event['content']}\n\n"


def _interrupt_ack_sse(delta: str) -> str:
    return f"data: {json.dumps({'type': 'delta', 'content': delta}, ensure_ascii=False)}\n\n"


async def _has_public_final_answer(conn: Any, session_id: Any, execution_id: Any) -> bool:
    if not execution_id:
        return False
    try:
        async with conn.transaction():
            return bool(await conn.fetchval(
                """SELECT EXISTS (
                    SELECT 1 FROM chat_messages
                     WHERE session_id = $1 AND execution_id = $2::uuid
                       AND role = 'assistant' AND is_hidden = false AND deleted_at IS NULL
                       AND length(translate(content, E' \\t\\n\\r\\f' || chr(11), '')) > 0
                )""", session_id, uuid.UUID(str(execution_id)),
            ))
    except Exception as exc:
        logger.warning("interrupt_public_answer_check_failed session=%s execution=%s error=%s", session_id, execution_id, str(exc)[:160])
        return False


def _remember_interrupt_reply_boundaries(
    state: dict, events: list[dict], before: str, *, replacement: Optional[str] = None,
) -> None:
    boundaries = state.setdefault("interrupt_reply_boundaries", {})
    for event in events:
        if event.get("state") == "APPLIED" and event.get("applied_at"):
            key = str(event["message_id"])
            boundary = (event["applied_at"], before, replacement)
            if replacement is not None:
                boundaries[key] = boundary
            else:
                boundaries.setdefault(key, boundary)


def _has_interrupt_reply_body(answer: str, before: str, replacement: Optional[str], server_replies: set) -> bool:
    before = _clean_assistant_final_content(before)
    if answer.startswith(before):
        reply = answer[len(before):]
    elif (
        replacement
        and answer.startswith(_clean_assistant_final_content(replacement))
        and not before.startswith(answer)
    ):
        # Replacement callers supply the text that superseded the previous bubble.
        reply = _clean_assistant_final_content(replacement)
    else:
        return False
    reply = "\n".join(
        line for line in reply.splitlines()
        if line.strip() not in server_replies
        and line.strip() != _interrupt_lifecycle.INTERRUPT_APPEND_HEADING
        and not line.lstrip().startswith((_interrupt_lifecycle.INTERRUPT_SERVER_ACK_PREFIX, "⏳"))
    ).strip()
    paragraphs = re.split(r"\n(?:[ \t]*\n)+", reply)
    for index, paragraph in enumerate(paragraphs):
        if re.match(r"^[ \t>*_#]*추가 지시 반영[ \t*_]*:", paragraph):
            del paragraphs[index]
            break
    body = "\n\n".join(paragraphs)
    return any(char.isalnum() for char in body) and not _is_progress_or_interrupt_only(body)


async def _complete_applied_interrupts(
    conn: Any, session_id: Any, execution_id: Any, state: dict, owner_epoch: int, produced_content: str,
) -> None:
    async with conn.transaction():
        rows = await conn.fetch(
            """-- followup:completion
            SELECT s.message_id, s.session_id, s.applied_at, s.public_reply,
                   s.followup_attempts, s.followup_status, m.content, a.content AS answer
            FROM chat_interrupt_states s
            JOIN chat_messages m ON m.id = s.message_id
            JOIN chat_turn_executions te ON te.id = s.applied_execution_id
            LEFT JOIN chat_messages a ON a.id = te.assistant_message_id
               AND a.session_id = s.session_id AND a.execution_id = te.id
               AND a.role = 'assistant' AND a.is_hidden = false AND a.deleted_at IS NULL
               AND COALESCE(a.intent, '') NOT IN ('interruption_notice', 'interrupted_partial', 'streaming_placeholder')
            WHERE s.session_id = $1 AND s.applied_execution_id = $2::uuid
              AND s.state IN ('APPLIED', 'WORKING')
              AND COALESCE(s.followup_status, '') <> 'FAILED'
            FOR UPDATE OF s""", session_id, execution_id,
        )
        if not rows:
            return
        # The reply boundary belongs to the producer that actually injected the prompt.
        same_producer = str(state.get("execution_id")) == str(execution_id) and state.get("owner_epoch") == owner_epoch
        boundaries = state.get("interrupt_reply_boundaries", {}) if same_producer else {}
        initial_ids = state.get("initial_interrupt_ids", ()) if same_producer else ()
        server_replies = {row["public_reply"] for row in rows if row["public_reply"]}
        server_replies.update((
            _interrupt_lifecycle.INTERRUPT_RELAY_WAIT_NOTICE,
            "추가 지시를 받았습니다. 지금 작업을 마치는 대로 반영합니다.",
        ))
        answer = _clean_assistant_final_content(rows[0]["answer"] or "")
        produced = _clean_assistant_final_content(produced_content)
        done_ids = []
        for row in rows:
            mid = str(row["message_id"])
            boundary = boundaries.get(mid)
            if mid in initial_ids:
                boundary = (_interrupt_lifecycle.to_kst_iso(row["applied_at"]), "", None)
            if (answer and boundary and boundary[0] == _interrupt_lifecycle.to_kst_iso(row["applied_at"])
                    and _has_interrupt_reply_body(produced, boundary[1], boundary[2], server_replies)
                    and _has_interrupt_reply_body(answer, boundary[1], boundary[2], server_replies)):
                done_ids.append(row["message_id"])
            elif row["followup_attempts"] >= 1:
                await _fail_instruction_followups(conn, [row["message_id"]])
            else:
                await _schedule_instruction_followup(conn, row)
        if done_ids:
            await _interrupt_lifecycle.promote_applied_messages_completed(
                conn, session_id, str(execution_id), include_legacy=False, message_ids=done_ids,
            )
            await _interrupt_lifecycle.mark_done(
                conn, session_id, str(execution_id), include_legacy=False, message_ids=done_ids,
            )


from app.services import model_roles as _mr  # noqa: E402

_AUTO_ROUTED_DB_DEFAULT_MODELS = _mr.live_set("auto_routed_db_default_models")
_AUTO_ROUTED_RESUME_SKIP_MODELS = _mr.live_set("auto_routed_resume_skip_models")

# Blue/Green API processes share the same DB.  A process-local task map cannot
# prevent the other slot from reclaiming or finalising the same execution, so
# every mutable execution is fenced by a renewable DB lease and epoch.
# Slot identity is stable across an in-process module reload, which lets the
# first lease-aware rollout adopt streams already running on that slot. Epoch
# fencing still distinguishes successive claims/restarts on the same slot.
_EXECUTION_OWNER_INSTANCE = os.getenv(
    "AADS_CONTAINER_NAME",
    os.getenv("HOSTNAME", "aads"),
).strip() or "aads"
_EXECUTION_LEASE_SECONDS = max(20, int(os.getenv("AADS_EXECUTION_LEASE_SECONDS", "45")))
_EXECUTION_HEARTBEAT_SECONDS = max(2, int(os.getenv("AADS_EXECUTION_HEARTBEAT_SECONDS", "5")))
_EXECUTION_RESUME_MAX_ATTEMPTS = max(1, int(os.getenv("AADS_EXECUTION_RESUME_MAX_ATTEMPTS", "5")))
# 한 실행에 소유권을 몇 번까지 줄지. retry_count 는 재개 경로에서 오르지 않아
# 위 가드가 발동하지 않는다 — 2026-09-16 실측 owner_epoch 524 대 retry_count 1.
# 정상 운영은 한 자릿수이고, 배포 전환이 겹쳐도 수십을 넘지 않는다.
_EXECUTION_MAX_OWNER_EPOCH = max(10, int(os.getenv("AADS_EXECUTION_MAX_OWNER_EPOCH", "50")))
# 시작 후 이 시간이 지난 실행에는 소유권을 주지 않는다. app/main.py 의 수거기와
# 같은 값을 쓴다 — 한쪽만 바꾸면 수거되기 전에 되살아나는 창이 생긴다.
#
# 6시간인 이유 — 2026-09-17 실측. 최근 30일 완료된 턴 4,284건의 지속시간은
# p99 77.4분, 최대 289.5분(4시간 50분)이었다. 2시간으로 잡으면 정상 종료된
# 긴 턴 8건의 재개를 막았을 것이다. 관측된 최대값 위에 여유를 둔다.
_EXECUTION_MAX_AGE_HOURS = max(1, int(os.getenv("AADS_EXECUTION_MAX_AGE_HOURS", "6")))
_RESUME_INCOMPLETE_STREAM_MAX_RETRIES = max(
    0, int(os.getenv("AADS_RESUME_INCOMPLETE_STREAM_MAX_RETRIES", "2"))
)
# P0-FIX: 180s는 도구 다수 호출(30~110회) 재개 시 thinking 단계에서 오탐 fence-out을 유발했다.
# baseline이 attempt별로 리셋되므로 300s 무출력만 진짜 stuck으로 판정한다.
_RESUME_LEASE_IDLE_TIMEOUT = max(60, int(os.getenv("AADS_RESUME_LEASE_IDLE_TIMEOUT", "300")))
_execution_owner_epochs: Dict[str, int] = {}
_deferred_consecutive_count: Dict[str, int] = {}
_DEFERRED_MAX_CONSECUTIVE = max(3, int(os.getenv("AADS_DEFERRED_MAX_CONSECUTIVE", "5")))
_HARD_AGE_MAX_SECONDS = max(600, int(os.getenv("AADS_HARD_AGE_MAX_SECONDS", "1800")))
_HARD_AGE_PER_PROJECT: Dict[str, int] = {"GO100": 3600}
# 오래된 실행이라도 "살아서 진행 중"이면 죽이지 않는다. 이 유예 시간만큼
# 아무 진전이 없을 때만 정지 상태로 본다.
_HARD_AGE_IDLE_GRACE_SECONDS = max(60, int(os.getenv("AADS_HARD_AGE_IDLE_GRACE_SECONDS", "300")))
# 다만 무한정 두지는 않는다. 진행 중이어도 이 시간을 넘으면 종료한다.
_HARD_AGE_ABSOLUTE_MAX_SECONDS = max(
    _HARD_AGE_MAX_SECONDS,
    int(os.getenv("AADS_HARD_AGE_ABSOLUTE_MAX_SECONDS", "14400")),
)


class ResumeFencedOut(RuntimeError):
    """The resume worker no longer owns the execution and must exit quietly."""


class ResumeAttemptLimitExceeded(RuntimeError):
    """The execution has consumed its actual model-call retry budget."""


_RESUME_FAIL_SUFFIX = "⚠️ _서버 재시작 후 이어서 생성에 실패했습니다. 다시 질문해주세요._"
_RESUME_FAIL_SUFFIX_ALT = "⚠️ _서버 재시작 후 응답 생성에 실패했습니다. 다시 질문해주세요._"


_INTERRUPT_MARKER = "_(이전 응답은 중단 처리되었습니다. 최신 지시를 우선 처리합니다.)_"
# 위 문구는 새 지시가 들어와 이전 턴을 덮은 경우에만 사실이다. 재시도 한도 소진이나
# LLM 전 경로 실패로 죽은 턴에도 같은 문구가 붙어, 사용자는 "곧 처리되겠지"라고
# 읽고 기다리지만 아무 일도 일어나지 않는다. 최근 7일 기준 하드캡 75건, 재개 실패
# 49건이 이 상태였다. 사유별로 실제로 일어난 일을 적는다.
_INTERRUPT_MARKER_SUPERSEDED = _INTERRUPT_MARKER
_INTERRUPT_MARKER_EXHAUSTED = (
    "_(여기까지 생성한 뒤 중단되었습니다. 재시도 한도에 도달해 자동 재개를 멈췄습니다 — "
    "이어서 진행하려면 다시 요청해 주세요.)_"
)
_INTERRUPT_MARKER_PROVIDER = (
    "_(여기까지 생성한 뒤 중단되었습니다. 모델 응답 경로가 모두 실패해 자동 재개에 실패했습니다 — "
    "잠시 후 다시 요청해 주세요.)_"
)
_INTERRUPT_MARKER_STOPPED = "_(사용자 요청으로 중단되었습니다.)_"
_INTERRUPT_MARKER_GENERIC = (
    "_(여기까지 생성한 뒤 중단되었습니다. 이어서 진행하려면 다시 요청해 주세요.)_"
)
_STREAM_ANSWER_FAILURE_NOTICES = {
    "incomplete_stream": "응답이 중간에 끊겼습니다. 이어서 진행하려면 다시 요청해 주세요.",
    "empty_final_answer": "최종 답변을 받지 못했습니다. 다시 요청해 주세요.",
}


# 재개하지 않고 버려지는 중단(추가지시 교체 66건, 사용자 중지 28건)은 중복 실행
# 위험은 없지만 중간 상태를 남긴다. 파일은 썼는데 커밋 전, 커밋했는데 푸시 전 같은
# 상태가 조용히 남아 나중에 빌드나 배포를 막는다. 2026-09-12 에 ModelSettingsPanel
# 이 그렇게 미추적으로 남아 저장소가 하루 종일 빌드 불가였다.
_SIDE_EFFECT_TOOLS = frozenset({
    "git_remote_commit",
    "git_remote_push",
    "git_remote_create_branch",
    "git_remote_add",
    "write_remote_file",
    "patch_remote_file",
    "run_remote_command",
    "deploy_safe",
    "db_safe_write",
    "pipeline_runner_submit",
})


def _side_effect_tools_used(tools_called: Any) -> List[str]:
    """이 턴이 손을 댄 부수효과 도구 이름(중복 제거, 순서 유지)."""
    items = tools_called
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except (TypeError, ValueError):
            return []
    if not isinstance(items, list):
        return []
    seen: List[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("tool_name") or "")
        if name in _SIDE_EFFECT_TOOLS and name not in seen:
            seen.append(name)
    return seen


def _unfinished_work_notice(tools: List[str]) -> str:
    """중간 상태 경고. 무엇을 확인해야 하는지까지 적는다."""
    if not tools:
        return ""
    listed = ", ".join("`%s`" % t for t in tools[:6])
    more = " 외 %d종" % (len(tools) - 6) if len(tools) > 6 else ""
    return (
        "\n\n> ⚠️ **미완료 작업이 남아 있을 수 있습니다.**\n"
        "> 이 턴은 %s%s 를 호출한 뒤 중단되었습니다.\n"
        "> 파일 생성 후 `git add` 전, 커밋 후 푸시 전처럼 중간 상태로 남았을 수 있으니\n"
        "> `git status` 와 배포 상태를 확인해 주세요." % (listed, more)
    )


def _interrupt_marker_for(reason: str, *, is_superseded: bool = False) -> str:
    """중단 사유에 맞는 안내 문구."""
    r = str(reason or "").lower()
    if is_superseded or "superseded" in r or "newer_user" in r:
        return _INTERRUPT_MARKER_SUPERSEDED
    if "stopped by user" in r or "user_stop" in r:
        return _INTERRUPT_MARKER_STOPPED
    if r in _STREAM_ANSWER_FAILURE_NOTICES:
        return _STREAM_ANSWER_FAILURE_NOTICES[r]
    if "hard_cap" in r or "attempt" in r:
        return _INTERRUPT_MARKER_EXHAUSTED
    if "providers failed" in r or "resume_single_stream_error" in r or "all_slots_failed" in r:
        return _INTERRUPT_MARKER_PROVIDER
    return _INTERRUPT_MARKER_GENERIC


def _strip_resume_fail_markers(text: str) -> str:
    if not text:
        return text
    for marker in (_RESUME_FAIL_SUFFIX, _RESUME_FAIL_SUFFIX_ALT, _INTERRUPT_MARKER):
        text = text.replace("\n\n" + marker, "").replace(marker, "")
    return text.rstrip()


def _is_local_active_api_slot() -> bool:
    """Return whether this process is the published Blue/Green API slot."""
    expected_container = os.getenv("AADS_CONTAINER_NAME", "").strip()
    expected_port = os.getenv("AADS_PUBLIC_PORT", "").strip()
    for path, expected in (
        (os.getenv("AADS_ACTIVE_CONTAINER_FILE", "/app/.active_container"), expected_container),
        (os.getenv("AADS_ACTIVE_PORT_FILE", "/app/.active_port"), expected_port),
    ):
        if not expected:
            continue
        try:
            active = Path(path).read_text(encoding="utf-8").strip()
        except Exception:
            continue
        if active:
            return active == expected
    return True


async def _claim_execution_lease(
    conn: asyncpg.Connection,
    execution_id: uuid.UUID | str,
    *,
    status: Optional[str] = None,
    error_message: Optional[str] = None,
    allow_any_epoch: bool = False,
) -> Optional[int]:
    """Atomically acquire an expired/self-owned execution and return its fence epoch.

    epoch 상한이 여기 있는 이유 — 2026-09-16, 재개 스캐너 조회에만 상한을 걸었더니
    구멍이 남았다. 스캐너가 제외한 `interrupted` 실행을 **다른 호출자**가 2초 만에
    다시 집어가 epoch 가 계속 올랐다(419 → 420, 실측). 재개 경로가 여섯 군데라
    조회마다 막으면 반드시 하나를 빠뜨린다. 소유권을 주는 자리 한 곳에서 막는다.

    사람이 명시적으로 되살리는 경로(수동 재개)는 allow_any_epoch 로 통과시킨다.
    """
    eid = uuid.UUID(str(execution_id))
    row = await conn.fetchrow(
        """
        UPDATE chat_turn_executions
        SET owner_instance = $2,
            owner_epoch = owner_epoch + 1,
            -- 슬롯이 바뀌면 새 슬롯은 처음부터 다시 시작한다(resume 아님).
            -- 그러니 이때도 시도 시계를 다시 건다.
            attempt_started_at = NOW(),
            heartbeat_at = NOW(),
            lease_expires_at = NOW() + ($3::int * INTERVAL '1 second'),
            status = COALESCE($4, status),
            error_message = COALESCE($5, error_message),
            completed_at = CASE WHEN $4 IN ('running', 'retrying') THEN NULL ELSE completed_at END,
            updated_at = NOW()
        WHERE id = $1
          AND status IN ('running', 'retrying', 'interrupted')
          -- Manual resume can reset budgets, never resurrect a superseded turn.
          AND COALESCE(error_message, '') NOT LIKE '%superseded%'
          AND COALESCE(error_message, '') NOT LIKE '%newer_user%'
          AND COALESCE(error_message, '') NOT LIKE '%new_execution%'
          AND NOT EXISTS (
              SELECT 1 FROM chat_messages newer_user
              JOIN chat_messages execution_user
                ON execution_user.id = chat_turn_executions.user_message_id
              WHERE newer_user.session_id = chat_turn_executions.session_id
                AND newer_user.role = 'user'
                AND newer_user.deleted_at IS NULL
                AND newer_user.created_at > execution_user.created_at
                AND COALESCE(newer_user.intent, '') NOT IN (
                    'system_trigger', 'queued_interrupt', 'interrupt_completed',
                    'recovered_interrupt', 'interrupt_expired'
                )
                AND newer_user.content NOT LIKE '[시스템]%%'
                AND newer_user.content NOT LIKE '[추가 지시%%'
                AND NOT (COALESCE(newer_user.intent, '') = 'interrupt_applied'
                         AND newer_user.execution_id = chat_turn_executions.id
                         AND newer_user.content LIKE '[다른 세션의 긴급 지시 · %')
          )
          AND ($6::boolean OR COALESCE(owner_epoch, 0) < $7::int)
          -- 나이 상한. epoch 상한만으로는 **느린 루프**를 못 잡는다 —
          -- 2026-09-17 실측: 며칠을 버틴 실행들의 epoch 는 12~17 이었고,
          -- 그중 하나는 13시간 42분 휴면 뒤 되살아났다. 재개는 시작 후 몇 분
          -- 안에 의미가 있지 이틀 뒤에 되살릴 이유가 없다.
          AND ($6::boolean OR started_at > NOW() - ($8::int * INTERVAL '1 hour'))
          AND (
              owner_instance IS NULL
              OR lease_expires_at IS NULL
              OR lease_expires_at <= NOW()
          )
        RETURNING owner_epoch
        """,
        eid,
        _EXECUTION_OWNER_INSTANCE,
        _EXECUTION_LEASE_SECONDS,
        status,
        error_message,
        bool(allow_any_epoch),
        _EXECUTION_MAX_OWNER_EPOCH,
        _EXECUTION_MAX_AGE_HOURS,
    )
    if not row:
        return None
    epoch = int(row["owner_epoch"])
    _execution_owner_epochs[str(eid)] = epoch
    return epoch


async def _heartbeat_execution_lease(
    conn: asyncpg.Connection,
    execution_id: uuid.UUID | str,
    owner_epoch: Optional[int] = None,
) -> bool:
    """Renew only the lease held by this process and fence epoch."""
    eid = uuid.UUID(str(execution_id))
    epoch = owner_epoch or _execution_owner_epochs.get(str(eid))
    result = await conn.execute(
        """
        UPDATE chat_turn_executions
        SET heartbeat_at = NOW(),
            lease_expires_at = NOW() + ($3::int * INTERVAL '1 second'),
            updated_at = NOW()
        WHERE id = $1
          AND owner_instance = $2
          AND ($4::bigint IS NULL OR owner_epoch = $4)
          AND status IN ('running', 'retrying')
          AND completed_at IS NULL
        """,
        eid,
        _EXECUTION_OWNER_INSTANCE,
        _EXECUTION_LEASE_SECONDS,
        epoch,
    )
    return result != "UPDATE 0"


async def _owns_execution_before_model_start(
    execution_id: Optional[str], owner_epoch: Optional[int],
    state: Optional[Dict[str, Any]] = None,
) -> bool:
    """Check the execution fence immediately before starting another model call."""
    if not execution_id:
        return True
    try:
        async with get_pool().acquire() as conn:
            row = await conn.fetchrow(
                "SELECT owner_instance, owner_epoch, status, completed_at "
                "FROM chat_turn_executions WHERE id = $1", uuid.UUID(str(execution_id)),
            )
    except Exception as exc:
        logger.warning("execution_model_ownership_check_failed execution=%s error=%s", str(execution_id)[:8], exc)
        return True
    if row is None:
        logger.warning("execution_model_ownership_check_inconclusive execution=%s reason=missing_row", str(execution_id)[:8])
        return True
    owner = row.get("owner_instance")
    epoch = row.get("owner_epoch")
    status = row.get("status")
    fenced = bool(
        (owner and owner != _EXECUTION_OWNER_INSTANCE)
        or (owner_epoch is not None and epoch is not None and epoch != owner_epoch)
        or row.get("completed_at") is not None
        or (status and status not in ("running", "retrying"))
    )
    if fenced:
        logger.warning("execution_model_start_fenced execution=%s epoch=%s", str(execution_id)[:8], owner_epoch)
        _model_start_fenced_context.set(True)
        if state is not None:
            state["_model_start_fenced"] = True
        return False
    if not owner or not status or epoch is None or "completed_at" not in row:
        logger.warning("execution_model_ownership_check_inconclusive execution=%s reason=missing_fields", str(execution_id)[:8])
    return True


async def _archive_competing_stream_placeholder(
    conn: asyncpg.Connection,
    session_id: uuid.UUID | str,
    execution_id: uuid.UUID | str,
) -> None:
    """Remove the session-wide placeholder conflict after the lease is acquired."""
    placeholders = await conn.fetch(
        """
        SELECT id, content FROM chat_messages
        WHERE session_id = $1
          AND intent = 'streaming_placeholder'
          AND execution_id IS DISTINCT FROM $2
        """,
        uuid.UUID(str(session_id)),
        uuid.UUID(str(execution_id)),
    )
    for placeholder in placeholders:
        partial = _strip_streaming_progress_markers(placeholder["content"] or "")
        await conn.execute(
            """
            UPDATE chat_messages
            SET content = $2, intent = '_archived_partial',
                model_used = 'interrupted', is_hidden = $3, edited_at = NOW()
            WHERE id = $1 AND intent = 'streaming_placeholder'
            """,
            placeholder["id"], partial or placeholder["content"], not bool(partial),
        )

_MODEL_TIMEOUT_OVERRIDES = _mr.live_value_map("chat_model_timeout_overrides")

_INTERRUPT_REASON_CATEGORIES = {
    "relay_503": ("codex_relay_busy", "relay_semaphore_timeout"),
    "relay_4xx": ("codex relay 400", "messages_text required"),
    "watchdog_timeout": (
        "stale_execution",
        "active_stream_hard_timeout",
        "stale_retrying_cleanup_after",
        "stream_stall_timeout",
    ),
    "user_action": ("stopped by user", "user_action"),
    "superseded": ("superseded", "newer"),
    "auto_recovery": ("recovery_auto_retry", "auto-settled"),
    "final_save_missing": ("final_save_missing",),
    "stale_empty": ("stale empty execution",),
    "resume_no_response": ("resume_no_meaningful_response",),
    "incomplete_stream": ("incomplete_stream",),
    "empty_final_answer": ("empty_final_answer",),
    "producer_incomplete": (
        "background_producer_incomplete_exit",
        "missing_done_event",
    ),
    "completion_guard": (
        "completion_guard_incomplete",
        "incomplete_progress_tail",
    ),
    "completion_contract": (
        "todo_completion_gate_missing",
        # 2026-09-23. completion_contract_unresolved:* 가 토큰에 없어 unknown 으로
        # 떨어졌다(72시간 3건). 같은 계약 게이트이므로 같은 범주에 둔다.
        "completion_contract_unresolved",
    ),
    # 아래 둘은 2026-09-23 신설. 09-22 보고양식 작업 뒤에 생긴 중단 경로가
    # 토큰 맵에 없어 72시간 unknown 27건 중 21건이 미분류로 떨어졌다.
    # 분류기가 퇴행한 것이 아니라 새 사유가 들어온 것이다 — 새 중단 사유를
    # 만들 때는 여기에 토큰을 같이 넣어라. 넣지 않으면 그 사유는 통째로
    # unknown 이 되고, 무엇을 고쳐야 하는지 고르는 일이 추측이 된다.
    "output_validator_failed": (
        "output_validator_autonomous_failed",
        "output_validator_retry_failed",
    ),
    "first_response_timeout": ("llm_first_response_timeout_after",),
    "client_disconnect": (
        "client_gone=true",
        "client disconnected",
        "client_disconnect",
    ),
    "process_interrupt": ("resume_claimed_by", "CancelledError"),
    "resume_cancelled": (
        "resume_task_cancelled",
        "asyncio.exceptions.cancellederror",
    ),
    "resume_exhausted": (
        "resume_attempt_fence_or_limit_rejected",
        "resume_retry_limit_exhausted",
        "execution_resume_attempt_limit_exceeded",
        "stale_retrying_hard_cap",
    ),
    "connection_error": (
        "connection closed",
        "connection reset",
        "connectionreset",
        "peer closed connection",
        "incomplete chunked read",
        "complete message body",
        "remote protocol error",
        "server disconnected",
        "illegal chunk header",
    ),
    "llm_provider_error": (
        "all llm providers failed",
        "litellm",
        "codex_empty_result",
        "codex_auth_failed",
        "session limit",
        "본인 계정 키가 등록",
    ),
    "progress_only": ("progress_only_no_retry",),
    "resume_error": ("resume_single_stream_error:",),
}


def _classify_interruption_reason(reason: str, fallback: str = "unknown") -> str:
    """Return a stable category for interruption analytics."""
    normalized = str(reason or "").lower()
    if "oauth_slot_busy" in normalized or "terminal_provider:" in normalized:
        return "llm_provider_error"
    for category, tokens in _INTERRUPT_REASON_CATEGORIES.items():
        if any(str(token).lower() in normalized for token in tokens):
            return category
    return fallback or "unknown"

# P2-2: 분기 모드에서 AI 응답에 branch_id를 자동 부여하기 위한 ContextVar
from contextvars import ContextVar as _ContextVar  # noqa: E402
_current_branch_id: _ContextVar[Optional[str]] = _ContextVar("_current_branch_id", default=None)
_current_execution_id: _ContextVar[Optional[str]] = _ContextVar("_current_execution_id", default=None)
_model_start_fenced_context: _ContextVar[bool] = _ContextVar("_model_start_fenced_context", default=False)
_current_execution_owner_epoch: _ContextVar[Optional[int]] = _ContextVar(
    "_current_execution_owner_epoch", default=None,
)
_current_stream_event_id: _ContextVar[Optional[str]] = _ContextVar(
    "_current_stream_event_id", default=None,
)
_artifact_extraction_context: _ContextVar[Optional[Dict[str, Any]]] = _ContextVar(
    "_artifact_extraction_context", default=None,
)
_current_todo_context: _ContextVar[Optional[Dict[str, Any]]] = _ContextVar(
    "_current_todo_context", default=None,
)


def _safe_reset_context_var(ctx_var: _ContextVar, token, label: str = "") -> None:
    """ContextVar.reset() 가드.

    async generator/Task 경계에서 set()과 reset()이 다른 asyncio Context에 걸쳐 실행되면
    ValueError("Token was created in a different Context")가 발생해 producer가 사망.
    SSE 스트림이 끊겨 사용자가 응답을 받지 못하는 사고가 반복되어, reset 호출을 가드한다.

    token이 None이거나 ValueError/LookupError 발생 시 경고만 남기고 계속 진행.
    """
    if token is None:
        return
    try:
        ctx_var.reset(token)
    except (ValueError, LookupError) as _e:
        try:
            _var_name = ctx_var.name  # type: ignore[attr-defined]
        except AttributeError:
            _var_name = "<unknown>"
        logger.warning(
            f"ctx_reset_skipped name={_var_name} label={label} err={type(_e).__name__}"
        )


_AUTO_RESUME_INTERRUPTED_REASON_PREFIXES = (
    "Codex Relay 503:",
    "All LLM providers failed",
    "output_validator_autonomous_failed:",
    "output_validator_retry_failed:",
    "output_validator_retry_empty",
    "completion_contract_unresolved:",
    "todo_completion_gate_missing",
    "retroactive_final_report_missing_after_audit",
    "background_producer_incomplete_exit",
    "resume_single_stream_error: Codex Relay 503",
    "resume_single_stream_error: all_slots_failed",
    "resume_single_stream_error: resume_no_meaningful_response",
    "resume_task_cancelled",
    "recovery_auto_retry_scheduled",
    "interrupted_auto_retry_scheduled:",
)

_AUTO_RESUME_PROCESS_INTERRUPTION_PREFIXES = (
    "active_stream_hard_timeout",
    "llm_first_response_timeout",
    # P0: LLM/도구가 첫 응답 이후 장시간 무이벤트로 멈춘 경우도 자동 재개 대상.
    # 이 접두사가 없으면 heartbeat idle ceiling으로 끊긴 턴이 "응답이 중단됨"에서
    # 종료되어 사용자가 직접 재질문해야 한다.
    "heartbeat_idle_ceiling",
    # startup/watchdog가 프로세스 재시작·고아 실행을 강제 종료한 경우도 재개 대상.
    "force_interrupted_stale_",
    "api_shutdown_before_process_stop",
    "api_shutdown",
    "server_shutdown",
    "deploy_shutdown",
)


def _require_tenant_uuid(tenant_id: Optional[str], operation: str) -> uuid.UUID:
    if not tenant_id:
        raise ValueError(f"tenant_scope_required:{operation}")
    return uuid.UUID(str(tenant_id))


def _should_auto_resume_interrupted_reason(reason: str) -> bool:
    normalized = (reason or "").strip()
    if not normalized:
        return False
    if "oauth_slot_busy" in normalized or "terminal_provider:" in normalized:
        return False
    blocked_tokens = (
        "CancelledError",
        "user_action",
        "superseded",
        "newer_user",
        "new_execution",
        "resume_claimed_by:",
        "assistant message already terminal",
        "stale_superseded_by_newer_user_message",
    )
    # CancelledError 는 취소의 '수단'이지 이유가 아니다. 시스템이 스스로 건
    # 타임아웃도 프로듀서를 cancel 해서 끝내므로 같은 토큰이 붙는다. 실제 사유는
    # 그 뒤에 있다:
    #   background_producer_incomplete_exit:CancelledError:mark_interrupted:
    #   llm_first_response_timeout_after_31s:heartbeat ...
    # 이 문자열은 아래 prefix 목록과 producer_incomplete 분류 양쪽에서 재개
    # 대상인데, 앞의 blocked_tokens 한 줄에 걸려 전부 거부됐다. 그래서 버블이
    # "생성 중"에서 멈춘 채 영영 재개되지 않았다. 2026-09-13 21~22시 실측:
    # 7건이 이 경로로 방치됐고, 직전 3일간은 1건뿐이었다.
    #
    # 시스템이 건 타임아웃임이 문자열에 분명히 남아 있으면 CancelledError 는
    # 거부 사유에서 뺀다. supersede/newer_user 는 그대로 막는다 — 더 새 지시가
    # 들어온 턴은 타임아웃이든 아니든 재개하면 안 된다.
    _system_timeout_markers = (
        "llm_first_response_timeout",
        "active_stream_hard_timeout",
        "heartbeat_idle_ceiling",
    )
    if any(marker in normalized for marker in _system_timeout_markers):
        blocked_tokens = tuple(t for t in blocked_tokens if t != "CancelledError")
    if any(token in normalized for token in blocked_tokens):
        return False
    if "auto-settled by stale execution watchdog" in normalized:
        return True
    if _classify_interruption_reason(normalized) in {
        "relay_503",
        "producer_incomplete",
        "final_save_missing",
        "completion_guard",
        "completion_contract",
        "watchdog_timeout",
        "process_interrupt",
        "resume_cancelled",
        "resume_no_response",
        "connection_error",
    }:
        return True
    return normalized.startswith(
        _AUTO_RESUME_INTERRUPTED_REASON_PREFIXES
        + _AUTO_RESUME_PROCESS_INTERRUPTION_PREFIXES
    )


def _is_process_interruption_reason(reason: str) -> bool:
    return (reason or "").strip().startswith(_AUTO_RESUME_PROCESS_INTERRUPTION_PREFIXES)


# AADS-191 Phase1: Redis Stream 토큰 버퍼링 (서버 재시작 시 스트리밍 복구)
from app.services import redis_stream as _redis_stream  # noqa: E402


# ── SSE heartbeat wrapper ─────────────────────────────────────────
import asyncio as _heartbeat_asyncio  # noqa: E402


async def with_heartbeat(
    gen: AsyncGenerator[str, None],
    interval: float = 3.0,
) -> AsyncGenerator[str, None]:
    """Wrap an SSE async generator to interleave heartbeat events.

    If the inner generator hasn't yielded anything for *interval* seconds,
    a lightweight ``{"type": "heartbeat"}`` SSE line is emitted so that
    Cloudflare(100s)/Nginx/frontend can keep the connection alive.

    interval=3s → Cloudflare 100s 유휴 타임아웃 대비 충분한 여유 (P0-FIX: 5s→3s).
    """
    _hb_pad = ":" + " " * 256 + "\n"
    HEARTBEAT = f'data: {json.dumps({"type": "heartbeat"})}\n{_hb_pad}\n'
    ait = gen.__aiter__()
    pending: _heartbeat_asyncio.Task | None = None
    started_at = _bg_time.monotonic()
    content_seen = False
    progress_30_sent = False
    progress_60_sent = False
    while True:
        if pending is None:
            pending = _heartbeat_asyncio.ensure_future(ait.__anext__())
        try:
            chunk = await _heartbeat_asyncio.wait_for(
                _heartbeat_asyncio.shield(pending), timeout=interval,
            )
            pending = None  # consumed — get next on next iteration
            if '"type": "delta"' in chunk and re.search(r'"content"\s*:\s*"(?!")', chunk):
                content_seen = True
            yield chunk
        except _heartbeat_asyncio.TimeoutError:
            elapsed = _bg_time.monotonic() - started_at
            if not content_seen and elapsed >= 30 and not progress_30_sent:
                progress_30_sent = True
                yield f'data: {json.dumps({"type": "progress", "message": "AI가 분석 중입니다..."}, ensure_ascii=False)}\n\n'
            elif not content_seen and elapsed >= 60 and not progress_60_sent:
                progress_60_sent = True
                yield f'data: {json.dumps({"type": "progress", "message": "복잡한 작업을 처리 중입니다. 최대 15분 소요될 수 있습니다."}, ensure_ascii=False)}\n\n'
            yield HEARTBEAT  # pending is still running, will retry
        except StopAsyncIteration:
            break
        except Exception as exc:
            logger.warning(f"with_heartbeat inner generator error: {type(exc).__name__}: {exc}", exc_info=True)
            # 에러도 SSE로 전달 후 종료 (조용히 삼키지 않음)
            yield f'data: {json.dumps({"type": "error", "content": f"Stream error: {type(exc).__name__}", "recoverable": True})}\n\n'
            break

# ── Background completion wrapper (Queue 기반) ────────────────────
# 클라이언트 SSE 연결이 끊겨도 LLM 생성을 백그라운드에서 완료하여 DB에 저장.
# 핵심: 생성 태스크(producer)와 SSE 전송(consumer)을 asyncio.Queue로 분리.
# 클라이언트 disconnect → consumer만 중단, producer는 독립적으로 계속 실행.
import sys as _sys  # noqa: E402
_active_bg_tasks: Dict[str, _heartbeat_asyncio.Task] = getattr(
    _sys.modules.get(__name__), '_active_bg_tasks', None
) or {}
# 스트리밍 중간 상태 추적: session_id → {content, tool_count, last_tool, updated_at}
_streaming_state: Dict[str, Dict[str, Any]] = getattr(
    _sys.modules.get(__name__), '_streaming_state', None
) or {}
_stale_cleanup_task: _heartbeat_asyncio.Task | None = getattr(
    _sys.modules.get(__name__), "_stale_cleanup_task", None
) or None

# just_completed ack 추적: session_id → {token, count, first_seen}
_completion_ack_state: Dict[str, Dict[str, Any]] = getattr(
    _sys.modules.get(__name__), '_completion_ack_state', None
) or {}
_JUST_COMPLETED_GRACE_SECS = int(os.getenv("AADS_JUST_COMPLETED_GRACE_SECONDS", "60"))
_COMPLETION_ACK_MAX_ENTRIES = 500
_COMPLETION_ACK_MAX_DELIVERIES = 1
_STREAM_STATUS_LABELS = {
    "generating": "생성중",
    "tool_running": "도구실행중",
    "recovering": "복구중",
    "finalizing": "최종저장중",
    "completed": "완료",
    "needs_continuation": "이어쓰기필요",
}

# 클라이언트 이탈 후 자동 종료 시간 (초): stale watchdog(최대 45분+20분)보다 먼저
# 정상 장시간 응답을 중단하지 않도록 기본 65분으로 둔다.
_BG_AUTO_CANCEL_SEC = int(os.getenv("BG_AUTO_CANCEL_SEC", "3900"))
# 30초는 opus-5 콜드 스타트에 짧다. 컨테이너 교체·릴레이 재시작으로 CLI 대화가
# 사라지면 모든 턴이 resume 없이 전체 프롬프트(실측 39,572자)를 다시 보내고,
# 첫 토큰까지 40초 넘게 걸린다. 2026-09-13 실측 7건이 전부 31~32초에서 잘렸고
# CLI 는 그때까지 살아서 응답을 만들고 있었다. 살아 있는 스트림을 죽이는 쪽이
# 방치보다 나쁘다 — 하드 타임아웃과 watchdog 이 뒤를 받치므로 여유를 준다.
# 첫 토큰까지 기다리는 기본 시간.
#
# 2026-09-14 — 90초에서 180초로 올린다. 90초는 "모델이 답을 만드는 시간"만
# 본 값인데, 실제로는 그 앞에 **고정 비용**이 있다. 채팅 한 턴은 CLI 를 새로
# 띄우고(cli=new) MCP 서버 35개를 로드한 뒤에야 첫 토큰이 나온다.
#
# 실측(같은 날, 같은 릴레이):
#   작은 프롬프트 직접 호출   첫 바이트 9.7초, 완결 13.9초   ← 릴레이는 정상
#   채팅 한 턴(프롬프트 49,893자, MCP 템플릿)  112초에 토큰 0개로 중단
#
# 이 고정 비용은 컨텍스트 크기와 무관하다. 그래서 아래 `_effective_first_
# response_timeout()` 의 컨텍스트 비례분만으로는 못 덮는다.
#
# 같은 날 컨텍스트 상한(a97e0c37)을 넣어 히스토리를 74,304→32,377 토큰으로
# 줄였는데, 비례분이 함께 줄어 타임아웃이 142초에서 112초로 **짧아졌다**.
# 전에는 겨우 통과하던 턴들이 그 뒤로 중단됐다. 컨텍스트를 줄인 것이 응답을
# 죽인 셈이다 — 기본값이 고정 비용을 안 세고 있었기 때문이다.
_FIRST_RESPONSE_TIMEOUT_SEC = float(os.getenv("AADS_STREAM_FIRST_RESPONSE_TIMEOUT_SEC", "180"))
_COMPLETION_AUTO_CONTINUE_MAX = int(os.getenv("AADS_COMPLETION_AUTO_CONTINUE_MAX", "3"))
_FINALIZE_DB_RETRY_DELAYS = (0.5, 1.0, 2.0)
_COOLDOWN_SECS_DEFAULT = 300
# model_used 가 비어 있다고 해서 복구 메시지인 것은 아니다. 최근 7일 assistant
# 메시지의 37%가 NULL 이었고, 이들이 병합 후보가 되면서 서로 다른 답변 64건이
# 컨텍스트에서 사라졌다(2026-09-12 실측). NULL 은 여기서 제외한다.
_RECOVERY_DEDUPE_MODEL_USED = {"recovered", "recovered_from_redis", "stopped"}


def stream_status_payload(
    status: str,
    *,
    auto_resume_seconds: Optional[int] = None,
) -> Dict[str, Any]:
    """Return the canonical chat stream status fields for API/UI consumers."""
    normalized = status if status in _STREAM_STATUS_LABELS else "completed"
    payload: Dict[str, Any] = {
        "stream_status": normalized,
        "stream_status_label": _STREAM_STATUS_LABELS[normalized],
    }
    if auto_resume_seconds is not None:
        payload["auto_resume_seconds"] = max(0, int(auto_resume_seconds))
    return payload


def _looks_like_runner_notification(content: str) -> bool:
    text = str(content or "").strip()
    if not text:
        return False

    # Only hide actual runner system notifications. CEO-facing final reports often
    # mention runner ids or Pipeline Runner in the body and must remain visible.
    head = text[:240]
    runner_headers = (
        "[Pipeline Runner]",
        "[Runner]",
        "**[Pipeline Runner",
        "**[CEO 승인 요청]",
        "**[Claude Code 작업 완료]",
        "[CEO 승인 요청]",
        "[Claude Code 작업 완료]",
    )
    if any(marker in head for marker in runner_headers):
        return True

    # P0 FIX(20260910): 실제 자동 트리거 알림은 "[시스템] ..." 접두사로 삽입된다.
    # 기존 마커는 "[Pipeline Runner]" 형태만 매치해서, Runner 실패/PC Agent 끊김 알림이
    # supersede 방지 분기(_get_or_create_turn_execution)를 통과하지 못하고
    # CEO 응답을 중단시키는 새 execution을 생성했다.
    if text.startswith("[시스템]"):
        return True

    short_runner_markers = (
        "pipeline_runner_approve",
        "검수 요청",
        "검수 실패",
        "재작업 완료",
    )
    if len(text) <= 800 and any(marker in text for marker in short_runner_markers):
        return True

    return False


def _normalize_final_assistant_intent(intent: Optional[str], content: str) -> Optional[str]:
    if intent == "pipeline_runner" and not _looks_like_runner_notification(content):
        return "execute"
    return intent
# 50자는 너무 짧다. 한국어 응답은 "확인했습니다", "네, 알겠습니다" 처럼 도입부가
# 겹치는 일이 흔해, 실제로는 다른 답변이 같은 것으로 판정되었다.
_RECOVERY_PREFIX_LEN = int(os.getenv("AADS_RECOVERY_PREFIX_LEN", "300"))
# 길이가 크게 다르면 이어쓰기가 아니라 별개 답변으로 본다.
_RECOVERY_DEDUPE_MAX_LEN_RATIO = float(os.getenv("AADS_RECOVERY_DEDUPE_MAX_LEN_RATIO", "1.5"))
# 멈춘 응답으로 판단하기까지의 시간.
#
# 2026-09-14 90초에서 올렸다. 이 서버 채팅은 **2~61분** 걸린다(실측).
# 90초는 정상적으로 긴 턴을 죽인다 — 대표님 세션에서 실제로 죽었다.
#
# `.env` 에도 같은 값을 적어 두지만 **기본값 자체가 안전해야 한다.**
# 환경변수가 빠지는 순간 90초로 돌아가면 같은 사고가 재발한다.
_STALE_PLACEHOLDER_TIMEOUT_SEC_DEFAULT = 900
_STALE_CLEANUP_INTERVAL_SEC_DEFAULT = 30
_ACTIVE_STREAM_HARD_TIMEOUT_SEC_DEFAULT = 2700
# 도구가 돌고 있어도 넘길 수 없는 마지막 선 (90분).
_ACTIVE_STREAM_ABSOLUTE_CEILING_SEC_DEFAULT = 5400
# 이 시간 안에 뭔가 움직였으면 살아 있는 것으로 본다.
_STREAM_LIVENESS_IDLE_SEC = 120
_RESPONSE_MODE_QUALITY = "quality"
_RESPONSE_MODE_FAST = "fast"
_RESPONSE_MODE_PLAN = _plan_mode_guard.RESPONSE_MODE_PLAN
_VALID_RESPONSE_MODES = {_RESPONSE_MODE_QUALITY, _RESPONSE_MODE_FAST, _RESPONSE_MODE_PLAN}
_HISTORY_EXCLUDED_INTENTS = (
    "streaming_placeholder",
    "rate_limited",
    "system_trigger",
    "auto_reaction",
    "runner_response",
    "pipeline_c",
    "runner_notification",
    "runner_notification",
    "runner_notification",
    "ai_review_warning",
    "interrupted_partial",
    "interruption_notice",
    "_archived_partial",
)


def _history_exclusion_sql(alias: str = "") -> str:
    """모델 대화 이력에서 빼야 할 메시지의 SQL 조건.

    두 가지를 뺀다.

    1. 이력을 어지럽히는 intent (`_HISTORY_EXCLUDED_INTENTS`)
    2. **회수된 메시지** (`deleted_at IS NOT NULL`)

    2번이 여기 있어야 하는 이유 — 2026-09-17 확인 결과 이 조건을 쓰는 이력
    쿼리가 네 곳인데 `deleted_at` 을 거르는 곳이 하나도 없었다. 읽기 모델
    (chat_read_model.py)은 이미 걸렀으므로, 회수하면 **화면에서는 사라지고
    모델은 계속 보는** 상태가 된다. 그것은 회수가 아니다.

    조건을 이 함수 한 곳에 두는 이유도 같다. 네 곳에 흩어두면 반드시 하나를
    빠뜨린다 — 오늘 오전 추가지시 판정에서 같은 실수를 이미 했다.
    """
    prefix = f"{alias}." if alias else ""
    quoted = ", ".join(f"'{intent}'" for intent in _HISTORY_EXCLUDED_INTENTS)
    return (
        f"AND COALESCE({prefix}intent, '') NOT IN ({quoted}) "
        f"AND {prefix}deleted_at IS NULL"
    )


def _bind_current_turn_to_history(
    raw_messages: List[Dict[str, Any]],
    *,
    user_message_id: Optional[uuid.UUID | str],
    content: str,
) -> List[Dict[str, Any]]:
    """Return history with this turn's user message present exactly once at the end.

    Historical ``system_trigger`` rows are deliberately filtered so old runner noise
    cannot pollute later turns.  The current trigger is different: it is the request
    being answered.  Filtering first and only trying to replace the row meant that a
    hidden current trigger vanished entirely.  Bind by the persisted message id and
    append when the history filter removed it.
    """
    current_id = str(user_message_id) if user_message_id else None
    bound: List[Dict[str, Any]] = []
    for message in raw_messages:
        if current_id and str(message.get("id") or "") == current_id:
            continue
        bound.append(dict(message))
    current: Dict[str, Any] = {"role": "user", "content": content}
    if current_id:
        current["id"] = current_id
    bound.append(current)
    return bound


def _current_turn_binding_status(
    raw_messages: List[Dict[str, Any]],
    user_message_id: Optional[uuid.UUID | str],
) -> Dict[str, Any]:
    current_id = str(user_message_id) if user_message_id else None
    matches = [
        idx for idx, message in enumerate(raw_messages)
        if current_id and str(message.get("id") or "") == current_id
    ]
    return {
        "current_user_included": bool(matches),
        "current_user_occurrences": len(matches),
        "current_user_is_last": bool(matches and matches[-1] == len(raw_messages) - 1),
    }


def _current_turn_llm_binding_status(
    messages: List[Dict[str, Any]],
    content: str,
) -> Dict[str, Any]:
    expected = str(content or "").strip()
    matches: List[int] = []
    for idx, message in enumerate(messages):
        if message.get("role") != "user":
            continue
        message_content = message.get("content")
        if isinstance(message_content, list):
            text_parts = [
                str(part.get("text") or "")
                for part in message_content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            actual = "".join(text_parts).strip()
        else:
            actual = str(message_content or "").strip()
        if actual == expected:
            matches.append(idx)
    return {
        "current_user_in_llm": bool(matches),
        "current_user_is_last_llm": bool(matches and matches[-1] == len(messages) - 1),
    }


def _expected_execution_write_epoch(
    execution_id: uuid.UUID | str,
    explicit_epoch: Optional[int] = None,
) -> Optional[int]:
    """Resolve a write fence from task-local ownership, never the global lease cache."""
    if explicit_epoch is not None:
        return int(explicit_epoch)
    context_execution_id = _current_execution_id.get(None)
    if context_execution_id != str(execution_id):
        return None
    context_epoch = _current_execution_owner_epoch.get(None)
    return int(context_epoch) if context_epoch is not None else None


def _normalize_response_mode(response_mode: Optional[str]) -> str:
    normalized = str(response_mode or "").strip().lower() or _RESPONSE_MODE_QUALITY
    return normalized if normalized in _VALID_RESPONSE_MODES else _RESPONSE_MODE_PLAN


_DETAILED_RESPONSE_TRIGGERS = (
    "문제점",
    "개선안",
    "권장",
    "원인",
    "근거",
    "상세",
    "정밀",
    "보고",
    "검수",
    "검증",
    "조치",
    "구현",
    "배포",
    "반영",
    "운영반영",
    "커밋",
    "푸시",
    "결과",
    "완료",
    "진행상황",
    "전수",
    "최신기술",
    "기술연구",
    "연구",
    "세션",
    "채팅창",
    "끊김",
    "불편함",
    "자연스러운",
    "왜",
    "어떻게",
    "확인하고",
    "파악하고",
    "분석",
)


def _requires_quality_response_mode(user_message: str, intent: Optional[str] = None) -> bool:
    """CEO가 원인/조치/검증을 요구한 턴은 fast 설정이어도 품질 게이트를 적용한다."""
    text = (user_message or "").strip()
    normalized_intent = (intent or "").strip()
    if normalized_intent in {
        "report",
        "audit",
        "diagnosis",
        "debug",
        "error_analysis",
        "analysis",
        "complex_analysis",
        "code_modify",
        "deploy",
        "git_ops",
        "pipeline_runner",
        "cto_code_analysis",
        "cto_verify",
        "cto_impact",
        "cto_strategy",
    }:
        return True
    return any(trigger in text for trigger in _DETAILED_RESPONSE_TRIGGERS)


def _preserve_realtime_response_enabled() -> bool:
    """A안(기본 활성): 실시간 스트리밍으로 노출된 응답 원문을 후처리(완료보고서 재작성·stream_reset)로
    덮어쓰지 않고 그대로 유지·저장한다.
    롤백 시 환경변수 AADS_PRESERVE_REALTIME_RESPONSE=false 로 설정하면 기존 재작성 파이프라인으로 즉시 복원된다.
    """
    return os.getenv("AADS_PRESERVE_REALTIME_RESPONSE", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _should_bypass_validator_for_realtime(validation: Any, full_response: str) -> bool:
    """실시간 응답 유지 모드(A안)에서 구조/양식 재작성(REPORT_STRUCTURE_WEAK 등)으로 인한
    stream_reset 을 우회한다. 단, 1줄짜리 빈 약속(EMPTY_PROMISE/TOO_SHORT 등)이나 날조(FABRICATED_*)는 차단한다.
    """
    if not _preserve_realtime_response_enabled():
        return False
    text = (full_response or "").strip()
    if not text:
        return False
    vtype = str(getattr(validation, "violation_type", "") or "")
    if vtype.startswith("FABRICATED"):
        return False
    if vtype in ("EMPTY_PROMISE", "NO_TOOL_FOR_ACTION", "TOO_SHORT"):
        return False
    if vtype == "PROGRESS_ONLY_RESPONSE" and len(text) < 250:
        return False
    return True


def _should_enforce_completion_contract(response_mode: str) -> bool:
    """Fast mode must not turn a valid quick reply into a recoverable stream error.

    plan 모드는 실행을 하지 않으므로 완료 계약(실행 증거 요구)과 자동 이어가기를 적용하지 않는다.
    """
    return response_mode not in (_RESPONSE_MODE_FAST, _RESPONSE_MODE_PLAN)


def _response_mode_prompt_block(response_mode: str) -> str:
    if response_mode == _RESPONSE_MODE_PLAN:
        return (
            "\n\n[응답 모드: plan — 계획만]\n"
            "- 계획, 조회 결과, 설계, 검증 기준만 답한다. 어떤 것도 실행하지 않는다.\n"
            "- 파일/DB/설정 변경, 문서 등록, 외부 발송, 미디어 생성, 예약, 승인, "
            "Runner 제출·위임, 코드·셸 실행, git 쓰기·push, 배포는 호출하지 않는다. "
            "읽기 전용 조회 도구만 사용할 수 있고 그 외 호출은 서버가 차단한다.\n"
            "- 실행이 필요한 단계는 '실행 단계'로 적어 두고, 사용자가 상단 모드를 바꾼 뒤 "
            "진행하도록 안내한다. 승인 카드·제안 카드·후속 실행 지시를 만들지 않는다.\n"
            "- 답변은 목표, 현재 상태(조회 근거), 단계별 계획, **권장안 및 권장 사유(선정 근거·기대효과·리스크 비교)**, 위험, 검증 기준 순으로 정리한다."
        )
    if response_mode == _RESPONSE_MODE_FAST:
        return (
            "\n\n[응답 모드: fast]\n"
            "- 목표: 가능한 한 빨리 최종 응답을 완료한다.\n"
            "- 필수 실측/수정/배포 지시가 아닌 경우 외부 도구 사용을 최소화한다.\n"
            "- 불확실한 항목은 '미검증'으로 표시하고, 장시간 조사는 후속 작업으로 분리한다.\n"
            "- 후속 조치나 대안이 있을 때는 **권장안**과 **권장 사유**를 함께 명시하고, 마지막에는 커밋/푸시/배포/문서/미완료 상태를 짧게 명시한다."
        )
    return (
        "\n\n[응답 모드: quality]\n"
        "- 목표: 사용자의 원 요청을 완결성 있게 처리하고 최종 완료보고 조건을 만족한다.\n"
        "- 코드/DB/배포/운영 조치가 있으면 실제 검증 결과와 남은 미완료 항목을 반드시 분리해 보고한다.\n"
        "- 중간 보고로 끝내지 말고 가능한 확인, 조치, 검증을 이어서 수행한다."
        "\n- CEO가 문제점/개선안/연구/전수검수를 요청한 경우 3문장 안팎의 단답으로 끝내지 말고, "
        "요약, 원인/근거, 조치/개선안, **권장안 및 권장 사유(왜 이 방안이 최적인지 근거·기대효과·리스크 비교)**, 검증 기준을 자연스러운 최종 보고로 작성한다."
        "\n- 모든 보고·분석·진단·제안 응답에서는 반드시 **권장안(또는 권장 조치)**과 **권장 사유**를 빠짐없이 함께 제시한다."
        "\n- 도구 호출 예정 안내나 진행 중 문장을 최종 답변처럼 끝내지 않는다. "
        "실제 결과가 없으면 미검증/미완료와 다음 검증 경로를 명확히 분리한다."
    )


_RUNNER_FAST_PATH_POLICY = (
    "\n\n[러너 병렬/백그라운드 우선 정책]\n"
    "- 코드 수정, 파일 전수 점검, 도구 실행, 검증처럼 60초 이상 걸릴 가능성이 있거나 "
    "독립 하위 작업이 2개 이상이면 채팅 본문에서 장시간 붙잡지 말고 "
    "pipeline_runner_submit_batch를 우선 사용한다.\n"
    "- 병렬 가능한 작업은 같은 parallel_group으로 묶고, 같은 파일을 만지는 작업만 "
    "depends_on_key로 순차화한다.\n"
    "- 단순 로그/오타/1파일 점검은 XS 또는 S, 일반 기능 수정은 M, "
    "대규모 리팩터링/마이그레이션만 L/XL로 지정한다. "
    "worker_model 직접 지정은 CEO가 명시했거나 인증/호환성 우회가 필요한 경우에만 사용한다.\n"
    "- 러너로 넘긴 뒤에는 job_id, parallel_group, size, 예상 검증 항목을 짧게 보고하고 "
    "채팅 응답을 완료한다. 진행 확인은 pipeline_runner_status로 재조회한다."
)


def _runner_fast_path_prompt_block() -> str:
    return _RUNNER_FAST_PATH_POLICY


_ACTIONABLE_QUOTE_CONTEXT_MARKERS = (
    "응답이 없",
    "응답을 못",
    "답변이 없",
    "대화버블",
    "마지막 채팅창",
    "지시내용",
    "지시한 지시",
)
_ACTIONABLE_QUOTE_VERBS = (
    "조치",
    "보고",
    "확인",
    "수정",
    "적용",
    "반영",
    "비활성화",
    "활성화",
    "진행",
    "처리",
    "해줘",
    "하게",
)


def _extract_actionable_quoted_instruction(content: str) -> Optional[str]:
    """Return the CEO instruction quoted inside a complaint about a missed reply.

    CEO often reports "the last bubble says \"...do X...\" but there is no answer".
    Without this normalization the model treats the turn as a diagnosis question and
    may ignore the quoted command. The quote is only promoted when the surrounding
    text clearly says a prior reply was missed and the quoted text is imperative.
    """
    text = (content or "").strip()
    if not text or not any(marker in text for marker in _ACTIONABLE_QUOTE_CONTEXT_MARKERS):
        return None

    candidates: list[str] = []
    quoted_matches = []
    for pattern in (
        r'"([^"\n]{12,1200})"',
        r"'([^'\n]{12,1200})'",
        r"“([^”]{12,1200})”",
        r"‘([^’]{12,1200})’",
    ):
        quoted_matches.extend(re.finditer(pattern, text, flags=re.DOTALL))

    for match in sorted(quoted_matches, key=lambda item: item.start()):
        suffix = re.split(r"[.!?。\n]", text[match.end():match.end() + 30], maxsplit=1)[0]
        if re.search(
            r"(?:을|를)\s*[^.!?。\n]{0,20}?지\s*않(?:습니다|는다|도록|아야|아요|고|는)"
            r"|하지\s*(?:마|말)|금지|안\s*됩니?다|안\s*된다",
            suffix,
        ):
            continue
        candidates.append(match.group(1).strip())

    # Fallback for copied chat text pasted on its own line after the complaint.
    if not quoted_matches:
        for line in text.splitlines():
            cleaned = line.strip(" \t>\"'“”‘’")
            if 12 <= len(cleaned) <= 1200:
                candidates.append(cleaned)

    for candidate in candidates:
        normalized = re.sub(r"\s+", " ", candidate).strip()
        if not normalized:
            continue
        if any(verb in normalized for verb in _ACTIONABLE_QUOTE_VERBS):
            return normalized[:1200]
    return None


def _promote_actionable_quoted_instruction(content: str) -> str:
    quoted_instruction = _extract_actionable_quoted_instruction(content)
    if not quoted_instruction:
        return content
    if "[응답 누락 지적에서 추출한 현재 실행 지시]" in content:
        return content
    return (
        content.rstrip()
        + "\n\n[응답 누락 지적에서 추출한 현재 실행 지시]\n"
        + quoted_instruction
        + "\n\n[처리 규칙]\n"
        + "- 위 인용 지시는 설명 대상이 아니라 이번 턴에서 실제 처리해야 할 CEO 지시다.\n"
        + "- 원인 확인만으로 끝내지 말고 가능한 도구 실행/코드 조치/화면 확인까지 수행한 뒤 보고하라."
    )


def _strip_internal_continuation_context(content: str) -> str:
    """Remove LLM-only reply/continue scaffolds from persisted user text."""
    text = str(content or "").strip()
    if not text:
        return text

    reply_marker = "[CEO가 지정한 이전 AI 응답 (reply_to)]"
    ceo_marker = "[CEO 추가 지시]"
    continue_marker = "[이전 응답이 중단되었습니다."
    trailing_continue_marker = "[위 내용에 이어서 자연스럽게 계속 작성하세요. 중복 없이 이어서.]"

    for _ in range(4):
        previous = text

        if text.startswith(reply_marker) and ceo_marker in text:
            text = text.split(ceo_marker, 1)[1].strip()
        elif text.startswith(reply_marker):
            text = "이어서 진행해"
        elif reply_marker in text:
            text = text.split(reply_marker, 1)[0].strip()

        if continue_marker in text:
            text = text.split(continue_marker, 1)[0].strip()

        if trailing_continue_marker in text:
            text = text.split(trailing_continue_marker, 1)[0].strip()

        text = text.strip()
        if text == previous:
            break

    return text.strip() or "이어서 진행해"


_SENTINEL = object()  # Queue 종료 신호
_RESUME_SEMAPHORE = _heartbeat_asyncio.Semaphore(max(1, int(os.getenv("AADS_RESUME_SEMAPHORE_LIMIT", "5"))))

_HTML_EDIT_KEYWORDS = (
    "바꿔", "수정해", "변경", "추가", "빼", "키워", "줄여", "색", "로고", "버튼",
    "레이아웃", "change", "modify", "add", "remove", "bigger", "smaller",
)
_HTML_CONTEXT_MAX_LEN = 10_000
_HTML_CONTEXT_HEAD_LEN = 5_000
_HTML_CONTEXT_TAIL_LEN = 3_000
_HTML_CONTEXT_MAX_AGE = timedelta(hours=24)

import time as _bg_time  # noqa: E402


# 시스템 알림(runner_notification, ai_review_warning, pc_agent_alert 등)은
# assistant 로 저장되지만 모델이 만든 응답이 아니다. model_used 가 비어 있을 뿐인데
# 이를 "복구 메시지"로 보아 병합하면서, 서로 다른 알림 64건이 사라졌다
# (2026-09-12 실측: ai_review_warning 43, runner_notification 18, pc_agent_alert 2).
# 알림끼리는 앞부분이 같은 양식을 쓰므로 접두 비교에 특히 취약하다.
_NOTIFICATION_INTENTS = frozenset({
    "runner_notification",
    "pipeline_c",
    "ai_review_warning",
    "pc_agent_alert",
    "auto_report",
    "e2e_test",
})


def _is_notification_message(msg: Dict[str, Any]) -> bool:
    return str(msg.get("intent") or "") in _NOTIFICATION_INTENTS


def _recovery_len_close(a: str, b: str) -> bool:
    """두 응답의 길이가 배수 이내인가. 크게 다르면 재생성이 아니라 별개 답변이다."""
    la, lb = len(a), len(b)
    if la == 0 or lb == 0:
        return True
    return max(la, lb) / min(la, lb) <= _RECOVERY_DEDUPE_MAX_LEN_RATIO


def _is_recovery_extension(a: str, b: str) -> bool:
    """Return whether two recovery messages are prefix-compatible copies."""
    shorter, longer = sorted((a or "", b or ""), key=len)
    return longer.startswith(shorter) or (
        shorter[:_RECOVERY_PREFIX_LEN] == longer[:_RECOVERY_PREFIX_LEN]
    )


def _dedupe_recovery_like_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """연속 recovery 계열 assistant 메시지 중 가장 긴 1건만 남긴다."""
    if len(messages) <= 1:
        return messages

    deduped = [messages[0]]
    for cur in messages[1:]:
        prev = deduped[-1]
        if (
            cur.get("role") == "assistant"
            and prev.get("role") == "assistant"
            and not _is_notification_message(cur)
            and not _is_notification_message(prev)
            and cur.get("model_used") in _RECOVERY_DEDUPE_MODEL_USED
            and prev.get("model_used") in _RECOVERY_DEDUPE_MODEL_USED
            and _is_recovery_extension(
                cur.get("content") or "", prev.get("content") or ""
            )
            and _recovery_len_close(cur.get("content") or "", prev.get("content") or "")
        ):
            if len(cur.get("content") or "") > len(prev.get("content") or ""):
                deduped[-1] = cur
            continue
        deduped.append(cur)
    return deduped


def _is_resume_retryable(error: BaseException) -> bool:
    """resume 경로에서 재시도 가능한 일시 오류인지 판별."""
    if isinstance(error, (_heartbeat_asyncio.CancelledError, GeneratorExit, KeyboardInterrupt, SystemExit)):
        return False
    if isinstance(error, (ResumeFencedOut, ResumeAttemptLimitExceeded)):
        return False

    err_text = str(error).lower()
    if any(
        token in err_text
        for token in ("resume_stream_missing_done_event", "resume_no_meaningful_response")
    ):
        return True
    if isinstance(error, APIStatusError):
        if getattr(error, "status_code", None) in (408, 409, 429, 500, 502, 503, 504, 529):
            return True

    return (
        "ratelimit" in type(error).__name__.lower()
        or any(token in err_text for token in (
            "429", "rate", "overloaded", "529", "quota", "timeout", "502", "503", "504",
            "codex_relay_busy", "relay_semaphore_timeout",
            "connection closed", "connection reset", "connectionreset",
            "peer closed connection", "incomplete chunked read", "complete message body",
            "remote protocol error", "server disconnected", "readerror",
        ))
    )


def _cross_provider_chat_fallback_chain(base_model: Optional[str]) -> List[str]:
    """Return same-grade chat fallbacks with Claude and Codex as peer providers."""
    base = str(base_model or "").strip()
    normalized = base.lower()
    openai_raw_id = base.split(":", 1)[1].strip() if normalized.startswith("openai:") else ""
    if openai_raw_id:
        # openai: 직결은 도구 호출을 못 해 첫 시도부터 죽는다(2026-10-02 실측).
        # 같은 model_id 의 구독 CLI(codex:) 행을 1순위 재시도 후보로 둔다.
        preferred = [base, f"codex:{openai_raw_id}", *_mr.role_list("chat_chain_openai_direct_tail")]
    elif normalized.startswith(("claude-", "claude_")):
        preferred = [base, *_mr.role_list("chat_chain_claude_tail")]
    elif normalized.startswith("codex:") or normalized.startswith("gpt-"):
        preferred = [base, *_mr.role_list("chat_chain_codex_tail")]
    else:
        preferred = [base, *_mr.role_list("chat_chain_other_tail")]

    chain: List[str] = []
    seen: set[str] = set()
    for candidate in preferred:
        model = str(candidate or "").strip()
        key = model.lower()
        if not model or key in seen:
            continue
        if any(blocked in key for blocked in ("gemini", "deepseek")):
            continue
        seen.add(key)
        chain.append(model)
    return chain


async def _drop_unregistered_codex_retry_candidates(chain: List[str], base_model: Optional[str]) -> List[str]:
    """체인에 끼워 넣은 `codex:<id>` 후보 중 레지스트리에 실행 가능한 행이 없는 것을 뺀다.

    행이 없는 후보를 그대로 두면 재시도 한 번이 "registered route unavailable" 로
    소진된다. 원 모델(체인 첫 항목)은 건드리지 않는다.
    """
    from app.services.model_selector import _get_registered_model_row

    base_key = str(base_model or "").strip().lower()
    kept: List[str] = []
    for candidate in chain:
        key = str(candidate or "").strip().lower()
        if key == base_key or not key.startswith("codex:"):
            kept.append(candidate)
            continue
        try:
            row = await _get_registered_model_row(candidate.split(":", 1)[1].strip(), provider="codex")
        except Exception as exc:
            logger.warning("retry_candidate_lookup_failed model=%s error=%s", candidate, type(exc).__name__)
            row = None
        if row and row.get("is_active") is True and row.get("is_executable") is not False:
            kept.append(candidate)
        else:
            logger.info("retry_candidate_skipped_unregistered model=%s", candidate)
    return kept


_PINNED_MODEL_ATTEMPTS = 3  # 최초 호출 + 기존 같은 모델 재시도 2회


async def _pinned_same_tier_fallback_models(base: str) -> List[str]:
    from app.services.model_registry import list_registered_models
    from app.services.model_selector import (
        _canonical_codex_model_id,
        _get_registered_model_row,
        _split_provider_qualified_model,
    )

    high_peers = {
        name: ("S", "premium") if "opus" in name else ("A", "standard")
        for name in _mr.role_map("antigravity_cli_model_labels")
        if name.endswith("-high") and ("opus" in name or "sonnet" in name)
    }

    def model_tier(row: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
        tier = row.get("tier")
        group = row.get("fallback_group")
        if row.get("provider") == "antigravity":
            mapped_tier, mapped_group = high_peers.get(row.get("model_id"), (None, None))
            return tier or mapped_tier, group or mapped_group
        return tier, group

    try:
        provider, model_id = _split_provider_qualified_model(base)
        origin = await _get_registered_model_row(_canonical_codex_model_id(model_id), provider=provider)
        if not origin:
            return []
        tier, group = model_tier(origin)
        if tier not in {"S", "A", "B", "C"} or not group:
            return []
        rows = await list_registered_models()
    except Exception as exc:
        logger.warning("pinned_retry_registry_lookup_failed model=%s error=%s", base, type(exc).__name__)
        return []

    peers: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        provider = row.get("provider")
        model_id = str(row.get("model_id") or "").strip()
        if provider not in {"codex", "antigravity"} or not model_id:
            continue
        if provider == origin.get("provider") and model_id == origin.get("model_id"):
            continue
        if any(blocked in model_id.lower() for blocked in ("gemini", "deepseek")):
            continue
        if provider == "antigravity" and model_id not in high_peers:
            continue
        if (
            row.get("is_active") is not True
            or row.get("is_executable") is not True
            or row.get("is_selectable") is not True
            or row.get("verification_status") != "verified"
            or row.get("retired_at")
            or model_tier(row) != (tier, group)
        ):
            continue
        current = peers.get(provider)
        if current is None or (row.get("release_date") or "") > (current.get("release_date") or ""):
            peers[provider] = row

    return [
        f"{provider}:{peers[provider]['model_id']}"
        for provider in ("codex", "antigravity") if provider in peers
    ]


async def _turn_retry_fallback_models(contract: Any) -> List[str]:
    """재시도 예비 모델 목록. 고정 모델은 검증된 레지스트리 동급 모델만 사용한다."""
    base = str(contract.requested_model or "").strip()
    if contract.user_pinned:
        return await _pinned_same_tier_fallback_models(base)
    chain = await _drop_unregistered_codex_retry_candidates(_cross_provider_chat_fallback_chain(base), base)
    return chain[1:3]


def _first_response_timeout_for_context(context_chars: int) -> float:
    if _FIRST_RESPONSE_TIMEOUT_SEC <= 0:
        return _FIRST_RESPONSE_TIMEOUT_SEC
    # 20만 자마다 60초를 추가한다. 기존 watchdog과 시도별 제한에 같이 적용한다.
    return _FIRST_RESPONSE_TIMEOUT_SEC + min(210.0, max(0, context_chars) / 200_000.0 * 60.0)


def _pinned_first_response_timeout(context_chars: int, stall_limit: float) -> float:
    return min(
        (limit for limit in (_first_response_timeout_for_context(context_chars), stall_limit) if limit > 0),
        default=0.0,
    )


def _stream_failure_detail(event: Dict[str, Any]) -> str:
    return " ".join(
        str(event.get(key) or "") for key in ("reason", "code", "error_type", "status_code", "content")
    ).strip()


def _is_user_stream_interruption(error: object) -> bool:
    detail = str(error or "").lower()
    return any(token in detail for token in (
        "user_action", "superseded", "user_stopped", "stopped_by_user", "stopped by user",
        "stop_requested", "newer_user",
    ))


def _pinned_retry_blocked(error: object) -> bool:
    return (
        isinstance(error, (_heartbeat_asyncio.CancelledError, ResumeFencedOut, ResumeAttemptLimitExceeded))
        or _is_user_stream_interruption(error)
        or "tenant_usage_limit_exceeded" in str(error or "").lower()
    )


def _pinned_retry_allowed(
    error: object,
    attempt: int,
    total_attempts: int,
    *,
    retry_same_model: bool,
    provider_terminal: bool = False,
) -> bool:
    if attempt + 1 >= total_attempts or _pinned_retry_blocked(error):
        return False
    detail = str(error or "").lower()
    if attempt >= _PINNED_MODEL_ATTEMPTS:
        return True  # 동급 체인에 진입한 뒤에는 남은 후보를 한 번씩 시도한다.
    if getattr(error, "status_code", None) in {401, 403} or re.search(
        r"\b(?:401|403|unauthorized|forbidden|codex_auth_failed)\b", detail,
    ):
        return False
    if provider_terminal or "terminal_provider" in detail or "provider_fallback_exhausted" in detail:
        eligible = "oauth_slot_busy" not in detail
    else:
        failure_reason = _safe_fallback_reason(error)
        eligible = (
            getattr(error, "status_code", None) == 429
            or failure_reason in {"한도 초과", "빈 응답"}
            or (failure_reason == "시간 초과" and getattr(error, "phase", None) != "출력 이후 대기")
            or any(token in detail for token in ("weekly_limit", "usage_limit", "resume_no_meaningful_response"))
        )
    return eligible or (attempt + 1 < _PINNED_MODEL_ATTEMPTS and retry_same_model)


def _plan_attempt_model(
    model_override: Optional[str],
    base_model: str,
    fallback_models: List[str],
    attempt: int,
    *,
    user_pinned: bool = False,
) -> tuple[Optional[str], str, bool]:
    """시도 번호별 (call_stream 에 넘길 override, 실제 모델, 재시도가 고른 모델 여부)."""
    from app.services.turn_model_contract import is_auto_selection

    attempt_override = model_override
    fallback_index = attempt - (_PINNED_MODEL_ATTEMPTS if user_pinned else 1)
    if 0 <= fallback_index < len(fallback_models):
        attempt_override = fallback_models[fallback_index]
    is_retry_override = attempt > 0 and attempt_override != model_override
    effective = str(
        (attempt_override if not is_auto_selection(attempt_override) else "") or base_model or ""
    ).strip()
    return attempt_override, effective, is_retry_override


def _model_switch_banner(
    requested_model: object,
    actual_model: object,
    reason: Optional[str] = None,
    failed_path: Optional[List[object]] = None,
) -> str:
    """model_selector 의 직결 폴백 배너와 같은 헬퍼(model_switch_banner)로 만든다."""
    return _build_switch_banner(requested_model, actual_model, reason, failed_path=failed_path)


def _note_retry_model_switch(
    chain: List[Dict[str, Any]],
    *,
    prev_model: object,
    new_model: object,
    base_model: object,
    reason: Optional[str],
    failed_path: Optional[List[object]] = None,
    banner_reason: Optional[str] = None,
) -> str:
    """재시도가 직전 시도와 다른 모델로 나가면 fallback_chain 에 남기고, 응답 앞에 붙일 배너를 돌려준다.

    배너는 요청 모델(base)과 실제 모델이 다를 때만 있다. 요청 모델로 되돌아온 시도는 빈 문자열.
    reason 은 직전 시도의 실패 사유(chain 기록용), banner_reason 은 요청 모델이 실패한 사유(없으면 reason).
    """
    if _fallback_model_key(new_model) != _fallback_model_key(prev_model):
        chain.append({
            "from": prev_model,
            "to": new_model,
            "reason": reason or "요청 오류",
            "at": datetime.now(timezone.utc).isoformat(),
        })
    if _fallback_model_key(new_model) == _fallback_model_key(base_model):
        return ""
    return _model_switch_banner(base_model, new_model, banner_reason if banner_reason is not None else reason, failed_path)


async def _persist_retry_model_switch(
    execution_id: Optional[str],
    chain: List[Dict[str, Any]],
    actual_model: object,
) -> None:
    """전환 시점에 fallback_chain·actual_model 을 실행 행에 남긴다.

    완료 저장(`_save_and_update_session`)에서만 쓰면 전부 실패한 턴에는 전환 이력이 없다
    (2026-10-02 세션 9102c970). 같은 chain 리스트를 쓰므로 완료 저장과 모양이 같다.
    """
    if not execution_id or not chain:
        return
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                "UPDATE chat_turn_executions SET fallback_chain = $1::jsonb, "
                "actual_model = COALESCE($2, actual_model), updated_at = NOW() WHERE id = $3 "
                "AND owner_instance = $4 AND owner_epoch = $5 AND status IN ('running', 'retrying')",
                json.dumps(chain, ensure_ascii=False),
                str(actual_model) if actual_model else None,
                uuid.UUID(str(execution_id)),
                _EXECUTION_OWNER_INSTANCE,
                _expected_execution_write_epoch(execution_id),
            )
    except Exception as exc:
        logger.warning("retry_switch_record_failed execution=%s: %s", str(execution_id)[:8], type(exc).__name__)


# 값이 모델이 아니라 공급자 이름뿐인 model_used (2026-10-02 실측: codex 727건/7일)
_PROVIDER_ONLY_MODEL_LABELS = frozenset({
    "codex", "claude", "anthropic", "openai", "litellm", "gemini", "deepseek", "groq",
})
# LLM 을 거치지 않은 응답 경로의 표지 — 모델 전환이 아니다
_NON_LLM_RESPONSE_LABELS = frozenset({"semantic_cache", "discussion-orchestrator", "loop_handler"})


def _normalize_turn_model_record(
    *,
    requested_model: object,
    actual_model: object,
    fallback_info: object = None,
    existing_chain: object = None,
    model_used: object = None,
) -> Dict[str, Any]:
    """턴 최종 기록에 넣을 모델 값을 기록 시점에 정규화한다.

    requested_model 은 호출 인자 → 행 기존값, actual_model 은 호출 인자 → model_used →
    행 기존값 순으로 합친 값이어야 한다. actual_model 이 비면 SQL 이 요청 모델로 채우므로
    전환 판정도, model_used 보정도 하지 않는다(요청 모델을 실제 모델처럼 쓰지 않는다).

    반환
      actual_to_store  — 모델이면 정규화 슬러그, 상태값(model=None)이면 원문 그대로
      raw_actual_model — 원문 (슬러그와 다를 때만, 아니면 None)
      fallback_chain   — fallback_chain 에 쓸 값. 기존 기록이 있으면 None(건드리지 않음)
      model_used       — 공급자 이름뿐이던 값을 실제 모델 슬러그로 채운 값
    """
    from app.services.llm_metric_normalization import classify_fallback_chain, normalize_model_dimension

    actual_raw = str(actual_model or "").strip()
    req_dim = normalize_model_dimension(requested_model)
    act_dim = normalize_model_dimension(actual_raw)

    actual_to_store: Optional[str] = act_dim["model"] if act_dim["model"] else (actual_raw or None)
    raw_actual = actual_raw if act_dim["model"] and actual_raw != act_dim["model"] else None
    # 공급자 이름뿐인 값("codex")은 모델이 아니므로 actual 로 취급하지 않는다.
    if act_dim["model"] in _PROVIDER_ONLY_MODEL_LABELS or act_dim["model"] in _NON_LLM_RESPONSE_LABELS:
        act_dim = {"model": None, "state": "non_model_label", "raw": actual_raw}
        actual_to_store = actual_raw or None

    chain: Optional[Any] = None
    if fallback_info:
        chain = fallback_info
    elif (
        req_dim["model"]
        and act_dim["model"]
        and req_dim["model"] != act_dim["model"]
        and classify_fallback_chain(existing_chain) == "none_recorded"
    ):
        chain = {
            "from": req_dim["model"],
            "to": act_dim["model"],
            "reason": "model_switch_unrecorded",
            "stages": [],
        }
        if raw_actual:
            chain["raw_actual_model"] = raw_actual

    used_text = str(model_used or "").strip()
    used_out = model_used if used_text else None
    if (not used_text or used_text.lower() in _PROVIDER_ONLY_MODEL_LABELS) and act_dim["model"]:
        used_out = act_dim["model"]

    return {
        "actual_to_store": actual_to_store,
        "raw_actual_model": raw_actual,
        "fallback_chain": chain,
        "model_used": used_out,
        "model_record": {"reason": "actual_model_unconfirmed"} if not act_dim["model"] else None,
    }


# ── 폴백 단계 구분 (M5, 2026-09-29) ─────────────────────────────────────
#
# Claude 경로 폴백이 사용자에게 "전환합니다" 한 줄만 보여 주고, DB 에는 성공한
# 경우만 남겼다. 원 호출이 왜 실패했는지, 대체가 실패했는지, 전부 실패했는지를
# 화면과 chat_turn_executions.fallback_chain 양쪽에서 구분할 수 없었다.
# `_stream_direct_openai_provider`(3321a8a3) 와 같은 원칙 — 원문 대신 고정
# 분류만 내보낸다. 업스트림 오류 원문에는 토큰·접속정보가 섞일 수 있다.
_FALLBACK_STAGE_LABELS = {
    "primary_failed": "원 호출 실패",
    "fallback_attempt": "대체 시도",
    "fallback_succeeded": "대체 성공",
    "all_failed": "전체 실패",
}


def _safe_fallback_reason(error: object) -> str:
    """오류를 고정 분류로만 바꾼다. 원문은 절대 돌려주지 않는다."""
    return _classify_failure_reason(error)


def _fallback_model_key(model: object) -> str:
    return str(model or "").strip().lower()


def _fallback_candidates_once(
    original_model: Optional[str],
    chain: List[str],
    tried: List[str],
) -> List[str]:
    """원 모델·이미 시도한 후보·체인 내 중복을 뺀 후보 목록.

    대체 모델 호출(call_stream) 은 안에서 자기 동급 폴백을 또 탄다. 그래서
    바깥 체인의 다음 후보가 안쪽에서 이미 실패한 모델일 수 있다. `tried` 는
    같은 실행이 공유하는 목록이므로 여기서 한 번 더 걸러 같은 후보를 두 번
    부르지 않는다.
    """
    blocked = {_fallback_model_key(original_model)} | {_fallback_model_key(m) for m in tried}
    out: List[str] = []
    for candidate in chain:
        key = _fallback_model_key(candidate)
        if not key or key in blocked:
            continue
        blocked.add(key)
        out.append(str(candidate).strip())
    return out


def _fallback_stage_event(
    trace: List[Dict[str, Any]],
    stage: str,
    *,
    from_model: Optional[str],
    to_model: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """단계를 trace 에 기록하고 사용자에게 보낼 model_fallback 이벤트를 만든다.

    reason 은 `_safe_fallback_reason` 을 거친 값만 받는다.
    """
    label = _FALLBACK_STAGE_LABELS[stage]
    entry: Dict[str, Any] = {
        "stage": stage,
        "from": from_model,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if to_model:
        entry["to"] = to_model
    if reason:
        entry["reason"] = reason
    trace.append(entry)

    if stage == "primary_failed":
        text = f"⚠️ {from_model} {label} ({reason or '요청 오류'})"
    elif stage == "fallback_attempt":
        text = f"⚠️ {from_model} → {to_model}: {label}"
    elif stage == "fallback_succeeded":
        text = f"✅ {from_model} → {to_model}: {label}"
    else:
        text = f"⚠️ {label} — 대체 모델까지 모두 응답하지 못했습니다 ({reason or '요청 오류'})"
    event: Dict[str, Any] = {
        "type": "model_fallback",
        "stage": stage,
        "stage_label": label,
        "content": text,
        "from_model": from_model,
    }
    if to_model:
        event["to_model"] = to_model
    if reason:
        event["reason"] = reason
    return event


async def _record_fallback_trace(
    execution_id: Optional[str],
    trace: List[Dict[str, Any]],
) -> None:
    """전체 실패도 DB 이력에 남긴다. 성공은 `_save_and_update_session` 이 쓴다."""
    if not execution_id or not trace:
        return
    try:
        async with get_pool().acquire() as conn:
            await conn.execute(
                "UPDATE chat_turn_executions SET fallback_chain = $1::jsonb, updated_at = NOW() WHERE id = $2",
                json.dumps({"result": trace[-1].get("stage"), "stages": trace}, ensure_ascii=False),
                uuid.UUID(str(execution_id)),
            )
    except Exception as exc:
        logger.warning("fallback_trace_record_failed execution=%s: %s", str(execution_id)[:8], type(exc).__name__)


def _require_resume_done_event(saw_done_event: bool, content_len: int = 0) -> None:
    """Require the stream protocol's terminal event regardless of content length."""
    if saw_done_event:
        return
    logger.warning("resume_done_missing_rejected len=%d", content_len)
    raise RuntimeError("resume_stream_missing_done_event")


def _newest_resume_partial(
    session_id: str,
    execution_id: Optional[str],
    fallback_partial: str,
) -> str:
    """Return the newest meaningful partial belonging to this exact execution."""
    fallback = fallback_partial or ""
    state = _streaming_state.get(str(session_id))
    if not isinstance(state, dict):
        return fallback
    if str(state.get("execution_id") or "") != str(execution_id or ""):
        return fallback
    live = _strip_streaming_progress_markers(state.get("content") or "")
    if not _has_meaningful_partial_content(live):
        return fallback
    if len(live) <= len(_strip_streaming_progress_markers(fallback)):
        return fallback
    return live


async def _checkpoint_resume_progress(
    session_id: str,
    content: str,
    *,
    execution_id: Optional[str] = None,
) -> None:
    """Persist meaningful resume progress behind the execution owner/epoch fence."""
    if not _has_meaningful_partial_content(content or ""):
        return
    try:
        await _save_interrupted_partial_message(
            session_id,
            content,
            reason="resume_progress_checkpoint",
            execution_id=execution_id,
            continuing=True,
        )
    except Exception as checkpoint_err:
        logger.info(
            "resume_checkpoint_skipped session=%s execution=%s reason=%s",
            str(session_id)[:8],
            str(execution_id or "")[:8],
            str(checkpoint_err)[:120],
        )


# 펜싱 환불 상한. 배포 #334 실측에서 컷오버+standby 재기동 한 번에 실행당 7~8회
# 펜싱이 났다. 8은 한 번의 배포도 못 견디는 값이라 20으로 둔다. 상한의 목적은
# 정상 배포를 통과시키는 게 아니라 무한 핑퐁을 끊는 것이므로 유한하면 충분하다.
_RESUME_FENCE_REFUND_MAX = max(0, int(os.getenv("AADS_RESUME_FENCE_REFUND_MAX", "20")))


async def _refund_fenced_resume_attempt(
    conn,
    execution_id: uuid.UUID,
) -> bool:
    """산출물 없이 펜싱된 시도의 예산을 되돌린다.

    펜싱은 '이 컨테이너가 더는 이 실행의 주인이 아니다'라는 소유권 이동이지
    모델이 실패한 것이 아니다. 그런데 예산은 모델 호출 직전에 이미 청구돼 있어,
    배포 컷오버로 4초 만에 밀려난 시도까지 소진으로 계산됐다. 그 결과
    2026-09-12 세션 8bf0405a 는 45초 만에 상한 5회를 다 쓰고 "완료 전 중단"으로
    영구 종료됐다. _claim_resume_model_attempt 의 docstring 이 약속한
    "fencing 과 exhaustion 의 분리"를 실제로 성립시킨다.

    무한 핑퐁을 막기 위해 환불 횟수는 interruption_diagnostics.fence_refunds 로
    누적해 _RESUME_FENCE_REFUND_MAX 까지만 허용한다.
    """
    if _RESUME_FENCE_REFUND_MAX <= 0:
        return False
    try:
        refunded = await conn.fetchval(
            """
            UPDATE chat_turn_executions
            SET retry_count = GREATEST(retry_count - 1, 0),
                interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb)
                    || jsonb_build_object(
                        'fence_refunds',
                        COALESCE((interruption_diagnostics->>'fence_refunds')::int, 0) + 1
                    ),
                updated_at = NOW()
            WHERE id = $1
              AND retry_count > 0
              AND COALESCE((interruption_diagnostics->>'fence_refunds')::int, 0) < $2
            RETURNING retry_count
            """,
            execution_id,
            _RESUME_FENCE_REFUND_MAX,
        )
    except Exception as refund_err:
        logger.info(
            "resume_fence_refund_skipped execution=%s reason=%s",
            str(execution_id)[:8],
            str(refund_err)[:120],
        )
        return False
    if refunded is None:
        return False
    logger.info(
        "resume_fence_refunded execution=%s retry_count=%s",
        str(execution_id)[:8],
        refunded,
    )
    return True


async def _claim_resume_model_attempt(
    conn,
    execution_id: uuid.UUID,
    owner_epoch: Optional[int],
) -> int:
    """Atomically charge one actual model call, separating fencing from exhaustion."""
    attempt_number = await conn.fetchval(
        """
        UPDATE chat_turn_executions
        SET retry_count = retry_count + 1,
            -- 새 시도가 시작하는 지점이다. 와치독은 전체 나이가 아니라
            -- 이 시각부터 잰다 — 여섯 번 다시 시작한 턴을 "20분째 멈춰 있다"
            -- 로 읽으면 살아 있는 턴이 죽는다.
            attempt_started_at = NOW(),
            heartbeat_at = NOW(),
            lease_expires_at = NOW() + ($4::int * INTERVAL '1 second'),
            updated_at = NOW()
        WHERE id = $1
          AND owner_instance = $2
          AND owner_epoch = $3
          AND retry_count < $5
          AND status IN ('running', 'retrying')
        RETURNING retry_count
        """,
        execution_id,
        _EXECUTION_OWNER_INSTANCE,
        owner_epoch,
        _EXECUTION_LEASE_SECONDS,
        _EXECUTION_RESUME_MAX_ATTEMPTS,
    )
    if attempt_number is not None:
        return int(attempt_number)

    row = await conn.fetchrow(
        """
        SELECT retry_count, status, owner_instance, owner_epoch
        FROM chat_turn_executions
        WHERE id = $1
        """,
        execution_id,
    )
    if row is None:
        raise ResumeFencedOut("resume_execution_row_missing")
    if (
        row["status"] not in ("running", "retrying")
        or row["owner_instance"] != _EXECUTION_OWNER_INSTANCE
        or int(row["owner_epoch"] or 0) != int(owner_epoch or 0)
    ):
        raise ResumeFencedOut(
            "resume_attempt_fenced_out"
            f" status={row['status']}"
            f" owner={row['owner_instance']}"
            f" owner_epoch={row['owner_epoch']}"
            f" expected_epoch={owner_epoch}"
        )
    if int(row["retry_count"] or 0) >= _EXECUTION_RESUME_MAX_ATTEMPTS:
        raise ResumeAttemptLimitExceeded("execution_resume_attempt_limit_exceeded")
    raise ResumeFencedOut(
        "resume_attempt_fenced_out"
        f" status={row['status']}"
        f" owner={row['owner_instance']}"
        f" owner_epoch={row['owner_epoch']}"
        f" expected_epoch={owner_epoch}"
    )


async def _wait_for_resume_slot_cooldown() -> None:
    """resume 직전 모든 OAuth 슬롯이 쿨다운이면 가장 먼저 풀리는 슬롯까지 대기."""
    from app.services.model_selector import _SLOT_COOLDOWN

    now = _bg_time.time()
    slots = ("1", "2")
    remaining = []
    for slot in slots:
        expire = _SLOT_COOLDOWN.get(slot, 0)
        if expire > now:
            remaining.append((slot, expire - now))

    if len(remaining) == len(slots):
        next_slot, wait_seconds = min(remaining, key=lambda item: item[1])
        if wait_seconds > 5.0:
            logger.info(
                "resume_slot_cooldown_skip: all slots cooling down (%.1fs for slot=%s > 5s), proceeding with fallback chain",
                wait_seconds,
                next_slot,
            )
            return
        logger.info(
            "resume_slot_cooldown_wait: all slots cooling down, waiting %.1fs for slot=%s",
            wait_seconds,
            next_slot,
        )
        await _heartbeat_asyncio.sleep(wait_seconds)


def _canonical_document_result_metadata(event: Dict[str, Any]) -> Dict[str, Any]:
    """전체 MCP 결과에서 카드를 검증하고, 잘린 SSE를 다시 저장할 때도 보존한다."""
    tool_name = str(event.get("tool_name") or event.get("name") or "").strip()
    if tool_name.startswith("mcp__"):
        tool_name = tool_name.rsplit("__", 1)[-1]
    if tool_name not in {"canonical_document_lookup", "canonical_document_review"}:
        return {}
    metadata: Dict[str, Any] = {"tool_name": tool_name}
    if event.get("is_error"):
        return metadata

    existing = event.get("canonical_document_cards")
    candidates = list(existing) if isinstance(existing, list) else []
    has_cards = isinstance(existing, list)
    failed = False

    def collect(value: Any, depth: int = 0) -> None:
        nonlocal has_cards, failed
        if depth > 8:
            return
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                return
        if isinstance(value, list):
            for block in value:
                if isinstance(block, dict) and block.get("type") == "text":
                    collect(block.get("text"), depth + 1)
            return
        if not isinstance(value, dict):
            return
        if value.get("is_error") or value.get("isError") or "error" in value:
            failed = True
            return
        if "approval_card" in value:
            has_cards = True
            candidates.append(value["approval_card"])
        if isinstance(value.get("documents"), list):
            has_cards = True
            candidates.extend(d["approval_card"] for d in value["documents"]
                              if isinstance(d, dict) and d.get("approval_card"))
        # MCP content/structuredContent는 같은 결과일 수 있다. 문서 본문은 재귀하지 않는다.
        if "approval_card" not in value and "documents" not in value:
            for key in ("content", "structuredContent"):
                if key in value:
                    collect(value[key], depth + 1)

    collect(event.get("content"))
    if has_cards and not failed:
        from app.services.canonical_document_tools import validated_approval_cards

        cards = []
        for card in validated_approval_cards(candidates):
            if card not in cards:
                cards.append(card)
        metadata["canonical_document_cards"] = cards
    return metadata


def _tool_result_event_snapshot(event: Dict[str, Any], content_limit: int = 500) -> Dict[str, Any]:
    """tool_result 구조화 이벤트를 저장/전달용으로 정규화."""
    canonical_metadata = _canonical_document_result_metadata(event)
    payload = {
        "type": "tool_result",
        "tool_name": event.get("tool_name", ""),
        "tool_use_id": event.get("tool_use_id", ""),
        "content": str(event.get("content", ""))[:content_limit],
    }
    payload.update(canonical_metadata)
    if event.get("tool_name") == "db_safe_write" and not event.get("is_error"):
        from app.services.approval_evidence import db_write_committed

        if db_write_committed(event.get("content")):
            payload["db_write_committed"] = True
    if event.get("is_error"):
        payload["is_error"] = True
    if event.get("error_type"):
        payload["error_type"] = event.get("error_type", "")
    if event.get("cancel_scope"):
        payload["cancel_scope"] = event.get("cancel_scope", "")
    if event.get("raw_error"):
        payload["raw_error"] = str(event.get("raw_error", ""))[:content_limit]
    # 도구 결과 수신 시각(epoch). 짝이 되는 tool_use 의 at 과의 차이가
    # llmops_tool_calls.latency_ms 가 된다. 2026-09-17 이전에는 이 값이 없어
    # 24시간 2,849건이 전부 latency_ms=NULL 이었다.
    payload["at"] = _bg_time.time()
    return payload


def _mask_tool_input_for_storage(tool_name: str, tool_input: Any) -> Any:
    """비밀번호·토큰 등 비밀값을 가린 tool_input. 실패하면 비밀값이 새지 않게 빈 dict 를 쓴다."""
    try:
        from app.services.browser_login_autosave import mask_tool_input

        return mask_tool_input(tool_name, tool_input)
    except Exception:  # noqa: BLE001
        logger.warning("tool_input_mask_failed tool=%s", tool_name)
        return {}


_LONG_TURN_NOTICE_DEFAULT_THRESHOLD = 15
_LONG_TURN_NOTICE_SQL = (
    "UPDATE chat_turn_executions SET interruption_diagnostics = "
    "COALESCE(interruption_diagnostics,'{}'::jsonb) || "
    "jsonb_build_object('background_notice', "
    "jsonb_build_object('at', NOW(), 'tool_count', $2::int)) "
    "WHERE id = $1"
)


def _long_turn_notice_threshold() -> int:
    try:
        value = int(os.getenv("CHAT_LONG_TURN_NOTICE_TOOL_THRESHOLD", ""))
    except (TypeError, ValueError):
        return _LONG_TURN_NOTICE_DEFAULT_THRESHOLD
    return value if value > 0 else _LONG_TURN_NOTICE_DEFAULT_THRESHOLD


async def _maybe_emit_long_turn_notice(state: Dict[str, Any], session_id: str) -> Optional[str]:
    """도구 호출이 기준에 도달한 턴에 접수·백그라운드 진행 안내 SSE 1건을 만든다.

    반환값은 progress SSE 문자열(없으면 None). 본문(content)·tool_events 에는 넣지 않는다.
    DB 접근은 하지 않는다 — 진단 기록은 전송 뒤 _record_long_turn_notice_diagnostics 가 맡는다.
    """
    try:
        count = int(state.get("tool_count") or 0)
        if state.get("long_turn_notice_sent") or count < _long_turn_notice_threshold():
            return None
        state["long_turn_notice_sent"] = True
        message = (
            f"작업이 길어져 백그라운드에서 계속 진행합니다(도구 {count}회). "
            "창을 닫아도 결과는 이 답변에 저장됩니다."
        )
        return f'data: {json.dumps({"type": "progress", "message": message}, ensure_ascii=False)}\n\n'
    except Exception as exc:
        logger.debug("long_turn_notice failed: %s", exc)
        return None


def _long_turn_notice_db_timeout() -> float:
    try:
        value = float(os.getenv("CHAT_LONG_TURN_NOTICE_DB_TIMEOUT_S", ""))
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


async def _record_long_turn_notice_diagnostics(state: Dict[str, Any], session_id: str) -> None:
    """interruption_diagnostics.background_notice 만 병합한다. 연결 획득 포함 제한 시간 안에서만 실행."""
    execution_id = state.get("execution_id")
    if not execution_id:
        return
    count = int(state.get("tool_count") or 0)

    async def _do() -> None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(_LONG_TURN_NOTICE_SQL, uuid.UUID(str(execution_id)), count)

    try:
        await _heartbeat_asyncio.wait_for(_do(), timeout=_long_turn_notice_db_timeout())
    except _heartbeat_asyncio.TimeoutError:
        logger.debug("long_turn_notice diagnostics timeout session=%s", str(session_id)[:8])
    except Exception as exc:
        logger.debug("long_turn_notice diagnostics update failed session=%s: %s", str(session_id)[:8], exc)


async def _deliver_long_turn_notice(
    state: Dict[str, Any], session_id: str, token_idx: int, queue_item: Any
) -> int:
    """안내를 Redis 발행·SSE 큐로 먼저 보내고, 그 뒤 제한 시간 안에서 진단을 기록한다.

    새 token_idx 를 반환한다. 어떤 실패도 전파하지 않는다.
    """
    notice = await _maybe_emit_long_turn_notice(state, session_id)
    if not notice:
        return token_idx
    nid = None
    try:
        nid = await _redis_stream.publish_token(
            _stream_id_for_state(session_id, state),
            notice,
            token_idx,
            owner_epoch=state.get("owner_epoch"),
        )
        if nid:
            state["last_event_id"] = nid
            _current_stream_event_id.set(str(nid))
        token_idx += 1
    except Exception as exc:
        logger.debug("long_turn_notice publish failed: %s", exc)
    try:
        await queue_item((notice, nid))
    except Exception as exc:
        logger.debug("long_turn_notice queue failed: %s", exc)
    try:
        await _record_long_turn_notice_diagnostics(state, session_id)
    except Exception as exc:
        logger.debug("long_turn_notice record failed: %s", exc)
    return token_idx


def _tool_use_event_snapshot(event: Dict[str, Any]) -> Dict[str, Any]:
    """tool_use 이벤트를 저장/전달용으로 정규화. at 은 호출 시각(epoch)이다."""
    payload = {
        "type": "tool_use",
        "tool_name": event.get("tool_name", ""),
        "tool_use_id": event.get("tool_use_id", ""),
        "tool_input": _mask_tool_input_for_storage(event.get("tool_name", ""), event.get("tool_input", {})),
        "at": _bg_time.time(),
    }
    if event.get("tool_name") == "db_safe_write":
        from app.services.approval_evidence import db_write_fingerprint

        if fingerprint := db_write_fingerprint(event.get("tool_input")):
            payload["db_write_fingerprint"] = fingerprint
    return payload


async def _retry_background_finalize_step(
    *,
    session_id: str,
    execution_id: Optional[str],
    step_name: str,
    operation: Callable[[], Awaitable[None]],
) -> bool:
    """Retry producer-finally DB writes so short DB blips do not leave stale UI state."""
    total_attempts = len(_FINALIZE_DB_RETRY_DELAYS) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            await operation()
            return True
        except Exception as exc:
            if attempt == total_attempts:
                logger.error(
                    "bg_finalize_failed session=%s execution=%s step=%s attempts=%s error=%s",
                    session_id[:8],
                    str(execution_id or "")[:8],
                    step_name,
                    total_attempts,
                    exc,
                    exc_info=True,
                )
                return False
            delay = _FINALIZE_DB_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "bg_finalize_retry session=%s execution=%s step=%s next_attempt=%s/%s delay=%.1fs error=%s",
                session_id[:8],
                str(execution_id or "")[:8],
                step_name,
                attempt + 1,
                total_attempts,
                delay,
                exc,
            )
            await _heartbeat_asyncio.sleep(delay)
    return False


def normalize_tool_events(tools_called: Any) -> List[Dict[str, Any]]:
    """DB 저장/화면 렌더용 도구 이벤트를 단일 구조로 정규화한다.

    과거 row에는 ["tool_name"] 형태가 섞여 있고, Codex relay는 구조화 이벤트를
    직접 보낸다. 저장 전과 API 반환 전 모두 이 함수를 거쳐 DB와 UI의
    tools_called 계약을 같게 유지한다.
    """
    if not tools_called:
        return []
    raw = tools_called
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = [str(raw)]
    if isinstance(raw, dict):
        if isinstance(raw.get("tools_called"), list):
            raw = raw.get("tools_called")
        elif isinstance(raw.get("tool_names"), list):
            raw = raw.get("tool_names")
        else:
            raw = [raw]
    if not isinstance(raw, list):
        return []

    normalized: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            if name:
                normalized.append({"type": "tool_use", "tool_name": name, "tool_use_id": "", "tool_input": {}})
            continue
        if not isinstance(item, dict):
            continue

        event_type = str(item.get("type") or "").strip()
        tool_name = str(item.get("tool_name") or item.get("name") or "").strip()
        if not event_type:
            event_type = "tool_use" if tool_name else "thinking"

        if event_type == "tool_use":
            if not tool_name:
                continue
            use_payload = {
                "type": "tool_use",
                "tool_name": tool_name,
                "tool_use_id": str(item.get("tool_use_id") or ""),
                "tool_input": (
                    _mask_tool_input_for_storage(tool_name, item.get("tool_input"))
                    if isinstance(item.get("tool_input"), dict) else {}
                ),
            }
            # at 은 호출 시각(epoch)이다. 여기서 떨어뜨리면 tool_result 의 at 과
            # 짝지어 계산하는 llmops_tool_calls.latency_ms 가 NULL 로 남는다.
            # 2026-09-17 컷오버 후에도 이 경로를 탄 trace 만 latency 가 비어 있었다.
            if item.get("at") is not None:
                use_payload["at"] = item["at"]
            normalized.append(use_payload)
        elif event_type == "tool_result":
            if not tool_name:
                continue
            canonical_metadata = _canonical_document_result_metadata(item)
            payload = {
                "type": "tool_result",
                "tool_name": tool_name,
                "tool_use_id": str(item.get("tool_use_id") or ""),
                "content": str(item.get("content") or "")[:500],
            }
            payload.update(canonical_metadata)
            for key in ("is_error", "error_type", "cancel_scope", "raw_error"):
                if item.get(key):
                    payload[key] = item.get(key)
            if item.get("latency_ms") is not None:
                payload["latency_ms"] = item["latency_ms"]
            if item.get("at") is not None:
                payload["at"] = item["at"]
            normalized.append(payload)
        elif event_type == "thinking":
            text = str(item.get("thinking") or item.get("content") or "").strip()
            if text:
                normalized.append({"type": "thinking", "content": text[:300]})
    return normalized


_GENERATED_IMAGE_TOOLS = {"generate_image", "edit_image"}
_GENERATED_IMAGE_URL_RE = re.compile(
    r"(?:https?://[^\s\"'<>]+|/(?:api/v1/image/gallery/[^\s\"'<>]+/image|static/media/generated/[^\s\"'<>]+))",
    re.IGNORECASE,
)


def _normalize_generated_image_url(value: Any, job_id: str = "") -> str:
    """Return a browser-safe URL for a generated image result."""
    url = str(value or "").strip().strip("<>\"'").rstrip(".,;)")
    if not url or url.startswith("data:"):
        return ""
    static_match = re.search(
        r"/static/media/generated/(?:image|edit_image)/(media-[A-Za-z0-9_.-]+)\.[A-Za-z0-9]+$",
        url.split("?", 1)[0],
        re.IGNORECASE,
    )
    if static_match:
        return f"/api/v1/image/gallery/{static_match.group(1)}/image"
    if job_id and url.startswith("/static/media/generated/"):
        return f"/api/v1/image/gallery/{job_id}/image"
    if url.startswith("/api/v1/image/gallery/") or url.startswith("http://") or url.startswith("https://"):
        return url
    return ""


def _generated_image_urls_from_tool_events(tools_called: Any) -> List[str]:
    """Extract successful generated-image URLs from persisted tool results."""
    urls: List[str] = []
    for event in normalize_tool_events(tools_called):
        if event.get("type") != "tool_result" or event.get("tool_name") not in _GENERATED_IMAGE_TOOLS:
            continue
        if event.get("is_error"):
            continue
        raw = str(event.get("content") or "").strip()
        job_id = ""
        candidates: List[Any] = []
        parsed: Any = raw
        for _ in range(2):
            if not isinstance(parsed, str):
                break
            try:
                parsed = json.loads(parsed)
            except (TypeError, json.JSONDecodeError):
                break
        if isinstance(parsed, dict):
            job_id = str(parsed.get("job_id") or "")
            if str(parsed.get("status") or "").lower() in {"failed", "cancelled"} or parsed.get("error"):
                continue
            candidates.extend(parsed.get(key) for key in ("url", "image_url", "result_uri", "output_url"))
        candidates.extend(_GENERATED_IMAGE_URL_RE.findall(raw))
        for candidate in candidates:
            normalized = _normalize_generated_image_url(candidate, job_id=job_id)
            if normalized and normalized not in urls:
                urls.append(normalized)
    return urls


def _append_generated_image_markdown(content: str, urls: List[str]) -> str:
    """Attach generated images to the final chat bubble exactly once."""
    clean_content = str(content or "").rstrip()
    additions = [url for url in urls if url and url not in clean_content]
    if not additions:
        return clean_content
    image_blocks = [f"![생성 이미지 {index}]({url})" for index, url in enumerate(additions, start=1)]
    return "\n\n".join(part for part in (clean_content, *image_blocks) if part)


async def _generated_image_urls_for_execution(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    execution_id: Optional[uuid.UUID],
) -> List[str]:
    """Recover generated media even when a relay omitted the tool result body."""
    if execution_id is None:
        return []
    rows = await conn.fetch(
        """
        SELECT j.job_id, j.result_uri
        FROM media_generation_jobs j
        JOIN chat_turn_executions e ON e.id = $2
        WHERE j.session_id = $1
          AND j.kind IN ('image', 'edit_image')
          AND j.status = 'succeeded'
          AND j.created_at >= e.started_at
        ORDER BY j.created_at ASC
        LIMIT 8
        """,
        str(session_id),
        execution_id,
    )
    urls: List[str] = []
    for row in rows:
        normalized = _normalize_generated_image_url(row["result_uri"], job_id=str(row["job_id"] or ""))
        if normalized and normalized not in urls:
            urls.append(normalized)
    return urls


async def _prepare_turn_todo_context(
    *,
    session_id: str,
    content: str,
    intent: str,
    use_tools: bool,
    execution_id: Optional[str],
    message_id: Optional[str],
    intent_override: Optional[str],
) -> Optional[Dict[str, Any]]:
    if intent_override and intent_override != "auto_resume":
        return None

    from app.services.chat_todo_service import (
        build_todo_prompt_block,
        create_todo_items,
        extract_todo_titles,
        list_todo_items,
        should_create_todos,
        should_resume_session_todos,
    )

    from app.services.session_mission import is_mission_flag_on
    await is_mission_flag_on('memory_responsibility_ledger', session_id)
    todo_items: list[dict[str, Any]] = []
    created_this_turn = False
    try:
        if should_create_todos(content, intent=intent, use_tools=use_tools):
            titles = extract_todo_titles(content, intent=intent, use_tools=use_tools, session_id=session_id)
            if titles:
                todo_items = await create_todo_items(
                    session_id=session_id,
                    message_id=message_id,
                    execution_id=execution_id,
                    titles=titles,
                    source="user_turn",
                    metadata={
                        "message_excerpt": content[:240],
                        "origin_intent": intent,
                        "requires_tool": bool(use_tools),
                        "created_from": "chat_service",
                    },
                )
                created_this_turn = bool(todo_items)
        elif should_resume_session_todos(content):
            todo_items = await list_todo_items(
                session_id=session_id,
                include_completed=False,
            )
    except asyncpg.UndefinedTableError as exc:
        logger.warning(
            "chat_todo_context_skipped_schema_missing session=%s error=%s",
            session_id[:8],
            exc,
        )
        return None
    except Exception as exc:
        logger.warning(
            "chat_todo_context_skipped_error session=%s error=%s",
            session_id[:8],
            exc,
        )
        return None

    if not todo_items:
        return None

    prompt_block = build_todo_prompt_block(todo_items, session_id=session_id)
    from app.services.session_mission import is_mission_flag_on, scoped_todos
    if await is_mission_flag_on('memory_responsibility_ledger', session_id):
        todo_items, _ = scoped_todos(todo_items, session_id)

    return {
        "session_id": session_id,
        "execution_id": execution_id,
        "message_id": message_id,
        "created_this_turn": created_this_turn,
        "resume_session_scope": not created_this_turn,
        "todo_ids": [str(item.get("id")) for item in todo_items if item.get("id")],
        "prompt_block": prompt_block,
        "missing_titles": [],
    }


async def _apply_todo_completion_gate(
    *,
    session_id: uuid.UUID,
    content: str,
    tools_called: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[asyncpg.Connection] = None,
) -> tuple[str, Optional[Dict[str, Any]]]:
    todo_context = _current_todo_context.get(None)
    if not todo_context or todo_context.get("session_id") != str(session_id):
        return content, None

    from app.services.chat_todo_service import (
        TODO_STATUS_IN_PROGRESS,
        TODO_STATUS_PENDING,
        build_missing_todo_note,
        evaluate_todo_completion,
        is_evidence_required_todo,
        list_todo_items,
        mark_complete,
        mark_failed,
        update_todo_item,
    )

    todo_items = []
    session_scope_items = False
    execution_id = todo_context.get("execution_id")
    if execution_id:
        todo_items = await list_todo_items(
            session_id=str(session_id),
            execution_id=execution_id,
            include_completed=False,
            conn=conn,
        )
    if not todo_items and todo_context.get("resume_session_scope"):
        todo_items = await list_todo_items(
            session_id=str(session_id),
            include_completed=False,
            conn=conn,
        )
        session_scope_items = bool(todo_items)
    if not todo_items:
        return content, None

    evaluation = evaluate_todo_completion(
        todo_items,
        response_text=content,
        tools_called=normalize_tool_events(tools_called),
    )
    completed_ids = set(evaluation["completed_ids"])
    missing_ids = {str(item.get("id")) for item in evaluation["missing_items"]}
    has_failure_signal = bool(evaluation["has_failure_signal"])

    if not session_scope_items:
        missing_order = 0
        for item in todo_items:
            if is_evidence_required_todo(item) == "response_excluded":
                continue
            todo_id = str(item.get("id"))
            if todo_id in completed_ids:
                await mark_complete(
                    todo_id,
                    metadata={"completion_gate": "matched_response"},
                    conn=conn,
                )
                continue
            if todo_id not in missing_ids:
                continue
            if has_failure_signal:
                await mark_failed(
                    todo_id,
                    reason="assistant_response_failed",
                    metadata={"completion_gate": "failure_signal"},
                    conn=conn,
                )
                continue
            await update_todo_item(
                todo_id=todo_id,
                status=TODO_STATUS_IN_PROGRESS if missing_order == 0 else TODO_STATUS_PENDING,
                metadata={
                    "completion_gate_missing": True,
                    "last_response_excerpt": content[:400],
                },
                source="completion_gate",
                conn=conn,
            )
            missing_order += 1

    if evaluation["missing_titles"] and not has_failure_signal:
        missing_note = build_missing_todo_note(evaluation["missing_titles"])
        if missing_note and missing_note not in content:
            content = content.rstrip() + "\n\n" + missing_note.strip()

    todo_context["missing_titles"] = evaluation["missing_titles"]
    todo_context["all_completed"] = evaluation["all_completed"]
    _current_todo_context.set(todo_context)
    return content, evaluation


def _tool_names_from_events(tool_events: List[Dict[str, Any]]) -> List[str]:
    names: List[str] = []
    for event in tool_events:
        name = str(event.get("tool_name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _apply_tool_summary(message: Dict[str, Any]) -> Dict[str, Any]:
    """Full message 응답에 도구 요약 메타를 보강한다."""
    if "tools_called" not in message:
        return message
    tool_events = normalize_tool_events(message.get("tools_called"))
    message["tools_called"] = tool_events
    message["tool_count"] = len([event for event in tool_events if event.get("type") == "tool_use"])
    message["tool_names"] = _tool_names_from_events(tool_events)
    message["has_tools"] = bool(tool_events)
    return message


_DISCUSSION_MODEL_USED = "discussion-orchestrator"
_DISCUSSION_STREAM_CHUNK_SIZE = 700


def _build_discussion_context(
    messages: Optional[List[Dict[str, Any]]],
    explicit_context: str = "",
) -> str:
    """토론 오케스트레이터에 전달할 최근 대화/추가 컨텍스트를 압축한다."""
    parts: List[str] = []
    extra = str(explicit_context or "").strip()
    if extra:
        parts.append(f"[추가 컨텍스트]\n{extra[:2000]}")

    history_lines: List[str] = []
    recent_messages = list(messages or [])
    if recent_messages:
        recent_messages = recent_messages[:-1] if len(recent_messages) > 1 else []
    for item in recent_messages[-6:]:
        role = str(item.get("role") or "").strip()
        if role not in ("user", "assistant"):
            continue
        raw_content = item.get("content", "")
        if isinstance(raw_content, list):
            raw_content = "멀티모달 메시지"
        text = str(raw_content or "").strip()
        if not text:
            continue
        speaker = "CEO" if role == "user" else "Assistant"
        history_lines.append(f"{speaker}: {text[:300]}")

    if history_lines:
        parts.append("[최근 대화]\n" + "\n".join(history_lines))

    return "\n\n".join(parts)[:4000]


def _serialize_discussion_perspectives(perspectives: Any) -> List[Dict[str, Any]]:
    serialized: List[Dict[str, Any]] = []
    for item in perspectives or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            analysis = str(item.get("analysis") or "").strip()
            raw_points = item.get("key_points") or []
        else:
            name = str(getattr(item, "name", "") or "").strip()
            analysis = str(getattr(item, "analysis", "") or "").strip()
            raw_points = getattr(item, "key_points", []) or []

        key_points = [str(point).strip() for point in raw_points if str(point).strip()]
        serialized.append({
            "name": name or "관점",
            "analysis": analysis,
            "key_points": key_points[:5],
        })
    return serialized


def _format_discussion_message(
    synthesis: str,
    perspectives: List[Dict[str, Any]],
) -> str:
    sections: List[str] = ["## 종합 결론", (synthesis or "").strip() or "토론 결과를 생성하지 못했습니다."]

    if perspectives:
        sections.append("## 관점별 분석")
        for perspective in perspectives:
            block_parts = [f"### {perspective['name']}"]
            if perspective.get("analysis"):
                block_parts.append(str(perspective["analysis"]).strip())
            points = perspective.get("key_points") or []
            if points:
                block_parts.append("\n".join(f"- {point}" for point in points))
            sections.append("\n\n".join(part for part in block_parts if part))

    return "\n\n".join(section for section in sections if section).strip()


async def _execute_discussion_orchestrator(
    question: str,
    *,
    session_id: str,
    messages: Optional[List[Dict[str, Any]]] = None,
    context: str = "",
    perspectives: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """다관점 토론을 실행하고 저장/스트리밍에 쓸 구조화 결과를 반환한다."""
    from app.services.debate_service import run_debate

    debate = await run_debate(
        question=question,
        intent="discussion",
        context=_build_discussion_context(messages, explicit_context=context),
        session_id=session_id,
        perspectives=perspectives or None,
    )
    serialized_perspectives = _serialize_discussion_perspectives(debate.perspectives)
    message = _format_discussion_message(debate.synthesis, serialized_perspectives)

    return {
        "question": debate.question,
        "message": message,
        "synthesis": debate.synthesis,
        "perspectives": serialized_perspectives,
        "cost_usd": float(debate.total_cost),
        "duration_ms": int(debate.duration_ms),
        "debate_id": debate.debate_id,
        "tools_called": [
            {
                "type": "tool_use",
                "tool_name": "run_debate",
                "tool_use_id": debate.debate_id,
                "tool_input": {
                    "question": question[:500],
                    "perspectives": len(serialized_perspectives),
                    "has_context": bool(context or messages),
                },
            },
        ],
    }


async def _apply_deferred_interrupts_to_state(
    *,
    session_id: str,
    state: Dict[str, Any],
    messages: List[Dict[str, Any]],
    system_prompt: str,
    intent_result: Any,
    tools_for_api: Any,
    model_override: Optional[str],
    fast_revision: bool = False,
    execution_state: Optional[Dict[str, Any]] = None,
) -> AsyncGenerator[str, None]:
    """Apply queued CEO interrupts before final save for streams that missed inline checks."""
    from app.services.model_selector import call_stream

    for interrupt_pass in range(2):
        if not await _owns_execution_before_model_start(
            _current_execution_id.get(), _expected_execution_write_epoch(_current_execution_id.get()), execution_state,
        ):
            return
        interrupts = await _collect_queued_interrupts(session_id, limit=INTERRUPT_COLLECT_LIMIT)

        if not interrupts:
            break

        interrupt_text = "\n".join(
            str(item.get("content") or "").strip()
            for item in interrupts
            if str(item.get("content") or "").strip()
        ).strip()
        if not interrupt_text:
            continue
        _intr_env_lines = interrupt_env_lines(interrupts)
        if _intr_env_lines:
            interrupt_text = f"{interrupt_text}\n{_intr_env_lines}"

        attachment_note, interrupt_image_blocks = await _interrupt_attachments.build_interrupt_attachment_payload(
            session_id, interrupts,
        )

        logger.info(
            "deferred_interrupt_apply session=%s pass=%s count=%s",
            session_id[:8],
            interrupt_pass + 1,
            len(interrupts),
        )
        previous_response = str(state.get("full_response") or "")
        reply_state = _streaming_state.get(session_id, {})
        applied_events = await _interrupt_lifecycle.apply_interrupts(session_id, interrupts)
        _remember_interrupt_reply_boundaries(reply_state, applied_events, previous_response)
        for _applied_ev in applied_events:
            yield _interrupt_lifecycle.applied_sse(_applied_ev)

        interrupt_messages = list(messages)
        if previous_response.strip():
            interrupt_messages.append({"role": "assistant", "content": previous_response.strip()})
        interrupt_messages.append({
            "role": "user",
            "content": _interrupt_attachments.attach_images(
                (
                    "[CEO 추가 지시]\n"
                    "방금 스트리밍 중 CEO가 아래 추가 지시를 보냈습니다. "
                    f"{_interrupt_lifecycle.INTERRUPT_APPEND_INSTRUCTION} "
                    "추가 지시가 기존 답변과 충돌하면 CEO의 추가 지시를 우선합니다.\n\n"
                    f"{interrupt_text}{attachment_note}{_interrupt_lifecycle.INTERRUPT_REPLY_INSTRUCTION}"
                ),
                interrupt_image_blocks,
            ),
        })

        # 빠른 재작성(call_llm_with_fallback)은 텍스트 전용이라 이미지를 못 본다 — 이미지가 있으면 스트림 경로로 간다.
        if fast_revision and not interrupt_image_blocks:
            started = time.monotonic()
            fast_prompt = (
                "[기존 AI 답변]\n"
                f"{previous_response.strip() or '(아직 최종 답변 없음)'}\n\n"
                "[CEO 추가 지시]\n"
                f"{interrupt_text}{attachment_note}\n\n"
                f"{_interrupt_lifecycle.INTERRUPT_APPEND_INSTRUCTION} "
                "추가 지시가 기존 답변과 충돌하면 CEO의 추가 지시를 우선합니다."
                f"{_interrupt_lifecycle.INTERRUPT_REPLY_INSTRUCTION}"
            )
            revised_response = ""
            try:
                from app.core.anthropic_client import call_llm_with_fallback

                _fr_user_id = await _resolve_session_user_id(session_id)
                if not await _owns_execution_before_model_start(
                    _current_execution_id.get(), _expected_execution_write_epoch(_current_execution_id.get()), execution_state,
                ):
                    return
                revised_response = await _heartbeat_asyncio.wait_for(
                    call_llm_with_fallback(
                        fast_prompt,
                        max_tokens=2048,
                        system=system_prompt,
                        user_id=_fr_user_id,
                    ),
                    timeout=75,
                ) or ""
            except Exception as fast_exc:
                logger.warning(
                    "deferred_interrupt_fast_revision_failed session=%s error_type=%s error=%s",
                    session_id[:8],
                    type(fast_exc).__name__,
                    repr(fast_exc)[:160],
                )

            if revised_response.strip():
                preserved_message = await _save_interrupted_partial_message(
                    session_id,
                    previous_response,
                    reason="interrupt_fast_revision",
                    continuation_reason="interrupt_applied",
                    tokens_in=int(state.get("input_tokens") or 0),
                    tokens_out=int(state.get("output_tokens") or 0),
                )
                if preserved_message:
                    yield f"data: {json.dumps({'type': 'partial_preserved', 'message': preserved_message})}\n\n"
                appended_response = _interrupt_lifecycle.INTERRUPT_APPEND_SEPARATOR + revised_response
                state["full_response"] = previous_response + appended_response
                for applied in applied_events:
                    _log_interrupt_first_text(session_id, applied, started)
                for idx in range(0, len(appended_response), 600):
                    yield f"data: {json.dumps({'type': 'delta', 'content': appended_response[idx:idx + 600]})}\n\n"
                continue

        interrupt_response = ""
        append_started = False
        response = previous_response
        try:
            if not await _owns_execution_before_model_start(
                _current_execution_id.get(), _expected_execution_write_epoch(_current_execution_id.get()), execution_state,
            ):
                return
            events = call_stream(
                intent_result=intent_result,
                system_prompt=system_prompt,
                messages=interrupt_messages,
                tools=tools_for_api,
                model_override=model_override,
                session_id=session_id,
            )
            async for event in _interrupt_first_text_stream(events, session_id, applied_events):
                etype = event.get("type", "")
                if etype in ("complete", "max_iterations", "cost_limit") and not interrupt_response and event.get("content"):
                    etype = "delta"
                if etype in ("interrupt_server_ack", "delta"):
                    if etype == "interrupt_server_ack":
                        delta = _interrupt_ack_delta(event, response if append_started else "")
                    else:
                        delta = event["content"]
                        if not delta:
                            continue
                        interrupt_response += delta
                    if not append_started:
                        preserved_message = await _save_interrupted_partial_message(
                            session_id,
                            previous_response,
                            reason="interrupt_stream_revision",
                            continuation_reason="interrupt_applied",
                            tokens_in=int(state.get("input_tokens") or 0),
                            tokens_out=int(state.get("output_tokens") or 0),
                        )
                        if preserved_message:
                            yield f"data: {json.dumps({'type': 'partial_preserved', 'message': preserved_message})}\n\n"
                        delta = _interrupt_lifecycle.INTERRUPT_APPEND_SEPARATOR + delta
                        append_started = True
                    response += delta
                    state["full_response"] = response
                    yield f"data: {json.dumps({'type': 'delta', 'content': delta}, ensure_ascii=False)}\n\n"
                elif etype == "heartbeat":
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                elif etype == "model_info":
                    state["model_used"] = event.get("model", state.get("model_used"))
                    yield f"data: {json.dumps({'type': 'model_info', 'model': state.get('model_used')})}\n\n"
                elif etype == "interrupt_applied":
                    _remember_interrupt_reply_boundaries(reply_state, [event], response)
                    yield _interrupt_lifecycle.applied_sse(event)
                elif etype == "thinking":
                    state["thinking_summary"] = str(state.get("thinking_summary") or "") + event.get("thinking", "")
                    yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                elif etype == "tool_use":
                    state.setdefault("tools_called", []).append({
                        "type": "tool_use",
                        "tool_name": event["tool_name"],
                        "tool_use_id": event.get("tool_use_id", ""),
                        "tool_input": _mask_tool_input_for_storage(event["tool_name"], event.get("tool_input", {})),
                    })
                    yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': _mask_tool_input_for_storage(event['tool_name'], event.get('tool_input', {}))})}\n\n"
                elif etype == "tool_result":
                    tool_result_payload = _tool_result_event_snapshot(event)
                    state.setdefault("tools_called", []).append(tool_result_payload)
                    yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                elif etype == "retry_progress":
                    yield f"data: {json.dumps({'type': 'retry_progress', 'attempt': event.get('attempt', 0), 'max_attempts': event.get('max_attempts', 0), 'content': event.get('content', '')})}\n\n"
                elif etype == "yellow_limit":
                    yield f"data: {json.dumps({'type': 'yellow_limit', 'content': event.get('content', ''), 'tool_name': event.get('tool_name', ''), 'consecutive_count': event.get('consecutive_count', 0)})}\n\n"
                elif etype == "done":
                    state["model_used"] = event.get("model", state.get("model_used"))
                    state["cost_usd"] = Decimal(str(state.get("cost_usd", "0"))) + Decimal(str(event.get("cost", "0")))
                    state["input_tokens"] = int(state.get("input_tokens") or 0) + int(event.get("input_tokens", 0) or 0)
                    state["output_tokens"] = int(state.get("output_tokens") or 0) + int(event.get("output_tokens", 0) or 0)
                    state["thinking_summary"] = event.get("thinking_summary") or state.get("thinking_summary", "")
                elif etype == "error":
                    logger.warning(
                        "deferred_interrupt_stream_error session=%s partial_len=%s error=%s",
                        session_id[:8],
                        len(interrupt_response),
                        str(event.get("content") or "")[:120],
                    )
                    break
        except Exception as deferred_exc:
            logger.warning(
                "deferred_interrupt_stream_exception session=%s partial_len=%s error=%s",
                session_id[:8],
                len(interrupt_response),
                str(deferred_exc)[:120],
            )


def _normalize_interrupt_content(content: Any) -> str:
    # 접두는 '[추가 지시]' 만이 아니다. 실제로는 '[추가 지시 · 12:26 KST]' 처럼
    # 시각·출처가 붙어 온다. 닫는 대괄호를 바로 요구하면 그 형태가 안 걸려
    # 시각 문구가 그대로 모델 프롬프트에 섞인다(2026-09-16 실측 45건).
    return re.sub(r"^\[추가 지시[^\]]*\]\s*", "", str(content or "")).strip()


# 미소비 추가지시를 다음 턴에 되살릴 수 있는 시간창.
# 설계 근거: docs/prd/20260916_CHAT_INTERRUPT_QUEUE_PRD.md 3절.
INTERRUPT_RECOVERY_WINDOW = timedelta(minutes=30)

# 이 창을 넘긴 지시는 자동으로 얹지 않고 대표님 확인을 받는다. 어제 08:56 의
# "배포해" 가 오늘 답변에 자동으로 끼어들면 복구가 아니라 사고다.
# 이 창마저 넘기면 만료로 내린다.
INTERRUPT_CONFIRM_WINDOW = timedelta(hours=24)

# 한 턴이 수거하는 추가지시 상한. 프로세스 큐 pop 은 무제한인데 DB 복구만
# 5 였다 — 2026-09-16 실측에서 한 실행이 10건을 삼킨 적이 있어, 스트림이
# 끊겼을 때 6건째부터 복구되지 않는 비대칭이 있었다.
INTERRUPT_COLLECT_LIMIT = 20


async def sweep_stale_interrupts(
    conn: asyncpg.Connection,
    session_id: Optional[str] = None,
) -> dict[str, int]:
    """미회수 추가지시를 경과 시간으로 분류한다.

    | 경과 | 처리 | intent |
    |---|---|---|
    | 30분 이내 | 그대로 둔다 — 다음 턴이 자동 회수 | `queued_interrupt` |
    | 30분 ~ 24시간 | 대표님 확인을 받는다 | `interrupt_needs_confirm` |
    | 24시간 초과 | 만료 | `interrupt_expired` |

    가운데 구간을 둔 이유 — 2026-09-17 실측으로 23시간 묵은 `[CEO 승인 ·
    배포 지시]` 가 대기 중이었다. 이런 것을 자동으로 얹으면 복구가 아니라
    사고이고, 그렇다고 조용히 버리면 대표님 지시가 사라진다. 사람이 고르게
    한다.

    `session_id` 를 주면 그 세션만, 없으면 전체를 훑는다. 전체 훑기가 필요한
    이유는 회수가 지금까지 **그 세션의 다음 턴이 돌 때만** 시도됐기 때문이다.
    세션이 멈추면 아무도 돌지 않아 23시간이 지나도 그대로였다.
    """
    # **쿼리마다 자기가 쓰는 인자만 넘긴다.** 두 쿼리에 같은 목록을 넘겼더니
    # 만료 쿼리가 $1 을 쓰지 않아 `could not determine data type of parameter
    # $1` 로 매 주기 실패했다(2026-09-17 운영 로그). asyncpg 는 문장마다 따로
    # 준비하므로, 문장에서 참조되지 않는 인자는 타입을 정할 수 없다.
    _uid = uuid.UUID(str(session_id)) if session_id else None

    # 오래된 것부터 내린다. 한 쿼리로 합치지 않는 이유는 두 구간의 경계가
    # 겹칠 때 어느 쪽이 이기는지 SQL 로 읽히지 않기 때문이다.
    expired = await conn.execute(
        """
        UPDATE chat_messages m
           SET intent = 'interrupt_expired', edited_at = NOW()
         WHERE m.role = 'user'
           AND m.intent IN ('queued_interrupt', 'interrupt_needs_confirm')
           AND m.created_at <= NOW() - $1::interval
           AND ($2::uuid IS NULL OR m.session_id = $2::uuid)
           AND NOT EXISTS (
               SELECT 1 FROM chat_turn_executions te WHERE te.user_message_id = m.id
           )
        """,
        INTERRUPT_CONFIRM_WINDOW,
        _uid,
    )
    needs_confirm = await conn.execute(
        """
        UPDATE chat_messages m
           SET intent = 'interrupt_needs_confirm', edited_at = NOW()
         WHERE m.role = 'user'
           AND m.intent = 'queued_interrupt'
           AND m.created_at <= NOW() - $1::interval
           AND m.created_at > NOW() - $2::interval
           AND ($3::uuid IS NULL OR m.session_id = $3::uuid)
           AND NOT EXISTS (
               SELECT 1 FROM chat_turn_executions te WHERE te.user_message_id = m.id
           )
        """,
        INTERRUPT_RECOVERY_WINDOW,
        INTERRUPT_CONFIRM_WINDOW,
        _uid,
    )

    def _n(result: str) -> int:
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    if _n(expired):
        try:
            await _interrupt_lifecycle.mark_expired(conn, _uid)
        except Exception as state_exc:
            logger.warning("interrupt_expire_state_failed error=%s", str(state_exc)[:160])

    return {"expired": _n(expired), "needs_confirm": _n(needs_confirm)}


async def _fetch_persisted_interrupts(
    session_id: str,
    *,
    seen_contents: Optional[set[str]] = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Load DB-saved interrupts that were not consumed from the in-memory queue.

    The browser writes an interrupt to ``chat_messages`` before pushing the
    process-local queue. If the stream exits before the in-memory queue is
    checked, the DB row must still be applied before final save.
    """
    if not session_id:
        return []

    seen = seen_contents or set()
    sid = uuid.UUID(str(session_id))
    rows: list[Any] = []
    try:
        async with get_pool().acquire() as conn:
            # 창을 넘긴 미소비 지시는 먼저 내려놓는다.
            #
            # 2026-09-16 실측: 09-15 16:16 에 들어온 '[추가 지시] 배포해' 가
            # 미소비로 남아 있었고, 수거 조건에 시간 제한이 없어 그 세션의
            # 다음 턴이 언제 돌든 그 지시를 먹을 수 있었다. 하루 전 '배포해'
            # 가 오늘 답변에 끼어드는 것은 복구가 아니라 사고다.
            #
            # 30분은 정상 복구(스트림이 죽어 다음 턴에 되살리는 경로,
            # 최근 7일 recovered_interrupt 44건)를 살리는 값이다.
            #
            # **접두로 고르지 않는다.** 2026-09-17 실측: 이 자리에 있던
            # `content LIKE '[추가 지시%'` 때문에 대기 중인 16건 가운데 11건
            # (69%)이 만료 표시도 회수도 받지 못하고 23시간을 남아 있었다.
            # 걸리지 않은 접두 — `[CEO 승인 · …]` 4건, `[CEO 지시 · …]` 3건,
            # `[정정 · …]` 2건, `[추가 근거 · …]` 2건. 대표님 지시가 가장
            # 많이 빠졌다.
            #
            # 밀어내기 판정은 같은 날 오전에 intent 기준으로 옮겼는데 이쪽에는
            # 접두가 그대로 남아 있었다. 분류는 sweep_stale_interrupts 한 곳에
            # 있고, 주기 배치도 같은 함수를 쓴다.
            try:
                await sweep_stale_interrupts(conn, session_id=str(sid))
            except Exception as expire_exc:
                # 만료 표시는 청소다. 실패해도 아래 수거 조건이 같은 시간창을
                # 쓰므로 묵은 지시가 새 답변에 들어가지는 않는다.
                logger.warning(
                    "interrupt_expire_mark_failed session=%s error=%s",
                    str(session_id)[:8],
                    str(expire_exc)[:160],
                )

            rows = await conn.fetch(
                """
                SELECT id, content, attachments, client_env
                  FROM chat_messages m
                 WHERE m.session_id = $1
                   AND m.role = 'user'
                   -- 접두가 아니라 intent 로 고른다. 위 만료 쿼리의 주석 참고.
                   AND m.intent IN ('queued_interrupt', 'interrupt_confirmed')
                   -- 30분 창은 자동 회수에만 건다. 대표님이 화면에서 직접
                   -- "지금 반영" 을 누른 것(interrupt_confirmed)은 나이와
                   -- 무관하게 들어간다 — 사람이 보고 고른 것을 시간으로
                   -- 다시 막을 이유가 없다.
                   AND (
                        m.intent = 'interrupt_confirmed'
                        OR m.created_at > NOW() - $3::interval
                   )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM chat_turn_executions te
                        WHERE te.user_message_id = m.id
                   )
                 ORDER BY m.created_at ASC
                 LIMIT $2
                """,
                sid,
                limit,
                INTERRUPT_RECOVERY_WINDOW,
            )
            if rows:
                consumed_ids = [r["id"] for r in rows]
                # 어떤 응답이 이 추가 지시를 먹었는지 남긴다.
                #
                # 2026-09-15 실측: 24시간 인터럽트 46건 전부
                # execution_id·generation_id 가 NULL 이었다. 지시는 반영됐는데
                # "어느 답변에 반영됐나"를 되물으면 아무도 답할 수 없었고,
                # 화면도 그래서 응답 버블에 아무 표시를 못 했다.
                #
                # 소비 시점의 세션 현재 실행/세대를 그대로 찍는다. 새 컬럼이
                # 필요 없다 — chat_messages 에 두 컬럼이 이미 있고, 프론트는
                # 같은 execution_id 로 지시 버블과 응답 버블을 묶으면 된다.
                try:
                    await conn.execute(
                        """
                        UPDATE chat_messages m
                           SET intent = 'interrupt_applied',
                               edited_at = NOW(),
                               execution_id = COALESCE(m.execution_id, t.execution_id),
                               generation_id = COALESCE(m.generation_id, t.generation_id)
                          FROM (
                              SELECT s.current_execution_id AS execution_id,
                                     (
                                         SELECT g.generation_id
                                           FROM chat_execution_generations g
                                          WHERE g.execution_id = s.current_execution_id
                                            AND g.ended_at IS NULL
                                          ORDER BY g.attempt DESC
                                          LIMIT 1
                                     ) AS generation_id
                                FROM chat_sessions s
                               WHERE s.id = $2
                          ) t
                         WHERE m.id = ANY($1::uuid[])
                        """,
                        consumed_ids,
                        sid,
                    )
                except Exception as stamp_exc:
                    # 스탬프는 기록이고 소비는 동작이다. 기록이 실패했다고
                    # 지시를 못 먹은 것으로 만들면 안 된다 — 표시를 포기하고
                    # 소비만 확정한다.
                    logger.warning(
                        "interrupt_stamp_failed session=%s error=%s",
                        str(session_id)[:8],
                        str(stamp_exc)[:160],
                    )
                    await conn.execute(
                        """
                        UPDATE chat_messages
                           SET intent = 'interrupt_applied',
                               edited_at = NOW()
                         WHERE id = ANY($1::uuid[])
                        """,
                        consumed_ids,
                    )
    except Exception as exc:
        logger.warning(
            "persisted_interrupt_fetch_failed session=%s error=%s",
            str(session_id)[:8],
            str(exc)[:160],
        )
        return []

    interrupts: list[dict[str, Any]] = []
    duplicate_count = 0
    for row in rows:
        content = _normalize_interrupt_content(row["content"])
        if not content:
            continue
        if content in seen:
            duplicate_count += 1
            continue
        attachments = row["attachments"] or []
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments)
            except Exception:
                attachments = []
        interrupts.append({
            "content": content,
            "attachments": attachments,
            "message_id": str(row["id"]),
            **({"client_env": _env} if (_env := normalize_client_env(row["client_env"])) else {}),
        })
        seen.add(content)

    if rows:
        logger.info(
            "persisted_interrupts_recovered session=%s applied=%s duplicates=%s",
            str(session_id)[:8],
            len(interrupts),
            duplicate_count,
        )
    return interrupts


async def _collect_queued_interrupts(session_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
    interrupts: list[dict[str, Any]] = []
    seen_contents: set[str] = set()

    try:
        from app.core.interrupt_queue import has_interrupt, pop_interrupts

        if session_id and has_interrupt(session_id):
            interrupts = pop_interrupts(session_id)
            seen_contents = {
                _normalize_interrupt_content(item.get("content"))
                for item in interrupts
                if _normalize_interrupt_content(item.get("content"))
            }
    except Exception as intr_check_err:
        logger.warning("deferred_interrupt_check_failed session=%s: %s", session_id[:8], intr_check_err)

    persisted = await _fetch_persisted_interrupts(
        session_id,
        seen_contents=seen_contents,
        limit=max(0, limit - len(interrupts)),
    )
    if persisted:
        interrupts.extend(persisted)
    return interrupts


def _stream_id_for_state(session_id: str, state: Dict[str, Any]) -> str:
    """Redis stream key로 사용할 식별자. execution_id 우선, 없으면 session_id."""
    return str(state.get("execution_id") or session_id)


def _turn_continuation_payload(content: str, tools_called: Any) -> dict:
    calls: list = []
    by_id: dict = {}
    for event in normalize_tool_events(tools_called):
        key = str(event.get("tool_use_id") or event.get("tool_name") or "")
        if event["type"] == "tool_use":
            item = {"tool_name": event["tool_name"],
                    "arguments": json.dumps(event.get("tool_input") or {}, ensure_ascii=False)[:500],
                    "result": ""}
            calls.append(item)
            by_id[key] = item
        elif event["type"] == "tool_result":
            if key not in by_id:
                item = {"tool_name": event["tool_name"], "arguments": "", "result": ""}
                calls.append(item)
                by_id[key] = item
            by_id[key]["result"] = str(event.get("content") or "")[:500]
    return {"partial_content": _strip_streaming_progress_markers(content or ""), "tools": calls[-20:]}


async def _store_turn_continuation(
    conn: Any, session_id: Any, execution_id: Any = None, *, partial_content: str = "",
) -> int:
    """Write only after the execution is terminal. Existing diagnostics survive the merge."""
    rows = await conn.fetch(
        """-- continuation:source
        SELECT te.id, m.content, m.tools_called
        FROM chat_turn_executions te
        LEFT JOIN LATERAL (
            SELECT content, tools_called FROM chat_messages
            WHERE role = 'assistant' AND (execution_id = te.id OR id = te.assistant_message_id)
            ORDER BY (id = te.assistant_message_id) DESC NULLS LAST, created_at DESC LIMIT 1
        ) m ON TRUE
        WHERE te.session_id = $1 AND te.status = 'interrupted'
          AND ($2::uuid IS NULL OR te.id = $2)
          AND te.completed_at >= NOW() - INTERVAL '6 hours'
          AND NOT (COALESCE(te.interruption_diagnostics, '{}'::jsonb) ? 'turn_continuation')
        """, uuid.UUID(str(session_id)), uuid.UUID(str(execution_id)) if execution_id else None,
    )
    stored = 0
    for row in rows:
        state = _streaming_state.get(str(session_id)) or {}
        use_memory = str(state.get("execution_id")) == str(row["id"])
        payload = _turn_continuation_payload(
            partial_content or (state.get("content") if use_memory else "") or row["content"] or "",
            (state.get("tool_events") or state.get("tools_called")) if use_memory
            and (state.get("tool_events") or state.get("tools_called")) else row["tools_called"],
        )
        result = await conn.execute(
            """-- continuation:store
            UPDATE chat_turn_executions SET interruption_diagnostics =
                COALESCE(interruption_diagnostics, '{}'::jsonb) || $2::jsonb
            WHERE id = $1 AND status = 'interrupted'
              AND NOT (COALESCE(interruption_diagnostics, '{}'::jsonb) ? 'turn_continuation')""",
            row["id"], json.dumps({"turn_continuation": payload}, ensure_ascii=False),
        )
        stored += int(str(result).split()[-1])
    return stored


async def _load_turn_continuation(conn: Any, session_id: Any, execution_id: str) -> str:
    async with conn.transaction():
        row = await conn.fetchrow(
            """-- continuation:load
            SELECT id, interruption_diagnostics->'turn_continuation' AS continuation
            FROM chat_turn_executions
            WHERE session_id = $1 AND id <> $2::uuid AND status = 'interrupted'
              AND completed_at >= NOW() - INTERVAL '6 hours'
              AND interruption_diagnostics ? 'turn_continuation'
              AND (interruption_diagnostics->>'continuation_consumed_by' IS NULL
                   OR interruption_diagnostics->>'continuation_consumed_by' = $2::text)
            ORDER BY completed_at DESC LIMIT 1 FOR UPDATE""", session_id, uuid.UUID(execution_id),
        )
        if row:
            await conn.execute(
                """-- continuation:consume
                UPDATE chat_turn_executions SET interruption_diagnostics =
                    interruption_diagnostics || jsonb_build_object('continuation_consumed_by', $2::text)
                WHERE id = $1""", row["id"], str(execution_id),
            )
    if not row or not row["continuation"]:
        return ""
    payload = row["continuation"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    lines = ["\n\n[이전 턴에서 이미 확인한 것]", "다음은 중단된 턴의 참고 기록입니다. 현재 지시를 우선하세요."]
    for tool in payload.get("tools", [])[:20]:
        lines.append(f"- 도구: {tool['tool_name']} / 인자: {tool['arguments']} / 결과: {tool['result'][:500]}")
    lines.append("부분 본문:\n" + str(payload.get("partial_content") or ""))
    return "\n".join(lines)


async def _get_or_create_turn_execution(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    *,
    user_message_id: Optional[uuid.UUID],
    requested_model: Optional[str],
    response_mode: Optional[str] = None,
) -> str:
    """같은 user_message_id의 실행이 있으면 재사용하고, 없으면 새 execution 생성.

    response_mode 는 새로 만든 execution 에 기록한다. 재사용한 실행은 이 요청이 lease 를 얻고
    plan 으로 재전송했을 때만 plan 으로 올리고, 다른 곳이 소유한 진행 중 실행은 건드리지 않는다.
    """
    if user_message_id:
        existing_execution_id = await conn.fetchval(
            """
            SELECT id
            FROM chat_turn_executions
            WHERE session_id = $1
              AND user_message_id = $2
              AND created_at > NOW() - INTERVAL '10 minutes'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            session_id,
            user_message_id,
        )
        if existing_execution_id:
            try:
                uuid.UUID(str(existing_execution_id))
            except (TypeError, ValueError, AttributeError):
                # Lightweight DB doubles used by isolated stream tests may
                # return a sentinel AsyncMock here. Preserve the legacy attach
                # path; production asyncpg returns UUID or None.
                existing_epoch = None
            else:
                existing_epoch = await _claim_execution_lease(
                    conn,
                    existing_execution_id,
                    status="running",
                )
                if existing_epoch is None:
                    logger.info(
                        "execution_reuse_owned_elsewhere session=%s execution=%s",
                        str(session_id)[:8],
                        str(existing_execution_id)[:8],
                    )
                elif response_mode == _RESPONSE_MODE_PLAN:
                    # 이 요청이 실행을 이어받았고 계획만으로 재전송했다면 저장 모드도 plan 이어야 한다.
                    await _persist_execution_response_mode(conn, existing_execution_id, response_mode)
            await conn.execute(
                "UPDATE chat_sessions SET current_execution_id = $2, updated_at = NOW() WHERE id = $1",
                session_id,
                existing_execution_id,
            )
            return str(existing_execution_id)

    # 새 지시가 기존 실행을 supersede하기 전에 메모리의 최신 partial을 DB에 먼저 flush한다.
    # 기존에는 state["content"]가 있어도 "_accumulated_content" 키가 없으면 취소 직전 저장이
    # 건너뛰어져, 화면에 잠깐 보인 "응답 중단/이어서" 버블이 강력 새로고침 후 사라질 수 있었다.
    existing_state = _streaming_state.get(str(session_id))
    if existing_state and (
        _strip_streaming_progress_markers(existing_state.get("content", "")).strip()
        or existing_state.get("tool_count", 0)
    ):
        try:
            await _interim_save_streaming(str(session_id), existing_state, force=True)
        except Exception as flush_err:
            logger.warning(
                "pre_supersede_partial_flush_failed session=%s error=%s",
                str(session_id)[:8],
                str(flush_err)[:160],
            )

    _superseded_diag = _build_interruption_diagnostics(
        reason="superseded by newer execution",
        category="superseded",
        partial_content=existing_state.get("content", "") if existing_state else "",
        superseded=True,
    )
    # 일한 턴이 버려졌는지 DB 만으로 판정하기 위한 계측. 실행별 정확한 값은
    # 아래 placeholder 루프가 다시 덮어쓴다(여기는 메모리 상태 기준 기본값).
    if existing_state:
        _superseded_diag["tool_count"] = int(existing_state.get("tool_count") or 0)
        _superseded_diag["last_tool"] = str(existing_state.get("last_tool") or "")
    await conn.execute(
        """
        UPDATE chat_turn_executions
        SET status = 'interrupted',
            interrupt_category = 'superseded',
            interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb) || $2::jsonb
                __TC_MERGE__
                || jsonb_build_object(
                    'elapsed_sec',
                    ROUND(EXTRACT(EPOCH FROM (NOW() - COALESCE(started_at, created_at)))::numeric, 3)
                ),
            completed_at = COALESCE(completed_at, NOW()),
            owner_instance = NULL,
            lease_expires_at = NULL,
            updated_at = NOW(),
            error_message = COALESCE(error_message, 'superseded by newer execution')
        WHERE session_id = $1
          AND status IN ('running', 'retrying')
        """.replace("__TC_MERGE__", _diag_tool_count_merge_sql("$2")),
        session_id,
        json.dumps(_superseded_diag, ensure_ascii=False),
    )

    await _store_turn_continuation(conn, session_id)

    # 중단된 실행의 streaming_placeholder를 즉시 interrupted_partial로 승격
    # (cleanup_stale 대기 없이) — 강력 새로고침 후 버블 사라짐 방지
    _orphan_placeholders = await conn.fetch(
        "SELECT id, execution_id, content FROM chat_messages WHERE session_id = $1 AND intent = 'streaming_placeholder'",
        session_id,
    )
    for _oph in _orphan_placeholders:
        _oph_content = _oph["content"] or ""
        try:
            _oph_eid = _oph["execution_id"]
        except (KeyError, IndexError):
            _oph_eid = None
        # 도구만 돌고 본문이 없는 턴은 "보존된 내용이 없습니다" 대신 작업 요약을 남긴다.
        _oph_tools, _oph_last_tool = _resolve_turn_tool_work(session_id, _oph_eid, _oph_content)
        # 위 supersede UPDATE 는 tool_count 를 GREATEST 로 병합하므로 기록값이 보존돼 있다.
        _oph_rec = await _recorded_turn_work(conn, _oph["id"])
        _oph_tools = max(int(_oph_tools or 0), int(_oph_rec["tool_count"] or 0))
        _oph_last_tool = _oph_last_tool or _oph_rec["last_tool"]
        _cleaned = _format_stale_placeholder_content(
            _oph_content,
            superseded=True,
            tool_count=_oph_tools,
            last_tool=_oph_last_tool,
            work_extra={
                "recent_tools": _oph_rec["recent_tools"],
                "elapsed_sec": _oph_rec["elapsed_sec"],
                "last_result": _oph_rec["last_result"],
            },
        )
        if _oph_eid:
            await conn.execute(
                """
                UPDATE chat_turn_executions
                SET interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb) || $2::jsonb
                    __TC_MERGE__
                WHERE id = $1
                  AND interrupt_category = 'superseded'
                """.replace("__TC_MERGE__", _diag_tool_count_merge_sql("$2")),
                _oph_eid,
                json.dumps(
                    {"tool_count": int(_oph_tools), "last_tool": _oph_last_tool},
                    ensure_ascii=False,
                ),
            )
        await conn.execute(
            """
            UPDATE chat_messages
            SET intent = 'interrupted_partial',
                model_used = 'interrupted',
                is_hidden = FALSE,
                content = $2,
                edited_at = NOW()
            WHERE id = $1
            """,
            _oph["id"],
            _cleaned,
        )

    execution_row = await conn.fetchrow(
        """
        INSERT INTO chat_turn_executions (
            session_id,
            user_message_id,
            requested_model,
            actual_model,
            status,
            owner_instance,
            owner_epoch,
            heartbeat_at,
            lease_expires_at,
            started_at,
            created_at,
            updated_at
        )
        VALUES (
            $1, $2, $3, $3, 'running', $4, 1, NOW(),
            NOW() + ($5::int * INTERVAL '1 second'), NOW(), NOW(), NOW()
        )
        RETURNING id, owner_epoch
        """,
        session_id,
        user_message_id,
        requested_model,
        _EXECUTION_OWNER_INSTANCE,
        _EXECUTION_LEASE_SECONDS,
    )
    execution_id = execution_row["id"]
    _execution_owner_epochs[str(execution_id)] = int(execution_row["owner_epoch"])
    if response_mode:
        await _persist_execution_response_mode(conn, execution_id, response_mode)
    await conn.execute(
        "UPDATE chat_sessions SET current_execution_id = $2, updated_at = NOW() WHERE id = $1",
        session_id,
        execution_id,
    )
    return str(execution_id)


async def _persist_execution_response_mode(conn: Any, execution_id: Any, response_mode: str) -> None:
    """execution 의 응답 모드를 남긴다. 재개·재생성·이어가기·MCP 브리지가 이 값을 읽는다.

    plan 은 저장하지 못하면 예외를 그대로 올려 턴을 시작하지 않는다 — 저장 없이 진행하면
    재개·재생성·브리지가 이 턴을 quality 로 읽어 실행 제한이 사라진다. fast/quality 는
    저장이 실패해도 턴을 계속한다(읽는 쪽이 NULL 을 quality 로 본다).
    """
    try:
        async with conn.transaction():
            await conn.execute(
                "UPDATE chat_turn_executions SET response_mode = $2 WHERE id = $1",
                execution_id,
                response_mode,
            )
    except Exception as exc:
        logger.warning(
            "execution_response_mode_persist_failed execution=%s mode=%s error=%s",
            str(execution_id)[:8], response_mode, str(exc)[:120],
        )
        if response_mode == _RESPONSE_MODE_PLAN:
            raise


async def _load_execution_response_mode(execution_id: Any) -> Optional[str]:
    """저장된 execution 응답 모드. 기록이 없으면 None(= 호출측이 quality 로 취급).

    조회가 실패하면 plan 을 돌려준다(fail-closed): 저장된 모드를 모르는 채 quality 로
    재개하면 계획만 턴의 실행 제한이 사라진다. 컬럼이 아직 없는 DB 는 plan 턴이 있을 수 없으므로 None.
    """
    if not execution_id:
        return None
    try:
        execution_uuid = uuid.UUID(str(execution_id))
    except (TypeError, ValueError, AttributeError):
        return None
    try:
        async with get_pool().acquire() as conn:
            value = await conn.fetchval(
                "SELECT response_mode FROM chat_turn_executions WHERE id = $1",
                execution_uuid,
            )
    except Exception as exc:
        if _plan_mode_guard.is_missing_mode_column_error(exc):
            return None
        logger.warning(
            "execution_response_mode_load_failed execution=%s error=%s -> plan(fail-closed)",
            str(execution_id)[:8], str(exc)[:120],
        )
        return _RESPONSE_MODE_PLAN
    return value if value in _VALID_RESPONSE_MODES else None


async def get_execution(execution_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_execution")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT te.*
              FROM chat_turn_executions te
              JOIN chat_sessions s ON s.id = te.session_id
             WHERE te.id = $1
               AND s.tenant_id = $2
            """,
            uuid.UUID(execution_id),
            tenant_uuid,
        )
        return _row_to_dict(row) if row else None


async def get_current_execution(session_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_current_execution")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT te.*
              FROM chat_sessions s
              JOIN chat_turn_executions te
                ON te.id = COALESCE(
                    s.current_execution_id,
                    (
                        SELECT te_latest.id
                          FROM chat_turn_executions te_latest
                         WHERE te_latest.session_id = s.id
                           AND te_latest.status IN ('running', 'retrying')
                         ORDER BY te_latest.updated_at DESC
                         LIMIT 1
                    )
                )
             WHERE s.id = $1
               AND s.tenant_id = $2
            """,
            uuid.UUID(session_id),
            tenant_uuid,
        )
        return _row_to_dict(row) if row else None


def _strip_streaming_progress_markers(content: str) -> str:
    """사용자에게 의미 있는 응답 본문만 남기기 위해 진행/재시도 마커를 제거한다."""
    if not content:
        return ""

    kept: list[str] = []
    for line in str(content).splitlines():
        stripped = line.strip()
        if not stripped:
            if kept and kept[-1] != "":
                kept.append("")
            continue
        if stripped.startswith("⏳ _") and ("생성 중" in stripped or "응답을 생성" in stripped):
            continue
        if stripped.startswith("⚠️ _") and any(
            token in stripped
            for token in (
                "연결이 일시 중단",
                "자동 재시도",
                "Codex Relay timeout",
                "API rate limit",
                "응답 생성이 중단",
            )
        ):
            continue
        kept.append(line)

    return "\n".join(kept).strip()


def _has_meaningful_partial_content(content: str) -> bool:
    """복구할 가치가 있는 실제 응답 내용이 있는지 판정한다."""
    return bool(_strip_streaming_progress_markers(content))


def _looks_terminal_interrupt_content(content: str) -> bool:
    """중단된 응답 버블이 메모리 상태에서 계속 streaming으로 노출되는 것을 막는다."""
    # Diagnostic prose may quote these words while its producer is still alive.
    # Only recognize the exact system-generated footer, never a substring.
    return str(content or "").rstrip().endswith(_INTERRUPT_MARKER)


_OHVIS_REACTION_PLACEHOLDER_MARKERS = (
    _INTERRUPT_MARKER_SUPERSEDED,
    _INTERRUPT_MARKER_EXHAUSTED,
    _INTERRUPT_MARKER_PROVIDER,
    _INTERRUPT_MARKER_STOPPED,
    _INTERRUPT_MARKER_GENERIC,
    _RESUME_FAIL_SUFFIX,
    _RESUME_FAIL_SUFFIX_ALT,
)


def _is_progress_or_interrupt_only(content: str) -> bool:
    """오비스 트리거 회신으로 채택하기 전 필터(AADS-OHVIS-CONSOLE-SESSION-ROUTING-P0).

    ⏳ 진행 중 · ⚠️ 중단 안내만 있는 메시지는 CEO 지시에 대한 답이 아니다 —
    실측 사고에서는 세션이 바쁠 때 "[Pipeline Runner] 작업 시작…" 같은 다른
    자동 메시지가 마지막 assistant 메시지가 되어 그대로 답변처럼 표시됐다.
    """
    text = _strip_streaming_progress_markers(content)
    for marker in _OHVIS_REACTION_PLACEHOLDER_MARKERS:
        text = text.replace(marker, "").strip()
    if not text:
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return bool(lines) and all(ln.startswith(("⏳", "⚠️")) for ln in lines)


def _current_asyncio_task_or_none():
    try:
        return _heartbeat_asyncio.current_task()
    except RuntimeError:
        return None


def _get_positive_env_int(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid_env_int name=%s raw=%r default=%s",
            name,
            raw,
            default,
        )
        return default
    if value < minimum:
        logger.warning(
            "env_int_below_minimum name=%s value=%s minimum=%s using_default=%s",
            name,
            value,
            minimum,
            default,
        )
        return default
    return value


def get_stale_placeholder_timeout_sec() -> int:
    return _get_positive_env_int(
        "STALE_PLACEHOLDER_TIMEOUT_SEC",
        _STALE_PLACEHOLDER_TIMEOUT_SEC_DEFAULT,
        minimum=60,
    )


def get_stale_cleanup_interval_sec() -> int:
    return _get_positive_env_int(
        "STALE_CLEANUP_INTERVAL_SEC",
        _STALE_CLEANUP_INTERVAL_SEC_DEFAULT,
        minimum=30,
    )


def get_active_stream_hard_timeout_sec() -> int:
    return _get_positive_env_int(
        "AADS_ACTIVE_STREAM_HARD_TIMEOUT_SEC",
        _ACTIVE_STREAM_HARD_TIMEOUT_SEC_DEFAULT,
        minimum=600,
    )


def get_stream_absolute_ceiling_sec() -> int:
    """어떤 근거로도 넘길 수 없는 상한.

    도구가 돌고 있으면 살려두기로 했으므로(아래 `_stream_looks_alive`),
    진짜 폭주를 잡을 마지막 선이 필요하다. 하트비트는 모델·도구 대기 중에도
    갱신되므로 "살아 있음" 만으로는 영원히 살 수 있다.
    """
    return _get_positive_env_int(
        "AADS_ACTIVE_STREAM_ABSOLUTE_CEILING_SEC",
        _ACTIVE_STREAM_ABSOLUTE_CEILING_SEC_DEFAULT,
        minimum=1200,
    )


def _stream_looks_alive(idle_seconds: Optional[int]) -> bool:
    """방금까지 움직이고 있었나.

    옛 규칙은 "눈에 보이는 본문이 있을 것" 이었다. 그래서 계속 도구만 돌던
    턴은 `content_len=0` 이라 예외를 못 받고, **idle=31초 — 31초 전까지
    멀쩡히 움직이던 턴이** 상한에서 잘렸다(2026-09-15 08:42, #310 주도).
    조사가 길수록 보고 직전에 잘리는 구조였다.

    살아 있음의 근거는 글자가 아니라 **최근 활동**이다.
    """
    if idle_seconds is None:
        return False
    return int(idle_seconds) < _STREAM_LIVENESS_IDLE_SEC


def _diagnostic_token(value: Any, *, limit: int = 80) -> str:
    text = re.sub(r"\s+", "_", str(value or "")).strip("_")
    return text[:limit] if text else "-"


def _stream_interrupt_diagnostic_reason(
    base_reason: str,
    state: Optional[Dict[str, Any]] = None,
    *,
    age_seconds: Optional[int] = None,
    timeout_sec: Optional[int] = None,
) -> str:
    """Build a compact reason that can be stored in chat_turn_executions.error_message."""
    state = state or {}
    now = _bg_time.monotonic()
    started_at = float(state.get("started_at") or 0)
    last_event_at = float(state.get("last_event_at") or started_at or 0)
    age = int(age_seconds if age_seconds is not None else (now - started_at if started_at else 0))
    idle = int(now - last_event_at) if last_event_at else 0
    content_len = len(_strip_streaming_progress_markers(state.get("content", "") or ""))
    parts = [
        str(base_reason),
        f"age={age}s",
        f"idle={idle}s",
        f"timeout={int(timeout_sec)}s" if timeout_sec is not None else "",
        f"tool_count={int(state.get('tool_count') or 0)}",
        f"last_tool={_diagnostic_token(state.get('last_tool'))}",
        f"content_len={content_len}",
        f"saw_done={bool(state.get('saw_done_event'))}",
        f"first_response={bool(state.get('first_response_at'))}",
        f"last_event={_diagnostic_token(state.get('last_event_type'))}",
        f"client_gone={bool(state.get('client_gone'))}",
        f"queue_drops={int(state.get('_sse_queue_drop_count') or 0)}",
    ]
    return " ".join(part for part in parts if part)[:1000]


def _producer_interruption_diagnostic_reason(state: Dict[str, Any]) -> str:
    """Preserve the top-level producer exit while exposing the concrete subreason."""
    raw_reason = (
        str(state.get("_producer_exception_type") or "")
        or str(state.get("_producer_incomplete_exit") or "")
        or ("rate_limited" if state.get("_rate_limited") else "")
        or "missing_done_event"
    )
    if raw_reason in _STREAM_ANSWER_FAILURE_NOTICES:
        return raw_reason
    if raw_reason.startswith("background_producer_incomplete_exit"):
        base_reason = raw_reason
    else:
        base_reason = f"background_producer_incomplete_exit:{_diagnostic_token(raw_reason, limit=120)}"
    return _stream_interrupt_diagnostic_reason(base_reason, state)


def _parse_interrupt_diagnostic_reason(reason: str) -> Dict[str, Any]:
    """Extract compact key/value fields from chat_turn_executions.error_message."""
    text = str(reason or "")
    head = text.split(" ", 1)[0]
    group, _, subreason = head.partition(":")
    details: Dict[str, Any] = {
        "interruption_reason_group": group[:160],
    }
    if subreason:
        details["interruption_subreason"] = subreason[:160]
    for token in text.split()[1:]:
        key, sep, value = token.partition("=")
        if sep != "=" or not key:
            continue
        if value in ("True", "False"):
            details[f"interrupted_{key}"] = value == "True"
        elif value.endswith("s") and value[:-1].isdigit():
            details[f"interrupted_{key}_seconds"] = int(value[:-1])
        elif value.isdigit():
            details[f"interrupted_{key}"] = int(value)
        else:
            details[f"interrupted_{key}"] = value[:160]
    return details


def _build_interruption_diagnostics(
    *,
    reason: str,
    category: str,
    partial_content: str = "",
    placeholder_id: Optional[str] = None,
    delete_empty_placeholder: bool = False,
    superseded: bool = False,
    auto_resume_scheduled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build query-friendly interruption diagnostics for chat_turn_executions."""
    clean_partial = _strip_streaming_progress_markers(partial_content or "")
    resolved_category = _classify_interruption_reason(
        reason,
        fallback=str(category or "unknown")[:80],
    )
    details: Dict[str, Any] = {
        "schema_version": 1,
        "reason": str(reason or "")[:500],
        "category": resolved_category,
        "partial_len": len(clean_partial),
        "has_placeholder": bool(placeholder_id),
        "interrupted_partial_len": len(clean_partial),
        "interrupted_has_placeholder": bool(placeholder_id),
        "delete_empty_placeholder": bool(delete_empty_placeholder),
        "superseded": bool(superseded),
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    if auto_resume_scheduled is not None:
        details["auto_resume_scheduled"] = bool(auto_resume_scheduled)
    details.update(_parse_interrupt_diagnostic_reason(str(reason or "")))
    details["category"] = resolved_category
    return details


def _format_interruption_notice(
    reason: str,
    *,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> str:
    """Create a visible final notice when an execution ends without report content."""
    if reason in _STREAM_ANSWER_FAILURE_NOTICES:
        return _STREAM_ANSWER_FAILURE_NOTICES[reason]
    details = diagnostics or {}
    category = str(details.get("category") or _classify_interruption_reason(reason))
    partial_len = int(details.get("partial_len") or 0)
    clean_reason = str(reason or "unknown")[:500]
    return (
        "⚠️ 응답 생성이 중단되어 최종 보고를 완료하지 못했습니다.\n\n"
        "**진단**\n"
        f"- 중단 분류: `{category}`\n"
        f"- 상세 사유: `{clean_reason}`\n"
        f"- 보존된 부분 응답: {partial_len}자\n\n"
        "**검증/보고 원칙**\n"
        "- 브라우저 E2E, 로그인, 캡처가 실패한 작업은 API 상태코드, 헬스체크, 프로세스 확인으로 폴백 검증 후 재보고해야 합니다.\n"
        "- 화면 확인이 필수인 작업은 브라우저 접속 또는 스크린샷 근거가 없으면 완료로 보고하지 않습니다."
    )


async def _resolve_stream_execution_binding(
    conn,
    session_id: uuid.UUID,
    *,
    execution_id: Optional[uuid.UUID] = None,
    placeholder_id: Optional[uuid.UUID] = None,
) -> tuple[Optional[uuid.UUID], Optional[uuid.UUID]]:
    """Find the execution/placeholder pair for partial stream preservation."""
    resolved_eid = execution_id
    resolved_pid = placeholder_id

    if resolved_pid and not resolved_eid:
        resolved_eid = await conn.fetchval(
            "SELECT execution_id FROM chat_messages WHERE id = $1",
            resolved_pid,
        )

    if not resolved_eid:
        resolved_eid = await conn.fetchval(
            """
            WITH candidates AS (
                SELECT current_execution_id AS id, 0 AS priority
                FROM chat_sessions
                WHERE id = $1
                  AND current_execution_id IS NOT NULL
                UNION ALL
                SELECT id, 1 AS priority
                FROM chat_turn_executions
                WHERE session_id = $1
                  AND status IN ('running', 'retrying')
                  AND completed_at IS NULL
            )
            SELECT te.id
            FROM candidates c
            JOIN chat_turn_executions te ON te.id = c.id
            WHERE te.session_id = $1
              AND te.status IN ('running', 'retrying')
              AND te.completed_at IS NULL
            ORDER BY c.priority ASC, te.updated_at DESC NULLS LAST, te.started_at DESC
            LIMIT 1
            """,
            session_id,
        )

    if resolved_eid and not resolved_pid:
        resolved_pid = await conn.fetchval(
            """
            SELECT id
            FROM chat_messages
            WHERE execution_id = $1
              AND intent = 'streaming_placeholder'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            resolved_eid,
        )

    if not resolved_pid:
        resolved_pid = await conn.fetchval(
            """
            SELECT id
            FROM chat_messages
            WHERE session_id = $1
              AND intent = 'streaming_placeholder'
              AND ($2::uuid IS NULL OR execution_id = $2)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            session_id,
            resolved_eid,
        )

    return resolved_eid, resolved_pid


async def _mark_orphan_stream_placeholder(
    conn,
    session_id: uuid.UUID,
    *,
    placeholder_id: Optional[uuid.UUID] = None,
    content: str = "",
    reason: str = "orphan_placeholder_no_execution",
) -> Optional[asyncpg.Record]:
    target_id = placeholder_id
    if not target_id:
        target_id = await conn.fetchval(
            """
            SELECT id
            FROM chat_messages
            WHERE session_id = $1
              AND intent = 'streaming_placeholder'
              AND execution_id IS NULL
            ORDER BY created_at DESC
            LIMIT 1
            """,
            session_id,
        )
    if not target_id:
        return None

    payload = {
        "interruption_reason": reason,
        "orphan_placeholder_no_execution": True,
        "orphan_content_len": len(_strip_streaming_progress_markers(content or "")),
    }
    if content:
        return await conn.fetchrow(
            """
            UPDATE chat_messages
            SET content = $1,
                quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb,
                edited_at = NOW()
            WHERE id = $3
            RETURNING id, created_at::text AS created_at_text
            """,
            content,
            json.dumps(payload),
            target_id,
        )
    return await conn.fetchrow(
        """
        UPDATE chat_messages
        SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $1::jsonb,
            edited_at = NOW()
        WHERE id = $2
        RETURNING id, created_at::text AS created_at_text
        """,
        json.dumps(payload),
        target_id,
    )


def _log_stream_producer_exit(
    session_id: str,
    state: Dict[str, Any],
    *,
    reason: str,
    level: int = logging.WARNING,
) -> None:
    clean_content = _strip_streaming_progress_markers(state.get("content", "") or "")
    logger.log(
        level,
        (
            "stream_producer_exit "
            "session_id=%s execution_id=%s reason=%s content_len=%s "
            "last_event_type=%s saw_done_event=%s client_gone=%s queue_drops=%s "
            "tool_count=%s last_tool=%s first_response=%s last_event_id=%s"
        ),
        str(session_id),
        str(state.get("execution_id") or ""),
        _diagnostic_token(reason),
        len(clean_content),
        _diagnostic_token(state.get("last_event_type")),
        bool(state.get("saw_done_event")),
        bool(state.get("client_gone")),
        int(state.get("_sse_queue_drop_count") or 0),
        int(state.get("tool_count") or 0),
        _diagnostic_token(state.get("last_tool")),
        bool(state.get("first_response_at")),
        _diagnostic_token(state.get("last_event_id")),
    )


_COMPLETION_SIGNAL_MARKERS = (
    "최종 보고", "최종 결과", "결과 보고", "완료 보고", "수행 내역",
    "작업 완료", "현재 작업은 완료", "미완료/주의", "다음 단계",
    "커밋 완료", "배포 완료", "푸시 완료", "검증 완료", "테스트 완료",
)


def _has_completion_signal(text: str) -> bool:
    """모델이 스스로 마무리를 선언한 흔적이 있는가."""
    clean = _strip_streaming_progress_markers(text or "")
    if len(clean.strip()) <= 400:
        return False
    return any(sig in clean for sig in _COMPLETION_SIGNAL_MARKERS)


def _looks_like_incomplete_progress_tail(text: str) -> bool:
    clean = _strip_streaming_progress_markers(text or "").strip()
    if not clean:
        return True
    # 충분한 길이 + 완료 신호가 있으면 진행형 꼬리가 있어도 완료로 인정
    _COMPLETION_SIGNALS = (
        "최종 보고", "최종 결과", "결과 보고", "완료 보고",
        "수행 내역", "현재 작업은 완료", "작업 완료",
        "미완료/주의", "다음 단계", "→ 다음",
        "커밋 완료", "배포 완료", "푸시 완료",
        "현재 작업은 완료되었습니다",
    )
    if len(clean) > 400 and any(sig in clean for sig in _COMPLETION_SIGNALS):
        return False
    tail = clean[-600:]
    # 동사를 열거하지 않고 어미로 판정한다. 열거 방식은 새 동사가 나올 때마다 뚫렸다 —
    # 2026-09-12 에 "…병렬로 수집하겠습니다." 가 목록에 없어 통과했고, 그 턴은 최종
    # 산출물 없이 완료로 기록되었다. 한국어에서 "~하겠습니다/~겠습니다/~중입니다" 는
    # 의도·진행을 뜻하므로, 마지막 문장이 여기서 끝나면 아직 하지 않은 것이다.
    progress_tail = re.search(
        r"(?:하겠습니다|하겠습니|하겠|겠습니다|중입니다|하는 중|진행 중)\s*[.!\u2026]?\s*$",
        tail,
    )
    if progress_tail:
        return True
    if re.search(
        r"(?:확인|조회|점검|분석|파악|조사|검토|진행|실행|처리|수정|패치|적용|반영|준비|빌드|배포|기다리)"
        r"\s*(?:하겠습니다|중입니다)\.?\s+.{1,80}$",
        tail,
    ):
        return True
    if re.search(
        r"(?:확인|조회|점검|분석|파악|조사|검토|진행|실행|처리|수정|패치|적용|반영|준비|로드)"
        r"(?:합니다|중입니다)\.?\s+.{1,100}(?:합니다|하겠습니다)\.?\s*$",
        tail,
    ):
        return True
    if re.search(
        r"(?:병렬로|순차적으로|순차로|동시에)\s*.{0,80}"
        r"(?:진행|실행|시작|처리|조회|확인|실측)"
        r"(?:하겠습니다|합니다|중입니다)\.?\s*$",
        tail,
    ):
        return True
    if re.search(r"```[a-z]*\n(?:(?!```).)*$", tail, re.DOTALL):
        return True
    if len(clean) < 2000 and re.search(r"[가-힣a-zA-Z0-9]{1,4}$", tail) and not re.search(r"[.!?다요함됨임음]\s*$", tail):
        return True
    return bool(
        re.search(r"(?:⏳|생성 중|응답 생성 중|조회 중|확인 중)\s*\.{0,3}\s*$", tail)
    )


_PROGRESS_STRIP_RE = re.compile(
    r'^(?:(?:확인하겠습니다|실측하겠습니다|실측합니다|조회하겠습니다|조회합니다|'
    r'진행하겠습니다|시작합니다|'
    r'병렬로\s*(?:실측|조회|확인|진행|수집)\w*|'
    r'도구를?\s*(?:로드|호출)\w*|'
    r'먼저\s+[^\n]{0,60}(?:하겠습니다|합니다))'
    r'[.。]?\s*)+',
    re.MULTILINE,
)


_GLUED_SENTENCE_BOUNDARY_RE = re.compile(
    r'((?:다|요|음|함|됨|임)\.)(?=[가-힣"✅⚠️❌🔄#])'
)
_GLUED_CONCLUSION_LEAD_RE = re.compile(
    r'((?:다|요|음|함|됨|임)[.!])[ \t]+(?=(?:✅|⚠️|❌|🔄)\s*\*\*|#{1,4}\s)'
)
_CONCLUSION_START_RE = re.compile(
    r'^(?:(?:✅|⚠️|❌|🔄)\s*|#{1,4}\s+|\*\*\[?(?:결론|요약|핵심|판정)|1\.\s*\*\*(?:결론|요약|수행))'
)
_PRE_TOOL_NARRATION_HINT_RE = re.compile(
    r'(?:하겠습니다|드리겠습니다|확인합니다|진행합니다|조회합니다|살펴보겠습니다|'
    r'대조하겠습니다|점검하겠습니다|파악하겠습니다|분석하겠습니다|분리하겠습니다|'
    r'대조해야\s*합니다|확인됐습니다|필요합니다|하지\s*않습니다)\s*[.!]?\s*$'
)


def _normalize_glued_paragraph_breaks(text: str) -> str:
    if not text:
        return ""
    normalized = _GLUED_SENTENCE_BOUNDARY_RE.sub(r'\1\n\n', text)
    normalized = _GLUED_CONCLUSION_LEAD_RE.sub(r'\1\n\n', normalized)
    return normalized


def _separate_pre_tool_narration(
    content: str,
    thinking_summary: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """도구 호출 단계마다 누적된 상단 중간 진행 독백(Pre-tool narration)을 본문에서 분리해
    thinking_summary(사고 과정/진행 경과 접기 영역)로 이동시키고, 본문 첫 줄에 핵심 결론과 표가 바로 노출되게 한다.
    """
    if not content or not _preserve_realtime_response_enabled():
        return content, thinking_summary
    normalized = _normalize_glued_paragraph_breaks(content).strip()
    if not normalized:
        return content, thinking_summary

    lines = normalized.splitlines()
    conclusion_line_idx: Optional[int] = None
    for idx, raw_line in enumerate(lines):
        if idx == 0:
            continue
        stripped_line = raw_line.strip()
        if not stripped_line:
            continue
        if _CONCLUSION_START_RE.match(stripped_line):
            conclusion_line_idx = idx
            break

    if conclusion_line_idx is None:
        return normalized, thinking_summary

    leading_text = "\n".join(lines[:conclusion_line_idx]).strip()
    main_body = "\n".join(lines[conclusion_line_idx:]).strip()
    if not leading_text or len(main_body) < 80 or len(leading_text) > 1200:
        return normalized, thinking_summary
    if "```" in leading_text or "|---" in leading_text or "| ---" in leading_text:
        return normalized, thinking_summary

    leading_paras = [p.strip() for p in re.split(r'\n\s*\n', leading_text) if p.strip()]
    if not leading_paras or len(leading_paras) > 5:
        return normalized, thinking_summary
    if not any(_PRE_TOOL_NARRATION_HINT_RE.search(p) for p in leading_paras):
        return normalized, thinking_summary

    narration_block = "[진행 경과]\n" + "\n".join(f"- {p}" for p in leading_paras)
    if thinking_summary and thinking_summary.strip():
        if narration_block not in thinking_summary:
            merged_thinking = f"{narration_block}\n\n{thinking_summary.strip()}"[:2000]
        else:
            merged_thinking = thinking_summary
    else:
        merged_thinking = narration_block[:2000]
    return main_body, merged_thinking


_RECOMMENDATION_KEYWORD_RE = re.compile(
    r'(?:권장안|권장\s*조치|권장\s*방안|추천안|추천\s*방안|1순위\s*권장|→\s*권장)',
    re.IGNORECASE,
)
_RECOMMENDATION_REASON_RE = re.compile(
    r'(?:권장\s*사유|추천\s*사유|선정\s*사유|사유\s*[:：\-—]|이유\s*[:：\-—]|근거\s*[:：\-—]|기대\s*효과)',
    re.IGNORECASE,
)
_MULTIPLE_OPTION_MARKER_RE = re.compile(
    r'(?:(?:^|\n)\s*(?:[-*]\s*|\d+\.\s*|#{1,4}\s*)?(?:\*\*)?(?:[A-C]안|[1-3]안|방안\s*[1-3]|옵션\s*[1-3]))',
)
_RECOMMENDATION_USER_TRIGGERS: tuple[str, ...] = (
    "보고",
    "분석",
    "진단",
    "점검",
    "검수",
    "문제점",
    "개선",
    "권장",
    "대안",
    "방안",
    "비교",
    "제안",
    "설계",
    "기획",
    "어떻게",
)
_RECOMMENDATION_REQUIRED_INTENTS: frozenset[str] = frozenset({
    "report",
    "audit",
    "diagnosis",
    "debug",
    "error_analysis",
    "analysis",
    "complex_analysis",
    "cto_code_analysis",
    "cto_verify",
    "cto_impact",
    "cto_strategy",
})


def _has_recommendation_with_reason(text: str) -> bool:
    """응답 본문에 권장안(추천 조치)과 권장 사유(근거)가 함께 포함되어 있는지 판별한다."""
    body = (text or "").strip()
    if not body:
        return False
    has_rec = bool(_RECOMMENDATION_KEYWORD_RE.search(body))
    has_reason = bool(_RECOMMENDATION_REASON_RE.search(body))
    if has_rec and has_reason:
        return True
    # '권장안: ... (이유/왜냐하면/기대효과 ...)' 처럼 한 문단 안에 서술형 사유가 포함된 경우
    if has_rec and any(tok in body for tok in ("기대효과", "리스크", "안정성", "최적", "유리", "때문", "방지")):
        return True
    return False


def _requires_recommendation_with_reason(
    user_message: str,
    intent: Optional[str],
    response_text: str,
) -> bool:
    """보고·분석·점검·대안 제시 턴인지 판별한다."""
    body = (response_text or "").strip()
    if len(body) < 120:
        return False
    user_text = (user_message or "").strip()
    if _MULTIPLE_OPTION_MARKER_RE.search(body):
        return True
    normalized_intent = (intent or "").strip()
    if normalized_intent in _RECOMMENDATION_REQUIRED_INTENTS:
        return True
    return any(trigger in user_text for trigger in _RECOMMENDATION_USER_TRIGGERS)


async def _synthesize_missing_recommendation_block(
    user_message: str,
    response_text: str,
    *,
    intent: Optional[str] = None,
) -> str:
    """보고/분석 응답에 권장안 및 권장 사유가 누락된 경우, 원문을 훼손하지 않고 하단에 덧붙일
    2~4줄짜리 '권장안 및 권장 사유' 블록을 생성한다.
    """
    import asyncio
    from app.core.anthropic_client import call_llm_with_fallback

    system_prompt = (
        "당신은 AADS CEO 기술 보고 보조기입니다.\n"
        "주어진 [사용자 요청]과 [AI 응답 본문]의 사실관계만 바탕으로, 하단에 덧붙일 "
        "'권장안'과 '권장 사유' 블록만 2~4줄로 간결하게 작성하세요.\n"
        "절대 규칙:\n"
        "1. 본문에 없는 수치·커밋·서버 상태를 날조하지 마세요.\n"
        "2. 반드시 아래 마크다운 형식을 그대로 사용하세요:\n"
        "### 💡 권장안 및 사유\n"
        "- **권장안**: (가장 우선 수행할 1순위 조치 또는 선택지 1~2문장)\n"
        "- **권장 사유**: (왜 이 방안이 최적인지 기술적·운영적 근거, 기대효과, 리스크 최소화 측면 1~2문장)\n"
        "3. 인사말이나 서론 없이 위 블록만 출력하세요."
    )
    prompt_user = (
        f"[인텐트]\n{intent or 'report'}\n\n"
        f"[사용자 요청]\n{(user_message or '').strip()[:800]}\n\n"
        f"[AI 응답 본문]\n{(response_text or '').strip()[-3500:]}"
    )
    # 역할이 DB 에서 비활성(0건)이면 LLM 을 호출하지 않고 추천 블록을 생략한다.
    # (model=None 을 넘기면 call_llm_with_fallback 이 bg_haiku_model 로 채워 다른 역할 모델이 호출된다.)
    # DB 조회 실패 시에는 role_scalar_async 가 시드 값을 돌려주므로 비어 있지 않다.
    _synth_model = await _mr.role_scalar_async("recommendation_synth_model")
    if not _synth_model:
        logger.info("recommendation_block_synthesis_skipped: role recommendation_synth_model disabled")
        return ""
    try:
        synthesized = await asyncio.wait_for(
            call_llm_with_fallback(
                prompt=prompt_user,
                system=system_prompt,
                model=_synth_model,
                max_tokens=350,
                fallback_models=await _mr.role_list_async("recommendation_synth_fallback_models"),
            ),
            timeout=float(os.getenv("AADS_RECOMMENDATION_SYNTH_TIMEOUT_SEC", "12")),
        )
    except Exception as exc:
        logger.warning("recommendation_block_synthesis_failed: %s", str(exc)[:160])
        return ""

    cleaned = _clean_assistant_final_content(synthesized or "").strip()
    if not cleaned or not _has_recommendation_with_reason(cleaned):
        return ""
    return cleaned


def _clean_assistant_final_content(content: str) -> str:
    clean_content = content or ""
    if clean_content:
        for tag in ("function_calls", "function_response", "function_results", "tool_results", "tool_call", "tool_response"):
            clean_content = re.sub(rf'<{tag}>.*?</{tag}>', '', clean_content, flags=re.DOTALL)
            clean_content = re.sub(rf'<{tag}>.*', '', clean_content, flags=re.DOTALL)
        clean_content = re.sub(r'<invoke\s+name=[^>]*>.*?</invoke>', '', clean_content, flags=re.DOTALL)
        clean_content = re.sub(r'<invoke\s+name=[^>]*>.*', '', clean_content, flags=re.DOTALL)
        clean_content = re.sub(r'\n\n⏳ _.*?_', '', clean_content, flags=re.DOTALL)
        clean_content = re.sub(r'^⏳ _[^\n]*_\s*', '', clean_content)
        clean_content = _PROGRESS_STRIP_RE.sub('', clean_content)
        if _preserve_realtime_response_enabled():
            clean_content = _normalize_glued_paragraph_breaks(clean_content)
        clean_content = clean_content.strip()
    return clean_content


def _is_empty_final_answer(content: str, used_tools: bool) -> bool:
    body = "".join(_clean_assistant_final_content(content).split())
    return not body or (used_tools and len(body) < 20)


async def _finish_stream_answer_failure(
    session_id: str, execution_id: Optional[str], reason: str, content: str,
) -> str:
    if execution_id:
        async def mark_interrupted() -> None:
            async with get_pool().acquire() as conn, conn.transaction():
                await _mark_execution_interrupted(
                    conn, session_id, execution_id, reason, partial_content=content,
                    expected_owner_epoch=_expected_execution_write_epoch(execution_id),
                )

        await _retry_background_finalize_step(
            session_id=session_id, execution_id=execution_id, step_name=reason, operation=mark_interrupted,
        )
    event = {
        "type": "error", "content": _STREAM_ANSWER_FAILURE_NOTICES[reason],
        "reason": reason, "error_type": reason, "stream_status": "interrupted", "terminal": True,
    }
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _format_recent_user_context(raw_messages: Optional[List[Dict[str, Any]]]) -> str:
    if not raw_messages:
        return ""
    user_items: List[str] = []
    for item in raw_messages[-8:]:
        if item.get("role") != "user":
            continue
        value = item.get("content") or ""
        if isinstance(value, list):
            value = "\n".join(
                str(part.get("text") or part.get("content") or "")
                for part in value
                if isinstance(part, dict)
            )
        text = str(value).strip()
        if text:
            user_items.append(text[-800:])
    return "\n\n".join(user_items[-3:])


def _customer_tenant_prompt_block(tenant_scope: Optional[Dict[str, Any]]) -> str:
    """Restrict customer tenants to their own workspace even if global AADS assets are present."""
    if not tenant_scope:
        return ""
    if str(tenant_scope.get("kind") or "").lower() != "customer":
        return ""
    tenant_name = str(tenant_scope.get("name") or "고객 작업공간").strip()
    tenant_slug = str(tenant_scope.get("slug") or "").strip()
    return (
        "\n\n<customer_tenant_scope>\n"
        f"tenant_name={tenant_name}\n"
        f"tenant_slug={tenant_slug}\n"
        "이 사용자는 AADS 내부 운영자/CEO가 아니라 고객 tenant 사용자다.\n"
        "답변은 반드시 현재 tenant의 프로젝트, 팀원, 사용량, 아티팩트, 아젠다 범위로 제한한다.\n"
        "AADS 내부 프로젝트(AADS/KIS/GO100/SF/NTV2/NAS), 서버 운영, CEO 의사결정, 내부 러너/배포 현황은 기본 안내로 제공하지 않는다.\n"
        "사용자가 '프로젝트'라고 말하면 내부 6개 프로젝트가 아니라 이 tenant의 프로젝트를 의미한다.\n"
        "사용법 문의에는 가입 후 첫 사용 흐름, 채팅 작성법, 아티팩트 확인, 팀원 초대, 권한 역할, 사용량 확인을 안내한다.\n"
        "</customer_tenant_scope>"
    )


async def _rewrite_incomplete_final_report_once(
    content: str,
    *,
    session_id: uuid.UUID,
    execution_id: Optional[uuid.UUID],
    raw_messages: Optional[List[Dict[str, Any]]],
    tools_called: List[Dict[str, Any]],
) -> str:
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    clean_content = _clean_assistant_final_content(content)
    if (
        not _looks_like_incomplete_progress_tail(clean_content)
        or not _has_meaningful_partial_content(clean_content)
    ):
        return clean_content

    recent_user_context = _format_recent_user_context(raw_messages)
    tool_names = [
        str(item.get("name") or item.get("tool") or item.get("tool_name") or item.get("type") or "")
        for item in tools_called[-20:]
        if isinstance(item, dict)
    ]
    prompt = (
        "아래 AI 응답은 최종 저장 직전 진행형 문장으로 끝나 완료보고로 인정되지 않았습니다.\n"
        "새로운 사실을 만들지 말고, 이미 작성된 내용과 도구 실행 맥락만 사용해 CEO에게 보낼 최종 보고로 1회 재작성하세요.\n"
        "반드시 한국어 존댓말로 쓰고, 마지막 문장은 다음 작업 예고가 아니라 현재 완료/미완료 상태로 끝내세요.\n"
        "가능하면 `수행 내역`, `검증`, `미완료/주의`, `다음 단계`를 짧게 포함하세요.\n\n"
        f"[최근 사용자 지시]\n{recent_user_context or '(없음)'}\n\n"
        f"[최근 도구]\n{', '.join(tool_names) or '(없음)'}\n\n"
        f"[미완성 응답]\n{clean_content[-6000:]}"
    )
    try:
        from app.core.anthropic_client import call_llm_with_fallback

        timeout_sec = float(os.getenv("AADS_FINAL_REPORT_REWRITE_TIMEOUT_SEC", "35"))
        _rw_user_id = await _resolve_session_user_id(session_id)
        rewritten = await _heartbeat_asyncio.wait_for(
            call_llm_with_fallback(
                prompt,
                model=os.getenv("AADS_FINAL_REPORT_REWRITE_MODEL") or _mr.role_scalar("final_report_rewrite_model"),
                max_tokens=int(os.getenv("AADS_FINAL_REPORT_REWRITE_MAX_TOKENS", "1800")),
                system=(
                    "You rewrite incomplete operational chat responses into concise final reports. "
                    "Do not invent verification, commits, deployments, or measurements."
                ),
                user_id=_rw_user_id,
            ),
            timeout=timeout_sec,
        ) or ""
    except Exception as exc:
        logger.warning(
            "final_report_rewrite_failed session=%s execution=%s error=%s",
            str(session_id)[:8],
            str(execution_id or "")[:8],
            str(exc)[:160],
        )
        return clean_content

    rewritten_clean = _clean_assistant_final_content(rewritten)
    if not rewritten_clean or _looks_like_incomplete_progress_tail(rewritten_clean):
        logger.warning(
            "final_report_rewrite_rejected session=%s execution=%s original_len=%s rewritten_len=%s tail=%r",
            str(session_id)[:8],
            str(execution_id or "")[:8],
            len(clean_content),
            len(rewritten_clean or ""),
            (rewritten_clean or "")[-180:],
        )
        return clean_content

    logger.info(
        "final_report_rewrite_applied session=%s execution=%s original_len=%s rewritten_len=%s",
        str(session_id)[:8],
        str(execution_id or "")[:8],
        len(clean_content),
        len(rewritten_clean),
    )
    return rewritten_clean


def _get_live_streaming_session_ids() -> set[str]:
    """지금 응답을 만들고 있는 세션. **이 프로세스 기준이다.**

    정리 작업이 살아 있는 턴을 죽이지 않게 막는 방패인데, 프로세스 메모리라
    **슬롯이 바뀌면 통째로 빈다.** 블루/그린 컷오버 뒤 새 슬롯에서는 돌고
    있던 턴이 전부 "멈춘 것" 으로 보인다.

    DB 하트비트를 함께 보는 `_live_session_ids_with_db()` 를 쓴다.
    """
    active_sessions = {
        sid for sid, task in list(_active_bg_tasks.items())
        if task is not None and not task.done()
    }
    active_sessions.update(
        sid for sid, state in _streaming_state.items()
        if state and not state.get("completed", False)
    )
    return active_sessions


# 하트비트가 이 시간 안에 찍혔으면 살아 있다고 본다. 슬롯이 바뀌어도
# DB 는 남아 있으므로 새 슬롯도 같은 판단을 한다.
_DB_LIVE_HEARTBEAT_SEC = int(os.getenv("DB_LIVE_HEARTBEAT_SEC", "180"))


async def _live_session_ids_with_db(conn: Any) -> set[str]:
    """프로세스 메모리 + **DB 하트비트**.

    2026-09-14. 대표님 세션(bf6f097c)의 턴이
    `force_interrupted_stale_placeholder_cleanup` 으로 죽었다. 배포로 슬롯이
    바뀌자 새 슬롯의 메모리 목록이 비었고, 돌고 있던 턴이 90초 뒤 정리
    대상이 됐다.

    같은 문제를 오늘 현황판에서도 겪었다 — `is_streaming()` 이 프로세스
    메모리라 다른 슬롯이 물으면 못 읽는다. 거기는 DB 로 바꿨는데 여기는
    안 바꿨다.

    조회가 실패하면 **메모리 목록만이라도 돌려준다.** 빈 집합을 주면
    정리 작업이 전부 죽인다 — 실패 방향이 정반대다.
    """
    live = _get_live_streaming_session_ids()
    try:
        rows = await conn.fetch(
            """
            SELECT DISTINCT session_id::text AS sid
            FROM chat_turn_executions
            WHERE status IN ('running', 'retrying')
              AND COALESCE(heartbeat_at, updated_at, created_at)
                  > NOW() - ($1 || ' seconds')::interval
            """,
            str(_DB_LIVE_HEARTBEAT_SEC),
        )
        live.update(r["sid"] for r in rows)
    except Exception as exc:
        logger.warning(
            "live_session_db_probe_failed error=%s — 메모리 목록만 사용",
            str(exc)[:160],
        )
    return live


# 진행 문구에서 도구 횟수·최근 도구를 되읽는다. _interim_save_streaming 이 쓰는
# "도구 N회 호출(중)(, 최근: X)" 형식이다. 중첩 반복 없이 한 줄씩 본다(R-BG 3항).
_PROGRESS_TOOL_RE = re.compile(r"도구 (\d+)회 호출(?: 중)?(?:, 최근: ([^)\n]+))?")


def _parse_progress_tool_info(content: str) -> tuple[int, str]:
    """placeholder 진행 문구에서 (tool_count, last_tool) 을 뽑는다. 없으면 (0, "")."""
    tool_count, last_tool = 0, ""
    for line in str(content or "").splitlines():
        if "도구" not in line:
            continue
        m = _PROGRESS_TOOL_RE.search(line)
        if m:
            tool_count = int(m.group(1))
            last_tool = (m.group(2) or "").strip()
    return tool_count, last_tool


def _resolve_turn_tool_work(
    session_id: Any,
    execution_id: Any = None,
    content: str = "",
) -> tuple[int, str]:
    """실행이 돌린 도구 횟수·최근 도구명.

    메모리 상태(_streaming_state)가 같은 실행의 것이면 그 값을, 아니면
    placeholder 진행 문구를 쓴다. 둘 다 있으면 큰 쪽을 믿는다 — 진행 문구는
    마지막 flush 시점 값이라 메모리보다 뒤처질 수 있다.
    """
    tool_count, last_tool = _parse_progress_tool_info(content)
    state = _streaming_state.get(str(session_id)) if session_id else None
    if state and (
        execution_id is None
        or (state.get("execution_id") and str(state.get("execution_id")) == str(execution_id))
    ):
        try:
            state_count = int(state.get("tool_count") or 0)
        except (TypeError, ValueError):
            state_count = 0
        if state_count >= tool_count:
            tool_count = state_count
            last_tool = str(state.get("last_tool") or "") or last_tool
    return tool_count, last_tool


def _diag_tool_count_merge_sql(param: str) -> str:
    """interruption_diagnostics 병합 시 tool_count 를 덮어쓰지 않고 큰 값을 남기는 SQL 조각.

    메모리 상태가 비어(0) 있어도 DB 에 이미 기록된 양수 tool_count 가 0 으로 내려가면 안 된다.
    ``|| $N::jsonb`` 바로 뒤에 붙인다(앞 병합이 덮은 값 대신 갱신 전 컬럼값을 읽는다).
    """
    return (
        f"|| CASE WHEN {param}::jsonb ? 'tool_count' THEN jsonb_build_object("
        "'tool_count', GREATEST("
        "COALESCE((interruption_diagnostics->>'tool_count')::int, 0), "
        f"COALESCE(({param}::jsonb->>'tool_count')::int, 0))) "
        "ELSE '{}'::jsonb END"
    )


def _superseded_work_summary_notice(
    tool_count: int,
    last_tool: str = "",
    *,
    recent_tools: Optional[List[str]] = None,
    elapsed_sec: Optional[float] = None,
    last_result: Optional[str] = None,
) -> str:
    """도구만 돌고 본문이 없는 채로 새 지시에 밀려난 턴의 안내.

    2026-09-29 실측: superseded 무본문 37건 중 다수가 100~270초 동안 도구를
    28회씩 돌린 턴이었는데 "보존된 내용이 없습니다" 만 남아 일한 흔적이 사라졌다.
    키워드 인자(기록 기반 추가 정보)가 없으면 첫 줄만 돌려준다.
    """
    recent = f"(최근: {last_tool})" if last_tool else ""
    text = (
        f"⚠️ _새 지시로 이 턴이 대체되었습니다. 여기까지 도구 {int(tool_count)}회를 "
        f"실행했고{recent}, 생성된 본문은 없습니다._"
    )
    extra: List[str] = []
    names = [str(n) for n in (recent_tools or []) if str(n or "").strip()][-5:]
    if names:
        extra.append("최근 도구: " + ", ".join(names))
    if elapsed_sec is not None:
        try:
            extra.append(f"경과 시간: {int(float(elapsed_sec))}초")
        except (TypeError, ValueError):
            pass
    if last_result:
        extra.append("마지막 결과: " + str(last_result))
    if extra:
        from app.core.secret_redact import redact_text

        text += "\n" + "\n".join(redact_text(line)[:300] for line in extra)
    return text


async def _recorded_turn_work(conn: Any, message_id: Any) -> Dict[str, Any]:
    """DB 에 기록된 턴의 도구 작업. chat_messages.tools_called 와 diagnostics.tool_count.

    반환: {tool_count(max(진단, tool_use 수)), last_tool, recent_tools, last_result, elapsed_sec}.
    조회 실패·행 없음은 0/빈 값으로 돌려 호출부가 메모리값만 쓰게 한다.
    """
    out: Dict[str, Any] = {
        "tool_count": 0, "last_tool": "", "recent_tools": [], "last_result": "", "elapsed_sec": None,
    }
    if not message_id:
        return out
    try:
        row = await conn.fetchrow(
            """
            SELECT m.tools_called AS tools_called,
                   te.interruption_diagnostics AS diag
            FROM chat_messages m
            LEFT JOIN chat_turn_executions te ON te.id = m.execution_id
            WHERE m.id = $1
            """,
            message_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("recorded_turn_work_failed message=%s error=%s", str(message_id)[:8], str(exc)[:160])
        return out
    if not row:
        return out
    try:
        diag = row["diag"]
        raw_tools = row["tools_called"]
    except (KeyError, IndexError, TypeError):
        return out
    if isinstance(diag, (str, bytes)):
        try:
            diag = json.loads(diag)
        except Exception:  # noqa: BLE001
            diag = {}
    if not isinstance(diag, dict):
        diag = {}
    try:
        diag_count = int(diag.get("tool_count") or 0)
    except (TypeError, ValueError):
        diag_count = 0
    events = normalize_tool_events(raw_tools)
    uses = [e for e in events if e.get("type") == "tool_use"]
    names = [str(e.get("tool_name") or "") for e in uses]
    results = [e for e in events if e.get("type") == "tool_result"]
    last_result = ""
    if results:
        last = results[-1]
        last_result = str(last.get("output") or last.get("result") or last.get("content") or "")
    out["tool_count"] = max(diag_count, len(uses))
    out["last_tool"] = (names[-1] if names else "") or str(diag.get("last_tool") or "")
    out["recent_tools"] = names[-5:]
    out["last_result"] = last_result
    try:
        out["elapsed_sec"] = float(diag["elapsed_sec"]) if diag.get("elapsed_sec") is not None else None
    except (TypeError, ValueError):
        out["elapsed_sec"] = None
    return out


def _format_stale_placeholder_content(
    content: str,
    *,
    superseded: bool = False,
    tool_count: Optional[int] = None,
    last_tool: str = "",
    work_extra: Optional[Dict[str, Any]] = None,
) -> str:
    clean = _strip_streaming_progress_markers(content or "")
    if _has_meaningful_partial_content(clean):
        marker = "_(응답이 중단되어 여기까지 보존되었습니다.)_"
        if marker in clean or "응답 생성이 중단" in clean:
            return clean
        return clean + "\n\n" + marker
    if superseded:
        if tool_count is None:
            tool_count, last_tool = _parse_progress_tool_info(content)
        if tool_count and tool_count > 0:
            return _superseded_work_summary_notice(
                tool_count, last_tool, **(work_extra or {})
            )
    return (
        "⚠️ _응답 생성이 중단되어 여기까지 보존된 내용이 없습니다. "
        "같은 질문으로 다시 요청할 수 있습니다._"
    )


async def cleanup_overlong_running_executions(
    *,
    timeout_sec: Optional[int] = None,
) -> Dict[str, int]:
    """Close active/running chat executions that exceeded the hard age limit.

    Stale placeholder cleanup is based on the placeholder touch time, but the
    heartbeat/interim-save path can keep edited_at fresh indefinitely. This
    guard uses execution started_at so a long-running background task cannot
    keep the chat UI in a permanent "generating" state.
    """
    if not _is_local_active_api_slot():
        return {
            "scanned": 0,
            "closed": 0,
            "cancelled_active": 0,
            "retrying_cleaned": 0,
            "timeout_sec": 0,
            "inactive_slot_skipped": 1,
        }

    timeout = (
        timeout_sec
        if timeout_sec is not None
        else get_active_stream_hard_timeout_sec()
    )
    timeout = max(int(timeout), 600)
    query_timeout = min((timeout, *_MODEL_TIMEOUT_OVERRIDES.values()))
    live_sessions = _get_live_streaming_session_ids()

    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT te.id::text AS execution_id,
                   te.session_id::text AS session_id,
                   COALESCE(ph.id, te.assistant_message_id)::text AS assistant_message_id,
                   COALESCE(ph.content, am.content, '') AS partial_content,
                   te.actual_model,
                   te.requested_model,
                   te.owner_instance,
                   te.owner_epoch,
                   (te.lease_expires_at IS NOT NULL AND te.lease_expires_at > NOW()) AS lease_valid,
                   EXTRACT(EPOCH FROM (NOW() - COALESCE(te.started_at, te.created_at)))::int AS age_seconds,
                   EXTRACT(EPOCH FROM (
                       NOW() - COALESCE(te.attempt_started_at, te.started_at, te.created_at)
                   ))::int AS attempt_age_seconds,
                   te.retry_count,
                   EXTRACT(EPOCH FROM (
                       NOW() - GREATEST(
                           COALESCE(te.heartbeat_at, te.updated_at, te.created_at),
                           COALESCE(te.updated_at, te.created_at),
                           COALESCE(ph.edited_at, ph.created_at, te.updated_at, te.created_at),
                           COALESCE(am.edited_at, am.created_at, te.updated_at, te.created_at)
                       )
                   ))::int AS idle_seconds
            FROM chat_turn_executions te
            LEFT JOIN chat_messages am
              ON am.id = te.assistant_message_id
            LEFT JOIN LATERAL (
                SELECT id, content, created_at, edited_at
                FROM chat_messages
                WHERE execution_id = te.id
                  AND intent = 'streaming_placeholder'
                ORDER BY COALESCE(edited_at, created_at) DESC
                LIMIT 1
            ) ph ON TRUE
            WHERE te.status IN ('running', 'retrying')
              AND te.completed_at IS NULL
              AND COALESCE(te.attempt_started_at, te.started_at, te.created_at)
                  < NOW() - ($1::int * INTERVAL '1 second')
            ORDER BY COALESCE(te.started_at, te.created_at) ASC
            """,
            query_timeout,
        )

        closed = 0
        cancelled_active = 0
        interrupted_execution_ids: set[str] = set()
        for row in rows:
            row_data = _row_to_dict(row)
            model_name = row_data.get("actual_model") or row_data.get("requested_model") or ""
            row_timeout = _MODEL_TIMEOUT_OVERRIDES.get(model_name, timeout)
            attempt_age = int(
                row_data.get("attempt_age_seconds")
                if row_data.get("attempt_age_seconds") is not None
                else (row_data.get("age_seconds") or 0)
            )
            total_age = int(row_data.get("age_seconds") or 0)
            if attempt_age < row_timeout and total_age < get_stream_absolute_ceiling_sec():
                continue
            session_id = row_data["session_id"]
            execution_id = row_data["execution_id"]
            if (
                row_data.get("lease_valid")
                and row_data.get("owner_instance")
                and row_data.get("owner_instance") != _EXECUTION_OWNER_INSTANCE
            ):
                logger.info(
                    "overlong_running_execution_deferred_remote_lease session=%s execution=%s owner=%s epoch=%s",
                    session_id[:8],
                    execution_id[:8],
                    str(row_data.get("owner_instance"))[:80],
                    row_data.get("owner_epoch"),
                )
                continue
            state = _streaming_state.get(session_id) or {}
            partial_content = state.get("content") or row_data.get("partial_content") or ""
            idle_seconds = int(
                row_data["idle_seconds"]
                if row_data.get("idle_seconds") is not None
                else row_timeout + 1
            )
            state_last_event_at = float(state.get("last_event_at") or state.get("updated_at") or 0)
            state_idle_seconds = int(_bg_time.monotonic() - state_last_event_at) if state_last_event_at else None
            effective_idle_seconds = (
                min(idle_seconds, state_idle_seconds)
                if state_idle_seconds is not None
                else idle_seconds
            )
            meaningful_idle_grace_sec = max(300, row_timeout)
            ceiling = get_stream_absolute_ceiling_sec()
            has_content = _has_meaningful_partial_content(partial_content)
            defer_reason = ""
            if has_content and effective_idle_seconds < meaningful_idle_grace_sec:
                defer_reason = "content"
            elif _stream_looks_alive(effective_idle_seconds):
                # 본문이 아직 없어도 도구를 돌고 있으면 살아 있는 것이다.
                defer_reason = "alive"
            if defer_reason and total_age < ceiling:
                logger.info(
                    "overlong_running_execution_deferred_%s session=%s execution=%s "
                    "attempt_age=%ss total_age=%ss idle=%ss retries=%s ceiling=%ss content_len=%s",
                    defer_reason,
                    session_id[:8],
                    execution_id[:8],
                    attempt_age,
                    total_age,
                    effective_idle_seconds,
                    row_data.get("retry_count"),
                    ceiling,
                    len(_strip_streaming_progress_markers(partial_content or "")),
                )
                continue
            if defer_reason:
                # 살아 있긴 한데 절대 상한을 넘었다. 이건 폭주로 본다.
                logger.warning(
                    "overlong_running_execution_ceiling session=%s execution=%s "
                    "total_age=%ss ceiling=%ss idle=%ss — 살아 있으나 상한 초과",
                    session_id[:8], execution_id[:8], total_age, ceiling, effective_idle_seconds,
                )
            placeholder_id = row_data.get("assistant_message_id")
            reason = _stream_interrupt_diagnostic_reason(
                f"active_stream_hard_timeout_after_{row_timeout}s"
                f" attempt_age={attempt_age}s retries={row_data.get('retry_count')}",
                state,
                age_seconds=total_age,
                timeout_sec=row_timeout,
            )

            task = _active_bg_tasks.get(session_id)
            if session_id in live_sessions and task and not task.done():
                task.cancel(msg="active_stream_hard_timeout")
                _active_bg_tasks.pop(session_id, None)
                cancelled_active += 1
            _streaming_state.pop(session_id, None)

            await _mark_execution_interrupted(
                conn,
                session_id,
                execution_id,
                reason,
                partial_content=partial_content,
                placeholder_id=placeholder_id,
                delete_empty_placeholder=not bool(
                    _strip_streaming_progress_markers(partial_content).strip()
                ),
            )
            closed += 1
            interrupted_execution_ids.add(execution_id)
            logger.warning(
                "overlong_running_execution_interrupted session=%s execution=%s reason=%s",
                session_id[:8],
                execution_id[:8],
                reason,
            )

        if closed:
            logger.warning(
                "overlong_running_execution_cleanup closed=%s cancelled_active=%s timeout_sec=%s",
                closed,
                cancelled_active,
                timeout,
            )

    # Track execution_ids already interrupted above so the stale_retrying pass
    # does not double-process retrying executions that were also caught by the
    # overlong guard (status IN ('running','retrying') overlaps with status='retrying').
    _already_interrupted = interrupted_execution_ids

    # P1: stale retrying 정리 — resume task 실패 후 retrying 상태로 300초+ 잔류하는 실행을 자동 정리.
    # The first query runs inside its own connection scope. Reusing the closed
    # connection from the overlong pass made the cleanup loop fail silently and
    # left the UI showing old turns as still waiting.
    _retrying_timeout = min(max(timeout // 4, 120), 300)
    retrying_closed = 0
    async with get_pool().acquire() as retry_conn:
        retrying_rows = await retry_conn.fetch(
            """
            SELECT te.id::text AS execution_id,
                   te.session_id::text AS session_id,
                   COALESCE(te.assistant_message_id, (
                       SELECT id FROM chat_messages
                       WHERE execution_id = te.id AND intent = 'streaming_placeholder'
                       ORDER BY COALESCE(edited_at, created_at) DESC LIMIT 1
                   ))::text AS assistant_message_id,
                   COALESCE(ph.content, am.content, '') AS partial_content,
                   te.retry_count,
                   te.owner_instance,
                   te.owner_epoch,
                   (te.lease_expires_at IS NOT NULL AND te.lease_expires_at > NOW()) AS lease_valid,
                   EXTRACT(EPOCH FROM (NOW() - COALESCE(te.updated_at, te.started_at)))::int AS age_seconds,
                   EXTRACT(EPOCH FROM (NOW() - COALESCE(te.started_at, te.created_at)))::int AS started_age_seconds
            FROM chat_turn_executions te
            LEFT JOIN chat_messages am
              ON am.id = te.assistant_message_id
            LEFT JOIN LATERAL (
                SELECT id, content, created_at, edited_at
                FROM chat_messages
                WHERE execution_id = te.id
                  AND intent = 'streaming_placeholder'
                ORDER BY COALESCE(edited_at, created_at) DESC
                LIMIT 1
            ) ph ON TRUE
            WHERE te.status = 'retrying'
              AND te.completed_at IS NULL
              AND (
                    COALESCE(te.updated_at, te.started_at) < NOW() - ($1::int * INTERVAL '1 second')
                 OR te.retry_count >= $2::int
              )
            ORDER BY COALESCE(te.updated_at, te.started_at) ASC
            """,
            _retrying_timeout,
            _EXECUTION_RESUME_MAX_ATTEMPTS,
        )
        for row in retrying_rows:
            row_data = _row_to_dict(row)
            session_id = row_data["session_id"]
            execution_id = row_data["execution_id"]
            if execution_id in _already_interrupted:
                continue
            if (
                row_data.get("lease_valid")
                and row_data.get("owner_instance")
                and row_data.get("owner_instance") != _EXECUTION_OWNER_INSTANCE
            ):
                logger.info(
                    "stale_retrying_execution_deferred_remote_lease session=%s execution=%s owner=%s epoch=%s",
                    session_id[:8],
                    execution_id[:8],
                    str(row_data.get("owner_instance"))[:80],
                    row_data.get("owner_epoch"),
                )
                continue
            partial_content = row_data.get("partial_content") or ""
            await _mark_execution_interrupted(
                retry_conn,
                session_id,
                execution_id,
                (
                    f"stale_retrying_hard_cap_after_{row_data.get('retry_count')}_attempts"
                    if int(row_data.get("retry_count") or 0) >= _EXECUTION_RESUME_MAX_ATTEMPTS
                    else f"stale_retrying_cleanup_after_{row_data.get('age_seconds')}s_started_{row_data.get('started_age_seconds')}s"
                ),
                partial_content=partial_content,
                placeholder_id=row_data.get("assistant_message_id"),
                delete_empty_placeholder=not bool(
                    _strip_streaming_progress_markers(partial_content).strip()
                ),
            )
            retrying_closed += 1
            logger.warning(
                "stale_retrying_execution_cleaned session=%s execution=%s age=%ss",
                session_id[:8], execution_id[:8], row_data.get("age_seconds"),
            )
            if int(row_data.get("retry_count") or 0) >= _EXECUTION_RESUME_MAX_ATTEMPTS:
                try:
                    await retry_conn.execute(
                        "INSERT INTO chat_messages (session_id, role, content, model_used, intent) "
                        "VALUES ($1, 'assistant', $2, 'system', 'resume_failure_notice')",
                        uuid.UUID(session_id),
                        "⚠️ 응답 생성에 실패했습니다. 동일한 지시를 다시 보내주세요.",
                    )
                except Exception:
                    pass

    return {
        "scanned": len(rows),
        "closed": closed,
        "cancelled_active": cancelled_active,
        "retrying_cleaned": retrying_closed,
        "timeout_sec": timeout,
    }


# 빈 assistant 행 숨김 스윕.
#
# 예전 조건은 "trim 후 50자 미만 + 10분 경과" 뿐이었다. 그래서 정상 완료된
# "Pong! What can I help you with?"(31자) 같은 짧은 답과, 중단 때 보존한
# 짧은 부분 응답이 10분 뒤 전부 숨겨졌다(2026-09-29 실측, M5).
# 숨김 대상은 셋을 모두 만족하는 행뿐이다.
#   ① 실행이 끝났다 — 연결된 실행이 running/retrying 이 아니다
#   ② 본문이 실제로 비었다 — trim 후 0자 (길이 기준 단독 판정 금지)
#   ③ 보존할 것이 없다 — 도구 결과·산출물·첨부·사고 요약이 없다
# `< 50` 조건은 판정용이 아니라 부분 인덱스(179) 사용을 위해 남긴다 —
# `= 0` 이 이미 그것을 함축한다.
_STALE_EMPTY_ASSISTANT_SWEEP_SQL = """
    WITH hidden AS (
        UPDATE chat_messages m
        SET is_hidden = TRUE,
            intent = 'stale_empty_placeholder',
            edited_at = NOW()
        WHERE m.role = 'assistant'
          AND m.is_hidden = FALSE
          AND m.intent IS DISTINCT FROM 'streaming_placeholder'
          AND length(trim(COALESCE(m.content, ''))) < 50
          AND length(trim(COALESCE(m.content, ''))) = 0
          AND m.created_at < NOW() - INTERVAL '10 minutes'
          AND NOT EXISTS (
              SELECT 1
              FROM chat_turn_executions te_live
              WHERE te_live.id = m.execution_id
                AND te_live.status IN ('running', 'retrying')
          )
          AND (m.tools_called IS NULL
               OR jsonb_typeof(m.tools_called) <> 'array'
               OR jsonb_array_length(m.tools_called) = 0)
          AND (m.attachments IS NULL
               OR jsonb_typeof(m.attachments) <> 'array'
               OR jsonb_array_length(m.attachments) = 0)
          AND m.artifact_id IS NULL
          AND length(trim(COALESCE(m.thinking_summary, ''))) = 0
        RETURNING 1
    )
    SELECT count(*) FROM hidden
"""


async def cleanup_stale_streaming_placeholders(
    *,
    timeout_sec: Optional[int] = None,
) -> Dict[str, int]:
    if not _is_local_active_api_slot():
        return {
            "scanned": 0,
            "cleaned": 0,
            "hidden": 0,
            "stale_lease_cleaned": 0,
            "inactive_slot_skipped": 1,
        }

    timeout = (
        timeout_sec
        if timeout_sec is not None
        else get_stale_placeholder_timeout_sec()
    )
    timeout = max(int(timeout), 60)
    async with get_pool().acquire() as conn:
        # **DB 하트비트를 함께 본다.** 프로세스 메모리만 보면 슬롯이 바뀐
        # 직후 돌고 있던 턴이 전부 "멈춘 것" 으로 보여 90초 뒤 죽는다.
        live_sessions = await _live_session_ids_with_db(conn)
        stale_empty_hidden = await conn.fetchval(_STALE_EMPTY_ASSISTANT_SWEEP_SQL)

        # P0: 실행이 이미 종료(completed/interrupted)인데 placeholder가 남은 고아 즉시 정리
        _orphan_terminal_rows = await conn.fetch(
            """
            SELECT m.id, m.session_id::text AS session_id,
                   m.execution_id::text AS execution_id, m.content
            FROM chat_messages m
            JOIN chat_turn_executions te ON te.id = m.execution_id
            WHERE m.intent = 'streaming_placeholder'
              AND te.status IN ('completed', 'interrupted')
            """
        )
        _orphan_terminal_cleaned = 0
        for _orow in _orphan_terminal_rows:
            if str(_orow["session_id"]) in live_sessions:
                continue
            _execution_id = _orow.get("execution_id")
            if not _execution_id:
                continue
            _oeid = uuid.UUID(str(_execution_id))
            await _store_turn_continuation(conn, uuid.UUID(str(_orow["session_id"])), _oeid,
                                           partial_content=_orow["content"] or "")
            _has_final = await conn.fetchval(
                "SELECT 1 FROM chat_messages WHERE execution_id = $1 AND role = 'assistant' AND intent IS DISTINCT FROM 'streaming_placeholder' LIMIT 1",
                _oeid,
            )
            if _has_final:
                await conn.execute("DELETE FROM chat_messages WHERE id = $1", _orow["id"])
            else:
                _oc = _format_stale_placeholder_content(_orow["content"] or "")
                await conn.execute(
                    "UPDATE chat_messages SET content = $2, intent = 'interrupted_partial', model_used = 'interrupted', is_hidden = FALSE, edited_at = NOW() WHERE id = $1",
                    _orow["id"], _oc,
                )
            _orphan_terminal_cleaned += 1
        if _orphan_terminal_cleaned:
            logger.info("orphan_terminal_placeholder_cleanup cleaned=%s", _orphan_terminal_cleaned)

        _stale_content_rows = await conn.fetch(
            """
            SELECT m.id, m.session_id::text AS session_id, m.content
            FROM chat_messages m
            WHERE m.intent IN ('streaming_placeholder', '_archived_partial')
              AND m.is_hidden = TRUE
              AND LENGTH(COALESCE(m.content, '')) > 200
              AND m.created_at < NOW() - INTERVAL '60 seconds'
              AND NOT EXISTS (
                  SELECT 1
                  FROM chat_turn_executions te_live
                  WHERE te_live.id = m.execution_id
                    AND te_live.status IN ('running', 'retrying')
                    AND te_live.completed_at IS NULL
              )
            """
        )
        _stale_content_promoted = 0
        for _scr in _stale_content_rows:
            if str(_scr["session_id"]) in live_sessions:
                continue
            _sc_content = _format_stale_placeholder_content(_scr["content"] or "")
            await conn.execute(
                "UPDATE chat_messages SET intent = 'interrupted_partial', model_used = 'interrupted', is_hidden = FALSE, edited_at = NOW(), content = $2 WHERE id = $1",
                _scr["id"], _sc_content,
            )
            _stale_content_promoted += 1
        if _stale_content_promoted:
            logger.info("stale_content_placeholder_promoted count=%s", _stale_content_promoted)

        _null_model_rows = await conn.fetch(
            """
            SELECT te.id, te.session_id
            FROM chat_turn_executions te
            WHERE te.status IN ('running', 'retrying')
              AND te.actual_model IS NULL
              AND te.created_at < NOW() - INTERVAL '30 seconds'
            """,
        )
        _null_model_cleaned = 0
        for _nm in _null_model_rows:
            _nm_sid_str = str(_nm["session_id"])
            if _nm_sid_str in live_sessions:
                continue
            await conn.execute(
                """
                UPDATE chat_turn_executions
                SET status = 'interrupted',
                    interrupt_category = 'watchdog_timeout',
                    completed_at = COALESCE(completed_at, NOW()),
                    error_message = 'force_interrupted_stale_null_model_never_started',
                    owner_instance = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND status IN ('running', 'retrying')
                  AND actual_model IS NULL
                """,
                _nm["id"],
            )
            await conn.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND current_execution_id = $2
                """,
                _nm["session_id"],
                _nm["id"],
            )
            _null_model_cleaned += 1
        if _null_model_cleaned:
            logger.info("null_model_zombie_cleanup cleaned=%s", _null_model_cleaned)

        _stale_lease_rows = await conn.fetch(
            """
            SELECT te.id, te.session_id
            FROM chat_turn_executions te
            WHERE te.status IN ('running', 'retrying')
              AND te.lease_expires_at IS NOT NULL
              AND te.lease_expires_at < NOW() - INTERVAL '120 seconds'
            """,
        )
        _stale_lease_cleaned = 0
        for _lr in _stale_lease_rows:
            _lr_sid_str = str(_lr["session_id"])
            if _lr_sid_str in live_sessions:
                continue
            await conn.execute(
                """
                UPDATE chat_turn_executions
                SET status = 'interrupted',
                    interrupt_category = 'watchdog_timeout',
                    completed_at = COALESCE(completed_at, NOW()),
                    error_message = 'force_interrupted_stale_lease_expired',
                    owner_instance = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND status IN ('running', 'retrying')
                """,
                _lr["id"],
            )
            await conn.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND current_execution_id = $2
                """,
                _lr["session_id"],
                _lr["id"],
            )
            _stale_lease_cleaned += 1
        if _stale_lease_cleaned:
            logger.info("stale_lease_execution_cleanup cleaned=%s", _stale_lease_cleaned)

        _hard_age_rows = await conn.fetch(
            """
            SELECT te.id, te.session_id
            FROM chat_turn_executions te
            WHERE te.status IN ('running', 'retrying')
              AND te.actual_model IS NULL
              AND te.created_at < NOW() - INTERVAL '900 seconds'
            """,
        )
        _hard_age_cleaned = 0
        for _ha in _hard_age_rows:
            if str(_ha["session_id"]) in live_sessions:
                continue
            await conn.execute(
                """
                UPDATE chat_turn_executions
                SET status = 'interrupted',
                    interrupt_category = 'watchdog_timeout',
                    completed_at = COALESCE(completed_at, NOW()),
                    error_message = 'force_interrupted_null_model_hard_age_900s',
                    owner_instance = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND status IN ('running', 'retrying')
                  AND actual_model IS NULL
                """,
                _ha["id"],
            )
            await conn.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND current_execution_id = $2
                """,
                _ha["session_id"],
                _ha["id"],
            )
            _hard_age_cleaned += 1
        if _hard_age_cleaned:
            logger.warning("hard_age_null_model_zombie_cleanup cleaned=%s", _hard_age_cleaned)

        # 나이만 보고 죽이면 실제로 답을 쓰고 있는 턴이 끊긴다.
        #
        # 세션 5090a247(백테스트, 도구 200회 이상)은 한 턴이 30분을 넘는 게
        # 정상인데, 이 스위퍼가 created_at 만 보고 무조건 종료시켜 매번
        # "응답 생성에 실패했습니다" 로 끝났다. 같은 시각 다른 경로는
        # overlong_running_execution_deferred_active 로 "idle=2s" 라며 살아있다고
        # 판정하고 있었다 — 두 판정이 서로 모순이었다.
        #
        # 이제 유휴 상태일 때만 종료한다. 진행 중이어도 절대 상한(기본 4시간)을
        # 넘으면 종료해 폭주는 여전히 막는다.
        _hard_age_any_rows = await conn.fetch(
            """
            SELECT te.id, te.session_id
            FROM chat_turn_executions te
            WHERE te.status IN ('running', 'retrying')
              AND te.created_at < NOW() - ($1::int * INTERVAL '1 second')
              AND (
                    COALESCE(te.heartbeat_at, te.updated_at, te.started_at, te.created_at)
                        < NOW() - ($2::int * INTERVAL '1 second')
                 OR te.created_at < NOW() - ($3::int * INTERVAL '1 second')
              )
            """,
            _HARD_AGE_MAX_SECONDS,
            _HARD_AGE_IDLE_GRACE_SECONDS,
            _HARD_AGE_ABSOLUTE_MAX_SECONDS,
        )
        _hard_age_any_cleaned = 0
        for _haa in _hard_age_any_rows:
            if str(_haa["session_id"]) in live_sessions:
                continue
            await conn.execute(
                """
                UPDATE chat_turn_executions
                SET status = 'interrupted',
                    interrupt_category = 'watchdog_timeout',
                    completed_at = COALESCE(completed_at, NOW()),
                    error_message = $2,
                    owner_instance = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND status IN ('running', 'retrying')
                """,
                _haa["id"],
                f"force_interrupted_hard_age_{_HARD_AGE_MAX_SECONDS}s",
            )
            await conn.execute(
                """
                UPDATE chat_sessions
                SET current_execution_id = NULL,
                    updated_at = NOW()
                WHERE id = $1
                  AND current_execution_id = $2
                """,
                _haa["session_id"],
                _haa["id"],
            )
            _hard_age_any_cleaned += 1
            try:
                await conn.execute(
                    "INSERT INTO chat_messages (session_id, role, content, model_used, intent) "
                    "VALUES ($1, 'assistant', $2, 'system', 'resume_failure_notice')",
                    _haa["session_id"],
                    "⚠️ 장시간 응답이 중단되었습니다. 동일한 지시를 다시 보내주세요.",
                )
            except Exception:
                pass
        if _hard_age_any_cleaned:
            logger.warning("hard_age_any_zombie_cleanup cleaned=%s", _hard_age_any_cleaned)

        rows = await conn.fetch(
            """
            SELECT m.id,
                   m.session_id::text AS session_id,
                   m.execution_id::text AS execution_id,
                   m.content
            FROM chat_messages m
            LEFT JOIN chat_turn_executions te
              ON te.id = m.execution_id
            WHERE m.intent = 'streaming_placeholder'
              AND (te.status IS NULL OR te.status NOT IN ('completed', 'interrupted'))
              AND COALESCE(
                    m.edited_at,
                    m.created_at,
                    te.updated_at,
                    te.started_at
                  ) < NOW() - ($1::int * INTERVAL '1 second')
            ORDER BY COALESCE(
                m.edited_at,
                m.created_at,
                te.updated_at,
                te.started_at
            ) ASC
            """,
            timeout,
        )

        cleaned = 0
        promoted = 0
        deleted = 0
        skipped_active = 0
        deleted_session_ids: set[uuid.UUID] = set()

        for row in rows:
            session_id = row["session_id"]
            if session_id in live_sessions:
                skipped_active += 1
                continue

            session_uuid = uuid.UUID(session_id)
            execution_id = row["execution_id"]
            execution_uuid = uuid.UUID(str(execution_id)) if execution_id else None
            if execution_uuid:
                has_final_message = await conn.fetchval(
                    """
                    SELECT 1
                    FROM chat_messages
                    WHERE session_id = $1
                      AND execution_id = $3
                      AND role = 'assistant'
                      AND intent IS DISTINCT FROM 'streaming_placeholder'
                      AND created_at >= (
                          SELECT created_at FROM chat_messages WHERE id = $2
                      )
                    LIMIT 1
                    """,
                    session_uuid,
                    row["id"],
                    execution_uuid,
                )
            else:
                has_final_message = await conn.fetchval(
                    """
                    SELECT 1
                    FROM chat_messages
                    WHERE session_id = $1
                      AND role = 'assistant'
                      AND intent IS DISTINCT FROM 'streaming_placeholder'
                      AND created_at >= (
                          SELECT created_at FROM chat_messages WHERE id = $2
                      )
                    LIMIT 1
                    """,
                    session_uuid,
                    row["id"],
                )

            if execution_uuid:
                await conn.execute(
                    """UPDATE chat_turn_executions SET status = 'interrupted',
                           completed_at = COALESCE(completed_at, NOW()), updated_at = NOW()
                         WHERE id = $1 AND status IN ('running', 'retrying')""", execution_uuid,
                )
                await _store_turn_continuation(conn, session_uuid, execution_uuid, partial_content=row["content"] or "")
            assistant_message_id = row["id"]
            if has_final_message:
                await conn.execute(
                    "DELETE FROM chat_messages WHERE id = $1",
                    row["id"],
                )
                deleted += 1
                cleaned += 1
                deleted_session_ids.add(session_uuid)
                assistant_message_id = None
                _streaming_state.pop(session_id, None)
            else:
                final_content = _format_stale_placeholder_content(row["content"] or "")
                await conn.execute(
                    """
                    UPDATE chat_messages
                    SET content = $2,
                        intent = 'interrupted_partial',
                        model_used = 'interrupted',
                        edited_at = NOW()
                    WHERE id = $1
                    """,
                    row["id"],
                    final_content,
                )
                promoted += 1
                cleaned += 1
                state = _streaming_state.get(session_id)
                if state is not None:
                    state["content"] = final_content
                    state["completed"] = True
                    state["completed_at"] = _bg_time.monotonic()

            if execution_uuid:
                await conn.execute(
                    """
                    UPDATE chat_turn_executions
                    SET assistant_message_id = CASE
                            WHEN $2::uuid IS NULL THEN assistant_message_id
                            ELSE COALESCE(assistant_message_id, $2)
                        END,
                        status = 'interrupted',
                        interrupt_category = 'watchdog_timeout',
                        error_message = $3,
                        completed_at = COALESCE(completed_at, NOW()),
                        updated_at = NOW()
                    WHERE id = $1
                      AND status IN ('running', 'retrying', 'interrupted')
                    """,
                    execution_uuid,
                    assistant_message_id,
                    f"force_interrupted_stale_placeholder_cleanup after {timeout} seconds",
                )
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET current_execution_id = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND current_execution_id = $2
                    """,
                    session_uuid,
                    execution_uuid,
                )

        for session_uuid in deleted_session_ids:
            await conn.execute(
                """
                UPDATE chat_sessions
                SET message_count = (
                        SELECT count(*)
                        FROM chat_messages
                        WHERE session_id = $1
                    ),
                    updated_at = NOW()
                WHERE id = $1
                """,
                session_uuid,
            )

    if cleaned:
        logger.info(
            "stale_placeholder_cleanup cleaned=%s promoted=%s deleted=%s skipped_active=%s timeout_sec=%s",
            cleaned,
            promoted,
            deleted,
            skipped_active,
            timeout,
        )

    return {
        "scanned": len(rows),
        "cleaned": cleaned,
        "promoted": promoted,
        "deleted": deleted,
        "skipped_active": skipped_active,
        "timeout_sec": timeout,
        "stale_empty_hidden": int(stale_empty_hidden or 0),
        "orphan_terminal_cleaned": _orphan_terminal_cleaned,
    }


async def archive_old_hidden_messages() -> Dict[str, int]:
    """Move hidden messages older than 30 days to an archive in bounded transactions."""
    archived = 0
    async with get_pool().acquire() as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_messages_archive "
            "(LIKE chat_messages INCLUDING ALL)"
        )
        while True:
            async with conn.transaction():
                batch_count = await conn.fetchval(
                    """
                    WITH candidates AS (
                        SELECT id
                        FROM chat_messages
                        WHERE is_hidden = TRUE
                          AND created_at < NOW() - INTERVAL '30 days'
                        ORDER BY created_at
                        LIMIT 1000
                        FOR UPDATE SKIP LOCKED
                    ), inserted AS (
                        INSERT INTO chat_messages_archive
                        SELECT m.*
                        FROM chat_messages m
                        JOIN candidates c ON c.id = m.id
                        ON CONFLICT (id) DO NOTHING
                        RETURNING id
                    ), eligible AS (
                        SELECT id FROM inserted
                        UNION
                        SELECT c.id
                        FROM candidates c
                        JOIN chat_messages_archive a ON a.id = c.id
                    ), deleted AS (
                        DELETE FROM chat_messages m
                        USING eligible e
                        WHERE m.id = e.id
                        RETURNING m.id
                    )
                    SELECT count(*) FROM deleted
                    """
                )
            archived += int(batch_count or 0)
            if int(batch_count or 0) < 1000:
                break
    if archived:
        logger.info("old_hidden_messages_archived count=%s", archived)
    return {"archived": archived}


async def _reconcile_streaming_state_with_db() -> int:
    """_streaming_state에 completed=False로 남았지만 DB execution이 이미 terminal인 엔트리를 정리."""
    stale_candidates = [
        (sid, state) for sid, state in list(_streaming_state.items())
        if state and not state.get("completed", False) and state.get("execution_id")
    ]
    if not stale_candidates:
        return 0
    reconciled = 0
    try:
        async with get_pool().acquire() as conn:
            for sid, state in stale_candidates:
                eid = state.get("execution_id")
                if not eid:
                    continue
                try:
                    exec_status = await conn.fetchval(
                        "SELECT status FROM chat_turn_executions WHERE id = $1",
                        uuid.UUID(str(eid)),
                    )
                    if exec_status is None or exec_status not in ("running", "retrying"):
                        state["completed"] = True
                        state["completed_at"] = _bg_time.monotonic()
                        reconciled += 1
                        logger.info(
                            "streaming_state_reconciled session=%s execution=%s db_status=%s",
                            sid[:8], str(eid)[:8], exec_status,
                        )
                except Exception as exc:
                    logger.debug(f"reconcile_check_failed session={sid[:8]}: {exc}")
    except Exception as exc:
        logger.warning(f"reconcile_streaming_state_pool_error: {exc}")
    return reconciled


async def _stale_placeholder_cleanup_loop() -> None:
    global _stale_cleanup_task
    cleanup_count = 0
    try:
        while True:
            await _heartbeat_asyncio.sleep(get_stale_cleanup_interval_sec())
            try:
                try:
                    await _process_instruction_followups_once()
                except Exception as exc:
                    logger.warning("instruction_followup_scan_failed: %s", exc)
                await _reconcile_streaming_state_with_db()
                await cleanup_overlong_running_executions()
                await cleanup_stale_streaming_placeholders()
                # WP04: completed-message normalization is an explicit,
                # owner-epoch-fenced writer.  GET handlers only project the
                # equivalent state and never call this repair path.
                from app.services.chat_repair import repair_completed_projection_batch

                await repair_completed_projection_batch()
                # 2026-09-14: todo 정리를 GET 핸들러에서 이 워커로 옮겼다.
                # 조회가 정리를 겸하면 열어본 세션만 정리된다.
                from app.services.chat_todo_service import (
                    cleanup_stale_in_progress_todos_all_sessions,
                )

                await cleanup_stale_in_progress_todos_all_sessions()
                cleanup_count += 1
                if cleanup_count % 10 == 0:
                    await archive_old_hidden_messages()
            except _heartbeat_asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"stale_placeholder_cleanup_loop_failed: {exc}")
    except _heartbeat_asyncio.CancelledError:
        logger.info("stale_placeholder_cleanup_loop_stopped")
        raise
    finally:
        if _stale_cleanup_task is _current_asyncio_task_or_none():
            _stale_cleanup_task = None


def ensure_stale_placeholder_cleanup_task() -> None:
    global _stale_cleanup_task
    if _stale_cleanup_task and not _stale_cleanup_task.done():
        return
    _stale_cleanup_task = _heartbeat_asyncio.create_task(
        _stale_placeholder_cleanup_loop()
    )
    logger.info(
        "stale_placeholder_cleanup_loop_started interval_sec=%s timeout_sec=%s",
        get_stale_cleanup_interval_sec(),
        get_stale_placeholder_timeout_sec(),
    )


async def cancel_stale_placeholder_cleanup_task() -> None:
    global _stale_cleanup_task
    task = _stale_cleanup_task
    if task is None:
        return
    _stale_cleanup_task = None
    if task.done():
        return
    task.cancel()
    try:
        await task
    except _heartbeat_asyncio.CancelledError:
        pass


async def _execution_has_newer_user_message(conn, session_id: str, execution_id: str) -> bool:
    """현재 execution 이후 같은 세션에 새 사용자 지시가 들어왔는지 확인한다."""
    row = await conn.fetchrow(
        """
        SELECT te.user_message_id::text AS execution_user_id,
               COALESCE(um.created_at, te.started_at, te.created_at) AS execution_user_created_at,
               latest_user.id::text AS latest_user_id,
               latest_user.created_at AS latest_user_created_at
        FROM chat_turn_executions te
        LEFT JOIN chat_messages um
          ON um.id = te.user_message_id
        LEFT JOIN LATERAL (
            SELECT id, created_at
            FROM chat_messages
            WHERE session_id = te.session_id
              AND role = 'user'
              AND deleted_at IS NULL
              -- 추가지시는 '더 새 사용자 메시지' 가 아니다. 진행 중 턴을 밀어내면
              -- 그 턴이 만들던 답변이 통째로 버려진다(실측 54,301자 사례).
              --
              -- 접두 문자열로 판정하던 것을 intent 로 옮긴다. 접두는 종류가
              -- 계속 는다 — '[추가 지시]', '[추가 지시 · 12:26 KST]',
              -- '[CEO 지시 · …]', '[CEO 승인 · …]' 가 2026-09-16 하루에 다 나왔고,
              -- 닫는 대괄호를 요구하던 패턴에 45건이 걸리지 않아 전부 일반
              -- 메시지로 취급됐다. intent 는 접수 시점에 이미 찍혀 있다.
              AND COALESCE(intent, '') NOT IN (
                  'system_trigger', 'queued_interrupt', 'interrupt_completed',
                  'recovered_interrupt', 'interrupt_expired'
              )
              AND content NOT LIKE '[시스템]%%'
              AND content NOT LIKE '[추가 지시%%'
              AND NOT (COALESCE(intent, '') = 'interrupt_applied' AND execution_id = te.id
                       AND content LIKE '[다른 세션의 긴급 지시 · %')
            ORDER BY created_at DESC
            LIMIT 1
        ) latest_user ON TRUE
        WHERE te.id = $1::uuid
          AND te.session_id = $2::uuid
        """,
        execution_id,
        session_id,
    )
    if not row or not row["latest_user_id"]:
        return False
    if row["execution_user_id"] and row["latest_user_id"] == row["execution_user_id"]:
        return False

    latest_at = row["latest_user_created_at"]
    execution_at = row["execution_user_created_at"]
    if not latest_at:
        return False
    if not execution_at:
        return True
    return latest_at > execution_at


async def _schedule_interrupted_auto_resume(
    conn,
    session_id: str,
    execution_id: str,
    assistant_message_id,
    partial_content: str,
    reason: str,
) -> bool:
    """복구 가능한 검증/완료계약 실패를 같은 실행의 자동 이어쓰기 작업으로 전환한다."""
    if not _should_auto_resume_interrupted_reason(reason):
        return False
    if not _is_local_active_api_slot():
        return False
    # Do this before any lease/placeholder mutation. The producer's watchdog
    # and its CancelledError cleanup can both arrive for the same execution.
    existing_task = _active_bg_tasks.get(session_id)
    if existing_task and not existing_task.done():
        logger.info(
            "interrupted_auto_resume_skip_active_task session=%s execution=%s",
            session_id[:8], execution_id[:8],
        )
        return False

    sid = uuid.UUID(str(session_id))
    eid = uuid.UUID(str(execution_id))
    if await _execution_has_newer_user_message(conn, session_id, execution_id):
        return False
    row = await conn.fetchrow(
        """
        SELECT te.retry_count,
               te.requested_model,
               te.resume_model_override,
               s.current_execution_id,
               COALESCE(um.content, '') AS last_user_msg,
               w.name AS workspace_name
        FROM chat_turn_executions te
        JOIN chat_sessions s ON s.id = te.session_id
        JOIN chat_workspaces w ON w.id = s.workspace_id
        LEFT JOIN chat_messages um ON um.id = te.user_message_id
        WHERE te.id = $1
          AND te.session_id = $2
        """,
        eid,
        sid,
    )
    if not row:
        return False
    retry_count = row["retry_count"] or 0
    retry_limit = _EXECUTION_RESUME_MAX_ATTEMPTS
    if retry_count >= retry_limit:
        logger.warning(
            "interrupted_auto_resume_skip_hard_cap session=%s execution=%s retry_count=%s reason=%s",
            session_id[:8], execution_id[:8], retry_count, reason[:120],
        )
        return False
    if not (row["last_user_msg"] or "").strip():
        logger.warning(
            "interrupted_auto_resume_skip_no_user session=%s execution=%s reason=%s",
            session_id[:8],
            execution_id[:8],
            reason[:120],
        )
        return False
    current_execution_id = row["current_execution_id"]
    if current_execution_id and str(current_execution_id) != str(eid):
        logger.info(
            "interrupted_auto_resume_skip_newer_execution session=%s execution=%s current=%s reason=%s",
            session_id[:8],
            execution_id[:8],
            str(current_execution_id)[:8],
            reason[:120],
        )
        return False

    owner_epoch = await _claim_execution_lease(
        conn,
        eid,
        status="retrying",
        error_message=f"interrupted_auto_retry_scheduled:{reason}"[:1000],
    )
    if owner_epoch is None:
        logger.info(
            "interrupted_auto_resume_skip_valid_lease session=%s execution=%s",
            session_id[:8],
            execution_id[:8],
        )
        return False
    await _archive_competing_stream_placeholder(conn, sid, eid)

    clean_partial = _strip_streaming_progress_markers(partial_content or "").strip()
    placeholder_id = assistant_message_id
    placeholder_content = (
        clean_partial + "\n\n⏳ _생성 중... (완료보고 자동 이어쓰기 중)_"
        if clean_partial
        else "⏳ _AI가 완료보고를 다시 생성 중입니다..._"
    )
    if placeholder_id:
        await conn.execute(
            """
            UPDATE chat_messages
            SET content = $2,
                intent = 'streaming_placeholder',
                model_used = 'streaming',
                edited_at = NOW()
            WHERE id = $1
            """,
            placeholder_id,
            placeholder_content,
        )
    else:
        placeholder_id = await conn.fetchval(
            """
            INSERT INTO chat_messages (
                session_id, execution_id, role, content,
                intent, model_used, tools_called
            )
            VALUES ($1, $2, 'assistant', $3, 'streaming_placeholder', 'streaming', '[]'::jsonb)
            RETURNING id
            """,
            sid,
            eid,
            placeholder_content,
        )

    claimed = await conn.fetchval(
        """
        UPDATE chat_turn_executions
        SET status = 'retrying',
            assistant_message_id = $2,
            completed_at = NULL,
            error_message = $3,
            updated_at = NOW()
        WHERE id = $1
          AND session_id = $4
          AND status = 'retrying'
          AND owner_instance = $5
          AND owner_epoch = $6
          AND retry_count < $7
        RETURNING id
        """,
        eid,
        placeholder_id,
        f"interrupted_auto_retry_scheduled:{reason}"[:1000],
        sid,
        _EXECUTION_OWNER_INSTANCE,
        owner_epoch,
        retry_limit,
    )
    if not claimed:
        return False

    await conn.execute(
        """
        UPDATE chat_sessions
        SET current_execution_id = $2,
            updated_at = NOW()
        WHERE id = $1
        """,
        sid,
        eid,
    )

    recovery_instruction = (
        "[자동 이어쓰기 지시]\n"
        f"이전 응답은 `{reason[:180]}` 사유로 완료 응답 검증을 통과하지 못했습니다. "
        "진행 로그, 도구 로드 안내, 다음 단계 예고를 반복하지 마세요. "
        "지금까지 실제 확인한 사실만 사용해 최종 완료 보고를 작성하세요. "
        "반드시 원인, 조치 내용, 검증 결과, 남은 리스크/다음 조치를 포함하세요. "
        "커밋/푸시/배포/문서반영을 실제 수행하지 않았다면 완료했다고 보고하지 마세요."
    )
    task = _heartbeat_asyncio.create_task(
        _resume_single_stream(
            session_id,
            placeholder_id,
            clean_partial,
            row["last_user_msg"] or "",
            row["workspace_name"] or "CEO",
            execution_id=execution_id,
            requested_model=row["requested_model"],
            resume_model_override=row["resume_model_override"],
            owner_epoch=owner_epoch,
            recovery_instruction=recovery_instruction,
            recovery_reason=reason,
        )
    )
    _active_bg_tasks[session_id] = task

    def _on_auto_resume_done(_task, _sid=session_id, _eid=execution_id, _epoch=owner_epoch):
        if _task.cancelled():
            logger.warning("interrupted_auto_resume_cancelled session=%s execution=%s", _sid[:8], _eid[:8])
            async def _mark_cancelled_retry_for_reclaim() -> None:
                try:
                    async with get_pool().acquire() as _conn:
                        await _conn.execute(
                            """
                            UPDATE chat_turn_executions
                            SET error_message = $3,
                                interrupt_category = 'resume_cancelled',
                                owner_instance = NULL,
                                lease_expires_at = NULL,
                                heartbeat_at = NULL,
                                updated_at = NOW()
                            WHERE id = $1
                              AND session_id = $2
                              AND status = 'retrying'
                              AND completed_at IS NULL
                              AND ($4::bigint IS NULL OR owner_epoch = $4)
                            """,
                            uuid.UUID(str(_eid)),
                            uuid.UUID(str(_sid)),
                            f"interrupted_auto_resume_cancelled:{reason}"[:1000],
                            int(_epoch) if _epoch is not None else None,
                        )
                        await _conn.execute(
                            """
                            UPDATE chat_sessions
                            SET updated_at = NOW()
                            WHERE id = $1
                              AND current_execution_id = $2
                            """,
                            uuid.UUID(str(_sid)),
                            uuid.UUID(str(_eid)),
                        )
                except Exception as _cancel_sync_err:
                    logger.warning(
                        "interrupted_auto_resume_cancelled_reclaim_mark_failed session=%s execution=%s error=%s",
                        _sid[:8],
                        _eid[:8],
                        str(_cancel_sync_err)[:160],
                    )

            try:
                _heartbeat_asyncio.create_task(_mark_cancelled_retry_for_reclaim())
            except Exception:
                pass
            return
        exc = _task.exception()
        if exc:
            logger.error(
                "interrupted_auto_resume_failed session=%s execution=%s error=%s",
                _sid[:8],
                _eid[:8],
                exc,
            )
        else:
            logger.info("interrupted_auto_resume_completed session=%s execution=%s", _sid[:8], _eid[:8])

    task.add_done_callback(_on_auto_resume_done)
    logger.info(
        "interrupted_auto_resume_scheduled session=%s execution=%s retry_count=%s reason=%s",
        session_id[:8],
        execution_id[:8],
        retry_count,
        reason[:160],
    )
    return True


async def _fetch_execution_fence_row(conn, eid: uuid.UUID) -> Optional[Dict[str, Any]]:
    """Read the execution fence without assuming a production asyncpg adapter."""
    try:
        row = await conn.fetchrow(
            """
            SELECT status, owner_instance, owner_epoch, completed_at,
                   (lease_expires_at IS NOT NULL AND lease_expires_at > NOW()) AS lease_valid
            FROM chat_turn_executions
            WHERE id = $1
            """,
            eid,
        )
    except Exception as fence_err:
        logger.debug(
            "execution_fence_row_unavailable execution=%s error=%s",
            str(eid)[:8],
            fence_err,
        )
        return None
    if row is None:
        return None
    try:
        status = row["status"]
        owner_instance = row["owner_instance"]
        owner_epoch = row["owner_epoch"]
        completed_at = row["completed_at"]
        lease_valid = row["lease_valid"]
    except Exception:
        return None
    if not isinstance(status, (str, type(None))):
        return None
    if not isinstance(owner_instance, (str, type(None))):
        return None
    if isinstance(owner_epoch, bool) or not isinstance(owner_epoch, (int, type(None))):
        return None
    if not isinstance(lease_valid, (bool, type(None))):
        return None
    return {
        "status": status,
        "owner_instance": owner_instance,
        "owner_epoch": owner_epoch,
        "completed_at": completed_at,
        "lease_valid": lease_valid,
    }


async def _mark_execution_interrupted(
    conn,
    session_id: str,
    execution_id: str,
    reason: str,
    *,
    partial_content: str = "",
    placeholder_id: Optional[str] = None,
    delete_empty_placeholder: bool = False,
    expected_owner_epoch: Optional[int] = None,
    tool_count: Optional[int] = None,
    last_tool: str = "",
    failure_notice: str = "",
) -> None:
    """실패/취소된 실행을 terminal 상태로 닫아 자동 복구가 오작동하지 않게 한다."""
    sid = uuid.UUID(str(session_id))
    eid = uuid.UUID(str(execution_id))
    pid = uuid.UUID(str(placeholder_id)) if placeholder_id else None
    # AADS: reason은 항상 문자열로 정규화 (bool/None이 전달돼도 reason[:1000] 안전)
    reason = str(reason) if not isinstance(reason, str) else reason
    interrupt_category = _classify_interruption_reason(reason)
    is_superseded_cancel = any(
        token in reason
        for token in (
            "superseded",
            "newer_user",
            "new_execution",
        )
    )
    force_terminal = is_superseded_cancel or interrupt_category == "user_action"
    lease_row = await _fetch_execution_fence_row(conn, eid)
    if lease_row is not None:
        fence_status = str(lease_row.get("status") or "")
        if fence_status not in ("running", "retrying"):
            logger.warning(
                "chat_execution_interrupt_skipped_terminal_status session=%s execution=%s status=%s reason=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
                fence_status or "unknown",
                reason[:160],
            )
            return
        if (
            expected_owner_epoch is not None
            and int(lease_row.get("owner_epoch") or 0) != int(expected_owner_epoch)
        ):
            logger.warning(
                "chat_execution_interrupt_skipped_stale_epoch session=%s execution=%s epoch=%s expected_epoch=%s reason=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
                lease_row.get("owner_epoch"),
                expected_owner_epoch,
                reason[:160],
            )
            return
        if (
            lease_row.get("lease_valid")
            and lease_row.get("owner_instance")
            and lease_row.get("owner_instance") != _EXECUTION_OWNER_INSTANCE
            and not force_terminal
        ):
            logger.warning(
                "chat_execution_interrupt_skipped_valid_lease session=%s execution=%s owner=%s epoch=%s reason=%s",
                str(session_id)[:8],
                str(execution_id)[:8],
                str(lease_row.get("owner_instance"))[:80],
                lease_row.get("owner_epoch"),
                reason[:160],
            )
            return
    logger.warning(
        "chat_execution_mark_interrupted session=%s execution=%s reason=%s partial_len=%s placeholder=%s delete_empty=%s superseded=%s",
        str(session_id)[:8],
        str(execution_id)[:8],
        reason[:500],
        len(_strip_streaming_progress_markers(partial_content or "")),
        str(placeholder_id or "")[:8],
        bool(delete_empty_placeholder),
        is_superseded_cancel,
    )

    claimed_terminal = await conn.fetchval(
        """
        UPDATE chat_turn_executions
        SET status = 'interrupted',
            error_message = $2,
            interrupt_category = $3,
            completed_at = COALESCE(completed_at, NOW()),
            owner_instance = NULL,
            lease_expires_at = NULL,
            updated_at = NOW()
        WHERE id = $1
          AND status IN ('running', 'retrying')
          AND ($4::bigint IS NULL OR owner_epoch = $4)
        RETURNING id
        """,
        eid,
        reason[:1000],
        interrupt_category,
        int(expected_owner_epoch) if expected_owner_epoch is not None else None,
    )
    if claimed_terminal is None:
        logger.warning(
            "chat_execution_interrupt_skipped_not_owner session=%s execution=%s expected_epoch=%s reason=%s",
            str(session_id)[:8],
            str(execution_id)[:8],
            expected_owner_epoch,
            reason[:160],
        )
        return

    await _store_turn_continuation(conn, sid, eid, partial_content=partial_content)

    if pid is None:
        pid = await conn.fetchval(
            """
            SELECT COALESCE(
                assistant_message_id,
                (
                    SELECT id
                    FROM chat_messages
                    WHERE execution_id = $1
                      AND intent = 'streaming_placeholder'
                    ORDER BY created_at DESC
                    LIMIT 1
                )
            )
            FROM chat_turn_executions
            WHERE id = $1
            """,
            eid,
        )

    clean_partial = _strip_streaming_progress_markers(partial_content)
    if tool_count is None:
        tool_count, last_tool = _resolve_turn_tool_work(session_id, execution_id, partial_content or "")
    tool_count = max(0, int(tool_count or 0))
    last_tool = str(last_tool or "")
    # 삭제·요약 분기 전에 DB 기록값(diagnostics.tool_count, tools_called)을 반영한다.
    # 메모리가 비어도 기록상 도구를 돌린 턴의 placeholder 를 지우지 않기 위함이다.
    _rec_work: Dict[str, Any] = {}
    if pid and not clean_partial:
        _rec_work = await _recorded_turn_work(conn, pid)
        tool_count = max(tool_count, int(_rec_work.get("tool_count") or 0))
        last_tool = last_tool or str(_rec_work.get("last_tool") or "")
    # 도구를 돌렸지만 본문이 없는 superseded 턴은 지우지 않고 작업 요약을 남긴다.
    work_summary_only = bool(is_superseded_cancel and not clean_partial and tool_count > 0)
    interruption_quality_details = _build_interruption_diagnostics(
        reason=reason,
        category=interrupt_category,
        partial_content=clean_partial,
        placeholder_id=str(pid) if pid else None,
        delete_empty_placeholder=delete_empty_placeholder and not work_summary_only,
        superseded=is_superseded_cancel,
    )
    interruption_quality_details["interruption_reason"] = reason[:500]
    interruption_quality_details["tool_count"] = tool_count
    interruption_quality_details["last_tool"] = last_tool
    try:
        _started_at = await conn.fetchval(
            "SELECT started_at FROM chat_turn_executions WHERE id = $1",
            eid,
        )
        if _started_at:
            _duration_sec = max(0.0, round((datetime.now(timezone.utc) - _started_at).total_seconds(), 3))
            interruption_quality_details.update(
                {
                    "response_duration_sec": _duration_sec,
                    "response_duration_ms": int(round(_duration_sec * 1000)),
                    "duration_sec": _duration_sec,
                    "duration_ms": int(round(_duration_sec * 1000)),
                    "response_duration_source": "interrupted_execution_elapsed",
                    "elapsed_sec": _duration_sec,
                }
            )
    except Exception as _duration_err:
        logger.debug("interrupted_duration_measure_failed execution=%s error=%s", str(eid)[:8], _duration_err)
    final_content = clean_partial
    assistant_message_id = pid
    if pid:
        if clean_partial:
            _marker = _interrupt_marker_for(reason, is_superseded=is_superseded_cancel)
            # 자동 재개되지 않는 중단만 경고한다. 재개되는 턴은 이어서 마무리하므로
            # 미완료라고 알리면 오히려 혼란스럽다.
            if not _should_auto_resume_interrupted_reason(reason):
                try:
                    _tc = await conn.fetchval(
                        "SELECT tools_called FROM chat_messages WHERE id = $1", pid
                    )
                    _marker += _unfinished_work_notice(_side_effect_tools_used(_tc))
                except Exception as _tc_err:
                    logger.debug("unfinished_work_notice_failed execution=%s error=%s",
                                 str(eid)[:8], str(_tc_err)[:120])
            _already = any(
                m and m in clean_partial
                for m in (_INTERRUPT_MARKER_SUPERSEDED, _INTERRUPT_MARKER_EXHAUSTED,
                          _INTERRUPT_MARKER_PROVIDER, _INTERRUPT_MARKER_STOPPED,
                          _INTERRUPT_MARKER_GENERIC)
            )
            final_content = (clean_partial if _already else clean_partial + "\n\n" + _marker) + failure_notice
            _intent = '_archived_partial' if is_superseded_cancel else (
                'interrupted_partial' if len(clean_partial) > 50 else 'interruption_notice'
            )
            await conn.execute(
                """
                UPDATE chat_messages
                SET content = $1,
                    intent = $3,
                    model_used = 'interrupted',
                    is_hidden = FALSE,
                    edited_at = NOW()
                WHERE id = $2
                """,
                final_content,
                pid,
                _intent,
            )
            assistant_message_id = pid
        elif work_summary_only:
            final_content = _superseded_work_summary_notice(
                tool_count,
                last_tool,
                recent_tools=_rec_work.get("recent_tools"),
                elapsed_sec=_rec_work.get("elapsed_sec"),
                last_result=_rec_work.get("last_result"),
            )
            await conn.execute(
                """
                UPDATE chat_messages
                SET content = $1,
                    intent = 'interrupted_partial',
                    model_used = 'interrupted',
                    is_hidden = FALSE,
                    edited_at = NOW()
                WHERE id = $2
                """,
                final_content,
                pid,
            )
            assistant_message_id = pid
        elif delete_empty_placeholder or is_superseded_cancel:
            await conn.execute("DELETE FROM chat_messages WHERE id = $1", pid)
            assistant_message_id = None
        else:
            await conn.execute(
                """
                UPDATE chat_messages
                SET content = $1,
                    intent = 'interruption_notice',
                    model_used = 'interrupted',
                    is_hidden = FALSE,
                    edited_at = NOW()
                WHERE id = $2
                """,
                _format_interruption_notice(
                    reason,
                    diagnostics=interruption_quality_details,
                ) + failure_notice,
                pid,
            )
            assistant_message_id = pid

    if assistant_message_id is None:
        assistant_message_id = await conn.fetchval(
            """
            SELECT id
            FROM chat_messages
            WHERE execution_id = $1
              AND role = 'assistant'
              AND intent IN ('interrupted_partial', 'interruption_notice', 'streaming_placeholder')
            ORDER BY
              CASE
                WHEN intent = 'interrupted_partial' THEN 0
                WHEN intent = 'interruption_notice' THEN 1
                ELSE 2
              END,
              length(COALESCE(content, '')) DESC,
              created_at DESC
            LIMIT 1
            """,
            eid,
        )

    if assistant_message_id is None and clean_partial and is_superseded_cancel:
        final_content = clean_partial if _INTERRUPT_MARKER in clean_partial else clean_partial + "\n\n" + _INTERRUPT_MARKER
        assistant_message_id = await conn.fetchval(
            """
            INSERT INTO chat_messages (session_id, execution_id, role, content, model_used, intent, tools_called)
            SELECT $1, $2, 'assistant', $3, 'interrupted', '_archived_partial', '[]'::jsonb
            WHERE NOT EXISTS (
                SELECT 1
                FROM chat_messages
                WHERE execution_id = $2
                  AND role = 'assistant'
            )
            RETURNING id
            """,
            sid,
            eid,
            final_content,
        )
        if assistant_message_id:
            await conn.execute(
                """
                UPDATE chat_sessions
                SET message_count = message_count + 1,
                    updated_at = NOW()
                WHERE id = $1
                """,
                sid,
            )

    if assistant_message_id is None and "superseded_by_newer_user" not in reason and not is_superseded_cancel:
        fallback_content = _format_interruption_notice(
            reason,
            diagnostics=interruption_quality_details,
        ) + failure_notice
        if clean_partial and reason in _STREAM_ANSWER_FAILURE_NOTICES:
            fallback_content = f"{clean_partial}\n\n{fallback_content}"
        assistant_message_id = await conn.fetchval(
            """
            INSERT INTO chat_messages (session_id, execution_id, role, content, model_used, intent, tools_called)
            SELECT $1, $2, 'assistant', $3, 'interrupted', 'interruption_notice', '[]'::jsonb
            WHERE NOT EXISTS (
                SELECT 1
                FROM chat_messages
                WHERE execution_id = $2
                  AND role = 'assistant'
            )
            RETURNING id
            """,
            sid,
            eid,
            fallback_content,
        )
        if assistant_message_id:
            await conn.execute(
                """
                UPDATE chat_sessions
                SET message_count = message_count + 1,
                    updated_at = NOW()
                WHERE id = $1
                """,
                sid,
            )

    if assistant_message_id:
        await conn.execute(
            """
            UPDATE chat_messages
            SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb,
                is_hidden = CASE WHEN $3::boolean THEN is_hidden ELSE FALSE END,
                edited_at = NOW()
            WHERE id = $1
            """,
            assistant_message_id,
            json.dumps(interruption_quality_details, ensure_ascii=False),
            is_superseded_cancel,
        )

    auto_resume_scheduled = False
    interruption_quality_details["auto_resume_scheduled"] = bool(auto_resume_scheduled)
    await conn.execute(
        """
        UPDATE chat_turn_executions
        SET assistant_message_id = CASE
                WHEN $3::boolean THEN $2
                ELSE COALESCE($2, assistant_message_id)
            END,
            interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb) || $4::jsonb
                __TC_MERGE__,
            updated_at = NOW()
        WHERE id = $1
        """.replace("__TC_MERGE__", _diag_tool_count_merge_sql("$4")),
        eid,
        assistant_message_id,
        bool(delete_empty_placeholder and assistant_message_id is None),
        json.dumps(interruption_quality_details, ensure_ascii=False),
    )
    await conn.execute(
        """
        UPDATE chat_sessions
        SET current_execution_id = NULL,
            updated_at = NOW()
        WHERE id = $1
          AND current_execution_id = $2
        """,
        sid,
        eid,
    )

    if not is_superseded_cancel:
        try:
            auto_resume_scheduled = await _schedule_interrupted_auto_resume(
                conn,
                session_id,
                execution_id,
                assistant_message_id,
                clean_partial,
                reason,
            )
        except Exception as exc:
            logger.error(
                "interrupted_auto_resume_schedule_error session=%s execution=%s reason=%s error=%s",
                session_id[:8],
                execution_id[:8],
                reason[:120],
                exc,
            )
        # P0: lease_owned_elsewhere — lease 만료 후 지연 복구
        if not auto_resume_scheduled and "lease_owned_elsewhere" in (reason or ""):
            _p0_delay = _EXECUTION_LEASE_SECONDS + 15
            _p0_sid, _p0_eid = session_id, execution_id
            _p0_amid, _p0_partial, _p0_reason = assistant_message_id, clean_partial, reason

            async def _delayed_lease_recovery():
                try:
                    await _heartbeat_asyncio.sleep(_p0_delay)
                    async with get_pool().acquire() as _rc:
                        _ok = await _schedule_interrupted_auto_resume(
                            _rc, _p0_sid, _p0_eid, _p0_amid, _p0_partial, _p0_reason,
                        )
                        logger.info(
                            "delayed_lease_recovery_%s session=%s execution=%s",
                            "ok" if _ok else "skip", _p0_sid[:8], _p0_eid[:8],
                        )
                except Exception as _e:
                    logger.warning(
                        "delayed_lease_recovery_error session=%s: %s",
                        _p0_sid[:8], str(_e)[:200],
                    )

            _heartbeat_asyncio.create_task(_delayed_lease_recovery())
            logger.info(
                "delayed_lease_recovery_scheduled session=%s delay=%ss",
                _p0_sid[:8], _p0_delay,
            )
    resume_payload = json.dumps(
        {"auto_resume_scheduled": bool(auto_resume_scheduled)},
        ensure_ascii=False,
    )
    await conn.execute(
        """
        UPDATE chat_turn_executions
        SET interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb) || $2::jsonb,
            updated_at = NOW()
        WHERE id = $1
        """,
        eid,
        resume_payload,
    )
    if assistant_message_id:
        await conn.execute(
            """
            UPDATE chat_messages
            SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb,
                edited_at = NOW()
            WHERE id = $1
            """,
            assistant_message_id,
            resume_payload,
        )
    logger.warning(
        "chat_execution_interrupted_terminal session=%s execution=%s auto_resume=%s reason=%s",
        str(session_id)[:8],
        str(execution_id)[:8],
        auto_resume_scheduled,
        reason[:500],
    )

    state = _streaming_state.get(str(session_id))
    if state and (
        not state.get("execution_id")
        or str(state.get("execution_id")) == str(execution_id)
    ):
        if clean_partial:
            state["content"] = final_content if not auto_resume_scheduled else (
                clean_partial + "\n\n⏳ _생성 중... (완료보고 자동 이어쓰기 중)_"
            )
        state["completed"] = not auto_resume_scheduled
        state["updated_at"] = _bg_time.monotonic()
    task = _active_bg_tasks.get(str(session_id))
    current_task = _current_asyncio_task_or_none()
    if not auto_resume_scheduled and task is not None and task is not current_task and not task.done():
        task.cancel(msg=f"mark_interrupted:{reason[:80]}")


async def _archive_interrupted_siblings_for_completed_execution(
    conn: asyncpg.Connection,
    execution_id: uuid.UUID,
    final_message_id: uuid.UUID,
    *,
    reason: str = "completed_execution_final_exists",
) -> int:
    """Hide stale terminal placeholders once the same execution has a final answer."""
    status = await conn.execute(
        """
        UPDATE chat_messages
        SET intent = '_archived_partial',
            quality_details = COALESCE(quality_details, '{}'::jsonb)
                || jsonb_build_object(
                    'archived_reason', $3::text,
                    'archived_at', NOW(),
                    'final_message_id', $2::text
                ),
            edited_at = NOW()
        WHERE execution_id = $1
          AND id <> $2
          AND role = 'assistant'
          AND intent IN ('streaming_placeholder', 'interrupted_partial', 'interruption_notice')
        """,
        execution_id,
        final_message_id,
        reason,
    )
    try:
        archived_count = int(str(status).split()[-1])
    except Exception:
        archived_count = 0
    if archived_count:
        logger.warning(
            "completed_execution_archived_interrupted_siblings execution=%s final=%s count=%s reason=%s",
            str(execution_id)[:8],
            str(final_message_id)[:8],
            archived_count,
            reason,
        )
    return archived_count


async def _save_interrupted_partial_message(
    session_id: str,
    content: str,
    *,
    reason: str = "interrupt_applied",
    execution_id: Optional[str] = None,
    placeholder_id: Optional[str] = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    continuing: bool = False,
    continuation_reason: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Persist a partial answer as a visible assistant bubble before a reset."""
    if continuation_reason == "interrupt_applied":
        return None
    clean_partial = _strip_streaming_progress_markers(content or "")
    if not clean_partial or not _has_meaningful_partial_content(clean_partial):
        return None
    if continuing:
        # A retry belongs to the same live execution and assistant row. Promoting
        # it to interrupted_partial makes the next interim UPSERT collide with
        # idx_one_assistant_per_execution and used to let status polling kill it.
        state = _streaming_state.get(str(session_id)) or {}
        retry_eid = execution_id or state.get("execution_id")
        epoch = state.get("owner_epoch")
        if not retry_eid or str(retry_eid) != str(state.get("execution_id")) or epoch is None:
            raise RuntimeError("retry_partial_execution_owner_missing")
        async with get_pool().acquire() as conn:
            saved = await conn.fetchrow(
                """
                WITH owned AS (
                    SELECT id FROM chat_turn_executions
                    WHERE id = $1 AND session_id = $2
                      AND status IN ('running', 'retrying') AND completed_at IS NULL
                      AND owner_instance = $3 AND owner_epoch = $4
                      AND lease_expires_at > NOW()
                    FOR UPDATE
                )
                UPDATE chat_messages m
                SET content = $5, model_used = 'streaming',
                    intent = 'streaming_placeholder', edited_at = NOW(),
                    tokens_in = CASE WHEN $6 > 0 THEN $6 ELSE tokens_in END,
                    tokens_out = CASE WHEN $7 > 0 THEN $7 ELSE tokens_out END
                FROM owned
                WHERE m.execution_id = owned.id AND m.session_id = $2
                  AND m.role = 'assistant' AND m.intent = 'streaming_placeholder'
                RETURNING m.id, m.created_at::text AS created_at_text
                """,
                uuid.UUID(str(retry_eid)), uuid.UUID(str(session_id)),
                _EXECUTION_OWNER_INSTANCE, int(epoch), clean_partial,
                int(tokens_in or 0), int(tokens_out or 0),
            )
        if not saved:
            raise RuntimeError("retry_partial_execution_fence_rejected")
        return {
            "id": str(saved["id"]), "session_id": str(session_id),
            "execution_id": str(retry_eid), "role": "assistant",
            "content": clean_partial, "model_used": "streaming",
            "intent": "streaming_placeholder", "created_at": saved["created_at_text"],
        }
    if reason.startswith("llm_retry"):
        marker = "\n\n_(LLM 연결이 끊겨 여기까지 보존하고, 이어서 다시 생성합니다.)_"
        marker_key = "이어서 다시 생성합니다"
    elif reason.startswith("output_validator") or reason == "critic_regenerate":
        marker = "\n\n_(응답 재검증으로 여기까지 보존하고, 이어서 다시 작성합니다.)_"
        marker_key = "이어서 다시 작성합니다"
    else:
        marker = "\n\n_(이전 지시 응답은 여기까지 보존되고, 최신 지시를 이어서 처리합니다.)_"
        marker_key = "최신 지시를 이어서 처리합니다"
    final_content = clean_partial if marker_key in clean_partial else clean_partial + marker
    sid = uuid.UUID(str(session_id))
    eid = uuid.UUID(str(execution_id)) if execution_id else None
    pid = uuid.UUID(str(placeholder_id)) if placeholder_id else None
    async with get_pool().acquire() as conn:
        if eid is None or pid is None:
            eid, pid = await _resolve_stream_execution_binding(
                conn,
                sid,
                execution_id=eid,
                placeholder_id=pid,
            )

        if eid is None:
            orphan = await _mark_orphan_stream_placeholder(
                conn,
                sid,
                placeholder_id=pid,
                content=final_content,
                reason="orphan_placeholder_no_execution",
            )
            logger.warning(
                "interrupted_partial_orphan_blocked session=%s reason=%s len=%s placeholder=%s",
                str(session_id)[:8],
                reason,
                len(final_content),
                str(orphan["id"])[:8] if orphan else "-",
            )
            return None

        _ti = int(tokens_in or 0)
        _to = int(tokens_out or 0)
        if pid:
            updated = await conn.fetchrow(
                """
                UPDATE chat_messages
                SET content = $1,
                    model_used = 'interrupted',
                    intent = 'interrupted_partial',
                    execution_id = COALESCE(execution_id, $2),
                    tokens_in = CASE WHEN $4 > 0 THEN $4 ELSE tokens_in END,
                    tokens_out = CASE WHEN $5 > 0 THEN $5 ELSE tokens_out END,
                    edited_at = NOW()
                WHERE id = $3
                RETURNING id, created_at::text AS created_at_text
                """,
                final_content,
                eid,
                pid,
                _ti,
                _to,
            )
            if updated:
                if eid:
                    await conn.execute(
                        """
                        UPDATE chat_turn_executions
                        SET assistant_message_id = COALESCE(assistant_message_id, $2),
                            updated_at = NOW()
                        WHERE id = $1
                        """,
                        eid,
                        updated["id"],
                    )
                logger.info(
                    "interrupted_partial_bound session=%s execution=%s reason=%s len=%s",
                    str(session_id)[:8],
                    str(eid)[:8] if eid else "-",
                    reason,
                    len(final_content),
                )
                return {
                    "id": str(updated["id"]),
                    "session_id": str(session_id),
                    "execution_id": str(eid) if eid else None,
                    "role": "assistant",
                    "content": final_content,
                    "model_used": "interrupted",
                    "intent": "interrupted_partial",
                    "created_at": updated["created_at_text"],
                }

        existing = await conn.fetchrow(
            """
            SELECT id, created_at::text AS created_at_text
            FROM chat_messages
            WHERE session_id = $1
              AND role = 'assistant'
              AND model_used = 'interrupted'
              AND content = $2
              AND (intent = 'interrupted_partial' OR intent IS NULL)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            sid,
            final_content,
        )
        if existing:
            saved_id = existing["id"]
            created_at_text = existing["created_at_text"]
        else:
            if eid is None:
                logger.warning(
                    "interrupted_partial_insert_blocked_no_execution session=%s reason=%s len=%s",
                    str(session_id)[:8],
                    reason,
                    len(final_content),
                )
                return None
            existing_execution_message = await conn.fetchrow(
                """
                SELECT id, created_at::text AS created_at_text
                FROM chat_messages
                WHERE execution_id = $1
                  AND role = 'assistant'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                eid,
            )
            if existing_execution_message:
                updated = await conn.fetchrow(
                    """
                    UPDATE chat_messages
                    SET content = $1,
                        model_used = 'interrupted',
                        intent = 'interrupted_partial',
                        tokens_in = CASE WHEN $3 > 0 THEN $3 ELSE tokens_in END,
                        tokens_out = CASE WHEN $4 > 0 THEN $4 ELSE tokens_out END,
                        edited_at = NOW()
                    WHERE id = $2
                    RETURNING id, created_at::text AS created_at_text
                    """,
                    final_content,
                    existing_execution_message["id"],
                    _ti,
                    _to,
                )
                saved_id = updated["id"]
                created_at_text = updated["created_at_text"]
            else:
                saved = await conn.fetchrow(
                    """
                    INSERT INTO chat_messages (session_id, execution_id, role, content, model_used, intent, tokens_in, tokens_out)
                    VALUES ($1, $3, 'assistant', $2, 'interrupted', 'interrupted_partial', $4, $5)
                    RETURNING id, created_at::text AS created_at_text
                    """,
                    sid,
                    final_content,
                    eid,
                    _ti,
                    _to,
                )
                saved_id = saved["id"]
                created_at_text = saved["created_at_text"]
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET message_count = message_count + 1,
                        updated_at = NOW()
                    WHERE id = $1
                    """,
                    sid,
                )
    logger.info(
        "interrupted_partial_preserved session=%s reason=%s len=%s",
        str(session_id)[:8],
        reason,
        len(final_content),
    )
    return {
        "id": str(saved_id),
        "session_id": str(session_id),
        "role": "assistant",
        "content": final_content,
        "model_used": "interrupted",
        "intent": "interrupted_partial",
        "created_at": created_at_text,
    }


async def _interrupt_execution_if_newer_user(
    conn,
    session_id: str,
    execution_id: str,
    *,
    partial_content: str = "",
    placeholder_id: Optional[str] = None,
) -> bool:
    if not await _execution_has_newer_user_message(conn, session_id, execution_id):
        return False
    await _mark_execution_interrupted(
        conn,
        session_id,
        execution_id,
        "stale_superseded_by_newer_user_message",
        partial_content=partial_content,
        placeholder_id=placeholder_id,
        delete_empty_placeholder=True,
    )
    logger.info(
        "execution_interrupted_newer_user session=%s execution=%s",
        str(session_id)[:8],
        str(execution_id)[:8],
    )
    return True


async def _interim_save_streaming(session_id: str, state: Dict[str, Any], *, force: bool = False) -> None:
    """백그라운드 생성 중 중간 상태를 DB에 저장 (세션 이동 후 돌아왔을 때 보이도록).
    변경이 없으면 스킵 (1초 간격 호출 시 불필요한 DB write 방지).
    """
    try:
        content = state.get("content", "")
        tool_count = state.get("tool_count", 0)
        last_tool = state.get("last_tool", "")
        _eid_raw = state.get("execution_id")
        _eid = uuid.UUID(str(_eid_raw)) if _eid_raw else None

        # 변경 감지 + 최소 flush 간격 500ms (다중 경로 중복 방지)
        _te = state.get("tool_events", [])
        _save_key = f"{len(content)}:{tool_count}:{last_tool}:{len(_te)}"
        if not force and state.get("_last_save_key") == _save_key:
            _now_lease = _bg_time.monotonic()
            if _eid and _now_lease - float(state.get("_last_lease_heartbeat_ts") or 0) >= _EXECUTION_HEARTBEAT_SECONDS:
                async with get_pool().acquire() as _heartbeat_conn:
                    lease_ok = await _heartbeat_execution_lease(
                        _heartbeat_conn,
                        _eid,
                        state.get("owner_epoch"),
                    )
                state["_last_lease_heartbeat_ts"] = _now_lease
                if not lease_ok:
                    state["completed"] = True
                    state["_terminal_execution_closed"] = True
                    state["_producer_incomplete_exit"] = "execution_lease_lost"
            return
        _now_flush = _bg_time.monotonic()
        if not force and state.get("_last_save_key") is not None and _now_flush - state.get("_last_flush_ts", 0) < 0.5:
            return
        state["_last_save_key"] = _save_key
        state["_last_flush_ts"] = _now_flush
        # 스트리밍 중임을 나타내는 마커 + 현재 진행상황
        streaming_note = f"\n\n⏳ _생성 중... (도구 {tool_count}회 호출{', 최근: ' + last_tool if last_tool else ''})_"
        # 본문이 비는 구간이 있다. 모델이 도구를 부르는 동안에는 텍스트
        # 토큰이 안 나오기 때문이다(2026-09-16 실측: 도구 67회 / 본문 496자).
        # 그때 화면에 남는 것이 이 한 줄이므로, 숫자만 주지 말고 지금 무엇을
        # 하고 있는지 같이 적는다 — 새로고침·세션 이동 후에도 보이는 값이다.
        _tool_hint = f", 최근: {last_tool}" if last_tool else ""
        display_content = (content + streaming_note) if content else f"⏳ _AI가 응답을 생성 중입니다... (도구 {tool_count}회 호출 중{_tool_hint})_"

        pool = get_pool()
        _sid = uuid.UUID(session_id)
        _te_len = len(_te)
        if _te_len != state.get("_last_te_len", -1):
            _tool_events_json = json.dumps(normalize_tool_events(_te))
            state["_cached_te_json"] = _tool_events_json
            state["_last_te_len"] = _te_len
            # 도구 입력이 비어 저장되는 경로를 찾기 위한 계측.
            #
            # 2026-09-14 실측: intent=execute 인 메시지의 도구 기록은
            # tool_input 이 **0%** 살아 있고, status_check 는 100% 였다.
            # CLI 가 input 을 보내는 것은 직접 확인했고(probe), 코드 경로도
            # 전부 값을 보존하게 돼 있는데 결과는 비어 있다.
            #
            # 입력이 없으면 화면에 "run_remote_command" 만 45줄 남는다 —
            # 무슨 명령을 왜 실행했는지 알 수 없다. 읽어서 못 찾았으니
            # 다음 실행이 스스로 말하게 한다. 원인을 확정하면 이 블록을
            # 지운다.
            try:
                _tu = [e for e in _te if isinstance(e, dict) and e.get("type") == "tool_use"]
                if _tu and not state.get("_tool_input_probe_logged"):
                    _empty = sum(1 for e in _tu if not e.get("tool_input"))
                    if _empty:
                        state["_tool_input_probe_logged"] = True
                        logger.warning(
                            "tool_input_missing session=%s execution=%s intent=%s "
                            "tool_use=%d empty=%d first_tool=%s sample_keys=%s",
                            session_id[:8],
                            str(_eid)[:8] if _eid else "-",
                            state.get("intent") or "-",
                            len(_tu),
                            _empty,
                            _tu[0].get("tool_name", "-"),
                            sorted(_tu[0].keys()),
                        )
            except Exception:
                pass
        else:
            _tool_events_json = state.get("_cached_te_json", "[]")
        async with pool.acquire() as conn:
            if _eid:
                _exec_state = await conn.fetchrow(
                    """
                    SELECT status, completed_at, owner_instance, owner_epoch, lease_expires_at
                    FROM chat_turn_executions
                    WHERE id = $1
                    """,
                    _eid,
                )
                if (
                    not _exec_state
                    or _exec_state["completed_at"] is not None
                    or _exec_state["status"] not in ("running", "retrying")
                ):
                    state["completed"] = True
                    state["_terminal_execution_closed"] = True
                    state.setdefault("_producer_incomplete_exit", "terminal_execution_closed")
                    logger.info(
                        "interim_save_stopped_terminal_execution session=%s execution=%s status=%s",
                        session_id[:8],
                        str(_eid)[:8],
                        _exec_state["status"] if _exec_state else "missing",
                    )
                    return
                exec_owner = _exec_state["owner_instance"]
                exec_epoch = int(_exec_state["owner_epoch"] or 0)
                state_epoch = state.get("owner_epoch")
                if exec_owner is None:
                    if state_epoch is not None:
                        state["completed"] = True
                        state["_terminal_execution_closed"] = True
                        state["_producer_incomplete_exit"] = "execution_lease_released"
                        logger.warning(
                            "interim_save_stopped_released_lease session=%s execution=%s expected_epoch=%s",
                            session_id[:8], str(_eid)[:8], state_epoch,
                        )
                        return
                    if not _is_local_active_api_slot():
                        state["completed"] = True
                        state["_terminal_execution_closed"] = True
                        state["_producer_incomplete_exit"] = "inactive_slot_refused_null_lease"
                        logger.warning(
                            "interim_save_inactive_slot_refused_null_lease session=%s execution=%s owner=%s",
                            session_id[:8],
                            str(_eid)[:8],
                            _EXECUTION_OWNER_INSTANCE,
                        )
                        return
                    adopted_epoch = await _claim_execution_lease(
                        conn,
                        _eid,
                        status=_exec_state["status"],
                    )
                    if adopted_epoch is not None:
                        exec_owner = _EXECUTION_OWNER_INSTANCE
                        exec_epoch = adopted_epoch
                if exec_owner != _EXECUTION_OWNER_INSTANCE:
                    state["completed"] = True
                    state["_terminal_execution_closed"] = True
                    state["_producer_incomplete_exit"] = "execution_lease_owned_elsewhere"
                    logger.warning(
                        "interim_save_stopped_lease_owner session=%s execution=%s owner=%s",
                        session_id[:8],
                        str(_eid)[:8],
                        str(exec_owner or "-")[:80],
                    )
                    return
                if state_epoch is not None and int(state_epoch) != exec_epoch:
                    state["completed"] = True
                    state["_terminal_execution_closed"] = True
                    state["_producer_incomplete_exit"] = "execution_lease_epoch_mismatch"
                    logger.warning(
                        "interim_save_stopped_epoch_mismatch session=%s execution=%s epoch=%s expected_epoch=%s",
                        session_id[:8], str(_eid)[:8], exec_epoch, state_epoch,
                    )
                    return
                if state_epoch is None:
                    state["owner_epoch"] = exec_epoch
                # P0: 도구 호출 중 save_key 변경으로 heartbeat 경로를 우회해 lease 만료되는 버그 수정
                _now_hb = _bg_time.monotonic()
                if _now_hb - float(state.get("_last_lease_heartbeat_ts") or 0) >= _EXECUTION_HEARTBEAT_SECONDS:
                    _lease_renewed = await _heartbeat_execution_lease(conn, _eid, exec_epoch)
                    state["_last_lease_heartbeat_ts"] = _now_hb
                    if not _lease_renewed:
                        state["completed"] = True
                        state["_terminal_execution_closed"] = True
                        state["_producer_incomplete_exit"] = "execution_lease_lost_on_renewal"
                        logger.warning(
                            "interim_save_lease_renewal_failed session=%s execution=%s epoch=%s",
                            session_id[:8], str(_eid)[:8], exec_epoch,
                        )
                        return
                await _archive_competing_stream_placeholder(conn, _sid, _eid)
                # The ownership predicate belongs in the same SQL statement as the
                # message mutation.  A scanner can claim a new epoch after the
                # SELECT above; a second unfenced UPSERT would otherwise let the old
                # producer overwrite the new generation's placeholder.
                _row = await conn.fetchrow(
                    """INSERT INTO chat_messages (session_id, execution_id, role, content, intent, model_used, tools_called)
                       SELECT $1, $2, 'assistant', $3, 'streaming_placeholder', 'streaming', $4::jsonb
                       WHERE EXISTS (
                         SELECT 1 FROM chat_turn_executions
                         WHERE id = $2
                           AND status IN ('running', 'retrying')
                           AND completed_at IS NULL
                           AND owner_instance = $5
                           AND owner_epoch = $6
                       )
                       ON CONFLICT (execution_id) WHERE intent = 'streaming_placeholder' AND execution_id IS NOT NULL
                       DO UPDATE SET content = EXCLUDED.content, tools_called = $4::jsonb, edited_at = NOW()
                       WHERE EXISTS (
                         SELECT 1 FROM chat_turn_executions
                         WHERE id = $2
                           AND status IN ('running', 'retrying')
                           AND completed_at IS NULL
                           AND owner_instance = $5
                           AND owner_epoch = $6
                       )
                       RETURNING id, (xmax = 0) AS is_new""",
                    _sid,
                    _eid,
                    display_content,
                    _tool_events_json,
                    _EXECUTION_OWNER_INSTANCE,
                    state.get("owner_epoch"),
                )
                if not _row:
                    logger.info(
                        "interim_save_skipped_terminal_race session=%s execution=%s",
                        session_id[:8],
                        str(_eid)[:8],
                    )
                    return
                _is_new = bool(_row and _row["is_new"])
                await conn.execute(
                    """
                    WITH upd_exec AS (
                        UPDATE chat_turn_executions
                        SET assistant_message_id = CASE
                                WHEN assistant_message_id IS NULL
                                  OR NOT EXISTS (
                                      SELECT 1
                                      FROM chat_messages m
                                      WHERE m.id = assistant_message_id
                                  )
                                THEN $4
                                ELSE assistant_message_id
                            END,
                            status = CASE WHEN completed_at IS NULL THEN 'running' ELSE status END,
                            last_event_id = COALESCE($5, last_event_id),
                            heartbeat_at = NOW(),
                            lease_expires_at = NOW() + ($7::int * INTERVAL '1 second'),
                            updated_at = NOW()
                        WHERE id = $2
                          AND ($6::boolean OR (status IN ('running', 'retrying') AND completed_at IS NULL))
                          AND owner_instance = $8
                          AND owner_epoch = $9
                        RETURNING id
                    )
                    UPDATE chat_sessions
                    SET message_count = CASE WHEN $3 THEN message_count + 1 ELSE message_count END,
                        current_execution_id = $2,
                        updated_at = NOW()
                    WHERE id = $1
                      AND EXISTS (SELECT 1 FROM upd_exec)
                    """,
                    _sid,
                    _eid,
                    _is_new,
                    _row["id"] if _row else None,
                    state.get("last_event_id"),
                    force,
                    _EXECUTION_LEASE_SECONDS,
                    _EXECUTION_OWNER_INSTANCE,
                    state.get("owner_epoch"),
                )
                state["_last_lease_heartbeat_ts"] = _bg_time.monotonic()
            else:
                _resolved_eid, _resolved_pid = await _resolve_stream_execution_binding(conn, _sid)
                if _resolved_eid:
                    state["execution_id"] = str(_resolved_eid)
                    _row = await conn.fetchrow(
                        """INSERT INTO chat_messages (session_id, execution_id, role, content, intent, model_used, tools_called)
                           VALUES ($1, $2, 'assistant', $3, 'streaming_placeholder', 'streaming', $4::jsonb)
                           ON CONFLICT (execution_id) WHERE intent = 'streaming_placeholder' AND execution_id IS NOT NULL
                           DO UPDATE SET content = EXCLUDED.content, tools_called = $4::jsonb, edited_at = NOW()
                           RETURNING id, (xmax = 0) AS is_new""",
                        _sid,
                        _resolved_eid,
                        display_content,
                        _tool_events_json,
                    )
                    if _row:
                        await conn.execute(
                            """
                            UPDATE chat_turn_executions
                            SET assistant_message_id = COALESCE(assistant_message_id, $2),
                                status = CASE WHEN completed_at IS NULL THEN 'running' ELSE status END,
                                updated_at = NOW()
                            WHERE id = $1
                              AND status IN ('running', 'retrying')
                              AND completed_at IS NULL
                            """,
                            _resolved_eid,
                            _row["id"],
                        )
                        await conn.execute(
                            """
                            UPDATE chat_sessions
                            SET message_count = CASE WHEN $3 THEN message_count + 1 ELSE message_count END,
                                current_execution_id = $2,
                                updated_at = NOW()
                            WHERE id = $1
                            """,
                            _sid,
                            _resolved_eid,
                            bool(_row["is_new"]),
                        )
                else:
                    # execution_id 없이 중단/진행 버블을 새로 만들지 않는다.
                    # 기존 orphan placeholder가 있으면 원인만 기록해 완료 오표기를 막는다.
                    _orphan = await _mark_orphan_stream_placeholder(
                        conn,
                        _sid,
                        placeholder_id=_resolved_pid,
                        content=display_content,
                        reason="orphan_placeholder_no_execution",
                    )
                    logger.warning(
                        "interim_save_orphan_placeholder_blocked session=%s content_len=%s placeholder=%s",
                        session_id[:8],
                        len(_strip_streaming_progress_markers(content or "")),
                        str(_orphan["id"])[:8] if _orphan else "-",
                    )
                    return
        _sc = state.get("_save_count", 0) + 1
        state["_save_count"] = _sc
        (logger.info if _sc <= 2 else logger.debug)(
            "interim_save session=%s execution=%s tools=%s content_len=%s n=%d",
            session_id[:8],
            str(_eid)[:8] if _eid else "-",
            tool_count,
            len(content),
            _sc,
        )
    except Exception as e:
        _err_str = str(e)
        if "idx_one_assistant_per_execution" in _err_str or "23505" in getattr(e, "sqlstate", ""):
            state["completed"] = True
            state["_terminal_execution_closed"] = True
            logger.info(
                "interim_save_skipped_already_finalized session=%s execution=%s",
                session_id[:8],
                str(state.get("execution_id", "-"))[:8],
            )
            return
        _fail_count = state.get("_interim_save_fail_count", 0) + 1
        state["_interim_save_fail_count"] = _fail_count
        if _fail_count >= 3:
            state["completed"] = True
            state["_interim_save_gave_up"] = True
            logger.warning(
                "interim_save_gave_up session=%s after %d consecutive failures: %s",
                session_id[:8], _fail_count, e,
            )
        else:
            logger.warning(f"interim_save_failed session={session_id[:8]} attempt={_fail_count}: {e}")


async def _delete_streaming_placeholder(
    session_id: str,
    execution_id: Optional[str] = None,
    *,
    raise_on_error: bool = False,
) -> None:
    """스트리밍 완료 후 placeholder 메시지 삭제 (최종 응답이 별도로 저장되므로).
    안전장치: 최종 응답이 없으면 placeholder를 최종 응답으로 전환.
    Race condition 완화: placeholder 생성 이전 user 메시지 이후 정상 응답이 있으면 promote 안 함."""
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            # placeholder 조회
            if execution_id:
                placeholder = await conn.fetchrow(
                    "SELECT id, content, created_at FROM chat_messages WHERE execution_id = $1 AND intent = 'streaming_placeholder' ORDER BY created_at DESC LIMIT 1",
                    uuid.UUID(execution_id),
                )
            else:
                placeholder = await conn.fetchrow(
                    "SELECT id, content, created_at FROM chat_messages WHERE session_id = $1 AND intent = 'streaming_placeholder' ORDER BY created_at DESC LIMIT 1",
                    uuid.UUID(session_id),
                )
            if not placeholder:
                return
            if not execution_id:
                _resolved_eid, _resolved_pid = await _resolve_stream_execution_binding(
                    conn,
                    uuid.UUID(session_id),
                    placeholder_id=placeholder["id"],
                )
                if _resolved_eid:
                    execution_id = str(_resolved_eid)
                    placeholder = await conn.fetchrow(
                        "SELECT id, content, created_at FROM chat_messages WHERE id = $1",
                        _resolved_pid or placeholder["id"],
                    )
                else:
                    await _mark_orphan_stream_placeholder(
                        conn,
                        uuid.UUID(session_id),
                        placeholder_id=placeholder["id"],
                        content=placeholder["content"] or "",
                        reason="orphan_placeholder_no_execution",
                    )
                    logger.warning(
                        "placeholder_delete_orphan_blocked session=%s placeholder=%s",
                        session_id[:8],
                        str(placeholder["id"])[:8],
                    )
                    return
            if execution_id:
                _live_execution = await conn.fetchval(
                    """
                    SELECT 1
                    FROM chat_turn_executions
                    WHERE id = $1
                      AND status IN ('running', 'retrying')
                      AND completed_at IS NULL
                    LIMIT 1
                    """,
                    uuid.UUID(execution_id),
                )
                if _live_execution:
                    await conn.execute(
                        """
                        UPDATE chat_turn_executions te
                        SET assistant_message_id = CASE
                                WHEN te.assistant_message_id IS NULL
                                  OR NOT EXISTS (
                                      SELECT 1
                                      FROM chat_messages m
                                      WHERE m.id = te.assistant_message_id
                                  )
                                THEN $2
                                ELSE te.assistant_message_id
                            END,
                            updated_at = NOW()
                        WHERE te.id = $1
                          AND te.status IN ('running', 'retrying')
                          AND te.completed_at IS NULL
                        """,
                        uuid.UUID(execution_id),
                        placeholder["id"],
                    )
                    logger.warning(
                        "placeholder_delete_skipped_live_execution session=%s execution=%s placeholder=%s",
                        session_id[:8],
                        str(execution_id)[:8],
                        str(placeholder["id"])[:8],
                    )
                    return

            # 최종 응답이 이미 저장되었는지 확인
            # 1순위: placeholder보다 이전 user 메시지 이후에 정상 assistant 응답이 있는지 (race condition 완화)
            # "정상 응답" = model_used가 실제 모델명(streaming/recovered/stopped/interrupted 제외)
            _last_user_before = await conn.fetchval(
                """SELECT created_at FROM chat_messages
                   WHERE session_id = $1 AND role = 'user'
                     AND created_at < $2
                   ORDER BY created_at DESC LIMIT 1""",
                uuid.UUID(session_id), placeholder['created_at'],
            )
            if _last_user_before:
                # 해당 user 메시지 이후에 정상 저장된 assistant 응답이 있는지 확인
                final_exists = await conn.fetchval(
                    """SELECT count(*) FROM chat_messages
                       WHERE session_id = $1 AND role = 'assistant'
                       AND intent IS DISTINCT FROM 'streaming_placeholder'
                       AND id != $2
                       AND created_at > $3
                       AND model_used IS NOT NULL
                       AND model_used NOT IN ('streaming', 'recovered', 'stopped', 'interrupted', 'semantic_cache')""",
                    uuid.UUID(session_id), placeholder['id'], _last_user_before,
                )
            else:
                # user 메시지가 없으면 기존 방식으로 폴백 (placeholder 이후 assistant 응답 확인)
                final_exists = await conn.fetchval(
                    """SELECT count(*) FROM chat_messages
                        WHERE session_id = $1 AND role = 'assistant'
                        AND intent IS DISTINCT FROM 'streaming_placeholder'
                        AND id != $2
                        AND created_at >= $3""",
                    uuid.UUID(session_id), placeholder['id'], placeholder['created_at'],
                )

            if final_exists and final_exists > 0:
                # 최종 응답 있음 → placeholder 안전하게 삭제
                await conn.execute(
                    "DELETE FROM chat_messages WHERE id = $1",
                    placeholder['id'],
                )
                await conn.execute(
                    "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
                    uuid.UUID(session_id),
                )
                logger.info(f"placeholder_deleted session={session_id[:8]}")
            else:
                # 최종 응답 없음 → placeholder를 최종 응답으로 전환 (응답 소실 방지)
                content = placeholder['content'] or ""
                # 마커 텍스트 제거 (⏳ 생성 중... 잔류 방지)
                content = re.sub(r'\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\s*$', '', content).rstrip()
                if content.strip():
                    # 동일 내용 recovered 중복 방지 (앞 50자 비교)
                    _prefix = content[:50]
                    _dup_exists = await conn.fetchval(
                        "SELECT count(*) FROM chat_messages WHERE session_id = $1 AND role = 'assistant' "
                        "AND model_used IN ('recovered', 'recovered_from_redis') "
                        "AND LEFT(content, 50) = $2 AND id != $3",
                        uuid.UUID(session_id), _prefix, placeholder['id'],
                    )
                    if _dup_exists and _dup_exists > 0:
                        # 중복 → 삭제
                        await conn.execute("DELETE FROM chat_messages WHERE id = $1", placeholder['id'])
                        await conn.execute(
                            "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
                            uuid.UUID(session_id),
                        )
                        logger.info(f"placeholder_dedup_deleted session={session_id[:8]} — same recovered already exists")
                    else:
                        # 최종 응답 저장이 없으면 완료 후보로 보존하지 않는다.
                        # intent=NULL/model_used=interrupted는 프론트에서 일반 assistant와 섞여
                        # completed 실행의 마지막 버블처럼 보일 수 있다.
                        await conn.execute(
                            "UPDATE chat_messages SET content = $2, intent = 'interrupted_partial', model_used = 'interrupted' WHERE id = $1",
                            placeholder['id'], content,
                        )
                        if execution_id:
                            await conn.execute(
                                """
                                UPDATE chat_turn_executions
                                SET status = 'interrupted',
                                    interrupt_category = 'final_save_missing',
                                    error_message = COALESCE(NULLIF(error_message, ''), 'final_save_missing_placeholder_preserved'),
                                    completed_at = COALESCE(completed_at, NOW()),
                                    updated_at = NOW(),
                                    assistant_message_id = COALESCE(assistant_message_id, $2)
                                WHERE id = $1
                                  AND status IN ('running', 'retrying', 'completed')
                                """,
                                uuid.UUID(execution_id),
                                placeholder['id'],
                            )
                        logger.warning(f"placeholder_interrupted_partial session={session_id[:8]} — final save missing, placeholder preserved as interrupted_partial")
                else:
                    # [2026-05-20] 빈 placeholder도 DELETE 대신 안내로 보존 — 응답 버블 사라짐 방지
                    await conn.execute(
                        "UPDATE chat_messages SET content = $2, intent = 'interruption_notice', model_used = 'interrupted' WHERE id = $1",
                        placeholder['id'], "⚠️ 응답이 중단되었습니다. 다시 시도해 주세요.",
                    )
                    if execution_id:
                        await conn.execute(
                            """
                            UPDATE chat_turn_executions
                            SET status = 'interrupted',
                                interrupt_category = 'final_save_missing',
                                error_message = COALESCE(NULLIF(error_message, ''), 'final_save_missing_empty_placeholder'),
                                completed_at = COALESCE(completed_at, NOW()),
                                updated_at = NOW(),
                                assistant_message_id = COALESCE(assistant_message_id, $2)
                            WHERE id = $1
                              AND status IN ('running', 'retrying', 'completed')
                            """,
                            uuid.UUID(execution_id),
                            placeholder['id'],
                        )
                    logger.warning(f"empty_placeholder_interruption_notice session={session_id[:8]} — interrupted notice")
    except Exception as e:
        if raise_on_error:
            raise
        logger.warning(f"delete_placeholder_failed session={session_id[:8]}: {e}")


def _begin_streaming_turn_state(session_id: str) -> Dict[str, Any]:
    """Replace a previous turn snapshot without breaking wrapper references.

    ``with_background_completion`` keeps a local reference to this dictionary.
    Mutating it in place is therefore required: assigning a new dict here would
    let the wrapper continue publishing the previous turn.  Clearing the
    completed snapshot before the first ``stream_start`` also prevents status
    polling from presenting the previous answer as the new turn.
    """
    started_at = _bg_time.monotonic()
    fresh_state: Dict[str, Any] = {
        "content": "",
        "tool_count": 0,
        "last_tool": "",
        "last_save": started_at,
        "started_at": started_at,
        "tool_events": [],
        "execution_id": None,
        "last_event_id": None,
        "saw_done_event": False,
        "last_event_at": started_at,
        "first_response_at": None,
        "last_idle_save": 0.0,
        "client_gone": False,
        "client_gone_since": None,
        "completed": False,
        "workspace": "",
    }
    state = _streaming_state.get(session_id)
    if isinstance(state, dict):
        state.clear()
        state.update(fresh_state)
    else:
        state = fresh_state
        _streaming_state[session_id] = state
    return state


# Execution identity is separate from the session background-task slot: direct SSE
# and relay consumers may never occupy that slot, or may be displaced in it.
_generation_tasks: dict[str, dict] = {}
_generation_contexts: dict = {}


def _execution_generation_alive(execution_id: str) -> bool:
    record = _generation_tasks.get(str(execution_id))
    task = record.get("task") if record else None
    return task is not None and not task.done()


async def _generation_heartbeat(session_id: str, record: dict) -> None:
    while True:
        await _heartbeat_asyncio.sleep(10)
        eid = record.get("execution_id")
        if not eid or not _execution_generation_alive(eid):
            continue
        state = _streaming_state.get(session_id)
        if not state or str(state.get("execution_id")) != eid or state.get("completed"):
            continue
        state["updated_at"] = _bg_time.monotonic()
        try:
            async with get_pool().acquire() as conn:
                if not await _heartbeat_execution_lease(conn, eid, record["owner_epoch"]):
                    record["task"].cancel()
                    return
        except Exception as exc:
            logger.warning("generation_heartbeat_failed execution=%s error=%s", eid[:8], exc)


def _track_generation_stream(func):
    from functools import wraps

    @wraps(func)
    async def tracked(session_id, *args, **kwargs):
        record = {}
        gen = func(session_id, *args, **kwargs)
        pump = _heartbeat_asyncio.create_task(_generation_heartbeat(session_id, record))
        try:
            while True:
                task = _heartbeat_asyncio.current_task()
                record["task"] = task
                _generation_contexts[task] = record
                try:
                    chunk = await gen.__anext__()
                except StopAsyncIteration:
                    break
                finally:
                    if _generation_contexts.get(task) is record:
                        _generation_contexts.pop(task, None)
                yield chunk
        finally:
            pump.cancel()
            await _heartbeat_asyncio.gather(pump, return_exceptions=True)
            try:
                await gen.aclose()
            finally:
                eid = record.get("execution_id")
                if _generation_tasks.get(eid) is record:
                    _generation_tasks.pop(eid, None)

    return tracked


def _bind_streaming_turn_execution(session_id: str, execution_id: str) -> Dict[str, Any]:
    """Bind only the current turn state to its newly-created execution."""
    state = _streaming_state.get(session_id)
    if not isinstance(state, dict) or state.get("completed"):
        state = _begin_streaming_turn_state(session_id)
    state["execution_id"] = execution_id
    state["owner_epoch"] = _expected_execution_write_epoch(execution_id)
    record = _generation_contexts.get(_heartbeat_asyncio.current_task())
    if record is not None:
        record.update(execution_id=str(execution_id), owner_epoch=state["owner_epoch"])
        _generation_tasks[str(execution_id)] = record
    state["completed"] = False
    state.pop("_completed_delivered_at", None)
    return state


async def with_background_completion(
    gen: AsyncGenerator[str, None],
    session_id: str,
) -> AsyncGenerator[str, None]:
    """SSE generator를 Queue 기반으로 감싸서, 클라이언트 연결 종료에도 DB 저장 보장.

    동작 방식:
    1. Producer task: gen을 소비하여 Queue에 chunk를 넣음 (독립 태스크)
    2. Heartbeat task: 8초 간격 독립 heartbeat → Queue에 직접 주입 (도구 실행 중에도 보장)
    3. Consumer (이 generator): Queue에서 읽어 yield (SSE 전달)
    4. 클라이언트 disconnect → consumer만 중단, producer는 계속 실행 → DB 저장 완료
    5. 클라이언트 disconnect 후 10초마다 중간 결과를 DB에 저장 (세션 돌아왔을 때 보임)
    """
    queue: _heartbeat_asyncio.Queue = _heartbeat_asyncio.Queue(maxsize=500)
    _client_gone = False
    # heartbeat 정지 신호 — producer 완료 또는 client disconnect 시 set
    _hb_stop = _heartbeat_asyncio.Event()

    # 스트리밍 상태 초기화 — monotonic 한 번만 호출하여 started_at/last_save 일관성 보장
    state = _begin_streaming_turn_state(session_id)

    _client_gone_since: float = 0  # 클라이언트 이탈 시각 (monotonic)

    _token_idx = 0  # Redis Stream 토큰 인덱스

    async def _maybe_interim_save_after_disconnect() -> bool:
        if state.get("completed") or state.get("_terminal_execution_closed"):
            return False
        # 본문 길이만으로 단락하지 않는다: 도구만 도는 구간은 본문이 0자로 유지되므로
        # 변경 감지·lease heartbeat 는 _interim_save_streaming 의 save_key 가 단독으로 맡는다.
        await _interim_save_streaming(session_id, state)
        return not bool(state.get("_terminal_execution_closed"))

    async def _queue_stream_item(item: Any, *, timeout: float = 5.0) -> bool:
        """Send an SSE item without letting a detached browser block the LLM producer."""
        if _client_gone:
            return False
        try:
            await _heartbeat_asyncio.wait_for(queue.put(item), timeout=timeout)
            return True
        except _heartbeat_asyncio.TimeoutError:
            state["_sse_queue_drop_count"] = int(state.get("_sse_queue_drop_count") or 0) + 1
            logger.warning(
                "sse_queue_backpressure_drop session=%s execution=%s queue_size=%s drops=%s",
                session_id[:8],
                str(state.get("execution_id") or "")[:8],
                queue.qsize(),
                state["_sse_queue_drop_count"],
            )
            # Client delivery is best-effort. Do not stop the LLM producer or DB finalization
            # just because the browser/SSE queue is not draining.
            return True

    async def _ensure_execution_completed_in_db() -> None:
        execution_id = state.get("execution_id")
        if not execution_id:
            return
        execution_uuid = uuid.UUID(str(execution_id))
        clean_content = _strip_streaming_progress_markers(state.get("content", ""))
        if clean_content:
            for tag in ("function_calls", "function_response", "function_results", "tool_results", "tool_call", "tool_response"):
                clean_content = re.sub(rf'<{tag}>.*?</{tag}>', '', clean_content, flags=re.DOTALL)
                clean_content = re.sub(rf'<{tag}>.*', '', clean_content, flags=re.DOTALL)
            clean_content = re.sub(r'<invoke\s+name=[^>]*>.*?</invoke>', '', clean_content, flags=re.DOTALL)
            clean_content = re.sub(r'<invoke\s+name=[^>]*>.*', '', clean_content, flags=re.DOTALL)
            clean_content = clean_content.strip()
        stream_clean_content = clean_content
        pool = get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                exec_row = await conn.fetchrow(
                    """
                    SELECT id, session_id, assistant_message_id, requested_model, actual_model,
                           status, completed_at, owner_instance, owner_epoch
                    FROM chat_turn_executions
                    WHERE id = $1
                    FOR UPDATE
                    """,
                    execution_uuid,
                )
                if (
                    not exec_row
                    or exec_row["status"] not in ("running", "retrying")
                    or exec_row["completed_at"] is not None
                ):
                    return
                expected_epoch = state.get("owner_epoch")
                if expected_epoch is None:
                    logger.warning(
                        "completion_guard_skipped_missing_epoch session=%s execution=%s",
                        session_id[:8], str(execution_uuid)[:8],
                    )
                    return
                exec_owner = exec_row.get("owner_instance", _EXECUTION_OWNER_INSTANCE)
                exec_epoch = exec_row.get("owner_epoch", expected_epoch or 0)
                if (
                    exec_owner != _EXECUTION_OWNER_INSTANCE
                    or (expected_epoch is not None and int(exec_epoch or 0) != int(expected_epoch))
                ):
                    logger.warning(
                        "completion_guard_skipped_lease_lost session=%s execution=%s owner=%s epoch=%s expected_epoch=%s",
                        str(exec_row["session_id"])[:8],
                        str(execution_uuid)[:8],
                        str(exec_owner or "-")[:80],
                        exec_epoch,
                        expected_epoch,
                    )
                    return

                assistant_row = None
                if exec_row["assistant_message_id"]:
                    assistant_row = await conn.fetchrow(
                        "SELECT id, intent, model_used, content FROM chat_messages WHERE id = $1 AND role = 'assistant'",
                        exec_row["assistant_message_id"],
                    )
                if not assistant_row:
                    assistant_row = await conn.fetchrow(
                        """
                        SELECT id, intent, model_used, content
                        FROM chat_messages
                        WHERE execution_id = $1
                          AND role = 'assistant'
                        ORDER BY
                          CASE
                            WHEN intent = 'streaming_placeholder' THEN 3
                            WHEN model_used = 'interrupted'
                              OR intent IN ('interrupted_partial', 'interruption_notice') THEN 2
                            ELSE 1
                          END DESC,
                          length(COALESCE(content, '')) DESC,
                          created_at DESC
                        LIMIT 1
                        """,
                        execution_uuid,
                    )

                if assistant_row and not clean_content:
                    clean_content = _strip_streaming_progress_markers(assistant_row["content"] or "")
                    clean_content = clean_content.strip()

                assistant_row_interrupted = bool(
                    assistant_row
                    and (
                        assistant_row["intent"] in ("interrupted_partial", "interruption_notice")
                        or assistant_row["model_used"] == "interrupted"
                    )
                )
                if assistant_row_interrupted and not stream_clean_content:
                    await _mark_execution_interrupted(
                        conn,
                        str(exec_row["session_id"]),
                        str(execution_uuid),
                        "completion_contract_unresolved:completed_without_non_interrupted_assistant",
                        partial_content=clean_content,
                    )
                    logger.warning(
                        "completion_guard_reopened_interrupted_assistant session=%s execution=%s",
                        str(exec_row["session_id"])[:8],
                        str(execution_uuid)[:8],
                    )
                    return

                if assistant_row and clean_content:
                    assistant_message_id = assistant_row["id"]
                    _guard_saw_done = bool(state.get("saw_done_event"))
                    if not _guard_saw_done and _looks_like_incomplete_progress_tail(clean_content):
                        reason = _stream_interrupt_diagnostic_reason(
                            "completion_guard_incomplete_progress_tail",
                            state,
                        )
                        await _mark_execution_interrupted(
                            conn,
                            str(exec_row["session_id"]),
                            str(execution_uuid),
                            reason,
                            partial_content=clean_content,
                            placeholder_id=str(assistant_message_id),
                            delete_empty_placeholder=False,
                        )
                        logger.warning(
                            "completion_guard_blocked_incomplete_tail session=%s execution=%s assistant=%s reason=%s tail=%r",
                            str(exec_row["session_id"])[:8],
                            str(execution_uuid)[:8],
                            str(assistant_message_id)[:8],
                            reason[:300],
                            clean_content[-180:],
                        )
                        return
                    if (
                        assistant_row["intent"] == "streaming_placeholder"
                        or assistant_row["intent"] in ("interrupted_partial", "interruption_notice")
                        or assistant_row["model_used"] == "interrupted"
                    ):
                        await conn.execute(
                            """
                            UPDATE chat_messages
                            SET content = $1,
                                intent = NULL,
                                model_used = COALESCE($2, model_used),
                                edited_at = NOW()
                            WHERE id = $3
                            """,
                            clean_content,
                            exec_row["actual_model"] or exec_row["requested_model"],
                            assistant_message_id,
                        )
                    await conn.execute(
                        """
                        DELETE FROM chat_messages
                        WHERE execution_id = $1
                          AND role = 'assistant'
                          AND id <> $2
                          AND (
                            intent IN ('streaming_placeholder', 'interrupted_partial', 'interruption_notice')
                            OR model_used IN ('streaming', 'interrupted')
                          )
                        """,
                        execution_uuid,
                        assistant_message_id,
                    )
                elif clean_content:
                    _guard_saw_done2 = bool(state.get("saw_done_event"))
                    # 완료 판정의 원칙은 "모델이 done 을 보냈는가" 다. done 이 없다는 건
                    # 모델이 끝났다고 선언한 적이 없다는 뜻이므로 기본값은 미완료로 둔다.
                    # 종전에는 꼬리 문구 검사만 통과하면 완료로 승격시켜, 도구 30회를
                    # 쓰고 최종 산출물 없이 끊긴 턴이 조용히 "완료"로 기록되었다
                    # (2026-09-12 세션 2c929b8e). 명시적 완료 신호가 있을 때만 예외로 인정한다.
                    _guard_incomplete = (
                        not _guard_saw_done2
                        and (
                            _looks_like_incomplete_progress_tail(clean_content)
                            or not _has_completion_signal(clean_content)
                        )
                    )
                    if _guard_incomplete:
                        reason = _stream_interrupt_diagnostic_reason(
                            "completion_guard_no_done_event"
                            if not _looks_like_incomplete_progress_tail(clean_content)
                            else "completion_guard_incomplete_progress_tail",
                            state,
                        )
                        await _mark_execution_interrupted(
                            conn,
                            str(exec_row["session_id"]),
                            str(execution_uuid),
                            reason,
                            partial_content=clean_content,
                            delete_empty_placeholder=False,
                        )
                        logger.warning(
                            "completion_guard_blocked_incomplete_tail session=%s execution=%s assistant=- reason=%s tail=%r",
                            str(exec_row["session_id"])[:8],
                            str(execution_uuid)[:8],
                            reason[:300],
                            clean_content[-180:],
                        )
                        return
                    assistant_message_id = await conn.fetchval(
                        """
                        INSERT INTO chat_messages (session_id, execution_id, role, content, model_used, tools_called)
                        VALUES ($1, $2, 'assistant', $3, $4, $5::jsonb)
                        RETURNING id
                        """,
                        exec_row["session_id"],
                        execution_uuid,
                        clean_content,
                        exec_row["actual_model"] or exec_row["requested_model"],
                        json.dumps(normalize_tool_events(state.get("tool_events", []))),
                    )
                    await conn.execute(
                        "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1",
                        exec_row["session_id"],
                    )
                else:
                    await _mark_execution_interrupted(
                        conn,
                        str(exec_row["session_id"]),
                        str(execution_uuid),
                        "completed_without_assistant_message",
                        partial_content="",
                    )
                    logger.error(
                        "execution_done_without_assistant_message session=%s execution=%s",
                        str(exec_row["session_id"])[:8],
                        str(execution_uuid)[:8],
                    )
                    return

                await conn.execute(
                    """
                    UPDATE chat_turn_executions
                    SET assistant_message_id = $2,
                        actual_model = COALESCE(actual_model, requested_model, 'unknown'),
                        last_event_id = COALESCE($5, last_event_id),
                        status = 'completed',
                        error_message = NULL,
                        completed_at = COALESCE(completed_at, NOW()),
                        heartbeat_at = NOW(),
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND status IN ('running', 'retrying')
                      AND owner_instance = $3
                      AND owner_epoch = $4
                    """,
                    execution_uuid,
                    assistant_message_id,
                    _EXECUTION_OWNER_INSTANCE,
                    int(exec_epoch or 0),
                    state.get("last_event_id"),
                )
                await _archive_interrupted_siblings_for_completed_execution(
                    conn,
                    execution_uuid,
                    assistant_message_id,
                    reason="completion_guard_marked_completed",
                )
                try:
                    await _complete_applied_interrupts(
                        conn, exec_row["session_id"], execution_uuid, state, exec_epoch, stream_clean_content,
                    )
                except Exception as _done_err:
                    logger.warning("interrupt_done_state_failed session=%s error=%s", str(exec_row["session_id"])[:8], str(_done_err)[:160])
                logger.info(
                    "completion_guard_marked_completed session=%s execution=%s assistant=%s content_len=%s saw_done=%s tool_count=%s last_tool=%s queue_drops=%s",
                    str(exec_row["session_id"])[:8],
                    str(execution_uuid)[:8],
                    str(assistant_message_id)[:8],
                    len(clean_content),
                    bool(state.get("saw_done_event")),
                    int(state.get("tool_count") or 0),
                    _diagnostic_token(state.get("last_tool")),
                    int(state.get("_sse_queue_drop_count") or 0),
                )
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET current_execution_id = CASE
                            WHEN current_execution_id = $2 THEN NULL
                            ELSE current_execution_id
                        END,
                        updated_at = NOW()
                    WHERE id = $1
                    """,
                    exec_row["session_id"],
                    execution_uuid,
                )

    async def _regenerate_stream(session_id: str, partial_content: str, model: Optional[str] = None) -> AsyncGenerator[str, None]:
        """에러 후 재시도: 마지막 user 메시지를 기반으로 스트리밍 재생성."""
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        model = model or _mr.role_scalar("default_chat_model")
        pool = get_pool()
        _sid = uuid.UUID(session_id)
        async with pool.acquire() as conn:
            last_user = await conn.fetchval(
                "SELECT content FROM chat_messages WHERE session_id = $1 AND role = 'user' ORDER BY created_at DESC LIMIT 1",
                _sid,
            )
            workspace = await conn.fetchval(
                "SELECT w.name FROM chat_workspaces w JOIN chat_sessions s ON s.workspace_id = w.id WHERE s.id = $1",
                _sid,
            )

        last_user = _strip_internal_continuation_context(last_user or "")
        if not last_user:
            return

        from app.services.intent_router import IntentResult
        from app.services.model_selector import call_stream
        from app.services.tool_registry import ToolRegistry

        _continue_prompt = ""
        if partial_content:
            _continue_prompt = (
                "\n\n[이전 응답이 중단되었습니다. 아래 부분까지 생성되었으니 이어서 작성해주세요]\n"
                f"{partial_content[-500:]}\n"
                "[여기서부터 이어서 생성]"
            )

        if not await _owns_execution_before_model_start(
            state.get("execution_id"), state.get("owner_epoch"), state,
        ):
            return
        async for event in call_stream(
            intent_result=IntentResult(
                intent="strategy",
                model=model,
                use_tools=True,
                tool_group="all",
            ),
            model_override=model,
            messages=[{"role": "user", "content": last_user + _continue_prompt}],
            tools=_session_role_guard.filter_offered_tools(ToolRegistry().get_tools("all")),
            system_prompt=f"워크스페이스: {workspace or 'CEO'}. 이전 응답이 중단되어 이어서 생성합니다.",
            session_id=session_id,
        ):
            if isinstance(event, dict):
                yield f"data: {json.dumps(event)}\n\n"
            elif isinstance(event, str):
                yield event

    async def _producer():
        _model_start_fenced_context.set(False)
        await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
        nonlocal _client_gone, _client_gone_since, _token_idx
        _my_task = _heartbeat_asyncio.current_task()
        _retry_session_token = _retry_tenant_token = _retry_turn_token = None

        async def _send_long_turn_notice() -> None:
            nonlocal _token_idx
            _token_idx = await _deliver_long_turn_notice(state, session_id, _token_idx, _queue_stream_item)

        try:
            async for chunk in gen:
                _entry_id = None
                _event_type = None
                if 'data: {' in chunk:
                    try:
                        _d = json.loads(chunk[chunk.index('{'):chunk.rstrip().rindex('}') + 1])
                        _t = _d.get("type", "")
                        _event_type = _t
                        if _t:
                            state["last_event_type"] = _t
                        # APPLIED 이후 첫 실제 출력이 나오면 WORKING 으로 올린다.
                        if _t == "interrupt_applied" and not _d.get("relay_wait"):
                            state["_interrupt_work_pending"] = True
                        elif _t in ("delta", "tool_use") and state.get("_interrupt_work_pending"):
                            state["_interrupt_work_pending"] = False
                            await _interrupt_lifecycle.promote_working(session_id, state.get("execution_id"))
                        if _t == "stream_start":
                            _execution_id = _d.get("execution_id")
                            if _execution_id:
                                state["execution_id"] = str(_execution_id)
                        elif _t == "delta":
                            state["content"] += _d.get("content", "")
                            state["first_response_at"] = state.get("first_response_at") or _bg_time.monotonic()
                        elif _t == "stream_reset" and _d.get("reason") == "interrupt_applied":
                            state["content"] = ""
                        elif _t == "tool_use":
                            state["tool_count"] += 1
                            state["last_tool"] = _d.get("tool_name", "")
                            state["tool_events"].append(_tool_use_event_snapshot(_d))
                            state["first_response_at"] = state.get("first_response_at") or _bg_time.monotonic()
                        elif _t == "tool_result":
                            state["last_tool"] = _d.get("tool_name", "")
                            state["tool_events"].append(_tool_result_event_snapshot(_d))
                            state["first_response_at"] = state.get("first_response_at") or _bg_time.monotonic()
                        elif _t == "thinking":
                            state["tool_events"].append({"type": "thinking", "content": str(_d.get("content", _d.get("thinking", "")))[:300]})
                            state["first_response_at"] = state.get("first_response_at") or _bg_time.monotonic()
                        elif _t == "done":
                            state["saw_done_event"] = True
                            state["first_response_at"] = state.get("first_response_at") or _bg_time.monotonic()
                        elif _t == "error" and _d.get("reason") in _STREAM_ANSWER_FAILURE_NOTICES:
                            state["_producer_incomplete_exit"] = _d["reason"]
                        elif state.get("user_pinned") and _t in {"error", "interrupted"}:
                            state["_producer_incomplete_exit"] = str(_d.get("reason") or "pinned_model_failed")
                        # Relay progress refreshes the idle clock only after the first response.
                        if _t and (
                            _t != "heartbeat" or (_d.get("relay_progress") and state.get("first_response_at"))
                        ):
                            state["last_event_at"] = _bg_time.monotonic()
                    except Exception:
                        pass
                # Redis Stream 병행 저장 — heartbeat 제외 (불필요한 Redis 발행 ~30% 감소)
                if 'data: {' in chunk and _event_type not in ("heartbeat",):
                    try:
                        _entry_id = await _redis_stream.publish_token(
                            _stream_id_for_state(session_id, state),
                            chunk,
                            _token_idx,
                            owner_epoch=state.get("owner_epoch"),
                        )
                        if _entry_id:
                            state["last_event_id"] = _entry_id
                            _current_stream_event_id.set(str(_entry_id))
                        _token_idx += 1
                    except Exception:
                        pass
                if _event_type == "stream_start" and state.get("execution_id"):
                    state["last_idle_save"] = _bg_time.monotonic()
                    await _interim_save_streaming(session_id, state)
                    if state.get("_terminal_execution_closed"):
                        return
                _queued = await _queue_stream_item((chunk, _entry_id))
                if not _queued and not _client_gone:
                    return
                if _event_type == "tool_use":
                    await _send_long_turn_notice()

                # D-1 partial flush: 3초마다 또는 500자 증가 시 즉시 저장 (heartbeat은 25초)
                if not _client_gone:
                    _now_rt = _bg_time.monotonic()
                    _save_interval = 3 if _event_type not in ("heartbeat", None, "") else 25
                    _content_grew = (
                        len(state.get("content", "")) - state.get("_d1_last_saved_len", 0) >= 500
                    )
                    if _content_grew or _now_rt - state["last_save"] > _save_interval:
                        state["last_save"] = _now_rt
                        state["_d1_last_saved_len"] = len(state.get("content", ""))
                        await _interim_save_streaming(session_id, state)
                        if state.get("_terminal_execution_closed"):
                            return

                # 클라이언트 disconnect 후 처리
                if _client_gone:
                    now = _bg_time.monotonic()
                    # 5초마다 중간 저장 (DB 부하 감소, 500ms dedup 가드 병행)
                    if now - state["last_save"] > 5:
                        state["last_save"] = now
                        await _maybe_interim_save_after_disconnect()
                        if state.get("_terminal_execution_closed"):
                            return
                    # 클라이언트 이탈 후: LLM 활동이 없더라도 watchdog 정책 전에는 자동 종료하지 않는다.
                    # 활동 중인 장시간 작업은 최대 120분까지 보호한다.
                    _idle_since_last_event = now - state.get("last_event_at", _client_gone_since)
                    _effective_cancel_sec = _BG_AUTO_CANCEL_SEC if _idle_since_last_event > 120 else max(_BG_AUTO_CANCEL_SEC, min(_BG_AUTO_CANCEL_SEC * 3, 7200))
                    if _client_gone_since and (now - _client_gone_since) > _effective_cancel_sec:
                        logger.warning(f"bg_auto_cancel: session={session_id[:8]} client gone for {now - _client_gone_since:.0f}s, auto-stopping")
                        await _maybe_interim_save_after_disconnect()
                        # AADS: bool 대신 reason 문자열로 저장 (L1138 reason[:1000] 슬라이싱 호환)
                        state["_producer_incomplete_exit"] = "client_gone_auto_cancel"
                        return  # producer 종료 → finally에서 cleanup
        except BaseException as e:
            # BaseException: CancelledError, GeneratorExit 등 모두 잡음
            import traceback as _tb
            logger.warning(f"bg_producer_error session={session_id}: {type(e).__name__}: {e}\n{''.join(_tb.format_exception(type(e), e, e.__traceback__))}")
            _cancel_reason = ""
            if isinstance(e, _heartbeat_asyncio.CancelledError):
                _cancel_reason = getattr(e, 'args', ('',))[0] if e.args else ""
            state["_producer_exception_type"] = f"{type(e).__name__}:{_cancel_reason}" if _cancel_reason else type(e).__name__
            _err_str = str(e).lower()
            _is_retryable = (
                not isinstance(e, (_heartbeat_asyncio.CancelledError, GeneratorExit, KeyboardInterrupt, SystemExit))
                and (
                    "ratelimit" in type(e).__name__.lower()
                    or any(k in _err_str for k in ("429", "rate", "overloaded", "529", "quota", "timeout", "502", "503", "connection closed", "connection reset"))
                )
            )
            if _is_retryable and not state.get("user_pinned"):
                # 원본 generator가 해제한 문맥을 모델 폴백에도 복원한다.
                from app.services.tool_executor import current_chat_session_id, current_chat_turn, current_tenant_id

                _retry_turn_token = current_chat_turn.set(True)
                _retry_identity = await _session_role_guard.identity_for_session(session_id)
                _retry_session_token = current_chat_session_id.set(session_id)
                _retry_tenant_token = current_tenant_id.set(_retry_identity.tenant_id or "")
                # Regeneration rebuilds the prompt from history without the inline injections.
                state.pop("interrupt_reply_boundaries", None)
                state.pop("initial_interrupt_ids", None)
                _max_retries = 30
                _retry_delay_sec = 3
                _retried = False
                _original_model = state.get("model_used", _mr.role_scalar("default_chat_model"))

                for _retry_idx in range(_max_retries):
                    logger.info(f"stream_retry session={session_id[:8]} attempt={_retry_idx+1}/{_max_retries} model={_original_model} delay={_retry_delay_sec}s")

                    try:
                        _retry_msg = json.dumps({
                            "type": "retry_progress",
                            "attempt": _retry_idx + 1,
                            "max_attempts": _max_retries,
                            "content": f"⏳ 재시도 중 ({_retry_idx+1}/{_max_retries})...",
                        })
                        await _queue_stream_item((f"data: {_retry_msg}\n\n", None))
                    except Exception:
                        pass

                    await _heartbeat_asyncio.sleep(_retry_delay_sec)

                    try:
                        _partial = state.get("content", "").strip()
                        _retry_completed = False
                        _retry_model = _original_model
                        _retry_cost = Decimal("0")
                        _retry_tokens_in = 0
                        _retry_tokens_out = 0
                        _retry_error: Optional[str] = None
                        async for chunk in _regenerate_stream(session_id, _partial, model=_original_model):
                            _entry_id = None
                            if 'data: {' in chunk:
                                try:
                                    _entry_id = await _redis_stream.publish_token(
                                        _stream_id_for_state(session_id, state),
                                        chunk,
                                        _token_idx,
                                        owner_epoch=state.get("owner_epoch"),
                                    )
                                    if _entry_id:
                                        state["last_event_id"] = _entry_id
                                        _current_stream_event_id.set(str(_entry_id))
                                    _token_idx += 1
                                except Exception:
                                    pass
                            _queued = await _queue_stream_item((chunk, _entry_id))
                            if not _queued and not _client_gone:
                                return
                            if 'data: {' in chunk:
                                try:
                                    _d = json.loads(chunk[chunk.index('{'):chunk.rstrip().rindex('}') + 1])
                                    _t = _d.get("type", "")
                                    if _t == "delta":
                                        state["content"] += _d.get("content", "")
                                    elif _t == "tool_use":
                                        state["tool_count"] += 1
                                        state["last_tool"] = _d.get("tool_name", "")
                                        state["tool_events"].append(_tool_use_event_snapshot(_d))
                                        await _send_long_turn_notice()
                                    elif _t == "tool_result":
                                        state["last_tool"] = _d.get("tool_name", "")
                                        state["tool_events"].append(_tool_result_event_snapshot(_d))
                                    elif _t == "thinking":
                                        state["tool_events"].append({"type": "thinking", "content": str(_d.get("content", _d.get("thinking", "")))[:300]})
                                    elif _t == "done":
                                        _retry_completed = True
                                        _retry_model = _d.get("model", _retry_model) or _retry_model
                                        _retry_cost = Decimal(str(_d.get("cost", "0")))
                                        _retry_tokens_in = _d.get("input_tokens", 0) or 0
                                        _retry_tokens_out = _d.get("output_tokens", 0) or 0
                                    elif _t == "error":
                                        _retry_error = _d.get("content", "retry stream error")
                                except Exception:
                                    pass

                        if state.get("_model_start_fenced"):
                            return
                        if _retry_error:
                            raise RuntimeError(_retry_error)
                        if not _retry_completed:
                            raise RuntimeError("retry stream ended without done event")

                        await _save_and_update_session(
                            uuid.UUID(session_id),
                            state.get("content", "").strip(),
                            session_id_str=session_id,
                            model_used=_retry_model,
                            cost=_retry_cost,
                            tokens_in=_retry_tokens_in,
                            tokens_out=_retry_tokens_out,
                            tools_called=state.get("tool_events", []),
                        )
                        if state.get("content", "").strip():
                            state["saw_done_event"] = True
                            _retried = True
                            logger.info(f"stream_retry_success session={session_id[:8]} attempt={_retry_idx+1}")
                            break
                    except Exception as retry_err:
                        logger.warning(f"stream_retry_failed session={session_id[:8]} attempt={_retry_idx+1}: {retry_err}")

                if not _retried:
                    _FALLBACK_CHAIN_429 = _mr.live_map_list("chat_fallback_chain_429")
                    # 단계 기록은 실행 하나에 한 벌이다. 재개 경로가 같은 state 를
                    # 다시 들어와도 이미 시도한 후보(`fallback_tried_models`)를
                    # 공유하므로 새 예산을 만들지 않는다.
                    _fb_trace = state.setdefault("fallback_trace", [])
                    _fb_tried = state.setdefault("fallback_tried_models", [])
                    _primary_reason = _safe_fallback_reason(e)
                    _fb_stage_items = [_fallback_stage_event(
                        _fb_trace, "primary_failed",
                        from_model=_original_model, reason=_primary_reason,
                    )]
                    _last_fb_reason = _primary_reason
                    for _fb_model in _fallback_candidates_once(
                        _original_model, _FALLBACK_CHAIN_429.get(_original_model, []), _fb_tried,
                    ):
                        # 안쪽 call_stream 이 이 후보를 이미 시도했을 수 있다.
                        if _fallback_model_key(_fb_model) in {_fallback_model_key(m) for m in _fb_tried}:
                            continue
                        _fb_tried.append(_fb_model)
                        try:
                            logger.info(f"429_model_fallback session={session_id[:8]} {_original_model}→{_fb_model}")
                            _fb_stage_items.append(_fallback_stage_event(
                                _fb_trace, "fallback_attempt",
                                from_model=_original_model, to_model=_fb_model, reason=_primary_reason,
                            ))
                            for _stage_item in _fb_stage_items:
                                await _queue_stream_item((f"data: {json.dumps(_stage_item, ensure_ascii=False)}\n\n", None))
                            _fb_stage_items = []
                            _fb_ok = False
                            _fb_cost = Decimal("0")
                            _fb_tokens_in = 0
                            _fb_tokens_out = 0
                            async for chunk in _regenerate_stream(session_id, state.get("content", "").strip(), model=_fb_model):
                                _d = None
                                if 'data: {' in chunk:
                                    try:
                                        _d = json.loads(chunk[chunk.index('{'):chunk.rstrip().rindex('}') + 1])
                                    except (json.JSONDecodeError, ValueError):
                                        _d = None
                                if isinstance(_d, dict) and _d.get("type") == "error":
                                    # 원문은 화면에 내보내지 않는다 — 분류만 단계 기록에 남긴다.
                                    raise RuntimeError(_d.get("content", "fallback error"))
                                if isinstance(_d, dict) and _d.get("type") == "model_fallback" and _d.get("to_model"):
                                    if _fallback_model_key(_d.get("to_model")) not in {_fallback_model_key(m) for m in _fb_tried}:
                                        _fb_tried.append(str(_d.get("to_model")))
                                _entry_id = None
                                if 'data: {' in chunk:
                                    try:
                                        _entry_id = await _redis_stream.publish_token(
                                            _stream_id_for_state(session_id, state),
                                            chunk,
                                            _token_idx,
                                            owner_epoch=state.get("owner_epoch"),
                                        )
                                        if _entry_id:
                                            state["last_event_id"] = _entry_id
                                            _current_stream_event_id.set(str(_entry_id))
                                        _token_idx += 1
                                    except Exception:
                                        pass
                                _queued = await _queue_stream_item((chunk, _entry_id))
                                if not _queued and not _client_gone:
                                    return
                                if isinstance(_d, dict):
                                    try:
                                        if _d.get("type") == "delta":
                                            state["content"] += _d.get("content", "")
                                        elif _d.get("type") == "done":
                                            _fb_ok = True
                                            state["model_used"] = _d.get("model", _fb_model)
                                            _fb_cost = Decimal(str(_d.get("cost", "0")))
                                            _fb_tokens_in = _d.get("input_tokens", 0) or 0
                                            _fb_tokens_out = _d.get("output_tokens", 0) or 0
                                    except (ArithmeticError, ValueError):
                                        pass
                            if state.get("_model_start_fenced"):
                                return
                            if _fb_ok:
                                _fb_success_item = _fallback_stage_event(
                                    _fb_trace, "fallback_succeeded",
                                    from_model=_original_model, to_model=_fb_model,
                                )
                                await _queue_stream_item((f"data: {json.dumps(_fb_success_item, ensure_ascii=False)}\n\n", None))
                                state["fallback_info"] = {
                                    "from": _original_model,
                                    "to": _fb_model,
                                    "reason": "429_rate_limit",
                                    "retry_count": _max_retries,
                                    "stages": list(_fb_trace),
                                }
                                await _save_and_update_session(
                                    uuid.UUID(session_id),
                                    state.get("content", "").strip(),
                                    session_id_str=session_id,
                                    model_used=state.get("model_used", _fb_model),
                                    cost=_fb_cost,
                                    tokens_in=_fb_tokens_in,
                                    tokens_out=_fb_tokens_out,
                                    tools_called=state.get("tool_events", []),
                                    fallback_info=state.get("fallback_info"),
                                )
                                state["saw_done_event"] = True
                                _retried = True
                                logger.info(f"429_model_fallback_success session={session_id[:8]} {_original_model}→{_fb_model}")
                                break
                            _last_fb_reason = "빈 응답"
                            if _fb_trace and _fb_trace[-1].get("stage") == "fallback_attempt":
                                _fb_trace[-1]["result"] = "failed"
                                _fb_trace[-1]["failure"] = _last_fb_reason
                        except Exception as _fb_err:
                            _last_fb_reason = _safe_fallback_reason(_fb_err)
                            if _fb_trace and _fb_trace[-1].get("stage") == "fallback_attempt":
                                _fb_trace[-1]["result"] = "failed"
                                _fb_trace[-1]["failure"] = _last_fb_reason
                            logger.warning(
                                "429_model_fallback_failed session=%s %s→%s: %s",
                                session_id[:8], _original_model, _fb_model, _last_fb_reason,
                            )

                    if not _retried:
                        for _stage_item in _fb_stage_items:
                            await _queue_stream_item((f"data: {json.dumps(_stage_item, ensure_ascii=False)}\n\n", None))
                        _fb_all_failed_item = _fallback_stage_event(
                            _fb_trace, "all_failed",
                            from_model=_original_model, reason=_last_fb_reason,
                        )
                        await _queue_stream_item((f"data: {json.dumps(_fb_all_failed_item, ensure_ascii=False)}\n\n", None))
                        await _record_fallback_trace(state.get("execution_id"), _fb_trace)

                if not _retried:
                    try:
                        _pool = get_pool()
                        async with _pool.acquire() as _conn:
                            # partial content에서 ⏳ 마커 제거 후 rate_limited intent로 보존
                            _partial = state.get("content", "")
                            _partial_clean = re.sub(r'\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\s*$', '', _partial).rstrip()
                            _err_raw = str(state.get("_producer_exception_type") or state.get("_producer_incomplete_exit") or "")
                            from app.services.model_selector import _parse_quota_reset_seconds, _format_reset_kst
                            _reset_secs = _parse_quota_reset_seconds(_err_raw)
                            _reset_hint = _format_reset_kst(_reset_secs) if _reset_secs > _COOLDOWN_SECS_DEFAULT else "잠시 후"
                            _rate_content = (
                                (_partial_clean + f"\n\n⚠️ _API 쿼터 소진으로 응답이 일시 중단되었습니다. {_reset_hint} 자동으로 이어서 생성됩니다._")
                                if _partial_clean
                                else f"⚠️ _API 쿼터 소진으로 응답 생성이 중단되었습니다. {_reset_hint} 자동으로 이어서 생성됩니다._"
                            )
                            _updated = await _conn.execute(
                                "UPDATE chat_messages SET content = $1, intent = 'rate_limited', model_used = 'rate_limited' "
                                "WHERE session_id = $2 AND intent = 'streaming_placeholder'",
                                _rate_content, uuid.UUID(session_id),
                            )
                            logger.warning(f"rate_limit_placeholder_preserved session={session_id[:8]} partial_len={len(_partial_clean)} reset_secs={_reset_secs} updated={_updated}")
                            state["_rate_limited"] = True
                            state["_quota_reset_seconds"] = _reset_secs
                            if state.get("execution_id"):
                                _reset_msg = f"quota_exhausted: reset {_reset_hint}"
                                await _conn.execute(
                                    "UPDATE chat_turn_executions SET error_message = $1, updated_at = NOW() WHERE id = $2 AND status IN ('running','retrying')",
                                    _reset_msg[:500], uuid.UUID(str(state["execution_id"])),
                                )
                    except Exception as _rl_err:
                        logger.warning(f"rate_limit_preserve_failed session={session_id[:8]}: {_rl_err}")
        finally:
            if _retry_tenant_token is not None:
                _safe_reset_context_var(current_tenant_id, _retry_tenant_token)
                _safe_reset_context_var(current_chat_session_id, _retry_session_token)
            if _retry_turn_token is not None:
                _safe_reset_context_var(current_chat_turn, _retry_turn_token)
            # heartbeat 태스크 정지 신호 (producer 완료 시 heartbeat 불필요)
            _hb_stop.set()
            try:
                await _heartbeat_asyncio.wait_for(gen.aclose(), timeout=5)
            except Exception as _gen_close_err:
                logger.debug(
                    "stream_generator_aclose_failed session=%s error=%s",
                    session_id[:8],
                    _gen_close_err,
                )
            try:
                queue.put_nowait(_SENTINEL)
            except Exception:
                pass
            if _my_task is not None and _active_bg_tasks.get(session_id) is _my_task:
                _active_bg_tasks.pop(session_id, None)
            if state.get("_model_start_fenced") or _model_start_fenced_context.get():
                return
            # 🆕 bg_task 완료 후 대기 중인 trigger_ai_reaction 큐 소비
            if session_id in _ai_reaction_queue and _ai_reaction_queue[session_id]:
                _next_msg = _ai_reaction_queue[session_id].pop(0)
                if not _ai_reaction_queue[session_id]:
                    del _ai_reaction_queue[session_id]
                _ai_reaction_active[session_id] = _time.time()
                _heartbeat_asyncio.create_task(_consume_next_reaction(session_id, _next_msg))
            # Redis 완료 마커/placeholder 삭제는 실제 done 이벤트를 본 경우에만 수행한다.
            # 서버 SIGTERM/CancelledError 중 finally가 실행되면 중간 응답을 완료로 오인할 수 있다.
            _completed_ok = bool(state.get("saw_done_event"))
            _exit_reason = (
                "completed"
                if _completed_ok
                else (
                    str(state.get("_producer_exception_type") or "")
                    or str(state.get("_producer_incomplete_exit") or "")
                    or ("rate_limited" if state.get("_rate_limited") else "")
                    or "missing_done_event"
                )
            )
            _log_stream_producer_exit(
                session_id,
                state,
                reason=_exit_reason,
                level=logging.INFO if _completed_ok else logging.WARNING,
            )
            if not _completed_ok and not state.get("_rate_limited") and not state.get("_producer_exception_type") and not state.get("_producer_incomplete_exit"):
                _content_len = len((state.get("content") or "").strip())
                _content_text = (state.get("content") or "").strip()
                _tail_incomplete = _looks_like_incomplete_progress_tail(_content_text) if _content_len > 0 else True
                _tool_heavy = int(state.get("tool_count") or 0) >= 3
                _accept_threshold = 400 if _tool_heavy else 1500
                if _content_len > _accept_threshold and not _tail_incomplete:
                    logger.info(
                        "partial_accepted_as_completed session=%s content_len=%d — missing_done_event with substantial complete content accepted",
                        session_id[:8], _content_len,
                    )
                    _completed_ok = True
                elif _content_len > 3000:
                    logger.info(
                        "partial_force_accepted_long session=%s content_len=%d tail_incomplete=%s",
                        session_id[:8], _content_len, _tail_incomplete,
                    )
                    _completed_ok = True
                elif _content_len > 0:
                    state["_producer_incomplete_exit"] = "missing_done_event_content_incomplete"
                    logger.warning(
                        "partial_not_accepted session=%s content_len=%d tail_incomplete=%s — missing_done_event, routing to interrupted",
                        session_id[:8], _content_len, _tail_incomplete,
                    )
            if _completed_ok:
                try:
                    await _redis_stream.mark_stream_done(
                        _stream_id_for_state(session_id, state),
                        owner_epoch=state.get("owner_epoch"),
                    )
                except Exception:
                    pass
                await _retry_background_finalize_step(
                    session_id=session_id,
                    execution_id=state.get("execution_id"),
                    step_name="execution_completed",
                    operation=_ensure_execution_completed_in_db,
                )
            else:
                _producer_interruption_reason = _producer_interruption_diagnostic_reason(state)
                logger.warning(
                    "bg_producer_incomplete_exit session=%s execution=%s reason=%s rate_limited=%s",
                    session_id[:8],
                    str(state.get("execution_id") or "")[:8],
                    _producer_interruption_reason[:500],
                    state.get("_rate_limited", False),
                )
                if not state.get("_rate_limited", False) and state.get("execution_id"):
                    async def _mark_interrupted_step() -> None:
                        _pool = get_pool()
                        async with _pool.acquire() as _conn:
                            await _mark_execution_interrupted(
                                _conn,
                                session_id,
                                str(state.get("execution_id")),
                                _producer_interruption_reason,
                                partial_content=state.get("content", ""),
                                delete_empty_placeholder=False,
                                expected_owner_epoch=state.get("owner_epoch"),
                            )
                    await _retry_background_finalize_step(
                        session_id=session_id,
                        execution_id=state.get("execution_id"),
                        step_name="mark_interrupted",
                        operation=_mark_interrupted_step,
                    )
                # P0: execution_id 없어도 partial content > 20자면 DB 강제 저장
                if not state.get("_rate_limited", False) and not state.get("execution_id"):
                    _partial_raw = state.get("content", "")
                    _partial_clean = _strip_streaming_progress_markers(_partial_raw)
                    if len(_partial_clean) > 20:
                        async def _force_save_orphan_partial() -> None:
                            _pool = get_pool()
                            async with _pool.acquire() as _conn:
                                _eid, _ph_id = await _resolve_stream_execution_binding(
                                    _conn,
                                    uuid.UUID(str(session_id)),
                                )
                                if _eid:
                                    state["execution_id"] = str(_eid)
                                    await _save_interrupted_partial_message(
                                        session_id,
                                        _partial_clean,
                                        reason=_producer_interruption_reason,
                                        execution_id=str(_eid),
                                        placeholder_id=str(_ph_id) if _ph_id else None,
                                    )
                                    logger.info(
                                        "force_saved_partial_bound session=%s execution=%s len=%d placeholder=%s",
                                        session_id[:8],
                                        str(_eid)[:8],
                                        len(_partial_clean),
                                        str(_ph_id)[:8] if _ph_id else "-",
                                    )
                                else:
                                    _orphan = await _mark_orphan_stream_placeholder(
                                        _conn,
                                        uuid.UUID(str(session_id)),
                                        placeholder_id=_ph_id,
                                        content=_partial_clean + "\n\n" + _INTERRUPT_MARKER,
                                        reason="orphan_placeholder_no_execution",
                                    )
                                    logger.warning(
                                        "force_save_orphan_partial_blocked session=%s len=%d placeholder=%s",
                                        session_id[:8],
                                        len(_partial_clean),
                                        str(_orphan["id"])[:8] if _orphan else "-",
                                    )
                        await _retry_background_finalize_step(
                            session_id=session_id,
                            execution_id=None,
                            step_name="force_save_orphan_partial",
                            operation=_force_save_orphan_partial,
                        )
            # 스트리밍 완료 → placeholder 삭제 (최종 응답이 generator 내부에서 저장됨)
            # rate_limited/미완료 종료 시에는 placeholder를 보존하여 재시작 복구 대상에 남긴다.
            if _completed_ok and not state.get("_rate_limited", False):
                await _retry_background_finalize_step(
                    session_id=session_id,
                    execution_id=state.get("execution_id"),
                    step_name="delete_placeholder",
                    operation=lambda: _delete_streaming_placeholder(
                        session_id,
                        execution_id=state.get("execution_id"),
                        raise_on_error=True,
                    ),
                )
            # 상태를 즉시 삭제하지 않고 completed로 전환 (세션 복귀 시 감지용, 90초 후 자동 정리)
            if session_id in _streaming_state:
                _streaming_state[session_id]["completed"] = True
                _streaming_state[session_id]["completed_at"] = _bg_time.monotonic()

                async def _delayed_cleanup(sid: str):
                    await _heartbeat_asyncio.sleep(300)  # 90s→300s: 장시간 도구 실행 후 just_completed 감지 여유
                    _streaming_state.pop(sid, None)
                    logger.debug(f"streaming_state_cleaned session={str(sid)[:8]}")

                _heartbeat_asyncio.create_task(_delayed_cleanup(session_id))
            logger.info(f"bg_producer_done session={session_id}")

    # 기존 태스크가 있으면 partial flush 후 취소
    old_task = _active_bg_tasks.pop(session_id, None)
    if old_task and not old_task.done():
        _old_state = _streaming_state.get(session_id)
        if _old_state:
            _old_state["completed"] = True
            _old_state["completed_at"] = _bg_time.monotonic()
        _had_content = False
        if _old_state and (
            _strip_streaming_progress_markers(_old_state.get("content", "")).strip()
            or _old_state.get("tool_count", 0)
        ):
            _had_content = True
            try:
                await _interim_save_streaming(session_id, _old_state, force=True)
            except Exception as _flush_err:
                logger.warning("pre_supersede_partial_flush_failed session=%s error=%s", session_id[:8], str(_flush_err)[:200])
        old_task.cancel(msg="superseded_by_new_execution")
        if not _had_content and _old_state and _old_state.get("execution_id"):
            try:
                _pool = get_pool()
                async with _pool.acquire() as _conn:
                    await _conn.execute(
                        "UPDATE chat_turn_executions SET status = 'interrupted', interrupt_category = 'superseded', completed_at = NOW() WHERE id = $1 AND status = 'running'",
                        uuid.UUID(str(_old_state["execution_id"])),
                    )
            except Exception as _supersede_err:
                logger.warning("supersede_execution_mark_failed session=%s error=%s", session_id[:8], str(_supersede_err)[:200])
        logger.info(f"bg_task_replaced session={session_id} partial_flushed={_had_content}")

    # BUG-SESSION-MIX FIX: 새 producer 시작 전 잔류 streaming_placeholder 정리.
    # 의미 있는 부분 응답은 삭제하지 않고 interrupted assistant로 보존한다.
    try:
        _pool = get_pool()
        async with _pool.acquire() as _conn:
            _stale_placeholders = await _conn.fetch(
                """
                SELECT id, execution_id, content
                FROM chat_messages
                WHERE session_id = $1
                  AND intent = 'streaming_placeholder'
                ORDER BY created_at ASC
                """,
                uuid.UUID(session_id),
            )
            _deleted_count = 0
            _preserved_count = 0
            for _ph in _stale_placeholders:
                _clean = _strip_streaming_progress_markers(_ph["content"] or "")
                _ph_execution_id = _ph["execution_id"]
                # 진행 문구를 지우기 전에 이 턴이 도구를 몇 번 돌렸는지 읽어 둔다.
                # 본문 없이 도구만 돈 턴도 "일한 흔적"은 남겨야 한다(2026-09-29).
                _ph_tools, _ph_last_tool = _resolve_turn_tool_work(
                    session_id, _ph_execution_id, _ph["content"] or ""
                )
                if not _clean:
                    _ph_rec = await _recorded_turn_work(_conn, _ph["id"])
                    _ph_tools = max(int(_ph_tools or 0), int(_ph_rec["tool_count"] or 0))
                    _ph_last_tool = _ph_last_tool or _ph_rec["last_tool"]
                if _ph_execution_id:
                    # 2026-09-29. 보존할 본문이 없으면 "preserving" 이라고 적지 않는다.
                    # 빈 placeholder 는 아래 delete_empty_placeholder 로 삭제되므로
                    # assistant_message_id 가 NULL 로 남는데, 사유만 "보존했다"로
                    # 기록돼 지표에서 정상처럼 보였다 — 24시간 superseded 79건 중
                    # 10건이 그 상태였고 화면에는 지시만 남고 답이 사라졌다.
                    # 사유를 갈라 두면 유실이 집계에서 바로 드러난다.
                    _supersede_reason = (
                        "superseded while preserving partial response"
                        if _clean
                        else "superseded_tool_work_without_partial"
                        if _ph_tools > 0
                        else "superseded_without_partial"
                    )
                    await _mark_execution_interrupted(
                        _conn,
                        session_id,
                        str(_ph_execution_id),
                        _supersede_reason,
                        partial_content=_clean,
                        placeholder_id=str(_ph["id"]),
                        delete_empty_placeholder=not bool(_clean) and _ph_tools <= 0,
                        tool_count=_ph_tools,
                        last_tool=_ph_last_tool,
                    )
                    if _clean or _ph_tools > 0:
                        _preserved_count += 1
                    else:
                        _deleted_count += 1
                elif _clean:
                    _final = (
                        _clean
                        if "최신 지시를 우선 처리" in _clean or "응답 생성이 중단" in _clean
                        else _clean + "\n\n_(응답이 중단되어 여기까지 보존되었습니다.)_"
                    )
                    await _conn.execute(
                        """
                        UPDATE chat_messages
                        SET content = $1,
                            intent = 'interrupted_partial',
                            model_used = 'interrupted',
                            edited_at = NOW()
                        WHERE id = $2
                        """,
                        _final,
                        _ph["id"],
                    )
                    _preserved_count += 1
                elif _ph_tools > 0:
                    await _conn.execute(
                        """
                        UPDATE chat_messages
                        SET content = $1,
                            intent = 'interrupted_partial',
                            model_used = 'interrupted',
                            edited_at = NOW()
                        WHERE id = $2
                        """,
                        _superseded_work_summary_notice(_ph_tools, _ph_last_tool),
                        _ph["id"],
                    )
                    _preserved_count += 1
                else:
                    await _conn.execute("DELETE FROM chat_messages WHERE id = $1", _ph["id"])
                    _deleted_count += 1
            if _deleted_count:
                await _conn.execute(
                    "UPDATE chat_sessions SET message_count = GREATEST(message_count - $1, 0), updated_at = NOW() WHERE id = $2",
                    _deleted_count, uuid.UUID(session_id),
                )
            if _stale_placeholders:
                logger.info(
                    "stale_placeholder_cleaned session=%s preserved=%s deleted=%s",
                    session_id[:8],
                    _preserved_count,
                    _deleted_count,
                )
    except Exception as _clean_err:
        logger.warning(f"stale_placeholder_clean_failed session={session_id[:8]}: {_clean_err}")

    try:
        await _redis_stream.delete_stream(session_id)
        logger.info(f"legacy_session_stream_reset session={session_id[:8]}")
    except Exception as _redis_reset_err:
        logger.warning(f"session_stream_reset_failed session={session_id[:8]}: {_redis_reset_err}")

    task = _heartbeat_asyncio.create_task(_producer())
    _active_bg_tasks[session_id] = task

    # ── 독립 heartbeat task (P0-FIX: 도구 실행 30s+ 시에도 연결 유지) ──────
    # producer/도구 블로킹과 완전 분리된 asyncio.Task에서 5초마다 heartbeat 전송.
    # 3중 안전장치: (1) heartbeat_pump → queue, (2) consumer timeout → 직접 yield,
    # (3) pump 비정상 종료 시 자동 재시작.
    _HB_INTERVAL = 3.0  # 기본 3초: Cloudflare 100s/nginx 600s 대비 충분한 여유 (P0-FIX: 5s→3s)
    _HB_INTERVAL_TOOL = 2.0  # 도구 실행 중 2초: 긴 도구 실행 시 연결 안정성 강화
    # Cloudflare 즉시 flush 유도: 256byte+ 패딩 (SSE comment는 클라이언트가 무시)
    _HB_PAD = ":" + " " * 256 + "\n"
    _HB_LINE = f'data: {json.dumps({"type": "heartbeat"})}\n{_HB_PAD}\n'

    def _effective_first_response_timeout() -> float:
        """컨텍스트가 크면 첫 토큰까지 더 기다린다.

        고정 90초는 작은 세션 기준이다. 메시지 1,670건짜리 세션에서는 모델이
        프롬프트를 읽는 데만 그 시간을 넘기고, 정상 동작이 중단으로 처리된다
        (2026-09-14 실측: 24시간 중단 31건 중 19건이 첫응답 타임아웃, 큰 세션에
        몰림 — 1670건 3회, 1092건 3회, 944건 4회).

        무한정 늘리지는 않는다. 상한을 두어 진짜로 멎은 스트림은 여전히 닫는다.
        """
        try:
            chars = int(state.get("context_chars") or 0)
        except (TypeError, ValueError):
            chars = 0
        return _first_response_timeout_for_context(chars)

    async def _maybe_abort_first_response_timeout(source: str) -> bool:
        """LLM/relay가 첫 실제 이벤트를 주지 못한 채 heartbeat만 유지되는 상태를 닫는다."""
        if _FIRST_RESPONSE_TIMEOUT_SEC <= 0:
            return False
        if state.get("_first_response_timeout_triggered"):
            return True
        if state.get("first_response_at") or state.get("saw_done_event") or state.get("_model_attempt_watchdog"):
            return False
        _execution_id = state.get("execution_id")
        if not _execution_id:
            return False
        _last_event_at = float(state.get("last_event_at") or state.get("started_at") or _bg_time.monotonic())
        _elapsed = _bg_time.monotonic() - _last_event_at
        _limit = _effective_first_response_timeout()
        if _elapsed < _limit:
            return False

        state["_first_response_timeout_triggered"] = True
        state["_producer_incomplete_exit"] = "llm_first_response_timeout"
        _reason = f"llm_first_response_timeout_after_{int(_elapsed)}s:{source}"
        logger.error(
            "llm_first_response_timeout session=%s execution=%s elapsed=%.1fs",
            session_id[:8],
            str(_execution_id)[:8],
            _elapsed,
        )
        try:
            _error_msg = {
                "type": "error",
                "content": "LLM 응답 시작이 지연되어 스트림을 중단했습니다. 현재 답변 버블은 중단 상태로 보존됩니다.",
                "recoverable": True,
            }
            await _queue_stream_item((f"data: {json.dumps(_error_msg)}\n\n", None))
        except Exception:
            pass
        try:
            _pool = get_pool()
            async with _pool.acquire() as _conn:
                await _mark_execution_interrupted(
                    _conn,
                    session_id,
                    str(_execution_id),
                    _reason,
                    partial_content=state.get("content", ""),
                    delete_empty_placeholder=False,
                )
                try:
                    _cur_model = state.get("requested_model") or state.get("model")
                    _fb_chain = _cross_provider_chat_fallback_chain(_cur_model)
                    if len(_fb_chain) > 1 and not state.get("user_pinned"):
                        await _conn.execute(
                            "UPDATE chat_turn_executions SET resume_model_override = $1 WHERE id = $2",
                            _fb_chain[1], uuid.UUID(str(_execution_id)),
                        )
                        logger.info(
                            "first_response_timeout_fallback session=%s model=%s->%s",
                            session_id[:8], _cur_model, _fb_chain[1],
                        )
                except Exception:
                    pass
        except Exception as _timeout_mark_err:
            logger.warning(
                "first_response_timeout_mark_failed session=%s execution=%s error=%s",
                session_id[:8],
                str(_execution_id)[:8],
                _timeout_mark_err,
            )
        try:
            queue.put_nowait(_SENTINEL)
        except Exception:
            pass
        if not task.done():
            task.cancel()
        _hb_stop.set()
        return True

    async def _heartbeat_pump():
        """Adaptive heartbeat — 도구 실행 중 2초, 평시 5초 간격으로 queue에 heartbeat 삽입.
        도구 실행 중에는 tool_count/last_tool 포함 → 프론트 timeout 리셋 + 진행상황 표시."""
        while not _hb_stop.is_set():
            try:
                # Adaptive: 도구 실행 중이면 2초, 아니면 5초
                _tc = state.get("tool_count", 0)
                _lt = state.get("last_tool", "")
                _interval = _HB_INTERVAL_TOOL if (_tc > 0 and _lt) else _HB_INTERVAL
                await _heartbeat_asyncio.wait_for(_hb_stop.wait(), timeout=_interval)
                break  # stop 신호 수신 → 정상 종료
            except _heartbeat_asyncio.TimeoutError:
                if _client_gone:
                    break  # 클라이언트 이탈 시 heartbeat 불필요
                if await _maybe_abort_first_response_timeout("heartbeat"):
                    break
                try:
                    _now = _bg_time.monotonic()
                    _hb_last_evt = float(state.get("last_event_at") or state.get("started_at") or _now)
                    if (
                        state.get("first_response_at")
                        and not state.get("saw_done_event")
                        and _now - _hb_last_evt > 600
                    ):
                        logger.warning("heartbeat_idle_ceiling session=%s execution=%s idle=%.0fs", session_id[:8], str(state.get("execution_id", ""))[:8], _now - _hb_last_evt)
                        state["completed"] = True
                        state["_producer_incomplete_exit"] = f"heartbeat_idle_ceiling_{int(_now - _hb_last_evt)}s"
                        try:
                            _pool_idle = get_pool()
                            async with _pool_idle.acquire() as _conn_idle:
                                await _mark_execution_interrupted(_conn_idle, session_id, str(state.get("execution_id", "")), f"heartbeat_idle_ceiling_{int(_now - _hb_last_evt)}s", partial_content=state.get("content", ""), delete_empty_placeholder=False)
                        except Exception:
                            pass
                        break
                    if (
                        state.get("execution_id")
                        and not state.get("saw_done_event")
                        and _now - float(state.get("last_idle_save") or 0) > 10
                    ):
                        state["last_idle_save"] = _now
                        await _interim_save_streaming(session_id, state)
                    _tc = state.get("tool_count", 0)
                    _lt = state.get("last_tool", "")
                    if _tc > 0 and _lt:
                        _hb_data = f'data: {json.dumps({"type": "heartbeat", "tool_count": _tc, "last_tool": _lt})}\n\n'
                    else:
                        _hb_data = _HB_LINE
                    queue.put_nowait((_hb_data, None))
                except Exception:
                    pass
            except Exception as _hb_exc:
                logger.warning(f"heartbeat_pump_error session={session_id[:8]}: {_hb_exc}")
                await _heartbeat_asyncio.sleep(1)
        logger.debug(f"heartbeat_pump_done session={session_id[:8]}")

    hb_task = _heartbeat_asyncio.create_task(_heartbeat_pump())

    # 진행 중인 추가 지시가 있으면 12초마다 상태를 흘려보낸다. 변화가 없으면 unchanged=true.
    _intr_status_digest = ""

    async def _interrupt_status_pump():
        nonlocal _intr_status_digest
        from app.core.interrupt_queue import has_interrupt, has_pending_interrupts

        _tick = 0
        while not _hb_stop.is_set():
            try:
                await _heartbeat_asyncio.wait_for(
                    _hb_stop.wait(), timeout=_interrupt_lifecycle.STATUS_HEARTBEAT_SECONDS
                )
                break
            except _heartbeat_asyncio.TimeoutError:
                if _client_gone:
                    break
                _tick += 1
                # 지시가 없는 스트림은 DB 를 매 틱 읽지 않는다.
                if not _interrupt_lifecycle.should_poll_status(
                    queue_has_items=has_interrupt(session_id) or has_pending_interrupts(session_id),
                    last_digest=_intr_status_digest,
                    tick=_tick,
                ):
                    continue
                try:
                    _reason = _interrupt_lifecycle.classify_wait_reason(
                        status="running",
                        tool_events=state.get("tool_events") or [],
                        has_output=bool(state.get("first_response_at")),
                    )
                    _ev, _intr_status_digest = await _interrupt_lifecycle.poll_status_event(
                        session_id, _intr_status_digest, wait_reason=_reason,
                    )
                    if _ev:
                        queue.put_nowait((f"data: {json.dumps(_ev, ensure_ascii=False)}\n\n", None))
                except Exception as _isp_exc:
                    logger.debug("interrupt_status_pump_error session=%s error=%s", session_id[:8], str(_isp_exc)[:160])

    _intr_status_task = _heartbeat_asyncio.create_task(_interrupt_status_pump())

    # SSE retry 헤더: 클라이언트 자동 재연결 간격 3초 (EventSource 표준)
    yield f"retry: 3000\n\n"
    # P0-FIX: 초기 heartbeat 즉시 전송 — 연결 수립 직후 SSE 채널 활성화 확인
    yield _HB_LINE

    # Consumer: Queue에서 읽어서 yield — 클라이언트 disconnect 시 자연스럽게 종료
    # queue.get()에 timeout을 걸어 heartbeat_pump 실패 시에도 직접 heartbeat 전송 (이중 안전)
    try:
        while True:
            # P0-FIX: pump 비정상 종료 감지 → 자동 재시작
            if hb_task.done() and not _hb_stop.is_set() and not _client_gone:
                logger.warning(f"heartbeat_pump_died session={session_id[:8]}, restarting")
                hb_task = _heartbeat_asyncio.create_task(_heartbeat_pump())
            try:
                # Adaptive consumer timeout: 도구 실행 중 2초, 평시 5초 (pump과 동기)
                _c_tc = state.get("tool_count", 0)
                _c_lt = state.get("last_tool", "")
                _c_interval = _HB_INTERVAL_TOOL if (_c_tc > 0 and _c_lt) else _HB_INTERVAL
                item = await _heartbeat_asyncio.wait_for(queue.get(), timeout=_c_interval)
            except _heartbeat_asyncio.TimeoutError:
                # heartbeat_pump이 큐에 넣지 못한 경우 → consumer에서 직접 heartbeat yield
                if await _maybe_abort_first_response_timeout("consumer"):
                    continue
                yield _HB_LINE
                continue
            if item is _SENTINEL:
                break
            # Phase4: tuple (chunk, redis_entry_id) → id: 필드 추가
            if isinstance(item, tuple):
                _chunk, _eid = item
                if _eid:
                    yield f"id:{_eid}\n{_chunk}"
                else:
                    yield _chunk
            else:
                yield item
    except (GeneratorExit, _heartbeat_asyncio.CancelledError):
        _client_gone = True
        _client_gone_since = _bg_time.monotonic()
        state["client_gone"] = True
        state["client_gone_since"] = _client_gone_since
        # 즉시 중간 저장 (돌아왔을 때 바로 보이도록)
        _heartbeat_asyncio.create_task(_maybe_interim_save_after_disconnect())
        logger.info(f"client_disconnected session={session_id} — producer continues in background (auto-cancel in {_BG_AUTO_CANCEL_SEC}s), interim save triggered")
    finally:
        _hb_stop.set()
        hb_task.cancel()
        _intr_status_task.cancel()
        await _heartbeat_asyncio.gather(_intr_status_task, return_exceptions=True)


def get_active_bg_tasks() -> Dict[str, bool]:
    """현재 백그라운드 진행 중인 세션 목록 (health check / 디버그용).
    AADS-CRITICAL-FIX #4: 완료된 태스크 자동 정리."""
    done_sids = [sid for sid, task in _active_bg_tasks.items() if task.done()]
    for sid in done_sids:
        _active_bg_tasks.pop(sid, None)
    return {sid: not task.done() for sid, task in _active_bg_tasks.items()}


async def preserve_active_streams_for_shutdown(reason: str = "api_shutdown") -> int:
    """Persist active chat partials before the API process is stopped."""
    preserved = 0
    for session_id, task in list(_active_bg_tasks.items()):
        if task.done():
            continue
        state = _streaming_state.get(session_id, {})
        execution_id = state.get("execution_id")
        partial_content = state.get("content", "") or ""
        try:
            await _interim_save_streaming(session_id, state, force=True)
        except Exception as save_err:
            logger.warning(
                "shutdown_interim_save_failed session=%s execution=%s error=%s",
                session_id[:8],
                str(execution_id or "")[:8],
                save_err,
            )
        if execution_id:
            try:
                async with get_pool().acquire() as conn:
                    await _mark_execution_interrupted(
                        conn,
                        session_id,
                        str(execution_id),
                        reason,
                        partial_content=partial_content,
                        delete_empty_placeholder=False,
                    )
                    # P0-1: shutdown 후 M-9 스캐너가 감지할 수 있도록 retrying으로 전환
                    _eid_uuid = uuid.UUID(str(execution_id))
                    _sid_uuid = uuid.UUID(session_id)
                    _still_terminal = await conn.fetchval(
                        "SELECT id FROM chat_turn_executions WHERE id = $1 AND status = 'interrupted'",
                        _eid_uuid,
                    )
                    if _still_terminal:
                        await conn.execute(
                            "UPDATE chat_turn_executions SET status = 'retrying', "
                            "error_message = $2, updated_at = NOW() "
                            "WHERE id = $1 AND status = 'interrupted'",
                            _eid_uuid,
                            f"shutdown_pending_resume:{reason}"[:1000],
                        )
                        await conn.execute(
                            "UPDATE chat_sessions SET current_execution_id = $2, "
                            "updated_at = NOW() WHERE id = $1 AND current_execution_id IS NULL",
                            _sid_uuid,
                            _eid_uuid,
                        )
                        logger.info(
                            "shutdown_retrying_for_resume session=%s execution=%s",
                            session_id[:8],
                            str(execution_id)[:8],
                        )
                preserved += 1
            except Exception as mark_err:
                logger.warning(
                    "shutdown_mark_interrupted_failed session=%s execution=%s error=%s",
                    session_id[:8],
                    str(execution_id)[:8],
                    mark_err,
                )
        elif _strip_streaming_progress_markers(partial_content).strip():
            try:
                await _save_interrupted_partial_message(
                    session_id,
                    partial_content,
                    reason=reason,
                )
                preserved += 1
            except Exception as partial_err:
                logger.warning(
                    "shutdown_partial_save_failed session=%s error=%s",
                    session_id[:8],
                    partial_err,
                )
    if preserved:
        logger.warning("shutdown_preserved_active_streams count=%s reason=%s", preserved, reason)
    return preserved


async def stop_session_streaming(session_id: str) -> Dict[str, Any]:
    """세션의 진행 중인 스트리밍을 강제 중단하고 현재까지 결과를 반환.

    Returns:
        {"stopped": True/False, "content": "현재까지 내용", "tool_count": N}
    """
    task = _active_bg_tasks.get(session_id)
    state = _streaming_state.get(session_id, {})
    sid = uuid.UUID(session_id)
    result = {
        "stopped": False,
        "content": state.get("content", ""),
        "tool_count": state.get("tool_count", 0),
        "last_tool": state.get("last_tool", ""),
    }
    _execution_id = state.get("execution_id")
    _execution_uuid = uuid.UUID(str(_execution_id)) if _execution_id else None

    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            if not _execution_uuid:
                _execution_uuid = await conn.fetchval(
                    """
                    SELECT current_execution_id
                    FROM chat_sessions
                    WHERE id = $1
                      AND current_execution_id IS NOT NULL
                    """,
                    sid,
                )
            if not _execution_uuid:
                _execution_uuid = await conn.fetchval(
                    """
                    SELECT id
                    FROM chat_turn_executions
                    WHERE session_id = $1
                      AND status IN ('running', 'retrying')
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    sid,
                )
            if _execution_uuid and not isinstance(_execution_uuid, uuid.UUID):
                _execution_uuid = uuid.UUID(str(_execution_uuid))

            partial_content = _strip_streaming_progress_markers(result["content"] or "").strip()
            existing = None
            if _execution_uuid:
                existing = await conn.fetchval(
                    """
                    SELECT id
                    FROM chat_messages
                    WHERE execution_id = $1
                      AND role = 'assistant'
                    ORDER BY
                      CASE WHEN intent = 'streaming_placeholder' THEN 0 ELSE 1 END,
                      created_at DESC
                    LIMIT 1
                    """,
                    _execution_uuid,
                )
            if not existing:
                existing = await conn.fetchval(
                    """
                    SELECT id
                    FROM chat_messages
                    WHERE session_id = $1
                      AND role = 'assistant'
                      AND intent = 'streaming_placeholder'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    sid,
                )
            if not partial_content and existing:
                partial_content = await conn.fetchval(
                    "SELECT content FROM chat_messages WHERE id = $1",
                    existing,
                ) or ""
                partial_content = _strip_streaming_progress_markers(partial_content).strip()

            stopped_content = (
                partial_content + "\n\n_(응답이 중지되었습니다)_"
                if partial_content
                else "응답 생성을 중지했습니다. 생성된 내용이 아직 없습니다."
            )
            _assistant_message_id = existing
            if existing:
                await conn.execute(
                    """
                    UPDATE chat_messages
                    SET content = $1,
                        intent = NULL,
                        model_used = 'stopped',
                        execution_id = COALESCE(execution_id, $3),
                        edited_at = NOW()
                    WHERE id = $2
                    """,
                    stopped_content,
                    existing,
                    _execution_uuid,
                )
            elif _execution_uuid or task:
                _assistant_message_id = await conn.fetchval(
                    """
                    INSERT INTO chat_messages (session_id, execution_id, role, content, model_used, intent)
                    VALUES ($1, $2, 'assistant', $3, 'stopped', NULL)
                    RETURNING id
                    """,
                    sid,
                    _execution_uuid,
                    stopped_content,
                )
                await conn.execute(
                    "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1",
                    sid,
                )

            if _execution_uuid:
                _stop_diagnostics = _build_interruption_diagnostics(
                    reason="stopped by user",
                    category="user_action",
                    partial_content=partial_content,
                    placeholder_id=str(_assistant_message_id) if _assistant_message_id else None,
                )
                await conn.execute(
                    """
                    UPDATE chat_turn_executions
                    SET status = 'interrupted',
                        interrupt_category = 'user_action',
                        interruption_diagnostics = COALESCE(interruption_diagnostics, '{}'::jsonb) || $3::jsonb,
                        assistant_message_id = COALESCE(assistant_message_id, $2),
                        actual_model = COALESCE(actual_model, 'stopped'),
                        error_message = 'stopped by user',
                        completed_at = NOW(),
                        heartbeat_at = NOW(),
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND status IN ('running', 'retrying', 'interrupted')
                    """,
                    _execution_uuid,
                    _assistant_message_id,
                    json.dumps(_stop_diagnostics, ensure_ascii=False),
                )
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET current_execution_id = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND current_execution_id = $2
                    """,
                    sid,
                    _execution_uuid,
                )
            result["content"] = partial_content
            result["stopped"] = bool(task and not task.done()) or bool(_execution_uuid) or bool(_assistant_message_id)
            if isinstance(state, dict) and result["stopped"]:
                state["saw_done_event"] = True
                state["_terminal_execution_closed"] = True
                state["_producer_incomplete_exit"] = "user_stop_requested"
            logger.info(
                "stop_state_saved session=%s execution=%s content_len=%s message=%s",
                session_id[:8],
                str(_execution_uuid or "")[:8],
                len(partial_content),
                str(_assistant_message_id or "")[:8],
            )
    except Exception as save_err:
        logger.warning(f"stop_partial_save_failed session={session_id[:8]}: {save_err}")

    if task and not task.done():
        # 태스크 취소
        task.cancel()
        try:
            await _heartbeat_asyncio.wait_for(
                _heartbeat_asyncio.shield(task), timeout=3.0
            )
        except (_heartbeat_asyncio.CancelledError, _heartbeat_asyncio.TimeoutError, Exception):
            pass
        _active_bg_tasks.pop(session_id, None)
        _streaming_state.pop(session_id, None)
        # placeholder가 이미 최종 응답으로 교체되었으므로 삭제 불필요
        # (위에서 intent=NULL로 변경했으므로 _delete_streaming_placeholder는 아무것도 안 함)
        result["stopped"] = True
        logger.info(f"session_streaming_stopped session={session_id[:8]} content_len={len(result['content'])} tools={result['tool_count']}")
    else:
        # 이미 완료되었거나 존재하지 않음
        _active_bg_tasks.pop(session_id, None)
        _streaming_state.pop(session_id, None)

    try:
        from app.core.interrupt_queue import set_streaming as _set_interrupt_streaming
        _set_interrupt_streaming(session_id, False)
    except Exception as clear_err:
        logger.warning(
            "stop_streaming_interrupt_flag_clear_failed session=%s error=%s",
            session_id[:8],
            clear_err,
        )

    return result


async def resume_interrupted_streams() -> int:
    """Legacy resume path — disabled (F-4). Use _resume_pending_executions instead."""
    logger.info("resume_interrupted_streams: DISABLED (F-4 legacy removal). M-9 scanner handles all resumes.")
    return 0


async def _resume_interrupted_streams_legacy_disabled() -> int:
    """서버 재시작 후 중단된 스트리밍을 자동 이어서 생성 — LEGACY DISABLED.

    streaming_placeholder가 남은 세션을 찾아서:
    1. placeholder의 중간 결과를 보존
    2. 마지막 user 메시지 기반으로 이어서 생성
    3. 완료 후 placeholder를 최종 응답으로 교체

    Returns: 이어서 생성한 세션 수
    """
    resumed = 0
    try:
        logger.info("resume_startup_delay: waiting 30s for system stabilization")
        await _heartbeat_asyncio.sleep(30)

        pool = get_pool()
        async with pool.acquire() as conn:
            # streaming_placeholder 또는 rate_limited가 남은 세션 + 마지막 user 메시지 조회
            rows = await conn.fetch("""
                SELECT DISTINCT ON (m.session_id)
                    m.session_id,
                    m.id AS placeholder_id,
                    m.execution_id::text AS execution_id,
                    m.content AS partial_content,
                    m.intent AS placeholder_intent,
                    (SELECT content FROM chat_messages
                     WHERE session_id = m.session_id AND role = 'user'
                     ORDER BY created_at DESC LIMIT 1) AS last_user_msg,
                    (SELECT name FROM chat_workspaces w
                     JOIN chat_sessions s ON s.workspace_id = w.id
                     WHERE s.id = m.session_id) AS workspace_name
                FROM chat_messages m
                WHERE m.intent IN ('streaming_placeholder', 'rate_limited')
                ORDER BY m.session_id, m.created_at DESC
            """)

        if not rows:
            return 0

        logger.info(f"resume_interrupted: found {len(rows)} interrupted session(s)")

        for row in rows:
            sid = str(row["session_id"])
            placeholder_id = row["placeholder_id"]
            execution_id = row["execution_id"]
            partial = row["partial_content"] or ""
            last_user = row["last_user_msg"] or ""
            workspace = row["workspace_name"] or "CEO"

            if not last_user:
                # user 메시지 없으면 placeholder만 삭제
                async with pool.acquire() as c:
                    await c.execute("DELETE FROM chat_messages WHERE id = $1", placeholder_id)
                logger.info(f"resume_skip: session={str(sid)[:8]} no user message, placeholder removed")
                continue

            # 중간 결과에서 ⏳ 마커 제거
            clean_partial = _strip_streaming_progress_markers(partial)
            if execution_id:
                async with pool.acquire() as c:
                    if await _interrupt_execution_if_newer_user(
                        c,
                        sid,
                        execution_id,
                        partial_content=clean_partial,
                        placeholder_id=str(placeholder_id),
                    ):
                        continue

            try:
                # 이어서 생성
                import asyncio as _resume_asyncio
                _resume_asyncio.create_task(
                    _resume_single_stream(sid, placeholder_id, clean_partial, last_user, workspace, execution_id=execution_id)
                )
                resumed += 1
                logger.info(f"resume_launched: session={str(sid)[:8]} partial_len={len(clean_partial)}")
            except Exception as e:
                logger.warning(f"resume_launch_failed: session={str(sid)[:8]} error={e}")
                # 실패 시 placeholder를 중단 메시지로 교체
                async with pool.acquire() as c:
                    if execution_id:
                        await _mark_execution_interrupted(
                            c,
                            str(sid),
                            execution_id,
                            f"resume_launch_failed: {str(e)[:400]}",
                            partial_content=clean_partial,
                            placeholder_id=str(placeholder_id),
                            delete_empty_placeholder=False,
                        )
                    else:
                        final = clean_partial + "\n\n⚠️ _서버 재시작으로 응답이 중단되었습니다. 다시 질문해주세요._" if clean_partial else "⚠️ _서버 재시작으로 응답이 중단되었습니다. 다시 질문해주세요._"
                        await c.execute(
                            "UPDATE chat_messages SET content = $1, intent = 'interruption_notice', model_used = 'interrupted' WHERE id = $2",
                            final, placeholder_id,
                        )

    except Exception as e:
        logger.warning(f"resume_interrupted_streams_error: {e}")

    return resumed


async def _resume_single_stream(
    session_id: str,
    placeholder_id,
    partial_content: str,
    last_user_msg: str,
    workspace_name: str,
    execution_id: Optional[str] = None,
    requested_model: Optional[str] = None,
    resume_model_override: Optional[str] = None,
    owner_epoch: Optional[int] = None,
    recovery_instruction: Optional[str] = None,
    recovery_reason: Optional[str] = None,
) -> None:
    """단일 세션의 중단된 스트리밍을 이어서 생성."""
    if _is_user_stream_interruption(recovery_reason):
        return
    _resume_task = _heartbeat_asyncio.current_task()
    _started_at = _bg_time.monotonic()
    _execution_uuid = uuid.UUID(execution_id) if execution_id else None
    _stream_id = execution_id or session_id
    _resume_lease_stop = _heartbeat_asyncio.Event()
    _resume_lease_lost = _heartbeat_asyncio.Event()
    _resume_lease_task: Optional[_heartbeat_asyncio.Task] = None
    partial_content = _strip_resume_fail_markers(_strip_streaming_progress_markers(partial_content or ""))
    if partial_content and not _has_meaningful_partial_content(partial_content):
        partial_content = ""
    _streaming_state[session_id] = {
        "content": partial_content,
        "tool_count": 0,
        "last_tool": "",
        "last_save": _started_at,
        "updated_at": _started_at,
        "started_at": _started_at,
        "completed": False,
        "tool_events": [],
        "execution_id": execution_id,
        "owner_epoch": owner_epoch,
        "last_event_id": None,
        "workspace": workspace_name,
    }
    if _resume_task is not None:
        _active_bg_tasks[session_id] = _resume_task

    def _raise_if_fenced_out(stage: str) -> None:
        if _resume_lease_lost.is_set():
            raise ResumeFencedOut(f"resume_lease_lost_while_{stage}")

    _resume_plan_token: Any = None
    _resume_tenant_token = None
    _resume_session_token = _resume_turn_token = None
    _resume_patrol_token = _patrol_guard.bind_resume()
    _pinned_exhaustion_notice = ""
    try:
        _resume_execution_token = _current_execution_id.set(execution_id)
        _current_execution_owner_epoch.set(owner_epoch)
        _current_stream_event_id.set(None)
        # 재개 턴도 세션에 묶는다. 이 줄이 없어서 이어받은 턴의 도구가
        # missing_session_id 로 떨어졌다 — 2026-09-17 todo_write 실측.
        # 정상 경로는 스트림 진입 때 세우지만 재개는 새 태스크라 contextvar 가 빈다.
        from app.services.tool_executor import (
            current_chat_session_id as _resume_bound_session,
            current_chat_turn as _resume_turn,
            current_tenant_id as _resume_bound_tenant,
        )

        from app.core.memory_recall import begin_fact_recall_turn
        begin_fact_recall_turn()
        _resume_turn_token = _resume_turn.set(True)
        _resume_session_token = _resume_bound_session.set(session_id)
        # 계획만 모드 턴은 재개되어도 계획만 모드다. 저장값이 plan 일 때만 되살린다
        # (fast/quality 재개의 기존 동작은 바꾸지 않는다).
        _resume_response_mode = await _load_execution_response_mode(execution_id)
        if _resume_response_mode != _RESPONSE_MODE_PLAN:
            _resume_response_mode = _RESPONSE_MODE_QUALITY
        _resume_plan_token = _plan_mode_guard.set_response_mode(_resume_response_mode)
        pool = get_pool()
        sid = uuid.UUID(session_id)

        if not _is_local_active_api_slot():
            logger.info(
                "resume_deferred_inactive_slot session=%s execution=%s owner=%s",
                session_id[:8],
                str(_execution_uuid or "")[:8],
                _EXECUTION_OWNER_INSTANCE,
            )
            if _execution_uuid:
                async with pool.acquire() as _inactive_conn:
                    await _inactive_conn.execute(
                        """
                        UPDATE chat_turn_executions
                        SET lease_expires_at = NOW(), updated_at = NOW() - INTERVAL '90 seconds'
                        WHERE id = $1 AND owner_instance = $2
                        """,
                        _execution_uuid,
                        _EXECUTION_OWNER_INSTANCE,
                    )
            return

        if _execution_uuid and owner_epoch is None:
            async with pool.acquire() as _lease_conn:
                owner_epoch = await _claim_execution_lease(
                    _lease_conn,
                    _execution_uuid,
                    status="retrying",
                )
            if owner_epoch is None:
                logger.info(
                    "resume_skipped_valid_remote_lease session=%s execution=%s",
                    session_id[:8],
                    str(_execution_uuid)[:8],
                )
                return
            _current_execution_owner_epoch.set(owner_epoch)
            # 7052 에서 만든 상태를 여기서 읽는데, 그 사이 _claim_execution_lease 의
            # await 에서 다른 코루틴으로 넘어간다. 그동안 펜싱 핸들러 등이 같은 키를
            # 지울 수 있고(_streaming_state.pop 지점이 7군데), 그러면 여기서
            # KeyError 가 난다. 2026-09-12 세션 ac5278a7 이 이 예외로 28분간
            # "재개 → KeyError → 중단 → 재개" 를 반복했다. 오류 메시지가 세션 ID
            # 하나뿐이라(KeyError 의 형태) 원인 추적이 오래 걸렸다.
            #
            # 상태가 사라졌다는 것은 이 워커가 이미 밀려났다는 뜻이다. 예외를 던져
            # 실행을 종료시킬 일이 아니라 조용히 넘어가야 한다.
            _resume_state = _streaming_state.get(session_id)
            if _resume_state is not None:
                _resume_state["owner_epoch"] = owner_epoch

        _pump_baseline: Dict[str, float] = {"ts": _bg_time.monotonic()}

        if _execution_uuid and owner_epoch is not None:
            async def _resume_lease_pump() -> None:
                while not _resume_lease_stop.is_set():
                    try:
                        await _heartbeat_asyncio.wait_for(
                            _resume_lease_stop.wait(),
                            timeout=_EXECUTION_HEARTBEAT_SECONDS,
                        )
                        return
                    except _heartbeat_asyncio.TimeoutError:
                        # P0-FIX: baseline은 "현재 모델 시도 시작 시각"으로 매 attempt마다
                        # 리셋된다. 이전 attempt가 무출력으로 실패한 뒤 이어진 정상 attempt가
                        # thinking 단계에서 idle 오판으로 fence-out 되던 버그 수정.
                        _pump_baseline_ts = float(_pump_baseline.get("ts") or _started_at)
                        _pump_elapsed = _bg_time.monotonic() - _pump_baseline_ts
                        if _pump_elapsed > _RESUME_LEASE_IDLE_TIMEOUT:
                            _st = _streaming_state.get(session_id)
                            _st_updated = _st.get("updated_at", _started_at) if _st else _started_at
                            if _st_updated <= _pump_baseline_ts + 10:
                                logger.warning(
                                    "resume_lease_idle_timeout session=%s execution=%s elapsed=%.0fs",
                                    session_id[:8],
                                    str(_execution_uuid)[:8],
                                    _pump_elapsed,
                                )
                                _resume_lease_lost.set()
                                return
                        async with get_pool().acquire() as _lease_heartbeat_conn:
                            lease_ok = await _heartbeat_execution_lease(
                                _lease_heartbeat_conn,
                                _execution_uuid,
                                owner_epoch,
                            )
                        if not lease_ok:
                            logger.warning(
                                "resume_lease_lost session=%s execution=%s epoch=%s",
                                session_id[:8],
                                str(_execution_uuid)[:8],
                                owner_epoch,
                            )
                            _resume_lease_lost.set()
                            return

            _resume_lease_task = _heartbeat_asyncio.create_task(_resume_lease_pump())

        async with _RESUME_SEMAPHORE:
            _raise_if_fenced_out("queued_for_resume_slot")
            await _heartbeat_asyncio.sleep(0.5)

            # Hard cap applies only to actual prior model starts. Scanner claims
            # and placeholder reconciliation do not consume the retry budget.
            if _execution_uuid:
                async with pool.acquire() as _cap_conn:
                    _rc = await _cap_conn.fetchval(
                        'SELECT retry_count FROM chat_turn_executions WHERE id = $1',
                        _execution_uuid,
                    )
                    if (_rc or 0) >= _EXECUTION_RESUME_MAX_ATTEMPTS:
                        logger.error(f'resume_hard_cap_exceeded: session={session_id[:8]} retry_count={_rc}')
                        try:
                            await _cap_conn.execute(
                                "INSERT INTO chat_messages (session_id, role, content, model_used, intent) "
                                "VALUES ($1, 'assistant', $2, 'system', 'resume_failure_notice')",
                                uuid.UUID(session_id),
                                "⚠️ 응답 생성에 실패했습니다. 동일한 지시를 다시 보내주세요.",
                            )
                        except Exception:
                            pass
                        _streaming_state.pop(session_id, None)
                        _active_bg_tasks.pop(session_id, None)
                        return
            await _wait_for_resume_slot_cooldown()
            _raise_if_fenced_out("waiting_for_model_slot_cooldown")

            def _merge_resume_state(**updates: Any) -> Dict[str, Any]:
                current = _streaming_state.get(session_id)
                if not isinstance(current, dict):
                    current = {
                        "content": partial_content,
                        "tool_count": 0,
                        "last_tool": "",
                        "last_save": _bg_time.monotonic(),
                        "updated_at": _bg_time.monotonic(),
                        "started_at": _started_at,
                        "completed": False,
                        "tool_events": [],
                        "execution_id": execution_id,
                        "owner_epoch": owner_epoch,
                        "last_event_id": None,
                    }
                    _streaming_state[session_id] = current
                current.update(updates)
                return current

            if _execution_uuid:
                async with pool.acquire() as conn:
                    if await _interrupt_execution_if_newer_user(
                        conn,
                        session_id,
                        str(_execution_uuid),
                        partial_content=partial_content,
                        placeholder_id=str(placeholder_id) if placeholder_id else None,
                    ):
                        return

            # 1. 히스토리 로드. 실행 복구는 과거 assistant 맥락 오염을 막기 위해
            # 해당 execution의 user 메시지를 중심으로 재생성한다.
            if _execution_uuid:
                target_user_msg = (last_user_msg or "").strip()
                if not target_user_msg:
                    async with pool.acquire() as conn:
                        target_user_msg = (
                            await conn.fetchval(
                                """
                                SELECT um.content
                                FROM chat_turn_executions te
                                JOIN chat_messages um ON um.id = te.user_message_id
                                WHERE te.id = $1
                                """,
                                _execution_uuid,
                            )
                            or ""
                        ).strip()
                raw_messages = [{"role": "user", "content": target_user_msg}] if target_user_msg else []
                # P0-FIX: 실행 중 들어온 '[추가 지시]'(interrupt_applied)는
                # _execution_has_newer_user_message 필터에서 제외되므로 supersede 되지 않는다.
                # 그 결과 재개 컨텍스트에서 누락되어 CEO의 최신 지시가 영원히 응답되지 않았다.
                # 재개 시 해당 지시를 반드시 이어붙인다.
                try:
                    async with pool.acquire() as _addl_conn:
                        _addl_rows = await _addl_conn.fetch(
                            """
                            SELECT m.content
                            FROM chat_messages m
                            JOIN chat_turn_executions te ON te.id = $1
                            LEFT JOIN chat_messages um ON um.id = te.user_message_id
                            WHERE m.session_id = te.session_id
                              AND m.role = 'user'
                              AND m.created_at > COALESCE(um.created_at, te.created_at)
                              AND (
                                    COALESCE(m.intent, '') = 'interrupt_applied'
                                 OR m.content LIKE '[추가 지시%'
                              )
                            ORDER BY m.created_at ASC
                            LIMIT 5
                            """,
                            _execution_uuid,
                        )
                    for _addl in _addl_rows:
                        _addl_text = (_addl["content"] or "").strip()
                        if _addl_text and _addl_text != target_user_msg:
                            raw_messages.append({"role": "user", "content": _addl_text})
                    if _addl_rows:
                        logger.info(
                            "resume_context_additional_instructions session=%s execution=%s count=%s",
                            session_id[:8],
                            str(_execution_uuid)[:8],
                            len(_addl_rows),
                        )
                except Exception as _addl_err:
                    logger.warning(
                        "resume_additional_instruction_load_failed session=%s error=%s",
                        session_id[:8],
                        str(_addl_err)[:200],
                    )
            else:
                async with pool.acquire() as conn:
                    hist_rows = await conn.fetch(f"""
                        SELECT id, role, content FROM (
                            SELECT id, role, content, created_at FROM chat_messages
                            WHERE session_id = $1
                              AND (is_compacted IS NULL OR is_compacted = false)
                              {_history_exclusion_sql()}
                            ORDER BY created_at DESC LIMIT 30
                        ) sub ORDER BY created_at ASC
                    """, sid)
                raw_messages = [{"id": str(r["id"]), "role": r["role"], "content": r["content"]} for r in hist_rows]

            # 2. 이어서 생성 지침 구성: user 메시지로 추가하지 않아 최신 지시를 덮지 않는다.
            resume_instruction = (
                "[응답 복구 지침]\n"
                "서버 재시작으로 이전 응답이 중단되었습니다. "
                "아래는 중단 전까지 생성된 부분 응답입니다. "
                "최신 사용자 지시가 있으면 최신 지시를 우선하고, 없을 때만 끊긴 지점부터 자연스럽게 이어 작성하세요.\n\n"
                f"--- 중단된 부분 응답 ---\n{partial_content}\n--- 여기서 이어서 작성 ---"
            ) if partial_content else (
                "[응답 복구 지침]\n서버 재시작으로 이전 응답 생성이 시작되지 못했습니다. 원래 사용자 지시에 처음부터 응답하세요."
            )
            if recovery_instruction:
                resume_instruction = f"{resume_instruction}\n\n{recovery_instruction}"

            # 3. 컨텍스트 빌드
            from app.core.memory_recall import mark_referenced, record_fact_recall
            from app.services.context_builder import build_messages_context
            resume_fact_hits: dict[str, set] = {}
            # workspace에서 base_prompt 조회
            async with pool.acquire() as conn:
                sp_row = await conn.fetchrow("""
                    SELECT w.system_prompt, s.tenant_id::text AS tenant_id FROM chat_workspaces w
                    JOIN chat_sessions s ON s.workspace_id = w.id
                    WHERE s.id = $1
                """, sid)
            if _session_role_guard.candidate(session_id):
                _resume_tenant_token = _resume_bound_tenant.set(
                    (sp_row.get("tenant_id") if sp_row else None) or ""
                )
            base_prompt = (sp_row["system_prompt"] if sp_row and sp_row["system_prompt"] else "")

            try:
                # **`db_conn` 을 넘긴다.** 안 넘기면 Layer 2 의 DB 조회 블록이
                # 통째로 건너뛰어진다 — 서버 목록, 죽은 서비스, 같이 일하는
                # 담당 명단이 전부 빠진다. 오류는 안 난다. 그냥 없다.
                #
                # 2026-09-14 실측. 다른 두 호출부는 넘기는데 이어쓰기만
                # 안 넘겼다. 오늘 이 경로에서 세 번째로 나온 누락이다
                # (예외로 통째 실패 → 역할 프롬프트 없음 → 이것).
                async with pool.acquire() as _ctx_conn:
                    messages, system_prompt = await build_messages_context(
                        workspace_name=workspace_name,
                        session_id=session_id,
                        raw_messages=raw_messages,
                        base_system_prompt=base_prompt,
                        db_conn=_ctx_conn,
                        fact_hits_out=resume_fact_hits,
                    )
            except Exception as _ctx_err:
                resume_fact_hits.clear()
                # 조용히 떨어지면 안 된다. 여기로 오면 담당 역할 프롬프트,
                # Auto-RAG, 메모리, 도구 안내가 **통째로** 빠진 채로 답한다.
                # 겉으로는 멀쩡히 답하니 아무도 모른다.
                #
                # 2026-09-14 실측. `build_layer4()` 가 템플릿의 중괄호 하나
                # 때문에 항상 KeyError 를 던지고 있었는데, 다른 두 호출부는
                # 로그를 남겨서 잡혔고 이 자리만 3시간 동안 조용했다.
                logger.error(
                    "context_builder failed on resume, using raw fallback: %s",
                    _ctx_err,
                )
                system_prompt = base_prompt or "You are a helpful AI assistant."
                messages = raw_messages[-20:]
            if _resume_response_mode == _RESPONSE_MODE_PLAN:
                resume_instruction = _response_mode_prompt_block(_RESPONSE_MODE_PLAN).strip() + "\n\n" + resume_instruction
            system_prompt = ((system_prompt or "") + "\n\n" + resume_instruction).strip()

            # 붙여넣은 이미지 복원: 히스토리 텍스트에는 이미지 블록이 없으므로
            # `[첨부이미지: … file_id=…]` 참조로 디스크 이미지를 다시 vision 블록으로 넣는다.
            # first_response_timeout 폴백도 이 경로로 재개된다.
            try:
                _resume_vision, _resume_vision_text = await _build_resume_vision_blocks(
                    session_id, raw_messages,
                )
                if _resume_vision:
                    from app.core.vision_budget import fit_image_blocks as _fit_image_blocks
                    _resume_vision, _resume_notice = await _heartbeat_asyncio.to_thread(
                        _fit_image_blocks, _resume_vision,
                    )
                    _target_vi = None
                    for _vi in range(len(messages) - 1, -1, -1):
                        _vm = messages[_vi]
                        if _vm.get("role") != "user" or not isinstance(_vm.get("content"), str):
                            continue
                        if _target_vi is None:
                            _target_vi = _vi
                        if _vm["content"] == _resume_vision_text:
                            _target_vi = _vi
                            break
                    if _target_vi is not None:
                        _resume_text = messages[_target_vi]["content"]
                        if _resume_notice:
                            _resume_text = f"{_resume_text}\n\n{_resume_notice}"
                        messages[_target_vi] = {
                            "role": "user",
                            "content": [{"type": "text", "text": _resume_text}] + _resume_vision,
                        }
                        logger.info(
                            "resume_vision_restored session=%s images=%d",
                            session_id[:8], len(_resume_vision),
                        )
            except Exception as _rv_err:
                logger.warning(
                    "resume_vision_restore_failed session=%s error=%s",
                    session_id[:8], str(_rv_err)[:200],
                )

            # 4. LLM 호출 (도구 포함)
            from app.services.model_selector import (
                call_stream,
                iter_with_stall_timeout,
                stream_stall_limits,
            )
            from app.services.intent_router import IntentResult

            # BUG-4 FIX v4: 세션/워크스페이스/DB 기본까지만 이어쓰기 모델로 허용한다.
            # 우선순위: 1) requested_model → 2) user model_override → 3) assistant model_used
            #          → 4) workspace default_model → 5) DB default model
            from app.services import turn_model_contract as _tmc

            _resume_model: Optional[str] = None
            _resume_tier = "execution"
            _resume_override_applied: Optional[str] = None
            _origin_requested_model = str(requested_model or "").strip() or None
            _origin_pinned = False
            _origin_fallback_chain: List[Dict[str, Any]] = []
            try:
                async with pool.acquire() as conn:
                    # 원 턴이 선택창에서 고른 모델이면(user 메시지 model_used) 고정 턴이다.
                    # 고정 턴은 resume_model_override(첫 응답 지연 예비 모델)로 바꾸지 않는다.
                    if _execution_uuid:
                        _origin_user_model = await conn.fetchval(
                            "SELECT um.model_used FROM chat_turn_executions te "
                            "JOIN chat_messages um ON um.id = te.user_message_id WHERE te.id = $1",
                            _execution_uuid,
                        )
                        _origin_pinned = bool(
                            _origin_user_model and not _tmc.is_auto_selection(_origin_user_model)
                        )
                        if _origin_pinned and not _origin_requested_model:
                            _origin_requested_model = str(_origin_user_model).strip()
                        if _origin_pinned:
                            _stored_chain = await conn.fetchval(
                                "SELECT fallback_chain FROM chat_turn_executions WHERE id = $1",
                                _execution_uuid,
                            )
                            if isinstance(_stored_chain, str):
                                _stored_chain = json.loads(_stored_chain)
                            if isinstance(_stored_chain, list):
                                _origin_fallback_chain = _stored_chain
                    if resume_model_override and _origin_pinned:
                        logger.info(
                            "resume_override_ignored_pinned session=%s override=%s origin=%s",
                            session_id[:8], resume_model_override, _origin_requested_model,
                        )
                    elif resume_model_override:
                        from app.services.intent_router import get_model_for_override
                        _resume_model = get_model_for_override(resume_model_override)
                        _resume_override_applied = _resume_model
                        _resume_tier = "override"
                        logger.info(f"resume_model_from_explicit_override session={session_id[:8]} model={_resume_model}")
                    # 이어쓰기는 끊긴 그 턴의 요청 모델로 한다. 세션 current_model 을 먼저 보면
                    # 다른 턴(재시도 강등 등)이 남긴 값으로 바뀐다 — 24h 8건이 Opus 5.5 요청인데
                    # gpt-5.6-sol 로 이어졌다(2026-10-02 실측).
                    if not _resume_model and _origin_requested_model:
                        from app.services.intent_router import get_model_for_override
                        _resume_model = (
                            _origin_requested_model if _origin_pinned
                            else get_model_for_override(_origin_requested_model)
                        )
                        logger.info(f"resume_model_from_execution session={session_id[:8]} model={_resume_model}")
                    # P1 FIX: 세션 설정 모델 (CEO 드롭다운 — frontend fallback 오염 방지)
                    if not _resume_model:
                        _session_current_model = await conn.fetchval(
                            "SELECT current_model FROM chat_sessions WHERE id = $1", sid,
                        )
                        if _session_current_model:
                            from app.services.intent_router import get_model_for_override
                            _normalized_session = get_model_for_override(_session_current_model)
                            if _normalized_session not in _AUTO_ROUTED_RESUME_SKIP_MODELS:
                                _resume_model = _normalized_session
                                _resume_tier = "session_current"
                                logger.info(f"resume_model_from_session_current session={session_id[:8]} model={_resume_model}")
                    # 1순위: 마지막 user 메시지의 model_used (CEO가 선택한 model_override)
                    if not _resume_model:
                        _user_model = await conn.fetchval("""
                            SELECT model_used FROM chat_messages
                            WHERE session_id = $1
                              AND role = 'user'
                              AND model_used IS NOT NULL
                              AND model_used != ''
                            ORDER BY created_at DESC LIMIT 1
                        """, sid)
                    else:
                        _user_model = None
                    if not _resume_model and _user_model:
                        from app.services.intent_router import get_model_for_override
                        _normalized_user = get_model_for_override(_user_model)
                        if _normalized_user not in _AUTO_ROUTED_RESUME_SKIP_MODELS:
                            _resume_model = _normalized_user
                            _resume_tier = "user_message"
                            logger.info(f"resume_model_from_user_override session={session_id[:8]} model={_resume_model}")
                        else:
                            logger.info(f"resume_model_skip_auto_routed_user session={session_id[:8]} skipped={_normalized_user}")
                    if not _resume_model:
                        # 2순위: 마지막 assistant 메시지의 실제 사용 모델
                        _asst_model = await conn.fetchval("""
                            SELECT model_used FROM chat_messages
                            WHERE session_id = $1
                              AND role = 'assistant'
                              AND model_used IS NOT NULL
                              AND model_used NOT IN ('stopped', 'interrupted', 'semantic_cache', 'streaming')
                            ORDER BY created_at DESC LIMIT 1
                        """, sid)
                        if _asst_model:
                            from app.services.intent_router import get_model_for_override
                            _normalized_asst = get_model_for_override(_asst_model)
                            # 자동 라우팅 전용 모델은 resume 대상에서 제외 (CEO가 직접 선택하지 않는 모델)
                            if _normalized_asst not in _AUTO_ROUTED_RESUME_SKIP_MODELS:
                                _resume_model = _normalized_asst
                                _resume_tier = "assistant_message"
                                logger.info(f"resume_model_from_assistant session={session_id[:8]} model={_resume_model}")
                            else:
                                logger.info(f"resume_model_skip_auto_routed session={session_id[:8]} skipped={_normalized_asst}")

                    # 3순위: 워크스페이스 settings에서 기본 모델 조회
                    if not _resume_model:
                        _ws_settings = await conn.fetchval("""
                            SELECT w.settings FROM chat_workspaces w
                            JOIN chat_sessions s ON s.workspace_id = w.id
                            WHERE s.id = $1
                        """, sid)
                        if _ws_settings and isinstance(_ws_settings, dict):
                            _resume_model = _ws_settings.get("default_model")
                        if _resume_model:
                            _resume_tier = "workspace"
                            logger.info(f"resume_model_from_workspace session={session_id[:8]} model={_resume_model}")
            except Exception as _model_err:
                logger.warning(f"resume_model_lookup_failed session={session_id[:8]}: {_model_err}")

            if not _resume_model:
                try:
                    from app.services.model_selector import _get_default_llm_model_from_db
                    _resume_model = await _get_default_llm_model_from_db()
                except Exception as _db_model_err:
                    logger.warning(f"resume_model_db_default_failed session={session_id[:8]}: {_db_model_err}")
                    _resume_model = None
                if _resume_model:
                    _resume_tier = "db_default"
                    logger.info(f"resume_model_from_db_default session={session_id[:8]} model={_resume_model}")
                else:
                    logger.error(
                        "resume_model_unavailable_after_db_default session=%s execution=%s",
                        session_id[:8],
                        str(_execution_uuid or "")[:8],
                    )
                    raise RuntimeError("resume_model_unavailable_after_db_default")

            intent_result = IntentResult(
                intent="status_check",
                model=_resume_model,
                use_tools=True,
                tool_group="all",
            )
            # 재개 계약: 원 턴 requested_model 을 유지한다. 원 턴 기록이 없을 때만
            # session_fallback 으로 대체 모델을 쓰고 그 사실을 fallback_chain 에 남긴다.
            _resume_contract = _tmc.build_resume_contract(
                resolved_model=_resume_model,
                origin_requested_model=_origin_requested_model,
                origin_user_pinned=_origin_pinned,
                fallback_tier=_resume_tier,
                override_applied=_resume_override_applied,
            )
            _resume_contract.apply_to_intent_result(intent_result)
            _resume_contract.fallback_chain.extend(_origin_fallback_chain)
            logger.info("resume_model_contract session=%s %s", session_id[:8], _resume_contract.as_log())

            from app.services.tool_registry import ToolRegistry
            tools_for_api = ToolRegistry().get_tools("all")
            if _resume_response_mode == _RESPONSE_MODE_PLAN:
                tools_for_api = _plan_mode_guard.filter_offered_tools(tools_for_api)
            tools_for_api = _session_role_guard.filter_offered_tools(tools_for_api)

            # 4-A. Redis Stream에 완성된 응답이 있는지 먼저 확인 (LLM 재호출 불필요할 수 있음)
            redis_content, redis_complete = await _redis_stream.reconstruct_from_stream(_stream_id)
            redis_content = _strip_streaming_progress_markers(redis_content or "")
            if redis_content and not _has_meaningful_partial_content(redis_content):
                redis_content = ""
            _db_execution_completed = False
            if redis_complete and _execution_uuid:
                try:
                    async with pool.acquire() as conn:
                        _db_execution_completed = (
                            await conn.fetchval(
                                "SELECT status = 'completed' FROM chat_turn_executions WHERE id = $1",
                                _execution_uuid,
                            )
                            is True
                        )
                except Exception as _resume_status_err:
                    logger.warning(
                        "resume_execution_status_check_failed session=%s execution=%s error=%s",
                        session_id[:8],
                        str(_execution_uuid)[:8],
                        _resume_status_err,
                    )
            elif redis_complete and not _execution_uuid:
                _db_execution_completed = True

            if redis_complete and not _db_execution_completed:
                logger.warning(
                    "resume_redis_done_ignored: session=%s execution=%s redis_len=%s db_status_not_completed",
                    session_id[:8],
                    str(_execution_uuid or "")[:8],
                    len(redis_content or ""),
                )
                redis_content = ""

            if redis_complete and _db_execution_completed and redis_content and len(redis_content) > len(partial_content):
                # Redis에 완성된 응답이 있음 → LLM 재호출 없이 즉시 저장
                logger.info(
                    f"resume_from_redis: session={session_id[:8]} "
                    f"redis_len={len(redis_content)} partial_len={len(partial_content)}"
                )
                full_response = redis_content
                cost_usd = Decimal("0")
                _resume_model = "recovered_from_redis"
                _resume_model_used = _resume_model
                tools_called = []
            else:
                # 4-B. Redis에 완성 응답 없음 → LLM 재호출 + Redis Stream에 토큰 발행
                # Redis에 부분 내용이 DB보다 많으면 활용
                if (
                    redis_content
                    and partial_content
                    and len(redis_content) > len(partial_content)
                    and (
                        redis_content.startswith(partial_content)
                        or partial_content.startswith(redis_content)
                    )
                ):
                    partial_content = redis_content
                    logger.info(f"resume_redis_partial: session={session_id[:8]} upgraded partial to redis_len={len(redis_content)}")
                elif redis_content and not partial_content and _execution_uuid:
                    partial_content = redis_content
                    logger.info(
                        "resume_redis_partial_adopted_for_execution session=%s execution=%s redis_len=%s",
                        session_id[:8],
                        str(_execution_uuid)[:8],
                        len(redis_content),
                    )
                elif redis_content and not partial_content:
                    logger.warning(
                        "resume_redis_partial_ignored_without_db_anchor: session=%s execution=%s redis_len=%s",
                        session_id[:8],
                        str(_execution_uuid or "")[:8],
                        len(redis_content),
                    )

                retry_delays = [1, 2, 4, 8, 12]
                _relay_503_count = 0
                _incomplete_stream_count = 0
                last_error: Optional[BaseException] = None
                full_response = partial_content  # 기존 부분 응답에 이어붙임
                cost_usd = Decimal("0")
                tools_called = []
                if _resume_contract.user_pinned:
                    _resume_fallback_models = await _turn_retry_fallback_models(_resume_contract)
                    _resume_model_chain = [_resume_model] * _PINNED_MODEL_ATTEMPTS + _resume_fallback_models
                    _resume_attempt_count = len(_resume_model_chain)
                else:
                    _resume_model_chain = _cross_provider_chat_fallback_chain(_resume_model)
                    _resume_attempt_count = len(retry_delays) + 1
                _resume_model_used = _resume_model_chain[0] if _resume_model_chain else _resume_model
                _resume_prev_attempt_model = _resume_model_used
                _resume_failed_models: List[str] = []
                _resume_failure_reason = ""
                _resume_first_failure_reason = ""

                _resume_attempt_charge = {"charged": False}
                for attempt in range(_resume_attempt_count):
                    _token_idx = 0
                    full_response = partial_content
                    tools_called = []
                    cost_usd = Decimal("0")
                    _resume_saw_done_event = False
                    _resume_has_content = False
                    _resume_used_tools = False
                    _resume_answer_failure = ""
                    _resume_banner = ""
                    _resume_model_attempt = (
                        _resume_model_chain[min(attempt, len(_resume_model_chain) - 1)]
                        if _resume_model_chain else _resume_model
                    )
                    _resume_model_used = _resume_model_attempt
                    if attempt > 0 and not _resume_contract.user_pinned:
                        _resume_contract.note_switch(
                            _resume_prev_attempt_model, _resume_model_attempt,
                            reason="재개 재시도", kind="resume_retry",
                        )

                    if _execution_uuid and attempt > 0 and _resume_contract.user_pinned:
                        async with pool.acquire() as _retry_conn:
                            if await _interrupt_execution_if_newer_user(
                                _retry_conn, session_id, str(_execution_uuid),
                                partial_content=_newest_resume_partial(session_id, execution_id, partial_content),
                                placeholder_id=str(placeholder_id) if placeholder_id else None,
                            ):
                                return
                    _resume_switched = _resume_contract.user_pinned and _resume_prev_attempt_model != _resume_model_attempt
                    if _resume_switched:
                        if not _resume_failed_models:
                            _resume_first_failure_reason = _resume_failure_reason
                        _resume_failed_models.append(_resume_prev_attempt_model)
                        _resume_banner = _note_retry_model_switch(
                            _resume_contract.fallback_chain,
                            prev_model=_resume_prev_attempt_model, new_model=_resume_model_attempt,
                            base_model=_resume_model, reason=_resume_failure_reason,
                            failed_path=_resume_failed_models, banner_reason=_resume_first_failure_reason,
                        )
                    _resume_prev_attempt_model = _resume_model_attempt

                    if not await _owns_execution_before_model_start(
                        str(_execution_uuid) if _execution_uuid else None, owner_epoch,
                    ):
                        raise ResumeFencedOut("model_start_fenced")
                    _raise_if_fenced_out("between_model_attempts")
                    if _execution_uuid:
                        if attempt == 0 or _resume_contract.user_pinned:
                            _resume_attempt_charge["charged"] = False
                            async with pool.acquire() as _attempt_conn:
                                await _claim_resume_model_attempt(
                                    _attempt_conn,
                                    _execution_uuid,
                                    owner_epoch,
                                )
                            # 펜싱 핸들러가 "이 시도에 예산이 청구됐는지"만 알면 된다
                            _resume_attempt_charge["charged"] = True
                        # P0-FIX: 새 모델 attempt 시작 → idle 판정 baseline 리셋
                        _pump_baseline["ts"] = _bg_time.monotonic()
                        logger.info(
                            "resume_model_attempt_started session=%s execution=%s chain_pos=%s/%s model=%s",
                            session_id[:8],
                            str(_execution_uuid)[:8],
                            attempt,
                            len(_resume_model_chain) if _resume_model_chain else 1,
                            _resume_model_attempt,
                        )
                    try:
                        logger.info(
                            "resume_model_call session=%s execution=%s attempt=%s model=%s chain=%s",
                            session_id[:8],
                            str(_execution_uuid or "")[:8],
                            attempt + 1,
                            _resume_model_attempt,
                            _resume_model_chain,
                        )
                        for path, ids in resume_fact_hits.items():
                            if ids and path == "prompt_inject":
                                record_fact_recall(ids, path, count=False)
                            elif ids and path == "semantic_search":
                                mark_referenced(ids, path)
                        resume_fact_hits.clear()
                        _resume_events = call_stream(
                            intent_result=intent_result,
                            system_prompt=system_prompt,
                            messages=messages,
                            tools=tools_for_api,
                            model_override=_resume_model_attempt,
                            session_id=session_id,
                            **({"retry_override": True} if _resume_banner else {}),
                        )
                        if _resume_contract.user_pinned:
                            _resume_stall_first, _resume_stall_idle = stream_stall_limits()
                            _resume_events = iter_with_stall_timeout(
                                _resume_events,
                                label=_resume_model_attempt,
                                first_output_sec=_pinned_first_response_timeout(
                                    len(system_prompt), _resume_stall_first,
                                ),
                                idle_sec=_resume_stall_idle,
                            )
                        async for event in _resume_events:
                            _raise_if_fenced_out("streaming_model_response")
                            etype = event.get("type", "")
                            if etype == "delta":
                                delta_content = event.get("content", "")
                                full_response += delta_content
                                if delta_content.strip():
                                    _resume_has_content = True
                                    if _resume_banner:
                                        full_response = _resume_banner + full_response
                                        delta_content = _resume_banner + delta_content
                                        _resume_banner = ""
                                _merge_resume_state(
                                    content=full_response,
                                    updated_at=_bg_time.monotonic(),
                                    started_at=_started_at,
                                    completed=False,
                                )
                                # Redis Stream에 발행 → 프론트 stream-resume가 실시간 수신
                                chunk = f'data: {json.dumps({"type": "delta", "content": delta_content})}\n\n'
                                _entry_id = await _redis_stream.publish_token(
                                    _stream_id,
                                    chunk,
                                    _token_idx,
                                    owner_epoch=owner_epoch,
                                )
                                if _entry_id:
                                    _merge_resume_state(last_event_id=_entry_id)
                                    _current_stream_event_id.set(str(_entry_id))
                                _token_idx += 1
                            elif etype == "tool_use":
                                _resume_used_tools = True
                                # 이벤트 전체를 남긴다. 예전에는 이름 문자열만
                                # 쌓았고(`tools_called.append(event["tool_name"])`),
                                # `normalize_tool_events` 가 문자열을
                                # `{"tool_use_id": "", "tool_input": {}}` 로 펴서
                                # **무엇을 했는지가 사라졌다.**
                                #
                                # 2026-09-14 실측으로 갈림이 정확했다.
                                #   재시도 0회  도구 2,604건 중 입력 1,203건 (46%)
                                #   재시도 1회  도구   258건 중 입력     0건 (0%)
                                #   재시도 2회  도구    96건 중 입력     0건 (0%)
                                #
                                # 이어쓰기가 도는 세션일수록 긴 작업이고, 긴
                                # 작업일수록 "무슨 명령을 왜 실행했나" 가 중요한데
                                # 바로 그 경로에서 기록이 비어 있었다. 화면에는
                                # "run_remote_command" 만 45줄 남는다.
                                tools_called.append({
                                    "type": "tool_use",
                                    "tool_name": event.get("tool_name", ""),
                                    "tool_use_id": event.get("tool_use_id", ""),
                                    "tool_input": event.get("tool_input", {}),
                                })
                                _merge_resume_state(
                                    tool_count=len(tools_called),
                                    last_tool=event["tool_name"],
                                    updated_at=_bg_time.monotonic(),
                                    started_at=_started_at,
                                    completed=False,
                                )
                            elif etype == "done":
                                _resume_saw_done_event = True
                                cost_usd = Decimal(str(event.get("cost", "0")))
                                if event.get("codex_turn_completed") and _is_empty_final_answer(
                                    full_response, _resume_used_tools,
                                ):
                                    _resume_answer_failure = "empty_final_answer"
                                    break
                            elif etype == "thinking" and event.get("tool_call"):
                                _resume_used_tools = True
                            elif etype == "error" and event.get("error_type") == "incomplete_stream":
                                _resume_answer_failure = "incomplete_stream"
                                break
                            elif _resume_contract.user_pinned and etype in {"error", "interrupted"}:
                                _detail = _stream_failure_detail(event)
                                if event.get("terminal"):
                                    _detail = "terminal_provider:" + _detail
                                raise RuntimeError(_detail.strip() or "resume_stream_error")
                            elif etype == "error":
                                raise RuntimeError(str(event.get("content") or "resume_stream_error"))

                        if _resume_answer_failure:
                            _failure_chunk = await _finish_stream_answer_failure(
                                session_id, execution_id, _resume_answer_failure, full_response,
                            )
                            await _redis_stream.publish_token(
                                _stream_id, _failure_chunk, _token_idx, owner_epoch=owner_epoch,
                            )
                            _merge_resume_state(
                                content=full_response, completed=True,
                                _producer_incomplete_exit=_resume_answer_failure,
                            )
                            return
                        if not _resume_saw_done_event:
                            _rfl = len((full_response or "").strip())
                            if _rfl > 800 and not _looks_like_incomplete_progress_tail(full_response or ""):
                                logger.info("resume_accepted_without_done session=%s len=%d", session_id[:8], _rfl)
                            elif _rfl > 3000:
                                logger.info("resume_force_accepted_long session=%s len=%d", session_id[:8], _rfl)
                            else:
                                _require_resume_done_event(False, _rfl)
                        if not _has_meaningful_partial_content(full_response) or (
                            _resume_contract.user_pinned and not _resume_has_content
                        ):
                            raise RuntimeError("resume_no_meaningful_response")
                        last_error = None
                        break
                    except Exception as stream_error:
                        last_error = stream_error
                        stream_error_text = str(stream_error).lower()
                        is_incomplete_stream = any(
                            token in stream_error_text
                            for token in (
                                "resume_stream_missing_done_event",
                                "resume_no_meaningful_response",
                            )
                        )
                        if _resume_contract.user_pinned:
                            _resume_failure_reason = "빈 응답" if is_incomplete_stream else _safe_fallback_reason(stream_error)
                            if not _pinned_retry_allowed(
                                stream_error, attempt, _resume_attempt_count,
                                retry_same_model=_is_resume_retryable(stream_error),
                            ):
                                if (
                                    attempt >= _PINNED_MODEL_ATTEMPTS
                                    and attempt + 1 == _resume_attempt_count
                                    and not _pinned_retry_blocked(stream_error)
                                ):
                                    _pinned_exhaustion_notice = _tmc.pinned_failure_notice(
                                        _resume_model, _resume_failure_reason,
                                    )
                                raise
                        if is_incomplete_stream:
                            if (
                                not _resume_contract.user_pinned and (
                                    _incomplete_stream_count >= _RESUME_INCOMPLETE_STREAM_MAX_RETRIES
                                    or attempt >= len(retry_delays)
                                )
                            ):
                                raise
                            _incomplete_stream_count += 1
                            logger.warning(
                                "resume_incomplete_stream_retry session=%s execution=%s retry=%s/%s len=%s error=%s",
                                session_id[:8],
                                str(_execution_uuid or "")[:8],
                                _incomplete_stream_count,
                                _RESUME_INCOMPLETE_STREAM_MAX_RETRIES,
                                len((full_response or "").strip()),
                                stream_error,
                            )
                            await _checkpoint_resume_progress(
                                session_id,
                                full_response,
                                execution_id=execution_id,
                            )
                            await _heartbeat_asyncio.sleep(retry_delays[attempt])
                            _raise_if_fenced_out("waiting_to_retry_incomplete_stream")
                            await _wait_for_resume_slot_cooldown()
                            _raise_if_fenced_out("waiting_for_retry_slot_cooldown")
                            continue
                        is_relay_503 = any(
                            token in stream_error_text
                            for token in ("codex_relay_busy", "relay_semaphore_timeout")
                        )
                        if is_relay_503 and _relay_503_count < 1:
                            _relay_503_count += 1
                            _relay_delay = 1
                            logger.warning(
                                "resume_relay_503_retry session=%s attempt=%s/1 delay=%ss error=%s",
                                session_id[:8], _relay_503_count, _relay_delay, stream_error,
                            )
                            await _heartbeat_asyncio.sleep(_relay_delay)
                            continue
                        if not _resume_contract.user_pinned and (
                            attempt >= len(retry_delays) or not _is_resume_retryable(stream_error)
                        ):
                            raise

                        delay = retry_delays[attempt]
                        logger.warning(
                            "resume_retry: session=%s attempt=%s/%s delay=%ss error=%s",
                            session_id[:8],
                            attempt + 1,
                            len(retry_delays),
                            delay,
                            stream_error,
                        )
                        await _heartbeat_asyncio.sleep(delay)
                        _raise_if_fenced_out("waiting_to_retry_model")
                        await _wait_for_resume_slot_cooldown()
                        _raise_if_fenced_out("waiting_for_retry_slot_cooldown")
                    finally:
                        if _resume_switched:
                            await _persist_retry_model_switch(
                                execution_id, _resume_contract.fallback_chain, _resume_model_attempt,
                            )

                if last_error is not None:
                    raise last_error

                # 완료 마커 발행 → 프론트에서 resume_done 수신
                await _redis_stream.mark_stream_done(
                    _stream_id,
                    owner_epoch=owner_epoch,
                )

            await _save_and_update_session(
                sid,
                full_response,
                session_id_str=session_id,
                execution_id=_execution_uuid,
                requested_model=_resume_contract.requested_model or _resume_model,
                model_used=_resume_model_used,
                cost=cost_usd,
                tools_called=tools_called,
                fallback_info=_resume_contract.fallback_chain or None,
                expected_owner_epoch=owner_epoch,
            )

            logger.info(
                f"resume_completed: session={session_id[:8]} "
                f"partial={len(partial_content)} final={len(full_response)} "
                f"tools={len(tools_called)} cost=${cost_usd}"
            )
            _streaming_state[session_id] = {
                **(_streaming_state.get(session_id) or {}),
                "content": full_response,
                "tool_count": len(tools_called),
                "last_tool": tools_called[-1] if tools_called else "",
                "updated_at": _bg_time.monotonic(),
                "started_at": _started_at,
                "completed": True,
            }

    except ResumeFencedOut as fenced:
        logger.warning(
            "resume_worker_fenced_out session=%s execution=%s epoch=%s detail=%s",
            session_id[:8],
            str(_execution_uuid or "")[:8],
            owner_epoch,
            str(fenced)[:200],
        )
        # 소유권을 빼앗긴 시도는 산출물 유무와 무관하게 예산에서 되돌린다.
        #
        # 처음에는 "아무것도 못 만든 시도"만 환불했는데, 실제 배포에서는 펜싱까지
        # 20~50초가 걸리는 동안 모델이 이미 도구를 호출해 tools_called 가 차 있었고,
        # 그래서 5회 중 2회만 환불되고 예산은 계속 깎였다. 배포 #334 구간(15:27~15:34)
        # 에서 세션 15782f6e·bf6f097c 가 각각 5회를 소진해 영구 종료됐다.
        #
        # 펜싱은 컷오버와 standby 재기동이 소유권을 흔들어 생기는 일이지 모델이
        # 실패한 것이 아니다. 시스템이 자기가 일으킨 중단을 사용자 예산으로 청구해서는
        # 안 된다. 무한 핑퐁은 fence_refunds 상한(_RESUME_FENCE_REFUND_MAX)이 막는다.
        try:
            _fence_charged = bool(_resume_attempt_charge.get("charged"))
        except NameError:
            # 첫 모델 호출에 닿기도 전에 펜싱된 경우 — 청구 자체가 없다
            _fence_charged = False
        if _execution_uuid and _fence_charged:
            try:
                async with get_pool().acquire() as _refund_conn:
                    await _refund_fenced_resume_attempt(_refund_conn, _execution_uuid)
            except Exception as _refund_err:
                logger.info(
                    "resume_fence_refund_failed session=%s error=%s",
                    session_id[:8],
                    str(_refund_err)[:120],
                )
        state = _streaming_state.get(session_id)
        if (state and str(state.get("execution_id") or "") == str(execution_id or "")
                and state.get("owner_epoch") == owner_epoch):
            _streaming_state.pop(session_id, None)
    except Exception as e:
        # 트레이스백 없이 str(e) 만 남기면 원인 추적이 불가능하다. 2026-09-12 에
        # KeyError 가 "error='ac5278a7-...'" 로만 찍혀, 세션 ID 가 에러 메시지라는
        # 단서로 역추적해야 했다. 한 번 더 같은 일을 겪지 않도록 스택을 남긴다.
        logger.error(
            f"resume_single_stream_error: session={session_id[:8]} "
            f"error_type={type(e).__name__} error={e}",
            exc_info=True,
        )
        try:
            async with get_pool().acquire() as c:
                if _execution_uuid:
                    _clean_partial = _strip_resume_fail_markers(
                        _newest_resume_partial(session_id, execution_id, partial_content)
                    )
                    final = (
                        _clean_partial + "\n\n" + _RESUME_FAIL_SUFFIX
                        if _clean_partial
                        else ""
                    )
                    await _mark_execution_interrupted(
                        c,
                        session_id,
                        str(_execution_uuid),
                        ("terminal_provider:pinned_model_failed" if _pinned_exhaustion_notice
                         else f"resume_single_stream_error: {str(e)[:400]}"),
                        partial_content=final,
                        placeholder_id=str(placeholder_id) if placeholder_id else None,
                        delete_empty_placeholder=not bool(final or _pinned_exhaustion_notice),
                        expected_owner_epoch=owner_epoch,
                        failure_notice=_pinned_exhaustion_notice,
                    )
                    final += _pinned_exhaustion_notice
                else:
                    _clean_partial = _strip_resume_fail_markers(
                        _newest_resume_partial(session_id, execution_id, partial_content)
                    )
                    final = (
                        _clean_partial + "\n\n" + _RESUME_FAIL_SUFFIX
                        if _clean_partial
                        else _RESUME_FAIL_SUFFIX_ALT
                    )
                    final += _pinned_exhaustion_notice
                    _upd_result = await c.execute(
                        "UPDATE chat_messages SET content = $1, intent = 'interruption_notice', model_used = 'interrupted' WHERE id = $2",
                        final,
                        placeholder_id,
                    )
                    if _upd_result == "UPDATE 0":
                        _fb_id = await c.fetchval(
                            "INSERT INTO chat_messages (session_id, role, content, model_used, intent) "
                            "VALUES ($1, 'assistant', $2, 'interrupted', 'interruption_notice') RETURNING id",
                            uuid.UUID(session_id),
                            final,
                        )
                        placeholder_id = _fb_id
                        logger.warning(f"resume_fallback_inserted: session={session_id[:8]} new_msg={_fb_id}")
                logger.warning(f"resume_failed_kept_recovered: session={session_id[:8]} bubble={placeholder_id} kept as recovered for retry")
                _streaming_state[session_id] = {
                    **_streaming_state.get(session_id, {}),
                    "content": final,
                    "updated_at": _bg_time.monotonic(),
                    "started_at": _started_at,
                    "completed": True,
                    "execution_id": execution_id,
                }
        except Exception as _fb_err:
            logger.error(f"resume_fallback_save_failed: session={session_id[:8]} error={_fb_err}")
    finally:
        if _resume_plan_token is not None:
            _plan_mode_guard.reset_response_mode(_resume_plan_token)
        if _resume_tenant_token is not None:
            _safe_reset_context_var(_resume_bound_tenant, _resume_tenant_token)
        if _resume_session_token is not None:
            _safe_reset_context_var(_resume_bound_session, _resume_session_token)
        if _resume_turn_token is not None:
            _safe_reset_context_var(_resume_turn, _resume_turn_token)
        _safe_reset_context_var(_current_execution_id, _resume_execution_token)
        _patrol_guard.reset_turn(_resume_patrol_token)
        _resume_lease_stop.set()
        if _resume_lease_task is not None:
            try:
                await _resume_lease_task
            except _heartbeat_asyncio.CancelledError:
                pass
        if _resume_task is not None and _active_bg_tasks.get(session_id) is _resume_task:
            _active_bg_tasks.pop(session_id, None)


def _cleanup_completion_ack_state() -> None:
    """_completion_ack_state 크기 상한(500) 및 만료 항목 정리."""
    cutoff = _bg_time.monotonic() - (_JUST_COMPLETED_GRACE_SECS + 30)
    expired = [sid for sid, v in list(_completion_ack_state.items()) if v.get("first_seen", 0) < cutoff]
    for sid in expired:
        _completion_ack_state.pop(sid, None)
    if len(_completion_ack_state) > _COMPLETION_ACK_MAX_ENTRIES:
        sorted_keys = sorted(_completion_ack_state, key=lambda k: _completion_ack_state[k].get("first_seen", 0))
        for sid in sorted_keys[:len(_completion_ack_state) - _COMPLETION_ACK_MAX_ENTRIES]:
            _completion_ack_state.pop(sid, None)


def should_emit_completion_signal(
    session_id: str,
    completion_token: str,
    acked_completion_token: Optional[str] = None,
) -> bool:
    """Return True when a completion signal should still be emitted for a token."""
    if not completion_token:
        return False
    _ack_entry = _completion_ack_state.get(session_id)
    _now_mono = _bg_time.monotonic()
    if _ack_entry and _ack_entry.get("token") == completion_token:
        _ack_entry["count"] = _ack_entry.get("count", 0) + 1
        return not (
            acked_completion_token == completion_token
            or _ack_entry["count"] > _COMPLETION_ACK_MAX_DELIVERIES
        )
    if len(_completion_ack_state) >= _COMPLETION_ACK_MAX_ENTRIES:
        _cleanup_completion_ack_state()
    _completion_ack_state[session_id] = {"token": completion_token, "count": 1, "first_seen": _now_mono}
    return True


def get_streaming_status(session_id: str, acked_completion_token: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """특정 세션의 스트리밍 상태 반환 (프론트엔드 폴링용).

    Returns:
        is_streaming: True if still generating
        just_completed: True if finished within last grace period (세션 복귀 시 즉시 메시지 reload 트리거)
        completion_token: just_completed=True 시 완료 이벤트 식별 토큰
        content_length: 현재까지 생성된 텍스트 길이
        tool_count: 도구 호출 횟수
        last_tool: 마지막 호출 도구 이름

    acked_completion_token: 클라이언트가 이미 수신한 completion_token. 동일 토큰을 보내면
        이후 just_completed=False로 응답(one-shot ack). ack 없어도 3회 이상 수신 시 자동 억제.
    """
    if session_id in _streaming_state:
        s = _streaming_state[session_id]
        is_completed = s.get("completed", False)

        # STUCK 방지: 에러 content 감지 → 즉시 완료 처리
        _content = s.get("content", "")
        if not is_completed and "API Error:" in _content and "no_db_connection" in _content:
            logger.warning(f"streaming_state_error_detected session={session_id[:8]} — force completing")
            is_completed = True
            s["completed"] = True

        # STUCK 방지: 도구활동 기반 max age + idle 120s 이상일 때만 만료
        if not is_completed:
            _started = s.get("started_at", 0)
            _ws = s.get("workspace", "")
            _proj = _ws.split("]")[0].lstrip("[") if "]" in _ws else ""
            _max_age = _HARD_AGE_PER_PROJECT.get(_proj, 1800) if s.get("tool_count", 0) > 0 else 600
            _last_evt = s.get("last_event_at", _started)
            _idle = (_bg_time.monotonic() - _last_evt) if _last_evt else (_bg_time.monotonic() - _started) if _started else 0
            _task = _active_bg_tasks.get(session_id)
            _task_alive = _task is not None and not _task.done()
            _orphan_idle_threshold = 180 if s.get("tool_count", 0) > 0 else 90
            if not _task_alive and _idle > _orphan_idle_threshold:
                logger.warning(f"streaming_state_orphaned session={session_id[:8]} idle={_idle:.0f}s threshold={_orphan_idle_threshold}")
                is_completed = True
                s["completed"] = True
            elif _started and (_bg_time.monotonic() - _started) > _max_age and _idle > 120:
                logger.warning(f"streaming_state_expired session={session_id[:8]} age={_bg_time.monotonic() - _started:.0f}s")
                is_completed = True
                s["completed"] = True
            elif not _task_alive and _looks_terminal_interrupt_content(_content):
                logger.info(f"streaming_state_terminal_interrupt_detected session={session_id[:8]}")
                is_completed = True
                s["completed"] = True

        _execution_id = s.get("execution_id")
        _completion_token: Optional[str] = (_execution_id or session_id) if is_completed else None

        # P0-FIX: producer가 done 이벤트 없이 비정상 종료 시 just_completed=False 반환.
        # 단, 명시적으로 중단 보존된 터미널 메시지는 화면 reload 신호를 유지한다.
        _answer_failed = s.get("_producer_incomplete_exit") in _STREAM_ANSWER_FAILURE_NOTICES
        _completion_signal_allowed = (
            _answer_failed or bool(s.get("saw_done_event")) or _looks_terminal_interrupt_content(_content)
        )
        _emit_just_completed = is_completed and _completion_signal_allowed
        if is_completed and _completion_token and _emit_just_completed:
            _emit_just_completed = should_emit_completion_signal(
                session_id,
                _completion_token,
                acked_completion_token,
            )

        _canonical_status = (
            ("needs_continuation" if _answer_failed else "completed")
            if is_completed else
            ("tool_running" if int(s.get("tool_count") or 0) > 0 else "generating")
        )
        result = {
            "is_streaming": not is_completed,
            "just_completed": _emit_just_completed,
            "completion_token": _completion_token if _emit_just_completed else None,
            **stream_status_payload(_canonical_status),
            "content_length": len(_content),
            "token_count": len(_content) // 4,  # 근사 토큰 수 (프론트 진행도 판단용)
            "tool_count": s.get("tool_count", 0),
            "last_tool": s.get("last_tool", ""),
            "partial_content": _content,
            "execution_id": _execution_id,
            "last_event_id": s.get("last_event_id"),
        }
        # grace period: AADS_JUST_COMPLETED_GRACE_SECONDS 후 메모리에서 제거
        if is_completed:
            _completed_at = s.get("_completed_delivered_at")
            if not _completed_at:
                s["_completed_delivered_at"] = _bg_time.monotonic()
            elif (_bg_time.monotonic() - _completed_at) > _JUST_COMPLETED_GRACE_SECS:
                _streaming_state.pop(session_id, None)
                _completion_ack_state.pop(session_id, None)
        return result

    if session_id in _active_bg_tasks:
        task = _active_bg_tasks[session_id]
        if task.done():
            # 완료된 태스크 정리
            _active_bg_tasks.pop(session_id, None)
        else:
            state = _streaming_state.get(session_id, {})
            return {
                "is_streaming": True,
                "just_completed": False,
                **stream_status_payload("generating"),
                "content_length": 0,
                "token_count": 0,
                "tool_count": 0,
                "last_tool": "",
                "execution_id": state.get("execution_id"),
                "last_event_id": state.get("last_event_id"),
            }

    # 스트리밍 없음: 명시적 False 반환 → 프론트 폴링 즉시 중단
    return {
        "is_streaming": False,
        "just_completed": False,
        **stream_status_payload("completed"),
        "content_length": 0,
        "token_count": 0,
        "tool_count": 0,
        "last_tool": "",
        "execution_id": None,
        "last_event_id": None,
    }


# AADS-186C: Langfuse 트레이스 (optional — graceful degradation)
try:
    from app.core.langfuse_config import create_trace, is_enabled as langfuse_is_enabled
    _LANGFUSE_AVAILABLE = True
except ImportError:
    _LANGFUSE_AVAILABLE = False
    def create_trace(*args, **kwargs): return None  # type: ignore[misc]
    def langfuse_is_enabled() -> bool: return False  # type: ignore[misc]
settings = Settings()

# ─── DB 연결 ──────────────────────────────────────────────────────────────────

def _db_url() -> str:
    url = os.getenv("DATABASE_URL", "")
    return url.replace("postgresql://", "postgres://") if url else url


async def _get_conn() -> asyncpg.Connection:
    """[DEPRECATED] async with get_pool().acquire() as conn: 패턴을 사용하세요.
    풀에서 커넥션 acquire. 호출자가 반드시 release해야 함.
    기존 코드 호환: conn = await _get_conn() → conn.close() 대신 pool.release(conn).
    """
    pool = get_pool()
    return await pool.acquire(timeout=10)


async def _resolve_session_user_id(session_id: Optional[uuid.UUID]) -> Optional[str]:
    """AADS-BYOK: session_id로 chat_sessions.user_id를 조회.

    call_llm_with_fallback(user_id=...)에 전달해 사용자 등록 API 키(BYOK)를
    시스템 키보다 우선 사용하도록 한다. 조회 실패 시 None(시스템 키로 폴백).
    """
    if not session_id:
        return None
    try:
        pool = get_pool()
        return await pool.fetchval(
            "SELECT user_id FROM chat_sessions WHERE id = $1",
            session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id)),
        )
    except Exception as e:
        logger.debug("resolve_session_user_id_failed session=%s error=%s", str(session_id)[:8], str(e)[:80])
        return None


# ─── Anthropic 클라이언트 ──────────────────────────────────────────────────────

_anthropic = get_client()


# ─── Workspace CRUD ───────────────────────────────────────────────────────────

_CORE_ROLE_ORDER = ("CEO", "CTO", "PM", "Developer", "QA", "Ops")
_CUSTOMER_ROLE = "GeneralAssistant"


def _workspace_project_key(workspace_name: str) -> str:
    """Extract the project key used by role_profiles.project_scope."""
    name = (workspace_name or "").strip()
    upper_name = name.upper()
    resolved = resolve_project(name)
    if resolved:
        return resolved
    # 기존 workspace 명명 규칙은 '[KEY] 표시명'뿐 아니라
    # 'GO100 작업공간'처럼 이름 중간의 토큰도 허용했다.
    bracket = re.search(r"\[([A-Z0-9]+)\]", upper_name)
    candidates = [bracket.group(1)] if bracket else []
    candidates.extend(("GO100", "NTV2", "AADS", "KIS", "SF", "NAS", "CEO", "SHORTFLOW", "NEWTALK"))
    candidates.extend(("FOOD", "WORK", "LAW", "DESIGN", "KAKAOBOT", "COM", "TEST", "QA", "PLAY", "DKSEON", "KNW001", "VIBE", "HARNESS"))
    for candidate in candidates:
        if re.search(rf"(?<![A-Z0-9]){re.escape(candidate)}(?![A-Z0-9])", upper_name):
            return resolve_project(candidate) or {"SHORTFLOW": "SF", "NEWTALK": "NTV2"}.get(candidate, candidate)
    # NT는 기존 workspace 명명 규칙의 하위 호환 별칭이다.
    if re.search(r"\bNT\b", upper_name):
        return "NTV2"
    return "CEO"


def _workspace_project_key_from_context(
    workspace_name: str,
    workspace_settings: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve the current chat project from explicit settings before name heuristics."""
    settings = workspace_settings if isinstance(workspace_settings, dict) else {}
    for field in ("project_key", "active_project", "project"):
        value = str(settings.get(field) or "").strip()
        if not value:
            continue
        resolved = normalize_project_label(value)
        if resolved:
            return str(resolved).upper()
    return _workspace_project_key(workspace_name)


async def list_workspace_roles(workspace_id: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return DB-backed role options for the selected workspace/project."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_workspace_roles")
    async with get_pool().acquire() as conn:
        ws_row = await conn.fetchrow(
            """
            SELECT w.name, w.settings, t.kind AS tenant_kind
              FROM chat_workspaces w
              JOIN tenants t ON t.id = w.tenant_id
             WHERE w.id = $1
               AND w.tenant_id = $2
            """,
            uuid.UUID(workspace_id),
            tenant_uuid,
        )
        if not ws_row:
            return []
        if str(ws_row["tenant_kind"] or "").lower() == "customer":
            return [{"value": _CUSTOMER_ROLE, "role": _CUSTOMER_ROLE, "label": "General Assistant / 일반 작업 도우미", "display_name_ko": "일반 작업 도우미"}]

        project_key = _workspace_project_key(ws_row["name"] or "")
        table_exists = await conn.fetchval("SELECT to_regclass('public.role_profiles')")
        if not table_exists:
            return [{"value": role, "label": role, "display_name_ko": None} for role in _CORE_ROLE_ORDER]

        rows = await conn.fetch(
            """
            SELECT
                role,
                NULLIF(TRIM(escalation_rules->>'display_name_ko'), '') AS display_name_ko,
                escalation_rules,
                project_scope,
                COALESCE((escalation_rules->>'role_group_order')::int, 999) AS role_group_order,
                CASE role
                    WHEN 'CEO' THEN 1
                    WHEN 'CTO' THEN 2
                    WHEN 'PM' THEN 3
                    WHEN 'Developer' THEN 4
                    WHEN 'QA' THEN 5
                    WHEN 'Ops' THEN 6
                    ELSE 50
                END AS sort_order
            FROM role_profiles
            WHERE role = ANY($2::text[])
               OR project_scope IS NULL
               OR $1 = ANY(project_scope)
               OR ($1 = 'NTV2' AND 'NT' = ANY(project_scope))
               OR $1 = 'CEO'
            ORDER BY role_group_order, sort_order, lower(role)
            """,
            project_key,
            list(_CORE_ROLE_ORDER),
        )

    seen: set[str] = set()
    roles: List[Dict[str, Any]] = []
    for row in rows:
        role = str(row["role"] or "").strip()
        if not role or role in seen:
            continue
        seen.add(role)
        display_name_ko = str(row["display_name_ko"] or "").strip() or None
        escalation_rules = row["escalation_rules"] or {}
        if isinstance(escalation_rules, str):
            try:
                escalation_rules = json.loads(escalation_rules)
            except json.JSONDecodeError:
                escalation_rules = {}
        roles.append(
            {
                "value": role,
                "role": role,
                "label": f"{role} / {display_name_ko}" if display_name_ko else role,
                "display_name_ko": display_name_ko,
                "project_scope": list(row["project_scope"] or []),
                "role_category": escalation_rules.get("role_category"),
                "role_category_label_ko": escalation_rules.get("role_category_label_ko"),
                "role_group_order": escalation_rules.get("role_group_order"),
                "lifecycle_stage": escalation_rules.get("lifecycle_stage"),
                "when_to_use": escalation_rules.get("when_to_use"),
                "how_to_instruct": escalation_rules.get("how_to_instruct"),
                "instruction_template": escalation_rules.get("instruction_template"),
            }
        )
    return roles


async def list_workspaces(tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_workspaces")
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM chat_workspaces WHERE tenant_id = $1 ORDER BY created_at",
            tenant_uuid,
        )
        result = []
        for r in rows:
            d = _row_to_dict(r)
            # 사용자가 저장한 별칭이 우선이다. 예전에는 project_key 로 유도한 값으로
            # 무조건 덮어써서, 별칭을 바꿔도 조회할 때마다 되돌아갔다.
            saved = (d.get("display_name") or "").strip()
            if saved:
                d["display_name"] = saved
            else:
                pk = d.get("project_key") or ""
                dn = get_display_name(pk) if pk else ""
                d["display_name"] = dn if (pk and dn != pk) else None
            result.append(d)
        return result


async def create_workspace(data: Dict[str, Any], tenant_id: Optional[str] = None) -> Dict[str, Any]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "create_workspace")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO chat_workspaces (tenant_id, name, system_prompt, files, settings, color, icon, project_key)
            VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7, $8)
            RETURNING *
            """,
            tenant_uuid,
            data["name"],
            data.get("system_prompt"),
            json.dumps(data.get("files", [])),
            json.dumps(data.get("settings", {})),
            data.get("color", "#6366F1"),
            data.get("icon", "💬"),
            # [C안 2/4] 표시명 → 프로젝트 정규 키 자동 파생
            normalize_project_label(data.get("project_key") or data["name"]),
        )
        result = _row_to_dict(row)
    # Complete the primary insert before attempting optional design registration.
    result["design_registration"] = "skipped"
    if tenant_uuid:
        try:
            from app.services.design_project_registry import register_design_project
            result["design_registration"] = await register_design_project(
                tenant_uuid, result.get("project_key"), data["name"],
            )
        except Exception:
            logging.getLogger(__name__).warning("Design registration failed", exc_info=True)
            result["design_registration"] = "failed"
    return result


async def update_workspace(workspace_id: str, data: Dict[str, Any], tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "update_workspace")
    async with get_pool().acquire() as conn:
        sets = []
        vals: List[Any] = []
        idx = 1
        # display_name 은 표시용 별칭이다. name 은 [CEO] 통합지시 처럼 프로젝트 키를
        # 담은 식별용 이름이라 바꾸면 project_key 재파생 등 다른 동작이 딸려 온다.
        for field in ("name", "display_name", "system_prompt", "color", "icon"):
            if field in data and data[field] is not None:
                sets.append(f"{field} = ${idx}")
                vals.append(data[field])
                idx += 1
        # [C안 2/4] 이름 변경 시 project_key 재파생 (명시값이 있으면 우선)
        new_project_key = normalize_project_label(data.get("project_key"))
        if not new_project_key and data.get("name"):
            new_project_key = normalize_project_label(data["name"])
        if new_project_key:
            sets.append(f"project_key = ${idx}")
            vals.append(new_project_key)
            idx += 1
        for jfield in ("files", "settings"):
            if jfield in data and data[jfield] is not None:
                sets.append(f"{jfield} = ${idx}::jsonb")
                vals.append(json.dumps(data[jfield]))
                idx += 1
        if not sets:
            row = await conn.fetchrow(
                "SELECT * FROM chat_workspaces WHERE id = $1 AND tenant_id = $2",
                uuid.UUID(workspace_id),
                tenant_uuid,
            )
            return await _guard_artifact_for_display(_row_to_dict(row), str(tenant_uuid)) if row else None
        sets.append(f"updated_at = NOW()")
        vals.append(uuid.UUID(workspace_id))
        where_clause = f"id = ${idx}"
        idx += 1
        vals.append(tenant_uuid)
        where_clause += f" AND tenant_id = ${idx}"
        row = await conn.fetchrow(
            f"UPDATE chat_workspaces SET {', '.join(sets)} WHERE {where_clause} RETURNING *",
            *vals,
        )
        return await _guard_artifact_for_display(_row_to_dict(row), str(tenant_uuid)) if row else None


async def delete_workspace(workspace_id: str, tenant_id: Optional[str] = None) -> bool:
    tenant_uuid = _require_tenant_uuid(tenant_id, "delete_workspace")
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM chat_workspaces WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(workspace_id),
            tenant_uuid,
        )
        return result == "DELETE 1"


# ─── Session CRUD ─────────────────────────────────────────────────────────────

async def get_session(session_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """단일 세션 조회 (ID 기반)."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_session")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM chat_sessions WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(session_id),
            tenant_uuid,
        )
        return _row_to_dict(row) if row else None


async def get_session_detail(session_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """세션 + 최근 실행의 effort 기록. 폴링 경로(get_session)에는 추가 쿼리를 얹지 않는다."""
    result = await get_session(session_id, tenant_id=tenant_id)
    if not result:
        return None
    try:
        from app.services import session_effort

        result["effort"] = await session_effort.get_store().latest_execution_record(session_id)
    except Exception as exc:  # noqa: BLE001 — 강도 표시 실패가 세션 복원을 막으면 안 된다
        logger.debug("session_effort_latest_failed session=%s err=%s", session_id[:8], str(exc)[:120])
    return result


async def get_session_effort(session_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """세션 추론 강도 설정 + 최근 실행 기록. 테넌트 밖 세션은 None."""
    from app.services import session_effort

    session = await get_session(session_id, tenant_id=tenant_id)
    if not session:
        return None
    out = await session_effort.session_view(session_id)
    if out is not None:
        out["model_support"] = await session_effort.model_support(session.get("current_model"))
    return out


async def update_session_effort(
    session_id: str, mode: str, level: Optional[str], tenant_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """이 세션의 effort 설정만 바꾼다. 잘못된 mode/level 은 ValueError."""
    from app.services import session_effort

    tenant_uuid = _require_tenant_uuid(tenant_id, "update_session_effort")
    try:
        out = await session_effort.update_session_setting(
            session_id=session_id, tenant_id=str(tenant_uuid), mode=mode, level=level,
        )
    except session_effort.EffortSettingError as exc:
        raise ValueError(str(exc)) from exc
    if out is None:
        return None
    out["latest_execution"] = (await session_effort.session_view(session_id) or {}).get("latest_execution")
    session = await get_session(session_id, tenant_id=tenant_id)
    out["model_support"] = await session_effort.model_support((session or {}).get("current_model"))
    return out


async def list_sessions(workspace_id: str, limit: int = 50, tag: Optional[str] = None, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_sessions")
    async with get_pool().acquire() as conn:
        if tag:
            rows = await conn.fetch(
                "SELECT * FROM chat_sessions WHERE workspace_id = $1 AND tenant_id = $4 AND $3 = ANY(tags) ORDER BY pinned DESC, updated_at DESC LIMIT $2",
                uuid.UUID(workspace_id),
                limit,
                tag,
                tenant_uuid,
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM chat_sessions WHERE workspace_id = $1 AND tenant_id = $3 ORDER BY pinned DESC, updated_at DESC LIMIT $2",
                uuid.UUID(workspace_id),
                limit,
                tenant_uuid,
            )
        return [_row_to_dict(r) for r in rows]


async def list_session_attention(
    *,
    tenant_id: Optional[str],
    user_id: str,
) -> Dict[str, Any]:
    """사용자별 통합 작업함을 반환한다.

    최초 조회 시점을 기준선으로 저장해 기능 배포 전의 오래된 완료 실행이 한꺼번에
    노출되지 않게 한다. 작업 중 세션은 기준선과 무관하게 항상 보인다.
    """
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_session_attention")
    normalized_user_id = str(user_id or "").strip()
    if not normalized_user_id:
        raise ValueError("user_id_required")

    async with get_pool().acquire() as conn:
        baseline = await conn.fetchval(
            """
            WITH inserted AS (
                INSERT INTO chat_session_attention_users (tenant_id, user_id)
                VALUES ($1, $2)
                ON CONFLICT (tenant_id, user_id) DO NOTHING
                RETURNING started_at
            )
            SELECT started_at FROM inserted
            UNION ALL
            SELECT started_at
            FROM chat_session_attention_users
            WHERE tenant_id = $1 AND user_id = $2
            LIMIT 1
            """,
            tenant_uuid,
            normalized_user_id,
        )
        rows = await conn.fetch(
            """
            SELECT
                s.id AS session_id,
                s.workspace_id,
                w.name AS workspace_name,
                w.icon AS workspace_icon,
                w.project_key,
                s.title,
                s.role_key,
                s.current_model,
                s.message_count,
                s.pinned,
                s.tags,
                CASE
                    WHEN s.current_execution_id IS NOT NULL THEN 'working'
                    ELSE 'completed_unread'
                END AS state,
                COALESCE(s.current_execution_id, latest_completed.id) AS execution_id,
                latest_completed.completed_at,
                s.created_at,
                s.updated_at
            FROM chat_sessions s
            JOIN chat_workspaces w
              ON w.id = s.workspace_id
             AND w.tenant_id = s.tenant_id
            LEFT JOIN LATERAL (
                SELECT te.id, te.completed_at
                FROM chat_turn_executions te
                WHERE te.session_id = s.id
                  AND te.status = 'completed'
                  AND te.completed_at IS NOT NULL
                ORDER BY te.completed_at DESC, te.id DESC
                LIMIT 1
            ) latest_completed ON TRUE
            LEFT JOIN chat_session_attention_acknowledgements ack
              ON ack.tenant_id = s.tenant_id
             AND ack.user_id = $2
             AND ack.session_id = s.id
            WHERE s.tenant_id = $1
              AND (
                    s.current_execution_id IS NOT NULL
                    OR latest_completed.completed_at > COALESCE(ack.acknowledged_completed_at, $3)
              )
            ORDER BY
                (s.current_execution_id IS NOT NULL) DESC,
                COALESCE(latest_completed.completed_at, s.updated_at) DESC
            LIMIT 100
            """,
            tenant_uuid,
            normalized_user_id,
            baseline,
        )
    items = [_row_to_dict(row) for row in rows]
    return {
        "items": items,
        "working_count": sum(item["state"] == "working" for item in items),
        "completed_unread_count": sum(item["state"] == "completed_unread" for item in items),
    }


async def acknowledge_session_attention(
    session_id: str,
    *,
    tenant_id: Optional[str],
    user_id: str,
) -> Optional[Dict[str, Any]]:
    """세션의 최신 완료 실행을 사용자별로 확인 처리한다."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "acknowledge_session_attention")
    normalized_user_id = str(user_id or "").strip()
    if not normalized_user_id:
        raise ValueError("user_id_required")

    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.id AS session_id, te.id AS execution_id, te.completed_at
            FROM chat_sessions s
            LEFT JOIN LATERAL (
                SELECT id, completed_at
                FROM chat_turn_executions
                WHERE session_id = s.id
                  AND status = 'completed'
                  AND completed_at IS NOT NULL
                ORDER BY completed_at DESC, id DESC
                LIMIT 1
            ) te ON TRUE
            WHERE s.id = $1 AND s.tenant_id = $2
            """,
            uuid.UUID(session_id),
            tenant_uuid,
        )
        if not row:
            return None
        acknowledged_at = datetime.now(timezone.utc)
        if row["execution_id"] is not None:
            await conn.execute(
                """
                INSERT INTO chat_session_attention_acknowledgements (
                    tenant_id, user_id, session_id,
                    acknowledged_execution_id, acknowledged_completed_at,
                    acknowledged_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $6)
                ON CONFLICT (tenant_id, user_id, session_id)
                DO UPDATE SET
                    acknowledged_execution_id = EXCLUDED.acknowledged_execution_id,
                    acknowledged_completed_at = EXCLUDED.acknowledged_completed_at,
                    acknowledged_at = EXCLUDED.acknowledged_at,
                    updated_at = EXCLUDED.updated_at
                """,
                tenant_uuid,
                normalized_user_id,
                row["session_id"],
                row["execution_id"],
                row["completed_at"],
                acknowledged_at,
            )
        return {
            "acknowledged": row["execution_id"] is not None,
            "session_id": row["session_id"],
            "execution_id": row["execution_id"],
            "acknowledged_at": acknowledged_at,
        }


async def create_session(
    data: Dict[str, Any],
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "create_session")
    async with get_pool().acquire() as conn:
        ws_id = uuid.UUID(str(data["workspace_id"]))
        workspace_row = await conn.fetchrow(
            """
            SELECT w.tenant_id, w.settings, t.kind AS tenant_kind
              FROM chat_workspaces w
              JOIN tenants t ON t.id = w.tenant_id
             WHERE w.id = $1
               AND w.tenant_id = $2
            """,
            ws_id,
            tenant_uuid,
        )
        if not workspace_row:
            raise ValueError("workspace_not_found_for_tenant")
        workspace_tenant_id = workspace_row["tenant_id"]
        workspace_is_customer = str(workspace_row["tenant_kind"] or "").lower() == "customer"
        title = data.get("title")

        # 버전 관리형 세션명 자동 생성
        if not title or title in ("새 대화", "New Chat", ""):
            title = await _generate_versioned_title(conn, ws_id)

        current_model = data.get("current_model")
        role_key = (data.get("role_key") or "").strip() or None
        if not role_key:
            ws_settings = _row_to_dict(workspace_row).get("settings") if workspace_row else {}
            if isinstance(ws_settings, dict):
                role_key = str(ws_settings.get("default_role_key") or "").strip() or None
        if workspace_is_customer:
            role_key = _CUSTOMER_ROLE
        has_user_id = bool(await conn.fetchval(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'chat_sessions'
              AND column_name = 'user_id'
            LIMIT 1
            """
        ))
        if has_user_id:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_sessions (tenant_id, user_id, workspace_id, title, current_model, role_key)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING *
                """,
                workspace_tenant_id,
                user_id,
                ws_id,
                title,
                current_model,
                role_key,
            )
        else:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_sessions (tenant_id, workspace_id, title, current_model, role_key)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING *
                """,
                workspace_tenant_id,
                ws_id,
                title,
                current_model,
                role_key,
            )
        return _row_to_dict(row)


async def _generate_versioned_title(conn, ws_id: uuid.UUID) -> str:
    """워크스페이스명에서 프로젝트 코드 추출 → 버전 넘버링 세션명 생성.
    예: [KIS] 자동매매 → KIS-001, KIS-002, ...
        [CEO] 통합지시 → CEO-001, CEO-002, ...
    """
    import re as _re
    # 워크스페이스명 조회
    ws_row = await conn.fetchrow(
        "SELECT name FROM chat_workspaces WHERE id = $1", ws_id
    )
    if not ws_row:
        return "새 대화"

    ws_name = ws_row["name"] or ""
    # [PROJECT] 패턴에서 코드 추출
    m = _re.match(r'\[([A-Za-z0-9]+)\]', ws_name)
    project_code = m.group(1).upper() if m else ws_name.strip()[:10]

    # 해당 워크스페이스의 동일 패턴 세션 최대 번호 조회
    prefix = f"{project_code}-"
    pattern = f'^{_re.escape(prefix)}[0-9]+$'
    rows = await conn.fetch(
        "SELECT title FROM chat_sessions WHERE workspace_id = $1 AND title ~ $2",
        ws_id, pattern,
    )
    max_num = 0
    for r in rows:
        try:
            num = int(r["title"][len(prefix):])
            if num > max_num:
                max_num = num
        except (ValueError, IndexError):
            pass
    # 패턴 매칭 안 되는 기존 세션도 카운트 (최소 보장)
    count_row = await conn.fetchrow(
        "SELECT COUNT(*) AS cnt FROM chat_sessions WHERE workspace_id = $1", ws_id
    )
    total = count_row["cnt"] if count_row else 0

    next_num = max(max_num + 1, total + 1)
    return f"{project_code}-{next_num:03d}"


async def update_session(session_id: str, data: Dict[str, Any], tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "update_session")
    async with get_pool().acquire() as conn:
        sets = []
        vals: List[Any] = []
        idx = 1
        for field in ("title", "summary", "current_model", "role_key"):
            if field in data and data[field] is not None:
                sets.append(f"{field} = ${idx}")
                vals.append(str(data[field]).strip() if field == "role_key" else data[field])
                idx += 1
        if "pinned" in data and data["pinned"] is not None:
            sets.append(f"pinned = ${idx}")
            vals.append(data["pinned"])
            idx += 1
        if "tags" in data and data["tags"] is not None:
            sets.append(f"tags = ${idx}")
            vals.append(data["tags"])
            idx += 1
        if not sets:
            row = await conn.fetchrow(
                "SELECT * FROM chat_sessions WHERE id = $1 AND tenant_id = $2",
                uuid.UUID(session_id),
                tenant_uuid,
            )
            return _row_to_dict(row) if row else None
        sets.append("updated_at = clock_timestamp()")
        vals.append(uuid.UUID(session_id))
        where_clause = f"id = ${idx}"
        idx += 1
        vals.append(tenant_uuid)
        where_clause += f" AND tenant_id = ${idx}"
        # A timed-out HTTP request may still reach PostgreSQL. Fence the write
        # against the exact version read by the client, in the UPDATE itself.
        if data.get("expected_updated_at") is not None:
            idx += 1
            vals.append(data["expected_updated_at"])
            where_clause += f" AND updated_at = ${idx}"
        row = await conn.fetchrow(
            f"UPDATE chat_sessions SET {', '.join(sets)} WHERE {where_clause} RETURNING *",
            *vals,
        )
        if row is None and data.get("expected_updated_at") is not None:
            exists = await conn.fetchval(
                "SELECT 1 FROM chat_sessions WHERE id = $1 AND tenant_id = $2",
                uuid.UUID(session_id), tenant_uuid,
            )
            if exists:
                raise ValueError("session_version_conflict")
        return _row_to_dict(row) if row else None


async def delete_session(session_id: str, tenant_id: Optional[str] = None) -> bool:
    tenant_uuid = _require_tenant_uuid(tenant_id, "delete_session")
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM chat_sessions WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(session_id),
            tenant_uuid,
        )
        return result == "DELETE 1"


# ─── Message ──────────────────────────────────────────────────────────────────

async def _session_has_running_execution(conn: asyncpg.Connection, session_id: uuid.UUID) -> bool:
    return bool(
        await conn.fetchval(
            """
            SELECT 1
            FROM chat_sessions s
            JOIN chat_turn_executions te
              ON te.id = COALESCE(
                  s.current_execution_id,
                  (
                      SELECT te_latest.id
                      FROM chat_turn_executions te_latest
                      WHERE te_latest.session_id = s.id
                        AND te_latest.status IN ('running', 'retrying')
                      ORDER BY te_latest.updated_at DESC
                      LIMIT 1
                  )
              )
            WHERE s.id = $1
              AND te.status IN ('running', 'retrying')
            LIMIT 1
            """,
            session_id,
        )
    )


_AUTO_MESSAGE_EXCLUDE_FILTER = (
    " AND intent IS DISTINCT FROM 'pipeline_c'"
    " AND intent IS DISTINCT FROM 'runner_notification'"
    " AND intent IS DISTINCT FROM 'ai_review_warning'"
    " AND intent IS DISTINCT FROM 'system_trigger'"
    " AND intent IS DISTINCT FROM 'auto_reaction'"
    # Runner notices normally start with these markers. Long CEO reports may
    # quote the same strings later in the body and must remain visible.
    " AND NOT (role = 'assistant' AND left(ltrim(COALESCE(content, '')), 240) LIKE '%[Pipeline Runner]%')"
    " AND NOT (role = 'assistant' AND left(ltrim(COALESCE(content, '')), 240) LIKE '%[Runner]%')"
    " AND NOT (role = 'user' AND content LIKE '[시스템]%')"
)


# 러너 진행 메시지. 숨김(is_hidden=true)으로 남겨 메시지 수·목록 미리보기는
# 건드리지 않되, 대화창에는 내려보낸다 — 화면이 연속 구간을 한 줄로 접는다.
#
# 2026-09-17 실측: 최근 7일 러너 메시지 525건(21개 세션)이 숨김률 100% 였고,
# 그래서 러너에 넘긴 턴은 화면이 완전히 조용했다. 세션 9fa305c5 에서 대표님이
# 08:14 에 지시한 뒤 32분 동안 보인 것은 본인 메시지 하나뿐이었다. 그동안
# AI 리뷰 경고(1,209자)·작업 완료 보고(3,888자)·배포 시작이 전부 숨겨졌다.
#
# 본문 문자열이 아니라 intent 로 고른다 — 같은 날 추가지시 회수에서 접두
# 판정 때문에 대표님 지시 7건을 놓쳤다.
#
# `ai_review_warning` 도 넣는다(2026-09-17, 대표님 "넣어"). 첫 적용 뒤 같은
# 세션에서 20분 침묵이 또 났고, 그 20분의 내용물이 정확히 이것이었다 —
# AI 리뷰가 REQUEST_CHANGES 를 두 번 내고 그때마다 고쳐 올리는 중이었다
# (09:01 1,212자 · 09:09 1,231자). 러너 시작·완료만 열고 리뷰 결과를 닫아
# 두면 "무엇 때문에 오래 걸리는가" 가 여전히 안 보인다.
#
# `pipeline_c` 도 넣는다(2026-09-29). 최근 24시간 chat_messages 2,947행을 이 필터로
# 분해하니 pipeline_c 42건이 전부 서버에서 잘렸고 42건 모두 200자 초과(최대 785자)였다.
# 내용물은 "[세션 자동보고] Pipeline Runner: runner-… 상태: running"(609자)과
# "[Pipeline Runner 스톨 감지]"(391자) 같은 러너 진행 그 자체라, 세션 2648cf77 ·
# 3d81c01a · 5090a247 에서 러너가 도는 동안 스톨 감지까지 화면에 없었다.
# 09-17 에 pipeline_runner 를 연 것과 같은 사고가 이 intent 에 남아 있었다.
_RUNNER_PROGRESS_INTENTS = (
    "pipeline_runner",
    "runner_notification",
    "ai_review_warning",
    "pipeline_c",
)

# 숨김 상태여도 본문이 남아 있으면 화면에 내는 assistant intent. 라이브·이력
# 조회가 같은 목록을 본다 — 한쪽에만 있으면 라이브에서 보이던 답이 새로고침 뒤 사라진다.
_SUBSTANTIAL_HIDDEN_ASSISTANT_INTENTS = (
    "runner_response",
    "interrupted_partial",
    "_archived_partial",
)

# 중단 통지 문구. 숨김 상태의 중단 행은 이 문구를 걷어낸 나머지가 비어 있지 않을
# 때만 화면에 낸다 — 통지문만 있는 행을 열면 곧 빈 버블이다.
_INTERRUPT_NOTICE_PHRASES = (
    "⚠️ _응답 생성이 중단되어 여기까지 보존된 내용이 없습니다. 같은 질문으로 다시 요청할 수 있습니다._",
    "_(응답이 중단되어 여기까지 보존되었습니다.)_",
    "_(여기까지 생성한 뒤 중단되었습니다. 이어서 진행하려면 다시 요청해 주세요.)_",
    "⚠️ _전체 LLM 장애 — 잠시 후 다시 시도해주세요._",
    _INTERRUPT_MARKER_SUPERSEDED,
    _INTERRUPT_MARKER_EXHAUSTED,
    _INTERRUPT_MARKER_PROVIDER,
    _INTERRUPT_MARKER_STOPPED,
)


def _has_preserved_body_sql(column: str = "content") -> str:
    """중단 통지 문구를 제거하고 남은 본문이 있는지 판정하는 SQL 조건."""
    stripped = f"COALESCE({column}, '')"
    for phrase in dict.fromkeys(_INTERRUPT_NOTICE_PHRASES):
        literal = phrase.replace("'", "''")
        stripped = f"replace({stripped}, '{literal}', '')"
    return f"length(btrim({stripped}, E' \\n\\r\\t')) > 0"


def _runner_progress_intent_list_sql(alias: str = "") -> str:
    """러너 진행 intent 의 SQL IN 목록. 조회·갱신감지가 같은 것을 본다."""
    prefix = f"{alias}." if alias else ""
    quoted = ", ".join(f"'{i}'" for i in _RUNNER_PROGRESS_INTENTS)
    return f"{prefix}intent IN ({quoted})"


def _runner_progress_allow_sql() -> str:
    return f" OR {_runner_progress_intent_list_sql()}"


def _substantial_hidden_assistant_allow_sql() -> str:
    quoted = ", ".join(f"'{i}'" for i in _SUBSTANTIAL_HIDDEN_ASSISTANT_INTENTS)
    return (
        " OR (role = 'assistant'"
        f"     AND intent IN ({quoted})"
        f"     AND {_has_preserved_body_sql()})"
    )


def _visible_message_filter(is_active: bool, include_streaming: bool) -> str:
    # A completed answer supersedes only partials from the same execution.
    # The archival writer records that final message ID; exclude those rows
    # while retaining superseded partials that have no final answer.
    hidden_filter = (
        "AND intent IS DISTINCT FROM '_deleted_duplicate'"
        " AND (intent IS DISTINCT FROM '_archived_partial'"
        " OR COALESCE(quality_details->>'final_message_id', '') = '')"
    )
    if include_streaming:
        # streaming_placeholder rows are intentionally is_hidden=true for normal
        # history, but live/recovery fetches explicitly request them. Interrupted
        # rows can also be hidden before repair; include substantial assistant
        # text so repair/promotion code can normalize it instead of dropping the
        # bubble from the UI. "Substantial" means a preserved body remains after
        # stripping the interruption notices, not a character-count threshold.
        hidden_filter += (
            " AND (is_hidden = FALSE"
            " OR intent = 'streaming_placeholder'"
            + _substantial_hidden_assistant_allow_sql()
            + _runner_progress_allow_sql()
            + ")"
        )
    else:
        # 이력 조회에서도 같이 내려보낸다. 진행 중일 때만 보이고 나중에 다시
        # 열면 사라지면, 대표님은 "아까 있던 것이 없어졌다" 를 보시게 된다.
        # 러너 진행 메시지뿐 아니라 본문이 남은 숨김 assistant 행도 같이 내려보낸다.
        # streaming_placeholder 허용은 라이브 전용이다(SSE 버블과 중복 렌더 방지).
        hidden_filter += (
            " AND (is_hidden = FALSE"
            + _substantial_hidden_assistant_allow_sql()
            + _runner_progress_allow_sql()
            + ")"
        )
    if is_active and not include_streaming:
        # 활성 스트리밍 중에는 SSE 버블과 DB placeholder 중복 렌더링을 막는다.
        hidden_filter += " AND intent IS DISTINCT FROM 'streaming_placeholder'"
    return hidden_filter


def _message_select_fields(fields: str) -> str:
    _tool_events = (
        "(CASE WHEN tools_called IS NOT NULL AND jsonb_typeof(tools_called) = 'array' "
        "THEN tools_called ELSE '[]'::jsonb END)"
    )
    if fields == "minimal":
        # INVARIANT: fields=minimal is display-only. It never changes DB rows,
        # embeddings, full content, thinking, quality_details, or LLM raw history.
        # tools_called is summarized here but the full JSON is lazy-loaded only
        # for messages that need the tool box.
        return (
            "id, session_id, role, LEFT(content, 200) AS content, "
            "LENGTH(content) AS content_length, "
            "(LENGTH(content) > 200) AS is_truncated, "
            "intent, model_used, quality_score, quality_details, created_at, edited_at, "
            "bookmarked, "
            "(attachments IS NOT NULL AND attachments::text != '[]' AND attachments::text != 'null') AS has_attachments, "
            f"(jsonb_array_length({_tool_events}) > 0) AS has_tools, "
            f"(SELECT COUNT(*)::int FROM jsonb_array_elements({_tool_events}) AS tool_event(value) "
            " WHERE (jsonb_typeof(tool_event.value) = 'object' AND tool_event.value->>'type' = 'tool_use') "
            "    OR jsonb_typeof(tool_event.value) = 'string') AS tool_count, "
            f"COALESCE((SELECT array_agg(name) FROM ("
            f" SELECT DISTINCT NULLIF(CASE "
            "  WHEN jsonb_typeof(tool_event.value) = 'object' THEN tool_event.value->>'tool_name' "
            "  WHEN jsonb_typeof(tool_event.value) = 'string' THEN tool_event.value #>> '{}' "
            "  ELSE '' END, '') AS name "
            f" FROM jsonb_array_elements({_tool_events}) AS tool_event(value)"
            ") tool_name_rows WHERE name IS NOT NULL), ARRAY[]::text[]) AS tool_names, "
            "CASE "
            "WHEN intent = 'streaming_placeholder' OR intent LIKE 'streaming%' THEN 'streaming' "
            "WHEN intent = 'rate_limited' THEN 'rate_limited' "
            "ELSE 'completed' "
            "END AS status"
        )
    if fields == "render":
        # Chat timeline projection: preserve the complete visible message while
        # omitting payloads that are only needed after an explicit detail action.
        # Full tool events remain available from GET /chat/messages/{id}. Keep
        # interruption diagnostics because the chat bubble must explain why a
        # response stopped without requiring another detail fetch.
        return (
            "id, session_id, execution_id, role, content, model_used, intent, "
            "cost, tokens_in, tokens_out, bookmarked, attachments, sources, artifact_id, "
            "created_at, edited_at, "
            # AADS-RENDER-HYDRATION-P1: 화면이 직접 참조하는 소용량 컬럼을 복원한다.
            # branch_id=버블 들여쓰기, reply_to_id=답글 연결,
            # is_hidden/quality_score=표시 판정. thinking_summary와 embedding 등
            # 대용량 컬럼은 명시적 detail 조회에만 포함한다.
            "branch_id, reply_to_id, is_hidden, quality_score, client_env, "
            "CASE "
            "WHEN quality_details IS NULL THEN NULL "
            "WHEN role = 'assistant' AND ("
            "  model_used IN ('interrupted', 'stopped', 'recovered') "
            "  OR intent IN ('interrupted_partial', 'interruption_notice', '_archived_partial') "
            "  OR quality_details ? 'interruption_reason' "
            "  OR quality_details ? 'interruption_reason_group' "
            ") THEN quality_details "
            "WHEN quality_details ?| ARRAY['response_duration_ms','response_duration_sec','duration_ms','duration_sec','completion_gate_missing','completion_contract_adjusted','completion_contract_violations'] "
            "THEN jsonb_strip_nulls(jsonb_build_object("
            "  'response_duration_ms', quality_details->'response_duration_ms', "
            "  'response_duration_sec', quality_details->'response_duration_sec', "
            "  'duration_ms', quality_details->'duration_ms', "
            "  'duration_sec', quality_details->'duration_sec', "
            "  'completion_gate_missing', quality_details->'completion_gate_missing', "
            "  'completion_contract_adjusted', quality_details->'completion_contract_adjusted', "
            "  'completion_contract_violations', quality_details->'completion_contract_violations'"
            ")) "
            "ELSE NULL END AS quality_details, "
            "'[]'::jsonb AS tools_called, "
            f"(jsonb_array_length({_tool_events}) > 0) AS has_tools, "
            f"(SELECT COUNT(*)::int FROM jsonb_array_elements({_tool_events}) AS tool_event(value) "
            " WHERE (jsonb_typeof(tool_event.value) = 'object' AND tool_event.value->>'type' = 'tool_use') "
            "    OR jsonb_typeof(tool_event.value) = 'string') AS tool_count, "
            f"COALESCE((SELECT array_agg(name) FROM ("
            f" SELECT DISTINCT NULLIF(CASE "
            "  WHEN jsonb_typeof(tool_event.value) = 'object' THEN tool_event.value->>'tool_name' "
            "  WHEN jsonb_typeof(tool_event.value) = 'string' THEN tool_event.value #>> '{}' "
            "  ELSE '' END, '') AS name "
            f" FROM jsonb_array_elements({_tool_events}) AS tool_event(value)"
            ") tool_name_rows WHERE name IS NOT NULL), ARRAY[]::text[]) AS tool_names, "
            "CASE "
            "WHEN intent = 'streaming_placeholder' OR intent LIKE 'streaming%' THEN 'streaming' "
            "WHEN intent = 'rate_limited' THEN 'rate_limited' "
            "ELSE 'completed' "
            "END AS status"
        )
    return "*"


def _coerce_quality_details_dict(message: Dict[str, Any]) -> Dict[str, Any]:
    details = message.get("quality_details") or {}
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except Exception:
            details = {}
        if isinstance(details, dict):
            message["quality_details"] = details
    if not isinstance(details, dict):
        details = {}
        message["quality_details"] = details
    return details


def _message_has_response_duration(message: Dict[str, Any]) -> bool:
    details = _coerce_quality_details_dict(message)
    for key in (
        "response_duration_ms",
        "response_duration_sec",
        "duration_ms",
        "duration_sec",
    ):
        if message.get(key) is not None:
            return True
        if details.get(key) is not None:
            if key.endswith("_ms"):
                message.setdefault("response_duration_ms", details.get(key))
                message.setdefault("duration_ms", details.get(key))
            if key.endswith("_sec"):
                message.setdefault("response_duration_sec", details.get(key))
                message.setdefault("duration_sec", details.get(key))
            return True
    return False


async def _hydrate_message_response_durations(
    conn: asyncpg.Connection,
    messages: List[Dict[str, Any]],
    *,
    persist: bool = True,
) -> List[Dict[str, Any]]:
    """Backfill response duration in API payloads from execution ledger.

    Older and interrupted assistant rows may lack quality_details duration even
    though chat_turn_executions has started/completed timestamps.
    """
    execution_ids: List[uuid.UUID] = []
    for message in messages:
        if message.get("role") != "assistant" or _message_has_response_duration(message):
            continue
        execution_id = message.get("execution_id")
        if not execution_id:
            continue
        try:
            execution_ids.append(uuid.UUID(str(execution_id)))
        except Exception:
            continue
    if not execution_ids:
        return messages

    rows = await conn.fetch(
        """
        SELECT id, status, started_at, completed_at, updated_at
        FROM chat_turn_executions
        WHERE id = ANY($1::uuid[])
        """,
        list(dict.fromkeys(execution_ids)),
    )
    execution_map = {str(row["id"]): row for row in rows}
    now = datetime.now(timezone.utc)
    for message in messages:
        execution_id = message.get("execution_id")
        row = execution_map.get(str(execution_id))
        started_at = row["started_at"] if row else None
        if not started_at:
            continue
        status = str(row["status"] or "")
        end_at = row["completed_at"] or row["updated_at"]
        if not end_at and status in ("running", "retrying"):
            end_at = now
        if not end_at:
            continue
        duration_sec = max(0.0, round((end_at - started_at).total_seconds(), 3))
        details = _coerce_quality_details_dict(message)
        details = {
            **details,
            "response_duration_sec": duration_sec,
            "response_duration_ms": int(round(duration_sec * 1000)),
            "duration_sec": duration_sec,
            "duration_ms": int(round(duration_sec * 1000)),
            "response_duration_source": "execution_ledger",
            "response_duration_status": status or None,
        }
        message["quality_details"] = details
        message["response_duration_sec"] = duration_sec
        message["response_duration_ms"] = int(round(duration_sec * 1000))
        message["duration_sec"] = duration_sec
        message["duration_ms"] = int(round(duration_sec * 1000))
        if persist and status not in ("running", "retrying"):
            try:
                await conn.execute(
                    """
                    UPDATE chat_messages
                    SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb
                    WHERE id = $1
                      AND NOT (
                        quality_details ? 'response_duration_ms'
                        OR quality_details ? 'duration_ms'
                        OR quality_details ? 'response_duration_sec'
                        OR quality_details ? 'duration_sec'
                      )
                    """,
                    message.get("id"),
                    json.dumps(details, ensure_ascii=False),
                )
            except Exception as exc:
                logger.warning(
                    "response_duration_backfill_failed message=%s execution=%s error=%s",
                    message.get("id"),
                    execution_id,
                    exc,
                )
    return messages


def _message_list_filter(is_active: bool, include_streaming: bool) -> str:
    return _visible_message_filter(is_active, include_streaming)


def _project_inactive_streaming_placeholders(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Apply the legacy inactive-placeholder display policy without database writes.

    The durable normalization is owned by the fenced repair worker.  GET callers
    still see the same meaningful partial/notice immediately, but merely viewing
    a session can no longer update or delete a row.
    """
    projected: List[Dict[str, Any]] = []
    for original in messages:
        message = dict(original)
        if message.get("intent") == "streaming_placeholder":
            content = str(message.get("content") or "").strip()
            message["intent"] = "interrupted_partial" if content else "interruption_notice"
            message["model_used"] = "interrupted"
            if not content:
                message["content"] = "⚠️ 응답이 중단되었습니다. 다시 시도해 주세요."
        projected.append(message)
    return projected


async def _promote_inactive_streaming_placeholders(
    conn: asyncpg.Connection,
    session_id: str,
    messages: List[Dict[str, Any]],
    log_prefix: str,
) -> List[Dict[str, Any]]:
    """비활성 세션의 orphan placeholder 정리. 조회 전용 경로에서는 호출하지 않는다.
    [2026-06-08] 최종 응답이 아닌 placeholder는 완료 후보가 되지 않도록
    interrupted_partial/interruption_notice로 보존한다."""
    _promote_ids = []
    _empty_ids = []
    _remove_ids = []
    sid = uuid.UUID(session_id)
    for msg in messages:
        if msg.get("intent") == "streaming_placeholder":
            content = (msg.get("content") or "").strip()
            if content:
                _promote_ids.append(msg["id"])
                msg["intent"] = "interrupted_partial"
                msg["model_used"] = "interrupted"
            else:
                # 빈/짧은 placeholder도 안내 메시지로 보존 — 버블 사라짐 방지
                _empty_ids.append(msg["id"])
                msg["intent"] = "interruption_notice"
                msg["model_used"] = "interrupted"
                msg["content"] = "⚠️ 응답이 중단되었습니다. 다시 시도해 주세요."
    if _promote_ids:
        for _pid in _promote_ids:
            try:
                _uid = _pid if isinstance(_pid, uuid.UUID) else uuid.UUID(str(_pid))
                # promote 전 검사 1: 정상 저장된 메시지(model_used가 실제 모델명)가 이미 있는지 확인
                _ph_meta = await conn.fetchrow(
                    "SELECT LEFT(content, 50) AS content_prefix, execution_id, created_at FROM chat_messages WHERE id = $1",
                    _uid,
                )
                _ph_content = (_ph_meta["content_prefix"] if _ph_meta else "") or ""
                _ph_execution_id = _ph_meta["execution_id"] if _ph_meta else None
                _ph_created_at = _ph_meta["created_at"] if _ph_meta else None
                _real_exists = await conn.fetchval(
                    """SELECT count(*) FROM chat_messages
                       WHERE session_id = $1 AND role = 'assistant'
                       AND id != $2
                       AND model_used IS NOT NULL
                       AND model_used NOT IN ('streaming', 'recovered', 'recovered_from_redis', 'stopped', 'interrupted', 'semantic_cache')
                       AND intent IS DISTINCT FROM 'streaming_placeholder'
                       AND (
                         ($3::uuid IS NOT NULL AND execution_id = $3)
                         OR ($3::uuid IS NULL AND created_at >= $4::timestamptz)
                       )""",
                    sid, _uid, _ph_execution_id, _ph_created_at,
                )
                if _real_exists and _real_exists > 0:
                    # 정상 응답이 이미 있음 → placeholder만 삭제 (promote 불필요)
                    await conn.execute("DELETE FROM chat_messages WHERE id = $1", _uid)
                    await conn.execute(
                        "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
                        sid,
                    )
                    # 결과 목록에서도 제거
                    _remove_ids.append(_pid)
                    logger.info(f"{log_prefix}_promote_skipped: real response exists, placeholder deleted session={session_id[:8]}")
                    continue
                # promote 전 검사 2: 동일 내용 recovered 중복 검사
                _dup_cnt = await conn.fetchval(
                    "SELECT count(*) FROM chat_messages WHERE session_id = $1 AND role = 'assistant' "
                    "AND model_used IN ('recovered', 'recovered_from_redis') "
                    "AND LEFT(content, 50) = $2 AND id != $3",
                    sid, _ph_content, _uid,
                )
                if _dup_cnt and _dup_cnt > 0:
                    await conn.execute("DELETE FROM chat_messages WHERE id = $1", _uid)
                    await conn.execute(
                        "UPDATE chat_sessions SET message_count = GREATEST(message_count - 1, 0), updated_at = NOW() WHERE id = $1",
                        sid,
                    )
                    _remove_ids.append(_pid)
                else:
                    await conn.execute(
                        "UPDATE chat_messages SET intent = 'interrupted_partial', model_used = 'interrupted', "
                        "content = regexp_replace(content, E'\\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\\s*$', '') "
                        "WHERE id = $1",
                        _uid,
                    )
            except Exception as _pe:
                logger.warning(f"{log_prefix}_promote_failed: {_pe}")
        logger.info(f"{log_prefix}_auto_promoted session={session_id[:8]} count={len(_promote_ids)}")
    if _empty_ids:
        # 빈 placeholder도 DELETE 대신 명시적 중단 안내로 보존한다.
        for _eid in _empty_ids:
            try:
                _uid = _eid if isinstance(_eid, uuid.UUID) else uuid.UUID(str(_eid))
                await conn.execute(
                    "UPDATE chat_messages SET content = $2, intent = 'interruption_notice', model_used = 'interrupted' WHERE id = $1",
                    _uid, "⚠️ 응답이 중단되었습니다. 다시 시도해 주세요.",
                )
            except Exception as _ee:
                logger.warning(f"{log_prefix}_empty_promote_failed: {_ee}")
        logger.info(f"{log_prefix}_empty_preserved session={session_id[:8]} count={len(_empty_ids)}")
    _remove_set = set(str(x) for x in _remove_ids)
    return [m for m in messages if str(m["id"]) not in _remove_set]


async def _repair_completed_execution_message_flags(
    conn: asyncpg.Connection,
    messages: List[Dict[str, Any]],
    log_prefix: str,
    *,
    persist: bool = True,
) -> List[Dict[str, Any]]:
    """Keep completed execution rows from rendering as interrupted bubbles.

    Recovery and stale-placeholder paths may rewrite the assistant message before
    they can terminalize the execution row. If the execution is already completed,
    the execution ledger is the source of truth and the visible message must not
    remain tagged as interrupted/streaming.
    """
    candidates: list[tuple[uuid.UUID, uuid.UUID]] = []
    for msg in messages:
        if msg.get("role") != "assistant" or not msg.get("execution_id") or not msg.get("id"):
            continue
        intent = str(msg.get("intent") or "")
        model_used = str(msg.get("model_used") or "")
        if (
            intent in ("streaming_placeholder", "interrupted_partial", "interruption_notice", "_archived_partial")
            or model_used in ("streaming", "interrupted", "stopped")
        ):
            try:
                candidates.append((uuid.UUID(str(msg["id"])), uuid.UUID(str(msg["execution_id"]))))
            except Exception:
                continue
    if not candidates:
        return messages

    message_ids = [mid for mid, _ in candidates]
    execution_ids = list({eid for _, eid in candidates})
    rows = await conn.fetch(
        """
        SELECT m.id,
               te.id AS execution_id,
               te.assistant_message_id,
               COALESCE(te.actual_model, te.requested_model, NULLIF(m.model_used, 'streaming')) AS final_model,
               length(COALESCE(m.content, '')) AS content_len,
               m.created_at
        FROM chat_messages m
        JOIN chat_turn_executions te
          ON te.id = m.execution_id
        WHERE m.id = ANY($1::uuid[])
          AND te.id = ANY($2::uuid[])
          AND te.status = 'completed'
          AND te.completed_at IS NOT NULL
          AND (
            m.intent IN ('streaming_placeholder', 'interrupted_partial', 'interruption_notice', '_archived_partial')
            OR m.model_used IN ('streaming', 'interrupted', 'stopped')
          )
        """,
        message_ids,
        execution_ids,
    )
    if not rows:
        return messages

    rows_by_execution: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        rows_by_execution.setdefault(row["execution_id"], []).append(row)

    repair_by_id: dict[uuid.UUID, Any] = {}
    archived_ids: set[str] = set()
    for execution_id, execution_rows in rows_by_execution.items():
        assistant_message_id = execution_rows[0]["assistant_message_id"]
        keeper = None
        if assistant_message_id:
            keeper = next((row for row in execution_rows if row["id"] == assistant_message_id), None)
        if keeper is None:
            keeper = max(
                execution_rows,
                key=lambda row: (
                    int(row["content_len"] or 0),
                    row["created_at"] or datetime.min.replace(tzinfo=timezone.utc),
                ),
            )
        repair_by_id[keeper["id"]] = keeper
        sibling_ids = {
            str(row["id"]) for row in execution_rows if row["id"] != keeper["id"]
        }
        if persist:
            archived = await _archive_interrupted_siblings_for_completed_execution(
                conn,
                execution_id,
                keeper["id"],
                reason=f"{log_prefix}_completed_execution_duplicate",
            )
            if archived:
                archived_ids.update(sibling_ids)
        else:
            archived_ids.update(sibling_ids)

    if persist:
        await conn.execute(
            """
            UPDATE chat_messages m
            SET intent = NULL,
                is_hidden = FALSE,
                model_used = COALESCE(r.final_model, NULLIF(m.model_used, 'interrupted'), m.model_used),
                content = regexp_replace(
                    regexp_replace(
                        m.content,
                        E'\\n\\n_\\((?:응답이 중단되어 여기까지 보존되었습니다|이전 응답은 중단 처리되었습니다\\. 최신 지시를 우선 처리합니다|이전 지시 응답은 여기까지 보존되고, 최신 지시를 이어서 처리합니다)\\.\\)_\\s*$',
                        ''
                    ),
                    E'\\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\\s*$',
                    ''
                ),
                edited_at = NOW()
            FROM (
                SELECT m2.id,
                       COALESCE(te.actual_model, te.requested_model, NULLIF(m2.model_used, 'streaming')) AS final_model
                FROM chat_messages m2
                JOIN chat_turn_executions te
                  ON te.id = m2.execution_id
                WHERE m2.id = ANY($1::uuid[])
                  AND te.status = 'completed'
                  AND te.completed_at IS NOT NULL
            ) r
            WHERE m.id = r.id
            """,
            list(repair_by_id.keys()),
        )

    repaired_ids = {str(mid) for mid in repair_by_id}
    final_models = {str(row["id"]): row["final_model"] for row in rows}
    for msg in messages:
        if str(msg.get("id")) in archived_ids:
            msg["intent"] = "_archived_partial"
            continue
        if str(msg.get("id")) in repaired_ids:
            msg["intent"] = None
            msg["is_hidden"] = False
            msg["model_used"] = final_models.get(str(msg.get("id"))) or msg.get("model_used")
            content = str(msg.get("content") or "")
            content = re.sub(
                r"\n\n_\((?:응답이 중단되어 여기까지 보존되었습니다|이전 응답은 중단 처리되었습니다\. 최신 지시를 우선 처리합니다|이전 지시 응답은 여기까지 보존되고, 최신 지시를 이어서 처리합니다)\.\)_\s*$",
                "",
                content,
            )
            content = re.sub(r"\n*⏳ _(?:생성 중|AI가 응답을 생성 중).*?_\s*$", "", content)
            msg["content"] = content
    (logger.warning if persist else logger.debug)(
        "%s_repaired_completed_execution_flags count=%d archived=%d",
        log_prefix,
        len(repaired_ids),
        len(archived_ids),
    )
    return [msg for msg in messages if str(msg.get("id")) not in archived_ids]


async def list_messages(
    session_id: str,
    limit: int = 50,
    offset: int = 0,
    sort: str = "asc",
    include_streaming: bool = False,
    fields: str = "full",
    read_only: bool = False,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_messages")
    async with get_pool().acquire() as conn:
        order = "DESC" if sort == "desc" else "ASC"
        # 활성 여부 판별. 기본은 SSE 중복 방지를 위해 placeholder를 숨기되,
        # 재진입/복구 화면은 include_streaming=true로 DB의 진행 버블을 받을 수 있다.
        _sid = uuid.UUID(session_id)
        _is_active = (
            session_id in _streaming_state and not _streaming_state[session_id].get("completed", False)
        ) or await _session_has_running_execution(conn, _sid)
        _intent_filter = _message_list_filter(_is_active, include_streaming)
        _select_fields = _message_select_fields(fields)
        rows = await conn.fetch(
            f"SELECT {_select_fields} FROM chat_messages WHERE session_id = $1 AND tenant_id = $4 {_intent_filter} ORDER BY created_at {order} LIMIT $2 OFFSET $3",
            _sid,
            limit,
            offset,
            tenant_uuid,
        )
        results = [_row_to_dict(r) for r in rows]
        results = await _hydrate_message_response_durations(
            conn, results, persist=not read_only
        )
        if fields == "minimal":
            return results
        if fields != "render":
            results = [_apply_tool_summary(result) for result in results]
        results = await _repair_completed_execution_message_flags(
            conn, results, "list_messages", persist=not read_only,
        )
        # 비활성 세션의 streaming_placeholder → 내용 있으면 recovered 전환, 없으면 제외
        if not _is_active and not read_only:
            results = await _promote_inactive_streaming_placeholders(
                conn, session_id, results, "list_messages",
            )
            results = await _repair_completed_execution_message_flags(
                conn, results, "list_messages_after_promote",
            )
        elif not _is_active and read_only:
            results = _project_inactive_streaming_placeholders(results)
        return _dedupe_recovery_like_messages(results)


async def list_messages_cursor(
    session_id: str,
    limit: int = 50,
    cursor: Optional[str] = None,
    include_streaming: bool = False,
    fields: str = "full",
    read_only: bool = False,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Cursor 기반 메시지 조회 — 최근 N건 또는 cursor 이전 N건 (항상 ASC 반환)."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_messages_cursor")
    async with get_pool().acquire() as conn:
        sid = uuid.UUID(session_id)
        fetch_limit = limit + 1  # has_more 판별용 1건 추가
        # 활성 여부 판별. 기본은 SSE 중복 방지를 위해 placeholder를 숨기되,
        # 재진입/복구 화면은 include_streaming=true로 DB의 진행 버블을 받을 수 있다.
        _is_active = (
            session_id in _streaming_state and not _streaming_state[session_id].get("completed", False)
        ) or await _session_has_running_execution(conn, sid)
        _extra_filter = _visible_message_filter(_is_active, include_streaming)
        _select_fields = _message_select_fields(fields)
        if cursor:
            from datetime import datetime as _dt
            cursor_dt = _dt.fromisoformat(cursor)
            rows = await conn.fetch(
                "SELECT * FROM ("
                f"  SELECT {_select_fields} FROM chat_messages"
                "  WHERE session_id = $1 AND tenant_id = $4"
                f"    {_extra_filter}"
                "    AND created_at < $2"
                "  ORDER BY created_at DESC LIMIT $3"
                ") sub ORDER BY created_at ASC",
                sid, cursor_dt, fetch_limit, tenant_uuid,
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM ("
                f"  SELECT {_select_fields} FROM chat_messages"
                "  WHERE session_id = $1 AND tenant_id = $3"
                f"    {_extra_filter}"
                "  ORDER BY created_at DESC LIMIT $2"
                ") sub ORDER BY created_at ASC",
                sid, fetch_limit, tenant_uuid,
            )
        messages = [_row_to_dict(r) for r in rows]
        messages = await _hydrate_message_response_durations(
            conn, messages, persist=not read_only
        )
        has_more = len(messages) > limit  # has_more는 필터링 전 원본 건수로 판별
        if has_more:
            messages = messages[1:]  # 가장 오래된 1건(초과분) 제거 — dedup 전에 수행
        if fields != "minimal":
            if fields != "render":
                messages = [_apply_tool_summary(message) for message in messages]
            messages = await _repair_completed_execution_message_flags(
                conn, messages, "list_messages_cursor", persist=not read_only,
            )
            # 비활성 세션의 streaming_placeholder → 내용 있으면 recovered 전환, 없으면 제외
            if not _is_active and not read_only:
                messages = await _promote_inactive_streaming_placeholders(
                    conn, session_id, messages, "list_messages_cursor",
                )
                messages = await _repair_completed_execution_message_flags(
                    conn, messages, "list_messages_cursor_after_promote",
                )
            elif not _is_active and read_only:
                messages = _project_inactive_streaming_placeholders(messages)
            messages = _dedupe_recovery_like_messages(messages)
        next_cursor = messages[0]["created_at"].isoformat() if has_more and messages else None
        return {
            "messages": messages,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }


async def get_interruption_report(
    *,
    session_id: Optional[str] = None,
    hours: int = 24,
    limit: int = 30,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return structured chat interruption diagnostics for admin/chat inspection."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_interruption_report")
    hours = max(1, min(int(hours or 24), 720))
    limit = max(1, min(int(limit or 30), 100))
    session_uuid = uuid.UUID(str(session_id)) if session_id else None
    async with get_pool().acquire() as conn:
        summary_rows = await conn.fetch(
            """
            SELECT
                te.status,
                COALESCE(
                    NULLIF(NULLIF(te.interruption_diagnostics->>'category', 'unknown'), ''),
                    NULLIF(te.interrupt_category, ''),
                    'none'
                ) AS category,
                COALESCE(NULLIF(te.actual_model, ''), NULLIF(te.requested_model, ''), 'unknown') AS model,
                COUNT(*)::int AS count,
                AVG(EXTRACT(EPOCH FROM (COALESCE(te.completed_at, te.updated_at) - te.started_at)))::float AS avg_duration_sec,
                MAX(te.updated_at) AS last_seen_at
            FROM chat_turn_executions te
            JOIN chat_sessions s ON s.id = te.session_id
            WHERE s.tenant_id = $1
              AND te.started_at > NOW() - ($2::int * INTERVAL '1 hour')
              AND ($3::uuid IS NULL OR te.session_id = $3)
              AND (
                    te.status IN ('interrupted', 'retrying', 'running')
                    OR COALESCE(te.error_message, '') <> ''
                    OR COALESCE(te.interruption_diagnostics, '{}'::jsonb) <> '{}'::jsonb
                  )
            GROUP BY te.status, category, model
            ORDER BY count DESC, last_seen_at DESC
            LIMIT 100
            """,
            tenant_uuid,
            hours,
            session_uuid,
        )
        recent_rows = await conn.fetch(
            """
            SELECT
                te.id::text AS execution_id,
                te.session_id::text AS session_id,
                te.user_message_id::text AS user_message_id,
                te.assistant_message_id::text AS assistant_message_id,
                te.status,
                te.requested_model,
                te.actual_model,
                te.retry_count,
                COALESCE(
                    NULLIF(NULLIF(te.interruption_diagnostics->>'category', 'unknown'), ''),
                    NULLIF(te.interrupt_category, ''),
                    'none'
                ) AS category,
                CASE
                    WHEN COALESCE(te.interruption_diagnostics, '{}'::jsonb) <> '{}'::jsonb
                        THEN te.interruption_diagnostics
                    ELSE jsonb_strip_nulls(jsonb_build_object(
                        'schema_version', 1,
                        'status', te.status,
                        'category', COALESCE(NULLIF(te.interrupt_category, ''), te.status, 'unknown'),
                        'reason', NULLIF(LEFT(COALESCE(te.error_message, ''), 500), ''),
                        'age_seconds', EXTRACT(EPOCH FROM (NOW() - te.started_at))::int,
                        'idle_seconds', EXTRACT(EPOCH FROM (NOW() - te.updated_at))::int,
                        'retry_count', te.retry_count,
                        'computed_at', NOW()
                    ))
                END AS diagnostics,
                LEFT(COALESCE(te.error_message, ''), 500) AS error_message,
                LEFT(COALESCE(um.content, ''), 260) AS user_excerpt,
                LEFT(COALESCE(am.content, ''), 260) AS assistant_excerpt,
                EXTRACT(EPOCH FROM (COALESCE(te.completed_at, te.updated_at) - te.started_at))::float AS duration_sec,
                te.started_at,
                te.completed_at,
                te.updated_at
            FROM chat_turn_executions te
            JOIN chat_sessions s ON s.id = te.session_id
            LEFT JOIN chat_messages um ON um.id = te.user_message_id
            LEFT JOIN chat_messages am ON am.id = te.assistant_message_id
            WHERE s.tenant_id = $1
              AND te.started_at > NOW() - ($2::int * INTERVAL '1 hour')
              AND ($3::uuid IS NULL OR te.session_id = $3)
              AND (
                    te.status IN ('interrupted', 'retrying', 'running')
                    OR COALESCE(te.error_message, '') <> ''
                    OR COALESCE(te.interruption_diagnostics, '{}'::jsonb) <> '{}'::jsonb
                  )
            ORDER BY
                CASE
                    WHEN te.status IN ('interrupted', 'retrying', 'running') THEN 0
                    ELSE 1
                END,
                te.updated_at DESC
            LIMIT $4
            """,
            tenant_uuid,
            hours,
            session_uuid,
            limit,
        )
        llm_error_rows = await conn.fetch(
            """
            SELECT
                model,
                COALESCE(NULLIF(error_code, ''), 'unknown') AS error_code,
                COUNT(*)::int AS count,
                MAX(created_at) AS last_seen_at
            FROM bg_llm_usage_log
            WHERE tenant_id = $1
              AND created_at > NOW() - ($2::int * INTERVAL '1 hour')
              AND success = FALSE
            GROUP BY model, error_code
            ORDER BY count DESC, last_seen_at DESC
            LIMIT 30
            """,
            tenant_uuid,
            hours,
        )
    return {
        "window_hours": hours,
        "session_id": str(session_uuid) if session_uuid else None,
        "summary": [_row_to_dict(row) for row in summary_rows],
        "recent": [_row_to_dict(row) for row in recent_rows],
        "llm_errors": [_row_to_dict(row) for row in llm_error_rows],
    }


async def get_message(message_id: str, fields: str = "full", tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """단일 메시지 조회. minimal 목록에서 도구/본문 상세 hydrate 시 사용한다."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_message")
    async with get_pool().acquire() as conn:
        _select_fields = _message_select_fields(fields)
        row = await conn.fetchrow(
            f"""
            SELECT {_select_fields}
            FROM chat_messages
            WHERE id = $1
              AND tenant_id = $2
              AND intent IS DISTINCT FROM '_deleted_duplicate'
            LIMIT 1
            """,
            uuid.UUID(message_id),
            tenant_uuid,
        )
        if not row:
            return None
        result = _row_to_dict(row)
        result = (
            await _hydrate_message_response_durations(conn, [result], persist=False)
        )[0]
        if fields not in ("minimal", "render"):
            result = _apply_tool_summary(result)
        return result


def _is_html_edit_intent(content: str) -> bool:
    """HTML 미리보기 수정 요청으로 볼 수 있는지 보수적으로 판단."""
    if not content:
        return False
    lowered = content.lower()
    return any(keyword in lowered for keyword in _HTML_EDIT_KEYWORDS)


def _truncate_html_context(content: str) -> str:
    """토큰 폭주 방지를 위해 HTML 컨텍스트를 축약."""
    if len(content) <= _HTML_CONTEXT_MAX_LEN:
        return content
    head = content[:_HTML_CONTEXT_HEAD_LEN]
    tail = content[-_HTML_CONTEXT_TAIL_LEN:]
    return f"{head}\n...(중략)...\n{tail}"


async def _get_last_html_artifact(session_id: str) -> Optional[Dict[str, Any]]:
    """세션의 가장 최근 html_preview 아티팩트 1건 조회."""
    sid = uuid.UUID(session_id)
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                a.id,
                a.title,
                a.content,
                a.created_at,
                COALESCE(
                    (
                        SELECT m.id
                        FROM chat_messages m
                        WHERE m.artifact_id = a.id
                        ORDER BY m.created_at DESC
                        LIMIT 1
                    ),
                    (
                        SELECT m.id
                        FROM chat_messages m
                        WHERE m.session_id = a.session_id
                          AND m.role = 'assistant'
                          AND m.created_at <= a.created_at
                        ORDER BY m.created_at DESC
                        LIMIT 1
                    )
                ) AS message_id
            FROM chat_artifacts a
            WHERE a.session_id = $1
              AND a.type = 'html_preview'
            ORDER BY a.created_at DESC
            LIMIT 1
            """,
            sid,
        )
    if not row:
        return None
    return {
        "id": row["id"],
        "title": row["title"] or "HTML 미리보기",
        "content": row["content"] or "",
        "message_id": row["message_id"],
        "created_at": row["created_at"],
    }


def _build_html_edit_prompt_context(
    user_content: str,
    artifact: Optional[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """HTML 수정 요청 컨텍스트를 system prompt에 주입할지 계산."""
    edit_intent = _is_html_edit_intent(user_content)
    if not artifact:
        return {
            "edit_intent": edit_intent,
            "html_context_used": False,
            "parent_artifact_id": None,
            "system_block": "",
        }

    current_time = now or datetime.now(timezone.utc)
    created_at = artifact.get("created_at")
    is_recent = bool(created_at and current_time - created_at <= _HTML_CONTEXT_MAX_AGE)
    if not (edit_intent and is_recent):
        return {
            "edit_intent": edit_intent,
            "html_context_used": False,
            "parent_artifact_id": artifact.get("id"),
            "system_block": "",
        }

    html_content = _truncate_html_context(artifact.get("content") or "")
    title = artifact.get("title") or "HTML 미리보기"
    created_text = created_at.isoformat() if created_at else ""
    system_block = (
        f"\n\n[현재 작업 중인 HTML 아티팩트 — 제목: {title}, 생성: {created_text}]\n"
        f"```html\n{html_content}\n```\n"
        "사용자가 수정을 요청한 경우, 위 HTML을 기준으로 수정된 전체 HTML을 "
        "```html 블록으로 다시 출력하세요. 변경하지 않는 부분도 포함한 완전한 HTML이어야 합니다."
    )
    return {
        "edit_intent": True,
        "html_context_used": True,
        "parent_artifact_id": artifact.get("id"),
        "system_block": system_block,
    }


async def get_html_edit_context_state(session_id: str, user_content: str) -> Dict[str, Any]:
    """라우터와 서비스에서 공유하는 HTML 수정 컨텍스트 계산."""
    artifact = await _get_last_html_artifact(session_id)
    state = _build_html_edit_prompt_context(user_content, artifact)
    if artifact:
        state["artifact"] = artifact
    return state


async def _extract_artifacts(session_id: uuid.UUID, content: str, workspace_id: uuid.UUID = None) -> None:
    """AI 응답에서 아티팩트 자동 추출 → chat_artifacts 저장.
    감지 유형: 코드, 보고서, 기획서, 계획서, 분석, 지시서, 체크리스트, 테이블, 이미지, 차트, 파일
    """
    if not content or len(content) < 100:
        return

    import re as _re

    artifacts = []
    extraction_ctx = _artifact_extraction_context.get() or {}

    # 1) 코드 블록 추출 (```language ... ```)
    code_blocks = _re.findall(
        r'```(\w+)\n(.*?)```', content, _re.DOTALL
    )
    for lang, code in code_blocks:
        if lang.lower() in ('diff', 'text', 'log', 'output', 'bash', 'sh', 'shell',
                              'json', 'xml', 'yaml', 'toml', 'ini', 'conf', 'env'):
            continue
        if len(code.strip()) < 200:
            continue
        # JSON 형태 코드 블록 제외 (언어 태그 무관)
        stripped = code.strip()
        if stripped.startswith('{') and stripped.endswith('}'):
            continue
        if stripped.startswith('[') and stripped.endswith(']'):
            continue
            continue
        title = f"{lang} 코드"
        first_line = code.strip().split('\n')[0]
        if 'def ' in first_line:
            title = first_line.strip()[:80]
        elif 'class ' in first_line:
            title = first_line.strip()[:80]
        artifacts.append(("code", title, code.strip(), {"language": lang}))

    # HTML Preview 전용 추출 — ```html 블록을 html_preview 타입으로 저장
    html_blocks = [(lang, code) for lang, code in code_blocks if lang.lower() in ('html', 'htm')]
    for lang, html_code in html_blocks:
        if len(html_code.strip()) < 50:  # 너무 짧은 HTML 스니펫은 제외
            continue
        # 제목 추출: <title> 태그 또는 첫 번째 <h1>
        title = "HTML 미리보기"
        title_match = _re.search(r'<title>(.*?)</title>', html_code, _re.IGNORECASE | _re.DOTALL)
        if title_match:
            title = title_match.group(1)[:100]
        else:
            h1_match = _re.search(r'<h1[^>]*>(.*?)</h1>', html_code, _re.IGNORECASE | _re.DOTALL)
            if h1_match:
                title = _re.sub(r'<[^>]+>', '', h1_match.group(1)).strip()[:100]
        html_metadata = {"language": "html"}
        if extraction_ctx.get("edit_intent"):
            html_metadata["edit_intent"] = True
            if extraction_ctx.get("parent_artifact_id"):
                html_metadata["parent_artifact_id"] = str(extraction_ctx["parent_artifact_id"])
        artifacts.append(("html_preview", title, html_code.strip(), html_metadata))

    # 2) 보고서/기획서/분석 추출 (# 또는 이모지 제목으로 시작하는 구조화된 문서)
    # 2a) 마크다운 헤더 (# / ##) 시작
    report_match = _re.search(
        r'(^#{1,2}\s+.+?\n(?:.*?\n){10,})', content, _re.MULTILINE
    )
    if report_match and len(report_match.group(1)) > 300:
        report_text = report_match.group(1)
        title_match = _re.search(r'^#{1,2}\s+(.+)', report_text)
        title = title_match.group(1)[:100] if title_match else "보고서"
        artifacts.append(("report", title, report_text, {}))

    # 2b) 이모지 제목 시작 (📋 📊 🔬 📄 🎯 💡 🚀 ✅ 등)
    if not report_match or (report_match and len(report_match.group(1)) <= 300):
        emoji_report = _re.search(
            r'(^[\U0001F300-\U0001FAFFa-zA-Z가-힣]?[📋📊🔬📄🎯💡🚀✅⚠️🛠️📌🔍📈📉🗂️🧬🏗️].+?\n(?:.*?\n){8,})',
            content, _re.MULTILINE
        )
        if emoji_report and len(emoji_report.group(1)) > 300:
            report_text = emoji_report.group(1)
            first_line = report_text.split('\n')[0].strip()
            artifacts.append(("report", first_line[:100], report_text, {}))

    # 3) 기획서/계획서/제안서 감지 (키워드 기반)
    _plan_keywords = [
        '기획서', '계획서', '제안서', '설계서', '명세서', '가이드',
        '로드맵', 'PRD', '스펙', '아키텍처', '수정 방안', '수정 계획',
        '구현 계획', '개선 방안', '마이그레이션', '체크리스트',
    ]
    for kw in _plan_keywords:
        if kw.lower() in content.lower():
            # 키워드 포함 섹션 추출 (해당 키워드가 있는 줄부터 다음 빈줄 2개 또는 끝까지)
            kw_match = _re.search(
                rf'(^.*{_re.escape(kw)}.*\n(?:.*\n){{5,}})',
                content, _re.MULTILINE | _re.IGNORECASE
            )
            if kw_match and len(kw_match.group(1)) > 400:
                plan_text = kw_match.group(1)
                first_line = plan_text.split('\n')[0].strip()
                # 중복 방지: 이미 report로 잡힌 내용과 80% 이상 겹치면 스킵
                is_dup = any(
                    a[0] == "report" and len(set(a[2][:200]) & set(plan_text[:200])) > 160
                    for a in artifacts
                )
                if not is_dup:
                    artifacts.append(("report", first_line[:100] or kw, plan_text, {"subtype": "plan"}))
                break  # 첫 번째 매칭만

    # 4) 지시서 (>>>DIRECTIVE_START 블록)
    directive_match = _re.search(
        r'(>>>DIRECTIVE_START.*?>>>DIRECTIVE_END)', content, _re.DOTALL
    )
    if directive_match:
        directive_text = directive_match.group(1)
        title_m = _re.search(r'TITLE:\s*(.+)', directive_text)
        title = title_m.group(1).strip()[:100] if title_m else "지시서"
        artifacts.append(("report", f"📋 지시서: {title}", directive_text, {"subtype": "directive"}))

    # 5) 테이블 추출 (마크다운 테이블)
    table_blocks = _re.findall(
        r'(\|.+\|(?:\n\|[-:| ]+\|)?\n(?:\|.+\|\n?){3,})', content
    )
    for table in table_blocks:
        if len(table) > 200:
            header = table.split('\n')[0].strip()
            title = f"테이블: {header[:60]}"
            artifacts.append(("table", title, table, {}))

    # 6) 번호 목록 구조 문서 (1. 2. 3. ... 5개 이상 + 500자 이상)
    numbered_items = _re.findall(r'^(?:\d+[\.\)]\s+.+)', content, _re.MULTILINE)
    if len(numbered_items) >= 5:
        # 번호 목록 전체 영역 추출
        num_match = _re.search(
            r'((?:^.*\n)?(?:^\d+[\.\)]\s+.+\n(?:(?!\d+[\.\)]).+\n)*){5,})',
            content, _re.MULTILINE
        )
        if num_match and len(num_match.group(0)) > 500:
            num_text = num_match.group(0)
            # 이미 다른 타입으로 잡혔는지 중복 체크
            is_dup = any(
                len(set(a[2][:200]) & set(num_text[:200])) > 160
                for a in artifacts
            )
            if not is_dup:
                first_line = num_text.strip().split('\n')[0].strip()
                artifacts.append(("report", first_line[:100] or "구조화 문서", num_text, {"subtype": "numbered_list"}))

    # 7) 이미지 URL 감지 (generate_image 결과 등)
    img_pattern = _re.findall(r'!\[([^\]]*)\]\((https?://[^\)]+\.(?:png|jpg|jpeg|gif|webp|svg)[^\)]*)\)', content)
    for alt_text, img_url in img_pattern:
        if not any(a[2] == img_url for a in artifacts):
            artifacts.append(("image", alt_text or "이미지", img_url, {"url": img_url}))

    # 8) Mermaid 다이어그램 감지
    mermaid_match = _re.findall(r'```mermaid\s*\n(.*?)```', content, _re.DOTALL)
    for diagram in mermaid_match:
        if len(diagram.strip()) > 30:
            artifacts.append(("chart", "Mermaid 다이어그램", diagram.strip(), {"subtype": "mermaid"}))

    # 9) 파일 링크 감지 (다운로드 링크)
    file_pattern = _re.findall(r'\[([^\]]+)\]\((https?://[^\)]+\.(?:pdf|xlsx|csv|docx|zip|tar\.gz)[^\)]*)\)', content)
    for fname, furl in file_pattern:
        artifacts.append(("file", fname, furl, {"url": furl, "filename": fname}))

    # 10) 전체 응답 저장 (full_response) — 300자 이상 구조화된 응답
    if len(content) >= 300:
        _fr_title = "대화응답"
        _h2 = _re.search(r'^#{1,2}\s+(.+)', content, _re.MULTILINE)
        if _h2:
            _fr_title = _h2.group(1).strip()[:100]
        else:
            _first = content.strip().split('\n')[0].strip()
            _first = _re.sub(r'^[#*>\-\s]+', '', _first)
            if _first:
                _fr_title = _first[:100]
        artifacts.append(("full_response", _fr_title, content, {"char_count": len(content)}))

    if not artifacts:
        return

    # workspace_id 조회 (None이면 세션에서 역추적)
    if workspace_id is None:
        try:
            async with get_pool().acquire() as _wconn:
                workspace_id = await _wconn.fetchval(
                    "SELECT workspace_id FROM chat_sessions WHERE id = $1", session_id
                )
        except Exception:
            pass

    # 최대 7개 저장 (full_response 포함 확장)
    import json as _json
    async with get_pool().acquire() as conn:
        for art_type, title, art_content, metadata in artifacts[:7]:
            # 중복 방지: 같은 session_id + type + title 조합이 이미 존재하면 스킵
            # html_preview + edit_intent=True 는 수정본이므로 중복 체크 제외 (항상 새로 저장)
            is_html_edit = art_type == "html_preview" and metadata.get("edit_intent")
            if not is_html_edit:
                existing = await conn.fetchval(
                    "SELECT 1 FROM chat_artifacts WHERE session_id = $1 AND type = $2 AND title = $3 LIMIT 1",
                    session_id, art_type, title[:200],
                )
                if existing:
                    continue
            await conn.execute(
                """
                INSERT INTO chat_artifacts (session_id, workspace_id, type, title, content, metadata)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                """,
                session_id, workspace_id, art_type, title[:200], art_content[:50000],
                _json.dumps(metadata, ensure_ascii=False),
            )
    logger.info(f"artifacts_extracted: session={str(session_id)[:8]} count={min(len(artifacts), 5)}")


async def _save_message(
    conn: asyncpg.Connection,
    session_id: uuid.UUID,
    role: str,
    content: str,
    execution_id: Optional[uuid.UUID] = None,
    model_used: Optional[str] = None,
    intent: Optional[str] = None,
    cost: Decimal = Decimal("0"),
    tokens_in: int = 0,
    tokens_out: int = 0,
    attachments: Optional[List[Any]] = None,
    sources: Optional[List[Any]] = None,
    tools_called: Optional[List[str]] = None,
    thinking_summary: Optional[str] = None,
    reply_to_id: Optional[uuid.UUID] = None,
    idempotency_key: Optional[str] = None,
    client_env: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    # Strip raw XML tool-call / tool-response / fabricated-result blocks from assistant messages
    # 닫힌 태그 + 닫히지 않은 태그(이후 전부) 모두 제거
    if role == "assistant" and content:
        for tag in ("function_calls", "function_response", "function_results", "tool_results", "tool_call", "tool_response"):
            content = re.sub(rf'<{tag}>.*?</{tag}>', '', content, flags=re.DOTALL)
            content = re.sub(rf'<{tag}>.*', '', content, flags=re.DOTALL)  # 닫히지 않은 태그
        content = re.sub(r'<invoke\s+name=[^>]*>.*?</invoke>', '', content, flags=re.DOTALL)
        content = re.sub(r'<invoke\s+name=[^>]*>.*', '', content, flags=re.DOTALL)  # 닫히지 않은 invoke
        # streaming_placeholder 텍스트 잔류 방지
        content = re.sub(r'\n\n⏳ _.*?_', '', content, flags=re.DOTALL)
        content = re.sub(r'^⏳ _[^\n]*_\s*', '', content)
        content = content.strip()

    # P2-2: ContextVar에서 branch_id 가져오기 (분기 모드)
    _branch_id_str = _current_branch_id.get(None)
    _branch_uuid = uuid.UUID(_branch_id_str) if _branch_id_str else None
    _execution_uuid = execution_id
    if _execution_uuid is None and role == "assistant":
        _execution_id_str = _current_execution_id.get(None)
        _execution_uuid = uuid.UUID(_execution_id_str) if _execution_id_str else None
    normalized_tools_called = normalize_tool_events(tools_called)

    # AADS-CRITICAL-FIX #2: INSERT + UPDATE를 트랜잭션으로 감싸 message_count 정합성 보장
    # Stage 3: idempotency_key가 있으면 ON CONFLICT DO NOTHING으로 중복 방지
    async with conn.transaction():
        if idempotency_key:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_messages
                    (session_id, execution_id, role, content, model_used, intent, cost, tokens_in, tokens_out,
                     attachments, sources, tools_called, thinking_summary, reply_to_id, branch_id, idempotency_key)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb, $12::jsonb, $13, $14, $15, $16)
                ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                RETURNING *
                """,
                session_id, _execution_uuid, role, content, model_used, intent, cost, tokens_in, tokens_out,
                json.dumps(attachments or []), json.dumps(sources or []), json.dumps(normalized_tools_called),
                thinking_summary, reply_to_id, _branch_uuid, idempotency_key,
            )
            if row is None:
                logger.info(f"idempotency_dedup session={str(session_id)[:8]} key={idempotency_key[:8]}")
                return None  # 중복 — 저장 스킵
        else:
            row = await conn.fetchrow(
                """
                INSERT INTO chat_messages
                    (session_id, execution_id, role, content, model_used, intent, cost, tokens_in, tokens_out,
                     attachments, sources, tools_called, thinking_summary, reply_to_id, branch_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb, $12::jsonb, $13, $14, $15)
                RETURNING *
                """,
                session_id, _execution_uuid, role, content, model_used, intent, cost, tokens_in, tokens_out,
                json.dumps(attachments or []), json.dumps(sources or []), json.dumps(normalized_tools_called),
                thinking_summary, reply_to_id, _branch_uuid,
            )
        # 접속 환경은 사용자 메시지에만, 값이 있을 때만 쓴다(없으면 NULL 유지·기존 INSERT 불변).
        _client_env_json = client_env_json(client_env) if role == "user" else None
        if _client_env_json is not None:
            await conn.execute(
                "UPDATE chat_messages SET client_env = $2::jsonb WHERE id = $1",
                row["id"], _client_env_json,
            )
        # Update session message count (atomic with INSERT)
        await conn.execute(
            "UPDATE chat_sessions SET message_count = message_count + 1, updated_at = NOW() WHERE id = $1",
            session_id,
        )
    result = _row_to_dict(row)
    if _client_env_json is not None:
        result["client_env"] = json.loads(_client_env_json)
    # 비동기 임베딩 생성 (실패해도 메시지 저장에 영향 없음)
    try:
        from app.services.chat_embedding_service import schedule_message_embedding
        schedule_message_embedding(get_pool(), result["id"], content)
    except Exception:
        pass  # 임베딩 실패는 무시
    return result


async def _save_and_update_session(
    sid: uuid.UUID,
    content: str,
    *,
    session_id_str: str = "",
    execution_id: Optional[uuid.UUID] = None,
    raw_messages: Optional[List[Dict[str, Any]]] = None,
    model_used: str = "",
    actual_model: Optional[str] = None,
    requested_model: Optional[str] = None,
    intent: str = "",
    cost: Decimal = Decimal("0"),
    tokens_in: int = 0,
    tokens_out: int = 0,
    sources: Optional[list] = None,
    tools_called: Optional[list] = None,
    thinking_summary: Optional[str] = None,
    response_duration_sec: Optional[float] = None,
    auto_save_check: bool = False,
    parent_artifact_id: Optional[uuid.UUID] = None,
    edit_intent: bool = False,
    notify_user_id: Optional[str] = None,
    fallback_info: Optional[dict | list] = None,
    expected_owner_epoch: Optional[int] = None,
) -> None:
    """#19: Phase C — 별도 커넥션으로 응답 저장 + 세션 비용 업데이트.
    BUG-FIX: placeholder가 있으면 UPDATE로 전환 (DELETE+INSERT gap 제거).
    """
    normalized_tools_called = normalize_tool_events(tools_called)
    _execution_uuid = execution_id
    if _execution_uuid is None:
        _execution_id_str = _current_execution_id.get(None)
        _execution_uuid = uuid.UUID(_execution_id_str) if _execution_id_str else None
    _context_execution_id = _current_execution_id.get(None)
    _snapshot_last_event_id = (
        _current_stream_event_id.get(None)
        if _execution_uuid is not None
        and _context_execution_id == str(_execution_uuid)
        else None
    )
    produced_content = content
    intent = _normalize_final_assistant_intent(intent, content)
    # Interrupt append keeps the streamed prefix in the final assistant row.
    if _interrupt_lifecycle.INTERRUPT_APPEND_SEPARATOR not in content:
        if _preserve_realtime_response_enabled():
            content, thinking_summary = _separate_pre_tool_narration(content, thinking_summary)
        else:
            content = await _rewrite_incomplete_final_report_once(
                content,
                session_id=sid,
                execution_id=_execution_uuid,
                raw_messages=raw_messages,
                tools_called=normalized_tools_called,
            )
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            _exec_generation_id = None
            _turn_model_record = _normalize_turn_model_record(
                requested_model=requested_model,
                actual_model=actual_model or model_used,
                fallback_info=fallback_info,
                model_used=model_used,
            )
            generated_image_urls = _generated_image_urls_from_tool_events(normalized_tools_called)
            if not generated_image_urls:
                try:
                    generated_image_urls = await _generated_image_urls_for_execution(
                        conn,
                        sid,
                        _execution_uuid,
                    )
                except Exception as media_lookup_error:
                    logger.warning(
                        "generated_media_lookup_failed session=%s execution=%s error=%s",
                        str(sid)[:8],
                        str(_execution_uuid or "")[:8],
                        media_lookup_error,
                    )
            content = _append_generated_image_markdown(content, generated_image_urls)
            content, _todo_gate = await _apply_todo_completion_gate(
                session_id=sid,
                content=content,
                tools_called=normalized_tools_called,
                conn=conn,
            )
            if _execution_uuid and _todo_gate and not _todo_gate.get("all_completed", True):
                # AADS: 최종 응답은 이미 SSE로 전송/생성이 끝난 상태이므로, TODO 완료
                # 게이트 누락만으로 execution을 interrupted/retrying 처리하지 않는다.
                # 과거에는 여기서 _mark_execution_interrupted 를 호출해 완성된 응답을
                # "partial"로 재분류하고 auto-resume가 같은 내용을 재생성하게 만들어
                # retrying 루프(todo_completion_gate_missing)에 빠졌다. 미완료 TODO는
                # 이미 _apply_todo_completion_gate 가 pending/in_progress 로 남겨두므로
                # 다음 턴에서 세션 스코프로 다시 안내된다 — 여기서는 기록만 남긴다.
                _missing_titles = _todo_gate.get("missing_titles") or []
                logger.warning(
                    "todo_completion_gate_missing_saved_as_completed session=%s execution=%s missing=%s",
                    str(sid)[:8],
                    str(_execution_uuid)[:8],
                    _missing_titles[:5],
                )
            if _execution_uuid:
                _exec_row = await conn.fetchrow(
                    """
                    SELECT status, completed_at, owner_instance, owner_epoch, generation_id,
                           requested_model, actual_model, fallback_chain
                    FROM chat_turn_executions
                    WHERE id = $1
                    FOR UPDATE
                    """,
                    _execution_uuid,
                )
                if (
                    not _exec_row
                    or _exec_row["status"] not in ("running", "retrying")
                    or _exec_row["completed_at"] is not None
                ):
                    logger.info(
                        "final_save_skipped_terminal session=%s execution=%s status=%s",
                        str(sid)[:8],
                        str(_execution_uuid)[:8],
                        _exec_row["status"] if _exec_row else "missing",
                    )
                    return
                _expected_owner_epoch = _expected_execution_write_epoch(
                    _execution_uuid,
                    expected_owner_epoch,
                )
                if _expected_owner_epoch is None:
                    logger.warning(
                        "final_save_skipped_missing_task_epoch session=%s execution=%s",
                        str(sid)[:8], str(_execution_uuid)[:8],
                    )
                    return
                _exec_owner = _exec_row.get("owner_instance", _EXECUTION_OWNER_INSTANCE)
                _exec_epoch = _exec_row.get("owner_epoch", _expected_owner_epoch or 0)
                _exec_generation_id = _exec_row.get("generation_id")
                _actual_candidates = [actual_model, model_used, _exec_row.get("actual_model")]
                _actual_pick = next(
                    (c for c in _actual_candidates if c and str(c).strip().lower() not in _PROVIDER_ONLY_MODEL_LABELS),
                    None,
                ) or next((c for c in _actual_candidates if c), None)
                _turn_model_record = _normalize_turn_model_record(
                    requested_model=requested_model or _exec_row.get("requested_model"),
                    actual_model=_actual_pick,
                    fallback_info=fallback_info,
                    existing_chain=_exec_row.get("fallback_chain"),
                    model_used=model_used,
                )
                if (
                    _exec_owner != _EXECUTION_OWNER_INSTANCE
                    or (
                        _expected_owner_epoch is not None
                        and int(_exec_epoch or 0) != int(_expected_owner_epoch)
                    )
                ):
                    logger.warning(
                        "final_save_skipped_lease_lost session=%s execution=%s owner=%s epoch=%s expected_epoch=%s",
                        str(sid)[:8],
                        str(_execution_uuid)[:8],
                        str(_exec_owner or "-")[:80],
                        _exec_epoch,
                        _expected_owner_epoch,
                    )
                    return
                if await _execution_has_newer_user_message(conn, str(sid), str(_execution_uuid)):
                    _final_content = content.strip() if content else ""
                    if not _final_content:
                        _final_content = await conn.fetchval(
                            "SELECT content FROM chat_messages WHERE execution_id = $1 AND intent = 'streaming_placeholder' ORDER BY created_at DESC LIMIT 1",
                            str(_execution_uuid),
                        ) or ""
                    await _mark_execution_interrupted(
                        conn,
                        str(sid),
                        str(_execution_uuid),
                        "final_save_superseded_by_newer_user_message",
                        partial_content=_final_content,
                        delete_empty_placeholder=True,
                    )
                    return

            # streaming_placeholder가 있으면 UPDATE로 최종 응답 전환 (gap 제거)
            if _execution_uuid:
                placeholder_id = await conn.fetchval(
                    """
                    SELECT COALESCE(
                        (
                            SELECT id
                            FROM chat_messages
                            WHERE execution_id = $1
                              AND intent = 'streaming_placeholder'
                            ORDER BY created_at DESC
                            LIMIT 1
                        ),
                        (SELECT assistant_message_id FROM chat_turn_executions WHERE id = $1),
                        (
                            SELECT id
                            FROM chat_messages
                            WHERE execution_id = $1
                              AND role = 'assistant'
                            ORDER BY created_at DESC
                            LIMIT 1
                        )
                    )
                    """,
                    _execution_uuid,
                )
            else:
                placeholder_id = await conn.fetchval(
                    "SELECT id FROM chat_messages WHERE session_id = $1 AND intent = 'streaming_placeholder' ORDER BY created_at DESC LIMIT 1",
                    sid,
                )
            if placeholder_id:
                # placeholder → 최종 응답으로 전환 (같은 row, atomic)
                # content 정리 (XML 태그, placeholder 마커 제거)
                clean_content = _clean_assistant_final_content(content)
                if (
                    _execution_uuid
                    and (not _preserve_realtime_response_enabled() or not clean_content.strip())
                    and _looks_like_incomplete_progress_tail(clean_content)
                ):
                    logger.warning(
                        "final_save_blocked_incomplete_progress_tail session=%s execution=%s content_len=%s tool_count=%s tail=%r",
                        str(sid)[:8],
                        str(_execution_uuid)[:8],
                        len(clean_content or ""),
                        len(normalized_tools_called or []),
                        (clean_content or "")[-180:],
                    )
                    await _mark_execution_interrupted(
                        conn,
                        str(sid),
                        str(_execution_uuid),
                        "completion_guard_incomplete_progress_tail:final_save",
                        partial_content=clean_content,
                        placeholder_id=str(placeholder_id),
                        delete_empty_placeholder=False,
                    )
                    return
                await conn.execute(
                    """UPDATE chat_messages
                       SET content = $1, intent = $2, model_used = $3,
                           cost = $4, tokens_in = $5, tokens_out = $6,
                           sources = $7::jsonb, tools_called = $8::jsonb,
                           thinking_summary = $9, execution_id = COALESCE(execution_id, $10), edited_at = NOW()
                       WHERE id = $11""",
                    clean_content, intent or None,
                    _turn_model_record["model_used"] if _turn_model_record else model_used,
                    cost, tokens_in, tokens_out,
                    json.dumps(sources or []), json.dumps(normalized_tools_called),
                    thinking_summary, _execution_uuid, placeholder_id,
                )
                logger.info(f"placeholder_promoted_to_final session={str(sid)[:8]} placeholder_id={placeholder_id}")
                _assistant_msg_id = placeholder_id
                try:
                    from app.services.chat_embedding_service import schedule_message_embedding
                    schedule_message_embedding(get_pool(), placeholder_id, clean_content)
                except Exception:
                    pass
            else:
                if (
                    _execution_uuid
                    and (not _preserve_realtime_response_enabled() or not (content or "").strip())
                    and _looks_like_incomplete_progress_tail(content)
                ):
                    clean_content = _strip_streaming_progress_markers(content or "").strip()
                    logger.warning(
                        "final_insert_blocked_incomplete_progress_tail session=%s execution=%s content_len=%s tool_count=%s tail=%r",
                        str(sid)[:8],
                        str(_execution_uuid)[:8],
                        len(clean_content or ""),
                        len(normalized_tools_called or []),
                        (clean_content or "")[-180:],
                    )
                    await _mark_execution_interrupted(
                        conn,
                        str(sid),
                        str(_execution_uuid),
                        "completion_guard_incomplete_progress_tail:final_insert",
                        partial_content=clean_content,
                        delete_empty_placeholder=False,
                    )
                    return
                _saved_msg = await _save_message(
                    conn, sid, "assistant", content,
                    execution_id=_execution_uuid,
                    model_used=_turn_model_record["model_used"] if _turn_model_record else model_used,
                    intent=intent, cost=cost,
                    tokens_in=tokens_in, tokens_out=tokens_out,
                    sources=sources or [], tools_called=normalized_tools_called,
                    thinking_summary=thinking_summary,
                )
                _assistant_msg_id = _saved_msg["id"] if _saved_msg else None
            if _assistant_msg_id and _turn_model_record["model_record"]:
                await conn.execute(
                    """UPDATE chat_messages
                       SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb
                       WHERE id = $1""",
                    _assistant_msg_id,
                    json.dumps({"model_record": _turn_model_record["model_record"]}),
                )
            if _assistant_msg_id and response_duration_sec is not None:
                try:
                    _response_duration_sec = max(0.0, round(float(response_duration_sec), 3))
                    _response_telemetry = {
                        "response_duration_sec": _response_duration_sec,
                        "response_duration_ms": int(round(_response_duration_sec * 1000)),
                        "duration_sec": _response_duration_sec,
                        "duration_ms": int(round(_response_duration_sec * 1000)),
                        "response_duration_source": "server_monotonic",
                        "response_model": (_turn_model_record["model_used"] if _turn_model_record else model_used) or None,
                        "response_intent": intent or None,
                        "tool_event_count": len(normalized_tools_called or []),
                        "tokens_in": int(tokens_in or 0),
                        "tokens_out": int(tokens_out or 0),
                    }
                    if _turn_model_record and _turn_model_record["raw_actual_model"]:
                        _response_telemetry["raw_actual_model"] = _turn_model_record["raw_actual_model"]
                    await conn.execute(
                        """
                        UPDATE chat_messages
                        SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb
                        WHERE id = $1
                        """,
                        _assistant_msg_id,
                        json.dumps(_response_telemetry, ensure_ascii=False),
                    )
                except Exception as _duration_save_err:
                    logger.warning(
                        "response_duration_save_failed session=%s message=%s error=%s",
                        str(sid)[:8],
                        str(_assistant_msg_id)[:8],
                        _duration_save_err,
                    )
            if _assistant_msg_id and _todo_gate and not _todo_gate.get("all_completed", True):
                try:
                    await conn.execute(
                        """
                        UPDATE chat_messages
                        SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $2::jsonb
                        WHERE id = $1
                        """,
                        _assistant_msg_id,
                        json.dumps(
                            {
                                "todo_completion_gate_missing": True,
                                "todo_completion_gate_missing_titles": (_todo_gate.get("missing_titles") or [])[:8],
                            },
                            ensure_ascii=False,
                        ),
                    )
                except Exception as _todo_gate_save_err:
                    logger.warning(
                        "todo_completion_gate_quality_details_save_failed session=%s message=%s error=%s",
                        str(sid)[:8],
                        str(_assistant_msg_id)[:8],
                        _todo_gate_save_err,
                    )
            if _execution_uuid:
                if _assistant_msg_id is None:
                    _assistant_msg_id = await conn.fetchval(
                        """
                        SELECT id
                        FROM chat_messages
                        WHERE execution_id = $1
                          AND role = 'assistant'
                          AND intent IS DISTINCT FROM 'streaming_placeholder'
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        _execution_uuid,
                    )
                if _assistant_msg_id is None:
                    logger.error(
                        "final_save_missing_assistant_message session=%s execution=%s",
                        str(sid)[:8],
                        str(_execution_uuid)[:8],
                    )
                    await _mark_execution_interrupted(
                        conn,
                        str(sid),
                        str(_execution_uuid),
                        "final_save_missing_assistant_message",
                        partial_content=content,
                    )
                    return
                if _exec_generation_id is not None:
                    await conn.execute(
                        """
                        UPDATE chat_messages
                        SET generation_id = COALESCE(generation_id, $2)
                        WHERE id = $1
                        """,
                        _assistant_msg_id,
                        _exec_generation_id,
                    )
                await _archive_interrupted_siblings_for_completed_execution(
                    conn,
                    _execution_uuid,
                    _assistant_msg_id,
                    reason="final_save_completed",
                )
                _record_chain = _turn_model_record["fallback_chain"] if _turn_model_record else fallback_info
                _fallback_chain_json = json.dumps(_record_chain, ensure_ascii=False) if _record_chain else None
                _actual_for_row = (
                    _turn_model_record["actual_to_store"] if _turn_model_record else None
                ) or actual_model or model_used or None
                await conn.execute(
                    """
                    UPDATE chat_turn_executions
                    SET assistant_message_id = CASE
                            WHEN $2::uuid IS NULL THEN assistant_message_id
                            ELSE $2::uuid
                        END,
                        requested_model = COALESCE($3, requested_model),
                        actual_model = COALESCE($4, actual_model, requested_model, 'unknown'),
                        fallback_chain = COALESCE($7::jsonb, fallback_chain),
                        last_event_id = COALESCE($8, last_event_id),
                        status = 'completed',
                        error_message = NULL,
                        completed_at = NOW(),
                        heartbeat_at = NOW(),
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = $1
                      AND status IN ('running', 'retrying')
                      AND completed_at IS NULL
                      AND owner_instance = $5
                      AND owner_epoch = $6
                    """,
                    _execution_uuid,
                    _assistant_msg_id,
                    requested_model,
                    _actual_for_row,
                    _EXECUTION_OWNER_INSTANCE,
                    int(_exec_epoch or 0),
                    _fallback_chain_json,
                    _snapshot_last_event_id,
                )
                await conn.execute(
                    """
                    UPDATE chat_sessions
                    SET cost_total = cost_total + $1,
                        current_execution_id = CASE
                            WHEN current_execution_id = $2 THEN NULL
                            ELSE current_execution_id
                        END,
                        updated_at = NOW()
                    WHERE id = $3
                    """,
                    cost, _execution_uuid, sid,
                )
                try:
                    await _complete_applied_interrupts(
                        conn, sid, _execution_uuid, _streaming_state.get(str(sid), {}), _exec_epoch, produced_content,
                    )
                except Exception as _done_err:
                    logger.warning("interrupt_done_state_failed session=%s error=%s", str(sid)[:8], str(_done_err)[:160])
            else:
                await conn.execute(
                    "UPDATE chat_sessions SET cost_total = cost_total + $1, updated_at = NOW() WHERE id = $2",
                    cost, sid,
                )
        # 아티팩트 자동 추출 (코드 블록, 보고서, 테이블, 이미지, 차트, 파일)
        try:
            _ctx_token = _artifact_extraction_context.set({
                "parent_artifact_id": parent_artifact_id,
                "edit_intent": edit_intent,
            })
            try:
                await _extract_artifacts(sid, content)
            finally:
                _safe_reset_context_var(_artifact_extraction_context, _ctx_token, label="artifact_extract")
        except Exception as _art_err:
            logger.debug(f"artifact_extract_error: {_art_err}")

        # 20턴마다 자동 세션 노트 (트랜잭션 밖)
        if auto_save_check and session_id_str:
            try:
                msg_count_row = await conn.fetchrow(
                    "SELECT message_count FROM chat_sessions WHERE id = $1", sid
                )
                msg_count = (msg_count_row["message_count"] if msg_count_row else 0) or 0
                if msg_count >= 20 and msg_count % 20 == 0:
                    import asyncio as _asyncio
                    _asyncio.create_task(_auto_save_session_note(session_id_str, raw_messages or []))
                    _asyncio.create_task(_auto_observe_session(raw_messages or []))
                    _asyncio.create_task(_auto_extract_mid_conversation_lessons(session_id_str, raw_messages or []))
            except Exception:
                pass

        if _assistant_msg_id:
            try:
                import asyncio as _notify_asyncio
                from app.services.push_notifications import notify_chat_response_complete

                _notify_asyncio.create_task(
                    notify_chat_response_complete(
                        session_id=str(sid),
                        assistant_message_id=str(_assistant_msg_id),
                        fallback_user_id=notify_user_id,
                    )
                )
            except Exception as _notify_err:
                logger.debug(
                    "chat_response_push_notify_launch_failed session=%s error=%s",
                    str(sid)[:8],
                    _notify_err,
                )


async def run_discussion(
    session_id: str,
    content: str,
    *,
    context: str = "",
    perspectives: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """세션 기준 discussion 토론을 실행하고 구조화 결과를 반환한다."""
    sid = uuid.UUID(session_id)
    messages: List[Dict[str, Any]] = []
    base_prompt = ""
    workspace_name = "CEO"

    async with get_pool().acquire() as conn:
        await _save_message(conn, sid, "user", content)

        sp_row = await conn.fetchrow(
            """
            SELECT w.system_prompt, w.name AS workspace_name
            FROM chat_workspaces w
            JOIN chat_sessions s ON s.workspace_id = w.id
            WHERE s.id = $1
            """,
            sid,
        )
        if sp_row:
            base_prompt = sp_row["system_prompt"] or ""
            workspace_name = sp_row["workspace_name"] or "CEO"

        hist_rows = await conn.fetch(
            f"""
            SELECT id, role, content FROM (
                SELECT id, role, content, created_at FROM chat_messages
                WHERE session_id = $1 AND (is_compacted IS NULL OR is_compacted = false)
                {_history_exclusion_sql()}
                ORDER BY created_at DESC LIMIT 200
            ) sub ORDER BY created_at ASC
            """,
            sid,
        )
        raw_messages = [{"id": str(row["id"]), "role": row["role"], "content": row["content"]} for row in hist_rows]

        from app.services.context_builder import build_messages_context

        try:
            messages, _ = await build_messages_context(
                workspace_name=workspace_name,
                session_id=session_id,
                raw_messages=raw_messages,
                base_system_prompt=base_prompt,
                db_conn=conn,
                apply_prompt_assets=False,
            )
        except Exception as ctx_err:
            logger.warning("discussion_context_builder_failed session=%s: %s", session_id[:8], ctx_err)
            messages = raw_messages[-20:]

    result = await _execute_discussion_orchestrator(
        content,
        session_id=session_id,
        messages=messages,
        context=context,
        perspectives=perspectives,
    )
    await _save_and_update_session(
        sid,
        result["message"],
        session_id_str=session_id,
        model_used=_DISCUSSION_MODEL_USED,
        intent="discussion",
        cost=Decimal(str(result["cost_usd"])),
        tools_called=result["tools_called"],
    )
    return result


# ── 재귀 방지 플래그: trigger_ai_reaction → send_message_stream → tool → trigger 무한 루프 차단 ──
import time as _time  # noqa: E402
_ai_reaction_active: dict[str, float] = {}  # session_id → timestamp
_ai_reaction_queue: dict[str, list[str]] = {}  # session_id → 대기 메시지 리스트
_AI_REACTION_MAX_QUEUE = 5

_AUTO_REACTION_IDENTIFIER_RE = re.compile(
    r"(?i)(?:\b[0-9a-f]{8}-[0-9a-f-]{27,36}\b|\b[0-9a-f]{7,40}\b|"
    r"(?:[\w.-]+/)+[\w.-]+\.(?:md|py|ts|tsx|js|sql|sh))"
)
_AUTO_REACTION_WORD_RE = re.compile(r"[A-Za-z가-힣][A-Za-z0-9가-힣_.-]{2,}")
_AUTO_REACTION_STOPWORDS = frozenset({
    "그리고", "그러면", "사용자", "시스템", "메시지", "자동", "트리거", "현재",
    "세션", "작업", "진행", "확인", "보고", "완료", "결과", "도구", "즉시",
    "해주세요", "합니다", "있습니다", "this", "that", "with", "from", "session",
    "current", "system", "message", "task", "result", "check", "complete",
})


def _assess_auto_reaction_alignment(instruction: str, response: str) -> Dict[str, Any]:
    """Deterministically reject an unrelated response before closing an Ohvis task."""
    instruction_text = str(instruction or "")
    response_text = str(response or "")
    response_lower = response_text.lower()
    identifiers = sorted(set(_AUTO_REACTION_IDENTIFIER_RE.findall(instruction_text)))
    matched_identifiers = [item for item in identifiers if item.lower() in response_lower]
    words = []
    for word in _AUTO_REACTION_WORD_RE.findall(instruction_text):
        normalized = word.lower().strip("._-")
        if normalized in _AUTO_REACTION_STOPWORDS or len(normalized) < 3:
            continue
        if normalized not in words:
            words.append(normalized)
    matched_words = [word for word in words[:40] if word in response_lower]
    meaningful = bool(response_text.strip()) and not _is_progress_or_interrupt_only(response_text)
    aligned = meaningful and bool(matched_identifiers or matched_words)
    return {
        "aligned": aligned,
        "meaningful": meaningful,
        "required_identifiers": identifiers[:12],
        "matched_identifiers": matched_identifiers[:12],
        "matched_keywords": matched_words[:12],
    }


class _AutoReactionModelLookupError(RuntimeError):
    """세션 선택 모델을 읽지 못함 — 다른 회사 기본 모델로 조용히 실행하지 않는다."""


_AUTO_REACTION_MODEL_LOOKUP_BACKOFF = (0.2, 0.6)
_AUTO_REACTION_RETRY_MARKER = "selected_model_lookup_failed"


async def _resolve_auto_reaction_model_override(session_id: str) -> Optional[str]:
    """채팅 세션의 현재 선택 모델(chat_sessions.current_model)을 읽는다.

    공백/NULL 은 None(기존 기본 라우팅), auto/mixture 는 그대로 돌려줘 명시적 자동선택을
    유지한다. 조회가 끝내 실패하면 예외를 올려 호출자가 지연 큐로 재시도하게 한다.
    """
    attempts = len(_AUTO_REACTION_MODEL_LOOKUP_BACKOFF) + 1
    last_error: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            async with get_pool().acquire() as conn:
                selected = await conn.fetchval(
                    "SELECT current_model FROM chat_sessions WHERE id = $1",
                    uuid.UUID(str(session_id)),
                )
            selected = str(selected or "").strip()
            return selected or None
        except Exception as exc:
            last_error = exc
            logger.warning(
                "auto_reaction_selected_model_lookup_failed session=%s attempt=%d/%d error=%s",
                str(session_id)[:8], attempt + 1, attempts, str(exc)[:160],
            )
            if attempt < attempts - 1:
                await _heartbeat_asyncio.sleep(_AUTO_REACTION_MODEL_LOOKUP_BACKOFF[attempt])
    raise _AutoReactionModelLookupError(
        f"selected model lookup failed session={str(session_id)[:8]}"
    ) from last_error


def _is_automatic_turn_input(content: str, intent_override: Optional[str]) -> bool:
    """Explicit call provenance wins; prefixes are only for legacy producers."""
    if intent_override is not None:
        return intent_override in {"system_trigger", "auto_reaction"}
    return _looks_like_runner_notification(content) or str(content or "").startswith("[세션 자동보고]")


def _promote_turn_quoted_instruction(
    content: str, original_content: str, intent_override: Optional[str],
    fact_input_is_human: bool, followup_ids: list,
) -> str:
    if followup_ids:
        return content
    automatic = _is_automatic_turn_input(original_content, intent_override)
    if intent_override is None:
        from app.services.session_relay import _looks_like_relay

        automatic = automatic or _looks_like_relay(original_content) or original_content.startswith("[시스템] ")
    if automatic and not fact_input_is_human:
        return content
    return _promote_actionable_quoted_instruction(content)


async def _defer_automatic_input_for_protected_turn(
    session_id: str,
    content: str,
    intent_override: Optional[str],
    *,
    ohvis_task_id: Optional[str] = None,
    already_queued: bool = False,
) -> bool:
    """Protect unfinished human work and leased automatic turns before stream mutation."""
    if not _is_automatic_turn_input(content, intent_override):
        return False
    try:
        async with get_pool().acquire() as conn:
            turn = await conn.fetchrow(
                """
                SELECT te.id, um.role, um.intent, um.content,
                       (te.lease_expires_at > NOW()) AS lease_live
                FROM chat_turn_executions te
                LEFT JOIN chat_messages um ON um.id = te.user_message_id
                WHERE te.session_id = $1
                  AND te.status IN ('running', 'retrying')
                  AND te.completed_at IS NULL
                ORDER BY te.created_at DESC
                LIMIT 1
                """,
                uuid.UUID(str(session_id)),
            )
            # Persisted system_trigger is authoritative. Prefix fallback only
            # applies to old rows without an intent, never to an explicit intent.
            protected = bool(turn and turn["role"] == "user" and (
                turn.get("lease_live") or not _is_automatic_turn_input(turn["content"], turn["intent"])
            ))
            if not protected and not _instruction_followup_ids(content):
                protected = bool(await conn.fetchval(
                    """-- followup:priority
                    SELECT EXISTS (SELECT 1 FROM chat_deferred_reactions q
                    WHERE q.session_id = $1 AND q.dedupe_key LIKE 'ceo_followup:%'
                      AND q.status IN ('pending', 'claimed'))""", uuid.UUID(str(session_id)),
                ))
            if turn and not protected:
                interrupts = await conn.fetch(
                    """
                    SELECT m.id, s.state
                    FROM chat_messages m
                    LEFT JOIN chat_interrupt_states s ON s.message_id = m.id
                    WHERE m.session_id = $1 AND m.role = 'user'
                      AND m.intent = 'interrupt_applied'
                      AND COALESCE(to_jsonb(s)->>'followup_status', '') <> 'FAILED'
                      AND (s.applied_execution_id = $2 OR s.applied_execution_id IS NULL)
                    """,
                    uuid.UUID(str(session_id)), turn["id"],
                )
                protected = any(row["state"] not in ("DONE", "FAILED", "CANCELLED", "EXPIRED") for row in interrupts)
    except Exception as exc:
        # A failed lookup must not grant permission to replace CEO work.
        logger.warning("ceo_instruction_guard_lookup_failed session=%s error=%s",
                       session_id[:8], str(exc)[:160])
        protected = True
    if not protected:
        return False
    if not already_queued:
        await _enqueue_deferred_reaction(session_id, content, ohvis_task_id)
    logger.info("ceo_instruction_guard_deferred session=%s source=%s",
                session_id[:8], intent_override or "legacy")
    return True


class _AutoReactionDeferred(RuntimeError):
    """Admission changed while a reaction was being prepared; retry its queue row."""


async def _consume_internal_reaction_stream(
    session_id: str, content: str, *, already_queued: bool = False,
) -> Optional[str]:
    """Consume an internal turn through the same lease/heartbeat wrapper as HTTP SSE."""
    # with_background_completion resets the session snapshot on entry, so the
    # same protection must run before opening that wrapper as well.
    if await _defer_automatic_input_for_protected_turn(
        session_id, content, "auto_reaction", already_queued=already_queued,
    ):
        raise _AutoReactionDeferred(session_id)
    model_override = (None if _patrol_guard.parse_notice(content)
                      else await _resolve_auto_reaction_model_override(session_id))
    if await _defer_automatic_input_for_protected_turn(
        session_id, content, "auto_reaction", already_queued=already_queued,
    ):
        raise _AutoReactionDeferred(session_id)
    stream = send_message_stream(
        session_id=session_id,
        content=content,
        model_override=model_override,
        intent_override="auto_reaction",
    )
    async for _ in with_background_completion(stream, session_id):
        pass
    state = _streaming_state.get(session_id) or {}
    execution_id = state.get("execution_id")
    return str(execution_id) if execution_id else None


async def _load_auto_reaction_completion(
    conn: asyncpg.Connection,
    execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not execution_id:
        return None
    row = await conn.fetchrow(
        """
        SELECT te.id::text AS execution_id,
               te.status,
               te.assistant_message_id::text AS assistant_message_id,
               m.content,
               COALESCE((
                   SELECT p.provenance #>> '{context_policy,current_user_included}'
                   FROM compiled_prompt_provenance p
                   WHERE p.execution_id = te.id
                   ORDER BY p.id DESC
                   LIMIT 1
               ), 'false') = 'true' AS current_user_included,
               COALESCE((
                   SELECT p.provenance #>> '{context_policy,current_user_is_last}'
                   FROM compiled_prompt_provenance p
                   WHERE p.execution_id = te.id
                   ORDER BY p.id DESC
                   LIMIT 1
               ), 'false') = 'true' AS current_user_is_last,
               COALESCE((
                   SELECT p.provenance #>> '{context_policy,current_user_in_llm}'
                   FROM compiled_prompt_provenance p
                   WHERE p.execution_id = te.id
                   ORDER BY p.id DESC
                   LIMIT 1
               ), 'false') = 'true' AS current_user_in_llm,
               COALESCE((
                   SELECT p.provenance #>> '{context_policy,current_user_is_last_llm}'
                   FROM compiled_prompt_provenance p
                   WHERE p.execution_id = te.id
                   ORDER BY p.id DESC
                   LIMIT 1
               ), 'false') = 'true' AS current_user_is_last_llm
        FROM chat_turn_executions te
        LEFT JOIN chat_messages m ON m.id = te.assistant_message_id
        WHERE te.id = $1
        """,
        uuid.UUID(str(execution_id)),
    )
    return _row_to_dict(row) if row else None


async def _session_has_live_execution(session_id: str) -> bool:
    """Check the DB lease so another API slot's live reply cannot be superseded."""
    try:
        async with get_pool().acquire() as conn:
            live = await conn.fetchval(
                """
                SELECT TRUE
                FROM chat_sessions s
                JOIN chat_turn_executions te ON te.id = s.current_execution_id
                WHERE s.id = $1
                  AND te.status IN ('running', 'retrying')
                  AND te.completed_at IS NULL
                  AND te.lease_expires_at IS NOT NULL
                  AND te.lease_expires_at > NOW()
                """,
                uuid.UUID(str(session_id)),
            )
        return live is True
    except Exception as live_err:
        logger.warning(
            "live_execution_check_failed session=%s error=%s",
            str(session_id)[:8],
            str(live_err)[:160],
        )
        return False


_RUNNER_JOB_ID_IN_MESSAGE_RE = re.compile(r"runner-[0-9a-zA-Z_-]+")
_STALE_GUARD_APPROVAL_MARKER = "AI 검수 대기"


def _extract_runner_job_id(message: str) -> Optional[str]:
    match = _RUNNER_JOB_ID_IN_MESSAGE_RE.search(message or "")
    return match.group(0) if match else None


async def _find_stale_approval_job_status(
    conn, runner_job_id: Optional[str], system_message: str
) -> Optional[str]:
    """검수 대기 트리거의 대상 잡이 이미 종결이면 그 상태를, 아니면 None 을 돌려준다.

    배포 완료·작업 실패 보고는 종결 상태에서 오는 것이 정상이므로 검사하지 않는다.
    조회 실패는 None(=배달)으로 처리한다 — 가드 오류가 정상 알림을 삼키면 안 된다.
    """
    if _STALE_GUARD_APPROVAL_MARKER not in (system_message or ""):
        return None
    job_id = runner_job_id or _extract_runner_job_id(system_message)
    if not job_id:
        return None
    from app.services.pipeline_runner_service import TERMINAL_JOB_STATUSES

    try:
        job_status = await conn.fetchval(
            "SELECT status FROM pipeline_jobs WHERE job_id = $1", job_id
        )
    except Exception as guard_error:
        logger.warning(
            "deferred_reaction_stale_guard_failed job=%s error=%s",
            job_id,
            str(guard_error)[:160],
        )
        return None
    return job_status if job_status in TERMINAL_JOB_STATUSES else None


# The migration records the actual introduction time in feature_flags. No flag
# means no retrospective processing during a partial rollout.
_CEO_FOLLOWUP_FLAG = "ceo_instruction_followup"


def _followup_candidate_in_window(ended_at: datetime, introduced_at: datetime, now: datetime) -> bool:
    return now - timedelta(hours=6) <= ended_at <= now and ended_at >= introduced_at


async def _fail_instruction_followups(conn: Any, message_ids: list) -> int:
    """Terminal projection and one durable conversation notice, in the caller's transaction."""
    rows = await conn.fetch(
        """
        -- followup:fail
        UPDATE chat_interrupt_states SET followup_status = 'FAILED', updated_at = NOW()
        WHERE message_id = ANY($1::uuid[])
          AND (state IN ('APPLIED', 'WORKING') OR (state = 'QUEUED' AND followup_status = 'SCHEDULED'))
          AND COALESCE(followup_status, '') <> 'FAILED'
        RETURNING message_id, session_id, followup_queue_id
        """, message_ids,
    )
    sessions: Dict[str, list] = {}
    for row in rows:
        sessions.setdefault(str(row["session_id"]), []).append(row)
    for sid, failed in sessions.items():
        await conn.execute(
            """UPDATE chat_deferred_reactions SET status = 'failed',
                   lease_expires_at = NULL, completed_at = NOW(), updated_at = NOW(),
                   error_message = 'instruction followup failed'
                 WHERE id = ANY($1::uuid[])""",
            [row["followup_queue_id"] for row in failed if row["followup_queue_id"]],
        )
        await conn.execute(
            """INSERT INTO chat_messages (session_id, role, content, intent)
               VALUES ($1, 'assistant', $2, 'interruption_notice')""",
            uuid.UUID(sid), f"답하지 못한 지시 {len(failed)}건\n" +
            "\n".join(str(row["message_id"]) for row in failed),
        )
    return len(rows)


async def _schedule_instruction_followup(conn: Any, row: Any) -> bool:
    changed = await conn.fetchval(
        """-- followup:reserve
        UPDATE chat_interrupt_states SET followup_status = 'SCHEDULED',
            followup_attempts = followup_attempts + 1, followup_scheduled_at = NOW(),
            state = 'QUEUED', queued_at = NOW(), updated_at = NOW()
        WHERE message_id = $1 AND followup_status IS NOT DISTINCT FROM $2::text
          AND followup_attempts = 0 AND state IN ('APPLIED', 'WORKING')
        RETURNING message_id""", row["message_id"], row["followup_status"],
    )
    if not changed:
        return False
    message = (f"[시스템] [지시 재처리:{row['message_id']}]\n앞 턴에서 답하지 못한 지시\n"
               + row["content"] + "\n\n이 지시만 처리하고 결과를 답하세요.")
    queue_id = await conn.fetchval(
        """-- followup:enqueue
        INSERT INTO chat_deferred_reactions (session_id, system_message, dedupe_key)
        VALUES ($1, $2, $3) ON CONFLICT DO NOTHING RETURNING id""",
        row["session_id"], message, f"ceo_followup:{row['message_id']}",
    )
    await conn.execute(
        "UPDATE chat_interrupt_states SET followup_queue_id = $2 WHERE message_id = $1",
        row["message_id"], queue_id,
    )
    if queue_id is None:
        await _fail_instruction_followups(conn, [row["message_id"]])
    return True


async def _process_instruction_followups_once() -> int:
    """Reserve at most one dedicated followup per applied instruction on the active slot."""
    if not _is_local_active_api_slot():
        return 0
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtext('ceo_instruction_followup'))"):
                return 0
            introduced_at = await conn.fetchval(
                "SELECT last_changed_at FROM feature_flags WHERE flag_key = $1 AND enabled", _CEO_FOLLOWUP_FLAG,
            )
            if introduced_at is None:
                return 0
            stranded = await conn.fetch(
                """
                -- followup:stranded
                SELECT s.message_id FROM chat_interrupt_states s
                LEFT JOIN chat_deferred_reactions q ON q.id = s.followup_queue_id
                WHERE s.state IN ('QUEUED', 'APPLIED', 'WORKING')
                  AND s.followup_status = 'SCHEDULED'
                  AND s.followup_scheduled_at <= NOW() - INTERVAL '15 minutes'
                  AND (s.followup_execution_id IS NULL OR q.id IS NULL
                       OR q.status IN ('failed', 'error', 'cancelled', 'skipped_stale', 'completed'))
                FOR UPDATE OF s SKIP LOCKED
                """,
            )
            await _fail_instruction_followups(conn, [row["message_id"] for row in stranded])
            rows = await conn.fetch(
                """
                -- followup:candidates
                WITH ranked AS (
                    SELECT s.message_id, ROW_NUMBER() OVER (
                        PARTITION BY s.session_id ORDER BY te.completed_at, s.message_id) AS session_rank
                    FROM chat_interrupt_states s
                    JOIN chat_turn_executions te ON te.id = s.applied_execution_id
                    WHERE s.state IN ('APPLIED', 'WORKING')
                      AND s.applied_execution_id IS NOT NULL
                      AND (s.followup_status IS NULL OR s.followup_status = 'BOUND')
                      AND te.status IN ('completed', 'interrupted')
                      AND te.completed_at >= NOW() - INTERVAL '6 hours'
                      AND te.completed_at >= $1
                )
                SELECT s.*, m.content, te.completed_at
                FROM ranked r JOIN chat_interrupt_states s USING (message_id)
                JOIN chat_messages m ON m.id = s.message_id
                JOIN chat_turn_executions te ON te.id = s.applied_execution_id
                WHERE r.session_rank <= 3
                ORDER BY te.completed_at, s.message_id LIMIT 20
                FOR UPDATE OF s SKIP LOCKED
                """, introduced_at,
            )
            counts: Dict[str, int] = {}
            scheduled = 0
            now = datetime.now(timezone.utc)
            for row in rows:
                sid = str(row["session_id"])
                # Also validate the materialized row before changing its state.
                if (not row["applied_execution_id"] or row["state"] not in ('APPLIED', 'WORKING')
                        or row["followup_status"] not in (None, 'BOUND')
                        or not _followup_candidate_in_window(row["completed_at"], introduced_at, now)
                        or counts.get(sid, 0) >= 3 or scheduled >= 20):
                    continue
                if row["followup_attempts"] >= 1:
                    await _fail_instruction_followups(conn, [row["message_id"]])
                    continue
                if await _schedule_instruction_followup(conn, row):
                    scheduled += 1
                    counts[sid] = counts.get(sid, 0) + 1
            return scheduled


async def _create_instruction_followup_execution(
    conn: Any, session_id: Any, content: str, **kwargs: Any,
) -> str:
    ids = _instruction_followup_ids(content)
    async with conn.transaction():
        eligible = await conn.fetch(
            """-- followup:admit
            SELECT message_id FROM chat_interrupt_states
            WHERE session_id = $1 AND message_id = ANY($2::uuid[])
              AND followup_status = 'SCHEDULED' AND state IN ('QUEUED', 'APPLIED', 'WORKING')
            FOR UPDATE""", session_id, ids,
        )
        if not ids or len(eligible) != len(set(ids)):
            raise _AutoReactionDeferred("instruction followup already consumed or failed")
        execution_id = await _get_or_create_turn_execution(conn, session_id, **kwargs)
        await _bind_instruction_followup(conn, session_id, execution_id, content)
        return execution_id


async def _bind_instruction_followup(conn: Any, session_id: Any, execution_id: str, content: str) -> None:
    ids = _instruction_followup_ids(content)
    if not ids:
        return
    rows = await conn.fetch(
        """-- followup:bind
        UPDATE chat_interrupt_states SET followup_status = 'BOUND',
            followup_execution_id = $3::uuid, applied_execution_id = $3::uuid,
            state = 'APPLIED', applied_at = clock_timestamp(), working_at = NULL,
            wait_reason = 'none', updated_at = NOW()
        WHERE session_id = $1 AND message_id = ANY($2::uuid[]) AND followup_status = 'SCHEDULED'
          AND state IN ('QUEUED', 'APPLIED', 'WORKING') AND followup_attempts = 1
        RETURNING followup_queue_id""", session_id, ids, uuid.UUID(execution_id),
    )
    if len(rows) != len(set(ids)):
        raise _AutoReactionDeferred("instruction followup already consumed or failed")
    # Keep the original message attached to the execution that is now applying it.
    # Recovered interrupts use a different intent until this dedicated followup;
    # promote them here so the existing CEO turn guard protects this execution too.
    await conn.execute(
        """-- followup:message
        UPDATE chat_messages SET intent = 'interrupt_applied', execution_id = $3::uuid, edited_at = NOW()
        WHERE session_id = $1 AND id = ANY($2::uuid[])""", session_id, ids, uuid.UUID(execution_id),
    )
    # Binding consumes the durable delivery; a lost completion callback cannot redeliver it.
    await conn.execute(
        """UPDATE chat_deferred_reactions SET status = 'completed', completed_at = NOW(),
               lease_expires_at = NULL, updated_at = NOW() WHERE id = ANY($1::uuid[])""",
        [row["followup_queue_id"] for row in rows],
    )


def _instruction_followup_ids(content: str) -> list[uuid.UUID]:
    match = re.match(r"\[시스템\] \[지시 재처리:([0-9a-fA-F-]{36})\]\n", content)
    if not match:
        return []
    try:
        return [uuid.UUID(match[1])]
    except ValueError:
        return []


async def _enqueue_deferred_reaction(
    session_id: str,
    safe_message: str,
    ohvis_task_id: Optional[str] = None,
) -> str:
    """Persist an automatic reaction so an inactive slot cannot strand it."""
    async with get_pool().acquire() as conn:
        existing_id = await conn.fetchval(
            """
            SELECT id::text
            FROM chat_deferred_reactions
            WHERE session_id = $1
              AND system_message = $2
              AND status IN ('pending', 'claimed')
            ORDER BY created_at
            LIMIT 1
            """,
            uuid.UUID(str(session_id)),
            safe_message,
        )
        if existing_id:
            logger.info(
                "deferred_reaction_deduped session=%s deferred=%s",
                session_id[:8],
                str(existing_id)[:8],
            )
            return str(existing_id)
        deferred_id = await conn.fetchval(
            """
            INSERT INTO chat_deferred_reactions
                (session_id, system_message, ohvis_task_id, runner_job_id)
            VALUES ($1, $2, $3, $4)
            RETURNING id::text
            """,
            uuid.UUID(str(session_id)),
            safe_message,
            ohvis_task_id,
            _extract_runner_job_id(safe_message),
        )
    logger.info(
        "deferred_reaction_enqueued session=%s deferred=%s owner=%s",
        session_id[:8],
        str(deferred_id)[:8],
        _EXECUTION_OWNER_INSTANCE,
    )
    return str(deferred_id)


async def handoff_internal_turn_if_standby(
    session_id: str,
    content: str,
    *,
    source: str,
) -> Optional[str]:
    """스탠바이 슬롯에서 내부 턴을 새로 시작하지 않고 active 슬롯에 넘긴다.

    새 턴의 owner_instance 는 그 턴을 돌리는 프로세스가 정한다
    (_get_or_create_turn_execution 의 INSERT, _claim_execution_lease). 사용자
    요청은 nginx 가 active 로 보내고, 자동 반응·재개 스캐너·deferred 큐는
    _is_local_active_api_slot 으로 이미 막혀 있다.

    남은 구멍은 **프로세스 안에서 send_message_stream 을 직접 부르는 작업**이다.
    목표 사이클은 active 에서 시작하지만 발송(_send_milestone)은 세마포어를
    기다리는 태스크로 떨어져 나가, 그 사이 컷오버가 오면 스탠바이가 된 슬롯에서
    새 턴을 연다. 그 턴은 다음 릴리스의 target_slot_drain 을 막는다.

    active 이면 None(호출자가 그대로 진행). 스탠바이이면 원문 그대로 deferred
    큐에 넣고 그 id 를 돌려준다 — active 슬롯의 _process_deferred_reactions_once
    가 세션이 비는 대로 배달한다. 진행 중인 턴은 건드리지 않는다.
    """
    if _is_local_active_api_slot():
        return None
    deferred_id = await _enqueue_deferred_reaction(session_id, content)
    logger.info(
        "standby_internal_turn_handed_off session=%s source=%s deferred=%s owner=%s",
        str(session_id)[:8],
        source,
        str(deferred_id)[:8],
        _EXECUTION_OWNER_INSTANCE,
    )
    return deferred_id


async def enqueue_next_step_reaction(
    session_id: str,
    system_message: str,
    *,
    dedupe_key: str,
    reuse_seconds: int = 0,
) -> Dict[str, Any]:
    """Persist a next-step reaction exactly once per key/window across API slots.

    Approval batches use an unlimited window; auto proposals reuse a delivery
    made in the last 15 minutes.  The DB lock closes the SELECT/INSERT race.
    A windowed reuse never returns a terminal (dead) queue: it cannot run again,
    so handing it back would count a candidate that will never execute.
    """
    safe_message = _safe_reaction_message(session_id, system_message)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                str(session_id), dedupe_key,
            )
            existing = await conn.fetchrow(
                """
                SELECT id::text AS id, status
                FROM chat_deferred_reactions
                WHERE session_id = $1::uuid AND dedupe_key = $2
                  AND ($3::integer = 0 OR (
                       created_at > NOW() - make_interval(secs => $3::integer)
                       AND status NOT IN ('skipped_stale', 'failed', 'cancelled')))
                ORDER BY created_at DESC
                LIMIT 1
                """,
                str(session_id), dedupe_key, max(0, int(reuse_seconds)),
            )
            if existing:
                return {"queue_id": existing["id"],
                        "queue_status": existing["status"], "created": False}
            row = await conn.fetchrow(
                """
                INSERT INTO chat_deferred_reactions
                    (session_id, system_message, dedupe_key)
                VALUES ($1::uuid, $2, $3)
                RETURNING id::text AS id, status
                """,
                str(session_id), safe_message, dedupe_key,
            )
    return {"queue_id": row["id"], "queue_status": row["status"],
            "created": True}


async def _process_deferred_reactions_once(max_rows: int = 3) -> int:
    """Claim durable reactions on the active API slot and start their streams."""
    if not _is_local_active_api_slot():
        return 0
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                UPDATE chat_deferred_reactions
                SET status = 'failed',
                    error_message = 'auto next_step lease expired; not redelivered',
                    claimed_by = NULL, lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE status = 'claimed' AND lease_expires_at <= NOW()
                  AND dedupe_key LIKE 'next_step:%'
                  AND dedupe_key NOT LIKE 'next_step:approval:%'
                """
            )
            await conn.execute(
                """
                UPDATE chat_deferred_reactions
                SET status = 'failed',
                    error_message = COALESCE(error_message, 'deferred reaction retry budget exhausted'),
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE status = 'pending'
                  AND attempts >= 8
                """
            )
            rows = await conn.fetch(
                """
                WITH candidates AS (
                    SELECT q.id
                    FROM chat_deferred_reactions q
                    WHERE q.attempts < 8
                      -- 카드 복귀 실패는 기존 updated_at 으로 1분 간격을 둔다.
                      AND (COALESCE(q.error_message, '') NOT LIKE 'return_to_card_failed:%'
                           OR q.updated_at <= NOW() - INTERVAL '1 minute')
                      AND (
                        q.status = 'pending'
                        OR (q.status = 'claimed' AND q.lease_expires_at <= NOW()
                            AND (q.dedupe_key IS NULL OR q.dedupe_key NOT LIKE 'next_step:%'
                                 OR q.dedupe_key LIKE 'next_step:approval:%'))
                      )
                      AND (COALESCE(q.dedupe_key, '') LIKE 'ceo_followup:%'
                           OR NOT EXISTS (
                               SELECT 1 FROM chat_deferred_reactions priority
                               WHERE priority.session_id = q.session_id
                                 AND priority.dedupe_key LIKE 'ceo_followup:%'
                                 AND priority.status IN ('pending', 'claimed')
                           ))
                      -- 그 대화가 지금 답하고 있으면 다시 집지 않는다.
                      --
                      -- 리스는 15분인데 긴 턴은 그보다 오래 간다. 2026-09-15
                      -- 실측: 거절 트리거 1건이 10:37·10:57 두 번 배달됐고
                      -- (`attempts=2`) 그 사이 턴은 계속 돌고 있었다. 승인 건에서
                      -- 같은 일이 나면 같은 작업이 두 번 실행된다.
                      --
                      -- 아래 프로세스 로컬 가드(_active_bg_tasks)로 막으려 했지만
                      -- 슬롯이 바뀌면 새 프로세스의 그 표는 비어 있다. DB 로 본다.
                      AND NOT EXISTS (
                            SELECT 1
                            FROM chat_sessions s
                            JOIN chat_turn_executions te
                              ON te.id = s.current_execution_id
                            WHERE s.id = q.session_id
                              AND te.status IN ('running', 'retrying')
                              AND te.completed_at IS NULL
                              AND te.lease_expires_at IS NOT NULL
                              AND te.lease_expires_at > NOW()
                      )
                    ORDER BY q.created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT $1
                )
                UPDATE chat_deferred_reactions q
                SET status = 'claimed',
                    claimed_by = $2,
                    attempts = attempts + 1,
                    -- 긴 턴이 15분을 넘겨 리스가 먼저 끊기던 것을 늘린다.
                    -- 위 NOT EXISTS 가 본 방어이고, 이것은 여유분이다.
                    lease_expires_at = NOW() + INTERVAL '45 minutes',
                    updated_at = NOW()
                FROM candidates c
                WHERE q.id = c.id
                  AND q.attempts < 8
                RETURNING q.id::text, q.session_id::text, q.system_message,
                          q.ohvis_task_id, q.attempts, q.runner_job_id,
                          q.dedupe_key
                """,
                max_rows,
                _EXECUTION_OWNER_INSTANCE,
            )

    started = 0
    ready = []
    for row in rows:
        sid = row["session_id"]
        dedupe_key = str(row.get("dedupe_key") or "")
        if dedupe_key.startswith("next_step:auto:"):
            from app.services import next_step_proposals as _nsp
            from app.services.session_auto_approve_policy import REACTION_MARKER, reaction_reason

            reason = _nsp.reinjected_message_reason(row["system_message"])
            if not reason or row["system_message"].startswith(REACTION_MARKER):
                async with get_pool().acquire() as policy_conn:
                    reason = await reaction_reason(policy_conn, sid, row["system_message"], next_step_reason=reason)
            if reason:
                try:
                    card = await _nsp.return_to_card(sid, row["system_message"], reason)
                except Exception as exc:
                    logger.warning("deferred_next_step_card_failed error=%s", str(exc)[:160])
                    card = None
                confirmed = bool(card and card.get("id"))
                async with get_pool().acquire() as card_conn:
                    await card_conn.execute(
                        """UPDATE chat_deferred_reactions
                        SET status = $3,
                            error_message = $4,
                            claimed_by = NULL, lease_expires_at = NULL,
                            completed_at = CASE WHEN $3 IN ('cancelled', 'error') THEN NOW() ELSE NULL END,
                            updated_at = NOW()
                        WHERE id = $1 AND claimed_by = $2""",
                        uuid.UUID(row["id"]), _EXECUTION_OWNER_INSTANCE,
                        "cancelled" if confirmed else ("error" if row["attempts"] >= 8 else "pending"),
                        f"always_card: {reason} card={card['id']}"[:500] if confirmed
                        else f"return_to_card_failed: {reason}"[:500],
                    )
                continue
        async with get_pool().acquire() as guard_conn:
            stale_status = None if dedupe_key.startswith("ceo_followup:") else await _find_stale_approval_job_status(
                guard_conn, row["runner_job_id"], row["system_message"]
            )
            if stale_status is not None:
                await guard_conn.execute(
                    """
                    UPDATE chat_deferred_reactions
                    SET status = 'skipped_stale',
                        error_message = $3,
                        claimed_by = NULL,
                        lease_expires_at = NULL,
                        completed_at = NOW(),
                        updated_at = NOW()
                    WHERE id = $1 AND claimed_by = $2
                    """,
                    uuid.UUID(row["id"]),
                    _EXECUTION_OWNER_INSTANCE,
                    f"stale approval trigger: job status={stale_status}",
                )
        if stale_status is not None:
            logger.info(
                "deferred_reaction_skipped_stale job_id=%s job_status=%s deferred_id=%s",
                row["runner_job_id"] or _extract_runner_job_id(row["system_message"]),
                stale_status,
                row["id"],
            )
            continue
        if (
            (sid in _active_bg_tasks and not _active_bg_tasks[sid].done())
            or sid in _ai_reaction_active
        ):
            async with get_pool().acquire() as conn:
                await conn.execute(
                    """
                    UPDATE chat_deferred_reactions
                    SET status = 'pending',
                        attempts = GREATEST(attempts - 1, 0),
                        claimed_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = $1 AND claimed_by = $2
                    """,
                    uuid.UUID(row["id"]),
                    _EXECUTION_OWNER_INSTANCE,
                )
            continue

        message = row["system_message"]
        # 대표님이 명시 승인한 실행 지시는 종결 잡의 결과를 근거로 할 수 있다.
        # 자동 다음단계 제안만 재검증한다. 완료·실패 보고도 종결 잡을 가리키는 게 정상이다.
        if dedupe_key.startswith("next_step:") and not dedupe_key.startswith("next_step:approval:"):
            from app.services.deferred_reaction_freshness import annotate_or_skip

            async with get_pool().acquire() as fresh_conn:
                message, stale_reason = await annotate_or_skip(fresh_conn, message)
                if stale_reason is not None:
                    await fresh_conn.execute(
                        """
                        UPDATE chat_deferred_reactions
                        SET status = 'skipped_stale',
                            error_message = $3,
                            claimed_by = NULL,
                            lease_expires_at = NULL,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE id = $1 AND claimed_by = $2
                        """,
                        uuid.UUID(row["id"]),
                        _EXECUTION_OWNER_INSTANCE,
                        stale_reason,
                    )
            if stale_reason is not None:
                logger.info(
                    "deferred_reaction_skipped_stale id=%s reason=%s",
                    row["id"],
                    stale_reason,
                )
                continue

        ready.append({**dict(row), "system_message": message})

    # Concurrent notifications share one turn; every queue row and Ohvis task
    # retains its own completion and retry tracking.
    batches: Dict[str, list] = {}
    for row in ready:
        # Each instruction receives a dedicated turn rather than unrelated queue inputs.
        batch_key = row["id"] if str(row.get("dedupe_key") or "").startswith("ceo_followup:") else row["session_id"]
        # 순찰과 일반 알림을 한 실행에 합치면 출처와 권한 범위를 구분할 수 없다.
        if str(row["system_message"]).startswith(_patrol_guard.NOTICE_PREFIX):
            batch_key = row["id"]
        batches.setdefault(batch_key, []).append(row)
    for batch in batches.values():
        row = batch[0]
        sid = row["session_id"]
        message = "\n\n".join(item["system_message"] for item in batch)
        if (sid in _ai_reaction_active
                or (sid in _active_bg_tasks and not _active_bg_tasks[sid].done())):
            task = None
        else:
            task = await trigger_ai_reaction(
                sid,
                message,
                row["ohvis_task_id"] if len(batch) == 1 else None,
                _already_safe=True,
                _from_deferred_queue=True,
                _ohvis_reactions=[
                    {"task_id": item["ohvis_task_id"], "system_message": item["system_message"]}
                    for item in batch if item["ohvis_task_id"]
                ],
            )
        if task is None:
            async with get_pool().acquire() as conn:
                await conn.execute(
                    """
                    UPDATE chat_deferred_reactions
                    SET status = 'pending',
                        attempts = GREATEST(attempts - 1, 0),
                        claimed_by = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = ANY($1::uuid[]) AND claimed_by = $2
                    """,
                    [uuid.UUID(item["id"]) for item in batch],
                    _EXECUTION_OWNER_INSTANCE,
                )
            continue

        started += 1

        def _finish_deferred_reaction(
            _task, deferred_id=row["id"], claimed_attempts=row["attempts"]
        ):
            async def _persist_finish() -> None:
                try:
                    async with get_pool().acquire() as finish_conn:
                        if (
                            not _task.cancelled()
                            and _task.exception() is None
                            and _task.result() == _AUTO_REACTION_RETRY_MARKER
                        ):
                            # 모델 호출 전에 끝났으므로 claim 이 올린 attempts 를 돌려준다.
                            # 재시도 예산은 실제 모델 호출 직전에만 소모한다. 소유자 대신
                            # claim 시점의 attempts 로 막아, 그 사이 다른 슬롯이 다시 집은
                            # 행(attempts 가 더 큼)은 건드리지 않는다.
                            await finish_conn.execute(
                                """
                                UPDATE chat_deferred_reactions
                                SET status = 'pending',
                                    attempts = GREATEST(attempts - 1, 0),
                                    lease_expires_at = NULL,
                                    error_message = $3,
                                    updated_at = NOW()
                                WHERE id = $1 AND completed_at IS NULL
                                  AND status = 'claimed' AND attempts = $2
                                """,
                                uuid.UUID(deferred_id),
                                claimed_attempts,
                                _AUTO_REACTION_RETRY_MARKER,
                            )
                            return
                        await finish_conn.execute(
                            """
                            UPDATE chat_deferred_reactions
                            SET status = 'completed', completed_at = NOW(),
                                lease_expires_at = NULL, error_message = NULL, updated_at = NOW()
                            WHERE id = $1 AND completed_at IS NULL AND status = 'claimed'
                            """,
                            uuid.UUID(deferred_id),
                        )
                except Exception as finish_error:
                    logger.warning(
                        "deferred_reaction_finish_failed deferred=%s error=%s",
                        deferred_id[:8],
                        str(finish_error)[:160],
                    )

            _heartbeat_asyncio.create_task(_persist_finish())

        for item in batch:
            task.add_done_callback(
                lambda done, item=item, finish=_finish_deferred_reaction: finish(
                    done, item["id"], item["attempts"],
                )
            )
    return started


async def _consume_next_reaction(sid: str, msg: str) -> None:
    """큐에서 꺼낸 다음 AI 반응 메시지를 소비하는 헬퍼."""
    if not _is_local_active_api_slot():
        await _enqueue_deferred_reaction(sid, msg)
        _ai_reaction_active.pop(sid, None)
        return
    from app.services.tool_executor import current_chat_session_id
    from app.core.memory_recall import begin_fact_recall_turn
    begin_fact_recall_turn()
    current_chat_session_id.set(sid)
    try:
        await _consume_internal_reaction_stream(sid, msg)
        # message_count 보정
        try:
            from app.core.db_pool import get_pool
            pool = get_pool()
            async with pool.acquire() as _conn:
                await _conn.execute(
                    "UPDATE chat_sessions SET message_count = "
                    "(SELECT COUNT(*) FROM chat_messages WHERE session_id = $1), "
                    "updated_at = NOW() WHERE id = $1",
                    uuid.UUID(sid),
                )
        except Exception as _mc_err:
            logger.warning(f"_consume_next_reaction: message_count update failed session={str(sid)[:8]}: {_mc_err}")
    except _AutoReactionModelLookupError as e:
        logger.warning(f"trigger_ai_reaction_queue model lookup failed session={str(sid)[:8]}: {e}")
        try:
            await _enqueue_deferred_reaction(sid, msg)
        except Exception as enqueue_error:
            logger.error(
                "auto_reaction_model_lookup_requeue_failed session=%s error=%s",
                str(sid)[:8], str(enqueue_error)[:160],
            )
    except Exception as e:
        logger.warning(f"trigger_ai_reaction_queue error session={str(sid)[:8]}: {e}")
    finally:
        _ai_reaction_active.pop(sid, None)
        # 큐에 대기 중인 트리거가 있으면 다음 것 처리
        if sid in _ai_reaction_queue and _ai_reaction_queue[sid]:
            next_msg = _ai_reaction_queue[sid].pop(0)
            if not _ai_reaction_queue[sid]:
                del _ai_reaction_queue[sid]
            if not _is_local_active_api_slot():
                await _enqueue_deferred_reaction(sid, next_msg)
            else:
                _ai_reaction_active[sid] = _time.time()
                import asyncio as _aio
                loop = _aio.get_running_loop()
                loop.create_task(_consume_next_reaction(sid, next_msg))


def _safe_reaction_message(session_id: str, system_message: str) -> str:
    """Apply the same automatic-trigger guard to direct and durable delivery."""
    return (
        system_message + "\n\n"
        "⚠️ 이 메시지는 자동 트리거입니다.\n"
        "**금지 도구** (무한 루프 방지): delegate_to_agent, pipeline_c_start, spawn_subagent, spawn_parallel_subagents\n"
        "**허용 도구** (진단·조치용): run_remote_command, check_task_status, read_task_logs, "
        "terminate_task, health_check, query_database, read_remote_file 등 읽기/진단 도구는 자유롭게 사용하세요.\n"
        "오류가 발생했으면 도구로 원인을 직접 확인하고, 가능한 한 자율적으로 조치하세요.\n\n"
        "**배포 완료 보고 시 필수 규칙:**\n"
        "- 도구를 호출하지 않고 수치(건수/개수)를 보고하는 것은 금지. 반드시 query_database/run_remote_command로 실측.\n"
        "- '정상 완료'라고 보고하려면 최소 health_check 또는 docker ps로 실제 확인 필수.\n"
        "- 배포가 실제로 운영에 반영된(배포 완료/switched) 알림이고 화면·프론트 변경이 포함되면 "
        "capture_screenshot 또는 browser_snapshot으로 대상 화면 근거를 남긴 뒤에만 '정상/반영 완료'라고 보고한다(필수).\n"
        "- 화면 캡처/로그인이 실패하면 ①HTTP 상태코드 ②API health ③컨테이너/프로세스 확인 순으로 폴백하고 "
        "\"⚠️ 브라우저 E2E 미실행, API 검증으로 대체\"라고 명시한다.\n"
        "- PUSH_ONLY(빌드·배포 건너뜀) 알림은 운영 미반영이므로 \"⚠️ 화면 미검증(배포 전)\"이라고 명시하고 "
        "'반영됨/정상'이라고 쓰지 않는다.\n\n"
        f"[현재 세션 ID: {session_id}]\n"
        "pipeline_runner_submit / pipeline_runner_submit_batch / check_task_status 호출 시 "
        "서버가 현재 채팅 세션을 자동 주입합니다. "
        "사용자에게 session_id를 다시 요구하지 말고 현재 채팅 기준으로 진행하세요."
    )


async def trigger_ai_reaction(
    session_id: str,
    system_message: str,
    ohvis_task_id: str = None,
    _already_safe: bool = False,
    _from_deferred_queue: bool = False,
    _ohvis_reactions: Optional[List[Dict[str, str]]] = None,
) -> Optional[_heartbeat_asyncio.Task]:
    """
    채팅방에 시스템 사용자 메시지를 삽입한 후 AI가 자동 반응하도록 트리거.
    Pipeline Runner / delegate_to_agent 완료 후 AI가 결과를 확인·조치하게 함.

    동작:
    1. 재귀 호출 방지 (같은 세션에서 이미 반응 중이면 큐잉)
    2. send_message_stream()을 백그라운드에서 소비 → AI 응답 생성 + DB 저장

    주의: [시스템] 접두사 메시지에 대해 AI가 다시 delegate_to_agent를 호출하면
    무한 루프가 될 수 있으므로, 재귀 방지 플래그로 차단함.
    """
    import asyncio as _asyncio

    # TTL 기반 만료: 5분 이상 된 항목 자동 정리 (크래시 잔류 방지)
    now = _time.time()
    expired = [k for k, v in _ai_reaction_active.items() if now - v > 300]
    for k in expired:
        _ai_reaction_active.pop(k, None)
        _ai_reaction_queue.pop(k, None)

    # 시스템 메시지에 작업 재실행 도구만 금지 (무한 루프 방지), 진단 도구는 허용
    safe_message = system_message if _already_safe else _safe_reaction_message(
        session_id, system_message,
    )

    if not _is_local_active_api_slot():
        await _enqueue_deferred_reaction(session_id, safe_message, ohvis_task_id)
        return None

    if await _defer_automatic_input_for_protected_turn(
        session_id, safe_message, "auto_reaction", ohvis_task_id=ohvis_task_id,
        already_queued=_from_deferred_queue,
    ):
        return None

    if await _session_has_live_execution(session_id):
        if not _from_deferred_queue:
            await _enqueue_deferred_reaction(session_id, safe_message, ohvis_task_id)
        logger.info(
            "trigger_ai_reaction_deferred_live_execution session=%s source=%s",
            session_id[:8],
            "deferred_queue" if _from_deferred_queue else "direct",
        )
        return None

    # P0 FIX: CEO의 최근 지시에 대한 응답이 미완료(interrupted/retrying)인 경우,
    # 시스템 자동 트리거 응답이 새 버블로 나타나 '이전 응답 복제' 현상을 유발한다.
    # 이 경우 deferred 큐로 보내 CEO 응답이 완료된 뒤 처리한다.
    try:
        async with get_pool().acquire() as _chk_conn:
            _recent_unanswered = await _chk_conn.fetchval(
                """
                SELECT TRUE FROM chat_turn_executions
                WHERE session_id = $1
                  AND status IN ('interrupted', 'retrying')
                  AND completed_at > NOW() - INTERVAL '3 minutes'
                  AND actual_model IS NOT NULL
                LIMIT 1
                """,
                uuid.UUID(str(session_id)),
            )
            if _recent_unanswered and not _instruction_followup_ids(safe_message):
                _defer_key = str(session_id)
                _cnt = _deferred_consecutive_count.get(_defer_key, 0) + 1
                _deferred_consecutive_count[_defer_key] = _cnt
                if _cnt > _DEFERRED_MAX_CONSECUTIVE:
                    logger.warning(
                        "deferred_loop_auto_stop session=%s consecutive=%s — needs_ceo_approval",
                        session_id[:8], _cnt,
                    )
                    try:
                        await _chk_conn.execute(
                            """UPDATE chat_deferred_reactions
                               SET status = 'failed',
                                   error_message = 'deferred_loop_auto_stop_ceo_gate',
                                   updated_at = NOW()
                               WHERE session_id = $1
                                 AND COALESCE(dedupe_key, '') NOT LIKE 'ceo_followup:%'
                                 AND status IN ('pending', 'claimed')""",
                            uuid.UUID(_defer_key),
                        )
                    except Exception:
                        pass
                    _deferred_consecutive_count.pop(_defer_key, None)
                    return None
                if not _from_deferred_queue:
                    await _enqueue_deferred_reaction(session_id, safe_message, ohvis_task_id)
                logger.info(
                    "trigger_ai_reaction_deferred_recent_interrupted session=%s count=%s/%s",
                    session_id[:8], _cnt, _DEFERRED_MAX_CONSECUTIVE,
                )
                return None
    except Exception as _chk_err:
        logger.warning("trigger_ai_reaction_interrupted_check_failed session=%s: %s", session_id[:8], str(_chk_err)[:120])

    _deferred_consecutive_count.pop(str(session_id), None)

    # 🆕 CEO의 SSE 스트리밍(with_background_completion) 실행 중이면 큐잉 (CEO 작업 중단 금지)
    if session_id in _active_bg_tasks and not _active_bg_tasks[session_id].done():
        if session_id not in _ai_reaction_queue:
            _ai_reaction_queue[session_id] = []
        q = _ai_reaction_queue[session_id]
        if len(q) >= _AI_REACTION_MAX_QUEUE:
            q.pop(0)
        q.append(safe_message)
        logger.info(f"trigger_ai_reaction: deferred (bg_task active) session={session_id[:8]}... queue_size={len(q)}")
        return

    # 이미 이 세션에서 AI 반응이 진행 중이면 큐에 추가
    if session_id in _ai_reaction_active:
        if session_id not in _ai_reaction_queue:
            _ai_reaction_queue[session_id] = []
        q = _ai_reaction_queue[session_id]
        if len(q) >= _AI_REACTION_MAX_QUEUE:
            dropped = q.pop(0)  # noqa: F841
            logger.warning(f"trigger_ai_reaction: queue full, dropped oldest for session={session_id[:8]}...")
        q.append(safe_message)
        logger.info(f"trigger_ai_reaction: queued (active) session={session_id[:8]}... queue_size={len(q)}")
        return

    _ai_reaction_active[session_id] = now

    # ContextVar 설정 (백그라운드 task에서도 session_id 사용 가능하도록)
    from app.services.tool_executor import current_chat_session_id
    from app.core.memory_recall import begin_fact_recall_turn
    begin_fact_recall_turn()
    current_chat_session_id.set(session_id)

    completion_targets: Dict[str, str] = {}
    for item in _ohvis_reactions or []:
        task_id = item["task_id"]
        previous = completion_targets.get(task_id)
        completion_targets[task_id] = (
            previous + "\n\n" + item["system_message"] if previous else item["system_message"]
        )
    if ohvis_task_id and ohvis_task_id not in completion_targets:
        completion_targets[ohvis_task_id] = system_message

    async def _consume_stream() -> Optional[str]:
        _reaction_summary = ""
        _trigger_execution_id: Optional[str] = None
        _retry_scheduled = False
        _reaction_validation: Dict[str, Any] = {
            "valid": False,
            "reason": "reaction_not_completed",
        }
        try:
            _trigger_execution_id = await _consume_internal_reaction_stream(
                session_id,
                safe_message,
                already_queued=_from_deferred_queue,
            )
            # message_count 보정 + P1-2 AI 반응 텍스트 조회 (task_card용)
            try:
                async with get_pool().acquire() as _conn:
                    await _conn.execute(
                        "UPDATE chat_sessions SET message_count = "
                        "(SELECT COUNT(*) FROM chat_messages WHERE session_id = $1), "
                        "updated_at = NOW() WHERE id = $1",
                        uuid.UUID(session_id),
                    )
                    _completion = await _load_auto_reaction_completion(
                        _conn,
                        _trigger_execution_id,
                    )
                    if _completion:
                        _candidate = str(_completion.get("content") or "")
                        _alignment = _assess_auto_reaction_alignment(
                            system_message,
                            _candidate,
                        )
                        _reaction_validation = {
                            **_alignment,
                            "execution_id": _completion.get("execution_id"),
                            "assistant_message_id": _completion.get("assistant_message_id"),
                            "execution_status": _completion.get("status"),
                            "current_user_included": bool(_completion.get("current_user_included")),
                            "current_user_is_last": bool(_completion.get("current_user_is_last")),
                            "current_user_in_llm": bool(_completion.get("current_user_in_llm")),
                            "current_user_is_last_llm": bool(_completion.get("current_user_is_last_llm")),
                        }
                        _reaction_validation["valid"] = bool(
                            _completion.get("status") == "completed"
                            and _completion.get("assistant_message_id")
                            and _reaction_validation["current_user_included"]
                            and _reaction_validation["current_user_is_last"]
                            and _reaction_validation["current_user_in_llm"]
                            and _reaction_validation["current_user_is_last_llm"]
                            and _alignment.get("aligned")
                        )
                        if _reaction_validation["valid"]:
                            _reaction_validation["reason"] = "validated"
                            _reaction_summary = _candidate[:2000]
                        else:
                            _reaction_validation["reason"] = "semantic_completion_gate_failed"
                    else:
                        _reaction_validation = {
                            "valid": False,
                            "reason": "exact_execution_completion_not_found",
                            "execution_id": _trigger_execution_id,
                        }
            except Exception as _mc_err:
                logger.warning(f"trigger_ai_reaction: post_stream_update failed session={session_id[:8]}: {_mc_err}")
        except _AutoReactionDeferred:
            # A deferred claim is returned to pending instead of being completed
            # without a model call. Direct callers already persisted the input.
            _retry_scheduled = True
        except _AutoReactionModelLookupError as e:
            logger.warning(f"trigger_ai_reaction model lookup failed session={session_id}: {e}")
            if _from_deferred_queue:
                _retry_scheduled = True
            else:
                try:
                    await _enqueue_deferred_reaction(session_id, safe_message, ohvis_task_id)
                    _retry_scheduled = True
                except Exception as enqueue_error:
                    logger.error(
                        "auto_reaction_model_lookup_requeue_failed session=%s error=%s",
                        session_id[:8], str(enqueue_error)[:160],
                    )
        except Exception as e:
            logger.warning(f"trigger_ai_reaction error session={session_id}: {e}")
        finally:
            _ai_reaction_active.pop(session_id, None)
            # OHVIS 3-Tier: trigger 완료 후 ohvis_tasks 갱신 + 아티팩트 카드 (AI 반응 내용 포함)
            # 모델 조회 실패로 재시도가 예약됐으면 재시도가 이 태스크를 마무리한다.
            for target_id, target_message in completion_targets.items():
                if _retry_scheduled:
                    continue
                target_validation = dict(_reaction_validation)
                if (_reaction_summary and target_validation.get("valid")
                        and target_message != system_message):
                    target_alignment = _assess_auto_reaction_alignment(target_message, _candidate)
                    target_validation.update(target_alignment)
                    target_validation["valid"] = bool(target_alignment.get("aligned"))
                    if not target_validation["valid"]:
                        target_validation["reason"] = "individual_reaction_alignment_failed"
                try:
                    from app.services.ohvis_task_manager import complete_task as _otm_done
                    if _reaction_summary and target_validation.get("valid"):
                        await _otm_done(target_id, status="done",
                                        result={"ai_reaction": _reaction_summary,
                                                "validation": target_validation},
                                        ohvis_judgement=_reaction_summary[:500])
                    else:
                        await _otm_done(
                            target_id,
                            status="error",
                            result={"validation": target_validation},
                            ohvis_judgement=(
                                "오비스 자동 확인 실패 — 현재 지시가 프롬프트에 결합되고 "
                                "정확한 execution의 관련 응답으로 완료됐는지 검증하지 못했습니다"
                            ),
                        )
                except Exception as _otm_e:
                    logger.warning("ohvis_task_complete_failed: %s", _otm_e)
            # 큐에 대기 중인 트리거가 있으면 다음 것 처리
            if session_id in _ai_reaction_queue and _ai_reaction_queue[session_id]:
                next_msg = _ai_reaction_queue[session_id].pop(0)
                if not _ai_reaction_queue[session_id]:
                    del _ai_reaction_queue[session_id]
                if not _is_local_active_api_slot():
                    await _enqueue_deferred_reaction(session_id, next_msg)
                else:
                    _ai_reaction_active[session_id] = _time.time()
                    loop = _asyncio.get_running_loop()
                    loop.create_task(_consume_next_reaction(session_id, next_msg))
        return _AUTO_REACTION_RETRY_MARKER if _retry_scheduled else None

    try:
        loop = _asyncio.get_running_loop()
        task = loop.create_task(_consume_stream())
        logger.info(f"trigger_ai_reaction: triggered for session={session_id[:8]}...")
        return task
    except RuntimeError:
        _ai_reaction_active.pop(session_id, None)
        logger.error("trigger_ai_reaction: no running event loop")
        return None


async def _analyze_videos_with_gemini(
    video_attachments: list,
    user_prompt: str,
) -> list:
    """
    동영상 파일 목록을 Gemini 2.0 Flash API로 분석.
    base64 인라인 데이터 방식 (최대 20MB).

    Returns:
        list of {name, analysis} 딕셔너리
    """
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    import os
    import base64 as _b64

    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY", "")
    if not api_key:
        logger.warning("[VIDEO] GOOGLE_API_KEY not set — skipping video analysis")
        return []

    results = []
    try:
        from google import genai as genai_sdk
        from google.genai import types as genai_types

        client = genai_sdk.Client(api_key=api_key)

        for att in video_attachments:
            file_name = att.get("name", "video")
            media_type = att.get("media_type", "video/mp4")
            raw_b64 = att.get("base64", "")
            if not raw_b64:
                continue

            try:
                video_bytes = _b64.b64decode(raw_b64)
                analysis_prompt = (
                    f"다음 동영상을 분석해주세요. 사용자 요청: {user_prompt}\n"
                    "동영상의 주요 내용, 장면, 텍스트, 중요한 시각 정보를 한국어로 상세히 설명해주세요."
                )
                response = client.models.generate_content(
                    model=_mr.role_scalar("gemini_media_model"),
                    contents=[
                        genai_types.Part.from_bytes(data=video_bytes, mime_type=media_type),
                        analysis_prompt,
                    ],
                )
                analysis_text = response.text or "(분석 결과 없음)"
                results.append({"name": file_name, "analysis": f"[동영상 분석: {file_name}]\n{analysis_text}"})
                logger.info(f"[VIDEO] Gemini analyzed '{file_name}': {len(analysis_text)} chars")
            except Exception as e:
                logger.error(f"[VIDEO] Gemini analysis failed for '{file_name}': {e}")
                results.append({"name": file_name, "analysis": f"[동영상: {file_name}] (Gemini 분석 실패: {e})"})

    except ImportError:
        logger.warning("[VIDEO] google-genai not installed — skipping video analysis")
    except Exception as e:
        logger.error(f"[VIDEO] Gemini client error: {e}")

    return results


async def _analyze_images_with_gemini(
    image_contents: list,
    user_prompt: str,
) -> list:
    """이미지 파일 목록을 Gemini Flash API로 분석하여 텍스트 설명 반환.
    NOTE: 채팅 API 경로에서는 더 이상 호출되지 않음 (AADS-214).
    CLI Relay는 content_blocks + --input-format stream-json으로 이미지 직접 전달 가능.
    현재 이 함수는 외부에서 직접 이미지 분석이 필요한 경우를 위해 보존."""
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    import os
    import base64 as _b64

    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY", "")
    if not api_key:
        logger.warning("[VISION-PRE] GOOGLE_API_KEY not set — skipping image analysis")
        return []

    results = []
    try:
        from google import genai as genai_sdk
        from google.genai import types as genai_types

        client = genai_sdk.Client(api_key=api_key)

        for img in image_contents:
            file_name = img.get("name", "image")
            media_type = img.get("media_type", "image/jpeg")
            raw_b64 = img.get("base64_data", "")
            if not raw_b64:
                continue

            try:
                img_bytes = _b64.b64decode(raw_b64)
                analysis_prompt = (
                    f"다음 이미지를 분석해주세요. 사용자 요청: {user_prompt}\n"
                    "이미지의 내용, 텍스트, UI 요소, 에러 메시지, 차트/그래프, 중요한 시각 정보를 한국어로 상세히 설명해주세요. "
                    "코드나 에러가 보이면 정확히 옮겨 적어주세요."
                )
                response = client.models.generate_content(
                    model=_mr.role_scalar("gemini_media_model"),
                    contents=[
                        genai_types.Part.from_bytes(data=img_bytes, mime_type=media_type),
                        analysis_prompt,
                    ],
                )
                analysis_text = response.text or "(분석 결과 없음)"
                results.append({"name": file_name, "analysis": f"[이미지 분석: {file_name}]\n{analysis_text}"})
                logger.info(f"[VISION-PRE] Gemini analyzed '{file_name}': {len(analysis_text)} chars")
            except Exception as e:
                logger.error(f"[VISION-PRE] Gemini analysis failed for '{file_name}': {e}")
                results.append({"name": file_name, "analysis": f"[이미지: {file_name}] (Gemini 분석 실패: {e})"})

    except ImportError:
        logger.warning("[VISION-PRE] google-genai not installed — skipping image analysis")
    except Exception as e:
        logger.error(f"[VISION-PRE] Gemini client error: {e}")

    return results


async def process_files_for_claude(files: list) -> list:
    """파일 데이터 목록을 Claude API content 배열 형식으로 변환.

    Args:
        files: [{"filename": str, "data": bytes, "mime_type": str}, ...]
    Returns:
        Claude API content blocks 리스트
    """
    import base64 as b64
    content_parts = []
    for file_data in files:
        filename = file_data.get("filename", "unknown")
        data = file_data.get("data", b"")
        mime_type = file_data.get("mime_type", "application/octet-stream")

        if mime_type.startswith("image/"):
            content_parts.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime_type,
                    "data": b64.b64encode(data).decode(),
                },
            })
        elif mime_type == "application/pdf":
            try:
                import pdfplumber
                import io
                with pdfplumber.open(io.BytesIO(data)) as pdf:
                    text = "\n".join(page.extract_text() or "" for page in pdf.pages)
                content_parts.append({"type": "text", "text": f"[PDF: {filename}]\n{text[:10000]}"})
            except Exception as e:
                content_parts.append({"type": "text", "text": f"[첨부파일: {filename} - PDF 추출 실패: {e}]"})
        elif Path(filename).suffix.lower() in (".xlsx", ".xls"):
            try:
                import openpyxl
                import io
                wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
                sheets_text = []
                for sheet_name in wb.sheetnames:
                    ws = wb[sheet_name]
                    rows = []
                    for row in ws.iter_rows(values_only=True):
                        rows.append(",".join(str(cell) if cell is not None else "" for cell in row))
                    sheets_text.append(f"[시트: {sheet_name}]\n" + "\n".join(rows))
                wb.close()
                text = "\n\n".join(sheets_text)
                content_parts.append({"type": "text", "text": f"[엑셀: {filename}]\n```csv\n{text[:15000]}\n```"})
            except Exception as e:
                content_parts.append({"type": "text", "text": f"[첨부파일: {filename} - 엑셀 추출 실패: {e}]"})
        elif Path(filename).suffix.lower() in (".xlsx", ".xls"):
            try:
                import openpyxl
                import io
                wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
                sheets_text = []
                for sheet_name in wb.sheetnames:
                    ws = wb[sheet_name]
                    rows = []
                    for row in ws.iter_rows(values_only=True):
                        rows.append(",".join(str(cell) if cell is not None else "" for cell in row))
                    sheets_text.append(f"[시트: {sheet_name}]\n" + "\n".join(rows))
                wb.close()
                text = "\n\n".join(sheets_text)
                content_parts.append({"type": "text", "text": f"[엑셀: {filename}]\n```csv\n{text[:15000]}\n```"})
            except Exception as e:
                content_parts.append({"type": "text", "text": f"[첨부파일: {filename} - 엑셀 추출 실패: {e}]"})
        elif mime_type.startswith("text/") or Path(filename).suffix.lower() in (
            ".py", ".js", ".ts", ".md", ".txt", ".json", ".yaml", ".yml", ".csv",
            ".tsx", ".jsx", ".sh", ".sql", ".go", ".rs", ".java", ".c", ".cpp",
        ):
            try:
                text = data.decode("utf-8", errors="replace")
                content_parts.append({"type": "text", "text": f"[파일: {filename}]\n```\n{text[:10000]}\n```"})
            except Exception:
                content_parts.append({"type": "text", "text": f"[첨부파일: {filename}]"})
        else:
            content_parts.append({"type": "text", "text": f"[첨부파일: {filename} ({mime_type})]"})
    return content_parts


async def process_video_with_gemini(file_data: dict, user_message: str) -> str:
    """동영상 raw bytes를 Gemini Flash로 분석하여 텍스트 반환.

    Args:
        file_data: {"filename": str, "data": bytes, "mime_type": str}
        user_message: 사용자 메시지 (분석 컨텍스트)
    Returns:
        분석 결과 텍스트
    """
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    import base64 as _b64
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY", "")
    if not api_key:
        return f"[동영상 분석 실패: GOOGLE_API_KEY 미설정 — {file_data.get('filename', 'video')}]"
    try:
        import google.generativeai as genai
        import tempfile, time
        genai.configure(api_key=api_key)
        suffix = Path(file_data.get("filename", "video.mp4")).suffix or ".mp4"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
            f.write(file_data["data"])
            tmp_path = f.name
        video_file = genai.upload_file(path=tmp_path)
        while video_file.state.name == "PROCESSING":
            await _heartbeat_asyncio.sleep(2)
            video_file = genai.get_file(video_file.name)
        model_g = genai.GenerativeModel(_mr.role_scalar("gemini_media_model"))
        response = model_g.generate_content(
            [video_file, user_message or "이 동영상의 내용을 분석하고 설명해주세요."]
        )
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        return f"[동영상 분석 결과 (Gemini Flash) — {file_data.get('filename', 'video')}]\n{response.text}"
    except Exception as e:
        logger.error(f"[VIDEO_RAW] Gemini error: {e}")
        return f"[동영상 분석 실패: {str(e)}]"


@_track_generation_stream
async def send_message_stream(
    session_id: str,
    content: str,
    attachments: Optional[List[Any]] = None,
    model_override: Optional[str] = None,
    response_mode: Optional[str] = None,
    intent_override: Optional[str] = None,
    uploaded_files: Optional[List[Any]] = None,
    reply_to_id: Optional[str] = None,
    branch_id: Optional[str] = None,
    branch_point_msg_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    client_env: Optional[Dict[str, Any]] = None,
    *,
    fact_input_is_human: bool = False,
) -> AsyncGenerator[str, None]:
    """
    AADS-185: 3계층 Context Engineering + IntentRouter + ModelSelector + Tool Use 루프.
    SSE 청크: data: {"type": "delta"|"thinking"|"tool_use"|"tool_result"|"done"|"error", ...}
    """
    if await _defer_automatic_input_for_protected_turn(session_id, content, intent_override):
        yield f'data: {json.dumps({"type": "deferred", "reason": "ceo_instruction_guard"})}\n\n'
        return
    _followup_prompt = content
    _followup_ids = _instruction_followup_ids(_followup_prompt) if intent_override else []
    await _mr.ensure_loaded()  # 루프 비차단 선적재(동기 role_* 조회 전)
    _reconciliation_request_override = model_override
    _reconciliation_intent_override = intent_override
    from app.services.llm_model_reconciliation import observe_compilation

    response_mode = _normalize_response_mode(response_mode)
    if response_mode == _RESPONSE_MODE_FAST and _requires_quality_response_mode(content, intent_override):
        response_mode = _RESPONSE_MODE_QUALITY
    # AADS-186C: Langfuse 트레이스 시작
    _lf_trace = create_trace(
        name="chat_turn",
        session_id=session_id,
        user_id="CEO",
        input_data={"content": content[:500], "model_override": model_override, "response_mode": response_mode},
    )
    _lf_span_intent = None
    _lf_span_llm = None
    # 구간 계측. 2026-09-14 대표님 질문("왜 즉시 응답이 안 되지")에 답하려
    # 로그를 뒤졌는데 **계측 자체가 없었다.** 못 재는 구간은 고칠 수도 없다.
    from app.services.turn_timing import TurnTimer

    _timer = TurnTimer(session_id)
    _trace_start_time = __import__("time").monotonic()
    def _response_duration_sec() -> float:
        return round(__import__("time").monotonic() - _trace_start_time, 3)
    _todo_context_token = _current_todo_context.set(None)
    _todo_context_token_mid: Any = None  # AADS: L5246 set() 토큰 추적 (역순 reset용)
    # 모든 모드에서 명시적으로 설정한다 — 같은 Context 에 남은 이전 턴의 plan 값이 새 턴에 새지 않게 한다.
    _plan_mode_token = _plan_mode_guard.set_response_mode(response_mode)
    _patrol_token = _patrol_guard.bind_turn(content, intent_override, session_id)
    _role_turn_token = _session_token = _tenant_token = _execution_token = None

    try:
        from app.services.tool_executor import current_chat_session_id, current_tenant_id, resolve_bound_tenant_id
        from app.services.tool_executor import current_chat_turn
        _role_turn_token = current_chat_turn.set(True)
        from app.core.memory_recall import begin_fact_recall_turn
        begin_fact_recall_turn()
        _session_token = current_chat_session_id.set(session_id)
        if not tenant_id and _session_role_guard.candidate(session_id):
            # 자동 반응 등 다른 턴에서 상속받은 테넌트로 대상 세션을 판정하지 않는다.
            resolved_tenant_id = (await _session_role_guard.lookup_identity(session_id)).tenant_id
        else:
            resolved_tenant_id = tenant_id or await resolve_bound_tenant_id(explicit_session_id=session_id)
        _tenant_token = current_tenant_id.set(resolved_tenant_id or "")
        _supervisor = _session_role_guard.restricted(resolved_tenant_id, session_id, chat_turn=True)
        tenant_scope: Optional[Dict[str, Any]] = None
        if resolved_tenant_id:
            try:
                async with get_pool().acquire() as _tenant_conn:
                    _tenant_row = await _tenant_conn.fetchrow(
                        """
                        SELECT id::text, slug, name, kind, status
                          FROM tenants
                         WHERE id = $1::uuid
                           AND deleted_at IS NULL
                        """,
                        resolved_tenant_id,
                    )
                tenant_scope = dict(_tenant_row) if _tenant_row else None
            except Exception as _tenant_scope_err:
                logger.warning(
                    "tenant_scope_lookup_failed session=%s tenant_id=%s error=%s",
                    session_id[:8],
                    str(resolved_tenant_id)[:8],
                    str(_tenant_scope_err)[:160],
                )

        from app.core.interrupt_queue import set_streaming, has_pending_interrupts, pop_pending_interrupts
        set_streaming(session_id, True)
        # A completed snapshot is intentionally retained for reconnects, but it
        # belongs to the previous turn.  Clear it synchronously before the first
        # heartbeat so status polling cannot finalize the new optimistic bubble
        # with the previous answer.
        _begin_streaming_turn_state(session_id)
        sid = uuid.UUID(session_id)
        sid_short = session_id[:8]  # 로깅용 축약 (str 보장 — sid[:8] 직접 사용 금지)
        logger.info(
            "chat_response_mode_selected session=%s mode=%s model_override=%s",
            sid_short,
            response_mode,
            model_override or "-",
        )
        _html_context_state = await get_html_edit_context_state(session_id, content)
        _artifact_chain_kwargs = {
            "parent_artifact_id": _html_context_state.get("parent_artifact_id"),
            "edit_intent": _html_context_state.get("edit_intent", False),
        }

        # SSE 재연결 프로토콜: execution_id 준비 전 임시 stream_id 생성
        _stream_id = str(uuid.uuid4())[:8]
        _execution_id_str: Optional[str] = None
        _saved_user_message_id: Optional[uuid.UUID] = None
        _recovered_interrupt_ids: list[uuid.UUID] = []

        # ★ EARLY SSE: DB/첨부파일 처리 전 즉시 HTTP 응답 시작 — 버블 지연 150~500ms 해소
        yield f'data: {json.dumps({"type": "heartbeat"})}\n\n'

        # OHVIS Tier 1 즉시 수신: intent 분류 전 키워드 기반 빠른 피드백
        _early_plan_emitted = False
        _INSTANT_ACK_KEYWORDS = (
            "수정", "배포", "구현", "분석", "보고", "점검", "조치", "개선",
            "실행", "커밋", "푸시", "이어서", "진행해", "해줘", "만들어",
            "확인하고", "시켜", "작업", "리팩", "마이그", "테스트",
        )
        if not intent_override and len(content) > 2 and any(kw in content for kw in _INSTANT_ACK_KEYWORDS):
            _ack_msg = "✅ 요청을 수신했습니다. 분석 및 도구 준비 중..."
            yield f'data: {json.dumps({"type": "task_plan", "content": _ack_msg})}\n\n'
            _early_plan_emitted = True
            logger.info("ohvis_tier1_early_ack session=%s content_len=%d", session_id[:8], len(content))

        # AADS-FIX: 이전 턴에서 미소비된 인터럽트를 현재 user 메시지 앞에 주입
        if not _followup_ids and has_pending_interrupts(session_id):
            _pending = pop_pending_interrupts(session_id)
            _pending_text = "\n".join(f"[이전 추가 지시] {p['content']}" for p in _pending)
            content = f"{_pending_text}\n\n{content}"
            logger.info(f"[PENDING_INTERRUPT] session={session_id[:8]} injected={len(_pending)} items")

        promoted_content = _promote_turn_quoted_instruction(
            content, _followup_prompt, intent_override, fact_input_is_human, _followup_ids,
        )
        if promoted_content != content:
            content = promoted_content
            logger.info("actionable_quoted_instruction_promoted session=%s", session_id[:8])

        # 1. 첨부파일 처리 — Ephemeral Document Context (#파일맥락보호)
        #    파일 전문은 content에 넣지 않고 Layer D로 현재 턴에만 주입.
        #    히스토리에는 참조 요약만 저장하여 컨텍스트 낭비 방지.
        _ephemeral_doc_context = ""
        _vision_images: list = []  # Claude Vision API용 이미지 content blocks
        _vision_names: list = []  # _vision_images 와 같은 순서의 파일명 (제외 안내용)
        from app.core.document_context import summarize_attachments_for_log as _att_log
        logger.info(f"[ATTACH] session={session_id[:8]} attachments={_att_log(attachments)}")
        if attachments:
            from app.core.document_context import (
                extract_file_contents,
                build_vision_blocks,
                build_ephemeral_document_layer,
                build_file_reference_summary,
                image_ext_from_media_type,
            )
            _file_contents = extract_file_contents(attachments)
            _readable_count = sum(1 for f in _file_contents if f.get("readable"))
            _total_tokens = sum(f["tokens"] for f in _file_contents)
            logger.info(f"[ATTACH] extracted {_readable_count} files, ~{_total_tokens} tokens")

            # Vision: 이미지 파일 추출 → Claude Vision API content blocks 구성
            # 포맷 변환(bmp/tiff→png)·5MB 초과 리샘플·중복 제거는
            # build_vision_blocks 한 곳에 모아 둔다 (AADS-VISION-UNIFY).
            _new_vision = build_vision_blocks(_file_contents)
            _vision_images.extend(_new_vision)
            _cand_names = [
                f.get("name") for f in _file_contents
                if f.get("is_image") and f.get("readable", True) and f.get("base64_data")
            ]
            _vision_names.extend(
                _cand_names if len(_cand_names) == len(_new_vision) else [None] * len(_new_vision)
            )
            if _vision_images:
                logger.info(f"[VISION] {len(_vision_images)} image(s) extracted for Vision API")

            # 붙여넣은 인라인 이미지 → 디스크/chat_files 저장 (응답 재개·재조회용).
            # 이번 턴 vision 은 위에서 이미 base64 로 만들었으므로 저장 실패가 턴을 막지 않는다.
            _pasted_saved = await _persist_inline_image_attachments(session_id, attachments)
            for _pi, _pinfo in _pasted_saved.items():
                if _pi < len(_file_contents):
                    _pe_entry = _file_contents[_pi]
                    _pe_entry["file_id"] = _pinfo["file_id"]
                    _pe_entry["name"] = _pinfo["name"]
                    _pe_entry["ext"] = (
                        image_ext_from_media_type(_pinfo["media_type"]) or _pe_entry.get("ext", "")
                    )

            # file_id 기반 첨부파일 처리 (디스크 저장 파일 → Vision)
            for att in attachments:
                if isinstance(att, dict) and att.get("file_id"):
                    try:
                        _vblock = await _load_chat_file_vision_block(att["file_id"])
                        if _vblock:
                            _vision_images.append(_vblock)
                            _vision_names.append(att.get("name") or att["file_id"][:8])
                            logger.info(f"[VISION] file_id={att['file_id'][:8]} loaded from disk")
                    except Exception as _fe:
                        logger.warning(f"[VISION] file_id load failed: {_fe}")

            # Gemini: 동영상 파일 → Gemini 2.0 Flash 분석 후 텍스트로 변환
            _video_attachments = [a for a in attachments if isinstance(a, dict) and a.get("type") == "video" and a.get("base64")]
            if _video_attachments:
                _video_texts = await _analyze_videos_with_gemini(_video_attachments, content)
                for _vt in _video_texts:
                    _file_contents.append({
                        "name": _vt["name"],
                        "path": "",
                        "ext": "",
                        "content": _vt["analysis"],
                        "tokens": len(_vt["analysis"]) // 4,
                        "readable": True,
                        "error": None,
                    })
                logger.info(f"[VIDEO] {len(_video_attachments)} video(s) analyzed via Gemini API")

            # 이미지는 Claude Vision(content_blocks → --input-format stream-json)으로 직접 전달됨.
            # Gemini 전처리 불필요 — 제거 (AADS-214, 2026-04-05)

            # Layer D: 현재 턴에만 주입될 전문 컨텍스트 (텍스트 파일만)
            _ephemeral_doc_context = build_ephemeral_document_layer(_file_contents)

            # 히스토리에 저장할 참조 요약 (전문 대신)
            _ref_summary = build_file_reference_summary(_file_contents)
            if _ref_summary:
                content = content + "\n\n" + _ref_summary
        else:
            # Stage 3: 첨부파일 없지만 이전 파일 재참조 감지 시 Layer D 재주입
            from app.core.document_context import (
                detect_file_rereference,
                build_rereference_context,
            )
            if detect_file_rereference(content):
                _ephemeral_doc_context = await build_rereference_context(
                    content, session_id, get_pool(),
                )

        # 1-B. uploaded_files 처리 (multipart/form-data로 전송된 raw 파일들)
        if uploaded_files:
            import base64 as _uf_b64
            logger.info(f"[UPLOAD] session={session_id[:8]} uploaded_files={len(uploaded_files)}")
            _uf_ref_lines = []
            for uf in uploaded_files:
                fname = uf.get("filename", "unknown")
                data = uf.get("data", b"")
                mime = uf.get("mime_type", "application/octet-stream")
                if mime.startswith("image/"):
                    from app.core.document_context import build_vision_blocks
                    _uf_blocks = build_vision_blocks([{
                        "name": fname,
                        "ext": Path(fname).suffix.lower(),
                        "is_image": True,
                        "readable": True,
                        "media_type": mime,
                        "base64_data": _uf_b64.b64encode(data).decode(),
                    }])
                    _vision_images.extend(_uf_blocks)
                    _vision_names.extend([fname] * len(_uf_blocks))
                    _uf_ref_lines.append(f"- [이미지: {fname}] (Vision API 분석)")
                elif mime.startswith("video/"):
                    _vtext = await process_video_with_gemini(uf, content)
                    _ephemeral_doc_context = (_ephemeral_doc_context + "\n\n" + _vtext).strip()
                    _uf_ref_lines.append(f"- [동영상: {fname}] Gemini 분석 완료")
                elif mime == "application/pdf":
                    try:
                        import pdfplumber, io as _io
                        with pdfplumber.open(_io.BytesIO(data)) as _pdf:
                            _pdf_text = "\n".join(p.extract_text() or "" for p in _pdf.pages)
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[PDF: {fname}]\n{_pdf_text[:10000]}").strip()
                    except Exception as _pe:
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[PDF: {fname} — 추출 실패: {_pe}]").strip()
                    _uf_ref_lines.append(f"- [PDF: {fname}]")
                elif Path(fname).suffix.lower() in (".xlsx", ".xls"):
                    try:
                        import openpyxl
                        import io as _xio
                        _wb = openpyxl.load_workbook(_xio.BytesIO(data), read_only=True, data_only=True)
                        _sheets = []
                        for _sn in _wb.sheetnames:
                            _ws = _wb[_sn]
                            _rows = []
                            for _row in _ws.iter_rows(values_only=True):
                                _rows.append(",".join(str(_c) if _c is not None else "" for _c in _row))
                            _sheets.append(f"[시트: {_sn}]\n" + "\n".join(_rows))
                        _wb.close()
                        _excel_text = "\n\n".join(_sheets)
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[엑셀: {fname}]\n```csv\n{_excel_text[:15000]}\n```").strip()
                    except Exception as _ee:
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[엑셀: {fname} — 추출 실패: {_ee}]").strip()
                    _uf_ref_lines.append(f"- [엑셀: {fname}] CSV 변환 완료")
                elif Path(fname).suffix.lower() in (".xlsx", ".xls"):
                    try:
                        import openpyxl
                        import io as _xio
                        _wb = openpyxl.load_workbook(_xio.BytesIO(data), read_only=True, data_only=True)
                        _sheets = []
                        for _sn in _wb.sheetnames:
                            _ws = _wb[_sn]
                            _rows = []
                            for _row in _ws.iter_rows(values_only=True):
                                _rows.append(",".join(str(_c) if _c is not None else "" for _c in _row))
                            _sheets.append(f"[시트: {_sn}]\n" + "\n".join(_rows))
                        _wb.close()
                        _excel_text = "\n\n".join(_sheets)
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[엑셀: {fname}]\n```csv\n{_excel_text[:15000]}\n```").strip()
                    except Exception as _ee:
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[엑셀: {fname} — 추출 실패: {_ee}]").strip()
                    _uf_ref_lines.append(f"- [엑셀: {fname}] CSV 변환 완료")
                elif mime.startswith("text/") or Path(fname).suffix.lower() in (
                    ".py", ".js", ".ts", ".tsx", ".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".sh", ".sql"
                ):
                    try:
                        _txt = data.decode("utf-8", errors="replace")
                        _ephemeral_doc_context = (_ephemeral_doc_context + f"\n\n[파일: {fname}]\n```\n{_txt[:10000]}\n```").strip()
                    except Exception:
                        pass
                    _uf_ref_lines.append(f"- [텍스트파일: {fname}]")
                else:
                    _uf_ref_lines.append(f"- [첨부파일: {fname} ({mime})]")
            if _uf_ref_lines:
                _ref_block = "\n\n[첨부파일 목록]\n" + "\n".join(_uf_ref_lines)
                content = content + _ref_block

        # ── AADS-191: URL 감지 및 크롤링 ────────────────────────────────
        try:
            from app.services.media.url_processor import UrlProcessor
            _url_proc = UrlProcessor()
            _detected_urls = _url_proc.extract_urls(content)
            _url_contexts = []
            for _u in _detected_urls[:3]:  # 최대 3개 URL
                try:
                    _url_result = await _url_proc.process(_u)
                    if _url_result.content:
                        _url_text = _url_result.content[:5000]
                        _url_contexts.append(f"[URL 내용: {_url_result.url}]\n제목: {_url_result.title}\n{_url_text}")
                except Exception as _ue:
                    logger.warning(f"url_process_failed: {_ue}")
            if _url_contexts:
                _ephemeral_doc_context = (_ephemeral_doc_context + "\n\n" + "\n\n".join(_url_contexts)).strip()
                logger.info(f"[URL] {len(_url_contexts)} URL(s) crawled for session={session_id[:8]}")
        except Exception as _url_err:
            logger.warning(f"url_detection_skipped: {_url_err}")

        # ── P2-7: 멘션(@) 프로젝트 감지 → 명시적 프로젝트 컨텍스트 오버라이드 ──
        _MENTION_PROJECTS = {
            "KIS", "GO100", "AADS", "SF", "NTV2", "NAS",
            "FOOD", "CEO", "WORK", "LAW", "DESIGN", "KAKAOBOT",
        }
        _mention_pattern = "|".join(sorted((re.escape(p) for p in _MENTION_PROJECTS), key=len, reverse=True))
        _mention_matches = re.findall(rf'@({_mention_pattern})\b', content, re.IGNORECASE)
        _mentioned_projects: list = []
        if _mention_matches:
            _mentioned_projects = list(dict.fromkeys(p.upper() for p in _mention_matches))
            if str((tenant_scope or {}).get("kind") or "").lower() == "customer":
                logger.info(f"[MENTION] customer tenant ignored internal project mentions session={session_id[:8]} projects={_mentioned_projects}")
                _mentioned_projects = []
            else:
                logger.info(f"[MENTION] session={session_id[:8]} projects={_mentioned_projects}")

        # Persist only the user's visible input. Reply/resume context may be
        # injected into the LLM prompt below, but must not pollute chat history.
        persisted_user_content = _strip_internal_continuation_context(content)
        _reply_target_content = ""
        _reply_target_role = ""
        _reply_target_intent = ""
        _reply_scope_prompt_block = ""

        # ★ Phase A: DB 커넥션 사용 구간 — async with로 자동 반환 (LLM 스트리밍 전 해제)
        # Reply-to: 이전 AI 응답 지정 시 LLM 전용 인용 컨텍스트 주입
        _reply_to_uuid = None
        async with get_pool().acquire() as conn:
            if reply_to_id:
                try:
                    _reply_to_uuid = uuid.UUID(reply_to_id)
                    _quoted_row = await conn.fetchrow(
                        """
                        SELECT role, content, COALESCE(intent, '') AS intent
                          FROM chat_messages
                         WHERE id = $1
                           AND session_id = $2
                           AND (is_hidden IS NULL OR is_hidden = false)
                        """,
                        _reply_to_uuid, sid,
                    )
                    if _quoted_row and _quoted_row["content"]:
                        _reply_target_content = str(_quoted_row["content"] or "")
                        _reply_target_role = str(_quoted_row["role"] or "")
                        _reply_target_intent = str(_quoted_row["intent"] or "")
                        _quoted = _quoted_row["content"][:2000]
                        content = f"[CEO가 지정한 이전 AI 응답 (reply_to)]\n{_quoted}\n\n[CEO 추가 지시]\n{content}"
                        logger.info(f"[REPLY_TO] session={session_id[:8]} reply_to={reply_to_id[:8]} quoted={len(_quoted)}chars")
                    else:
                        logger.warning(
                            "[REPLY_TO] target_not_visible session=%s reply_to=%s",
                            session_id[:8],
                            str(reply_to_id)[:8],
                        )
                except Exception as _rte:
                    logger.warning(f"[REPLY_TO] failed: {_rte}")

            # auto_resume: 서버 재시작 후 자동 재실행 — 일반 사용자 메시지처럼 처리
            if intent_override == "auto_resume":
                logger.info(f"[AUTO_RESUME] session={session_id[:8]} re-processing after server restart")
                intent_override = None  # 일반 흐름으로 전환

            # DB에 저장됐지만 실행으로 연결되지 못한 stale interrupt를 다음 정상 턴에 회수한다.
            # 과거 /interrupt가 메모리 streaming 상태만 믿고 queued=True를 반환하면
            # 사용자 메시지는 저장되지만 chat_turn_executions가 생성되지 않아 화면상 "응답 없음"으로 보였다.
            if not intent_override and not branch_point_msg_id:
                try:
                    _orphan_interrupt_rows = await conn.fetch(
                        """
                        SELECT m.id, m.content
                        FROM chat_messages m
                        WHERE m.session_id = $1
                          AND m.role = 'user'
                          AND m.content LIKE '[추가 지시%%'
                          AND COALESCE(m.intent, '') <> 'recovered_interrupt'
                          AND NOT EXISTS (
                              SELECT 1 FROM chat_deferred_reactions q
                              WHERE q.dedupe_key = 'ceo_followup:' || m.id::text
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM chat_turn_executions te
                              WHERE te.user_message_id = m.id
                          )
                          AND m.created_at > COALESCE(
                              (
                                  SELECT MAX(te.started_at)
                                  FROM chat_turn_executions te
                                  WHERE te.session_id = $1
                              ),
                              TIMESTAMPTZ 'epoch'
                          )
                        ORDER BY m.created_at ASC
                        LIMIT 5
                        """,
                        sid,
                    )
                    _orphan_lines: list[str] = []
                    _orphan_ids: list[uuid.UUID] = []
                    for _orphan in _orphan_interrupt_rows:
                        # 접두에 시각·출처가 붙는다. _normalize_interrupt_content 와
                        # 같은 패턴을 쓴다 — 한쪽만 고치면 또 어긋난다.
                        _orphan_text = _normalize_interrupt_content(_orphan["content"])
                        if not _orphan_text or _orphan_text in content:
                            continue
                        _orphan_lines.append(f"[이전 추가 지시] {_orphan_text}")
                        _orphan_ids.append(_orphan["id"])
                    if _orphan_lines:
                        content = "\n".join(_orphan_lines) + "\n\n" + content
                        await conn.execute(
                            """
                            UPDATE chat_messages
                            SET intent = 'recovered_interrupt',
                                edited_at = NOW()
                            WHERE id = ANY($1::uuid[])
                            """,
                            _orphan_ids,
                        )
                        _recovered_interrupt_ids = _orphan_ids
                        logger.info(
                            "orphan_interrupts_recovered session=%s count=%s",
                            session_id[:8],
                            len(_orphan_ids),
                        )
                except Exception as _orphan_interrupt_err:
                    logger.warning(
                        "orphan_interrupt_recovery_failed session=%s error=%s",
                        session_id[:8],
                        str(_orphan_interrupt_err)[:160],
                    )

            # 사용자 메시지 저장 (trigger 메시지는 intent로 구분)
            # model_override를 user 메시지의 model_used에 저장 → 재개 시 CEO 선택 모델 복원용
            # P2-2: branch 모드에서는 라우터에서 이미 저장했으므로 skip
            if not branch_point_msg_id:
                user_intent = "system_trigger" if intent_override else None
                # 중복 사용자 메시지 방지 (502/503 재시도 시)
                existing_dup = await conn.fetchrow(
                    "SELECT id, content, created_at FROM chat_messages "
                    "WHERE session_id = $1 AND role = 'user' AND content = $2 "
                    "AND created_at > NOW() - interval '30 seconds' "
                    "ORDER BY created_at DESC LIMIT 1",
                    sid, persisted_user_content,
                )
                # 2차 dedup: 직전 visible 메시지가 같은 user content이면 중복 스킵.
                # Assistant 응답 뒤 사용자가 같은 문장을 다시 입력하는 정상 케이스는 허용한다.
                if not existing_dup and persisted_user_content:
                    _prev_visible = await conn.fetchrow(
                        "SELECT role, content FROM chat_messages "
                        "WHERE session_id = $1 "
                        "AND COALESCE(intent, '') NOT IN ('system_trigger', 'interruption_notice') "
                        "AND (is_hidden IS NULL OR is_hidden = false) "
                        "ORDER BY created_at DESC LIMIT 1",
                        sid,
                    )
                    if (
                        _prev_visible
                        and _prev_visible["role"] == "user"
                        and (_prev_visible["content"] or "").strip() == persisted_user_content.strip()
                    ):
                        logger.info(f"user_msg_content_dedup session={session_id[:8]} — consecutive duplicate skipped: {persisted_user_content[:30]}")
                        existing_dup = await conn.fetchrow(
                            "SELECT id, content, created_at FROM chat_messages "
                            "WHERE session_id = $1 AND role = 'user' AND content = $2 "
                            "AND COALESCE(intent, '') NOT IN ('system_trigger', 'interruption_notice') "
                            "AND (is_hidden IS NULL OR is_hidden = false) "
                            "ORDER BY created_at DESC LIMIT 1",
                            sid, persisted_user_content,
                        )
                if existing_dup:
                    logger.info(f"user_msg_dedup session={session_id[:8]} — duplicate skipped")
                    _saved_user_message_id = existing_dup["id"]
                else:
                    _save_result = await _save_message(conn, sid, "user", persisted_user_content, model_used=model_override, intent=user_intent, attachments=attachments or [], reply_to_id=_reply_to_uuid, idempotency_key=idempotency_key, client_env=client_env)
                    if _save_result is None and idempotency_key:
                        logger.info(f"idempotency_key_dedup session={session_id[:8]} key={idempotency_key[:8]}")
                        _saved_user_message_id = await conn.fetchval(
                            "SELECT id FROM chat_messages WHERE idempotency_key = $1 LIMIT 1",
                            idempotency_key,
                        )
                    elif _save_result:
                        _saved_user_message_id = uuid.UUID(str(_save_result["id"]))
                        if user_intent == "system_trigger":
                            await conn.execute(
                                "UPDATE chat_messages SET is_hidden = TRUE WHERE id = $1",
                                _saved_user_message_id,
                            )
            elif branch_id:
                _saved_user_message_id = await conn.fetchval(
                    """
                    SELECT id
                    FROM chat_messages
                    WHERE session_id = $1
                      AND branch_id = $2
                      AND role = 'user'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    sid,
                    uuid.UUID(branch_id),
                )

            if _followup_ids:
                _execution_id_str = await _create_instruction_followup_execution(
                    conn, sid, _followup_prompt, user_message_id=_saved_user_message_id,
                    requested_model=model_override, response_mode=response_mode,
                )
            else:
                _execution_id_str = await _get_or_create_turn_execution(
                    conn, sid, user_message_id=_saved_user_message_id,
                    requested_model=model_override, response_mode=response_mode,
                )
            if _recovered_interrupt_ids:
                try:
                    await _interrupt_lifecycle.mark_applied(
                        conn, sid, _recovered_interrupt_ids, execution_id=_execution_id_str
                    )
                except Exception as _recovered_err:
                    logger.warning("interrupt_recovered_state_failed session=%s error=%s", sid_short, str(_recovered_err)[:160])
            _execution_token = _current_execution_id.set(_execution_id_str)
            _current_execution_owner_epoch.set(
                _execution_owner_epochs.get(str(_execution_id_str))
            )
            _current_stream_event_id.set(None)
            _stream_id = _execution_id_str

            # CEO 채팅 학습 트리거 (백그라운드, 비차단)
            if not intent_override:
                import asyncio as _asyncio_learn
                _learn_project = _mentioned_projects[0] if _mentioned_projects else None
                _asyncio_learn.create_task(_detect_and_save_learning(
                    session_id=session_id,
                    user_msg=persisted_user_content,
                    project=_learn_project,
                ))

            # 2. 워크스페이스 정보 조회
            sp_row = await conn.fetchrow(
                """
                SELECT w.id::text AS workspace_id, w.system_prompt, w.name AS workspace_name,
                       w.settings AS workspace_settings,
                       s.role_key, s.settings AS session_settings
                FROM chat_workspaces w
                JOIN chat_sessions s ON s.workspace_id = w.id
                WHERE s.id = $1
                """,
                sid,
            )
            base_prompt = (sp_row["system_prompt"] if sp_row and sp_row["system_prompt"] else "")
            workspace_name = (sp_row["workspace_name"] if sp_row and sp_row["workspace_name"] else "CEO")
            _ss = _streaming_state.get(session_id)
            if isinstance(_ss, dict):
                _ss["workspace"] = workspace_name
            _session_role_key = (sp_row["role_key"] if sp_row and sp_row["role_key"] else "")
            _workspace_settings_prefetched = _row_to_dict(sp_row).get("workspace_settings") if sp_row else {}
            _session_settings_prefetched = _row_to_dict(sp_row).get("session_settings") if sp_row else {}
            _workspace_project_key_value = _workspace_project_key_from_context(
                workspace_name,
                _workspace_settings_prefetched if isinstance(_workspace_settings_prefetched, dict) else {},
            )
            if _reply_to_uuid and _reply_target_content:
                _reply_scope_prompt_block = (
                    "\n\n[답글형 이어하기 범위 고정]\n"
                    f"- 현재 채팅 프로젝트: {_workspace_project_key_value}\n"
                    f"- 현재 워크스페이스: {workspace_name}\n"
                    f"- 답글 대상 메시지 ID: {_reply_to_uuid}\n"
                    f"- 답글 대상 role/intent: {_reply_target_role or '-'} / {_reply_target_intent or '-'}\n"
                    "- CEO의 '이어서 진행해' 같은 짧은 지시는 반드시 위 답글 대상 메시지와 현재 채팅 프로젝트 안에서만 이어서 처리하세요.\n"
                    "- 같은 세션에 숨김 러너 알림이나 다른 프로젝트 자동보고가 있더라도 작업 대상을 바꾸지 마세요."
                )

            # 3. 세션 히스토리 조회 (#16: 서브쿼리로 ASC 정렬, Python reverse 제거)
            # P2-2: branch 모드일 때는 branch_point 메시지 이전(포함)까지만 히스토리 사용
            if branch_point_msg_id:
                _bp_uuid = uuid.UUID(branch_point_msg_id)
                _bp_row = await conn.fetchrow(
                    "SELECT created_at FROM chat_messages WHERE id = $1", _bp_uuid
                )
                if _bp_row:
                    hist_rows = await conn.fetch(
                        f"""
                        SELECT id, role, content FROM (
                            SELECT id, role, content, created_at FROM chat_messages
                            WHERE session_id = $1
                              AND (is_compacted IS NULL OR is_compacted = false)
                              AND branch_id IS NULL
                              AND created_at <= $2
                              {_history_exclusion_sql()}
                            ORDER BY created_at DESC LIMIT 200
                        ) sub ORDER BY created_at ASC
                        """,
                        sid, _bp_row["created_at"],
                    )
                else:
                    hist_rows = []
                # 분기 user 메시지를 히스토리 끝에 현재 턴으로 결합
                raw_messages = [{"id": str(r["id"]), "role": r["role"], "content": r["content"]} for r in hist_rows]
                raw_messages = _bind_current_turn_to_history(
                    raw_messages,
                    user_message_id=_saved_user_message_id,
                    content=content,
                )
                logger.info(f"[BRANCH] session={session_id[:8]} branch_id={branch_id} point={branch_point_msg_id[:8]} hist={len(raw_messages)}")
            else:
                hist_rows = await conn.fetch(
                    f"""
                    SELECT id, role, content FROM (
                        SELECT id, role, content, created_at FROM chat_messages
                        WHERE session_id = $1 AND (is_compacted IS NULL OR is_compacted = false)
                        {_history_exclusion_sql()}
                        ORDER BY created_at DESC LIMIT 200
                    ) sub ORDER BY created_at ASC
                    """,
                    sid,
                )
                raw_messages = [{"id": str(r["id"]), "role": r["role"], "content": r["content"]} for r in hist_rows]
                raw_messages = _bind_current_turn_to_history(
                    raw_messages,
                    user_message_id=_saved_user_message_id,
                    content=content,
                )

            # 세션 누적 비용 조회 (프론트엔드 표시용)
            _session_cost_row = await conn.fetchrow(
                "SELECT cost_total, message_count, current_model FROM chat_sessions WHERE id = $1", sid
            )
            _reconciliation_session_selected = _session_cost_row["current_model"] if _session_cost_row else None
            _session_cost = float(_session_cost_row["cost_total"] or 0) if _session_cost_row else 0
            _session_turns = int(_session_cost_row["message_count"] or 0) if _session_cost_row else 0

            # 4. 3계층 컨텍스트 빌드 (AADS-CRITICAL-FIX #7: fallback 방어)
            from app.core.memory_recall import mark_referenced, record_fact_recall
            from app.services.context_builder import build_messages_context
            turn_fact_hits: dict[str, set] = {}
            _timer.mark("ctx_start")
            # 서버 원장 provenance 는 **이 요청의 지역 변수**로만 받는다. 모듈 전역·
            # 세션 칸을 거치면 같은 세션의 다른 조립(이어쓰기·토론·동시 턴)과 섞인다.
            _ledger_out: dict = {}
            _turn_server_ledger: dict = {
                "available": False,
                "reason": "context_not_built",
            }
            try:
                messages, system_prompt = await build_messages_context(
                    workspace_name=workspace_name,
                    session_id=session_id,
                    raw_messages=raw_messages,
                    base_system_prompt=base_prompt,
                    db_conn=conn,
                    document_context=_ephemeral_doc_context,
                    apply_prompt_assets=False,
                    ledger_out=_ledger_out,
                    fact_hits_out=turn_fact_hits,
                )
                _turn_server_ledger = dict(_ledger_out)
            except Exception as _ctx_err:
                turn_fact_hits.clear()
                logger.error(f"context_builder failed, using raw fallback: {_ctx_err}")
                # 예외 직전에 _ledger_out 이 채워졌어도 이 턴은 원장을 본 것이 아니다.
                _turn_server_ledger = {
                    "available": False,
                    "reason": "context_build_failed",
                    "error": str(_ctx_err)[:200],
                }
                system_prompt = base_prompt or "You are a helpful AI assistant."
                messages = [{"role": m["role"], "content": m["content"]} for m in raw_messages[-20:]]
            _timer.mark("ctx_done")
            system_prompt += await _load_turn_continuation(conn, sid, _execution_id_str)
            _timer.prompt_chars = len(system_prompt or "")
            _timer.history_count = len(messages or [])
            system_prompt = (
                system_prompt
                + _response_mode_prompt_block(response_mode)
                + ("\n\n" + _session_role_guard.BLOCK_MESSAGE if _supervisor else
                   "" if response_mode == _RESPONSE_MODE_PLAN else _runner_fast_path_prompt_block())
            )
            # 첫 응답 타임아웃을 컨텍스트 크기에 맞추기 위해 기록한다.
            # 큰 세션은 모델이 프롬프트를 읽는 데만 오래 걸린다 — 고정 90초로는
            # 정상 동작을 중단으로 처리한다(2026-09-14: 24시간 중단 31건 중
            # 19건이 첫응답 타임아웃이고, 메시지 1,670건 세션에 몰렸다).
            try:
                _ctx_chars = len(system_prompt or "") + sum(
                    len(str(_m.get("content") or "")) for _m in (messages or [])
                )
                _streaming_state.setdefault(session_id, {})["context_chars"] = _ctx_chars
            except Exception:
                pass
            if _reply_scope_prompt_block:
                system_prompt = system_prompt + _reply_scope_prompt_block
                logger.info(
                    "[REPLY_TO] scope prompt injected session=%s project=%s reply_to=%s",
                    session_id[:8],
                    _workspace_project_key_value,
                    str(_reply_to_uuid)[:8],
                )
            system_prompt = system_prompt + client_env_prompt_block(client_env)
            _customer_scope_block = _customer_tenant_prompt_block(tenant_scope)
            if _customer_scope_block:
                system_prompt = system_prompt + _customer_scope_block

            # P2-7: 멘션된 프로젝트 컨텍스트를 system_prompt에 주입.
            # Customer tenants must not be steered into CEO/internal projects.
            _is_customer_tenant = str((tenant_scope or {}).get("kind") or "").lower() == "customer"
            if _mentioned_projects and not _is_customer_tenant:
                _mention_desc = {
                    "KIS": "KIS AI 자동매매 시스템 (서버62, /root/kis/)",
                    "GO100": "GO100 백억이 투자분석 플랫폼 (contabo14, /root/kis-autotrade-v4/)",
                    "AADS": "AADS 자율 AI 개발 시스템 (contabo116, /root/aads/)",
                    "SF": "SmartFarm 스마트팜 시스템 (서버65, /root/sf/)",
                    "NTV2": "NTV2 뉴톡 v2 서비스 (서버65, /root/ntv2/)",
                    "NAS": "NAS 스토리지 시스템 (서버65, /root/nas/)",
                }
                _proj_lines = [f"- {p}: {_mention_desc.get(p, p)}" for p in _mentioned_projects]
                _mention_ctx = (
                    "\n\n[CEO 멘션 프로젝트 — 아래 프로젝트를 대상으로 작업하세요]\n"
                    + "\n".join(_proj_lines)
                    + "\n이 멘션은 인텐트 분류보다 우선합니다. 반드시 해당 프로젝트 컨텍스트에서 답변하세요."
                )
                system_prompt = system_prompt + _mention_ctx
                logger.info(f"[MENTION] injected project context: {_mentioned_projects}")

            # Vision: 이미지가 있으면 마지막 user 메시지를 멀티모달 content 배열로 교체
            if _vision_images:
                # relay 1MiB 요청 한도 — LLM 전송용 사본만 축소한다(원본 파일은 그대로).
                from app.core.vision_budget import fit_image_blocks as _fit_image_blocks
                _vision_images, _vision_notice = await _heartbeat_asyncio.to_thread(
                    _fit_image_blocks, _vision_images, _vision_names,
                )
                for _vi in range(len(messages) - 1, -1, -1):
                    if messages[_vi].get("role") == "user":
                        _text = messages[_vi].get("content", "")
                        if isinstance(_text, str):
                            if _vision_notice:
                                _text = f"{_text}\n\n{_vision_notice}"
                            messages[_vi] = {
                                "role": "user",
                                "content": [{"type": "text", "text": _text}] + _vision_images,
                            }
                        break
                logger.info(f"[VISION] injected {len(_vision_images)} image(s) into last user message")

            # ★ #19: Agent SDK resume용 세션 설정 프리페치
            _session_settings: dict = {}
            try:
                _ss_row = await conn.fetchrow("SELECT settings FROM chat_sessions WHERE id = $1", sid)
                if _ss_row:
                    _session_settings = _row_to_dict(_ss_row).get("settings") or {}
            except Exception:
                pass
            if not _session_settings and isinstance(_session_settings_prefetched, dict):
                _session_settings = _session_settings_prefetched
            if not _session_role_key:
                _session_role_key = str((_session_settings or {}).get("role_key") or "").strip()
            if not _session_role_key and isinstance(_workspace_settings_prefetched, dict):
                _session_role_key = str(_workspace_settings_prefetched.get("default_role_key") or "").strip()

        # Context construction can outlive the lease. Do not bind or write a
        # placeholder until the task-local owner has been checked again.
        _prefill_state = {}
        if not await _owns_execution_before_model_start(
            _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
        ):
            return
        yield f"data: {json.dumps({'type': 'stream_start', 'stream_id': _stream_id, 'execution_id': _execution_id_str, 'html_context_used': _html_context_state.get('html_context_used', False)})}\n\n"
        # 첫 토큰 전 지연 구간에도 DB placeholder를 즉시 남겨 복구/세션복귀 시 버블이 보이도록 한다.
        _prefill_state = _bind_streaming_turn_execution(session_id, _execution_id_str)
        _prefill_state["initial_interrupt_ids"] = {str(mid) for mid in _recovered_interrupt_ids + _followup_ids}
        await _interim_save_streaming(session_id, _prefill_state)

        # ★ Phase A 종료 — DB 커넥션 async with 블록 종료로 자동 반환 (LLM 스트리밍 중 점유 방지)

        # Pipeline Runner 등 도구에서 현재 세션 ID를 참조할 수 있도록 컨텍스트 변수 설정
        from app.services.tool_executor import current_chat_session_id
        current_chat_session_id.set(session_id)
        logger.info(f"[DIAG] current_chat_session_id SET to '{session_id}' in send_message_stream")

        # P2-2: 분기 모드 시 branch_id ContextVar 설정 → _save_message에서 자동 적용
        _current_branch_id.set(branch_id if branch_id else None)

        # 프로젝트명 정규화 (workspace settings/project_key → workspace_name)
        _normalized_project = _workspace_project_key_from_context(
            workspace_name,
            _workspace_settings_prefetched if isinstance(_workspace_settings_prefetched, dict) else {},
        )

        # P2-7: 멘션이 있으면 첫 번째 멘션 프로젝트로 _normalized_project 오버라이드
        if _mentioned_projects:
            _normalized_project = _mentioned_projects[0]

        # 4.4. 시맨틱 캐시 조회 (유사 질문 즉시 응답)
        # BUG-3 FIX: 운영/조회성 질문은 캐시 바이패스 (실시간 데이터 필요)
        _CACHE_BYPASS_KEYWORDS = (
            "상태", "확인", "점검", "검수", "조회", "진단", "로그", "서버",
            "DB", "현재", "최근", "지금", "오늘", "실행", "배포", "수정",
            "에러", "버그", "장애", "모니터", "헬스", "status", "check",
            "deploy", "fix", "error", "health", "지시서", "파이프라인",
        )
        _skip_cache = (
            any(kw in content for kw in _CACHE_BYPASS_KEYWORDS)
            or _requires_quality_response_mode(content, intent_override)
            or response_mode == _RESPONSE_MODE_PLAN
        )

        # ── 임베딩 1회 공통 생성 (semantic_cache + contradiction_detector 공유) ──
        # skip_cache이고 CHANGE_KEYWORDS도 없으면 임베딩 불필요 → None 유지
        import re as _re_cd
        from app.services.contradiction_detector import _CHANGE_KEYWORDS as _CD_CHANGE_KW
        _need_embedding = (not _skip_cache) or bool(_CD_CHANGE_KW.search(content))
        _shared_embedding: list | None = None
        if _need_embedding:
            try:
                from app.services.chat_embedding_service import embed_texts as _embed_texts
                _emb_results = await _embed_texts([content[:2000]])
                if _emb_results:
                    _shared_embedding = _emb_results[0]
                    logger.debug(f"shared_embedding_computed session={session_id[:8]}")
            except Exception as _emb_err:
                logger.debug(f"shared_embedding_failed: {_emb_err}")

        # ── 인텐트 분류 + 시맨틱 캐시 + 모순 감지 병렬 실행 ──
        import asyncio as _asyncio_parallel
        from app.services.intent_router import classify as _classify_fn, get_model_for_override, _contextual_followup_override
        from app.services.contradiction_detector import detect_contradictions as _detect_contradictions
        from app.services.semantic_cache import SemanticCache as _SemanticCache

        _ws_id = sp_row["workspace_id"] if sp_row and sp_row.get("workspace_id") else None

        async def _run_semantic_cache() -> dict | None:
            if _skip_cache:
                logger.debug(f"semantic_cache_bypassed: operational query detected, session={session_id[:8]}")
                return None
            try:
                _sem_cache = _SemanticCache(pool=get_pool())
                return await _sem_cache.lookup(
                    content, workspace_id=_ws_id,
                    pre_computed_embedding=_shared_embedding,
                )
            except Exception as _sc_err:
                logger.debug(f"semantic_cache_lookup_skipped: {_sc_err}")
                return None

        async def _run_contradiction() -> str:
            try:
                return await _detect_contradictions(
                    content, project=_normalized_project,
                    pre_computed_embedding=_shared_embedding,
                )
            except Exception as _cd_err:
                logger.debug(f"contradiction_detection_skipped: {_cd_err}")
                return ""

        _contextual_followup_intent = _contextual_followup_override(content, messages)

        # 인텐트 분류 + 시맨틱 캐시 + 모순 감지 동시 실행
        _semantic_cache_hit, _contradiction_warning, intent_result = await _asyncio_parallel.gather(
            _run_semantic_cache(),
            _run_contradiction(),
            _classify_fn(content, workspace_name, recent_messages=messages),
        )

        # 시맨틱 캐시 HIT → 즉시 응답 후 종료
        if _semantic_cache_hit:
            _cached_resp = _semantic_cache_hit.get("cached_response", "")
            _cached_sim = _semantic_cache_hit.get("similarity", 0)
            logger.info(f"semantic_cache_hit similarity={_cached_sim:.3f} session={session_id[:8]}")
            yield f'data: {json.dumps({"type": "delta", "content": _cached_resp})}\n\n'
            yield f'data: {json.dumps({"type": "message_stop", "cached": True})}\n\n'
            await _save_and_update_session(
                sid, _cached_resp,
                session_id_str=session_id,
                raw_messages=raw_messages,
                model_used="semantic_cache",
                intent=intent_override or "cache_hit",
                cost=0.0, tokens_in=0, tokens_out=0,
                tools_called=[], thinking_summary=None,
                response_duration_sec=_response_duration_sec(),
                **_artifact_chain_kwargs,
            )
            return

        # 모순 감지 경고 주입
        if _contradiction_warning:
            system_prompt = system_prompt + "\n\n" + _contradiction_warning
            logger.info(f"contradiction_warning_injected session={session_id[:8]}")

        def mark_prompt_facts() -> None:
            for path, ids in turn_fact_hits.items():
                if ids and path == "prompt_inject":
                    record_fact_recall(ids, path, count=False)
                elif ids and path == "semantic_search":
                    mark_referenced(ids, path)
            turn_fact_hits.clear()

        intent = intent_override if intent_override else intent_result.intent
        if (
            intent_override == "auto_reaction"
            and _requires_quality_response_mode(content, intent_result.intent)
        ):
            # A directive is still classified for routing, but the public intent is
            # kept as auto_reaction/runner_response for UI isolation.  Do not let a
            # stale conversational follow-up label (notably status_check) downgrade
            # a multi-step implementation directive to a lightweight model policy.
            intent_result.intent = "execute"
            intent_result.use_tools = True
            intent_result.tool_group = intent_result.tool_group or "all"
            _contextual_followup_intent = None
            logger.info(
                "auto_reaction_directive_route_forced session=%s route_intent=execute",
                session_id[:8],
            )
        if response_mode == _RESPONSE_MODE_FAST and _requires_quality_response_mode(content, intent):
            response_mode = _RESPONSE_MODE_QUALITY
            system_prompt = system_prompt + _response_mode_prompt_block(response_mode)
            logger.info(
                "chat_response_mode_upgraded session=%s intent=%s reason=detailed_ceo_request",
                sid_short,
                intent,
            )

        # OHVIS Tier 1: 복잡한 인텐트에 대해 즉시 계획 응답 선행 (조기 응답 미발동 시만)
        if not intent_override and not _semantic_cache_hit and not _early_plan_emitted:
            from app.services.ohvis_task_manager import is_complex_intent, generate_instant_plan
            if is_complex_intent(intent):
                _plan_text = generate_instant_plan(intent, content)
                yield f'data: {json.dumps({"type": "task_plan", "intent": intent, "content": _plan_text})}\n\n'
                logger.info("ohvis_tier1_instant_plan session=%s intent=%s", sid_short, intent)

        # OHVIS Loop: 채팅 루프 명령 감지 → 즉시 처리 후 return
        if not intent_override:
            from app.services.loop_chat_handler import detect_loop_intent
            _loop_intent = detect_loop_intent(persisted_user_content, session_id=session_id)
            if _loop_intent:
                try:
                    _loop_resp = ""
                    if response_mode == _RESPONSE_MODE_PLAN and _loop_intent != "loop_status":
                        _loop_resp = _plan_mode_guard.PLAN_MODE_BLOCK_MESSAGE
                    elif _loop_intent != "loop_status" and await _session_role_guard.check(
                        _loop_intent, {"content": persisted_user_content},
                    ):
                        _loop_resp = _session_role_guard.BLOCK_MESSAGE
                    elif _loop_intent == "loop_start_confirm":
                        from app.services.loop_chat_handler import handle_loop_start_confirm
                        _lr = await handle_loop_start_confirm(persisted_user_content, session_id, intent_result.model if intent_result else None)
                        _loop_resp = _lr["message"]
                    elif _loop_intent == "loop_start":
                        from app.services.loop_chat_handler import handle_loop_start
                        _lr = await handle_loop_start(persisted_user_content, session_id, intent_result.model if intent_result else None)
                        _loop_resp = _lr["message"]
                    elif _loop_intent == "loop_stop":
                        from app.services.loop_chat_handler import handle_loop_stop
                        _lr = await handle_loop_stop(persisted_user_content, session_id)
                        _loop_resp = _lr["message"]
                    elif _loop_intent == "loop_resume":
                        from app.services.loop_chat_handler import handle_loop_resume
                        _lr = await handle_loop_resume(persisted_user_content, session_id)
                        _loop_resp = _lr["message"]
                    elif _loop_intent == "loop_status":
                        from app.services.loop_chat_handler import handle_loop_status
                        _lr = await handle_loop_status(session_id)
                        _loop_resp = _lr["message"]
                    if _loop_resp:
                        yield f'data: {json.dumps({"type": "delta", "content": _loop_resp})}\n\n'
                        yield f'data: {json.dumps({"type": "message_stop"})}\n\n'
                        try:
                            await _save_and_update_session(
                                sid, _loop_resp,
                                session_id_str=session_id,
                                raw_messages=raw_messages,
                                model_used="loop_handler",
                                intent="loop_command",
                                cost=0.0, tokens_in=0, tokens_out=0,
                                tools_called=[], thinking_summary=None,
                                response_duration_sec=_response_duration_sec(),
                                **_artifact_chain_kwargs,
                            )
                        except Exception:
                            pass
                        logger.info("loop_command_handled session=%s type=%s", sid_short, _loop_intent)
                        return
                except Exception as _loop_err:
                    logger.warning("loop_command_error session=%s: %s", sid_short, _loop_err)

        # 4.5. AADS-188E: 시맨틱 코드 검색 컨텍스트 주입 (code_search 관련 키워드 감지)
        _CODE_SEARCH_KEYWORDS = (
            "코드", "함수", "클래스", "어디", "어디야", "파일", "소스", "구현",
            "처리", "로직", "어디서", "찾아", "검색", "code", "where", "function",
        )
        if any(kw in content for kw in _CODE_SEARCH_KEYWORDS) and len(content) < 200:
            try:
                from app.services.semantic_code_search import SemanticCodeSearch
                _scs = SemanticCodeSearch()
                if _scs._is_available():
                    _search_results = await _scs.search(content, top_k=3)
                    if _search_results and not any("error" in r for r in _search_results):
                        _ctx_lines = ["<codebase_knowledge_inline>"]
                        for _r in _search_results[:3]:
                            _ctx_lines.append(
                                f"  {_r.get('file','?')}:{_r.get('start_line','?')} "
                                f"[{_r.get('type','?')}] {_r.get('name','?')} "
                                f"(유사도: {_r.get('similarity_score', 0):.2f})"
                            )
                            if _r.get("code_snippet"):
                                _ctx_lines.append(f"    {_r['code_snippet'][:150]}")
                        _ctx_lines.append("</codebase_knowledge_inline>")
                        _inline_ctx = "\n".join(_ctx_lines)
                        system_prompt = system_prompt + "\n\n" + _inline_ctx
                        logger.info("semantic_code_search_injected",
                                    query=content[:100], results=len(_search_results),
                                    files=[r.get('file','?') for r in _search_results[:3]],
                                    tokens_est=len(_inline_ctx.encode('utf-8')) // 3)
            except Exception as _sce:
                logger.debug(f"[188E] 시맨틱 코드 검색 컨텍스트 주입 실패 (무시): {_sce}")

        if _html_context_state.get("html_context_used"):
            system_prompt = system_prompt + _html_context_state.get("system_block", "")
            logger.info(f"html_context_used session={session_id[:8]} parent={_html_context_state.get('parent_artifact_id')}")

        # 5. 자동 압축은 context_builder.build_messages_context() 내에서 토큰 기반으로 트리거됨
        # (80K 토큰 초과 시 compaction_service.check_and_compact 자동 호출)

        # 6. 인텐트 분류 결과 처리 (classify는 4.4 gather에서 이미 완료)
        # Langfuse: intent_classification span
        if _lf_trace is not None:
            try:
                _lf_span_intent = _lf_trace.span(
                    name="intent_classification",
                    input={"content": content[:300], "workspace": workspace_name},
                    output={"intent": intent, "model": intent_result.model, "use_tools": intent_result.use_tools},
                    metadata={"use_gemini_direct": intent_result.use_gemini_direct},
                )
                if _lf_span_intent:
                    _lf_span_intent.end()
            except Exception:
                pass

        # 6.4. casual/greeting 인텐트인데 도구가 필요한 키워드 감지 → 도구 활성화
        _tool_requiring_keywords = (
            "확인", "조회", "점검", "검수", "진단", "분석", "조사", "체크", "보고",
            "수정", "배포", "실행", "테스트", "로그", "상태", "서버", "DB", "쿼리",
            "코드", "파일", "에러", "버그", "fix", "deploy", "check", "status",
        )
        if intent in ("casual", "greeting") and not intent_result.use_tools:
            if any(kw in content for kw in _tool_requiring_keywords) and len(content) > 5:
                intent_result.use_tools = True
                if not intent_result.tool_group:
                    intent_result.tool_group = "all"
                logger.info(f"[INTENT_FIX] casual→tool_enabled for keyword match in: {content[:80]}")

        # 6.5. 첨부파일 키워드 감지 → file_read 인텐트 강제 (업로드 파일 재읽기)
        _file_keywords = ("업로드한 파일", "첨부파일", "첨부한 파일", "파일 읽어", "파일 다시", "이전 파일", "올린 파일", "파일 검토")
        if any(kw in content for kw in _file_keywords) and not intent_result.use_tools:
            from app.services.intent_router import INTENT_MAP, IntentResult as _IR
            _fm = INTENT_MAP.get("file_read", {})
            intent_result = _IR(
                intent="file_read", model=_fm.get("model", _mr.role_scalar("default_chat_model")),
                use_tools=True, tool_group="all",
            )
            intent = "file_read"
            logger.info(f"[INTENT_OVERRIDE] file_read forced for content containing file keywords")

        # ── 턴 모델 계약: 이 턴이 어떤 모델로 실행돼야 하는지를 여기서 한 번만 정한다 ──
        # 선택창 저장값 정규화(openai:→codex:), 운영 기본 모델 조회, user_pinned 판정이 전부 이 블록이다.
        # 이후 재시도·재개·정책 강등은 이 계약을 읽기만 하고 requested_model 을 다시 정하지 않는다.
        from app.services import turn_model_contract as _tmc

        if model_override and not _tmc.is_auto_selection(model_override):
            model_override = await _tmc.normalize_selected_model(model_override)
            intent_result.model = get_model_for_override(model_override)
            intent_result.model_locked = True
            intent_result.use_gemini_direct = False
            # Claude 모델 선택 시 도구 항상 활성화 (시스템프롬프트에 도구 설명이 있으므로
            # tools 없이 호출하면 <tool_call> XML 할루시네이션 발생)
            _override_lower = (model_override or "").lower()
            if "claude" in _override_lower or "opus" in _override_lower or "sonnet" in _override_lower or "haiku" in _override_lower:
                intent_result.use_tools = True
                if not intent_result.tool_group:
                    intent_result.tool_group = "all"

        _db_default_model = None
        if _tmc.is_auto_selection(model_override):
            try:
                from app.services.model_selector import _get_default_llm_model_from_db
                _db_default_model = await _get_default_llm_model_from_db()
            except Exception as _db_default_err:
                logger.warning(f"auto_route_db_default_lookup_failed session={session_id[:8]}: {_db_default_err}")
                _db_default_model = None
            if _db_default_model:
                logger.info(
                    "auto_route_db_default_applied session=%s intent=%s model=%s -> %s",
                    session_id[:8],
                    intent,
                    intent_result.model,
                    _db_default_model,
                )
                intent_result.model = _db_default_model
                intent_result.use_gemini_direct = False

        # A system patrol inherits a preference. Only an explicit turn override pins a model.
        if _patrol_guard.active() and model_override is None:
            preferred = await _resolve_auto_reaction_model_override(session_id)
            if not _tmc.is_auto_selection(preferred):
                _db_default_model = intent_result.model = await _tmc.normalize_selected_model(preferred)
                intent_result.use_gemini_direct = False

        _turn_contract = _tmc.build_turn_contract(
            model_override=model_override,
            intent_override=intent_override,
            intent_model=intent_result.model,
            operational_default=_db_default_model,
        )
        _turn_contract.response_mode = response_mode
        _turn_contract.apply_to_intent_result(intent_result)
        _turn_state = _streaming_state.get(session_id)
        if _turn_state is not None and _turn_state.get("execution_id") == _execution_id_str:
            _turn_state["user_pinned"] = _turn_contract.user_pinned
        logger.info("turn_model_contract session=%s %s", session_id[:8], _turn_contract.as_log())

        if _execution_id_str and _turn_contract.requested_model:
            try:
                async with get_pool().acquire() as _exec_conn:
                    await _exec_conn.execute(
                        """
                        UPDATE chat_turn_executions
                        SET requested_model = COALESCE($2, requested_model),
                            updated_at = NOW()
                        WHERE id = $1
                        """,
                        uuid.UUID(_execution_id_str),
                        _turn_contract.requested_model,
                    )
            except Exception as _exec_model_err:
                logger.debug(f"execution_requested_model_update_failed: {_exec_model_err}")

        # 세션 추론 강도: 새 요청 시작에서 한 번만 정한다(같은 execution 재호출은 기록 재사용).
        _effort_decision = None
        try:
            from app.services import session_effort as _session_effort

            _effort_decision = await _session_effort.begin_request(
                session_id=session_id,
                execution_id=_execution_id_str,
                intent=str(intent or ""),
                content=content,
            )
            _session_effort.set_current_decision(_effort_decision)
            if _effort_decision is not None:
                yield f"data: {json.dumps(_effort_decision.event(), ensure_ascii=False)}\n\n"
        except Exception as _effort_err:
            logger.warning("session_effort_begin_failed session=%s err=%s", session_id[:8], str(_effort_err)[:160])

        if intent == "discussion":
            from app.services.intent_router import _discussion_guard_fallback, is_explicit_debate_request
            if _patrol_guard.active() or not is_explicit_debate_request(content):
                guarded_intent = _discussion_guard_fallback(content)
                intent = guarded_intent
                intent_result.intent = guarded_intent
                guarded_cfg = getattr(intent_result, "tool_group", "") or "all"
                intent_result.use_tools = True
                intent_result.tool_group = guarded_cfg
                logger.info(
                    "discussion_branch_guarded session=%s fallback_intent=%s content=%s",
                    session_id[:8],
                    guarded_intent,
                    content[:80],
                )

        _todo_context = await _prepare_turn_todo_context(
            session_id=session_id,
            content=content,
            intent=intent,
            use_tools=bool(intent_result.use_tools),
            execution_id=_execution_id_str,
            message_id=str(_saved_user_message_id) if _saved_user_message_id else None,
            intent_override=intent_override,
        )
        if _todo_context:
            _todo_context_token_mid = _current_todo_context.set(_todo_context)
            if _todo_context.get("prompt_block"):
                system_prompt = system_prompt + str(_todo_context["prompt_block"])

        if intent == "discussion":
            yield f"data: {json.dumps({'type': 'thinking', 'thinking': '다관점 토론 오케스트레이터를 실행 중입니다.'})}\n\n"
            discussion_result = await _execute_discussion_orchestrator(
                content,
                session_id=session_id,
                messages=messages,
            )
            discussion_text = discussion_result["message"]
            for idx in range(0, len(discussion_text), _DISCUSSION_STREAM_CHUNK_SIZE):
                yield f"data: {json.dumps({'type': 'delta', 'content': discussion_text[idx:idx + _DISCUSSION_STREAM_CHUNK_SIZE]})}\n\n"
            await _save_and_update_session(
                sid,
                discussion_text,
                session_id_str=session_id,
                raw_messages=raw_messages,
                model_used=_DISCUSSION_MODEL_USED,
                requested_model=_turn_contract.requested_model or intent_result.model,
                intent=intent,
                cost=Decimal(str(discussion_result['cost_usd'])),
                tools_called=discussion_result["tools_called"],
                thinking_summary="다관점 토론 오케스트레이터",
                response_duration_sec=_response_duration_sec(),
                **_artifact_chain_kwargs,
            )
            _duration_sec = _response_duration_sec()
            _discussion_done = {
                "type": "done",
                "intent": intent,
                "model": _DISCUSSION_MODEL_USED,
                "cost": str(discussion_result["cost_usd"]),
                "debate_id": discussion_result["debate_id"],
                "duration_sec": _duration_sec,
                "duration_ms": int(round(_duration_sec * 1000)),
            }
            yield f"data: {json.dumps(_discussion_done)}\n\n"
            return

        # 7. Gemini Direct (Grounding / Deep Research)
        if intent_result.use_gemini_direct:
            if intent_result.gemini_mode == "grounding":
                # Search Crawl Match: 일반 검색은 SearXNG + 선택 크롤링 + 본문 매칭을 우선 사용
                _searxng_ok = False
                try:
                    from app.services.gemini_search_service import SearchResult as _SxngResult
                    _naver_type = getattr(intent_result, "naver_type", "")
                    if _naver_type:
                        from app.services.smart_search_service import smart_search as _smart_search
                        _smart_result = await _smart_search(content, naver_type=_naver_type)
                    else:
                        from app.services.smart_search_service import search_crawl_match as _search_crawl_match
                        _selected_model = str(model_override or "").strip()
                        _synthesis_model = (
                            _selected_model
                            if _selected_model and _selected_model.lower() not in {"auto", "mixture"}
                            else None
                        )
                        _match_result = await _search_crawl_match(
                            content,
                            max_results=5,
                            crawl_limit=3,
                            synthesis_model=_synthesis_model,
                            synthesize=True,
                        )
                        _sources = [
                            {"title": item.get("title") or item.get("url"), "url": item.get("url")}
                            for item in _match_result.get("results", [])
                            if item.get("url")
                        ]
                        _report = _match_result.get("synthesized_report") or ""
                        if not _report and _match_result.get("results"):
                            _report = "\n\n".join(
                                f"**{item.get('title') or item.get('url')}**\n{item.get('body_evidence') or item.get('snippet') or ''}\n{item.get('url')}"
                                for item in _match_result.get("results", [])[:5]
                            )
                        _smart_result = {
                            "formatted_text": _report,
                            "citations": _sources,
                            "complexity": _match_result.get("complexity", "MEDIUM"),
                            "crawl_count": _match_result.get("crawled_count", 0),
                            "model": _match_result.get("synthesis_model", _mr.role_scalar("synthesis_model_default")),
                            "error": _match_result.get("error"),
                        }
                    if not _smart_result.get("error") and _smart_result.get("formatted_text"):
                        _text = _smart_result["formatted_text"]
                        _cites = _smart_result.get("citations", [])
                        _complexity = _smart_result.get("complexity", "SIMPLE")
                        _crawl_count = _smart_result.get("crawl_count", 0)
                        result = _SxngResult(text=_text, citations=_cites)
                        yield f"data: {json.dumps({'type': 'delta', 'content': result.text})}\n\n"
                        if result.citations:
                            yield f"data: {json.dumps({'type': 'sources', 'sources': result.citations})}\n\n"
                        _model_label = f"search_crawl_match-{_complexity.lower()}" if not _naver_type else f"searxng-{_complexity.lower()}"
                        if _crawl_count > 0:
                            _model_label += f"+crawl{_crawl_count}"
                        if not _naver_type and _smart_result.get("model"):
                            _model_label += f":{_smart_result['model']}"
                        await _save_and_update_session(
                            sid, result.text, model_used=_model_label, intent=intent,
                            cost=Decimal("0"), sources=result.citations,
                            response_duration_sec=_response_duration_sec(),
                            **_artifact_chain_kwargs)
                        _duration_sec = _response_duration_sec()
                        yield f"data: {json.dumps({'type': 'done', 'intent': intent, 'model': _model_label, 'cost': '0', 'duration_sec': _duration_sec, 'duration_ms': int(round(_duration_sec * 1000))})}\n\n"
                        _searxng_ok = True
                except Exception as _sxng_err:
                    logger.warning(f"smart_search_grounding_failed: {_sxng_err}")

                if _searxng_ok:
                    return

                # SearXNG 실패 시 기존 Gemini+Naver 폴백 체인
                import asyncio as _search_asyncio
                from app.services.gemini_search_service import GeminiSearchService
                from app.services.naver_search_service import NaverSearchService

                svc = GeminiSearchService()

                async def _try_gemini():
                    try:
                        return await svc.search_grounded(content)
                    except Exception as e:
                        logger.warning(f"gemini_grounding_failed: {e}")
                        return None

                async def _try_naver():
                    try:
                        naver = NaverSearchService()
                        if not naver.is_available():
                            return None
                        naver_type = getattr(intent_result, "naver_type", "")
                        if naver_type:
                            r = await naver.search(content, search_type=naver_type, count=5)
                        else:
                            r = await naver.multi_search(content, count=3)
                        return None if r.error else r
                    except Exception as e:
                        logger.warning(f"naver_search_failed: {e}")
                        return None

                # Gemini + Naver 병렬 실행
                gemini_result, naver_result = await _search_asyncio.gather(
                    _try_gemini(), _try_naver()
                )
                result = gemini_result or naver_result  # Gemini 우선

                # 둘 다 실패 시 Kakao → Brave 순차 폴백
                if result is None:
                    from app.services.kakao_search_service import KakaoSearchService
                    kakao = KakaoSearchService()
                    if kakao.is_available():
                        try:
                            result = await kakao.search(content)
                            if result.error:
                                result = None
                        except Exception as e:
                            logger.warning(f"kakao_search_failed: {e}")
                if result is None:
                    from app.services.brave_search_service import BraveSearchService
                    brave = BraveSearchService()
                    result = await brave.search(content)
                yield f"data: {json.dumps({'type': 'delta', 'content': result.text})}\n\n"
                if result.citations:
                    yield f"data: {json.dumps({'type': 'sources', 'sources': result.citations})}\n\n"
                # F7: 실제 비용 추정 — result.cost가 있으면 사용, 없으면 토큰 기반 추정
                _search_cost = getattr(result, "cost", None)
                if _search_cost is None or _search_cost == Decimal("0"):
                    from app.core.token_utils import estimate_tokens
                    _in_tok = estimate_tokens(content)
                    _out_tok = estimate_tokens(result.text)
                    # Gemini Flash: $0.075/1M in, $0.3/1M out
                    _search_cost = Decimal(str(round(_in_tok * 0.075 / 1_000_000 + _out_tok * 0.3 / 1_000_000, 6)))
                await _save_and_update_session(
                    sid, result.text, model_used=_mr.role_scalar("gemini_search_model"), intent=intent,
                    cost=_search_cost, sources=result.citations,
                    response_duration_sec=_response_duration_sec(),
                    **_artifact_chain_kwargs)
                _duration_sec = _response_duration_sec()
                yield f"data: {json.dumps({'type': 'done', 'intent': intent, 'model': _mr.role_scalar('gemini_search_model'), 'cost': str(_search_cost), 'duration_sec': _duration_sec, 'duration_ms': int(round(_duration_sec * 1000))})}\n\n"
                return

            elif intent_result.gemini_mode == "deep_research":
                from app.services.deep_research_service import DeepResearchService
                dr_svc = DeepResearchService()
                if not dr_svc.is_available():
                    # API 키 없으면 Claude 폴백
                    intent_result.model = _mr.role_scalar("default_chat_model")
                    intent_result.use_gemini_direct = False
                else:
                    try:
                        # research_start SSE 발송
                        yield f"data: {json.dumps({'type': 'research_start', 'message': '딥리서치를 시작합니다... (3~10분 소요, 수십 개 소스 탐색)'})}\n\n"

                        collected_report_parts: list[str] = []
                        final_citations: list[dict] = []
                        final_interaction_id = ""
                        cost_usd = 0.0  # F7: 고정값 제거, 실제 토큰 기반 추정

                        # AADS-188A: research_stream() 사용 — planning/searching/analyzing 실시간 SSE
                        if not await _owns_execution_before_model_start(
                            _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
                        ):
                            return
                        async for ev in await dr_svc.research_stream(content, timeout=600):
                            ev_type = ev.type
                            if ev_type in ("planning", "searching", "analyzing"):
                                yield f"data: {json.dumps({'type': 'research_progress', 'phase': ev_type, 'content': ev.content or '', 'progress_pct': ev.progress_pct or 0})}\n\n"
                            elif ev_type == "thinking" and ev.content:
                                yield f"data: {json.dumps({'type': 'thinking', 'thinking': (ev.content or '')[:2000]})}\n\n"
                            elif ev_type == "content" and ev.content:
                                collected_report_parts.append(ev.content)
                                yield f"data: {json.dumps({'type': 'delta', 'content': ev.content})}\n\n"
                            elif ev_type == "complete":
                                if ev.content and not collected_report_parts:
                                    # 청크 없이 완료된 경우 — 보고서를 delta로 분할 전송
                                    chunk_size = 500
                                    report_text = ev.content
                                    collected_report_parts.append(report_text)
                                    for i in range(0, len(report_text), chunk_size):
                                        yield f"data: {json.dumps({'type': 'delta', 'content': report_text[i:i+chunk_size]})}\n\n"
                                if ev.sources:
                                    final_citations = ev.sources
                                if ev.interaction_id:
                                    final_interaction_id = ev.interaction_id
                            elif ev_type == "error":
                                # error 이벤트: Claude 폴백으로 이동
                                raise Exception(ev.content or "deep_research error")

                        report_text = "".join(collected_report_parts)

                        if final_citations:
                            yield f"data: {json.dumps({'type': 'sources', 'sources': final_citations})}\n\n"

                        # F7: 딥리서치 비용 — 토큰 기반 추정 (Gemini Pro 요금 적용)
                        if cost_usd == 0.0:
                            from app.core.token_utils import estimate_tokens
                            _dr_in = estimate_tokens(content)
                            _dr_out = estimate_tokens(report_text)
                            # Deep Research: 내부적으로 다수 API 호출 → Gemini Pro 요금 × 10 (경험치)
                            cost_usd = round(_dr_in * 1.25 / 1_000_000 * 10 + _dr_out * 5.0 / 1_000_000 * 10, 4)
                            if cost_usd < 0.5:
                                cost_usd = 0.5  # 최소 $0.50 (수십 페이지 크롤링 비용)

                        yield f"data: {json.dumps({'type': 'research_complete', 'interaction_id': final_interaction_id, 'cost': str(cost_usd)})}\n\n"

                        await _save_and_update_session(
                            sid, report_text, model_used=_mr.role_scalar("gemini_deep_research_model"), intent=intent,
                            cost=Decimal(str(cost_usd)), sources=final_citations,
                            response_duration_sec=_response_duration_sec(),
                            **_artifact_chain_kwargs)
                        _duration_sec = _response_duration_sec()
                        yield f"data: {json.dumps({'type': 'done', 'intent': intent, 'model': _mr.role_scalar('gemini_deep_research_model'), 'cost': str(cost_usd), 'duration_sec': _duration_sec, 'duration_ms': int(round(_duration_sec * 1000))})}\n\n"
                        return
                    except Exception as e:
                        logger.warning(f"gemini_deep_research_failed: {e}")
                        intent_result.model = _mr.role_scalar("default_chat_model")
                        intent_result.use_gemini_direct = False

        # 8. 도구 목록 (Anthropic Tool Use 포맷)
        # 인텐트 오분류 방지: tools=False여도 핵심 도구는 항상 제공
        from app.services.tool_registry import ToolRegistry
        _registry = ToolRegistry()
        if intent_result.use_tools:
            tools_for_api = _registry.get_tools_for_intent(intent)
        else:
            # Gemini 직접 호출 모델은 도구 미지원 → 제외
            if not intent_result.use_gemini_direct:
                tools_for_api = _registry.get_eager_tools()
            else:
                tools_for_api = None

        # AADS-190 P1: Codex CLI 모델은 intent 분류 결과와 무관하게 전체 MCP 도구 강제 주입
        # 배경: pipeline_runner 등 use_tools=False 인텐트로 분류되면 Codex에 tool_names=[]로 전달 →
        #       릴레이 로그 "tools=0" + DB tools_called=0 누적. UI엔 도구 결과가 섞여 들어오나
        #       구조화 기록 누락으로 재사용/평가/회고 경로가 전부 공백이 됨.
        _effective_model_for_tools = (
            get_model_for_override(model_override)
            if model_override and str(model_override).strip() not in ("mixture", "auto", "")
            else (intent_result.model or "")
        ).lower()
        if (
            _effective_model_for_tools.startswith(tuple(_mr.role_list("tool_gate_model_prefixes")))
            and not tools_for_api
        ):
            _codex_tools = _registry.get_eager_tools() or _registry.get_tools("all") or []
            if _codex_tools:
                tools_for_api = _codex_tools
                logger.info(
                    "codex_tools_enforced",
                    session_id=session_id,
                    model=_effective_model_for_tools,
                    intent=intent,
                    tools=len(_codex_tools),
                )

        # ask_session은 지연 로드 도구라 기본 인텐트 목록에 빠져 있다.
        if _supervisor and tools_for_api and response_mode != _RESPONSE_MODE_PLAN:
            _relay_names = _session_role_guard.RELAY_TOOLS.difference(t["name"] for t in tools_for_api)
            if _relay_names:
                tools_for_api = tools_for_api + [
                    t for t in _registry.get_tools("all") if t["name"] in _relay_names
                ]
        if response_mode == _RESPONSE_MODE_PLAN:
            tools_for_api = _plan_mode_guard.filter_offered_tools(tools_for_api)
        tools_for_api = _session_role_guard.filter_offered_tools(tools_for_api)

        # 8.5a. AADS-188C: Agent SDK 실시간 자율 실행 (execute/code_modify 인텐트)
        # CEO 명시적 직접 실행 지시 시에만 Agent SDK, 그 외는 Runner 위임
        # Runner 위임 대상: 코드 작업 + CTO 분석 + 서비스 점검 (모든 자율 실행 인텐트)
        _RUNNER_DELEGATION_INTENTS = frozenset({
            "execute", "code_modify", "code_task",
            "cto_code_analysis", "cto_verify", "service_inspection", "cto_impact",
        })
        _DIRECT_EXECUTION_TRIGGERS = (
            "직접 해", "직접 수정", "여기서 해", "여기서 수정해", "여기서 바로 수정", "바로 고쳐",
            "바로 수정", "세션에서 해", "세션에서 수정", "직접 처리",
        )
        if (
            response_mode != _RESPONSE_MODE_PLAN
            and not _patrol_guard.active()
            and intent in _RUNNER_DELEGATION_INTENTS
            and any(t in content for t in _DIRECT_EXECUTION_TRIGGERS)
            and not _turn_contract.user_pinned
            and not _supervisor
        ):
            logger.info(f"[DIRECT_EXECUTION] session={sid_short} intent={intent} trigger_matched=True")
            # resume 지원: Phase A에서 프리페치한 세션 설정 사용 (#19)
            sdk_session_id: Optional[str] = _session_settings.get("sdk_session_id")

            from app.services.agent_sdk_service import get_agent_sdk_service, AGENT_SDK_ENABLED as _sdk_flag
            sdk_svc = get_agent_sdk_service()
            sdk_success = False

            if sdk_svc.is_available() and _sdk_flag:
                try:
                    full_response = ""
                    _captured_sdk_sid: Optional[str] = None
                    model_used = _mr.role_scalar("premium_claude_default")
                    cost_usd = Decimal("0")
                    tools_called: list = []
                    _sdk_system_prompt = system_prompt
                    try:
                        from app.services.prompt_compiler import PromptCompiler

                        _selected_model_id = (
                            model_override
                            if model_override and str(model_override).strip() not in ("mixture", "auto", "")
                            else ""
                        )
                        _compiled_sdk_prompt = await PromptCompiler().compile(
                            workspace_name=_normalized_project or workspace_name,
                            intent=intent,
                            model=_selected_model_id or _mr.role_scalar("premium_claude_default"),
                            session_id=str(session_id),
                            role=_session_role_key or "",
                            selected_model_id=_selected_model_id or (model_override or ""),
                            execution_model_id=_mr.role_scalar("premium_claude_default"),
                            base_system_prompt=system_prompt,
                        )
                        _sdk_system_prompt = _compiled_sdk_prompt.system_prompt
                        _sdk_prov = _compiled_sdk_prompt.provenance
                        _sdk_prov["model_reconciliation"] = observe_compilation(
                            request_override=_reconciliation_request_override,
                            session_selected=_reconciliation_session_selected,
                            compiled_model=_mr.role_scalar("premium_claude_default"),
                            intent_override=_reconciliation_intent_override,
                        )
                        logger.info(
                            f"[PROMPT_COMPILER_SDK] compiled assets={len(_sdk_prov.get('applied_assets') or [])} "
                            f"layers={_sdk_prov.get('layers_applied')} chars={_sdk_prov.get('system_prompt_chars')}"
                        )
                        # SDK 경로는 성공하면 아래에서 바로 return 한다. 여기서 기록하지
                        # 않으면 이 턴은 provenance 가 **한 줄도 없이** 끝난다 — 어떤 원장·
                        # 어떤 에셋을 보고 답했는지 사후에 증명할 수 없다.
                        try:
                            from app.services.prompt_compiler import record_prompt_provenance as _rec_sdk_prov

                            async with get_pool().acquire() as _sdk_prov_conn:
                                await _rec_sdk_prov(
                                    conn=_sdk_prov_conn,
                                    session_id=str(session_id),
                                    execution_id=_execution_id_str,
                                    intent=intent,
                                    model=_selected_model_id or _mr.role_scalar("premium_claude_default"),
                                    compiled_prompt=_compiled_sdk_prompt,
                                    server_ledger=_turn_server_ledger,
                                )
                        except Exception as _sdk_prov_err:
                            logger.warning(f"[PROMPT_COMPILER_SDK] provenance_insert_failed: {_sdk_prov_err}")
                    except Exception as _sdk_prompt_err:
                        logger.warning(f"prompt_compiler_sdk_failed: {_sdk_prompt_err}")

                    if not await _owns_execution_before_model_start(
                        _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
                    ):
                        return
                    mark_prompt_facts()
                    async for sse_line in sdk_svc.execute_stream(
                        prompt=content,
                        session_id=sdk_session_id,
                        chat_session_id=str(sid),
                        system_prompt=_sdk_system_prompt,
                        model=model_used,
                    ):
                        yield sse_line
                        # 이벤트 파싱: session_id 캡처 + 텍스트 수집
                        try:
                            _ev = json.loads(sse_line.replace("data: ", "").strip())
                            _et = _ev.get("type", "")
                            if _et == "sdk_session":
                                _captured_sdk_sid = _ev.get("session_id")
                            elif _et == "interrupt_applied":
                                _remember_interrupt_reply_boundaries(_prefill_state, [_ev], full_response)
                            elif _et == "delta":
                                full_response += _ev.get("content", "")
                            elif _et == "sdk_complete":
                                sdk_success = True
                        except Exception:
                            pass

                    # #19: sdk_session_id 저장 (별도 커넥션)
                    if _captured_sdk_sid:
                        try:
                            _new_settings = {**_session_settings, "sdk_session_id": _captured_sdk_sid}
                            async with get_pool().acquire() as _c:
                                await _c.execute(
                                    "UPDATE chat_sessions SET settings = $1::jsonb, updated_at = NOW() WHERE id = $2",
                                    json.dumps(_new_settings), sid,
                                )
                        except Exception as _se:
                            logger.debug(f"sdk_session_id 저장 실패: {_se}")

                    if sdk_success:
                        _deferred_state = {
                            "full_response": full_response,
                            "model_used": model_used,
                            "cost_usd": cost_usd,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "thinking_summary": "",
                            "tools_called": tools_called,
                        }
                        async for _sse_line in _apply_deferred_interrupts_to_state(
                            session_id=session_id,
                            state=_deferred_state,
                            messages=messages,
                            system_prompt=_sdk_system_prompt,
                            intent_result=intent_result,
                            tools_for_api=tools_for_api,
                            model_override=model_override,
                            fast_revision=True,
                            execution_state=_prefill_state,
                        ):
                            yield _sse_line
                        if _prefill_state.get("_model_start_fenced"):
                            return
                        full_response = str(_deferred_state.get("full_response") or "")
                        model_used = _deferred_state.get("model_used") or model_used
                        cost_usd = Decimal(str(_deferred_state.get("cost_usd", cost_usd)))
                        tools_called = _deferred_state.get("tools_called") or tools_called

                        # 날조 방지: SDK 경로도 검증
                        from app.services.output_validator import validate_response as _sdk_validate
                        _sdk_val = _sdk_validate(
                            response_text=full_response,
                            tools_called=bool(tools_called),
                            intent=intent,
                            user_message=content,
                        )
                        if not _sdk_val.is_valid and not _should_bypass_validator_for_realtime(_sdk_val, full_response):
                            logger.error(f"sdk_path_validation_failed: {_sdk_val.violation_type} — {_sdk_val.message}")
                            await _save_interrupted_partial_message(
                                session_id=session_id,
                                content=full_response,
                                reason=f"output_validator_sdk_failed:{_sdk_val.violation_type}",
                                execution_id=_execution_id_str,
                            )
                            if _execution_id_str:
                                async with get_pool().acquire() as _conn:
                                    await _mark_execution_interrupted(
                                        _conn,
                                        session_id,
                                        _execution_id_str,
                                        f"output_validator_sdk_failed:{_sdk_val.violation_type}",
                                        partial_content=full_response,
                                        delete_empty_placeholder=False,
                                    )
                            yield f"data: {json.dumps({'type': 'error', 'content': _sdk_val.message, 'recoverable': True, 'reason': f'output_validator_sdk_failed:{_sdk_val.violation_type}', 'model': model_used, 'cost': str(cost_usd), 'input_tokens': 0, 'output_tokens': 0})}\n\n"
                            return
                        await _save_and_update_session(
                            sid, full_response, model_used=model_used, intent=intent,
                            cost=cost_usd, tools_called=tools_called,
                            response_duration_sec=_response_duration_sec(),
                            **_artifact_chain_kwargs)
                        _duration_sec = _response_duration_sec()
                        yield f"data: {json.dumps({'type': 'done', 'stream_id': _stream_id, 'intent': intent, 'model': model_used, 'cost': str(cost_usd), 'duration_sec': _duration_sec, 'duration_ms': int(round(_duration_sec * 1000)), 'agent_sdk': True})}\n\n"
                        return

                except Exception as _sdk_err:
                    from app.services.agent_sdk_service import AgentSDKExecutionError

                    _sdk_reason = (
                        _sdk_err.reason if isinstance(_sdk_err, AgentSDKExecutionError)
                        else "sdk_execution_failed"
                    )
                    logger.warning("agent_sdk_failed session=%s reason=%s", sid_short, _sdk_reason)
                    # A missing conversation fails before any model/tool work. Clear
                    # only that stale ID and let the normal model route handle it.
                    if _sdk_reason == "sdk_session_not_found" and not full_response.strip():
                        async with get_pool().acquire() as _conn:
                            await _conn.execute(
                                "UPDATE chat_sessions SET settings = settings - 'sdk_session_id' "
                                "WHERE id = $1 AND settings->>'sdk_session_id' = $2",
                                sid, sdk_session_id,
                            )
                    elif not tools_called and (
                        "weekly limit" in full_response.lower()
                        or "rate limit" in full_response.lower()
                        or "hit your limit" in full_response.lower()
                        or len(full_response.strip()) < 160
                    ):
                        logger.warning(
                            "agent_sdk_quota_or_early_fail_fallback session=%s reason=%s response_ preview=%r -> falling through to call_stream/runner",
                            sid_short,
                            _sdk_reason,
                            full_response[:120],
                        )
                    else:
                        # Never repeat possibly side-effecting SDK work on a second
                        # execution path. Preserve its original failure and partial.
                        if _execution_id_str:
                            async with get_pool().acquire() as _conn:
                                await _mark_execution_interrupted(
                                    _conn, session_id, _execution_id_str, _sdk_reason,
                                    partial_content=full_response,
                                    delete_empty_placeholder=False,
                                )
                        yield f"data: {json.dumps({'type': 'error', 'content': 'SDK 실행이 중단되었습니다.', 'reason': _sdk_reason, 'terminal': True, 'recoverable': False})}\n\n"
                        return
                _prefill_state.pop("interrupt_reply_boundaries", None)

        # 🔧 B안: auto_reaction 트리거 AI 응답 → intent='runner_response' (로그탭 이동)
        if intent_override == "auto_reaction":
            intent = "runner_response"

        # 8.5b. execute/code_modify 인텐트 중 직접 실행 조건 미충족 → Runner 위임
        if (
            response_mode != _RESPONSE_MODE_PLAN
            and not _supervisor
            and intent in _RUNNER_DELEGATION_INTENTS
            and not any(t in content for t in _DIRECT_EXECUTION_TRIGGERS)
        ):
            logger.info(f"[RUNNER_DELEGATION] session={sid_short} intent={intent} → pipeline_runner")
            intent = "pipeline_runner"

        try:
            from app.services.prompt_compiler import PromptCompiler, record_prompt_provenance

            logger.info(f"[PROMPT_COMPILER] enter sid={str(session_id)[:8]} intent={intent} ws={_normalized_project or workspace_name!r}")
            _selected_model_id = (
                model_override
                if model_override and str(model_override).strip() not in ("mixture", "auto", "")
                else ""
            )
            _execution_model_id = intent_result.model or ""
            _prompt_model_id = _selected_model_id or _execution_model_id
            _compiled_prompt = await PromptCompiler().compile(
                workspace_name=_normalized_project or workspace_name,
                intent=intent,
                model=_prompt_model_id,
                session_id=str(session_id),
                role=_session_role_key or "",
                selected_model_id=_selected_model_id or (model_override or ""),
                execution_model_id=_execution_model_id,
                base_system_prompt=system_prompt,
            )
            system_prompt = _compiled_prompt.system_prompt
            # 턴 계측을 **컴파일이 확정된 이 지점**에서 찍는다.
            #
            # 전송 직전(`_stream_attempt` 루프)에도 같은 계측이 있지만 그 지점은
            # 지금 실행 경로가 아니다 — 2026-09-16 실측으로 7일 375턴의
            # `model`·`intent`·`execution_id` 가 전부 NULL 이었고 `prompt_chars`
            # 는 18,000자대로 남았는데, 같은 턴의 provenance 는 36,546자였다.
            # 경로가 갈려도 여기는 반드시 지나므로 계측이 비지 않는다.
            _timer.prompt_chars = len(system_prompt or "")
            _timer.model = str(_prompt_model_id or "")
            _timer.intent = str(intent or "")
            _timer.execution_id = _execution_id_str or None
            try:
                from app.services.context_builder import take_rag_ms as _take_rag_ms
                _timer.rag_ms = _take_rag_ms(str(session_id))
            except Exception:
                pass
            _prov = _compiled_prompt.provenance
            _prov["model_reconciliation"] = observe_compilation(
                request_override=_reconciliation_request_override,
                session_selected=_reconciliation_session_selected,
                compiled_model=_execution_model_id,
                intent_override=_reconciliation_intent_override,
            )
            _current_binding = _current_turn_binding_status(
                raw_messages,
                _saved_user_message_id,
            )
            _current_llm_binding = _current_turn_llm_binding_status(messages, content)
            _prov["context_policy"] = {
                "raw_history_messages": len(raw_messages),
                "llm_history_messages": len(messages),
                "excluded_history_intents": list(_HISTORY_EXCLUDED_INTENTS),
                "conversation_history_limit": 200,
                "cli_resume_policy": "inject compact recent turns, not latest-user-only",
                "response_mode": response_mode,
                "reply_to_id": reply_to_id or None,
                "current_user_message_id": str(_saved_user_message_id) if _saved_user_message_id else None,
                "latest_raw_history_ids": [
                    str(m.get("id")) for m in raw_messages[-8:] if m.get("id")
                ],
                "contextual_followup_override": _contextual_followup_intent,
                **_current_binding,
                **_current_llm_binding,
            }
            logger.info(
                f"[PROMPT_COMPILER] compiled assets={len(_prov.get('applied_assets') or [])} "
                f"layers={_prov.get('layers_applied')} chars={_prov.get('system_prompt_chars')} "
                f"governance={_prov.get('governance_enabled')} fallback={_prov.get('fallback_used')}"
            )
            try:
                async with get_pool().acquire() as _prov_conn:
                    await record_prompt_provenance(
                        conn=_prov_conn,
                        session_id=str(session_id),
                        execution_id=_execution_id_str,
                        intent=intent,
                        model=_prompt_model_id,
                        compiled_prompt=_compiled_prompt,
                        server_ledger=_turn_server_ledger,
                    )
                logger.info(f"[PROMPT_COMPILER] provenance recorded sid={str(session_id)[:8]} exec={(_execution_id_str or '-')[:8]}")
            except Exception as _prov_err:
                logger.warning(f"[PROMPT_COMPILER] provenance_insert_failed: {_prov_err}")
        except Exception as _prompt_compile_err:
            logger.warning(f"[PROMPT_COMPILER] failed: {_prompt_compile_err}")

        _customer_scope_block = _customer_tenant_prompt_block(tenant_scope)
        if _customer_scope_block and "<customer_tenant_scope>" not in system_prompt:
            system_prompt = system_prompt + _customer_scope_block
            logger.info(
                "customer_tenant_scope_prompt_injected session=%s tenant=%s",
                session_id[:8],
                str((tenant_scope or {}).get("id") or "")[:8],
            )

        # 8.5. 복잡 인텐트 → AutonomousExecutor (max_iterations=25) (AADS-186E-3)
        _AUTONOMOUS_INTENTS = frozenset({
            "pipeline_runner",
        })
        if (
            response_mode != _RESPONSE_MODE_PLAN
            and not _supervisor
            and intent in _AUTONOMOUS_INTENTS
            and intent_result.use_tools
            and tools_for_api
        ):
            # Pipeline Runner: 시스템 프롬프트에 파이프라인 가이드 주입
            _auto_system = system_prompt
            if intent == "pipeline_runner":
                _auto_system += (
                    "\n[Runner모드] 도구: submit→status→approve. "
                    "프로젝트: KIS/GO100(211), SF/NTV2(114), AADS(68). "
                    "미지정 시 확인 필수. 승인 시 diff 먼저 확인 후 보고. "
                    "배포/검증처럼 장시간 걸리는 단계는 ops DB 큐 또는 async deploy로 등록하고 "
                    "job_id/deploy_run_id/상태 확인 경로를 보고한 뒤 응답을 완료한다. "
                    "사용자가 명시적으로 완료까지 대기하라고 지시한 경우에만 반복 폴링한다."
                )
            from app.services.autonomous_executor import AutonomousExecutor
            auto_exec = AutonomousExecutor(max_iterations=60, cost_limit=10.0)
            full_response = ""
            thinking_summary = ""
            model_used = intent_result.model
            cost_usd = Decimal("0")
            input_tokens = 0
            output_tokens = 0
            tools_called: list = []

            if not await _owns_execution_before_model_start(
                _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
            ):
                return
            mark_prompt_facts()
            async for sse_line in auto_exec.execute_task(
                task_description="",
                tools=tools_for_api,
                messages=messages,
                model=intent_result.model,
                system_prompt=_auto_system,
                session_id=session_id,
            ):
                yield sse_line
                # 완료/비용/오류 이벤트 파싱하여 응답 수집
                try:
                    import json as _json
                    _data = _json.loads(sse_line.replace("data: ", "").strip())
                    _etype = _data.get("type", "")
                    if _etype == "delta":
                        full_response += _data.get("content", "")
                    elif _etype in ("complete", "max_iterations", "cost_limit"):
                        cost_usd = Decimal(str(_data.get("total_cost", "0")))
                        if _etype == "complete":
                            full_response = _data.get("content", full_response)
                    elif _etype == "tool_use":
                        tools_called.append(_tool_use_event_snapshot(_data))
                    elif _etype == "tool_result":
                        tools_called.append(_tool_result_event_snapshot(_data))
                    elif _etype == "done":
                        _done_model = _data.get("model")
                        if _done_model:
                            model_used = _done_model
                        cost_usd += Decimal(str(_data.get("cost", "0")))
                        input_tokens += _data.get("input_tokens", 0) or 0
                        output_tokens += _data.get("output_tokens", 0) or 0
                except Exception:
                    pass

            _deferred_state = {
                "full_response": full_response,
                "model_used": model_used,
                "cost_usd": cost_usd,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "thinking_summary": thinking_summary,
                "tools_called": tools_called,
            }
            async for _sse_line in _apply_deferred_interrupts_to_state(
                session_id=session_id,
                state=_deferred_state,
                messages=messages,
                system_prompt=_auto_system,
                intent_result=intent_result,
                tools_for_api=tools_for_api,
                model_override=model_override,
                fast_revision=True,
                execution_state=_prefill_state,
            ):
                yield _sse_line
            if _prefill_state.get("_model_start_fenced"):
                return
            full_response = str(_deferred_state.get("full_response") or "")
            model_used = _deferred_state.get("model_used") or model_used
            cost_usd = Decimal(str(_deferred_state.get("cost_usd", cost_usd)))
            input_tokens = int(_deferred_state.get("input_tokens") or 0)
            output_tokens = int(_deferred_state.get("output_tokens") or 0)
            thinking_summary = str(_deferred_state.get("thinking_summary") or "")
            tools_called = _deferred_state.get("tools_called") or tools_called

            # #19: 날조 방지 검증 후 응답 저장 (별도 커넥션)
            from app.services.output_validator import validate_response as _auto_validate
            _auto_val = _auto_validate(
                response_text=full_response,
                tools_called=bool(tools_called),
                intent=intent,
                user_message=content,
            )
            if not _auto_val.is_valid:
                if _auto_val.violation_type == "REPORT_STRUCTURE_WEAK" and bool(tools_called):
                    logger.warning(
                        f"autonomous_executor_weak_report_bypassed: {_auto_val.message} "
                        f"(tools_called={len(tools_called) if isinstance(tools_called, list) else tools_called})"
                    )
                elif not str(_auto_val.violation_type or "").startswith("FABRICATED"):
                    # 2026-09-23 안전망. 도구를 부른 턴은 위에서 bypass 되지만
                    # 미호출 턴에는 안전망이 하나도 없어, 검증이 한 번 걸리면
                    # 턴이 통째로 interrupted_partial 로 끝났다 — 72시간 실측
                    # 11건이 전부 이 경로였고 본문은 288~3,619자로 멀쩡했다.
                    # 형식이 부족한 답변이 아예 없는 답변보다 낫다.
                    # 날조 방지 계열(FABRICATED_*)은 이 안전망에서 제외한다.
                    logger.warning(
                        f"autonomous_validation_failed_safety_net: {_auto_val.violation_type} — "
                        f"{_auto_val.message} (intent={intent}, chars={len(full_response or '')})"
                    )
                else:
                    logger.error(f"autonomous_executor_validation_failed: {_auto_val.violation_type} — {_auto_val.message}")
                    await _save_interrupted_partial_message(
                        session_id=session_id,
                        content=full_response,
                        reason=f"output_validator_autonomous_failed:{_auto_val.violation_type}",
                        execution_id=_execution_id_str,
                    )
                    if _execution_id_str:
                        async with get_pool().acquire() as _conn:
                            await _mark_execution_interrupted(
                                _conn,
                                session_id,
                                _execution_id_str,
                                f"output_validator_autonomous_failed:{_auto_val.violation_type}",
                                partial_content=full_response,
                                delete_empty_placeholder=False,
                            )
                    yield f"data: {json.dumps({'type': 'error', 'content': _auto_val.message, 'recoverable': True, 'reason': f'output_validator_autonomous_failed:{_auto_val.violation_type}', 'model': model_used, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                    return
            await _save_and_update_session(
                sid, full_response, model_used=model_used, intent=intent,
                cost=cost_usd, tools_called=tools_called,
                response_duration_sec=_response_duration_sec(),
                **_artifact_chain_kwargs)
            _duration_sec = _response_duration_sec()
            yield f"data: {json.dumps({'type': 'done', 'stream_id': _stream_id, 'intent': intent, 'model': model_used, 'cost': str(cost_usd), 'input_tokens': 0, 'output_tokens': 0, 'duration_sec': _duration_sec, 'duration_ms': int(round(_duration_sec * 1000)), 'autonomous': True})}\n\n"
            return

        # 9. 모델 선택기 → SSE 스트리밍
        logger.info("chat_stream_start: session=%s model=%s intent=%s", session_id[:8], intent_result.model, intent)
        from app.services.model_selector import (
            StreamStallError,
            call_stream,
            iter_with_stall_timeout,
            stream_stall_limits,
        )
        # Langfuse: llm_generation span 시작
        if _lf_trace is not None:
            try:
                _lf_span_llm = _lf_trace.span(
                    name="llm_generation",
                    input={"model": intent_result.model, "intent": intent},
                )
            except Exception:
                pass
        full_response = ""
        thinking_summary = ""
        model_used = intent_result.model
        actual_model_used = intent_result.model
        cost_usd = Decimal("0")
        input_tokens = 0
        output_tokens = 0
        tools_called: list = []  # 구조화된 tool_events 리스트 (프론트 UI 복원용)
        # 요청 모델은 턴 시작에 확정한 계약의 값이다. 재시도 루프는 이것을 다시 정하지 않는다.
        _base_stream_model = str(_turn_contract.requested_model or intent_result.model or "").strip()
        _missing_done_fallback_models = await _turn_retry_fallback_models(_turn_contract)
        _user_pinned = _turn_contract.user_pinned
        _stream_attempt_count = _PINNED_MODEL_ATTEMPTS + len(_missing_done_fallback_models) if _user_pinned else 3
        if _patrol_guard.active():
            _stream_attempt_count = 1
        if _user_pinned and _turn_state is not None and _turn_state.get("execution_id") == _execution_id_str:
            _turn_state["_model_attempt_watchdog"] = True
        # 재시도가 모델을 바꾸면 화면(배너)·DB(fallback_chain) 양쪽에 남긴다.
        # 계약의 fallback_chain 과 같은 리스트라 정책 강등 기록도 함께 저장된다.
        _retry_fallback_chain: list = _turn_contract.fallback_chain
        _pending_switch_banner = ""
        _applied_switch_banner = ""
        _attempt_failure_reason = ""
        _first_failure_reason = ""
        _failed_attempt_models: list = []
        _prev_attempt_model = _base_stream_model

        # ── LLM 스트림 호출 + 즉시 재시도 (에러 유형별 백오프) ──
        from app.core.interrupt_queue import has_interrupt as _has_interrupt
        from app.services import session_relay as _session_relay

        _urgent_relay = None
        for _stream_attempt in range(_stream_attempt_count):
            if _user_pinned and _stream_attempt > 0 and _has_interrupt(session_id):
                break  # 새 지시는 아래 deferred interrupt 처리로 넘긴다.
            _stream_done_seen = False
            _codex_turn_completed = False
            _applied_switch_banner = ""
            _attempt_has_content = False
            _last_fallback_attempt = _user_pinned and _stream_attempt >= _PINNED_MODEL_ATTEMPTS and (
                _stream_attempt + 1 == _stream_attempt_count
            )
            _attempt_model_override, _attempt_effective_model, _attempt_is_retry_override = _plan_attempt_model(
                model_override, _base_stream_model, _missing_done_fallback_models, _stream_attempt,
                user_pinned=_user_pinned,
            )
            if _stream_attempt > 0:
                _prefill_state.pop("interrupt_reply_boundaries", None)
                if not _failed_attempt_models:
                    _first_failure_reason = _attempt_failure_reason
                if not _failed_attempt_models or _fallback_model_key(_failed_attempt_models[-1]) != _fallback_model_key(_prev_attempt_model):
                    _failed_attempt_models.append(_prev_attempt_model)
                _switch_banner = _note_retry_model_switch(
                    _retry_fallback_chain,
                    prev_model=_prev_attempt_model,
                    new_model=_attempt_effective_model,
                    base_model=_base_stream_model,
                    reason=_attempt_failure_reason,
                    failed_path=_failed_attempt_models,
                    banner_reason=_first_failure_reason,
                )
                if _fallback_model_key(_attempt_effective_model) != _fallback_model_key(_prev_attempt_model):
                    await _persist_retry_model_switch(
                        _execution_id_str, _retry_fallback_chain, _attempt_effective_model
                    )
                    _switch_event = _fallback_stage_event(
                        [], "fallback_attempt",
                        from_model=_prev_attempt_model, to_model=_attempt_effective_model,
                    )
                    yield f"data: {json.dumps(_switch_event, ensure_ascii=False)}\n\n"
                    logger.warning(
                        "stream_retry_model_switch: session=%s %s -> %s reason=%s",
                        session_id[:8], _prev_attempt_model, _attempt_effective_model,
                        _attempt_failure_reason or "요청 오류",
                    )
                _prev_attempt_model = _attempt_effective_model
                _pending_switch_banner = _switch_banner
            _attempt_failure_reason = ""
            _interrupt_stream_break = False
            _saw_tool_since_last_delta = False
            try:
                _interrupt_notified = False
                # 실제로 보내는 시점의 크기를 잰다.
                # ctx_done 직후에 재면 그 뒤에 붙는 응답모드·reply_to·테넌트·
                # 멘션 블록이 빠져 실제보다 작게 기록된다 — 24시간 평균이
                # 18,069자로 남았지만 provenance 실측은 34,000~40,000자였다.
                # 컴파일 확정 지점에서 이미 적어 둔 값을 **깎지 않는다.**
                # 이 지점이 더 작게 나오는 턴이 실측으로 존재한다(7일 277턴
                # 평균 18,970자 vs provenance 33,971자). 큰 쪽을 남긴다.
                _timer.prompt_chars = max(
                    int(_timer.prompt_chars or 0), len(system_prompt or "")
                )
                _timer.history_count = len(messages or [])
                try:
                    # 빈 문자열로 덮으면 NULLIF 가 NULL 로 만든다 —
                    # 7일 398턴 중 model 이 남은 것이 13턴뿐이었던 이유다.
                    _m = str(_attempt_model_override or getattr(intent_result, "model", "") or "")
                    _i = str(getattr(intent_result, "intent", "") or "")
                    if _m:
                        _timer.model = _m
                    if _i:
                        _timer.intent = _i
                except Exception:
                    pass
                _timer.mark("request_sent")
                _stall_first, _stall_idle = stream_stall_limits(grace=60.0)
                if _user_pinned:
                    _stall_first = _pinned_first_response_timeout(_timer.prompt_chars, _stall_first)
                if not await _owns_execution_before_model_start(
                    _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
                ):
                    return
                mark_prompt_facts()
                events = iter_with_stall_timeout(
                    call_stream(
                        intent_result=intent_result,
                        system_prompt=system_prompt,
                        messages=messages,
                        tools=tools_for_api,
                        model_override=_attempt_model_override,
                        session_id=session_id,
                        tenant_id=resolved_tenant_id,
                        **({"retry_override": True} if _attempt_is_retry_override else {}),
                    ),
                    label=_attempt_effective_model or "llm",
                    first_output_sec=_stall_first,
                    idle_sec=_stall_idle,
                )
                async for event in _interrupt_first_text_stream(events, session_id):
                    etype = event.get("type", "")
                    # 하트비트는 첫 토큰이 아니다. 모델이 아직 아무것도
                    # 내놓지 않았는데 체감 시간을 짧게 적으면 계측이 거짓말을 한다.
                    if etype in ("delta", "thinking", "tool_use"):
                        _timer.mark("first_token")

                    # 재시도가 모델을 바꿨다면 응답 맨 앞에 전환 배너를 붙인다.
                    # 실패한 시도에는 붙이지 않도록 첫 본문 이벤트에서 낸다.
                    _has_output = etype in {"tool_use", "tool_result"} or (
                        etype == "delta" and bool(str(event.get("content") or "").strip())
                    )
                    _attempt_has_content = _attempt_has_content or _has_output
                    if _pending_switch_banner and (_has_output if _user_pinned else etype in ("delta", "tool_use")):
                        _applied_switch_banner = _pending_switch_banner
                        full_response += _pending_switch_banner
                        yield f"data: {json.dumps({'type': 'delta', 'content': _pending_switch_banner})}\n\n"
                        _pending_switch_banner = ""

                    # 중간 추가지시가 들어왔는지 **모든 경로에서** 확인한다.
                    #
                    # 2026-09-14 실측. 스트림 경로 15개 중 인터럽트를 보는
                    # 것은 2개뿐이었다(`_stream_litellm_anthropic`,
                    # `_stream_anthropic`). 주력인 SDK 릴레이도, 코덱스도,
                    # GPT 계열도 안 봤다. 대표님이 응답 중에 보내신 지시가
                    # **그 턴이 끝날 때까지 아무 반응도 없었다.**
                    #
                    # 여기는 `call_stream` 을 소비하는 유일한 자리라 한 번만
                    # 넣으면 전 경로에 걸린다. 다만 여기서 모델에 밀어 넣을
                    # 수는 없다 — 경로마다 가능 여부가 다르다. **받았다는
                    # 것을 즉시 알리는 것**까지가 여기 몫이고, 실제 주입은
                    # 각 경로가 한다.
                    if not _interrupt_notified and _has_interrupt(session_id):
                        _interrupt_notified = True
                        yield f"data: {json.dumps({'type': 'interrupt_pending', 'content': '추가 지시를 받았습니다. 지금 작업을 마치는 대로 반영합니다.'}, ensure_ascii=False)}\n\n"
                        logger.info(
                            "interrupt_seen_midstream session=%s model=%s",
                            session_id[:8], model_used or "?",
                        )
                    if etype == "interrupt_server_ack":
                        _ack_delta = _interrupt_ack_delta(event, full_response)
                        full_response += _ack_delta
                        yield _interrupt_ack_sse(_ack_delta)
                    elif etype == "heartbeat":
                        yield f"data: {json.dumps(event)}\n\n"
                    elif etype == "model_info":
                        model_used = event.get("model", model_used)
                        actual_model_used = event.get("actual_model", actual_model_used or model_used)
                        yield f"data: {json.dumps({'type': 'model_info', 'model': model_used})}\n\n"
                    elif etype == "effort_status":
                        # 공급사 요청 body 에 실제로 실은 값 기준 기록(적용 증거). 숨은 추론 본문은 싣지 않는다.
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    elif etype == "interrupt_applied":
                        _remember_interrupt_reply_boundaries(_prefill_state, [event], full_response)
                        yield _interrupt_lifecycle.applied_sse(event)
                    elif etype == "delta":
                        _delta_chunk = event.get("content", "")
                        if (
                            _saw_tool_since_last_delta
                            and _preserve_realtime_response_enabled()
                            and _delta_chunk
                            and full_response.strip()
                        ):
                            _saw_tool_since_last_delta = False
                            if not full_response.endswith("\n\n") and not _delta_chunk.startswith("\n"):
                                _sep = "\n" if full_response.endswith("\n") else "\n\n"
                                _delta_chunk = _sep + _delta_chunk
                        elif _delta_chunk:
                            _saw_tool_since_last_delta = False
                        full_response += _delta_chunk
                        yield f"data: {json.dumps({'type': 'delta', 'content': _delta_chunk})}\n\n"
                    elif etype == "thinking":
                        if event.get("tool_call"):
                            _timer.tool_calls += 1
                        if full_response.strip():
                            _saw_tool_since_last_delta = True
                        thinking_summary += event.get("thinking", "")
                        yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                    elif etype == "tool_use":
                        if full_response.strip():
                            _saw_tool_since_last_delta = True
                        # 도구 호출 횟수를 턴 계측에 남긴다.
                        # chat_turn_timing.tool_calls 는 칼럼만 있고 아무도 채우지
                        # 않아 24시간 192턴이 전부 0 이었다(2026-09-16 실측).
                        # 그래서 "응답이 느린 게 도구 때문인가"에 수치로 답할 수 없었다.
                        _timer.tool_calls += 1
                        tools_called.append(_tool_use_event_snapshot(event))
                        yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': event.get('tool_input', {})})}\n\n"
                    elif etype == "tool_result":
                        if full_response.strip():
                            _saw_tool_since_last_delta = True
                        tool_result_payload = _tool_result_event_snapshot(event)
                        tools_called.append(tool_result_payload)
                        if tool_result_payload.get("is_error"):
                            logger.warning(
                                "stream_tool_result_error: session=%s tool=%s error_type=%s",
                                session_id[:8],
                                tool_result_payload.get("tool_name", ""),
                                tool_result_payload.get("error_type", "tool_error"),
                            )
                        yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                        try:
                            from app.core.interrupt_queue import has_interrupt as _has_intr_check
                            if _has_intr_check(session_id):
                                logger.info(f"interrupt_after_tool_result session={session_id[:8]}")
                                _interrupt_stream_break = True
                                break
                            if _urgent_relay is None:
                                _urgent_relay = await _session_relay.consume_urgent_relay(
                                    session_id, _execution_id_str, _EXECUTION_OWNER_INSTANCE,
                                    _current_execution_owner_epoch.get(), resolved_tenant_id,
                                )
                            if _urgent_relay:
                                _interrupt_stream_break = True
                                await events.aclose()
                                break
                        except Exception:
                            if _urgent_relay:
                                logger.warning("urgent_stream_close_failed session=%s", session_id[:8])
                                break
                            pass
                    elif etype == "retry_progress":
                        yield f"data: {json.dumps({'type': 'retry_progress', 'attempt': event.get('attempt', 0), 'max_attempts': event.get('max_attempts', 0), 'content': event.get('content', '')})}\n\n"
                    elif etype == "yellow_limit":
                        yield f"data: {json.dumps({'type': 'yellow_limit', 'content': event.get('content', ''), 'tool_name': event.get('tool_name', ''), 'consecutive_count': event.get('consecutive_count', 0)})}\n\n"
                    elif etype == "model_fallback":
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    elif etype == "done":
                        _stream_done_seen = True
                        _codex_turn_completed = bool(event.get("codex_turn_completed"))
                        _done_display_model = event.get("model", intent_result.model)
                        _done_actual_model = event.get("actual_model") or _done_display_model
                        model_used = _done_display_model
                        actual_model_used = _done_actual_model
                        _turn_contract.note_done(event, _done_actual_model)
                        cost_usd = Decimal(str(event.get("cost", "0")))
                        input_tokens = event.get("input_tokens", 0) or 0
                        output_tokens = event.get("output_tokens", 0) or 0
                        thinking_summary = event.get("thinking_summary") or thinking_summary
                        # tools_called는 스트리밍 중 직접 누적한 구조화 이벤트 유지 (done 이벤트로 덮어쓰지 않음)
                        if _effort_decision is not None and _effort_decision.apply_path is None:
                            try:
                                from app.services import session_effort as _session_effort

                                _closing = await _session_effort.finalize_unreported(_effort_decision, _done_actual_model)
                                if _closing:
                                    yield f"data: {json.dumps(_closing, ensure_ascii=False)}\n\n"
                            except Exception as _effort_close_err:
                                logger.debug("session_effort_finalize_failed: %s", _effort_close_err)
                    elif etype == "error" and event.get("error_type") == "incomplete_stream":
                        yield await _finish_stream_answer_failure(
                            session_id, _execution_id_str, "incomplete_stream", full_response,
                        )
                        return
                    elif etype == "error" or (
                        etype == "interrupted"
                        and (event.get("terminal") or (_user_pinned and _is_user_stream_interruption(_stream_failure_detail(event))))
                    ):
                        _provider_terminal = bool(event.get("terminal"))
                        _err_content = str(event.get("content") or "오류")
                        _err_lower = _err_content.lower()
                        _attempt_failure_reason = _safe_fallback_reason(_err_content)
                        _is_auth_err = any(k in _err_lower for k in ("401", "403", "unauthorized", "forbidden"))
                        _failure_detail = _stream_failure_detail(event)
                        _can_retry = (
                            _pinned_retry_allowed(
                                _failure_detail, _stream_attempt, _stream_attempt_count,
                                retry_same_model=not _is_auth_err and not _provider_terminal,
                                provider_terminal=_provider_terminal and not _is_auth_err,
                            ) if _user_pinned else
                            _stream_attempt < 2 and not _is_auth_err and not _provider_terminal
                        )

                        if _patrol_guard.active():
                            _can_retry = False
                        if _can_retry:
                            # ── 재시도 가능: 에러 유형별 백오프 ──
                            if any(k in _err_lower for k in ("529", "overloaded", "overload")):
                                _backoff = 2 * (2 ** _stream_attempt)  # 2s, 4s
                            elif any(k in _err_lower for k in ("429", "rate", "limit")):
                                _backoff = 3  # CEO: 429는 고정 3초
                            else:  # ConnectionError, timeout, 기타
                                _backoff = 0.5 * (2 ** _stream_attempt)  # 0.5s, 1s
                            logger.warning(f"stream_retry: session={session_id[:8]} attempt={_stream_attempt+1}/{_stream_attempt_count} error={_err_content[:80]} partial_len={len(full_response)} backoff={_backoff}s")
                            if full_response:
                                _preserved_message = await _save_interrupted_partial_message(
                                    session_id,
                                    full_response,
                                    reason="llm_retry_error",
                                    continuing=True,
                                    execution_id=_execution_id_str,
                                    tokens_in=int(input_tokens or 0),
                                    tokens_out=int(output_tokens or 0),
                                )
                                if _preserved_message:
                                    yield f"data: {json.dumps({'type': 'partial_preserved', 'message': _preserved_message})}\n\n"
                                yield f"data: {json.dumps({'type': 'stream_reset', 'reason': 'llm_retry'})}\n\n"
                                full_response = ""
                                thinking_summary = ""
                                tools_called = []
                            yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                            await _heartbeat_asyncio.sleep(_backoff)
                            break  # async for 탈출 → 다음 시도
                        # ── 마지막 시도 또는 인증 에러: 기존 로직 ──
                        if _stream_attempt > 0:
                            logger.error(f"stream_retry_exhausted: session={session_id[:8]} attempts={_stream_attempt+1} error={_err_content[:80]}")
                        _retry_blocked = _user_pinned and _pinned_retry_blocked(_failure_detail)
                        _failure_notice = (
                            _tmc.pinned_failure_notice(_turn_contract.requested_model, _attempt_failure_reason)
                            if _last_fallback_attempt and not _retry_blocked else ""
                        )
                        _terminal_err_event = {'type': 'error', 'content': _err_content + _failure_notice, 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens}
                        _interrupt_reason = _err_content or "stream_retry_exhausted"
                        if _provider_terminal:
                            _terminal_reason = event.get('reason') or event.get('error_type') or _err_content
                            _interrupt_reason = (
                                "oauth_slot_busy" if "oauth_slot_busy" in str(_terminal_reason)
                                else "terminal_provider:" + str(_terminal_reason)
                            )
                            _terminal_err_event.update(
                                terminal=True, stream_status='interrupted', reason=_terminal_reason,
                                error_type=event.get('error_type') or _terminal_reason,
                            )
                        if _patrol_guard.active() and event.get("candidate_reasons") is not None:
                            for key in ("error_code", "candidate_reasons", "recoverable", "recovery_action"):
                                _terminal_err_event[key] = event[key]
                            _failure_notice = "\n\n" + _err_content
                        if etype == 'interrupted':
                            _interrupted_event = {**event, "content": _err_content + _failure_notice} if _failure_notice else event
                            yield f"data: {json.dumps(_interrupted_event)}\n\n"
                        if _retry_blocked:
                            _interrupt_reason = str(event.get("reason") or event.get("code") or _err_content)
                            _terminal_err_event["reason"] = _interrupt_reason
                        elif _user_pinned and not _provider_terminal:
                            _interrupt_reason = "terminal_provider:pinned_model_failed"
                            _terminal_err_event['reason'] = 'pinned_model_failed'
                            _terminal_err_event['failure_class'] = _attempt_failure_reason or '요청 오류'
                        yield f"data: {json.dumps(_terminal_err_event)}\n\n"
                        # Terminal LLM/provider errors must not promote a partial
                        # answer as completed. Keep the same visible bubble as an
                        # interrupted partial so auto-resume/UI recovery can continue.
                        if full_response.strip() and _has_meaningful_partial_content(full_response):
                            logger.warning(
                                "stream_error_partial_preserved_as_interrupted session=%s len=%s",
                                session_id[:8],
                                len(full_response),
                            )
                        if _execution_id_str:
                            try:
                                async with get_pool().acquire() as _conn:
                                    await _mark_execution_interrupted(
                                        _conn,
                                        session_id,
                                        _execution_id_str,
                                        _interrupt_reason,
                                        partial_content=full_response,
                                        delete_empty_placeholder=False,
                                        failure_notice=_failure_notice,
                                    )
                            except Exception as _interrupt_err:
                                logger.warning(
                                    "stream_error_interrupt_mark_failed session=%s execution=%s error=%s",
                                    session_id[:8],
                                    _execution_id_str[:8],
                                    _interrupt_err,
                                )
                        return
                else:
                    if not _stream_done_seen and _attempt_has_content:
                        yield await _finish_stream_answer_failure(
                            session_id, _execution_id_str, "incomplete_stream", full_response,
                        )
                        return
                    if (
                        _stream_done_seen
                        and (not _user_pinned or _attempt_has_content or _codex_turn_completed)
                        and _is_empty_final_answer(
                            full_response.removeprefix(_applied_switch_banner), bool(_timer.tool_calls),
                        )
                    ):
                        yield await _finish_stream_answer_failure(
                            session_id, _execution_id_str, "empty_final_answer", full_response,
                        )
                        return
                    if not _stream_done_seen or (_user_pinned and not _attempt_has_content):
                        _attempt_failure_reason = "빈 응답"
                        _reason = (
                            "missing_done_event_stream_closed:"
                            f"attempt={_stream_attempt + 1};"
                            f"model={_attempt_model_override or intent_result.model};"
                            f"partial_len={len(full_response)}"
                        )
                        logger.warning(
                            "stream_missing_done_retry session=%s attempt=%s/%s model=%s partial_len=%s",
                            session_id[:8],
                            _stream_attempt + 1,
                            _stream_attempt_count,
                            _attempt_model_override or intent_result.model,
                            len(full_response),
                        )
                        if (_stream_attempt + 1 < _stream_attempt_count
                                and not (_patrol_guard.active() and (full_response or tools_called))):
                            if full_response:
                                _preserved_message = await _save_interrupted_partial_message(
                                    session_id,
                                    full_response,
                                    reason=_reason,
                                    execution_id=_execution_id_str,
                                    continuing=True,
                                )
                                if _preserved_message:
                                    yield f"data: {json.dumps({'type': 'partial_preserved', 'message': _preserved_message})}\n\n"
                                yield f"data: {json.dumps({'type': 'stream_reset', 'reason': 'missing_done_retry'})}\n\n"
                                full_response = ""
                                thinking_summary = ""
                                tools_called = []
                            _retry_progress_text = (
                                '완료 신호 미수신으로 같은 모델에 재시도합니다.'
                                if _user_pinned and _stream_attempt + 1 < _PINNED_MODEL_ATTEMPTS
                                else '완료 신호 미수신으로 동급 모델에 재시도합니다.'
                            )
                            yield f"data: {json.dumps({'type': 'retry_progress', 'attempt': _stream_attempt + 2, 'max_attempts': _stream_attempt_count, 'content': _retry_progress_text})}\n\n"
                            yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                            continue
                        if full_response.strip():
                            await _save_interrupted_partial_message(
                                session_id=session_id,
                                content=full_response,
                                reason=_reason,
                                execution_id=_execution_id_str,
                            )
                        _failure_notice = (
                            _tmc.pinned_failure_notice(_turn_contract.requested_model, '빈 응답')
                            if _last_fallback_attempt else ""
                        )
                        if _execution_id_str:
                            async with get_pool().acquire() as _conn:
                                await _mark_execution_interrupted(
                                    _conn,
                                    session_id,
                                    _execution_id_str,
                                    "terminal_provider:pinned_model_failed:" + _reason if _user_pinned else _reason,
                                    partial_content=full_response,
                                    delete_empty_placeholder=False,
                                    failure_notice=_failure_notice,
                                )
                        _missing_done_text = (
                            'LLM 스트림이 완료 신호 없이 종료되어 완료 처리하지 않았습니다. 중간 응답은 보존했고 동급 모델 재시도도 실패했습니다.'
                            if not _user_pinned
                            else 'LLM 스트림에서 응답을 받지 못했습니다. 중간 응답은 보존했습니다.'
                        )
                        _missing_done_text += _failure_notice
                        yield f"data: {json.dumps({'type': 'error', 'content': _missing_done_text, 'recoverable': True, 'reason': 'missing_done_event', 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                        return
                    break  # retry 루프 탈출
            except Exception as _stream_exc:
                # call_stream 자체 예외 (ConnectionError, TimeoutError 등)
                _attempt_failure_reason = _safe_fallback_reason(_stream_exc)
                _can_retry = (
                    _pinned_retry_allowed(
                        _stream_exc, _stream_attempt, _stream_attempt_count,
                        retry_same_model=True,
                    ) if _user_pinned else _stream_attempt < 2
                )
                if _patrol_guard.active():
                    _can_retry = False
                if isinstance(_stream_exc, StreamStallError) and not _can_retry:
                    # 마지막 시도까지 멈췄다. 예외로 던지면 사용자 화면에는 아무것도 남지 않는다.
                    _stall_reason = f"stream_stall_timeout:{_stream_exc.label}:{int(_stream_exc.waited)}s"
                    _failure_notice = (
                        _tmc.pinned_failure_notice(_turn_contract.requested_model, '시간 초과')
                        if _last_fallback_attempt else ""
                    )
                    logger.error("stream_stall_exhausted: session=%s %s", session_id[:8], _stall_reason)
                    if full_response.strip():
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=full_response,
                            reason=_stall_reason,
                            execution_id=_execution_id_str,
                        )
                    if _execution_id_str:
                        async with get_pool().acquire() as _conn:
                            await _mark_execution_interrupted(
                                _conn,
                                session_id,
                                _execution_id_str,
                                "terminal_provider:pinned_model_failed:" + _stall_reason if _user_pinned else _stall_reason,
                                partial_content=full_response,
                                delete_empty_placeholder=False,
                                failure_notice=_failure_notice,
                            )
                    _stall_text = (
                        'LLM 응답이 멈춰 시도를 취소했고 대체 모델도 응답하지 못했습니다. 중간 응답은 보존했습니다.'
                        if not _user_pinned
                        else 'LLM 응답이 멈춰 시도를 취소했습니다. 중간 응답은 보존했습니다.'
                    )
                    _stall_text += _failure_notice
                    yield f"data: {json.dumps({'type': 'error', 'content': _stall_text, 'recoverable': True, 'reason': 'stream_stall_timeout', 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                    return
                if _can_retry:
                    _backoff = 0.5 * (2 ** _stream_attempt)
                    logger.warning(f"stream_exception_retry: session={session_id[:8]} attempt={_stream_attempt+1}/{_stream_attempt_count} exc={type(_stream_exc).__name__}: {str(_stream_exc)[:80]} backoff={_backoff}s")
                    if full_response:
                        _preserved_message = await _save_interrupted_partial_message(
                            session_id,
                            full_response,
                            reason="llm_retry_exception",
                            continuing=True,
                            execution_id=_execution_id_str,
                            tokens_in=int(input_tokens or 0),
                            tokens_out=int(output_tokens or 0),
                        )
                        if _preserved_message:
                            yield f"data: {json.dumps({'type': 'partial_preserved', 'message': _preserved_message})}\n\n"
                        yield f"data: {json.dumps({'type': 'stream_reset', 'reason': 'llm_retry'})}\n\n"
                        full_response = ""
                        thinking_summary = ""
                        tools_called = []
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                    await _heartbeat_asyncio.sleep(_backoff)
                    continue  # 다음 시도
                if _user_pinned and not _pinned_retry_blocked(_stream_exc):
                    _failure_notice = (
                        _tmc.pinned_failure_notice(_turn_contract.requested_model, _attempt_failure_reason)
                        if _last_fallback_attempt else ""
                    )
                    _failure_text = f"LLM 응답 실패 ({_attempt_failure_reason})" + _failure_notice
                    if _execution_id_str:
                        async with get_pool().acquire() as _conn:
                            await _mark_execution_interrupted(
                                _conn, session_id, _execution_id_str, "terminal_provider:pinned_model_failed",
                                partial_content=full_response, delete_empty_placeholder=False,
                                failure_notice=_failure_notice,
                            )
                    yield f"data: {json.dumps({'type': 'error', 'content': _failure_text, 'reason': 'pinned_model_failed'})}\n\n"
                    return
                raise  # 마지막 시도 실패 → 상위 try/except로 전파
            # CEO 추가 지시로 async for 를 끊은 것은 실패가 아니다. 여기서 루프를
            # 빠져나가 아래 deferred interrupt 처리로 넘긴다. 빠져나가지 않으면 다음
            # 시도가 예비 모델로 나가 "[claude-opus-5-5 실행 불가 → gpt-6-astra 전환]"
            # 배너(옛 형식)가 붙었다(2026-10-02 13:01 KST, 세션 9102c970·009efbfa 실측).
            if _interrupt_stream_break:
                break

        # 도구 루프가 없는 긴 텍스트 스트림에서는 model_selector 내부 인터럽트 체크 지점이 없다.
        # 이 경우 최종 저장 전에 남은 CEO 추가 지시의 답변을 현재 버블에 이어 쓴다.
        _screen_instructions = []
        for _deferred_interrupt_pass in range(2 + int(_urgent_relay is not None)):
            _deferred_interrupts = []
            if _deferred_interrupt_pass < 2:
                if not await _owns_execution_before_model_start(
                    _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
                ):
                    return
                _deferred_interrupts = await _collect_queued_interrupts(session_id, limit=INTERRUPT_COLLECT_LIMIT)
            if not _deferred_interrupts and not _urgent_relay:
                break

            _interrupt_text = "\n".join(
                str(item.get("content") or "").strip()
                for item in _deferred_interrupts
                if str(item.get("content") or "").strip()
            ).strip()
            if _deferred_interrupts and not _interrupt_text:
                continue
            _intr_env_lines = interrupt_env_lines(_deferred_interrupts)
            if _intr_env_lines:
                _interrupt_text = f"{_interrupt_text}\n{_intr_env_lines}"

            _previous_response = full_response
            _applied_events = []
            if _deferred_interrupts:
                _attachment_note, _interrupt_image_blocks = await _interrupt_attachments.build_interrupt_attachment_payload(
                    session_id, _deferred_interrupts,
                )
                logger.info(
                    "deferred_interrupt_apply session=%s pass=%s count=%s",
                    session_id[:8],
                    _deferred_interrupt_pass + 1,
                    len(_deferred_interrupts),
                )
                _applied_events = await _interrupt_lifecycle.apply_interrupts(session_id, _deferred_interrupts)
                _remember_interrupt_reply_boundaries(_prefill_state, _applied_events, _previous_response)
                for _applied_ev in _applied_events:
                    yield _interrupt_lifecycle.applied_sse(_applied_ev)
                if _urgent_relay:
                    _screen_instructions.append({"role": "user", "content": _interrupt_text})

            _interrupt_messages = list(messages)
            if not _deferred_interrupts:
                _interrupt_messages.extend(_screen_instructions)
            if _previous_response.strip():
                _interrupt_messages.append({"role": "assistant", "content": _previous_response.strip()})
            _original_q = content[:500] if content else ""
            _interrupt_messages.append({
                "role": "user",
                "content": _urgent_relay[1] if not _deferred_interrupts else _interrupt_attachments.attach_images(
                    (
                        "[CEO 추가 지시]\n"
                        f"[원래 질문: {_original_q}]\n\n"
                        "방금 스트리밍 중 CEO가 아래 추가 지시를 보냈습니다. "
                        f"{_interrupt_lifecycle.INTERRUPT_APPEND_INSTRUCTION} "
                        "추가 지시가 기존 답변과 충돌하면 CEO의 추가 지시를 우선합니다.\n\n"
                        f"{_interrupt_text}{_attachment_note}{_interrupt_lifecycle.INTERRUPT_REPLY_INSTRUCTION}"
                    ),
                    _interrupt_image_blocks,
                ),
            })
            if not _deferred_interrupts:
                # 빈 응답도 구분할 수 있도록 첫 델타 전에 제목을 남긴다.
                _heading = _session_relay.urgent_reply_heading(_urgent_relay[0])
                full_response += _heading
                yield f"data: {json.dumps({'type': 'delta', 'content': _heading}, ensure_ascii=False)}\n\n"

            _interrupt_response = ""
            _append_started = not _deferred_interrupts
            if not await _owns_execution_before_model_start(
                _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
            ):
                return
            events = call_stream(
                intent_result=intent_result,
                system_prompt=system_prompt,
                messages=_interrupt_messages,
                tools=tools_for_api,
                model_override=model_override,
                session_id=session_id,
            )
            async for event in _interrupt_first_text_stream(events, session_id, _applied_events):
                etype = event.get("type", "")
                if etype in ("interrupt_server_ack", "delta"):
                    if etype == "interrupt_server_ack":
                        _delta_chunk = _interrupt_ack_delta(event, full_response if _append_started else "")
                    else:
                        _delta_chunk = event["content"]
                        if not _delta_chunk:
                            continue
                        _interrupt_response += _delta_chunk
                    if not _append_started:
                        _preserved_message = await _save_interrupted_partial_message(
                            session_id,
                            _previous_response,
                            reason="interrupt_stream_revision",
                            continuation_reason="interrupt_applied",
                        )
                        if _preserved_message:
                            yield f"data: {json.dumps({'type': 'partial_preserved', 'message': _preserved_message})}\n\n"
                        _delta_chunk = _interrupt_lifecycle.INTERRUPT_APPEND_SEPARATOR + _delta_chunk
                        _append_started = True
                    full_response += _delta_chunk
                    yield f"data: {json.dumps({'type': 'delta', 'content': _delta_chunk}, ensure_ascii=False)}\n\n"
                elif etype == "heartbeat":
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                elif etype == "model_info":
                    model_used = event.get("model", model_used)
                    actual_model_used = event.get("actual_model", actual_model_used or model_used)
                    yield f"data: {json.dumps({'type': 'model_info', 'model': model_used})}\n\n"
                elif etype == "interrupt_applied":
                    _remember_interrupt_reply_boundaries(_prefill_state, [event], full_response)
                    yield _interrupt_lifecycle.applied_sse(event)
                elif etype == "thinking":
                    thinking_summary += event.get("thinking", "")
                    yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                elif etype == "tool_use":
                    tools_called.append(_tool_use_event_snapshot(event))
                    yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': event.get('tool_input', {})})}\n\n"
                elif etype == "tool_result":
                    tool_result_payload = _tool_result_event_snapshot(event)
                    tools_called.append(tool_result_payload)
                    yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                elif etype == "yellow_limit":
                    yield f"data: {json.dumps({'type': 'yellow_limit', 'content': event.get('content', ''), 'tool_name': event.get('tool_name', ''), 'consecutive_count': event.get('consecutive_count', 0)})}\n\n"
                elif etype == "done":
                    _done_display_model = event.get("model", model_used or intent_result.model)
                    _done_actual_model = event.get("actual_model") or _done_display_model
                    model_used = _done_display_model
                    actual_model_used = _done_actual_model
                    cost_usd += Decimal(str(event.get("cost", "0")))
                    input_tokens += event.get("input_tokens", 0) or 0
                    output_tokens += event.get("output_tokens", 0) or 0
                    thinking_summary = event.get("thinking_summary") or thinking_summary
                elif etype == "error":
                    if _interrupt_response.strip():
                        yield f"data: {json.dumps({'type': 'error', 'content': event.get('content', '오류'), 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                        return
                    logger.warning(
                        "deferred_interrupt_stream_error_without_delta session=%s error=%s",
                        session_id[:8],
                        str(event.get("content") or "")[:120],
                    )
                    break
            if not _deferred_interrupts:
                break

        # 9.5 Layer ④: Output Validator — 빈 약속 응답 감지 및 재시도 (AADS-188C Phase 3)
        from app.services.output_validator import (
            can_preserve_partial_on_structure_violation,
            residual_violations,
            should_retry_without_tools,
            validate_response,
        )
        _validation = validate_response(
            response_text=full_response,
            tools_called=bool(tools_called),
            intent=intent,
            user_message=content,
        )
        if not _validation.is_valid and (
            response_mode in (_RESPONSE_MODE_FAST, _RESPONSE_MODE_PLAN)
            or _should_bypass_validator_for_realtime(_validation, full_response)
        ):
            logger.warning(
                f"output_validator_fast_mode_bypass: {_validation.violation_type} — "
                f"{_validation.message} (intent={intent}, model={model_used}, tokens_out={output_tokens})"
            )
        elif not _validation.is_valid:
            logger.warning(
                f"output_validator: {_validation.violation_type} — {_validation.message} "
                f"(intent={intent}, model={model_used}, tokens_out={output_tokens})"
            )
            # 진행 문구만 남고 끝난 턴은 포기하지 않고 '도구 없이' 한 번 더 쓰게 한다.
            # 도구 루프를 재실행하지 않으므로 비용은 LLM 왕복 1회뿐이고,
            # 이 재시도가 비거나 또 실패해도 원문은 _can_preserve 게이트를 통과할 때만
            # 보존된다(구조 위반 + 잔여 검증 통과). 진행 문구뿐인 원문은 보존하지 않는다.
            _retry_without_tools = should_retry_without_tools(
                _validation.violation_type, bool(tools_called)
            )
            if _retry_without_tools:
                logger.warning(
                    "output_validator_progress_only_retry_without_tools session=%s tools=%s",
                    session_id[:8] if session_id else "unknown",
                    len(tools_called) if isinstance(tools_called, list) else bool(tools_called),
                )
            # F8: validator 거부 시 거부된 응답은 DB 저장/화면 노출 안 함 — 버블 중복 방지
            yield f"data: {json.dumps({'type': 'stream_reset', 'reason': _validation.violation_type})}\n\n"
            # DB 저장 시 재시도 응답만 사용하도록 원본 응답 별도 보관
            _failed_response = full_response
            full_response = ""
            # 재작성이 비거나 실패했을 때 원문을 되살려도 되는지 — 구조 위반이면서
            # 잔여 검증(미검증 수치·날조 등)을 전부 통과한 경우만 허용한다.
            # validate_response 는 구조 위반을 UNVERIFIED_COUNT 보다 먼저 반환하므로
            # 위반 종류만 보고 보존하면 환각 수치가 그대로 저장된다.
            _preserve_residual = residual_violations(
                _failed_response,
                bool(tools_called),
                intent=intent,
            )
            _can_preserve = can_preserve_partial_on_structure_violation(
                _validation.violation_type,
                _failed_response,
                bool(tools_called),
                intent=intent,
            )
            logger.warning(
                "output_validator_preserve_gate session=%s violation=%s residual=%s can_preserve=%s",
                session_id[:8] if session_id else "unknown",
                _validation.violation_type,
                ",".join(_preserve_residual) or "-",
                _can_preserve,
            )

            # 재시도: output_validator가 생성한 retry_prompt 사용
            _retry_messages = list(messages)
            _retry_messages.append({"role": "assistant", "content": _failed_response.strip()})
            _retry_messages.append({"role": "user", "content": _validation.retry_prompt})

            _retry_response = ""
            if not await _owns_execution_before_model_start(
                _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
            ):
                return
            async for event in call_stream(
                intent_result=intent_result,
                system_prompt=system_prompt,
                messages=_retry_messages,
                tools=None if _retry_without_tools else tools_for_api,
                model_override=model_override,
                session_id=session_id,
            ):
                etype = event.get("type", "")
                if etype == "heartbeat":
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                elif etype == "delta":
                    _retry_response += event.get("content", "")
                    yield f"data: {json.dumps({'type': 'delta', 'content': event['content']})}\n\n"
                elif etype == "thinking":
                    thinking_summary += event.get("thinking", "")
                    yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                elif etype == "tool_use":
                    tools_called.append(_tool_use_event_snapshot(event))
                    yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': event.get('tool_input', {})})}\n\n"
                elif etype == "tool_result":
                    tool_result_payload = _tool_result_event_snapshot(event)
                    tools_called.append(tool_result_payload)
                    if tool_result_payload.get("is_error"):
                        logger.warning(
                            "stream_retry_tool_result_error: session=%s tool=%s error_type=%s",
                            session_id[:8],
                            tool_result_payload.get("tool_name", ""),
                            tool_result_payload.get("error_type", "tool_error"),
                        )
                    yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                elif etype == "done":
                    _done_display_model = event.get("model", intent_result.model)
                    _done_actual_model = event.get("actual_model") or _done_display_model
                    model_used = _done_display_model
                    actual_model_used = _done_actual_model
                    cost_usd += Decimal(str(event.get("cost", "0")))
                    input_tokens = event.get("input_tokens", 0) or 0
                    output_tokens = event.get("output_tokens", 0) or 0
                    # tools_called는 스트리밍 중 직접 누적한 구조화 이벤트 유지 (done 이벤트로 덮어쓰지 않음)
                elif etype == "error":
                    # F-6: Save partial before returning on validator retry error
                    if _retry_response and _retry_response.strip():
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=_retry_response,
                            reason='validator_retry_error',
                        )
                    elif _can_preserve:
                        # 재작성이 한 글자도 못 쓰고 죽었다 — 게이트를 통과한 원문만 보존한다.
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=_failed_response,
                            reason='validator_retry_error',
                        )
                    yield f"data: {json.dumps({'type': 'error', 'content': event.get('content', '오류'), 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                    return

            # 재시도 응답도 검증 (날조 방지 — 재시도에서도 가짜 결과 차단)
            if not _retry_response.strip():
                logger.error(f"retry_also_empty_response: session={session_id[:8] if session_id else 'unknown'}")
                _partial_to_preserve = _failed_response if _can_preserve else ""
                if not _can_preserve and (_failed_response or "").strip():
                    logger.warning(
                        "output_validator_retry_empty_partial_discarded session=%s violation=%s residual=%s",
                        session_id[:8] if session_id else "unknown",
                        _validation.violation_type,
                        ",".join(_preserve_residual) or "-",
                    )
                if _partial_to_preserve and _partial_to_preserve.strip():
                    await _save_interrupted_partial_message(
                        session_id=session_id,
                        content=_partial_to_preserve,
                        reason="output_validator_retry_empty",
                        execution_id=_execution_id_str,
                    )
                if _execution_id_str:
                    async with get_pool().acquire() as _conn:
                        await _mark_execution_interrupted(
                            _conn,
                            session_id,
                            _execution_id_str,
                            "output_validator_retry_empty",
                            partial_content=_partial_to_preserve,
                            delete_empty_placeholder=False,
                        )
                _empty_retry_notice = (
                    '응답 재검증 결과가 비어 있어 완료 처리하지 않았습니다. 중간 응답은 보존했습니다.'
                    if _partial_to_preserve.strip()
                    else '응답 재검증 결과가 비어 있어 완료 처리하지 않았습니다. 이전 응답은 검증을 통과하지 못해 저장하지 않았습니다.'
                )
                yield f"data: {json.dumps({'type': 'error', 'content': _empty_retry_notice, 'recoverable': True, 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                return
            if _retry_response.strip():
                _retry_validation = validate_response(
                    response_text=_retry_response,
                    tools_called=bool(tools_called),
                    intent=intent,
                    user_message=content,
                )
                if not _retry_validation.is_valid:
                    if _retry_validation.violation_type == "REPORT_STRUCTURE_WEAK" and bool(tools_called):
                        logger.warning(
                            f"retry_weak_report_bypassed: {_retry_validation.message} "
                            f"(tools_called={len(tools_called) if isinstance(tools_called, list) else tools_called})"
                        )
                        full_response = _retry_response
                    elif not str(_retry_validation.violation_type or "").startswith("FABRICATED"):
                        # 2026-09-23 안전망(위 autonomous 분기와 같은 규칙).
                        # 재작성까지 같은 기준에 또 걸리면 턴이 통째로 죽었다.
                        # 원문·재작성문 중 긴 쪽을 정상 답변으로 내보낸다 —
                        # 아래 `full_response = _retry_response` 가 이 값을 쓴다.
                        # 원문은 _can_preserve 게이트를 통과했을 때만 후보가 된다 —
                        # 미검증 수치·날조가 섞인 원문을 되살리지 않기 위해서다.
                        _net_candidates = (
                            (_retry_response, _failed_response) if _can_preserve else (_retry_response,)
                        )
                        if not _can_preserve and (_failed_response or "").strip():
                            logger.warning(
                                "output_validator_retry_failed_original_discarded session=%s violation=%s residual=%s",
                                session_id[:8] if session_id else "unknown",
                                _validation.violation_type,
                                ",".join(_preserve_residual) or "-",
                            )
                        _net_best = max(
                            [
                                _t for _t in _net_candidates
                                if isinstance(_t, str) and _t.strip()
                            ] or [_retry_response],
                            key=lambda _t: len(_t or ""),
                        )
                        logger.warning(
                            f"output_validator_retry_failed_safety_net: {_retry_validation.violation_type} — "
                            f"{_retry_validation.message} (intent={intent}, "
                            f"chars={len(_net_best or '')}, tools_called={bool(tools_called)})"
                        )
                        _retry_response = _net_best
                    else:
                        logger.error(
                            f"output_validator_retry_also_failed: {_retry_validation.violation_type} — "
                            f"{_retry_validation.message} (intent={intent})"
                        )
                        # 재작성이 날조로 폐기될 때, 게이트를 통과한 원문이 있으면
                        # 날조된 재작성문 대신 원문을 보존한다. 통과 못 하면 기존 동작 유지.
                        if _can_preserve:
                            _retry_response = _failed_response
                        elif (_failed_response or "").strip():
                            logger.warning(
                                "output_validator_retry_failed_original_discarded session=%s violation=%s residual=%s",
                                session_id[:8] if session_id else "unknown",
                                _validation.violation_type,
                                ",".join(_preserve_residual) or "-",
                            )
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=_retry_response,
                            reason="output_validator_retry_failed",
                            execution_id=_execution_id_str,
                        )
                        if _execution_id_str:
                            async with get_pool().acquire() as _conn:
                                await _mark_execution_interrupted(
                                    _conn,
                                    session_id,
                                    _execution_id_str,
                                    f"output_validator_retry_failed:{_retry_validation.violation_type}",
                                    partial_content=_retry_response,
                                    delete_empty_placeholder=False,
                                )
                        yield f"data: {json.dumps({'type': 'error', 'content': '응답 재검증에 실패해 완료 처리하지 않았습니다. 중간 응답은 보존했고 같은 지시로 다시 이어서 처리할 수 있습니다.', 'recoverable': True, 'reason': _retry_validation.violation_type, 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                        return
                if _retry_response != _failed_response:
                    _prefill_state.pop("interrupt_reply_boundaries", None)
                full_response = _retry_response
            else:
                logger.error(f"retry_also_empty_response: session={session_id[:8]}")
                if _execution_id_str:
                    async with get_pool().acquire() as _conn:
                        await _mark_execution_interrupted(
                            _conn,
                            session_id,
                            _execution_id_str,
                            "output_validator_retry_empty",
                            partial_content=_failed_response if _can_preserve else "",
                            delete_empty_placeholder=False,
                        )
                yield f"data: {json.dumps({'type': 'error', 'content': '응답 재검증 결과가 비어 있어 완료 처리하지 않았습니다.', 'recoverable': True})}\n\n"
                return

        _critic_verdict = None
        try:
            if response_mode in (_RESPONSE_MODE_FAST, _RESPONSE_MODE_PLAN) or _preserve_realtime_response_enabled():
                logger.info("response_critic_skipped_fast_mode session=%s", session_id[:8])
            else:
                from app.services.response_critic import critique_response

                _critic_verdict = await _heartbeat_asyncio.wait_for(
                    critique_response(
                        user_msg=content,
                        ai_response=full_response,
                        intent=intent,
                        tools_called=tools_called,
                        session_id=session_id,
                    ),
                    timeout=float(os.getenv("CRITIC_TIMEOUT_SEC", "20")),
                )
        except _heartbeat_asyncio.TimeoutError:
            logger.warning("response_critic_timeout session=%s", session_id[:8])
        except Exception as _critic_err:
            logger.warning(f"response_critic_failed: {_critic_err}")

        if _critic_verdict and _critic_verdict.verdict == "REGENERATE":
            logger.warning(
                "response_critic_regenerate: session=%s score=%.3f feedback=%s",
                session_id[:8],
                _critic_verdict.score,
                (_critic_verdict.feedback or "")[:160],
            )
            _preserved_message = await _save_interrupted_partial_message(
                session_id,
                full_response,
                reason="critic_regenerate",
            )
            if _preserved_message:
                yield f"data: {json.dumps({'type': 'partial_preserved', 'message': _preserved_message})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_reset', 'reason': 'critic_regenerate'})}\n\n"

            _critic_retry_messages = list(messages)
            _critic_retry_messages.append({"role": "assistant", "content": full_response.strip()})
            _critic_retry_messages.append(
                {
                    "role": "user",
                    "content": (
                        "이전 응답을 CEO 기준으로 다시 작성하세요. "
                        + (_critic_verdict.feedback or "도구 근거, 완결성, 수치 출처를 보강하세요.")
                    ),
                }
            )
            _critic_retry_response = ""

            if not await _owns_execution_before_model_start(
                _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
            ):
                return
            async for event in call_stream(
                intent_result=intent_result,
                system_prompt=system_prompt,
                messages=_critic_retry_messages,
                tools=tools_for_api,
                model_override=model_override,
                session_id=session_id,
            ):
                etype = event.get("type", "")
                if etype == "heartbeat":
                    yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                elif etype == "delta":
                    _critic_retry_response += event.get("content", "")
                    yield f"data: {json.dumps({'type': 'delta', 'content': event['content']})}\n\n"
                elif etype == "thinking":
                    thinking_summary += event.get("thinking", "")
                    yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                elif etype == "tool_use":
                    tools_called.append(
                        {
                            "type": "tool_use",
                            "tool_name": event["tool_name"],
                            "tool_use_id": event.get("tool_use_id", ""),
                            "tool_input": event.get("tool_input", {}),
                        }
                    )
                    yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': event.get('tool_input', {})})}\n\n"
                elif etype == "tool_result":
                    tool_result_payload = _tool_result_event_snapshot(event)
                    tools_called.append(tool_result_payload)
                    yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                elif etype == "done":
                    _done_display_model = event.get("model", model_used)
                    _done_actual_model = event.get("actual_model") or _done_display_model
                    model_used = _done_display_model
                    actual_model_used = _done_actual_model
                    cost_usd += Decimal(str(event.get("cost", "0")))
                    input_tokens = event.get("input_tokens", 0) or input_tokens
                    output_tokens = event.get("output_tokens", 0) or output_tokens
                elif etype == "error":
                    logger.warning(
                        "response_critic_retry_failed: session=%s error=%s",
                        session_id[:8],
                        event.get("content", "오류"),
                    )
                    _critic_retry_response = ""
                    break

            if _critic_retry_response.strip():
                from app.services.output_validator import validate_response as _critic_validate

                _critic_validation = _critic_validate(
                    response_text=_critic_retry_response,
                    tools_called=bool(tools_called),
                    intent=intent,
                    user_message=content,
                )
                if _critic_validation.is_valid:
                    _prefill_state.pop("interrupt_reply_boundaries", None)
                    full_response = _critic_retry_response

        _completion_contract = None
        _completion_auto_continue_count = 0
        try:
            if _should_enforce_completion_contract(response_mode) and not _preserve_realtime_response_enabled():
                from app.services.response_completion_contract import enforce_completion_contract

                _auto_continue_max = max(0, _COMPLETION_AUTO_CONTINUE_MAX)
                for _contract_attempt in range(_auto_continue_max + 1):
                    _completion_contract = await enforce_completion_contract(
                        response_text=full_response,
                        user_msg=content,
                        session_id=session_id,
                        intent=intent,
                    )
                    if not _completion_contract.adjusted:
                        break

                    _violations = ",".join(_completion_contract.violation_types)
                    if not _completion_contract.requires_continue:
                        full_response = _completion_contract.response_text
                        logger.info(
                            "completion_contract_corrected_without_continue session=%s violations=%s pending=%s",
                            session_id[:8],
                            _violations,
                            _completion_contract.pending_count,
                        )
                        break

                    logger.warning(
                        "completion_contract_needs_continue session=%s attempt=%s/%s violations=%s pending=%s",
                        session_id[:8],
                        min(_contract_attempt + 1, _auto_continue_max),
                        _auto_continue_max,
                        _violations,
                        _completion_contract.pending_count,
                    )
                    if _contract_attempt >= _auto_continue_max:
                        full_response = _completion_contract.response_text
                        if _completion_contract.note:
                            yield f"data: {json.dumps({'type': 'delta', 'content': _completion_contract.note})}\n\n"
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=full_response,
                            reason="completion_contract_unresolved",
                            execution_id=_execution_id_str,
                        )
                        if _execution_id_str:
                            async with get_pool().acquire() as _conn:
                                await _mark_execution_interrupted(
                                    _conn,
                                    session_id,
                                    _execution_id_str,
                                    f"completion_contract_unresolved:{_violations}",
                                    partial_content=full_response,
                                    delete_empty_placeholder=False,
                                )
                        yield f"data: {json.dumps({'type': 'error', 'content': '최종 완료보고 조건을 만족하지 못해 완료 처리하지 않았습니다. 중간 응답은 보존했고 자동 이어쓰기를 재시도할 수 있습니다.', 'recoverable': True, 'reason': 'completion_contract_unresolved', 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                        return

                    _completion_auto_continue_count += 1
                    yield f"data: {json.dumps({'type': 'heartbeat', 'phase': 'completion_auto_continue', 'attempt': _completion_auto_continue_count})}\n\n"
                    _continue_messages = list(messages)
                    _continue_messages.append({"role": "assistant", "content": full_response.strip()})
                    _continue_messages.append(
                        {
                            "role": "user",
                            "content": (
                                "이전 응답은 최종 완료보고 조건을 만족하지 못했습니다. "
                                "중간 보고로 끝내지 말고 남은 확인/조치/검증을 계속 수행하세요. "
                                "응답 마지막에는 사용자의 원 요청에 대한 최종 완료보고를 명확히 작성하고, "
                                "커밋/푸시/배포/문서/미완료 항목이 있으면 상태를 구체적으로 보고하세요. "
                                f"완료 위반 사유: {_violations or 'completion_contract_adjusted'}"
                            ),
                        }
                    )
                    _continue_response = ""
                    if not await _owns_execution_before_model_start(
                        _execution_id_str, _expected_execution_write_epoch(_execution_id_str), _prefill_state,
                    ):
                        return
                    async for event in call_stream(
                        intent_result=intent_result,
                        system_prompt=system_prompt,
                        messages=_continue_messages,
                        tools=tools_for_api,
                        model_override=model_override,
                        session_id=session_id,
                    ):
                        etype = event.get("type", "")
                        if etype == "heartbeat":
                            yield f"data: {json.dumps({'type': 'heartbeat'})}\n\n"
                        elif etype == "delta":
                            _delta = event.get("content", "")
                            _continue_response += _delta
                            yield f"data: {json.dumps({'type': 'delta', 'content': _delta})}\n\n"
                        elif etype == "thinking":
                            thinking_summary += event.get("thinking", "")
                            yield f"data: {json.dumps({'type': 'thinking', 'thinking': event['thinking']})}\n\n"
                        elif etype == "tool_use":
                            tools_called.append(
                                {
                                    "type": "tool_use",
                                    "tool_name": event["tool_name"],
                                    "tool_use_id": event.get("tool_use_id", ""),
                                    "tool_input": event.get("tool_input", {}),
                                }
                            )
                            yield f"data: {json.dumps({'type': 'tool_use', 'tool_name': event['tool_name'], 'tool_use_id': event.get('tool_use_id', ''), 'tool_input': event.get('tool_input', {})})}\n\n"
                        elif etype == "tool_result":
                            tool_result_payload = _tool_result_event_snapshot(event)
                            tools_called.append(tool_result_payload)
                            yield f"data: {json.dumps(_tool_result_event_snapshot(event, content_limit=300))}\n\n"
                        elif etype == "yellow_limit":
                            yield f"data: {json.dumps({'type': 'yellow_limit', 'content': event.get('content', ''), 'tool_name': event.get('tool_name', ''), 'consecutive_count': event.get('consecutive_count', 0)})}\n\n"
                        elif etype == "done":
                            _done_display_model = event.get("model", model_used or intent_result.model)
                            _done_actual_model = event.get("actual_model") or _done_display_model
                            model_used = _done_display_model
                            actual_model_used = _done_actual_model
                            cost_usd += Decimal(str(event.get("cost", "0")))
                            input_tokens += event.get("input_tokens", 0) or 0
                            output_tokens += event.get("output_tokens", 0) or 0
                            thinking_summary = event.get("thinking_summary") or thinking_summary
                        elif etype == "error":
                            logger.warning(
                                "completion_auto_continue_error session=%s attempt=%s error=%s",
                                session_id[:8],
                                _completion_auto_continue_count,
                                str(event.get("content") or "")[:160],
                            )
                            break

                    if not _continue_response.strip():
                        full_response = _completion_contract.response_text
                        if _completion_contract.note:
                            yield f"data: {json.dumps({'type': 'delta', 'content': _completion_contract.note})}\n\n"
                        await _save_interrupted_partial_message(
                            session_id=session_id,
                            content=full_response,
                            reason="completion_contract_continue_empty",
                            execution_id=_execution_id_str,
                        )
                        if _execution_id_str:
                            async with get_pool().acquire() as _conn:
                                await _mark_execution_interrupted(
                                    _conn,
                                    session_id,
                                    _execution_id_str,
                                    f"completion_contract_continue_empty:{_violations}",
                                    partial_content=full_response,
                                    delete_empty_placeholder=False,
                                )
                        yield f"data: {json.dumps({'type': 'error', 'content': '최종 완료보고 자동 이어쓰기 결과가 비어 있어 완료 처리하지 않았습니다. 중간 응답은 보존했습니다.', 'recoverable': True, 'reason': 'completion_contract_continue_empty', 'model': model_used or intent_result.model, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens})}\n\n"
                        return

                    full_response = f"{full_response.rstrip()}\n\n{_continue_response.strip()}".strip()
            else:
                logger.info("completion_contract_skipped_fast_mode session=%s", session_id[:8])
        except Exception as _contract_err:
            logger.warning(f"completion_contract_check_failed: {_contract_err}")

        # ═══ Phase B-Final: 보고·분석 응답에 권장안 및 권장 사유 누락 시 실시간 하단 보강 ═══
        try:
            if (
                _requires_recommendation_with_reason(content, intent, full_response)
                and not _has_recommendation_with_reason(full_response)
            ):
                _rec_block = await _synthesize_missing_recommendation_block(
                    content,
                    full_response,
                    intent=intent,
                )
                if _rec_block:
                    _rec_delta = f"\n\n{_rec_block}"
                    full_response = f"{full_response.rstrip()}{_rec_delta}".strip()
                    yield f"data: {json.dumps({'type': 'delta', 'content': _rec_delta})}\n\n"
                    logger.info(
                        "recommendation_with_reason_appended session=%s intent=%s chars=%d",
                        session_id[:8],
                        intent,
                        len(_rec_block),
                    )
        except Exception as _rec_err:
            logger.warning("recommendation_append_skipped session=%s error=%s", session_id[:8], _rec_err)

        # ═══ #19: Phase C — 응답 저장 (별도 커넥션) ═══
        if _is_empty_final_answer(
            full_response.removeprefix(_applied_switch_banner),
            bool(_timer.tool_calls) or any(event.get("type") == "tool_use" for event in tools_called),
        ):
            yield await _finish_stream_answer_failure(
                session_id, _execution_id_str, "empty_final_answer", full_response,
            )
            return
        _thinking_truncated = (thinking_summary or "")[:2000] or None
        if thinking_summary and len(thinking_summary) > 2000:
            logger.info(f"thinking_truncated original_len={len(thinking_summary)} session={session_id[:8]}")
        _final_response_duration_sec = _response_duration_sec()
        await _save_and_update_session(
            sid, full_response,
            session_id_str=session_id,
            raw_messages=raw_messages,
            model_used=model_used,
            actual_model=actual_model_used,
            intent=intent,
            cost=cost_usd,
            tokens_in=input_tokens,
            tokens_out=output_tokens,
            tools_called=tools_called,
            thinking_summary=_thinking_truncated,
            response_duration_sec=_final_response_duration_sec,
            auto_save_check=True,
            notify_user_id=user_id,
            fallback_info=_retry_fallback_chain or None,
            **_artifact_chain_kwargs,
        )

        try:
            _duration_sec = _final_response_duration_sec
            _mode_details = json.dumps(
                {
                    "response_mode": response_mode,
                    "response_duration_sec": _duration_sec,
                    "response_duration_ms": int(round(_duration_sec * 1000)),
                    "duration_sec": _duration_sec,
                    "duration_ms": int(round(_duration_sec * 1000)),
                    "tool_event_count": len(tools_called or []),
                    "completion_auto_continue_count": _completion_auto_continue_count,
                    "critic_skipped": response_mode in (_RESPONSE_MODE_FAST, _RESPONSE_MODE_PLAN),
                },
                ensure_ascii=False,
            )
            async with get_pool().acquire() as _mode_conn:
                await _mode_conn.execute(
                    """
                    UPDATE chat_messages
                    SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $1::jsonb
                    WHERE id = (
                        SELECT id FROM chat_messages
                        WHERE session_id = $2 AND role = 'assistant'
                        ORDER BY created_at DESC LIMIT 1
                    )
                    """,
                    _mode_details,
                    sid,
                )
            logger.info(
                "chat_response_mode_recorded session=%s mode=%s duration_sec=%.3f tools=%s auto_continue=%s",
                session_id[:8],
                response_mode,
                _duration_sec,
                len(tools_called or []),
                _completion_auto_continue_count,
            )
        except Exception as _mode_save_err:
            logger.warning("chat_response_mode_record_failed session=%s error=%s", session_id[:8], _mode_save_err)

        # ═══ Phase C-1.5: Output Validator violation → quality_details 기록 ═══
        if not _validation.is_valid and not _should_bypass_validator_for_realtime(_validation, full_response):
            try:
                _violation_details = json.dumps({
                    "violation_type": _validation.violation_type,
                    "violation_message": _validation.message,
                    "retried": True,
                    "original_response_len": len(_failed_response) if '_failed_response' in dir() else 0,
                })
                async with get_pool().acquire() as _viol_conn:
                    await _viol_conn.execute(
                        """
                        UPDATE chat_messages
                        SET quality_details = $1::jsonb,
                            quality_score = CASE WHEN quality_score IS NULL THEN 0.2 ELSE LEAST(quality_score, 0.3) END
                        WHERE id = (
                            SELECT id FROM chat_messages
                            WHERE session_id = $2 AND role = 'assistant'
                            ORDER BY created_at DESC LIMIT 1
                        )
                        """,
                        _violation_details, sid,
                    )
                logger.info(
                    "output_validator_violation_recorded: %s session=%s",
                    _validation.violation_type,
                    session_id[:8] if session_id else "",
                )
            except Exception as _viol_err:
                logger.warning(f"output_validator_violation_save_error: {_viol_err}")

        # ═══ Phase C-1.6: Completion contract correction → quality_details 기록 ═══
        if _completion_contract and _completion_contract.adjusted:
            try:
                _contract_details = json.dumps(_completion_contract.quality_details(), ensure_ascii=False)
                async with get_pool().acquire() as _contract_conn:
                    await _contract_conn.execute(
                        """
                        UPDATE chat_messages
                        SET quality_details = COALESCE(quality_details, '{}'::jsonb) || $1::jsonb,
                            quality_score = CASE WHEN quality_score IS NULL THEN 0.6 ELSE LEAST(quality_score, 0.6) END
                        WHERE id = (
                            SELECT id FROM chat_messages
                            WHERE session_id = $2 AND role = 'assistant'
                            ORDER BY created_at DESC LIMIT 1
                        )
                        """,
                        _contract_details,
                        sid,
                    )
                logger.info(
                    "completion_contract_recorded session=%s pending=%s",
                    session_id[:8],
                    _completion_contract.pending_count,
                )
            except Exception as _contract_save_err:
                logger.warning(f"completion_contract_save_error: {_contract_save_err}")

        # ═══ Phase C-2: Memory Upgrade Background Tasks ═══
        import asyncio as _bg_asyncio
        # F2: Fact Extraction (핵심사실 추출)
        # 자동 턴(system_trigger/auto_reaction/자동보고)은 시스템 문구라 사실 추출을
        # 예약하지 않는다. 대표님 판정·개입처럼 사람 지시를 시스템 경로로 싣는
        # 호출만 fact_input_is_human=True 로 보존한다.
        if _is_automatic_turn_input(content, intent_override) and not fact_input_is_human:
            logger.info(
                "fact_extraction_skipped_auto_turn session=%s source=%s",
                str(session_id)[:8], intent_override or "legacy_prefix",
            )
        else:
            try:
                from app.services.fact_extractor import extract_facts
                _bg_asyncio.create_task(
                    extract_facts(content, full_response, session_id,
                                  workspace_id=None,
                                  project=_normalized_project)
                )
            except Exception as _bg_err:
                logger.debug("bg_fact_extraction_launch_error", error=str(_bg_err))
        # F-LLMOps: Chat trace -> llmops_traces
        try:
            from app.services.llmops_chat_hook import record_chat_trace
            _lv = locals()
            _bg_asyncio.create_task(record_chat_trace(
                session_id=session_id,
                execution_id=_lv.get('_execution_id_str'),
                project=_normalized_project,
                user_message=content or "",
                ai_response=full_response or "",
                model=_lv.get('model_used'),
                duration_sec=_duration_sec,
                cost=_lv.get('cost'),
                tokens_in=_lv.get('tokens_in', 0),
                tokens_out=_lv.get('tokens_out', 0),
                tools_called=tools_called,
                intent=_lv.get('intent'),
            ))
        except Exception:
            pass
        # F8: CEO Pattern Tracking
        try:
            from app.services.ceo_pattern_tracker import track_interaction
            _bg_asyncio.create_task(
                track_interaction(content, workspace_name=workspace_name, intent=intent)
            )
        except Exception as _bg_err:
            logger.debug("bg_ceo_pattern_launch_error", error=str(_bg_err))
        # F11: Self-Evaluation
        try:
            from app.services.self_evaluator import evaluate_response
            # 최근 저장된 assistant message ID 조회
            async with get_pool().acquire() as _eval_conn:
                _last_msg = await _eval_conn.fetchval(
                    "SELECT id::text FROM chat_messages WHERE session_id = $1 AND role = 'assistant' ORDER BY created_at DESC LIMIT 1",
                    sid,
                )
            if _last_msg:
                _bg_asyncio.create_task(
                    evaluate_response(content, full_response, _last_msg,
                                       session_id=session_id, project=_normalized_project,
                                       prev_messages=messages[-8:] if messages else None)
                )
        except Exception as _bg_err:
            logger.debug("bg_self_eval_launch_error", error=str(_bg_err))
        # F11-R: auto_reflexion_loop — Reflexion 완전 자동 루프 (백그라운드)
        # score < 0.5 시 correction_directive 저장, 3회 연속 실패 시 strategy_update 저장
        try:
            from app.services.self_evaluator import auto_reflexion_loop
            _bg_asyncio.create_task(
                auto_reflexion_loop(
                    query=content,
                    response=full_response,
                    project=_normalized_project or workspace_name,
                    session_id=session_id,
                )
            )
        except Exception as _bg_err:
            logger.debug("bg_auto_reflexion_launch_error", error=str(_bg_err))

        # 시맨틱 캐시 저장 (도구 사용 + quality >= 0.7인 응답만)
        if tools_called and len(full_response) > 200 and response_mode != _RESPONSE_MODE_PLAN:
            try:
                from app.services.semantic_cache import SemanticCache
                _sem_cache_store = SemanticCache(pool=get_pool())
                _ws_id = sp_row["workspace_id"] if sp_row and sp_row.get("workspace_id") else None
                _bg_asyncio.create_task(
                    _sem_cache_store.store(content, full_response, quality_score=0.7, workspace_id=_ws_id)
                )
            except Exception as _sc_store_err:
                logger.debug(f"semantic_cache_store_skipped: {_sc_store_err}")

        # 누적 비용 업데이트
        _session_cost += float(cost_usd)
        _session_turns += 2  # user + assistant

        # confidence_label: DB/도구 사용 여부로 신뢰도 레이블 산출
        _DB_TOOLS = {"query_database", "query_project_database", "read_remote_file",
                     "list_remote_dir", "run_remote_command", "get_all_service_status",
                     "health_check", "check_task_status", "read_task_logs"}
        _used_tool_names = {t.get("tool_name", "") for t in tools_called if isinstance(t, dict) and t.get("type") == "tool_use"}
        _has_db = bool(_used_tool_names & _DB_TOOLS)
        if not tools_called:
            _confidence_label = "ai_inference"
        elif _has_db and len(_used_tool_names - _DB_TOOLS) == 0:
            _confidence_label = "db_realtime"
        elif _has_db:
            _confidence_label = "mixed"
        else:
            _confidence_label = None  # 도구 사용했지만 DB 아닌 경우 (웹검색 등) — 레이블 미표시
        _stream_state_map = globals().get("_streaming_state", {})
        _done_stream_state = _stream_state_map.get(session_id, {}) if isinstance(_stream_state_map, dict) else {}
        _fb_info = _done_stream_state.get("fallback_info") if isinstance(_done_stream_state, dict) else None
        yield f"data: {json.dumps({'type': 'done', 'stream_id': _stream_id, 'intent': intent, 'model': model_used, 'requested_model': _turn_contract.requested_model if _turn_contract.user_pinned and _turn_contract.requested_model != model_used else None, 'fallback_reason': (_fb_info or {}).get('reason') if _fb_info else None, 'cost': str(cost_usd), 'input_tokens': input_tokens, 'output_tokens': output_tokens, 'duration_sec': _final_response_duration_sec, 'duration_ms': int(round(_final_response_duration_sec * 1000)), 'thinking_summary': (thinking_summary[:2000] if thinking_summary else None), 'session_cost': f'${_session_cost:.2f}', 'session_turns': _session_turns, 'confidence_label': _confidence_label})}\n\n"

    finally:
        # ContextVar set/reset이 async generator/Task 경계에서 분리되면 ValueError 발생.
        # 역순 reset + helper 가드로 producer 사망(SSE 스트림 끊김) 방지.
        _safe_reset_context_var(_current_todo_context, _todo_context_token_mid, label=f"todo_mid:{session_id[:8]}")
        _safe_reset_context_var(_current_todo_context, _todo_context_token, label=f"todo_init:{session_id[:8]}")
        _plan_mode_guard.reset_response_mode(_plan_mode_token)
        if _tenant_token is not None:
            _safe_reset_context_var(current_tenant_id, _tenant_token)
        if _session_token is not None:
            _safe_reset_context_var(current_chat_session_id, _session_token)
        if _role_turn_token is not None:
            _safe_reset_context_var(current_chat_turn, _role_turn_token)
        _safe_reset_context_var(_current_execution_id, _execution_token)
        _patrol_guard.reset_turn(_patrol_token)
        # `set_streaming` 은 함수 중간(≈11234행)에서 import 한다. 그 전에
        # 예외가 나면 이 finally 가 `UnboundLocalError: set_streaming` 을
        # 던지고 **진짜 오류를 가린다.**
        #
        # 2026-09-14 `ask_session` 첫 시험에서 정확히 그랬다. 실패 사유가
        # "cannot access local variable 'set_streaming'" 으로만 남아서
        # 무엇이 잘못됐는지 알 수 없었다. 여기서 다시 import 해 원래 오류가
        # 그대로 올라가게 한다.
        # 구간 계측을 남긴다. **어떻게 끝나든** 남겨야 한다 — 실패한 턴이
        # 오래 걸린 경우가 가장 알고 싶은 것인데, 성공한 턴만 재면 그게 빠진다.
        try:
            _timer.save()
        except Exception:
            pass

        try:
            from app.core.interrupt_queue import set_streaming as _clear_streaming

            if not locals().get("_prefill_state", {}).get("_model_start_fenced"):
                _clear_streaming(session_id, False)
        except Exception as _clear_err:
            logger.debug(
                "set_streaming_clear_failed session=%s error=%s",
                session_id[:8], str(_clear_err)[:120],
            )


# ── CEO 채팅 학습 트리거 ────────────────────────────────────────────
_LEARNING_TRIGGERS = {
    "correction": ["아니", "틀렸", "그게 아니라", "다시 해", "잘못", "아닌데"],
    "preference": ["항상", "앞으로", "기억해", "절대", "반드시", "무조건", "금지"],
    "positive": ["잘했", "좋아", "이대로", "완벽", "훌륭", "정확"],
}


async def _detect_and_save_learning(
    session_id: str,
    user_msg: str,
    project: str = None,
) -> bool:
    """CEO 메시지에서 학습 신호 감지 → observation 자동 저장.

    Returns: True if learning was saved
    """
    detected_category = None
    for category, triggers in _LEARNING_TRIGGERS.items():
        if any(t in user_msg for t in triggers):
            detected_category = category
            break

    if not detected_category:
        return False

    import hashlib
    key = f"chat_learning_{hashlib.md5(user_msg[:50].encode()).hexdigest()[:8]}"

    if detected_category == "correction":
        content = f"CEO 교정: '{user_msg[:100]}' → AI 응답 수정 필요"
        confidence = 0.7
        save_category = "ceo_correction"
    elif detected_category == "preference":
        content = f"CEO 선호: {user_msg[:200]}"
        confidence = 0.8
        save_category = "ceo_preference"
    else:  # positive
        content = f"CEO 긍정 피드백: {user_msg[:100]}"
        confidence = 0.6
        save_category = "ceo_preference"

    try:
        from app.core.memory_recall import save_observation
        await save_observation(
            category=save_category,
            key=key,
            content=content,
            source="chat_learning",
            confidence=confidence,
            project=project,
        )
        logger.info(f"chat_learning_saved: category={save_category} key={key} session={session_id[:8]}")
        return True
    except Exception as e:
        logger.warning(f"chat_learning_save_failed: {e}")
        return False


async def _auto_save_session_note(session_id: str, messages: List[Dict[str, Any]]) -> None:
    """20턴 컴팩션 시 자동 세션 노트 저장 (백그라운드 태스크)."""
    try:
        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()
        await mgr.save_session_note(session_id=session_id, messages=messages)
        logger.info(f"auto_save_session_note: session_id={session_id}")
    except Exception as e:
        logger.warning(f"auto_save_session_note error: {e}")


async def _auto_observe_session(messages: List[Dict[str, Any]]) -> None:
    """세션 종료 시 자동 패턴 관찰 (백그라운드 태스크, AADS-186E-3)."""
    try:
        from app.services.memory_manager import get_memory_manager
        mgr = get_memory_manager()
        await mgr.auto_observe_from_session(messages)
        logger.info("auto_observe_session: 완료")
    except Exception as e:
        logger.warning(f"auto_observe_session error: {e}")


async def _auto_extract_mid_conversation_lessons(
    session_id: str,
    messages: List[Dict[str, Any]],
) -> None:
    """20턴마다 대화 중 실시간 교훈 추출 (백그라운드 태스크, AADS-P1-1).
    세션 ID로 워크스페이스 이름을 조회하여 프로젝트를 결정하고
    experience_extractor의 extract_mid_conversation_lessons()를 호출하여
    ai_observations에 experience_lesson 카테고리로 저장.
    """
    try:
        # 세션의 워크스페이스 이름에서 프로젝트 코드 추출
        project = "AADS"
        try:
            pool = get_pool()
            async with pool.acquire() as _conn:
                ws_name = await _conn.fetchval(
                    """
                    SELECT w.name FROM chat_workspaces w
                    JOIN chat_sessions s ON s.workspace_id = w.id
                    WHERE s.id = $1
                    """,
                    uuid.UUID(session_id),
                )
            if ws_name:
                import re as _re
                _m = _re.match(r"\[([A-Z0-9]{2,10})\]", ws_name.strip())
                project = _m.group(1) if _m else ws_name.strip().upper()[:10]
        except Exception as _proj_err:
            logger.debug(f"_auto_extract_mid_conversation_lessons: project 조회 실패 {_proj_err}")

        from app.memory.experience_extractor import extract_mid_conversation_lessons
        saved = await extract_mid_conversation_lessons(
            messages=messages,
            project=project,
        )
        logger.info(f"auto_extract_mid_conversation_lessons: project={project} saved={saved}")
    except Exception as e:
        logger.warning(f"auto_extract_mid_conversation_lessons error: {e}")


async def toggle_bookmark(message_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "toggle_bookmark")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE chat_messages SET bookmarked = NOT bookmarked WHERE id = $1 AND tenant_id = $2 RETURNING *",
            uuid.UUID(message_id),
            tenant_uuid,
        )
        return _row_to_dict(row) if row else None


async def update_message(message_id: str, new_content: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """사용자 메시지 내용 수정 (role=user만 허용). edited_at 기록. B2: CEO 교정 학습."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "update_message")
    async with get_pool().acquire() as conn:
        # B2: 수정 전 원본 내용 조회
        original_row = await conn.fetchrow(
            "SELECT content, session_id FROM chat_messages WHERE id = $1 AND tenant_id = $2 AND role = 'user'",
            uuid.UUID(message_id),
            tenant_uuid,
        )
        original_content = original_row["content"] if original_row else None
        original_session_id = original_row["session_id"] if original_row else None

        row = await conn.fetchrow(
            """
            UPDATE chat_messages
            SET content = $2, edited_at = NOW()
            WHERE id = $1 AND tenant_id = $3 AND role = 'user'
            RETURNING *
            """,
            uuid.UUID(message_id),
            new_content,
            tenant_uuid,
        )

        # B2: CEO correction learning — 수정 내용을 memory_facts에 저장
        if row and original_content and original_content != new_content:
            try:
                # 프로젝트 정보 조회
                proj_row = await conn.fetchrow(
                    """SELECT w.name FROM chat_workspaces w
                       JOIN chat_sessions s ON s.workspace_id = w.id
                       WHERE s.id = $1""",
                    original_session_id,
                )
                proj_name = proj_row["name"] if proj_row else None
                # 프로젝트 정규화
                _proj = normalize_project_label(proj_name)

                diff_summary = f"원본: {original_content[:150]} → 수정: {new_content[:150]}"
                await conn.execute(
                    """INSERT INTO memory_facts (session_id, project, category, subject, detail, confidence, tags)
                       VALUES ($1, $2, 'ceo_instruction', $3, $4, 0.9, ARRAY['ceo_correction', 'learning'])""",
                    original_session_id,
                    _proj,
                    f"CEO 교정: {new_content[:80]}",
                    diff_summary[:500],
                )
                logger.info("b2_ceo_correction_saved", message_id=message_id[:8])
            except Exception as e_b2:
                logger.debug("b2_ceo_correction_error", error=str(e_b2))

        return _row_to_dict(row) if row else None


async def retract_user_message(message_id: str, tenant_id: Optional[str] = None) -> dict[str, Any]:
    """잘못 보낸 지시를 회수한다.

    삭제와 다른 일이다. `delete_message_and_response` 는 행을 지울 뿐이고,
    2026-09-17 확인 결과 세 가지를 하지 않는다.

    1. **진행 중인 실행을 멈추지 않는다.** `chat_turn_executions` 를 전혀
       건드리지 않아, 메시지를 지워도 그 턴은 계속 돌며 도구를 더 실행하고
       새 응답 버블을 만든다.
    2. **되돌릴 수 없다.** 하드 DELETE 다. `deleted_at` 컬럼이 이미 있고
       읽기 모델도 `deleted_at IS NULL` 로 거르는데(chat_read_model.py),
       쓰는 코드가 없어 47,339행 중 0행이었다 — 절반만 지어진 기능이다.
    3. **대기 중인 추가지시를 남긴다.** 회수한 지시에 딸린 추가지시가
       그대로 남아 다음 턴에 얹힌다.

    그래서 회수는 넷을 함께 한다 — 실행 중단 · 소프트 삭제 · 추가지시 취소 ·
    CLI 기억 차단.

    **이미 실행된 도구는 되돌리지 않는다.** 최근 7일 assistant 7,301건 중
    1,165건이 도구를 호출했다. 배포나 파일 수정이었다면 회수해도 그 일은
    일어난 뒤다. 무엇이 실행됐는지 돌려주고, 화면이 그대로 알린다.
    """
    tenant_uuid = _require_tenant_uuid(tenant_id, "retract_user_message")
    mid = uuid.UUID(str(message_id))

    async with get_pool().acquire() as conn:
        msg = await conn.fetchrow(
            """
            SELECT id, session_id, role, created_at, execution_id
              FROM chat_messages
             WHERE id = $1 AND tenant_id = $2 AND deleted_at IS NULL
            """,
            mid, tenant_uuid,
        )
        if not msg or msg["role"] != "user":
            return {"retracted": False, "reason": "not_found_or_not_user_message"}

        session_id = msg["session_id"]

        # ① 이 지시로 시작된 실행을 찾아 멈춘다. 먼저 멈추지 않으면 아래에서
        #    숨긴 자리표시자에 계속 쓴다.
        executions = await conn.fetch(
            """
            UPDATE chat_turn_executions
               SET status = 'cancelled',
                   completed_at = COALESCE(completed_at, NOW()),
                   updated_at = NOW(),
                   lease_expires_at = NULL,
                   owner_instance = NULL,
                   error_message = COALESCE(error_message, 'retracted_by_user')
             WHERE user_message_id = $1
               AND status IN ('running', 'retrying', 'interrupted')
         RETURNING id, assistant_message_id
            """,
            mid,
        )
        execution_ids = [r["id"] for r in executions]

        # 세션이 그 실행을 현재 실행으로 붙들고 있으면 놓아준다. 남겨두면
        # 다음 지시가 "이미 응답 중" 으로 막힌다.
        if execution_ids:
            await conn.execute(
                """
                UPDATE chat_sessions
                   SET current_execution_id = NULL, updated_at = NOW()
                 WHERE id = $1 AND current_execution_id = ANY($2::uuid[])
                """,
                session_id, execution_ids,
            )

        # ② 이미 실행된 도구를 모은다. 되돌릴 수 없는 것들이므로 숨기지 않는다.
        tool_rows = await conn.fetch(
            """
            SELECT tools_called
              FROM chat_messages
             WHERE session_id = $1
               AND role = 'assistant'
               AND created_at >= $2
               AND tools_called IS NOT NULL
               AND tools_called::text NOT IN ('[]', 'null', '{}')
               AND ($3::uuid[] IS NULL OR execution_id = ANY($3::uuid[]) OR execution_id IS NULL)
             ORDER BY created_at ASC
             LIMIT 20
            """,
            session_id, msg["created_at"], execution_ids or None,
        )
        tools_ran: list[str] = []
        for row in tool_rows:
            raw = row["tools_called"]
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, list):
                for item in parsed:
                    name = item.get("name") if isinstance(item, dict) else str(item)
                    if name and name not in tools_ran:
                        tools_ran.append(str(name))

        # ③ 지시와 그 답변을 소프트 삭제한다. 지우지 않는 이유 — 무엇을
        #    회수했는지 나중에 물을 수 있어야 한다. 읽기 모델이 이미 거른다.
        #    **답변은 이 지시의 것만 내린다.** 실행으로 묶인 것이 있으면 그것을
        #    쓰고, 없으면 바로 다음 답변 한 건까지만 — 세션 전체를 내리면
        #    회수가 아니라 대화 파괴다. `execution_id` 가 없는 과거 행이
        #    있어 두 경로를 다 둔다.
        next_assistant_id = None
        if not execution_ids:
            next_assistant_id = await conn.fetchval(
                """
                SELECT id FROM chat_messages
                 WHERE session_id = $1 AND tenant_id = $3 AND role = 'assistant'
                   AND created_at > $2 AND deleted_at IS NULL
                 ORDER BY created_at ASC LIMIT 1
                """,
                session_id, msg["created_at"], tenant_uuid,
            )
        hidden = await conn.execute(
            """
            UPDATE chat_messages
               SET deleted_at = NOW(), edited_at = NOW()
             WHERE tenant_id = $3
               AND deleted_at IS NULL
               AND session_id = $2
               AND (
                    id = $1
                 OR ($4::uuid[] IS NOT NULL AND role = 'assistant'
                     AND execution_id = ANY($4::uuid[]))
                 OR ($5::uuid IS NOT NULL AND id = $5::uuid)
               )
            """,
            mid, session_id, tenant_uuid, execution_ids or None, next_assistant_id,
        )

        # ④ 이 지시에 딸려 대기 중인 추가지시도 함께 무른다.
        cancelled = await conn.fetch(
            """
            UPDATE chat_messages
               SET intent = 'interrupt_cancelled', edited_at = NOW()
             WHERE session_id = $1
               AND role = 'user'
               AND intent = ANY($2::text[])
               AND created_at >= $3
               AND NOT EXISTS (
                   SELECT 1 FROM chat_turn_executions te WHERE te.user_message_id = chat_messages.id
               )
            RETURNING id
            """,
            session_id,
            ["queued_interrupt", "interrupt_needs_confirm", "interrupt_confirmed"],
            msg["created_at"],
        )
        try:
            await _interrupt_lifecycle.mark_cancelled(conn, session_id, [row["id"] for row in cancelled])
        except Exception as _cancel_err:
            logger.warning("interrupt_cancel_state_failed session=%s error=%s", str(session_id)[:8], str(_cancel_err)[:160])

    def _n(result: str) -> int:
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    # ⑤ 모델의 기억은 DB 밖에도 있다. CLI 릴레이 세션(--resume)의 JSONL 에
    #    그대로 남아, DB 에서 지워도 다음 턴에 모델이 계속 본다. 그 연결을
    #    끊어 다음 턴이 DB 이력만 보고 시작하게 한다. 비용은 그 한 턴의
    #    프롬프트가 커지는 것뿐이다.
    relay_cleared = False
    try:
        from app.services.model_selector import _relay_clear_aads_session_for_oauth_fallback
        await _relay_clear_aads_session_for_oauth_fallback(str(session_id))
        relay_cleared = True
    except Exception as relay_err:
        logger.warning(
            "retract_relay_clear_failed session=%s error=%s",
            str(session_id)[:8], str(relay_err)[:160],
        )

    # 화면 개수는 여기서 맞춘다. 소프트 삭제라 DELETE 카운트가 없다.
    hidden_count = _n(hidden)
    if hidden_count:
        async with get_pool().acquire() as conn:
            await conn.execute(
                """
                UPDATE chat_sessions
                   SET message_count = GREATEST(message_count - $2, 0), updated_at = NOW()
                 WHERE id = $1 AND tenant_id = $3
                """,
                session_id, hidden_count, tenant_uuid,
            )

    logger.info(
        "message_retracted session=%s message=%s hidden=%d executions=%d "
        "interrupts_cancelled=%d tools_ran=%d relay_cleared=%s",
        str(session_id)[:8], str(mid)[:8], hidden_count, len(execution_ids),
        len(cancelled), len(tools_ran), relay_cleared,
    )
    return {
        "retracted": True,
        "session_id": str(session_id),
        "hidden_messages": hidden_count,
        "stopped_executions": len(execution_ids),
        "cancelled_interrupts": len(cancelled),
        # 되돌릴 수 없는 것. 화면이 이것을 그대로 보여준다.
        "tools_already_run": tools_ran,
        "relay_memory_cleared": relay_cleared,
    }


async def delete_message_and_response(message_id: str, tenant_id: Optional[str] = None) -> int:
    """
    사용자 메시지 삭제 + 바로 뒤의 AI 응답도 함께 삭제.
    방식A(수정재전송)에서 기존 메시지+응답 제거 용도.
    Returns 삭제된 메시지 수.
    """
    tenant_uuid = _require_tenant_uuid(tenant_id, "delete_message_and_response")
    async with get_pool().acquire() as conn:
        # 먼저 해당 메시지 정보 조회
        msg = await conn.fetchrow(
            "SELECT id, session_id, role, created_at FROM chat_messages WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(message_id),
            tenant_uuid,
        )
        if not msg:
            return 0

        session_id = msg["session_id"]
        created_at = msg["created_at"]

        # 해당 메시지 + 바로 다음 AI 응답 삭제
        # (created_at 이후 가장 가까운 assistant 메시지 1개)
        next_ai = await conn.fetchrow(
            """
            SELECT id FROM chat_messages
            WHERE session_id = $1 AND tenant_id = $3 AND role = 'assistant' AND created_at > $2
            ORDER BY created_at ASC LIMIT 1
            """,
            session_id,
            created_at,
            tenant_uuid,
        )

        ids_to_delete = [msg["id"]]
        if next_ai:
            ids_to_delete.append(next_ai["id"])

        async with conn.transaction():
            deleted = await conn.execute(
                "DELETE FROM chat_messages WHERE id = ANY($1::uuid[]) AND tenant_id = $2",
                ids_to_delete,
                tenant_uuid,
            )
            count = int(deleted.split()[-1])

            # message_count 갱신
            if count > 0:
                await conn.execute(
                    "UPDATE chat_sessions SET message_count = GREATEST(message_count - $2, 0), updated_at = NOW() WHERE id = $1 AND tenant_id = $3",
                    session_id,
                    count,
                    tenant_uuid,
                )
        return count


async def search_messages(query: str, workspace_id: Optional[str] = None, limit: int = 20, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "search_messages")
    async with get_pool().acquire() as conn:
        if workspace_id:
            rows = await conn.fetch(
                """
                SELECT m.* FROM chat_messages m
                JOIN chat_sessions s ON s.id = m.session_id
                WHERE s.workspace_id = $1
                  AND s.tenant_id = $4
                  AND m.tenant_id = $4
                  AND to_tsvector('simple', m.content) @@ plainto_tsquery('simple', $2)
                ORDER BY m.created_at DESC LIMIT $3
                """,
                uuid.UUID(workspace_id),
                query,
                limit,
                tenant_uuid,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT * FROM chat_messages
                WHERE tenant_id = $3
                  AND to_tsvector('simple', content) @@ plainto_tsquery('simple', $1)
                ORDER BY created_at DESC LIMIT $2
                """,
                query,
                limit,
                tenant_uuid,
            )
        return [_row_to_dict(r) for r in rows]


# ─── Artifact ────────────────────────────────────────────────────────────────

async def list_artifacts(
    session_id: str = None,
    workspace_id: str = None,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
    limit: int = 60,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "list_artifacts")
    safe_limit = max(1, min(int(limit or 60), 100))
    safe_offset = max(0, int(offset or 0))
    async with get_pool().acquire() as conn:
        if workspace_id:
            rows = await conn.fetch(
                """
                SELECT * FROM chat_artifacts
                WHERE workspace_id = $1 AND tenant_id = $2
                ORDER BY created_at DESC
                LIMIT $3 OFFSET $4
                """,
                uuid.UUID(workspace_id),
                tenant_uuid,
                safe_limit,
                safe_offset,
            )
        elif session_id:
            rows = await conn.fetch(
                """
                SELECT * FROM chat_artifacts
                WHERE session_id = $1 AND tenant_id = $2
                ORDER BY created_at DESC
                LIMIT $3 OFFSET $4
                """,
                uuid.UUID(session_id),
                tenant_uuid,
                safe_limit,
                safe_offset,
            )
        else:
            return []
        return [await _guard_artifact_for_display(_row_to_dict(r), str(tenant_uuid)) for r in rows]


async def get_artifact(artifact_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "get_artifact")
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM chat_artifacts WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(artifact_id),
            tenant_uuid,
        )
        return await _guard_artifact_for_display(_row_to_dict(row), str(tenant_uuid)) if row else None


async def _guard_artifact_for_display(artifact: Dict[str, Any], tenant_id: str) -> Dict[str, Any]:
    """Keep live values out of artifact content unless final freshness passes."""
    from app.services.live_fact_gate import guard_payload_for_display

    metadata = artifact.get("metadata") if isinstance(artifact.get("metadata"), dict) else {}
    guarded = await guard_payload_for_display(
        {"metadata": metadata, "content": artifact.get("content", "")},
        tenant_id=tenant_id,
    )
    gate = guarded.get("freshness_gate")
    if not gate:
        return artifact
    result = dict(artifact)
    result["metadata"] = {**metadata, "freshness_gate": gate}
    # Free-form text cannot be safely patched when a price/stock changed between
    # extraction and display. Replace it with verified structured facts.
    result["content"] = json.dumps(
        {
            "message": "실시간 사실을 표시 직전에 재검증했습니다.",
            "freshness_status": gate["status"],
            "facts": gate["facts"],
            "retry_action": gate.get("retry_action"),
        },
        ensure_ascii=False,
    )
    return result


async def update_artifact(artifact_id: str, data: Dict[str, Any], tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    tenant_uuid = _require_tenant_uuid(tenant_id, "update_artifact")
    async with get_pool().acquire() as conn:
        sets = []
        vals: List[Any] = []
        idx = 1
        for field in ("title", "content"):
            if field in data and data[field] is not None:
                sets.append(f"{field} = ${idx}")
                vals.append(data[field])
                idx += 1
        if "metadata" in data and data["metadata"] is not None:
            sets.append(f"metadata = ${idx}::jsonb")
            vals.append(json.dumps(data["metadata"]))
            idx += 1
        if not sets:
            row = await conn.fetchrow(
                "SELECT * FROM chat_artifacts WHERE id = $1 AND tenant_id = $2",
                uuid.UUID(artifact_id),
                tenant_uuid,
            )
            return _row_to_dict(row) if row else None
        sets.append("updated_at = NOW()")
        vals.append(uuid.UUID(artifact_id))
        idx += 1
        vals.append(tenant_uuid)
        row = await conn.fetchrow(
            f"UPDATE chat_artifacts SET {', '.join(sets)} WHERE id = ${idx - 1} AND tenant_id = ${idx} RETURNING *",
            *vals,
        )
        return _row_to_dict(row) if row else None


async def delete_artifact(artifact_id: str, tenant_id: Optional[str] = None) -> bool:
    """아티팩트 삭제. 성공 시 True, 미존재 시 False."""
    tenant_uuid = _require_tenant_uuid(tenant_id, "delete_artifact")
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM chat_artifacts WHERE id = $1 AND tenant_id = $2",
            uuid.UUID(artifact_id),
            tenant_uuid,
        )
        return result == "DELETE 1"


async def export_artifact(artifact_id: str, fmt: str, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """단순 텍스트 내보내기. PDF는 향후 확장."""
    artifact = await get_artifact(artifact_id, tenant_id=tenant_id)
    if not artifact:
        return {}
    content = artifact["content"]
    if fmt == "md":
        body = f"# {artifact.get('title', 'Artifact')}\n\n{content}"
        mime = "text/markdown"
    elif fmt == "html":
        import html as _html_mod
        _t = _html_mod.escape(artifact.get('title', 'Artifact'))
        _c = _html_mod.escape(content)
        body = f"<html><body><h1>{_t}</h1><pre>{_c}</pre></body></html>"
        mime = "text/html"
    else:
        # pdf: 텍스트로 반환 (실제 PDF 변환은 별도 라이브러리 필요)
        body = content
        mime = "application/pdf"
    return {"content": body, "mime": mime, "filename": f"artifact_{artifact_id}.{fmt}"}


# ─── Drive ───────────────────────────────────────────────────────────────────

UPLOAD_DIR = Path(os.getenv("CHAT_UPLOAD_DIR", "/root/aads/uploads/chat"))


async def list_drive_files(workspace_id: str, tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    async with get_pool().acquire() as conn:
        if tenant_id:
            rows = await conn.fetch(
                """
                SELECT f.*
                  FROM chat_drive_files f
                  JOIN chat_workspaces w ON w.id = f.workspace_id
                 WHERE f.workspace_id = $1
                   AND w.tenant_id = $2
                 ORDER BY f.created_at DESC
                """,
                uuid.UUID(workspace_id),
                _require_tenant_uuid(tenant_id, "list_drive_files"),
            )
            return [_row_to_dict(r) for r in rows]
        rows = await conn.fetch(
            "SELECT * FROM chat_drive_files WHERE workspace_id = $1 ORDER BY created_at DESC",
            uuid.UUID(workspace_id),
        )
        return [_row_to_dict(r) for r in rows]


async def save_drive_file(
    workspace_id: str,
    filename: str,
    file_bytes: bytes,
    file_type: Optional[str],
    uploaded_by: str = "user",
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4()}_{filename}"
    file_path = UPLOAD_DIR / safe_name
    file_path.write_bytes(file_bytes)

    async with get_pool().acquire() as conn:
        if tenant_id:
            workspace_exists = await conn.fetchval(
                "SELECT 1 FROM chat_workspaces WHERE id = $1 AND tenant_id = $2",
                uuid.UUID(workspace_id),
                _require_tenant_uuid(tenant_id, "save_drive_file"),
            )
            if not workspace_exists:
                raise ValueError("workspace not found")
        row = await conn.fetchrow(
            """
            INSERT INTO chat_drive_files (workspace_id, filename, file_path, file_type, file_size, uploaded_by)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING *
            """,
            uuid.UUID(workspace_id),
            filename,
            str(file_path),
            file_type,
            len(file_bytes),
            uploaded_by,
        )
        return _row_to_dict(row)


async def delete_drive_file(file_id: str, tenant_id: Optional[str] = None) -> bool:
    async with get_pool().acquire() as conn:
        if tenant_id:
            row = await conn.fetchrow(
                """
                DELETE FROM chat_drive_files f
                 USING chat_workspaces w
                 WHERE f.id = $1
                   AND f.workspace_id = w.id
                   AND w.tenant_id = $2
                 RETURNING f.file_path
                """,
                uuid.UUID(file_id),
                _require_tenant_uuid(tenant_id, "delete_drive_file"),
            )
        else:
            row = await conn.fetchrow(
                "DELETE FROM chat_drive_files WHERE id = $1 RETURNING file_path",
                uuid.UUID(file_id),
            )
        if not row:
            return False
        path = Path(row["file_path"])
        if path.exists():
            path.unlink(missing_ok=True)
        return True


async def get_drive_file(file_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    async with get_pool().acquire() as conn:
        if tenant_id:
            row = await conn.fetchrow(
                """
                SELECT f.*
                  FROM chat_drive_files f
                  JOIN chat_workspaces w ON w.id = f.workspace_id
                 WHERE f.id = $1
                   AND w.tenant_id = $2
                """,
                uuid.UUID(file_id),
                _require_tenant_uuid(tenant_id, "get_drive_file"),
            )
            return _row_to_dict(row) if row else None
        row = await conn.fetchrow(
            "SELECT * FROM chat_drive_files WHERE id = $1",
            uuid.UUID(file_id),
        )
        return _row_to_dict(row) if row else None


# ─── Research Archive ────────────────────────────────────────────────────────

async def get_research_cache(topic: str, days: int = 7) -> Optional[Dict[str, Any]]:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT * FROM research_archive
            WHERE topic ILIKE $1
              AND created_at >= NOW() - ($2 || ' days')::INTERVAL
            ORDER BY created_at DESC LIMIT 1
            """,
            f"%{topic.replace(chr(92), chr(92)*2).replace('%', chr(92)+'%').replace('_', chr(92)+'_')}%",
            str(days),
        )
        return _row_to_dict(row) if row else None


async def list_research_history(limit: int = 50) -> List[Dict[str, Any]]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM research_archive ORDER BY created_at DESC LIMIT $1",
            limit,
        )
        return [_row_to_dict(r) for r in rows]


# ─── 내부 헬퍼 ────────────────────────────────────────────────────────────────

# #8: JSONB 필드 목록 (파싱 필요한 컬럼만)
_JSONB_FIELDS = frozenset({
    "effort_pending",
    "effort_status",
    "attachments",
    "sources",
    "tools_called",
    "settings",
    "files",
    "metadata",
    "quality_details",
    "diagnostics",
    "interruption_diagnostics",
    "client_env",
})


def _row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    """asyncpg Record → Python dict. #8: JSONB 필드만 선택적 파싱."""
    if row is None:
        return {}
    result = {}
    for key in row.keys():
        val = row[key]
        # JSONB 필드만 파싱 시도 (전체 필드 순회 대신)
        if key in _JSONB_FIELDS and isinstance(val, str) and len(val) >= 2 and val[0] in ("{", "["):
            try:
                val = json.loads(val)
            except Exception:
                pass
        result[key] = val
    attachments = result.get("attachments")
    if result.get("intent") == "runner_notification" and isinstance(attachments, list):
        for attachment in attachments:
            if isinstance(attachment, dict) and attachment.get("type") == "auto_approve_card":
                result["metadata"] = attachment.get("metadata")
                break
    return result


# ─── 메모리 컨텍스트 뷰어 API (AADS 메모리 & 맥락 뷰어) ─────────────────────

# memory-context 응답의 항목 상한.
#
# 2026-09-14 실측: 이 엔드포인트가 336KB 를 돌려줬고 하루 3,259회 호출됐다
# (24시간 1,510MB). `ai_observations` 242KB, `session_notes` 75KB 였는데
# 두 쿼리 모두 LIMIT 이 없어 **세션이 늘수록 무한히 커지는** 구조였다.
#
# 이 응답은 화면의 메모리 상태 표시용이다. 실제로 모델에 주입되는 양이
# 아니라 "쓸 수 있는 양"을 보여준다. 목록을 다 내려보낼 이유가 없다.
# count/tokens 는 상한과 무관하게 전체를 집계해 그대로 보고한다.
_MEMORY_CONTEXT_ITEM_LIMIT = int(os.getenv("MEMORY_CONTEXT_ITEM_LIMIT", "20"))


async def get_memory_context_info(
    session_id: str,
    tenant_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """세션의 주입 메모리 + 맥락 상태 + 이전 세션 요약 조회."""
    pool = get_pool()
    async with pool.acquire() as conn:
      try:
        # 1) 세션 + 워크스페이스 기본 정보
        tenant_uuid = _require_tenant_uuid(tenant_id, "get_memory_context_info") if tenant_id else None
        session_uuid = uuid.UUID(session_id)
        session_row = await conn.fetchrow(
            """
            SELECT s.id, s.title, s.message_count, s.cost_total, s.summary,
                   s.workspace_id, s.created_at, s.updated_at,
                   w.name AS workspace_name, w.system_prompt
            FROM chat_sessions s
            LEFT JOIN chat_workspaces w ON s.workspace_id = w.id
            WHERE s.id = $1
              AND ($2::uuid IS NULL OR s.tenant_id = $2::uuid)
              AND ($3::text IS NULL OR s.user_id = $3::text)
            """,
            session_uuid,
            tenant_uuid,
            user_id,
        )
        if not session_row:
            return {}

        workspace_name = session_row["workspace_name"] or ""
        workspace_id = session_row["workspace_id"]
        system_prompt = session_row["system_prompt"] or ""
        system_prompt_tokens = max(1, len(system_prompt)) * 2 // 3  # 대략 추정

        # 2) 토큰 합계 조회
        token_row = await conn.fetchrow(
            """
            SELECT COALESCE(SUM(tokens_in), 0) AS total_in,
                   COALESCE(SUM(tokens_out), 0) AS total_out,
                   COALESCE(SUM(cost), 0) AS total_cost,
                   COUNT(*) AS msg_count
            FROM chat_messages
            WHERE session_id = $1
              AND ($2::uuid IS NULL OR tenant_id = $2::uuid)
            """,
            session_uuid,
            tenant_uuid,
        )

        message_count = int(token_row["msg_count"]) if token_row else 0
        tokens_in = int(token_row["total_in"]) if token_row else 0
        tokens_out = int(token_row["total_out"]) if token_row else 0
        total_cost = float(token_row["total_cost"]) if token_row else 0.0

        # 3) 장기 메모리 (ai_meta_memory)
        meta_rows = await conn.fetch(
            """
            SELECT category, key, value, confidence
            FROM ai_meta_memory
            WHERE category IN ('ceo_preference', 'project_pattern', 'known_issue', 'decision_history')
            ORDER BY confidence DESC, updated_at DESC
            """,
        )
        long_term_items = []
        ltm_text_len = 0
        for r in meta_rows:
            val = r["value"]
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except Exception:
                    pass
            summary = ""
            if isinstance(val, dict):
                summary = val.get("summary") or val.get("description") or json.dumps(val, ensure_ascii=False)[:120]
            else:
                summary = str(val)[:120]
            long_term_items.append({
                "key": r["key"],
                "category": r["category"],
                "summary": summary,
            })
            ltm_text_len += len(summary)
        ltm_tokens = max(1, ltm_text_len) * 2 // 3

        # 4) AI observations (세션 주입되는 것들) — 워크스페이스 프로젝트로 필터
        # 워크스페이스명에서 프로젝트 추출: "[KIS] 자동매매" → "KIS"
        _ws_project = ""
        if workspace_name and workspace_name.startswith("["):
            _ws_project = workspace_name.split("]")[0].lstrip("[").strip()
        
        if _ws_project and _ws_project != "CEO":
            obs_rows = await conn.fetch(
                """
                SELECT category, key, value, confidence,
                       COUNT(*) OVER () AS total_count,
                       SUM(LEAST(LENGTH(value::text), 120)) OVER () AS total_len
                FROM ai_observations
                WHERE confidence >= 0.2
                  AND (project = $1 OR project IS NULL)
                ORDER BY confidence DESC, updated_at DESC
                LIMIT $2
                """,
                _ws_project,
                _MEMORY_CONTEXT_ITEM_LIMIT,
            )
        else:
            obs_rows = await conn.fetch(
                """
                SELECT category, key, value, confidence,
                       COUNT(*) OVER () AS total_count,
                       SUM(LEAST(LENGTH(value::text), 120)) OVER () AS total_len
                FROM ai_observations
                WHERE confidence >= 0.2
                ORDER BY confidence DESC, updated_at DESC
                LIMIT $1
                """,
                _MEMORY_CONTEXT_ITEM_LIMIT,
            )
        obs_items = []
        for r in obs_rows:
            obs_items.append({
                "key": r["key"],
                "category": r["category"],
                "summary": str(r["value"])[:120],
            })
        # count/tokens 는 LIMIT 과 무관하게 전체 집계값을 쓴다. 잘린 목록으로
        # 세면 화면의 "쓸 수 있는 메모리" 수치가 상한만큼으로 줄어 보인다.
        obs_total = int(obs_rows[0]["total_count"]) if obs_rows else 0
        obs_text_len = int(obs_rows[0]["total_len"] or 0) if obs_rows else 0
        obs_tokens = max(1, obs_text_len) * 2 // 3

        # 5) 세션 노트 (session_notes) — 같은 워크스페이스의 세션만
        note_rows = await conn.fetch(
            """
            SELECT sn.summary, sn.key_decisions, sn.created_at, sn.projects_discussed,
                   COUNT(*) OVER () AS total_count,
                   SUM(LEAST(LENGTH(COALESCE(sn.summary, '')), 200)) OVER () AS total_len
            FROM session_notes sn
            JOIN chat_sessions cs ON sn.session_id = cs.id
            WHERE cs.workspace_id = $1
              AND ($2::uuid IS NULL OR cs.tenant_id = $2::uuid)
              AND ($3::text IS NULL OR cs.user_id = $3::text)
            ORDER BY sn.created_at DESC
            LIMIT $4
            """,
            workspace_id,
            tenant_uuid,
            user_id,
            _MEMORY_CONTEXT_ITEM_LIMIT,
        )
        session_summaries = []
        for r in note_rows:
            ts = r["created_at"].strftime("%Y-%m-%d") if r["created_at"] else ""
            summ = r["summary"] or ""
            session_summaries.append({
                "date": ts,
                "summary": summ[:200],
            })
        ss_total = int(note_rows[0]["total_count"]) if note_rows else 0
        ss_text_len = int(note_rows[0]["total_len"] or 0) if note_rows else 0
        ss_tokens = max(1, ss_text_len) * 2 // 3

        # 5b) experience_memory — 워크스페이스 프로젝트로 필터
        if _ws_project and _ws_project != "CEO":
            exp_rows = await conn.fetch(
                """
                SELECT experience_type, domain, tags, content, rif_score, created_at
                FROM experience_memory
                WHERE domain = $1 OR domain IS NULL OR domain = ''
                ORDER BY rif_score DESC, created_at DESC
                """,
                _ws_project,
            )
        else:
            exp_rows = await conn.fetch(
                """
                SELECT experience_type, domain, tags, content, rif_score, created_at
                FROM experience_memory
                ORDER BY rif_score DESC, created_at DESC
                """,
            )
        exp_items = []
        exp_text_len = 0
        for r in exp_rows:
            val = r["content"]
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except Exception:
                    pass
            summary = ""
            if isinstance(val, dict):
                summary = val.get("summary") or val.get("description") or json.dumps(val, ensure_ascii=False)[:120]
            else:
                summary = str(val)[:120]
            exp_items.append({
                "experience_type": r["experience_type"],
                "domain": r["domain"] or "",
                "tags": r["tags"] or [],
                "summary": summary,
                "rif_score": float(r["rif_score"]) if r["rif_score"] else 1.0,
            })
            exp_text_len += len(summary)
        exp_tokens = max(1, exp_text_len) * 2 // 3

        # obs 는 LIMIT 이 걸리므로 전체 집계값을 쓴다. 나머지는 원래부터
        # 상한이 있어 len() 이 곧 전체다.
        total_memory_count = len(long_term_items) + obs_total + len(exp_items)
        total_injected_tokens = system_prompt_tokens + ltm_tokens + obs_tokens + ss_tokens + exp_tokens

        # 6) Compaction 상태
        compaction_threshold = 30
        compaction_needed = message_count >= compaction_threshold
        has_summary = bool(session_row["summary"])

        # 건강도 판정
        if compaction_needed and not has_summary:
            health = "danger"
        elif compaction_needed:
            health = "warning"
        else:
            health = "normal"

        # 7) 같은 워크스페이스의 다른 세션 이력
        history_rows = await conn.fetch(
            """
            SELECT s.id, s.title, s.summary, s.message_count, s.created_at
            FROM chat_sessions s
            WHERE s.workspace_id = $1
              AND s.id != $2
              AND ($3::uuid IS NULL OR s.tenant_id = $3::uuid)
            ORDER BY s.updated_at DESC
            LIMIT 10
            """,
            workspace_id,
            session_uuid,
            tenant_uuid,
        )
        session_history = []
        for r in history_rows:
            session_history.append({
                "date": r["created_at"].strftime("%Y-%m-%d") if r["created_at"] else "",
                "title": r["title"] or "",
                "summary": (r["summary"] or "")[:200],
                "message_count": r["message_count"] or 0,
            })

        return {
            "session_id": session_id,
            "workspace_name": workspace_name,
            "injected_memory": {
                "system_prompt_tokens": system_prompt_tokens,
                "long_term_memory": {
                    "count": len(long_term_items),
                    "tokens": ltm_tokens,
                    "items": long_term_items,
                },
                "observations": {
                    "count": obs_total,
                    "returned": len(obs_items),
                    "tokens": obs_tokens,
                    "items": obs_items,
                },
                "session_summaries": {
                    "count": ss_total,
                    "returned": len(session_summaries),
                    "tokens": ss_tokens,
                    "items": session_summaries,
                },
                "experience_memory": {
                    "count": len(exp_items),
                    "tokens": exp_tokens,
                    "items": exp_items,
                },
                "total_memory_count": total_memory_count,
                "total_injected_tokens": total_injected_tokens,
            },
            "context_status": {
                "session_title": session_row["title"] or "",
                "message_count": message_count,
                "total_cost": round(total_cost, 4),
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "compaction_needed": compaction_needed,
                "compaction_threshold": compaction_threshold,
                "has_summary": has_summary,
                "health": health,
            },
            "session_history": session_history,
        }
      except Exception as e:
        logger.error(f"get_memory_context_info failed: {e}")
        return {"error": str(e)}


# ─── Chat Files (파일 첨부 시스템 Phase 1) ──────────────────────────────────

CHAT_FILES_DIR = Path(os.getenv("CHAT_FILES_DIR", "/root/aads/uploads/chat/files"))


async def save_chat_file(
    session_id: str,
    file: Any,
    data: bytes,
    uploaded_by: str = "user",
) -> Dict[str, Any]:
    """파일 저장 + 이미지 압축 + DB 등록."""
    file_id = str(uuid.uuid4())
    ext = Path(file.filename).suffix.lower() if file.filename else ""
    mime = file.content_type or "application/octet-stream"

    # 디렉토리 생성
    session_dir = CHAT_FILES_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    stored_name = f"{file_id}{ext}"
    storage_path = session_dir / stored_name
    thumbnail_path = None
    width, height = None, None

    is_image = mime.startswith("image/")

    if is_image:
        try:
            from PIL import Image
            from io import BytesIO

            img = Image.open(BytesIO(data))
            width, height = img.size

            # AI 생성 이미지는 압축 안 함
            if uploaded_by != "ai":
                # 1024px 리사이즈 + WebP 변환
                if max(img.size) > 1024:
                    img.thumbnail((1024, 1024), Image.LANCZOS)
                stored_name = f"{file_id}.webp"
                storage_path = session_dir / stored_name
                img.save(storage_path, "WEBP", quality=85)

                # 썸네일 200px
                thumb = img.copy()
                thumb.thumbnail((200, 200), Image.LANCZOS)
                thumb_name = f"{file_id}_thumb.webp"
                thumb_path = session_dir / thumb_name
                thumb.save(thumb_path, "WEBP", quality=75)
                thumbnail_path = str(thumb_path)
            else:
                # AI 생성: 원본 저장
                storage_path.write_bytes(data)
        except Exception:
            # 이미지 처리 실패 시 원본 저장
            storage_path = session_dir / f"{file_id}{ext}"
            storage_path.write_bytes(data)
            is_image = False
    else:
        # 비이미지: 원본 저장
        storage_path.write_bytes(data)

    # DB 등록
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO chat_files (id, session_id, original_name, stored_name, mime_type,
                                     file_size, uploaded_by, storage_path, thumbnail_path, width, height)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            uuid.UUID(file_id), uuid.UUID(session_id), file.filename or "unknown",
            stored_name, mime, len(data), uploaded_by, str(storage_path),
            thumbnail_path, width, height,
        )

    return {
        "file_id": file_id,
        "original_name": file.filename,
        "mime_type": mime,
        "file_size": len(data),
        "width": width,
        "height": height,
        "thumbnail_url": f"/api/v1/chat/files/{file_id}/thumbnail" if thumbnail_path else None,
        "file_url": f"/api/v1/chat/files/{file_id}",
    }


async def get_chat_file(file_id: str) -> Optional[Dict[str, Any]]:
    """파일 메타 조회."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM chat_files WHERE id = $1", uuid.UUID(file_id)
        )
    if not row:
        return None
    return dict(row)


_VISION_EXT_TO_MEDIA_TYPE = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}


async def _load_chat_file_vision_block(
    file_id: str,
    session_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """chat_files 의 이미지를 디스크에서 읽어 Vision image block 으로 만든다.

    session_id 를 주면 그 세션 소속 파일만 허용한다(본문에서 파싱한 file_id 는
    사용자 입력이므로 다른 세션의 파일을 끌어오지 못하게 한다).
    이미지가 아니거나 파일이 없으면 None. 예외는 호출자가 처리한다.
    """
    import base64 as _vb64

    finfo = await get_chat_file(file_id)
    if not finfo or not str(finfo.get("mime_type") or "").startswith("image/"):
        return None
    if session_id and str(finfo.get("session_id")) != str(session_id):
        logger.warning("[VISION] file_id=%s belongs to another session — skipped", str(file_id)[:8])
        return None
    fpath = Path(finfo["storage_path"])
    if not fpath.exists():
        return None
    # save_chat_file 은 이미지를 WebP 로 재저장하면서 mime_type 은 업로드 원본을 남긴다.
    # 실제 바이트와 media_type 이 어긋나지 않게 확장자 기준으로 바로잡는다.
    media_type = _VISION_EXT_TO_MEDIA_TYPE.get(fpath.suffix.lower(), finfo["mime_type"])
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": _vb64.b64encode(fpath.read_bytes()).decode(),
        },
    }


async def _persist_inline_image_attachments(
    session_id: str,
    attachments: List[Any],
) -> Dict[int, Dict[str, Any]]:
    """인라인 base64 이미지(Ctrl+V 붙여넣기)를 디스크·chat_files 에 저장한다.

    반환: {첨부 인덱스: {"file_id", "name", "media_type"}}. 저장에 실패한 항목은
    빠진다 — 이번 턴의 vision 전달은 base64 로 이미 가능하므로 턴을 막지 않는다.
    첨부 dict 에는 `saved_file_id` 로 기록한다(`file_id` 로 쓰면 이번 턴 vision 이
    base64 경로에서 디스크 경로로 바뀐다).
    """
    import base64 as _pb64
    from types import SimpleNamespace
    from app.core.document_context import image_ext_from_media_type

    saved: Dict[int, Dict[str, Any]] = {}
    for idx, att in enumerate(attachments or []):
        if not (isinstance(att, dict) and att.get("type") == "image"
                and att.get("base64") and not att.get("file_id")):
            continue
        try:
            media_type = att.get("media_type") or "image/jpeg"
            name = str(att.get("name") or "").strip()
            if not name or name == "unknown":
                name = f"pasted-{int(_time.time() * 1000)}{image_ext_from_media_type(media_type) or '.png'}"
            data = _pb64.b64decode(att["base64"])
            result = await save_chat_file(
                session_id,
                SimpleNamespace(filename=name, content_type=media_type),
                data,
            )
            att["saved_file_id"] = result["file_id"]
            saved[idx] = {"file_id": result["file_id"], "name": name, "media_type": media_type}
        except Exception as _pe:
            logger.warning(
                "[ATTACH] pasted image persist failed session=%s idx=%s: %s: %s",
                str(session_id)[:8], idx, type(_pe).__name__, str(_pe)[:200],
            )
    return saved


async def _build_resume_vision_blocks(
    session_id: str,
    raw_messages: List[Dict[str, Any]],
) -> tuple:
    """재개·폴백용: 사용자 메시지 본문의 `file_id=` 참조에서 vision 블록을 복원한다.

    가장 마지막으로 file_id 참조를 가진 user 메시지 하나만 대상으로 한다.
    반환: (blocks, 참조가 있던 메시지의 본문 문자열 또는 "").
    """
    from app.core.document_context import extract_image_file_ids

    for msg in reversed(raw_messages or []):
        if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
            continue
        file_ids = extract_image_file_ids(msg["content"])
        if not file_ids:
            continue
        blocks: List[Dict[str, Any]] = []
        for fid in file_ids:
            try:
                block = await _load_chat_file_vision_block(fid, session_id=session_id)
            except Exception as _re_err:
                logger.warning("[VISION] resume file_id load failed %s: %s", fid[:8], _re_err)
                continue
            if block:
                blocks.append(block)
        return blocks, msg["content"]
    return [], ""


# ════════════════════════════════════════════════════════════════════════════════
# Prompt Templates (P2-10)
# ════════════════════════════════════════════════════════════════════════════════

async def list_templates(category: Optional[str] = None) -> List[Dict[str, Any]]:
    """템플릿 목록 (usage_count DESC 정렬)."""
    pool = get_pool()
    async with pool.acquire() as conn:
        if category:
            rows = await conn.fetch(
                "SELECT * FROM prompt_templates WHERE category = $1 ORDER BY usage_count DESC, updated_at DESC",
                category,
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM prompt_templates ORDER BY usage_count DESC, updated_at DESC"
            )
    return [dict(r) for r in rows]


async def create_template(data: Dict[str, Any]) -> Dict[str, Any]:
    """새 템플릿 생성."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """INSERT INTO prompt_templates (title, content, category)
               VALUES ($1, $2, $3) RETURNING *""",
            data["title"], data["content"], data.get("category", "일반"),
        )
    return dict(row)


async def delete_template(template_id: str) -> bool:
    """템플릿 삭제."""
    pool = get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM prompt_templates WHERE id = $1", uuid.UUID(template_id)
        )
    return result == "DELETE 1"


async def use_template(template_id: str) -> Optional[Dict[str, Any]]:
    """템플릿 사용 → usage_count 증가, 템플릿 반환."""
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """UPDATE prompt_templates
               SET usage_count = usage_count + 1, updated_at = NOW()
               WHERE id = $1 RETURNING *""",
            uuid.UUID(template_id),
        )
    if not row:
        return None
    return dict(row)
