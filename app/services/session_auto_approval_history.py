"""Tenant-scoped, keyset-paginated automatic approval history."""
from __future__ import annotations


async def list_auto_approval_history(
    conn, tenant_id, session_id, *, scope="session", limit=50,
    before_decided_at=None, before_id=None,
):
    filters = ["r.tenant_id = $1::uuid", "r.decided_by LIKE 'policy:%'"]
    args = [tenant_id]
    if scope == "session":
        args.append(str(session_id))
        filters.append(f"r.requested_by = ${len(args)}")
    where = " AND ".join(filters)
    total = await conn.fetchval(
        f"SELECT count(*) FROM agent_permission_requests r WHERE {where}", *args,
    )
    if before_id is not None:
        args.append(before_id)
        id_param = f"${len(args)}::uuid"
        if before_decided_at is None:
            filters.append(f"(r.decided_at IS NULL AND r.id < {id_param})")
        else:
            args.append(before_decided_at)
            date_param = f"${len(args)}::timestamptz"
            filters.append(
                f"(r.decided_at IS NULL OR (r.decided_at, r.id) < ({date_param}, {id_param}))"
            )
    args.append(limit + 1)
    rows = await conn.fetch(
        f"""SELECT r.id::text AS id, r.requested_by AS session_id,
                   s.title AS session_title, r.action_type, r.action_summary,
                   r.risk_level, r.decided_at, r.decided_by
              FROM agent_permission_requests r
              LEFT JOIN chat_sessions s ON s.id::text = r.requested_by
                                        AND s.tenant_id = r.tenant_id
             WHERE {' AND '.join(filters)}
             ORDER BY r.decided_at DESC NULLS LAST, r.id DESC
             LIMIT ${len(args)}""",
        *args,
    )
    has_more = len(rows) > limit
    items = []
    for row in rows[:limit]:
        item = dict(row)
        item["id"] = str(item["id"])
        if item["action_summary"] is not None:
            item["action_summary"] = item["action_summary"][:300]
        if item["decided_at"] is not None:
            item["decided_at"] = item["decided_at"].isoformat()
        items.append(item)
    last = items[-1] if has_more else None
    return {
        "scope": scope, "items": items, "total": total,
        "next_before_decided_at": last["decided_at"] if last else None,
        "next_before_id": last["id"] if last else None,
    }
