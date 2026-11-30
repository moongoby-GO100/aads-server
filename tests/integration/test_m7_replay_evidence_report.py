"""M7 재현 증거 출력 하네스 (읽기·롤백 전용, 제품 코드 무변경).

기존 test_m7_design_conversation_replay_postgres 의 database() 컨텍스트를 재사용한다.
그 컨텍스트는 무작위 tenant 를 만들고 종료 시 그 tenant 의 행만 삭제한다.
AADS_DRAFT_TEST_DATABASE_URL 이 승인된 *_test DB 일 때만 실행된다(아니면 skip).
`pytest -s` 로 돌리면 a~d 증거(JSON 한 줄씩, 접두 EVIDENCE|)가 출력된다.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from app.services import directive_draft_service as service
from tests.integration.test_m7_design_conversation_replay_postgres import (
    CORPUS,
    database,
    plan_snapshot,
    turn_by_seq,
)


def emit(tag, **kw):
    print('EVIDENCE|' + tag + '|' + json.dumps(kw, ensure_ascii=False, default=str, sort_keys=True))


async def plan_rows(conn, tenant):
    out = {}
    for table in ('goals', 'milestones'):
        rows = await conn.fetch(
            f'SELECT id, updated_at, md5(row_to_json(t)::text) AS h FROM {table} t WHERE tenant_id=$1 ORDER BY id', tenant)
        out[table] = [(str(r['id']), str(r['updated_at']), r['h']) for r in rows]
    return out


async def run(monkeypatch):
    async with database(monkeypatch) as (conn, create, tenant, session, goal, owned):
        # --- a. 원문 → draft → 연속 revision → event id 체인 ---
        turn = turn_by_seq(7)
        draft = await create(turn)
        emit('a.create', message_id=turn['message_id'], draft_id=draft['id'],
             source_message_ids=draft['source_message_ids'], revision=draft.get('current_revision'))
        for rev in (2, 3):
            draft = await service.update_draft(
                tenant_id=str(tenant), user_id=None, draft_id=draft['id'], title=None,
                content=draft['content'].replace('TITLE: ', f'TITLE: 검토{rev} ', 1), expected_revision=rev - 1)
        await service.record_event(tenant_id=str(tenant), user_id=None, draft_id=draft['id'],
                                   action='approved', metadata={'evidence': turn['content_md5']})
        revs = await conn.fetch('SELECT revision, metadata FROM directive_draft_revisions WHERE tenant_id=$1 ORDER BY revision', tenant)
        evs = await conn.fetch('SELECT id, revision, action FROM directive_draft_events WHERE tenant_id=$1 ORDER BY id', tenant)
        chain = [{'revision': r['revision'], 'source_message_ids': json.loads(r['metadata']).get('source_message_ids')} for r in revs]
        emit('a.chain', draft_id=draft['id'], revisions=chain, events=[dict(e) for e in evs])
        assert [c['revision'] for c in chain] == [1, 2, 3]
        assert all(c['source_message_ids'] == [turn['message_id']] for c in chain)
        assert any(e['action'] == 'approved' for e in evs)

        # --- b. 질문·가정 턴 전후 goals/milestones updated_at·해시 불변 ---
        before = await plan_rows(conn, tenant)
        snap_before = await plan_snapshot(conn, tenant)
        for seq in (2, 3, 4, 9):  # question / question / assumption / question
            kind = turn_by_seq(seq)['turn_kind']
            d = await create(turn_by_seq(seq))
            emit('b.turn', seq=seq, turn_kind=kind, draft_id=d['id'], goal_change_allowed=service.goal_change_allowed(kind))
        after = await plan_rows(conn, tenant)
        snap_after = await plan_snapshot(conn, tenant)
        emit('b.plan', before=before, after=after, snapshot_before=snap_before, snapshot_after=snap_after)
        assert before == after and snap_before == snap_after

        # --- c. 다른 goal / 다른 tenant 오연결 거부 ---
        base = dict(tenant_id=str(tenant), user_id=None, session_id=str(session),
                    message_ids=[turn_by_seq(1)['message_id']], goal_id=str(goal))
        bound = await create(turn_by_seq(1))  # 원 goal 에 먼저 바인딩된 draft
        emit('c.bound', draft_id=bound['id'], goal_id=str(goal))
        foreign_tenant, foreign_goal, same_tenant_other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await conn.execute("INSERT INTO tenants(id,slug,name) VALUES($1,$2,'외부')", foreign_tenant, 'm7-replay-' + foreign_tenant.hex)
        owned.append(foreign_tenant)
        await conn.execute("INSERT INTO goals(id,tenant_id,title,owner_role_key,owner_session_id) VALUES($1,$2,'외부 목표','CTO',$3)", foreign_goal, foreign_tenant, session)
        await conn.execute("INSERT INTO goals(id,tenant_id,title,owner_role_key,owner_session_id) VALUES($1,$2,'다른 목표','CTO',$3)", same_tenant_other, tenant, session)
        cases = [('foreign_tenant_goal', {'goal_id': str(foreign_goal)}),
                 ('same_tenant_other_goal', {'goal_id': str(same_tenant_other)}),
                 ('nonexistent_goal', {'goal_id': str(uuid.uuid4())}),
                 ('foreign_tenant_id', {'tenant_id': str(uuid.uuid4())})]
        drafts_before = await conn.fetchval('SELECT count(*) FROM directive_drafts WHERE tenant_id=$1', tenant)
        for name, patch in cases:
            with pytest.raises((service.GoalBindingError, service.DraftNotFoundError, ValueError)) as ei:
                await service.create_draft(**{**base, **patch})
            emit('c.reject', case=name, exception=type(ei.value).__name__)
        assert await conn.fetchval('SELECT count(*) FROM directive_drafts WHERE tenant_id=$1', tenant) == drafts_before

        # --- d. 같은 턴 재전송 / 동시 2요청 ---
        t8 = turn_by_seq(8)
        first = await create(t8)
        again = await create(t8)
        emit('d.resend', first=first['id'], again=again['id'], same=first['id'] == again['id'])
        assert first['id'] == again['id']
        t10 = turn_by_seq(10)
        dup = await create(t10)  # seq10 == seq8 내용 재전송
        emit('d.dup_content', seq8=first['id'], seq10=dup['id'], same=first['id'] == dup['id'])
        assert dup['id'] == first['id']
        # 동시 2요청: 아직 만들지 않은 턴(seq 5)으로 새 draft 경쟁
        t5 = turn_by_seq(5)
        r = await asyncio.gather(create(t5), create(t5))
        n = await conn.fetchval(
            "SELECT count(*) FROM directive_drafts WHERE tenant_id=$1 AND id = ANY($2::uuid[])", tenant, [uuid.UUID(x['id']) for x in r])
        nrev = await conn.fetchval('SELECT count(*) FROM directive_draft_revisions WHERE draft_id=$1', uuid.UUID(r[0]['id']))
        emit('d.concurrent2', ids=[x['id'] for x in r], distinct_drafts=n, revisions=nrev)
        assert r[0]['id'] == r[1]['id'] and n == 1 and nrev == 1


def test_m7_replay_evidence_report(monkeypatch):
    assert len(CORPUS['turns']) == 13
    asyncio.run(run(monkeypatch))
