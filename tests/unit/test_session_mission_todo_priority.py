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


def test_manual_todos_have_independent_full_text_budget_and_newest_limit():
    now = datetime.now(timezone.utc)
    titles = ['가' * 60, '나' * 201, '다' * 60, '라' * 60]
    manual = [dict(id=str(i), session_id='s', status='pending', source='ceo_manual',
                   title=title, created_at=now - timedelta(hours=50 + i))
              for i, title in enumerate(titles)]
    regular = [dict(id=f'r{i}', session_id='s', status='pending', title=f'일반{i}',
                    created_at=now) for i in range(6)]
    selected, extra = scoped_todos(list(reversed(manual)) + regular, 's', now, by_priority=True)
    block, provenance = render_sections(todos=selected, extra=extra)

    assert len([item for item in selected if item.get('source') != 'ceo_manual']) == 5
    assert extra == {None: 1}
    assert titles[0] in block and titles[2] in block
    assert '나' * 200 in block and titles[1] not in block
    assert titles[3] not in block and '외 1건' in block
    assert '이번 턴에 처리하거나, 못 하면 사유를 todo_write 로 적는다' in block
    assert list(provenance) == ['responsibility_todos', 'responsibility_ceo_manual_todos']
    assert sum(provenance.values()) == len(block)


def test_manual_terminal_statuses_are_excluded():
    rows = [dict(session_id='s', source='ceo_manual', status=status, title=status,
                 created_at=datetime.now(timezone.utc))
            for status in ('completed', 'skipped', 'failed')]
    selected, extra = scoped_todos(rows, 's', by_priority=True)
    assert selected == [] and extra == {}
    assert render_sections(todos=rows) == ('', {})


def test_render_without_manual_is_byte_for_byte_unchanged():
    result = render_sections(mission={'mission_text': '헌장'}, ledger=['판단'], materials=['자료'],
                             todos=[{'status': 'pending', 'title': '가' * 25}], extra=2)
    expected = ('<mission_charter>\n헌장\n\n\n\n</mission_charter>\n'
                '<responsibility_ledger>\n판단\n</responsibility_ledger>\n'
                '<responsibility_materials>\n자료\n</responsibility_materials>\n'
                '<responsibility_todos>\n[pending] ' + '가' * 20 + '\n외 2건\n</responsibility_todos>\n')
    assert result[0] == expected
    assert sum(result[1].values()) == len(expected)
