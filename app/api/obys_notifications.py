"""사업자 범위 알림 설정·구독 API. 본인 외 구독 원문은 반환하지 않는다."""
import json
from datetime import datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.auth import get_current_user
from app.core.obys_tenant import require_legacy_obys_access
from app.services import obys_notifications as svc
from app.api import obys_workspaces as ws

router = APIRouter(prefix='/obys/{business_id}/notifications', dependencies=[Depends(require_legacy_obys_access)])


class SettingsIn(BaseModel):
    preferences: dict[str, bool] = Field(default_factory=dict)
    business_policy: bool = False


class SubscriptionIn(BaseModel):
    endpoint: str = Field(max_length=4096)
    keys: dict[str, str] = Field(default_factory=dict)
    device: str = Field(default='', max_length=80)
    enabled: bool = True


def validate_subscription(payload):
    url = urlsplit(payload.endpoint)
    host = url.hostname or ''
    allowed = host in {'fcm.googleapis.com', 'updates.push.services.mozilla.com', 'web.push.apple.com'} or host.endswith('.notify.windows.com')
    if not allowed or url.scheme != 'https' or url.port not in (None, 443) or url.username or url.password or url.fragment:
        raise HTTPException(422, '지원되지 않는 푸시 주소입니다')
    if payload.enabled and (set(payload.keys) != {'p256dh', 'auth'} or any(not v or len(v) > 256 for v in payload.keys.values())):
        raise HTTPException(422, '푸시 키가 올바르지 않습니다')


async def context(user, business):
    identity = ws._clock_identity(user)
    await ws._clock_business(user, business)
    return ws.upload_svc._tenant(user), identity['email']


@router.get('')
async def settings(business_id: str, user=Depends(get_current_user)):
    tenant, email = await context(user, business_id)
    conn = await ws.upload_svc._connect()
    try:
        rows = await conn.fetch('''SELECT type_key,user_email,enabled FROM obys_notification_preferences
            WHERE tenant_id=$1 AND business_id=$2 AND user_email IN ('',$3)''', tenant, business_id, email)
        active = await conn.fetchval('''SELECT EXISTS(SELECT 1 FROM obys_push_subscriptions
            WHERE tenant_id=$1 AND business_id=$2 AND user_email=$3 AND enabled)''', tenant, business_id, email)
    finally:
        await conn.close()
    own = {r['type_key']: r['enabled'] for r in rows if r['user_email']}
    policy = {r['type_key']: r['enabled'] for r in rows if not r['user_email']}
    return {'configured': svc.configured(), 'public_key': svc.public_key() if svc.configured() else '',
            'subscribed': active, 'types': [dict(v, enabled=own.get(k, False),
                business_enabled=policy.get(k, v['default_on'])) for k, v in svc.NOTIFICATION_TYPES.items() if k != 'notification_test']}


@router.put('')
async def update(business_id: str, payload: SettingsIn, user=Depends(get_current_user)):
    tenant, email = await context(user, business_id)
    if payload.business_policy:
        ws._require_attendance_admin(user)
        email = ''
    if payload.preferences.keys() - svc.NOTIFICATION_TYPES.keys():
        raise HTTPException(422, '알 수 없는 알림 종류입니다')
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            for kind, enabled in payload.preferences.items():
                await conn.execute('''INSERT INTO obys_notification_preferences VALUES($1,$2,$3,$4,$5)
                    ON CONFLICT(tenant_id,business_id,user_email,type_key) DO UPDATE SET enabled=EXCLUDED.enabled''',
                    tenant, business_id, email, kind, enabled)
    finally:
        await conn.close()
    return {'ok': True}


@router.post('/subscription')
async def subscribe(business_id: str, payload: SubscriptionIn, user=Depends(get_current_user)):
    tenant, email = await context(user, business_id)
    validate_subscription(payload)
    if payload.enabled and not svc.configured():
        raise HTTPException(503, '알림 키 미설정')
    conn = await ws.upload_svc._connect()
    try:
        await conn.execute('''INSERT INTO obys_push_subscriptions
            (tenant_id,business_id,user_email,endpoint,subscription,device,enabled) VALUES($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT(tenant_id,business_id,user_email,endpoint) DO UPDATE SET
            subscription=EXCLUDED.subscription,device=EXCLUDED.device,enabled=EXCLUDED.enabled''',
            tenant, business_id, email, payload.endpoint,
            json.dumps({'endpoint': payload.endpoint, 'keys': payload.keys}), payload.device, payload.enabled)
    finally:
        await conn.close()
    return {'ok': True}


@router.get('/employees')
async def employees(business_id: str, user=Depends(get_current_user)):
    ws._require_attendance_admin(user)
    tenant, _ = await context(user, business_id)
    conn = await ws.upload_svc._connect()
    try:
        rows = await conn.fetch('''SELECT j.id,j.employee_name,EXISTS(SELECT 1 FROM obys_push_subscriptions p
            WHERE p.tenant_id=j.tenant_id AND p.business_id=j.business_id
            AND p.user_email=lower(j.employee_email) AND p.enabled) AS subscribed
            FROM yeoljeong_employee_join_requests j WHERE j.tenant_id=$1 AND j.business_id=$2
            AND j.status='approved' AND j.deleted_at IS NULL ORDER BY j.employee_name LIMIT 1000''', tenant, business_id)
        return {'items': [dict(r) for r in rows]}
    finally:
        await conn.close()


@router.post('/test')
async def test_send(business_id: str, user=Depends(get_current_user)):
    ws._require_attendance_admin(user)
    tenant, email = await context(user, business_id)
    # Admin authorization above fixes recipient to self; separate daily dedup namespace.
    return await svc.send('notification_test', [(tenant, business_id, email)],
                          {'work_date': datetime.now(svc.KST).date()})
