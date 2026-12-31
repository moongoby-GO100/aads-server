import asyncio

from app.services import chat_service, instruction_todo_sync, session_relay


ORIGIN_ID = "8bf0405a-1234-4567-8901-123456789abc"
RELAY_ID = "12345678-1234-4567-8901-123456789abc"


def test_question_header_uses_normalized_session_title_and_disclaims_ceo_voice():
    question = session_relay._build_question(
        " 오비스\n   운영  ", "CEO", ORIGIN_ID, "CTO", "질문", "", RELAY_ID
    )
    lines = question.splitlines()

    assert lines[0] == "[CTO에게 — 오비스 운영(8bf0405a)의 질문]"
    assert "CEO(" not in question
    assert "대표님 직접 발언이 아닙니다" in lines[1]
    assert "승인 권한이 생기지 않습니다" in lines[1]
    assert lines[2] == ""
    assert session_relay._RELAY_QUESTION_HEAD_RE.match(question)
    assert session_relay._looks_like_relay(question)
    assert session_relay._relay_id_from(question) == RELAY_ID


def test_missing_session_title_uses_explicit_fallback():
    question = session_relay._build_question(" \n ", "CEO", ORIGIN_ID, "CTO", "질문", "")

    assert question.startswith("[CTO에게 — 세션 이름 미확인(8bf0405a)의 질문]")
    assert "세션 이름 미확인(8bf0405a) 세션이 전달한 질문" in question


def test_new_header_stays_automatic_and_does_not_create_instruction_todo():
    question = session_relay._build_question("오비스", "CEO", ORIGIN_ID, "CTO", "질문", "")
    promoted_content = f'[이전 추가 지시] 확인\n\n{question}\n“중요한 지시”'

    assert instruction_todo_sync._instruction({"content": "[추가 지시] " + question}) is None
    assert chat_service._promote_turn_quoted_instruction(
        promoted_content, question, None, False, []
    ) == promoted_content
    assert chat_service._promote_turn_quoted_instruction(
        promoted_content, question, "system_trigger", False, []
    ) == promoted_content


def test_legacy_question_header_remains_recognized():
    legacy = "[CTO에게 — 백억이(3ad8d4c5)의 질문]\n\n질문"

    assert session_relay._RELAY_QUESTION_HEAD_RE.match(legacy)
    assert session_relay._looks_like_relay(legacy)


def test_unmarked_new_header_uses_conservative_hop_path(monkeypatch):
    question = session_relay._build_question("오비스", "CEO", ORIGIN_ID, "CTO", "질문", "")

    class Pool:
        async def fetchval(self, sql, *_args):
            if "SELECT m.content FROM chat_turn_executions" in sql:
                return question
            if "SELECT content FROM chat_messages" in sql:
                return None
            if "SELECT max(hop) FROM session_relay" in sql:
                return 2
            return None

    monkeypatch.setattr("app.core.db_pool.get_pool", lambda: Pool())
    hop, basis = asyncio.run(session_relay._hop_basis(ORIGIN_ID))

    assert hop == 2
    assert basis.startswith("relay_marker_missing:fallback_pending_relay_hop2")
