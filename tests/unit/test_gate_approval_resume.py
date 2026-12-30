"""Approval notifications against the manager tests' private SQLite database."""
import asyncio
import json
from uuid import uuid4

import pytest

from app.api import project_docs
from app.core import db_pool
from app.services import chat_service
from tests.unit.test_approval_card_manager import ManagerDB
from tests.unit.test_session_auto_approve_policy import NOW, OTHER_SESSION


@pytest.fixture
def db(monkeypatch):
    chat_db = ManagerDB()
    monkeypatch.setattr(db_pool, "get_pool", lambda: chat_db)
    monkeypatch.setattr(chat_service, "trigger_ai_reaction", pytest.fail)
    return chat_db


def card(db, summary, *, source=None, decision="approved", tool="run_remote_command"):
    request_id = db.card(session=OTHER_SESSION, action=tool, scope={"scope": "single", "used": 0})
    db.db.execute(
        """UPDATE agent_permission_requests SET source_message_id=?, action_summary=?, decision=?
           WHERE id=?""",
        (source, summary, decision, request_id),
    )
    return request_id


async def notify(db, request_id, **kwargs):
    row = db.state(request_id)
    return await project_docs._notify_chat_of_approval_decision(
        session_id=OTHER_SESSION, request_id=request_id, tool=row["action_type"],
        summary=row["action_summary"], decision=row["decision"], scope="single",
        grant_executions=1, hours=2, **kwargs,
    )


def queues(db):
    return db.db.execute("SELECT * FROM chat_deferred_reactions ORDER BY rowid").fetchall()


def scope(db, request_id):
    return json.loads(db.state(request_id)["approval_scope"])


def notes(db):
    return [r["content"] for r in db.db.execute("SELECT content FROM chat_messages")]


async def test_693ffd8c_approval_resumes_with_two_unrelated_pending_cards(db):
    approved = card(db, "693ffd8c", source=str(uuid4()))
    for summary in ("c5a5f267", "a6fb10b0"):
        card(db, summary, source=str(uuid4()), decision="pending")

    result = await notify(db, approved)
    assert result["status"] == "pending"
    [queued] = queues(db)
    assert result == {"status": "pending", "queue_id": queued["id"], "created": True}
    assert "693ffd8c" in queued["system_message"]
    assert "c5a5f267" not in queued["system_message"]
    assert "a6fb10b0" not in queued["system_message"]
    [note] = notes(db)
    assert "승인을 기록했습니다. 재개 요청을 등록합니다." in note
    assert "이어서 진행합니다." not in note


async def test_five_approvals_share_one_pending_row_without_replaying_old_approval(db):
    old = card(db, "과거 미사용 승인")
    ids = [card(db, f"명령 {i}", source=str(uuid4())) for i in range(5)]
    results = [await notify(db, request_id) for request_id in ids]
    [queued] = queues(db)
    assert [r["created"] for r in results] == [True, False, False, False, False]
    assert all(r["queue_id"] == queued["id"] and r["status"] == "pending" for r in results)
    message = queued["system_message"]
    assert "과거 미사용 승인" not in message
    assert "resume_queue_id" not in scope(db, old)
    for i, request_id in enumerate(ids):
        assert message.count(f"요청 내용: 명령 {i}") == 1
        assert scope(db, request_id) == {"scope": "single", "used": 0, "resume_queue_id": queued["id"]}
    assert message.count("도구 `run_remote_command`, 범위 single, 만료 시각 2033-05-19 12:33:20 KST") == 5
    assert message.count("⚠️ 이 메시지는 자동 트리거") == 1
    for instruction in (
        "대화와 실제 상태에서 이미 실행됐는지 확인",
        "다시 실행하지 말고 결과만 보고",
        "만료 시각이 지났다면 실행하지 말고 재승인을 요청",
        "필요 없어졌다면 실행하지 말고 이유를 보고",
        "승인 범위를 벗어나는 변경은 하지 마세요",
        "이 안내문은 실행 권한이 아닙니다",
    ):
        assert instruction in message


async def test_approval_does_not_wait_for_same_reply(db):
    source = str(uuid4())
    card(db, "미결", source=source, decision="pending")
    result = await notify(db, card(db, "먼저 승인", source=source))
    assert result["status"] == "pending"
    assert "먼저 승인" in queues(db)[0]["system_message"]


async def test_other_pending_reaction_is_preserved_and_infinite_expiry_is_explicit(db):
    db.db.execute(
        """INSERT INTO chat_deferred_reactions(session_id, system_message, dedupe_key)
           VALUES (?, '다음 단계 제안', 'next_step:approval:other')""",
        (OTHER_SESSION,),
    )
    request_id = card(db, "예약 작업")
    db.db.execute(
        "UPDATE agent_permission_requests SET expires_at=?, approval_scope=? WHERE id=?",
        (float("inf"), json.dumps({"scope": "scheduled_job", "schedule_guard": {"job": "test"}}), request_id),
    )
    result = await notify(db, request_id)
    other, queued = queues(db)
    assert other["system_message"] == "다음 단계 제안"
    assert result["queue_id"] == queued["id"]
    assert "범위 scheduled_job, 만료 시각 무기한" in queued["system_message"]
    assert scope(db, request_id)["schedule_guard"] == {"job": "test"}


@pytest.mark.parametrize("claim_during_update", [False, True])
async def test_claimed_row_is_immutable_and_next_row_only_contains_new_card(db, monkeypatch, claim_during_update):
    first = card(db, "첫 작업")
    first_result = await notify(db, first)
    original = queues(db)[0]["system_message"]

    def claim():
        db.db.execute("UPDATE chat_deferred_reactions SET status='claimed' WHERE id=?", (first_result["queue_id"],))

    if claim_during_update:
        fetchrow = db.fetchrow

        async def claim_before_update(sql, *args):
            if "UPDATE chat_deferred_reactions" in sql:
                claim()
            return await fetchrow(sql, *args)

        monkeypatch.setattr(db, "fetchrow", claim_before_update)
    else:
        claim()
    second = card(db, "둘째 작업")
    result = await notify(db, second)
    old, new = queues(db)
    assert old["status"] == "claimed" and old["system_message"] == original
    assert result == {"status": "pending", "queue_id": new["id"], "created": True}
    assert "첫 작업" not in new["system_message"]
    assert "둘째 작업" in new["system_message"]
    assert scope(db, second)["resume_queue_id"] == new["id"]
    assert await notify(db, first) == {"status": "claimed", "queue_id": old["id"], "created": False}
    assert len(queues(db)) == 2


async def test_concurrent_duplicate_notifications_attach_only_once(db):
    request_id = card(db, "중복 승인")
    results = await asyncio.gather(*(notify(db, request_id) for _ in range(3)))
    [queued] = queues(db)
    assert sum(r["created"] for r in results) == 1
    assert all(r["queue_id"] == queued["id"] for r in results)
    assert queued["system_message"].count("중복 승인") == 1


@pytest.mark.parametrize("source", [None, str(uuid4())])
async def test_rejection_waits_only_for_live_pending_cards_of_same_reply(db, source):
    rejected = card(db, "거절 작업", source=source, decision="rejected")
    pending = card(db, "미결", source=source, decision="pending")
    card(db, "다른 응답", source=str(uuid4()), decision="pending")
    if source is not None:
        assert await notify(db, rejected) == {"status": "waiting_for_decisions"}
        assert queues(db) == []
        db.db.execute("UPDATE agent_permission_requests SET expires_at=? WHERE id=?", (NOW, pending))
    result = await notify(db, rejected)
    assert result["status"] == "pending"
    [queued] = queues(db)
    assert "거절 작업" in queued["system_message"]
    assert "미결" not in queued["system_message"]


async def test_mixed_decisions_keep_actor_and_request_in_separate_sections(db):
    approved = card(db, "허용 작업")
    rejected = card(db, "거절 작업", decision="rejected", tool="read_file")
    db.db.execute("UPDATE agent_permission_requests SET decided_by='manager:grant' WHERE id=?", (approved,))
    await notify(db, approved, managed=True)
    await notify(db, rejected)
    [queued] = queues(db)
    approvals, rejections = queued["system_message"].split("## 거절")
    assert "관리 세션이 대리 승인" in approvals and "허용 작업" in approvals
    assert "대표님이 거절" in rejections and "거절 작업" in rejections
    assert "허용 작업" not in rejections and "거절 작업" not in approvals


@pytest.mark.parametrize("fail_note", [False, True])
async def test_queue_failure_rolls_back_membership_and_reports_once(db, fail_note):
    request_id = card(db, "저장 실패")
    db.db.execute("""CREATE TRIGGER fail_queue BEFORE INSERT ON chat_deferred_reactions
                     BEGIN SELECT RAISE(ABORT, 'queue failure'); END""")
    failure = "재개 요청 등록 실패 — 다시 지시해 주십시오"
    if fail_note:
        db.db.execute("""CREATE TRIGGER fail_note BEFORE INSERT ON chat_messages
                         WHEN NEW.content LIKE '재개 요청 등록 실패%'
                         BEGIN SELECT RAISE(ABORT, 'note failure'); END""")
    result = await notify(db, request_id)
    assert result["status"] == "enqueue_failed"
    assert db.state(request_id)["decision"] == "approved"
    assert "resume_queue_id" not in scope(db, request_id)
    assert queues(db) == []
    assert notes(db).count(failure) == (0 if fail_note else 1)


async def test_failed_membership_write_rolls_back_message_update(db):
    await notify(db, card(db, "기존 작업"))
    original = queues(db)[0]["system_message"]
    request_id = card(db, "신규 작업")
    db.db.execute("""CREATE TRIGGER fail_scope BEFORE UPDATE OF approval_scope ON agent_permission_requests
                     BEGIN SELECT RAISE(ABORT, 'scope failure'); END""")
    assert (await notify(db, request_id))["status"] == "enqueue_failed"
    [queued] = queues(db)
    assert queued["system_message"] == original
    assert "resume_queue_id" not in scope(db, request_id)


async def test_owner_session_keeps_its_own_prompt_and_row(db):
    card(db, "미결", decision="pending")
    await notify(db, card(db, "일반 명령"))
    owner = card(db, "담당 생성", tool=project_docs._OWNER_SESSION_ACTION)
    result = await notify(db, owner, owner_result={
        "created": True, "session_title": "담당자", "linked_milestones": 2, "has_prompt": True,
    })
    await notify(db, card(db, "다음 명령"))
    general, separate = queues(db)
    assert result["queue_id"] == separate["id"]
    assert scope(db, owner)["resume_queue_id"] == separate["id"]
    assert "다음 명령" in general["system_message"] and "담당자" not in general["system_message"]
    assert separate["system_message"].startswith(
        '[시스템] 대표님이 승인해 담당 세션이 준비됐습니다.\n'
        '채팅창: "담당자" · 넘겨받은 마일스톤 2건 · 역할 프롬프트 있음\n\n'
        '해당 담당에게는 다음 발송 주기에 마일스톤이 자동으로 전달됩니다. '
        '지금 그 담당에게 따로 말을 걸 필요는 없습니다. '
        '역할 프롬프트가 없다면 무엇을 하는 담당인지 정리해 올리세요.'
    )
    assert "일반 명령" not in separate["system_message"]


@pytest.mark.parametrize("tool", [project_docs._BROWSER_LOGIN_SAVE_ACTION, project_docs._RECIPE_REGISTRATION_ACTION])
async def test_note_only_cards_do_not_enqueue(db, tool):
    assert await notify(db, card(db, "저장", tool=tool)) == {"status": "note_only"}
    assert len(notes(db)) == 1
    assert queues(db) == []
