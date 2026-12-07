"""Append-only mission charters and independently budgeted responsibility context."""
import json
from collections import Counter
from datetime import datetime, timedelta, timezone


def enabled(name, session_id=None):
    if not session_id:
        return False
    from app.core.feature_flags import mission_flag_cached
    return mission_flag_cached(name.lower(), session_id)


async def is_mission_flag_on(flag_key, session_id):
    from app.core.feature_flags import is_mission_flag_on as resolve
    return await resolve(flag_key.lower(), session_id)


async def get_current_mission(conn, session_id):
    return await conn.fetchrow(
        'SELECT * FROM session_missions WHERE session_id=$1::uuid ORDER BY version DESC LIMIT 1',
        str(session_id),
    )


async def upsert_mission(conn, session_id, mission_text, *, goal_ids=(), milestone_ids=(),
                         scope='', non_goals='', done_criteria='', set_by='system:draft', only_if_absent=False):
    # Serialize writers by the parent row: even the first version has a lock.
    async with conn.transaction():
        session = await conn.fetchrow(
            'SELECT tenant_id FROM chat_sessions WHERE id=$1::uuid FOR UPDATE', str(session_id))
        if not session:
            raise ValueError('session_not_found')
        current = await get_current_mission(conn, session_id)
        if only_if_absent and current:
            return current
        return await conn.fetchrow(
            '''INSERT INTO session_missions
               (tenant_id,session_id,version,mission_text,goal_ids,milestone_ids,scope,non_goals,done_criteria,set_by)
               VALUES ($1,$2::uuid,$3,$4,$5::uuid[],$6::uuid[],$7,$8,$9,$10) RETURNING *''',
            session['tenant_id'], str(session_id), (current['version'] if current else 0) + 1,
            mission_text, list(goal_ids), list(milestone_ids), scope, non_goals, done_criteria, set_by)


async def _ensure_mission(conn, session_id, assignment=''):
    if not await is_mission_flag_on('mission_charter', session_id):
        return None
    current = await get_current_mission(conn, session_id)
    if current:
        return current
    rows = await conn.fetch(
        '''SELECT DISTINCT g.id AS goal_id,g.title,m.id AS milestone_id,m.completion_criteria
           FROM goals g LEFT JOIN milestones m ON m.goal_id=g.id AND m.tenant_id=g.tenant_id AND m.owner_session_id=$1::uuid
           WHERE (g.owner_session_id=$1::uuid OR m.owner_session_id=$1::uuid)
             AND g.tenant_id=(SELECT tenant_id FROM chat_sessions WHERE id=$1::uuid)''', str(session_id))
    if not rows and not assignment:
        return None
    return await upsert_mission(
        conn, session_id, '초안: ' + (assignment or '; '.join(dict.fromkeys(r['title'] for r in rows))),
        goal_ids=list(dict.fromkeys(r['goal_id'] for r in rows)),
        milestone_ids=list(dict.fromkeys(r['milestone_id'] for r in rows if r['milestone_id'])),
        done_criteria='; '.join(str(r['completion_criteria'] or '') for r in rows), only_if_absent=True)


async def ensure_mission(conn, session_id, assignment=''):
    if not await is_mission_flag_on('mission_charter', session_id):
        return None
    try:
        async with conn.transaction():
            return await _ensure_mission(conn, session_id, assignment)
    except Exception as exc:
        if exc.__class__.__name__ == 'UndefinedTableError':
            return None
        raise


def scoped_todos(items, session_id=None, now=None, *, by_priority=False):
    """일반 항목 최대 다섯 건과 열린 수동 항목, 누락 건수를 반환한다."""
    from app.services.chat_todo_service import priority_rank, todo_priority

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=48)
    eligible = []
    manual = []
    omitted = Counter()
    for item in items:
        if item.get('status') not in ('pending', 'in_progress'):
            continue
        if session_id is not None and str(item.get('session_id')) != str(session_id):
            continue
        priority = todo_priority(item.get('title'), item.get('metadata'))
        at = item.get('created_at')
        if isinstance(at, str):
            at = datetime.fromisoformat(at.replace('Z', '+00:00'))
        if at and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if item.get('source') == 'ceo_manual':
            manual.append((at or datetime.min.replace(tzinfo=timezone.utc), item))
            continue
        if priority in ('P0', 'P1') or (at and at >= cutoff):
            eligible.append((at or datetime.min.replace(tzinfo=timezone.utc), priority, item))
        else:
            omitted[priority] += 1
    eligible.sort(key=lambda entry: entry[0], reverse=True)
    eligible.sort(key=lambda entry: priority_rank(entry[2]))
    manual.sort(key=lambda entry: entry[0], reverse=True)
    selected = [item for _, _, item in eligible[:5]] + [item for _, item in manual]
    if not by_priority:
        # Preserve the aggregate return value for existing callers.
        return selected, len(items) - len(selected)
    omitted.update(priority for _, priority, _ in eligible[5:])
    return selected, dict(omitted)


def format_todo_overflow(extra):
    if not extra:
        return ''
    if isinstance(extra, int):
        return f'외 {extra}건'
    return '외 ' + '·'.join(f'{priority or "표시 없음"} {extra[priority]}건'
                          for priority in ('P0', 'P1', 'P2', 'P3', None) if extra.get(priority))


def render_sections(mission=None, ledger=(), materials=(), todos=(), extra=0):
    """Fixed independent shares prevent one large charter from starving the ledger."""
    sections = []
    if mission:
        sections.append(('mission_charter', '\n'.join(str(mission.get(k) or '') for k in
                         ('mission_text', 'scope', 'non_goals', 'done_criteria')), 420))
    if ledger:
        sections.append(('responsibility_ledger', '\n'.join(ledger), 350))
    if materials:
        sections.append(('responsibility_materials', '\n'.join(materials), 300))
    manual = [t for t in todos if t.get('source') == 'ceo_manual'
              and t.get('status') in ('pending', 'in_progress')]
    regular = [t for t in todos if t.get('source') != 'ceo_manual']
    if regular or extra:
        overflow = format_todo_overflow(extra)
        lines = '\n'.join(f"[{t['status']}] {t['title'][:20]}" for t in regular)
        if overflow:
            lines = '\n'.join(filter(None, (lines[:179 - len(overflow)], overflow)))
        sections.append(('responsibility_todos', lines, 180))
    if manual:
        def created_at(item):
            at = item.get('created_at')
            if isinstance(at, str):
                at = datetime.fromisoformat(at.replace('Z', '+00:00'))
            if at and at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            return at or datetime.min.replace(tzinfo=timezone.utc)

        manual.sort(key=created_at, reverse=True)
        lines = ['대표님이 직접 추가한 항목',
                 '이번 턴에 처리하거나, 못 하면 사유를 todo_write 로 적는다']
        lines.extend(f"[{t['status']}] {t['title'][:200]}" for t in manual[:3])
        if len(manual) > 3:
            lines.append(f'외 {len(manual) - 3}건')
        content = '\n'.join(lines)
        sections.append(('responsibility_ceo_manual_todos', content, len(content)))
    blocks = []
    provenance = {}
    for name, content, budget in sections:
        block = f'<{name}>\n{content[:budget]}\n</{name}>\n'
        blocks.append(block)
        provenance[name] = len(block)
    return ''.join(blocks), provenance


async def build_responsibility_context(conn, session_id):
    charter_on = await is_mission_flag_on('mission_charter', session_id)
    ledger_on = await is_mission_flag_on('memory_responsibility_ledger', session_id)
    if conn is None or not (charter_on or ledger_on):
        return '', {}
    mission = await ensure_mission(conn, session_id) if charter_on else None
    ledger, materials, todos, extra = [], [], [], 0
    if ledger_on:
        rows = await conn.fetch(
            '''SELECT m.id,m.title,m.status,m.completion_criteria,h.body AS decision
               FROM milestones m JOIN chat_sessions s ON s.id=$1::uuid AND s.tenant_id=m.tenant_id
               JOIN goals g ON g.id=m.goal_id AND g.tenant_id=m.tenant_id
               LEFT JOIN project_handover_entries h ON h.tenant_id=m.tenant_id
                 AND h.project_key=g.project AND h.entry_key='ms:'||m.id::text||':state'
               WHERE m.owner_session_id=s.id ORDER BY m.updated_at DESC LIMIT 8''', str(session_id))
        for row in rows:
            ledger.append(f"{row['title']} [{row['status']}] 직전 판단: {row['decision'] or '없음'}" + (' 결정 대기' if row['status'] in ('review', 'blocked', 'failed') else ''))
            materials.append(f"{row['title']}: {row['completion_criteria'] or ''}")
        work = await conn.fetch(
            '''SELECT w.title,w.acceptance_criteria FROM work_items w JOIN milestones m ON m.id=w.milestone_id
               JOIN chat_sessions s ON s.id=$1::uuid AND s.tenant_id=m.tenant_id
               WHERE m.owner_session_id=s.id ORDER BY w.updated_at DESC LIMIT 5''', str(session_id))
        materials.extend(f"{r['title']}: {r['acceptance_criteria']}" for r in work)
        docs = await conn.fetch(
            '''SELECT DISTINCT r.title,r.content FROM project_document_heads h
               JOIN project_document_revisions r ON r.id=h.approved_revision_id AND r.tenant_id=h.tenant_id
               JOIN chat_sessions s ON s.id=$1::uuid AND s.tenant_id=h.tenant_id
               WHERE EXISTS (SELECT 1 FROM project_document_grants p WHERE p.tenant_id=s.tenant_id
                 AND p.user_id=s.user_id::text AND p.project_key=h.project_key AND p.access IN ('read','write','approve'))
               AND EXISTS (SELECT 1 FROM goals g WHERE g.tenant_id=s.tenant_id
                 AND (g.owner_session_id=s.id OR EXISTS (SELECT 1 FROM milestones m WHERE m.goal_id=g.id AND m.owner_session_id=s.id))
                 AND (r.goal_id=g.id OR EXISTS (SELECT 1 FROM project_document_goal_links l WHERE l.head_id=h.id AND l.goal_id=g.id)))
               LIMIT 5''', str(session_id))
        criteria = materials[:len(rows)]
        acceptance = materials[len(rows):]
        materials = [
            '승인 정본: ' + '; '.join(f"{r['title']}: {r['content'][:50]}" for r in docs)[:85],
            '완료 조건: ' + '; '.join(criteria)[:85],
            '인수 조건: ' + '; '.join(acceptance)[:85],
        ]
        items = await conn.fetch('SELECT * FROM chat_todo_items WHERE session_id=$1::uuid AND status IN (\'pending\',\'in_progress\') ORDER BY created_at DESC', str(session_id))
        todos, extra = scoped_todos(items, session_id, by_priority=True)
    return render_sections(mission, ledger, materials, todos, extra)


def triage_fingerprint(row, links, decision=''):
    import hashlib
    payload = {k: str(row.get(k) or '') for k in
               ('milestone_status', 'session_id', 'goal_lead_session_id', 'dispatch_note')}
    payload['links'] = sorted(json.dumps(dict(link), sort_keys=True, default=str) for link in links)
    payload['decision'] = decision
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def suppress_triage(previous, fingerprint, now=None):
    if not previous:
        return False
    metadata = previous.get('metadata') or {}
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    at = previous.get('updated_at')
    return bool(at and at >= (now or datetime.now(timezone.utc)) - timedelta(days=7)
                and metadata.get('triage_fingerprint') == fingerprint)


async def milestone_state(conn, milestone_id):
    row = await conn.fetchrow(
        '''SELECT m.tenant_id,g.project,m.title,m.status AS milestone_status,m.dispatch_note,
                  m.owner_session_id::text AS session_id,g.owner_session_id::text AS goal_lead_session_id
           FROM milestones m JOIN goals g ON g.id=m.goal_id AND g.tenant_id=m.tenant_id
           WHERE m.id=$1::uuid''', str(milestone_id))
    links = await conn.fetch(
        '''SELECT task_type,task_id,status,link_state FROM goal_task_links
           WHERE milestone_id=$1::uuid ORDER BY task_type,task_id''', str(milestone_id))
    items = await conn.fetch(
        '''SELECT id,status,assignment_id FROM work_items WHERE milestone_id=$1::uuid ORDER BY id''',
        str(milestone_id))
    return row, [dict(r) for r in links] + [dict(r) for r in items]


async def record_milestone_decision(milestone_id, decision, session_id=None):
    if not decision.strip():
        return
    from app.core.db_pool import get_pool
    from app.services.handover_store import upsert_handover_entry
    async with get_pool().acquire() as conn:
        row, links = await milestone_state(conn, milestone_id)
    if not row or not await is_mission_flag_on('memory_responsibility_ledger', session_id or row['session_id']):
        return
    await upsert_handover_entry(
        tenant_id=str(row['tenant_id']), project_key=row['project'],
        title=f"마일스톤 판단: {row['title']}"[:300], body=decision,
        entry_key=f'ms:{milestone_id}:state', entry_type='decision',
        source_kind='system', source_session_id=session_id,
        metadata={'triage_fingerprint': triage_fingerprint(row, links, decision)},
        change_summary='마일스톤 직전 판단과 정리 요청 중복 방지 상태 기록')
