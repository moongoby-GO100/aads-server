from datetime import datetime, timedelta, timezone

from app.services.chat_todo_service import build_todo_prompt_block
from app.services.session_mission import render_sections, scoped_todos


def test_old_p0_precedes_recent_unranked_items_in_both_prompt_sections(monkeypatch):
    monkeypatch.setenv('MEMORY_RESPONSIBILITY_LEDGER', '1')
    now = datetime.now(timezone.utc)
    items = [dict(id=str(i), session_id='s', status='pending', title=f'일반 항목 {i}',
                  created_at=now - timedelta(minutes=i)) for i in range(20)]
    items.append(dict(id='urgent', session_id='s', status='pending', title='긴급 장애',
                      metadata={'priority': 'P0'}, created_at=now - timedelta(hours=72)))

    selected, omitted = scoped_todos(items, 's', now, by_priority=True)

    assert [item['id'] for item in selected] == ['urgent', '0', '1', '2', '3']
    assert omitted == {None: 16}
    prompt = build_todo_prompt_block(items, session_id='s')
    assert '1. [pending] [P0] 긴급 장애 (todo_id=urgent)' in prompt
    assert prompt.endswith('외 표시 없음 16건')
    responsibility, _ = render_sections(todos=selected, extra=omitted)
    assert responsibility.splitlines()[1] == '[pending] 긴급 장애'
    assert '외 표시 없음 16건' in responsibility


def test_scoped_todos_breaks_priority_ties_by_timestamp_and_counts_scoped_overflow():
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    rows = [dict(id=f'p1-{i}', status='in_progress', session_id='s', title=f'[P1] 후속 {i}',
                 created_at=(now - timedelta(hours=50+i)).isoformat()) for i in range(6)]
    # The wall-clock representation sorts after p1-0, but the instant is older.
    rows[-1]['created_at'] = (now - timedelta(hours=55)).astimezone(timezone(timedelta(hours=9))).isoformat()
    rows += [dict(id='old-p2', status='pending', session_id='s', title='[P2] 일반',
                  created_at=now - timedelta(hours=49)),
             dict(id='unranked', status='pending', session_id='s', title='일반', created_at=now),
             dict(id='other-session', status='pending', session_id='t', title='[P0] 다른 세션', created_at=now),
             dict(id='completed', status='completed', session_id='s', title='[P0] 완료', created_at=now)]

    selected, omitted = scoped_todos(reversed(rows), 's', now, by_priority=True)

    assert [item['id'] for item in selected] == [f'p1-{i}' for i in range(5)]
    assert omitted == {'P1': 1, 'P2': 1, None: 1}
    responsibility, _ = render_sections(todos=selected, extra=omitted)
    assert '외 P1 1건·P2 1건·표시 없음 1건' in responsibility
