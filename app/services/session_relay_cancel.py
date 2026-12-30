"""Origin-scoped inspection and cancellation of undelivered session relays."""
from datetime import datetime, timedelta, timezone
import re
from uuid import UUID


async def cancel_queued_relay(conn, tenant_id, relay_id, origin_session_id, reason):
    reason = str(reason or '').strip()
    if len(''.join(reason.split())) < 5:
        return {'status': 'invalid_reason', 'message': '취소 사유는 공백을 제외하고 5자 이상이어야 합니다.'}
    relay_id = str(relay_id or '').strip().lower()
    if re.fullmatch(r'[0-9a-f]{8}', relay_id):
        matches = await conn.fetch("""
            SELECT r.id::text AS id FROM session_relay r
            JOIN chat_sessions s ON s.id = r.origin_session_id
            WHERE s.tenant_id = $1::uuid AND r.origin_session_id = $2::uuid
              AND r.status = 'queued' AND left(r.id::text, 8) = $3 LIMIT 2
        """, tenant_id, origin_session_id, relay_id)
        if len(matches) != 1:
            return {'status': 'ambiguous_id' if matches else 'not_found'}
        relay_id = matches[0]['id']
    else:
        try:
            relay_id = str(UUID(relay_id))
        except (ValueError, TypeError, AttributeError):
            return {'status': 'not_found'}
    row = await conn.fetchrow("""
        UPDATE session_relay r SET status='failed', error=$4
        FROM chat_sessions s
        WHERE r.id=$1::uuid AND r.origin_session_id=$2::uuid
          AND s.id=r.origin_session_id AND s.tenant_id=$3::uuid AND r.status='queued'
        RETURNING r.id::text AS id
    """, relay_id, origin_session_id, tenant_id, 'cancelled_by_origin: ' + reason)
    if row:
        return {'status': 'cancelled', 'relay_id': row['id']}
    row = await conn.fetchrow("""
        SELECT r.status, r.error FROM session_relay r
        JOIN chat_sessions s ON s.id=r.origin_session_id
        WHERE r.id=$1::uuid AND r.origin_session_id=$2::uuid AND s.tenant_id=$3::uuid
    """, relay_id, origin_session_id, tenant_id)
    if not row:
        return {'status': 'not_found'}
    if row['status'] == 'failed' and (row['error'] or '').startswith('cancelled_by_origin: '):
        return {'status': 'already_cancelled'}
    if row['status'] == 'pending':
        return {'status': 'already_delivered', 'message': '이미 전달되어 취소할 수 없습니다. 후속 정정 지시를 보내세요.'}
    return {'status': 'finished'}


async def list_queued_relays(conn, tenant_id, origin_session_id):
    rows = await conn.fetch("""
        SELECT r.id::text AS id, t.title AS target_title, left(r.question, 200) AS question,
               r.created_at,
               EXISTS (SELECT 1 FROM goals g WHERE g.id=r.goal_id AND g.paused_at IS NOT NULL) AS goal_paused,
               EXISTS (SELECT 1 FROM session_relay p
                       WHERE p.origin_session_id=r.origin_session_id AND p.target_session_id=r.target_session_id
                         AND p.status='queued' AND (p.created_at,p.id)<(r.created_at,r.id)) AS earlier_pair
        FROM session_relay r
        JOIN chat_sessions s ON s.id=r.origin_session_id
        LEFT JOIN chat_sessions t ON t.id=r.target_session_id
        WHERE s.tenant_id=$1::uuid AND r.origin_session_id=$2::uuid AND r.status='queued'
        ORDER BY r.created_at, r.id
    """, tenant_id, origin_session_id)
    result = []
    for row in rows:
        item = dict(row)
        created = item['created_at']
        if isinstance(created, datetime):
            item['created_at'] = (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).astimezone(timezone(timedelta(hours=9))).isoformat()
        item['waiting_reasons'] = [name for name, key in [('goal_paused', 'goal_paused'), ('earlier_pair', 'earlier_pair')] if item[key]]
        result.append(item)
    return result
