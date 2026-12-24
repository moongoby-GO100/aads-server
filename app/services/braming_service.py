"""브레인스토밍 시각화 시스템 서비스."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any, Optional
from uuid import UUID, uuid4

from app.core.anthropic_client import call_llm_with_fallback
from app.core.db_pool import get_pool
from app.services.directive_draft_service import _call_configured_model
from app.services.model_registry import _is_text_model_candidate, list_registered_models

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "claude-haiku-4-5-20251001"
_MODEL_ALIASES = {"claude-opus", "claude-sonnet", "claude-haiku"}
_GENERATION_TIMEOUT = 150
_AI_FAILED = "AI 응답을 받지 못했습니다. 다시 시도하거나 다른 모델을 골라 주세요."
_MODEL_UNAVAILABLE = "선택한 모델을 지금 쓸 수 없습니다. 다른 모델을 골라 주세요."
_NODE_CHANGED = "그 사이 상자가 수정되었습니다. 다시 시도해 주세요."
_SESSION_ARCHIVED = "보관된 주제입니다. 주제를 되살린 뒤 수정해 주세요."
_ROOT_X = 400.0
_ROOT_Y = 50.0
_LEVEL_GAP_Y = 150.0
_MIN_HORIZONTAL_GAP = 260.0
_NODE_SELECT_FIELDS = """
id, session_id, parent_id, node_type, label, content, agent_role,
position_x, position_y, metadata, cost, created_at,
ceo_opinion, ceo_opinion_updated_at, picked, picked_at, picked_by
"""
_SESSION_SELECT_FIELDS = "id, title, topic, status, config, summary, total_cost, created_at, updated_at"
_ACTIVE_NODE = "metadata->>'deleted_at' IS NULL"


class BramingError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code


class BramingNotFound(ValueError):
    """요청한 세션 또는 상자가 없습니다."""


def _normalize_json_text(text: str) -> str:
    candidate = (text or "").strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        candidate = "\n".join(lines).strip()
    return candidate


def _extract_json_object(text: str, default: Any) -> Any:
    candidate = _normalize_json_text(text)
    if not candidate:
        return default
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        starts = [pos for pos in (candidate.find("{"), candidate.find("[")) if pos >= 0]
        if starts:
            try:
                value, _ = json.JSONDecoder().raw_decode(candidate, min(starts))
                return value
            except json.JSONDecodeError:
                pass
        return default


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return dict(value) if isinstance(value, dict) else {}


def _isoformat(value: Any) -> Optional[str]:
    return value.isoformat() if value else None


def _empty_vote_summary() -> dict[str, int]:
    return {"up": 0, "down": 0, "total": 0, "score": 0}


def _to_vote_summary(row: Any) -> dict[str, int]:
    item = dict(row)
    up_votes = int(item.get("up_votes") or 0)
    down_votes = int(item.get("down_votes") or 0)
    return {
        "up": up_votes,
        "down": down_votes,
        "total": up_votes + down_votes,
        "score": up_votes - down_votes,
    }


def _to_plain_dict(
    row: Any,
    *,
    vote_summaries: Optional[dict[str, dict[str, int]]] = None,
    my_votes: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    item = dict(row)
    node_id = str(item["id"])
    return {
        "id": node_id,
        "session_id": str(item["session_id"]) if item.get("session_id") else None,
        "parent_id": str(item["parent_id"]) if item.get("parent_id") else None,
        "node_type": item.get("node_type"),
        "label": item.get("label"),
        "content": item.get("content"),
        "agent_role": item.get("agent_role"),
        "position_x": float(item.get("position_x") or 0),
        "position_y": float(item.get("position_y") or 0),
        "metadata": _json_mapping(item.get("metadata")),
        "cost": float(item.get("cost") or 0),
        "created_at": _isoformat(item.get("created_at")),
        "ceo_opinion": item.get("ceo_opinion"),
        "ceo_opinion_updated_at": _isoformat(item.get("ceo_opinion_updated_at")),
        "vote_summary": (vote_summaries or {}).get(node_id, _empty_vote_summary()),
        "my_vote": (my_votes or {}).get(node_id),
        "picked": bool(item.get("picked")),
        "picked_at": _isoformat(item.get("picked_at")),
        "picked_by": item.get("picked_by"),
    }


def _to_public_node(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "sessionId": node.get("session_id"),
        "parentId": node.get("parent_id"),
        "nodeType": node.get("node_type"),
        "label": node.get("label"),
        "content": node.get("content"),
        "agentRole": node.get("agent_role"),
        "position": {
            "x": float(node.get("position_x") or 0),
            "y": float(node.get("position_y") or 0),
        },
        "metadata": node.get("metadata") or {},
        "cost": float(node.get("cost") or 0),
        "createdAt": node.get("created_at"),
        "ceoOpinion": node.get("ceo_opinion"),
        "ceoOpinionUpdatedAt": node.get("ceo_opinion_updated_at"),
        "voteSummary": node.get("vote_summary") or _empty_vote_summary(),
        "myVote": node.get("my_vote"),
        "picked": bool(node.get("picked")),
        "pickedAt": node.get("picked_at"),
        "pickedBy": node.get("picked_by"),
    }


def _to_session_dict(row: Any) -> dict[str, Any]:
    item = dict(row)
    return {
        "id": str(item["id"]),
        "title": item["title"],
        "topic": item["topic"],
        "status": item["status"],
        "config": _json_mapping(item.get("config")),
        "summary": item.get("summary"),
        "total_cost": float(item.get("total_cost") or 0),
        "created_at": item.get("created_at").isoformat() if item.get("created_at") else None,
        "updated_at": item.get("updated_at").isoformat() if item.get("updated_at") else None,
    }


async def _load_vote_maps(
    conn,
    session_id: str,
    current_user_id: Optional[str] = None,
) -> tuple[dict[str, dict[str, int]], dict[str, str]]:
    summary_rows = await conn.fetch(
        """
        SELECT node_id::text AS node_id,
               COUNT(*) FILTER (WHERE vote = 'up')::int AS up_votes,
               COUNT(*) FILTER (WHERE vote = 'down')::int AS down_votes
        FROM braming_node_votes
        WHERE session_id = $1::uuid
          AND node_id IN (
              SELECT id FROM braming_nodes WHERE session_id = $1::uuid
                AND metadata->>'deleted_at' IS NULL
          )
        GROUP BY node_id
        """,
        session_id,
    )
    vote_summaries = {
        str(row["node_id"]): _to_vote_summary(row)
        for row in summary_rows
    }

    my_votes: dict[str, str] = {}
    if current_user_id:
        my_vote_rows = await conn.fetch(
            """
            SELECT node_id::text AS node_id, vote
            FROM braming_node_votes
            WHERE session_id = $1::uuid AND user_id = $2
              AND node_id IN (
                  SELECT id FROM braming_nodes WHERE session_id = $1::uuid
                    AND metadata->>'deleted_at' IS NULL
              )
            """,
            session_id,
            current_user_id,
        )
        my_votes = {
            str(row["node_id"]): str(row["vote"])
            for row in my_vote_rows
        }
    return vote_summaries, my_votes


async def _build_node_detail(
    conn,
    session_id: str,
    node_id: str,
    *,
    current_user_id: Optional[str] = None,
) -> dict[str, Any]:
    row = await _fetch_node(conn, session_id, node_id)
    vote_summaries, my_votes = await _load_vote_maps(conn, session_id, current_user_id)
    return _to_plain_dict(row, vote_summaries=vote_summaries, my_votes=my_votes)


async def _fetch_session(conn, session_id: str, *, for_update: bool = False):
    lock = "FOR UPDATE" if for_update else ""
    row = await conn.fetchrow(
        f"""
        SELECT {_SESSION_SELECT_FIELDS}
        FROM braming_sessions
        WHERE id = $1::uuid
        {lock}
        """,
        session_id,
    )
    if not row:
        raise BramingNotFound(f"브레인스토밍 세션을 찾을 수 없습니다: {session_id}")
    return row


def _require_writable_session(session) -> None:
    if session["status"] == "archived":
        raise BramingError(409, _SESSION_ARCHIVED)


async def _lock_writable_session(conn, session_id: str):
    session = await _fetch_session(conn, session_id, for_update=True)
    _require_writable_session(session)
    return session


async def _fetch_node(conn, session_id: str, node_id: str, *, required: bool = True):
    row = await conn.fetchrow(
        f"""
        SELECT {_NODE_SELECT_FIELDS}
        FROM braming_nodes
        WHERE session_id = $1::uuid AND id = $2::uuid AND {_ACTIVE_NODE}
        """,
        session_id,
        node_id,
    )
    if not row and required:
        raise BramingNotFound(f"브레인스토밍 노드를 찾을 수 없습니다: {node_id}")
    return row


async def _fetch_root_node(conn, session_id: str):
    row = await conn.fetchrow(
        f"""
        SELECT {_NODE_SELECT_FIELDS}
        FROM braming_nodes
        WHERE session_id = $1::uuid AND node_type = 'topic' AND {_ACTIVE_NODE}
        ORDER BY created_at ASC
        LIMIT 1
        """,
        session_id,
    )
    if not row:
        raise BramingNotFound(f"루트 topic 노드를 찾을 수 없습니다: {session_id}")
    return row


async def _insert_node(
    conn,
    *,
    session_id: str,
    parent_id: Optional[str],
    node_type: str,
    label: str,
    content: str,
    agent_role: Optional[str] = None,
    position_x: float = 0,
    position_y: float = 0,
    metadata: Optional[dict[str, Any]] = None,
    cost: float = 0,
):
    return await conn.fetchrow(
        f"""
        INSERT INTO braming_nodes (
            session_id, parent_id, node_type, label, content, agent_role,
            position_x, position_y, metadata, cost
        )
        VALUES (
            $1::uuid, $2::uuid, $3, $4, $5, $6,
            $7, $8, $9::jsonb, $10
        )
        RETURNING {_NODE_SELECT_FIELDS}
        """,
        session_id,
        parent_id,
        node_type,
        label,
        content,
        agent_role,
        position_x,
        position_y,
        json.dumps(metadata or {}, ensure_ascii=False),
        cost,
    )


def _estimate_cost(text: Optional[str], multiplier: float = 0.00002) -> float:
    return round(len((text or "").strip()) * multiplier, 6)


async def list_braming_models() -> dict[str, Any]:
    models = {
        _DEFAULT_MODEL: {"value": _DEFAULT_MODEL, "label": "Claude Haiku 4.5", "provider": "anthropic"},
    }
    for row in await list_registered_models(active_only=True):
        provider = row["provider"]
        model_id = row["model_id"]
        if provider not in {"anthropic", "codex"}:
            continue
        if not all(row.get(flag) for flag in ("is_active", "is_selectable", "is_executable")):
            continue
        if (
            model_id in _MODEL_ALIASES
            or model_id.endswith("-latest")
            or _json_mapping(row.get("metadata")).get("compatibility_alias")
        ):
            continue
        if not _is_text_model_candidate(provider, model_id):
            continue
        if model_id == "claude-vision" or row.get("category") == "image":
            continue
        value = f"codex:{model_id}" if provider == "codex" else model_id
        models.setdefault(value, {"value": value, "label": row.get("display_name") or model_id, "provider": provider})
    return {"default_model": _DEFAULT_MODEL, "models": list(models.values())}


async def _validate_model(model: Any, *, unavailable_status: int = 400) -> str:
    if model == _DEFAULT_MODEL:
        return _DEFAULT_MODEL
    if isinstance(model, str) and model:
        catalog = await list_braming_models()
        if any(model == row["value"] for row in catalog["models"]):
            return model
    detail = _MODEL_UNAVAILABLE if unavailable_status == 503 else "선택할 수 없는 브레인스토밍 모델입니다."
    raise BramingError(unavailable_status, detail)


async def _session_model(session) -> str:
    model = _json_mapping(session["config"]).get("model", _DEFAULT_MODEL)
    return await _validate_model(model, unavailable_status=503)


async def set_session_model(session_id: str, model: str) -> dict[str, Any]:
    model = await _validate_model(model)
    async with get_pool().acquire() as conn, conn.transaction():
        session = await _lock_writable_session(conn, session_id)
        config = _json_mapping(session["config"])
        config["model"] = model
        row = await conn.fetchrow(
            f"""
            UPDATE braming_sessions
            SET config = $2::jsonb, updated_at = NOW()
            WHERE id = $1::uuid
            RETURNING {_SESSION_SELECT_FIELDS}
            """,
            session_id,
            json.dumps(config, ensure_ascii=False),
        )
    return _to_session_dict(row)


async def _call_json_llm(prompt: str, system: str, model: str, max_tokens: int = 1400) -> Any:
    # 두 호출 경로 모두 응답 텍스트만 반환하므로 노드에는 요청 모델을 기록한다.
    if model == _DEFAULT_MODEL:
        call = call_llm_with_fallback(prompt=prompt, model=model, max_tokens=max_tokens, system=system)
    else:
        call = _call_configured_model(
            model_candidate=model, prompt=prompt, max_tokens=max_tokens, system=system,
            tenant_id=None, user_id=None,
        )
    try:
        result = await asyncio.wait_for(call, timeout=_GENERATION_TIMEOUT)
    except Exception:
        logger.warning("braming model call failed for %s", model, exc_info=True)
        raise BramingError(502, _AI_FAILED) from None
    if not isinstance(result, str):
        raise BramingError(502, _AI_FAILED)
    return _extract_json_object(result, None)


def _build_tree_text(nodes: list[dict[str, Any]]) -> str:
    by_parent: dict[Optional[str], list[dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        by_parent[node["parent_id"]].append(node)

    for items in by_parent.values():
        items.sort(key=lambda item: item["created_at"] or "")

    def walk(parent_id: Optional[str], depth: int) -> list[str]:
        lines: list[str] = []
        prefix = "  " * depth
        for node in by_parent.get(parent_id, []):
            node_line = f"{prefix}- [{node['node_type']}] {node['label']}"
            if node.get("content"):
                node_line += f": {node['content'][:500]}"
            lines.append(node_line)
            lines.extend(walk(node["id"], depth + 1))
        return lines

    return "\n".join(walk(None, 0))


def _compute_layout(nodes: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """재귀 서브트리 폭 기반 트리 레이아웃 (노드 겹침 방지)."""
    node_map = {node["id"]: node for node in nodes}
    children: dict[Optional[str], list[str]] = defaultdict(list)
    for node in nodes:
        children[node["parent_id"]].append(node["id"])

    for child_ids in children.values():
        child_ids.sort(key=lambda nid: node_map[nid].get("created_at") or "")

    root_id = next((n["id"] for n in nodes if n["node_type"] == "topic"), None)
    if not root_id:
        return {}

    subtree_width: dict[str, float] = {}

    def calc_width(nid: str) -> float:
        kids = children.get(nid, [])
        if not kids:
            subtree_width[nid] = _MIN_HORIZONTAL_GAP
            return _MIN_HORIZONTAL_GAP
        total = sum(calc_width(c) for c in kids)
        subtree_width[nid] = max(total, _MIN_HORIZONTAL_GAP)
        return subtree_width[nid]

    calc_width(root_id)

    positions: dict[str, dict[str, float]] = {}

    def assign(nid: str, x: float, depth: int) -> None:
        positions[nid] = {"x": x, "y": _ROOT_Y + depth * _LEVEL_GAP_Y}
        kids = children.get(nid, [])
        if not kids:
            return
        total_w = sum(subtree_width[c] for c in kids)
        cursor = x - total_w / 2
        for c in kids:
            w = subtree_width[c]
            assign(c, cursor + w / 2, depth + 1)
            cursor += w

    assign(root_id, _ROOT_X, 0)
    return positions


async def create_braming_session(topic: str, config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """새 브레인스토밍 세션 생성."""
    pool = get_pool()
    session_title = (topic or "").strip()
    if not session_title:
        raise ValueError("topic은 비어 있을 수 없습니다.")
    if config and "model" in config:
        await _validate_model(config["model"])

    async with pool.acquire() as conn, conn.transaction():
        session_row = await conn.fetchrow(
            """
            INSERT INTO braming_sessions (title, topic, config)
            VALUES ($1, $2, $3::jsonb)
            RETURNING id, title, topic, status, config, summary, total_cost, created_at, updated_at
            """,
            session_title[:200],
            session_title,
            json.dumps(config or {}, ensure_ascii=False),
        )
        root_row = await _insert_node(
            conn,
            session_id=str(session_row["id"]),
            parent_id=None,
            node_type="topic",
            label=session_title[:200],
            content=session_title,
            agent_role="ceo",
            position_x=_ROOT_X,
            position_y=_ROOT_Y,
            metadata={"root": True},
        )

    return {"session": _to_session_dict(session_row), "root_node": _to_plain_dict(root_row)}


async def _fetch_active_nodes(conn, session_id: str):
    return await conn.fetch(
        f"""
        SELECT {_NODE_SELECT_FIELDS}
        FROM braming_nodes
        WHERE session_id = $1::uuid AND {_ACTIVE_NODE}
        ORDER BY created_at ASC, id
        """,
        session_id,
    )


async def _fetch_children(conn, session_id: str, node_type: str, parent_id: str | None):
    return await conn.fetch(
        f"""
        SELECT {_NODE_SELECT_FIELDS}
        FROM braming_nodes
        WHERE session_id = $1::uuid AND node_type = $2
          AND ($3::uuid IS NULL OR parent_id = $3::uuid) AND {_ACTIVE_NODE}
        ORDER BY created_at ASC, id
        """,
        session_id,
        node_type,
        parent_id,
    )


async def _topic_context(conn, session, target, *, topic: str | None = None) -> str:
    ancestors = []
    if target["parent_id"]:
        ancestors = await conn.fetch(
            f"""
            WITH RECURSIVE ancestors AS (
                SELECT id, parent_id, node_type, label, content, 1 AS distance
                FROM braming_nodes
                WHERE session_id = $1::uuid AND id = $2::uuid AND {_ACTIVE_NODE}
                UNION ALL
                SELECT parent.id, parent.parent_id, parent.node_type, parent.label,
                       parent.content, child.distance + 1
                FROM ancestors AS child
                JOIN braming_nodes AS parent ON parent.id = child.parent_id
                WHERE parent.session_id = $1::uuid AND parent.metadata->>'deleted_at' IS NULL
            )
            SELECT node_type, label, content FROM ancestors ORDER BY distance DESC
            """,
            str(session["id"]),
            str(target["parent_id"]),
        )
    path = "\n".join(
        f"- [{node['node_type']}] {node['label'][:500]}: {(node['content'] or '')[:500]}"
        for node in [*ancestors, target]
    )
    return f"주제: {topic or session['topic']}\n\n상자 경로 (주제부터 대상까지):\n{path}\n\n주제의 뜻을 벗어나지 말 것."


def _with_instruction(prompt: str, instruction: str | None) -> str:
    if instruction and instruction.strip():
        return f"{prompt}\n\n추가 지시 (주제의 뜻을 벗어나지 않는 범위에서 적용):\n{instruction.strip()}"
    return prompt


def _clean_text(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _title_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _synthesis_text(value: Any, limit: int) -> str:
    def render(item: Any) -> str:
        if isinstance(item, dict):
            return "\n\n".join(
                f"{key}\n{body}" for key, child in item.items()
                if (body := render(child))
            )
        if isinstance(item, list):
            return "\n".join(f"- {body}" for child in item if (body := render(child)))
        return str(item).strip() if isinstance(item, (str, int, float, bool)) else ""

    text = render(value).strip()
    suffix = "(이하 생략)"
    return text[:limit - len(suffix)] + suffix if len(text) > limit else text


def _node_items(generated: Any, node_type: str, *, multiple: bool) -> list[dict[str, str]]:
    if not multiple:
        generated = [generated]
    items = []
    seen = set()
    if isinstance(generated, list):
        for entry in generated:
            if not isinstance(entry, dict):
                continue
            label = _clean_text(entry.get("label"), 120)
            content = (
                _synthesis_text(entry.get("content"), 5000)
                if node_type == "synthesis"
                else _clean_text(entry.get("content"), 1200 if node_type == "perspective" else 1500)
            )
            if not label or not content:
                continue
            if node_type == "perspective":
                if label.casefold() in seen:
                    continue
                seen.add(label.casefold())
            items.append({
                "label": label,
                "content": content,
                "agent_role": _clean_text(entry.get("agent_role"), 50),
            })
    if not items:
        raise BramingError(502, _AI_FAILED)
    return items


async def _lock_generation_target(conn, session, target):
    session_id = str(session["id"])
    current_session = await _lock_writable_session(conn, session_id)
    current = await _fetch_node(conn, session_id, str(target["id"]), required=False)
    if (
        not current
        or (current["label"], current["content"]) != (target["label"], target["content"])
        or current_session["topic"] != session["topic"]
    ):
        raise BramingError(409, _NODE_CHANGED)
    return current


_CHILD_PROMPTS = {
    "perspective": (
        "주제에 대해 서로 다른 관점 3~5개를 설계하세요.",
        "당신은 브레인스토밍 퍼실리테이터입니다. 중복 없는 관점만 제시하고 JSON만 반환하세요.",
        '{"label": "관점명", "content": "관점이 중요한 이유와 살필 내용 2~3문장", "agent_role": "strategist"}',
    ),
    "idea": (
        "다음 관점에서 실행 가능한 브레인스토밍 아이디어 2~3개를 제안하세요.",
        "당신은 실무형 브레인스토밍 코치입니다. 실행 가능한 아이디어만 JSON으로 반환하세요.",
        '{"label": "짧은 아이디어 제목", "content": "구체적인 아이디어 설명 2~4문장"}',
    ),
    "expansion": (
        "다음 상자를 더 깊게 확장하는 하위 아이디어 2~3개를 제안하세요.",
        "당신은 CEO가 선택한 아이디어를 실행 단계로 확장하는 전략가입니다. JSON만 반환하세요.",
        '{"label": "확장 아이디어 제목", "content": "구체적 확장 설명 2~4문장"}',
    ),
}

_CHILD_TYPES = {
    "topic": "perspective",
    "perspective": "idea",
    "idea": "expansion",
    "counter": "expansion",
    "expansion": "expansion",
}


async def _generate_children(
    session_id: str,
    node_id: str | None,
    child_type: str | None = None,
    *,
    topic: str | None = None,
    instruction: str | None = None,
    replace: bool = False,
    additional: bool = False,
    count: int = 3,
) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        session = await _fetch_session(conn, session_id)
        _require_writable_session(session)
        target = (
            await _fetch_node(conn, session_id, node_id)
            if node_id is not None else await _fetch_root_node(conn, session_id)
        )
        parent_id = str(target["id"])
        if replace:
            child_type = _CHILD_TYPES.get(target["node_type"])
        if child_type is None:
            raise BramingError(400, "하위 상자를 다시 생성할 수 없는 유형입니다.")
        if child_type == "idea" and target["node_type"] != "perspective":
            raise ValueError("idea 생성 대상은 perspective 노드여야 합니다.")

        # 기존 관점 생성은 세션 전체에서, 아이디어 생성은 대상의 자식에서 중복을 확인한다.
        existing_parent = None if child_type == "perspective" else parent_id
        reuse_existing = not replace and not additional and child_type in {"perspective", "idea"}
        existing_additional = []
        if additional and child_type in {"perspective", "idea"}:
            existing_additional = await _fetch_children(conn, session_id, child_type, existing_parent)
        if reuse_existing:
            existing = await _fetch_children(conn, session_id, child_type, existing_parent)
            existing = [
                row for row in existing
                if _json_mapping(row.get("metadata")).get("generated_from") != "manual"
            ]
            if existing:
                return {"items": [_to_plain_dict(row) for row in existing]}

        context = await _topic_context(conn, session, target, topic=topic)

    task, system, example = _CHILD_PROMPTS[child_type]
    if additional and child_type in {"perspective", "idea"}:
        titles = [row["label"] for row in existing_additional]
        if child_type == "perspective":
            task = (
                f"주제에 대해 서로 다른 새로운 관점을 정확히 {count}개 제안하세요. "
                "기존 관점과 겹치지 않는 관점만 작성하세요."
            )
            title_heading = "기존 관점 제목"
        else:
            task = (
                f"다음 관점에서 실행 가능한 브레인스토밍 아이디어를 최대 {count}개 제안하세요. "
                "기존 아이디어와 겹치지 않는 새로운 내용만 작성하세요."
            )
            title_heading = "기존 아이디어 제목"
        task += f"\n{title_heading}:\n" + ("\n".join(f"- {label}" for label in titles) if titles else "- 없음")
    if replace:
        task = f"{task} 기존 하위 상자를 교체할 새 결과를 작성하세요."
    prompt = _with_instruction(
        f"{task}\n\n{context}\n\n아래 형태의 JSON 배열만 반환하세요.\n[{example}]",
        instruction,
    )
    model = await _session_model(session)
    items = _node_items(
        await _call_json_llm(
            prompt, system, model,
            max_tokens=3500 if additional and child_type in {"perspective", "idea"} else 1400,
        ),
        child_type, multiple=True,
    )
    if additional and child_type in {"perspective", "idea"}:
        seen_titles = {_title_key(row["label"]) for row in existing_additional}
        unique_items = []
        for item in items:
            title = _title_key(item["label"])
            if title in seen_titles:
                continue
            seen_titles.add(title)
            unique_items.append(item)
        items = unique_items
        if not items:
            message = (
                "새로운 관점을 만들지 못했습니다. 추가 지시를 넣어 다시 시도해 주세요."
                if child_type == "perspective"
                else "새로운 아이디어를 만들지 못했습니다. 추가 지시를 넣어 다시 시도해 주세요."
            )
            raise BramingError(502, message)

    async with pool.acquire() as conn, conn.transaction():
        target = await _lock_generation_target(conn, session, target)
        replaced_batch = None
        if reuse_existing:
            existing = await _fetch_children(conn, session_id, child_type, existing_parent)
            existing = [
                row for row in existing
                if _json_mapping(row.get("metadata")).get("generated_from") != "manual"
            ]
            if existing:
                return {"items": [_to_plain_dict(row) for row in existing]}
        if additional and child_type in {"perspective", "idea"}:
            latest = await _fetch_children(conn, session_id, child_type, existing_parent)
            seen_titles = {_title_key(row["label"]) for row in latest}
            unique_items = []
            for item in items:
                title = _title_key(item["label"])
                if title in seen_titles:
                    continue
                seen_titles.add(title)
                unique_items.append(item)
                if len(unique_items) == count:
                    break
            items = unique_items
            if not items:
                message = (
                    "새로운 관점을 만들지 못했습니다. 추가 지시를 넣어 다시 시도해 주세요."
                    if child_type == "perspective"
                    else "새로운 아이디어를 만들지 못했습니다. 추가 지시를 넣어 다시 시도해 주세요."
                )
                raise BramingError(502, message)
        if replace:
            replaced = await _fetch_children(conn, session_id, child_type, parent_id)
            replaced = [
                row for row in replaced
                if _json_mapping(row.get("metadata")).get("generated_from") != "manual"
            ]
            if replaced:
                protected = await conn.fetch(
                    """
                    WITH RECURSIVE subtree(root_id, id, metadata) AS (
                        SELECT id, id, metadata FROM braming_nodes
                        WHERE session_id = $1::uuid AND id = ANY($2::uuid[])
                        UNION
                        SELECT subtree.root_id, child.id, child.metadata
                        FROM braming_nodes AS child JOIN subtree ON child.parent_id = subtree.id
                        WHERE child.session_id = $1::uuid
                    )
                    SELECT DISTINCT root_id FROM subtree
                    WHERE metadata->>'generated_from' = 'manual'
                      AND metadata->>'deleted_at' IS NULL
                    """,
                    session_id, [str(row["id"]) for row in replaced],
                )
                protected_ids = {str(row["root_id"]) for row in protected}
                replaced = [row for row in replaced if str(row["id"]) not in protected_ids]
            if replaced:
                _, replaced_batch = await _mark_deleted(conn, session_id, [str(row["id"]) for row in replaced])

        metadata = {"generated_from": "perspectives", "model": model}
        if child_type == "idea":
            metadata.update(generated_from="ideas", perspective=target["label"])
        elif child_type == "expansion":
            metadata.update(generated_from="expand", picked_from=parent_id)

        base_x = float(target["position_x"] or _ROOT_X)
        fallback_y = _ROOT_Y if child_type == "perspective" else _ROOT_Y + _LEVEL_GAP_Y
        if child_type == "expansion":
            fallback_y = _ROOT_Y
        base_y = float(target["position_y"] or fallback_y)
        nodes = []
        for index, item in enumerate(items):
            role = item["agent_role"] if child_type == "perspective" else target["agent_role"]
            row = await _insert_node(
                conn,
                session_id=session_id,
                parent_id=parent_id,
                node_type=child_type,
                label=item["label"],
                content=item["content"],
                agent_role=role or "strategist",
                position_x=base_x + (index - (len(items) - 1) / 2) * _MIN_HORIZONTAL_GAP,
                position_y=base_y + _LEVEL_GAP_Y,
                metadata=metadata,
                cost=_estimate_cost(item["content"]),
            )
            nodes.append(_to_plain_dict(row))
        await _add_session_cost(conn, session_id, sum(node["cost"] for node in nodes))
    return {"items": nodes, "replaced_batch": replaced_batch}


async def generate_perspectives(
    session_id: str, topic: str, *, additional: bool = False,
    count: int = 3, instruction: str | None = None,
) -> list[dict[str, Any]]:
    return (await _generate_children(
        session_id, None, "perspective", topic=topic, additional=additional, count=count,
        instruction=instruction if additional else None,
    ))["items"]


async def generate_ideas(
    session_id: str, perspective_node_id: str, *, additional: bool = False,
    count: int = 3, instruction: str | None = None,
) -> list[dict[str, Any]]:
    return (await _generate_children(
        session_id, perspective_node_id, "idea", additional=additional, count=count,
        instruction=instruction if additional else None,
    ))["items"]


async def create_manual_node(
    session_id: str, parent_id: str | None, node_type: str | None, label: str, content: str | None = None,
) -> dict[str, Any]:
    label = (label or "").strip()
    if not label:
        raise BramingError(400, "상자 제목은 비어 있을 수 없습니다.")
    if len(label) > 500:
        raise BramingError(400, "상자 제목은 500자까지 입력할 수 있습니다.")
    content = content or ""
    if len(content) > 10000:
        raise BramingError(400, "상자 내용은 10000자까지 입력할 수 있습니다.")

    async with get_pool().acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        parent = (
            await _fetch_root_node(conn, session_id) if parent_id is None
            else await _fetch_node(conn, session_id, parent_id)
        )
        parent_id = str(parent["id"])
        parent_type = parent["node_type"]
        if node_type is None:
            node_type = _CHILD_TYPES.get(parent_type, "expansion")
        allowed = {
            "topic": {"perspective"},
            "perspective": {"idea"},
            "idea": {"expansion", "counter"},
            "counter": {"expansion", "counter"},
            "expansion": {"expansion", "counter"},
            "synthesis": {"expansion"},
            "ceo_pick": {"expansion"},
        }
        if node_type not in allowed.get(parent_type, set()):
            raise BramingError(400, "상위 상자와 하위 상자 유형 조합이 올바르지 않습니다.")

        nodes = []
        for row in await _fetch_active_nodes(conn, session_id):
            item = dict(row)
            item["id"] = str(item["id"])
            item["parent_id"] = str(item["parent_id"]) if item.get("parent_id") else None
            nodes.append(item)
        marker = "__manual_new_node__"
        nodes.append({
            "id": marker, "parent_id": str(parent["id"]), "node_type": node_type,
            "created_at": datetime.max.replace(tzinfo=UTC),
        })
        position = _compute_layout(nodes).get(marker, {
            "x": float(parent["position_x"] or _ROOT_X),
            "y": float(parent["position_y"] or _ROOT_Y) + _LEVEL_GAP_Y,
        })
        row = await _insert_node(
            conn, session_id=session_id, parent_id=parent_id, node_type=node_type,
            label=label, content=content, agent_role="ceo", position_x=position["x"],
            position_y=position["y"], metadata={"generated_from": "manual"}, cost=0,
        )
        await _touch_session(conn, session_id)
        return _to_public_node(_to_plain_dict(row))


async def expand_node(session_id: str, node_id: str) -> list[dict[str, Any]]:
    return (await _generate_children(session_id, node_id, "expansion"))["items"]


async def regenerate_children(session_id: str, node_id: str, instruction: str | None = None) -> dict[str, Any]:
    return await _generate_children(session_id, node_id, replace=True, instruction=instruction)


async def generate_counter(session_id: str, target_node_id: str) -> dict[str, Any]:
    """아이디어에 대한 반박 노드 생성."""
    pool = get_pool()
    async with pool.acquire() as conn:
        session = await _fetch_session(conn, session_id)
        _require_writable_session(session)
        target = await _fetch_node(conn, session_id, target_node_id)
        context = await _topic_context(conn, session, target)
        sibling_context_rows = await conn.fetch(
            f"""
            SELECT label, content
            FROM braming_nodes
            WHERE session_id = $1::uuid AND node_type = 'perspective' AND {_ACTIVE_NODE}
              AND id IS DISTINCT FROM $2::uuid
            ORDER BY created_at ASC
            LIMIT 3
            """,
            session_id,
            target["parent_id"],
        )

    other_context = "\n".join(
        f"- {row['label'][:500]}: {(row['content'] or '')[:250]}" for row in sibling_context_rows
    )
    prompt = f"""다음 아이디어에 대한 강한 반박 또는 맹점 지적을 작성하세요.

{context}

다른 관점 참고:
{other_context or '- 추가 참고 관점 없음'}

아래 JSON 객체만 반환하세요.
{{
  "label": "반박 제목",
  "content": "핵심 반박 내용 2~4문장"
}}"""
    system = "당신은 비판적 리뷰어입니다. 약점과 반례를 명확히 지적하고 JSON만 반환하세요."
    model = await _session_model(session)
    item = _node_items(await _call_json_llm(prompt, system, model), "counter", multiple=False)[0]

    async with pool.acquire() as conn, conn.transaction():
        target = await _lock_generation_target(conn, session, target)
        row = await _insert_node(
            conn,
            session_id=session_id,
            parent_id=target_node_id,
            node_type="counter",
            label=item["label"],
            content=item["content"],
            agent_role="critic",
            position_x=float(target["position_x"] or _ROOT_X),
            position_y=float(target["position_y"] or _ROOT_Y) + _LEVEL_GAP_Y,
            metadata={"target_node_id": target_node_id, "model": model},
            cost=_estimate_cost(item["content"]),
        )
        await _add_session_cost(conn, session_id, float(row["cost"] or 0))
    return _to_plain_dict(row)


async def synthesize_session(session_id: str) -> dict[str, Any]:
    """세션 전체를 종합하여 synthesis 노드 생성."""
    pool = get_pool()
    async with pool.acquire() as conn:
        session = await _fetch_session(conn, session_id)
        _require_writable_session(session)
        root_node = await _fetch_root_node(conn, session_id)
        node_rows = await _fetch_active_nodes(conn, session_id)

    tree_text = _build_tree_text([_to_plain_dict(row) for row in node_rows])
    prompt = f"""다음 브레인스토밍 세션을 종합하세요.

주제: {session['topic']}

노드 트리:
{tree_text}

summary 와 content 는 반드시 문자열이며 content 는 소제목과 줄바꿈이 있는 한국어 본문이어야 합니다.
아래 JSON 객체만 반환하세요.
{{
  "label": "최종 종합",
  "summary": "세션 전체 종합 요약",
  "content": "CEO가 바로 판단할 수 있는 형태의 종합 분석"
}}"""
    system = "당신은 CEO 보고용 종합 분석가입니다. 중복을 제거하고 실행 우선순위가 드러나게 정리하세요. JSON만 반환하세요."
    model = await _session_model(session)
    generated = await _call_json_llm(prompt, system, model, max_tokens=6000)
    if not isinstance(generated, dict):
        raise BramingError(502, _AI_FAILED)
    label = _clean_text(generated.get("label"), 120)
    summary = _synthesis_text(generated.get("summary"), 3000)
    content = _synthesis_text(generated.get("content"), 5000) or summary
    if not label or not content:
        raise BramingError(502, _AI_FAILED)
    node_cost = _estimate_cost(content)

    async with pool.acquire() as conn, conn.transaction():
        root_node = await _lock_generation_target(conn, session, root_node)
        current_rows = await _fetch_active_nodes(conn, session_id)
        if [(n["id"], n["label"], n["content"]) for n in current_rows] != [
            (n["id"], n["label"], n["content"]) for n in node_rows
        ]:
            raise BramingError(409, _NODE_CHANGED)
        row = await _insert_node(
            conn,
            session_id=session_id,
            parent_id=str(root_node["id"]),
            node_type="synthesis",
            label=label,
            content=content,
            agent_role="synthesizer",
            position_x=_ROOT_X,
            position_y=_ROOT_Y + _LEVEL_GAP_Y,
            metadata={"summary": summary, "model": model},
            cost=node_cost,
        )
        await conn.execute(
            """
            UPDATE braming_sessions
            SET summary = $2,
                status = 'completed',
                total_cost = total_cost + $3,
                updated_at = NOW()
            WHERE id = $1::uuid
            """,
            session_id,
            summary or content[:1000],
            node_cost,
        )
    return {"session_id": session_id, "summary": summary or content[:1000], "node": _to_plain_dict(row)}


async def _add_session_cost(conn, session_id: str, cost: float) -> None:
    await conn.execute(
        """
        UPDATE braming_sessions
        SET total_cost = total_cost + $2, updated_at = NOW()
        WHERE id = $1::uuid
        """,
        session_id,
        cost,
    )


async def _mark_deleted(conn, session_id: str, root_ids: list[str]) -> tuple[list[str], str]:
    batch = str(uuid4())
    rows = await conn.fetch(
        f"""
        WITH RECURSIVE subtree(id) AS (
            SELECT id FROM braming_nodes WHERE session_id = $1::uuid AND id = ANY($2::uuid[])
            UNION
            SELECT child.id
            FROM braming_nodes AS child JOIN subtree ON child.parent_id = subtree.id
            WHERE child.session_id = $1::uuid
        )
        UPDATE braming_nodes
        SET metadata = (CASE WHEN jsonb_typeof(metadata) = 'object' THEN metadata ELSE '{{}}'::jsonb END)
                       || jsonb_build_object('deleted_at', NOW(), 'deleted_batch', $3::text)
        WHERE session_id = $1::uuid AND id IN (SELECT id FROM subtree) AND {_ACTIVE_NODE}
        RETURNING id
        """,
        session_id,
        root_ids,
        batch,
    )
    return sorted(str(row["id"]) for row in rows), batch


async def delete_node(session_id: str, node_id: str) -> dict[str, Any]:
    async with get_pool().acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        node = await _fetch_node(conn, session_id, node_id)
        if node["node_type"] == "topic":
            raise BramingError(400, "주제 상자는 삭제할 수 없습니다.")
        deleted_ids, batch = await _mark_deleted(conn, session_id, [str(node["id"])])
        await _touch_session(conn, session_id)
    return {"deleted_ids": deleted_ids, "batch": batch}


async def restore_batch(session_id: str, batch: str) -> list[str]:
    try:
        batch = str(UUID(batch))
    except ValueError:
        raise BramingError(400, "유효한 삭제 묶음 ID가 필요합니다.") from None
    async with get_pool().acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        blocked = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM braming_nodes AS node
                JOIN braming_nodes AS parent ON parent.id = node.parent_id
                WHERE node.session_id = $1::uuid AND node.metadata->>'deleted_batch' = $2
                  AND node.metadata->>'deleted_at' IS NOT NULL
                  AND parent.metadata->>'deleted_at' IS NOT NULL
                  AND parent.metadata->>'deleted_batch' IS DISTINCT FROM $2
            )
            """,
            session_id,
            batch,
        )
        if blocked:
            raise BramingError(409, "상위 상자가 아직 삭제 상태입니다.")
        rows = await conn.fetch(
            """
            UPDATE braming_nodes
            SET metadata = metadata - 'deleted_at' - 'deleted_batch'
            WHERE session_id = $1::uuid AND metadata->>'deleted_batch' = $2
              AND metadata->>'deleted_at' IS NOT NULL
            RETURNING id
            """,
            session_id,
            batch,
        )
        if rows:
            await _touch_session(conn, session_id)
    return sorted(str(row["id"]) for row in rows)


async def _save_node_version(conn, session_id: str, node_id: str, version, metadata) -> None:
    await conn.execute(
        """
        UPDATE braming_nodes
        SET label = $3, content = $4, metadata = $5::jsonb
        WHERE session_id = $1::uuid AND id = $2::uuid
        """,
        session_id,
        node_id,
        version["label"],
        version["content"],
        json.dumps(metadata, ensure_ascii=False),
    )


async def regenerate_node(session_id: str, node_id: str, instruction: str | None = None) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        session = await _fetch_session(conn, session_id)
        _require_writable_session(session)
        target = await _fetch_node(conn, session_id, node_id)
        if target["node_type"] == "topic":
            raise BramingError(400, "주제 상자는 다시 생성할 수 없습니다.")
        context = await _topic_context(conn, session, target)

    prompt = _with_instruction(
        f"""대상 상자의 유형({target['node_type']})을 유지하면서 제목과 내용을 새로 작성하세요.

{context}

아래 JSON 객체만 반환하세요.
{{"label": "새 제목", "content": "새 내용"}}""",
        instruction,
    )
    if target["node_type"] == "synthesis":
        prompt += "\nsummary 와 content 는 반드시 문자열이며 content 는 소제목과 줄바꿈이 있는 한국어 본문이어야 합니다."
    system = "당신은 브레인스토밍 퍼실리테이터입니다. 대상 상자 하나만 JSON으로 다시 작성하세요."
    model = await _session_model(session)
    generated = await _call_json_llm(
        prompt, system, model, max_tokens=6000 if target["node_type"] == "synthesis" else 1400
    )
    item = _node_items(generated, target["node_type"], multiple=False)[0]

    async with pool.acquire() as conn, conn.transaction():
        current = await _lock_generation_target(conn, session, target)
        metadata = _json_mapping(current["metadata"])
        history = metadata.get("history")
        if not isinstance(history, list):
            history = []
        previous = {
            "label": current["label"],
            "content": current["content"],
            "model": metadata.get("model"),
            "saved_at": datetime.now(UTC).isoformat(),
        }
        metadata["history"] = [*history[-4:], previous]
        metadata["model"] = model
        await _save_node_version(conn, session_id, node_id, item, metadata)
        await _add_session_cost(conn, session_id, _estimate_cost(item["content"]))
        node = await _build_node_detail(conn, session_id, node_id)
    return _to_public_node(node)


async def revert_node(session_id: str, node_id: str) -> dict[str, Any]:
    async with get_pool().acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        target = await _fetch_node(conn, session_id, node_id)
        metadata = _json_mapping(target["metadata"])
        history = metadata.get("history")
        if not isinstance(history, list) or not history:
            raise BramingError(400, "되돌릴 상자 이력이 없습니다.")
        version = history[-1]
        metadata["history"] = history[:-1]
        if version.get("model") is None:
            metadata.pop("model", None)
        else:
            metadata["model"] = version["model"]
        await _save_node_version(conn, session_id, node_id, version, metadata)
        await _touch_session(conn, session_id)
        node = await _build_node_detail(conn, session_id, node_id)
    return _to_public_node(node)


async def _touch_session(conn, session_id: str) -> None:
    await conn.execute(
        """
        UPDATE braming_sessions
        SET updated_at = NOW()
        WHERE id = $1::uuid
        """,
        session_id,
    )


async def get_node_detail(
    session_id: str,
    node_id: str,
    current_user_id: Optional[str] = None,
) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        await _fetch_session(conn, session_id)
        node = await _build_node_detail(
            conn,
            session_id,
            node_id,
            current_user_id=current_user_id,
        )
    return _to_public_node(node)


async def update_node_content(
    session_id: str,
    node_id: str | None,
    label: Optional[str] = None,
    content: Optional[str] = None,
) -> dict[str, Any]:
    """노드를 수정한다. node_id가 없으면 잠금 상태에서 주제 이름을 바꾼다."""
    if label is not None and not label.strip():
        raise ValueError("제목은 비어 있을 수 없습니다.")
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        session = await _lock_writable_session(conn, session_id)
        if node_id is None:
            root = await _fetch_root_node(conn, session_id)
            node_id = str(root["id"])
            if label is not None and content is None and root["content"] == session["title"]:
                content = label[:500]
        else:
            await _fetch_node(conn, session_id, node_id)
        sets: list[str] = []
        params: list[Any] = [session_id, node_id]
        idx = 3
        if label is not None:
            sets.append(f"label = ${idx}")
            params.append(label[:500])
            idx += 1
        if content is not None:
            sets.append(f"content = ${idx}")
            params.append(content[:10000])
            idx += 1
        if not sets:
            raise ValueError("label 또는 content 중 하나는 필요합니다.")
        await conn.execute(
            f"""
            UPDATE braming_nodes
            SET {', '.join(sets)}
            WHERE session_id = $1::uuid AND id = $2::uuid
            """,
            *params,
        )
        updated_node = await _fetch_node(conn, session_id, node_id)
        if updated_node["node_type"] == "topic":
            final_label = updated_node["label"]
            final_content = updated_node["content"] or ""
            if not final_content:
                topic = final_label
            elif final_content.startswith(final_label):
                topic = final_content
            else:
                topic = f"{final_label}\n{final_content}"
            await conn.execute(
                """
                UPDATE braming_sessions
                SET title = $2, topic = $3, updated_at = NOW()
                WHERE id = $1::uuid
                """,
                session_id,
                final_label[:200],
                topic,
            )
        else:
            await _touch_session(conn, session_id)
        node = await _build_node_detail(conn, session_id, node_id)
    return _to_public_node(node)


async def save_node_ceo_opinion(
    session_id: str,
    node_id: str,
    comment: Optional[str],
    *,
    current_user_id: Optional[str] = None,
) -> dict[str, Any]:
    pool = get_pool()
    normalized_comment = (comment or "").strip()
    async with pool.acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        await _fetch_node(conn, session_id, node_id)
        if normalized_comment:
            await conn.execute(
                """
                UPDATE braming_nodes
                SET ceo_opinion = $3,
                    ceo_opinion_updated_at = NOW()
                WHERE session_id = $1::uuid AND id = $2::uuid
                """,
                session_id,
                node_id,
                normalized_comment[:5000],
            )
        else:
            await conn.execute(
                """
                UPDATE braming_nodes
                SET ceo_opinion = NULL,
                    ceo_opinion_updated_at = NULL
                WHERE session_id = $1::uuid AND id = $2::uuid
                """,
                session_id,
                node_id,
            )
        await _touch_session(conn, session_id)
        node = await _build_node_detail(
            conn,
            session_id,
            node_id,
            current_user_id=current_user_id,
        )
    return _to_public_node(node)


async def set_node_vote(
    session_id: str,
    node_id: str,
    user_id: str,
    vote: Optional[str],
) -> dict[str, Any]:
    normalized_vote = (vote or "").strip().lower() or None
    if normalized_vote not in {None, "up", "down"}:
        raise ValueError("vote는 up, down 또는 null 이어야 합니다.")
    if not user_id.strip():
        raise ValueError("유효한 user_id가 필요합니다.")

    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        await _fetch_node(conn, session_id, node_id)
        if normalized_vote:
            current_row = await conn.fetchrow(
                """
                SELECT vote
                FROM braming_node_votes
                WHERE session_id = $1::uuid
                  AND node_id = $2::uuid
                  AND user_id = $3
                """,
                session_id,
                node_id,
                user_id,
            )
            if current_row and str(current_row["vote"]) == normalized_vote:
                await conn.execute(
                    """
                    DELETE FROM braming_node_votes
                    WHERE session_id = $1::uuid
                      AND node_id = $2::uuid
                      AND user_id = $3
                    """,
                    session_id,
                    node_id,
                    user_id,
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO braming_node_votes (session_id, node_id, user_id, vote)
                    VALUES ($1::uuid, $2::uuid, $3, $4)
                    ON CONFLICT (node_id, user_id)
                    DO UPDATE SET vote = EXCLUDED.vote,
                                  session_id = EXCLUDED.session_id,
                                  updated_at = NOW()
                    """,
                    session_id,
                    node_id,
                    user_id,
                    normalized_vote,
                )
        else:
            await conn.execute(
                """
                DELETE FROM braming_node_votes
                WHERE session_id = $1::uuid
                  AND node_id = $2::uuid
                  AND user_id = $3
                """,
                session_id,
                node_id,
                user_id,
            )
        await _touch_session(conn, session_id)
        node = await _build_node_detail(
            conn,
            session_id,
            node_id,
            current_user_id=user_id,
        )
    return _to_public_node(node)


async def set_node_pick(
    session_id: str,
    node_id: str,
    *,
    picked: bool,
    current_user_id: Optional[str] = None,
) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _lock_writable_session(conn, session_id)
        await _fetch_node(conn, session_id, node_id)
        if picked:
            await conn.execute(
                """
                UPDATE braming_nodes
                SET picked = TRUE,
                    picked_at = NOW(),
                    picked_by = $3,
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"picked": true}'::jsonb
                WHERE session_id = $1::uuid AND id = $2::uuid
                """,
                session_id,
                node_id,
                current_user_id,
            )
        else:
            await conn.execute(
                """
                UPDATE braming_nodes
                SET picked = FALSE,
                    picked_at = NULL,
                    picked_by = NULL,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'picked'
                WHERE session_id = $1::uuid AND id = $2::uuid
                """,
                session_id,
                node_id,
            )
        await _touch_session(conn, session_id)
        node = await _build_node_detail(
            conn,
            session_id,
            node_id,
            current_user_id=current_user_id,
        )
    return _to_public_node(node)


async def get_session_graph(
    session_id: str,
    current_user_id: Optional[str] = None,
) -> dict[str, Any]:
    """React Flow 호환 그래프 반환."""
    pool = get_pool()
    async with pool.acquire() as conn:
        session_row = await _fetch_session(conn, session_id)
        node_rows = await _fetch_active_nodes(conn, session_id)
        vote_summaries, my_votes = await _load_vote_maps(conn, session_id, current_user_id)

    raw_nodes = [
        _to_plain_dict(row, vote_summaries=vote_summaries, my_votes=my_votes)
        for row in node_rows
    ]
    positions = _compute_layout(raw_nodes)
    child_counts: dict[str, int] = defaultdict(int)
    for node in raw_nodes:
        if node["parent_id"]:
            child_counts[node["parent_id"]] += 1
    graph_nodes: list[dict[str, Any]] = []
    graph_edges: list[dict[str, Any]] = []
    for node in raw_nodes:
        position = positions.get(
            node["id"],
            {"x": node["position_x"] or _ROOT_X, "y": node["position_y"] or _ROOT_Y},
        )
        graph_nodes.append({
            "id": node["id"],
            "type": "default",
            "position": position,
            "data": {
                "label": node["label"],
                "content": node["content"],
                "nodeType": node["node_type"],
                "agentRole": node["agent_role"],
                "metadata": node["metadata"] or {},
                "cost": node["cost"],
                "createdAt": node["created_at"],
                "ceoOpinion": node["ceo_opinion"],
                "ceoOpinionUpdatedAt": node["ceo_opinion_updated_at"],
                "voteSummary": node["vote_summary"],
                "myVote": node["my_vote"],
                "picked": node["picked"],
                "pickedAt": node["picked_at"],
                "pickedBy": node["picked_by"],
                "childCount": child_counts.get(node["id"], 0),
                "nodeId": node["id"],
            },
        })
        if node["parent_id"]:
            graph_edges.append({
                "id": f"{node['parent_id']}-{node['id']}",
                "source": node["parent_id"],
                "target": node["id"],
                "type": "smoothstep",
            })

    return {
        "session": _to_session_dict(session_row),
        "nodes": graph_nodes,
        "edges": graph_edges,
    }


async def get_session(session_id: str) -> dict[str, Any]:
    async with get_pool().acquire() as conn:
        return _to_session_dict(await _fetch_session(conn, session_id))


async def _set_session_archived(session_id: str, *, archived: bool) -> dict[str, Any]:
    async with get_pool().acquire() as conn, conn.transaction():
        session = await _fetch_session(conn, session_id, for_update=True)
        if (session["status"] == "archived") == archived:
            return _to_session_dict(session)

        config = _json_mapping(session["config"])
        if archived:
            config["archived_from"] = session["status"]
            status = "archived"
        else:
            previous = config.pop("archived_from", None)
            status = previous if previous in ("active", "completed") else "active"
        row = await conn.fetchrow(
            f"""
            UPDATE braming_sessions
            SET status = $2, config = $3::jsonb, updated_at = NOW()
            WHERE id = $1::uuid
            RETURNING {_SESSION_SELECT_FIELDS}
            """,
            session_id,
            status,
            json.dumps(config, ensure_ascii=False),
        )
    return _to_session_dict(row)


async def archive_session(session_id: str) -> dict[str, Any]:
    return await _set_session_archived(session_id, archived=True)


async def unarchive_session(session_id: str) -> dict[str, Any]:
    return await _set_session_archived(session_id, archived=False)


async def list_sessions(
    limit: int = 20, *, include_archived: bool = False, query: str = "",
) -> list[dict[str, Any]]:
    """최근 세션 목록 반환."""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_SESSION_SELECT_FIELDS}
            FROM braming_sessions
            WHERE ($2::boolean OR status IS DISTINCT FROM 'archived')
              AND ($3::text = '' OR strpos(lower(title), lower($3)) > 0)
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
            include_archived,
            query,
        )
    return [_to_session_dict(row) for row in rows]
