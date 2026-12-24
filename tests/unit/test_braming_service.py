from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import braming_service


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Pool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _AcquireCtx(self._conn)


def _session_row(session_id: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "id": session_id,
        "title": "신사업 아이디어",
        "topic": "AADS 브레인스토밍",
        "status": "active",
        "config": {},
        "summary": None,
        "total_cost": 0,
        "created_at": now,
        "updated_at": now,
    }


def _node_row(
    *,
    node_id: str,
    session_id: str,
    label: str = "핵심 아이디어",
    parent_id: str | None = None,
    ceo_opinion: str | None = None,
    ceo_opinion_updated_at: datetime | None = None,
    picked: bool = False,
    picked_at: datetime | None = None,
    picked_by: str | None = None,
) -> dict:
    return {
        "id": node_id,
        "session_id": session_id,
        "parent_id": parent_id,
        "node_type": "idea",
        "label": label,
        "content": "구체적 실행안",
        "agent_role": "strategist",
        "position_x": 120.0,
        "position_y": 240.0,
        "metadata": {"generated_from": "ideas"},
        "cost": 0.0123,
        "created_at": datetime(2026, 4, 24, 1, 2, 3, tzinfo=timezone.utc),
        "ceo_opinion": ceo_opinion,
        "ceo_opinion_updated_at": ceo_opinion_updated_at,
        "picked": picked,
        "picked_at": picked_at,
        "picked_by": picked_by,
    }


@pytest.mark.asyncio
async def test_get_session_graph_includes_interaction_fields():
    session_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())
    picked_at = datetime(2026, 4, 24, 2, 0, tzinfo=timezone.utc)

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=_session_row(session_id))
    conn.fetch = AsyncMock(side_effect=[
        [
            _node_row(
                node_id=node_id,
                session_id=session_id,
                ceo_opinion="CEO 코멘트",
                ceo_opinion_updated_at=picked_at,
                picked=True,
                picked_at=picked_at,
                picked_by="ceo-1",
            ),
        ],
        [{"node_id": node_id, "up_votes": 3, "down_votes": 1}],
        [{"node_id": node_id, "vote": "up"}],
    ])

    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        graph = await braming_service.get_session_graph(session_id, current_user_id="ceo-1")

    assert graph["session"]["id"] == session_id
    node_data = graph["nodes"][0]["data"]
    assert node_data["ceoOpinion"] == "CEO 코멘트"
    assert node_data["voteSummary"] == {"up": 3, "down": 1, "total": 4, "score": 2}
    assert node_data["myVote"] == "up"
    assert node_data["picked"] is True
    assert node_data["pickedBy"] == "ceo-1"


@pytest.mark.asyncio
async def test_save_node_ceo_opinion_returns_updated_detail():
    session_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())
    updated_at = datetime(2026, 4, 24, 3, 0, tzinfo=timezone.utc)

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_AcquireCtx(conn))
    conn.fetchrow = AsyncMock(side_effect=[
        _session_row(session_id),
        _node_row(node_id=node_id, session_id=session_id),
        _node_row(
            node_id=node_id,
            session_id=session_id,
            ceo_opinion="우선 검증 필요",
            ceo_opinion_updated_at=updated_at,
        ),
    ])
    conn.fetch = AsyncMock(side_effect=[[], []])
    conn.execute = AsyncMock(return_value="UPDATE 1")

    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        result = await braming_service.save_node_ceo_opinion(
            session_id,
            node_id,
            "  우선 검증 필요  ",
            current_user_id="ceo-1",
        )

    assert result["ceoOpinion"] == "우선 검증 필요"
    assert result["ceoOpinionUpdatedAt"] == updated_at.isoformat()
    first_update_query = conn.execute.await_args_list[0].args[0]
    assert "SET ceo_opinion = $3" in first_update_query
    assert conn.execute.await_args_list[0].args[3] == "우선 검증 필요"


@pytest.mark.asyncio
async def test_set_node_vote_same_vote_toggles_off():
    session_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_AcquireCtx(conn))
    conn.fetchrow = AsyncMock(side_effect=[
        _session_row(session_id),
        _node_row(node_id=node_id, session_id=session_id),
        {"vote": "up"},
        _node_row(node_id=node_id, session_id=session_id),
    ])
    conn.fetch = AsyncMock(side_effect=[[], []])
    conn.execute = AsyncMock(return_value="DELETE 1")

    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        result = await braming_service.set_node_vote(session_id, node_id, "ceo-1", "up")

    assert result["myVote"] is None
    assert result["voteSummary"] == {"up": 0, "down": 0, "total": 0, "score": 0}
    delete_query = conn.execute.await_args_list[0].args[0]
    assert "DELETE FROM braming_node_votes" in delete_query


@pytest.mark.asyncio
async def test_set_node_pick_marks_node_as_picked():
    session_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())
    picked_at = datetime(2026, 4, 24, 4, 0, tzinfo=timezone.utc)

    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_AcquireCtx(conn))
    conn.fetchrow = AsyncMock(side_effect=[
        _session_row(session_id),
        _node_row(node_id=node_id, session_id=session_id),
        _node_row(
            node_id=node_id,
            session_id=session_id,
            picked=True,
            picked_at=picked_at,
            picked_by="ceo-1",
        ),
    ])
    conn.fetch = AsyncMock(side_effect=[[], []])
    conn.execute = AsyncMock(return_value="UPDATE 1")

    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        result = await braming_service.set_node_pick(
            session_id,
            node_id,
            picked=True,
            current_user_id="ceo-1",
        )

    assert result["picked"] is True
    assert result["pickedBy"] == "ceo-1"
    update_query = conn.execute.await_args_list[0].args[0]
    assert "SET picked = TRUE" in update_query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node_type,label,content,stored_label,stored_content,expected_topic",
    [
        ("topic", "새 제목", "새 내용", "새 제목", "새 내용", "새 제목\n새 내용"),
        ("topic", "새 제목", None, "새 제목", "기존 내용", "새 제목\n기존 내용"),
        ("topic", None, "기존 제목의 상세 내용", "기존 제목", "기존 제목의 상세 내용", "기존 제목의 상세 내용"),
        ("topic", None, "", "기존 제목", "", "기존 제목"),
        ("topic", "가" * 501, None, "가" * 500, "", "가" * 500),
        ("idea", "새 제목", "새 내용", "새 제목", "새 내용", None),
    ],
)
async def test_update_node_content_syncs_only_topic(
    node_type, label, content, stored_label, stored_content, expected_topic
):
    session_id = str(uuid.uuid4())
    node_id = str(uuid.uuid4())
    original = _node_row(node_id=node_id, session_id=session_id, label="기존 제목")
    original.update(node_type=node_type, content="기존 내용")
    updated = dict(original, label=stored_label, content=stored_content)
    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_AcquireCtx(conn))
    conn.fetchrow = AsyncMock(side_effect=[_session_row(session_id), original, updated, updated])
    conn.fetch = AsyncMock(return_value=[])
    conn.execute = AsyncMock(return_value="UPDATE 1")

    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        result = await braming_service.update_node_content(session_id, node_id, label, content)

    assert result["label"] == stored_label
    assert result["content"] == stored_content
    assert conn.transaction.call_count == 1
    session_update = conn.execute.await_args_list[1].args
    assert "UPDATE braming_sessions" in session_update[0]
    if node_type == "topic":
        assert "SET title = $2, topic = $3, updated_at = NOW()" in session_update[0]
        assert session_update[1:] == (session_id, stored_label[:200], expected_topic)
    else:
        assert "SET updated_at = NOW()" in session_update[0]
        assert session_update[1:] == (session_id,)


@pytest.mark.asyncio
async def test_update_node_content_rejects_blank_label_without_update():
    conn = AsyncMock()
    with patch("app.services.braming_service.get_pool", return_value=_Pool(conn)):
        with pytest.raises(ValueError, match="제목은 비어 있을 수 없습니다\\."):
            await braming_service.update_node_content("session", "node", label=" \t\n")
    conn.execute.assert_not_awaited()


@pytest.fixture
def db(monkeypatch):
    conn = AsyncMock()
    conn.transaction = MagicMock(return_value=_AcquireCtx(conn))
    conn.fetch.return_value = []
    monkeypatch.setattr(braming_service, "get_pool", lambda: _Pool(conn))
    return conn


@pytest.fixture
def fake_models(monkeypatch):
    primary = AsyncMock()
    relay = AsyncMock()
    registry = AsyncMock(return_value=[])
    monkeypatch.setattr(braming_service, "call_llm_with_fallback", primary)
    monkeypatch.setattr(braming_service, "_call_configured_model", relay)
    monkeypatch.setattr(braming_service, "list_registered_models", registry)
    return primary, relay, registry


def _registered(model_id, provider="anthropic", **overrides):
    return {
        "model_id": model_id,
        "display_name": model_id,
        "provider": provider,
        "is_active": True,
        "is_selectable": True,
        "is_executable": True,
        **overrides,
    }


@pytest.mark.asyncio
async def test_create_manual_node_locks_session_and_saves_manual_metadata(db):
    parent = dict(_node_row(node_id="parent", session_id="session"), node_type="topic", parent_id=None)
    inserted = dict(_node_row(node_id="new", session_id="session", parent_id="parent", label="직접 작성"),
                    node_type="perspective", metadata={"generated_from": "manual"}, agent_role="ceo", cost=0)
    db.fetchrow.side_effect = [_session_row("session"), parent, inserted]

    result = await braming_service.create_manual_node("session", "parent", "perspective", " 직접 작성 ")

    assert result["label"] == "직접 작성"
    assert result["metadata"] == {"generated_from": "manual"}
    assert result["agentRole"] == "ceo"
    assert result["nodeType"] == "perspective"
    assert result["cost"] == 0
    assert "FOR UPDATE" in db.fetchrow.await_args_list[0].args[0]
    assert db.fetchrow.await_args_list[-1].args[9] == json.dumps({"generated_from": "manual"})
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type", ["idea", "counter"])
async def test_create_manual_node_rejects_invalid_combination(db, node_type):
    db.fetchrow.side_effect = [_session_row("session"), dict(_node_row(node_id="p", session_id="session"), node_type="topic")]
    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.create_manual_node("session", "p", node_type, "제목")
    assert error.value.status_code == 400
    assert db.fetchrow.await_count == 2
    assert all("INSERT INTO braming_nodes" not in call.args[0] for call in db.fetchrow.await_args_list)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_manual_node_rejects_blank_or_too_long_fields(db):
    for label, content in [("  ", ""), ("x" * 501, ""), ("제목", "x" * 10001)]:
        with pytest.raises(braming_service.BramingError) as error:
            await braming_service.create_manual_node("session", "p", "idea", label, content)
        assert error.value.status_code == 400
    db.fetchrow.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_manual_node_rejects_deleted_parent(db):
    db.fetchrow.side_effect = [_session_row("session"), None]
    with pytest.raises(ValueError, match="노드를 찾을 수 없습니다"):
        await braming_service.create_manual_node("session", "deleted", "perspective", "제목")


@pytest.mark.asyncio
async def test_braming_model_list_filters_registry(fake_models):
    _, _, registry = fake_models
    default = braming_service._DEFAULT_MODEL
    registry.return_value = [
        _registered(default),
        _registered("claude-haiku-5-5"),
        _registered("gpt-6.2-sol", "codex", category="coding"),
        _registered("claude-opus"),
        _registered("claude-sonnet"),
        _registered("claude-haiku"),
        _registered("claude-fable-latest"),
        _registered("claude-custom", metadata={"compatibility_alias": True}),
        _registered("claude-inactive", is_active=False),
        _registered("claude-unselectable", is_selectable=False),
        _registered("claude-unexecutable", is_executable=False),
        _registered("claude-opus-5-5", supports_vision=True, category="vision"),
        _registered("gpt-6-luna", "codex", supports_vision=True, category="vision"),
        _registered("claude-special", supports_vision=True),
        _registered("claude-visual", category="vision"),
        _registered("claude-visual-tools", capabilities='{"vision":true}'),
        _registered("claude-vision"),
        _registered("claude-image-only", category="image"),
        _registered("gpt-image-1", "codex"),
        _registered("gemini-3.8-flash-high", "antigravity"),
        _registered("deepseek-v4-pro", "litellm"),
    ]
    result = await braming_service.list_braming_models()
    assert result == {
        "default_model": default,
        "models": [
            {"value": default, "label": "Claude Haiku 4.5", "provider": "anthropic"},
            {"value": "claude-haiku-5-5", "label": "claude-haiku-5-5", "provider": "anthropic"},
            {"value": "codex:gpt-6.2-sol", "label": "gpt-6.2-sol", "provider": "codex"},
            {"value": "claude-opus-5-5", "label": "claude-opus-5-5", "provider": "anthropic"},
            {"value": "codex:gpt-6-luna", "label": "gpt-6-luna", "provider": "codex"},
            {"value": "claude-special", "label": "claude-special", "provider": "anthropic"},
            {"value": "claude-visual", "label": "claude-visual", "provider": "anthropic"},
            {"value": "claude-visual-tools", "label": "claude-visual-tools", "provider": "anthropic"},
        ],
    }
    registry.assert_awaited_once_with(active_only=True)


@pytest.mark.asyncio
async def test_create_session_persists_selected_model(db, fake_models):
    fake_models[2].return_value = [_registered("claude-haiku-5-5")]
    config = {"model": "claude-haiku-5-5", "keep": True}
    session = dict(_session_row("session"), config=json.dumps(config))
    root = dict(_node_row(node_id="root", session_id="session"), node_type="topic")
    db.fetchrow.side_effect = [session, root]

    result = await braming_service.create_braming_session("주제", config)

    assert result["session"]["config"] == config
    assert json.loads(db.fetchrow.await_args_list[0].args[3]) == config


@pytest.mark.asyncio
async def test_set_model_preserves_other_config_and_invalid_values_write_nothing(db, fake_models):
    fake_models[2].return_value = [_registered("gpt-6.2-sol", "codex")]
    session = dict(_session_row("session"), config='{"theme":"dark","model":"old"}')
    changed = dict(session, config='{"theme":"dark","model":"codex:gpt-6.2-sol"}')
    db.fetchrow.side_effect = [session, changed]
    result = await braming_service.set_session_model("session", "codex:gpt-6.2-sol")
    assert result["config"] == {"theme": "dark", "model": "codex:gpt-6.2-sol"}
    assert "FOR UPDATE" in db.fetchrow.await_args_list[0].args[0]
    assert json.loads(db.fetchrow.await_args_list[1].args[2]) == result["config"]

    db.reset_mock()
    for operation, args in (
        (braming_service.set_session_model, ("session", "gpt-6.2-sol")),
        (braming_service.create_braming_session, ("주제", {"model": "gpt-6.2-sol"})),
    ):
        with pytest.raises(braming_service.BramingError) as error:
            await operation(*args)
        assert error.value.status_code == 400
    db.fetchrow.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, "claude-haiku-5-5", "codex:gpt-6.2-sol"])
async def test_generate_ideas_routes_selected_model_and_uses_topic_path(db, fake_models, model, monkeypatch):
    primary, relay, registry = fake_models
    registry.return_value = [_registered("claude-haiku-5-5"), _registered("gpt-6.2-sol", "codex")]
    session = dict(_session_row("session"), config=json.dumps({"model": model}) if model else None)
    perspective = dict(
        _node_row(node_id="perspective", session_id="session", parent_id="root", label="대상"),
        node_type="perspective",
        content="내" * 501,
    )
    inserted = dict(
        _node_row(node_id="new", session_id="session", parent_id="perspective", label="새 상자"),
        metadata=json.dumps({"model": model or braming_service._DEFAULT_MODEL}),
    )
    db.fetchrow.side_effect = [session, perspective, session, perspective, inserted]
    db.fetch.side_effect = [[], [{"node_type": "topic", "label": "루트 제목", "content": "루트 본문"}], []]

    # At model invocation the initial read connection must have been released.
    pool = _Pool(db)
    acquired = False

    class TrackedAcquire(_AcquireCtx):
        async def __aenter__(self):
            nonlocal acquired
            assert not acquired
            acquired = True
            return await super().__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            nonlocal acquired
            acquired = False
            return await super().__aexit__(exc_type, exc, tb)

    monkeypatch.setattr(pool, "acquire", lambda: TrackedAcquire(db))
    monkeypatch.setattr(braming_service, "get_pool", lambda: pool)

    async def respond(**kwargs):
        assert not acquired
        assert session["topic"] in kwargs["prompt"]
        assert "루트 제목: 루트 본문" in kwargs["prompt"]
        assert "대상: " + "내" * 500 in kwargs["prompt"]
        assert "내" * 501 not in kwargs["prompt"]
        assert "주제의 뜻을 벗어나지 말 것" in kwargs["prompt"]
        return '결과: [{"label":"새 상자","content":"구체적 내용"}]'

    primary.side_effect = relay.side_effect = respond
    result = await braming_service.generate_ideas("session", "perspective")

    expected = model or braming_service._DEFAULT_MODEL
    assert result[0]["metadata"]["model"] == expected
    assert json.loads(db.fetchrow.await_args_list[-1].args[9])["model"] == expected
    assert "FOR UPDATE" in db.fetchrow.await_args_list[2].args[0]
    if model:
        assert relay.await_args.kwargs["model_candidate"] == model
        assert relay.await_args.kwargs["max_tokens"] == 1400
        primary.assert_not_awaited()
    else:
        assert primary.await_args.kwargs["model"] == expected
        assert primary.await_args.kwargs["max_tokens"] == 1400
        relay.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_saved_model_returns_503_without_model_call(db, fake_models):
    session = dict(_session_row("session"), config='{"model":"claude-retired"}')
    db.fetchrow.side_effect = [session, _node_row(node_id="node", session_id="session")]

    with pytest.raises(braming_service.BramingError, match="선택한 모델을 지금 쓸 수 없습니다") as error:
        await braming_service.expand_node("session", "node")

    assert error.value.status_code == 503
    fake_models[0].assert_not_awaited()
    fake_models[1].assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, "JSON 아님", "[]", '[{"label":"제목만"}]', "[1, null, {}]"])
async def test_failed_generation_does_not_persist(db, fake_models, response):
    fake_models[0].return_value = response
    db.fetchrow.side_effect = [_session_row("session"), _node_row(node_id="node", session_id="session")]

    with pytest.raises(braming_service.BramingError, match="AI 응답을 받지 못했습니다") as error:
        await braming_service.expand_node("session", "node")

    assert error.value.status_code == 502
    assert all("INSERT" not in call.args[0] for call in db.fetchrow.await_args_list)
    db.execute.assert_not_awaited()
    db.transaction.assert_not_called()


@pytest.mark.asyncio
async def test_model_timeout_maps_to_502(fake_models, monkeypatch):
    async def wait_for(call, *, timeout):
        call.close()
        assert timeout == 150
        raise TimeoutError

    monkeypatch.setattr(braming_service.asyncio, "wait_for", wait_for)
    with pytest.raises(braming_service.BramingError) as error:
        await braming_service._call_json_llm("prompt", "system", braming_service._DEFAULT_MODEL)
    assert error.value.status_code == 502


@pytest.mark.asyncio
async def test_existing_perspectives_and_ideas_are_reused(db, fake_models):
    session = _session_row("session")
    topic = dict(_node_row(node_id="root", session_id="session"), node_type="topic")
    perspective = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    idea = _node_row(node_id="idea", session_id="session", parent_id="view")
    db.fetchrow.side_effect = [session, topic, session, perspective]
    db.fetch.side_effect = [[perspective], [idea]]

    assert (await braming_service.generate_perspectives("session", ""))[0]["id"] == "view"
    assert (await braming_service.generate_ideas("session", "view"))[0]["id"] == "idea"
    assert all("metadata->>'deleted_at' IS NULL" in call.args[0] for call in db.fetch.await_args_list)
    fake_models[0].assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_marks_subtree_with_one_batch_and_ignores_already_deleted(db):
    db.fetchrow.side_effect = [_session_row("session"), _node_row(node_id="parent", session_id="session")]
    db.fetch.return_value = [{"id": "parent"}, {"id": "child"}, {"id": "grandchild"}]

    result = await braming_service.delete_node("session", "parent")

    assert result["deleted_ids"] == ["child", "grandchild", "parent"]
    assert str(uuid.UUID(result["batch"])) == result["batch"]
    query, sid, roots, batch = db.fetch.await_args.args
    assert "WITH RECURSIVE" in query
    assert "child.parent_id = subtree.id" in query
    assert "child.session_id = $1::uuid" in query
    assert "metadata->>'deleted_at' IS NULL" in query
    assert "jsonb_build_object('deleted_at', NOW(), 'deleted_batch', $3::text)" in query
    assert (sid, roots, batch) == ("session", ["parent"], result["batch"])
    db.transaction.assert_called_once()


@pytest.mark.asyncio
async def test_topic_cannot_be_deleted_or_regenerated(db, fake_models):
    topic = dict(_node_row(node_id="root", session_id="session"), node_type="topic")
    session = _session_row("session")
    db.fetchrow.side_effect = [session, topic, session, topic]
    with pytest.raises(braming_service.BramingError, match="주제 상자는 삭제할 수 없습니다") as error:
        await braming_service.delete_node("session", "root")
    assert error.value.status_code == 400
    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.regenerate_node("session", "root")
    assert error.value.status_code == 400
    db.fetch.assert_not_awaited()
    db.execute.assert_not_awaited()
    fake_models[0].assert_not_awaited()


@pytest.mark.asyncio
async def test_restore_only_batch_and_conflicts_when_parent_is_still_deleted(db):
    batch = str(uuid.uuid4())
    db.fetchrow.return_value = _session_row("session")
    db.fetchval.side_effect = [True, False]
    db.fetch.return_value = [{"id": "child"}, {"id": "parent"}]

    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.restore_batch("session", batch)
    assert error.value.status_code == 409
    db.fetch.assert_not_awaited()
    assert "parent.metadata->>'deleted_batch' IS DISTINCT FROM $2" in db.fetchval.await_args.args[0]

    assert await braming_service.restore_batch("session", batch) == ["child", "parent"]
    query, sid, restored_batch = db.fetch.await_args.args
    assert "metadata - 'deleted_at' - 'deleted_batch'" in query
    assert "metadata->>'deleted_batch' = $2" in query
    assert (sid, restored_batch) == ("session", batch)


@pytest.mark.asyncio
async def test_graph_and_detail_queries_exclude_deleted_nodes(db):
    session = _session_row("session")
    db.fetchrow.side_effect = [session, session, None]
    db.fetch.side_effect = [[dict(_node_row(node_id="live", session_id="session"), metadata=None)], []]

    graph = await braming_service.get_session_graph("session")
    assert [(node["id"], node["data"]["metadata"]) for node in graph["nodes"]] == [("live", {})]
    with pytest.raises(ValueError, match="노드를 찾을 수 없습니다"):
        await braming_service.get_node_detail("session", "deleted")
    assert "metadata->>'deleted_at' IS NULL" in db.fetch.await_args_list[0].args[0]
    assert "metadata->>'deleted_at' IS NULL" in db.fetchrow.await_args.args[0]


@pytest.mark.asyncio
async def test_regenerate_and_revert_keep_feedback_and_last_five_versions(db, fake_models):
    session = _session_row("session")
    old_history = [{"label": f"이력 {i}", "content": "이전"} for i in range(5)]
    original = dict(
        _node_row(node_id="node", session_id="session", picked=True, ceo_opinion="의견"),
        metadata=json.dumps({"kind": "legacy", "model": "old-model", "history": old_history}),
    )
    stored = dict(original)

    async def execute(query, *args):
        if "UPDATE braming_nodes" in query:
            assert "SET label = $3, content = $4, metadata = $5::jsonb" in query
            stored.update(label=args[2], content=args[3], metadata=args[4])

    db.execute.side_effect = execute
    db.fetchrow.side_effect = [session, original, session, original, stored, session, stored, stored]
    db.fetch.return_value = [{"node_id": "node", "up_votes": 2, "down_votes": 0}]
    fake_models[0].return_value = '{"label":"새 제목","content":"새 내용"}'

    generated = await braming_service.regenerate_node("session", "node", "예산을 포함해 주세요")
    assert "예산을 포함해 주세요" in fake_models[0].await_args.kwargs["prompt"]
    assert session["topic"] in fake_models[0].await_args.kwargs["prompt"]
    assert (generated["label"], generated["content"]) == ("새 제목", "새 내용")
    assert generated["position"] == {"x": original["position_x"], "y": original["position_y"]}
    assert generated["picked"] and generated["ceoOpinion"] == "의견"
    assert generated["voteSummary"]["up"] == 2
    assert generated["metadata"]["kind"] == "legacy"
    history = generated["metadata"]["history"]
    assert len(history) == 5
    assert history[:4] == old_history[1:]
    assert history[-1]["label"] == original["label"]
    assert history[-1]["content"] == original["content"]
    assert history[-1]["model"] == "old-model"
    assert datetime.fromisoformat(history[-1]["saved_at"]).tzinfo is not None

    restored = await braming_service.revert_node("session", "node")
    assert (restored["label"], restored["content"]) == (original["label"], original["content"])
    assert restored["metadata"]["model"] == "old-model"
    assert restored["metadata"]["history"] == old_history[1:]


@pytest.mark.asyncio
async def test_revert_without_history_returns_400(db):
    db.fetchrow.side_effect = [
        _session_row("session"),
        dict(_node_row(node_id="node", session_id="session"), metadata=None),
    ]
    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.revert_node("session", "node")
    assert error.value.status_code == 400
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "node_type, child_type",
    [("topic", "perspective"), ("perspective", "idea"), ("idea", "expansion"),
     ("counter", "expansion"), ("expansion", "expansion")],
)
async def test_regenerate_children_replaces_only_matching_type_after_ai(db, fake_models, node_type, child_type):
    session = dict(_session_row("session"), topic="동기화된 세션 주제")
    target = dict(_node_row(node_id="parent", session_id="session"), node_type=node_type)
    old = dict(_node_row(node_id="old", session_id="session", parent_id="parent"), node_type=child_type)
    new = dict(old, id="new", label="새 자식")
    db.fetchrow.side_effect = [session, target, session, target, new]
    db.fetch.side_effect = [[old], [], [{"id": "old"}, {"id": "descendant"}]]

    async def respond(**kwargs):
        assert session["topic"] in kwargs["prompt"]
        assert "추가 검토" in kwargs["prompt"]
        db.transaction.assert_not_called()
        db.fetch.assert_not_awaited()
        return '[{"label":"새 자식","content":"새 본문"}]'

    fake_models[0].side_effect = respond
    result = await braming_service.regenerate_children("session", "parent", "추가 검토")

    assert result["items"][0]["id"] == "new"
    assert result["replaced_batch"] == db.fetch.await_args_list[2].args[-1]
    assert db.fetch.await_args_list[0].args[1:] == ("session", child_type, "parent")
    assert db.fetch.await_args_list[2].args[2] == ["old"]
    insert = db.fetchrow.await_args_list[-1].args
    assert "INSERT INTO braming_nodes" in insert[0]
    assert insert[1:4] == ("session", "parent", child_type)
    db.transaction.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protected_roots,expected_deleted",
    [([{"root_id": "with_manual_grandchild"}], ["without_manual", "deleted_manual_only"]),
     ([], ["with_manual_grandchild", "without_manual", "deleted_manual_only"]),
     ([{"root_id": "with_manual_grandchild"}, {"root_id": "without_manual"},
       {"root_id": "deleted_manual_only"}], [])],
)
async def test_regenerate_children_preserves_branches_with_live_manual_descendants(
    db, fake_models, protected_roots, expected_deleted,
):
    session = _session_row("session")
    target = dict(_node_row(node_id="parent", session_id="session"), node_type="topic")
    children = [dict(_node_row(node_id=node_id, session_id="session", parent_id="parent"),
                     node_type="perspective")
                for node_id in ("with_manual_grandchild", "without_manual", "deleted_manual_only")]
    new = dict(children[0], id="new")
    db.fetchrow.side_effect = [session, target, session, target, new]
    db.fetch.side_effect = [children, protected_roots] + ([[{"id": node_id} for node_id in expected_deleted]] if expected_deleted else [])
    fake_models[0].return_value = '[{"label":"새 자식","content":"새 내용"}]'

    result = await braming_service.regenerate_children("session", "parent")

    query, session_arg, roots = db.fetch.await_args_list[1].args
    assert "WITH RECURSIVE subtree" in query
    assert "child.parent_id = subtree.id" in query
    assert "metadata->>'generated_from' = 'manual'" in query
    assert "metadata->>'deleted_at' IS NULL" in query
    assert session_arg == "session"
    assert roots == [child["id"] for child in children]
    if expected_deleted:
        assert db.fetch.await_args_list[2].args[2] == expected_deleted
        assert result["replaced_batch"] == db.fetch.await_args_list[2].args[-1]
    else:
        assert db.fetch.await_count == 2
        assert result["replaced_batch"] is None


@pytest.mark.asyncio
async def test_regenerate_children_failure_leaves_existing_nodes(db, fake_models):
    session = _session_row("session")
    db.fetchrow.side_effect = [session, _node_row(node_id="node", session_id="session")]
    fake_models[0].side_effect = RuntimeError("relay failed")

    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.regenerate_children("session", "node")

    assert error.value.status_code == 502
    db.transaction.assert_not_called()
    db.fetch.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "label", "content"])
async def test_regenerate_children_cannot_write_when_target_changes(db, fake_models, change):
    session = _session_row("session")
    target = _node_row(node_id="node", session_id="session")
    current = None if change == "deleted" else dict(target, **{change: "동시에 변경"})
    db.fetchrow.side_effect = [session, target, session, current]
    fake_models[0].return_value = '[{"label":"새 제목","content":"새 내용"}]'

    with pytest.raises(braming_service.BramingError, match="그 사이 상자가 수정되었습니다") as error:
        await braming_service.regenerate_children("session", "node")

    assert error.value.status_code == 409
    assert "FOR UPDATE" in db.fetchrow.await_args_list[2].args[0]
    db.fetch.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_counter_prompt_uses_selected_model_and_only_live_perspectives(db, fake_models):
    primary, relay, registry = fake_models
    model = "claude-sonnet-5-6"
    registry.return_value = [_registered(model)]
    session = dict(_session_row("session"), config={"model": model})
    target = _node_row(node_id="idea", session_id="session", parent_id="view")
    counter = dict(target, id="counter", node_type="counter")
    db.fetchrow.side_effect = [session, target, session, target, counter]
    db.fetch.side_effect = [
        [{"node_type": "perspective", "label": "상위 관점", "content": "상위 맥락"}],
        [{"label": "다른 관점", "content": "참고 정보"}],
    ]
    relay.return_value = '{"label":"반박","content":"비교할 반례"}'

    await braming_service.generate_counter("session", "idea")

    assert relay.await_args.kwargs["model_candidate"] == model
    prompt = relay.await_args.kwargs["prompt"]
    assert all(text in prompt for text in (session["topic"], "상위 관점: 상위 맥락", "다른 관점: 참고 정보"))
    assert "metadata->>'deleted_at' IS NULL" in db.fetch.await_args.args[0]
    assert json.loads(db.fetchrow.await_args.args[9])["model"] == model
    primary.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response,expected_status", [('{"label":"종합","summary":"요약"}', None), ("{}", 502)])
async def test_synthesis_uses_selected_model_and_active_graph(db, fake_models, response, expected_status):
    _, relay, registry = fake_models
    registry.return_value = [_registered("gpt-6.2-sol", "codex")]
    session = dict(_session_row("session"), config={"model": "codex:gpt-6.2-sol"})
    topic = dict(_node_row(node_id="root", session_id="session", label="루트"), node_type="topic")
    idea = _node_row(node_id="idea", session_id="session", parent_id="root", label="활성 아이디어")
    synthesis = dict(idea, id="synthesis", node_type="synthesis", label="종합")
    db.fetchrow.side_effect = [session, topic, session, topic, synthesis]
    db.fetch.return_value = [topic, idea]
    relay.return_value = response

    if expected_status:
        with pytest.raises(braming_service.BramingError) as error:
            await braming_service.synthesize_session("session")
        assert error.value.status_code == expected_status
        assert db.fetchrow.await_count == 2
        db.execute.assert_not_awaited()
        db.transaction.assert_not_called()
    else:
        result = await braming_service.synthesize_session("session")
        assert result["summary"] == "요약"
        assert json.loads(db.fetchrow.await_args.args[9])["model"] == "codex:gpt-6.2-sol"

    assert relay.await_args.kwargs["model_candidate"] == "codex:gpt-6.2-sol"
    assert relay.await_args.kwargs["max_tokens"] == 6000
    assert "summary 와 content 는 반드시 문자열" in relay.await_args.kwargs["prompt"]
    assert "활성 아이디어" in relay.await_args.kwargs["prompt"]
    assert "metadata->>'deleted_at' IS NULL" in db.fetch.await_args.args[0]


@pytest.mark.asyncio
async def test_synthesis_formats_structured_output_and_truncates_content(db, fake_models):
    session = _session_row("session")
    root = dict(_node_row(node_id="root", session_id="session"), node_type="topic")
    synthesis = dict(root, id="synthesis", node_type="synthesis")
    db.fetchrow.side_effect = [session, root, session, root, synthesis]
    db.fetch.return_value = [root]
    fake_models[0].return_value = json.dumps({
        "label": "종합", "summary": {"요약": ["첫째", "둘째"]},
        "content": {"전략": ["실행", {"세부": "가" * 5000}]},
    }, ensure_ascii=False)

    result = await braming_service.synthesize_session("session")

    inserted = db.fetchrow.await_args.args
    assert result["summary"] == "요약\n- 첫째\n- 둘째"
    assert inserted[5].startswith("전략\n- 실행\n- 세부\n")
    assert len(inserted[5]) == 5000 and inserted[5].endswith("(이하 생략)")
    assert fake_models[0].await_args.kwargs["max_tokens"] == 6000


@pytest.mark.asyncio
@pytest.mark.parametrize("node_type, tokens", [("synthesis", 6000), ("idea", 1400)])
async def test_regenerate_node_uses_type_specific_limit(db, fake_models, node_type, tokens):
    session = _session_row("session")
    node = dict(_node_row(node_id="node", session_id="session"), node_type=node_type)
    db.fetchrow.side_effect = [session, node, session, node, node]
    fake_models[0].return_value = json.dumps({"label": "새 제목", "content": {"계획": ["실행"]} if node_type == "synthesis" else "본문"}, ensure_ascii=False)

    await braming_service.regenerate_node("session", "node")

    assert fake_models[0].await_args.kwargs["max_tokens"] == tokens
    saved = db.execute.await_args_list[0].args
    assert saved[4] == ("계획\n- 실행" if node_type == "synthesis" else "본문")
    if node_type == "synthesis":
        assert "summary 와 content 는 반드시 문자열" in fake_models[0].await_args.kwargs["prompt"]


@pytest.mark.asyncio
async def test_regenerate_children_without_matching_children_returns_null_batch(db, fake_models):
    session = _session_row("session")
    target = _node_row(node_id="parent", session_id="session")
    new = dict(target, id="new", parent_id="parent", node_type="expansion")
    db.fetchrow.side_effect = [session, target, session, target, new]
    fake_models[0].return_value = '[{"label":"새 자식","content":"새 내용"}]'

    result = await braming_service.regenerate_children("session", "parent")

    assert result["replaced_batch"] is None
    assert result["items"][0]["id"] == "new"
    db.fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_archive_round_trip_preserves_completed_status_and_config(db):
    config = {"model": "claude-haiku", "layout": {"zoom": 2}}
    completed = dict(_session_row("session"), status="completed", config=config, summary="종합 요약")
    archived = dict(completed, status="archived", config={**config, "archived_from": "completed"})
    db.fetchrow.side_effect = [completed, archived, archived, archived, completed, completed]

    assert (await braming_service.archive_session("session"))["config"] == archived["config"]
    assert (await braming_service.archive_session("session"))["status"] == "archived"
    restored = await braming_service.unarchive_session("session")
    assert restored["status"] == "completed"
    assert restored["config"] == config
    assert restored["summary"] == "종합 요약"
    assert await braming_service.unarchive_session("session") == restored

    lock_calls = [call.args for call in db.fetchrow.await_args_list if "FOR UPDATE" in call.args[0]]
    updates = [call.args for call in db.fetchrow.await_args_list if "UPDATE braming_sessions" in call.args[0]]
    assert len(lock_calls) == db.transaction.call_count == 4
    assert [(call[2], json.loads(call[3])) for call in updates] == [
        ("archived", archived["config"]), ("completed", config),
    ]
    db.execute.assert_not_awaited()
    db.fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [None, "archived", ["completed"], "active"])
async def test_unarchive_falls_back_to_active_and_clears_archived_from(db, previous):
    config = {"model": "claude-haiku"}
    archived_config = {**config, "archived_from": previous} if previous is not None else config
    active = dict(_session_row("session"), config=config)
    db.fetchrow.side_effect = [dict(active, status="archived", config=archived_config), active]

    assert (await braming_service.unarchive_session("session"))["status"] == "active"
    assert db.fetchrow.await_args.args[2:] == ("active", json.dumps(config))


@pytest.mark.asyncio
async def test_list_sessions_filters_archived_and_literal_title_before_limit(db):
    active = _session_row("session")
    archived = dict(_session_row("archived"), status="archived")
    db.fetch.side_effect = [[active], [active, archived]]

    assert [row["id"] for row in await braming_service.list_sessions()] == ["session"]
    rows = await braming_service.list_sessions(limit=3, include_archived=True, query="급여%")
    assert [row["id"] for row in rows] == ["session", "archived"]
    for call, params in zip(db.fetch.await_args_list, [(20, False, ""), (3, True, "급여%")]):
        sql, *args = call.args
        assert "WHERE ($2::boolean OR status IS DISTINCT FROM 'archived')" in sql.split("LIMIT")[0]
        assert "strpos(lower(title), lower($3)) > 0" in sql.split("LIMIT")[0]
        assert tuple(args) == params


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,args,locks", [
    ("set_session_model", ("claude-haiku-4-5-20251001",), True),
    ("create_manual_node", (None, None, "관점"), True),
    ("update_node_content", ("node", "수정"), True),
    ("save_node_ceo_opinion", ("node", "의견"), True),
    ("set_node_vote", ("node", "user", "up"), True),
    ("set_node_pick", ("node",), True),
    ("delete_node", ("node",), True),
    ("restore_batch", (str(uuid.UUID(int=1)),), True),
    ("revert_node", ("node",), True),
    ("generate_perspectives", ("주제",), False),
    ("generate_ideas", ("node",), False),
    ("expand_node", ("node",), False),
    ("generate_counter", ("node",), False),
    ("regenerate_node", ("node",), False),
    ("regenerate_children", ("node",), False),
    ("synthesize_session", (), False),
])
async def test_archived_sessions_reject_writes_before_reading_nodes_or_calling_model(db, monkeypatch, operation, args, locks):
    db.fetchrow.return_value = dict(_session_row("session"), status="archived")
    model = AsyncMock()
    monkeypatch.setattr(braming_service, "_call_json_llm", model)
    kwargs = {"picked": True} if operation == "set_node_pick" else {}

    with pytest.raises(braming_service.BramingError, match="되살린 뒤") as error:
        await getattr(braming_service, operation)("session", *args, **kwargs)

    assert error.value.status_code == 409
    assert db.fetchrow.await_count == 1
    assert ("FOR UPDATE" in db.fetchrow.await_args.args[0]) is locks
    model.assert_not_awaited()
    db.execute.assert_not_awaited()
    db.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_synthesis_cannot_write_when_archived_during_generation(db, monkeypatch):
    active = _session_row("session")
    archived = dict(active, status="archived", config={"archived_from": "active"})
    root = _node_row(node_id="root", session_id="session")
    db.fetchrow.side_effect = [active, root, active, archived, archived]
    db.fetch.return_value = [root]

    async def archive_during_generation(*args, **kwargs):
        await braming_service.archive_session("session")
        return {"label": "종합", "content": "종합 본문"}

    monkeypatch.setattr(braming_service, "_call_json_llm", archive_during_generation)
    with pytest.raises(braming_service.BramingError, match="되살린 뒤") as error:
        await braming_service.synthesize_session("session")

    assert error.value.status_code == 409
    assert db.fetchrow.await_count == 5
    assert "FOR UPDATE" in db.fetchrow.await_args.args[0]
    assert "INSERT INTO" not in "".join(call.args[0] for call in db.fetchrow.await_args_list)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("original_content,new_content,expected_topic", [
    ("기존 제목", "새 이름", "새 이름"),
    ("별도로 작성한 주제문", "별도로 작성한 주제문", "새 이름\n별도로 작성한 주제문"),
])
async def test_rename_topic_compares_root_content_and_title_under_lock(db, original_content, new_content, expected_topic):
    session = dict(_session_row("session"), title="기존 제목")
    root = dict(_node_row(node_id="root", session_id="session"), node_type="topic", content=original_content)
    updated = dict(root, label="새 이름", content=new_content)
    db.fetchrow.side_effect = [session, root, updated, updated]

    result = await braming_service.update_node_content("session", None, label="새 이름")

    assert result["content"] == new_content
    assert "FOR UPDATE" in db.fetchrow.await_args_list[0].args[0]
    _, *node_args = db.execute.await_args_list[0].args
    expected_args = ["session", "root", "새 이름"]
    if original_content == session["title"]:
        expected_args.append("새 이름")
    assert node_args == expected_args
    assert db.execute.await_args_list[1].args[1:] == ("session", "새 이름", expected_topic)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_id,parent_type,child_type", [
    (None, "topic", "perspective"), ("parent", "perspective", "idea"),
    ("parent", "idea", "expansion"), ("parent", "synthesis", "expansion"),
])
async def test_manual_box_uses_topic_root_and_default_child_type(db, parent_id, parent_type, child_type):
    parent = dict(_node_row(node_id="parent", session_id="session"), node_type=parent_type)
    child = dict(_node_row(node_id="child", session_id="session", parent_id="parent"), node_type=child_type)
    db.fetchrow.side_effect = [_session_row("session"), parent, child]

    result = await braming_service.create_manual_node("session", parent_id, None, "새 상자")

    assert "FOR UPDATE" in db.fetchrow.await_args_list[0].args[0]
    query, *params = db.fetchrow.await_args_list[1].args
    if parent_id is None:
        assert "node_type = 'topic'" in query
        assert params == ["session"]
    else:
        assert params == ["session", parent_id]
    assert db.fetchrow.await_args.args[2:4] == ("parent", child_type)
    assert (result["parentId"], result["nodeType"]) == ("parent", child_type)


@pytest.mark.asyncio
async def test_box_edit_checks_topic_membership_before_writing(db):
    db.fetchrow.side_effect = [_session_row("session"), None]

    with pytest.raises(ValueError, match="노드를 찾을 수 없습니다"):
        await braming_service.update_node_content("session", "foreign-node", label="변경")

    sql, *args = db.fetchrow.await_args.args
    assert "WHERE session_id = $1::uuid AND id = $2::uuid" in sql
    assert args == ["session", "foreign-node"]
    db.execute.assert_not_awaited()
    db.fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_additional_ideas_normalizes_titles_caps_count_and_matches_saved_labels(db, fake_models):
    perspective = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    manual = dict(_node_row(node_id="m", session_id="session", parent_id="view", label="기존  수동"), metadata={"generated_from": "manual"})
    ai = dict(_node_row(node_id="a0", session_id="session", parent_id="view", label="기존 AI"), metadata={"generated_from": "ideas"})
    concurrent = _node_row(node_id="racing", session_id="session", parent_id="view", label="동시 추가")
    inserted_rows = [dict(_node_row(node_id=f"n{i}", session_id="session", parent_id="view", label=label)) for i, label in enumerate(["A", "B"])]
    db.fetchrow.side_effect = [_session_row("session"), perspective, _session_row("session"), perspective, *inserted_rows]
    db.fetch.side_effect = [[manual, ai], [{"node_type": "topic", "label": "주제", "content": "본문"}], [manual, ai, concurrent]]
    fake_models[0].return_value = json.dumps([
        {"label": "기존\t수동", "content": "dup"},
        {"label": "기존 ai", "content": "dup"},
        {"label": "동시  추가", "content": "race"},
        {"label": "A", "content": "first"},
        {"label": "a  ", "content": "candidate duplicate"},
        {"label": "B", "content": "second"},
        {"label": "초과", "content": "extra"},
    ], ensure_ascii=False)

    result = await braming_service.generate_ideas("session", "view", additional=True, count=2)

    assert [row["label"] for row in result] == ["A", "B"]
    inserts = [call for call in db.fetchrow.await_args_list if "INSERT INTO braming_nodes" in call.args[0]]
    assert [call.args[4] for call in inserts] == [row["label"] for row in result] == ["A", "B"]
    assert "기존  수동" in fake_models[0].await_args.kwargs["prompt"]
    assert "기존 AI" in fake_models[0].await_args.kwargs["prompt"]
    assert fake_models[0].await_args.kwargs["max_tokens"] == 3500


@pytest.mark.asyncio
async def test_additional_ideas_rejects_candidates_that_became_duplicates_under_lock(db, fake_models):
    perspective = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    concurrent = _node_row(node_id="racing", session_id="session", parent_id="view", label="동시 추가")
    also_concurrent = _node_row(node_id="racing2", session_id="session", parent_id="view", label="새")
    db.fetchrow.side_effect = [_session_row("session"), perspective, _session_row("session"), perspective]
    db.fetch.side_effect = [[], [{"node_type": "topic", "label": "주제", "content": "본문"}], [concurrent, also_concurrent]]
    fake_models[0].return_value = json.dumps([
        {"label": "동시  추가", "content": "race"}, {"label": "새", "content": "new"},
    ], ensure_ascii=False)

    with pytest.raises(braming_service.BramingError, match="새로운 아이디어를 만들지 못했습니다") as error:
        await braming_service.generate_ideas("session", "view", additional=True, count=2)

    assert error.value.status_code == 502
    assert not any("INSERT INTO braming_nodes" in call.args[0] for call in db.fetchrow.await_args_list)


@pytest.mark.asyncio
async def test_additional_ideas_saves_remaining_candidate_under_lock(db, fake_models):
    perspective = dict(_node_row(node_id="view", session_id="session"), node_type="perspective")
    concurrent = _node_row(node_id="racing", session_id="session", parent_id="view", label="동시 추가")
    saved = _node_row(node_id="saved", session_id="session", parent_id="view", label="새")
    db.fetchrow.side_effect = [_session_row("session"), perspective, _session_row("session"), perspective, saved]
    db.fetch.side_effect = [[], [concurrent]]
    fake_models[0].return_value = json.dumps([
        {"label": "동시  추가", "content": "race"}, {"label": "새", "content": "new"},
    ], ensure_ascii=False)

    result = await braming_service.generate_ideas("session", "view", additional=True, count=2)

    assert [row["label"] for row in result] == ["새"]
    inserts = [call for call in db.fetchrow.await_args_list if "INSERT INTO braming_nodes" in call.args[0]]
    assert [call.args[4] for call in inserts] == [row["label"] for row in result] == ["새"]


@pytest.mark.asyncio
async def test_additional_ideas_all_duplicate_candidates_do_not_insert(db, fake_models):
    perspective = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    manual = dict(_node_row(node_id="m", session_id="session", parent_id="view", label="기존  수동"), metadata={"generated_from": "manual"})
    db.fetchrow.side_effect = [_session_row("session"), perspective]
    db.fetch.side_effect = [[manual], [{"node_type": "topic", "label": "주제", "content": "본문"}]]
    fake_models[0].return_value = json.dumps([{"label": "기존\t수동", "content": "dup"}], ensure_ascii=False)

    with pytest.raises(braming_service.BramingError, match="새로운 아이디어를 만들지 못했습니다") as error:
        await braming_service.generate_ideas("session", "view", additional=True)

    assert error.value.status_code == 502
    assert not any("INSERT INTO braming_nodes" in call.args[0] for call in db.fetchrow.await_args_list)


@pytest.mark.asyncio
async def test_additional_ideas_ai_failure_preserves_existing_ideas(db, fake_models):
    perspective = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    existing = _node_row(node_id="manual", session_id="session", parent_id="view", label="직접 작성")
    db.fetchrow.side_effect = [_session_row("session"), perspective]
    db.fetch.side_effect = [[existing], [{"node_type": "topic", "label": "주제", "content": "본문"}]]
    fake_models[0].return_value = "JSON 아님"

    with pytest.raises(braming_service.BramingError) as error:
        await braming_service.generate_ideas("session", "view", additional=True)

    assert error.value.status_code == 502
    assert not any("INSERT INTO braming_nodes" in call.args[0] for call in db.fetchrow.await_args_list)


@pytest.mark.asyncio
async def test_additional_perspectives_preserves_existing_children_and_saves_unique_roles(db, fake_models):
    root = dict(_node_row(node_id="root", session_id="session"), node_type="topic")
    old = dict(_node_row(node_id="old", session_id="session", parent_id="root", label="기존 관점"), node_type="perspective")
    concurrent = dict(old, id="concurrent", label="동시 추가", metadata={"generated_from": "manual"})
    inserted = [
        dict(_node_row(node_id=f"new{i}", session_id="session", parent_id="root", label=label), agent_role=role)
        for i, (label, role) in enumerate([("새 관점 A", "analyst"), ("새 관점 B", "planner")])
    ]
    db.fetchrow.side_effect = [_session_row("session"), root, _session_row("session"), root, *inserted]
    db.fetch.side_effect = [[old], [old, concurrent]]
    fake_models[0].return_value = json.dumps([
        {"label": "기존\t관점", "content": "duplicate", "agent_role": "bad"},
        {"label": "동시  추가", "content": "race", "agent_role": "bad"},
        {"label": "새 관점 A", "content": "A 설명", "agent_role": "analyst"},
        {"label": "새  관점 a", "content": "duplicate response", "agent_role": "bad"},
        {"label": "새 관점 B", "content": "B 설명", "agent_role": "planner"},
        {"label": "초과", "content": "extra", "agent_role": "extra"},
    ], ensure_ascii=False)

    result = await braming_service.generate_perspectives("session", "", additional=True, count=2)

    assert [row["label"] for row in result] == ["새 관점 A", "새 관점 B"]
    assert [row["agent_role"] for row in result] == ["analyst", "planner"]
    inserts = [call for call in db.fetchrow.await_args_list if "INSERT INTO braming_nodes" in call.args[0]]
    assert [call.args[4] for call in inserts] == ["새 관점 A", "새 관점 B"]
    assert [call.args[6] for call in inserts] == ["analyst", "planner"]
    assert all(call.args[1:4] == ("session", "root", "perspective") for call in inserts)
    assert db.fetch.await_count == 2
    assert all(call.args[1:] == ("session", "perspective", None) for call in db.fetch.await_args_list)
    sql = [call.args[0] for call in db.mock_calls if call[0] in ("fetch", "fetchrow", "execute")]
    lock = next(i for i, query in enumerate(sql) if "FOR UPDATE" in query)
    latest = max(i for i, query in enumerate(sql) if "node_type = $2" in query)
    first_insert = next(i for i, query in enumerate(sql) if "INSERT INTO braming_nodes" in query)
    assert lock < latest < first_insert
    assert all("DELETE" not in query and "UPDATE braming_nodes" not in query for query in sql)
    prompt = fake_models[0].await_args.kwargs["prompt"]
    assert "기존 관점" in prompt
    assert "정확히 2개" in prompt
    assert "3~5개" not in prompt


@pytest.mark.asyncio
async def test_additional_perspectives_all_duplicate_candidates_do_not_insert(db, fake_models):
    old = dict(_node_row(node_id="old", session_id="session", parent_id="root", label="기존 관점"), node_type="perspective")
    db.fetchrow.side_effect = [_session_row("session"), _node_row(node_id="root", session_id="session")]
    db.fetch.side_effect = [[old]]
    fake_models[0].return_value = json.dumps([
        {"label": "기존\t관점", "content": "duplicate", "agent_role": "analyst"},
    ], ensure_ascii=False)

    with pytest.raises(braming_service.BramingError, match="새로운 관점을 만들지 못했습니다") as error:
        await braming_service.generate_perspectives("session", "", additional=True)

    assert db.fetch.await_count == 1
    assert error.value.status_code == 502
    assert not any("INSERT INTO braming_nodes" in call.args[0] for call in db.fetchrow.await_args_list)


@pytest.mark.asyncio
async def test_generate_perspectives_reuses_existing_when_not_additional_even_with_count_and_instruction(db, fake_models):
    existing = dict(_node_row(node_id="view", session_id="session", parent_id="root"), node_type="perspective")
    db.fetchrow.side_effect = [_session_row("session"), _node_row(node_id="root", session_id="session")]
    db.fetch.side_effect = [[existing]]

    result = await braming_service.generate_perspectives("session", "", count=4, instruction="무시")

    assert result[0]["id"] == "view"
    fake_models[0].assert_not_awaited()
