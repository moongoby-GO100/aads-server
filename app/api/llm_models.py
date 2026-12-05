"""LLM 모델 레지스트리 조회/동기화 API."""
from __future__ import annotations

import json
import logging
from typing import Any

import asyncpg

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.db_pool import get_pool
from app.core.subscription_image import SUBSCRIPTION_IMAGE_MODELS
from app.services import cli_model_autoreg
from app.services.model_registry import (
    DEFAULT_HIDDEN_PROVIDERS,
    annotate_latest,
    detected_unavailable_fields,
    build_chat_preference_key,
    classify_stored_discovery_run,
    get_model_freshness_report,
    list_provider_discovery_freshness,
    list_provider_summaries,
    list_registered_models,
    normalize_provider,
    release_date_fields,
    sync_model_registry,
)
from app.services.ai_route_resolver import AI_ROUTE_KEYS, ROUTE_GROUPS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/llm-models", tags=["llm-models"])


class ChatModelPreferenceInput(BaseModel):
    model_id: str
    provider: str | None = None
    preference_key: str | None = None
    display_order: int = Field(0, ge=0)
    is_hidden: bool = False
    is_favorite: bool = False
    is_pinned: bool = False


class ModelRoutingPreferenceInput(BaseModel):
    route_key: str = Field(..., pattern=r"^(llm|background_llm|runner_llm|search|deep_research|url_analyze|image_analyze|video_analyze|image|edit_image|video|embedding|semantic_search|visual_qa|fact_check|code_exec|audio|music)$")
    provider: str
    model_id: str
    display_order: int = Field(100, ge=0)
    is_enabled: bool = True
    is_default: bool = False
    notes: str | None = None


class ModelRoutingPreferencesUpdate(BaseModel):
    preferences: list[ModelRoutingPreferenceInput]


def _coerce_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except Exception:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


_chat_model_preferences_schema_ready = False


async def _ensure_chat_model_preferences_table() -> None:
    """chat_model_preferences 스키마 보정 — 프로세스당 한 번, 락을 기다리지 않는다.

    2026-10-02: 매일 10:00 KST pg_dump 가 AccessShareLock 을 잡는 동안 아래
    ALTER TABLE(AccessExclusiveLock)이 매 조회마다 대기하다 30초 TimeoutError 로
    /chat-preferences 가 500 → 설정 화면 '채팅창 노출 모델' 이 비었다.
    """
    global _chat_model_preferences_schema_ready
    if _chat_model_preferences_schema_ready:
        return
    pool = get_pool()
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '2s'")
                await _apply_chat_model_preferences_schema(conn)
        except asyncpg.exceptions.LockNotAvailableError:
            logger.warning("chat_model_preferences_schema_skipped: lock busy (backup?) — serving existing table")
            return
    _chat_model_preferences_schema_ready = True


async def _apply_chat_model_preferences_schema(conn) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_model_preferences (
            preference_key TEXT PRIMARY KEY,
            provider TEXT NOT NULL DEFAULT 'legacy',
            model_id TEXT NOT NULL,
            display_order INTEGER NOT NULL DEFAULT 0,
            is_hidden BOOLEAN NOT NULL DEFAULT FALSE,
            is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
            is_pinned BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_by TEXT
        )
        """
    )
    await conn.execute("ALTER TABLE chat_model_preferences ADD COLUMN IF NOT EXISTS provider TEXT")
    await conn.execute("ALTER TABLE chat_model_preferences ADD COLUMN IF NOT EXISTS preference_key TEXT")
    await conn.execute(
        """
        UPDATE chat_model_preferences
        SET provider = CASE
                WHEN model_id IN ('mixture', 'auto') THEN 'auto'
                WHEN provider IS NULL OR provider = '' THEN 'legacy'
                ELSE provider
            END
        WHERE provider IS NULL OR provider = ''
        """
    )
    await conn.execute(
        """
        UPDATE chat_model_preferences
        SET preference_key = CASE
                WHEN model_id IN ('mixture', 'auto') THEN 'mixture'
                WHEN preference_key IS NULL OR preference_key = '' THEN provider || ':' || model_id
                ELSE preference_key
            END
        WHERE preference_key IS NULL OR preference_key = ''
        """
    )
    await conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chat_model_preferences_order
        ON chat_model_preferences(is_pinned DESC, is_favorite DESC, display_order ASC, provider ASC, model_id ASC)
        """
    )


async def _seed_media_models(conn) -> None:
    """미디어 모델 시드 — ON CONFLICT DO NOTHING으로 멱등 실행."""
    await conn.execute("""
        INSERT INTO llm_models
          (provider, model_id, display_name, family, category,
           execution_model_id, is_active, discovery_source)
        VALUES
          ('openai','dall-e-3','DALL-E 3','dall-e','media_image','dall-e-3',true,'manual'),
          ('openai','dall-e-2','DALL-E 2','dall-e','media_image','dall-e-2',false,'manual'),
          ('black-forest-labs','flux-1.1-pro','Flux 1.1 Pro','flux','media_image','flux-1.1-pro',true,'manual'),
          ('black-forest-labs','flux-dev','Flux Dev','flux','media_image','flux-dev',false,'manual'),
          ('stability','stable-diffusion-3-5','Stable Diffusion 3.5','stable-diffusion','media_image','stable-diffusion-3-5',true,'manual'),
          ('stability','stable-diffusion-xl','Stable Diffusion XL','stable-diffusion','media_image','stable-diffusion-xl',false,'manual'),
          ('gemini','gemini-2.5-flash-image','Nano Banana','gemini-image','media_image','gemini-2.5-flash-image',true,'manual'),
          ('gemini','gemini-3.1-flash-image-preview','Nano Banana 2','gemini-image','media_image','gemini-3.1-flash-image-preview',true,'manual'),
          ('codex','codex-gpt-image-2','Codex GPT Image 2 (구독)','gpt-image','media_image','codex-gpt-image-2',true,'manual'),
          ('antigravity','agy-nano-banana-2','Antigravity Nano Banana 2 (구독)','nano-banana','media_image','agy-nano-banana-2',true,'manual'),
          ('gemini','gemini-3-pro-image-preview','Nano Banana Pro','gemini-image','media_image','gemini-3-pro-image-preview',true,'manual'),
          ('google','imagen-4.0-generate-001','Imagen 4.0','imagen','media_image','imagen-4.0-generate-001',true,'manual'),
          ('google','imagen-4.0-fast-generate-001','Imagen 4 Fast','imagen','media_image','imagen-4.0-fast-generate-001',true,'manual'),
          ('google','imagen-4.0-ultra-generate-001','Imagen 4 Ultra','imagen','media_image','imagen-4.0-ultra-generate-001',true,'manual'),
          ('kling','kling-v2','Kling v2','kling','media_multimodal','kling-v2',true,'manual'),
          ('kling','kling-v2-1','Kling v2.1 Image','kling','media_image','kling-v2-1',true,'manual'),
          ('kling','kling-v2-new','Kling v2 New Image-to-Image','kling','media_image','kling-v2-new',true,'manual'),
          ('runway','gen-4-turbo','Runway Gen-4 Turbo','gen','media_video','gen-4-turbo',true,'manual'),
          ('runway','gen-3-alpha','Runway Gen-3 Alpha','gen','media_video','gen-3-alpha',false,'manual'),
          ('kling','kling-2.0','Kling 2.0','kling','media_video','kling-2.0',true,'manual'),
          ('kling','kling-v3','Kling v3 Video','kling','media_video','kling-v3',true,'manual'),
          ('pika','pika-2.2','Pika 2.2','pika','media_video','pika-2.2',true,'manual'),
          ('google','veo-3.0-generate-preview','Veo 3.0 Preview','veo','media_video','veo-3.0-generate-preview',true,'manual'),
          ('suno','suno-v4','Suno v4','suno','media_music','suno-v4',true,'manual'),
          ('udio','udio-3.0','Udio 3.0','udio','media_music','udio-3.0',true,'manual'),
          ('meta','musicgen-large','MusicGen Large','musicgen','media_music','musicgen-large',false,'manual'),
          ('meta','musicgen-melody','MusicGen Melody','musicgen','media_music','musicgen-melody',false,'manual'),
          ('elevenlabs','eleven-v3','ElevenLabs v3','eleven','media_audio','eleven-v3',true,'manual'),
          ('openai','tts-1-hd','OpenAI TTS HD','tts','media_audio','tts-1-hd',true,'manual'),
          ('openai','tts-1','OpenAI TTS','tts','media_audio','tts-1',false,'manual'),
          ('google','google-wavenet-tts','Google WaveNet TTS','wavenet','media_audio','google-wavenet-tts',false,'manual')
        ON CONFLICT (provider, model_id) DO NOTHING
    """)
    await conn.execute("""
        INSERT INTO model_routing_preferences
          (route_key, provider, model_id, display_order, is_enabled, is_default, notes, updated_by)
        SELECT seed.route_key, seed.provider, seed.model_id, seed.display_order,
               seed.is_enabled,
               CASE
                   WHEN seed.is_default
                    AND NOT EXISTS (
                        SELECT 1
                        FROM model_routing_preferences existing
                        WHERE existing.route_key = seed.route_key
                          AND existing.is_default = TRUE
                    )
                   THEN TRUE
                   ELSE FALSE
               END AS is_default,
               seed.notes,
               seed.updated_by
        FROM (
          VALUES
          ('image','openai','dall-e-3',10,false,false,'OpenAI route disabled by default; enable only when API key is active','system'),
          ('image','gemini','gemini-2.5-flash-image',15,true,false,'Nano Banana','system'),
          ('image','gemini','gemini-3.1-flash-image-preview',18,true,false,'Nano Banana 2','system'),
          ('image','gemini','gemini-3-pro-image-preview',19,true,false,'Nano Banana Pro','system'),
          ('image','black-forest-labs','flux-1.1-pro',20,true,false,'Flux 1.1 Pro','system'),
          ('image','stability','stable-diffusion-3-5',30,true,false,'SD 3.5','system'),
          ('image','google','imagen-4.0-generate-001',40,true,true,'Imagen 4.0 default route','system'),
          ('image','google','imagen-4.0-fast-generate-001',41,true,false,'Imagen 4 Fast','system'),
          ('image','google','imagen-4.0-ultra-generate-001',42,true,false,'Imagen 4 Ultra','system'),
          ('image','kling','kling-v2',70,true,false,'Kling v2 text-to-image','system'),
          ('image','kling','kling-v2-1',71,true,false,'Kling v2.1 text-to-image','system'),
          ('image','kling','kling-v2-new',72,true,false,'Kling v2 image-to-image','system'),
          ('image','codex','codex-gpt-image-2',90,true,false,'Codex 구독 로그인 필요. 텍스트 기반 이미지 생성','system'),
          ('image','antigravity','agy-nano-banana-2',91,true,false,'Antigravity 구독 로그인 필요. 텍스트 기반 이미지 생성','system'),
          ('video','runway','gen-4-turbo',10,true,false,'Gen-4 Turbo','system'),
          ('video','kling','kling-2.0',20,true,false,'Kling 2.0','system'),
          ('video','kling','kling-v2',21,true,false,'Kling v2 text/image-to-video','system'),
          ('video','kling','kling-v3',22,true,false,'Kling v3 text/image-to-video','system'),
          ('video','pika','pika-2.2',30,true,false,'Pika 2.2','system'),
          ('video','google','veo-3.0-generate-preview',40,true,false,'Veo 3.0','system'),
          ('music','suno','suno-v4',10,true,true,'Suno v4','system'),
          ('music','udio','udio-3.0',20,true,false,'Udio 3.0','system'),
          ('music','meta','musicgen-large',30,false,false,'MusicGen Large','system'),
          ('audio','elevenlabs','eleven-v3',10,true,true,'ElevenLabs v3','system'),
          ('audio','openai','tts-1-hd',20,true,false,'OpenAI TTS HD','system'),
          ('audio','google','google-wavenet-tts',30,false,false,'WaveNet TTS','system'),
          ('runner_llm','codex','gpt-5.6-sol',5,true,true,'Runner/review primary from settings order','system'),
          ('runner_llm','codex','gpt-5.6-terra',6,true,false,'Runner/review fallback from settings order','system'),
          ('runner_llm','codex','gpt-5.6-luna',7,true,false,'Runner/review fallback from settings order','system'),
          ('runner_llm','anthropic','claude-opus-5',10,true,false,'Claude fallback after Codex 5.6 family','system'),
          ('runner_llm','openai','gpt-5.5',20,true,false,'GPT-5.5 legacy backup','system'),
                   ('runner_llm','google','gemini-2.5-pro',30,false,false,'Google commercial route disabled by default','system'),
                  ('background_llm','qwen','qwen-turbo',10,true,true,'Background synthesis primary without Google','system'),
                  ('background_llm','anthropic','claude-haiku-4-5-20251001',20,true,false,'Background fallback via central auth','system'),
                  ('search','searxng','searxng-local',10,true,true,'Self-hosted metasearch default','system'),
                  ('search','naver','naver-search',20,true,false,'Korean search route','system'),
                  ('deep_research','self','smart-search-synthesis',10,true,true,'AADS native deep research: search/crawl + LLM synthesis','system'),
                  ('deep_research','anthropic','claude-sonnet-4-6',20,true,false,'Research synthesis fallback','system'),
                  ('url_analyze','self','jina-crawl4ai-synthesis',10,true,true,'Jina/Crawl4AI extraction with LLM synthesis','system'),
                  ('image_analyze','anthropic','claude-vision',10,true,true,'Claude vision analysis route','system'),
                  ('image_analyze','qwen','qwen-vl-plus',20,true,false,'Qwen vision fallback','system'),
                  ('video_analyze','qwen','qwen-vl-plus',10,true,true,'Frame extraction + Qwen/Claude vision route','system'),
                  ('embedding','pc_ollama','qwen3-embedding:0.6b',10,true,true,'Local PC Agent Ollama embedding primary','system'),
                  ('embedding','pc_ollama','bge-m3',20,true,false,'Local PC Agent Ollama embedding fallback','system'),
                  ('embedding','openai','text-embedding-3-small',30,true,false,'External embedding fallback when key is active','system'),
                  ('semantic_search','self','pgvector-cosine',10,true,true,'pgvector semantic search over stored embeddings','system'),
                  ('visual_qa','anthropic','claude-vision',10,true,true,'Visual QA without Google','system'),
                  ('fact_check','self','smart-search-synthesis',10,true,true,'Search/crawl based fact check route','system'),
                  ('code_exec','codex','gpt-5.6-sol',10,true,true,'Codex CLI/code execution route','system')
        ) AS seed(route_key, provider, model_id, display_order, is_enabled, is_default, notes, updated_by)
        ON CONFLICT (route_key, provider, model_id) DO NOTHING
    """)


async def _ensure_model_routing_preferences_table() -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS model_routing_preferences (
                route_key TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                display_order INTEGER NOT NULL DEFAULT 100,
                is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                is_default BOOLEAN NOT NULL DEFAULT FALSE,
                notes TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_by TEXT NOT NULL DEFAULT 'system',
                PRIMARY KEY (route_key, provider, model_id),
                CONSTRAINT model_routing_preferences_route_key_chk
                    CHECK (route_key IN ('image', 'edit_image', 'video', 'llm'))
            )
            """
        )
        await conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_model_routing_preferences_one_default
            ON model_routing_preferences(route_key)
            WHERE is_default = TRUE
            """
        )
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_model_routing_preferences_order
            ON model_routing_preferences(route_key, is_default DESC, is_enabled DESC, display_order ASC)
            """
        )
        await conn.execute(
            'ALTER TABLE model_routing_preferences '
            'DROP CONSTRAINT IF EXISTS model_routing_preferences_route_key_chk'
        )
        await conn.execute(
            'ALTER TABLE model_routing_preferences ADD COLUMN IF NOT EXISTS display_name TEXT'
        )
        await conn.execute(
            'ALTER TABLE model_routing_preferences ADD COLUMN IF NOT EXISTS family TEXT'
        )
        await conn.execute(
            'ALTER TABLE model_routing_preferences ADD COLUMN IF NOT EXISTS category TEXT'
        )
        await _seed_media_models(conn)


def _build_chat_preference_key(model_id: str, provider: str | None = None, preference_key: str | None = None) -> tuple[str, str, str]:
    return build_chat_preference_key(model_id, provider, preference_key)


def _routing_availability(row: Any) -> str:
    if not row["is_enabled"]:
        return "disabled"
    if not row["registry_model_id"]:
        return "not_registered"
    if row["is_active"] or row["is_executable"]:
        return "available"
    status = str(row["verification_status"] or "").strip().lower()
    if status == "review_required":
        return "review_required"
    return "not_configured"


def _routing_preference_payload(row: Any) -> dict[str, Any]:
    metadata = _coerce_json_object(row["metadata"])
    capabilities = _coerce_json_object(row["capabilities"])
    pricing = _coerce_json_object(row["pricing"])
    availability = _routing_availability(row)
    note = str(row["notes"] or "").strip()
    if not note:
        note = str(
            metadata.get("routing_note")
            or metadata.get("availability_note")
            or metadata.get("discovery_requirement")
            or ""
        ).strip()
    if not note and availability == "not_registered":
        note = "llm_models registry row is missing"
    elif not note and availability == "not_configured":
        note = "provider key or executable runtime has not been verified"
    return {
        "route_key": row["route_key"],
        "provider": row["provider"],
        "model_id": row["model_id"],
        "display_name": row["display_name"] or row["model_id"],
        "execution_model_id": row["execution_model_id"],
        "family": row["family"],
        "category": row["category"],
        "display_order": row["display_order"],
        "is_enabled": row["is_enabled"],
        "is_default": row["is_default"],
        "is_active": row["is_active"],
        "is_selectable": row["is_selectable"],
        "is_executable": row["is_executable"],
        "availability": availability,
        "verification_status": row["verification_status"],
        "notes": note,
        "metadata": metadata,
        **release_date_fields(metadata),
        "capabilities": capabilities,
        "pricing": pricing,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        "updated_by": row["updated_by"],
    }


def _routing_error_model_payload(row: Any) -> dict[str, Any]:
    metadata = _coerce_json_object(row["metadata"])
    note = str(
        metadata.get("availability_note")
        or metadata.get("discovery_requirement")
        or metadata.get("routing_note")
        or ""
    ).strip()
    if not note:
        status = str(row["verification_status"] or "").strip()
        if status == "disabled_billing_depleted":
            note = "provider billing/quota is depleted"
        elif status == "auth_required":
            note = "provider authentication is required"
        elif status == "review_required":
            note = "admin review is required before enabling"
        elif not row["is_active"]:
            note = "model is inactive"
        elif not row["is_executable"]:
            note = "model is not executable"
    return {
        "provider": row["provider"],
        "model_id": row["model_id"],
        "display_name": row["display_name"] or row["model_id"],
        "family": row["family"],
        "category": row["category"],
        "is_active": row["is_active"],
        "is_selectable": row["is_selectable"],
        "is_executable": row["is_executable"],
        "verification_status": row["verification_status"],
        "note": note,
        **release_date_fields(metadata),
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        "last_verified_at": row["last_verified_at"].isoformat() if row["last_verified_at"] else None,
    }


async def _fetch_last_registry_sync() -> dict[str, Any] | None:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT actor, details, created_at
            FROM llm_key_audit_logs
            WHERE event_type = 'registry_sync'
            ORDER BY created_at DESC
            LIMIT 1
            """
        )
    if not row:
        return None
    return {
        "actor": row["actor"],
        "details": _coerce_json_object(row["details"]),
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }


# 모델 선택기가 실제로 읽는 필드. 채팅 페이지는 이 목록으로 드롭다운 하나를
# 채우는데, 전체 응답은 1,005,630B 였고 그중 599,688B(60%)가 metadata 였다
# (2026-09-13 프론트 진단기 실측, 모델 524건). 선택기는 metadata 에서
# alias_of 와 model_source 두 키만 본다.
_SELECTOR_FIELDS = (
    "provider", "model_id", "display_name", "input_cost", "output_cost",
    "family", "is_latest", "listing_class",
    "is_active", "is_selectable", "is_executable",
    "status", "unavailable_reason", "next_retry_at",
    "release_date", "release_date_source", "release_date_verified_at",
    "first_seen_at", "last_verified_at",
)
# 채팅 페이지가 별칭 모델을 걸러낼 때 읽는 키들. canonical_model 이 빠지면
# alias 판정이 조용히 어긋난다(page.tsx:2012, 2027).
_SELECTOR_METADATA_KEYS = ("alias_of", "canonical_model", "model_source")


def _slim_for_selector(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """선택기에 필요한 만큼만 남긴다.

    필드를 지우는 게 아니라 **고르는** 방식이다. 레지스트리에 새 필드가 생겨도
    선택기 응답이 조용히 불어나지 않는다.
    """
    out: list[dict[str, Any]] = []
    for row in models:
        item = {key: row.get(key) for key in _SELECTOR_FIELDS if key in row}
        for key in ("first_seen_at", "last_verified_at"):
            value = row.get(key)
            item[key] = value.isoformat() if hasattr(value, "isoformat") else value
        meta = row.get("metadata")
        if isinstance(meta, str):
            meta = _coerce_json_object(meta)
        if isinstance(meta, dict):
            trimmed = {k: meta[k] for k in _SELECTOR_METADATA_KEYS if k in meta}
            if trimmed:
                item["metadata"] = trimmed
        out.append(item)
    return out


@router.get("")
async def list_llm_models(
    provider: str | None = Query(None),
    active_only: bool = Query(False),
    view: str = Query("full", description="full | selector — selector 는 모델 선택기용 축약"),
    include_unavailable: bool = Query(
        False, description="active_only=true 에서도 감지됨·사용 불가(detected_unavailable) 행을 포함"),
) -> dict[str, Any]:
    # Include blocked discoveries only in this presentation API, never runtime queries.
    # active_only=True 기본은 활성 행만 — detected_unavailable 은 옵트인(`is True`: 직접 호출 시 Query 객체 방지).
    with_unavailable = include_unavailable is True
    rows = await list_registered_models(provider=provider, active_only=False)
    models = []
    # Classify the whole catalog so visibility options cannot relabel an older
    # model as latest or turn a dated snapshot into an undated model.
    for row in annotate_latest(rows):
        blocked = detected_unavailable_fields(row)
        if active_only and not row.get("is_active") and not (blocked and with_unavailable):
            continue
        models.append({**row, **blocked})
    models = [row for row in models if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS]
    # 기본값은 full 이다. 관리 화면 등 기존 호출부의 응답을 바꾸지 않는다.
    if str(view or "").strip().lower() == "selector":
        models = _slim_for_selector([
            row for row in models if row["model_id"] not in SUBSCRIPTION_IMAGE_MODELS
        ])
    return {"models": models, "total": len(models)}


@router.get("/providers/summary")
async def get_provider_summary() -> dict[str, Any]:
    summaries = [row for row in await list_provider_summaries()
                 if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS]
    last_sync = await _fetch_last_registry_sync()
    try:
        freshness = await list_provider_discovery_freshness()
    except Exception:
        logger.exception("llm_models.discovery_freshness_failed")
        freshness = {}
    try:
        model_freshness = await get_model_freshness_report()
    except Exception:
        logger.exception("llm_models.model_freshness_failed")
        model_freshness = {}
    per_provider = model_freshness.get("providers") or {}
    # 요약 캐시를 오염시키지 않도록 복사본에 붙인다.
    summaries = [
        {
            **row,
            "discovery_freshness": freshness.get(row["provider"]),
            "model_freshness": per_provider.get(row["provider"]),
        }
        for row in summaries
    ]
    return {
        "providers": summaries,
        "keyed_providers_without_collector": model_freshness.get("keyed_providers_without_collector", []),
        "skipped_or_failed_24h_providers": model_freshness.get("skipped_or_failed_24h_providers", []),
        "skipped_or_failed_24h": model_freshness.get("skipped_or_failed_24h", []),
        "model_freshness_window_days": model_freshness.get("window_days"),
        "latest_confirmed_providers": sorted(p for p, f in freshness.items() if f["latest_confirmed"]),
        "not_latest_confirmed_providers": sorted(p for p, f in freshness.items() if not f["latest_confirmed"]),
        "stale_providers": sorted(p for p, f in freshness.items() if f["state"] == "stale"),
        "total": len(summaries),
        "active_provider_count": sum(1 for row in summaries if row.get("active_model_count", 0) > 0),
        "runtime_executable_provider_count": sum(1 for row in summaries if row.get("runtime_executable")),
        "auto_discovery_supported_provider_count": sum(1 for row in summaries if row.get("auto_discovery_supported")),
        "template_runtime_only_providers": [
            row["provider"]
            for row in summaries
            if row.get("runtime_executable") and not row.get("auto_discovery_supported")
        ],
        "rate_limited_provider_count": sum(1 for row in summaries if row.get("status") == "rate_limited"),
        "review_required_providers": [row["provider"] for row in summaries if row.get("requires_admin_review")],
        "last_sync_at": last_sync["created_at"] if last_sync else None,
        "last_sync_reason": (last_sync["details"].get("reason") if last_sync else None),
        "last_sync_actor": (last_sync["actor"] if last_sync else None),
        "normalized_providers": (last_sync["details"].get("normalized_providers") if last_sync else {}) or {},
    }


@router.get("/freshness")
async def get_model_freshness() -> dict[str, Any]:
    return await get_model_freshness_report()


@router.get("/discovery-runs")
async def list_model_discovery_runs(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, provider, status, discovered_count, active_count, error, details, triggered_by, reason, created_at
            FROM llm_model_discovery_runs
            ORDER BY created_at DESC, id DESC
            LIMIT $1
            """,
            limit,
        )
    runs = [
        {
            "id": row["id"],
            "provider": row["provider"],
            "status": row["status"],
            "freshness": classify_stored_discovery_run(
                status=row["status"],
                error=row["error"],
                details=row["details"],
                created_at=row["created_at"],
            ),
            "discovered_count": row["discovered_count"],
            "active_count": row["active_count"],
            "error": row["error"],
            "details": _coerce_json_object(row["details"]),
            "triggered_by": row["triggered_by"],
            "reason": row["reason"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]
    return {"runs": runs, "total": len(runs)}


@router.get("/providers/{provider}/timeline")
async def get_provider_timeline(provider: str, limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    normalized = normalize_provider(provider)
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, provider, key_name, event_type, actor, details, created_at
            FROM llm_key_audit_logs
            WHERE provider = $1
               OR event_type = 'registry_sync'
            ORDER BY created_at DESC
            LIMIT $2
            """,
            normalized,
            limit,
        )
    timeline = [
        {
            "id": row["id"],
            "provider": row["provider"],
            "key_name": row["key_name"],
            "event_type": row["event_type"],
            "actor": row["actor"],
            "details": _coerce_json_object(row["details"]),
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        }
        for row in rows
    ]
    return {"timeline": timeline, "total": len(timeline)}


@router.get("/chat-preferences")
async def get_chat_model_preferences() -> dict[str, Any]:
    await _ensure_chat_model_preferences_table()
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT preference_key, provider, model_id, display_order, is_hidden, is_favorite, is_pinned, updated_at, updated_by
            FROM chat_model_preferences
            ORDER BY is_pinned DESC, is_favorite DESC, display_order ASC, provider ASC, model_id ASC
            """
        )
    preferences = [
        {
            "preference_key": row["preference_key"],
            "provider": row["provider"],
            "model_id": row["model_id"],
            "display_order": row["display_order"],
            "is_hidden": row["is_hidden"],
            "is_favorite": row["is_favorite"],
            "is_pinned": row["is_pinned"],
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
            "updated_by": row["updated_by"],
        }
        for row in rows if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS
    ]
    return {"preferences": preferences, "total": len(preferences)}


@router.put("/chat-preferences")
async def update_chat_model_preferences(items: list[ChatModelPreferenceInput]) -> dict[str, Any]:
    await _ensure_chat_model_preferences_table()
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            for item in items:
                preference_key, provider, model_id = _build_chat_preference_key(
                    item.model_id,
                    provider=item.provider,
                    preference_key=item.preference_key,
                )
                await conn.execute(
                    """
                    INSERT INTO chat_model_preferences (
                        preference_key, provider, model_id, display_order, is_hidden, is_favorite, is_pinned, updated_at, updated_by
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), 'settings_ui')
                    ON CONFLICT (preference_key)
                    DO UPDATE SET
                        provider = EXCLUDED.provider,
                        model_id = EXCLUDED.model_id,
                        display_order = EXCLUDED.display_order,
                        is_hidden = EXCLUDED.is_hidden,
                        is_favorite = EXCLUDED.is_favorite,
                        is_pinned = EXCLUDED.is_pinned,
                        updated_at = NOW(),
                        updated_by = EXCLUDED.updated_by
                    """,
                    preference_key,
                    provider,
                    model_id,
                    item.display_order,
                    item.is_hidden,
                    item.is_favorite,
                    item.is_pinned,
                )
        rows = await conn.fetch(
            """
            SELECT preference_key, provider, model_id, display_order, is_hidden, is_favorite, is_pinned, updated_at, updated_by
            FROM chat_model_preferences
            ORDER BY is_pinned DESC, is_favorite DESC, display_order ASC, provider ASC, model_id ASC
            """
        )
    preferences = [
        {
            "preference_key": row["preference_key"],
            "provider": row["provider"],
            "model_id": row["model_id"],
            "display_order": row["display_order"],
            "is_hidden": row["is_hidden"],
            "is_favorite": row["is_favorite"],
            "is_pinned": row["is_pinned"],
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
            "updated_by": row["updated_by"],
        }
        for row in rows if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS
    ]
    return {"ok": True, "preferences": preferences, "total": len(preferences)}


@router.get("/routing-preferences")
async def get_model_routing_preferences() -> dict[str, Any]:
    await _ensure_model_routing_preferences_table()
    pool = get_pool()
    try:
        async with pool.acquire() as conn:
            await cli_model_autoreg.register_chat_llm_candidates(conn)
    except Exception as exc:
        logger.warning("llm_models.chat_llm_autosync_failed: %s", str(exc)[:200])
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT pref.route_key, pref.provider, pref.model_id,
                   pref.display_order, pref.is_enabled, pref.is_default,
                   pref.notes, pref.updated_at, pref.updated_by,
                   models.model_id AS registry_model_id,
                   models.display_name, models.family, models.category,
                   models.execution_model_id, models.is_active,
                   models.is_selectable, models.is_executable,
                   models.verification_status, models.metadata,
                   models.capabilities, models.pricing
            FROM model_routing_preferences AS pref
            LEFT JOIN LATERAL (
                SELECT m.model_id, m.display_name, m.family, m.category,
                       m.execution_model_id, m.is_active, m.is_selectable,
                       m.is_executable, m.verification_status, m.metadata,
                       m.capabilities, m.pricing, m.updated_at, m.id
                FROM llm_models AS m
                WHERE m.provider = pref.provider
                  AND (m.model_id = pref.model_id OR m.execution_model_id = pref.model_id)
                ORDER BY CASE WHEN m.model_id = pref.model_id THEN 0 ELSE 1 END,
                         m.updated_at DESC NULLS LAST, m.id DESC
                LIMIT 1
            ) AS models ON TRUE
            ORDER BY CASE pref.route_key
                         WHEN 'llm' THEN 1
                         WHEN 'background_llm' THEN 2
                         WHEN 'runner_llm' THEN 3
                         WHEN 'search' THEN 4
                         WHEN 'deep_research' THEN 5
                         WHEN 'url_analyze' THEN 6
                         WHEN 'fact_check' THEN 7
                         WHEN 'image_analyze' THEN 8
                         WHEN 'video_analyze' THEN 9
                         WHEN 'visual_qa' THEN 10
                         WHEN 'embedding' THEN 11
                         WHEN 'semantic_search' THEN 12
                         WHEN 'image' THEN 13
                         WHEN 'edit_image' THEN 14
                         WHEN 'video' THEN 15
                         WHEN 'music' THEN 16
                         WHEN 'audio' THEN 17
                         WHEN 'code_exec' THEN 18
                         ELSE 99
                     END,
                     pref.is_default DESC,
                     pref.is_enabled DESC,
                     pref.display_order ASC,
                     pref.provider ASC,
                     pref.model_id ASC
            """
        )
        error_rows = await conn.fetch(
            """
            SELECT provider, model_id, display_name, family, category,
                   is_active, is_selectable, is_executable,
                   verification_status, metadata, updated_at, last_verified_at
            FROM llm_models
            WHERE COALESCE(verification_status, '') NOT IN ('', 'verified', 'ok')
               OR is_active = FALSE
               OR is_executable = FALSE
            ORDER BY CASE
                         WHEN verification_status IN ('disabled_billing_depleted', 'auth_required', 'rate_limited') THEN 1
                         WHEN verification_status = 'review_required' THEN 2
                         WHEN is_active = FALSE OR is_executable = FALSE THEN 3
                         ELSE 4
                     END,
                     provider ASC,
                     model_id ASC
            LIMIT 200
            """
        )
        preferences = [_routing_preference_payload(row) for row in rows
                       if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS
                       and not str(row["route_key"]).startswith("llm_fallback:openrouter/")]
    route_counts: dict[str, int] = {}
    default_models: dict[str, str] = {}
    blocked_counts: dict[str, int] = {}
    for item in preferences:
        route_key = str(item["route_key"])
        route_counts[route_key] = route_counts.get(route_key, 0) + 1
        if item["is_default"]:
            default_models[route_key] = item["model_id"]
        if item["is_enabled"] and item["availability"] != "available":
            blocked_counts[route_key] = blocked_counts.get(route_key, 0) + 1
    fallback_chain = [
        item
        for item in preferences
        if item["route_key"] == "llm" and item["is_enabled"]
    ]
    runner_fallback_chain = [
        item
        for item in preferences
        if item["route_key"] == "runner_llm" and item["is_enabled"]
    ]
    return {
        "auto_routing": {
            "default_model": next((
                {key: item[key] for key in ("provider", "model_id", "display_name")}
                for item in preferences if item["route_key"] == "llm" and item["is_default"]
            ), None),
            "intent_policies": [
                {"intent": item["route_key"][7:], "provider": item["provider"], "model_id": item["model_id"]}
                for item in preferences if item["route_key"].startswith("intent_") and item["is_default"]
            ],
        },
        "preferences": preferences,
        "total": len(preferences),
        "route_keys": [k for k in AI_ROUTE_KEYS if not k.startswith("intent_")],
        "route_groups": ROUTE_GROUPS,
        "route_counts": route_counts,
        "default_models": default_models,
        "blocked_counts": blocked_counts,
        "fallback_chain": fallback_chain,
        "runner_fallback_chain": runner_fallback_chain,
        "error_models": [_routing_error_model_payload(row) for row in error_rows
                         if row["provider"] not in DEFAULT_HIDDEN_PROVIDERS],
    }


class FallbackCandidateInput(BaseModel):
    provider: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    display_order: int = Field(100, ge=0)
    is_enabled: bool = True


class FallbackChainUpdate(BaseModel):
    chain: list[FallbackCandidateInput]


@router.get("/fallback-chains")
async def get_fallback_chains() -> dict[str, Any]:
    from app.services.model_selector import GLOBAL_FALLBACK_EXCLUDED_PROVIDERS

    routing = await get_model_routing_preferences()
    chains: dict[str, dict[str, Any]] = {}
    global_chain = []
    for item in routing["preferences"]:
        route = item["route_key"]
        if route != "llm" and not route.startswith("llm_fallback:"):
            continue
        candidate = {key: item[key] for key in (
            "provider", "model_id", "display_order", "is_enabled", "availability",
        )}
        candidate["excluded_reason"] = (
            "global_provider_excluded:" + item["provider"]
            if route == "llm" and item["provider"] in GLOBAL_FALLBACK_EXCLUDED_PROVIDERS else None
        )
        if route == "llm":
            global_chain.append(candidate)
        else:
            provider, model_id = route[len("llm_fallback:"):].split("/", 1)
            chains.setdefault(route, {"source_provider": provider, "source_model_id": model_id, "chain": []})["chain"].append(candidate)
    for chain in chains.values():
        chain["chain"].sort(key=lambda item: (item["display_order"], item["provider"], item["model_id"]))
    return {"chains": list(chains.values()), "global_chain": global_chain}


@router.put("/fallback-chains/{provider}/{model_id:path}")
async def update_fallback_chain(provider: str, model_id: str, req: FallbackChainUpdate) -> dict[str, Any]:
    from app.services.model_selector import invalidate_fallback_chain_cache

    await _ensure_model_routing_preferences_table()
    source = (normalize_provider(provider.strip().lower()), model_id.strip())
    candidates = []
    seen = set()
    for item in req.chain:
        identity = (normalize_provider(item.provider.strip().lower()), item.model_id.strip())
        if identity == source or identity in seen or not all(identity):
            raise HTTPException(422, "Self or duplicate fallback candidate")
        seen.add(identity)
        candidates.append((identity, item))
    route_key = f"llm_fallback:{source[0]}/{source[1]}"
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            # Serialize replacements even when this route has no existing rows.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", route_key)
            for identity in [source, *(identity for identity, _ in candidates)]:
                if not await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM llm_models WHERE provider = $1 AND model_id = $2)", *identity,
                ):
                    raise HTTPException(422, "Model is not registered in llm_models")
            await conn.execute("DELETE FROM model_routing_preferences WHERE route_key = $1", route_key)
            for (candidate_provider, candidate_model), item in candidates:
                await conn.execute(
                    """INSERT INTO model_routing_preferences
                       (route_key, provider, model_id, display_order, is_enabled, is_default, updated_by)
                       VALUES ($1, $2, $3, $4, $5, FALSE, 'settings_ui')""",
                    route_key, candidate_provider, candidate_model, item.display_order, item.is_enabled,
                )
    invalidate_fallback_chain_cache()
    return {"source_provider": source[0], "source_model_id": source[1], "chain": [
        {"provider": identity[0], "model_id": identity[1], "display_order": item.display_order, "is_enabled": item.is_enabled}
        for identity, item in candidates
    ]}


@router.put("/routing-preferences")
async def update_model_routing_preferences(req: ModelRoutingPreferencesUpdate) -> dict[str, Any]:
    await _ensure_model_routing_preferences_table()
    await _ensure_chat_model_preferences_table()
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            for item in req.preferences:
                provider = (
                    normalize_provider(item.provider)
                    if item.route_key in ('llm', 'runner_llm')
                    else item.provider.strip().lower()
                )
                model_id = item.model_id.strip()
                if item.is_default:
                    await conn.execute(
                        """
                        UPDATE model_routing_preferences
                        SET is_default = FALSE, updated_at = NOW(), updated_by = 'settings_ui'
                        WHERE route_key = $1 AND is_default = TRUE
                        """,
                        item.route_key,
                    )
                await conn.execute(
                    """
                    INSERT INTO model_routing_preferences (
                        route_key, provider, model_id, display_order,
                        is_enabled, is_default, notes, updated_at, updated_by
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, NOW(), 'settings_ui')
                    ON CONFLICT (route_key, provider, model_id)
                    DO UPDATE SET
                        display_order = EXCLUDED.display_order,
                        is_enabled = EXCLUDED.is_enabled,
                        is_default = EXCLUDED.is_default,
                        notes = EXCLUDED.notes,
                        updated_at = NOW(),
                        updated_by = EXCLUDED.updated_by
                    """,
                    item.route_key,
                    provider,
                    model_id,
                    item.display_order,
                    item.is_enabled,
                    item.is_default,
                    item.notes or "",
                )
                if item.route_key == "llm" and item.is_default:
                    preference_key, pref_provider, pref_model = _build_chat_preference_key(
                        model_id,
                        provider=provider,
                    )
                    await conn.execute(
                        """
                        INSERT INTO chat_model_preferences (
                            preference_key, provider, model_id, display_order,
                            is_hidden, is_favorite, is_pinned, updated_at, updated_by
                        )
                        VALUES ($1, $2, $3, 0, FALSE, TRUE, TRUE, NOW(), 'settings_ui')
                        ON CONFLICT (preference_key)
                        DO UPDATE SET
                            provider = EXCLUDED.provider,
                            model_id = EXCLUDED.model_id,
                            display_order = EXCLUDED.display_order,
                            is_hidden = FALSE,
                            is_favorite = TRUE,
                            is_pinned = TRUE,
                            updated_at = NOW(),
                            updated_by = EXCLUDED.updated_by
                        """,
                        preference_key,
                        pref_provider,
                        pref_model,
                    )
    from app.services.model_selector import invalidate_fallback_chain_cache
    invalidate_fallback_chain_cache()
    return await get_model_routing_preferences()


@router.post("/sync")
async def sync_llm_models() -> dict[str, Any]:
    return await sync_model_registry(triggered_by="llm_models_api", reason="manual_api")
