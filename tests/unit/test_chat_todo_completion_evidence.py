"""Response completion evidence and runner ownership regressions."""
import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app.services import chat_service
from app.services import chat_todo_service as svc


def evaluate(title="기능 구현", metadata=None, response="성공했습니다", source="user_turn", tools=None):
    item = {"id": "todo-1", "title": title, "metadata": metadata, "source": source}
    return svc.evaluate_todo_completion([item], response_text=response, tools_called=tools)


@pytest.mark.parametrize("metadata,response,tools", [
    ({}, "기능 구현 완료", []),  # T1
    ({"is_generic": True}, "성공했습니다", []),  # T2
    ({"requires_tool": True}, "성공했습니다", [{"type": "tool_use", "tool_name": "read"}]),  # T3
])
def test_implementation_requires_evidence(metadata, response, tools):
    result = evaluate(metadata=metadata, response=response, tools=tools)
    assert result["completed_ids"] == []
    assert result["missing_titles"] == ["기능 구현"]


@pytest.mark.parametrize("evidence,completed", [
    ("커밋 abc1234", True),  # T4
    ("runner-12345678 done", True),  # T5
    ("runner-12345678 error", False),
])
def test_implementation_with_evidence(evidence, completed):
    result = evaluate(response=f"기능 구현: {evidence}")
    assert result["completed_ids"] == (["todo-1"] if completed else [])
    assert bool(result["missing_items"]) is not completed


@pytest.mark.parametrize("title", ["현황 조사", "상태 확인"])
@pytest.mark.parametrize("metadata,response,tools", [
    ({}, "현황 조사 및 상태 확인 완료", []),
    ({"is_generic": True}, "처리했습니다", []),
    ({"requires_tool": True}, "처리했습니다", [{"type": "tool_use", "tool_name": "read"}]),
])
def test_ordinary_three_paths(title, metadata, response, tools):  # T6
    assert evaluate(title, metadata, response, tools=tools)["completed_ids"] == ["todo-1"]


@pytest.mark.parametrize("source", ["runner_job", "approved_card"])
def test_runner_owned_excluded(source):  # T7, T8
    result = evaluate(response="기능 구현 완료 커밋 abc1234", source=source)
    assert result["completed_ids"] == []
    assert result["missing_items"] == []
    assert result["missing_titles"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["runner_job", "approved_card"])
async def test_failure_gate_preserves_runner_ownership(monkeypatch, source):  # T9
    session_id = uuid.uuid4()
    item = {"id": str(uuid.uuid4()), "title": "기능 구현", "source": source, "metadata": {}}
    monkeypatch.setattr(svc, "list_todo_items", AsyncMock(return_value=[item]))
    failed = AsyncMock()
    complete = AsyncMock()
    update = AsyncMock()
    monkeypatch.setattr(svc, "mark_failed", failed)
    monkeypatch.setattr(svc, "mark_complete", complete)
    monkeypatch.setattr(svc, "update_todo_item", update)
    token = chat_service._current_todo_context.set({"session_id": str(session_id), "execution_id": str(uuid.uuid4())})
    try:
        _, result = await chat_service._apply_todo_completion_gate(session_id=session_id, content="오류로 실패했습니다")
        assert result["has_failure_signal"] is True
        assert failed.call_count == 0
        assert complete.call_count == 0
        assert update.call_count == 0
        # Exercise the gate's own filter independently of evaluator exclusion.
        monkeypatch.setattr(svc, "evaluate_todo_completion", lambda *a, **kw: {
            "completed_ids": [], "missing_items": [item], "missing_titles": [],
            "has_failure_signal": True, "all_completed": False,
        })
        await chat_service._apply_todo_completion_gate(session_id=session_id, content="실패")
        assert failed.call_count == 0
    finally:
        chat_service._current_todo_context.reset(token)


@pytest.mark.asyncio
async def test_resume_session_scope_does_not_change_any_todo_status(monkeypatch):
    session_id = uuid.uuid4()
    items = [
        {"id": str(uuid.uuid4()), "title": f"할 일 {index}", "source": "user_turn", "metadata": {}}
        for index in range(34)
    ]
    monkeypatch.setattr(svc, "list_todo_items", AsyncMock(side_effect=[[], items]))
    failed = AsyncMock()
    complete = AsyncMock()
    update = AsyncMock()
    monkeypatch.setattr(svc, "mark_failed", failed)
    monkeypatch.setattr(svc, "mark_complete", complete)
    monkeypatch.setattr(svc, "update_todo_item", update)
    token = chat_service._current_todo_context.set({
        "session_id": str(session_id), "execution_id": str(uuid.uuid4()), "resume_session_scope": True,
    })
    try:
        _, result = await chat_service._apply_todo_completion_gate(
            session_id=session_id, content="요청과 무관한 응답입니다. 처리 중 실패했습니다.",
        )
    finally:
        chat_service._current_todo_context.reset(token)
    assert result["has_failure_signal"] is True
    assert failed.call_count == complete.call_count == update.call_count == 0


@pytest.mark.asyncio
async def test_resume_session_scope_does_not_complete_matching_title_with_commit(monkeypatch):
    session_id = uuid.uuid4()
    items = [{"id": str(uuid.uuid4()), "title": "기능 구현", "source": "user_turn", "metadata": {}}]
    monkeypatch.setattr(svc, "list_todo_items", AsyncMock(side_effect=[[], items]))
    complete = AsyncMock()
    monkeypatch.setattr(svc, "mark_complete", complete)
    token = chat_service._current_todo_context.set({
        "session_id": str(session_id), "execution_id": str(uuid.uuid4()), "resume_session_scope": True,
    })
    try:
        _, result = await chat_service._apply_todo_completion_gate(
            session_id=session_id, content="기능 구현 완료: 커밋 abc1234",
        )
    finally:
        chat_service._current_todo_context.reset(token)
    assert result["completed_ids"] == [items[0]["id"]]
    assert complete.call_count == 0


@pytest.mark.asyncio
async def test_execution_todos_keep_existing_completion_behavior_and_skip_session_query(monkeypatch):
    session_id = uuid.uuid4()
    item = {"id": str(uuid.uuid4()), "title": "기능 구현", "source": "user_turn", "metadata": {}}
    list_items = AsyncMock(return_value=[item])
    monkeypatch.setattr(svc, "list_todo_items", list_items)
    complete = AsyncMock()
    monkeypatch.setattr(svc, "mark_complete", complete)
    token = chat_service._current_todo_context.set({
        "session_id": str(session_id), "execution_id": str(uuid.uuid4()), "resume_session_scope": False,
    })
    try:
        await chat_service._apply_todo_completion_gate(
            session_id=session_id, content="기능 구현 완료: 커밋 abc1234",
        )
    finally:
        chat_service._current_todo_context.reset(token)
    assert list_items.await_count == 1
    assert complete.await_count == 1


@pytest.mark.parametrize("metadata", [None, "x", '{"broken":', '[]'])
def test_malformed_metadata(metadata):  # T10
    assert svc.is_evidence_required_todo({"title": "기능 구현", "metadata": metadata}) == "evidence_required"
    assert evaluate(metadata=metadata, response="기능 구현")["completed_ids"] == []


@pytest.mark.parametrize("text,expected", [
    ("commit abc1234", True), ("sha " + "a" * 40, True),
    ("abc1234 커밋", True), ("커밋 abc123", False),
    ("커밋 " + "a" * 41, False), ("커밋 ABC1234", False),
    ("커밋\nabc1234", False), ("runner-12345678\ndone", False),
    ("runner-123456789 done", False), ("runner-12345678 undone", False),
    ("runner-12345678 통과", True), ("배포 #42 성공", True),
    ("deploy run=42 completed", True), ("deploy #42 success", True),
    ("deploy success", False), ("배포 #42\n성공", False),
    ("완료", False), ("push", False), ("", False),
    ("runner-12345678 미완료", False),
    ("runner-12345678 통과하지 못했습니다", False),
    ("runner-12345678 push 실패", False),
    ("커밋 abc1234 예정", False),
    ("커밋 20261203", False),
    ("commit abc1234 반려", False),
    ("배포 #42 성공 대기", False),
    ("runner-12345678 done pending", False),
    ("커밋 1234567", True),
    ("커밋 abc1234 push 완료", True),
    ("runner-12345678 done", True),
    ("배포 #42 성공", True),
])
def test_evidence_format(text, expected):
    assert svc.response_has_completion_evidence(text) is expected


def test_negated_evidence_keeps_implementation_todo_open():
    result = evaluate(title="기능 구현", response="기능 구현: runner-12345678 미완료")
    assert result["completed_ids"] == []
    assert result["missing_titles"] == ["기능 구현"]


@pytest.mark.parametrize("keyword", ["구현", "배포", "반영", "릴리스", "push", "푸시", "커밋", "적용", "제출", "수정", "재시작", "runner-12345678"])
def test_required_title_classification(keyword):
    assert svc.is_evidence_required_todo({"title": f"작업 {keyword}"}) == "evidence_required"


def test_ordinary_failure_behavior_unchanged():
    assert evaluate("현황 조사", {}, "현황 조사 실패")["completed_ids"] == ["todo-1"]
    for metadata in ({"is_generic": True}, {"requires_tool": True}):
        result = evaluate("현황 조사", metadata, "실패했습니다", tools=[{"type": "tool_use", "tool_name": "read"}])
        assert result["completed_ids"] == []
        assert result["has_failure_signal"] is True


_PATROL_TITLE = "순찰 러너 runner-4f22b7f1 목표·마일스톤 연결"
_PATROL_TERMS = ["순찰", "러너", "runner-4f22b7f1", "목표", "마일스톤", "연결"]
_REPRO_RESPONSE = "\n".join([
    "| 오연결 TODO 2건 교정 | 잘못된 연결이 자동으로 풀렸고, 실제 수행 러너 근거로 완료 처리 | `0fbb821c` ← `runner-5bdb861e`, `98734ab0` ← `runner-4dc6d7f9` |",
    "| M18 한국어 문서 검색 평가 | 대기 | 대표님 push 결정 대기 (12/06 상신) |",
    "| 순찰 러너를 목표에 연결 | 미실행 | 아직 하지 않음 |",
    "| P1 🟢자동 | 순찰 러너 `runner-4f22b7f1`을 목표에 연결 | 12/06 승인받고 미실행 | — | 목표 연결 기록 확인 |",
])


@pytest.mark.parametrize("title,terms", [
    (_PATROL_TITLE, _PATROL_TERMS),
    ("M18 Qwen3 한국어 Recall@5 평가·격리 롤백 시험 — 러너 제출 및 검증",
     ["m18", "qwen3", "한국어", "recall", "평가", "격리"]),
])
def test_unfinished_relevant_lines_do_not_borrow_other_completion_evidence(title, terms):
    assert evaluate(title, {"match_terms": terms}, _REPRO_RESPONSE)["completed_ids"] == []


def test_relevant_line_and_separate_completion_evidence_still_complete():
    response = "순찰 러너 runner-4f22b7f1 을 목표 8cd14cd5 마일스톤에 연결했습니다.\nrunner-4f22b7f1 done 확인"
    assert evaluate(_PATROL_TITLE, {"match_terms": _PATROL_TERMS}, response)["completed_ids"] == ["todo-1"]
    assert evaluate("기능 구현", {}, "기능 구현 완료\n커밋 abc1234 테스트 통과")["completed_ids"] == ["todo-1"]


def test_ordinary_pending_line_stays_open_and_failure_still_completes():
    assert evaluate("현황 조사", {}, "| 현황 조사 | 대기 | 아직 하지 않음 |")["completed_ids"] == []
    assert evaluate("현황 조사", {}, "현황 조사 실패")["completed_ids"] == ["todo-1"]


@pytest.mark.parametrize("title,response", [
    ("현황 조사", "현황 조사 대기\n현황 조사 실패"),
    ("기능 구현", "기능 구현 예정\n기능 구현 완료\n커밋 abc1234 테스트 통과"),
])
def test_ready_relevant_line_preserves_existing_decision(title, response):
    assert evaluate(title, {}, response)["completed_ids"] == ["todo-1"]


def test_evidence_requires_at_least_one_relevant_line():
    response = "알파 작업 완료\n베타 작업 완료\n커밋 abc1234 테스트 통과"
    assert evaluate("알파 베타 기능 구현", {"match_terms": ["알파", "베타", "기능", "구현"]}, response)["completed_ids"] == []


@pytest.mark.parametrize("marker", ["미실행", "미완료", "아직", "대기", "보류", "예정", "🟢자동", "🟡승인", "⏸보류"])
def test_unfinished_markers_block_relevant_line(marker):
    assert evaluate("현황 조사", {}, f"현황 조사 {marker}")["completed_ids"] == []


_OWN_TERM_TITLE = "보류건 취소 처리"
_OWN_TERM_META = {"match_terms": ["보류건", "취소"]}


def test_marker_inside_own_title_or_terms_does_not_block_completion():
    result = evaluate(_OWN_TERM_TITLE, _OWN_TERM_META, "말씀하신 보류건을 취소했습니다.")
    assert result["completed_ids"] == ["todo-1"]


@pytest.mark.parametrize("title,metadata,response", [
    (_OWN_TERM_TITLE, _OWN_TERM_META, "| 보류건 취소 | 대기 | 아직 하지 않음 |"),
    ("현황 조사", {}, "현황 조사 대기"),
])
def test_marker_outside_own_title_or_terms_still_blocks(title, metadata, response):
    assert evaluate(title, metadata, response)["completed_ids"] == []


class _CompletionConn:
    def __init__(self, item):
        self.item = item
        self.writes = 0

    async def fetchrow(self, query, *args):
        if query.lstrip().startswith("SELECT"):
            return self.item
        assert query.lstrip().startswith("UPDATE")
        self.writes += 1
        self.item = {**self.item, "title": args[1], "status": args[2],
                     "metadata": json.loads(args[3]), "completed_at": args[4]}
        return self.item


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_reason", ["", "기존 근거"])
async def test_completion_gate_records_evidence_and_preserves_reason(monkeypatch, existing_reason):
    session_id = uuid.uuid4()
    item = {"id": str(uuid.uuid4()), "title": "기능 구현", "source": "user_turn",
            "status": "in_progress", "metadata": {"reason": existing_reason}}
    conn = _CompletionConn(item)
    monkeypatch.setattr(svc, "list_todo_items", AsyncMock(return_value=[item]))
    token = chat_service._current_todo_context.set({"session_id": str(session_id), "execution_id": str(uuid.uuid4())})
    try:
        await chat_service._apply_todo_completion_gate(
            session_id=session_id, content="기능 구현 완료\n커밋 abc1234 테스트 통과", conn=conn,
        )
    finally:
        chat_service._current_todo_context.reset(token)
    metadata = conn.item["metadata"]
    assert conn.item["status"] == "completed"
    assert metadata["auto_judged"] is True
    assert metadata["completion_evidence"] == "커밋 abc1234 테스트 통과"
    assert metadata["reason"] == (existing_reason or "자동 판정: 커밋 abc1234 테스트 통과")


@pytest.mark.asyncio
async def test_completion_gate_records_tool_names(monkeypatch):
    session_id = uuid.uuid4()
    item = {"id": str(uuid.uuid4()), "title": "현황 조사", "source": "user_turn",
            "status": "in_progress", "metadata": {"requires_tool": True}}
    conn = _CompletionConn(item)
    monkeypatch.setattr(svc, "list_todo_items", AsyncMock(return_value=[item]))
    token = chat_service._current_todo_context.set({"session_id": str(session_id), "execution_id": str(uuid.uuid4())})
    try:
        await chat_service._apply_todo_completion_gate(
            session_id=session_id, content="처리했습니다", conn=conn,
            tools_called=[{"type": "tool_use", "tool_name": "query_database"}],
        )
    finally:
        chat_service._current_todo_context.reset(token)
    assert conn.item["metadata"]["completion_evidence"] == ["query_database"]
    assert conn.item["metadata"]["reason"] == "자동 판정: query_database"


@pytest.mark.asyncio
async def test_system_update_completes_without_reason():
    item = {"id": str(uuid.uuid4()), "title": "작업", "source": "runner_job",
            "status": "in_progress", "metadata": {}}
    conn = _CompletionConn(item)
    result = await svc.update_todo_item(todo_id=item["id"], status="completed", conn=conn)
    assert result["status"] == "completed"
    assert conn.writes == 1
