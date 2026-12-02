"""Transaction-local goal status provenance; caller owns the transaction."""
from typing import Any


async def set_goal_status_provenance(conn: Any, source: str, actor: str | None = None) -> None:
    from app.services.tool_executor import current_chat_session_id

    session_id = str(current_chat_session_id.get("") or "").strip()
    identity = f"chat_session:{session_id}" if session_id else (actor or source)
    await conn.execute(
        "SELECT set_config('aads.audit_source', $1, true), "
        "set_config('aads.audit_actor', $2, true)", source, identity,
    )
