#!/usr/bin/env python3
"""자동 보완 누락 진단 — doc-auto-fix-gap-report (최근 7일, SELECT 전용)."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SELECT = """
SELECT h.id, h.tenant_id::text AS tenant_id, h.project_key
FROM project_document_heads h
JOIN project_document_revisions r ON r.id=h.latest_revision_id
WHERE h.updated_at >= now() - interval '7 days'
AND r.doc_tier IN ('D2','D3')
AND h.approved_revision_id IS DISTINCT FROM h.latest_revision_id
AND EXISTS (SELECT 1 FROM project_document_goal_links gl WHERE gl.head_id=h.id)
ORDER BY h.updated_at DESC, h.id
"""


async def collect(conn):
    from app.services import doc_auto_approval as approval, doc_auto_fix as fix
    counts = Counter({k: 0 for k in ('rounds_exhausted', 'same_findings', 'daily_limit',
                                    'session_unresolved', 'migration', 'mode_off', 'other')})
    documents = []
    for row in await conn.fetch(SELECT):
        tenant, project = row['tenant_id'], row['project_key']
        ctx = await approval.assess(conn, tenant, project, row['id'])
        if not ctx:
            continue
        head, revision, decision = ctx['head'], ctx['revision'], ctx['decision']
        migration = fix._is_migration(head, revision, decision)
        if decision.action != 'hold' and not migration:
            continue
        history = await fix.load_history(conn, tenant, project, head['document_key'])
        state, _ = fix.round_state(history, revision)
        if state in ('submitted', 'busy'):
            continue
        plan = fix.plan_auto_fix(decision, head, revision, ctx['rows'], history)
        # 검토 미완료만 있는 문서는 보완 대상이 아니다.
        if plan.action == 'none':
            continue
        reasons = ['fix_job_failed'] if state == 'failed' else list(plan.reasons)
        categories = [r for r in reasons if r in counts]
        if migration:
            categories.append('migration')
        if fix.auto_fix_mode() != 'on' or approval.auto_approve_mode() != 'on':
            categories.append('mode_off')
        if plan.action == 'fix':
            session, why = await fix.resolve_session_id(conn, tenant, head, revision)
            if not session:
                categories.append('session_unresolved')
                reasons.append(why)
        categories = list(dict.fromkeys(categories)) or ['other']
        counts.update(categories)
        documents.append({'project': project, 'document_key': head['document_key'],
                          'revision_id': str(revision['id']), 'categories': categories,
                          'reasons': reasons, 'round_state': state})
    return {'title': '자동 보완 누락 진단', 'document_key': 'doc-auto-fix-gap-report',
            'mode': fix.auto_fix_mode(), 'approval_mode': approval.auto_approve_mode(),
            'total': len(documents), 'counts': dict(counts), 'documents': documents,
            'note': '현재 최신 판본 기준; 사유는 중복 집계. 과거 hold 시점의 모드는 추정하지 않음.'}


async def run():
    import os
    import asyncpg
    # 풀 초기화 부수효과 없이 읽기 전용 트랜잭션으로 모든 진단 쿼리를 보호한다.
    conn = await asyncpg.connect(os.environ['DATABASE_URL'], timeout=10, command_timeout=30)
    try:
        async with conn.transaction(readonly=True, isolation='repeatable_read'):
            report = await collect(conn)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        await conn.close()


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(run(), timeout=60))
