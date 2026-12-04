"""로그인 직원 본인 신청 및 관리자 정정 승인 API."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from app.services import obys_attendance_month_close as month_close
from app.api import obys_workspaces as ws
from app.auth import get_current_user
from app.services import obys_attendance_corrections as svc

router = APIRouter(prefix="/workspaces/{business_id}/attendance", tags=["attendance-corrections"])


@router.get("/corrections")
async def list_corrections(business_id: str, user=Depends(get_current_user)):
    return await svc.run(user, business_id, "list")


@router.post("/corrections", status_code=201)
async def create_new_entry(business_id: str, payload: svc.NewEntryIn, user=Depends(get_current_user)):
    """직원 본인의 신규 근무 신청. 신청자는 본문이 아니라 로그인 계정으로만 정해진다."""
    return await svc.run(user, business_id, "create_new", payload=payload)


@router.post("/records/{record_id}/corrections", status_code=201)
async def create_correction(business_id: str, record_id: str, payload: svc.CorrectionIn, user=Depends(get_current_user)):
    return await svc.run(user, business_id, "create", record_id=record_id, payload=payload)


@router.post("/corrections/{correction_id}/approve")
async def approve(business_id: str, correction_id: str, payload: svc.DecisionIn, user=Depends(get_current_user)):
    return await svc.run(user, business_id, "approve", correction_id=correction_id, payload=payload)


@router.post("/corrections/{correction_id}/reject")
async def reject(business_id: str, correction_id: str, payload: svc.DecisionIn, user=Depends(get_current_user)):
    return await svc.run(user, business_id, "reject", correction_id=correction_id, payload=payload)


@router.post("/corrections/{correction_id}/withdraw")
async def withdraw(business_id: str, correction_id: str, payload: svc.DecisionIn, user=Depends(get_current_user)):
    return await svc.run(user, business_id, "withdraw", correction_id=correction_id, payload=payload)



class MonthConfirmIn(BaseModel):
    expected_unapproved: int = Field(ge=0)


class MonthReopenIn(BaseModel):
    reason: str


async def _month_operation(user, business_id, month, operation, payload=None):
    employee_scope = None
    if operation != 'status':
        ws._require_attendance_admin(user)
    else:
        employee_scope = ws._require_route_read(user, 'attendance')
    await ws._clock_business(user, business_id)
    tenant = ws.upload_svc._tenant(user)
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            await ws.upload_svc._require_business(conn, tenant, business_id)
            if operation == 'confirm':
                return await month_close.confirm(conn, tenant, business_id, month, user, payload.expected_unapproved)
            if operation == 'reopen':
                return await month_close.reopen(conn, tenant, business_id, month, user, payload.reason)
            return await month_close.month_status(conn, tenant, business_id, month, employee_scope=employee_scope)
    finally:
        await conn.close()


@router.get('/month-close')
async def get_month_close(business_id: str, month: str, user=Depends(get_current_user)):
    return await _month_operation(user, business_id, month, 'status')


@router.post('/month-close/{month}/confirm')
async def confirm_month(business_id: str, month: str, payload: MonthConfirmIn, user=Depends(get_current_user)):
    return await _month_operation(user, business_id, month, 'confirm', payload)


@router.post('/month-close/{month}/reopen')
async def reopen_month(business_id: str, month: str, payload: MonthReopenIn, user=Depends(get_current_user)):
    return await _month_operation(user, business_id, month, 'reopen', payload)


@router.get('/anomalies')
async def get_anomalies(business_id: str, month: str, user=Depends(get_current_user)):
    from app.services.obys_attendance_anomalies import detect
    scope = ws._require_route_read(user, 'attendance')
    await ws._clock_business(user, business_id)
    tenant = ws.upload_svc._tenant(user)
    conn = await ws.upload_svc._connect()
    try:
        async with conn.transaction():
            await ws.upload_svc._require_business(conn, tenant, business_id)
            return await detect(conn, business_id, month, employee_email=scope)
    finally:
        await conn.close()
