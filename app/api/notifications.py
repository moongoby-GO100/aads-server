"""OHVIS app notification endpoints."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.services import push_notifications, web_push_keys

router = APIRouter(prefix="/notifications", tags=["notifications"])


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    expirationTime: int | None = None
    keys: dict[str, str] = Field(default_factory=dict)


class PushSubscriptionBody(BaseModel):
    subscription: PushSubscriptionRequest
    application_server_key: str | None = None
    replaced_endpoint: str | None = None


@router.get("/vapid-public-key")
async def get_vapid_public_key() -> dict[str, Any]:
    return await web_push_keys.current_public_key_info()


@router.post("/push-subscriptions", status_code=201)
async def save_push_subscription(
    body: PushSubscriptionBody,
    user_agent: str = Header("", alias="User-Agent"),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    replaced_endpoint = body.replaced_endpoint
    if replaced_endpoint is not None:
        replaced_endpoint = replaced_endpoint.strip()
        if not replaced_endpoint or len(replaced_endpoint) > 2048:
            raise HTTPException(status_code=400, detail="invalid_replaced_endpoint")
    try:
        saved = await push_notifications.upsert_subscription(
            current_user=current_user,
            subscription=body.subscription.model_dump(by_alias=True),
            user_agent=user_agent,
            application_server_key=body.application_server_key,
            replaced_endpoint=replaced_endpoint,
        )
    except push_notifications.PushKeyMismatch:
        raise HTTPException(status_code=409, detail={"code": "push_key_mismatch"}) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    replaced = saved.pop("replaced", False)
    return {"ok": True, "subscription": saved, "replaced": replaced}


@router.delete("/push-subscriptions")
async def delete_push_subscription(
    body: PushSubscriptionBody,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    endpoint = body.subscription.endpoint
    disabled = await push_notifications.disable_subscription(
        current_user=current_user,
        endpoint=endpoint,
    )
    return {"ok": True, "disabled": disabled}


@router.post("/push-test")
async def send_push_test(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    result = await push_notifications.send_web_push_to_user(
        tenant_id=current_user.get("tenant_id"),
        user_id=str(current_user.get("user_id")),
        payload={
            "title": "오비스",
            "body": "앱 알림이 연결되었습니다.",
            "url": "/chat",
            "tag": "ohvis-push-test",
            "data": {"event": "push_test"},
        },
    )
    return {"ok": True, "result": result}
