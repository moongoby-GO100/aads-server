"""오비서 업무 DB 전용 웹 푸시. 개인정보 없는 레지스트리 문구만 발송한다."""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

KST = timezone(timedelta(hours=9))
NOTIFICATION_TYPES = {
    key: dict(type_key=key, name=name, body=body, url=url, target=target, default_on=enabled)
    for key, name, body, url, target, enabled in (
        ('attendance_check_in_reminder', '출근 시각', '근무 시작 시각입니다. 앱에서 출근을 확인하세요.', 'clock.html', 'employee', True),
        ('attendance_check_out_reminder', '퇴근 시각', '근무 종료 시각입니다. 앱에서 퇴근을 확인하세요.', 'clock.html', 'employee', True),
        ('contract_signature_request', '계약서 서명 요청', '확인할 계약서가 있습니다.', 'employee.html', 'employee', False),
        ('document_expiry', '서류 만료 임박', '확인할 서류가 있습니다.', 'employee.html', 'employee', False),
        ('payroll_published', '급여명세 발행', '새 급여명세를 확인하세요.', 'employee.html', 'employee', False),
        ('notification_test', '시험 알림', '알림 연결을 확인했습니다.', 'employee.html', 'admin', False),
        ('join_request_result', '가입요청 승인 결과', '가입요청 결과를 확인하세요.', 'employee.html', 'employee', False),
    )
}


def public_key():
    return os.getenv('OBYS_WEB_PUSH_VAPID_PUBLIC_KEY', '').strip()


def configured():
    return bool(public_key() and os.getenv('OBYS_WEB_PUSH_VAPID_PRIVATE_KEY', '').strip())


def notification_payload(type_key, business_id):
    kind = NOTIFICATION_TYPES[type_key]
    return dict(title='오비서 · ' + kind['name'], body=kind['body'],
                url='/static/apps/obys/' + kind['url'] + '?' + urlencode({'obys_clock_business_id': business_id}))


def due_types(schedule, now):
    if schedule['kind'] != 'work' or not schedule['start_time'] or not schedule['end_time']:
        return []
    start = datetime.combine(schedule['work_date'], schedule['start_time'], KST)
    end = datetime.combine(schedule['work_date'], schedule['end_time'], KST)
    if end <= start:
        end += timedelta(days=1)
    return [key for key, at in zip(('attendance_check_in_reminder', 'attendance_check_out_reminder'), (start, end))
            if at <= now < at + timedelta(minutes=5)]


async def mark_result(conn, subscription_id, status):
    await conn.execute('''UPDATE obys_push_subscriptions SET
        enabled=CASE WHEN $2 IN (404,410) THEN FALSE ELSE enabled END,
        last_success_at=CASE WHEN $2=200 THEN now() ELSE last_success_at END,
        last_failure_at=CASE WHEN $2<>200 THEN now() ELSE last_failure_at END,
        failure_count=CASE WHEN $2=200 THEN 0 ELSE failure_count+1 END WHERE id=$1''', subscription_id, status)


async def send(type_key, recipients, payload):
    """recipients: trusted tenant/business/email tuples; payload: work_date only. One attempt/day."""
    if type_key not in NOTIFICATION_TYPES:
        raise ValueError('unknown notification type')
    if not configured():
        return {'sent': 0, 'disabled': 'vapid_not_configured'}
    from pywebpush import webpush, WebPushException
    from app.api import obys_workspaces as ws
    conn = await ws.upload_svc._connect()
    sent = 0
    try:
        for tenant, business, email in recipients:
            email = email.strip().lower()
            policies = await conn.fetch('''SELECT user_email,enabled FROM obys_notification_preferences
                WHERE tenant_id=$1 AND business_id=$2 AND type_key=$3 AND user_email IN ('',$4)''',
                tenant, business, type_key, email)
            prefs = {r['user_email']: r['enabled'] for r in policies}
            if type_key != 'notification_test' and (not prefs.get('', NOTIFICATION_TYPES[type_key]['default_on']) or not prefs.get(email, False)):
                continue
            # Recheck approved membership at send time, including revoked/archived staff.
            if type_key != 'notification_test' and not await conn.fetchval('''SELECT EXISTS(SELECT 1 FROM yeoljeong_employee_join_requests
                WHERE tenant_id=$1 AND business_id=$2 AND lower(trim(COALESCE(NULLIF(request_payload->>'email',''), employee_email))) = $3
                AND COALESCE(NULLIF(request_payload->>'status',''), status)='approved' AND deleted_at IS NULL)''', tenant, business, email):
                continue
            rows = await conn.fetch('''SELECT id,subscription FROM obys_push_subscriptions
                WHERE tenant_id=$1 AND business_id=$2 AND user_email=$3 AND enabled ORDER BY id LIMIT 20''', tenant, business, email)
            if not rows:
                continue
            claimed = await conn.fetchval('''INSERT INTO obys_notification_deliveries
                (tenant_id,business_id,user_email,type_key,work_date) VALUES($1,$2,$3,$4,$5)
                ON CONFLICT DO NOTHING RETURNING id''', tenant, business, email, type_key, payload['work_date'])
            if not claimed:
                continue
            successes = 0
            for row in rows:
                sub = row['subscription']
                try:
                    await asyncio.to_thread(webpush, subscription_info=json.loads(sub) if isinstance(sub, str) else sub,
                        data=json.dumps(notification_payload(type_key, business), ensure_ascii=False),
                        vapid_private_key=os.environ['OBYS_WEB_PUSH_VAPID_PRIVATE_KEY'],
                        vapid_claims={'sub': os.getenv('OBYS_WEB_PUSH_SUBJECT', 'mailto:admin@newtalk.kr')}, timeout=5)
                    status = 200
                    successes += 1
                except WebPushException as exc:
                    status = getattr(getattr(exc, 'response', None), 'status_code', 0) or 0
                except Exception:
                    status = 0
                await mark_result(conn, row['id'], status)
            sent += successes
            await conn.execute('UPDATE obys_notification_deliveries SET result=$2,completed_at=now() WHERE id=$1',
                               claimed, 'sent' if successes else 'failed')
    finally:
        await conn.close()
    return {'sent': sent}


async def scheduler_tick():
    if not configured():
        return
    from app.api import obys_workspaces as ws
    conn = await ws.upload_svc._connect()
    try:
        if not await conn.fetchval('SELECT pg_try_advisory_lock(743095112)'):
            return
        try:
            async with asyncio.timeout(45):
                now = datetime.now(KST)
                # Same schedule source and live-row semantics as ABSENCE_SCHEDULE_DAY_SQL.
                rows = await conn.fetch('''SELECT s.*,m.tenant_id FROM yeoljeong_work_schedules s
                    JOIN yeoljeong_business_tenant_mapping m ON m.business_id=s.business_id
                    WHERE s.deleted_at IS NULL AND s.kind='work' AND s.work_date BETWEEN $1 AND $2
                    AND EXISTS(SELECT 1 FROM obys_push_subscriptions p WHERE p.tenant_id=m.tenant_id
                    AND p.business_id=s.business_id AND p.user_email=lower(s.employee_email) AND p.enabled)
                    ORDER BY s.work_date,s.id LIMIT 2000''', now.date()-timedelta(days=1), now.date())
                for row in rows:
                    for kind in due_types(row, now):
                        await send(kind, [(row['tenant_id'], row['business_id'], row['employee_email'])], {'work_date': row['work_date']})
        finally:
            await conn.execute('SELECT pg_advisory_unlock(743095112)')
    finally:
        await conn.close()


if __name__ == '__main__':
    asyncio.run(scheduler_tick())
