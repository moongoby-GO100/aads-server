"""Per-dispatch patrol owner execution bridge.

A separate MCP bridge process never receives API ContextVars or patrol lease
ownership. Instead, the originating API dispatch captures its own live Context
(PatrolTurn, execution_id, owner_instance, owner_epoch, session_id, tenant_id)
and executes tool requests from its bound relay stream directly through
ToolExecutor.execute and patrol_guard._claim.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from app.services import patrol_guard

logger = logging.getLogger(__name__)

_DEFAULT_DISPATCH_TTL_SEC = float(os.getenv("AADS_PATROL_DISPATCH_TTL_SEC", "660"))
_RESULT_POST_TIMEOUT_SEC = float(os.getenv("AADS_PATROL_RESULT_POST_TIMEOUT_SEC", "15"))

current_dispatch: contextvars.ContextVar[PatrolOwnerDispatch | None] = contextvars.ContextVar(
    "patrol_owner_dispatch", default=None,
)


def _blocked(tool: str, reason: str) -> str:
    return patrol_guard.blocked(tool or "unknown", reason)


def _valid_request_deadline(raw_value: Any) -> float | None:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    deadline = float(raw_value)
    if not math.isfinite(deadline):
        return None
    return deadline


@dataclass
class PatrolOwnerDispatch:
    """Single-dispatch owner handle bound to one originating API patrol context."""

    dispatch_id: str
    session_id: str
    tenant_id: str
    execution_id: str
    owner_instance: str
    owner_epoch: int
    origin_context: contextvars.Context
    expires_at: float
    closed: bool = False
    write_attempted: bool = False
    _seen_request_ids: set[str] = field(default_factory=set)
    _tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def is_alive(self) -> bool:
        return not self.closed and time.monotonic() < self.expires_at

    def track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def handle_request(
        self,
        payload: dict[str, Any],
        *,
        verify_live: Callable[[str], Awaitable[bool]] | None = None,
    ) -> str:
        """Validate a dispatch-bound tool request and run it in the original API Context."""
        if not isinstance(payload, dict):
            return _blocked("unknown", "patrol_guard_error")

        tool = str(payload.get("tool") or "").strip()
        if not tool:
            return _blocked("unknown", "patrol_guard_error")

        if not self.is_alive():
            return _blocked(tool, "patrol_owner_lost")

        req_dispatch_id = str(payload.get("dispatch_id") or "")
        req_session_id = str(payload.get("session_id") or "")
        req_execution_id = str(payload.get("execution_id") or "")
        req_request_id = str(payload.get("request_id") or "").strip()

        if (
            not req_dispatch_id
            or not secrets.compare_digest(req_dispatch_id, self.dispatch_id)
            or req_session_id != self.session_id
            or req_execution_id != self.execution_id
            or not req_request_id
        ):
            return _blocked(tool, "patrol_owner_lost")

        deadline_at = _valid_request_deadline(payload.get("expires_at"))
        if deadline_at is None or time.time() >= deadline_at:
            return _blocked(tool, "patrol_owner_lost")

        if req_request_id in self._seen_request_ids:
            return _blocked(tool, "patrol_owner_lost")
        self._seen_request_ids.add(req_request_id)

        req_tenant_id = payload.get("tenant_id")
        if req_tenant_id not in (None, "") and str(req_tenant_id) != self.tenant_id:
            return _blocked(tool, "patrol_target_not_owned")

        raw_args = payload.get("arguments")
        if not isinstance(raw_args, dict):
            return _blocked(tool, "patrol_guard_error")

        args = dict(raw_args)
        arg_session = args.get("session_id")
        if arg_session not in (None, "") and str(arg_session) != self.session_id:
            return _blocked(tool, "patrol_target_not_owned")
        arg_tenant = args.get("tenant_id")
        if arg_tenant not in (None, "") and str(arg_tenant) != self.tenant_id:
            return _blocked(tool, "patrol_target_not_owned")

        async def _execute_in_origin() -> str:
            from app.services import chat_service, tool_executor

            deadline = min(self.expires_at, time.monotonic() + deadline_at - time.time())
            revoked = False

            def _owner_context_ok() -> bool:
                if revoked or self.closed or time.monotonic() >= deadline or time.time() >= deadline_at:
                    return False
                turn = patrol_guard._current.get()
                return (
                    isinstance(turn, patrol_guard.PatrolTurn)
                    and turn.session_id == self.session_id
                    and str(chat_service._current_execution_id.get() or "") == self.execution_id
                    and chat_service._EXECUTION_OWNER_INSTANCE == self.owner_instance
                    and chat_service._current_execution_owner_epoch.get() == self.owner_epoch
                )

            async def _confirm() -> bool:
                return verify_live is None or await verify_live("confirm")

            releases = []

            def _release_on_dispatch(resources: AsyncExitStack) -> None:
                async def release() -> None:
                    # Even with an eager task factory, start cleanup only after
                    # the handler has entered and yielded to the event loop.
                    await asyncio.sleep(0)
                    await resources.aclose()

                releases.append(asyncio.create_task(release()))

            async def _watch() -> None:
                nonlocal revoked
                while _owner_context_ok() and await verify_live("watch"):
                    pass
                # A late HTTP timeout can race with cancellation of the watcher
                # during cleanup. Do not cancel the owner again while it joins us.
                if not revoked and not execution.cancelling():
                    revoked = True
                    execution.cancel()

            if not _owner_context_ok():
                return _blocked(tool, "patrol_owner_lost")

            watcher = None
            execution = asyncio.current_task()
            try:
                async with asyncio.timeout(deadline - time.monotonic()):
                    if verify_live is not None and not await verify_live("claim"):
                        return _blocked(tool, "patrol_owner_lost")
                    if not _owner_context_ok():
                        return _blocked(tool, "patrol_owner_lost")
                    if tool not in patrol_guard.READ_ONLY_TOOLS:
                        self.write_attempted = True
                        if verify_live is not None:
                            watcher = asyncio.create_task(_watch())
                    lifetime = patrol_guard.RequestLifetime(_owner_context_ok, _confirm, _release_on_dispatch)
                    with patrol_guard.bind_request(lifetime):
                        result = await tool_executor.ToolExecutor().execute(tool, args)
            except TimeoutError:
                return _blocked(tool, "patrol_owner_lost")
            except asyncio.CancelledError:
                if revoked:
                    return _blocked(tool, "patrol_owner_lost")
                raise
            finally:
                revoked = True
                if watcher is not None:
                    watcher.cancel()
                if releases:
                    await asyncio.shield(asyncio.gather(*releases))
                if watcher is not None:
                    await asyncio.gather(watcher, return_exceptions=True)
            if isinstance(result, str):
                return result
            return json.dumps(result, ensure_ascii=False, default=str)

        ctx = self.origin_context.copy()
        task = self.track_task(ctx.run(asyncio.create_task, _execute_in_origin()))
        try:
            return await task
        except asyncio.CancelledError:
            if self.closed:
                return _blocked(tool, "patrol_owner_lost")
            raise
        except Exception as exc:  # noqa: BLE001 — never leak raw internal errors
            logger.warning("patrol_owner_dispatch_exec_failed tool=%s error=%s", tool, type(exc).__name__)
            return _blocked(tool, "patrol_guard_error")

    async def aclose(self) -> None:
        self.closed = True
        tasks = [task for task in list(self._tasks) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


async def capture(session_id: str, *, ttl_sec: float | None = None) -> PatrolOwnerDispatch | None:
    """Capture the current API patrol turn owner context for a single relay dispatch."""
    from app.services import chat_service, tool_executor

    sid = str(session_id or "").strip()
    turn = patrol_guard._current.get()
    if not sid or not isinstance(turn, patrol_guard.PatrolTurn) or turn.session_id != sid:
        return None

    execution_id = str(chat_service._current_execution_id.get() or "").strip()
    owner_instance = str(chat_service._EXECUTION_OWNER_INSTANCE or "").strip()
    owner_epoch = chat_service._current_execution_owner_epoch.get()
    if not execution_id or not owner_instance or type(owner_epoch) is not int or owner_epoch < 1:
        return None

    bound_session = str(tool_executor.current_chat_session_id.get() or "").strip()
    if bound_session and bound_session != sid:
        return None

    tenant_id = str(tool_executor.current_tenant_id.get() or "").strip()
    if not tenant_id:
        try:
            tenant_id = str(await tool_executor.resolve_bound_tenant_id("", sid) or "").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("patrol_owner_dispatch_tenant_resolve_failed error=%s", type(exc).__name__)
            return None
    if not tenant_id:
        return None

    origin_context = contextvars.copy_context()

    def _pin_context() -> None:
        tool_executor.current_chat_session_id.set(sid)
        tool_executor.current_tenant_id.set(tenant_id)
        current_dispatch.set(None)

    origin_context.run(_pin_context)
    effective_ttl = _DEFAULT_DISPATCH_TTL_SEC if ttl_sec is None else max(0.001, float(ttl_sec))
    return PatrolOwnerDispatch(
        dispatch_id=secrets.token_urlsafe(32),
        session_id=sid,
        tenant_id=tenant_id,
        execution_id=execution_id,
        owner_instance=owner_instance,
        owner_epoch=owner_epoch,
        origin_context=origin_context,
        expires_at=time.monotonic() + effective_ttl,
    )


def spawn_relay_tool_reply(
    dispatch: PatrolOwnerDispatch,
    client: Any,
    relay_url: str,
    relay_secret: str,
    event: dict[str, Any],
) -> asyncio.Task[None]:
    """Execute one relay-forwarded patrol tool call in the owner context and post its result."""

    async def _reply() -> None:
        request_id = str(event.get("request_id") or "").strip()
        tool = str(event.get("tool") or "").strip()
        deadline_at = _valid_request_deadline(event.get("expires_at"))
        headers = {"X-Claude-Relay-Secret": relay_secret} if relay_secret else {}

        async def _verify_live(phase: str) -> bool:
            if not dispatch.is_alive() or not request_id or not tool or deadline_at is None:
                return False
            remaining = deadline_at - time.time()
            if remaining <= 0:
                return False
            try:
                resp = await client.post(
                    f"{relay_url}/patrol-tool-claim",
                    json={
                        "dispatch_id": dispatch.dispatch_id,
                        "request_id": request_id,
                        "session_id": dispatch.session_id,
                        "execution_id": dispatch.execution_id,
                        "tool": tool,
                        "phase": phase,
                    },
                    headers=headers,
                    timeout=min(_RESULT_POST_TIMEOUT_SEC, remaining),
                )
                if resp.status_code != 200:
                    return False
                data = resp.json()
                return (isinstance(data, dict) and data.get("ok") is True
                        and data.get("phase") == phase and data.get("expires_at") == deadline_at)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — fail closed on relay claim failure
                logger.warning("patrol_owner_claim_failed error=%s", type(exc).__name__)
                return False

        result = await dispatch.handle_request(event, verify_live=_verify_live)
        if not request_id or not dispatch.is_alive() or deadline_at is None or time.time() >= deadline_at:
            return
        try:
            await client.post(
                f"{relay_url}/patrol-tool-result",
                json={
                    "dispatch_id": dispatch.dispatch_id,
                    "request_id": request_id,
                    "result": result,
                },
                headers=headers,
                timeout=_RESULT_POST_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — relay disconnect/timeout is handled by stream teardown
            logger.warning("patrol_owner_result_post_failed error=%s", type(exc).__name__)

    return dispatch.track_task(asyncio.create_task(_reply()))
