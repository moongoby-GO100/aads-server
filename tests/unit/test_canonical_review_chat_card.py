"""정본 검토 결과의 채팅 승인 카드 전달 회귀 테스트."""
import json
from unittest.mock import AsyncMock

import pytest

from app.services import canonical_document_tools as cdt
from app.services import tool_executor as te
from app.services.chat_service import _tool_result_event_snapshot, normalize_tool_events
from app.services.model_selector import _map_cli_event, _tool_result_content

TENANT = "00000000-0000-0000-0000-000000000001"
SESSION = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def card():
    return cdt.approval_card(
        {"tenant_id": TENANT, "document_key": "design", "generation": 2,
         "approved_revision_id": None},
        {"id": "00000000-0000-0000-0000-000000000002", "title": "설계 문서",
         "revision": 1, "version": "1.0.0", "status": "review"}, "AADS")


@pytest.mark.asyncio
@pytest.mark.parametrize("idempotent", [False, True])
async def test_review_success_attaches_lookup_card(monkeypatch, card, idempotent):
    review = AsyncMock(return_value={"reviewed": True, "project": "AADS",
                                   "document_key": "design", "idempotent": idempotent})
    lookup = AsyncMock(return_value={"registered": True, "approval_card": card})
    monkeypatch.setattr(cdt, "review_document", review)
    monkeypatch.setattr(cdt, "lookup_documents", lookup)
    monkeypatch.setattr(te, "resolve_bound_tenant_id", AsyncMock(return_value=TENANT))
    monkeypatch.setattr(te, "_resolve_bound_chat_session_id", lambda _: SESSION)
    result = await te.ToolExecutor()._canonical_document_review(
        {"project": "aads", "document_key": "design", "reason": "검토를 요청하는 충분한 사유"})
    assert result["approval_card"] == card
    assert result["approval_card"]["can_approve"] is False
    lookup.assert_awaited_once_with(tenant_id=TENANT,
                                   inp={"project": "AADS", "document_key": "design"})
    assert review.await_args.kwargs["session_id"] == SESSION


@pytest.mark.asyncio
async def test_failed_review_has_no_card(monkeypatch):
    failure = {"error": "review_role_denied"}
    monkeypatch.setattr(cdt, "review_document", AsyncMock(return_value=failure))
    lookup = AsyncMock()
    monkeypatch.setattr(cdt, "lookup_documents", lookup)
    monkeypatch.setattr(te, "resolve_bound_tenant_id", AsyncMock(return_value=TENANT))
    monkeypatch.setattr(te, "_resolve_bound_chat_session_id", lambda _: SESSION)
    result = await te.ToolExecutor()._canonical_document_review({})
    assert result == failure and "approval_card" not in result
    lookup.assert_not_awaited()


@pytest.mark.parametrize("tool_name", ["canonical_document_review", "canonical_document_lookup"])
@pytest.mark.parametrize("padding", [1000, 40000])
def test_card_survives_transport_snapshot_and_replay(card, tool_name, padding):
    content = _tool_result_content(json.dumps({"padding": "x" * padding,
                                              "approval_card": card}), tool_name)
    snapshot = _tool_result_event_snapshot({"tool_name": tool_name, "content": content})
    assert snapshot["canonical_document_cards"] == [card]
    assert normalize_tool_events([snapshot])[0]["canonical_document_cards"] == [card]


@pytest.mark.parametrize("tool_name", ["canonical_document_review", "canonical_document_lookup"])
def test_card_validation_still_rejects_capability(card, tool_name):
    card["can_approve"] = True
    event = {"tool_name": tool_name, "content": json.dumps({"approval_card": card})}
    assert _tool_result_event_snapshot(event)["canonical_document_cards"] == []
    assert normalize_tool_events([{"type": "tool_result", "tool_name": tool_name,
                                   "canonical_document_cards": [card]}])[0]["canonical_document_cards"] == []


@pytest.mark.parametrize("tool_name", ["canonical_document_lookup", "canonical_document_review"])
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "documents"])
def test_cli_mcp_card_survives_sse_resnapshot_for_background_storage(card, tool_name, nested):
    """The producer snapshots an already truncated SSE before persisting tools_called."""
    tool_use = _map_cli_event({"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": "canonical-1", "name": f"mcp__aads-tools__{tool_name}",
        "input": {},
    }]}})[0]
    result = {"padding": "x" * 2200}
    result.update({"documents": [{"approval_card": card}]} if nested else {"approval_card": card})
    mapped = _map_cli_event({"type": "user", "message": {"content": [{
        "type": "tool_result", "tool_use_id": "canonical-1",
        "content": [{"type": "text", "text": json.dumps(result)}],
    }]}}, tool_names={tool_use["tool_use_id"]: tool_use["tool_name"]})[0]
    assert mapped["tool_name"] == tool_name
    assert len(mapped["content"]) > 2000

    sse = _tool_result_event_snapshot(mapped, content_limit=300)
    assert sse["canonical_document_cards"] == [card]
    # Model the JSON wire boundary and _producer/_regenerate_stream's second snapshot.
    stored = _tool_result_event_snapshot(json.loads(json.dumps(sse)))
    assert len(stored["content"]) == 300
    assert stored.get("canonical_document_cards") == [card]
    normalized = normalize_tool_events([stored])
    assert normalized[0]["canonical_document_cards"] == [card]
    assert normalize_tool_events(normalized) == normalized


def _wrapped_result(result, shape):
    text = json.dumps(result)
    blocks = [{"type": "text", "text": text}]
    if shape == "json":
        return text
    if shape == "dict":
        return result
    if shape == "blocks":
        return blocks
    if shape == "json-blocks":
        return json.dumps(blocks)
    envelope = {"content": blocks, "structuredContent": result, "isError": False}
    return json.dumps(envelope) if shape == "json-mcp" else envelope


@pytest.mark.parametrize("tool_name", ["canonical_document_lookup", "canonical_document_review"])
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "documents"])
@pytest.mark.parametrize("shape", ["json", "dict", "blocks", "json-blocks", "mcp", "json-mcp"])
def test_prefixed_canonical_results_attach_one_card_before_each_content_limit(card, tool_name, nested, shape):
    result = {"padding": "x" * 2200}
    result.update({"documents": [{"approval_card": card}]} if nested else {"approval_card": card})
    event = {"type": "tool_result", "tool_name": f"mcp__aads-tools__{tool_name}",
             "tool_use_id": "canonical-1", "content": _wrapped_result(result, shape)}

    for limit in (300, 500):
        snapshot = _tool_result_event_snapshot(event, content_limit=limit)
        assert snapshot["tool_name"] == tool_name
        assert len(snapshot["content"]) == limit
        assert snapshot.get("canonical_document_cards") == [card]
        stored = normalize_tool_events([_tool_result_event_snapshot(snapshot)])
        assert stored[0]["canonical_document_cards"] == [card]
        assert normalize_tool_events(stored) == stored

    # Raw relay events can also reach persistence without an SSE snapshot first.
    normalized = normalize_tool_events([event])
    assert normalized[0]["tool_name"] == tool_name
    assert len(normalized[0]["content"]) == 500
    assert normalized[0].get("canonical_document_cards") == [card]
    assert normalize_tool_events(normalized) == normalized


@pytest.mark.parametrize("tool_name", ["canonical_document_lookup", "canonical_document_review"])
@pytest.mark.parametrize("prefixed", [False, True])
@pytest.mark.parametrize("shape", ["json", "blocks", "mcp"])
@pytest.mark.parametrize("error_kind", ["is_error", "error", "mcp-error"])
def test_error_results_drop_cards_even_when_preextracted(card, tool_name, prefixed, shape, error_kind):
    result = {"padding": "x" * 2200, "approval_card": card}
    if error_kind == "error":
        result.update({"error": "cross_review_required", "status": 409})
    if error_kind == "mcp-error":
        result = {"isError": True, "content": [{"type": "text", "text": json.dumps(result)}]}
    event = {"type": "tool_result", "tool_name": f"mcp__aads-tools__{tool_name}" if prefixed else tool_name,
             "content": _wrapped_result(result, shape), "canonical_document_cards": [card]}
    if error_kind == "is_error":
        event["is_error"] = True
    for limit in (300, 500):
        assert "canonical_document_cards" not in _tool_result_event_snapshot(event, content_limit=limit)
    assert "canonical_document_cards" not in normalize_tool_events([event])[0]


def test_preextracted_cards_are_revalidated_and_not_duplicated(card):
    tampered = {**card, "can_approve": True}
    event = {"type": "tool_result", "tool_name": "canonical_document_review",
             "content": "truncated JSON", "canonical_document_cards": [tampered, card, card]}
    assert _tool_result_event_snapshot(event).get("canonical_document_cards") == [card]
    assert normalize_tool_events([event])[0]["canonical_document_cards"] == [card]


@pytest.mark.parametrize("status", ["draft", "approved", "archived"])
def test_card_transport_leaves_status_filtering_to_frontend(status):
    card = cdt.approval_card(
        {"tenant_id": TENANT, "document_key": "design", "generation": 2,
         "approved_revision_id": None},
        {"id": "00000000-0000-0000-0000-000000000002", "title": "설계 문서",
         "revision": 1, "version": "1.0.0", "status": status}, "AADS")
    event = {"type": "tool_result", "tool_name": "canonical_document_lookup",
             "content": json.dumps({"approval_card": card})}
    assert _tool_result_event_snapshot(event)["canonical_document_cards"] == [card]
    assert normalize_tool_events([event])[0].get("canonical_document_cards") == [card]
