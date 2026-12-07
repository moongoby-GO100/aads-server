"""An interrupt completes only with a public reply after its own application."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.services import chat_interrupt_lifecycle as lifecycle
from app.services import chat_service as chat


OLD_BODY = "추가 지시가 오기 전에 공개된 본문입니다. " * 80
SERVER_ACK = lifecycle.build_public_reply("새 기준으로 답변", "tool_running")
MODEL_ACK = "추가 지시 반영: 새 기준 우선. 지금 자료 확인 중, 다음에 결과 보고."


class InterruptStore:
    def __init__(self):
        self.session, self.execution = uuid4(), uuid4()
        self.answers = {}
        self.instructions = {}
        self.queue = {}
        self.notices = []
        self.state = dict(execution_id=str(self.execution), owner_epoch=1)

    def add_instruction(self, before=OLD_BODY):
        mid = uuid4()
        applied_at = datetime.now(timezone.utc)
        self.instructions[mid] = dict(
            message_id=mid, session_id=self.session, applied_execution_id=self.execution,
            applied_at=applied_at, state="APPLIED", intent="interrupt_applied",
            content="새 기준으로 답변", public_reply=SERVER_ACK, followup_status=None,
            followup_attempts=0, followup_queue_id=None,
        )
        if before is not None:
            event = lifecycle.applied_event(lifecycle._item(self.instructions[mid]))
            chat._remember_interrupt_reply_boundaries(self.state, [event], before)
        return mid

    def add_delivery(self, message, key=None):
        qid = uuid4()
        self.queue[qid] = dict(id=str(qid), session_id=str(self.session), system_message=message,
                               dedupe_key=key, status="pending", ohvis_task_id=None,
                               runner_job_id=None, attempts=0)
        return qid

    def acquire(self):
        return self

    transaction = acquire

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def fetchrow(self, sql, *_):
        assert "LEFT JOIN chat_messages um" in sql
        return None

    async def fetchval(self, sql, *args):
        if "followup:reserve" in sql:
            row = self.instructions[args[0]]
            assert "state = 'QUEUED'" in sql and "followup_attempts = 0" in sql
            if row["followup_status"] == args[1] and row["followup_attempts"] == 0:
                row.update(state="QUEUED", followup_status="SCHEDULED", followup_attempts=1)
                return args[0]
        elif "followup:enqueue" in sql:
            return self.add_delivery(args[1], args[2])
        elif "followup:priority" in sql:
            return any(q["dedupe_key"] and q["dedupe_key"].startswith("ceo_followup:")
                       and q["status"] in ("pending", "claimed") for q in self.queue.values()
                       if q["session_id"] == str(args[0]))
        else:
            raise AssertionError(sql)

    async def fetch(self, sql, *args):
        rows = self.instructions.values()
        if "followup:completion" in sql:
            return [dict(row, answer=self.answers.get(args[1])) for row in rows
                    if row["session_id"] == args[0] and row["applied_execution_id"] == args[1]
                    and row["state"] in ("APPLIED", "WORKING") and row["followup_status"] != "FAILED"]
        if "followup:fail" in sql:
            failed = [row for row in rows if row["message_id"] in args[0] and row["followup_status"] != "FAILED"]
            for row in failed:
                row["followup_status"] = "FAILED"
            return failed
        if "followup:admit" in sql:
            assert "state IN ('QUEUED', 'APPLIED', 'WORKING')" in sql
            return [row for row in rows if row["message_id"] in args[1] and row["followup_status"] == "SCHEDULED"]
        if "followup:bind" in sql:
            assert "state IN ('QUEUED', 'APPLIED', 'WORKING')" in sql
            bound = [row for row in rows if row["message_id"] in args[1] and row["followup_status"] == "SCHEDULED"]
            for row in bound:
                row.update(state="APPLIED", followup_status="BOUND", applied_execution_id=args[2])
            return bound
        if "WITH candidates AS" in sql:
            assert "OR NOT EXISTS" in sql and "priority.session_id = q.session_id" in sql
            assert "priority.dedupe_key LIKE 'ceo_followup:%'" in sql
            assert "priority.status IN ('pending', 'claimed')" in sql
            prioritized = {q["session_id"] for q in self.queue.values()
                           if q["dedupe_key"] and q["dedupe_key"].startswith("ceo_followup:")
                           and q["status"] in ("pending", "claimed")}
            claimed = []
            for q in self.queue.values():
                if q["status"] == "pending" and (
                    q["session_id"] not in prioritized or (q["dedupe_key"] or "").startswith("ceo_followup:")
                ):
                    q.update(status="claimed", attempts=q["attempts"] + 1)
                    claimed.append(q.copy())
            return claimed[:args[0]]
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        if "followup_queue_id = $2" in sql:
            self.instructions[args[0]]["followup_queue_id"] = args[1]
        elif "ilc:promote_completed" in sql or "ilc:done" in sql:
            assert not args[2]
            for mid in args[3]:
                row = self.instructions[mid]
                if "ilc:done" in sql:
                    row["state"] = "DONE"
                else:
                    row["intent"] = "interrupt_completed"
        elif "followup:message" in sql:
            for mid in args[1]:
                self.instructions[mid]["intent"] = "interrupt_applied"
        elif "INSERT INTO chat_messages" in sql:
            self.notices.append(args[1])
        elif "WHERE id = ANY($1::uuid[])" in sql:
            for qid in args[0]:
                self.queue[qid]["status"] = "failed" if "status = 'failed'" in sql else "completed"
        return "UPDATE 1"

    async def finish(self, answer, *, produced=None):
        self.answers[self.execution] = answer
        await chat._complete_applied_interrupts(
            self, self.session, self.execution, self.state, 1, answer if produced is None else produced,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [SERVER_ACK, MODEL_ACK, f"{SERVER_ACK}\n\n{MODEL_ACK}",
                                 f"**{MODEL_ACK}**\n\n---"])
async def test_ack_only_requeues_and_reserves_one_followup(ack):
    db = InterruptStore()
    mid = db.add_instruction()
    for _ in range(2):
        await db.finish(f"{OLD_BODY}\n\n{ack}")
    assert db.instructions[mid]["state"] == "QUEUED"
    assert db.instructions[mid]["intent"] == "interrupt_applied"
    assert db.instructions[mid]["followup_attempts"] == len(db.queue) == 1
    assert db.queue[db.instructions[mid]["followup_queue_id"]]["dedupe_key"] == f"ceo_followup:{mid}"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["새 기준은 승인 시각입니다.", "다음 보고부터 승인 시각을 기준으로 안내하겠습니다."])
async def test_post_application_body_completes(body):
    db = InterruptStore()
    mid = db.add_instruction()
    await db.finish(f"{OLD_BODY}\n\n{SERVER_ACK}\n\n{MODEL_ACK}\n\n{body}")
    assert db.instructions[mid]["state"] == "DONE"
    assert db.instructions[mid]["intent"] == "interrupt_completed"
    assert not db.queue


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [("", "QUEUED"), ("\n\n승인 시각은 오후 2시입니다.", "DONE")])
@pytest.mark.parametrize("server_ack", ["", f"\n\n{lifecycle.INTERRUPT_SERVER_ACK_PREFIX} — 새 기준"])
async def test_progress_eta_after_ack_requires_a_real_answer(body, expected, server_ack):
    db = InterruptStore()
    mid = db.add_instruction()
    await db.finish(f"{OLD_BODY}{server_ack}\n\n{MODEL_ACK}\n\n⏳ 확인 후 답변: 2분{body}")
    assert db.instructions[mid]["state"] == expected
    assert bool(db.queue) == (expected == "QUEUED")


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [("", "QUEUED"), ("\n\n승인 시각은 오후 2시입니다.", "DONE")])
@pytest.mark.parametrize("notice", ["", "⏳ 확인 후 답변: 약 2분"])
async def test_append_separator_and_eta_require_a_real_answer(body, expected, notice):
    db = InterruptStore()
    mid = db.add_instruction()
    await db.finish(f"{OLD_BODY}{lifecycle.INTERRUPT_APPEND_SEPARATOR}{notice}{body}")
    assert db.instructions[mid]["state"] == expected
    assert bool(db.queue) == (expected == "QUEUED")


@pytest.mark.asyncio
async def test_instruction_with_missing_or_later_boundary_cannot_share_done():
    db = InterruptStore()
    earlier_body = f"{OLD_BODY}\n\n{MODEL_ACK}\n\n승인 시각은 오후 2시입니다."
    earlier, later, unknown = db.add_instruction(), db.add_instruction(earlier_body), db.add_instruction(None)
    await db.finish(f"{earlier_body}\n\n{SERVER_ACK}")
    assert [db.instructions[mid]["state"] for mid in (earlier, later, unknown)] == ["DONE", "QUEUED", "QUEUED"]


@pytest.mark.asyncio
async def test_reclaimed_execution_cannot_use_the_previous_producers_boundary():
    db = InterruptStore()
    mid = db.add_instruction()
    db.state["owner_epoch"] = 0
    await db.finish(f"{OLD_BODY}\n\n다른 프롬프트에서 생성한 답변입니다.")
    assert db.instructions[mid]["state"] == "QUEUED"


@pytest.mark.asyncio
async def test_server_appended_artifact_does_not_turn_ack_into_answer():
    db = InterruptStore()
    mid = db.add_instruction()
    produced = f"{OLD_BODY}\n\n{MODEL_ACK}"
    await db.finish(f"{produced}\n\n![이전 작업 이미지](/image.png)", produced=produced)
    assert db.instructions[mid]["state"] == "QUEUED"


@pytest.mark.asyncio
@pytest.mark.parametrize("body,expected", [("", "QUEUED"), ("\n\n승인 시각은 오후 2시입니다.", "DONE")])
async def test_deferred_replacement_still_requires_reply_body(body, expected):
    db = InterruptStore()
    mid = db.add_instruction()
    rewritten = (
        f"{lifecycle.INTERRUPT_SERVER_ACK_PREFIX} — 새 기준\n\n{MODEL_ACK}\n"
        f"⏳ 확인 후 답변: 2분{body}"
    )
    event = lifecycle.applied_event(lifecycle._item(db.instructions[mid]))
    chat._remember_interrupt_reply_boundaries(db.state, [event], OLD_BODY, replacement=rewritten)
    await db.finish(rewritten)
    assert db.instructions[mid]["state"] == expected


@pytest.mark.asyncio
async def test_second_ack_only_fails_without_a_third_execution(monkeypatch):
    db = InterruptStore()
    mid = db.add_instruction()
    await db.finish(f"{OLD_BODY}\n\n{MODEL_ACK}")
    message = db.queue[db.instructions[mid]["followup_queue_id"]]["system_message"]
    create = AsyncMock(return_value=str(uuid4()))
    monkeypatch.setattr(chat, "_get_or_create_turn_execution", create)
    execution_id = await chat._create_instruction_followup_execution(db, db.session, message)
    db.execution = UUID(execution_id)
    db.state = dict(execution_id=execution_id, owner_epoch=1, initial_interrupt_ids={str(mid)})
    await db.finish(MODEL_ACK)
    await db.finish(MODEL_ACK)
    assert lifecycle._item(db.instructions[mid])["state"] == "FAILED"
    assert db.instructions[mid]["intent"] == "interrupt_applied"
    assert db.notices == [f"답하지 못한 지시 1건\n{mid}"]
    with pytest.raises(chat._AutoReactionDeferred):
        await chat._create_instruction_followup_execution(db, db.session, message)
    assert len(db.queue) == 1
    create.assert_awaited_once()


@pytest.mark.asyncio
async def test_followup_dispatches_before_older_system_trigger(monkeypatch):
    db = InterruptStore()
    system_message = "[시스템] 먼저 접수된 자동 알림"
    system_id = db.add_delivery(system_message)
    mid = db.add_instruction()
    await db.finish(f"{OLD_BODY}\n\n{MODEL_ACK}")
    followup_id = db.instructions[mid]["followup_queue_id"]
    followup_message = db.queue[followup_id]["system_message"]
    pending = asyncio.get_running_loop().create_future()
    trigger = AsyncMock(return_value=pending)
    monkeypatch.setattr(chat, "get_pool", lambda: db)
    monkeypatch.setattr(chat, "_is_local_active_api_slot", lambda: True)
    monkeypatch.setattr(chat, "trigger_ai_reaction", trigger)
    monkeypatch.setattr(chat, "_active_bg_tasks", {})
    monkeypatch.setattr(chat, "_ai_reaction_active", {})
    assert await chat._defer_automatic_input_for_protected_turn(str(db.session), system_message, "system_trigger",
                                                               already_queued=True)
    assert not await chat._defer_automatic_input_for_protected_turn(str(db.session), followup_message, "auto_reaction",
                                                                   already_queued=True)
    assert await chat._process_deferred_reactions_once() == 1
    assert trigger.await_args.args[:2] == (str(db.session), followup_message)
    assert db.queue[system_id]["status"] == "pending"
