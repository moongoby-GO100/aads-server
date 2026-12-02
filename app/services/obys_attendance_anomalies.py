"""근태 이상항목 읽기 전용 탐지. 야간 근무는 다음 날 종료로 계산한다."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.services.obys_attendance_month_close import bounds

OVERLONG_MINUTES = 14 * 60
SEOUL = ZoneInfo('Asia/Seoul')


async def detect(conn, business_id, month, employee_email=None):
    first, nxt = bounds(month)
    if employee_email == '':
        return {'items': [], 'counts': {}}
    sql = (
        'SELECT id, employee_email, employee_name, work_date, start_at, end_at, '
        'check_in_at, check_out_at FROM yeoljeong_attendance_records '
        "WHERE business_id=$1 AND deleted_at IS NULL AND status<>'rejected' "
        'AND work_date >= $2 AND work_date < $3'
    )
    args = [business_id, first, nxt]
    if employee_email is not None:
        sql += ' AND lower(employee_email)=$4'
        args.append(employee_email.lower())
    rows = await conn.fetch(sql + ' ORDER BY work_date, lower(employee_email), id', *args)
    items, groups = [], defaultdict(list)

    def add(row, kind, detail):
        items.append(dict(record_id=str(row['id']), employee_email=row['employee_email'],
                          employee_name=row['employee_name'], work_date=row['work_date'].isoformat(),
                          kind=kind, detail=detail))

    for row in rows:
        start = datetime.combine(row['work_date'], row['start_at'], SEOUL)
        end = datetime.combine(row['work_date'], row['end_at'], SEOUL)
        if end < start:
            end += timedelta(days=1)
        clock_in, clock_out = row['check_in_at'], row['check_out_at']
        if (clock_in is not None and clock_out is not None and clock_out <= clock_in) or end == start:
            add(row, 'order_reversed', '출퇴근 시각의 순서를 확인하세요.')
        interval = (clock_in, clock_out) if clock_in is not None else (start, end)
        a, b = interval
        if a is None or b is None or b <= a:
            continue
        minutes = (b - a).total_seconds() / 60
        if minutes > OVERLONG_MINUTES:
            add(row, 'overlong', f'근무 구간이 {minutes:g}분으로 14시간을 초과합니다.')
        groups[(row['employee_email'].lower(), row['work_date'])].append((a, b, row))
    for intervals in groups.values():
        overlapping = set()
        for i, (a, b, _) in enumerate(intervals):
            for j in range(i + 1, len(intervals)):
                c, d, _ = intervals[j]
                if max(a, c) < min(b, d):
                    overlapping.update((i, j))
        for i in sorted(overlapping):
            add(intervals[i][2], 'duplicate', '같은 직원의 같은 근무일 기록과 근무 구간이 겹칩니다.')
    return {'items': items, 'counts': dict(Counter(item['kind'] for item in items))}
