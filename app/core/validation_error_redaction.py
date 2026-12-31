"""Redact request validation details before returning them to clients."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

# Prefixes correspond to credential and authentication routers mounted in main.
SENSITIVE_PREFIXES = (
    "/api/v1/admin/server-secrets",
    "/api/v1/admin/managed-keys",
    "/api/v1/agent-vault",
    "/api/v1/user/api-keys",
    "/api/v1/llm-keys",
    "/api/v1/llm-admin/keys",
    "/api/v1/auth",
    "/api/v1/settings/auth-keys",
    "/api/v1/e2e/credentials",
    "/api/v1/internal/service-token",
    "/api/v1/integrations/clobe",
    "/api/v1/google-sheets/credentials",
    "/api/v1/authenticated-site-collector/accounts",
    "/api/v1/automation-drafts",
    "/api/v1/yeoljeong-finance/bank-accounts",
    "/api/v1/yeoljeong-finance/accounts",
    "/api/v1/yeoljeong-finance/contracts/signing",
    "/api/v1/yeoljeong-finance/employees/invites",
    "/api/v1/browser-bridge/sessions/register",
    "/api/v1/browser-tasks",
    "/api/v1/kakao-bot/agent/register",
    "/api/v1/kakao-bot/agent/token",
    "/api/v1/kakao-bot/msgbot",
)


def _fixed_detail() -> list[dict]:
    return [{"type": "invalid_request", "loc": ["body"], "msg": "요청 형식을 확인해 주세요."}]


def _sensitive_path(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in SENSITIVE_PREFIXES)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    try:
        if _sensitive_path(request.url.path):
            detail = _fixed_detail()
        else:
            detail = [
                {key: error[key] for key in ("type", "loc", "msg") if key in error}
                for error in exc.errors()
            ]
        return JSONResponse(status_code=422, content={"detail": detail})
    except Exception:  # noqa: BLE001 - never expose validation-handler failures
        return JSONResponse(status_code=422, content={"detail": _fixed_detail()})


def register_validation_error_handler(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, validation_error_handler)
