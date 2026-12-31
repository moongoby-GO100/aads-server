"""
CEO Chat 도구 정의 및 실행 (AADS-157 + AADS-159)

5개 기존 도구: read_file, read_github, search_logs, query_db, fetch_url
12개 browser 도구: browser_connect, browser_navigate, browser_snapshot,
                   browser_screenshot, browser_click, browser_fill,
                   browser_press_key, browser_select_option, browser_check,
                   browser_upload_file, browser_download, browser_tab_list,
                   browser_clear_site_session, browser_dismiss_site_popups

보안 규칙 (하드코딩, LLM 우회 불가):
  - read_file: /root/aads/ 하위만 허용. /etc, /proc, /root/.ssh 차단
  - query_db: SELECT만 허용. INSERT/UPDATE/DELETE/DROP/ALTER 차단
  - search_logs: 최근 100줄, 최대 10KB
  - fetch_url: 최대 20KB
  - browser: 허용 도메인만 접근 (*.newtalk.kr, github.com, localhost)
"""
import asyncio
import json
import asyncpg
import base64
import functools
import httpx
import inspect
import ipaddress
import logging
import os
import re
import shlex
import socket
import subprocess
import uuid
from datetime import date as _date, datetime

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from app.core.ssh_options import run_ssh
from app.services import mockup_gate_rules as _mockup_rules
from app.services.tool_registry import (
    CLEAR_SITE_SESSION_DESCRIPTION,
    DISMISS_SITE_POPUPS_DESCRIPTION,
    browser_session_props,
    clear_site_session_schema,
    dismiss_site_popups_schema,
)

logger = logging.getLogger(__name__)
_GLOBAL_TASK_SCOPES = frozenset({"all", "global"})
_AGENT_VAULT_BROWSER_TEST_TIMEOUT_SECONDS = float(
    os.getenv("AADS_AGENT_VAULT_BROWSER_TEST_TIMEOUT_SECONDS", "45")
)
_E2E_CREDENTIAL_BROWSER_TEST_TIMEOUT_SECONDS = float(
    os.getenv("AADS_E2E_CREDENTIAL_BROWSER_TEST_TIMEOUT_SECONDS", "40")
)
_E2E_CREDENTIAL_HEADLESS_MARGIN_SECONDS = 5.0


def _e2e_credential_browser_timeout() -> float:
    """바깥 wait_for 는 adapter 의 headless 기동 상한보다 항상 커야 한다 (상한 역전 방지)."""
    from app.browser_bridge.aads_adapter import _HEADLESS_LAUNCH_TIMEOUT_SECONDS

    return max(
        _E2E_CREDENTIAL_BROWSER_TEST_TIMEOUT_SECONDS,
        _HEADLESS_LAUNCH_TIMEOUT_SECONDS + _E2E_CREDENTIAL_HEADLESS_MARGIN_SECONDS,
    )


_AGENT_VAULT_API_LOGIN_TARGETS = {
    "go100.newtalk.kr": {
        "api_path": "/api/v1/auth/login",
        "token_field": "access_token",
        "callback_path": "/auth/callback",
        "return_param": "return_to",
        "default_return_path": "/go100/command-center",
        "login_path": "/auth/login",
        "storage_keys": ("token", "access_token"),
        "cookie_names": ("token", "access_token"),
    },
    "v2.newtalk.kr": {
        "api_path": "/api/auth/login",
        "token_field": "token",
        "identity_field": "login",
        "callback_path": "",
        "return_param": "",
        "default_return_path": "/admin/dashboard",
        "login_path": "/login",
        "storage_keys": ("newtalk_token",),
        "cookie_names": ("newtalk_token",),
    },
}

_SECRET_PARAM_KEYS = {
    "password", "passwd", "pwd", "password_enc", "secret",
    "client_secret", "token", "auth_token", "access_token",
    "refresh_token", "api_key", "authorization",
}


def _aads_local_workdir() -> str:
    """Return the AADS repo root in both Docker and host test environments."""
    if Path("/app/app/main.py").exists():
        return "/app"
    return str(Path(__file__).resolve().parents[2])


def sanitize_tool_params(value: Any) -> Any:
    """도구 입력/이벤트에서 비밀번호와 토큰류를 마스킹."""
    if isinstance(value, dict):
        return {
            k: "********" if str(k).lower() in _SECRET_PARAM_KEYS else sanitize_tool_params(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_tool_params(item) for item in value]
    return value


def _resolve_task_scope(params: Dict[str, Any], chat_session_id: str = "") -> tuple[str, str]:
    """작업 상태 조회 기본 범위를 현재 채팅 세션으로 고정한다."""
    scope = str(params.get("scope", "") or "").strip().lower()
    if scope in _GLOBAL_TASK_SCOPES:
        return "all", ""

    from app.services.tool_executor import _resolve_bound_chat_session_id

    session_id = _resolve_bound_chat_session_id(
        chat_session_id or params.get("session_id", "")
    )
    if session_id:
        return "current_session", session_id
    return "all", ""


# ─── 도구 정의 (Anthropic tool_use 포맷) ──────────────────────────────────────
TOOL_DEFINITIONS: List[Dict] = [
    {
        "name": "read_file",
        "description": "contabo116 로컬 파일 읽기. /root/aads/ 하위만 허용. 최대 50KB.\n예: read_file(path='/root/aads/aads-server/app/main.py')",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "읽을 파일의 절대 경로 (예: /root/aads/aads-docs/HANDOVER.md)",
                }
            },
            "required": ["path"],
        },
    },
    {
        "name": "read_github",
        "description": "moongoby-GO100 GitHub 레포의 파일을 raw URL로 읽기. 최대 50KB.\n예: read_github(path='HANDOVER.md', repo='aads-docs')",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "레포 내 파일 경로 (예: aads-docs/HANDOVER.md 또는 HANDOVER.md)",
                },
                "repo": {
                    "type": "string",
                    "description": "레포 이름 (기본값: aads-docs)",
                    "default": "aads-docs",
                },
                "branch": {
                    "type": "string",
                    "description": "브랜치 이름 (기본값: main)",
                    "default": "main",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_logs",
        "description": "Docker 컨테이너 로그 또는 journalctl에서 최근 100줄 검색. 최대 10KB.\n허용 소스: aads-server, aads-dashboard, aads-postgres, aads-redis, aads-litellm, aads-core, journalctl.\n예: search_logs(source='aads-server', keyword='ERROR')",
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "로그 소스: Docker 컨테이너 이름(예: aads-server) 또는 'journalctl'",
                },
                "keyword": {
                    "type": "string",
                    "description": "검색할 키워드 (선택, 없으면 전체 최근 100줄 반환)",
                },
            },
            "required": ["source"],
        },
    },
    {
        "name": "query_db",
        "description": "AADS 내부 PostgreSQL SELECT 쿼리 실행. SELECT 전용, 최대 50행.\n다른 프로젝트 DB는 query_project_database 사용.\n예: query_db(sql='SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT 5')",
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "실행할 SELECT SQL 쿼리 (예: SELECT * FROM task_tracking LIMIT 10)",
                }
            },
            "required": ["sql"],
        },
    },
    {
        "name": "fetch_url",
        "description": "외부 URL GET 요청. 응답 최대 20KB. HTML/JSON 모두 지원.\n예: fetch_url(url='https://aads.newtalk.kr/api/v1/health')",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "GET 요청할 URL (예: https://aads.newtalk.kr/api/v1/health)",
                }
            },
            "required": ["url"],
        },
    },
    # ── Browser 도구 (AADS-159 + Browser Bridge) ───────────────────────────
    {
        "name": "browser_connect",
        "description": (
            "CEO 로컬 Chrome/브라우저 브릿지 세션 연결 상태 조회, one-time pairing 생성, 세션 선택, "
            "PC Agent CDP 세션 자동 준비, 업무 키 전용 세션 확보. OTP/로그인이 필요한 화면은 먼저 create_pairing, ensure_pc_cdp, ensure_work_session으로 "
            "브라우저 세션을 연결한 뒤 기존 browser_* 도구를 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "status | create_pairing | select | ensure_pc_cdp | ensure_work_session",
                    "enum": ["status", "create_pairing", "select", "ensure_pc_cdp", "ensure_work_session"],
                    "default": "status",
                },
                "session_id": {
                    "type": "string",
                    "description": "select action에서 활성화할 browser bridge session id",
                },
                "label": {
                    "type": "string",
                    "description": "create_pairing/ensure_pc_cdp/ensure_work_session 시 표시할 세션 라벨",
                    "default": "CEO local Chrome",
                },
                "work_key": {
                    "type": "string",
                    "description": "ensure_work_session 시 사용할 업무 키. 예: ntv2-sinsang-registration, ntv2-china-sourcing-admin, ntv2-vvic-scrape",
                },
                "agent_id": {
                    "type": "string",
                    "description": "ensure_pc_cdp 시 사용할 PC Agent id. 생략하면 capability 라우팅으로 선택",
                },
                "url": {
                    "type": "string",
                    "description": "ensure_pc_cdp 시 Chrome을 열 초기 URL",
                    "default": "about:blank",
                },
                "preferred_port": {
                    "type": "integer",
                    "description": "ensure_pc_cdp 시 선호 CDP 포트",
                },
                "activate": {
                    "type": "boolean",
                    "description": "생성/준비한 세션을 active로 지정할지 여부",
                    "default": False,
                },
                "tenant_id": {
                    "type": "string",
                    "description": "ensure_pc_cdp + AADS URL 조합 시 E2E 로그인 자동 주입에 사용할 tenant_id",
                },
            },
            "required": [],
        },
    },
    {
        "name": "browser_navigate",
        "description": (
            "Playwright 브라우저로 URL 이동. 일반 사이트 접속/렌더링 검증의 1순위 도구입니다. "
            "PC Agent는 Windows 앱, 로컬 파일/프로세스, CEO PC에 이미 열린 로그인 세션 조작이 필요한 경우에만 사용합니다.\n"
            "허용 도메인: *.newtalk.kr, github.com, localhost.\n"
            "이동 후 browser_snapshot으로 페이지 확인.\n예: browser_navigate(url='https://aads.newtalk.kr/')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "이동할 URL (예: https://aads.newtalk.kr/)",
                },
                **browser_session_props(),
            },
            "required": ["url"],
        },
    },
    {
        "name": "browser_snapshot",
        "description": "현재 브라우저 페이지를 텍스트로 관측. 서버 레인은 ARIA 스냅샷, PC 레인은 실제 URL+본문+컨트롤 상태(checked/selected/disabled/대화상자) 요약(ARIA 트리 아님). 탐색 중이면 제한 재시도 후 명시 실패. browser_navigate 후 사용.",
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
    },
    {
        "name": "browser_screenshot",
        "description": "현재 브라우저 페이지(같은 탭) PNG 스크린샷을 접근 통제 아티팩트로 저장하고 REF 참조만 반환(base64 본문 없음, 새로 탐색하지 않음). 시각적 레이아웃 확인용.",
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
    },
    {
        "name": "browser_click",
        "description": (
            "보이는 클릭 가능 요소를 한 번 클릭. 결과는 '클릭 전달됨'과 '후조건 검증됨([클릭 완료])'을 구분한다. "
            "일치 요소가 0개/여러 개/비활성/가려짐이면 클릭하지 않고 사유를 알린다. 효과가 불확실하면 자동 재클릭하지 않는다.\n"
            "예: browser_click(selector='text=저장', expect={'text_present':'저장되었습니다'})"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "클릭할 요소의 CSS selector (예: button#submit, text=로그인). text= 는 클릭 가능한 요소만 대상",
                },
                "nth": {"type": "integer", "description": "일치하는 보이는 요소가 여러 개일 때 선택할 0-기반 순번"},
                "expect": {
                    "type": "object",
                    "description": "클릭 후 기대 후조건. 키: url_contains, url_changed, text_present, text_absent, selector_visible, selector_absent, checked({selector,value})",
                },
                "strict": {"type": "boolean", "description": "기본 true — 보이는 요소가 여러 개면 클릭하지 않고 후보를 알림"},
                **browser_session_props(),
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_fill",
        "description": (
            "브라우저 입력 필드에 텍스트 입력.\n예: browser_fill(selector='input[name=username]', value='admin')\n"
            "Vault 에 저장된 계정은 value 에 '{{vault:username}}' / '{{vault:password}}' 를 쓰면 서버가 현재 사이트의 "
            "계정 값으로 채운다. 비밀번호를 value 에 직접 쓰지 말 것 — Vault 에 계정이 있는 사이트의 비밀번호 칸 평문 입력은 거부된다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "입력 필드의 CSS selector (예: input[name=username])",
                },
                "value": {
                    "type": "string",
                    "description": "입력할 텍스트. Vault 계정이면 '{{vault:username}}' 또는 '{{vault:password}}'. 비밀번호 평문 금지",
                },
                "credential_id": {
                    "type": "string",
                    "description": "Vault 참조 사용 시 특정 항목으로 한정 (선택, 같은 tenant·현재 사이트의 항목만 허용)",
                },
                **browser_session_props(),
            },
            "required": ["selector", "value"],
        },
    },
    {
        "name": "browser_press_key",
        "description": "브라우저에서 키를 입력한다. selector를 지정하면 해당 요소에 포커스 후 입력한다.\n예: browser_press_key(key='Enter') 또는 browser_press_key(selector='input[name=q]', key='Enter')",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "입력할 키. 예: Enter, Tab, Escape, ArrowDown, a"},
                "selector": {"type": "string", "description": "포커스할 요소 CSS selector (선택)"},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["key"],
        },
    },
    {
        "name": "browser_select_option",
        "description": "select 요소의 옵션을 value 또는 표시 텍스트로 선택한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "select 요소 CSS selector"},
                "value": {"type": "string", "description": "선택할 option value 또는 표시 텍스트"},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector", "value"],
        },
    },
    {
        "name": "browser_check",
        "description": "체크박스 또는 라디오 버튼 상태를 설정한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "checkbox/radio 요소 CSS selector"},
                "checked": {"type": "boolean", "description": "체크 여부", "default": True},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_upload_file",
        "description": "file input 요소에 파일을 지정한다. PC Agent 세션에서는 CEO PC 로컬 경로, headless/server 세션에서는 서버 경로를 사용한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "input[type=file] CSS selector"},
                "file_paths": {"type": "array", "items": {"type": "string"}, "description": "업로드할 파일 경로 목록"},
                "file_path": {"type": "string", "description": "단일 업로드 파일 경로"},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_download",
        "description": "다운로드를 유발하는 요소를 클릭하고 다운로드 완료 파일 경로를 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "다운로드 버튼/링크 CSS selector 또는 text=..."},
                "download_dir": {"type": "string", "description": "저장 디렉터리. PC Agent 세션은 CEO PC 경로, 서버 세션은 서버 경로"},
                "timeout_seconds": {"type": "number", "description": "다운로드 대기 시간", "default": 60},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector"],
        },
    },
    {
        "name": "browser_tab_list",
        "description": "현재 열린 브라우저 탭 목록 (URL + 제목). 최대 3탭.",
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
    },
    {
        "name": "browser_clear_site_session",
        "description": CLEAR_SITE_SESSION_DESCRIPTION,
        "input_schema": clear_site_session_schema(),
    },
    {
        "name": "browser_dismiss_site_popups",
        "description": DISMISS_SITE_POPUPS_DESCRIPTION,
        "input_schema": dismiss_site_popups_schema(),
    },
    # ── SSH 원격 파일 접근 도구 (AADS-165) ────────────────────────────────────
    {
        "name": "list_remote_dir",
        "description": "원격 서버의 디렉터리 구조 탐색. 프로젝트명으로 서버·WORKDIR 자동 매핑.\n예: list_remote_dir(project='GO100', path='backend/app', keyword='executor')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (AADS, GO100, SF, NTV2)",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대경로 (선택, 기본: 루트)",
                    "default": "",
                },
                "keyword": {
                    "type": "string",
                    "description": "파일명 검색어 (선택)",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "탐색 깊이 (기본: 3, 최대: 5)",
                    "default": 3,
                },
            },
            "required": ["project"],
        },
    },
    {
        "name": "read_remote_file",
        "description": "원격 서버의 파일 내용 읽기 (코드 분석 1순위 도구). 프로젝트명으로 서버·WORKDIR 자동 매핑. offset/limit으로 부분 읽기 지원.\n예: read_remote_file(project='GO100', file_path='backend/app/main.py')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (AADS, GO100, SF, NTV2)",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 파일 경로 (예: src/main.py)",
                },
                "offset": {
                    "type": "integer",
                    "description": "읽기 시작 줄 번호 (1부터 시작). 생략 시 처음부터.",
                    "default": 1,
                },
                "limit": {
                    "type": "integer",
                    "description": "읽을 최대 줄 수. 생략 시 2000줄. 제한 없음.",
                    "default": 2000,
                },
            },
            "required": ["project", "file_path"],
        },
    },
    # ── 이미지/팩트체크/검색/샌드박스/알림 도구 ──────────────────────────────
    {
        "name": "generate_image",
        "description": "이미지 생성 (gpt-image-2 / imagen-4.0-* / gemini-3.1-flash-image-preview / genspark-image-ui 라우팅 인식). genspark_ui는 로그인된 Browser Bridge/PC Agent 세션으로 생성·다운로드·서버저장 큐를 만든다.\n예: generate_image(prompt='한국 전통 한옥 마을 일러스트', size='1024x1024')",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "생성할 이미지 설명 프롬프트",
                },
                "size": {
                    "type": "string",
                    "description": "이미지 크기 (기본: 1024x1024)",
                    "default": "1024x1024",
                },
                "model_id": {
                    "type": "string",
                    "description": "선택 모델 (예: gpt-image-2, imagen-4.0-generate-001)",
                },
                "provider": {
                    "type": "string",
                    "description": "선택 provider (openai/google/gemini)",
                },
                "session_id": {
                    "type": "string",
                    "description": "요청 채팅 세션 ID",
                },
                "browser_work_key": {
                    "type": "string",
                    "description": "Genspark UI 자동화용 Browser Bridge 업무 키",
                },
                "target_url": {
                    "type": "string",
                    "description": "Genspark agent/chat URL",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "edit_image",
        "description": "이미지 편집 job 생성/실행. DB 기본 라우팅을 우선 사용하고 미설정 시 NOT_CONFIGURED를 반환.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "이미지 편집 지시"},
                "image_path": {"type": "string", "description": "편집할 로컬 이미지 경로"},
                "image_url": {"type": "string", "description": "편집할 이미지 URL 또는 참조"},
                "image_data": {"type": "string", "description": "data URI/base64 이미지"},
                "mask_path": {"type": "string", "description": "선택 마스크 이미지 경로"},
                "size": {"type": "string", "description": "이미지 크기", "default": "1024x1024"},
                "model_id": {"type": "string", "description": "선택 모델"},
                "provider": {"type": "string", "description": "선택 provider"},
                "session_id": {"type": "string", "description": "요청 채팅 세션 ID"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "generate_video",
        "description": "비동기 동영상 생성 job 생성. sora-2, sora-2-pro, veo-3.1-generate-preview, genspark-video-ui 라우팅 문자열을 인식. genspark_ui는 로그인된 Browser Bridge/PC Agent 세션으로 생성·다운로드·서버저장 큐를 만든다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "동영상 생성 프롬프트"},
                "input_refs": {"type": "object", "description": "참조 이미지/비디오/옵션", "default": {}},
                "model_id": {"type": "string", "description": "선택 모델"},
                "provider": {"type": "string", "description": "선택 provider"},
                "session_id": {"type": "string", "description": "요청 채팅 세션 ID"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "video_status",
        "description": "동영상 생성 job 상태 조회.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "generate_video가 반환한 job_id"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "video_download",
        "description": "완료된 동영상 job 결과를 안전 경로에 저장하고 파일 경로/메타데이터를 반환.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "generate_video가 반환한 job_id"},
                "output_dir": {"type": "string", "description": "선택 저장 루트. 생략 시 AADS_MEDIA_OUTPUT_DIR 사용"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "local_model_queue_status",
        "description": "CEO PC 로컬 모델 설치 큐와 PC Agent 연결/lease 상태를 조회한다. scripts/local_model_install_queue.json이 canonical queue다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "선택 PC Agent id"},
                "include_items": {"type": "boolean", "description": "큐 항목 포함 여부", "default": True},
            },
        },
    },
    {
        "name": "local_model_install_test",
        "description": "CEO PC 로컬 모델 큐 항목 하나만 prepare/install/test 한다. 대형 모델 병렬 설치는 하지 않으며 설치/다운로드는 명시 플래그가 필요하다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "local_model_queue_status가 반환한 item_id"},
                "action": {"type": "string", "enum": ["status", "prepare", "install", "test", "install_test"], "default": "prepare"},
                "agent_id": {"type": "string", "description": "선택 PC Agent id"},
                "allow_install": {"type": "boolean", "default": False},
                "allow_download": {"type": "boolean", "default": False},
                "timeout_seconds": {"type": "number", "default": 900},
            },
            "required": ["item_id"],
        },
    },
    {
        "name": "generate_music",
        "description": "CEO PC local_music 비동기 job 생성. 설치/런타임 준비 전에는 queued/prepared 상태만 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "음악/오디오 생성 프롬프트"},
                "input_refs": {"type": "object", "default": {}},
                "model_id": {"type": "string", "description": "선택 로컬 모델"},
                "provider": {"type": "string", "description": "기본 pc_local"},
                "session_id": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "generate_three_d_asset",
        "description": "CEO PC local_3d 비동기 job 생성. 설치/런타임 준비 전에는 queued/prepared 상태만 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "3D asset 생성 프롬프트"},
                "input_refs": {"type": "object", "default": {}},
                "model_id": {"type": "string", "description": "선택 로컬 모델"},
                "provider": {"type": "string", "description": "기본 pc_local"},
                "session_id": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "media_job_status",
        "description": "image/video/music/3D 공통 media_generation_jobs 상태 조회.",
        "input_schema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "media job id"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "local_embed",
        "description": "CEO PC 로컬 Ollama 임베딩 모델(qwen3-embedding:0.6b / bge-m3)로 텍스트 임베딩 벡터 반환. RAG·유사도 검색에 활용.",
        "input_schema": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "임베딩할 텍스트 (단일 문자열)",
                },
                "model": {
                    "type": "string",
                    "description": "임베딩 모델. 기본값: qwen3-embedding:0.6b. 대안: bge-m3",
                    "default": "qwen3-embedding:0.6b",
                },
            },
            "required": ["input"],
        },
    },
    {
        "name": "local_ocr",
        "description": "CEO PC 로컬 OCR로 이미지에서 텍스트 추출. 쇼핑몰 상품 라벨·영수증·문서 인식에 활용.",
        "input_schema": {
            "type": "object",
            "properties": {
                "image_url": {
                    "type": "string",
                    "description": "OCR 처리할 이미지 URL",
                },
                "language": {
                    "type": "string",
                    "description": "인식 언어. 기본값: kor+eng",
                    "default": "kor+eng",
                },
            },
            "required": ["image_url"],
        },
    },
    {
        "name": "fact_check",
        "description": "팩트체크 (DB + 웹 교차검증). 주장의 사실 여부를 검증하고 근거 반환.\n예: fact_check(claim='삼성전자 2025년 매출이 300조를 넘었다')",
        "input_schema": {
            "type": "object",
            "properties": {
                "claim": {
                    "type": "string",
                    "description": "검증할 주장 또는 사실",
                },
            },
            "required": ["claim"],
        },
    },
    {
        "name": "fact_check_multiple",
        "description": "다건 팩트체크. 여러 주장을 한 번에 교차검증.\n예: fact_check_multiple(claims=['주장1', '주장2'])",
        "input_schema": {
            "type": "object",
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "검증할 주장 목록",
                },
            },
            "required": ["claims"],
        },
    },
    {
        "name": "gemini_grounding_search",
        "description": "Gemini 실시간 팩트 검색 (Google Search grounding). 질문에 대해 근거 있는 답변 + 출처 반환.\n예: gemini_grounding_search(query='현재 코스피 지수는?')",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색할 질문",
                },
                "context": {
                    "type": "string",
                    "description": "추가 컨텍스트 (선택)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "execute_sandbox",
        "description": "Docker 격리 환경에서 코드 실행. Python/JavaScript/Bash 지원. 타임아웃 최대 60초.\n예: execute_sandbox(code='print(2+2)', language='python')",
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "실행할 코드",
                },
                "language": {
                    "type": "string",
                    "description": "언어 (python, javascript, bash)",
                    "enum": ["python", "javascript", "bash"],
                    "default": "python",
                },
                "timeout": {
                    "type": "integer",
                    "description": "타임아웃 초 (기본: 30, 최대: 60)",
                    "default": 30,
                },
            },
            "required": ["code"],
        },
    },
    {
        "name": "send_telegram",
        "description": "CEO 텔레그램 알림 전송. 즉시 메시지 발송.\n예: send_telegram(message='배포 완료: AADS v2.1')",
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "전송할 메시지 내용",
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "search_kakao",
        "description": "카카오 검색 API. 웹/블로그/카페 검색.\n예: search_kakao(query='FastAPI 배포 가이드', search_type='web')",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어",
                },
                "search_type": {
                    "type": "string",
                    "description": "검색 유형 (web, blog, cafe)",
                    "enum": ["web", "blog", "cafe"],
                    "default": "web",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_naver",
        "description": "네이버 검색 API. 웹/블로그/뉴스/지식iN/백과/이미지/쇼핑 검색.\n예: search_naver(query='삼성전자 실적', search_type='news')",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어",
                },
                "search_type": {
                    "type": "string",
                    "description": "검색 유형 (webkr, blog, news, kin, encyc, image, shop)",
                    "enum": ["webkr", "blog", "news", "kin", "encyc", "image", "shop"],
                    "default": "webkr",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_naver_multi",
        "description": "네이버 다중 검색. 여러 검색 유형을 동시에 실행하여 종합 결과 반환.\n예: search_naver_multi(query='코스피 전망', types=['news', 'blog', 'webkr'])",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어",
                },
                "types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "검색 유형 목록 (기본: ['webkr', 'news', 'blog'])",
                    "default": ["webkr", "news", "blog"],
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "visual_qa_test",
        "description": "UI 비주얼 QA 테스트. URL의 페이지를 Playwright로 캡처 후 시각적 검증.\n예: visual_qa_test(url='https://aads.newtalk.kr/', checks=['로그인 버튼 존재', '헤더 렌더링'])",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "테스트할 URL",
                },
                "checks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "확인할 항목 목록 (선택)",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "evaluate_alerts",
        "description": "알림 규칙 평가 + 발송. 등록된 모든 알림 규칙을 평가하고 조건 충족 시 발송.\n예: evaluate_alerts()",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "send_alert_message",
        "description": "커스텀 알림 메시지 발송. 레벨별 텔레그램 알림.\n예: send_alert_message(message='서버 디스크 90% 초과', level='critical')",
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "알림 메시지 내용",
                },
                "level": {
                    "type": "string",
                    "description": "알림 레벨 (info, warning, critical)",
                    "enum": ["info", "warning", "critical"],
                    "default": "info",
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "pc_execute",
        "description": (
            "연결된 PC Agent에 명령을 전송하고 결과를 수신합니다. "
            "주요 명령: shell, cmd, powershell, system_info, process_list, file_list, file_read, "
            "file_write, file_upload, file_download, app_launch."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "대상 PC Agent ID (1대만 연결 시 생략 가능)",
                },
                "command_type": {
                    "type": "string",
                    "description": "실행할 명령 유형 (shell, cmd, powershell, system_info, process_list, file_list, file_read, file_write, file_upload, file_download, app_launch 등)",
                },
                "params": {
                    "type": "object",
                    "description": "명령 파라미터",
                    "default": {},
                },
            },
            "required": ["command_type"],
        },
    },
    {
        "name": "device_execute",
        "description": (
            "연결된 디바이스(PC/Android/iOS)에 명령을 실행합니다. "
            "PC 명령은 shell/cmd/powershell/system_info/process_list/file_list/file_read/file_write/"
            "file_upload/file_download/app_launch를 포함합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "대상 디바이스 ID (1대면 생략 가능)",
                },
                "command_type": {
                    "type": "string",
                    "description": "실행할 명령 타입",
                },
                "params": {
                    "type": "object",
                    "description": "명령 파라미터",
                    "default": {},
                },
                "timeout": {
                    "type": "number",
                    "description": "응답 대기 시간(초)",
                    "default": 30,
                },
            },
            "required": ["command_type"],
        },
    },
    {
        "name": "work_item_bind_job",
        "description": "기존 러너 작업을 같은 목표·마일스톤의 업무 카드에 사후 연결한다.",
        "input_schema": {"type": "object", "properties": {
            "job_id": {"type": "string"}, "work_item_id": {"type": "string"}},
            "required": ["job_id", "work_item_id"]},
    },
    # ── Pipeline Runner 도구 (호스트 독립 실행 — 권장) ─────────────────────
    {
        "name": "pipeline_runner_submit",
        "description": "코드 수정/배포 작업을 Pipeline Runner로 제출.\n각 서버의 Runner가 독립적으로 Claude Code를 실행. 서버 재시작 무영향.\n서버매핑: AADS→contabo116, GO100→contabo14, SF/NTV2→cafe24_114, ACCT→cafe24_114(114.207.244.86).\n예: pipeline_runner_submit(project='GO100', instruction='order_executor.py null check 추가')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["GO100", "SF", "NTV2", "AADS", "ACCT"],
                },
                "instruction": {
                    "type": "string",
                    "description": "Claude Code에 보낼 작업 지시 (구체적으로)",
                },
                "max_cycles": {
                    "type": "integer",
                    "description": "최대 검수 반복 (기본: 3)",
                    "default": 3,
                },
                "session_id": {
                    "type": "string",
                    "description": "작업 완료보고를 받을 채팅 세션 UUID. 생략 시 현재 실행 컨텍스트의 세션만 사용하며, 프로젝트 최근 세션으로 대체하지 않습니다.",
                },
                "size": {
                    "type": "string",
                    "description": "작업 규모 — 어드민 러너 모델 설정값에서 자동 선택. 기본값: M",
                    "enum": ["XS", "S", "M", "L", "XL"],
                    "default": "M",
                },
                "worker_model": {
                    "type": "string",
                    "description": "직접 실행 모델. 기본 제출에서는 비워두세요. 이전 실패 재시도, 인증/호환성 문제 우회, 또는 CEO가 반드시 특정 모델을 지시한 경우에만 worker_model_reason과 함께 사용합니다.",
                },
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"], "description": "생략 시 제출 세션의 추론강도 사용"},
                "worker_model_reason": {
                    "type": "string",
                    "description": "직접 모델 지정 사유. worker_model을 저장하려면 필수입니다.",
                },
                "parallel_group": {
                    "type": "string",
                    "description": "병렬 실행 그룹명. 같은 그룹 내 작업은 프로젝트 Lock 없이 동시 실행.",
                },
                "depends_on": {
                    "type": "string",
                    "description": "의존 작업 job_id. 해당 작업 완료(done) 후에만 실행.",
                },
            },
            "required": ["project", "instruction"],
        },
    },
    # ── Pipeline Runner 배치 도구 (AADS-211: 병렬 오케스트레이션) ──────────
    {
        "name": "pipeline_runner_submit_batch",
        "description": "여러 작업을 한 번에 제출하여 병렬 실행.\n같은 배치 내 작업은 자동 parallel_group 할당. depends_on_key로 순서 제어 가능.\n기본은 어드민 러너 모델 설정값을 사용하며, worker_model은 worker_model_reason과 함께 필요한 경우만 지정합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["GO100", "SF", "NTV2", "AADS", "ACCT"],
                },
                "jobs": {
                    "type": "array",
                    "description": "작업 목록 (1~20개)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string", "description": "배치 내 식별자 (예: 'A', 'B')"},
                            "instruction": {"type": "string", "description": "작업 지시"},
                            "size": {"type": "string", "default": "M"},
                            "worker_model": {"type": "string", "description": "직접 실행 모델. 기본 제출에서는 비워둡니다."},
                            "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"], "description": "생략 시 제출 세션의 추론강도 사용"},
                            "worker_model_reason": {"type": "string", "description": "직접 모델 지정 사유. worker_model 저장 시 필수입니다."},
                            "depends_on_key": {"type": "string", "description": "선행 작업의 key (완료 후 실행)"},
                        },
                        "required": ["key", "instruction"],
                    },
                },
                "parallel_group": {
                    "type": "string",
                    "description": "병렬 그룹명 (미지정 시 batch-{uuid} 자동 생성)",
                },
                "max_cycles": {
                    "type": "integer",
                    "description": "최대 검수 반복 (기본: 3)",
                    "default": 3,
                },
                "session_id": {
                    "type": "string",
                    "description": "작업 완료보고를 받을 세션 ID. 생략 시 현재 세션.",
                },
            },
            "required": ["project", "jobs"],
        },
    },
    {
        "name": "pipeline_runner_status",
        "description": "Pipeline Runner 작업 상태 조회. 기본은 현재 채팅 세션 작업만 조회하며, scope='all'일 때만 전체 목록을 조회합니다. error_detail(에러분류: timeout/claude_code_crash/git_conflict/build_fail/disk_full/rate_limit/process_died 등) 포함. status: queued/running/awaiting_approval/done/error",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "작업 ID (없으면 전체 목록)"},
                "status": {"type": "string", "description": "필터: queued, running, awaiting_approval, done, error"},
                "scope": {"type": "string", "description": "조회 범위. 기본=current_session, 전체 조회 시 all"},
                "session_id": {"type": "string", "description": "특정 채팅 세션 UUID. 기본은 현재 세션"},
            },
        },
    },
    {
        "name": "pipeline_runner_approve",
        "description": "Pipeline Runner 작업 승인 또는 거부. awaiting_approval 상태에서만 가능. 화면 작업은 승인 시 증거가 아니라 검증 계획(지시서 E2E_VERIFY 또는 대시보드 경로)만 확인하며, 증거는 배포 후 워치독이 자동 e2e 검증한다. defer_screen_evidence/defer_reason 은 호환용 no-op.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "작업 ID"},
                "action": {"type": "string", "enum": ["approve", "reject"], "description": "승인/거부"},
                "feedback": {"type": "string", "description": "피드백 (거부 시 사유)"},
                "defer_screen_evidence": {"type": "boolean", "description": "호환용(no-op). 화면 증거는 승인 시 요구하지 않고 배포 후 자동 검증한다."},
                "defer_reason": {"type": "string", "description": "호환용(no-op)"},
            },
            "required": ["job_id", "action"],
        },
    },
    {
        "name": "pipeline_review_adjudicate",
        "description": "자동 재검수 상한에 도달한 review_hold 작업을 원 세션이 read-only로 판정합니다. 전달된 SHA와 diff hash가 모두 일치할 때만 결과를 저장하며 배포·push는 수행하지 않습니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string"},
                "expected_commit_sha": {"type": "string"},
                "expected_diff_sha256": {"type": "string"},
                "verdict": {"type": "string", "enum": ["APPROVE", "REJECT", "UNKNOWN"]},
                "findings": {"type": "string"},
            },
            "required": ["job_id", "expected_commit_sha", "expected_diff_sha256", "verdict", "findings"],
        },
    },
    # Pipeline Runner(구 Pipeline C) 도구 완전 제거 (2026-03-16) — pipeline_runner_submit으로 대체
    # execute_tool 디스패처에 핸들러는 남아있어 기존 호출 시 에러 안내 반환
    {
        "name": "search_chat_history",
        "description": "과거 대화 내용을 키워드(FTS+LIKE) 또는 시맨틱(임베딩 유사도)으로 검색.\n컴팩션으로 사라진 오래된 대화도 DB 원문에서 검색 가능.\n예: search_chat_history(query='토큰 갱신 오류', mode='semantic', limit=5)",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색 키워드 또는 자연어 질의 (한국어 가능)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["keyword", "semantic"],
                    "description": "검색 모드: keyword(FTS+LIKE), semantic(임베딩 유사도). 기본=keyword",
                },
                "session_id": {
                    "type": "string",
                    "description": "특정 세션 ID (생략 시 전체 세션 검색)",
                },
                "date_from": {
                    "type": "string",
                    "description": "시작 날짜 (YYYY-MM-DD, 선택)",
                },
                "date_to": {
                    "type": "string",
                    "description": "종료 날짜 (YYYY-MM-DD, 선택)",
                },
                "role": {
                    "type": "string",
                    "enum": ["user", "assistant", "all"],
                    "description": "발화자 필터 (기본=all)",
                },
                "limit": {
                    "type": "integer",
                    "description": "최대 결과 수 (1-30, 기본=10)",
                },
            },
            "required": ["query"],
        },
    },
    # ── F12: Timeline Memory ─────────────────────────────────────────────
    {
        "name": "query_timeline",
        "description": "프로젝트별 시간순 이력 조회 (memory_facts 기반). 이벤트/결정/변경 이력을 타임라인 형태로 표시.\n예: query_timeline(project='GO100', period='7d', category='decision')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (AADS, GO100, SF, NTV2 등)",
                },
                "period": {
                    "type": "string",
                    "description": "기간 (예: '7d', '30d', '2026-03-01~2026-03-13'). 기본=7d",
                },
                "category": {
                    "type": "string",
                    "description": "카테고리 필터 (decision, file_change, error_resolution 등, 선택)",
                },
                "limit": {
                    "type": "integer",
                    "description": "최대 결과 수 (기본 20, 최대 50)",
                },
            },
            "required": ["project"],
        },
    },
    # ── F5: Tool Result Recall ───────────────────────────────────────────
    {
        "name": "recall_tool_result",
        "description": "과거 도구 실행 결과를 검색하여 재실행 없이 즉시 참조. tool_results_archive에서 검색.\n예: recall_tool_result(tool_name='query_db', keyword='users', limit=3)",
        "input_schema": {
            "type": "object",
            "properties": {
                "tool_name": {
                    "type": "string",
                    "description": "도구 이름 (query_db, read_file 등, 선택)",
                },
                "keyword": {
                    "type": "string",
                    "description": "결과 내 검색 키워드 (선택)",
                },
                "limit": {
                    "type": "integer",
                    "description": "최대 결과 수 (기본 5)",
                },
            },
            "required": [],
        },
    },
    # ── C4: Decision Dependency Graph ────────────────────────────────────
    {
        "name": "query_decision_graph",
        "description": (
            "결정/사실의 의존관계 트리를 BFS 탐색. "
            "subject(부분 일치) 또는 fact_id(UUID)로 시작점을 지정하면 related_facts를 재귀적으로 추적하여 "
            "상위/하위 결정 체인을 보여줌. 결정 변경 시 영향 범위 파악에 활용.\n"
            "예: query_decision_graph(subject='auth middleware') → 해당 결정에 의존하는 모든 후속 결정 표시."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {
                    "type": "string",
                    "description": "검색할 사실의 subject (부분 일치). 예: 'auth middleware', '토큰 갱신'",
                },
                "fact_id": {
                    "type": "string",
                    "description": "시작 사실의 UUID (정확히 지정). subject 대신 사용 가능.",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "탐색 깊이 (1~3, 기본 3). 1=직접 관계만, 3=3단계까지 재귀.",
                },
            },
            "required": [],
        },
    },
    # ── 멀티에이전트 팀 오케스트레이션 ─────────────────────────────────
    {
        "name": "run_agent_team",
        "description": (
            "전문 에이전트 팀을 구성하여 단계별로 실행. "
            "단계(phase) 내 태스크는 병렬 실행, 단계 간은 순차 실행. "
            "에이전트 간 발견사항 자동 공유 + 결과 종합.\n"
            "역할: researcher(조사), developer(코드수정), qa(테스트), devops(배포), architect(설계).\n"
            "예: run_agent_team(name='GO100 수정', phases=[\n"
            "  {name:'조사', tasks:[{task:'에러로그확인', role:'researcher'}, {task:'코드분석', role:'researcher'}]},\n"
            "  {name:'수정', tasks:[{task:'버그수정', role:'developer'}]},\n"
            "  {name:'검증', tasks:[{task:'문법확인', role:'qa'}]}\n"
            "])"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "팀/작업 이름 (예: 'GO100 주문 버그 수정')",
                },
                "phases": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "단계 이름 (예: '조사', '수정', '검증')"},
                            "tasks": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "task": {"type": "string", "description": "작업 지시"},
                                        "role": {
                                            "type": "string",
                                            "enum": ["researcher", "developer", "qa", "devops", "architect", "general"],
                                            "description": "에이전트 역할",
                                        },
                                        "model": {
                                            "type": "string",
                                            "enum": ["sonnet", "opus", "haiku"],
                                            "description": "모델 (기본 sonnet)",
                                        },
                                    },
                                    "required": ["task", "role"],
                                },
                            },
                            "model": {"type": "string", "description": "단계 기본 모델"},
                        },
                        "required": ["name", "tasks"],
                    },
                    "description": "실행 단계 목록. 단계 내 태스크 병렬, 단계 간 순차.",
                },
                "max_concurrent": {
                    "type": "integer",
                    "description": "동시 실행 에이전트 수 (기본 5)",
                },
                "cost_limit_usd": {
                    "type": "number",
                    "description": "비용 한도 USD (기본 10.0)",
                },
            },
            "required": ["name", "phases"],
        },
    },
    # ── AI-to-AI: 다관점 토론 ────────────────────────────────────────────
    {
        "name": "run_debate",
        "description": (
            "전략적 의사결정이 필요한 질문에 대해 기술/비즈니스/리스크 3관점으로 병렬 분석 후 종합.\n"
            "CEO가 '토론해봐', '다관점 분석', '장단점 비교', '어떻게 해야 할까' 등을 요청할 때 사용.\n"
            "소요: 10~30초, 비용: ~$1~2/토론 (Sonnet x3~4)\n"
            "예: run_debate(question='GO100에 새 전략을 추가해야 할까?')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "토론할 질문 (전략, 의사결정, 설계 관련)",
                },
                "context": {
                    "type": "string",
                    "description": "추가 배경 정보 (선택)",
                },
                "perspectives": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "관점 이름 (예: '기술', '비즈니스')"},
                            "role": {"type": "string", "description": "에이전트 역할"},
                            "system": {"type": "string", "description": "관점별 시스템 프롬프트"},
                        },
                        "required": ["name", "system"],
                    },
                    "description": "커스텀 관점 목록 (선택, 기본: 기술/비즈니스/리스크 3관점)",
                },
            },
            "required": ["question"],
        },
    },
    # ── SSH 원격 쓰기 도구 (Yellow 등급) ─────────────────────────────────
    {
        "name": "write_remote_file",
        "description": (
            "원격 서버에 파일 쓰기 (SSH). 쓰기 전 자동 .bak_aads 백업 생성.\n"
            "보안: .env/.ssh/credentials 등 민감 파일 차단. 최대 1MB.\n"
            "예: write_remote_file(project='GO100', file_path='backend/config.py', content='...')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 파일 경로. 예: backend/app/main.py",
                },
                "content": {
                    "type": "string",
                    "description": "파일에 쓸 전체 내용 (최대 1MB)",
                },
                "backup": {
                    "type": "boolean",
                    "description": "쓰기 전 .bak_aads 백업 생성 여부 (기본 true)",
                },
                **_mockup_rules.BUNDLE_TOOL_PROPERTIES,
            },
            "required": ["project", "file_path", "content"],
        },
    },
    {
        "name": "patch_remote_file",
        "description": (
            "원격 서버 파일의 특정 부분만 교체 (diff 기반 패치). "
            "old_string이 파일 내 정확히 1회만 나타나야 성공. 자동 백업 생성.\n"
            "예: patch_remote_file(project='AADS', file_path='app/main.py', "
            "old_string='port=8000', new_string='port=8080')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 파일 경로",
                },
                "old_string": {
                    "type": "string",
                    "description": "교체할 원본 문자열 (정확히 1회만 매치되어야 함)",
                },
                "new_string": {
                    "type": "string",
                    "description": "새로 교체할 문자열 (old_string과 달라야 함)",
                },
                **_mockup_rules.BUNDLE_TOOL_PROPERTIES,
            },
            "required": ["project", "file_path", "old_string", "new_string"],
        },
    },
    {
        "name": "run_remote_command",
        "description": (
            "원격 서버에서 셸 명령 실행 (SSH). 출력 최대 50KB.\n"
            "화이트리스트는 CEO 지시로 전면 해제됨 — sudo, 파이프/체인(| ; && ||), "
            "bash -c, 리다이렉트 모두 허용.\n"
            "차단(3종 파괴 명령만): 'rm -rf /', 'mkfs /dev/sda|vda', fork bomb.\n"
            "AADS 전용 가드: supervisorctl로 aads-api 제어, aads-server 컨테이너 "
            "stop/kill/rm, nginx -s stop은 차단. docker compose down/--force-recreate/"
            "서비스명 없는 up도 차단이며 up·build·restart는 deploy.sh bluegreen으로 자동 전환됨.\n"
            "예: run_remote_command(project='GO100', command='git status --short')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "command": {
                    "type": "string",
                    "description": "실행할 셸 명령 (화이트리스트 기반, 위험 명령 차단)",
                },
            },
            "required": ["project", "command"],
        },
    },
    # ── Git 원격 도구 ────────────────────────────────────────────────────
    {
        "name": "git_remote_status",
        "description": "원격 서버의 git 작업 트리 상태 조회 (git status --short).\n예: git_remote_status(project='GO100')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
            },
            "required": ["project"],
        },
    },
    {
        "name": "git_remote_add",
        "description": "원격 서버에서 git add (스테이징).\n예: git_remote_add(project='GO100', files='backend/') 또는 files='.' (전체)",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "files": {
                    "type": "string",
                    "description": "스테이징할 파일/디렉터리 (기본 '.' = 전체)",
                },
            },
            "required": ["project"],
        },
    },
    {
        "name": "git_remote_commit",
        "description": "원격 서버에서 git commit. 메시지는 shlex 이스케이프 적용.\n예: git_remote_commit(project='GO100', message='fix: order executor null check')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "message": {
                    "type": "string",
                    "description": "커밋 메시지 (최대 200자)",
                },
            },
            "required": ["project", "message"],
        },
    },
    {
        "name": "git_remote_push",
        "description": "원격 서버에서 git push. force push 차단.\n예: git_remote_push(project='GO100') 또는 git_remote_push(project='GO100', branch='main')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "branch": {
                    "type": "string",
                    "description": "푸시할 브랜치 (선택, 생략 시 현재 브랜치)",
                },
            },
            "required": ["project"],
        },
    },
    {
        "name": "git_remote_create_branch",
        "description": "원격 서버에서 새 브랜치 생성 및 체크아웃.\n예: git_remote_create_branch(project='GO100', branch_name='feature/order-fix')",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["AADS", "GO100", "SF", "NTV2"],
                },
                "branch_name": {
                    "type": "string",
                    "description": "새 브랜치 이름 (영숫자, 점, 하이픈, 슬래시 허용)",
                },
            },
            "required": ["project", "branch_name"],
        },
    },
    # ── 프로젝트 DB 조회 도구 ────────────────────────────────────────────
    {
        "name": "query_project_database",
        "description": (
            "프로젝트별 원격 DB에 SELECT 쿼리 실행.\n"
            "- GO100: PostgreSQL (contabo14)\n"
            "- SF: MariaDB (cafe24_114, SSH 터널)\n"
            "- NTV2: MySQL 8.0 (cafe24_114, SSH 터널)\n"
            "- ACCT: PostgreSQL 16 (cafe24_114 회계 원장, 명시적 연결 설정, 읽기전용 롤)\n"
            "보안: SELECT/WITH/EXPLAIN만 허용. DML/DDL 차단. password/token 컬럼 자동 마스킹.\n"
            "ACCT RLS 테이블(tenant_company 등)은 acct_tenant_id 를 함께 넘겨야 조회됩니다.\n"
            "예: query_project_database(project='GO100', query='SELECT * FROM users LIMIT 5')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": ["GO100", "SF", "NTV2", "ACCT"],
                },
                "query": {
                    "type": "string",
                    "description": "SELECT SQL 쿼리",
                },
                "limit": {
                    "type": "integer",
                    "description": "최대 반환 행 수 (기본 100, 최대 1000)",
                },
                "db_name": {
                    "type": "string",
                    "description": "DB 이름 (미지정 시 프로젝트 메인 DB). NTV2의 autoda DB 접근 시 사용. GO100 보관 DB: project=GO100, db_name=go100_history.",
                },
                "acct_tenant_id": {
                    "type": "string",
                    "description": "ACCT 전용 RLS 스코프 숫자 ID. tenant_company 등 조회 시 사용. tenant_id는 AADS 전역 UUID와 충돌할 수 있어 acct_tenant_id를 우선 사용.",
                },
                "tenant_id": {
                    "type": "string",
                    "description": "(deprecated, 호환용 fallback) ACCT 전용 tenant 스코프 숫자 ID. 신규 호출은 acct_tenant_id 사용 권장.",
                },
            },
            "required": ["project", "query"],
        },
    },
    {
        "name": "query_acct_database",
        "description": (
            "ACCT DB를 acct_app 전용 커넥션으로 직접 SELECT 조회.\n"
            "tenant_company/company/source_file 등 FORCE ROW LEVEL SECURITY 테이블은 "
            "query_project_database 가 쓰는 acct_ro 풀로는 정책을 통과하지 못하므로 이 도구를 사용한다.\n"
            "보안: SELECT/WITH/EXPLAIN만 허용, DML/DDL 차단, password/token 컬럼 자동 마스킹, 읽기전용 트랜잭션.\n"
            "예: query_acct_database(sql='SELECT * FROM tenant_company LIMIT 5', acct_tenant_id='3')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "SELECT/WITH/EXPLAIN SQL 쿼리",
                },
                "acct_tenant_id": {
                    "type": "string",
                    "description": "숫자 tenant id. 주어지면 SET LOCAL app.current_tenant_id 로 RLS 스코프 적용 (FORCE RLS 테이블 조회 시 필수)",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "list_project_databases",
        "description": "설정된 프로젝트 DB 목록 및 연결 상태 조회. 각 프로젝트의 호스트/포트/DB종류/연결 성공 여부 반환.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    # ── 데이터 내보내기 도구 ──────────────────────────────────────────────
    {
        "name": "export_data",
        "description": (
            "데이터를 CSV/Excel/PDF로 내보내기. 파일은 /exports/에서 다운로드 가능.\n"
            "예: export_data(data=[{'이름':'삼성','가격':70000}], fmt='xlsx', title='종목 리스트')\n"
            "반환: {url: 'https://aads.newtalk.kr/exports/filename.xlsx', rows: N}"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "data": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "내보낼 데이터 (dict 리스트). 예: [{'col1': 'val1', 'col2': 'val2'}, ...]",
                },
                "fmt": {
                    "type": "string",
                    "enum": ["csv", "xlsx", "pdf"],
                    "description": "출력 포맷 (기본 xlsx)",
                },
                "filename": {
                    "type": "string",
                    "description": "파일명 (선택, 자동 생성)",
                },
                "title": {
                    "type": "string",
                    "description": "문서 제목 (선택)",
                },
            },
            "required": ["data"],
        },
    },
    # ── 스케줄러 도구 ────────────────────────────────────────────────────
    {
        "name": "schedule_task",
        "description": (
            "예약 작업 등록 (cron/interval/once). 결과는 텔레그램으로 알림.\n"
            "action_type: remote_command(명령실행), health_check(헬스체크), "
            "db_query(DB조회), url_check(URL 확인).\n"
            "cron의 hour·minute·day_of_week는 모두 KST(Asia/Seoul) 기준. "
            "범위·목록 예: hour='9-15', day_of_week='mon-fri'. "
            "등록 결과의 다음 실행 3회(next_runs)를 KST 요일로 확인.\n"
            "예(매일 9:30 KST): schedule_task(name='daily_check', schedule_type='cron', "
            "action_type='health_check', action_config={}, schedule_config={'hour':9,'minute':30})"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "작업 이름 (고유 ID로 사용)",
                },
                "schedule_type": {
                    "type": "string",
                    "enum": ["cron", "interval", "once"],
                    "description": "스케줄 유형. cron=크론, interval=주기, once=1회",
                },
                "action_type": {
                    "type": "string",
                    "enum": ["remote_command", "health_check", "db_query", "url_check"],
                    "description": "실행할 액션 유형",
                },
                "action_config": {
                    "type": "object",
                    "description": (
                        "액션별 설정. remote_command: {project, command}. "
                        "db_query: {project, query}. url_check: {url}. "
                        "health_check: {} (빈 객체)"
                    ),
                },
                "schedule_config": {
                    "type": "object",
                    "description": (
                        "스케줄 설정. cron: {hour, minute, day_of_week(선택)}. "
                        "hour·minute·day_of_week는 모두 KST(Asia/Seoul) 기준. "
                        "범위·목록 예: hour='9-15', day_of_week='mon-fri'. "
                        "등록 결과의 다음 실행 3회(next_runs)를 KST 요일로 확인. "
                        "interval: {minutes} 또는 {hours}. "
                        "once: {delay_minutes} (N분 후 1회)"
                    ),
                },
                "report_to_session": {
                    "type": "boolean",
                    "description": "실행 결과를 현재 채팅 세션에 자동 보고할지 여부. 기본 true.",
                },
                "report_session_id": {
                    "type": "string",
                    "description": "자동 보고 대상 세션 ID. 생략하면 현재 채팅 세션에 묶습니다.",
                },
                "trigger_session_reaction": {
                    "type": "boolean",
                    "description": "자동 보고 후 해당 채팅 세션의 AI 후속 반응을 트리거할지 여부. 기본 true.",
                },
                "report_when": {
                    "type": "string",
                    "description": (
                        "조건부 보고 정규식(200자 이하, regex.MULTILINE). 비우면 항상 보고. 지정하면 remote_command 는 명령의 stdout 에만(명령 에코·헤더 제외), 그 외 액션은 결과 전체에 "
                        "매치될 때만 세션·텔레그램 보고. 실패/exit≠0/도구 오류/정규식 판정 오류·시간 초과는 항상 보고(fail-open). "
                        "예: (?m)^(ALERT|STOP_REQUIRED|EMERGENCY|CRITICAL)\\b."
                    ),
                },
            },
            "required": ["name", "schedule_type", "action_type", "action_config"],
        },
    },
    {
        "name": "unschedule_task",
        "description": "등록된 예약 작업 삭제.\n예: unschedule_task(name='daily_check')",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "삭제할 예약 작업 이름",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "list_scheduled_tasks",
        "description": "등록된 예약 작업 목록 조회. 시스템 작업과 사용자 작업 구분하여 반환. next_run(다음 실행 시각) 포함.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    # ── 스크린샷 캡처 도구 ───────────────────────────────────────────────
    {
        "name": "capture_screenshot",
        "description": (
            "URL 스크린샷을 캡처하여 이미지 URL 반환. 일반 사이트 화면 캡처의 1순위 도구입니다.\n"
            "browser_screenshot과 달리 독립 캡처→이미지 파일 저장→URL 반환. "
            "PC Agent는 Windows/로컬 브라우저 세션이 명시적으로 필요한 경우에만 사용합니다.\n"
            "예: capture_screenshot(url='https://aads.newtalk.kr/')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "캡처할 URL (허용 도메인: *.newtalk.kr, github.com, localhost)",
                },
                "full_page": {
                    "type": "boolean",
                    "description": "전체 페이지 캡처 여부 (기본 false = 뷰포트만)",
                },
                **browser_session_props(),
                "close_on_complete": {
                    "type": "boolean",
                    "description": "독립 캡처 완료 후 비보호 PC Agent 업무 세션 탭을 회수할지 여부. 기본 true",
                    "default": True,
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "e2e_verify",
        "description": (
            "Pipeline Runner 화면 작업의 통합 E2E 검증. URL 사전 확인, Vault 로그인, "
            "DOM selector assertion, 기존 Playwright 캡처와 R-E2E 폴백을 순서대로 실행하고 evidence JSON을 저장합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "evidence를 연결할 Pipeline Runner job id"},
                "project": {"type": "string", "description": "자격증명 매칭용 프로젝트명"},
                "url": {"type": "string", "description": "검증할 화면 URL"},
                "selectors": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "반드시 존재해야 하는 CSS selector 목록",
                },
                "browser_session_id": {"type": "string"},
                "browser_work_key": {"type": "string"},
                "full_page": {"type": "boolean", "default": False},
            },
            "required": ["job_id", "project", "url", "selectors"],
        },
    },
    # ── 작업 모니터 도구 ─────────────────────────────────────────────────
    {
        "name": "check_task_status",
        "description": (
            "Pipeline B/C 활성 작업 현황 조회. 기본은 현재 채팅 세션 작업만 조회하며, scope='all'일 때만 전체 활성 작업을 조회합니다. "
            "진행 중인 작업의 phase, 경과시간, stall 감지 정보 반환.\n"
            "예: check_task_status() → 현재 세션 활성 작업 목록"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "조회 범위. 기본=current_session, 전체 조회 시 all",
                },
                "session_id": {
                    "type": "string",
                    "description": "특정 채팅 세션 UUID. 기본은 현재 세션",
                },
            },
            "required": [],
        },
    },
    {
        "name": "read_task_logs",
        "description": (
            "특정 작업의 실행 로그 조회. 최근 N건 또는 특정 시점 이후 로그.\n"
            "예: read_task_logs(task_id='pc-1741654800-abc123', last_n=20)"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "작업 ID (Pipeline B: directive ID, Pipeline Runner: runner-* ID)",
                },
                "last_n": {
                    "type": "integer",
                    "description": "최근 N건 조회 (기본 50, 최대 200)",
                },
                "log_type": {
                    "type": "string",
                    "enum": ["info", "command", "output", "error", "phase_change"],
                    "description": "로그 유형 필터 (선택)",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "terminate_task",
        "description": (
            "활성 작업 강제 종료. Pipeline Runner는 원격 Claude 프로세스도 정리.\n"
            "예: terminate_task(task_id='runner-abc12345')"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "종료할 작업 ID",
                },
            },
            "required": ["task_id"],
        },
    },
    # ── E2E Credential Vault 도구 ──────────────────────────────────────────
    {
        "name": "credential_list",
        "description": "E2E Credential Vault 자격증명 목록 조회. project/service 필터 지원. 비밀번호는 항상 마스킹.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트 필터 (선택, 예: AADS, GO100, SF, NTV2)",
                },
                "service": {
                    "type": "string",
                    "description": "서비스명 필터 (선택, 예: aads-dashboard)",
                },
            },
            "required": [],
        },
    },
    {
        "name": "credential_register",
        "description": "새 자격증명 등록 (Fernet 암호화 저장). 동일 service+project+label이면 UPSERT.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "서비스명 (예: aads-dashboard, newtalk-admin)"},
                "username": {"type": "string", "description": "로그인 아이디/이메일"},
                "password": {"type": "string", "description": "비밀번호"},
                "project": {"type": "string", "description": "프로젝트명 (선택)"},
                "label": {"type": "string", "description": "라벨 (기본: 기본)"},
                "login_url": {"type": "string", "description": "로그인 페이지 URL (선택)"},
                "login_steps": {
                    "type": "array",
                    "description": "자동 로그인 스텝 (선택). [{action, selector, value, url, ms, pattern}]",
                    "items": {"type": "object"},
                },
            },
            "required": ["service", "username", "password"],
        },
    },
    {
        "name": "vault_request_credential_input",
        "description": (
            "Vault 에 계정이 없는 사이트의 로그인 정보를 대표님이 채팅 보안 입력 카드에 직접 입력하도록 요청. "
            "비밀번호를 대화로 묻지 말고 이 도구를 쓴다. 입력 완료 알림 후 같은 selector 에 "
            "{{vault:username}}/{{vault:password}} 로 browser_fill 한다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "로그인할 사이트 URL (origin 기준)"},
                "reason": {"type": "string", "description": "요청 사유 (선택, 200자 이내, 비밀값 금지)"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "credential_delete",
        "description": "자격증명 소프트 삭제 (is_active=false).",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string", "description": "삭제할 자격증명 UUID"},
            },
            "required": ["credential_id"],
        },
    },
    {
        "name": "credential_test_login",
        "description": "저장된 자격증명으로 Browser Bridge/Playwright 로그인 테스트. 실패 시 HTTP 폴백 결과를 반환.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string", "description": "테스트할 자격증명 UUID"},
                "browser_session_id": {"type": "string", "description": "사용할 Browser Bridge session id (선택)"},
                "browser_work_key": {"type": "string", "description": "업무 키 기반 전용 브라우저 세션 (선택)"},
            },
            "required": ["credential_id"],
        },
    },
    # ── Google Sheets 도구 ─────────────────────────────────────────────────
    {
        "name": "google_sheets_register",
        "description": "Google Sheets 서비스계정 JSON을 Vault에 암호화 등록합니다. 등록 후 반환된 credential_id로 시트를 읽고 씁니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service_account_json": {
                    "type": "object",
                    "description": "Google Cloud 서비스계정 JSON. private_key 포함 민감값이므로 응답에 노출하지 않습니다.",
                },
                "project": {"type": "string", "description": "AADS 프로젝트 범위 (기본 AADS)"},
                "label": {"type": "string", "description": "Vault 라벨 (기본 default)"},
                "scopes": {"type": "array", "items": {"type": "string"}, "description": "선택 OAuth scope 목록"},
            },
            "required": ["service_account_json"],
        },
    },
    {
        "name": "google_sheets_read",
        "description": "Google Sheets 범위를 읽습니다. spreadsheet_id는 URL 또는 raw id 모두 허용합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string", "description": "Vault credential UUID"},
                "spreadsheet_id": {"type": "string", "description": "Spreadsheet URL 또는 ID"},
                "range_name": {"type": "string", "description": "A1 range 예: Sheet1!A1:C10"},
                "major_dimension": {"type": "string", "enum": ["ROWS", "COLUMNS"], "default": "ROWS"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name"],
        },
    },
    {
        "name": "google_sheets_update",
        "description": "Google Sheets 지정 범위를 values로 덮어씁니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "spreadsheet_id": {"type": "string"},
                "range_name": {"type": "string"},
                "values": {"type": "array", "items": {"type": "array", "items": {}}},
                "value_input_option": {"type": "string", "enum": ["RAW", "USER_ENTERED"], "default": "USER_ENTERED"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name", "values"],
        },
    },
    {
        "name": "google_sheets_append",
        "description": "Google Sheets 지정 범위 아래에 행을 추가합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "spreadsheet_id": {"type": "string"},
                "range_name": {"type": "string"},
                "values": {"type": "array", "items": {"type": "array", "items": {}}},
                "value_input_option": {"type": "string", "enum": ["RAW", "USER_ENTERED"], "default": "USER_ENTERED"},
                "insert_data_option": {"type": "string", "enum": ["INSERT_ROWS", "OVERWRITE"], "default": "INSERT_ROWS"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name", "values"],
        },
    },
    {
        "name": "google_sheets_write_records",
        "description": "dict 배열을 헤더 포함 표 형태로 Google Sheets에 씁니다. mode=update 또는 append.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "spreadsheet_id": {"type": "string"},
                "range_name": {"type": "string"},
                "records": {"type": "array", "items": {"type": "object"}},
                "headers": {"type": "array", "items": {"type": "string"}},
                "include_header": {"type": "boolean", "default": True},
                "mode": {"type": "string", "enum": ["update", "append"], "default": "update"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name", "records"],
        },
    },
    {
        "name": "google_sheets_clear",
        "description": "Google Sheets 지정 범위를 비웁니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "spreadsheet_id": {"type": "string"},
                "range_name": {"type": "string"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name"],
        },
    },
    {
        "name": "google_sheets_create",
        "description": "서비스계정 소유의 새 Google Spreadsheet를 생성합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "title": {"type": "string"},
                "sheet_titles": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["credential_id", "title"],
        },
    },
]

# ─── SSH 원격 접근 상수 (중앙 설정에서 import, AADS-165) ──────────────────────
from app.core.project_config import PROJECT_MAP as _PROJECT_MAP_FULL, REMOTE_PROJECTS, get_workdir
_PROJECT_SERVER_MAP: Dict[str, Dict[str, str]] = {
    k: v for k, v in _PROJECT_MAP_FULL.items() if k in REMOTE_PROJECTS
}

# SSH 보안 규칙 (하드코딩, LLM 우회 불가)
# 화이트리스트: 영숫자, 유니코드(한글 등), 점, 하이픈(표준+비표준), 밑줄, 슬래시, 공백 허용
# 위험 문자(; | & ` $ ( ) > < \n \r 등) 차단 — shlex.quote()로도 방어
_SSH_PATH_WHITELIST = re.compile(r'^[\w._/\- \u2010-\u2015\u00a0]+$', re.UNICODE)
_SSH_KEYWORD_WHITELIST = re.compile(r'^[\w._\- \u2010-\u2015]+$', re.UNICODE)
_SSH_SENSITIVE_PATTERNS = re.compile(
    r'(\.env($|/)|\.ssh/|id_rsa|\.git/config'
    r'|\bsecrets\b|\bpassword\b|\btoken\b'
    r'|\.npmrc|\.pypirc|\.netrc|\bcredentials\b|private_key|kubeconfig'
    r'|\.aws/|\.kube/|\.docker/|\.pem$|\.key$|authorized_keys|known_hosts)',
    re.IGNORECASE,
)
_SSH_TIMEOUT = 120  # 초 — docker build 등 장시간 명령 대응 (기존 10초→120초)
_SSH_WRITE_TIMEOUT = 15  # 쓰기 작업은 조금 더 여유
_SSH_CMD_TIMEOUT = 50  # 원격 명령 실행 타임아웃 (MCP bridge 55s 이내 응답 보장)
# 원격 측 강제 상한 (초). 툴이 _SSH_CMD_TIMEOUT 에 포기해도 ssh 채널만 닫힐 뿐
# 원격 명령은 고아로 남아 무한 실행된다(2026-09-22 cafe24_114 grep 20시간 잔존,
# sdb %util 99.87%). -tt 없이는 SIGHUP 도 전달되지 않으므로 원격에서 직접
# timeout 으로 끊는다. deploy 류 정상 장기작업은 살아남도록 상한을 넉넉히 둔다.
_SSH_REMOTE_MAX_SECONDS = 900
_SSH_MAX_RESULT_BYTES = 1024 * 1024  # 1MB (제한 없음 — Claude Code 동일)
_SSH_MAX_WRITE_BYTES = 1024 * 1024  # 1MB 쓰기 제한
_SSH_MAX_FILES = 100
_SSH_MAX_DEPTH = 5

# run_remote_command 허용 명령 화이트리스트 (보안 하드코딩, LLM 우회 불가)
_REMOTE_CMD_WHITELIST: List[str] = [
    "systemctl restart",
    "systemctl start",
    "systemctl stop",
    "systemctl status",
    "docker restart",
    "docker start",
    "docker stop",
    "docker ps",
    "docker logs",
    "pip install",
    "pip list",
    "python -m py_compile",
    "python3 -m py_compile",
    "python -m py_compile",
    "python3",
    "python",
    "sed",
    "awk",
    "npm",
    "node",
    "pytest",
    "cat /proc/meminfo",
    "cat /proc/cpuinfo",
    "df -h",
    "free",
    "ps aux",
    "tail -n",
    "head -n",
    "wc -l",
    "grep",
    "find",
    "ls",
    "pwd",
    "whoami",
    "date",
    "uptime",
    "crontab -l",
    # Docker 확장 (AADS-190)
    "docker compose pull",
    # deploy.sh 안전 배포 게이트웨이
    "/root/aads/aads-server/deploy.sh",
    "docker exec",
    "docker images",
    "docker stats",
    "docker inspect",
    "docker network ls",
    "docker volume ls",
    # Nginx (AADS-190)
    "nginx -t",
    "nginx -s reload",
    "nginx -s stop",
    "cat /etc/nginx",
    # Supervisord (AADS-190) — status만 허용, restart/start/stop은 deploy.sh 경유 필수
    "supervisorctl status",
    # "supervisorctl restart" 제거 — SSE 끊김 유발. deploy.sh 또는 reload-api.sh 사용
    # "supervisorctl start" 제거
    # "supervisorctl stop" 제거
    # 추가 시스템 도구
    "journalctl",
    "netstat -tlnp",
    "ss -tlnp",
    "curl -s",
    "wget -q",
    "top -bn1",
    "du -sh",
    # "env" 제거됨 (시크릿 노출 위험)
    "cat /etc/os-release",
    # Git 명령 (AADS-190)
    "git status",
    "git log",
    "git diff",
    "git add",
    "git commit",
    "git push",
    "git pull",
    "git checkout",
    "git branch",
    "git stash",
    "git show",
    "git remote",
    # 프로세스 관리 (Chromium 등 좀비 프로세스 정리용)
    "kill",
    "pkill",
    "killall",
    "top",
    "htop",
    # Swap 관리 (CEO 요청: 메모리 확장용)
    "swapon",
    "swapoff",
    "fallocate",
    "mkswap",
]

# run_remote_command 차단 패턴 (최소 안전장치만 유지 — CEO 지시로 전면 해제)
_REMOTE_CMD_BLOCKED = re.compile(
    r"(rm\s+-rf\s+/\s*$|mkfs\s+/dev/[sv]da|:(){:|fork\s*bomb)",
    re.IGNORECASE,
)

# The application must not control its own API/Supervisor lifecycle. Recovery
# and slot changes are owned by the audited host watchdog and deploy.sh.
_AADS_SELF_CONTROL_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\bsupervisorctl\b[^\n;|&]{0,240}\bshutdown\b", re.IGNORECASE),
        "Supervisor shutdown",
    ),
    (
        re.compile(
            r"\bsupervisorctl\b[^\n;|&]{0,240}\b(start|stop|restart|signal)\b"
            r"[^\n;|&]{0,160}\b(aads-api|all)\b",
            re.IGNORECASE,
        ),
        "aads-api Supervisor lifecycle control",
    ),
    (
        re.compile(
            r"\bdocker\s+(?:container\s+)?(?:stop|kill|rm)\b[^\n;|&]{0,200}"
            r"\baads-server(?:-green)?\b",
            re.IGNORECASE,
        ),
        "AADS API container stop/kill/remove",
    ),
    (
        re.compile(
            r"\bdocker\s+exec\b[^\n;|&]{0,200}\baads-server(?:-green)?\b"
            r"[^\n;|&]{0,200}\b(?:pkill|killall)\b",
            re.IGNORECASE,
        ),
        "AADS API child process kill through docker exec",
    ),
    (
        re.compile(r"\bnginx\s+-s\s+(?:stop|quit)\b", re.IGNORECASE),
        "nginx stop/quit",
    ),
    (
        re.compile(r"\bsystemctl\s+(?:stop|restart)\s+nginx\b", re.IGNORECASE),
        "nginx service stop/restart",
    ),
)

_AADS_CONTROL_SURFACE = re.compile(
    r"\b(supervisorctl|docker\s+(?:exec|start|stop|restart|kill|rm)|"
    r"nginx\s+-s|systemctl\s+(?:start|stop|restart|reload))\b",
    re.IGNORECASE,
)


def _aads_self_control_block_reason(command: str) -> str:
    for pattern, reason in _AADS_SELF_CONTROL_PATTERNS:
        if pattern.search(command or ""):
            return reason
    return ""

_COMPOSE_OPTIONS_WITH_VALUE = frozenset({
    "-f",
    "--file",
    "-p",
    "--project-name",
    "--profile",
    "--project-directory",
    "--env-file",
    "--parallel",
    "--ansi",
    "--progress",
})
_COMPOSE_UP_OPTIONS_WITH_VALUE = frozenset({
    "--scale",
    "--timeout",
    "--exit-code-from",
    "--abort-on-container-exit",
    "--abort-on-container-failure",
    "--attach",
    "--attach-dependencies",
    "--menu",
})
_COMPOSE_SERVICELESS_UP_FLAGS = frozenset({
    "-d",
    "--detach",
    "--build",
    "--no-build",
    "--no-deps",
    "--pull",
    "--force-recreate",
    "--no-recreate",
    "--remove-orphans",
    "--renew-anon-volumes",
    "-V",
    "--wait",
    "--quiet-pull",
    "--always-recreate-deps",
})


def _docker_compose_arg_start(tokens: List[str]) -> int:
    """Return the index after `docker compose`/`docker-compose`, or 0 if not compose."""
    if len(tokens) >= 2 and tokens[0] == "docker" and tokens[1] == "compose":
        return 2
    if tokens and tokens[0] == "docker-compose":
        return 1
    return 0


def _compose_subcommand_index(tokens: List[str], arg_start: int) -> int:
    """Find docker compose subcommand after global options such as `-f file`."""
    i = arg_start
    while i < len(tokens):
        token = tokens[i]
        if token in _COMPOSE_OPTIONS_WITH_VALUE:
            i += 2
            continue
        if any(token.startswith(f"{opt}=") for opt in _COMPOSE_OPTIONS_WITH_VALUE if opt.startswith("--")):
            i += 1
            continue
        if token.startswith("-"):
            i += 1
            continue
        return i
    return -1


def _compose_up_service_targets(tokens: List[str], subcommand_index: int) -> List[str]:
    """Return service-like args after `up`, ignoring common `up` options."""
    services: List[str] = []
    i = subcommand_index + 1
    while i < len(tokens):
        token = tokens[i]
        if token in _COMPOSE_UP_OPTIONS_WITH_VALUE:
            i += 2
            continue
        if any(token.startswith(f"{opt}=") for opt in _COMPOSE_UP_OPTIONS_WITH_VALUE if opt.startswith("--")):
            i += 1
            continue
        if token in _COMPOSE_SERVICELESS_UP_FLAGS or token.startswith("-"):
            i += 1
            continue
        services.append(token)
        i += 1
    return services


def _aads_compose_guard_command(tokens: List[str], arg_start: int) -> str:
    """Route direct docker compose calls through the host guard script."""
    guarded = ["/root/aads/aads-server/scripts/docker-compose-guard.sh", *tokens[arg_start:]]
    return shlex.join(guarded)

# ─── 보안 상수 ─────────────────────────────────────────────────────────────────
# CEO 지시: 경로 제한 해제 — 민감 파일만 블랙리스트
_FILE_BLACKLIST = ["/root/.ssh", "/root/.env", "/etc/shadow", "/etc/gshadow"]
# SQL 차단 — CEO 지시로 SELECT 외 쓰기도 허용 (DROP/TRUNCATE만 유지)
_SQL_BLOCKED = re.compile(
    r"\b(DROP\s+(TABLE|DATABASE)|TRUNCATE)\b",
    re.IGNORECASE,
)
_MAX_LOG_BYTES = 50 * 1024   # 50 KB (CEO 지시: 제한 완화)
_MAX_URL_BYTES = 100 * 1024  # 100 KB (CEO 지시: 제한 완화)
_MAX_DB_ROWS = 500           # CEO 지시: 50→500 확대

# ─── Browser 보안 상수 (AADS-159→블랙리스트 전환, CEO 지시, LLM 우회 불가) ───
import ipaddress as _ipaddress

_BROWSER_BLOCKED_HOSTS = frozenset([
    "metadata.google.internal", "metadata.google.internal.",
    "169.254.169.254",
])
_BROWSER_BLOCKED_PORTS = frozenset([5432, 6379, 3306, 27017, 9200, 2379, 8500])
_BROWSER_SAFE_HOSTS = frozenset(["localhost", "127.0.0.1", "::1"])
_BROWSER_PRIVATE_NETWORKS = [
    _ipaddress.ip_network("10.0.0.0/8"),
    _ipaddress.ip_network("172.16.0.0/12"),
    _ipaddress.ip_network("192.168.0.0/16"),
    _ipaddress.ip_network("169.254.0.0/16"),
    _ipaddress.ip_network("fc00::/7"),
]
_BROWSER_TIMEOUT_MS = 60_000   # 60초 세션 타임아웃
_BROWSER_MAX_TABS = 3          # 최대 3탭

# Playwright 싱글턴 (FastAPI event loop 내 유지)
_pw_handle = None
_pw_browser = None
_pw_context = None
_pw_init_lock: Optional[asyncio.Lock] = None


# ─── 도구 실행 함수들 ──────────────────────────────────────────────────────────

async def tool_read_file(path: str) -> str:
    """로컬 파일 읽기 (블랙리스트 기반 — CEO 지시로 경로 제한 해제)."""
    try:
        resolved = str(Path(path).resolve())
    except Exception as e:
        return f"[ERROR] 경로 처리 실패: {e}"

    for blocked in _FILE_BLACKLIST:
        if resolved.startswith(blocked):
            return f"[ERROR] 접근 거부: {blocked} 경로는 보안상 차단되어 있습니다."

    try:
        p = Path(resolved)
        if not p.exists():
            return f"[ERROR] 파일 없음: {resolved}"
        if not p.is_file():
            return f"[ERROR] 파일이 아닙니다: {resolved}"
        content = p.read_text(encoding="utf-8", errors="replace")
        if len(content) > 50_000:
            content = content[:50_000] + "\n...(50KB 초과, 잘림)"
        return content
    except Exception as e:
        return f"[ERROR] 파일 읽기 실패: {e}"


async def tool_read_github(
    path: str, repo: str = "aads-docs", branch: str = "main"
) -> str:
    """GitHub raw 파일 읽기 (moongoby-GO100 레포)."""
    raw_url = f"https://raw.githubusercontent.com/moongoby-GO100/{repo}/{branch}/{path}"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(raw_url)
            if r.status_code == 404:
                return f"[ERROR] GitHub 파일 없음: {raw_url}"
            r.raise_for_status()
            content = r.text
            if len(content) > 50_000:
                content = content[:50_000] + "\n...(50KB 초과, 잘림)"
            return content
    except Exception as e:
        return f"[ERROR] GitHub 읽기 실패: {e}"


async def tool_search_logs(source: str, keyword: Optional[str] = None) -> str:
    """Docker logs 또는 journalctl 검색 (최근 200줄, 최대 50KB). CEO 지시로 컨테이너 제한 해제."""
    try:
        if source.lower() == "journalctl":
            cmd = ["journalctl", "--no-pager", "-n", "200"]
        else:
            # 컨테이너 이름 형식 검증만 (인젝션 방지, 화이트리스트 제거)
            if not re.match(r'^[a-zA-Z0-9._-]+$', source):
                return f"[ERROR] 잘못된 컨테이너 이름 형식: {source}"
            cmd = ["docker", "logs", "--tail", "200", source]

        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        output = result.stdout + result.stderr

        if keyword:
            lines = [l for l in output.splitlines() if keyword.lower() in l.lower()]
            output = "\n".join(lines[-100:])

        # 크기 제한
        encoded = output.encode("utf-8", errors="replace")
        if len(encoded) > _MAX_LOG_BYTES:
            output = encoded[-_MAX_LOG_BYTES:].decode("utf-8", errors="replace").lstrip()
            output = "[...앞부분 잘림...]\n" + output

        return output if output.strip() else f"[로그 없음: {source}]"
    except subprocess.TimeoutExpired:
        return f"[ERROR] 로그 조회 타임아웃: {source}"
    except Exception as e:
        return f"[ERROR] 로그 조회 실패: {e}"


async def tool_query_db(sql: str, dsn: str) -> str:
    """PostgreSQL SELECT 쿼리 실행 (SELECT 전용, 최대 50행)."""
    sql_stripped = sql.strip()
    if not sql_stripped.upper().startswith("SELECT"):
        return "[ERROR] SELECT 쿼리만 허용됩니다."
    if _SQL_BLOCKED.search(sql_stripped):
        return "[ERROR] 허용되지 않는 SQL 명령어가 포함되어 있습니다."

    try:
        connect_timeout = float(os.getenv("AADS_LEGACY_QUERY_DB_CONNECT_TIMEOUT_SECONDS", "4"))
        statement_timeout = float(os.getenv("AADS_LEGACY_QUERY_DB_STATEMENT_TIMEOUT_SECONDS", "22"))
        conn = await asyncpg.connect(
            dsn=dsn,
            timeout=connect_timeout,
            command_timeout=statement_timeout,
        )
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL default_transaction_read_only = on")
                await conn.execute("SELECT set_config('statement_timeout', $1, true)", str(int(statement_timeout * 1000)))
                rows = await conn.fetch(sql_stripped, timeout=statement_timeout)
            if not rows:
                return "(결과 없음)"
            rows = list(rows[:_MAX_DB_ROWS])
            cols = list(rows[0].keys())
            lines = [" | ".join(cols)]
            lines.append("-" * max(len(lines[0]), 10))
            for r in rows:
                lines.append(" | ".join(str(v) if v is not None else "NULL" for v in r.values()))
            suffix = f"\n(최대 {_MAX_DB_ROWS}행 제한)" if len(rows) == _MAX_DB_ROWS else ""
            return "\n".join(lines) + suffix
        finally:
            await conn.close()
    except asyncio.TimeoutError:
        return "[ERROR] DB 쿼리 시간 초과: MCP 30초 제한 전에 중단했습니다. 기간/조건을 줄여 다시 조회하십시오."
    except Exception as e:
        return f"[ERROR] DB 쿼리 실패: {e}"


_SSRF_BLOCKED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fd00::/8"),
]
_SSRF_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "169.254.169.254"}


def _is_ssrf_target(url: str) -> Optional[str]:
    """Return error string if URL resolves to a private/blocked address, else None."""
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return "[ERROR] SSRF 차단: 호스트명을 파싱할 수 없습니다."
        if hostname.lower() in _SSRF_BLOCKED_HOSTS:
            return f"[ERROR] SSRF 차단: 차단된 호스트 ({hostname})"
        # Resolve hostname and check all IPs
        try:
            addrinfos = socket.getaddrinfo(hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            return f"[ERROR] SSRF 차단: DNS 확인 실패 ({hostname})"
        for family, _, _, _, sockaddr in addrinfos:
            ip = ipaddress.ip_address(sockaddr[0])
            for net in _SSRF_BLOCKED_NETWORKS:
                if ip in net:
                    return f"[ERROR] SSRF 차단: 내부 네트워크 접근 불가 ({ip})"
    except Exception as e:
        return f"[ERROR] SSRF 검증 실패: {e}"
    return None


async def tool_fetch_url(url: str) -> str:
    """외부 URL GET (최대 20KB)."""
    # SSRF protection: block private IPs and internal hosts
    ssrf_err = _is_ssrf_target(url)
    if ssrf_err:
        return ssrf_err
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(url)
            r.raise_for_status()
            content = r.text
            encoded = content.encode("utf-8", errors="replace")
            if len(encoded) > _MAX_URL_BYTES:
                content = encoded[:_MAX_URL_BYTES].decode("utf-8", errors="replace")
                content += "\n...(100KB 초과, 잘림)"
            return content
    except Exception as e:
        return f"[ERROR] URL 조회 실패: {e}"


# ─── SSH 원격 접근 도구 함수 (AADS-165) ──────────────────────────────────────────

_SSH_BLOCKED_SYSTEM_DIRS = ("/etc/", "/proc/", "/sys/", "/dev/", "/boot/", "/sbin/", "/lib/", "/lib64/")

def _validate_ssh_path(raw_path: str, workdir: str, extra_workdirs: Optional[List[str]] = None) -> Optional[str]:
    """SSH 경로 보안 검증. 위반 시 에러 문자열, 통과 시 None."""
    if not _SSH_PATH_WHITELIST.match(raw_path):
        return "[ERROR] 접근 거부: 경로에 허용되지 않는 문자가 포함되어 있습니다."
    if _SSH_SENSITIVE_PATTERNS.search(raw_path):
        return "[ERROR] 접근 거부: 민감한 파일 패턴이 감지되었습니다."
    # WORKDIR 탈출 방지: .. resolve (메인 + 추가 workdir 모두 허용)
    from posixpath import normpath, join as pjoin
    allowed_dirs = [workdir] + (extra_workdirs or [])
    resolved = normpath(pjoin(workdir, raw_path))
    if not any(resolved.startswith(d) for d in allowed_dirs):
        return f"[ERROR] 접근 거부: 허용 경로({', '.join(allowed_dirs)}) 바깥 접근 불가."
    # workdir="/"인 경우 시스템 디렉토리 접근 차단 (SF/NTV2 보안 강화)
    if workdir == "/":
        if any(resolved.startswith(sd) for sd in _SSH_BLOCKED_SYSTEM_DIRS):
            return f"[ERROR] 접근 거부: 시스템 디렉토리({resolved}) 접근 불가."
    return None


async def tool_list_remote_dir(
    project: str, path: str = "", keyword: str = "", max_depth: int = 3
) -> str:
    """원격 서버 디렉터리 탐색 (읽기 전용, find)."""
    project = project.upper()

    # AADS 프로젝트: 로컬 직접 탐색 (SSH 불필요)
    if project == "AADS":
        from app.core.project_config import PROJECT_MAP
        # 컨테이너 내부 경로 사용 (호스트 /root/aads/aads-server/app → 컨테이너 /app/app)
        workdir = _aads_local_workdir()
        max_depth = min(max(1, max_depth), _SSH_MAX_DEPTH)
        from posixpath import normpath, join as pjoin
        target = normpath(pjoin(workdir, path)) if path else workdir
        if not target.startswith(workdir):
            return f"[ERROR] 경로 탈출 차단: {target}"
        try:
            find_cmd = f"find {shlex.quote(target)} -maxdepth {max_depth} -type f"
            if keyword:
                find_cmd += f" -name {shlex.quote('*' + keyword + '*')}"
            find_cmd += f" | head -{_SSH_MAX_FILES}"
            proc = await asyncio.create_subprocess_shell(
                find_cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            output = stdout.decode("utf-8", errors="replace")
            if not output.strip():
                return f"[AADS] 파일 없음 (경로: {target})"
            if len(output.encode("utf-8")) > _SSH_MAX_RESULT_BYTES:
                output = output[:_SSH_MAX_RESULT_BYTES] + "\n...(50KB 초과, 잘림)"
            return f"[AADS 디렉터리 — {target}]\n{output}"
        except Exception as e:
            return f"[ERROR] 로컬 탐색 실패: {e}"

    mapping = _PROJECT_SERVER_MAP.get(project)
    if not mapping:
        avail = ", ".join(["AADS"] + list(_PROJECT_SERVER_MAP.keys()))
        return f"[ERROR] 알 수 없는 프로젝트: {project}. 사용 가능: {avail}"

    server = mapping["server"]
    workdir = mapping["workdir"]
    ssh_port = mapping.get("port", "22")
    _extra = [mapping["workdir_v2"]] if "workdir_v2" in mapping else []
    max_depth = min(max(1, max_depth), _SSH_MAX_DEPTH)

    # 보안 검증
    if path:
        err = _validate_ssh_path(path, workdir, _extra)
        if err:
            return err
    if keyword and not _SSH_KEYWORD_WHITELIST.match(keyword):
        return "[ERROR] 접근 거부: keyword에 허용되지 않는 문자가 포함되어 있습니다."

    from posixpath import normpath, join as pjoin
    target = normpath(pjoin(workdir, path)) if path else workdir

    # find 명령 조립 (읽기 전용, shlex.quote로 인젝션 방지)
    find_cmd = f"find {shlex.quote(target)} -maxdepth {max_depth} -type f"
    if keyword:
        find_cmd += f" -name {shlex.quote('*' + keyword + '*')}"
    find_cmd += f" | head -{_SSH_MAX_FILES}"

    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-n", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "-p", ssh_port,
            f"root@{server}", find_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_SSH_TIMEOUT)
        output = stdout.decode("utf-8", errors="replace")
        if not output.strip():
            err_msg = stderr.decode("utf-8", errors="replace")[:500]
            if err_msg:
                logger.warning(f"ssh_list_remote_dir_stderr project={project} err={err_msg}")
            return f"[{project}] 파일 없음 (경로: {target})"
        if len(output.encode("utf-8")) > _SSH_MAX_RESULT_BYTES:
            output = output[:_SSH_MAX_RESULT_BYTES] + "\n...(50KB 초과, 잘림)"
        return f"[{project} 디렉터리 — {target}]\n{output}"
    except asyncio.TimeoutError:
        return f"[ERROR] SSH 타임아웃 ({_SSH_TIMEOUT}초): {server}"
    except Exception as e:
        return f"[ERROR] SSH 접속 실패: {e}"


async def tool_read_remote_file(project: str, file_path: str, offset: int = 1, limit: int = 2000) -> str:
    """원격 서버 파일 읽기 (Claude Code Read tool과 동일한 offset/limit 지원).

    Args:
        offset: 읽기 시작 줄 번호 (1부터, 기본 1)
        limit: 읽을 최대 줄 수 (기본 2000, Claude Code 동일)
    """
    project = project.upper()
    offset = max(1, int(offset or 1))
    limit = max(1, int(limit or 2000))  # 제한 없음 (Claude Code 동일)

    def _apply_line_range(content: str) -> tuple:
        """offset/limit 적용 + 줄 번호 추가 (cat -n 형식). returns (result, total_lines)"""
        lines = content.splitlines(keepends=True)
        total = len(lines)
        start_idx = offset - 1  # 0-based
        end_idx = min(start_idx + limit, total)
        selected = lines[start_idx:end_idx]

        # Claude Code cat -n 형식: "     1\tcontent"
        numbered = []
        for i, line in enumerate(selected, start=offset):
            numbered.append(f"{i:>6}\t{line.rstrip()}")
        result = "\n".join(numbered)

        meta_parts = []
        if offset > 1:
            meta_parts.append(f"offset={offset}")
        if end_idx < total:
            meta_parts.append(f"showing {end_idx - start_idx}/{total} lines")
        elif total > 0:
            meta_parts.append(f"{total} lines total")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else f" ({total} lines)"
        return result, meta

    # AADS 프로젝트: 로컬 파일 직접 읽기 (SSH 불필요)
    if project == "AADS":
        file_path = _normalize_aads_path(file_path)
        from app.core.project_config import PROJECT_MAP
        workdir = _aads_local_workdir()
        from posixpath import normpath, join as pjoin
        resolved = normpath(pjoin(workdir, file_path))
        if not resolved.startswith(workdir):
            return f"[ERROR] 경로 탈출 차단: {resolved}"
        try:
            with open(resolved, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            result, meta = _apply_line_range(content)
            return f"[AADS 파일 — {resolved}{meta}]\n{result}"
        except FileNotFoundError:
            return (
                f"[ERROR] 파일 없음: {resolved}\n"
                f"→ AADS 경로 규칙: 상대 경로 사용 (예: app/main.py, app/api/ceo_chat_tools.py)\n"
                f"→ aads-dashboard 파일은 run_remote_command로: cat /root/aads/aads-dashboard/src/..."
            )
        except Exception as e:
            return f"[ERROR] 파일 읽기 실패: {e}"

    mapping = _PROJECT_SERVER_MAP.get(project)
    if not mapping:
        avail = ", ".join(["AADS"] + list(_PROJECT_SERVER_MAP.keys()))
        return f"[ERROR] 알 수 없는 프로젝트: {project}. 사용 가능: {avail}"

    server = mapping["server"]
    workdir = mapping["workdir"]
    ssh_port = mapping.get("port", "22")
    _extra = [mapping["workdir_v2"]] if "workdir_v2" in mapping else []

    # 보안 검증
    err = _validate_ssh_path(file_path, workdir, _extra)
    if err:
        return err

    from posixpath import normpath, join as pjoin
    resolved = normpath(pjoin(workdir, file_path))

    try:
        # SSH로 sed를 사용하여 서버 측에서 줄 범위 추출 (대용량 파일 효율)
        end_line = offset + limit - 1
        cmd = f"sed -n '{offset},{end_line}p' {shlex.quote(resolved)}"
        # 전체 줄 수도 함께 조회
        full_cmd = f"wc -l < {shlex.quote(resolved)} && echo '---SEPARATOR---' && {cmd}"
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-n", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "-p", ssh_port,
            f"root@{server}", full_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_SSH_TIMEOUT)
        output = stdout.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace")[:500]
            logger.warning(f"ssh_read_remote_file_failed project={project} path={resolved} err={err_msg}")
            return f"[ERROR] 파일 읽기 실패: 파일이 존재하지 않거나 읽기 권한이 없습니다."

        # 줄 수와 내용 분리
        if "---SEPARATOR---" in output:
            total_str, content = output.split("---SEPARATOR---\n", 1)
            total_lines = int(total_str.strip())
        else:
            content = output
            total_lines = content.count("\n")

        # 줄 번호 추가 (cat -n 형식)
        lines = content.splitlines()
        numbered = []
        for i, line in enumerate(lines, start=offset):
            numbered.append(f"{i:>6}\t{line}")
        result = "\n".join(numbered)

        meta_parts = []
        if offset > 1:
            meta_parts.append(f"offset={offset}")
        shown = len(lines)
        if offset + shown - 1 < total_lines:
            meta_parts.append(f"showing {shown}/{total_lines} lines")
        else:
            meta_parts.append(f"{total_lines} lines total")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""

        return f"[{project} 파일 — {resolved}{meta}]\n{result}"
    except asyncio.TimeoutError:
        return f"[ERROR] SSH 타임아웃 ({_SSH_TIMEOUT}초): {server}"
    except Exception as e:
        return f"[ERROR] SSH 접속 실패: {e}"


# ─── SSH 원격 쓰기 도구 함수 (AADS-190: write_remote_file, patch_remote_file, run_remote_command) ───


# ─── 목업 승인 게이트: 채팅 직접 쓰기 경로 (R-DOC M8a, phase=chat_write) ───

_MOCKUP_DECLARATION_KEYS = (
    ("mockup_review_id", "MOCKUP_REVIEW_ID"),
    ("mockup_revision_id", "MOCKUP_REVISION_ID"),
    ("mockup_manifest_hash", "MOCKUP_MANIFEST_HASH"),
)


def mockup_declaration_from_params(params: Dict[str, Any]) -> str:
    """MOCKUP_* 선언 줄. 도구 호출이 승인된 bundle 을 함께 넘길 때만 만들어진다 (없으면 빈 문자열)."""
    return "\n".join(f"{key}: {params[name]}" for name, key in _MOCKUP_DECLARATION_KEYS if params.get(name))


async def _mockup_chat_gate(project: str, paths: list, *, message: str = "", declaration: str = "") -> tuple:
    """원격 쓰기·커밋 도구가 UI 파일을 바꿀 때 실행 게이트(mockup_gate_rules·gate_check)를 phase=chat_write 로 호출한다.

    (차단 메시지 | None, 경고 문구) 를 돌려준다. shadow 는 기록과 경고뿐, enforce 일 때만 차단한다.
    UI 파일도 아니고 bundle 선언도 없으면 DB 를 건드리지 않는다.
    """
    rules = _mockup_rules
    info = rules.classify_paths([str(p) for p in paths], "\n".join(x for x in (declaration, message) if x))
    if not info["applicable"]:
        return None, ""
    project = (project or "").upper()
    session_id = ""
    tenant = ""
    try:
        from app.services import mockup_review_service as mockup
        from app.services.tool_executor import current_chat_session_id, resolve_bound_tenant_id
        from app.core.db_pool import get_pool

        session_id = str(current_chat_session_id.get("") or "").strip()
        tenant = await resolve_bound_tenant_id("", session_id)
        task_id = f"chat:{session_id or 'unbound'}"
        actor = f"chat:{session_id[:8] or 'unbound'}"
        if not tenant:
            raise RuntimeError("tenant not resolvable for this chat session")
        async with get_pool().acquire() as conn, conn.transaction():
            result = await mockup.gate_check(
                conn, phase="chat_write", tenant=tenant, project=project, task_id=task_id,
                instruction=message, goal_id=rules.declared_goal_id(declaration or message), actor=actor, info=info)
    except Exception as exc:  # noqa: BLE001 - 게이트 장애는 판정 불능이다: 선언 bundle·enforce 는 닫힌다
        logger.warning("mockup chat gate unavailable: %s: %s", type(exc).__name__, str(exc)[:160])
        result = {"applicable": True, "mode": info["mode"], "phase": "chat_write", "ui_reasons": info["ui_reasons"],
                  **rules.unavailable_decision(info)}
        result["blocking"] = (not result["allowed"]) and rules.stops_action("chat_write", info["mode"])
        # 판정 불능이어도 증거는 남긴다 — tenant 를 못 구한 채팅 세션(미바인딩·서브에이전트)은 예전에 기록 없이
        # 사라졌다(M8 T1). tenant_id 는 NULL 허용이므로 새 연결로 tenant 없이라도 쓴다. 기록 실패는 판정을 바꾸지 않는다.
        try:
            from app.core.db_pool import get_pool as _get_pool
            from app.services import mockup_review_service as _mockup

            async with _get_pool().acquire() as _conn:
                result["recorded"] = await _mockup.record_gate_decision(
                    _conn, result=result, tenant=tenant or None, project=project,
                    task_id=f"chat:{session_id or 'unbound'}", actor=f"chat:{session_id[:8] or 'unbound'}")
        except Exception as rec_exc:  # noqa: BLE001
            logger.warning("mockup chat gate record failed: %s: %s", type(rec_exc).__name__, str(rec_exc)[:160])
    reasons = ", ".join(str(r) for r in result.get("reasons", []))
    ui_files = ", ".join(info["ui_reasons"][:3])
    if result.get("blocking"):
        return (
            f"[ERROR] 목업 승인 게이트 차단 (MOCKUP_GATE_MODE={result['mode']}): UI 파일 수정에는 승인된 목업 bundle 이 "
            f"필요합니다 — {reasons}. 대상: {ui_files}. mockup_review_id / mockup_revision_id / mockup_manifest_hash "
            f"를 함께 넘기세요."
        ), ""
    if not result["allowed"] or result.get("shadow"):
        return None, (
            f"\n⚠️ [목업 승인 게이트 shadow] 승인된 목업 없이 UI 파일을 수정했습니다 ({reasons}) — 기록만 하고 "
            f"진행했습니다. 대상: {ui_files}"
        )
    return None, ""


def _go100_prod_tree_block(tool_name: str, project: str, file_path: str, ticket: str = "") -> str:
    """GO100 운영 폴더 직접 수정 차단(채팅·ToolExecutor 공통 지점). 차단이면 JSON 문자열, 아니면 ''."""
    try:
        from app.services.go100_prod_tree_guard import check as _go100_check

        return _go100_check(
            tool_name, {"project": project, "file_path": file_path, "prod_write_ticket": ticket}
        ) or ""
    except Exception as exc:  # 통과 쪽 실패
        logger.warning("go100_prod_tree_gate_error tool=%s error=%s", tool_name, str(exc)[:200])
        return ""


async def tool_write_remote_file(project: str, file_path: str, content: str, backup: bool = True,
                                 mockup_declaration: str = "", prod_write_ticket: str = "") -> str:
    """원격 서버 파일 쓰기 (SSH, 자동 백업 포함). Yellow 등급. UI 파일이면 목업 승인 게이트(chat_write)를 거친다."""
    _go100_blocked = _go100_prod_tree_block("write_remote_file", project, file_path, prod_write_ticket)
    if _go100_blocked:
        return _go100_blocked
    blocked, warning = await _mockup_chat_gate(project, [file_path], declaration=mockup_declaration)
    if blocked:
        return blocked
    result = await _write_remote_file_impl(project, file_path, content, backup)
    return result + warning if warning and not result.startswith("[ERROR]") else result


async def _write_remote_file_impl(project: str, file_path: str, content: str, backup: bool = True) -> str:
    """원격 서버 파일 쓰기 (SSH, 자동 백업 포함). Yellow 등급."""
    project = project.upper()

    if not file_path:
        return "[ERROR] file_path 필수"
    if not content:
        return "[ERROR] content 필수 (빈 파일 쓰기 차단)"

    # AADS 프로젝트: 호스트 저장소 SSH 쓰기 (git 영속) + 컨테이너 로컬 동기화
    if project == "AADS":
        file_path = _normalize_aads_path(file_path)
        host_workdir = "/root/aads/aads-server"
        container_workdir = _aads_local_workdir()
        content_bytes = content.encode("utf-8")
        if len(content_bytes) > _SSH_MAX_WRITE_BYTES:
            return f"[ERROR] 파일 크기 초과: {len(content_bytes):,} bytes > 1MB 제한"
        err = _validate_ssh_path(file_path, host_workdir)
        if err:
            return err
        from posixpath import normpath, join as pjoin, dirname as pdirname
        host_resolved = normpath(pjoin(host_workdir, file_path))
        if not host_resolved.startswith(host_workdir):
            return f"[ERROR] 경로 탈출 차단: {host_resolved}"
        _write_blocked = [".env", ".ssh/", "id_rsa", "id_ed25519", "credentials",
                          "private_key", ".pem", ".key", "authorized_keys", ".netrc",
                          ".aws/", ".kube/", ".docker/"]
        for pattern in _write_blocked:
            if pattern in host_resolved.lower():
                return f"[ERROR] 민감 파일 쓰기 차단: {file_path}"
        try:
            backup_cmd = ""
            if backup:
                backup_cmd = (
                    f"test -f {shlex.quote(host_resolved)} && "
                    f"cp {shlex.quote(host_resolved)} {shlex.quote(host_resolved + '.bak_aads')}; "
                )
            mkdir_and_cat = (
                f"{backup_cmd}"
                f"mkdir -p {shlex.quote(pdirname(host_resolved))} && "
                f"cat > {shlex.quote(host_resolved)}"
            )
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                "root@host.docker.internal", mkdir_and_cat,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=content_bytes), timeout=_SSH_WRITE_TIMEOUT
            )
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="replace")[:500]
                return f"[ERROR] 호스트 파일 쓰기 실패: {err_msg}"
            container_resolved = normpath(pjoin(container_workdir, file_path))
            try:
                import os
                os.makedirs(pdirname(container_resolved), exist_ok=True)
                with open(container_resolved, "w", encoding="utf-8") as f:
                    f.write(content)
            except Exception:
                pass
            logger.info(f"write_remote_file OK | project=AADS host={host_resolved} size={len(content_bytes)}")
            backup_note = " (백업: .bak_aads)" if backup else ""
            return f"[AADS 파일 쓰기 완료 — {host_resolved}] {len(content_bytes):,} bytes{backup_note} (호스트+컨테이너 동기화)"
        except asyncio.TimeoutError:
            return f"[ERROR] SSH 쓰기 타임아웃 ({_SSH_WRITE_TIMEOUT}초)"
        except Exception as e:
            return f"[ERROR] 호스트 쓰기 실패: {e}"

    mapping = _PROJECT_SERVER_MAP.get(project)
    if not mapping:
        avail = ", ".join(["AADS"] + list(_PROJECT_SERVER_MAP.keys()))
        return f"[ERROR] 알 수 없는 프로젝트: {project}. 사용 가능: {avail}"

    server = mapping["server"]
    workdir = mapping["workdir"]
    ssh_port = mapping.get("port", "22")
    _extra = [mapping["workdir_v2"]] if "workdir_v2" in mapping else []

    # 크기 제한
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > _SSH_MAX_WRITE_BYTES:
        return f"[ERROR] 파일 크기 초과: {len(content_bytes):,} bytes > 1MB 제한"

    # 보안 검증 (읽기와 동일 경로 검증)
    err = _validate_ssh_path(file_path, workdir, _extra)
    if err:
        return err

    from posixpath import normpath, join as pjoin
    resolved = normpath(pjoin(workdir, file_path))

    # 추가 쓰기 보안: .env, .ssh, credentials 등 민감 파일 차단
    _write_blocked = [".env", ".ssh/", "id_rsa", "id_ed25519", "credentials",
                      "private_key", ".pem", ".key", "authorized_keys", ".netrc",
                      ".aws/", ".kube/", ".docker/"]
    for pattern in _write_blocked:
        if pattern in resolved.lower():
            return f"[ERROR] 민감 파일 쓰기 차단: {file_path}"

    try:
        # 1단계: 백업 (기존 파일이 있으면)
        if backup:
            backup_cmd = (
                f"test -f {shlex.quote(resolved)} && "
                f"cp {shlex.quote(resolved)} {shlex.quote(resolved + '.bak_aads')}"
            )
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-n", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                "-p", ssh_port,
                f"root@{server}", backup_cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=_SSH_WRITE_TIMEOUT)

        # 2단계: 디렉토리 생성 + 파일 쓰기 (stdin pipe)
        from posixpath import dirname as pdirname
        mkdir_and_cat = f"mkdir -p {shlex.quote(pdirname(resolved))} && cat > {shlex.quote(resolved)}"
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "-p", ssh_port,
            f"root@{server}", mkdir_and_cat,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=content_bytes), timeout=_SSH_WRITE_TIMEOUT
        )
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace")[:500]
            logger.error(f"ssh_write_remote_file_failed project={project} path={resolved} err={err_msg}")
            return f"[ERROR] 파일 쓰기 실패: {err_msg}"

        logger.info(f"write_remote_file OK | project={project} path={resolved} size={len(content_bytes)}")
        backup_note = " (백업: .bak_aads)" if backup else ""
        return f"[{project} 파일 쓰기 완료 — {resolved}] {len(content_bytes):,} bytes{backup_note}"

    except asyncio.TimeoutError:
        return f"[ERROR] SSH 쓰기 타임아웃 ({_SSH_WRITE_TIMEOUT}초): {server}"
    except Exception as e:
        return f"[ERROR] SSH 쓰기 실패: {e}"


def _normalize_aads_path(file_path: str) -> str:
    """AADS 프로젝트 경로 자동교정 — AI가 자주 혼동하는 패턴 보정."""
    # /root/aads/aads-server/app/... → app/...
    if file_path.startswith("/root/aads/aads-server/"):
        file_path = file_path[len("/root/aads/aads-server/"):]
    # /app/aads-server/... → strip
    if file_path.startswith("/app/aads-server/"):
        file_path = file_path[len("/app/aads-server/"):]
    # aads-server/app/... → app/...
    if file_path.startswith("aads-server/"):
        file_path = file_path[len("aads-server/"):]
    # /app/app/... → app/...  (double prefix)
    if file_path.startswith("/app/"):
        file_path = file_path[len("/app/"):]
    return file_path


async def _read_raw_file(project: str, file_path: str) -> str:
    """줄 번호 없는 순수 파일 내용 반환 (patch 매칭용)."""
    project = project.upper()
    if project == "AADS":
        file_path = _normalize_aads_path(file_path)
        host_workdir = "/root/aads/aads-server"
        from posixpath import normpath, join as pjoin
        resolved = normpath(pjoin(host_workdir, file_path))
        if not resolved.startswith(host_workdir):
            return f"[ERROR] 경로 탈출 차단: {resolved}"
        cmd = f"cat {shlex.quote(resolved)}"
        try:
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-n", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                "root@host.docker.internal", cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="replace")[:200]
                if "No such file" in err_msg:
                    return f"[ERROR] 파일 없음: {resolved}"
                return f"[ERROR] 파일 읽기 실패: {err_msg}"
            return stdout.decode("utf-8", errors="replace")
        except asyncio.TimeoutError:
            return "[ERROR] SSH 타임아웃"
        except Exception as e:
            return f"[ERROR] {e}"

    mapping = _PROJECT_SERVER_MAP.get(project)
    if not mapping:
        return f"[ERROR] 알 수 없는 프로젝트: {project}"
    host = mapping["server"]
    port = str(mapping.get("port", 22))
    workdir = mapping["workdir"]
    extra_workdirs = [mapping["workdir_v2"]] if "workdir_v2" in mapping else None
    # 보안 검증: 민감 패턴 + 경로 탈출 + 시스템 디렉토리 차단
    path_err = _validate_ssh_path(file_path, workdir, extra_workdirs)
    if path_err:
        return path_err
    from posixpath import normpath, join as pjoin
    resolved = normpath(pjoin(workdir, file_path))
    cmd = f"cat {shlex.quote(resolved)}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-n", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "-p", port, f"root@{host}",
            cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode != 0:
            return f"[ERROR] 파일 읽기 실패: {stderr.decode('utf-8', errors='replace')[:200]}"
        return stdout.decode("utf-8", errors="replace")
    except asyncio.TimeoutError:
        return "[ERROR] SSH 타임아웃"
    except Exception as e:
        return f"[ERROR] {e}"


async def tool_patch_remote_file(project: str, file_path: str, old_string: str, new_string: str,
                                 mockup_declaration: str = "", prod_write_ticket: str = "") -> str:
    """원격 서버 파일 부분 수정 (diff 기반 패치). Yellow 등급.
    old_string을 찾아 new_string으로 교체. 정확히 1개만 매치되어야 함."""
    _go100_blocked = _go100_prod_tree_block("patch_remote_file", project, file_path, prod_write_ticket)
    if _go100_blocked:
        return _go100_blocked
    project = project.upper()
    # 프로젝트 유효성 검사 (AADS 포함 — read/write가 내부에서 각각 로컬 처리)
    from app.core.project_config import PROJECT_MAP
    if project not in PROJECT_MAP:
        avail = ", ".join(PROJECT_MAP.keys())
        return f"[ERROR] 알 수 없는 프로젝트: {project}. 사용 가능: {avail}"

    if not file_path:
        return "[ERROR] file_path 필수"
    if not old_string:
        return "[ERROR] old_string 필수"
    if old_string == new_string:
        return "[ERROR] old_string과 new_string이 동일"

    blocked, gate_warning = await _mockup_chat_gate(project, [file_path], declaration=mockup_declaration)
    if blocked:
        return blocked

    # 1단계: 현재 파일 읽기 (줄 번호 없는 raw content — 패치 매칭용)
    file_content = await _read_raw_file(project, file_path)
    if file_content.startswith("[ERROR]"):
        return file_content

    # 2단계: old_string 매치 확인
    count = file_content.count(old_string)
    if count == 0:
        # 유사 문자열 힌트 — 첫 줄 기준으로 가장 가까운 매치 찾기
        _first_line = old_string.split("\n")[0].strip()
        _hints = []
        if _first_line and len(_first_line) > 10:
            for i, line in enumerate(file_content.splitlines(), 1):
                if _first_line[:20] in line:
                    _hints.append(f"  Line {i}: {line.strip()[:120]}")
                    if len(_hints) >= 3:
                        break
        _hint_msg = ""
        if _hints:
            _hint_msg = "\n\n[힌트] old_string 첫 줄과 유사한 부분:\n" + "\n".join(_hints)
            _hint_msg += "\n\n→ read_remote_file로 해당 라인 주변을 다시 읽고, 정확한 문자열을 복사하세요."
        else:
            _hint_msg = "\n\n→ read_remote_file로 파일을 먼저 읽고, 줄 번호를 제외한 실제 코드를 old_string에 사용하세요."
        return f"[ERROR] old_string을 찾을 수 없음 (파일에 해당 문자열 없음){_hint_msg}"
    if count > 1:
        return f"[ERROR] old_string이 {count}회 중복 발견. 더 구체적인 문자열 필요"

    # 3단계: 교체 후 쓰기
    patched_content = file_content.replace(old_string, new_string, 1)
    result = await _write_remote_file_impl(project, file_path, patched_content, backup=True)

    if result.startswith("[ERROR]"):
        return result

    # 변경 요약
    old_lines = old_string.count("\n") + 1
    new_lines = new_string.count("\n") + 1
    return f"[{project} 파일 패치 완료 — {file_path}] {old_lines}줄 → {new_lines}줄 교체\n{result}{gate_warning}"


async def tool_run_remote_command(project: str, command: str) -> str:
    """원격 서버 명령 실행 (허용 명령 화이트리스트 기반). Yellow 등급."""
    r = await _run_remote_command_core(project, command)
    return r["text"] if isinstance(r, dict) else r


async def run_remote_command_structured(project: str, command: str) -> Dict[str, Any]:
    """tool_run_remote_command 와 같은 실행 경로의 구조화 결과.

    {exit_code:int, stdout:str, stderr:str, text:str}. text 는 tool_run_remote_command 의
    반환 문자열과 동일. 실행 전 차단·오류·타임아웃은 exit_code=-1, stdout/stderr 빈 문자열,
    text=오류 문자열([ERROR]/[BLOCKED] 접두)."""
    r = await _run_remote_command_core(project, command)
    if isinstance(r, dict):
        return r
    return {"exit_code": -1, "stdout": "", "stderr": "", "text": r}


async def _run_remote_command_core(project: str, command: str) -> Any:
    """실행부. 오류는 str, 실제 실행된 경우는 구조화 dict 를 돌려준다."""
    project = project.upper()

    if not command or not command.strip():
        return "[ERROR] command 필수"

    command = command.strip()

    # 보안 1: 차단 패턴 검사 (안전한 리다이렉트는 제외 후 검사)
    _cmd_for_block_check = re.sub(r'2>&1', '', command)
    _cmd_for_block_check = re.sub(r'2>/dev/null', '', _cmd_for_block_check)
    if _REMOTE_CMD_BLOCKED.search(_cmd_for_block_check):
        logger.warning(f"run_remote_command BLOCKED | project={project} cmd={command[:120]}")
        return f"[ERROR] 위험 명령 차단: {command[:80]}"

    # 보안 2: 화이트리스트 — CEO 지시로 전면 해제 (모든 명령 허용)
    try:
        cmd_tokens = shlex.split(command)
    except ValueError:
        return "[ERROR] 명령어 파싱 실패"

    if project == "AADS":
        self_control_reason = _aads_self_control_block_reason(command)
        if self_control_reason:
            logger.warning(
                "aads_control_audit actor=ceo_chat action=blocked reason=%s",
                self_control_reason,
            )
            return (
                f"[BLOCKED] {self_control_reason} 차단. "
                "API 제어는 deploy.sh 또는 호스트 watchdog을 사용하세요."
            )
        if _AADS_CONTROL_SURFACE.search(command):
            logger.warning(
                "aads_control_audit actor=ceo_chat action=requested command_prefix=%s",
                " ".join(cmd_tokens[:4])[:120],
            )

    # 보안 2.5, 3: docker exec 컨테이너 제한 + 파이프/세미콜론 차단 — CEO 지시로 전면 해제

    # AADS 프로젝트: docker compose 명령 → guard/deploy.sh 안전 경로로 강제
    if project == "AADS":
        _deploy_redirect = None
        _compose_arg_start = _docker_compose_arg_start(cmd_tokens)
        _compose_subcmd = ""
        _compose_services: List[str] = []
        if _compose_arg_start:
            _subcmd_idx = _compose_subcommand_index(cmd_tokens, _compose_arg_start)
            if _subcmd_idx >= 0:
                _compose_subcmd = cmd_tokens[_subcmd_idx].lower()
                if _compose_subcmd == "up":
                    _compose_services = _compose_up_service_targets(cmd_tokens, _subcmd_idx)
        # docker compose down → 차단 (전체 컨테이너 삭제 위험)
        if _compose_subcmd == "down":
            logger.warning("deploy_blocked_compose_down command=%s", command[:120])
            return "[BLOCKED] docker compose down은 postgres 데이터 유실 위험. deploy.sh를 사용하세요."
        # docker stop <aads 컨테이너> → 차단
        if re.search(r"docker\s+(stop|kill)\s+aads-(postgres|redis|socket-proxy|litellm)", command):
            logger.warning("deploy_blocked_container_stop command=%s", command[:120])
            return "[BLOCKED] 의존 컨테이너 직접 정지는 서비스 장애를 유발합니다."
        # --force-recreate → 차단 (2026-08-20 인시던트: Blue/Green 동시 강제 재생성으로 26분 다운)
        if _compose_arg_start and any(t.lower() == "--force-recreate" for t in cmd_tokens):
            logger.warning("deploy_blocked_force_recreate command=%s", command[:120])
            return "[BLOCKED] deploy.sh bluegreen을 사용하세요. 직접 docker compose 호출은 차단됩니다."
        # 서비스명 없는 bare `docker compose up` 계열 → 차단 (전체 재기동 위험)
        if _compose_subcmd == "up" and not _compose_services:
            logger.warning("deploy_blocked_bare_compose_up command=%s", command[:120])
            return "[BLOCKED] deploy.sh bluegreen을 사용하세요. 직접 docker compose 호출은 차단됩니다."
        # docker compose up/build/restart → deploy.sh 리다이렉트.
        # `docker compose -f ... up -d --no-deps aads-server`처럼 옵션이 앞에 와도 잡는다.
        if _compose_subcmd in {"up", "build", "restart"} and "aads" in command.lower():
            _deploy_redirect = "/root/aads/aads-server/deploy.sh bluegreen"
        elif _compose_arg_start:
            # ps/logs/pull 등 조회성·비재시작 compose 명령도 직접 compose 대신 guard 래퍼를 경유한다.
            command = _aads_compose_guard_command(cmd_tokens, _compose_arg_start)
        elif re.search(r"docker\s+restart\s+aads-server", command):
            _deploy_redirect = "/root/aads/aads-server/deploy.sh bluegreen"
        if _deploy_redirect:
            logger.warning(
                "aads_control_audit actor=ceo_chat action=queue_dispatch original_prefix=%s",
                " ".join(cmd_tokens[:4])[:120],
            )
            command = "bash /root/aads/aads-server/scripts/start_aads_deploy_queue_worker.sh bluegreen"

        workdir = get_workdir("AADS") or "/root"
        full_cmd = f"cd {shlex.quote(workdir)} && {command}"
        try:
            proc = await run_ssh(
                ["-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
                 "root@host.docker.internal", full_cmd],
                timeout=_SSH_CMD_TIMEOUT,
            )
            out = proc.stdout.decode("utf-8", errors="replace")
            err_out = proc.stderr.decode("utf-8", errors="replace")
            if len(out.encode("utf-8")) > _SSH_MAX_RESULT_BYTES:
                out = out[:_SSH_MAX_RESULT_BYTES] + "\n...(50KB 초과, 잘림)"
            result_parts = [f"[AADS 명령 실행 — exit={proc.returncode}]", f"$ {command}"]
            if out.strip():
                result_parts.append(out.strip())
            if err_out.strip() and proc.returncode != 0:
                result_parts.append(f"[STDERR] {err_out.strip()[:2000]}")
            logger.info(f"run_remote_command OK | project=AADS cmd={command[:80]} exit={proc.returncode}")
            return {
                "exit_code": proc.returncode, "stdout": out, "stderr": err_out,
                "text": "\n".join(result_parts),
            }
        except asyncio.TimeoutError:
            return f"[ERROR] AADS 호스트 명령 타임아웃 ({_SSH_CMD_TIMEOUT}초)"
        except Exception as e:
            return f"[ERROR] AADS 호스트 명령 실행 실패: {e}"

    mapping = _PROJECT_SERVER_MAP.get(project)
    if not mapping:
        avail = ", ".join(["AADS"] + list(_PROJECT_SERVER_MAP.keys()))
        return f"[ERROR] 알 수 없는 프로젝트: {project}. 사용 가능: {avail}"

    server = mapping["server"]
    workdir = mapping["workdir"]
    ssh_port = mapping.get("port", "22")

    # 실행: workdir에서 명령 수행
    # 원격 측 timeout 강제 — 툴이 먼저 포기해도 원격 명령이 고아로 남지 않게 한다.
    full_cmd = (
        f"cd {shlex.quote(workdir)} && "
        f"timeout -k 10 {_SSH_REMOTE_MAX_SECONDS} bash -c {shlex.quote(command)}"
    )

    try:
        proc = await run_ssh(
            ["-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
             "-p", ssh_port, f"root@{server}", full_cmd],
            timeout=_SSH_CMD_TIMEOUT,
        )
        out = proc.stdout.decode("utf-8", errors="replace")
        err_out = proc.stderr.decode("utf-8", errors="replace")

        # 결과 크기 제한
        if len(out.encode("utf-8")) > _SSH_MAX_RESULT_BYTES:
            out = out[:_SSH_MAX_RESULT_BYTES] + "\n...(50KB 초과, 잘림)"

        result_parts = [f"[{project} 명령 실행 — exit={proc.returncode}]"]
        result_parts.append(f"$ {command}")
        if proc.returncode == 124:
            result_parts.append(
                f"[NOTE] 원격 측 실행 상한 {_SSH_REMOTE_MAX_SECONDS}초를 넘겨 강제 종료됐습니다. "
                "범위를 좁히거나(-xdev, 디렉터리 한정) 백그라운드 작업으로 분리하십시오."
            )
        if out.strip():
            result_parts.append(out.strip())
        if err_out.strip() and proc.returncode != 0:
            result_parts.append(f"[STDERR] {err_out.strip()[:2000]}")

        logger.info(f"run_remote_command OK | project={project} cmd={command[:80]} exit={proc.returncode}")
        return {
            "exit_code": proc.returncode, "stdout": out, "stderr": err_out,
            "text": "\n".join(result_parts),
        }

    except asyncio.TimeoutError:
        return f"[ERROR] SSH 명령 타임아웃 ({_SSH_CMD_TIMEOUT}초): {server}"
    except Exception as e:
        return f"[ERROR] SSH 명령 실행 실패: {e}"


# ─── Git 쓰기 도구 함수 (AADS-190: git_add, git_commit, git_push) ────────────


async def tool_git_remote_add(project: str, files: str = ".") -> str:
    """원격 서버 git add (스테이징)."""
    return await tool_run_remote_command(project, f"git add {files}")


async def tool_git_remote_commit(project: str, message: str) -> str:
    """원격 서버 git commit (커밋 전 자동 검수 포함). staged 파일이 UI 면 목업 승인 게이트(chat_write)를 거친다."""
    if not message or not message.strip():
        return "[ERROR] commit message 필수"

    _gate_warning = ""
    if _mockup_rules.gate_mode() != "off":
        _staged = await tool_run_remote_command(project, "git diff --cached --name-only")
        _staged_paths = [f.strip() for f in _staged.split("\n") if f.strip() and not f.startswith("[")]
        _blocked, _gate_warning = await _mockup_chat_gate(project, _staged_paths, message=message)
        if _blocked:
            return _blocked

    # ── 커밋 전 자동 검수: staged .py 파일 구문 + import 검증 ──
    if project == "AADS":
        # staged 파일 목록 조회
        staged_out = await tool_run_remote_command(project, "git diff --cached --name-only -- '*.py'")
        staged_files = [
            f.strip() for f in staged_out.split("\n")
            if f.strip().endswith(".py") and not f.startswith("[")
        ]
        if staged_files:
            check_errors = []
            for sf in staged_files[:20]:  # 최대 20파일
                # 구문 검사 (py_compile은 성공 시 아무 출력도 없으므로 echo로 성공 마커 추가)
                syntax_result = await tool_run_remote_command(
                    project, f"python3 -m py_compile {shlex.quote(sf)} && echo SYNTAX_OK"
                )
                if "SYNTAX_OK" not in syntax_result:
                    check_errors.append(f"구문오류: {sf}")
                    continue
                # Docker 내부 import 검증 (app/ 하위만)
                if sf.startswith("app/"):
                    module = sf.replace("/", ".").replace(".py", "")
                    import_cmd = f"docker exec aads-server python3 -m importlib {shlex.quote(module)}"
                    import_result = await tool_run_remote_command(project, import_cmd)
                    if "Error" in import_result and "exit=0" not in import_result:
                        err_line = [l for l in import_result.split("\n") if "Error" in l]
                        check_errors.append(f"import실패: {module} — {err_line[-1][:100] if err_line else '?'}")
            if check_errors:
                return (
                    f"[ERROR] 커밋 전 검수 실패 ({len(check_errors)}건):\n"
                    + "\n".join(f"  - {e}" for e in check_errors)
                    + "\n\n수정 후 다시 커밋하세요."
                )
            logger.info(f"git_commit_pre_check PASSED | project={project} files={len(staged_files)}")

    # ── 커밋 전 AI 코드 검수: staged diff를 독립 AI(Gemini)가 리뷰 ──
    try:
        staged_diff = await tool_run_remote_command(project, "git diff --cached -- '*.py' '*.ts' '*.tsx'")
        if staged_diff and "diff --git" in staged_diff and "[ERROR]" not in staged_diff:
            from app.services.code_reviewer import review_code_diff
            verdict = await review_code_diff(
                project=project,
                job_id="chat-direct",
                result_output=None,  # Direct chat has no associated pipeline job.
                diff=staged_diff,
                instruction=f"채팅 AI 직접 수정: {message[:200]}",
            )
            if verdict.verdict == "FLAG":
                logger.warning(f"git_commit_blocked: project={project} verdict=FLAG score={verdict.score} issues={verdict.issues}")
                return (
                    f"[AI 코드 검수 실패 — 커밋 차단] score={verdict.score:.2f}\n"
                    f"issues: {', '.join(verdict.issues)}\n"
                    f"문제를 수정 후 다시 커밋하세요."
                )
            elif verdict.verdict == "REQUEST_CHANGES":
                logger.warning(f"git_commit_warning: project={project} verdict=REQUEST_CHANGES score={verdict.score}")
                # 경고 포함하여 커밋 진행
                _review_warning = f"⚠️ [코드 검수 경고] score={verdict.score:.2f} — {', '.join(verdict.issues[:3])}\n"
            else:
                _review_warning = ""
                logger.info(f"git_commit_review_passed: project={project} score={verdict.score:.2f}")
        else:
            _review_warning = ""
    except Exception as _review_err:
        # 검수 AI 실패 시 → 커밋 차단 (안전 우선)
        logger.error(f"git_commit_review_failed: project={project} error={_review_err}")
        return (
            f"[AI 코드 검수 불가 — 커밋 차단] {str(_review_err)[:100]}\n"
            f"LLM API 상태 확인 후 다시 시도하세요."
        )

    # shlex.quote()로 안전한 메시지 이스케이프
    safe_msg = shlex.quote(message[:200])
    result = await tool_run_remote_command(project, f"git commit -m {safe_msg}")
    return (_review_warning + result if _review_warning else result) + _gate_warning


async def tool_git_remote_push(project: str, branch: str = "") -> str:
    """원격 서버 git push (force push 차단). AI 코드 검수는 commit 단계에서 수행됨."""
    cmd = "git push"
    if branch:
        if not re.match(r'^[a-zA-Z0-9._/\-]+$', branch):
            return "[ERROR] 브랜치명에 허용되지 않는 문자"
        cmd += f" origin {branch}"
    return await tool_run_remote_command(project, cmd)


async def tool_git_remote_status(project: str) -> str:
    """원격 서버 git status."""
    return await tool_run_remote_command(project, "git status --short")


async def tool_git_remote_create_branch(project: str, branch_name: str) -> str:
    """원격 서버 새 브랜치 생성 및 체크아웃."""
    if not branch_name or not re.match(r'^[a-zA-Z0-9._/\-]+$', branch_name):
        return "[ERROR] 유효하지 않은 브랜치명"
    return await tool_run_remote_command(project, f"git checkout -b {branch_name}")


# ─── Pipeline Runner 도구 함수 ────────────────────────────────────────────────


async def tool_pipeline_c_status(job_id: str) -> str:
    """Pipeline Runner 상태 조회."""
    from app.services.pipeline_runner_service import get_pipeline_status, list_pipelines

    if not job_id:
        # 전체 목록
        jobs = await list_pipelines()
        if not jobs:
            return "실행 중인 Runner 작업이 없습니다."
        lines = ["[활성 Runner 작업 목록]"]
        for j in jobs:
            lines.append(
                f"  {j['job_id']} | {j['project']} | {j['phase']} | "
                f"{j['status']} | {j['elapsed_sec']}초 | {j['instruction'][:60]}"
            )
        return "\n".join(lines)

    result = await get_pipeline_status(job_id)
    if "error" in result:
        return f"[ERROR] {result['error']}"

    lines = [
        f"[Pipeline Runner 상태: {result['job_id']}]",
        f"프로젝트: {result['project']}",
        f"지시: {result.get('instruction', '')[:200]}",
        f"단계: {result['phase']}",
        f"검수 횟수: {result['cycle']}",
        f"상태: {result['status']}",
    ]
    if result.get("review_feedback"):
        lines.append(f"검수 결과: {result['review_feedback']}")
    if result.get("git_diff"):
        lines.append(f"\n[변경사항]\n{result['git_diff'][:1500]}")
    if result.get("logs"):
        lines.append("\n[최근 로그]")
        for log in result["logs"][-5:]:
            lines.append(f"  [{log.get('timestamp', '')[-8:]}] {log['phase']}: {log['message'][:150]}")

    if result["status"] == "awaiting_approval":
        lines.append(f"\n** CEO 승인 대기 중 **")
        lines.append(f"승인: pipeline_c_approve(job_id=\"{job_id}\", approved=true)")
        lines.append(f"거부: pipeline_c_approve(job_id=\"{job_id}\", approved=false, reason=\"사유\")")

    return "\n".join(lines)


async def tool_pipeline_c_approve(job_id: str, approved: bool, reason: str) -> str:
    """Pipeline Runner 승인/거부."""
    if not job_id:
        return "[ERROR] job_id 필수"

    from app.services.pipeline_runner_service import approve_pipeline, reject_pipeline

    if approved:
        result = await approve_pipeline(job_id)
        if "error" in result:
            return f"[ERROR] {result['error']}"
        return (
            f"[Pipeline Runner 배포 완료]\n"
            f"Job: {job_id}\n"
            f"결과: {result.get('summary', 'OK')}\n"
            f"Health: {result.get('health', 'N/A')[:200]}\n"
            f"에러: {result.get('errors', '없음')[:200]}"
        )
    else:
        result = await reject_pipeline(job_id, reason)
        if "error" in result:
            return f"[ERROR] {result['error']}"
        return f"[Pipeline Runner 거부] {result.get('message', '변경사항 원복됨')}"


async def tool_pipeline_c_cancel(job_id: str) -> str:
    """Pipeline Runner 강제 취소."""
    if not job_id:
        return "[ERROR] job_id 필수"
    from app.services.pipeline_runner_service import cancel_pipeline
    result = await cancel_pipeline(job_id)
    if "error" in result:
        return f"[ERROR] {result['error']}"
    return (
        f"[Pipeline Runner 취소 완료]\n"
        f"Job: {job_id}\n"
        f"Kill된 프로세스: {result.get('killed_pids', [])}\n"
        f"{result.get('message', '')}"
    )


async def tool_pipeline_c_retry(job_id: str) -> str:
    """에러/취소된 Pipeline Runner 재실행."""
    if not job_id:
        return "[ERROR] job_id 필수"
    from app.services.pipeline_runner_service import retry_pipeline
    result = await retry_pipeline(job_id)
    if "error" in result:
        return f"[ERROR] {result['error']}"
    return (
        f"[Pipeline Runner 재실행]\n"
        f"원본 Job: {job_id}\n"
        f"새 Job: {result['job_id']}\n"
        f"프로젝트: {result['project']}\n"
        f"{result.get('message', '')}\n\n"
        f"진행 확인: pipeline_c_status(job_id=\"{result['job_id']}\")"
    )


# ─── Browser 도구 함수 (AADS-159) ──────────────────────────────────────────────

def _browser_domain_ok(url: str) -> Optional[str]:
    """블랙리스트 보안 검사. 차단이면 에러 문자열, 통과이면 None."""
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        scheme = (parsed.scheme or "").lower()
        port = parsed.port
    except Exception:
        return "[접근 차단] URL 파싱 실패"
    if not hostname:
        return "[접근 차단] 호스트명이 없습니다"
    if scheme not in ("http", "https", ""):
        return f"[접근 차단] 허용되지 않은 프로토콜: {scheme}"
    if port and port in _BROWSER_BLOCKED_PORTS:
        return f"[접근 차단] 민감 포트 접근 불가: {port}"
    if hostname in _BROWSER_SAFE_HOSTS:
        return None
    if hostname in _BROWSER_BLOCKED_HOSTS:
        return f"[접근 차단] 보안 차단 호스트: {hostname}"
    try:
        addr = _ipaddress.ip_address(hostname)
        for net in _BROWSER_PRIVATE_NETWORKS:
            if addr in net:
                return f"[접근 차단] 내부 네트워크 접근 불가: {hostname}"
    except ValueError:
        pass
    return None


async def _acquire_pw_context(
    browser_session_id: str = "",
    browser_work_key: str = "",
    url: str = "about:blank",
    prefer_headless: bool = True,
    browser_lane: str = "",
    tenant_id: str = "",
) -> Tuple[Any, Optional[str]]:
    """Playwright 컨텍스트 싱글턴 취득. 실패 시 (None, 에러메시지).

    기본은 서버 Playwright(headless)다. ``browser_work_key`` 는 서버 세션을
    묶는 키일 뿐 PC Agent 선택 신호가 아니다 — PC Agent 는 호출마다
    ``browser_session_id`` 를 명시하거나 ``browser_lane="pc"`` 를 줄 때만 쓴다
    (정책: "일반 사이트는 서버 Playwright 1순위, PC Agent는 로컬 PC 필수 작업만").
    """
    from app.browser_bridge.aads_adapter import acquire_browser_context
    from app.browser_bridge.aads_adapter import normalize_browser_lane

    # Some ToolExecutor read-only methods forward only the bound chat, even in MCP.
    if not tenant_id and (browser_session_id or normalize_browser_lane(browser_lane) == "pc"):
        from app.services.tool_executor import current_chat_session_id, resolve_bound_tenant_id

        if current_chat_session_id.get(""):
            tenant_id = await resolve_bound_tenant_id()

    return await acquire_browser_context(
        browser_session_id=browser_session_id or None,
        browser_work_key=browser_work_key or None,
        url=url or "about:blank",
        prefer_headless=prefer_headless,
        browser_lane=browser_lane or "server",
        tenant_id=tenant_id,
    )


def _pc_agent_deadline(fn: Callable[..., Any]) -> Callable[..., Any]:
    """PC Agent 경로(session_id 명시 또는 lane=pc)의 도구 1회 호출 총 대기를 제한한다."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        from app.browser_bridge.aads_adapter import normalize_browser_lane, run_with_pc_agent_deadline

        arguments = sig.bind_partial(*args, **kwargs).arguments
        uses_pc = bool(arguments.get("browser_session_id")) or (
            normalize_browser_lane(arguments.get("browser_lane")) == "pc"
        )
        if not uses_pc:
            return await fn(*args, **kwargs)
        return await run_with_pc_agent_deadline(fn(*args, **kwargs), stage=fn.__name__)

    return wrapper


async def _current_page(ctx: Any) -> Any:
    """현재(최신) 페이지 반환. 없으면 새 페이지 생성."""
    pages = ctx.pages
    return pages[-1] if pages else await ctx.new_page()


def _browser_file_paths(file_paths: Any = None, file_path: str = "") -> list[str]:
    raw = file_paths if isinstance(file_paths, list) else []
    if not raw and file_paths:
        raw = [file_paths]
    if file_path:
        raw.append(file_path)
    return [str(path).strip() for path in raw if str(path or "").strip()]


async def _get_or_create_browser_context() -> Any:
    """Compatibility shim for older E2E credential-vault code."""
    ctx, err = await _acquire_pw_context()
    if err:
        raise RuntimeError(err)
    return ctx


def _snapshot_to_text(node: Dict, depth: int = 0) -> str:
    """접근성 트리 노드를 들여쓰기 텍스트로 변환."""
    indent = "  " * depth
    role = node.get("role", "")
    name = node.get("name", "")
    value = node.get("value", "")
    line = f"{indent}[{role}]{(' ' + name) if name else ''}{(' = ' + str(value)) if value else ''}"
    child_lines = "\n".join(
        _snapshot_to_text(c, depth + 1) for c in node.get("children", [])
    )
    return line + ("\n" + child_lines if child_lines else "")


async def _ensure_aads_auth(page: Any, tenant_id: str = "") -> None:
    """AADS 대시보드 인증 토큰 자동 주입 — vault 우선, 서버 토큰 폴백."""
    # 1순위: Credential Vault에서 AADS 자격증명으로 API 로그인 → 토큰 주입
    try:
        if not tenant_id:
            raise ValueError("tenant_id_required")
        from app.core.credential_vault import list_credentials, get_credential, _api_token_inject
        creds = await list_credentials(project="AADS", include_secrets=False, tenant_id=tenant_id)
        if creds:
            full_cred = await get_credential(creds[0]["id"], include_secrets=True, tenant_id=tenant_id)
            if full_cred:
                ok = await _api_token_inject(page, full_cred, {
                    "api_url": "https://aads.newtalk.kr/api/v1/auth/login",
                    "storage_key": "aads_token",
                    "redirect_url": "",
                })
                if ok:
                    logger.info("_ensure_aads_auth: vault token inject success")
                    return
    except Exception as e:
        logger.warning("_ensure_aads_auth vault path failed: %s", e)

    # 2순위: 서버 내부 토큰 생성 (browser-agent)
    try:
        from app.auth import create_token
        token = create_token(user_id="browser-agent", email="ceo@aads.dev")
        await page.evaluate(f"""() => {{
            localStorage.setItem('aads_token', '{token}');
            document.cookie = 'aads_token={token}; path=/; max-age=604800; SameSite=Lax';
        }}""")
        logger.info("_ensure_aads_auth: server token inject success")
    except Exception as e:
        logger.warning("_ensure_aads_auth server token failed: %s", e)


async def _do_aads_login(page: Any, tenant_id: str = "") -> None:
    """AADS 대시보드 로그인 — API 토큰 주입 우선, 폼 fill 폴백."""
    # 1순위: 토큰 직접 주입 (React 폼 fill 문제 우회)
    await _ensure_aads_auth(page, tenant_id=tenant_id)

    # 토큰 주입 성공 여부 확인
    try:
        has_token = await page.evaluate("() => !!localStorage.getItem('aads_token')")
        if has_token:
            return
    except Exception:
        pass

    # 2순위: 폼 fill 폴백 (non-React 앱 또는 토큰 주입 실패 시)
    import os
    email = os.getenv("AADS_ADMIN_EMAIL", "admin@aads.dev")
    password = os.getenv("AADS_ADMIN_PASSWORD", "")
    if not password:
        return

    email_input = page.locator("input").first
    await email_input.clear(timeout=5000)
    await email_input.fill(email, timeout=5000)
    pw_input = page.locator("input[type='password']").first
    await pw_input.fill(password, timeout=5000)
    login_btn = page.locator("button:has-text('로그인')").first
    await login_btn.click(timeout=5000)
    await page.wait_for_timeout(3000)


async def _apply_aads_e2e_url(page: Any, e2e_url: str) -> str:
    """Apply an AADS E2E token without exposing it in browser history."""
    from urllib.parse import parse_qs, urljoin, urlparse

    parsed = urlparse(e2e_url)
    params = parse_qs(parsed.query)
    token = str((params.get("token") or [""])[0]).strip()
    redirect = str((params.get("redirect") or ["/"])[0]).strip() or "/"
    if not token:
        raise ValueError("AADS E2E token missing")

    origin = f"{parsed.scheme}://{parsed.netloc}"
    await page.goto(f"{origin}/e2e-auth.html", wait_until="domcontentloaded")
    await page.evaluate(
        """(token) => {
            localStorage.setItem('aads_token', token);
            document.cookie = 'aads_token=' + token + '; path=/; max-age=604800; SameSite=Lax';
        }""",
        token,
    )
    target_url = urljoin(f"{origin}/", redirect)
    await page.goto(target_url, wait_until="domcontentloaded")
    return target_url


async def _login_with_agent_vault_credential(
    page: Any,
    credential: dict[str, Any],
    url: str,
    tenant_id: str,
    browser_work_key: str = "",
) -> bool:
    """Use a resolved Agent Vault credential for token or form login."""
    if not tenant_id or not credential:
        return False
    origin = str(credential.get("origin") or "").rstrip("/")
    username = str(credential.get("username") or "")
    password = str(credential.get("password") or "")
    work_key = str(browser_work_key or credential.get("work_key") or "")
    if not origin or not username or not password:
        return False
    try:
        from app.services.agent_vault_service import mark_agent_credential_used

        parsed = urlparse(url or origin)
        target_url = url if parsed.scheme and parsed.netloc else origin
        origin_parsed = urlparse(origin)
        if origin_parsed.netloc in _AGENT_VAULT_API_LOGIN_TARGETS:
            ok = await _inject_agent_vault_api_login_token(
                page,
                credential=credential,
                origin=origin,
                target_url=target_url,
                tenant_id=tenant_id,
                work_key=work_key,
            )
            if ok:
                return True
        if parsed.netloc == "aads.newtalk.kr":
            from app.core.credential_vault import _api_token_inject

            redirect_url = target_url
            if parsed.path.rstrip("/") in ("", "/", "/login"):
                redirect_url = f"{origin}/chat"
            ok = await _api_token_inject(
                page,
                {
                    "id": credential["id"],
                    "tenant_id": tenant_id,
                    "login_url": f"{origin}/login",
                    "username": username,
                    "password": password,
                },
                {
                    "api_url": f"{origin}/api/v1/auth/login",
                    "storage_key": "aads_token",
                    "redirect_url": redirect_url,
                },
            )
            if ok:
                await mark_agent_credential_used(
                    tenant_id=tenant_id,
                    credential_id=str(credential["id"]),
                    work_key=work_key,
                    origin=origin,
                    details={"method": "api_token_inject", "target_url": target_url},
                )
                logger.info("agent_vault_aads_token_inject_success origin=%s", origin)
                return True

        current_url = str(getattr(page, "url", "") or "")
        current = urlparse(current_url)
        login_url = current_url
        if current.netloc != origin_parsed.netloc:
            login_url = f"{origin}/login" if origin_parsed.netloc.endswith("newtalk.kr") else origin
            await page.goto(login_url, wait_until="domcontentloaded", timeout=15000)

        email_input = page.locator(
            "input[type='email'], input[name='email'], input[name='username'], "
            "input[name='login'], input#email, input#username, input#login, input[type='text']"
        ).first
        await email_input.clear(timeout=5000)
        await email_input.fill(username, timeout=5000)
        pw_input = page.locator("input[type='password']").first
        await pw_input.fill(password, timeout=5000)
        login_btn = page.locator(
            "button[type='submit'], input[type='submit'], button:has-text('로그인'), "
            "button:has-text('Login'), button:has-text('Sign in'), a:has-text('로그인')"
        ).first
        await login_btn.click(timeout=5000)
        await page.wait_for_timeout(3000)
        from app.core.credential_vault import login_session_completed

        if not await login_session_completed(page, login_url):
            return False
        await mark_agent_credential_used(
            tenant_id=tenant_id,
            credential_id=str(credential["id"]),
            work_key=work_key,
            origin=origin,
            details={"method": "form_login", "target_url": target_url},
        )
        logger.info("agent_vault_form_login_submitted origin=%s work_key=%s", origin, browser_work_key)
        return True
    except Exception as exc:
        logger.warning("agent_vault_login_failed: %s", exc)
        return False


def _agent_vault_return_path(target_url: str, default_path: str) -> str:
    parsed = urlparse(target_url or "")
    path = parsed.path or "/"
    if path in {"/", "/login", "/auth/login", "/auth/callback"}:
        return default_path
    if not path.startswith("/") or path.startswith("//"):
        return default_path
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if parsed.fragment:
        path = f"{path}#{parsed.fragment}"
    return path


async def _agent_vault_api_login(
    *,
    origin: str,
    username: str,
    password: str,
) -> tuple[int, dict[str, Any]]:
    import aiohttp

    parsed = urlparse(origin)
    target = _AGENT_VAULT_API_LOGIN_TARGETS.get(parsed.netloc)
    if not target:
        return 0, {}
    api_url = f"{origin.rstrip('/')}{target['api_path']}"
    identity_field = str(target.get("identity_field") or "email")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.post(
            api_url,
            json={identity_field: username, "password": password},
            ssl=False,
        ) as response:
            data: dict[str, Any] = {}
            if response.status == 200:
                try:
                    parsed_json = await response.json(content_type=None)
                    if isinstance(parsed_json, dict):
                        data = parsed_json
                except Exception:
                    data = {}
            return int(response.status), data


async def _resolve_login_test_credential_id(credential_id: str, tenant_id: str) -> tuple[str, str]:
    """Resolve a full UUID or a unique UI-style UUID prefix within one tenant."""
    raw_id = str(credential_id or "").strip().lower()
    try:
        return str(uuid.UUID(raw_id)), ""
    except (TypeError, ValueError, AttributeError):
        pass

    if not re.fullmatch(r"[0-9a-f]{8,32}", raw_id):
        return "", "INVALID_CREDENTIAL_ID"
    if not tenant_id:
        return "", "TENANT_SCOPE_REQUIRED"

    from app.core.db_pool import get_pool

    rows = await get_pool().fetch(
        """
        SELECT id::text AS id
          FROM e2e_credentials
         WHERE tenant_id = $1 AND is_active = TRUE AND id::text LIKE $2
        UNION ALL
        SELECT id::text AS id
          FROM agent_vault_credentials
         WHERE tenant_id = $1 AND is_active = TRUE AND id::text LIKE $2
        LIMIT 3
        """,
        uuid.UUID(str(tenant_id)),
        f"{raw_id}%",
    )
    matches = sorted({str(row["id"]) for row in rows})
    if len(matches) == 1:
        return matches[0], ""
    if not matches:
        return "", "CREDENTIAL_NOT_FOUND"
    return "", "AMBIGUOUS_CREDENTIAL_ID"


async def _inject_agent_vault_api_login_token(
    page: Any,
    *,
    credential: dict[str, Any],
    origin: str,
    target_url: str,
    tenant_id: str,
    work_key: str,
) -> bool:
    from app.core.credential_vault import login_session_completed
    from app.services.agent_vault_service import mark_agent_credential_used

    target = _AGENT_VAULT_API_LOGIN_TARGETS.get(urlparse(origin).netloc)
    if not target:
        return False

    status, data = await _agent_vault_api_login(
        origin=origin,
        username=str(credential.get("username") or ""),
        password=str(credential.get("password") or ""),
    )
    token = str(data.get(str(target["token_field"])) or "")
    if status != 200 or not token:
        logger.warning("agent_vault_api_token_login_failed origin=%s status=%s", origin, status)
        return False

    origin_clean = origin.rstrip("/")
    return_path = _agent_vault_return_path(target_url, str(target["default_return_path"]))
    login_path = str(target.get("login_path") or "/login")
    await page.goto(f"{origin_clean}{login_path}", wait_until="domcontentloaded", timeout=15000)
    await page.evaluate(
        """({ token, storageKeys, cookieNames }) => {
            for (const key of storageKeys) {
                window.localStorage.setItem(key, token);
            }
            const secure = window.location.protocol === "https:" ? "; Secure" : "";
            for (const name of cookieNames) {
                document.cookie = `${name}=${encodeURIComponent(token)}; path=/; max-age=86400; SameSite=Lax${secure}`;
            }
        }""",
        {
            "token": token,
            "storageKeys": list(target.get("storage_keys") or ("token",)),
            "cookieNames": list(target.get("cookie_names") or ("token",)),
        },
    )
    await page.goto(f"{origin_clean}{return_path}", wait_until="domcontentloaded", timeout=15000)
    await page.wait_for_timeout(1500)
    if not await login_session_completed(page, f"{origin_clean}{login_path}"):
        return False
    await mark_agent_credential_used(
        tenant_id=tenant_id,
        credential_id=str(credential["id"]),
        work_key=work_key,
        origin=origin,
        details={"method": "api_token_direct_inject", "target_url": target_url, "return_path": return_path},
    )
    logger.info("agent_vault_api_token_direct_inject_success origin=%s work_key=%s", origin, work_key)
    return True


async def _agent_vault_login(page: Any, url: str, tenant_id: str = "", browser_work_key: str = "") -> bool:
    """Use Agent Vault password-manager credentials for a visible login form."""
    if not tenant_id:
        return False
    try:
        from app.services.agent_vault_service import get_agent_credential_for_url

        cred = await get_agent_credential_for_url(
            tenant_id=tenant_id,
            url=url,
            work_key=browser_work_key or None,
            user_id="browser-e2e",
        )
        if not cred:
            return False
        return await _login_with_agent_vault_credential(
            page,
            cred,
            url,
            tenant_id=tenant_id,
            browser_work_key=browser_work_key,
        )
    except Exception as exc:
        logger.warning("agent_vault_login_failed: %s", exc)
        return False


async def _pre_inject_vault_token(
    page: Any,
    url: str,
    tenant_id: str = "",
    browser_work_key: str = "",
) -> bool:
    """대상 URL의 도메인에 매칭되는 vault 자격증명으로 사전 토큰 주입.

    React/Next.js 앱은 URL 리다이렉트 없이 클라이언트에서 로그인 폼을 렌더링하므로,
    페이지 이동 전에 토큰을 주입해야 인증된 화면이 즉시 렌더링된다.
    """
    candidates: list[str] = []
    for candidate in (url, str(getattr(page, "url", "") or "")):
        parsed = urlparse(candidate or "")
        if parsed.scheme and parsed.netloc and candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates or [url]:
        if await _agent_vault_login(page, candidate, tenant_id=tenant_id, browser_work_key=browser_work_key):
            return True
    try:
        if not tenant_id:
            raise ValueError("tenant_id_required")
        from app.core.credential_vault import list_credentials, get_credential, _api_token_inject
        target_netlocs = {urlparse(candidate).netloc for candidate in candidates if urlparse(candidate).netloc}
        creds = await list_credentials(include_secrets=False, tenant_id=tenant_id)
        for c in creds:
            c_login_url = c.get("login_url", "") or ""
            if not c_login_url:
                continue
            c_netloc = urlparse(c_login_url).netloc
            if c_netloc and c_netloc in target_netlocs:
                full_cred = await get_credential(c["id"], include_secrets=True, tenant_id=tenant_id)
                if not full_cred:
                    continue
                steps = full_cred.get("login_steps", [])
                inject_step = None
                for s in steps:
                    if s.get("action") == "api_token_inject":
                        inject_step = s
                        break
                if inject_step:
                    ok = await _api_token_inject(page, full_cred, inject_step)
                    if ok:
                        logger.info("pre_inject_vault_token: success for %s", c_netloc)
                        return True
                else:
                    from app.core.credential_vault import _api_token_inject as _inject
                    ok = await _inject(page, full_cred, {})
                    if ok:
                        logger.info("pre_inject_vault_token: default inject for %s", c_netloc)
                        return True
    except Exception as e:
        logger.warning("pre_inject_vault_token failed: %s", e, exc_info=True)
    return False


@_pc_agent_deadline
async def tool_browser_navigate(
    url: str,
    browser_session_id: str = "",
    browser_work_key: str = "",
    tenant_id: str = "",
    browser_lane: str = "",
) -> str:
    """브라우저로 URL 이동 (도메인 화이트리스트 검사 포함)."""
    blocked = _browser_domain_ok(url)
    if blocked:
        return blocked
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, url, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        dedicated_session = bool(browser_session_id or browser_work_key)
        # 탭 누수 방지. 예전에는 _BROWSER_MAX_TABS 에 닿을 때까지 호출마다
        # new_page() 를 했고, 연 탭을 닫는 경로가 어디에도 없었다. 탐색이
        # 타임아웃으로 실패해 재시도할수록 빈 탭만 쌓였다(2026-09-17 실측).
        # 살아 있는 탭이 있으면 마지막 것을 재사용하고, 상한을 넘긴 옛 탭은 닫는다.
        pages = [p for p in ctx.pages if not p.is_closed()]
        opened_here = False
        if pages:
            page = pages[-1]
            for stale in pages[:-_BROWSER_MAX_TABS]:
                try:
                    await stale.close()
                except Exception:
                    pass
        else:
            page = await ctx.new_page()
            opened_here = True

        try:
            await page.goto(url, timeout=_BROWSER_TIMEOUT_MS, wait_until="domcontentloaded")
        except Exception:
            # 실패한 탐색이 빈 탭을 남기지 않게 한다.
            if opened_here:
                try:
                    await page.close()
                except Exception:
                    pass
            raise

        # 로그인 폼 감지 + Vault 자동 로그인. 도메인 종류나 /login 직접 진입 여부와 무관하게 적용한다.
        if dedicated_session and tenant_id:
            try:
                _has_login_form = await page.evaluate("""() => {
                    const pwInput = document.querySelector("input[type='password']");
                    const buttonText = Array.from(document.querySelectorAll("button,input[type='submit'],a"))
                      .map((el) => (el.textContent || el.value || "").trim())
                      .join(" ");
                    return Boolean(pwInput) || /로그인|Login|Sign in/i.test(buttonText);
                }""")
                logger.info("e2e_login_form_detected=%s url=%s", _has_login_form, url)
                if _has_login_form:
                    injected = await _pre_inject_vault_token(
                        page,
                        url,
                        tenant_id=tenant_id,
                        browser_work_key=browser_work_key,
                    )
                    logger.info("e2e_pre_inject_result=%s url=%s", injected, url)
                    if injected:
                        await page.goto(url, timeout=_BROWSER_TIMEOUT_MS, wait_until="domcontentloaded")
            except Exception as pre_err:
                logger.warning("post-load token inject failed: %s", pre_err, exc_info=True)

        # 서버 리다이렉트 기반 자동 로그인 (URL이 /login으로 변경된 경우)
        if tenant_id and "/login" in page.url and "/login" not in url and "newtalk.kr" in url:
            try:
                await _do_aads_login(page, tenant_id=tenant_id)
                await page.goto(url, timeout=_BROWSER_TIMEOUT_MS, wait_until="domcontentloaded")
            except Exception as login_err:
                logger.warning(f"browser auto-login failed: {login_err}")

        # Vault 자동 로그인: /login, /signin, /auth 리다이렉트 감지
        _login_patterns = ("/login", "/signin", "/auth")
        _cur = page.url
        if tenant_id and any(p in _cur for p in _login_patterns) and not any(p in url for p in _login_patterns):
            try:
                from app.core.credential_vault import list_credentials, get_credential, execute_login_steps
                injected = await _pre_inject_vault_token(
                    page,
                    url,
                    tenant_id=tenant_id,
                    browser_work_key=browser_work_key,
                )
                if injected:
                    await page.goto(url, timeout=_BROWSER_TIMEOUT_MS, wait_until="domcontentloaded")
                    title = await page.title()
                    return f"[탐색 완료]\n제목: {title}\nURL: {page.url}"
                if not tenant_id:
                    raise ValueError("tenant_id_required")
                creds = await list_credentials(include_secrets=False, tenant_id=tenant_id)
                matched = None
                for c in creds:
                    c_login_url = c.get("login_url", "") or ""
                    if c_login_url and (c_login_url in _cur or urlparse(c_login_url).netloc == urlparse(_cur).netloc):
                        matched = c
                        break
                if matched:
                    full_cred = await get_credential(matched["id"], include_secrets=True, tenant_id=tenant_id)
                    if full_cred:
                        await execute_login_steps(page, full_cred)
                        await page.goto(url, timeout=_BROWSER_TIMEOUT_MS, wait_until="domcontentloaded")
                        logger.info("vault_auto_login service=%s", matched.get("service"))
                else:
                    logger.info("vault_no_matching_credential url=%s", _cur)
            except Exception as vault_err:
                logger.warning("vault auto-login failed: %s", vault_err)

        from app.browser_bridge.pc_agent_budget import PcAgentDeadlineExceeded

        eval_skipped = str(getattr(page, "eval_skipped_reason", "") or "")
        title = ""
        if not eval_skipped:
            try:
                title = await page.title()
            except PcAgentDeadlineExceeded as exc:
                eval_skipped = str(exc)
        summary = f"[탐색 완료]\n제목: {title}\nURL: {page.url}"
        if eval_skipped:
            summary += f"\n[참고] 이동은 성공했으나 후속 browser_eval 은 실행하지 않았습니다: {eval_skipped}"
        return summary
    except Exception as e:
        return f"[ERROR] 브라우저 탐색 실패: {e}"


async def tool_browser_connect(
    action: str = "status",
    session_id: str = "",
    label: str = "CEO local Chrome",
    agent_id: str = "",
    url: str = "about:blank",
    preferred_port: int | None = None,
    activate: bool = False,
    work_key: str = "",
    tenant_id: str = "",  # [AADS-PC-FIX-2] AADS 인증 세션 자동 복구용
) -> str:
    """Browser Bridge pairing/status/session selection."""
    from app.browser_bridge.aads_adapter import create_pairing_instructions
    from app.browser_bridge.service import get_browser_bridge_service

    service = get_browser_bridge_service()
    action = (action or "status").strip().lower()

    try:
        if action == "create_pairing":
            return create_pairing_instructions(label=label or "CEO local Chrome")
        if action == "select":
            if not session_id:
                return "[ERROR] session_id 필수"
            from app.browser_bridge.aads_adapter import claim_bridge_session
            selected = service.sessions.get(session_id)
            if selected is None:
                return "[ERROR] bridge_session_owner_unverified"
            error = claim_bridge_session(selected, tenant_id=tenant_id)
            if error:
                return f"[ERROR] {error}"
            selected = service.select_session(session_id)
            return f"[Browser Bridge 선택 완료]\nsession_id: {selected.session_id}\nlabel: {selected.label}"
        if action == "ensure_pc_cdp":
            session = await service.ensure_pc_agent_cdp_session(
                agent_id=agent_id or "",
                label=label or "PC Agent Chrome",
                url=url or "about:blank",
                preferred_port=preferred_port,
                activate=bool(activate),
                work_key=work_key or "",
            )
            from app.browser_bridge.aads_adapter import claim_bridge_session
            error = claim_bridge_session(session, tenant_id=tenant_id, issue=True, registry=service.sessions)
            if error:
                return f"[ERROR] {error}"
            endpoint = session.endpoint.public_dict()
            metadata = endpoint.get("metadata", {})

            # [AADS-PC-FIX-2] AADS URL이면 E2E 로그인으로 인증 세션 자동 복구
            auth_note = ""
            if tenant_id and url and "aads.newtalk.kr" in url:
                try:
                    from urllib.parse import urlparse as _urlparse
                    _parsed = _urlparse(url)
                    _redirect = _parsed.path
                    if _parsed.query:
                        _redirect += "?" + _parsed.query
                    if _parsed.fragment:
                        _redirect += "#" + _parsed.fragment
                    _e2e_text = await tool_get_e2e_login_url(
                        project="AADS",
                        redirect=_redirect,
                        tenant_id=tenant_id,
                    )
                    _e2e_url = ""
                    for _line in _e2e_text.split("\n"):
                        _line = _line.strip()
                        if _line.startswith("https://") and "e2e-auth" in _line:
                            _e2e_url = _line
                            break
                    if _e2e_url:
                        _ctx, _ctx_err = await service.acquire_playwright_context(
                            session_id=session.session_id
                        )
                        if _ctx and not _ctx_err:
                            _page = await _ctx.new_page()
                            _target_url = await _apply_aads_e2e_url(_page, _e2e_url)
                            auth_note = (
                                "\naads_auth: 인증 세션 복구 완료 "
                                f"(직접 토큰 주입, target={_target_url})"
                            )
                        else:
                            auth_note = f"\naads_auth: 컨텍스트 오류 — {_ctx_err}"
                    else:
                        auth_note = f"\naads_auth: E2E URL 추출 실패 — {_e2e_text[:120]}"
                except Exception as _auth_exc:
                    auth_note = f"\naads_auth: 인증 주입 실패 — {_auth_exc}"

            return (
                "[Browser Bridge PC Agent CDP 준비 완료]\n"
                f"session_id: {session.session_id}\n"
                f"label: {session.label}\n"
                f"agent_id: {metadata.get('agent_id')}\n"
                f"port: {metadata.get('port')}\n"
                f"kind: {endpoint.get('kind')}\n"
                "사용: browser_* 도구에 browser_session_id를 지정하세요."
                + auth_note
            )
        if action == "ensure_work_session":
            if not work_key:
                return "[ERROR] work_key 필수"
            session = await service.ensure_work_session(
                work_key=work_key,
                label=label or "",
                agent_id=agent_id or "",
                url=url or "about:blank",
                preferred_port=preferred_port,
            )
            from app.browser_bridge.aads_adapter import claim_bridge_session
            error = claim_bridge_session(session, tenant_id=tenant_id, issue=True, registry=service.sessions)
            if error:
                return f"[ERROR] {error}"
            endpoint = session.endpoint.public_dict()
            metadata = endpoint.get("metadata", {})
            return (
                "[Browser Bridge 업무 세션 준비 완료]\n"
                f"work_key: {session.work_key}\n"
                f"session_id: {session.session_id}\n"
                f"label: {session.label}\n"
                f"agent_id: {metadata.get('agent_id')}\n"
                f"port: {metadata.get('port')}\n"
                f"kind: {endpoint.get('kind')}\n"
                f"protected: {session.protected}\n"
                "사용: browser_* 도구에 browser_work_key를 지정하세요."
            )
        if action != "status":
            return f"[ERROR] 지원하지 않는 action: {action}"

        status = service.work_session_status()
        sessions = list(status["sessions"])
        active = service.active_session()
        lines = ["[Browser Bridge 상태]"]
        lines.append(f"active_session: {active.session_id if active else '(없음)'}")
        lines.append(f"sessions: {len(sessions)}")
        lines.append("parallel_hint: browser_* 도구에 browser_work_key 또는 browser_session_id를 지정하면 active 세션을 바꾸지 않고 해당 세션에서 실행됩니다.")
        for item in sessions[:10]:
            endpoint = item.get("endpoint", {})
            marker = "*" if item.get("active") else "-"
            lines.append(
                f"  {marker} {item['session_id']} {item['label']} "
                f"work_key={item.get('work_key')} protected={item.get('protected')} "
                f"kind={endpoint.get('kind')} storage={item.get('has_storage_state')} "
                f"leased={item.get('leased')} last_used={item.get('last_used_at')}"
            )
        if not sessions:
            lines.append("연결이 필요하면 browser_connect(action='create_pairing')을 사용하세요.")
        return "\n".join(lines)
    except Exception as e:
        return f"[ERROR] Browser Bridge 처리 실패: {e}"


_PASSWORD_NAME_RE = re.compile(
    r"password|passwd|비밀번호|패스워드|암호|(?<![a-z])pw(?:d)?(?![a-z])", re.IGNORECASE
)
_ARIA_TEXTBOX_RE = re.compile(r'^(?P<indent>\s*-\s+)textbox(?P<rest>.*)$')
_ARIA_NAME_RE = re.compile(r'^\s+"(?P<name>(?:[^"\\]|\\.)*)"')
_ARIA_ATTRS_RE = re.compile(r'^(?:\s+\[[^\]]*\])*')

_PASSWORD_FIELDS_JS = """() => {
    const norm = (t) => (t || '').replace(/\\s+/g, ' ').trim();
    const nameOf = (el) => {
        let n = norm(el.getAttribute('aria-label'));
        if (n) return n;
        const lb = el.getAttribute('aria-labelledby');
        if (lb) {
            n = norm(lb.split(/\\s+/).map((id) => {
                const r = document.getElementById(id);
                return r ? r.textContent : '';
            }).join(' '));
            if (n) return n;
        }
        if (el.labels && el.labels.length) {
            n = norm(Array.from(el.labels).map((l) => l.textContent).join(' '));
            if (n) return n;
        }
        return norm(el.getAttribute('title')) || norm(el.getAttribute('placeholder'));
    };
    const sel = 'input[type="password"], input[autocomplete="current-password"], input[autocomplete="new-password"]';
    return Array.from(document.querySelectorAll(sel)).map((el) => ({
        name: nameOf(el),
        filled: (el.value || '').length > 0,
    }));
}"""

_DOM_FALLBACK_JS = """() => {
    const items = [];
    const els = document.querySelectorAll(
        'button, a, input, select, textarea, h1, h2, h3, h4, [role], label, nav, header, footer, main, aside'
    );
    for (const el of els) {
        const tag = el.tagName.toLowerCase();
        const role = el.getAttribute('role') || '';
        const type = (el.getAttribute('type') || '').toLowerCase();
        const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
        const secret = type === 'password' || ac === 'current-password' || ac === 'new-password';
        const text = secret ? '' : (el.textContent || '').trim().substring(0, 100);
        const placeholder = el.getAttribute('placeholder') || '';
        const href = el.getAttribute('href') || '';
        if (text || placeholder) {
            items.push({tag, role, text, placeholder, type, href, secret});
        }
        if (items.length >= 200) break;
    }
    return items;
}"""


def _norm_aria_name(name: str) -> str:
    return " ".join(name.replace('\\"', '"').replace("\\\\", "\\").split()).casefold()


def _mask_password_fields_in_aria(snapshot_text: str, password_field_names=()) -> str:
    """aria snapshot 의 비밀번호 textbox 값을 [filled]/[empty] 로 치환한다.

    password_field_names: 비밀번호 칸의 accessible name 목록, 또는 {name: filled} 매핑.
    이름 패턴(password/비밀번호/...)에 걸리는 textbox 도 fail-closed 로 가린다.
    """
    if not snapshot_text:
        return snapshot_text
    if isinstance(password_field_names, dict):
        known = {_norm_aria_name(str(k)): bool(v) for k, v in password_field_names.items()}
    else:
        known = {_norm_aria_name(str(n)): False for n in (password_field_names or ())}

    out: List[str] = []
    for line in snapshot_text.split("\n"):
        m = _ARIA_TEXTBOX_RE.match(line)
        if not m:
            out.append(line)
            continue
        rest = m.group("rest")
        nm = _ARIA_NAME_RE.match(rest)
        raw_name = nm.group("name") if nm else ""
        after_name = rest[nm.end():] if nm else rest
        am = _ARIA_ATTRS_RE.match(after_name)
        attrs = am.group(0)
        tail = after_name[am.end():]

        norm_name = _norm_aria_name(raw_name)
        is_password = norm_name in known or bool(_PASSWORD_NAME_RE.search(raw_name))
        if not is_password:
            out.append(line)
            continue

        if tail.startswith(":"):
            has_value = bool(tail[1:].strip())
        elif tail.strip():
            # 구조를 해석하지 못한 줄: 값이 있다고 보고 가린다.
            has_value = True
        else:
            has_value = False
        filled = has_value or known.get(norm_name, False)
        name_part = f' "{raw_name}"' if nm else ""
        out.append(f"{m.group('indent')}textbox{name_part}{attrs}: {'[filled]' if filled else '[empty]'}")
    return "\n".join(out)


def _format_dom_fallback(elements: List[Dict[str, Any]], url: str, title: str) -> str:
    """aria snapshot 실패 시 DOM 추출 결과 포맷. 비밀번호 칸의 text/value 는 절대 넣지 않는다."""
    lines = [f"[UI 요소 추출 — {url}]", f"제목: {title}", ""]
    for el in elements:
        secret = bool(el.get("secret")) or str(el.get("type", "")).lower() == "password"
        parts = [f"<{el['tag']}>"]
        if el.get("role"):
            parts.append(f"role={el['role']}")
        if el.get("type"):
            parts.append(f"type={el['type']}")
        if el.get("text") and not secret:
            parts.append(f"'{el['text'][:80]}'")
        if el.get("placeholder"):
            parts.append(f"placeholder='{el['placeholder']}'")
        if el.get("href"):
            parts.append(f"href={el['href'][:80]}")
        lines.append("  " + " ".join(parts))
    return "\n".join(lines)


_NAVIGATION_RACE_RE = re.compile(
    r"execution context was destroyed|most likely because of a navigation|frame was detached|cannot find context",
    re.IGNORECASE,
)
_SNAPSHOT_READ_ATTEMPTS = 3
_SNAPSHOT_RETRY_SECONDS = 0.4


def _is_pc_agent_page(page: Any) -> bool:
    from app.browser_bridge.service import _LocalAgentPage

    return isinstance(page, _LocalAgentPage)


def _format_page_observation(obs: Dict[str, Any]) -> str:
    """PC 레인 관측(href + 본문 + 컨트롤 상태)을 텍스트로 만든다. ARIA 트리가 아님을 머리말에 밝힌다."""
    try:
        from app.services.llmops_store import mask_secrets
    except Exception:  # noqa: BLE001
        def mask_secrets(text: str) -> str:  # type: ignore[misc]
            return text

    href = str(obs.get("href") or "")
    lines = [
        f"[페이지 관측 — {href}]",
        f"URL: {href}",
        f"제목: {str(obs.get('title') or '')[:200]}",
        f"탭: target_id={obs.get('target_id') or '(미확정)'} | readyState={obs.get('ready') or '?'}"
        f" | 안정={'예' if obs.get('stable', True) else '아니오(문서 로딩 중)'} | 읽기 시도={obs.get('attempts', 1)}",
        "※ 본문 텍스트와 컨트롤 상태 요약이며 ARIA 접근성 트리가 아닙니다. 비밀번호 칸 값은 읽지 않습니다.",
    ]
    controls = obs.get("controls") or []
    if controls:
        lines.append(f"\n[컨트롤 {len(controls)}개]")
        for item in controls:
            label = item.get("role") or item.get("tag") or "?"
            if item.get("type"):
                label = f"{label}:{item['type']}"
            parts = [f"- {label}"]
            if item.get("name") and not item.get("secret"):
                parts.append(f'"{mask_secrets(str(item["name"]))}"')
            elif item.get("secret"):
                parts.append("[filled]" if item.get("filled") else "[empty]")
            for key in ("checked", "selected", "expanded"):
                if key in item:
                    parts.append(f"{key}={'true' if item[key] else 'false'}")
            if item.get("selected_option"):
                parts.append(f'option="{mask_secrets(str(item["selected_option"]))}"')
            if item.get("disabled"):
                parts.append("disabled")
            lines.append("  " + " ".join(parts))
    dialogs = obs.get("dialogs") or []
    if dialogs:
        lines.append(f"\n[열린 대화상자 {len(dialogs)}개]")
        for item in dialogs:
            lines.append(f"  - {item.get('role') or 'dialog'} {mask_secrets(str(item.get('name') or ''))} {mask_secrets(str(item.get('text') or ''))}".rstrip())
    body = mask_secrets(str(obs.get("text") or ""))
    lines.append("\n[본문 텍스트]" + (" (잘림)" if obs.get("text_truncated") else ""))
    lines.append(body)
    return "\n".join(lines)


async def _read_server_snapshot(page: Any) -> str:
    """서버 Playwright 페이지의 ARIA 스냅샷(실패 시 DOM 추출)을 읽는다. 탐색 경합은 호출자가 재시도한다."""
    title = await page.title()

    # 비밀번호 칸은 이름과 채움 여부(boolean)만 읽는다. 값 자체는 파이썬으로 가져오지 않는다.
    password_fields: Dict[str, bool] = {}
    try:
        for item in await page.evaluate(_PASSWORD_FIELDS_JS):
            key = str(item.get("name") or "")
            password_fields[key] = password_fields.get(key, False) or bool(item.get("filled"))
    except Exception as exc:  # noqa: BLE001
        if _NAVIGATION_RACE_RE.search(str(exc)):
            raise
        logger.warning("browser_snapshot: 비밀번호 칸 식별 실패 — 이름 패턴으로만 마스킹")

    # Playwright 1.47+ : page.accessibility 제거됨. aria snapshot(1.49+), 실패 시 DOM 텍스트 추출 폴백
    snap_text = ""
    try:
        snap_text = _mask_password_fields_in_aria(
            await page.locator("body").aria_snapshot(), password_fields
        )
    except Exception as exc:  # noqa: BLE001
        if _NAVIGATION_RACE_RE.search(str(exc)):
            raise

    if not snap_text:
        elements = await page.evaluate(_DOM_FALLBACK_JS)
        snap_text = _format_dom_fallback(elements, page.url, title)

    if len(snap_text) > 20_000:
        snap_text = snap_text[:20_000] + "\n...(20KB 초과, 잘림)"
    # 읽는 동안 탐색이 끝났을 수 있어 URL 은 읽은 뒤의 값을 쓴다.
    return snap_text if snap_text.startswith("[") else f"[ARIA 스냅샷 — {page.url}]\n{snap_text}"


@_pc_agent_deadline
async def tool_browser_snapshot(
    browser_session_id: str = "", browser_work_key: str = "", browser_lane: str = "", tenant_id: str = "",
) -> str:
    """현재 페이지를 텍스트로 관측. PC 레인은 href+본문+컨트롤 상태, 서버 레인은 ARIA 스냅샷(비밀번호 값은 [filled]/[empty])."""
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        if _is_pc_agent_page(page):
            from app.browser_bridge.service import BrowserBridgeError

            try:
                return _format_page_observation(await page.observe())
            except BrowserBridgeError as exc:
                return f"[ERROR] 스냅샷 실패 ({exc.error_code or 'UNKNOWN'}): {exc}"
        last_error: Optional[Exception] = None
        for attempt in range(_SNAPSHOT_READ_ATTEMPTS):
            try:
                return await _read_server_snapshot(page)
            except Exception as exc:  # noqa: BLE001
                if not _NAVIGATION_RACE_RE.search(str(exc)):
                    raise
                last_error = exc
                if attempt + 1 < _SNAPSHOT_READ_ATTEMPTS:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=3000)
                    except Exception:  # noqa: BLE001
                        await asyncio.sleep(_SNAPSHOT_RETRY_SECONDS)
        return f"[ERROR] 스냅샷 실패 (SNAPSHOT_UNSTABLE): 페이지가 탐색 중이라 {_SNAPSHOT_READ_ATTEMPTS}회 읽기에 실패했습니다 — {last_error}"
    except Exception as e:
        return f"[ERROR] 스냅샷 실패: {e}"


@_pc_agent_deadline
async def tool_browser_screenshot(
    browser_session_id: str = "", browser_work_key: str = "", browser_lane: str = "", tenant_id: str = "",
) -> str:
    """현재 페이지 PNG 스크린샷을 접근 통제 아티팩트로 저장하고 참조만 반환 (base64 본문 없음, 새로 탐색하지 않음)."""
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        from app.services.browser_artifact_state import ArtifactError, redact_artifact_url, save_screenshot_artifact

        page = await _current_page(ctx)
        data = await page.screenshot(full_page=False, timeout=_BROWSER_TIMEOUT_MS)
        target_id = str(getattr(page, "last_screenshot_target_id", "") or "") if _is_pc_agent_page(page) else ""
        try:
            ref = save_screenshot_artifact(
                png=data, tenant_id=tenant_id, session_id=browser_session_id, work_key=browser_work_key,
                url=page.url, target_id=target_id,
                source="pc_agent" if _is_pc_agent_page(page) else "server_playwright",
            )
        except ArtifactError as exc:
            return f"[ERROR] 스크린샷 참조 생성 실패 ({exc.code}): {exc}"
        lines = [
            "[스크린샷 참조 — 접근 통제 아티팩트]",
            f"URL: {redact_artifact_url(page.url) or '(알 수 없음)'}",
        ]
        if target_id:
            lines.append(f"탭: target_id={target_id}")
        lines += [
            f"REF: {ref['ref']}",
            f"크기: {ref['bytes']}B sha256={ref['sha256'][:16]}… 보관 {ref['expires_in_seconds']}초",
            "※ 이미지 본문은 결과에 포함하지 않습니다. 같은 tenant 의 인증된 요청으로만 조회됩니다. 쿼리/프래그먼트는 URL 에서 제거했습니다.",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"[ERROR] 스크린샷 실패: {e}"


@_pc_agent_deadline
async def tool_capture_screenshot(
    url: str,
    full_page: bool = False,
    browser_session_id: str = "",
    browser_work_key: str = "",
    tenant_id: str = "",
    close_on_complete: bool = True,
    browser_lane: str = "",
) -> str:
    """URL 스크린샷을 캡처하여 이미지 URL 반환 (채팅에 인라인 표시용)."""
    if not url:
        return "[ERROR] url 필수"
    blocked = _browser_domain_ok(url)
    if blocked:
        return blocked
    # Only an explicitly supplied bridge session/work key may use a Browser
    # Bridge (including a LOCAL_AGENT).  Vault auto-login without one remains
    # server-managed/headless even when another session is globally active.
    from app.browser_bridge.aads_adapter import normalize_browser_lane

    pc_lane = normalize_browser_lane(browser_lane) == "pc"
    capture_work_key = browser_work_key
    ctx, err = await _acquire_pw_context(
        browser_session_id,
        capture_work_key,
        url,
        prefer_headless=not bool(browser_session_id or (capture_work_key and pc_lane)),
        browser_lane=browser_lane,
        tenant_id=tenant_id,
    )
    if err:
        return err
    if not browser_session_id and not (capture_work_key and pc_lane):
        route_used = "server_playwright"
    else:
        from app.browser_bridge.service import get_browser_bridge_service as _gbs_route

        _route_session = (
            _gbs_route().sessions.get(browser_session_id)
            if browser_session_id
            else _gbs_route().sessions.find_by_work_key(capture_work_key)
        )
        route_used = (
            f"browser_bridge:{_route_session.endpoint.kind.value}"
            if _route_session
            else "browser_bridge:unresolved"
        )
    cleanup_work_key = (
        capture_work_key if close_on_complete and capture_work_key and pc_lane and not browser_session_id else ""
    )
    cleanup_summary = ""
    try:
        page = await ctx.new_page()
        try:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as nav_err:
                logger.warning("capture_screenshot initial goto failed: %s", nav_err)
                await page.goto(url, wait_until="load", timeout=15_000)

            if tenant_id:
                current_url = str(getattr(page, "url", "") or url)
                login_markers = ("/login", "/signin", "/auth")
                try:
                    has_login_form = await page.evaluate("""() => {
                        const password = document.querySelector("input[type='password']");
                        const buttonText = Array.from(document.querySelectorAll("button,input[type='submit'],a"))
                          .map((el) => (el.textContent || el.value || "").trim())
                          .join(" ");
                        return Boolean(password) || /로그인|Login|Sign in/i.test(buttonText);
                    }""")
                except Exception:
                    has_login_form = any(marker in current_url for marker in login_markers)
                if has_login_form or any(marker in current_url for marker in login_markers):
                    if await _pre_inject_vault_token(
                        page,
                        url,
                        tenant_id=tenant_id,
                        browser_work_key=browser_work_key,
                    ):
                        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)

            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            await asyncio.sleep(1)  # 렌더링 대기
            data = await page.screenshot(full_page=full_page, timeout=_BROWSER_TIMEOUT_MS)
        finally:
            await page.close()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"screenshot_{ts}_{uuid.uuid4().hex[:6]}.png"
        # Store the binary PNG over stdin; base64 in the SSH command can exceed argv limits.
        save_cmd = (
            f"mkdir -p /var/www/certbot/screenshots && "
            f"cat > /var/www/certbot/screenshots/{filename}"
        )
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=no",
            "root@host.docker.internal", save_cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(data), timeout=30)
        if proc.returncode != 0:
            result_message = f"[ERROR] 호스트에 스크린샷 저장 실패 (exit={proc.returncode})"
        else:
            image_url = f"https://aads.newtalk.kr/screenshots/{filename}"
            result_message = (
                f"스크린샷 저장 완료.\n\n![{url} 스크린샷]({image_url})\n\nroute_used: {route_used}"
            )
    except Exception as e:
        result_message = f"[ERROR] 스크린샷 캡처 실패: {e}\n\nroute_used: {route_used}"
    finally:
        if cleanup_work_key:
            try:
                from app.browser_bridge.service import get_browser_bridge_service

                cleanup = await get_browser_bridge_service().close_work_session(
                    cleanup_work_key,
                    reason="capture_screenshot_complete",
                    close_browser=False,
                    close_tabs=True,
                    command_timeout_seconds=10.0,
                )
                cleanup_summary = (
                    f"\n\n[브라우저 회수] status={cleanup.get('status')} "
                    f"reason={cleanup.get('reason', '')} work_key={cleanup.get('work_key', cleanup_work_key)}"
                )
                logger.info("capture_screenshot_work_session_cleanup=%s", cleanup)
            except Exception as cleanup_err:
                cleanup_summary = f"\n\n[브라우저 회수 실패] {cleanup_err}"
                logger.warning("capture_screenshot_work_session_cleanup_failed: %s", cleanup_err, exc_info=True)
    return result_message + cleanup_summary


_CLICK_EXPECT_KEYS = {
    "url_contains", "url_changed", "text_present", "text_absent",
    "selector_visible", "selector_absent", "checked",
}
_CLICK_ACTIONABLE_CSS = (
    "a[href],button,input,select,textarea,summary,label,[role=button],[role=link],[role=menuitem],"
    "[role=tab],[role=checkbox],[role=radio],[role=switch],[role=option],[onclick]"
)
_CLICK_FINGERPRINT_JS = """() => {
    const text = document.body ? String(document.body.innerText || '') : '';
    let h = 5381;
    for (let i = 0; i < Math.min(text.length, 20000); i++) h = ((h << 5) + h + text.charCodeAt(i)) | 0;
    let states = '';
    document.querySelectorAll('input[type=checkbox],input[type=radio],[aria-checked],[aria-expanded],[aria-pressed],[aria-selected],details,option').forEach((e, i) => {
        if (i < 400) states += (e.checked ? 'c' : '') + (e.selected ? 's' : '') + (e.open ? 'o' : '') + '|' +
            (e.getAttribute('aria-checked') || '') + (e.getAttribute('aria-expanded') || '') +
            (e.getAttribute('aria-pressed') || '') + (e.getAttribute('aria-selected') || '') + ';';
    });
    let g = 5381;
    for (let k = 0; k < states.length; k++) g = ((g << 5) + g + states.charCodeAt(k)) | 0;
    const dialogs = Array.from(document.querySelectorAll('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]'))
        .filter((d) => { const r = d.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).length;
    return {href: String(location.href || ''), textLen: text.length, textHash: h, stateHash: g, dialogs};
}"""


def _normalize_click_expect(raw: Any) -> Tuple[Dict[str, Any], str]:
    """expect(dict 또는 JSON 문자열)를 검증한다. 모르는 키는 무시하지 않고 거부한다."""
    if raw in (None, "", {}):
        return {}, ""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}, "expect 는 JSON 객체여야 합니다"
    if not isinstance(raw, dict):
        return {}, "expect 는 객체여야 합니다"
    unknown = sorted(set(raw) - _CLICK_EXPECT_KEYS)
    if unknown:
        return {}, f"지원하지 않는 expect 키: {', '.join(unknown)}"
    spec: Dict[str, Any] = {}
    for key in ("url_contains", "text_present", "text_absent", "selector_visible", "selector_absent"):
        if raw.get(key) not in (None, ""):
            spec[key] = str(raw[key])[:300]
    if raw.get("url_changed") in (True, "true", "True", 1):
        spec["url_changed"] = True
    checked = raw.get("checked")
    if isinstance(checked, dict) and checked.get("selector"):
        spec["checked"] = {"selector": str(checked["selector"])[:300], "value": checked.get("value", True) not in (False, "false", "False", 0)}
    elif checked not in (None, ""):
        return {}, "expect.checked 는 {selector, value} 형식이어야 합니다"
    return spec, ""


def _fingerprint_changes(before: Dict[str, Any], after: Dict[str, Any]) -> List[str]:
    changed = []
    if before.get("href") != after.get("href"):
        changed.append("url")
    if before.get("textHash") != after.get("textHash") or before.get("textLen") != after.get("textLen"):
        changed.append("text")
    if before.get("stateHash") != after.get("stateHash"):
        changed.append("control_state")
    if before.get("dialogs") != after.get("dialogs"):
        changed.append("dialog")
    return changed


async def _server_expectation_checks(page: Any, expect: Dict[str, Any], href_before: str) -> Dict[str, bool]:
    checks: Dict[str, bool] = {}
    if "url_contains" in expect:
        checks["url_contains"] = expect["url_contains"] in str(page.url)
    if expect.get("url_changed"):
        checks["url_changed"] = str(page.url) != href_before
    if "text_present" in expect or "text_absent" in expect:
        body = str(await page.evaluate("() => document.body ? String(document.body.innerText || '') : ''"))
        if "text_present" in expect:
            checks["text_present"] = expect["text_present"] in body
        if "text_absent" in expect:
            checks["text_absent"] = expect["text_absent"] not in body
    try:
        if "selector_visible" in expect:
            loc = page.locator(expect["selector_visible"])
            checks["selector_visible"] = any([await loc.nth(i).is_visible() for i in range(min(await loc.count(), 20))])
        if "selector_absent" in expect:
            checks["selector_absent"] = await page.locator(expect["selector_absent"]).count() == 0
        if "checked" in expect:
            checks["checked"] = bool(await page.locator(expect["checked"]["selector"]).first.is_checked()) == bool(expect["checked"]["value"])
    except Exception:  # noqa: BLE001
        for key in ("selector_visible", "selector_absent", "checked"):
            if key in expect:
                checks.setdefault(key, False)
    return checks


async def _server_click(
    page: Any, selector: str, *, nth: Optional[int], strict: bool, expect: Dict[str, Any], tenant_id: str = "",
) -> Dict[str, Any]:
    """서버 Playwright 레인 클릭 — PC 레인과 같은 dispatched/verified 스키마를 돌려준다."""
    def refusal(code: str, message: str, **extra: Any) -> Dict[str, Any]:
        return {"error": message, "error_code": code, "dispatched": False, "dispatch_state": "not_dispatched", **extra}

    locator = page.locator(selector)
    total = await locator.count()
    if total == 0:
        return refusal("ELEMENT_NOT_FOUND", f"요소를 찾을 수 없습니다: {selector}", matched_count=0)
    visible_idx = [i for i in range(min(total, 50)) if await locator.nth(i).is_visible()]
    if not visible_idx:
        return refusal("ELEMENT_HIDDEN", f"일치하는 요소가 모두 보이지 않습니다: {selector}", matched_count=total, visible_count=0)
    if selector.lower().startswith("text="):
        actionable = [
            i for i in visible_idx
            if await locator.nth(i).evaluate(f"(el) => !!el.closest({json.dumps(_CLICK_ACTIONABLE_CSS)})")
        ]
        if not actionable:
            return refusal(
                "ELEMENT_NOT_ACTIONABLE", "text 와 일치하는 요소가 있으나 클릭 가능한 요소(버튼/링크 등)가 아닙니다",
                matched_count=total, visible_count=len(visible_idx),
            )
        visible_idx = actionable
    if nth is not None:
        if nth < 0 or nth >= len(visible_idx):
            return refusal("NTH_OUT_OF_RANGE", "nth 범위 초과", visible_count=len(visible_idx))
        chosen = visible_idx[nth]
    elif len(visible_idx) > 1 and strict:
        return refusal(
            "SELECTOR_AMBIGUOUS", f"일치하는 보이는 요소가 {len(visible_idx)}개입니다. selector 를 좁히거나 nth 를 지정하세요",
            matched_count=total, visible_count=len(visible_idx),
        )
    else:
        chosen = visible_idx[0]
    target = locator.nth(chosen)
    if await target.is_disabled():
        return refusal("ELEMENT_DISABLED", "요소가 비활성(disabled) 상태입니다", matched_count=total)

    before = await page.evaluate(_CLICK_FINGERPRINT_JS)
    obscured: Dict[str, Any] = {}
    try:
        await target.click(timeout=10_000)
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        if "intercepts pointer events" not in message:
            return {
                "error": f"클릭 전달 여부를 확정하지 못했습니다: {message[:160]}", "error_code": "CLICK_DISPATCH_UNCERTAIN",
                "dispatched": False, "dispatch_state": "uncertain", "retry_safe": False,
            }
        # 가린 레이어를 진단한다. 현재 도메인의 approved 공용 팝업 목록과 일치할 때만 그 팝업의 close 를 누르고
        # 원래 클릭을 정확히 1회 재시도한다. 일치하지 않으면 거부하되 obscured_by 를 싣는다. force 클릭은 쓰지 않는다.
        from app.services.work_recipe.site_overlays import handle_obscured_click

        obscured = await handle_obscured_click(page, target, tenant_id=tenant_id)
        diagnosis: Dict[str, Any] = {}
        if obscured.get("obscured_by"):
            diagnosis["obscured_by"] = obscured["obscured_by"]
        if obscured.get("auto_dismissed"):
            diagnosis["auto_dismissed"] = obscured["auto_dismissed"]
        if not obscured.get("retry"):
            if obscured.get("reason"):
                diagnosis["auto_dismiss_skipped"] = obscured["reason"]
            return refusal("ELEMENT_OBSCURED", "다른 요소가 클릭 지점을 가리고 있습니다", matched_count=total, **diagnosis)
        try:
            await target.click(timeout=10_000)
        except Exception as retry_exc:  # noqa: BLE001
            if "intercepts pointer events" in str(retry_exc):
                return refusal(
                    "ELEMENT_OBSCURED", "팝업을 닫고 1회 재시도했지만 다른 요소가 여전히 가리고 있습니다",
                    matched_count=total, **diagnosis,
                )
            return {
                "error": f"클릭 전달 여부를 확정하지 못했습니다: {str(retry_exc)[:160]}", "error_code": "CLICK_DISPATCH_UNCERTAIN",
                "dispatched": False, "dispatch_state": "uncertain", "retry_safe": False, **diagnosis,
            }

    verified, checks, changed, state = False, {}, [], "unknown"
    after: Dict[str, Any] = {}
    if expect:
        deadline = asyncio.get_running_loop().time() + 4.0
        while True:
            checks = await _server_expectation_checks(page, expect, str(before.get("href") or ""))
            verified = set(checks) == set(expect) and all(checks.values())
            if verified or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.25)
        state = "verified" if verified else "failed"
    else:
        await asyncio.sleep(0.7)
        try:
            after = await page.evaluate(_CLICK_FINGERPRINT_JS)
            changed = _fingerprint_changes(before, after)
            state = "observed_change" if changed else "no_observed_effect"
        except Exception:  # noqa: BLE001
            state = "unknown"  # 문서가 교체되는 중이면 변화를 확정하지 못한다
    result: Dict[str, Any] = {
        "dispatched": True, "verified": verified, "verification_state": state, "retry_safe": False,
        "matched_count": total, "visible_count": len(visible_idx), "checks": checks, "changed": changed,
        "href_before": str(before.get("href") or ""), "href_after": str(page.url),
    }
    if obscured.get("auto_dismissed"):
        result["auto_dismissed"] = obscured["auto_dismissed"]
        if obscured.get("obscured_by"):
            result["obscured_by"] = obscured["obscured_by"]
    return result


def _auto_dismiss_note(data: Dict[str, Any]) -> str:
    dismissed = data.get("auto_dismissed")
    if not dismissed:
        return ""
    obscured = data.get("obscured_by") or {}
    return (
        f"\n[자동 팝업 닫기] 승인된 공용 목록의 팝업({obscured.get('text', '')})을 닫고 원래 클릭을 1회 재시도했습니다 "
        f"auto_dismissed={json.dumps(dismissed, ensure_ascii=False)[:300]}"
    )


def _format_click_result(selector: str, data: Dict[str, Any], note: str = "") -> str:
    note = note + _auto_dismiss_note(data)
    state = str(data.get("verification_state") or "unknown")
    href_after = str(data.get("href_after") or "")
    where = f" → {href_after}" if href_after and href_after != data.get("href_before") else ""
    if state == "verified":
        passed = ",".join(sorted(k for k, v in (data.get("checks") or {}).items() if v))
        return f"[클릭 완료] selector={selector} (후조건 확인됨: {passed}){where}{note}"
    if state == "observed_change":
        return (
            f"[클릭 전달됨·변화 관측] selector={selector} 변화={','.join(data.get('changed') or [])}{where}\n"
            f"※ 기대 후조건(expect)을 지정하지 않아 성공으로 검증되지 않았습니다. 같은 클릭을 자동으로 다시 누르지 마세요.{note}"
        )
    if state == "no_observed_effect":
        return (
            f"[클릭 전달됨·변화 없음 — 미검증] selector={selector}\n"
            "※ 클릭 이벤트는 전달됐지만 URL/본문/컨트롤 상태 변화가 관측되지 않았습니다. 다시 누르기 전에 "
            f"browser_snapshot 으로 상태를 확인하세요(외부 쓰기라면 중복될 수 있음).{note}"
        )
    return (
        f"[클릭 전달됨·미검증] selector={selector}\n"
        f"※ 클릭 후 상태를 읽지 못했습니다(탐색 중일 수 있음). browser_snapshot 으로 확인하세요. 자동 재클릭 금지.{note}"
    )


def _format_click_error(selector: str, code: str, message: str, detail: Dict[str, Any]) -> str:
    dispatched = detail.get("dispatched") is True
    candidates = detail.get("candidates")
    extra = f" 후보={json.dumps(candidates, ensure_ascii=False)[:300]}" if candidates else ""
    for key in ("obscured_by", "auto_dismissed", "auto_dismiss_skipped"):
        if detail.get(key):
            extra += f" {key}={json.dumps(detail[key], ensure_ascii=False)[:300]}"
    if code == "CLICK_NOT_VERIFIED" or (dispatched and detail.get("verification_state") == "failed"):
        checks = json.dumps(detail.get("checks") or {}, ensure_ascii=False)
        return (
            f"[ERROR] 클릭은 전달됐으나 기대 후조건을 확인하지 못했습니다 (CLICK_NOT_VERIFIED) selector={selector} checks={checks}\n"
            "※ 자동으로 다시 클릭하지 않았습니다. browser_snapshot 으로 현재 상태를 확인한 뒤 판단하세요."
        )
    if detail.get("dispatch_state") == "uncertain":
        return (
            f"[ERROR] 클릭 전달 여부 불확실 ({code or 'UNKNOWN'}) selector={selector}: {message}{extra}\n"
            "※ 효과가 불확실한 클릭이라 자동으로 재시도하지 않았습니다. browser_snapshot 으로 상태를 확인하세요."
        )
    return f"[ERROR] 클릭 실패 ({code or 'UNKNOWN'}) ({selector}): {message}{extra}"


def _bridge_input_error(page: Any, tenant_id: str, fallback_session: str, *, submission: bool,
                        browser_session_id: str = "") -> str:
    from app.browser_bridge.aads_adapter import claim_bridge_session

    if not _is_pc_agent_page(page) and not browser_session_id:
        return ""
    session = getattr(page, "_session", None)
    if browser_session_id:
        from app.browser_bridge.service import get_browser_bridge_service
        session = get_browser_bridge_service().sessions.get(browser_session_id)
    if session is None:
        return "bridge_session_owner_unverified" if submission else ""
    error = claim_bridge_session(session, tenant_id=tenant_id, session_id=fallback_session)
    # Legacy/unregistered sessions may be filled, but cannot submit.
    return error if submission or error == "bridge_session_owner_mismatch" else ""


async def _submit_guard_error(page: Any, browser_session_id: str = "",
                              browser_work_key: str = "", tenant_id: str = "",
                              browser_lane: str = "") -> str:
    from app.services import browser_observation_safety as safety
    from app.services.browser_login_autosave import _bound_context

    fallback = browser_session_id or browser_work_key
    # Ownership is deterministic and precedes the potentially unavailable DOM probe.
    error = _bridge_input_error(page, tenant_id, fallback, submission=True,
                                browser_session_id=browser_session_id)
    if error:
        return error
    if not safety.has_credential_binding(page):
        return "vault_account_state_unverified"
    tenant, chat = _bound_context(tenant_id, fallback)
    return await safety.submission_guard(
        page, browser_work_key, tenant_id=tenant, session_id=chat,
        lane="pc" if _is_pc_agent_page(page) else (browser_lane or "server"),
    )


@_pc_agent_deadline
async def tool_browser_click(
    selector: str,
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
    nth: Any = None,
    expect: Any = None,
    strict: Any = True,
) -> str:
    """CSS selector 또는 text= 로 보이는 클릭 가능 요소를 한 번 클릭하고, 전달(dispatched)과 후조건 검증(verified)을 구분해 알린다."""
    if not str(selector or "").strip():
        return "[ERROR] selector 필수"
    expect_spec, expect_error = _normalize_click_expect(expect)
    if expect_error:
        return f"[ERROR] 클릭 실패 (INVALID_EXPECT): {expect_error}"
    nth_value: Optional[int] = None
    if nth not in (None, ""):
        try:
            nth_value = int(nth)
        except (TypeError, ValueError):
            return "[ERROR] 클릭 실패 (INVALID_NTH): nth 는 정수여야 합니다"
    strict_value = strict not in (False, "false", "False", 0, "0")
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        from app.services import browser_login_autosave as _autosave

        selector_may_submit = any(
            word in selector.lower() for word in ("submit", "login", "sign-in", "continue")
        )
        if _is_pc_agent_page(page):
            # Ownership is checked before any DOM command, including read-only probes.
            owner_error = _bridge_input_error(
                page, tenant_id, browser_session_id or browser_work_key,
                submission=False, browser_session_id=browser_session_id,
            )
            if owner_error:
                return f"[ERROR] {owner_error}"
            # All PC click reads use the same seam as existing callers and test doubles.
            attrs = {} if selector_may_submit else await _autosave._probe_attrs(
                page, selector, nth=nth_value, strict=strict_value, for_click=True,
            )
            if attrs.get("read_failed"):
                return (
                    f"[ERROR] 클릭 실패 (CLICK_PROBE_FAILED): {selector} 의 클릭 전 판독에 실패해 클릭하지 않았습니다 "
                    "— browser_snapshot 으로 상태를 확인하세요"
                )
            tag = str(attrs.get("tag", "")).lower()
            input_type = str(attrs.get("type", "")).lower()
            # count 없는 판독은 type=button 이 명시된 경우에만 단일 일반 버튼으로 본다.
            single = attrs.get("count") == 1 or (attrs.get("count") is None and input_type == "button")
            submit_control = (
                (tag == "button" and input_type not in {"button", "reset"})
                or (tag == "input" and input_type in {"submit", "image"})
            )
            button_or_reset_control = tag in {"button", "input"} and input_type in {"button", "reset"}
            looks_like_submit = (
                not attrs or not single or attrs.get("invalid") or attrs.get("ambiguous")
                or (submit_control and (attrs.get("form") is True or attrs.get("password") is True))
                or (button_or_reset_control and attrs.get("password") is True)
            )
        else:
            attrs = await _autosave._probe_attrs(page, selector)
            looks_like_submit = not attrs or str(attrs.get("type", "")).lower() in {"submit", "image"}
        looks_like_submit = looks_like_submit or selector_may_submit
        if looks_like_submit:
            error = await _submit_guard_error(page, browser_session_id, browser_work_key, tenant_id, browser_lane)
            if error:
                return f"[ERROR] {error}"
        origin_before = _autosave.page_origin(page)
        if _is_pc_agent_page(page):
            from app.browser_bridge.service import BrowserBridgeError

            try:
                data = await page.click_detailed(selector, strict=strict_value, nth=nth_value, expect=expect_spec or None)
            except BrowserBridgeError as exc:
                return _format_click_error(selector, exc.error_code, str(exc), exc.detail)
        else:
            data = await _server_click(
                page, selector, nth=nth_value, strict=strict_value, expect=expect_spec, tenant_id=tenant_id,
            )
            if data.get("error"):
                return _format_click_error(selector, str(data.get("error_code") or ""), str(data.get("error")), data)
            if expect_spec and not data.get("verified"):
                data.update(error_code="CLICK_NOT_VERIFIED")
                return _format_click_error(selector, "CLICK_NOT_VERIFIED", "후조건 미확인", data)
        note = await _autosave.on_submit(
            page, origin_before, tenant_id=tenant_id,
            fallback_session=browser_session_id or browser_work_key,
        )
        return _format_click_result(selector, data, note)
    except Exception as e:
        return f"[ERROR] 클릭 실패 ({selector}): {e}"


def _scrub_secret(text: str, *secrets_: str) -> str:
    for secret in secrets_:
        if len(secret) >= 3:
            text = text.replace(secret, "***")
    return text


_E2E_DECRYPT_FAILED = "[복호화 실패]"


async def _resolve_e2e_fill_credential(
    *, ref_kind: str, page_origin: str, tenant_id: str, browser_work_key: str, credential_id: str,
) -> tuple[Optional[dict[str, Any]], str]:
    """credential_id 를 명시했는데 agent_vault 에 없을 때만 e2e_credentials(검증용 계정 금고)를 본다.

    자동 선택(credential_id 생략)에서는 호출되지 않는다. 반환 dict 는 agent_vault 호출부 계약
    (id, origin, username, password, work_key, metadata)을 따르며, e2e 행에는 work_key 가 없으므로
    호출의 browser_work_key 를 바인딩한다 — 제출 가드의 tenant·session·lane·origin·계정 확인이 그대로 적용된다.
    오류 문구에는 username/password 를 넣지 않는다.
    """
    from urllib.parse import urlsplit

    from app.core.credential_vault import get_credential
    from app.services.agent_vault_service import normalize_origin

    not_found = f"[ERROR] vault_credential_not_found origin={page_origin or '(none)'}"
    try:
        row = await get_credential(
            credential_id, tenant_id=tenant_id, require_active=True, include_secrets=True,
        )
    except ValueError:
        return None, not_found
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_fill_e2e_lookup_failed: %s", type(exc).__name__)
        return None, "[ERROR] vault_lookup_failed"
    # get_credential 은 못 찾으면 agent_vault 를 한 번 더 본다. 그 행은 이미 위에서 거절된 것이므로 e2e 행만 인정한다.
    if not row or row.get("vault_source") != "e2e":
        return None, not_found
    if str(row.get("tenant_id") or "") != str(tenant_id) or row.get("is_active") is False:
        return None, not_found
    login_url = str(row.get("login_url") or "").strip()
    parts = urlsplit(login_url)
    if not (parts.scheme and parts.netloc):
        return None, f"[ERROR] vault_credential_origin_missing origin={page_origin}"
    if normalize_origin(login_url) != normalize_origin(page_origin):
        return None, f"[ERROR] vault_credential_origin_mismatch origin={page_origin}"
    if not str(browser_work_key or "").strip():
        return None, "[ERROR] vault_credential_work_key_required"
    username = str(row.get("username") or "")
    password = str(row.get("password") or "")
    if _E2E_DECRYPT_FAILED in (username, password):
        return None, "[ERROR] vault_credential_decrypt_failed"
    cred = {
        "id": str(row["id"]),
        "tenant_id": str(tenant_id),
        "origin": normalize_origin(login_url),
        "username": username,
        "password": password,
        "work_key": str(browser_work_key),
        "metadata": {},
        "vault_source": "e2e",
    }
    if not str(cred.get(ref_kind) or "").strip():
        return None, not_found
    return cred, ""


async def _mark_e2e_credential_used(
    *, tenant_id: str, credential_id: str, work_key: str, origin: str, field: str,
) -> bool:
    """e2e_credentials.last_used_at 을 tenant 범위로 갱신하고 비밀값 없는 감사 로그를 남긴다."""
    from app.core.db_pool import get_pool
    from app.services.agent_vault_service import write_access_log

    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE e2e_credentials SET last_used_at = NOW() "
            "WHERE id = $1 AND tenant_id = $2 AND is_active = TRUE RETURNING id",
            uuid.UUID(credential_id), uuid.UUID(str(tenant_id)),
        )
        if not row:
            return False
        await write_access_log(
            conn=conn, tenant_id=tenant_id, credential_id=credential_id, work_key=work_key,
            origin=origin, action="credential_e2e_use", status="success", user_id="browser-e2e",
            details={"method": "browser_fill_vault_ref", "field": field, "source": "e2e_credentials"},
        )
    logger.info(
        "browser_fill_e2e_credential_used tenant=%s credential_id=%s origin=%s field=%s",
        tenant_id, credential_id, origin, field,
    )
    return True


async def _resolve_vault_fill_credential(
    *, ref_kind: str, page_origin: str, tenant_id: str, browser_work_key: str, credential_id: str,
) -> tuple[Optional[dict[str, Any]], str]:
    """Vault 참조({{vault:...}})를 현재 origin·tenant 로 해석한다. (credential, 오류문자열)."""
    from app.services.agent_vault_service import (
        get_agent_credential_by_id,
        get_agent_credential_for_url,
        normalize_origin,
    )

    not_found = f"[ERROR] vault_credential_not_found origin={page_origin or '(none)'}"
    if not tenant_id:
        return None, "[ERROR] vault_tenant_required"
    if not page_origin:
        return None, not_found
    try:
        if credential_id:
            uuid.UUID(credential_id)
            cred = await get_agent_credential_by_id(tenant_id=tenant_id, credential_id=credential_id)
            if cred and normalize_origin(str(cred.get("origin") or "")) != normalize_origin(page_origin):
                return None, f"[ERROR] vault_credential_origin_mismatch origin={page_origin}"
            if not cred:
                # 명시한 id 가 agent_vault 에 없을 때만 e2e 금고로 폴백한다.
                return await _resolve_e2e_fill_credential(
                    ref_kind=ref_kind, page_origin=page_origin, tenant_id=tenant_id,
                    browser_work_key=browser_work_key, credential_id=credential_id,
                )
        else:
            cred = await get_agent_credential_for_url(
                tenant_id=tenant_id, url=page_origin, work_key=browser_work_key or None,
            )
    except ValueError:
        return None, "[ERROR] vault_invalid_credential_id" if credential_id else not_found
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_fill_vault_lookup_failed: %s", type(exc).__name__)
        return None, "[ERROR] vault_lookup_failed"
    if not cred or not str(cred.get(ref_kind) or "").strip():
        return None, not_found
    return cred, ""


async def _request_credential_input_for_fill(
    *, origin: str, tenant_id: str, fallback_session: str, browser_work_key: str,
) -> str:
    """Vault 에 계정이 없는 사이트 — 보안 입력 카드를 올리고 도구 결과 문구를 돌려준다. 빈 문자열이면 기존 오류 유지."""
    try:
        from app.services import browser_login_autosave as _autosave
        from app.services import vault_secure_input as _vsi

        if not _vsi.is_enabled() or not origin or not tenant_id:
            return ""
        _, session_id = _autosave._bound_context(tenant_id, fallback_session)
        result = await _vsi.request_credential_input(
            tenant_id=tenant_id, session_id=session_id, url=origin,
            browser_work_key=browser_work_key, reason="browser_fill_vault_ref",
        )
        return _vsi.tool_result_text(result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("vault_credential_input_request_failed: %s", type(exc).__name__)
        return ""


async def tool_vault_request_credential_input(
    url: str, reason: str = "", tenant_id: str = "", browser_session_id: str = "",
    browser_work_key: str = "",
) -> str:
    """Vault 에 없는 사이트 계정을 대표님이 채팅 카드에 직접 입력하도록 요청한다. 비밀번호는 묻지 않는다."""
    from app.services import browser_login_autosave as _autosave
    from app.services import vault_secure_input as _vsi

    if not _vsi.is_enabled():
        return "[ERROR] vault_secure_input_disabled"
    fallback_session = browser_session_id or browser_work_key
    scoped_tenant, session_id = _autosave._bound_context(tenant_id, fallback_session)
    if not scoped_tenant:
        return "[ERROR] vault_tenant_required"
    try:
        from app.services.agent_vault_service import list_agent_credentials

        origin = _autosave.origin_of(str(url or ""))
        existing = await list_agent_credentials(tenant_id=scoped_tenant, origin=origin) if origin else []
        replace_target_id = ""
        if existing:
            target = _vsi.pick_replace_target(existing)
            if target is None:
                return (
                    f"vault_credential_exists origin={origin} — 이미 Vault 에 계정이 있습니다. "
                    '{{vault:username}}/{{vault:password}} 로 fill 하십시오'
                )
            replace_target_id = str(target["id"])
        result = await _vsi.request_credential_input(
            tenant_id=scoped_tenant, session_id=session_id, url=str(url or ""),
            browser_work_key=browser_work_key, reason=reason,
            target_credential_id=replace_target_id,
        )
    except _vsi.SecureInputError as exc:
        return f"[ERROR] vault_credential_input_{exc.code}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("vault_credential_input_tool_failed: %s", type(exc).__name__)
        return "[ERROR] vault_credential_input_unavailable"
    return _vsi.tool_result_text(result)


@_pc_agent_deadline
async def tool_browser_fill(
    selector: str,
    value: str,
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
    credential_id: str = "",
) -> str:
    """입력 필드에 텍스트 채우기. value 가 {{vault:password}}/{{vault:username}} 이면 Vault 값으로 채운다."""
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    secret = ""
    try:
        page = await _current_page(ctx)
        from app.services import browser_login_autosave as _autosave

        fallback_session = browser_session_id or browser_work_key
        error = _bridge_input_error(page, tenant_id, fallback_session, submission=False,
                                    browser_session_id=browser_session_id)
        if error:
            return f"[ERROR] {error}"
        origin = _autosave.page_origin(page)
        ref_kind = _autosave.parse_vault_ref(value)
        scoped_tenant, _ = _autosave._bound_context(tenant_id, fallback_session)

        if ref_kind:
            cred, verr = await _resolve_vault_fill_credential(
                ref_kind=ref_kind, page_origin=origin, tenant_id=scoped_tenant,
                browser_work_key=browser_work_key, credential_id=str(credential_id or "").strip(),
            )
            if verr or cred is None:
                if (
                    verr.startswith("[ERROR] vault_credential_not_found")
                    and not str(credential_id or "").strip()
                ):
                    requested = await _request_credential_input_for_fill(
                        origin=origin, tenant_id=scoped_tenant, fallback_session=fallback_session,
                        browser_work_key=browser_work_key,
                    )
                    if requested:
                        return requested
                return verr
            from app.services import browser_observation_safety as safety

            # Keep legacy fill permissive without an account-state probe. Submission
            # always validates the page binding and current account independently.
            safety.remember_credential(
                page, cred, str(cred.get("work_key") or browser_work_key), tenant_id=scoped_tenant,
                session_id=_autosave._bound_context(scoped_tenant, fallback_session)[1],
                lane="pc" if _is_pc_agent_page(page) else "server",
            )
            secret = str(cred.get(ref_kind) or "")
            await page.fill(selector, secret, timeout=30_000)
            cred_id = str(cred.get("id") or "")
            is_e2e = cred.get("vault_source") == "e2e"
            try:
                if is_e2e:
                    await _mark_e2e_credential_used(
                        tenant_id=scoped_tenant, credential_id=cred_id,
                        work_key=str(browser_work_key or cred.get("work_key") or ""),
                        origin=origin, field=ref_kind,
                    )
                else:
                    from app.services.agent_vault_service import mark_agent_credential_used

                    await mark_agent_credential_used(
                        tenant_id=scoped_tenant, credential_id=cred_id,
                        work_key=str(browser_work_key or cred.get("work_key") or ""),
                        origin=origin, details={"method": "browser_fill_vault_ref", "field": ref_kind},
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("browser_fill_vault_usage_mark_failed: %s", type(exc).__name__)
            await _autosave.on_fill(
                page, selector, str(value).strip(), tenant_id=scoped_tenant,
                fallback_session=fallback_session, from_vault=True,
                **(
                    {"vault_credential_id": cred_id, "vault_field": ref_kind}
                    if not is_e2e
                    and (cred.get("metadata") or {}).get("verification_status") in ("unverified", "failed")
                    else {}
                ),
            )
            return f"[입력 완료] selector={selector} source=vault credential_id={cred_id}"

        if scoped_tenant and origin:
            attrs = await _autosave._probe_attrs(page, selector)
            if _autosave.is_password_field(selector, attrs):
                from app.services.agent_vault_service import list_agent_credentials

                try:
                    existing = await list_agent_credentials(tenant_id=scoped_tenant, origin=origin)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("browser_fill_vault_probe_failed: %s", type(exc).__name__)
                    return "[ERROR] vault_lookup_failed — 잠시 후 다시 시도하십시오"
                if existing:
                    return (
                        "[ERROR] plaintext_password_blocked — Vault 에 이 사이트 계정이 있습니다. "
                        'value="{{vault:password}}" 로 다시 호출하십시오'
                    )

        await page.fill(selector, value, timeout=30_000)
        await _autosave.on_fill(
            page, selector, value, tenant_id=tenant_id,
            fallback_session=fallback_session,
        )
        return f"[입력 완료] selector={selector}"
    except Exception as e:
        return f"[ERROR] 입력 실패 ({selector}): {_scrub_secret(str(e), secret, value if isinstance(value, str) else '')}"


@_pc_agent_deadline
async def tool_browser_press_key(
    key: str,
    selector: str = "",
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """키 입력."""
    if not key:
        return "[ERROR] key 필수"
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        from app.services import browser_login_autosave as _autosave

        if _autosave.is_submit_key(key):
            error = await _submit_guard_error(page, browser_session_id, browser_work_key, tenant_id, browser_lane)
            if error:
                return f"[ERROR] {error}"
        origin_before = _autosave.page_origin(page)
        local_press = getattr(page, "press_key", None)
        if callable(local_press):
            await local_press(key, selector=selector)
        elif selector:
            await page.press(selector, key, timeout=30_000)
        else:
            await page.keyboard.press(key)
        target = f" selector={selector}" if selector else ""
        note = ""
        if _autosave.is_submit_key(key):
            note = await _autosave.on_submit(
                page, origin_before, tenant_id=tenant_id,
                fallback_session=browser_session_id or browser_work_key,
            )
        return f"[키 입력 완료]{target} key={key}{note}"
    except Exception as e:
        return f"[ERROR] 키 입력 실패 ({key}): {e}"


@_pc_agent_deadline
async def tool_browser_select_option(
    selector: str,
    value: str,
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """select 옵션 선택."""
    if not selector:
        return "[ERROR] selector 필수"
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        await page.select_option(selector, value, timeout=30_000)
        return f"[옵션 선택 완료] selector={selector}"
    except Exception as e:
        return f"[ERROR] 옵션 선택 실패 ({selector}): {e}"


@_pc_agent_deadline
async def tool_browser_check(
    selector: str,
    checked: bool = True,
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """체크박스/라디오 상태 설정."""
    if not selector:
        return "[ERROR] selector 필수"
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        local_check = getattr(page, "set_checked", None)
        if callable(local_check):
            await local_check(selector, bool(checked))
        else:
            await page.locator(selector).set_checked(bool(checked), timeout=30_000)
        return f"[체크 상태 설정 완료] selector={selector} checked={bool(checked)}"
    except Exception as e:
        return f"[ERROR] 체크 상태 설정 실패 ({selector}): {e}"


@_pc_agent_deadline
async def tool_browser_upload_file(
    selector: str,
    file_paths: Any = None,
    file_path: str = "",
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """file input에 파일 지정."""
    if not selector:
        return "[ERROR] selector 필수"
    paths = _browser_file_paths(file_paths, file_path)
    if not paths:
        return "[ERROR] file_path 또는 file_paths 필수"
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        await page.set_input_files(selector, paths, timeout=30_000)
        return f"[파일 업로드 입력 완료] selector={selector} files={len(paths)}"
    except Exception as e:
        return f"[ERROR] 파일 업로드 입력 실패 ({selector}): {e}"


@_pc_agent_deadline
async def tool_browser_download(
    selector: str,
    download_dir: str = "",
    timeout_seconds: float = 60,
    browser_session_id: str = "",
    browser_work_key: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """다운로드를 유발하는 요소 클릭 후 파일 저장."""
    if not selector:
        return "[ERROR] selector 필수"
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        page = await _current_page(ctx)
        local_download = getattr(page, "download", None)
        if callable(local_download):
            data = await local_download(selector, download_dir=download_dir, timeout_seconds=timeout_seconds)
            return f"[다운로드 완료]\npath: {data.get('path')}\nsize: {data.get('size')}"

        target_dir = Path(download_dir or "/tmp/aads_browser_downloads").expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
        timeout_ms = max(int(float(timeout_seconds) * 1000), 1000)
        async with page.expect_download(timeout=timeout_ms) as download_info:
            await page.click(selector, timeout=30_000)
        download = await download_info.value
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", download.suggested_filename or f"download-{uuid.uuid4().hex[:8]}")
        dest = target_dir / safe_name
        if dest.exists():
            dest = target_dir / f"{dest.stem}-{uuid.uuid4().hex[:6]}{dest.suffix}"
        await download.save_as(str(dest))
        return f"[다운로드 완료]\npath: {dest}\nfilename: {download.suggested_filename}"
    except Exception as e:
        return f"[ERROR] 다운로드 실패 ({selector}): {e}"


@_pc_agent_deadline
async def tool_browser_tab_list(
    browser_session_id: str = "", browser_work_key: str = "", browser_lane: str = "", tenant_id: str = "",
) -> str:
    """열린 탭 목록 반환."""
    ctx, err = await _acquire_pw_context(
        browser_session_id, browser_work_key, browser_lane=browser_lane, tenant_id=tenant_id,
    )
    if err:
        return err
    try:
        pages = ctx.pages
        if not pages:
            return f"(열린 탭 없음 — 최대 {_BROWSER_MAX_TABS}개)"
        lines = [f"[열린 탭 {len(pages)}/{_BROWSER_MAX_TABS}]"]
        for i, p in enumerate(pages):
            title = await p.title()
            lines.append(f"  [{i}] {title} — {p.url}")
        return "\n".join(lines)
    except Exception as e:
        return f"[ERROR] 탭 목록 조회 실패: {e}"


async def tool_browser_clear_site_session(
    browser_work_key: str = "",
    origin: str = "",
    browser_session_id: str = "",
    browser_lane: str = "",
) -> str:
    """서버 레인 작업공간(browser_work_key)에서 지정 사이트(origin)의 로그인 쿠키·저장소만 비운다."""
    from app.browser_bridge.aads_adapter import normalize_browser_lane
    from app.browser_bridge.service import (
        SiteSessionClearRejected,
        get_browser_bridge_service,
        normalize_work_key,
    )
    from app.services.tool_executor import current_chat_session_id

    chat_session = str(current_chat_session_id.get("") or "").strip()[:100] or "-"
    work_key_text = str(browser_work_key or "").strip()

    def _reject(code: str, message: str) -> str:
        logger.info(
            "browser_clear_site_session_audit work_key=%s origin=%s cleared=0 chat_session=%s rejected=%s",
            work_key_text[:120] or "-", str(origin or "").strip()[:200] or "-", chat_session, code,
        )
        return f"[ERROR] 사이트 로그인 기록 비우기 거부 ({code}): {message}"

    if browser_session_id or normalize_browser_lane(browser_lane) == "pc":
        return _reject("pc_lane_unsupported", "PC 레인(browser_lane=pc / browser_session_id)은 지원하지 않습니다. 서버 레인 전용입니다")
    if not work_key_text:
        return _reject("work_key_required", "browser_work_key 는 필수입니다")
    try:
        key = normalize_work_key(work_key_text)
    except ValueError as exc:
        return _reject("work_key_invalid", str(exc))
    try:
        result = await get_browser_bridge_service().clear_headless_work_site_session(key, origin)
    except SiteSessionClearRejected as exc:
        return _reject(exc.code, str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_clear_site_session_failed work_key=%s error=%s", key, type(exc).__name__)
        return f"[ERROR] 사이트 로그인 기록 비우기 실패: {type(exc).__name__}"
    logger.info(
        "browser_clear_site_session_audit work_key=%s origin=%s cleared=%d chat_session=%s",
        key, result["origin"], result["cleared_cookie_count"], chat_session,
    )
    return json.dumps(result, ensure_ascii=False)


async def tool_browser_dismiss_site_popups(
    browser_work_key: str = "",
    max_close: Any = None,
    browser_session_id: str = "",
    browser_lane: str = "",
    tenant_id: str = "",
) -> str:
    """서버 레인 작업공간의 현재 페이지에서 허용목록 사이트의 공지 팝업을 '닫기' 버튼으로만 위에서부터 닫는다."""
    from app.browser_bridge.aads_adapter import normalize_browser_lane
    from app.browser_bridge.service import normalize_work_key
    from app.services.work_recipe.executor import OverlayNotDismissible
    from app.services.work_recipe.site_popups import SitePopupRejected, dismiss_site_popups
    from app.services.tool_executor import current_chat_session_id

    chat_session = str(current_chat_session_id.get("") or "").strip()[:100] or "-"
    work_key_text = str(browser_work_key or "").strip()

    def _reject(code: str, message: str) -> str:
        logger.info(
            "browser_dismiss_site_popups_audit work_key=%s closed=0 chat_session=%s rejected=%s",
            work_key_text[:120] or "-", chat_session, code,
        )
        return f"[ERROR] 사이트 팝업 닫기 거부 ({code}): {message}"

    if browser_session_id or normalize_browser_lane(browser_lane) == "pc":
        return _reject("pc_lane_unsupported", "PC 레인(browser_lane=pc / browser_session_id)은 지원하지 않습니다. 서버 레인 전용입니다")
    if not work_key_text:
        return _reject("work_key_required", "browser_work_key 는 필수입니다")
    try:
        key = normalize_work_key(work_key_text)
    except ValueError as exc:
        return _reject("work_key_invalid", str(exc))
    ctx, err = await _acquire_pw_context("", key, browser_lane="server")
    if err:
        return err
    try:
        page = await _current_page(ctx)
        if _is_pc_agent_page(page):
            return _reject("pc_lane_unsupported", "PC 레인 페이지에서는 지원하지 않습니다")
        result = await dismiss_site_popups(page, max_close=max_close, tenant_id=tenant_id)
    except SitePopupRejected as exc:
        return _reject(exc.code, str(exc))
    except OverlayNotDismissible as exc:
        closed = [d.get("text", "") for d in exc.dismissed]
        logger.info(
            "browser_dismiss_site_popups_audit work_key=%s closed=%d chat_session=%s failed=overlay_not_dismissible",
            key, len(closed), chat_session,
        )
        return "[ERROR] 사이트 팝업 닫기 중단 (overlay_not_dismissible): " + json.dumps(
            {
                "reason": exc.reason,
                "closed_count": len(closed),
                "remaining_count": getattr(exc, "remaining_count", None),
                "closed_popups": closed,
            },
            ensure_ascii=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("browser_dismiss_site_popups_failed work_key=%s error=%s", key, type(exc).__name__)
        return f"[ERROR] 사이트 팝업 닫기 실패: {type(exc).__name__}"
    logger.info(
        "browser_dismiss_site_popups_audit work_key=%s host=%s closed=%d remaining=%d chat_session=%s",
        key, result["host"], result["closed_count"], result["remaining_count"], chat_session,
    )
    return json.dumps(result, ensure_ascii=False)


# ─── 대화 히스토리 검색 ────────────────────────────────────────────────────────

_HISTORY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_history_date_range(
    date_from: Any, date_to: Any,
) -> Tuple[Optional[_date], Optional[_date], str]:
    """YYYY-MM-DD 문자열을 date 로 변환한다. (from, to, 오류문자열). asyncpg 는 str 을 ::date 로 바인딩하지 못한다."""
    parsed: List[Optional[_date]] = []
    for label, raw in (("date_from", date_from), ("date_to", date_to)):
        text = str(raw or "").strip()
        if not text:
            parsed.append(None)
            continue
        try:
            if not _HISTORY_DATE_RE.match(text):
                raise ValueError(text)
            parsed.append(_date.fromisoformat(text))
        except ValueError:
            return None, None, f"[ERROR] {label} 형식 오류: '{text[:30]}' — YYYY-MM-DD 로 지정하세요"
    start, end = parsed
    if start and end and start > end:
        return None, None, f"[ERROR] 날짜 범위 오류: date_from({start}) 이 date_to({end}) 보다 늦습니다"
    return start, end, ""


async def tool_search_chat_history(
    query: str,
    dsn: str,
    mode: str = "keyword",
    session_id: str = "",
    date_from: str = "",
    date_to: str = "",
    role: str = "all",
    limit: int = 10,
) -> str:
    """과거 대화 검색 — keyword(FTS+LIKE) / semantic(임베딩 유사도)."""
    if not query or not query.strip():
        return "[ERROR] query 필수"
    query = query.strip()
    limit = max(1, min(30, limit))
    date_start, date_end, date_error = _parse_history_date_range(date_from, date_to)
    if date_error:
        return date_error

    # ── Semantic 모드 ──
    if mode == "semantic":
        try:
            from app.services.chat_embedding_service import search_semantic
            from app.core.db_pool import get_pool
            pool = get_pool()
            results = await search_semantic(pool, query, session_id or None, limit)
            if not results:
                return f"시맨틱 검색 '{query}' — 결과 없음 (임베딩 미생성 메시지가 많으면 backfill 필요)"
            lines = [f"[시맨틱 검색] '{query}' — {len(results)}건"]
            if date_start or date_end:
                lines.append("(date_from/date_to 는 keyword 모드에서만 적용됩니다)")
            for r in results:
                lines.append(
                    f"\n📅 {r['created_at'][:16]} | {r['role']} | 유사도 {r['similarity']}"
                    f" | 세션: {r['session_name']}"
                    f"\n{r['content']}"
                )
            return "\n".join(lines)
        except Exception as e:
            return f"[ERROR] 시맨틱 검색 실패: {e}"

    # ── Keyword 모드 (FTS → LIKE 폴백) ──
    try:
        conn = await asyncpg.connect(dsn, timeout=10)
    except Exception as e:
        return f"[ERROR] DB 연결 실패: {e}"

    try:
        # 필터 조건 구성
        conditions = []
        params: list = []
        param_idx = 1

        # FTS 조건
        conditions.append(f"to_tsvector('simple', m.content) @@ plainto_tsquery('simple', ${param_idx})")
        params.append(query)
        param_idx += 1

        if session_id:
            conditions.append(f"m.session_id = ${param_idx}::uuid")
            params.append(session_id)
            param_idx += 1
        if role and role != "all":
            conditions.append(f"m.role = ${param_idx}")
            params.append(role)
            param_idx += 1
        if date_start:
            conditions.append(f"m.created_at >= ${param_idx}::date")
            params.append(date_start)
            param_idx += 1
        if date_end:
            conditions.append(f"m.created_at < (${param_idx}::date + interval '1 day')")
            params.append(date_end)
            param_idx += 1

        where_clause = " AND ".join(conditions)
        sql = f"""
            SELECT m.id, m.role, m.content, m.created_at, s.title AS session_name
            FROM chat_messages m
            JOIN chat_sessions s ON s.id = m.session_id
            WHERE {where_clause}
            ORDER BY m.created_at DESC
            LIMIT {limit}
        """
        rows = await conn.fetch(sql, *params)

        # FTS 결과 0건 → LIKE 폴백
        if not rows:
            conditions[0] = f"m.content ILIKE ${1}"
            params[0] = f"%{query}%"
            where_clause = " AND ".join(conditions)
            sql = f"""
                SELECT m.id, m.role, m.content, m.created_at, s.title AS session_name
                FROM chat_messages m
                JOIN chat_sessions s ON s.id = m.session_id
                WHERE {where_clause}
                ORDER BY m.created_at DESC
                LIMIT {limit}
            """
            rows = await conn.fetch(sql, *params)
            search_type = "LIKE"
        else:
            search_type = "FTS"

        if not rows:
            return f"키워드 검색 '{query}' — 결과 없음"

        lines = [f"[{search_type} 검색] '{query}' — {len(rows)}건"]
        for r in rows:
            ts = r["created_at"].strftime("%Y-%m-%d %H:%M")
            content_preview = r["content"][:500].replace("\n", " ")
            lines.append(
                f"\n📅 {ts} | {r['role']} | 세션: {r['session_name']}"
                f"\n{content_preview}"
            )
        return "\n".join(lines)
    except Exception as e:
        return f"[ERROR] 검색 실패: {e}"
    finally:
        await conn.close()


# ─── F12: Timeline Memory ─────────────────────────────────────────────────────

async def tool_query_timeline(
    project: str,
    period: str = "7d",
    category: str = "",
    limit: int = 20,
) -> str:
    """프로젝트별 시간순 이력 조회 (memory_facts 기반)."""
    if not project:
        return "[ERROR] project 필수"

    project = project.upper().strip()

    try:
        from datetime import timedelta
        from app.core.db_pool import get_pool
        pool = get_pool()

        # 기간 파싱
        interval_td = timedelta(days=7)
        date_filter = ""
        date_start = None
        date_end = None
        if "~" in period:
            # 날짜 범위: 2026-03-01~2026-03-13
            parts = period.split("~")
            date_start = parts[0].strip()
            date_end = parts[1].strip()
            date_filter = "range"
        elif period.endswith("d"):
            days = int(period[:-1])
            interval_td = timedelta(days=days)

        async with pool.acquire() as conn:
            if date_filter:
                # Build parameterized query for date range
                params_list = [project, date_start, date_end]
                param_idx = 4  # next available $N
                cat_clause = ""
                if category:
                    cat_clause = f"AND category = ${param_idx}"
                    params_list.append(category)
                    param_idx += 1
                params_list.append(limit)
                limit_param = f"${param_idx}"
                sql = f"""
                    SELECT id, category, subject, detail, created_at, confidence
                    FROM memory_facts
                    WHERE project = $1
                      AND superseded_by IS NULL
                      AND created_at >= $2::date AND created_at < $3::date + interval '1 day'
                      {cat_clause}
                    ORDER BY created_at ASC
                    LIMIT {limit_param}
                """
                rows = await conn.fetch(sql, *params_list)
            else:
                if category:
                    rows = await conn.fetch(
                        """
                        SELECT id, category, subject, detail, created_at, confidence
                        FROM memory_facts
                        WHERE project = $1
                          AND superseded_by IS NULL
                          AND category = $2
                          AND created_at > NOW() - $3
                        ORDER BY created_at ASC
                        LIMIT $4
                        """,
                        project, category, interval_td, limit,
                    )
                else:
                    rows = await conn.fetch(
                        """
                        SELECT id, category, subject, detail, created_at, confidence
                        FROM memory_facts
                        WHERE project = $1
                          AND superseded_by IS NULL
                          AND created_at > NOW() - $2
                        ORDER BY created_at ASC
                        LIMIT $3
                        """,
                        project, interval_td, limit,
                    )

            if not rows:
                return f"[{project}] 기간 '{period}' 내 타임라인 이벤트 없음"

            lines = [f"📅 [{project}] 타임라인 ({period}) — {len(rows)}건"]
            for r in rows:
                ts = r["created_at"].strftime("%m/%d %H:%M") if r["created_at"] else ""
                conf = f"{r['confidence']:.1f}" if r["confidence"] else ""
                lines.append(f"  {ts} | [{r['category']}] {r['subject']} (신뢰도:{conf})")
                if r["detail"]:
                    lines.append(f"         {r['detail'][:150]}")

            from app.core.memory_recall import record_fact_recall
            record_fact_recall([r["id"] for r in rows], "tool_recall")
            return "\n".join(lines)

    except Exception as e:
        return f"[ERROR] 타임라인 조회 실패: {e}"


# ─── F5: Tool Result Recall ───────────────────────────────────────────────────

async def tool_recall_tool_result(
    tool_name: str = "",
    keyword: str = "",
    limit: int = 5,
) -> str:
    """과거 도구 실행 결과를 검색."""
    try:
        from app.services.tool_archive import recall_tool_result
        results = await recall_tool_result(
            tool_name=tool_name or None,
            keyword=keyword or None,
            limit=limit,
        )

        if not results:
            filters = []
            if tool_name:
                filters.append(f"도구={tool_name}")
            if keyword:
                filters.append(f"키워드={keyword}")
            return f"도구 결과 검색 결과 없음 ({', '.join(filters) if filters else '전체'})"

        lines = [f"🔧 도구 결과 검색 — {len(results)}건"]
        for r in results:
            ts = r.get("created_at", "")[:16] if r.get("created_at") else ""
            lines.append(f"\n  [{ts}] {r['tool_name']}")
            if r.get("input_params"):
                params_str = str(r["input_params"])[:100]
                lines.append(f"    입력: {params_str}")
            lines.append(f"    결과: {r.get('output_preview', '')[:300]}")

        return "\n".join(lines)

    except Exception as e:
        return f"[ERROR] 도구 결과 검색 실패: {e}"


async def tool_query_decision_graph(
    subject: str = "",
    fact_id: str = "",
    max_depth: int = 3,
) -> str:
    """C4: 결정 의존관계 그래프 탐색 — related_facts를 최대 3단계 재귀 추적."""
    if not subject and not fact_id:
        return "[ERROR] subject 또는 fact_id 중 하나는 필수"

    max_depth = min(max(max_depth, 1), 3)

    try:
        from app.core.db_pool import get_pool
        pool = get_pool()

        async with pool.acquire() as conn:
            # 시작 사실 찾기
            if fact_id:
                try:
                    root_facts = await conn.fetch(
                        """
                        SELECT id, project, category, subject, detail, confidence,
                               related_facts, created_at
                        FROM memory_facts
                        WHERE id = $1 AND superseded_by IS NULL
                        """,
                        uuid.UUID(fact_id),
                    )
                except (ValueError, Exception):
                    return f"[ERROR] 유효하지 않은 fact_id: {fact_id}"
            else:
                root_facts = await conn.fetch(
                    """
                    SELECT id, project, category, subject, detail, confidence,
                           related_facts, created_at
                    FROM memory_facts
                    WHERE subject ILIKE $1 AND superseded_by IS NULL
                    ORDER BY confidence DESC, created_at DESC
                    LIMIT 5
                    """,
                    f"%{subject}%",
                )

            if not root_facts:
                return f"관련 사실을 찾을 수 없습니다: {subject or fact_id}"

            # BFS로 의존관계 트리 구성
            lines = ["의존관계 그래프:"]
            visited = set()
            returned_ids = set()

            async def _traverse(fact_ids: list, depth: int, prefix: str):
                if depth > max_depth:
                    return
                for fid in fact_ids:
                    if fid in visited:
                        continue
                    visited.add(fid)

                    row = await conn.fetchrow(
                        """
                        SELECT id, project, category, subject, detail, confidence,
                               related_facts, created_at
                        FROM memory_facts
                        WHERE id = $1
                        """,
                        fid,
                    )
                    if not row:
                        continue

                    returned_ids.add(row["id"])
                    ts = row["created_at"].strftime("%m/%d") if row["created_at"] else ""
                    proj = row["project"] or ""
                    indent = "  " * depth
                    marker = "|-- " if depth > 0 else ""
                    lines.append(
                        f"{indent}{marker}[{proj}:{row['category']}] {row['subject']} "
                        f"(conf={float(row['confidence'] or 0):.2f}, {ts})"
                    )
                    if row["detail"]:
                        lines.append(f"{indent}{'    ' if depth > 0 else ''}  -> {row['detail'][:120]}")

                    # 재귀 탐색
                    children = row["related_facts"]
                    if children and depth < max_depth:
                        await _traverse(children, depth + 1, prefix + "  ")

            # 루트 사실들에서 시작
            for root in root_facts:
                visited.add(root["id"])
                returned_ids.add(root["id"])
                ts = root["created_at"].strftime("%m/%d") if root["created_at"] else ""
                proj = root["project"] or ""
                lines.append(
                    f"[{proj}:{root['category']}] {root['subject']} "
                    f"(conf={float(root['confidence'] or 0):.2f}, {ts})"
                )
                if root["detail"]:
                    lines.append(f"  -> {root['detail'][:120]}")

                children = root["related_facts"]
                if children:
                    await _traverse(children, 1, "")

                # 역방향 탐색: 이 사실을 참조하는 다른 사실
                reverse_refs = await conn.fetch(
                    """
                    SELECT id FROM memory_facts
                    WHERE $1 = ANY(related_facts) AND superseded_by IS NULL
                    LIMIT 10
                    """,
                    root["id"],
                )
                if reverse_refs:
                    reverse_ids = [r["id"] for r in reverse_refs if r["id"] not in visited]
                    if reverse_ids:
                        lines.append("  [역참조 (이 사실을 참조하는 노드):]")
                        await _traverse(reverse_ids, 1, "")

            if len(lines) <= 1:
                return f"의존관계 없음: {subject or fact_id}"

            lines.append(f"\n탐색 노드: {len(visited)}개, 최대 깊이: {max_depth}")
            from app.core.memory_recall import record_fact_recall
            record_fact_recall(returned_ids, "tool_recall")
            return "\n".join(lines)

    except Exception as e:
        return f"[ERROR] 의존관계 그래프 탐색 실패: {e}"


# ─── 디스패처 ──────────────────────────────────────────────────────────────────

_PROJECT_SCOPED_TOOLS = frozenset({
    "query_project_database",
    "read_remote_file",
    "list_remote_dir",
    "write_remote_file",
    "patch_remote_file",
    "run_remote_command",
    "git_remote_add",
    "git_remote_commit",
    "git_remote_push",
    "git_remote_status",
    "git_remote_create_branch",
    "pipeline_runner_submit",
})
_PROJECT_KEYS = ("GO100", "NTV2", "KIS", "SF", "AADS", "NAS", "KAKAOBOT")


def _json_object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _project_from_settings(settings: Dict[str, Any]) -> str:
    for key in ("project_key", "active_project", "project", "db_profile"):
        value = str(settings.get(key) or "").upper().strip()
        if value in _PROJECT_KEYS:
            return value
    return ""


def _project_from_workspace_name(name: str) -> str:
    upper = (name or "").upper()
    aliases = {
        "GO100": ("GO100", "백억", "빡억"),
        "NTV2": ("NTV2", "NEWTALK V2", "뉴톡"),
        "KIS": ("KIS", "자동매매"),
        "SF": ("SF", "SHORTFLOW"),
        "AADS": ("AADS",),
    }
    for project, tokens in aliases.items():
        if any(token in upper or token in name for token in tokens):
            return project
    return ""


async def _infer_project_from_session(chat_session_id: str) -> str:
    if not chat_session_id:
        return ""
    try:
        uuid.UUID(str(chat_session_id))
    except Exception:
        return ""

    try:
        from app.core.db_pool import get_pool

        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    w.name,
                    COALESCE(w.settings, '{}'::jsonb) AS workspace_settings,
                    COALESCE(s.settings, '{}'::jsonb) AS session_settings
                FROM chat_sessions s
                JOIN chat_workspaces w ON w.id = s.workspace_id
                WHERE s.id = $1::uuid
                """,
                chat_session_id,
            )
    except Exception as exc:
        logger.debug("tool_project_autofill_lookup_failed: session=%s error=%s", chat_session_id[:8], exc)
        return ""

    if not row:
        return ""

    session_project = _project_from_settings(_json_object(row["session_settings"]))
    if session_project:
        return session_project
    workspace_project = _project_from_settings(_json_object(row["workspace_settings"]))
    if workspace_project:
        return workspace_project
    return _project_from_workspace_name(str(row["name"] or ""))


# ── E2E Credential Vault 핸들러 ───────────────────────────────────────────────

async def tool_credential_list(project: str = "", service: str = "", tenant_id: str = "") -> str:
    """Vault 자격증명 목록 조회 (비밀번호 마스킹)."""
    from app.core.credential_vault import list_credentials
    try:
        creds = await list_credentials(
            project=project or None,
            service=service or None,
            include_secrets=False,
            tenant_id=tenant_id or None,
        )
        if not creds:
            return "[Credential Vault] 등록된 자격증명이 없습니다."
        lines = [f"[Credential Vault] {len(creds)}건"]
        for c in creds:
            lines.append(
                f"  - id={c['id']} service={c.get('service')} project={c.get('project','(공통)')} "
                f"label={c.get('label')} username={c.get('username')} password=******** "
                f"login_url={c.get('login_url','(없음)')}"
            )
        return "\n".join(lines)
    except Exception as e:
        return f"[ERROR] credential_list 실패: {e}"


async def tool_credential_register(
    service: str, username: str, password: str,
    project: str = "", label: str = "기본",
    login_url: str = "", login_steps: list = None,
    tenant_id: str = "",
) -> str:
    """새 자격증명 등록 (Fernet 암호화)."""
    from app.core.credential_vault import create_credential
    try:
        result = await create_credential(
            service=service,
            username=username,
            password=password,
            project=project or None,
            label=label or "기본",
            login_url=login_url or None,
            login_steps=login_steps,
            tenant_id=tenant_id or None,
        )
        return (
            f"[Credential 등록 완료] id={result['id']} "
            f"service={result.get('service')} username={result.get('username')} password=********"
        )
    except Exception as e:
        return f"[ERROR] credential_register 실패: {e}"


async def tool_credential_delete(credential_id: str, tenant_id: str = "") -> str:
    """자격증명 소프트 삭제."""
    from app.core.credential_vault import delete_credential
    try:
        ok = await delete_credential(credential_id, tenant_id=tenant_id or None)
        if ok:
            return f"[Credential 삭제 완료] id={credential_id} (소프트 삭제)"
        return f"[ERROR] id={credential_id} 를 찾을 수 없거나 이미 삭제됨"
    except Exception as e:
        return f"[ERROR] credential_delete 실패: {e}"


async def tool_credential_test_login(
    credential_id: str,
    tenant_id: str = "",
    browser_session_id: str = "",
    browser_work_key: str = "",
) -> str:
    """저장된 자격증명으로 로그인 테스트. Browser Bridge 실패 시 HTTP 폴백."""
    from app.core.credential_vault import (
        decrypt_value,
        execute_login_steps,
        get_credential,
        login_session_completed,
        mark_used,
        mark_verified,
    )
    import aiohttp
    try:
        credential_id, credential_id_error = await _resolve_login_test_credential_id(
            credential_id,
            tenant_id,
        )
        if credential_id_error:
            return (
                "[ERROR] credential_id 해석 실패: "
                f"error_code={credential_id_error}"
            )
        try:
            cred = await get_credential(credential_id, include_secrets=True, tenant_id=tenant_id or None)
        except Exception:
            cred = None
        vault_type = "e2e_credentials"
        agent_cred: dict[str, Any] | None = None
        if not cred:
            if not tenant_id:
                return f"[ERROR] id={credential_id} 자격증명을 찾을 수 없습니다. Agent Vault 조회에는 tenant_id가 필요합니다."
            try:
                from app.core.db_pool import get_pool

                row = await get_pool().fetchrow(
                    """
                    SELECT id::text AS id, tenant_id::text AS tenant_id, work_key, origin,
                           label, username_enc, password_enc
                      FROM agent_vault_credentials
                     WHERE id = $1
                       AND tenant_id = $2
                       AND is_active = TRUE
                     LIMIT 1
                    """,
                    uuid.UUID(str(credential_id)),
                    uuid.UUID(str(tenant_id)),
                )
                if row:
                    agent_cred = {
                        "id": str(row["id"]),
                        "tenant_id": str(row["tenant_id"]),
                        "work_key": str(row["work_key"] or ""),
                        "origin": str(row["origin"] or ""),
                        "label": str(row["label"] or ""),
                        "username": decrypt_value(row["username_enc"]),
                        "password": decrypt_value(row["password_enc"]),
                    }
                    vault_type = "agent_vault"
            except Exception:
                agent_cred = None
            if not agent_cred:
                return f"[ERROR] id={credential_id} 자격증명을 찾을 수 없습니다."
            if not agent_cred.get("origin"):
                return "[ERROR] Agent Vault origin이 설정되지 않아 테스트할 수 없습니다."
            browser_error = ""
            origin = str(agent_cred.get("origin") or "").rstrip("/")
            if urlparse(origin).netloc == "aads.newtalk.kr":
                api_url = f"{origin}/api/v1/auth/login"
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as _s:
                        async with _s.post(
                            api_url,
                            json={"email": agent_cred["username"], "password": agent_cred["password"]},
                            ssl=False,
                        ) as _r:
                            _h = _r.status
                    if _h == 200:
                        from app.services.agent_vault_service import mark_agent_credential_used

                        await mark_agent_credential_used(
                            tenant_id=tenant_id,
                            credential_id=str(agent_cred["id"]),
                            work_key=str(browser_work_key or agent_cred.get("work_key") or "agent-vault-test"),
                            origin=origin,
                            details={"method": "api_login_test", "target_url": api_url},
                        )
                        return (
                            "[API 로그인 테스트]\n"
                            "status: success\n"
                            "vault_type: agent_vault\n"
                            f"origin: {origin}"
                        )
                    return (
                        "[API 로그인 테스트]\n"
                        "status: failed\n"
                        "vault_type: agent_vault\n"
                        f"error_code: AADS_API_LOGIN_HTTP_{_h}\n"
                        f"origin: {origin}"
                    )
                except Exception as ae:
                    browser_error = f"AADS_API_LOGIN_ERROR: {ae}"
            elif urlparse(origin).netloc in _AGENT_VAULT_API_LOGIN_TARGETS:
                try:
                    _h, _data = await _agent_vault_api_login(
                        origin=origin,
                        username=str(agent_cred["username"]),
                        password=str(agent_cred["password"]),
                    )
                    _target = _AGENT_VAULT_API_LOGIN_TARGETS[urlparse(origin).netloc]
                    _token = str(_data.get(str(_target["token_field"])) or "")
                    if _h == 200 and _token:
                        from app.services.agent_vault_service import mark_agent_credential_used

                        await mark_agent_credential_used(
                            tenant_id=tenant_id,
                            credential_id=str(agent_cred["id"]),
                            work_key=str(browser_work_key or agent_cred.get("work_key") or "agent-vault-test"),
                            origin=origin,
                            details={"method": "api_login_test", "target_url": f"{origin}{_target['api_path']}"},
                        )
                        return (
                            "[API 로그인 테스트]\n"
                            "status: success\n"
                            "vault_type: agent_vault\n"
                            f"origin: {origin}"
                        )
                    browser_error = f"API_LOGIN_HTTP_{_h}_TOKEN_{'OK' if _token else 'MISSING'}"
                except Exception as ae:
                    browser_error = f"API_LOGIN_ERROR: {ae}"
            try:
                from app.browser_bridge.aads_adapter import acquire_browser_context

                work_key = browser_work_key or str(agent_cred.get("work_key") or "agent-vault-test")
                ctx, err = await asyncio.wait_for(
                    acquire_browser_context(
                        browser_session_id=browser_session_id or None,
                        browser_work_key=work_key if not browser_session_id else None,
                        url=agent_cred["origin"],
                        browser_lane="pc",
                        tenant_id=tenant_id,
                    ),
                    timeout=_AGENT_VAULT_BROWSER_TEST_TIMEOUT_SECONDS,
                )
                if err:
                    browser_error = err
                else:
                    page = await ctx.new_page()
                    login_ok = await asyncio.wait_for(
                        _login_with_agent_vault_credential(
                            page,
                            agent_cred,
                            agent_cred["origin"],
                            tenant_id=tenant_id,
                            browser_work_key=work_key,
                        ),
                        timeout=_AGENT_VAULT_BROWSER_TEST_TIMEOUT_SECONDS,
                    )
                    final_url = str(getattr(page, "url", "") or "")
                    return (
                        "[Browser E2E 로그인 테스트]\n"
                        f"status: {'success' if login_ok else 'failed'}\n"
                        "vault_type: agent_vault\n"
                        f"error_code: {'' if login_ok else 'LOGIN_FAILED'}\n"
                        f"final_url: {final_url}\n"
                        f"browser_work_key: {work_key}"
                    )
            except asyncio.TimeoutError:
                browser_error = f"TIMEOUT_AFTER_{_AGENT_VAULT_BROWSER_TEST_TIMEOUT_SECONDS}s"
            except Exception as be:
                browser_error = str(be)

            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as _s:
                    async with _s.get(agent_cred["origin"], ssl=False) as _r:
                        _h = _r.status
                return (
                    f"[API 폴백] Agent Vault Browser E2E 실패 — HTTP {_h} 접근 확인.\n"
                    "vault_type: agent_vault\n"
                    f"browser_error: {browser_error or '(none)'}"
                )
            except Exception as ae:
                return f"[ERROR] Agent Vault Browser E2E 실패 + API 폴백 실패: browser_error={browser_error or '(none)'} api_error={ae}"
        if not cred.get("login_url"):
            return "[ERROR] login_url이 설정되지 않아 테스트할 수 없습니다."

        browser_error = ""
        login_url = str(cred.get("login_url") or "")
        login_parsed = urlparse(login_url)
        api_target = _AGENT_VAULT_API_LOGIN_TARGETS.get(login_parsed.netloc)
        if api_target:
            origin = f"{login_parsed.scheme}://{login_parsed.netloc}"
            try:
                api_status, api_data = await _agent_vault_api_login(
                    origin=origin,
                    username=str(cred.get("username") or ""),
                    password=str(cred.get("password") or ""),
                )
                api_token = str(api_data.get(str(api_target["token_field"])) or "")
                if api_status == 200 and api_token:
                    await mark_used(credential_id, tenant_id=tenant_id or None)
                    await mark_verified(credential_id, success=True, tenant_id=tenant_id or None)
                    return (
                        "[API 로그인 테스트]\n"
                        "status: success\n"
                        f"vault_type: {vault_type}\n"
                        f"origin: {origin}\n"
                        f"credential_id: {credential_id}"
                    )
                return (
                    "[API 로그인 테스트]\n"
                    "status: failed\n"
                    f"vault_type: {vault_type}\n"
                    f"error_code: API_LOGIN_HTTP_{api_status}_TOKEN_{'OK' if api_token else 'MISSING'}\n"
                    f"origin: {origin}\n"
                    f"credential_id: {credential_id}"
                )
            except Exception as api_exc:
                browser_error = f"API_LOGIN_ERROR: {api_exc}"

        browser_route = "headless"
        e2e_timeout = _E2E_CREDENTIAL_BROWSER_TEST_TIMEOUT_SECONDS
        try:
            from app.browser_bridge.aads_adapter import acquire_browser_context

            e2e_timeout = _e2e_credential_browser_timeout()
            work_key = str(browser_work_key or "")
            if browser_session_id:
                browser_route = "session_id"
                acquire_kwargs: dict[str, Any] = {
                    "browser_session_id": browser_session_id,
                    "browser_work_key": None,
                }
            elif work_key:
                browser_route = "work_key"
                acquire_kwargs = {
                    "browser_session_id": None,
                    "browser_work_key": work_key,
                    "browser_lane": "pc",
                }
            else:
                browser_route = "headless"
                acquire_kwargs = {
                    "browser_session_id": None,
                    "browser_work_key": None,
                    "prefer_headless": True,
                }
            ctx, err = await asyncio.wait_for(
                acquire_browser_context(url=cred["login_url"], tenant_id=tenant_id, **acquire_kwargs),
                timeout=e2e_timeout,
            )
            if err:
                browser_error = f"[{browser_route}] {err}"
            else:
                page = await ctx.new_page()
                if not cred.get("login_steps"):
                    await page.goto(cred["login_url"], wait_until="domcontentloaded", timeout=15000)
                success = await asyncio.wait_for(
                    execute_login_steps(page, cred),
                    timeout=e2e_timeout,
                )
                success = bool(success) and await asyncio.wait_for(
                    login_session_completed(page, cred["login_url"]),
                    timeout=e2e_timeout,
                )
                final_url = page.url
                work_key_label = work_key or (
                    "(none, server_headless)"
                    if browser_route == "headless"
                    else f"(none, session_id={browser_session_id})"
                )
                await mark_verified(credential_id, success=bool(success), tenant_id=tenant_id or None)
                return (
                    "[Browser E2E 로그인 테스트]\n"
                    f"status: {'success' if success else 'failed'}\n"
                    f"vault_type: {vault_type}\n"
                    f"final_url: {final_url}\n"
                    f"browser_work_key: {work_key_label}"
                )
        except asyncio.TimeoutError:
            browser_error = f"[{browser_route}] TIMEOUT_AFTER_{e2e_timeout}s"
        except Exception as be:
            browser_error = f"[{browser_route}] {be}"

        # HTTP 폴백 — 브라우저 세션/로그인 스텝 실패 시 접근 가능 여부 확인
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as _s:
                async with _s.get(cred["login_url"], ssl=False) as _r:
                    _h = _r.status
            if _h in (200, 302, 303):
                return (
                    f"[API 폴백] Browser E2E 실패 — HTTP {_h}으로 로그인 페이지 접근 확인됨.\n"
                    f"vault_type: {vault_type}\n"
                    f"browser_error: {browser_error or '(none)'}"
                )
            return f"[API 폴백] 로그인 페이지 HTTP {_h} — 접근 이상. URL: {cred['login_url']}"
        except Exception as ae:
            return f"[ERROR] Browser E2E 실패 + API 폴백 실패: browser_error={browser_error or '(none)'} api_error={ae}"
    except Exception as e:
        return f"[ERROR] credential_test_login 실패: {e}"


def _missing_tenant_message(tool_name: str) -> str:
    return (
        f"[ERROR] {tool_name} 실패: tenant_id를 확인할 수 없습니다. "
        "로그인된 채팅 세션에서 다시 실행하거나 tenant_id를 명시해 주세요."
    )


async def tool_google_sheets_register(
    service_account_json: dict | str,
    project: str = "AADS",
    label: str = "default",
    scopes: list[str] | None = None,
    tenant_id: str = "",
) -> str:
    """Register a Google Sheets service account in the encrypted vault."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_register")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.register_service_account(
            service_account_json=service_account_json,
            project=project or "AADS",
            label=label or "default",
            scopes=scopes,
            tenant_id=tenant_id,
        )
        return json.dumps({"status": "registered", **result}, ensure_ascii=False)
    except Exception as e:
        return f"[ERROR] google_sheets_register 실패: {e}"


async def tool_google_sheets_read(
    credential_id: str,
    spreadsheet_id: str,
    range_name: str,
    major_dimension: str = "ROWS",
    tenant_id: str = "",
) -> str:
    """Read a Google Sheets range."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_read")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.get_values(
            credential_id=credential_id,
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            major_dimension=major_dimension or "ROWS",
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_read 실패: {e}"


async def tool_google_sheets_update(
    credential_id: str,
    spreadsheet_id: str,
    range_name: str,
    values: list,
    value_input_option: str = "USER_ENTERED",
    tenant_id: str = "",
) -> str:
    """Overwrite a Google Sheets range."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_update")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.update_values(
            credential_id=credential_id,
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            values=values,
            value_input_option=value_input_option or "USER_ENTERED",
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_update 실패: {e}"


async def tool_google_sheets_append(
    credential_id: str,
    spreadsheet_id: str,
    range_name: str,
    values: list,
    value_input_option: str = "USER_ENTERED",
    insert_data_option: str = "INSERT_ROWS",
    tenant_id: str = "",
) -> str:
    """Append rows to a Google Sheets range."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_append")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.append_values(
            credential_id=credential_id,
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            values=values,
            value_input_option=value_input_option or "USER_ENTERED",
            insert_data_option=insert_data_option or "INSERT_ROWS",
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_append 실패: {e}"


async def tool_google_sheets_write_records(
    credential_id: str,
    spreadsheet_id: str,
    range_name: str,
    records: list[dict],
    headers: list[str] | None = None,
    include_header: bool = True,
    mode: str = "update",
    tenant_id: str = "",
) -> str:
    """Write records as a table to Google Sheets."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_write_records")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.write_records(
            credential_id=credential_id,
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            records=records,
            headers=headers,
            include_header=include_header,
            mode=mode or "update",
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_write_records 실패: {e}"


async def tool_google_sheets_clear(
    credential_id: str,
    spreadsheet_id: str,
    range_name: str,
    tenant_id: str = "",
) -> str:
    """Clear a Google Sheets range."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_clear")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.clear_values(
            credential_id=credential_id,
            spreadsheet_id=spreadsheet_id,
            range_name=range_name,
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_clear 실패: {e}"


async def tool_google_sheets_create(
    credential_id: str,
    title: str,
    sheet_titles: list[str] | None = None,
    tenant_id: str = "",
) -> str:
    """Create a Google Spreadsheet."""
    if not tenant_id:
        return _missing_tenant_message("google_sheets_create")
    try:
        from app.services.google_sheets_service import google_sheets_service

        result = await google_sheets_service.create_spreadsheet(
            credential_id=credential_id,
            title=title,
            sheet_titles=sheet_titles,
            tenant_id=tenant_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return f"[ERROR] google_sheets_create 실패: {e}"



async def tool_get_e2e_login_url(project: str = "", redirect: str = "", role: str = "", tenant_id: str = "") -> str:
    """프로젝트별 E2E 브라우저 자동 로그인 URL 생성."""
    from app.core.credential_vault import get_e2e_login_url as _get_url
    if not project:
        return "[ERROR] project 파라미터 필수 (AADS/GO100/NTV2/SF/KIS/NTV1_ADMIN/NTV1_RETAIL/NTV1_WHOLESALE)"
    try:
        result = await _get_url(project, redirect or None, role or None, tenant_id=tenant_id or None)
        if result.get("success"):
            if result.get("form_login"):
                lines = [f"[E2E Form Login] {result['project']}"]
                lines.append(f"URL: {result['login_url']}")
                lines.append(f"Fields: {result['form_fields']}")
                lines.append(f"\n{result['instructions']}")
                return "\n".join(lines)
            msg = f"[E2E Login URL] {result['project']}\n{result['url']}\n\n이 URL로 browser_navigate 하면 자동 로그인됩니다."
            if result.get("available_roles"):
                msg += f"\n현재 역할: {result['role']} | 가능: {result['available_roles']}"
            return msg
        return f"[ERROR] {result.get('error', 'Unknown')}"
    except Exception as e:
        return f"[ERROR] get_e2e_login_url 실패: {e}"


async def _bind_work_item_job(params: Dict[str, Any], chat_session_id: str) -> str:
    """두 실행기가 공통으로 쓰는 핸들러. 호출 측에서 관문을 한 번 통과한다."""
    from fastapi import HTTPException
    from app.core.db_pool import get_pool
    from app.services.tool_executor import resolve_bound_tenant_id, _resolve_bound_chat_session_id
    from app.services.goal_work_item_sync import bind_job

    sid = _resolve_bound_chat_session_id(chat_session_id)
    tenant = await resolve_bound_tenant_id("", sid)
    if not sid or not tenant:
        return json.dumps({"error": "session_context_required"})
    try:
        async with get_pool().acquire() as conn:
            result = await bind_job(conn, params["job_id"], params["work_item_id"], tenant, sid)
        return json.dumps(result, ensure_ascii=False)
    except HTTPException as exc:
        return json.dumps({"status_code": exc.status_code, **exc.detail}, ensure_ascii=False)


async def execute_tool(name: str, params: Dict[str, Any], dsn: str, chat_session_id: str = "") -> str:
    """도구 이름과 파라미터로 실제 실행."""
    params = dict(params or {})
    from app.services import patrol_guard, plan_mode_guard, session_role_guard
    identity = await session_role_guard.bound_identity(str(chat_session_id or "").strip())
    _role_block = await session_role_guard.check(name, params, identity=identity)
    if _role_block:
        return _role_block
    _plan_block = plan_mode_guard.check(name, params)
    if _plan_block:
        return _plan_block
    chat_session_id = str(chat_session_id or "").strip()
    if not chat_session_id:
        chat_session_id = str(os.getenv("AADS_MCP_CHAT_SESSION_ID", "") or "").strip()
    patrol = await patrol_guard.preflight(name, chat_session_id=chat_session_id)
    if isinstance(patrol, str):
        return patrol
    if patrol:
        # 레거시 SQL·별칭·직접 실행 분기에 들어가기 전에 공통 실행기로 보낸다.
        from app.services.tool_executor import ToolExecutor

        if chat_session_id and chat_session_id != patrol.session_id:
            return patrol_guard.blocked(name, "patrol_target_not_owned")
        with patrol_guard.bind_resolved(patrol):
            return await ToolExecutor().execute(name, params)
    # 레거시 모델 경로에는 이관·카드 핸들러가 없다. 실제 턴에 바인딩된 경우에만
    # 기존 실행기의 권한 검사로 보낸다. 인자에서 카드 관리자 문맥을 만들지 않는다.
    if name in session_role_guard.COORDINATION_TOOLS and session_role_guard.is_supervisor(
        *session_role_guard.current_identity()
    ):
        from app.services.tool_executor import ToolExecutor

        return await ToolExecutor().execute(name, params)
    if not str(params.get("tenant_id") or "").strip():
        try:
            from app.services.tool_executor import resolve_bound_tenant_id

            resolved_tenant = await resolve_bound_tenant_id(
                "",
                chat_session_id or params.get("session_id", ""),
            )
            if resolved_tenant:
                params["tenant_id"] = resolved_tenant
        except Exception:
            pass
    if name in {"pipeline_runner_submit", "pipeline_runner_submit_batch", "pipeline_c_start"}:
        from app.services.tool_executor import _resolve_bound_chat_session_id, current_chat_session_id

        current_session = str(chat_session_id or current_chat_session_id.get("") or "").strip()
        if not current_session:
            current_session = _resolve_bound_chat_session_id(params.get("session_id", ""))
        supplied_session = str(params.get("session_id", "") or "").strip()
        if current_session:
            params["session_id"] = current_session
            if supplied_session and supplied_session != current_session:
                logger.warning(
                    "runner_session_override: tool=%s supplied=%s current=%s",
                    name,
                    supplied_session[:8],
                    current_session[:8],
                )
    if name in _PROJECT_SCOPED_TOOLS and not str(params.get("project") or "").strip():
        inferred_project = await _infer_project_from_session(
            str(chat_session_id or params.get("session_id", "") or "").strip()
        )
        if inferred_project:
            params["project"] = inferred_project
            logger.info(
                "tool_project_autofilled: tool=%s session=%s project=%s",
                name,
                str(chat_session_id or params.get("session_id", ""))[:8],
                inferred_project,
            )

    if name == "read_file":
        return await tool_read_file(params.get("path", ""))
    elif name == "read_github":
        return await tool_read_github(
            params.get("path", ""),
            params.get("repo", "aads-docs"),
            params.get("branch", "main"),
        )
    elif name == "search_logs":
        return await tool_search_logs(
            params.get("source", ""),
            params.get("keyword"),
        )
    elif name == "query_db":
        return await tool_query_db(params.get("sql", ""), dsn)
    elif name == "fetch_url":
        return await tool_fetch_url(params.get("url", ""))
    # ── E2E Credential Vault 도구 ────────────────────────────────────────────
    elif name == "credential_list":
        return await tool_credential_list(
            project=params.get("project", ""),
            service=params.get("service", ""),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "credential_register":
        return await tool_credential_register(
            service=params.get("service", ""),
            username=params.get("username", ""),
            password=params.get("password", ""),
            project=params.get("project", ""),
            label=params.get("label", "기본"),
            login_url=params.get("login_url", ""),
            login_steps=params.get("login_steps"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "vault_request_credential_input":
        return await tool_vault_request_credential_input(
            url=params.get("url", ""),
            reason=params.get("reason", ""),
            tenant_id=params.get("tenant_id", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
        )
    elif name == "credential_delete":
        return await tool_credential_delete(params.get("credential_id", ""), tenant_id=params.get("tenant_id", ""))
    elif name == "credential_test_login":
        return await tool_credential_test_login(
            params.get("credential_id", ""),
            tenant_id=params.get("tenant_id", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
        )
    elif name == "google_sheets_register":
        return await tool_google_sheets_register(
            service_account_json=params.get("service_account_json", {}),
            project=params.get("project", "AADS"),
            label=params.get("label", "default"),
            scopes=params.get("scopes"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_read":
        return await tool_google_sheets_read(
            credential_id=params.get("credential_id", ""),
            spreadsheet_id=params.get("spreadsheet_id", ""),
            range_name=params.get("range_name", ""),
            major_dimension=params.get("major_dimension", "ROWS"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_update":
        return await tool_google_sheets_update(
            credential_id=params.get("credential_id", ""),
            spreadsheet_id=params.get("spreadsheet_id", ""),
            range_name=params.get("range_name", ""),
            values=params.get("values", []),
            value_input_option=params.get("value_input_option", "USER_ENTERED"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_append":
        return await tool_google_sheets_append(
            credential_id=params.get("credential_id", ""),
            spreadsheet_id=params.get("spreadsheet_id", ""),
            range_name=params.get("range_name", ""),
            values=params.get("values", []),
            value_input_option=params.get("value_input_option", "USER_ENTERED"),
            insert_data_option=params.get("insert_data_option", "INSERT_ROWS"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_write_records":
        return await tool_google_sheets_write_records(
            credential_id=params.get("credential_id", ""),
            spreadsheet_id=params.get("spreadsheet_id", ""),
            range_name=params.get("range_name", ""),
            records=params.get("records", []),
            headers=params.get("headers"),
            include_header=bool(params.get("include_header", True)),
            mode=params.get("mode", "update"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_clear":
        return await tool_google_sheets_clear(
            credential_id=params.get("credential_id", ""),
            spreadsheet_id=params.get("spreadsheet_id", ""),
            range_name=params.get("range_name", ""),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "google_sheets_create":
        return await tool_google_sheets_create(
            credential_id=params.get("credential_id", ""),
            title=params.get("title", ""),
            sheet_titles=params.get("sheet_titles"),
            tenant_id=params.get("tenant_id", ""),
        )
    elif name == "get_e2e_login_url":
        return await tool_get_e2e_login_url(
            project=params.get("project", ""),
            redirect=params.get("redirect", ""),
            role=params.get("role", ""),
            tenant_id=params.get("tenant_id", ""),
        )
    # ── Browser 도구 (AADS-159) ─────────────────────────────────────────────
    elif name == "browser_connect":
        return await tool_browser_connect(
            action=params.get("action", "status"),
            session_id=params.get("session_id", ""),
            label=params.get("label", "CEO local Chrome"),
            agent_id=params.get("agent_id", ""),
            url=params.get("url", "about:blank"),
            preferred_port=params.get("preferred_port"),
            activate=bool(params.get("activate", False)),
            work_key=params.get("work_key", ""),
            tenant_id=str(params.get("tenant_id") or ""),  # [AADS-PC-FIX-2]
        )
    elif name == "browser_navigate":
        return await tool_browser_navigate(
            params.get("url", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
            close_on_complete=bool(params.get("close_on_complete", True)),
        )
    elif name == "browser_snapshot":
        return await tool_browser_snapshot(
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_screenshot":
        return await tool_browser_screenshot(
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_click":
        return await tool_browser_click(
            params.get("selector", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
            nth=params.get("nth"),
            expect=params.get("expect"),
            strict=params.get("strict", True),
        )
    elif name == "browser_fill":
        return await tool_browser_fill(
            params.get("selector", ""),
            params.get("value", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
            credential_id=str(params.get("credential_id") or ""),
        )
    elif name == "browser_press_key":
        return await tool_browser_press_key(
            params.get("key", ""),
            selector=params.get("selector", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_select_option":
        return await tool_browser_select_option(
            params.get("selector", ""),
            params.get("value", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_check":
        return await tool_browser_check(
            params.get("selector", ""),
            checked=bool(params.get("checked", True)),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_upload_file":
        return await tool_browser_upload_file(
            params.get("selector", ""),
            file_paths=params.get("file_paths"),
            file_path=params.get("file_path", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_download":
        return await tool_browser_download(
            params.get("selector", ""),
            download_dir=params.get("download_dir", ""),
            timeout_seconds=float(params.get("timeout_seconds", 60) or 60),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_tab_list":
        return await tool_browser_tab_list(
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "browser_clear_site_session":
        return await tool_browser_clear_site_session(
            browser_work_key=params.get("browser_work_key", ""),
            origin=params.get("origin", ""),
            browser_session_id=params.get("browser_session_id", ""),
            browser_lane=str(params.get("browser_lane") or ""),
        )
    elif name == "browser_dismiss_site_popups":
        return await tool_browser_dismiss_site_popups(
            browser_work_key=params.get("browser_work_key", ""),
            max_close=params.get("max_close"),
            browser_session_id=params.get("browser_session_id", ""),
            browser_lane=str(params.get("browser_lane") or ""),
        )
    elif name in {"pc_execute", "device_execute"}:
        from app.services.tool_executor import ToolExecutor

        result = await ToolExecutor()._dispatch(name, params)
        return json.dumps(result, ensure_ascii=False)
    # ── SSH 원격 접근 도구 (AADS-165) ────────────────────────────────────────
    elif name == "list_remote_dir":
        return await tool_list_remote_dir(
            params.get("project", ""),
            params.get("path", ""),
            params.get("keyword", ""),
            params.get("max_depth", 3),
        )
    elif name == "read_remote_file":
        return await tool_read_remote_file(
            params.get("project", ""),
            params.get("file_path") or params.get("path", ""),
            offset=int(params.get("offset", 1) or 1),
            limit=int(params.get("limit", 2000) or 2000),
        )
    # ── Pipeline Runner 도구 (호스트 독립 실행) ─────────────────────────────
    elif name == "work_item_bind_job":
        return await _bind_work_item_job(params, chat_session_id)
    elif name == "pipeline_runner_submit":
        from app.services.runner_repeat_guard import submission_headers
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        # session_id 강제: 1순위 현재 채팅 핸들러/ContextVar,
        # 2순위 도구파라미터(외부 직접 호출 fallback),
        # 3순위 Agent SDK active chat binding.
        # 다른 채팅창 오보고 방지를 위해 프로젝트 최근 활성 세션 fallback은 금지한다.
        _sid = _resolve_bound_chat_session_id(chat_session_id or params.get("session_id", ""))
        if not _sid:
            return "[ERROR] 현재 채팅 세션 컨텍스트를 찾지 못했습니다. 같은 채팅창에서 다시 요청해 주세요."
        import httpx
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url("jobs"),
                headers=submission_headers(INTERNAL_PIPELINE_HEADERS, [params.get("instruction", "")]),
                json={
                    "project": params.get("project", "AADS"),
                    "instruction": params.get("instruction", ""),
                    "goal_id": params.get("goal_id") or None,
                    "session_id": _sid,
                    "max_cycles": int(params.get("max_cycles", 3)),
                    "size": params.get("size", "M"),
                    "worker_model": params.get("worker_model", ""),
                    "worker_model_reason": params.get("worker_model_reason", ""),
                    "reasoning_effort": params.get("reasoning_effort"),
                    "parallel_group": params.get("parallel_group", ""),
                    "depends_on": params.get("depends_on", ""),
                },
                timeout=10,
            )
            return resp.text
    elif name == "pipeline_runner_submit_batch":
        from app.services.tool_executor import ToolExecutor, current_chat_session_id
        token = current_chat_session_id.set(str(chat_session_id or params.get("session_id") or ""))
        try:
            return json.dumps(await ToolExecutor()._pipeline_runner_submit_batch(params), ensure_ascii=False)
        finally:
            current_chat_session_id.reset(token)
    elif name == "pipeline_runner_status":
        import httpx
        from urllib.parse import quote
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        job_id = params.get("job_id", "")
        scope, session_id = _resolve_task_scope(params, chat_session_id=chat_session_id)
        if job_id:
            url = get_pipeline_runner_api_url(f"jobs/{quote(job_id, safe='')}")
        else:
            status_val = params.get("status", "")
            url = get_pipeline_runner_api_url("jobs")
            _qp = {"limit": "10"}
            if status_val:
                _qp["status"] = status_val
            if scope == "current_session" and session_id:
                _qp["session_id"] = session_id
        async with httpx.AsyncClient() as client:
            if job_id:
                resp = await client.get(url, headers=INTERNAL_PIPELINE_HEADERS, timeout=10)
            else:
                resp = await client.get(url, params=_qp, headers=INTERNAL_PIPELINE_HEADERS, timeout=10)
            return resp.text
    elif name == "pipeline_runner_approve":
        import httpx
        from urllib.parse import quote
        from app.services.pipeline_runner_client import (
            INTERNAL_PIPELINE_HEADERS,
            get_pipeline_runner_api_url,
        )
        job_id = params.get("job_id", "")
        action = params.get("action", "approve")
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                get_pipeline_runner_api_url(f"jobs/{quote(job_id, safe='')}/approve"),
                headers=INTERNAL_PIPELINE_HEADERS,
                json={
                    "action": action,
                    "feedback": params.get("feedback", ""),
                    "defer_screen_evidence": bool(params.get("defer_screen_evidence", False)),
                    "defer_reason": params.get("defer_reason", "") or "",
                },
                timeout=10,
            )
            text = resp.text
        # 승인하는 세션이 스탠바이 슬롯을 쥐고 있으면 알린다. 막지는 않는다.
        if action == "approve":
            from app.services.standby_slot_ownership import approval_standby_warning

            warning = await approval_standby_warning(str(chat_session_id or "").strip() or None)
            if warning:
                try:
                    body = json.loads(text)
                except (TypeError, ValueError):
                    body = None
                if isinstance(body, dict):
                    body["standby_slot_warning"] = warning
                    return json.dumps(body, ensure_ascii=False)
                return f"{text}\n\n{warning['message']}"
        return text
    elif name == "pipeline_review_adjudicate":
        from app.services.tool_executor import ToolExecutor, current_chat_session_id
        session_token = current_chat_session_id.set(str(chat_session_id or "").strip())
        executor = ToolExecutor()
        try:
            return await executor._pipeline_review_adjudicate(params)
        finally:
            current_chat_session_id.reset(session_token)
    # ── pipeline_c_* 레거시 호환 → pipeline_runner_* 로 리다이렉트 ──────
    elif name == "pipeline_c_start":
        logger.info(f"pipeline_c_start → pipeline_runner_submit 리다이렉트")
        params.setdefault("project", "AADS")
        return await execute_tool("pipeline_runner_submit", params, dsn=dsn, chat_session_id=chat_session_id)
    elif name == "pipeline_c_status":
        return await execute_tool("pipeline_runner_status", params, dsn=dsn, chat_session_id=chat_session_id)
    elif name == "pipeline_c_approve":
        return await execute_tool("pipeline_runner_approve", params, dsn=dsn, chat_session_id=chat_session_id)
    elif name == "pipeline_c_cancel":
        return await execute_tool("pipeline_runner_approve", {**params, "action": "reject"}, dsn=dsn, chat_session_id=chat_session_id)
    elif name == "pipeline_c_retry":
        return await execute_tool("pipeline_runner_submit", params, dsn=dsn, chat_session_id=chat_session_id)
    # ── 대화 히스토리 검색 ─────────────────────────────────────────────
    elif name == "search_chat_history":
        return await tool_search_chat_history(
            query=params.get("query", ""),
            dsn=dsn,
            mode=params.get("mode", "keyword"),
            session_id=params.get("session_id", ""),
            date_from=params.get("date_from", ""),
            date_to=params.get("date_to", ""),
            role=params.get("role", "all"),
            limit=params.get("limit", 10),
        )
    # ── F12: Timeline Memory ──────────────────────────────────────────
    elif name == "query_timeline":
        return await tool_query_timeline(
            project=params.get("project", ""),
            period=params.get("period", "7d"),
            category=params.get("category", ""),
            limit=min(int(params.get("limit", 20) or 20), 50),
        )
    # ── F5: Tool Result Recall ────────────────────────────────────────
    elif name == "recall_tool_result":
        return await tool_recall_tool_result(
            tool_name=params.get("tool_name", ""),
            keyword=params.get("keyword", ""),
            limit=min(int(params.get("limit", 5) or 5), 20),
        )
    # ── C4: Decision Dependency Graph ─────────────────────────────────
    elif name == "query_decision_graph":
        return await tool_query_decision_graph(
            subject=params.get("subject", ""),
            fact_id=params.get("fact_id", ""),
            max_depth=min(int(params.get("max_depth", 3) or 3), 3),
        )
    # ── 이미지/팩트체크/검색/샌드박스/알림 도구 ──────────────────────────
    elif name == "generate_image":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.generate_image(
            params.get("prompt", ""),
            params.get("size", "1024x1024"),
            model_id=params.get("model_id"),
            provider=params.get("provider"),
            session_id=params.get("session_id") or chat_session_id,
            browser_work_key=params.get("browser_work_key"),
            target_url=params.get("target_url"),
        )
        return json.dumps(result, ensure_ascii=False)
    elif name == "edit_image":
        from app.services.media_generation_service import media_generation_service
        input_refs = {
            key: params.get(key)
            for key in ("image_path", "image_url", "image_data", "mask_path", "input_image_path")
            if params.get(key)
        }
        result = await media_generation_service.edit_image(
            params.get("prompt", ""),
            input_refs=input_refs,
            size=params.get("size", "1024x1024"),
            model_id=params.get("model_id"),
            provider=params.get("provider"),
            session_id=params.get("session_id") or chat_session_id,
        )
        return json.dumps(result, ensure_ascii=False)
    elif name == "generate_video":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.generate_video(
            params.get("prompt", ""),
            input_refs=params.get("input_refs") or {},
            model_id=params.get("model_id"),
            provider=params.get("provider"),
            session_id=params.get("session_id") or chat_session_id,
        )
        return json.dumps(result, ensure_ascii=False)
    elif name == "video_status":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.video_status(params.get("job_id", ""))
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "video_download":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.video_download(
            params.get("job_id", ""),
            output_dir=params.get("output_dir"),
        )
        return json.dumps(result, ensure_ascii=False)
    elif name == "local_model_queue_status":
        from app.services.local_model_manager import local_model_manager
        result = await local_model_manager.queue_status(
            agent_id=params.get("agent_id", ""),
            include_items=bool(params.get("include_items", True)),
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "local_model_install_test":
        from app.services.local_model_manager import local_model_manager
        result = await local_model_manager.run_install_test(
            item_id=params.get("item_id", ""),
            action=params.get("action", "prepare"),
            agent_id=params.get("agent_id", ""),
            allow_install=bool(params.get("allow_install", False)),
            allow_download=bool(params.get("allow_download", False)),
            timeout_seconds=float(params.get("timeout_seconds", 900) or 900),
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "generate_music":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.generate_music(
            params.get("prompt", ""),
            input_refs=params.get("input_refs") or {},
            model_id=params.get("model_id"),
            provider=params.get("provider") or "pc_local",
            session_id=params.get("session_id") or chat_session_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "generate_three_d_asset":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.generate_3d(
            params.get("prompt", ""),
            input_refs=params.get("input_refs") or {},
            model_id=params.get("model_id"),
            provider=params.get("provider") or "pc_local",
            session_id=params.get("session_id") or chat_session_id,
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "media_job_status":
        from app.services.media_generation_service import media_generation_service
        result = await media_generation_service.media_status(params.get("job_id", ""))
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "fact_check":
        from app.services.fact_checker import FactChecker
        checker = FactChecker()
        result = await checker.check(params.get("claim", ""))
        return json.dumps(result.to_dict(), ensure_ascii=False)
    elif name == "fact_check_multiple":
        from app.services.fact_checker import FactChecker
        checker = FactChecker()
        result = await checker.check_multiple(params.get("claims", []))
        return json.dumps([r.to_dict() for r in result], ensure_ascii=False)
    elif name == "gemini_grounding_search":
        from app.services.gemini_search_service import GeminiSearchService
        svc = GeminiSearchService()
        result = await svc.search_grounded(params.get("query", ""), params.get("context", ""))
        return json.dumps({"text": result.text, "citations": result.citations}, ensure_ascii=False, default=str)
    elif name == "execute_sandbox":
        from app.services.sandbox import execute_code
        result = await execute_code(params.get("code", ""), params.get("language", "python"), params.get("timeout", 30))
        return json.dumps(result, ensure_ascii=False)
    elif name == "send_telegram":
        from app.services.telegram_bot import get_telegram_bot
        bot = get_telegram_bot()
        if bot and bot.is_ready:
            outcome = await bot.send_message(params.get("message", ""))
            if outcome["ok"]:
                return "텔레그램 전송 완료"
            return f"[ERROR] 텔레그램 전송 실패({outcome['reason']}): {outcome['error']}"
        return "[ERROR] 텔레그램 봇 미설정(not_configured)"
    elif name == "search_kakao":
        from app.services.kakao_search_service import KakaoSearchService
        svc = KakaoSearchService()
        if not svc.is_available():
            return "[ERROR] 카카오 API 키 미설정"
        result = await svc.search(params.get("query", ""))
        return json.dumps({"text": result.text, "citations": result.citations}, ensure_ascii=False, default=str)
    elif name == "search_naver":
        from app.services.naver_search_service import NaverSearchService
        svc = NaverSearchService()
        if not svc.is_available():
            return "[ERROR] 네이버 API 키 미설정"
        result = await svc.search(params.get("query", ""), params.get("search_type", "webkr"))
        return json.dumps({"text": result.text, "citations": result.citations}, ensure_ascii=False, default=str)
    elif name == "search_naver_multi":
        from app.services.naver_search_service import NaverSearchService
        svc = NaverSearchService()
        if not svc.is_available():
            return "[ERROR] 네이버 API 키 미설정"
        results = await svc.multi_search(params.get("query", ""), params.get("types", ["webkr", "news", "blog"]))
        return json.dumps([{"type": r.citations[0].get("type", "unknown") if r.citations else "unknown", "text": r.text, "citations": r.citations} for r in results], ensure_ascii=False, default=str)
    elif name == "visual_qa_test":
        return "[INFO] Visual QA는 현재 Playwright 기반 배치 모드만 지원. capture_screenshot + read_remote_file 조합 사용 권장."
    elif name == "evaluate_alerts":
        from app.services.alert_manager import get_alert_manager
        mgr = get_alert_manager()
        alerts = await mgr.evaluate_rules()
        for alert in alerts:
            await mgr.send_alert(alert)
        return f"알림 평가 완료: {len(alerts)}건 발송"
    elif name == "send_alert_message":
        from app.services.telegram_bot import get_telegram_bot
        bot = get_telegram_bot()
        level = params.get("level", "info")
        msg = f"[{level.upper()}] {params.get('message', '')}"
        if bot and bot.is_ready:
            outcome = await bot.send_message(msg)
            if outcome["ok"]:
                return f"알림 발송 완료: {msg[:100]}"
            return f"[ERROR] 텔레그램 전송 실패({outcome['reason']}): {outcome['error']}"
        return "[ERROR] 텔레그램 봇 미설정(not_configured)"
    # ── 원격 쓰기/실행 도구 (AADS-190 Phase 1) ─────────────────────────────
    elif name == "write_remote_file":
        return await tool_write_remote_file(
            params.get("project", ""),
            params.get("file_path") or params.get("path", ""),
            params.get("content", ""),
            params.get("backup", True),
            mockup_declaration=mockup_declaration_from_params(params),
            prod_write_ticket=str(params.get("prod_write_ticket") or ""),
        )
    elif name == "patch_remote_file":
        return await tool_patch_remote_file(
            params.get("project", ""),
            params.get("file_path") or params.get("path", ""),
            params.get("old_string", ""),
            params.get("new_string", ""),
            mockup_declaration=mockup_declaration_from_params(params),
            prod_write_ticket=str(params.get("prod_write_ticket") or ""),
        )
    elif name == "run_remote_command":
        return await tool_run_remote_command(
            params.get("project", ""),
            params.get("command", ""),
        )
    # ── Git 원격 도구 (AADS-190) ──────────────────────────────────────────
    elif name == "git_remote_status":
        return await tool_git_remote_status(params.get("project", ""))
    elif name == "git_remote_add":
        return await tool_git_remote_add(params.get("project", ""), params.get("files", "."))
    elif name == "git_remote_commit":
        return await tool_git_remote_commit(params.get("project", ""), params.get("message", ""))
    elif name == "git_remote_push":
        return await tool_git_remote_push(params.get("project", ""), params.get("branch", ""))
    elif name == "git_remote_create_branch":
        return await tool_git_remote_create_branch(params.get("project", ""), params.get("branch_name", ""))
    # ── 스크린샷 (독립 캡처) ──────────────────────────────────────────────
    elif name == "capture_screenshot":
        return await tool_capture_screenshot(
            params.get("url", ""),
            params.get("full_page", False),
            browser_session_id=params.get("browser_session_id", ""),
            browser_work_key=params.get("browser_work_key", ""),
            browser_lane=str(params.get("browser_lane") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
        )
    elif name == "e2e_verify":
        from app.services.e2e_verify import run_e2e_verify

        result = await run_e2e_verify(
            job_id=str(params.get("job_id") or ""),
            project=str(params.get("project") or ""),
            url=str(params.get("url") or ""),
            tenant_id=str(params.get("tenant_id") or ""),
            selectors=[str(item) for item in (params.get("selectors") or []) if str(item)],
            browser_session_id=str(params.get("browser_session_id") or ""),
            browser_work_key=str(params.get("browser_work_key") or ""),
            full_page=bool(params.get("full_page", False)),
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    # ── 프로젝트 DB 도구 ─────────────────────────────────────────────────
    elif name == "query_project_database":
        from app.api.ceo_chat_tools_db import query_project_database
        return json.dumps(await query_project_database(
            project=params.get("project", ""),
            query=params.get("query", ""),
            db_name=params.get("db_name", ""),
            limit=params.get("limit", 100),
            tenant_id=params.get("tenant_id"),
            acct_tenant_id=params.get("acct_tenant_id"),
        ), ensure_ascii=False, default=str)
    elif name == "query_acct_database":
        from app.api.ceo_chat_tools_db import query_acct_database
        return json.dumps(await query_acct_database(
            sql=params.get("sql", ""),
            acct_tenant_id=params.get("acct_tenant_id"),
        ), ensure_ascii=False, default=str)
    elif name == "list_project_databases":
        from app.api.ceo_chat_tools_db import list_project_databases
        return json.dumps(await list_project_databases(), ensure_ascii=False, default=str)
    # ── 내보내기 도구 ─────────────────────────────────────────────────────
    elif name == "export_data":
        from app.api.ceo_chat_tools_export import export_data
        result = await export_data(
            data_source=params.get("data_source", ""),
            format=params.get("format", "csv"),
            query=params.get("query", ""),
            filters=params.get("filters", {}),
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    # ── 스케줄러 도구 ─────────────────────────────────────────────────────
    elif name == "schedule_task":
        from app.api.ceo_chat_tools_scheduler import schedule_task
        _schedule_type = params.get("schedule_type") or params.get("schedule") or "once"
        _report_session_id = str(params.get("report_session_id") or chat_session_id or "").strip()
        result = await schedule_task(
            name=params.get("name", ""),
            schedule_type=_schedule_type,
            action_type=params.get("action_type", "health_check"),
            action_config=params.get("action_config", {}),
            schedule_config=params.get("schedule_config", {}),
            report_session_id=_report_session_id,
            report_to_session=bool(params.get("report_to_session", True)),
            trigger_session_reaction=bool(params.get("trigger_session_reaction", True)),
            report_when=str(params.get("report_when") or ""),
        )
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "unschedule_task":
        from app.api.ceo_chat_tools_scheduler import unschedule_task
        result = await unschedule_task(name=params.get("name", ""))
        return json.dumps(result, ensure_ascii=False, default=str)
    elif name == "list_scheduled_tasks":
        from app.api.ceo_chat_tools_scheduler import list_scheduled_tasks
        result = await list_scheduled_tasks()
        return json.dumps(result, ensure_ascii=False, default=str)
    # ── 작업 모니터링 도구 ────────────────────────────────────────────────
    elif name == "check_task_status":
        from app.core.db_pool import get_pool

        scope, session_id = _resolve_task_scope(params, chat_session_id=chat_session_id)
        pool = get_pool()
        async with pool.acquire() as conn:
            if scope == "current_session" and session_id:
                pc_rows = await conn.fetch(
                    "SELECT job_id AS task_id, project, instruction AS title, "
                    "'pipeline_c' AS pipeline, phase, status, error_detail, created_at "
                    "FROM pipeline_jobs "
                    "WHERE chat_session_id = $1 "
                    "AND (status IN ('running','awaiting_approval','queued') "
                    "OR updated_at > NOW() - interval '1 hour') "
                    "ORDER BY created_at DESC LIMIT 10",
                    session_id,
                )
            else:
                pc_rows = await conn.fetch(
                    "SELECT job_id AS task_id, project, instruction AS title, "
                    "'pipeline_c' AS pipeline, phase, status, error_detail, created_at "
                    "FROM pipeline_jobs "
                    "WHERE status IN ('running','awaiting_approval','queued') "
                    "OR updated_at > NOW() - interval '1 hour' "
                    "ORDER BY created_at DESC LIMIT 10"
                )
        tasks = []
        classified = {
            "no_changes", "dedup_blocked", "blocked_dependency",
            "build_fail", "deploy_failed", "review_failed",
            "review_hold", "auth_unavailable", "tool_timeout",
        }
        for r in pc_rows:
            phase = r["phase"] or ""
            status = r["status"] or ""
            try:
                error_detail = r["error_detail"] or ""
            except (KeyError, IndexError):
                error_detail = ""
            display_status = phase if phase in classified else (error_detail.split(":", 1)[0] if error_detail else status)
            if display_status not in classified:
                display_status = status
            if display_status == "no_changes":
                status_group = "complete"
            elif display_status in {"dedup_blocked", "blocked_dependency"}:
                status_group = "blocked"
            elif display_status in classified:
                status_group = "action_required"
            elif status in {"running", "claimed", "queued"}:
                status_group = "active"
            elif status in {"done", "approved", "rejected_done"}:
                status_group = "complete"
            else:
                status_group = "action_required" if status == "error" else "unknown"
            tasks.append({
                "task_id": r["task_id"],
                "project": r["project"] or "",
                "title": (r["title"] or "")[:150],
                "pipeline": r["pipeline"],
                "phase": phase,
                "status": status,
                "display_status": display_status,
                "status_group": status_group,
                "error_detail": error_detail,
            })
        return json.dumps(
            {
                "tasks": tasks,
                "count": len(tasks),
                "scope": scope,
                "session_id": session_id or None,
                "pipeline_b_included": False,
            },
            ensure_ascii=False,
            default=str,
        )
    elif name == "read_task_logs":
        task_id = params.get("task_id", "")
        if not task_id:
            return "[ERROR] task_id 필수"
        last_n = min(int(params.get("last_n", 30) or 30), 100)
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT log_type, content, phase, created_at FROM task_logs "
                "WHERE task_id = $1 ORDER BY created_at DESC LIMIT $2",
                task_id, last_n,
            )
        logs = [{"type": r["log_type"], "content": r["content"], "phase": r["phase"] or "", "at": r["created_at"].isoformat()} for r in reversed(rows)]
        return json.dumps({"task_id": task_id, "logs": logs, "count": len(logs)}, ensure_ascii=False, default=str)
    elif name == "terminate_task":
        task_id = params.get("task_id", "")
        if not task_id:
            return "[ERROR] task_id 필수"
        reason = params.get("reason", "CEO 요청에 의한 강제 종료")
        from app.core.db_pool import get_pool
        pool = get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT job_id, status FROM pipeline_jobs WHERE job_id = $1", task_id)
            if row and row["status"] in ("running", "queued", "awaiting_approval"):
                await conn.execute("UPDATE pipeline_jobs SET status = 'error', error_message = $2, updated_at = NOW() WHERE job_id = $1", task_id, reason)
                return json.dumps({"terminated": task_id, "reason": reason}, ensure_ascii=False)
            return json.dumps({"error": f"종료할 수 없는 상태: {row['status'] if row else '작업 없음'}"}, ensure_ascii=False)
    # ── 멀티에이전트/토론 도구 ────────────────────────────────────────────
    elif name == "run_agent_team":
        from app.services.agent_orchestrator import run_agent_team
        result = await run_agent_team(
            name=params.get("name", "Agent Team"),
            phases=params.get("phases", []),
            max_concurrent=params.get("max_concurrent", 5),
            cost_limit_usd=params.get("cost_limit_usd", 10.0),
        )
        return json.dumps(result, ensure_ascii=False, default=str) if isinstance(result, dict) else str(result)
    elif name == "run_debate":
        from app.services.debate_service import run_debate
        result = await run_debate(
            question=params.get("question", ""),
            context=params.get("context", ""),
            perspectives=params.get("perspectives"),
            session_id=params.get("session_id"),
        )
        return json.dumps({
            "question": result.question,
            "perspectives": [{"name": p.name, "analysis": p.analysis, "key_points": p.key_points} for p in result.perspectives],
            "synthesis": result.synthesis,
        }, ensure_ascii=False, default=str)
    # ── tool_executor 위임: 기본/조회/분석/메모리/에이전트 도구 ─────────────
    elif name in (
        "health_check", "dashboard_query", "task_history", "server_status",
        "directive_create", "read_github_file", "query_database", "cost_report",
        "web_search_brave", "web_search", "search_searxng", "search_crawl_match",
        "inspect_service", "get_all_service_status", "generate_directive",
        "jina_read", "crawl4ai_fetch", "deep_crawl",
        "save_note", "recall_notes", "delete_note", "learn_pattern", "observe",
        "deep_research", "code_explorer", "analyze_changes", "search_all_projects",
        "check_directive_status", "delegate_to_agent", "delegate_to_research",
        "spawn_subagent", "spawn_parallel_subagents",
        "semantic_code_search", "aag_findings", "aag_brief", "read_uploaded_file",
        "tool_metrics", "llm_response_metrics", "deploy_safe", "db_safe_write", "notify_channel",
        "add_agenda", "list_agendas", "get_agenda", "update_agenda",
        "decide_agenda", "search_agendas",
    ):
        from app.services.tool_executor import ToolExecutor
        _executor = ToolExecutor()
        return await _executor.execute(name, params)
    else:
        return f"[ERROR] 알 수 없는 도구: {name}"
