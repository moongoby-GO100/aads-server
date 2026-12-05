"""
Common media generation service for image, image edit, and video jobs.

The service keeps the legacy image response shape while recording every media
request through the shared media_generation_jobs contract when the DB pool is
available. Video providers are intentionally graceful at P0: unsupported or
unconfigured adapters return structured job errors instead of raising.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

import httpx
import logging

from app.core.subscription_image import (
    IMAGE_CLI_TIMEOUT,
    IMAGE_LEASE_WAIT,
    IMAGE_MAX_BYTES,
    IMAGE_MAX_EDGE,
    IMAGE_MAX_PIXELS,
    IMAGE_PROMPT_MAX_BYTES,
    IMAGE_RELAY_ERRORS,
    SUBSCRIPTION_IMAGE_MODELS,
    SUBSCRIPTION_IMAGE_PATH,
    SubscriptionImageError,
)

try:
    from app.config import settings as app_settings
except Exception:
    app_settings = SimpleNamespace(OPENAI_API_KEY="", GOOGLE_API_KEY="")

logger = logging.getLogger(__name__)

IMAGE_MODELS = (
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2",
    "gpt-image-1",
    "dall-e-3",
    "nano-banana-2",
    "imagen-4.0-generate-001",
    "imagen-4.0-fast-generate-001",
    "imagen-4.0-ultra-generate-001",
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image-preview",
    "gemini-3-pro-image-preview",
    "kling-v1",
    "kling-v1-5",
    "kling-v2",
    "kling-v2-1",
    "kling-v2-new",
    "genspark-image-ui",
    *SUBSCRIPTION_IMAGE_MODELS,
)
VIDEO_MODELS = (
    "sora-2",
    "sora-2-pro",
    "veo-3.1-generate-preview",
    "kling-2.0",
    "kling-v1",
    "kling-v1-5",
    "kling-v1-6",
    "kling-v2",
    "kling-v2-1",
    "kling-v2-5",
    "kling-v3",
    "genspark-video-ui",
)
LLM_ROUTING_MODELS = (
    "gpt-5.5",
    "claude-opus-4-8",
    "gemini-3.1-pro-preview",
)

TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}
VALID_JOB_KINDS = {"image", "edit_image", "video", "music", "model_3d"}
VALID_JOB_STATUSES = {"queued", "running", "succeeded", "failed", "cancelled"}


def _is_imagen_4_model(model_id: str) -> bool:
    return str(model_id or "").strip().lower().startswith("imagen-4.0-")


# OpenAI 이미지 모델. gpt-image-2.5 계열(flare/sunburst)은 images.generate 와
# images.edit(레퍼런스 이미지) 를 모두 지원하지만 input_fidelity 파라미터는 받지 않는다.
OPENAI_IMAGE_MODELS = {
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2",
    "gpt-image-1",
    "dall-e-3",
}
# 레퍼런스 이미지(images.edit) 를 받을 수 있는 모델. dall-e-3 는 edit 미지원.
OPENAI_IMAGE_EDIT_MODELS = {
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2",
    "gpt-image-1",
}
# input_fidelity 를 받는 모델만 별도로 둔다 — 2.5 계열에 넣으면 400 이 난다.
OPENAI_INPUT_FIDELITY_MODELS = {"gpt-image-1", "gpt-image-2"}


def _is_openai_image_model(model_id: str) -> bool:
    return str(model_id or "").strip().lower() in OPENAI_IMAGE_MODELS


def _canonical_media_model_id(model_id: str) -> str:
    normalized = str(model_id or "").strip().lower()
    aliases = {
        "nano-banana-2": "gemini-3.1-flash-image-preview",
        "nano_banana_2": "gemini-3.1-flash-image-preview",
        "nano banana 2": "gemini-3.1-flash-image-preview",
        "gemini-image-proxy": "gemini-3.1-flash-image-preview",
        "gemini-3.1-pro-image-preview": "gemini-3-pro-image-preview",
        "gemini-3.1-pro-preview-image": "gemini-3-pro-image-preview",
        "gemini-3-pro-image": "gemini-3-pro-image-preview",
        # GPT Image 2.5 — 버전만 지정하면 기본 변형(flare)으로 보낸다.
        "gpt-image-2.5": "gpt-image-2.5-flare",
        "gpt-image-2-5": "gpt-image-2.5-flare",
        "gpt image 2.5": "gpt-image-2.5-flare",
        "gpt-image-2.5-flare-2026-09-08": "gpt-image-2.5-flare",
        "gpt-image-2.5-sunburst-2026-09-08": "gpt-image-2.5-sunburst",
        "genspark": "genspark-image-ui",
        "genspark-ui": "genspark-image-ui",
        "genspark_image_ui": "genspark-image-ui",
        "genspark-video": "genspark-video-ui",
        "genspark_video_ui": "genspark-video-ui",
    }
    if normalized in SUBSCRIPTION_IMAGE_MODELS:
        return normalized
    return aliases.get(normalized, str(model_id or "").strip())


@dataclass(frozen=True)
class MediaRoute:
    kind: str
    provider: str
    model_id: str
    configured: bool
    supported: bool
    enabled: bool = True
    availability: str = "available"
    source: str = "fallback"
    reason: str = ""


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def _as_json(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, default=_json_default)


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if value is None:
        return {}
    try:
        return dict(value)
    except (TypeError, ValueError):
        return {}


def _app_static_dir() -> Path:
    configured = os.getenv("AADS_MEDIA_STATIC_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "static"


def _safe_job_filename(job_id: str, ext: str) -> str:
    safe_job_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(job_id or "media"))
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{safe_job_id}{safe_ext}"


def _is_public_http_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        pass
    if host.lower() in {"localhost"} or host.lower().endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    resolved = {info[4][0] for info in infos if info and info[4]}
    if not resolved:
        return False
    try:
        return all(ipaddress.ip_address(addr).is_global for addr in resolved)
    except ValueError:
        return False


MAX_EDIT_INPUT_BYTES = 20 * 1024 * 1024
EDIT_URL_TIMEOUT_SECONDS = 20.0
EDIT_URL_MAX_REDIRECTS = 3
EDIT_QUALITIES = ("low", "medium", "high", "auto")
_INLINE_DATA_KEYS = ("image_data", "mask_data")


class InvalidEditInput(ValueError):
    """edit_image 입력이 잘못됨 (INVALID_INPUT 으로 보고)."""


_REQUEST_ID_RE = re.compile(r"\breq_[A-Za-z0-9]+")
_SAFETY_VIOLATIONS_RE = re.compile(r"safety_violations=\[([^\]]*)\]")
_GEMINI_SAFETY_TOKENS = ("SAFETY", "PROHIBITED", "BLOCKLIST", "SPII")


class GeminiSafetyBlocked(ValueError):
    """Gemini 가 안전 사유(finish_reason/block_reason)로 이미지를 내지 않음."""

    def __init__(self, message: str, *, reason: str = ""):
        super().__init__(message)
        self.reason = reason


def _gemini_safety_reason(value: Any) -> str:
    """finish_reason/block_reason 값이 안전 차단이면 그 이름을, 아니면 빈 문자열."""
    if value is None:
        return ""
    name = str(getattr(value, "name", None) or value).rsplit(".", 1)[-1].upper()
    return name if any(token in name for token in _GEMINI_SAFETY_TOKENS) else ""


def _classify_provider_exception(exc: BaseException) -> tuple[str, dict[str, Any]]:
    """안전필터 거부(OpenAI/Gemini)는 MODERATION_BLOCKED, 그 외는 PROVIDER_UNAVAILABLE.

    프롬프트·이미지 원문은 metadata 에 넣지 않는다(카테고리/단계/요청 ID 만).
    """
    if isinstance(exc, GeminiSafetyBlocked):
        extra_gemini: dict[str, Any] = {"provider_error_code": "gemini_safety_blocked"}
        if exc.reason:
            extra_gemini["moderation_categories"] = [exc.reason[:40]]
        return "MODERATION_BLOCKED", extra_gemini
    if isinstance(exc, SubscriptionImageError):
        return exc.code, {}
    body = getattr(exc, "body", None)
    err: Mapping[str, Any] = {}
    if isinstance(body, Mapping):
        inner = body.get("error")
        err = inner if isinstance(inner, Mapping) else body
    message = str(exc)
    code = str(getattr(exc, "code", None) or err.get("code") or "")
    if not (
        code == "moderation_blocked"
        or "moderation_blocked" in message
        or "safety system" in message.lower()
    ):
        return "PROVIDER_UNAVAILABLE", {}

    extra: dict[str, Any] = {"provider_error_code": "moderation_blocked"}
    details = err.get("moderation_details")
    details = details if isinstance(details, Mapping) else {}
    stage = err.get("moderation_stage") or details.get("moderation_stage") or details.get("stage")
    if stage:
        extra["moderation_stage"] = str(stage)[:40]
    raw_categories = details.get("categories") or err.get("safety_violations")
    if isinstance(raw_categories, str):
        raw_categories = [raw_categories]
    if not raw_categories:
        found = _SAFETY_VIOLATIONS_RE.search(message)
        raw_categories = [c.strip() for c in found.group(1).split(",")] if found else []
    categories = [str(c)[:40] for c in raw_categories if isinstance(c, (str, int)) and str(c)]
    if categories:
        extra["moderation_categories"] = categories[:10]
    request_id = getattr(exc, "request_id", None)
    if not request_id:
        found_id = _REQUEST_ID_RE.search(message)
        request_id = found_id.group(0) if found_id else None
    if request_id:
        extra["provider_request_id"] = str(request_id)[:80]
    return "MODERATION_BLOCKED", extra


def _sniff_image_ext(body: bytes) -> str | None:
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if body.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return ".webp"
    return None


def _decode_inline_image(data: str, *, label: str) -> tuple[bytes, str]:
    text = str(data or "").strip()
    if text.startswith("data:"):
        header, sep, payload = text.partition(",")
        if not sep:
            raise InvalidEditInput(f"{label}: malformed data URL")
        meta = header[5:].split(";")
        mime = meta[0].strip().lower()
        if not mime.startswith("image/"):
            raise InvalidEditInput(f"{label}: data URL MIME must be image/*")
        if "base64" not in [m.strip().lower() for m in meta[1:]]:
            raise InvalidEditInput(f"{label}: data URL must be base64")
        text = payload
    text = re.sub(r"\s+", "", text)
    if not text:
        raise InvalidEditInput(f"{label}: empty image data")
    if len(text) * 3 // 4 > MAX_EDIT_INPUT_BYTES + 3:
        raise InvalidEditInput(f"{label}: exceeds {MAX_EDIT_INPUT_BYTES} bytes")
    try:
        body = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise InvalidEditInput(f"{label}: invalid base64") from exc
    if len(body) > MAX_EDIT_INPUT_BYTES:
        raise InvalidEditInput(f"{label}: exceeds {MAX_EDIT_INPUT_BYTES} bytes")
    ext = _sniff_image_ext(body)
    if not ext:
        raise InvalidEditInput(f"{label}: not a PNG/JPEG/WEBP image")
    return body, ext


async def _fetch_image_url(url: str, *, label: str) -> tuple[bytes, str]:
    current = str(url or "").strip()
    async with httpx.AsyncClient(timeout=EDIT_URL_TIMEOUT_SECONDS, follow_redirects=False) as client:
        for _hop in range(EDIT_URL_MAX_REDIRECTS + 1):
            if not await asyncio.to_thread(_is_public_http_url, current):
                raise InvalidEditInput(f"{label}: URL is not a public http(s) address")
            async with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise InvalidEditInput(f"{label}: redirect without location")
                    current = str(httpx.URL(current).join(location))
                    continue
                if response.status_code != 200:
                    raise InvalidEditInput(f"{label}: fetch failed with HTTP {response.status_code}")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_EDIT_INPUT_BYTES:
                    raise InvalidEditInput(f"{label}: exceeds {MAX_EDIT_INPUT_BYTES} bytes")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_EDIT_INPUT_BYTES:
                        raise InvalidEditInput(f"{label}: exceeds {MAX_EDIT_INPUT_BYTES} bytes")
                    chunks.append(chunk)
                body = b"".join(chunks)
                ext = _sniff_image_ext(body)
                if not ext:
                    raise InvalidEditInput(f"{label}: not a PNG/JPEG/WEBP image")
                return body, ext
    raise InvalidEditInput(f"{label}: too many redirects")


def _redact_inline_refs(refs: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(refs)
    for key in _INLINE_DATA_KEYS:
        if out.get(key):
            out[key] = f"<inline {len(str(out[key]))} chars>"
    return out


def _normalize_quality(quality: Any) -> str | None:
    value = str(quality or "").strip().lower()
    if not value:
        return None
    if value not in EDIT_QUALITIES:
        raise InvalidEditInput(f"quality must be one of {', '.join(EDIT_QUALITIES)}")
    return value


def _secret_value(settings_obj: Any, name: str) -> str:
    value = getattr(settings_obj, name, "") or ""
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:
            return ""
    return str(value or "")


def _sanitize_prompt(prompt: str) -> str:
    text = str(prompt or "")[:1000]
    text = re.sub(r"\b(brand|logo|trademark|celebrity|famous)\b", "", text, flags=re.I)
    text = " ".join(text.split())
    return text or "digital art, clean background"


def _normalize_job_row(row: Any) -> dict[str, Any]:
    if not row:
        return {}
    if isinstance(row, Mapping):
        data = dict(row)
    else:
        try:
            data = dict(row)
        except Exception:
            data = {key: row[key] for key in getattr(row, "keys", lambda: [])()}
    for key in ("input_refs", "result_metadata"):
        value = data.get(key)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = {}
            data[key] = parsed if isinstance(parsed, dict) else {}
        elif value is None:
            data[key] = {}
    return data


def _public_job(job: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(job)
    for key in ("created_at", "updated_at", "completed_at"):
        value = data.get(key)
        if isinstance(value, (datetime, date)):
            data[key] = value.isoformat()
    return data


class MediaGenerationService:
    def __init__(
        self,
        *,
        settings_obj: Any = app_settings,
        pool_provider: Callable[[], Any] | None = None,
        output_dir: str | Path | None = None,
    ) -> None:
        self.settings = settings_obj
        self._pool_provider = pool_provider
        self.output_dir = Path(
            output_dir or os.getenv("AADS_MEDIA_OUTPUT_DIR", "/tmp/aads-media")
        )

    @staticmethod
    def recognize_model(model_id: str) -> dict[str, str]:
        model = _canonical_media_model_id(model_id)
        lowered = model.lower()
        if _is_openai_image_model(lowered):
            return {"kind": "image", "provider": "openai", "model_id": model}
        if lowered in SUBSCRIPTION_IMAGE_MODELS:
            return {"kind": "image", "provider": SUBSCRIPTION_IMAGE_MODELS[lowered], "model_id": lowered}
        if _is_imagen_4_model(lowered):
            return {"kind": "image", "provider": "google", "model_id": model}
        if lowered in {"gemini-3.1-flash-image-preview", "gemini-3-pro-image-preview", "gemini-2.5-flash-image"}:
            return {"kind": "image", "provider": "gemini", "model_id": model}
        if lowered in {"sora-2", "sora-2-pro"}:
            return {"kind": "video", "provider": "openai", "model_id": model}
        if lowered == "veo-3.1-generate-preview":
            return {"kind": "video", "provider": "google", "model_id": model}
        if lowered.startswith("kling-") or lowered.startswith("kling-v"):
            return {"kind": "video", "provider": "kling", "model_id": model}
        if lowered == "genspark-image-ui":
            return {"kind": "image", "provider": "genspark_ui", "model_id": model}
        if lowered == "genspark-video-ui":
            return {"kind": "video", "provider": "genspark_ui", "model_id": model}
        if lowered == "gpt-5.5":
            return {"kind": "llm", "provider": "codex", "model_id": model}
        if lowered == "claude-opus-4-8":
            return {"kind": "llm", "provider": "anthropic", "model_id": model}
        if lowered == "gemini-3.1-pro-preview":
            return {"kind": "llm", "provider": "gemini", "model_id": model}
        return {"kind": "", "provider": "", "model_id": model}

    def _get_pool_or_none(self) -> Any | None:
        try:
            if self._pool_provider is not None:
                return self._pool_provider()
            from app.core.db_pool import get_pool

            return get_pool()
        except Exception:
            return None

    async def _fetch_model_route(self, model_id: str) -> dict[str, Any] | None:
        pool = self._get_pool_or_none()
        if not pool or not model_id:
            return None
        try:
            async with pool.acquire() as conn:
                select_columns = """
                    provider, model_id, execution_model_id,
                    metadata->>'execution_backend' AS execution_backend,
                    is_active, is_selectable, is_executable,
                    verification_status, metadata, capabilities
                """
                row = await conn.fetchrow(
                    f"""
                    SELECT {select_columns}
                    FROM llm_models
                    WHERE (model_id = $1 OR execution_model_id = $1)
                    ORDER BY updated_at DESC NULLS LAST, id DESC
                    LIMIT 1
                    """,
                    model_id,
                )
                if row:
                    return _normalize_job_row(row)

                if _is_imagen_4_model(model_id):
                    row = await conn.fetchrow(
                        f"""
                        SELECT {select_columns}
                        FROM llm_models
                        WHERE provider = 'google'
                          AND (
                              capabilities->>'prefix_family' = 'imagen-4.0-*'
                              OR model_id LIKE 'imagen-4.0-%'
                          )
                        ORDER BY CASE WHEN model_id = 'imagen-4.0-generate-001' THEN 0 ELSE 1 END,
                                 is_active DESC, is_executable DESC,
                                 updated_at DESC NULLS LAST, id DESC
                        LIMIT 1
                        """
                    )
                    if row:
                        data = _normalize_job_row(row)
                        data["matched_by_prefix"] = True
                        data["requested_model_id"] = model_id
                        return data
                return None
        except Exception:
            return None

    async def _fetch_default_route(self, kind: str) -> dict[str, Any] | None:
        pool = self._get_pool_or_none()
        if not pool:
            return None
        route_key = str(kind or "").strip()
        if not route_key:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT pref.route_key, pref.provider, pref.model_id,
                           pref.display_order, pref.is_enabled, pref.is_default,
                           pref.notes, pref.updated_at, pref.updated_by,
                           models.execution_model_id,
                           models.metadata->>'execution_backend' AS execution_backend,
                           models.is_active, models.is_selectable, models.is_executable,
                           models.verification_status, models.metadata, models.capabilities
                    FROM model_routing_preferences AS pref
                    LEFT JOIN llm_models AS models
                      ON models.provider = pref.provider
                     AND (models.model_id = pref.model_id OR models.execution_model_id = pref.model_id)
                    WHERE pref.route_key = $1
                      AND ($1 <> 'image' OR pref.is_default OR pref.model_id <> ALL($2::text[]))
                    ORDER BY pref.is_default DESC, pref.is_enabled DESC,
                             pref.display_order ASC, pref.updated_at DESC NULLS LAST
                    LIMIT 1
                    """,
                    route_key,
                    list(SUBSCRIPTION_IMAGE_MODELS),
                )
                return _normalize_job_row(row) if row else None
        except Exception:
            return None

    async def _fetch_route_preference(
        self,
        route_key: str,
        provider: str,
        model_id: str,
    ) -> dict[str, Any] | None:
        pool = self._get_pool_or_none()
        route_key = str(route_key or "").strip()
        provider = str(provider or "").strip().lower()
        model_id = _canonical_media_model_id(model_id or "")
        if not pool or not route_key or not provider or not model_id:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT pref.route_key, pref.provider, pref.model_id,
                           pref.display_order, pref.is_enabled, pref.is_default,
                           pref.notes, pref.updated_at, pref.updated_by,
                           models.execution_model_id,
                           models.metadata->>'execution_backend' AS execution_backend,
                           models.is_active, models.is_selectable, models.is_executable,
                           models.verification_status, models.metadata, models.capabilities
                    FROM model_routing_preferences AS pref
                    LEFT JOIN llm_models AS models
                      ON models.provider = pref.provider
                     AND (models.model_id = pref.model_id OR models.execution_model_id = pref.model_id)
                    WHERE pref.route_key = $1
                      AND pref.provider = $2
                      AND (
                            pref.model_id = $3
                         OR ($2 = 'google' AND $3 LIKE 'imagen-4.0-%' AND pref.model_id LIKE 'imagen-4.0-%')
                      )
                    ORDER BY CASE WHEN pref.model_id = $3 THEN 0 ELSE 1 END,
                             pref.is_default DESC, pref.display_order ASC,
                             pref.updated_at DESC NULLS LAST
                    LIMIT 1
                    """,
                    route_key,
                    provider,
                    model_id,
                )
                return _normalize_job_row(row) if row else None
        except Exception:
            return None

    def _provider_configured(self, provider: str) -> bool:
        normalized = str(provider or "").lower()
        if normalized in {"pc_local", "local_pc", "local", "ceo_pc", "pc_agent"}:
            return True
        if normalized in {"genspark_ui", "genspark", "genspark_web"}:
            return True
        if normalized in SUBSCRIPTION_IMAGE_MODELS.values():
            from app.services.model_selector import _load_relay_shared_secret

            return bool(_load_relay_shared_secret())
        if normalized == "openai":
            return bool(_secret_value(self.settings, "OPENAI_API_KEY"))
        if normalized == "google":
            return bool(_secret_value(self.settings, "GOOGLE_API_KEY"))
        if normalized == "gemini":
            return bool(
                os.getenv("LITELLM_BASE_URL")
                or os.getenv("LITELLM_MASTER_KEY")
                or _secret_value(self.settings, "GOOGLE_API_KEY")
            )
        if normalized == "kling":
            return bool(
                os.getenv("KLING_ACCESS_KEY")
                and os.getenv("KLING_SECRET_KEY")
            )
        return False

    async def _kling_configured(self) -> bool:
        access_key, secret_key = await self._get_kling_credentials()
        return bool(access_key and secret_key)

    def _default_model_for(self, kind: str, provider: str | None = None) -> str:
        if provider in {"genspark_ui", "genspark", "genspark_web"}:
            return "genspark-image-ui" if kind == "image" else "genspark-video-ui"
        if kind == "video":
            if provider == "google":
                return "veo-3.1-generate-preview"
            return "sora-2"
        if provider == "openai":
            return "gpt-image-2"
        if provider == "gemini":
            return "gemini-3.1-flash-image-preview"
        return "imagen-4.0-generate-001"

    @staticmethod
    def _demoted_by_discovery_review_only(row: Mapping[str, Any] | None) -> bool:
        """디스커버리 동기화가 '관리자 검토 필요' 로만 내린 행인지 판정한다.

        llm_models 는 채팅 LLM 기준으로 갱신된다. model_registry 의
        _is_auto_executable_discovered 는 제외 토큰에 'image' 를 두고 있어,
        이름에 image 가 든 모델은 동기화가 돌 때마다
        is_selectable=false / verification_status=review_required 로 강등된다.
        그 강등의 뜻은 "이 이미지 모델을 쓰지 마라" 가 아니라
        "채팅 모델 목록에 올리지 마라" 다. 그런데 이미지 생성 라우팅이 같은
        플래그를 보고 있어서, 2026-09-15 배포 중 동기화 한 번에
        gpt-image-2.5-* 가 통째로 죽었다(MODEL_DISABLED).

        운영자가 의도적으로 끈 행(verification_status=disabled_billing_depleted,
        metadata.disabled=true)과는 반드시 구분한다 — 그쪽은 계속 막아야 한다.
        """
        if not row:
            return False
        metadata = _as_dict(row.get("metadata"))
        return (
            row.get("verification_status") == "review_required"
            and metadata.get("requires_admin_review") is True
            and metadata.get("model_source") == "discovery"
            and metadata.get("disabled") is not True
        )

    @staticmethod
    def _db_route_enabled(row: Mapping[str, Any] | None) -> bool:
        if not row:
            return True
        metadata = _as_dict(row.get("metadata"))
        if metadata.get("disabled") is True:
            return False
        # llm_models 는 챗 모델 레지스트리와 미디어 라우트 표를 겸한다. 챗 디스커버리
        # (model_registry._is_auto_executable_discovered) 는 모델 id 에 'image' 가 들어가면
        # 자동 실행 대상에서 제외해 is_selectable=False / verification_status='review_required'
        # 로 되돌린다 — 챗 기준으로는 맞지만 이미지 모델에는 의미가 없다. 그래서 동기화가
        # 돌 때마다 gpt-image-* 라우트가 죽었다 (2026-09-15, 수동 활성화가 배포 중 디스커버리로
        # 되돌아가 NTV2 생성이 'Bearer provider key required' 로 실패).
        # 미디어 어댑터가 직접 지원하는 이미지 모델이면 이 자동 제외만 무시한다.
        # 운영자가 명시적으로 끈 경우(metadata.disabled, disabled_billing_depleted 등)는 그대로 존중한다.
        auto_excluded_image_model = (
            str(row.get("verification_status") or "") == "review_required"
            and metadata.get("model_source") == "discovery"
            and _is_openai_image_model(str(row.get("model_id") or ""))
        )
        if auto_excluded_image_model:
            return True
        if row.get("is_enabled") is False:
            return False
        if row.get("is_selectable") is False:
            return False
        return True

    @staticmethod
    def _db_route_note(row: Mapping[str, Any] | None) -> str:
        if not row:
            return ""
        metadata = _as_dict(row.get("metadata"))
        return str(
            row.get("notes")
            or metadata.get("routing_note")
            or metadata.get("availability_note")
            or metadata.get("discovery_requirement")
            or row.get("verification_status")
            or ""
        ).strip()

    async def resolve_route(
        self,
        kind: str,
        *,
        model_id: str | None = None,
        provider: str | None = None,
    ) -> MediaRoute:
        normalized_kind = "image" if kind == "edit_image" else str(kind or "").strip()
        requested_model = _canonical_media_model_id(model_id or "")
        requested_provider = str(provider or "").strip().lower()
        if requested_model in SUBSCRIPTION_IMAGE_MODELS:
            subscription_provider = SUBSCRIPTION_IMAGE_MODELS[requested_model]
            route_pref = await self._fetch_route_preference(kind, subscription_provider, requested_model)
            enabled = self._db_route_enabled(route_pref)
            supported = kind == "image" and requested_provider in {"", subscription_provider}
            configured = self._provider_configured(subscription_provider)
            availability, reason = "available", ""
            if not enabled:
                availability, reason = "disabled", "이미지 라우팅 설정에서 이 구독 모델이 비활성화되어 있습니다."
            elif not supported:
                availability, reason = "adapter_unavailable", "이 구독 모델은 지정된 공급자의 이미지 생성 전용입니다."
            elif not configured:
                availability, reason = "not_configured", IMAGE_RELAY_ERRORS["NOT_CONFIGURED"]
            return MediaRoute(kind, subscription_provider, requested_model, configured, supported,
                              enabled, availability, "explicit", reason)
        explicit_request = bool(requested_model or requested_provider)
        source = "explicit" if explicit_request else "fallback"
        enabled = True
        route_note = ""

        local_item: dict[str, Any] | None = None
        local_provider_requested = requested_provider in {"pc_local", "local_pc", "local", "ceo_pc", "pc_agent"}
        genspark_provider_requested = requested_provider in {"genspark_ui", "genspark", "genspark_web"}
        try:
            from app.services.local_model_manager import LOCAL_PROVIDER_ALIASES, local_model_manager

            local_provider_requested = requested_provider in LOCAL_PROVIDER_ALIASES
            if local_provider_requested or requested_model:
                local_item = local_model_manager.resolve_media_model(
                    kind=normalized_kind,
                    model_id=requested_model,
                    provider=requested_provider,
                )
        except Exception:
            local_item = None

        if local_item:
            requested_provider = "pc_local"
            requested_model = str(local_item.get("model") or requested_model).strip()
            source = "local_queue"
        elif local_provider_requested:
            return MediaRoute(
                kind=kind,
                provider="pc_local",
                model_id=requested_model or normalized_kind,
                configured=True,
                supported=False,
                enabled=True,
                availability="queued_model_not_found",
                source="local_queue",
                reason="requested local model is not present in scripts/local_model_install_queue.json",
            )

        db_route = await self._fetch_model_route(requested_model) if requested_model and not local_item else None
        if db_route:
            requested_provider = str(requested_provider or db_route.get("provider") or "").strip().lower()
            if not db_route.get("matched_by_prefix"):
                requested_model = str(
                    db_route.get("execution_model_id") or db_route.get("model_id") or requested_model
                ).strip()
            enabled = self._db_route_enabled(db_route)
            if not enabled and self._demoted_by_discovery_review_only(db_route):
                # 채팅 레지스트리 기준 강등일 뿐이므로 미디어 라우팅은 통과시킨다.
                # 실제 실행 가능 여부는 아래 _route_supported + _provider_configured 가 판정한다.
                enabled = True
                route_note = ""
            else:
                route_note = self._db_route_note(db_route)
        elif not explicit_request:
            default_route = await self._fetch_default_route(str(kind or "").strip() or normalized_kind)
            if default_route:
                requested_provider = str(default_route.get("provider") or "").strip().lower()
                requested_model = str(
                    default_route.get("execution_model_id")
                    or default_route.get("model_id")
                    or ""
                ).strip()
                enabled = self._db_route_enabled(default_route)
                route_note = self._db_route_note(default_route)
                source = "db_default"

        inferred = self.recognize_model(requested_model)
        if not requested_provider:
            requested_provider = inferred.get("provider", "")
        if not requested_model and normalized_kind == "image" and not requested_provider:
            if _secret_value(self.settings, "GOOGLE_API_KEY"):
                requested_provider = "google"
            elif _secret_value(self.settings, "OPENAI_API_KEY"):
                requested_provider = "openai"

        if not requested_model:
            requested_model = self._default_model_for(normalized_kind, requested_provider or None)
            inferred = self.recognize_model(requested_model)
            requested_provider = requested_provider or inferred.get("provider", "")

        if requested_provider in {"local", "local_pc", "ceo_pc", "pc_agent"}:
            requested_provider = "pc_local"
        if requested_provider in {"genspark", "genspark_web"}:
            requested_provider = "genspark_ui"
        if not requested_provider:
            requested_provider = "google" if _secret_value(self.settings, "GOOGLE_API_KEY") else "openai"
        if genspark_provider_requested and requested_model not in {"genspark-image-ui", "genspark-video-ui"}:
            requested_model = self._default_model_for(normalized_kind, "genspark_ui")

        route_pref = await self._fetch_route_preference(
            str(kind or "").strip() or normalized_kind,
            requested_provider,
            requested_model,
        )
        if route_pref:
            if not self._demoted_by_discovery_review_only(route_pref):
                enabled = enabled and self._db_route_enabled(route_pref)
                route_note = route_note or self._db_route_note(route_pref)

        configured = self._provider_configured(requested_provider)
        if requested_provider == "kling" and not configured:
            configured = await self._kling_configured()
        supported = self._route_supported(kind, requested_provider, requested_model)
        reason = ""
        if not enabled:
            reason = route_note or f"{requested_provider}:{requested_model} is disabled by DB routing configuration"
            availability = "disabled"
        elif not configured:
            reason = f"{requested_provider or 'provider'} credentials are not configured"
            availability = "not_configured"
        elif not supported:
            reason = f"{requested_provider}:{requested_model} is not available in the P0 adapter"
            availability = "adapter_unavailable"
        else:
            availability = "available"
        if (not explicit_request and kind == "image" and requested_model not in SUBSCRIPTION_IMAGE_MODELS
                and availability not in {"available", "disabled"}):
            for fallback_provider, fallback_model in (
                ("google", "imagen-4.0-generate-001"),
                ("google", "imagen-4.0-fast-generate-001"),
                ("google", "imagen-4.0-ultra-generate-001"),
                ("gemini", "gemini-3.1-flash-image-preview"),
                ("gemini", "gemini-2.5-flash-image"),
                ("gemini", "gemini-3-pro-image-preview"),
            ):
                if self._provider_configured(fallback_provider) and self._route_supported(
                    kind, fallback_provider, fallback_model
                ):
                    requested_provider = fallback_provider
                    requested_model = fallback_model
                    configured = True
                    supported = True
                    enabled = True
                    availability = "available"
                    source = "builtin_fallback"
                    reason = ""
                    break
        return MediaRoute(
            kind=kind,
            provider=requested_provider,
            model_id=requested_model,
            configured=configured,
            supported=supported,
            enabled=enabled,
            availability=availability,
            source=source,
            reason=reason,
        )

    def _route_supported(self, kind: str, provider: str, model_id: str) -> bool:
        model_id = _canonical_media_model_id(model_id)
        if model_id in SUBSCRIPTION_IMAGE_MODELS:
            return kind == "image" and provider == SUBSCRIPTION_IMAGE_MODELS[model_id]
        if kind == "image":
            if provider == "pc_local":
                return True
            if provider == "genspark_ui":
                return model_id == "genspark-image-ui"
            if provider == "kling":
                return model_id in {
                    "kling-v1",
                    "kling-v1-5",
                    "kling-v2",
                    "kling-v2-1",
                    "kling-v2-new",
                    "kling-2.0",
                }
            if provider == "gemini" and model_id in {
                "gemini-3.1-flash-image-preview",
                "gemini-3-pro-image-preview",
                "gemini-2.5-flash-image",
            }:
                return True
            return provider in {"openai", "google"} and (
                _is_openai_image_model(model_id)
                or _is_imagen_4_model(model_id)
            )
        if kind == "edit_image":
            if provider == "pc_local":
                return True
            if provider == "genspark_ui":
                return model_id == "genspark-image-ui"
            if provider == "gemini":
                return model_id in {
                    "gemini-3.1-flash-image-preview",
                    "gemini-3-pro-image-preview",
                    "gemini-2.5-flash-image",
                }
            return provider == "openai" and model_id in OPENAI_IMAGE_EDIT_MODELS
        if kind == "video":
            if provider == "pc_local":
                return True
            if provider == "genspark_ui":
                return model_id == "genspark-video-ui"
            if provider == "kling":
                return model_id in {
                    "kling-2.0",
                    "kling-v1",
                    "kling-v1-5",
                    "kling-v1-6",
                    "kling-v2",
                    "kling-v2-1",
                    "kling-v2-5",
                    "kling-v3",
                }
            return False
        if kind in {"music", "model_3d"}:
            return provider == "pc_local"
        return False

    async def _insert_job(
        self,
        *,
        kind: str,
        provider: str,
        model_id: str,
        prompt: str,
        input_refs: dict[str, Any] | None = None,
        status: str = "queued",
        requested_by: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in VALID_JOB_KINDS:
            raise ValueError(f"invalid media job kind: {kind}")
        if status not in VALID_JOB_STATUSES:
            raise ValueError(f"invalid media job status: {status}")
        job_id = f"media-{uuid.uuid4().hex[:16]}"
        fallback = {
            "id": None,
            "job_id": job_id,
            "kind": kind,
            "provider": provider,
            "model_id": model_id,
            "prompt": prompt,
            "input_refs": input_refs or {},
            "status": status,
            "result_uri": None,
            "result_path": None,
            "result_metadata": {},
            "error_message": None,
            "requested_by": requested_by,
            "session_id": session_id,
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
            "completed_at": None,
            "storage": "ephemeral",
        }
        pool = self._get_pool_or_none()
        if not pool:
            return fallback
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO media_generation_jobs (
                        job_id, kind, provider, model_id, prompt, input_refs, status,
                        requested_by, session_id, created_at, updated_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, NOW(), NOW())
                    RETURNING id, job_id, kind, provider, model_id, prompt, input_refs, status,
                              result_uri, result_path, result_metadata, error_message,
                              requested_by, session_id, created_at, updated_at, completed_at
                    """,
                    job_id,
                    kind,
                    provider,
                    model_id,
                    prompt,
                    _as_json(input_refs),
                    status,
                    requested_by,
                    session_id,
                )
                data = _normalize_job_row(row)
                data["storage"] = "db"
                return data
        except Exception as exc:
            fallback["storage_error"] = str(exc)
            return fallback

    async def update_job_status(
        self,
        job_id: str,
        status: str,
        *,
        result_uri: str | None = None,
        result_path: str | None = None,
        result_metadata: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_JOB_STATUSES:
            raise ValueError(f"invalid media job status: {status}")
        pool = self._get_pool_or_none()
        if not pool:
            return {
                "job_id": job_id,
                "status": status,
                "result_uri": result_uri,
                "result_path": result_path,
                "result_metadata": result_metadata or {},
                "error_message": error_message,
                "storage": "ephemeral",
            }
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    UPDATE media_generation_jobs
                    SET status = $2,
                        result_uri = COALESCE($3, result_uri),
                        result_path = COALESCE($4, result_path),
                        result_metadata = COALESCE($5::jsonb, result_metadata, '{}'::jsonb),
                        error_message = $6,
                        updated_at = NOW(),
                        completed_at = CASE
                            WHEN $2 = ANY($7::text[]) THEN COALESCE(completed_at, NOW())
                            ELSE completed_at
                        END
                    WHERE job_id = $1
                    RETURNING id, job_id, kind, provider, model_id, prompt, input_refs, status,
                              result_uri, result_path, result_metadata, error_message,
                              requested_by, session_id, created_at, updated_at, completed_at
                    """,
                    job_id,
                    status,
                    result_uri,
                    result_path,
                    _as_json(result_metadata),
                    error_message,
                    list(TERMINAL_STATUSES),
                )
                data = _normalize_job_row(row)
                data["storage"] = "db"
                return data
        except Exception as exc:
            return {"job_id": job_id, "status": status, "error": str(exc), "storage": "unavailable"}

    def _save_data_uri_media(
        self,
        *,
        job_id: str,
        data_uri: str,
        kind: str,
    ) -> dict[str, Any] | None:
        if not data_uri.startswith("data:") or "," not in data_uri:
            return None
        header, payload = data_uri.split(",", 1)
        if ";base64" not in header or not payload:
            return None

        content_type = header[5:].split(";", 1)[0] or "application/octet-stream"
        ext = mimetypes.guess_extension(content_type) or ".bin"
        body = base64.b64decode(payload, validate=True)

        static_root = _app_static_dir().resolve()
        media_dir = (static_root / "media" / "generated" / kind).resolve()
        media_dir.mkdir(parents=True, exist_ok=True)
        target = (media_dir / _safe_job_filename(job_id, ext)).resolve()
        target.relative_to(media_dir)
        target.write_bytes(body)

        public_path = "/" + target.relative_to(static_root).as_posix()
        return {
            "url": f"/static{public_path}",
            "path": str(target),
            "bytes": len(body),
            "content_type": content_type,
        }

    def _externalize_media_result(
        self,
        *,
        job_id: str,
        kind: str,
        result: dict[str, Any],
        metadata: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], str | None]:
        uri = str(result.get("url") or "").strip()
        if not uri.startswith("data:"):
            return result, metadata, None
        saved = self._save_data_uri_media(job_id=job_id, data_uri=uri, kind=kind)
        if not saved:
            return result, metadata, None
        updated_result = dict(result)
        # /static is owned by the Next.js dashboard at the public ingress, so
        # returning the filesystem-style URL makes successfully generated
        # images render as 404 in chat.  The gallery endpoint streams the
        # stored file through the API ingress and is the stable public URL.
        updated_result["url"] = f"/api/v1/image/gallery/{job_id}/image"
        updated_metadata = {
            **metadata,
            "storage": "static_file",
            "storage_url": saved["url"],
            "bytes": saved["bytes"],
            "content_type": saved["content_type"],
            "base64_externalized": True,
        }
        return updated_result, updated_metadata, saved["path"]

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        pool = self._get_pool_or_none()
        if not pool:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT id, job_id, kind, provider, model_id, prompt, input_refs, status,
                           result_uri, result_path, result_metadata, error_message,
                           requested_by, session_id, created_at, updated_at, completed_at
                    FROM media_generation_jobs
                    WHERE job_id = $1
                    """,
                    job_id,
                )
                data = _normalize_job_row(row)
                if data:
                    data["storage"] = "db"
                return data or None
        except Exception:
            return None

    async def _fetch_next_genspark_ui_job(self, job_id: str | None = None) -> dict[str, Any] | None:
        pool = self._get_pool_or_none()
        if not pool:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT id, job_id, kind, provider, model_id, prompt, input_refs, status,
                           result_uri, result_path, result_metadata, error_message,
                           requested_by, session_id, created_at, updated_at, completed_at
                    FROM media_generation_jobs
                    WHERE provider = 'genspark_ui'
                      AND status = 'queued'
                      AND ($1::text IS NULL OR job_id = $1)
                    ORDER BY id ASC
                    LIMIT 1
                    """,
                    job_id or None,
                )
                data = _normalize_job_row(row)
                if data:
                    data["storage"] = "db"
                return data or None
        except Exception as exc:
            logger.warning("genspark_ui_fetch_job_failed job_id=%s error=%s", job_id, exc)
            return None

    async def _acquire_genspark_page(
        self,
        *,
        work_key: str,
        target_url: str,
        browser_session_id: str | None = None,
    ) -> Any:
        from app.api.ceo_chat_tools import _acquire_pw_context

        acquire_url = "about:blank" if work_key and target_url and not browser_session_id else target_url
        ctx, err = await _acquire_pw_context(
            browser_session_id or "",
            "" if browser_session_id else work_key,
            acquire_url,
            # Genspark UI 는 로그인된 PC 브라우저 업무 세션이 필요하다.
            browser_lane="pc",
        )
        if err:
            raise RuntimeError(err)
        pages = getattr(ctx, "pages", [])
        page = pages[-1] if pages else await ctx.new_page()
        if target_url and hasattr(page, "goto"):
            goto_timeout_ms = int(float(os.getenv("AADS_GENSPARK_UI_GOTO_TIMEOUT_SECONDS", "25")) * 1000)
            last_exc: Exception | None = None
            for wait_until in ("domcontentloaded", "load"):
                try:
                    await page.goto(target_url, timeout=goto_timeout_ms, wait_until=wait_until)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    try:
                        if hasattr(page, "wait_for_timeout"):
                            await page.wait_for_timeout(1000)
                        else:
                            await asyncio.sleep(1)
                    except Exception:
                        await asyncio.sleep(1)
            if last_exc:
                raise last_exc
        return page

    async def _read_genspark_page_text(self, page: Any) -> str:
        try:
            return str(await page.locator("body").first.aria_snapshot())
        except Exception:
            try:
                return str(await page.evaluate("() => document.body ? document.body.innerText : ''"))
            except Exception:
                return ""

    @staticmethod
    def _looks_like_genspark_auth_gate(page_text: str) -> bool:
        text = (page_text or "").lower()
        return any(
            marker in text
            for marker in (
                "로그인",
                "가입하기",
                "sign in",
                "sign up",
                "login",
            )
        )

    @staticmethod
    def _looks_like_genspark_ready_page(page_text: str) -> bool:
        text = (page_text or "").lower()
        ready_markers = (
            "prompt",
            "message",
            "generate",
            "create",
            "agent",
            "chat",
            "ask",
            "ai image",
            "프롬프트",
            "메시지",
            "생성",
            "이미지",
            "채팅",
            "무엇을",
        )
        return any(marker in text for marker in ready_markers)

    @staticmethod
    def _default_genspark_ui_target_url(kind: str) -> str:
        if kind in {"image", "edit_image"}:
            return "https://www.genspark.ai/ai_image"
        return "https://www.genspark.ai/"

    @staticmethod
    def _genspark_vault_login_timeout_seconds(effective_timeout: int) -> float:
        raw = os.getenv("AADS_GENSPARK_VAULT_LOGIN_TIMEOUT_SECONDS", "180")
        try:
            configured = float(raw)
        except (TypeError, ValueError):
            configured = 180.0
        return max(30.0, min(float(effective_timeout), configured))

    async def _submit_prompt_to_genspark(self, page: Any, prompt: str) -> dict[str, Any]:
        script = """
        (prompt) => {
          const visible = (el) => {
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 20 && r.height > 20 && s.visibility !== 'hidden' && s.display !== 'none';
          };
          const textOf = (el) => [
            el.getAttribute('placeholder'),
            el.getAttribute('aria-label'),
            el.getAttribute('data-placeholder'),
            el.getAttribute('title'),
            el.className,
            el.id
          ].filter(Boolean).join(' ').toLowerCase();
          const score = (el) => {
            const text = textOf(el);
            let value = 0;
            if (el.tagName === 'TEXTAREA') value += 50;
            if (el.isContentEditable) value += 35;
            if (/prompt|프롬프트|describe|message|ask|무엇|입력|생성|image|이미지/.test(text)) value += 30;
            if (/search|검색|filter|email|password|login|로그인/.test(text)) value -= 80;
            const r = el.getBoundingClientRect();
            if (r.bottom > window.innerHeight * 0.45) value += 10;
            return value;
          };
          const candidates = [
            ...document.querySelectorAll('textarea'),
            ...document.querySelectorAll('[contenteditable="true"]'),
            ...document.querySelectorAll('input[type="text"], input:not([type])')
          ]
            .filter(visible)
            .filter((el) => score(el) > -20)
            .sort((a, b) => score(b) - score(a));
          const el = candidates[0];
          if (!el) return {ok: false, error: 'PROMPT_INPUT_NOT_FOUND'};
          el.focus();
          if (el.isContentEditable) {
            const selection = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            selection.removeAllRanges();
            selection.addRange(range);
            document.execCommand('insertText', false, prompt);
            el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: prompt}));
          } else {
            const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            if (setter) setter.call(el, prompt);
            else el.value = prompt;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
          }
          el.dataset.aadsGensparkPrompt = '1';
          return {
            ok: true,
            selector: '[data-aads-genspark-prompt="1"]',
            tag: el.tagName.toLowerCase(),
            candidate_count: candidates.length
          };
        }
        """
        result = await page.evaluate(script, prompt)
        if not isinstance(result, dict) or not result.get("ok"):
            return {"ok": False, "error": str((result or {}).get("error") or "PROMPT_INPUT_NOT_FOUND")}

        selector = str(result.get("selector") or '[data-aads-genspark-prompt="1"]')
        try:
            if hasattr(page, "press_key"):
                await page.press_key("Enter", selector)
            else:
                await page.keyboard.press("Enter")
        except Exception:
            try:
                await page.evaluate(
                    """(selector) => {
                      const el = document.querySelector(selector);
                      if (!el) return false;
                      el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', bubbles: true}));
                      el.dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', code: 'Enter', bubbles: true}));
                      return true;
                    }""",
                    selector,
                )
            except Exception as exc:
                return {"ok": False, "error": f"PROMPT_SUBMIT_FAILED: {exc}"}
        try:
            if hasattr(page, "wait_for_timeout"):
                await page.wait_for_timeout(1000)
            clicked = await page.evaluate(
                """() => {
                  const visible = (el) => {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                  };
                  const prompt = document.querySelector('[data-aads-genspark-prompt="1"]');
                  const buttonText = (el) => [
                    el.textContent,
                    el.getAttribute('aria-label'),
                    el.getAttribute('title'),
                    el.className,
                    el.id
                  ].filter(Boolean).join(' ');
                  const scoped = prompt ? [...(prompt.closest('form, [role="form"], section, main') || document).querySelectorAll('button')] : [];
                  const buttons = [...new Set([...document.querySelectorAll('button.submit-btn'), ...scoped, ...document.querySelectorAll('button')])]
                    .filter((el) => visible(el) && !el.disabled);
                  const button = buttons.find((el) => /submit|send|generate|create|arrow|제출|전송|생성|만들기/i.test(buttonText(el)))
                    || buttons.find((el) => (el.querySelector('svg') || el.matches('button.submit-btn')) && prompt && Math.abs(el.getBoundingClientRect().top - prompt.getBoundingClientRect().top) < 120);
                  if (!button) return false;
                  button.click();
                  return true;
                }"""
            )
            if clicked is False:
                return {"ok": False, "error": "PROMPT_SUBMIT_BUTTON_NOT_FOUND"}
        except Exception:
            pass
        return {"ok": True, "selector": selector}

    async def _extract_genspark_media_candidate(self, page: Any) -> dict[str, Any]:
        script = """
        async () => {
          const visible = (el) => {
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width >= 120 && r.height >= 120 && s.visibility !== 'hidden' && s.display !== 'none';
          };
          const nodes = [...document.querySelectorAll('img, video, source')]
            .filter((el) => {
              const src = el.currentSrc || el.src || el.getAttribute('src') || '';
              const area = (el.naturalWidth || el.videoWidth || el.clientWidth || 0) *
                           (el.naturalHeight || el.videoHeight || el.clientHeight || 0);
              return src && !src.includes('data:image/svg') && visible(el) && area >= 40000;
            })
            .sort((a, b) => {
              const aa = (a.naturalWidth || a.videoWidth || a.clientWidth || 0) *
                         (a.naturalHeight || a.videoHeight || a.clientHeight || 0);
              const bb = (b.naturalWidth || b.videoWidth || b.clientWidth || 0) *
                         (b.naturalHeight || b.videoHeight || b.clientHeight || 0);
              return bb - aa;
            });
          for (const el of nodes) {
            const src = el.currentSrc || el.src || el.getAttribute('src') || '';
            if (src.startsWith('data:')) return {ok: true, data_uri: src, tag: el.tagName.toLowerCase()};
            if (src.startsWith('blob:')) {
              try {
                const resp = await fetch(src);
                const blob = await resp.blob();
                const dataUri = await new Promise((resolve, reject) => {
                  const reader = new FileReader();
                  reader.onloadend = () => resolve(reader.result);
                  reader.onerror = reject;
                  reader.readAsDataURL(blob);
                });
                return {ok: true, data_uri: dataUri, tag: el.tagName.toLowerCase()};
              } catch (e) {
                continue;
              }
            }
            if (src.startsWith('http')) return {ok: true, url: src, tag: el.tagName.toLowerCase()};
          }
          return {ok: false, error: 'MEDIA_NOT_FOUND'};
        }
        """
        result = await page.evaluate(script)
        return result if isinstance(result, dict) else {"ok": False, "error": "MEDIA_NOT_FOUND"}

    async def _save_remote_media_url(self, *, job_id: str, url: str, kind: str) -> dict[str, Any]:
        if not _is_public_http_url(url):
            raise ValueError("remote media URL is not allowed")
        max_bytes = int(float(os.getenv("AADS_GENSPARK_MAX_DOWNLOAD_MB", "80")) * 1024 * 1024)
        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
        body = response.content
        if len(body) > max_bytes:
            raise ValueError(f"download exceeds limit: {len(body)} bytes")
        content_type = response.headers.get("content-type", "").split(";", 1)[0] or "application/octet-stream"
        ext = mimetypes.guess_extension(content_type) or Path(url.split("?", 1)[0]).suffix or ".bin"
        static_root = _app_static_dir().resolve()
        media_dir = (static_root / "media" / "generated" / kind).resolve()
        media_dir.mkdir(parents=True, exist_ok=True)
        target = (media_dir / _safe_job_filename(job_id, ext)).resolve()
        target.relative_to(media_dir)
        target.write_bytes(body)
        public_path = "/" + target.relative_to(static_root).as_posix()
        return {
            "url": f"/static{public_path}",
            "path": str(target),
            "bytes": len(body),
            "content_type": content_type,
        }

    async def _fetch_tenant_id_for_session(self, session_id: str) -> str | None:
        pool = self._get_pool_or_none()
        if not pool or not session_id:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT tenant_id::text FROM chat_sessions WHERE id::text = $1 LIMIT 1",
                    session_id,
                )
                return str(row["tenant_id"]) if row and row["tenant_id"] else None
        except Exception:
            return None

    async def _fetch_genspark_vault_credential(
        self,
        tenant_id: str,
        request_work_key: str,
    ) -> dict[str, Any] | None:
        """Return decrypted Genspark credential from Agent Vault for the given tenant.

        Priority: (request_work_key, login.genspark.ai) > (request_work_key, www.genspark.ai)
                  > (aads-ceo-browser, login.genspark.ai) > (aads-ceo-browser, www.genspark.ai).
        Only returns credentials that belong to tenant_id — never crosses tenant boundary.
        """
        pool = self._get_pool_or_none()
        if not pool or not tenant_id:
            return None
        try:
            tenant_uuid = uuid.UUID(tenant_id)
        except (ValueError, AttributeError):
            return None
        candidates: list[tuple[str, str]] = [
            (request_work_key, "https://login.genspark.ai"),
            (request_work_key, "https://www.genspark.ai"),
            ("aads-ceo-browser", "https://login.genspark.ai"),
            ("aads-ceo-browser", "https://www.genspark.ai"),
        ]
        seen: set[tuple[str, str]] = set()
        unique_candidates: list[tuple[str, str]] = []
        for pair in candidates:
            if pair not in seen:
                seen.add(pair)
                unique_candidates.append(pair)
        try:
            from app.core.credential_vault import decrypt_value

            async with pool.acquire() as conn:
                for wk, origin in unique_candidates:
                    row = await conn.fetchrow(
                        """
                        SELECT id::text AS id, username_enc, password_enc, work_key, origin
                          FROM agent_vault_credentials
                         WHERE tenant_id = $1
                           AND work_key = $2
                           AND origin = $3
                           AND is_active = TRUE
                         LIMIT 1
                        """,
                        tenant_uuid,
                        wk,
                        origin,
                    )
                    if row:
                        return {
                            "id": str(row["id"]),
                            "username": decrypt_value(row["username_enc"]),
                            "password": decrypt_value(row["password_enc"]),
                            "work_key": row["work_key"],
                            "origin": row["origin"],
                        }
        except Exception:
            return None
        return None

    async def _attempt_genspark_login(
        self,
        page: Any,
        *,
        username: str,
        password: str,
        login_url: str = "https://login.genspark.ai",
    ) -> dict[str, Any]:
        """Attempt Playwright login on Genspark using stored credentials.

        Returns {"ok": True} on apparent success, {"ok": False, "error": "CODE"} otherwise.
        The password value is NEVER written to logs, error strings, or metadata.
        If captcha / 2FA / additional consent is detected the method returns
        immediately with ok=False so the caller can set auth_required.
        """
        try:
            async def eval_step(script: str, *args: Any, timeout: float = 8.0) -> Any:
                return await asyncio.wait_for(page.evaluate(script, *args), timeout=timeout)

            async def read_text_step(timeout: float = 6.0) -> str:
                try:
                    return str(await asyncio.wait_for(self._read_genspark_page_text(page), timeout=timeout))
                except asyncio.TimeoutError:
                    return ""

            def additional_auth_required(text: str) -> bool:
                lower_text = (text or "").lower()
                return any(
                    kw in lower_text
                    for kw in (
                        "captcha",
                        "recaptcha",
                        "hcaptcha",
                        "i'm not a robot",
                        "verify you're human",
                        "보안 인증",
                        "two-factor",
                        "2fa",
                        "verification code",
                        "otp",
                        "약관",
                        "terms of service",
                        "terms of use",
                    )
                )

            goto_timeout_ms = int(float(os.getenv("AADS_GENSPARK_UI_GOTO_TIMEOUT_SECONDS", "25")) * 1000)
            await page.goto(login_url, timeout=goto_timeout_ms, wait_until="domcontentloaded")

            page_text = await read_text_step()
            if self._looks_like_genspark_ready_page(page_text) and not self._looks_like_genspark_auth_gate(page_text):
                return {"ok": True}
            if additional_auth_required(page_text):
                return {"ok": False, "error": "CAPTCHA_DETECTED"}

            filled_email = await eval_step(
                """(v) => {
                  const inputs = [...document.querySelectorAll(
                    'input[type="email"],input[type="text"],input:not([type])'
                  )].filter(el => {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
                  });
                  const el = inputs.find(i => /email|이메일|아이디/.test(
                    [i.getAttribute('placeholder'), i.getAttribute('name'),
                     i.getAttribute('id'), i.getAttribute('aria-label'), i.getAttribute('type')]
                      .filter(Boolean).join(' ').toLowerCase())) || inputs[0];
                  if (!el) return false;
                  const proto = window.HTMLInputElement.prototype;
                  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                  if (setter) setter.call(el, v); else el.value = v;
                  el.dispatchEvent(new Event('input', {bubbles: true}));
                  el.dispatchEvent(new Event('change', {bubbles: true}));
                  return true;
                }""",
                username,
            )
            if not filled_email:
                return {"ok": False, "error": "EMAIL_FIELD_NOT_FOUND"}

            password_visible = await eval_step(
                """() => {
                  const el = document.querySelector('input[type="password"]');
                  if (!el) return false;
                  const r = el.getBoundingClientRect();
                  const s = window.getComputedStyle(el);
                  return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
                }"""
            )
            if not password_visible:
                await eval_step(
                    """() => {
                      const buttons = [...document.querySelectorAll('button[type="submit"],button')].filter(el => {
                        const r = el.getBoundingClientRect();
                        const s = window.getComputedStyle(el);
                        return r.width > 0 && r.height > 0 && s.display !== 'none' && !el.disabled;
                      });
                      const btn = buttons.find(el => /continue|next|sign.in|login|로그인|계속|다음/i.test(
                        [el.textContent, el.getAttribute('aria-label')].filter(Boolean).join(' '))) || buttons[0];
                      if (!btn) return false;
                      btn.click();
                      return true;
                    }""",
                    timeout=5.0,
                )
                try:
                    await page.keyboard.press("Enter")
                except Exception:
                    pass

                password_deadline = time.monotonic() + float(os.getenv("AADS_GENSPARK_PASSWORD_FIELD_TIMEOUT_SECONDS", "18"))
                while time.monotonic() < password_deadline:
                    try:
                        password_visible = await eval_step(
                            """() => {
                              const el = document.querySelector('input[type="password"]');
                              if (!el) return false;
                              const r = el.getBoundingClientRect();
                              const s = window.getComputedStyle(el);
                              return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
                            }""",
                            timeout=4.0,
                        )
                    except asyncio.TimeoutError:
                        password_visible = False
                    if password_visible:
                        break
                    interim_text = await read_text_step(timeout=4.0)
                    if additional_auth_required(interim_text):
                        return {"ok": False, "error": "ADDITIONAL_AUTH_REQUIRED"}
                    try:
                        if hasattr(page, "wait_for_timeout"):
                            await page.wait_for_timeout(1000)
                        else:
                            await asyncio.sleep(1)
                    except Exception:
                        await asyncio.sleep(1)
            if not password_visible:
                return {"ok": False, "error": "PASSWORD_FIELD_NOT_FOUND"}

            filled_pw = await eval_step(
                """(v) => {
                  const el = document.querySelector('input[type="password"]');
                  if (!el) return false;
                  const r = el.getBoundingClientRect();
                  const s = window.getComputedStyle(el);
                  if (r.width === 0 || r.height === 0 || s.display === 'none' || s.visibility === 'hidden') return false;
                  const proto = window.HTMLInputElement.prototype;
                  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                  if (setter) setter.call(el, v); else el.value = v;
                  el.dispatchEvent(new Event('input', {bubbles: true}));
                  el.dispatchEvent(new Event('change', {bubbles: true}));
                  return true;
                }""",
                password,
            )
            if not filled_pw:
                return {"ok": False, "error": "PASSWORD_FIELD_NOT_FOUND"}

            clicked = await eval_step(
                """() => {
                  const btns = [...document.querySelectorAll('button[type="submit"],button')].filter(el => {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.display !== 'none' && !el.disabled;
                  });
                  const btn = btns.find(el => /sign.in|login|로그인|submit|continue|계속/i.test(
                    [el.textContent, el.getAttribute('aria-label')].filter(Boolean).join(' '))) || btns[0];
                  if (!btn) return false;
                  btn.click();
                  return true;
                }"""
            )
            if not clicked:
                try:
                    await page.keyboard.press("Enter")
                except Exception:
                    pass

            settle_deadline = time.monotonic() + float(os.getenv("AADS_GENSPARK_LOGIN_SETTLE_TIMEOUT_SECONDS", "45"))
            post_text = ""
            while time.monotonic() < settle_deadline:
                try:
                    if hasattr(page, "wait_for_timeout"):
                        await page.wait_for_timeout(1500)
                    else:
                        await asyncio.sleep(1.5)
                except Exception:
                    await asyncio.sleep(1.5)

                post_text = await read_text_step(timeout=5.0)
                lower_post = post_text.lower()
                if additional_auth_required(post_text):
                    return {"ok": False, "error": "ADDITIONAL_AUTH_REQUIRED"}
                if any(kw in lower_post for kw in ("incorrect", "invalid", "wrong", "잘못된", "오류")):
                    return {"ok": False, "error": "CREDENTIALS_REJECTED"}

                current_url = str(getattr(page, "url", "") or "")
                on_login_url = any(m in current_url for m in ("login.genspark.ai", "/login", "/signin", "/sign-in"))
                if self._looks_like_genspark_ready_page(post_text):
                    return {"ok": True}
                if not on_login_url and not self._looks_like_genspark_auth_gate(post_text):
                    return {"ok": True}

            if self._looks_like_genspark_auth_gate(post_text) and not self._looks_like_genspark_ready_page(post_text):
                return {"ok": False, "error": "LOGIN_FAILED"}

            return {"ok": True}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "GENSPARK_VAULT_LOGIN_TIMEOUT"}
        except Exception as exc:
            return {"ok": False, "error": f"LOGIN_EXCEPTION:{type(exc).__name__}"}

    async def process_genspark_ui_job(
        self,
        *,
        job_id: str | None = None,
        browser_session_id: str | None = None,
        browser_work_key: str | None = None,
        target_url: str | None = None,
        timeout_seconds: int = 240,
    ) -> dict[str, Any]:
        job = await self._fetch_next_genspark_ui_job(job_id)
        if not job:
            return {
                "status": "idle",
                "message": "queued genspark_ui media job not found",
                "job_id": job_id,
            }

        refs = _as_dict(job.get("input_refs"))
        metadata = _as_dict(job.get("result_metadata"))
        automation = _as_dict(metadata.get("ui_automation"))
        session_id = str(browser_session_id or automation.get("browser_session_id") or "").strip()
        work_key = str(browser_work_key or automation.get("work_key") or "genspark-media-fallback").strip()
        job_kind = str(job.get("kind") or "image")
        url = str(target_url or automation.get("target_url") or self._default_genspark_ui_target_url(job_kind)).strip()
        effective_timeout = max(30, int(timeout_seconds or 240))
        step_timeout = max(5.0, min(90.0, float(os.getenv("AADS_GENSPARK_UI_STEP_TIMEOUT_SECONDS", "90"))))
        deadline = time.monotonic() + effective_timeout

        def remaining_timeout() -> float:
            return max(1.0, deadline - time.monotonic())

        async def run_step(label: str, awaitable: Any, *, cap: float | None = None) -> Any:
            limit = min(cap or step_timeout, remaining_timeout())
            if limit <= 1.0:
                close = getattr(awaitable, "close", None)
                if callable(close):
                    close()
                raise TimeoutError(f"{label}_TIMEOUT")
            try:
                return await asyncio.wait_for(awaitable, timeout=limit)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(f"{label}_TIMEOUT") from exc

        await self.update_job_status(
            str(job["job_id"]),
            "running",
            result_metadata={
                **metadata,
                "ui_automation": {
                    **automation,
                    "state": "running",
                    "browser_session_id": session_id or None,
                    "work_key": work_key,
                    "target_url": url,
                    "started_at": datetime.utcnow().isoformat() + "Z",
                },
            },
        )

        try:
            page = await run_step(
                "GENSPARK_PAGE_ACQUIRE",
                self._acquire_genspark_page(
                    work_key=work_key,
                    target_url=url,
                    browser_session_id=session_id or None,
                ),
            )
            page_text = await run_step("GENSPARK_PAGE_READ", self._read_genspark_page_text(page))
            if self._looks_like_genspark_auth_gate(page_text) and not self._looks_like_genspark_ready_page(page_text):
                _session_id_for_vault = str(job.get("session_id") or "").strip()
                _vault_tenant_id = (
                    await self._fetch_tenant_id_for_session(_session_id_for_vault)
                    if _session_id_for_vault
                    else None
                )
                _vault_cred = (
                    await self._fetch_genspark_vault_credential(_vault_tenant_id, work_key)
                    if _vault_tenant_id
                    else None
                )

                _auto_login_ok = False
                _login_err = ""
                if _vault_cred:
                    login_cap = self._genspark_vault_login_timeout_seconds(effective_timeout)
                    try:
                        _login_result = await run_step(
                            "GENSPARK_VAULT_LOGIN",
                            self._attempt_genspark_login(
                                page,
                                username=_vault_cred["username"],
                                password=_vault_cred["password"],
                                login_url=_vault_cred["origin"],
                            ),
                            cap=login_cap,
                        )
                    except TimeoutError as exc:
                        # Genspark sometimes redirects after the click but before Playwright settles.
                        # If the page is already usable, keep processing instead of re-queuing.
                        _login_result = {"ok": False, "error": str(exc) or "GENSPARK_VAULT_LOGIN_TIMEOUT"}
                        try:
                            _timeout_text = await run_step(
                                "GENSPARK_POST_TIMEOUT_LOGIN_READ",
                                self._read_genspark_page_text(page),
                                cap=15.0,
                            )
                            if (
                                self._looks_like_genspark_ready_page(_timeout_text)
                                and not self._looks_like_genspark_auth_gate(_timeout_text)
                            ):
                                _login_result = {"ok": True, "recovered_after_timeout": True}
                        except Exception:
                            pass
                    if _login_result.get("ok"):
                        goto_ms = int(float(os.getenv("AADS_GENSPARK_UI_GOTO_TIMEOUT_SECONDS", "25")) * 1000)
                        try:
                            await run_step(
                                "GENSPARK_POST_LOGIN_GOTO",
                                page.goto(url, timeout=goto_ms, wait_until="domcontentloaded"),
                            )
                        except Exception:
                            pass
                        _post_text = await run_step(
                            "GENSPARK_POST_LOGIN_READ",
                            self._read_genspark_page_text(page),
                        )
                        if (
                            not self._looks_like_genspark_auth_gate(_post_text)
                            or self._looks_like_genspark_ready_page(_post_text)
                        ):
                            _auto_login_ok = True
                        else:
                            _login_err = "AUTH_GATE_PERSISTS_AFTER_LOGIN"
                    else:
                        _login_err = str(_login_result.get("error") or "")

                if not _auto_login_ok:
                    if not _vault_cred:
                        _last_error = "AGENT_VAULT_CREDENTIAL_MISSING"
                        _err_msg = "Genspark auth gate detected: no Agent Vault credential found for this session"
                    elif any(kw in _login_err for kw in ("CAPTCHA", "ADDITIONAL_AUTH")):
                        _last_error = "GENSPARK_LOGIN_REQUIRED"
                        _err_msg = "Genspark auth gate detected: additional authentication (captcha/2FA) required"
                    else:
                        _last_error = "AGENT_VAULT_LOGIN_FAILED"
                        _err_msg = "Genspark auth gate detected: Agent Vault auto-login attempt failed"
                    updated = await self.update_job_status(
                        str(job["job_id"]),
                        "queued",
                        result_metadata={
                            **metadata,
                            "ui_automation": {
                                **automation,
                                "state": "auth_required",
                                "browser_session_id": session_id or None,
                                "work_key": work_key,
                                "target_url": url,
                                "last_error": _last_error,
                            },
                        },
                        error_message=_err_msg,
                    )
                    public = _public_job(updated)
                    public.update({"automation_state": "auth_required", "requires_login": True})
                    return public

            submitted = await run_step(
                "GENSPARK_PROMPT_SUBMIT",
                self._submit_prompt_to_genspark(page, str(job.get("prompt") or "")),
            )
            if not submitted.get("ok"):
                raise RuntimeError(str(submitted.get("error") or "PROMPT_SUBMIT_FAILED"))

            candidate: dict[str, Any] = {"ok": False, "error": "MEDIA_NOT_FOUND"}
            while time.monotonic() < deadline:
                await run_step("GENSPARK_WAIT", page.wait_for_timeout(5000), cap=6.0)
                candidate = await run_step(
                    "GENSPARK_MEDIA_EXTRACT",
                    self._extract_genspark_media_candidate(page),
                    cap=20.0,
                )
                if candidate.get("ok"):
                    break
            if not candidate.get("ok"):
                raise RuntimeError(str(candidate.get("error") or "MEDIA_NOT_FOUND"))

            if candidate.get("data_uri"):
                saved = self._save_data_uri_media(
                    job_id=str(job["job_id"]),
                    data_uri=str(candidate["data_uri"]),
                    kind=job_kind,
                )
                if not saved:
                    raise RuntimeError("MEDIA_SAVE_FAILED")
            else:
                saved = await self._save_remote_media_url(
                    job_id=str(job["job_id"]),
                    url=str(candidate["url"]),
                    kind=job_kind,
                )

            result_uri = f"/api/v1/image/gallery/{job['job_id']}/image" if job_kind in {"image", "edit_image"} else saved["url"]
            updated = await self.update_job_status(
                str(job["job_id"]),
                "succeeded",
                result_uri=result_uri,
                result_path=saved["path"],
                result_metadata={
                    **metadata,
                    "ui_automation": {
                        **automation,
                        "state": "succeeded",
                        "browser_session_id": session_id or None,
                        "work_key": work_key,
                        "target_url": url,
                        "completed_at": datetime.utcnow().isoformat() + "Z",
                    },
                    "storage": "static_file",
                    "storage_url": saved["url"],
                    "bytes": saved["bytes"],
                    "content_type": saved["content_type"],
                    "browser_candidate": {k: v for k, v in candidate.items() if k != "data_uri"},
                },
            )
            public = _public_job(updated)
            public.update({"automation_state": "succeeded", "result_path": saved["path"]})
            return public
        except asyncio.CancelledError as exc:
            message = str(exc) or "GENSPARK_PROCESS_CANCELLED"
            updated = await self.update_job_status(
                str(job["job_id"]),
                "queued",
                result_metadata={
                    **metadata,
                    "ui_automation": {
                        **automation,
                        "state": "retryable_error",
                        "browser_session_id": session_id or None,
                        "work_key": work_key,
                        "target_url": url,
                        "last_error": message,
                    },
                },
                error_message=message,
            )
            public = _public_job(updated)
            public.update({"automation_state": "retryable_error", "error": message})
            return public
        except Exception as exc:
            updated = await self.update_job_status(
                str(job["job_id"]),
                "queued",
                result_metadata={
                    **metadata,
                    "ui_automation": {
                        **automation,
                        "state": "retryable_error",
                        "browser_session_id": session_id or None,
                        "work_key": work_key,
                        "target_url": url,
                        "last_error": str(exc),
                    },
                },
                error_message=str(exc),
            )
            public = _public_job(updated)
            public.update({"automation_state": "retryable_error", "error": str(exc)})
            return public

    def _job_error(
        self,
        *,
        code: str,
        message: str,
        job: Mapping[str, Any],
        route: MediaRoute | None = None,
    ) -> dict[str, Any]:
        return {
            "error": code,
            "error_code": code,
            "message": message,
            "job_id": job.get("job_id"),
            "kind": job.get("kind"),
            "status": "failed",
            "provider": (route.provider if route else job.get("provider")),
            "model_id": (route.model_id if route else job.get("model_id")),
            "availability": (route.availability if route else "unknown"),
            "route_source": (route.source if route else "unknown"),
        }

    async def _mark_failed(
        self,
        job: Mapping[str, Any],
        *,
        code: str,
        message: str,
        route: MediaRoute | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {"error_code": code}
        if extra_metadata:
            metadata.update(extra_metadata)
        if route:
            metadata.update(
                {
                    "provider": route.provider,
                    "model_id": route.model_id,
                    "availability": route.availability,
                    "route_source": route.source,
                }
            )
        await self.update_job_status(
            str(job.get("job_id") or ""),
            "failed",
            result_metadata=metadata,
            error_message=message,
        )
        error = self._job_error(code=code, message=message, job=job, route=route)
        if extra_metadata:
            error.update(extra_metadata)
        return error

    async def _prepare_local_media_job(
        self,
        *,
        job: Mapping[str, Any],
        kind: str,
        prompt: str,
        input_refs: dict[str, Any] | None,
        route: MediaRoute,
    ) -> dict[str, Any]:
        from app.services.local_model_manager import local_model_manager

        dispatch = await local_model_manager.dispatch_media_job(
            job=job,
            kind=kind,
            prompt=prompt,
            input_refs=input_refs or {},
        )
        metadata = {
            "provider": route.provider,
            "model_id": route.model_id,
            "route_source": route.source,
            "local_dispatch": dispatch,
            "local_job_state": "queued_or_prepared",
        }
        updated = await self.update_job_status(
            str(job.get("job_id") or ""),
            "queued",
            result_metadata=metadata,
        )
        public = _public_job(updated or job)
        public.update(
            {
                "job_id": job.get("job_id"),
                "kind": kind,
                "status": "queued",
                "provider": route.provider,
                "model_id": route.model_id,
                "availability": "queued_or_prepared",
                "local_dispatch": dispatch,
            }
        )
        return public

    async def _prepare_genspark_ui_job(
        self,
        *,
        job: Mapping[str, Any],
        kind: str,
        prompt: str,
        input_refs: dict[str, Any] | None,
        route: MediaRoute,
    ) -> dict[str, Any]:
        refs = dict(input_refs or {})
        work_key = str(refs.get("browser_work_key") or "genspark-media-fallback").strip()
        target_url = str(refs.get("target_url") or self._default_genspark_ui_target_url(kind))
        download_dir = str(
            refs.get("download_dir")
            or os.getenv("AADS_GENSPARK_DOWNLOAD_DIR")
            or "/tmp/aads-media/genspark-downloads"
        ).strip()
        metadata = {
            "provider": route.provider,
            "model_id": route.model_id,
            "route_source": route.source,
            "ui_automation": {
                "service": "genspark",
                "state": "queued_requires_agent",
                "work_key": work_key,
                "target_url": target_url,
                "download_dir": download_dir,
                "requires_logged_in_browser": True,
                "stores_result_via": "media_generation_jobs.result_path/result_uri",
                "policy": "use normal logged-in UI only; do not bypass captcha, paywalls, or rate limits",
            },
            "input_refs": refs,
        }
        updated = await self.update_job_status(
            str(job.get("job_id") or ""),
            "queued",
            result_metadata=metadata,
        )
        public = _public_job(updated or job)
        public.update(
            {
                "job_id": job.get("job_id"),
                "kind": kind,
                "status": "queued",
                "provider": route.provider,
                "model_id": route.model_id,
                "availability": "queued_requires_agent",
                "automation_state": "queued_requires_agent",
                "message": "Genspark UI fallback job queued. A connected PC Agent/Browser Bridge session is required to generate, download, and store the result.",
            }
        )
        return public

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        *,
        model_id: str | None = None,
        provider: str | None = None,
        requested_by: str | None = None,
        session_id: str | None = None,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
        reference_images: list[str] | None = None,
        browser_work_key: str | None = None,
        target_url: str | None = None,
    ) -> dict[str, Any]:
        if not str(prompt or "").strip():
            raise ValueError("프롬프트를 입력하세요")
        route = await self.resolve_route("image", model_id=model_id, provider=provider)
        job = await self._insert_job(
            kind="image",
            provider=route.provider,
            model_id=route.model_id,
            prompt=prompt,
            input_refs={
                "size": size,
                "aspect_ratio": aspect_ratio,
                "image_size": image_size,
                "reference_images": reference_images or [],
                "browser_work_key": browser_work_key,
                "target_url": target_url,
            },
            status="queued" if route.provider in {"pc_local", "kling", "genspark_ui"} else "running",
            requested_by=requested_by,
            session_id=session_id,
        )
        if not route.enabled:
            return await self._mark_failed(
                job,
                code="MODEL_DISABLED",
                message=route.reason,
                route=route,
            )
        if not route.configured:
            return await self._mark_failed(
                job,
                code="NOT_CONFIGURED",
                message=route.reason,
                route=route,
            )
        if not route.supported:
            return await self._mark_failed(
                job,
                code="PROVIDER_UNAVAILABLE",
                message=route.reason,
                route=route,
            )
        if route.provider == "pc_local":
            return await self._prepare_local_media_job(
                job=job,
                kind="image",
                prompt=prompt,
                input_refs={"size": size},
                route=route,
            )
        if route.provider == "genspark_ui":
            return await self._prepare_genspark_ui_job(
                job=job,
                kind="image",
                prompt=prompt,
                input_refs={
                    "size": size,
                    "aspect_ratio": aspect_ratio,
                    "image_size": image_size,
                    "reference_images": reference_images or [],
                    "browser_work_key": browser_work_key,
                    "target_url": target_url,
                },
                route=route,
            )
        if route.provider == "kling":
            try:
                return await self._submit_kling_image_job(
                    job=job,
                    prompt=prompt,
                    route=route,
                    aspect_ratio=aspect_ratio,
                    reference_images=reference_images,
                    input_refs={"size": size, "aspect_ratio": aspect_ratio},
                )
            except Exception as exc:
                return await self._mark_failed(
                    job,
                    code="PROVIDER_UNAVAILABLE",
                    message=str(exc),
                    route=route,
                )
        try:
            if route.source in {"explicit", "db_default"}:
                if route.model_id in SUBSCRIPTION_IMAGE_MODELS and (browser_work_key or target_url):
                    raise SubscriptionImageError("INVALID_INPUT")
                result = await self._generate_image_with_route(prompt, size, route, aspect_ratio=aspect_ratio, image_size=image_size, reference_images=reference_images)
            else:
                from app.services.image_service import image_service

                result = await image_service.generate(prompt, size)
            result = dict(result)
            result.setdefault("provider", route.provider)
            result.setdefault("prompt", prompt)
            metadata = {
                "provider": result.get("provider"),
                "model_id": route.model_id,
                "size": size,
            }
            if route.model_id in SUBSCRIPTION_IMAGE_MODELS:
                metadata.update(width=result["width"], height=result["height"])
            result, metadata, result_path = self._externalize_media_result(
                job_id=str(job.get("job_id") or ""),
                kind="image",
                result=result,
                metadata=metadata,
            )
            await self.update_job_status(
                str(job.get("job_id") or ""),
                "succeeded",
                result_uri=result.get("url"),
                result_path=result_path,
                result_metadata=metadata,
            )
            result.update(
                {
                    "job_id": job.get("job_id"),
                    "kind": "image",
                    "status": "succeeded",
                    "model_id": route.model_id,
                }
            )
            return result
        except Exception as exc:
            code, extra = _classify_provider_exception(exc)
            return await self._mark_failed(
                job,
                code=code,
                message=str(exc),
                route=route,
                extra_metadata=extra,
            )

    async def _generate_image_with_route(
        self,
        prompt: str,
        size: str,
        route: MediaRoute,
        *,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
        reference_images: list[str] | None = None,
    ) -> dict[str, Any]:
        if route.model_id in SUBSCRIPTION_IMAGE_MODELS:
            if (reference_images or image_size or size not in {"auto", "1024x1024"}
                    or aspect_ratio not in {None, "", "1:1"}):
                raise SubscriptionImageError(
                    "INVALID_INPUT", "구독 모델은 텍스트만 받으며 크기는 auto 또는 정사각형 구도만 선택할 수 있습니다.",
                )
            try:
                if len(prompt.encode()) > IMAGE_PROMPT_MAX_BYTES:
                    raise SubscriptionImageError("INVALID_INPUT", "구독 이미지 프롬프트는 12,000바이트까지 지원합니다.")
            except UnicodeEncodeError:
                raise SubscriptionImageError("INVALID_INPUT") from None
            return await self._generate_subscription_image(
                route.model_id, prompt, square=(size == "1024x1024" or aspect_ratio == "1:1"),
            )
        sanitized = _sanitize_prompt(prompt)
        if route.provider == "openai":
            return await self._generate_openai_image(
                sanitized,
                prompt,
                size,
                route.model_id,
                aspect_ratio=aspect_ratio,
                reference_images=reference_images,
            )
        if route.provider == "google":
            return await self._generate_google_image(sanitized, prompt, route.model_id, aspect_ratio=aspect_ratio, image_size=image_size)
        if route.provider == "gemini":
            return await self._generate_gemini_native_image(sanitized, prompt, route.model_id, aspect_ratio=aspect_ratio, image_size=image_size, reference_images=reference_images)
        raise ValueError(route.reason or "provider unavailable")

    async def _generate_subscription_image(self, model_id: str, prompt: str, *, square: bool) -> dict[str, Any]:
        from app.services.model_selector import _CLAUDE_RELAY_URL, _load_relay_shared_secret

        secret = _load_relay_shared_secret()
        if not secret:
            raise SubscriptionImageError("NOT_CONFIGURED")
        timeout = IMAGE_LEASE_WAIT + IMAGE_CLI_TIMEOUT + 10
        expected_types = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}
        try:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5), trust_env=False) as client,
                client.stream(
                    "POST", _CLAUDE_RELAY_URL.rstrip("/") + SUBSCRIPTION_IMAGE_PATH,
                    headers={"X-Claude-Relay-Secret": secret, "Accept-Encoding": "identity"},
                    json={"model_id": model_id, "prompt": prompt, "square": square},
                ) as response,
            ):
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SubscriptionImageError("PROVIDER_UNAVAILABLE")
                if response.status_code != 200:
                    if response.status_code == 403:
                        raise SubscriptionImageError("RELAY_AUTH_FAILED")
                    if response.status_code in {404, 405}:
                        raise SubscriptionImageError("NOT_CONFIGURED")
                    error_body = bytearray()
                    async for chunk in response.aiter_bytes(4096):
                        if len(error_body) + len(chunk) > 4096:
                            break
                        error_body.extend(chunk)
                    error = _as_dict(error_body.decode(errors="replace")).get("error")
                    if isinstance(error, str) and error in IMAGE_RELAY_ERRORS:
                        raise SubscriptionImageError(error)
                    default = {503: "RELAY_BUSY", 504: "SUBSCRIPTION_TIMEOUT"}
                    raise SubscriptionImageError(default.get(response.status_code, "PROVIDER_UNAVAILABLE"))
                data = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(data) + len(chunk) > IMAGE_MAX_BYTES:
                        raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
                    data.extend(chunk)
                mime = response.headers.get("content-type", "")
                if expected_types.get(_sniff_image_ext(data)) != mime:
                    raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
                try:
                    width = int(response.headers.get("X-Image-Width", "0"))
                    height = int(response.headers.get("X-Image-Height", "0"))
                except ValueError:
                    raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID") from None
                if (min(width, height) <= 0 or max(width, height) > IMAGE_MAX_EDGE
                        or width * height > IMAGE_MAX_PIXELS or (square and width != height)):
                    raise SubscriptionImageError("SUBSCRIPTION_ARTIFACT_INVALID")
        except (TimeoutError, httpx.TimeoutException):
            raise SubscriptionImageError("SUBSCRIPTION_TIMEOUT") from None
        except httpx.HTTPError:
            raise SubscriptionImageError("PROVIDER_UNAVAILABLE") from None
        return {
            "url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
            "width": width, "height": height,
        }

    @staticmethod
    def _openai_image_size(size: str | None, aspect_ratio: str | None) -> str:
        """OpenAI 이미지 API 가 받는 사이즈로 정규화한다.

        gpt-image 계열은 1024x1024 / 1024x1536 / 1536x1024 / auto 만 받는다.
        NTV2 는 size 대신 aspect_ratio('3:4' 등) 를 보내므로 여기서 변환한다.
        """
        allowed = {"1024x1024", "1024x1536", "1536x1024", "auto"}
        normalized_size = str(size or "").strip().lower()
        ratio = str(aspect_ratio or "").strip()
        if ratio:
            portrait = {"3:4", "2:3", "9:16", "4:5"}
            landscape = {"4:3", "3:2", "16:9", "5:4"}
            if ratio in portrait:
                return "1024x1536"
            if ratio in landscape:
                return "1536x1024"
            if ratio == "1:1":
                return "1024x1024"
        if normalized_size in allowed:
            return normalized_size
        return "1024x1024"

    async def _load_reference_bytes(self, reference_images: list[str]) -> list[tuple[str, bytes]]:
        """레퍼런스 이미지를 바이트로 적재한다. https URL 과 data: URI 모두 받는다."""
        return [(name, data) for name, data, _mime in await self._load_reference_entries(reference_images)]

    async def _load_reference_entries(self, reference_images: list[str]) -> list[tuple[str, bytes, str]]:
        """(이름, 바이트, mime). data: URI 는 헤더에서 mime 을 꺼내고 없으면 image/jpeg."""
        loaded: list[tuple[str, bytes, str]] = []
        for index, raw in enumerate(reference_images):
            ref = str(raw or "").strip()
            if not ref:
                continue
            try:
                if ref.startswith("data:"):
                    header, _, encoded = ref.partition(",")
                    mime = header[len("data:"):].split(";", 1)[0].strip().lower()
                    if not mime.startswith("image/"):
                        mime = "image/jpeg"
                    body = base64.b64decode(encoded)
                    if not body:
                        raise ValueError("empty data URI")
                    loaded.append((f"ref{index}.png", body, mime))
                    continue
                headers: dict[str, str] = {}
                if "aads.newtalk.kr" in ref:
                    monitor_key = os.getenv("AADS_MONITOR_KEY", "")
                    if monitor_key:
                        headers["X-Monitor-Key"] = monitor_key
                async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as http_client:
                    resp = await http_client.get(ref, headers=headers)
                    resp.raise_for_status()
                mime = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip().lower()
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
                loaded.append((f"ref{index}.png", resp.content, mime))
                logger.info("reference_image_loaded url=%s bytes=%d", ref[:200], len(resp.content))
            except Exception as exc:
                logger.error("reference_image_failed ref=%s error=%s", ref[:80], exc)
        return loaded

    async def _generate_openai_image(
        self,
        sanitized: str,
        original: str,
        size: str,
        model_id: str,
        *,
        aspect_ratio: str | None = None,
        reference_images: list[str] | None = None,
    ) -> dict[str, Any]:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=_secret_value(self.settings, "OPENAI_API_KEY"))
        target_size = self._openai_image_size(size, aspect_ratio)

        references: list[tuple[str, bytes]] = []
        if reference_images and model_id in OPENAI_IMAGE_EDIT_MODELS:
            references = await self._load_reference_bytes(list(reference_images)[:4])

        if references:
            # 레퍼런스가 있으면 images.edit 로 보낸다 — 인물/상품 동일성 유지 경로.
            edit_kwargs: dict[str, Any] = {
                "model": model_id,
                "prompt": sanitized,
                "size": target_size,
                "n": 1,
                "image": [(name, data, "image/png") for name, data in references],
            }
            if model_id in OPENAI_INPUT_FIDELITY_MODELS:
                # 2.5 계열은 이 파라미터를 받지 않는다(400). 지원 모델에만 넣는다.
                edit_kwargs["input_fidelity"] = "high"
            logger.info(
                "openai_image_edit model=%s refs=%d size=%s",
                model_id,
                len(references),
                target_size,
            )
            resp = await client.images.edit(**edit_kwargs)
        else:
            resp = await client.images.generate(
                model=model_id,
                prompt=sanitized,
                size=target_size,
                n=1,
            )
        if resp.data and getattr(resp.data[0], "b64_json", None):
            b64 = resp.data[0].b64_json
            return {"url": f"data:image/png;base64,{b64}", "provider": model_id, "prompt": original}
        url = resp.data[0].url if resp.data else None
        if not url:
            raise ValueError("No image generated from OpenAI")
        async with httpx.AsyncClient(timeout=30.0) as client_http:
            image_resp = await client_http.get(url)
            image_resp.raise_for_status()
        b64 = base64.b64encode(image_resp.content).decode()
        return {"url": f"data:image/png;base64,{b64}", "provider": model_id, "prompt": original}

    async def _generate_google_image(
        self,
        sanitized: str,
        original: str,
        model_id: str,
        *,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
    ) -> dict[str, Any]:
        from google import genai
        from google.genai import types

        img_config = {"number_of_images": 1, "aspect_ratio": aspect_ratio or "1:1"}
        if image_size and image_size in ("1K", "2K"):
            img_config["image_size"] = image_size
        client = genai.Client(api_key=_secret_value(self.settings, "GOOGLE_API_KEY"))
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(
            None,
            lambda: client.models.generate_images(
                model=model_id,
                prompt=sanitized,
                config=types.GenerateImagesConfig(**img_config),
            ),
        )
        if not response.generated_images:
            raise ValueError("No images returned from Google Imagen")
        image_bytes = response.generated_images[0].image.image_bytes
        b64 = base64.b64encode(image_bytes).decode()
        return {"url": f"data:image/png;base64,{b64}", "provider": model_id, "prompt": original}

    async def _generate_gemini_native_image(
        self,
        sanitized: str,
        original: str,
        model_id: str,
        *,
        aspect_ratio: str | None = None,
        image_size: str | None = None,
        reference_images: list[str] | None = None,
        reference_entries: list[tuple[str, bytes, str]] | None = None,
        forbid_openai_fallback: bool = False,
    ) -> dict[str, Any]:
        model_id = _canonical_media_model_id(model_id)
        from google import genai
        from google.genai import types

        gen_config: dict[str, Any] = {"response_modalities": ["IMAGE"]}
        img_cfg: dict[str, str] = {}
        if aspect_ratio:
            img_cfg["aspect_ratio"] = aspect_ratio
        if image_size and image_size in ("512", "1K", "2K", "4K"):
            img_cfg["image_size"] = image_size
        if img_cfg:
            gen_config["image_config"] = types.ImageConfig(**img_cfg)

        # 참조이미지·편집 요청은 원본 없는 OpenAI 텍스트 생성으로 폴백하면 가짜 결과가 된다.
        reference_required = bool(reference_images) or bool(reference_entries) or forbid_openai_fallback

        contents: list = [sanitized]
        if reference_images and not reference_entries:
            logger.info("gemini_native_ref_images_received count=%d", len(reference_images))
            reference_entries = await self._load_reference_entries(list(reference_images)[:3])
        if reference_entries:
            for _name, data, mime in reference_entries[:3]:
                contents.append(types.Part.from_bytes(data=data, mime_type=mime))
                logger.info("gemini_native_ref_image_attached bytes=%d mime=%s", len(data), mime)
        elif reference_required:
            raise ValueError("Gemini 참조이미지를 1장도 적재하지 못했습니다 (원본 없이 생성하지 않음)")

        primary_key = _secret_value(self.settings, "GOOGLE_API_KEY")
        if not primary_key:
            if reference_required:
                raise RuntimeError("Gemini unavailable: GOOGLE_API_KEY is not configured")
            logger.warning("gemini_image_generation_no_key; falling back to OpenAI image route")
            return await self._generate_openai_image(
                sanitized, original, image_size or "", "gpt-image-1",
                aspect_ratio=aspect_ratio, reference_images=reference_images,
            )

        loop = asyncio.get_event_loop()
        _contents = contents
        try:
            client = genai.Client(api_key=primary_key)
            response = await loop.run_in_executor(
                None,
                lambda: client.models.generate_content(
                    model=model_id,
                    contents=_contents,
                    config=types.GenerateContentConfig(**gen_config),
                ),
            )
            if not response.candidates:
                block = _gemini_safety_reason(
                    getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
                )
                if block:
                    raise GeminiSafetyBlocked(
                        f"Gemini {model_id} blocked the request (block_reason={block})", reason=block
                    )
                raise ValueError(f"No candidates returned from Gemini {model_id}")
            candidate = response.candidates[0]
            finish_reason = getattr(candidate, "finish_reason", None)
            if not candidate.content or not candidate.content.parts:
                block = _gemini_safety_reason(finish_reason)
                if block:
                    raise GeminiSafetyBlocked(
                        f"Gemini {model_id} blocked the image (finish_reason={block})", reason=block
                    )
                raise ValueError(
                    f"Gemini {model_id} returned candidate without image content"
                    f" (finish_reason={finish_reason})"
                )
            for part in candidate.content.parts:
                if part.inline_data and part.inline_data.mime_type.startswith("image/"):
                    b64 = base64.b64encode(part.inline_data.data).decode()
                    mime = part.inline_data.mime_type
                    return {"url": f"data:{mime};base64,{b64}", "provider": model_id, "prompt": original}
            block = _gemini_safety_reason(finish_reason)
            if block:
                raise GeminiSafetyBlocked(
                    f"Gemini {model_id} blocked the image (finish_reason={block})", reason=block
                )
            raise ValueError(f"No image part found in Gemini {model_id} response")
        except Exception as exc:
            if reference_required:
                logger.warning("gemini_image_generation_failed_no_fallback=%s", exc)
                raise
            # 참조이미지 없는 순수 텍스트 생성만 OpenAI 로 전환한다(CEO 지시, 2026-09-23).
            logger.warning("gemini_image_generation_failed=%s; falling back to OpenAI image route", exc)
            return await self._generate_openai_image(
                sanitized, original, image_size or "", "gpt-image-1",
                aspect_ratio=aspect_ratio, reference_images=reference_images,
            )

    @staticmethod
    def _kling_base_url() -> str:
        return os.getenv("KLING_API_BASE_URL", "https://api-singapore.klingai.com").rstrip("/")

    @staticmethod
    def _kling_model_name(model_id: str) -> str:
        aliases = {
            "kling-2.0": "kling-v2",
            "kling-v2.0": "kling-v2",
            "kling-v2.1": "kling-v2-1",
            "kling-v2.5": "kling-v2-5",
        }
        normalized = str(model_id or "").strip().lower()
        return aliases.get(normalized, str(model_id or "kling-v2").strip() or "kling-v2")

    @staticmethod
    def _strip_data_uri(value: Any) -> str:
        text = str(value or "").strip()
        if text.startswith("data:") and "," in text:
            return text.split(",", 1)[1]
        return text

    @staticmethod
    def _jwt_b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    @classmethod
    def _build_kling_jwt(cls, access_key: str, secret_key: str) -> str:
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {"iss": access_key, "exp": now + 1800, "nbf": now - 5}
        signing_input = ".".join(
            (
                cls._jwt_b64(json.dumps(header, separators=(",", ":")).encode("utf-8")),
                cls._jwt_b64(json.dumps(payload, separators=(",", ":")).encode("utf-8")),
            )
        )
        signature = hmac.new(
            secret_key.encode("utf-8"),
            signing_input.encode("ascii"),
            hashlib.sha256,
        ).digest()
        return f"{signing_input}.{cls._jwt_b64(signature)}"

    async def _get_kling_credentials(self) -> tuple[str, str]:
        access_key = os.getenv("KLING_ACCESS_KEY", "").strip()
        secret_key = os.getenv("KLING_SECRET_KEY", "").strip()
        if access_key and secret_key:
            return access_key, secret_key

        try:
            from app.core.llm_key_provider import get_api_key, get_provider_key_records

            access_key = access_key or (await get_api_key("KLING_ACCESS_KEY")).strip()
            secret_key = secret_key or (await get_api_key("KLING_SECRET_KEY")).strip()
            if access_key and secret_key:
                return access_key, secret_key

            for record in await get_provider_key_records("kling", include_rate_limited=False):
                key_name = str(record.get("key_name") or "").upper()
                value = str(record.get("value") or "").strip()
                if key_name.endswith("ACCESS_KEY") or key_name.endswith("_AK"):
                    access_key = access_key or value
                elif key_name.endswith("SECRET_KEY") or key_name.endswith("_SK"):
                    secret_key = secret_key or value
        except Exception:
            logger.exception("kling_credentials_lookup_failed")
        return access_key, secret_key

    async def _kling_request(self, method: str, endpoint: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        access_key, secret_key = await self._get_kling_credentials()
        if not access_key or not secret_key:
            raise ValueError("Kling credentials are not configured")
        token = self._build_kling_jwt(access_key, secret_key)
        url = f"{self._kling_base_url()}{endpoint}"
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.request(
                method,
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=payload if payload is not None else None,
            )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            body = response.text[:1000]
            raise ValueError(
                f"Kling API HTTP {response.status_code}: {body}"
            ) from exc
        data = response.json()
        code = data.get("code")
        if code not in (0, "0", None):
            raise ValueError(f"Kling API error {code}: {data.get('message') or data}")
        return data

    @staticmethod
    def _kling_task_payload(
        *,
        prompt: str,
        model_id: str,
        input_refs: dict[str, Any] | None = None,
        aspect_ratio: str | None = None,
    ) -> dict[str, Any]:
        refs = dict(input_refs or {})
        payload: dict[str, Any] = {
            "model_name": MediaGenerationService._kling_model_name(model_id),
            "prompt": str(prompt or "")[:2500],
        }
        for source_key, target_key in (
            ("negative_prompt", "negative_prompt"),
            ("mode", "mode"),
            ("duration", "duration"),
            ("callback_url", "callback_url"),
            ("external_task_id", "external_task_id"),
            ("cfg_scale", "cfg_scale"),
            ("camera_control", "camera_control"),
        ):
            if refs.get(source_key) not in (None, ""):
                payload[target_key] = refs[source_key]
        payload["aspect_ratio"] = str(
            refs.get("aspect_ratio") or aspect_ratio or "16:9"
        )
        return payload

    @staticmethod
    def _kling_status_to_job_status(task_status: str) -> str:
        status = str(task_status or "").strip().lower()
        if status in {"succeed", "success", "completed", "complete"}:
            return "succeeded"
        if status in {"failed", "failure", "error"}:
            return "failed"
        if status in {"processing", "running"}:
            return "running"
        return "queued"

    @staticmethod
    def _kling_first_result_url(data: Mapping[str, Any], kind: str) -> str | None:
        task_result = _as_dict(data.get("task_result"))
        if kind == "video":
            videos = task_result.get("videos")
            if isinstance(videos, list) and videos:
                item = _as_dict(videos[0])
                return item.get("url") or item.get("video_url")
            return task_result.get("url") or task_result.get("video_url")
        images = task_result.get("images")
        if isinstance(images, list) and images:
            item = _as_dict(images[0])
            return item.get("url") or item.get("image_url")
        return task_result.get("url") or task_result.get("image_url")

    async def _submit_kling_image_job(
        self,
        *,
        job: Mapping[str, Any],
        prompt: str,
        route: MediaRoute,
        aspect_ratio: str | None,
        reference_images: list[str] | None,
        input_refs: dict[str, Any] | None,
    ) -> dict[str, Any]:
        refs = dict(input_refs or {})
        payload = self._kling_task_payload(
            prompt=prompt,
            model_id=route.model_id,
            input_refs=refs,
            aspect_ratio=aspect_ratio,
        )
        image_value = refs.get("image") or refs.get("image_url") or refs.get("input_image")
        if image_value:
            payload["image"] = self._strip_data_uri(image_value)
        if reference_images:
            payload["subject_image_list"] = [
                {"subject_image": self._strip_data_uri(image)}
                for image in reference_images[:4]
                if str(image or "").strip()
            ]
        if refs.get("scene_image"):
            payload["scene_image"] = self._strip_data_uri(refs["scene_image"])
        if refs.get("style_image"):
            payload["style_image"] = self._strip_data_uri(refs["style_image"])
        if refs.get("n"):
            payload["n"] = refs["n"]
        response = await self._kling_request("POST", "/v1/images/generations", payload)
        data = _as_dict(response.get("data"))
        provider_task_id = str(data.get("task_id") or "").strip()
        provider_status = str(data.get("task_status") or "submitted")
        metadata = {
            "provider": route.provider,
            "model_id": route.model_id,
            "provider_task_id": provider_task_id,
            "provider_status": provider_status,
            "provider_endpoint": "/v1/images/generations",
            "request_id": response.get("request_id"),
        }
        updated = await self.update_job_status(
            str(job.get("job_id") or ""),
            self._kling_status_to_job_status(provider_status),
            result_metadata=metadata,
        )
        public = _public_job(updated or job)
        public.update(
            {
                "job_id": job.get("job_id"),
                "kind": "image",
                "status": public.get("status") or "queued",
                "provider": route.provider,
                "model_id": route.model_id,
                "provider_task_id": provider_task_id,
                "availability": "submitted",
            }
        )
        return public

    async def _submit_kling_video_job(
        self,
        *,
        job: Mapping[str, Any],
        prompt: str,
        route: MediaRoute,
        input_refs: dict[str, Any] | None,
    ) -> dict[str, Any]:
        refs = dict(input_refs or {})
        payload = self._kling_task_payload(prompt=prompt, model_id=route.model_id, input_refs=refs)
        image_value = (
            refs.get("image")
            or refs.get("image_url")
            or refs.get("start_frame")
            or refs.get("reference_image")
        )
        endpoint = "/v1/videos/text2video"
        if image_value:
            endpoint = "/v1/videos/image2video"
            payload["image"] = self._strip_data_uri(image_value)
        if refs.get("image_tail"):
            payload["image_tail"] = self._strip_data_uri(refs["image_tail"])
        response = await self._kling_request("POST", endpoint, payload)
        data = _as_dict(response.get("data"))
        provider_task_id = str(data.get("task_id") or "").strip()
        provider_status = str(data.get("task_status") or "submitted")
        metadata = {
            "provider": route.provider,
            "model_id": route.model_id,
            "provider_task_id": provider_task_id,
            "provider_status": provider_status,
            "provider_endpoint": endpoint,
            "request_id": response.get("request_id"),
        }
        updated = await self.update_job_status(
            str(job.get("job_id") or ""),
            self._kling_status_to_job_status(provider_status),
            result_metadata=metadata,
        )
        public = _public_job(updated or job)
        public.update(
            {
                "job_id": job.get("job_id"),
                "kind": "video",
                "status": public.get("status") or "queued",
                "provider": route.provider,
                "model_id": route.model_id,
                "provider_task_id": provider_task_id,
                "availability": "submitted",
            }
        )
        return public

    async def _refresh_kling_job(self, job: Mapping[str, Any]) -> dict[str, Any]:
        metadata = _as_dict(job.get("result_metadata"))
        provider_task_id = str(metadata.get("provider_task_id") or "").strip()
        endpoint = str(metadata.get("provider_endpoint") or "").strip()
        if not provider_task_id or not endpoint:
            return dict(job)
        response = await self._kling_request("GET", f"{endpoint.rstrip('/')}/{provider_task_id}")
        data = _as_dict(response.get("data"))
        provider_status = str(data.get("task_status") or metadata.get("provider_status") or "")
        status = self._kling_status_to_job_status(provider_status)
        result_uri = self._kling_first_result_url(data, str(job.get("kind") or ""))
        merged_metadata = {
            **metadata,
            "provider_status": provider_status,
            "provider_response_updated_at": data.get("updated_at"),
            "provider_final_unit_deduction": data.get("final_unit_deduction"),
            "request_id": response.get("request_id") or metadata.get("request_id"),
        }
        error_message = data.get("task_status_msg") if status == "failed" else None
        return await self.update_job_status(
            str(job.get("job_id") or ""),
            status,
            result_uri=result_uri,
            result_metadata=merged_metadata,
            error_message=error_message,
        )

    async def edit_image(
        self,
        prompt: str,
        *,
        input_refs: dict[str, Any] | None = None,
        size: str = "1024x1024",
        model_id: str | None = None,
        provider: str | None = None,
        requested_by: str | None = None,
        session_id: str | None = None,
        quality: str | None = None,
    ) -> dict[str, Any]:
        if not str(prompt or "").strip():
            raise ValueError("프롬프트를 입력하세요")
        refs = dict(input_refs or {})
        raw_quality = quality if quality else refs.get("quality")
        route = await self.resolve_route("edit_image", model_id=model_id, provider=provider)
        stored_refs = {**_redact_inline_refs(refs), "size": size}
        if raw_quality:
            stored_refs["quality"] = raw_quality
        job = await self._insert_job(
            kind="edit_image",
            provider=route.provider,
            model_id=route.model_id,
            prompt=prompt,
            input_refs=stored_refs,
            status="queued" if route.provider in {"pc_local", "genspark_ui"} else "running",
            requested_by=requested_by,
            session_id=session_id,
        )
        if not route.enabled:
            return await self._mark_failed(
                job,
                code="MODEL_DISABLED",
                message=route.reason,
                route=route,
            )
        if not route.configured:
            return await self._mark_failed(
                job,
                code="NOT_CONFIGURED",
                message=route.reason,
                route=route,
            )
        if not route.supported:
            return await self._mark_failed(
                job,
                code="PROVIDER_UNAVAILABLE",
                message=route.reason,
                route=route,
            )
        if route.provider == "pc_local":
            return await self._prepare_local_media_job(
                job=job,
                kind="edit_image",
                prompt=prompt,
                input_refs={**refs, "size": size},
                route=route,
            )
        if route.provider == "genspark_ui":
            return await self._prepare_genspark_ui_job(
                job=job,
                kind="edit_image",
                prompt=prompt,
                input_refs={**refs, "size": size},
                route=route,
            )
        try:
            normalized_quality = _normalize_quality(raw_quality)
        except InvalidEditInput as exc:
            return await self._mark_failed(job, code="INVALID_INPUT", message=str(exc), route=route)
        workdir = tempfile.mkdtemp(prefix="aads-edit-")
        try:
            try:
                image_path, mask_path = await self._materialize_edit_inputs(refs, workdir)
            except InvalidEditInput as exc:
                return await self._mark_failed(job, code="INVALID_INPUT", message=str(exc), route=route)
            try:
                metadata = {"provider": route.provider, "model_id": route.model_id, "size": size}
                if route.provider == "gemini":
                    result = await self._edit_gemini_image(
                        prompt=prompt,
                        image_path=image_path,
                        model_id=route.model_id,
                    )
                    if mask_path:
                        metadata["mask_ignored"] = True
                else:
                    result = await self._edit_openai_image(
                        prompt=prompt,
                        image_path=image_path,
                        mask_path=mask_path,
                        size=size,
                        model_id=route.model_id,
                        quality=normalized_quality,
                    )
                if normalized_quality and route.provider != "gemini":
                    metadata["quality"] = normalized_quality
                result, metadata, result_path = self._externalize_media_result(
                    job_id=str(job.get("job_id") or ""),
                    kind="edit_image",
                    result=result,
                    metadata=metadata,
                )
                await self.update_job_status(
                    str(job.get("job_id") or ""),
                    "succeeded",
                    result_uri=result.get("url"),
                    result_path=result_path,
                    result_metadata=metadata,
                )
                result.update(
                    {
                        "job_id": job.get("job_id"),
                        "kind": "edit_image",
                        "status": "succeeded",
                        "model_id": route.model_id,
                    }
                )
                return result
            except Exception as exc:
                code, extra = _classify_provider_exception(exc)
                return await self._mark_failed(
                    job,
                    code=code,
                    message=str(exc),
                    route=route,
                    extra_metadata=extra,
                )
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    async def _materialize_edit_inputs(
        self, refs: Mapping[str, Any], workdir: str
    ) -> tuple[str, str | None]:
        """image_path > image_data > image_url 순으로 이미지를 임시 파일로 확보한다."""

        async def _resolve(prefix: str, path_keys: tuple[str, ...], label: str) -> str | None:
            path = next((refs.get(k) for k in path_keys if refs.get(k)), None)
            if path:
                return str(path)
            data = refs.get(f"{prefix}_data")
            url = refs.get(f"{prefix}_url")
            if data:
                body, ext = _decode_inline_image(str(data), label=f"{prefix}_data")
            elif url:
                body, ext = await _fetch_image_url(str(url), label=f"{prefix}_url")
            else:
                return None
            target = os.path.join(workdir, f"{prefix}{ext}")
            with open(target, "wb") as fh:
                fh.write(body)
            return target

        image_path = await _resolve("image", ("image_path", "input_image_path"), "image")
        if not image_path:
            raise InvalidEditInput(
                "edit_image requires one of image_path, input_image_path, image_data, image_url"
            )
        mask_path = await _resolve("mask", ("mask_path",), "mask")
        return image_path, mask_path

    async def _edit_gemini_image(
        self,
        *,
        prompt: str,
        image_path: str,
        model_id: str,
    ) -> dict[str, Any]:
        """원본 바이트를 Gemini 참조이미지로 넘겨 편집한다. mask 는 지원하지 않는다."""
        with open(image_path, "rb") as image_file:
            body = image_file.read()
        ext = _sniff_image_ext(body)
        mime = {".png": "image/png", ".webp": "image/webp"}.get(ext or "", "image/jpeg")
        return await self._generate_gemini_native_image(
            _sanitize_prompt(prompt),
            prompt,
            model_id,
            reference_entries=[("image0", body, mime)],
            forbid_openai_fallback=True,
        )

    async def _edit_openai_image(
        self,
        *,
        prompt: str,
        image_path: str,
        mask_path: str | None,
        size: str,
        model_id: str,
        quality: str | None = None,
    ) -> dict[str, Any]:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=_secret_value(self.settings, "OPENAI_API_KEY"))
        sanitized = _sanitize_prompt(prompt)
        with open(image_path, "rb") as image_file:
            kwargs: dict[str, Any] = {
                "model": model_id,
                "image": image_file,
                "prompt": sanitized,
                "size": size,
                "n": 1,
            }
            if quality:
                kwargs["quality"] = quality
            if mask_path:
                with open(mask_path, "rb") as mask_file:
                    kwargs["mask"] = mask_file
                    resp = await client.images.edit(**kwargs)
            else:
                resp = await client.images.edit(**kwargs)
        if resp.data and getattr(resp.data[0], "b64_json", None):
            b64 = resp.data[0].b64_json
            return {"url": f"data:image/png;base64,{b64}", "provider": model_id, "prompt": prompt}
        url = resp.data[0].url if resp.data else None
        if not url:
            raise ValueError("No edited image returned from OpenAI")
        return {"url": url, "provider": model_id, "prompt": prompt}

    async def generate_video(
        self,
        prompt: str,
        *,
        input_refs: dict[str, Any] | None = None,
        model_id: str | None = None,
        provider: str | None = None,
        requested_by: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not str(prompt or "").strip():
            raise ValueError("프롬프트를 입력하세요")
        route = await self.resolve_route("video", model_id=model_id, provider=provider)
        job = await self._insert_job(
            kind="video",
            provider=route.provider,
            model_id=route.model_id,
            prompt=prompt,
            input_refs=input_refs or {},
            status="queued",
            requested_by=requested_by,
            session_id=session_id,
        )
        if not route.enabled:
            return await self._mark_failed(
                job,
                code="MODEL_DISABLED",
                message=route.reason,
                route=route,
            )
        if not route.configured:
            return await self._mark_failed(
                job,
                code="NOT_CONFIGURED",
                message=route.reason,
                route=route,
            )
        if route.provider == "pc_local":
            return await self._prepare_local_media_job(
                job=job,
                kind="video",
                prompt=prompt,
                input_refs=input_refs or {},
                route=route,
            )
        if route.provider == "genspark_ui":
            return await self._prepare_genspark_ui_job(
                job=job,
                kind="video",
                prompt=prompt,
                input_refs=input_refs or {},
                route=route,
            )
        if route.provider == "kling":
            try:
                return await self._submit_kling_video_job(
                    job=job,
                    prompt=prompt,
                    route=route,
                    input_refs=input_refs or {},
                )
            except Exception as exc:
                return await self._mark_failed(
                    job,
                    code="PROVIDER_UNAVAILABLE",
                    message=str(exc),
                    route=route,
                )
        return await self._mark_failed(
            job,
            code="PROVIDER_UNAVAILABLE",
            message=route.reason or "Video provider adapter is not available in P0",
            route=route,
        )

    async def _generate_local_async_job(
        self,
        kind: str,
        prompt: str,
        *,
        input_refs: dict[str, Any] | None = None,
        model_id: str | None = None,
        provider: str | None = "pc_local",
        requested_by: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not str(prompt or "").strip():
            raise ValueError("프롬프트를 입력하세요")
        route = await self.resolve_route(kind, model_id=model_id, provider=provider or "pc_local")
        job = await self._insert_job(
            kind=kind,
            provider=route.provider,
            model_id=route.model_id,
            prompt=prompt,
            input_refs=input_refs or {},
            status="queued",
            requested_by=requested_by,
            session_id=session_id,
        )
        if not route.enabled:
            return await self._mark_failed(job, code="MODEL_DISABLED", message=route.reason, route=route)
        if not route.configured:
            return await self._mark_failed(job, code="NOT_CONFIGURED", message=route.reason, route=route)
        if not route.supported or route.provider != "pc_local":
            return await self._mark_failed(
                job,
                code="PROVIDER_UNAVAILABLE",
                message=route.reason or f"{kind} provider adapter is not available",
                route=route,
            )
        return await self._prepare_local_media_job(
            job=job,
            kind=kind,
            prompt=prompt,
            input_refs=input_refs or {},
            route=route,
        )

    async def generate_music(
        self,
        prompt: str,
        *,
        input_refs: dict[str, Any] | None = None,
        model_id: str | None = None,
        provider: str | None = "pc_local",
        requested_by: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._generate_local_async_job(
            "music",
            prompt,
            input_refs=input_refs,
            model_id=model_id,
            provider=provider,
            requested_by=requested_by,
            session_id=session_id,
        )

    async def generate_3d(
        self,
        prompt: str,
        *,
        input_refs: dict[str, Any] | None = None,
        model_id: str | None = None,
        provider: str | None = "pc_local",
        requested_by: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._generate_local_async_job(
            "model_3d",
            prompt,
            input_refs=input_refs,
            model_id=model_id,
            provider=provider,
            requested_by=requested_by,
            session_id=session_id,
        )

    async def media_status(self, job_id: str) -> dict[str, Any]:
        job = await self.get_job(str(job_id or "").strip())
        if not job:
            return {
                "error": "JOB_NOT_FOUND",
                "message": "media job not found or storage unavailable",
                "job_id": job_id,
            }
        if job.get("provider") == "kling" and job.get("status") not in TERMINAL_STATUSES:
            try:
                job = await self._refresh_kling_job(job)
            except Exception as exc:
                logger.warning("kling_media_status_refresh_failed job_id=%s error=%s", job_id, exc)
        return _public_job(job)

    async def video_status(self, job_id: str) -> dict[str, Any]:
        job = await self.get_job(str(job_id or "").strip())
        if not job:
            return {
                "error": "JOB_NOT_FOUND",
                "message": "video job not found or storage unavailable",
                "job_id": job_id,
            }
        if job.get("kind") != "video":
            return {"error": "INVALID_JOB_KIND", "job_id": job_id, "kind": job.get("kind")}
        if job.get("provider") == "kling" and job.get("status") not in TERMINAL_STATUSES:
            try:
                job = await self._refresh_kling_job(job)
            except Exception as exc:
                logger.warning("kling_video_status_refresh_failed job_id=%s error=%s", job_id, exc)
        return _public_job(job)

    async def video_download(
        self,
        job_id: str,
        *,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        job = await self.get_job(str(job_id or "").strip())
        if not job:
            return {
                "error": "JOB_NOT_FOUND",
                "message": "video job not found or storage unavailable",
                "job_id": job_id,
            }
        if job.get("kind") != "video":
            return {"error": "INVALID_JOB_KIND", "job_id": job_id, "kind": job.get("kind")}
        if job.get("status") != "succeeded":
            return {
                "error": "JOB_NOT_READY",
                "job_id": job_id,
                "status": job.get("status"),
                "message": "video job has no downloadable result yet",
            }
        existing_path = str(job.get("result_path") or "").strip()
        if existing_path and Path(existing_path).exists():
            return {
                "job_id": job_id,
                "status": job.get("status"),
                "result_path": existing_path,
                "result_metadata": job.get("result_metadata") or {},
            }
        result_uri = str(job.get("result_uri") or "").strip()
        if not result_uri:
            return {"error": "RESULT_UNAVAILABLE", "job_id": job_id, "status": job.get("status")}
        try:
            saved = await self._save_video_result(job_id, result_uri, output_dir=output_dir)
        except Exception as exc:
            return {"error": "DOWNLOAD_FAILED", "job_id": job_id, "message": str(exc)}
        metadata = {
            **(job.get("result_metadata") or {}),
            "downloaded": True,
            "bytes": saved["bytes"],
            "content_type": saved["content_type"],
        }
        updated = await self.update_job_status(
            job_id,
            "succeeded",
            result_path=saved["path"],
            result_metadata=metadata,
        )
        return {
            "job_id": job_id,
            "status": "succeeded",
            "result_path": saved["path"],
            "result_metadata": updated.get("result_metadata") or metadata,
        }

    async def _save_video_result(
        self,
        job_id: str,
        result_uri: str,
        *,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        content_type = "video/mp4"
        if result_uri.startswith("data:"):
            header, _, payload = result_uri.partition(",")
            if ";base64" not in header or not payload:
                raise ValueError("unsupported data URI")
            content_type = header[5:].split(";", 1)[0] or content_type
            body = base64.b64decode(payload)
        elif result_uri.startswith("http://") or result_uri.startswith("https://"):
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                response = await client.get(result_uri)
                response.raise_for_status()
                body = response.content
                content_type = response.headers.get("content-type", content_type).split(";", 1)[0]
        else:
            source = Path(result_uri).expanduser().resolve()
            if not source.exists() or not source.is_file():
                raise ValueError("result URI is not a readable file")
            body = source.read_bytes()
            content_type = mimetypes.guess_type(str(source))[0] or content_type

        configured_root = self.output_dir.expanduser().resolve()
        base_dir = Path(output_dir or configured_root).expanduser().resolve()
        try:
            base_dir.relative_to(configured_root)
        except ValueError:
            raise ValueError("unsafe video output root")
        video_dir = (base_dir / "videos").resolve()
        video_dir.mkdir(parents=True, exist_ok=True)
        safe_job_id = re.sub(r"[^A-Za-z0-9_.-]", "_", job_id)
        ext = mimetypes.guess_extension(content_type) or ".mp4"
        target = (video_dir / f"{safe_job_id}{ext}").resolve()
        try:
            target.relative_to(video_dir)
        except ValueError:
            raise ValueError("unsafe video output path")
        target.write_bytes(body)
        return {"path": str(target), "bytes": len(body), "content_type": content_type}


media_generation_service = MediaGenerationService()
