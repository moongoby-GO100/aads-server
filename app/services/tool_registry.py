"""
AADS-186A/186D: 도구 레지스트리 — Anthropic Tool Use API 포맷
- 각 도구에 input_examples 추가 (실제 AADS 데이터 기반)
- list_remote_dir/read_remote_file/query_database에 response_format 파라미터 추가
- 신규 고수준 워크플로우 도구: inspect_service, get_all_service_status, generate_directive
- AADS-186D: Tool Search Tool — defer_loading 메타데이터 추가
  * defer_loading: false → 상시 로드 (항상 Anthropic API에 포함)
  * defer_loading: true  → 온디맨드 (Tool Search Tool 검색 후 사용)
tool_group: 'system' | 'action' | 'search' | 'workflow' | 'all'
"""
from __future__ import annotations

from typing import Any, Dict, List

from app.core.project_config import SEARCH_PROJECT_ENUM, SSH_PROJECT_ENUM
from app.services import mockup_gate_rules as _mockup_rules
from app.services.session_relay import MAX_HOP as _SESSION_RELAY_MAX_HOP

# ─── AADS-186D: defer_loading 분류 ───────────────────────────────────────────
# false (상시 로드): AI가 매 요청마다 반드시 알아야 하는 핵심 도구
# true  (온디맨드):  특정 작업 시에만 필요한 도구
_DEFER_LOADING: Dict[str, bool] = {
    # ── Tier 1: 상시 로드 (내부 데이터, 빈번 사용) ──────────────────────
    "health_check": False,
    "get_all_service_status": False,
    "check_directive_status": False,
    "check_task_status": False,           # 작업 모니터 — 상시 로드
    "read_task_logs": False,              # 작업 로그 — 상시 로드
    "terminate_task": False,              # 작업 강제종료 — 상시 로드
    "capture_screenshot": False,          # 스크린샷 캡처 — 상시 로드
    "read_remote_file": False,           # 코드 분석 1순위 — 상시 로드
    "query_database": False,             # DB 조회 2순위 — 상시 로드
    "query_project_database": False,     # 프로젝트 DB 조회 — 상시 로드
    "todo_write": False,                 # 채팅 하단 TODO 명시 관리 — 상시 로드
    "propose_next_steps": False,         # 다음 단계를 승인 카드로 — 상시 로드
    "goal_register": False,
    "handover_write": False,             # 전 프로젝트 공통 핸드오버 정본 기록
    "handover_search": False,            # 현재 상태·과거 기록 검색
    "handover_export": True,             # Markdown 호환 내보내기
    "canonical_document_register": True, # 문서 정본 초안 리비전 등록 (승인 없음)
    "canonical_document_lookup": True,   # 문서 정본 등록 여부 조회 (읽기 전용)
    "canonical_document_review": True,   # 정본 최신 판본 초안→검토 전환 (PM·CEO 통합지시 한정, 승인 없음)
    "canonical_document_approve": True,  # 정본 위임 승인 (사람이 부여한 위임 + 교차검수 통과 조건, 위임 없으면 거절)
    "managed_cards_list": True,
    "managed_card_decide": True,
    "mockup_review_submit": True,        # 목업 검토 생성·리비전·제출·조회 (승인·철회 없음)
    "braming_lookup": True,
    "braming_manage": True,
    "skill_find": True,                  # 등록 스킬 검색 (읽기 전용)
    "skill_execute": True,               # active 스킬 실행 (read 즉시, 그 외 승인 게이트)
    "skill_load": True,                  # 파일 스킬(SKILL.md) 본문 로드 (읽기 전용)
    "list_project_databases": True,      # DB 목록 — 온디맨드
    "task_history": False,               # 작업 현황 — 빈번 조회
    "list_remote_dir": False,            # 파일 탐색 — 빈번 사용
    "dashboard_query": True,
    "server_status": True,
    "read_github_file": True,
    # ── Tier 2: 분석/탐색 (온디맨드) ─────────────────────────────────────
    "code_explorer": True,
    "semantic_code_search": True,
    "analyze_changes": True,
    "inspect_service": True,
    "aag_findings": True,
    "aag_brief": True,
    # ── Tier 3: 액션/실행 ────────────────────────────────────────────────
    "directive_create": False,           # 지시서 — 핵심 액션
    "generate_directive": False,
    "create_design_modification_request": False,
    "delegate_to_agent": False,          # Orchestrator 핵심
    "delegate_to_research": False,
    "spawn_subagent": False,              # 서브에이전트 — 핵심 위임 도구
    "spawn_parallel_subagents": True,     # 병렬 서브에이전트 — 지연 로드
    "run_agent_team": False,              # 멀티에이전트 팀 — 핵심 오케스트레이션
    "run_debate": True,                    # 다관점 토론 — 온디맨드 (CEO 요청 시)
    "session_relay_list": True,
    "session_relay_cancel": True,
    "ask_session": True,                   # 세션 간 협업 — 담당끼리 묻고 답함 (2026-09-14)
    "my_milestones": True,                 # 내 목표·마일스톤 조회 (2026-09-17)
    "report_milestone_done": True,         # 마일스톤 완료 신고 (2026-09-14)
    "confirm_milestone": True,             # 마일스톤 완료 판정 — 주도 (2026-09-14)
    "work_item_bind_job": True,            # 기존 러너 작업을 같은 범위 업무 카드에 연결
    "work_item_review": True,              # 업무 카드 인수/보완요청 — 담당 본인 제외 (2026-11-04)
    "work_item_change_set_execute": True,  # 승인된 변경안 실행 — 현재 턴 lease 로 execute_change_set (2026-11-04)
    "work_item_change_set_decide": True,  # 변경안 승인 경로 결정 (2026-12-01)
    "work_item_change_set_create": True,   # 업무 변경안 등록 — create_change_set+route_change_set 경유 (2026-11-11)
    "work_item_create": True,              # 목표·마일스톤 아래 epic/story/task 등록 — create_work_item 경유 (2026-11-11)
    "work_item_evidence_add": True,
    "work_item_submit_review": True,
    "save_note": True,
    "recall_notes": True,
    "delete_note": True,
    "learn_pattern": True,
    "cost_report": True,
    # ── Tier 4: 외부 검색 (온디맨드, API 비용) ───────────────────────────
    "web_search_brave": True,       # 온디맨드 — Brave 단독
    "web_search": False,             # 핵심 — 통합 검색 (Google→Naver→Kakao 폴백)
    "search_crawl_match": False,     # 핵심 — SearXNG+크롤링 매칭 보고서
    "jina_read": True,
    "crawl4ai_fetch": True,
    # ── Tier 5: 고비용/장시간 (온디맨드) ─────────────────────────────────
    "deep_research": True,
    "deep_crawl": True,
    "search_all_projects": True,
    # ── Tier 6: 브라우저 보조 (핵심 2개 상시로드, 나머지 온디맨드) ──────
    "browser_connect": False,      # Browser Bridge 연결/페어링
    "browser_navigate": False,     # 상시 로드 — AI가 항상 브라우저 접근 가능
    "browser_snapshot": False,     # 상시 로드 — 페이지 구조 확인 필수
    "browser_screenshot": True,
    "browser_click": True,
    "browser_fill": True,
    "browser_press_key": True,
    "browser_select_option": True,
    "browser_check": True,
    "browser_upload_file": True,
    "browser_download": True,
    "browser_tab_list": True,
    "browser_clear_site_session": True,
    "browser_dismiss_site_popups": True,
    "smart_browser": False,       # 채팅에서 승인 레시피 실행/E2E 레시피 등록
    "automation_draft": True,     # 대화로 업무 자동화 등록(초안 상태기계) — 온디맨드
    # ── 기타 ─────────────────────────────────────────────────────────────
    "code_execution": True,
    "observe": True,
    "query_decision_graph": True,       # 온디맨드 — 의존관계 탐색
    "llm_response_metrics": True,       # 온디맨드 — LLM 응답속도 통합 조회
    # ── AADS-190: 내보내기 + 스케줄러 ──────────────────────────────────
    "export_data": True,              # 온디맨드
    "schedule_task": True,            # 온디맨드
    "read_uploaded_file": False,      # 첨부파일 재읽기 — 상시 로드
    "unschedule_task": True,
    "list_scheduled_tasks": True,
    # ── Pipeline Runner: 호스트 독립 실행 (권장) ────────────────────
    "pipeline_runner_submit": False,  # 상시 로드 — 코드수정/배포 기본 도구
    "pipeline_runner_status": False,  # 상시 로드
    "pipeline_runner_approve": False, # 상시 로드
    "pipeline_review_adjudicate": False, # 원 세션 read-only 검수 폴백
    # Pipeline Runner: 레거시 Pipeline C 제거됨 — Runner로 대체
    # ── 원격 쓰기/실행/Git 도구 (AADS-190) ──────────────────────────
    "write_remote_file": False,       # 코드 수정 핵심 — 상시 로드
    "patch_remote_file": False,       # 코드 수정 핵심 — 상시 로드
    "run_remote_command": False,      # 명령 실행 핵심 — 상시 로드
    "deploy_safe": True,              # 배포 안전 실행 — 온디맨드
    "git_remote_add": True,           # Git — 온디맨드
    "git_remote_commit": True,
    "git_remote_push": True,
    "git_remote_status": True,
    "git_remote_create_branch": True,
    # ── PC Agent 도구 (AADS-195) ──────────────────────────────────────
    "pc_execute": False,              # 상시 로드 — 연결된 PC Agent 명령 실행 (deprecated → device_execute)
    "pc_list_agents": False,          # 상시 로드 — 연결된 PC Agent 조회 (deprecated → device_list)
    # ── 통합 디바이스 도구 (AADS-230) ────────────────────────────────────
    "device_command": False,          # 상시 로드 — Android 통합 device_command
    "device_execute": False,          # 상시 로드 — PC/Android/iOS 통합 디바이스 명령
    "device_list": False,             # 상시 로드 — 연결된 디바이스 목록
    # ── 미디어/생성 도구 ──────────────────────────────────────────────
    "generate_image": False,          # 핵심 — CEO 이미지 요청 빈번
    "edit_image": True,               # 온디맨드 — 입력 이미지 편집
    "generate_video": False,          # 핵심 — 비동기 동영상 생성 job
    "video_status": False,            # 핵심 — 동영상 job 상태 조회
    "video_download": True,           # 온디맨드 — 완료 영상 저장/메타데이터
    "local_model_queue_status": True, # 온디맨드 — CEO PC 로컬 모델 설치 큐 상태
    "local_model_install_test": True,  # 온디맨드 — 단일 큐 항목 prepare/install/test
    "generate_music": True,           # 온디맨드 — local_music async job
    "generate_three_d_asset": True,        # 온디맨드 — local_3d async job
    "media_job_status": True,         # 온디맨드 — 공통 media job 상태
    # ── 검색 도구 (한국어 특화) ───────────────────────────────────────
    "search_naver": False,            # 핵심 — 한국어 뉴스/블로그
    "search_naver_multi": True,       # 온디맨드
    "search_kakao": True,             # 온디맨드
    "search_searxng": False,           # 핵심 — SearXNG 메타검색 (무료, 무제한)
    "gemini_grounding_search": False, # 핵심 — 실시간 팩트 검색
    "search_chat_history": False,     # 핵심 — 이전 대화 검색
    "fetch_url": True,                # 온디맨드
    # ── 검증/팩트체크 ─────────────────────────────────────────────────
    "fact_check": False,              # 핵심 — CEO 수치/사실 검증 요청
    "fact_check_multiple": True,      # 온디맨드
    # ── 실행/샌드박스 ─────────────────────────────────────────────────
    "execute_sandbox": True,          # 온디맨드 — Docker 격리 실행
    "search_logs": True,              # 온디맨드
    # ── 알림/커뮤니케이션 ─────────────────────────────────────────────
    "send_telegram": False,           # 핵심 — CEO 알림
    "evaluate_alerts": True,          # 온디맨드
    "send_alert_message": True,       # 온디맨드
    # ── QA ────────────────────────────────────────────────────────────
    "visual_qa_test": True,           # 온디맨드
    # ── E2E Credential Vault ───────────────────────────────────────────
    "credential_list": True,          # 온디맨드
    "credential_register": True,      # 온디맨드
    "credential_delete": True,        # 온디맨드
    "vault_request_credential_input": True,  # 온디맨드
    "credential_test_login": True,    # 온디맨드
    "get_e2e_login_url": True,        # 온디맨드
    "google_sheets_register": True,   # 온디맨드
    "google_sheets_read": True,       # 온디맨드
    "google_sheets_update": True,     # 온디맨드
    "google_sheets_append": True,     # 온디맨드
    "google_sheets_write_records": True,  # 온디맨드
    "google_sheets_clear": True,      # 온디맨드
    "google_sheets_create": True,     # 온디맨드
    # ── CEO 아젠다 관리 ────────────────────────────────────────────────
    "add_agenda": False,              # 핵심 — CEO/CTO 아젠다 등록
    "list_agendas": False,            # 핵심 — 아젠다 목록 조회
    "get_agenda": False,              # 핵심 — 아젠다 단건 조회
    "update_agenda": False,           # 핵심 — 아젠다 상태 변경
    "decide_agenda": False,           # 핵심 — CEO 결정 기록
    "search_agendas": True,           # 온디맨드 — 키워드 검색
    "crawl4ai_fetch": True,  # 자동 추가
    "query_timeline": True,  # 자동 추가
    "recall_tool_result": True,  # 자동 추가
    "tool_metrics": True,  # 도구 통계 조회 — 온디맨드
    "crawl4ai_fetch": True,  # 자동 추가
    "db_safe_write": True,  # 자동 추가
    "notify_channel": True,  # 자동 추가
    "tool_layer_audit": True,  # 자동 추가
    "crawl4ai_fetch": True,  # 자동 추가
}

# 도구 카테고리 안내 (시스템 프롬프트 주입용 — context_builder.py에서 사용)
TOOL_CATEGORY_GUIDE = """\
## 도구 우선순위 가이드 (총 49개, 40개 LLM 등록)

### 🔴 Tier 1 — 즉시 사용 (내부 데이터, 무료, <3초) ★ 최우선
- read_remote_file: 원격 서버 소스 코드/설정 읽기 (AADS/KIS/GO100/SF/NTV2) — 코드 분석 1순위
- list_remote_dir: 원격 디렉터리 탐색/검색
- query_database: PostgreSQL SELECT — 데이터 확인 2순위 (AADS 내부 DB)
- query_project_database: 프로젝트별 원격 DB SELECT (KIS/GO100→PG, SF→MariaDB, NTV2→MySQL)
- list_project_databases: 프로젝트 DB 목록 및 연결 상태
- health_check: 서버 헬스체크 (68/211/114)
- get_all_service_status: 6개 서비스 상태 병렬 조회
- check_directive_status: 지시사항 진행 종합 확인
- check_task_status: Pipeline B/C 활성 작업 현황 + stall 감지
- read_task_logs: 작업 실행 로그 조회
- task_history: 작업 이력
- dashboard_query: 파이프라인 현황
- server_status: Docker 컨테이너 상태
- read_github_file: GitHub 문서 읽기

### 🟠 Tier 2 — 분석/탐색 (내부, 무료, 3~15초)
- code_explorer: 함수 호출 체인 추적 (depth 3)
- semantic_code_search: 벡터 코드 검색
- analyze_changes: Git 변경 + 위험도
- inspect_service: 서비스 종합 점검
- search_chat_history: 과거 대화 키워드/시맨틱 검색
- recall_tool_result: 과거 도구 결과 재참조 (재실행 불필요)
- query_timeline: 프로젝트 이벤트 시간순 이력
- query_decision_graph: 결정 의존관계 BFS 탐색

### 🟡 Tier 3 — 액션/실행 (요청 시 즉시)
- write_remote_file: 원격 서버 파일 쓰기 (자동 백업, SSH, 1MB 제한)
- patch_remote_file: 원격 서버 파일 부분 수정 (diff 기반 패치)
- run_remote_command: 원격 서버 명령 실행 (화이트리스트 60+개, 위험 명령 차단)
- git_remote_status/add/commit/push/create_branch: 원격 Git 조작
- directive_create / generate_directive: 지시서 생성
- delegate_to_agent / delegate_to_research: 작업 위임
- terminate_task: 활성 작업 강제 종료
- export_data: CSV/Excel/PDF 내보내기 → 다운로드 URL 반환
- schedule_task / unschedule_task / list_scheduled_tasks: 예약 작업 관리
- save_note / recall_notes / delete_note / learn_pattern: 기억 관리
- cost_report: 비용 분석

### 🟢 Tier 4 — 외부 검색 (API 비용, 3~10초)
- web_search_brave / web_search: 통합 웹 검색
- search_crawl_match: SearXNG 검색 + 선택 크롤링 + 본문 근거 매칭 + 종합 보고서
- jina_read / crawl4ai_fetch: URL 페이지 추출

### 🔵 Tier 5 — 고비용/장시간 (CEO 명시 요청 시)
- deep_research: Gemini Deep Research ($2~5, 3~10분)
- deep_crawl: 다수 URL 동시 크롤링
- search_all_projects: 6개 프로젝트 동시 검색

### ⚪ Tier 6 — 브라우저 (소스 분석 후 렌더링 확인 시)
- browser_connect/navigate/snapshot/screenshot/click/fill/press_key/select_option/check/upload_file/download/tab_list
- capture_screenshot: URL 스크린샷 캡처 → 이미지 URL 반환

### 🟣 Pipeline Runner — 코드수정/배포 (기본 권장)
- pipeline_runner_submit: 작업 제출 → 호스트 Runner가 Claude Code 독립 실행
- pipeline_runner_status: 작업 상태 조회
- pipeline_runner_approve: CEO 승인/거부 → 배포

### ⚫ Pipeline Runner — 레거시 도구 (Runner 사용 권장)
- pipeline_c_start/status/approve: 레거시, 특별한 경우에만

### 🤖 Agent 팀 — 서브에이전트 자동 분업
내장 서브에이전트 3종이 활성화되어 있습니다. 복잡한 작업 시 자동으로 분배됩니다:
- **researcher** (Sonnet): 코드 탐색, DB 조회, 로그 분석 등 조사 작업. 독립 컨텍스트에서 실행되므로 대량 조사에 효율적.
- **developer** (Sonnet): 코드 수정, 파일 작성, git 커밋/푸시. 변경 전 반드시 현재 코드 확인 후 수정.
- **qa** (Sonnet): 테스트 실행, 변경사항 검증, 에러 확인.
사용법: 복잡한 작업("서버 점검하고 에러 수정해") 시 Agent 도구로 서브에이전트를 호출하면 각자 독립 컨텍스트에서 병렬 작업 후 결과만 반환합니다. 간단한 질문에는 직접 답하세요.\
"""

# ─── AADS-188C Phase 2: 인텐트별 필수 도구 매핑 ──────────────────────────────
# 이 매핑에 있는 인텐트는 반드시 해당 도구가 호출되어야 한다.
INTENT_REQUIRED_TOOLS: Dict[str, list] = {
    # Tier 1: 반드시 해당 도구 호출 필요
    "task_query":         ["check_directive_status", "check_task_status"],
    "task_terminate":     ["terminate_task"],
    "screenshot":         ["capture_screenshot"],
    "status_check":       ["check_directive_status", "check_task_status", "get_all_service_status"],
    "health_check":       ["health_check"],
    "all_service_status": ["get_all_service_status"],
    "cost_report":        ["cost_report"],
    "dashboard":          ["dashboard_query"],
    "database_query":     ["query_project_database", "query_database"],
    "project_db":         ["query_project_database", "list_project_databases"],
    "export":             ["export_data"],
    "scheduler":          ["schedule_task", "list_scheduled_tasks"],
    "pipeline_runner":    ["pipeline_runner_submit", "pipeline_runner_status", "pipeline_runner_approve"],
    # pipeline_c 제거됨 — Runner로 대체
    "task_history":       ["task_history"],
    "file_read":          ["read_uploaded_file"],
    # Tier 2: 분석 인텐트
    "cto_code_analysis":  ["read_remote_file"],         # 소스 코드 우선
    "code_explorer":      ["code_explorer"],
    "analyze_changes":    ["analyze_changes"],
    "service_inspection": ["inspect_service"],
    # Tier 2.5: 코드 수정/배포 인텐트
    "code_modify":        ["read_remote_file", "write_remote_file", "patch_remote_file", "run_remote_command", "pipeline_runner_submit", "pipeline_runner_status", "pipeline_runner_approve"],
    "code_fix":           ["read_remote_file", "patch_remote_file", "run_remote_command", "pipeline_runner_submit", "pipeline_runner_status", "pipeline_runner_approve"],
    "deploy":             ["run_remote_command", "git_remote_status", "git_remote_add", "git_remote_commit", "git_remote_push", "pipeline_runner_submit", "pipeline_runner_status", "pipeline_runner_approve"],
    "git_operation":      ["git_remote_status", "git_remote_add", "git_remote_commit", "git_remote_push", "git_remote_create_branch"],
    "remote_execute":     ["run_remote_command", "read_remote_file"],
    # Tier 3: 액션 인텐트
    "directive":          ["generate_directive"],
    "directive_gen":      ["generate_directive"],
    "cto_directive":      ["generate_directive"],
    "design":             ["create_design_modification_request", "read_remote_file", "capture_screenshot"],
    "design_fix":         ["create_design_modification_request", "read_remote_file", "capture_screenshot", "pipeline_runner_submit"],
    # Tier 4: 외부 검색
    "search":             ["search_crawl_match", "search_searxng", "web_search"],
    "url_read":           ["jina_read"],
    # Tier 6: 브라우저 — 명시적 요청 시만
    "browser":            [
        "smart_browser", "automation_draft", "browser_connect", "browser_navigate", "browser_snapshot",
        "browser_screenshot", "browser_click", "browser_fill",
        "browser_press_key", "browser_select_option", "browser_check",
        "browser_upload_file", "browser_download", "browser_tab_list", "browser_clear_site_session", "browser_dismiss_site_popups",
    ],
    # CEO 아젠다 관리
    "agenda":             ["add_agenda", "list_agendas", "get_agenda", "update_agenda", "decide_agenda", "search_agendas"],
    "agenda_manage":      ["add_agenda", "list_agendas", "update_agenda"],
    "agenda_decide":      ["decide_agenda", "list_agendas"],
    "agenda_auto_detect": ["add_agenda", "list_agendas"],
}

# ─── 도구 스키마 정의 (Anthropic Tool Use 포맷) ──────────────────────────────

_BROWSER_SESSION_ID_DESC_SHORT = "특정 Browser Bridge session id"
_BROWSER_SESSION_ID_DESC = "특정 Browser Bridge session id. 지정하면 전역 active 세션을 바꾸지 않고 해당 세션에서 실행"


def browser_session_props(*, short_session_desc: bool = False) -> Dict[str, Any]:
    """browser_* 도구 공통 세션/레인 스키마. 호출마다 새 dict 를 돌려준다(도구별 변형 방지)."""
    return {
        "browser_session_id": {
            "type": "string",
            "description": _BROWSER_SESSION_ID_DESC_SHORT if short_session_desc else _BROWSER_SESSION_ID_DESC,
        },
        "browser_work_key": {
            "type": "string",
            "description": "서버 Playwright 세션 묶음 키. 같은 키로 이어서 호출하면 같은 서버 브라우저 세션/페이지를 재사용(navigate→snapshot→click 흐름 유지). 이 키만으로는 PC Agent 로 가지 않음",
        },
        "browser_lane": {
            "type": "string",
            "enum": ["server", "pc"],
            "description": "실행 레인. 기본 'server'(서버 Playwright, 일반/공개 사이트). 로컬 PC·로그인된 CEO 브라우저가 꼭 필요할 때만 'pc'(browser_work_key 와 함께). PC 경로는 90초 안에 끝나지 않으면 pc_agent_browser_timeout 오류를 반환하며 서버로 자동 전환하지 않음",
        },
    }


CLEAR_SITE_SESSION_DESCRIPTION = (
    "서버 브라우저 작업공간(browser_work_key)에서 지정한 사이트(origin)의 로그인 기록(쿠키·localStorage·sessionStorage)만 비운다. "
    "그 origin 의 호스트와 상위 등록 도메인(예: my.a-bly.com·.a-bly.com) 쿠키만 지우고, 다른 사이트·다른 작업공간·전역 프로필은 건드리지 않는다. "
    "로그인 레시피를 처음부터 녹화하려고 이미 로그인된 상태를 풀 때 쓴다. 결과는 지운 쿠키 개수와 도메인 목록뿐(값은 반환하지 않음). "
    "browser_work_key 와 origin(https://호스트) 이 모두 필수이며, 와일드카드·내부 도메인(*.newtalk.kr, localhost)은 거부한다. "
    "서버 레인 전용 — PC 레인(browser_lane=pc)은 지원하지 않는다."
)


def clear_site_session_schema() -> Dict[str, Any]:
    """browser_clear_site_session 입력 스키마. 호출마다 새 dict 를 돌려준다."""
    return {
        "type": "object",
        "properties": {
            **browser_session_props(short_session_desc=True),
            "browser_work_key": {
                "type": "string",
                "description": "로그인 기록을 비울 서버 브라우저 작업공간 키 (필수, 예: ably-admin). 이 작업공간만 영향받는다",
            },
            "origin": {
                "type": "string",
                "description": "비울 사이트 주소 (필수, https://호스트 형식, 예: https://my.a-bly.com). 경로·와일드카드 불가",
            },
        },
        "required": ["browser_work_key", "origin"],
    }


DISMISS_SITE_POPUPS_DESCRIPTION = (
    "서버 브라우저 작업공간(browser_work_key)의 현재 페이지에서 사이트 공지 팝업(모달·알림)을 위에서부터 하나씩 '닫기' 버튼으로만 닫는다. "
    "공지 모달이 겹쳐 로그아웃·다른 버튼을 가릴 때(ELEMENT_OBSCURED) 쓴다. 공용 허용목록(DB browser_site_overlays 의 approved 행, 초기값 my.a-bly.com)에 있는 사이트에서만 동작하고, "
    "그 밖은 site_not_allowlisted 로 거부한다. 팝업 안에서 라벨이 정확히 '닫기'/'Close'/'×' 인 버튼만 누르며, "
    "'하루 동안 보지 않기'·'다시 보지 않기'·신청·연동·확인·동의·결제·저장 버튼과 체크박스는 누르지 않는다. "
    "누를 때마다 그 팝업이 사라졌는지 확인하고 안 사라지면 1회 재시도 후 overlay_not_dismissible 로 중단한다. "
    "결과: closed_count, remaining_count, closed_popups(팝업 텍스트 앞 40자), remaining_reason. "
    "쿠키·저장소는 바꾸지 않는 일회성 닫기이며 강제 클릭을 쓰지 않는다. 서버 레인 전용 — PC 레인은 지원하지 않는다."
)


def dismiss_site_popups_schema() -> Dict[str, Any]:
    """browser_dismiss_site_popups 입력 스키마. 호출마다 새 dict 를 돌려준다."""
    return {
        "type": "object",
        "properties": {
            **browser_session_props(short_session_desc=True),
            "browser_work_key": {
                "type": "string",
                "description": "팝업을 닫을 서버 브라우저 작업공간 키 (필수, 예: ably-admin). 그 작업공간의 현재 페이지에서만 동작한다",
            },
            "max_close": {
                "type": "integer",
                "description": "이번 호출에서 닫을 팝업 최대 개수 (기본 10, 상한 20)",
                "minimum": 1,
                "maximum": 20,
            },
        },
        "required": ["browser_work_key"],
    }


def _goal_register_work_schema(child_key: str | None = None, child: dict | None = None) -> dict:
    properties = {
        "title": {"type": "string", "description": "한글 포함 제목"},
        "acceptance_criteria": {
            "type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1},
        },
    }
    if child_key:
        properties[child_key] = {"type": "array", "minItems": 1, "items": child}
    return {"type": "object", "properties": properties, "required": list(properties)}


_TOOLS: Dict[str, Dict[str, Any]] = {
    "managed_cards_list": {
        "name": "managed_cards_list",
        "description": "관리 세션에서 위임 결정 가능한 승인 카드와 대표님 결정이 필요한 카드를 조회합니다.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "managed_card_decide": {
        "name": "managed_card_decide",
        "description": "관리 세션에 위임된 승인 카드 하나를 결정합니다. 권한과 대상 제한은 서버가 검증합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["approved", "rejected"]},
                "reason": {"type": "string"},
            },
            "required": ["card_id", "decision", "reason"],
            "additionalProperties": False,
        },
    },
    "goal_register": {
        "name": "goal_register",
        "description": (
            "채팅 목표 등록 전용. 한글 제목, 마일스톤 3개 이상, 각 epic→story→task와 "
            "모든 완료/인수 기준을 검증해 한 트랜잭션으로 등록한다. active 생성, P0 상한 적용. "
            "milestone_index는 0부터 시작한다. 주도담당은 이 세션이 같은 프로젝트 담당이면 자동 지정하고, "
            "아니면 goal.owner_role_key 로 프로젝트의 활성 담당 역할을 지정한다. "
            "확정 불가 시 owner_required 와 candidates 가 오며 목표는 만들어지지 않는다. "
            "owner_role_key/owner_session_id 를 비우면 호출 채팅 세션이 주도담당이다. 호출 세션과 다른 "
            "세션이 주도담당으로 해석되면 confirm_foreign_owner_session=true 가 없을 때 등록이 거부된다 "
            "(실행 담당은 마일스톤 owner_session_id 로 지정). 성공 응답에 owner_session_id·owner_role_key 포함."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "object",
                    "properties": {key: {"type": "string"} for key in (
                        "project", "title", "description", "success_criteria", "priority",
                        "parent_goal_id", "owner_role_key",
                    )},
                    "required": ["project", "title", "description", "success_criteria", "priority"],
                },
                "milestones": {
                    "type": "array", "minItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                            "completion_criteria": {"type": "string"},
                            "sequence_order": {"type": "integer"},
                            "auto_advance": {"type": "boolean"},
                            "owner_role_key": {"type": "string", "maxLength": 100,
                                "description": "비우면 주도가 맡는다. 주도가 맡은 단계는 같은 프로젝트 다른 담당이 확인한다"},
                            "owner_session_id": {"type": "string", "format": "uuid",
                                "description": "같은 tenant·프로젝트의 실행 담당 세션. 비우면 주도가 맡는다. 주도가 맡은 단계는 같은 프로젝트 다른 담당이 확인한다"},
                            "epics": {"type": "array", "minItems": 1, "items":
                                _goal_register_work_schema("stories", _goal_register_work_schema(
                                    "tasks", _goal_register_work_schema()))},
                        },
                        "required": ["title", "description", "completion_criteria", "sequence_order", "auto_advance", "epics"],
                    },
                },
                "owner_session_id": {"type": "string", "description": "주도담당 세션 id. 생략 시 호출 세션."},
                "confirm_foreign_owner_session": {
                    "type": "boolean",
                    "description": "호출 세션이 아닌 세션을 주도담당으로 지정함을 명시 확인. 기본 false.",
                },
                "linked_jobs": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"milestone_index": {"type": "integer", "minimum": 0},
                                   "job_id": {"type": "string"}},
                    "required": ["milestone_index", "job_id"],
                }},
            },
            "required": ["goal", "milestones"],
        },
    },

    # ── 협업 그룹 ────────────────────────────────────────────────────────────
    "my_milestones": {
        "name": "my_milestones",
        "description": (
            "이 대화가 맡은 목표와 마일스톤을 봅니다. **마일스톤 id 를 얻는 "
            "유일한 방법입니다** — `report_milestone_done` 과 "
            "`confirm_milestone` 은 id 를 받아야 하는데, 지금까지 그 id 는 "
            "착수 지시 메시지에만 있었습니다. 그 메시지를 놓쳤거나 대화가 "
            "길어져 밀려났으면 아무것도 할 수 없었습니다. "
            "맡은 것이 무엇인지, 어디까지 왔는지 물으면 먼저 이것을 부르세요."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": ["mine", "lead", "all"],
                    "description": (
                        "mine = 내가 담당인 것(기본) · lead = 내가 주도인 목표의 "
                        "전체 마일스톤 · all = 둘 다"
                    ),
                },
                "include_done": {
                    "type": "boolean",
                    "description": "끝난 것도 포함할지. 기본 false — 할 일만 본다.",
                },
            },
            "required": [],
        },
    },
    "report_milestone_done": {
        "name": "report_milestone_done",
        "description": (
            "맡은 마일스톤을 끝냈다고 신고합니다. **완료가 아니라 확인 대기가 "
            "됩니다** — 주도가 근거를 보고 판정합니다. 근거 없이 신고할 수 "
            "없습니다. 완료 기준에 숫자가 있으면 before/after 를 넣으세요."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "milestone_id": {"type": "string", "description": "마일스톤 id"},
                "summary": {
                    "type": "string",
                    "description": "무엇을 했고 결과가 무엇인가. 20자 이상.",
                },
                "numbers": {
                    "type": "object",
                    "description": "완료 기준이 숫자면 필수. 예: {\"before\": 0.4, \"after\": 2.2}",
                },
                "refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "근거 — 커밋 sha, 리포트 경로, 잡 id 등",
                },
            },
            "required": ["milestone_id", "summary"],
        },
    },
    "confirm_milestone": {
        "name": "confirm_milestone",
        "description": (
            "담당이 신고한 마일스톤을 판정합니다. 주도만 씁니다. "
            "근거가 완료 기준을 만족하는지 보고 정하세요. "
            "**자기가 맡은 마일스톤은 판정할 수 없습니다** — 대표님께 올라갑니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "milestone_id": {"type": "string"},
                "ok": {
                    "type": "boolean",
                    "description": "true 면 판정 확정, false 면 반려(다시 하라)",
                },
                "negative": {
                    "type": "boolean",
                    "description": (
                        "제대로 했는데 **결과가 음성**일 때 true. 반려와 다릅니다 — "
                        "반려는 다시 하라는 것이고 음성은 다음을 다시 짜라는 것입니다."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "반려하거나 음성으로 판정할 때 사유. 담당에게 전달됩니다.",
                },
            },
            "required": ["milestone_id", "ok"],
        },
    },
    "work_item_bind_job": {
        "name": "work_item_bind_job",
        "description": "이미 제출된 러너 작업을 같은 테넌트·목표·마일스톤의 업무 카드에 연결합니다. 완료 작업은 기존 상태 동기화를 재실행합니다.",
        "input_schema": {"type": "object", "properties": {
            "job_id": {"type": "string"}, "work_item_id": {"type": "string"}},
            "required": ["job_id", "work_item_id"]},
    },
    "work_item_evidence_add": {
        "name": "work_item_evidence_add",
        "description": "업무 카드 증거를 첨부합니다. 다른 세션이 증거를 직접 확인한 뒤 같은 criterion_key와 "
                       "evidence_type=verify, payload={evidence_id: 증거 UUID}로 독립 확인을 기록할 수 있습니다.",
        "input_schema": {"type": "object", "properties": {
            "item_id": {"type": "string"},
            "evidence_type": {"type": "string", "enum": ["command", "test", "file", "commit", "job",
                              "acceptance_criterion", "api", "e2e", "rollup", "verify"]},
            "criterion_key": {"type": "string", "minLength": 1},
            "uri": {"type": "string"}, "payload": {"type": "object"},
        }, "required": ["item_id", "evidence_type", "criterion_key"]},
    },
    "work_item_submit_review": {
        "name": "work_item_submit_review",
        "description": "증거가 있는 업무 카드의 인수를 요청합니다. 완료된 마일스톤의 draft 카드도 제출할 수 있습니다.",
        "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"}},
                         "required": ["item_id"]},
    },
    "work_item_review": {
        "name": "work_item_review",
        "description": (
            "검토 대기(in_review) 중인 업무 카드를 인수(accept)하거나 보완 요청(request_changes)합니다. "
            "현재 채팅 세션이 검토자로 기록됩니다. **자기가 담당한 카드는 인수할 수 없고**"
            "(separation_of_duties), 다른 테넌트·접근 권한 밖 프로젝트의 카드도 안 됩니다. "
            "인수(accept)는 증거(work_item_evidence)가 1건 이상 있어야 합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "업무 카드(work_items) id"},
                "decision": {
                    "type": "string",
                    "enum": ["accept", "request_changes"],
                    "description": "accept=인수(완료), request_changes=보완 요청",
                },
                "reason": {
                    "type": "string",
                    "description": "request_changes 일 때 필수. 보완할 내용.",
                },
            },
            "required": ["item_id", "decision"],
        },
    },
    "work_item_change_set_execute": {
        "name": "work_item_change_set_execute",
        "description": (
            "승인(approved)된 업무 변경안(work_item_change_sets)을 실행합니다. "
            "현재 채팅 턴의 owner lease 로 execute_change_set 을 호출하며, 승인·patch_hash·정책 판정 검증과 "
            "outbox 기록은 기존 실행 로직이 그대로 수행합니다. approved 가 아닌 변경안, 다른 테넌트의 변경안은 "
            "실행하지 않고 이유를 반환합니다. 살아 있는 채팅 턴이 아니면 execution_owner_lease_invalid 가 그대로 반환됩니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "change_set_id": {"type": "string", "description": "업무 변경안(work_item_change_sets) id (UUID)"},
            },
            "required": ["change_set_id"],
        },
    },
    "work_item_change_set_decide": {
        "name": "work_item_change_set_decide",
        "description": (
            "업무 변경안을 승인하거나 반려합니다. 현재 채팅 세션이 결정자로 기록됩니다. "
            "자기 변경안은 결정할 수 없습니다(self_approval_denied). "
            "project_lead·independent_reviewer 경로에 배정된 세션만 결정할 수 있습니다. "
            "CEO 경로는 대표님 승인 카드로만 결정되며 이 도구로는 결정할 수 없습니다(ceo_owner_verification_required). "
            "실행(execute)은 하지 않습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "change_set_id": {"type": "string", "description": "변경안 UUID"},
                "decision": {"type": "string", "enum": ["approve", "reject"]},
                "reason": {"type": "string", "description": "반려 시 필수, 승인 시 선택"},
            },
            "required": ["change_set_id", "decision"],
        },
    },
    "work_item_change_set_create": {
        "name": "work_item_change_set_create",
        "description": (
            "업무 카드(work_item)에 대한 변경안을 등록합니다(승인 요청까지만 — 승인·실행은 하지 않습니다). "
            "기존 create_change_set + route_change_set 을 그대로 거치므로 patch 검증, patch_hash, base_version 충돌(409), "
            "idempotency_key 재전송 처리, 승인 경로 생성이 동일하게 적용됩니다. "
            "호출 세션이 대상 카드 프로젝트의 active 배정을 가졌거나 해당 목표의 주도 세션일 때만 허용되며, "
            "아니면 work_item_write_not_permitted 를 반환합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string", "description": "대상 업무 카드(work_items) id (UUID)"},
                "base_version": {"type": "integer", "description": "현재 카드 version (불일치 시 version_conflict)"},
                "patch": {"type": "array", "items": {"type": "object"}, "description": "변경 patch 연산 목록"},
                "action": {"type": "string", "enum": ["create", "update", "assign", "cancel", "execute", "accept"], "description": "기본 update"},
                "rationale": {"type": "string", "description": "변경 이유"},
                "expected_effect": {"type": "string", "description": "기대 효과"},
                "rollback_plan": {"type": "string", "description": "되돌리는 방법"},
                "idempotency_key": {"type": "string", "description": "재시도 안전 키 (같은 키·같은 내용이면 기존 변경안 반환)"},
                "environment": {"type": "string", "enum": ["dev", "staging", "production"], "description": "기본 dev"},
                "risk_factors": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["target_id", "base_version", "patch", "rationale", "expected_effect", "rollback_plan", "idempotency_key"],
        },
    },
    "work_item_create": {
        "name": "work_item_create",
        "description": (
            "목표(goal)·마일스톤 아래에 epic/story/task 업무 카드를 등록합니다. 기존 create_work_item 을 그대로 거치므로 "
            "계층 검증(epic 은 parent 없음, story→epic, task→story), 마일스톤 소속, idempotency_key, 테넌트 검증이 동일하게 "
            "적용됩니다. acceptance_criteria 는 1개 이상 필수입니다. "
            "호출 세션이 해당 프로젝트의 active 배정을 가졌거나 해당 목표의 주도 세션일 때만 허용되며, "
            "아니면 work_item_write_not_permitted 를 반환합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "goal_id": {"type": "string", "description": "목표 id (UUID)"},
                "type": {"type": "string", "enum": ["epic", "story", "task"]},
                "milestone_id": {"type": "string", "description": "목표 소속 마일스톤 id (UUID)"},
                "parent_id": {"type": "string", "description": "상위 카드 id. epic 은 생략, story/task 는 필수"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "acceptance_criteria": {"type": "array", "items": {}, "description": "완료 기준 (1개 이상 필수)"},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                "assignment_id": {"type": "string", "description": "배정(project_role_assignments) id — 선택"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["goal_id", "type", "milestone_id", "title", "acceptance_criteria", "idempotency_key"],
        },
    },
    "session_relay_list": {
        "name": "session_relay_list", "description": "이 세션에서 보낸 대기 지시를 조회합니다.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "session_relay_cancel": {
        "name": "session_relay_cancel", "description": "이 세션에서 보낸 대기 지시를 취소합니다.",
        "input_schema": {"type": "object", "properties": {
            "relay_id": {"type": "string", "description": "전체 UUID 또는 유일한 앞 8자리"},
            "reason": {"type": "string", "description": "공백 제외 5자 이상 취소 사유"},
        }, "required": ["relay_id", "reason"], "additionalProperties": False},
    },
    "ask_session": {
        "name": "ask_session",
        "description": (
            "다른 담당에게 묻고 답을 받습니다. 이미 대화 중이면 추가지시로 대기열에 들어갑니다. 답은 **나중에** 이 대화로 자동으로 "
            "들어오므로 기다리지 말고 다른 일을 계속하세요. "
            "자기 담당 범위를 벗어나는 판단이 필요할 때 씁니다 — 예를 들어 진입 시점을 "
            "바꾸려 할 때 실매매 담당에게 슬리피지 영향을 묻습니다. "
            f"한 줄기당 {_SESSION_RELAY_MAX_HOP}회까지만 오갈 수 있습니다. "
            "긴급 전달은 진행 중인 답변을 끊고 반영될 수 있으니 지금 멈추거나 바로잡아야 할 때만 쓰세요. "
            "승인 권한이 생기지 않습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": (
                        "담당 역할 키, 한글 담당 이름, 또는 세션 id. "
                        "#310 하네스: 'StrategyCardLead'(주도) · 'WaveEngineOwner' · "
                        "'LiveTradingOwner' · 'DataEngineOwner' · 'StockDiscoveryOwner' · "
                        "'BacktestEngineOwner' · 'MLModelOwner' · 'OpsInfraOwner'. "
                        "한글('데이터엔진담당')로 불러도 찾습니다."
                    ),
                },
                "question": {
                    "type": "string",
                    "description": "무엇을 묻는지. 한 번에 하나만 묻습니다.",
                },
                "context": {
                    "type": "string",
                    "description": "같이 보낼 내용 (선택). 판단에 필요한 수치나 코드 조각.",
                },
                "urgent": {"type": "boolean", "default": False, "description": "긴급 전달 요청 여부."},
                "urgent_reason": {
                    "type": "string",
                    "description": "urgent=true일 때 필수. 지금 바로잡아야 하는 이유를 공백 제외 10자 이상 적으세요.",
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "묻는 쪽(이 대화)의 세션 id (선택). 보통 서버가 자동으로 채운다. "
                        "`origin_session_missing` 이 났을 때만 직접 넣는다."
                    ),
                },
            },
            "required": ["target", "question"],
        },
        "input_examples": [
            {"target": "LiveTradingOwner",
             "question": "진입을 15초 당기면 그 시간대 슬리피지가 어떻게 되나?",
             "context": "현재 진입 지연 45초, 평균 체결가 괴리 0.12%"},
            {"target": "DataEngineOwner",
             "question": "card310-pit 데이터셋에 미래 정보 누출이 있나?"},
        ],
        "allowed_callers": ["code_execution_20250825"],
    },

    # ── system 그룹 ──────────────────────────────────────────────────────────
    "health_check": {
        "name": "health_check",
        "description": "AADS 서버 헬스체크. contabo116/contabo14/cafe24_114의 프로세스, 메모리, 디스크 상태를 조회합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "조회할 서버. 'all'(기본), '68', '211', '114'",
                    "enum": ["all", "68", "211", "114"],
                }
            },
            "required": [],
        },
        "input_examples": [
            {"server": "all"},
            {"server": "68"},
        ],
        "allowed_callers": ["code_execution_20250825"],
    },
    "dashboard_query": {
        "name": "dashboard_query",
        "description": "AADS 파이프라인 대시보드 조회. pending/running/done 작업 목록, 회로 차단기 상태, 최근 실행 내역을 반환합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filter_status": {
                    "type": "string",
                    "description": "필터링할 상태. 'all'(기본), 'pending', 'running', 'done', 'failed'",
                    "enum": ["all", "pending", "running", "done", "failed"],
                },
                "limit": {
                    "type": "integer",
                    "description": "반환할 최대 항목 수 (기본 10)",
                },
            },
            "required": [],
        },
        "input_examples": [
            {"filter_status": "all"},
            {"filter_status": "running", "limit": 5},
        ],
    },
    "task_history": {
        "name": "task_history",
        "description": "최근 완료/실패한 작업 이력을 DB에서 조회합니다. task_id, title, status, completed_at 포함.",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "반환할 최대 항목 수 (기본 10)",
                },
                "project": {
                    "type": "string",
                    "description": "필터링할 프로젝트명 (예: 'AADS', 'SF', 'KIS'). 미입력 시 전체.",
                },
            },
            "required": [],
        },
        "input_examples": [
            {"limit": 10},
            {"project": "AADS", "limit": 5},
            {"project": "KIS"},
        ],
    },
    "server_status": {
        "name": "server_status",
        "description": "서버 인프라 상태 요약 조회. Docker 컨테이너 상태, 포트, 메모리 사용량 포함.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
        "input_examples": [{}],
    },
    # ── action 그룹 ──────────────────────────────────────────────────────────
    "directive_create": {
        "name": "directive_create",
        "description": "지시서 블록을 생성합니다. >>>DIRECTIVE_START 포맷으로 반환. CEO 확인 후 시스템에 제출됩니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "작업 ID (예: AADS-186)"},
                "title": {"type": "string", "description": "작업 제목"},
                "priority": {"type": "string", "enum": ["P0-CRITICAL", "P1-HIGH", "P2-MEDIUM", "P3-LOW"]},
                "size": {"type": "string", "enum": ["XS", "S", "M", "L", "XL"]},
                "model": {"type": "string", "enum": ["haiku", "sonnet", "opus"]},
                "description": {"type": "string", "description": "작업 상세 설명"},
                "depends_on": {"type": "string", "description": "선행 작업 ID (선택)"},
            },
            "required": ["task_id", "title", "priority", "size", "model", "description"],
        },
        "input_examples": [
            {
                "task_id": "NTV2-045",
                "title": "NTV2 헬스체크 실패 수정",
                "priority": "P1-HIGH",
                "size": "S",
                "model": "sonnet",
                "description": "NTV2 cafe24_114 헬스체크 엔드포인트가 500 에러 반환. 원인 파악 후 수정.",
            },
            {
                "task_id": "AADS-190",
                "title": "대시보드 통계 카드 추가",
                "priority": "P2-MEDIUM",
                "size": "M",
                "model": "sonnet",
                "description": "ops/page.tsx에 일별 비용 트렌드 차트 추가.",
                "depends_on": "AADS-189",
            },
        ],
    },
    "create_design_modification_request": {
        "name": "create_design_modification_request",
        "description": (
            "Design Studio 수정 요청 카드를 생성하고 선택적으로 컨텍스트팩을 즉시 빌드합니다. "
            "채팅 AI가 디자인 수정 운영을 시작할 때 화면, 허용/금지 범위, 검수 기준을 고정하는 도구입니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project_key": {
                    "type": "string",
                    "description": "프로젝트 키. 기본 AADS.",
                    "enum": SSH_PROJECT_ENUM,
                    "default": "AADS",
                },
                "screen_id": {
                    "type": "string",
                    "description": "design_screens.id UUID. 모르면 생략 가능.",
                },
                "screen_route": {
                    "type": "string",
                    "description": "screen_id를 모를 때 찾을 화면 route 예: /chat, /admin/tasks.",
                },
                "user_prompt": {
                    "type": "string",
                    "description": "사용자의 디자인 수정 요청 원문.",
                },
                "request_type": {
                    "type": "string",
                    "description": "수정 유형.",
                    "enum": ["spacing_density", "visual_hierarchy", "color_brand", "typography", "component_consistency", "responsive", "interaction", "content_clarity", "workflow_layout", "other"],
                    "default": "other",
                },
                "allowed_scope": {
                    "type": "array",
                    "description": "변경 허용 범위 목록.",
                    "items": {"type": "string"},
                },
                "forbidden_scope": {
                    "type": "array",
                    "description": "변경 금지 범위 목록.",
                    "items": {"type": "string"},
                },
                "acceptance_criteria": {
                    "type": "array",
                    "description": "완료 검수 기준 목록.",
                    "items": {"type": "string"},
                },
                "build_context": {
                    "type": "boolean",
                    "description": "생성 직후 컨텍스트팩 빌드 여부. 기본 true.",
                    "default": True,
                },
            },
            "required": ["user_prompt"],
        },
        "input_examples": [
            {
                "project_key": "AADS",
                "screen_route": "/chat",
                "user_prompt": "채팅 입력창에서 디자인 수정 요청을 바로 만들 수 있게 해줘",
                "request_type": "workflow_layout",
                "allowed_scope": ["채팅 입력 영역과 작업 카드 UI"],
                "forbidden_scope": ["채팅 SSE, 인증, DB 스키마 변경"],
                "acceptance_criteria": ["모바일에서 겹침 없음", "컨텍스트팩 생성 링크 제공"],
            },
        ],
    },
    "read_github_file": {
        "name": "read_github_file",
        "description": (
            "GitHub 저장소 파일을 읽습니다. "
            "사용 가능한 리포: aads-docs(HANDOVER/CEO-DIRECTIVES), aads-server(백엔드), aads-dashboard(프론트). "
            "⚠️ SF/NTV2/GO100/KIS 프로젝트는 GitHub 리포 없음 → read_remote_file(SSH) 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {
                    "type": "string",
                    "description": "저장소명 또는 전체 경로 (예: 'aads-docs', 'aads-server', 'moongoby-GO100/aads-dashboard')",
                },
                "path": {
                    "type": "string",
                    "description": "파일 경로 (예: 'HANDOVER.md', 'app/services/chat_service.py')",
                },
                "branch": {
                    "type": "string",
                    "description": "브랜치 이름 (기본: 'main')",
                },
            },
            "required": ["repo", "path"],
        },
        "input_examples": [
            {"repo": "aads-docs", "path": "HANDOVER.md"},
            {"repo": "aads-server", "path": "app/services/chat_service.py", "branch": "main"},
        ],
    },
    "query_database": {
        "name": "query_database",
        "description": "PostgreSQL DB에 SELECT 쿼리를 실행합니다. 읽기 전용 (SELECT만 허용).",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "실행할 SELECT SQL 쿼리 (SELECT만 허용, 최대 1000자)",
                },
                "limit": {
                    "type": "integer",
                    "description": "반환할 최대 행 수 (기본 20, 최대 100)",
                },
                "response_format": {
                    "type": "string",
                    "description": "응답 형식. 'concise'(기본, 행 수+핵심 컬럼) | 'detailed'(전체 내용+메타데이터)",
                    "enum": ["concise", "detailed"],
                    "default": "concise",
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {
                "query": "SELECT count(*) FROM chat_messages WHERE created_at > now() - interval '1 day'",
            },
            {
                "query": "SELECT task_id, title, status FROM directive_lifecycle ORDER BY completed_at DESC LIMIT 10",
                "response_format": "concise",
            },
            {
                "query": "SELECT model_used, SUM(cost) as total_cost FROM chat_messages GROUP BY model_used",
                "response_format": "detailed",
            },
        ],
        "allowed_callers": ["code_execution_20250825"],
    },
    "query_project_database": {
        "name": "query_project_database",
        "description": "프로젝트별 원격 DB에 SELECT 쿼리를 실행합니다. KIS(주식자동매매), GO100, SF, NTV2 프로젝트의 PostgreSQL DB에 직접 접근. SELECT/WITH/EXPLAIN만 허용, 민감 컬럼 자동 마스킹.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명. KIS(주식자동매매), GO100, SF, NTV2 중 하나.",
                    "enum": SSH_PROJECT_ENUM,
                },
                "query": {
                    "type": "string",
                    "description": "실행할 SELECT SQL 쿼리 (최대 2000자). SELECT/WITH/EXPLAIN만 허용.",
                },
                "limit": {
                    "type": "integer",
                    "description": "반환할 최대 행 수 (기본 100, 최대 1000)",
                    "default": 100,
                },
                "db_name": {
                    "type": "string",
                    "description": "DB 이름 (미지정 시 프로젝트 메인 DB 사용). NTV2 V1: project=NTV2, db_name=autoda. GO100 보관 DB: project=GO100, db_name=go100_history",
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
        "input_examples": [
            {"project": "KIS", "query": "SELECT count(*) FROM users"},
            {"project": "KIS", "query": "SELECT id, username, created_at FROM users ORDER BY created_at DESC LIMIT 10"},
            {"project": "KIS", "query": "SELECT symbol, side, qty, price, status FROM auto_trade_orders WHERE created_at > now() - interval '1 day' ORDER BY created_at DESC", "limit": 50},
            {"project": "NTV2", "query": "SHOW TABLES", "db_name": "autoda"},
        ],
    },
    "list_project_databases": {
        "name": "list_project_databases",
        "description": "설정된 프로젝트 DB 목록과 연결 상태를 조회합니다. 어떤 프로젝트 DB가 사용 가능한지 확인할 때 사용.",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
        "input_examples": [{}],
    },
    # ── AADS-190: 내보내기 도구 ────────────────────────────────────────────
    "export_data": {
        "name": "export_data",
        "description": "데이터를 Excel/CSV/PDF 파일로 내보내 다운로드 링크를 제공합니다. 직접 데이터 전달 또는 project+query로 자동 조회 가능.",
        "input_schema": {
            "type": "object",
            "properties": {
                "data": {
                    "type": "array",
                    "description": "내보낼 데이터 (dict 배열). project+query 지정 시 생략 가능.",
                    "items": {"type": "object"},
                },
                "project": {
                    "type": "string",
                    "description": "data 없을 때 자동 조회할 프로젝트 (KIS/GO100/SF/NTV2)",
                    "enum": SSH_PROJECT_ENUM,
                },
                "query": {
                    "type": "string",
                    "description": "data 없을 때 자동 조회할 SELECT 쿼리",
                },
                "format": {
                    "type": "string",
                    "description": "출력 포맷: csv, xlsx(기본), pdf",
                    "enum": ["csv", "xlsx", "pdf"],
                    "default": "xlsx",
                },
                "title": {"type": "string", "description": "파일 제목 (선택)"},
                "filename": {"type": "string", "description": "파일명 (선택, 자동 생성)"},
                "limit": {"type": "integer", "description": "쿼리 최대 행 수 (기본 1000)", "default": 1000},
            },
        },
        "input_examples": [
            {"project": "KIS", "query": "SELECT id, email, is_active FROM users", "format": "xlsx", "title": "KIS 사용자 목록"},
            {"project": "KIS", "query": "SELECT symbol, side, qty, price, status FROM orders ORDER BY created_at DESC", "format": "csv"},
            {"data": [{"name": "A", "value": 100}, {"name": "B", "value": 200}], "format": "xlsx"},
        ],
    },
    # ── AADS-190: 스케줄러 도구 ────────────────────────────────────────────
    "schedule_task": {
        "name": "schedule_task",
        "description": "예약 작업을 등록합니다. 매일/매주/주기적 서버 점검, DB 조회, URL 체크 등을 예약. cron의 hour·minute·day_of_week는 모두 KST(Asia/Seoul) 기준이며, 범위·목록 예는 hour='9-15', day_of_week='mon-fri'입니다. 등록 결과의 다음 실행 3회(next_runs)를 KST 요일로 확인하세요. 결과는 텔레그램과 연결된 채팅 세션으로 보고하고, 필요 시 해당 세션의 AI 후속 반응을 트리거합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "작업 이름 (고유 ID)"},
                "schedule_type": {
                    "type": "string",
                    "description": "스케줄 유형: cron(반복), interval(주기), once(1회)",
                    "enum": ["cron", "interval", "once"],
                },
                "action_type": {
                    "type": "string",
                    "description": "실행 유형: remote_command, health_check, db_query, url_check",
                    "enum": ["remote_command", "health_check", "db_query", "url_check"],
                },
                "action_config": {
                    "type": "object",
                    "description": "실행 설정. remote_command: {project, command}, db_query: {project, query}, url_check: {url}",
                },
                "schedule_config": {
                    "type": "object",
                    "description": "스케줄 설정. cron: {hour, minute, day_of_week}. hour·minute·day_of_week는 모두 KST(Asia/Seoul) 기준. 범위·목록 예: hour='9-15', day_of_week='mon-fri'. 등록 결과의 다음 실행 3회(next_runs)를 KST 요일로 확인. interval: {minutes 또는 hours}, once: {delay_minutes}",
                },
                "report_to_session": {
                    "type": "boolean",
                    "description": "실행 결과를 연결된 채팅 세션에 자동 보고할지 여부. 기본 true.",
                },
                "report_session_id": {
                    "type": "string",
                    "description": "자동 보고 대상 세션 ID. 생략하면 현재 채팅 세션에 묶습니다.",
                },
                "trigger_session_reaction": {
                    "type": "boolean",
                    "description": "자동 보고 후 해당 세션 AI 후속 반응을 트리거할지 여부. 기본 true.",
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
        "input_examples": [
            {"name": "매일아침서버점검", "schedule_type": "cron", "action_type": "health_check", "action_config": {}, "schedule_config": {"hour": 9, "minute": 0}},
            {"name": "KIS디스크체크", "schedule_type": "interval", "action_type": "remote_command", "action_config": {"project": "KIS", "command": "df -h"}, "schedule_config": {"hours": 6}},
            {"name": "1회테스트", "schedule_type": "once", "action_type": "url_check", "action_config": {"url": "https://aads.newtalk.kr"}, "schedule_config": {"delay_minutes": 5}},
        ],
    },
    "unschedule_task": {
        "name": "unschedule_task",
        "description": "등록된 예약 작업을 삭제합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "삭제할 작업 이름"},
            },
            "required": ["name"],
        },
        "input_examples": [{"name": "매일아침서버점검"}],
    },
    "list_scheduled_tasks": {
        "name": "list_scheduled_tasks",
        "description": "등록된 예약 작업 목록과 다음 실행 시간을 조회합니다.",
        "input_schema": {"type": "object", "properties": {}},
        "input_examples": [{}],
    },
    "read_remote_file": {
        "name": "read_remote_file",
        "description": (
            "프로젝트 서버의 파일을 읽습니다 (SSH 자동 매핑, Claude Code Read tool과 동일). "
            "AADS=contabo116(/root/aads/), KIS/GO100=contabo14(/root/kis-autotrade-v4/), "
            "SF=cafe24_114(/data/shortflow/), NTV2=cafe24_114(/var/www/newtalk/). "
            "기본 2000줄 읽기, offset/limit으로 대용량 파일 분할 읽기 가능. "
            "⚠️ AADS는 read_github_file도 가능하지만, SF/NTV2/KIS/GO100은 이 도구만 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (서버 자동 매핑).",
                    "enum": SSH_PROJECT_ENUM,
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 경로 (예: app/main.py, config.py)",
                },
                "offset": {
                    "type": "integer",
                    "description": "읽기 시작 줄 번호 (1부터). 생략 시 처음부터.",
                },
                "limit": {
                    "type": "integer",
                    "description": "읽을 최대 줄 수 (기본 2000, 제한 없음).",
                },
            },
            "required": ["project", "file_path"],
        },
        "input_examples": [
            {"project": "GO100", "file_path": "backend/app/main.py"},
            {"project": "KIS", "file_path": "backend/app/core/config.py", "response_format": "concise"},
            {"project": "NTV2", "file_path": "srv/newtalk-v2/app/Http/Controllers/AuthController.php", "response_format": "detailed"},
        ],
        "allowed_callers": ["code_execution_20250825"],
    },
    "list_remote_dir": {
        "name": "list_remote_dir",
        "description": "원격 서버의 디렉터리/파일을 검색합니다 (SSH). 프로젝트별 서버(KIS/GO100/SF/NTV2)에서 파일 목록 또는 키워드 검색.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명. AADS, KIS, GO100, SF, NTV2 중 하나.",
                    "enum": SSH_PROJECT_ENUM,
                },
                "path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 경로 (선택, 기본: 루트)",
                    "default": "",
                },
                "keyword": {
                    "type": "string",
                    "description": "파일명 검색어 (선택). 포함된 파일만 나열.",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "탐색 깊이 (기본 3, 최대 5)",
                },
                "response_format": {
                    "type": "string",
                    "description": "응답 형식. 'concise'(기본, 파일명 목록) | 'detailed'(크기/수정일/권한 포함)",
                    "enum": ["concise", "detailed"],
                    "default": "concise",
                },
            },
            "required": ["project"],
        },
        "input_examples": [
            {"project": "KIS", "path": "", "keyword": "config"},
            {"project": "SF", "path": "/data/shortflow", "max_depth": 2, "response_format": "concise"},
            {"project": "NTV2", "keyword": "Controller", "response_format": "detailed"},
        ],
        "allowed_callers": ["code_execution_20250825"],
    },
    # ── 원격 쓰기/실행/Git 도구 (AADS-190) ──────────────────────────────
    "write_remote_file": {
        "name": "write_remote_file",
        "description": (
            "원격 서버 파일 쓰기 (SSH). 기존 파일은 자동 백업(.bak_aads). "
            "민감 파일(.env, .ssh 등) 차단. 최대 1MB. "
            "KIS/GO100=contabo14, SF/NTV2=cafe24_114. AADS는 로컬(contabo116)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명",
                    "enum": SSH_PROJECT_ENUM,
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 경로 (예: app/main.py)",
                },
                "content": {
                    "type": "string",
                    "description": "파일에 쓸 전체 내용",
                },
                "backup": {
                    "type": "boolean",
                    "description": "기존 파일 백업 여부 (기본 true)",
                    "default": True,
                },
                **_mockup_rules.BUNDLE_TOOL_PROPERTIES,
            },
            "required": ["project", "file_path", "content"],
        },
        "input_examples": [
            {"project": "GO100", "file_path": "backend/app/test.py", "content": "print('hello')"},
        ],
    },
    "patch_remote_file": {
        "name": "patch_remote_file",
        "description": (
            "원격 서버 파일 부분 수정 (diff 기반). old_string을 찾아 new_string으로 교체. "
            "정확히 1회만 매치되어야 함 (중복 시 실패). 자동 백업 포함. "
            "전체 파일 재작성보다 안전 — 부분 수정 시 우선 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명",
                    "enum": SSH_PROJECT_ENUM,
                },
                "file_path": {
                    "type": "string",
                    "description": "WORKDIR 기준 상대 경로",
                },
                "old_string": {
                    "type": "string",
                    "description": "교체할 기존 문자열 (정확히 1회 매치 필요)",
                },
                "new_string": {
                    "type": "string",
                    "description": "새 문자열",
                },
                **_mockup_rules.BUNDLE_TOOL_PROPERTIES,
            },
            "required": ["project", "file_path", "old_string", "new_string"],
        },
        "input_examples": [
            {"project": "KIS", "file_path": "backend/app/main.py", "old_string": "DEBUG = True", "new_string": "DEBUG = False"},
        ],
    },
    "run_remote_command": {
        "name": "run_remote_command",
        "description": (
            "원격 서버에서 명령 실행 (SSH, 화이트리스트 제한). "
            "허용: systemctl, docker, pip, python, pytest, cat, df, free, ps, tail, head, "
            "grep, find, ls, uptime, crontab, nginx, supervisorctl, journalctl, ss, curl, git 등. "
            "차단: rm -rf, DROP, shutdown, reboot 등 위험 명령."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (서버+workdir 자동 매핑)",
                    "enum": SSH_PROJECT_ENUM,
                },
                "command": {
                    "type": "string",
                    "description": "실행할 명령어 (화이트리스트 검사)",
                },
            },
            "required": ["project", "command"],
        },
        "input_examples": [
            {"project": "KIS", "command": "git status --short"},
            {"project": "SF", "command": "docker ps"},
            {"project": "KIS", "command": "supervisorctl status"},
        ],
    },
    "deploy_safe": {
        "name": "deploy_safe",
        "description": "AADS 무중단 배포 (reload/bluegreen/restart-single)",
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "description": "배포 모드",
                    "enum": ["reload", "bluegreen", "restart-single"],
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "true면 명령만 반환하고 실행하지 않음",
                    "default": True,
                },
                "async_mode": {
                    "type": "boolean",
                    "description": "true면 사전 health 확인 후 배포를 백그라운드로 시작하고 즉시 반환. bluegreen 실배포는 기본 async",
                    "default": True,
                },
                "wait_for_completion": {
                    "type": "boolean",
                    "description": "true면 bluegreen 실배포도 완료/후속 health까지 기다림",
                    "default": False,
                },
                "service": {
                    "type": "string",
                    "description": "restart-single 모드에서 재시작할 서비스명",
                },
            },
            "required": ["mode"],
        },
        "input_examples": [
            {"mode": "reload"},
            {"mode": "bluegreen", "dry_run": False},
            {"mode": "bluegreen", "dry_run": False, "async_mode": True},
            {"mode": "bluegreen", "dry_run": False, "wait_for_completion": True},
            {"mode": "restart-single", "service": "litellm"},
        ],
    },
    # ── AADS-195 Phase 3: PC Agent 도구 ──────────────────────────────────
    "pc_execute": {
        "name": "pc_execute",
        "description": (
            "연결된 PC Agent에 명령을 전송하고 결과를 수신합니다. "
            "지원 명령: shell, cmd, powershell, screenshot, file_list, file_read, file_write, file_upload, "
            "file_download, process_list, "
            "kakao_send, kakao_read, browser_auto, input_control, window_control, macro, "
            "system_info, app_launch, screen_stream"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "PC Agent ID (1대만 연결 시 자동 선택)",
                },
                "command_type": {
                    "type": "string",
                    "description": (
                        "실행할 명령 유형 (shell, cmd, powershell, screenshot, file_list, file_read, file_write, "
                        "file_upload, file_download, "
                        "process_list, kakao_send, kakao_read, browser_auto, input_control, "
                        "window_control, macro, system_info, app_launch 등)"
                    ),
                },
                "params": {
                    "type": "object",
                    "description": (
                        "명령별 파라미터 (예: shell→{\"command\":\"dir\"}, "
                        "kakao_send→{\"target\":\"이름\",\"message\":\"내용\"})"
                    ),
                },
            },
            "required": ["command_type"],
        },
    },
    "pc_list_agents": {
        "name": "pc_list_agents",
        "description": "[deprecated → device_list] 현재 WebSocket으로 연결된 PC Agent 목록을 조회합니다.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    "device_command": {
        "name": "device_command",
        "description": (
            "Android 디바이스에 통합 device_command를 실행합니다. "
            "지원 명령: screenshot, install_apk, list_apps, tap, swipe, input_text, get_device_info. "
            "device_id를 생략하면 연결된 단일 디바이스를 자동 선택합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "device_id": {
                    "type": "string",
                    "description": "대상 Android 디바이스 ID 또는 Android Agent ID (1대 연결 시 생략 가능)",
                },
                "command": {
                    "type": "string",
                    "enum": [
                        "screenshot",
                        "install_apk",
                        "list_apps",
                        "tap",
                        "swipe",
                        "input_text",
                        "get_device_info",
                    ],
                    "description": "실행할 Android device_command",
                },
                "args": {
                    "type": "object",
                    "description": (
                        "명령별 파라미터. "
                        "예: tap→{\"x\":120,\"y\":240}, "
                        "swipe→{\"x1\":100,\"y1\":500,\"x2\":100,\"y2\":120,\"duration_ms\":400}, "
                        "install_apk→{\"apk_path\":\"/tmp/app.apk\"}"
                    ),
                    "default": {},
                },
            },
            "required": ["command"],
        },
    },
    "device_execute": {
        "name": "device_execute",
        "description": (
            "연결된 디바이스(PC/Android/iOS)에 명령을 실행합니다. "
            "PC 명령은 shell/cmd/powershell/system_info/process_list/file_list/file_read/file_write/"
            "file_upload/file_download/app_launch를 포함합니다. "
            "디바이스가 1대면 agent_id 생략 가능."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "대상 디바이스 ID (1대 연결 시 생략 가능)"},
                "command_type": {"type": "string", "description": "실행할 명령 타입 (shell, cmd, powershell, system_info, process_list, file_list, file_read, file_write, file_upload, file_download, app_launch, screenshot, sms_send, location, camera_photo, battery, clipboard_get, adb_tap 등)"},
                "params": {"type": "object", "description": "명령 파라미터", "default": {}},
                "timeout": {"type": "number", "description": "응답 대기 시간(초)", "default": 30},
            },
            "required": ["command_type"],
        },
    },
    "device_list": {
        "name": "device_list",
        "description": "현재 WebSocket으로 연결된 모든 디바이스(PC/Android/iOS) 목록을 조회합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "device_type": {"type": "string", "enum": ["pc", "android", "ios"], "description": "디바이스 타입 필터 (생략 시 전체)"},
            },
            "required": [],
        },
    },
    "git_remote_add": {
        "name": "git_remote_add",
        "description": "원격 서버 git add (스테이징). 기본 '.'(전체).",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "enum": SSH_PROJECT_ENUM},
                "files": {"type": "string", "description": "스테이징할 파일 (기본: '.')", "default": "."},
            },
            "required": ["project"],
        },
        "input_examples": [{"project": "KIS", "files": "backend/app/main.py"}],
    },
    "git_remote_commit": {
        "name": "git_remote_commit",
        "description": "원격 서버 git commit. 메시지 필수.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "enum": SSH_PROJECT_ENUM},
                "message": {"type": "string", "description": "커밋 메시지"},
            },
            "required": ["project", "message"],
        },
        "input_examples": [{"project": "KIS", "message": "fix: 잔고 조회 오류 수정"}],
    },
    "git_remote_push": {
        "name": "git_remote_push",
        "description": "원격 서버 git push. force push 차단.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "enum": SSH_PROJECT_ENUM},
                "branch": {"type": "string", "description": "브랜치명 (빈 값이면 현재 브랜치)", "default": ""},
            },
            "required": ["project"],
        },
        "input_examples": [{"project": "KIS"}, {"project": "KIS", "branch": "main"}],
    },
    "git_remote_status": {
        "name": "git_remote_status",
        "description": "원격 서버 git status --short 조회.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "enum": SSH_PROJECT_ENUM},
            },
            "required": ["project"],
        },
        "input_examples": [{"project": "KIS"}],
    },
    "git_remote_create_branch": {
        "name": "git_remote_create_branch",
        "description": "원격 서버 새 브랜치 생성 및 체크아웃.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "enum": SSH_PROJECT_ENUM},
                "branch_name": {"type": "string", "description": "새 브랜치명 (영문/숫자/._-/ 허용)"},
            },
            "required": ["project", "branch_name"],
        },
        "input_examples": [{"project": "KIS", "branch_name": "feature/balance-fix"}],
    },
    # ── action 그룹 (기존) ─────────────────────────────────────────────────
    "cost_report": {
        "name": "cost_report",
        "description": "LiteLLM API 비용 사용 내역을 조회합니다. 일별/모델별 비용 분석.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "조회할 기간 (일 단위, 기본 7)",
                },
            },
            "required": [],
        },
        "input_examples": [
            {"days": 7},
            {"days": 30},
        ],
        "allowed_callers": ["code_execution_20250825"],
    },
    # ── search 그룹 ──────────────────────────────────────────────────────────
    "web_search_brave": {
        "name": "web_search_brave",
        "description": (
            "통합 웹 검색 — Google(Gemini Grounding), Naver, Kakao(Daum) 3개 엔진 자동 폴백. "
            "engine='auto'(기본): Google→Naver→Kakao 순 시도. "
            "engine='all': 3개 병렬 실행 후 통합. "
            "engine='google'/'naver'/'kakao': 특정 엔진만 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색 쿼리 (한국어 또는 영어)",
                },
                "count": {
                    "type": "integer",
                    "description": "반환할 결과 수 (기본 5, 최대 10)",
                },
                "engine": {
                    "type": "string",
                    "description": "검색 엔진 선택 (기본 auto)",
                    "enum": ["auto", "all", "google", "naver", "kakao"],
                },
                "search_type": {
                    "type": "string",
                    "description": "Naver 전용: 검색 타입 (기본 webkr)",
                    "enum": ["webkr", "blog", "news", "kin", "encyc", "book", "image", "shop", "cafearticle"],
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "FastAPI MCP 통합 가이드"},
            {"query": "AI 에이전트 트렌드 2026", "engine": "all"},
            {"query": "삼성전자 주가", "engine": "naver", "search_type": "news"},
        ],
    },
    "web_search": {
        "name": "web_search",
        "description": "스마트 듀얼 웹 검색. 한국어 쿼리→Google+Naver 동시 검색, 영어→Google 단독. engine=auto(스마트)/all(3개동시)/google/naver/kakao 선택 가능.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색 쿼리"},
                "engine": {"type": "string", "enum": ["auto", "all", "google", "naver", "kakao"]},
                "count": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    "search_crawl_match": {
        "name": "search_crawl_match",
        "description": "SearXNG 검색 결과를 선택 크롤링해 본문 근거 기준으로 재정렬하고, 출처 포함 종합 보고서를 생성합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색 쿼리"},
                "max_results": {
                    "type": "integer",
                    "description": "최종 반환 결과 수 (기본 5, 최대 10)",
                },
                "crawl_limit": {
                    "type": "integer",
                    "description": "본문 크롤링할 URL 수 (기본 3, 최대 6)",
                },
                "depth": {
                    "type": "integer",
                    "description": "탐색 깊이 0=shallow, 1=balanced, 2=deep",
                },
                "synthesis_model": {
                    "type": "string",
                    "description": "종합 보고서 생성 모델 ID (중앙 LLM 라우터 경유)",
                },
                "synthesize": {
                    "type": "boolean",
                    "description": "최종 종합 보고서 생성 여부 (기본 true)",
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "FastAPI health check best practices", "crawl_limit": 3},
            {"query": "국내 AI 에이전트 플랫폼 비교", "depth": 2, "max_results": 6},
        ],
    },
    # ── SearXNG 메타검색 ─────────────────────────────────────────────────────
    "search_searxng": {
        "name": "search_searxng",
        "description": "SearXNG 메타검색 — Google/Bing/DuckDuckGo/Brave 등 70개+ 엔진 동시 검색 (무료, 무제한, API 키 불필요). 일반/뉴스/이미지/IT/과학 카테고리 지원.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "검색 쿼리"},
                "categories": {
                    "type": "string",
                    "enum": ["general", "images", "news", "videos", "it", "science", "files", "music"],
                    "description": "검색 카테고리 (기본: general)",
                },
                "language": {
                    "type": "string",
                    "description": "검색 언어 (기본: ko-KR)",
                },
                "time_range": {
                    "type": "string",
                    "enum": ["day", "week", "month", "year"],
                    "description": "시간 범위 필터 (선택)",
                },
                "engines": {
                    "type": "string",
                    "description": "특정 엔진 지정, 콤마 구분 (선택. 예: google,bing,duckduckgo)",
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "FastAPI 비동기 처리 가이드"},
            {"query": "AI agent framework 2026", "categories": "it"},
            {"query": "삼성전자 실적 발표", "categories": "news", "time_range": "week"},
        ],
    },
    # ── workflow 그룹 (신규) ──────────────────────────────────────────────────
    "inspect_service": {
        "name": "inspect_service",
        "description": (
            "서비스 종합 점검. 지정된 프로젝트 서버에 접속하여 프로세스, Docker 컨테이너, "
            "최근 로그, 헬스체크를 수행하고 결과를 요약합니다. "
            "checks 파라미터로 수행할 점검 항목을 선택할 수 있습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "점검할 프로젝트명. KIS, GO100, SF, NTV2 중 하나.",
                    "enum": SSH_PROJECT_ENUM,
                },
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["process", "docker", "log_tail", "health", "all"],
                    },
                    "description": "수행할 점검 항목 리스트. 기본: ['all'] (전체 수행)",
                    "default": ["all"],
                },
            },
            "required": ["project"],
        },
        "input_examples": [
            {"project": "NTV2"},
            {"project": "KIS", "checks": ["process", "health"]},
            {"project": "SF", "checks": ["docker", "log_tail"]},
        ],
    },
    "get_all_service_status": {
        "name": "get_all_service_status",
        "description": (
            "6개 서비스(AADS/KIS/GO100/SF/NTV2/NAS) 헬스체크를 병렬로 수행하여 "
            "마크다운 테이블 형태로 반환합니다. 전체 서비스 상태 대시보드 용도."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "include_details": {
                    "type": "boolean",
                    "description": "응답 시간, 버전 등 상세 정보 포함 여부 (기본 false)",
                },
            },
            "required": [],
        },
        "input_examples": [
            {},
            {"include_details": True},
        ],
    },
    # ── crawl 그룹 (AADS-186E-1) ──────────────────────────────────────────────
    "jina_read": {
        "name": "jina_read",
        "description": "URL의 전체 내용을 깨끗한 마크다운으로 변환하여 읽는다. 기술 문서, 블로그, 뉴스 등 모든 웹페이지 지원.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "읽을 URL (http:// 또는 https:// 포함)",
                },
                "max_tokens": {
                    "type": "integer",
                    "description": "최대 토큰 수 (기본 25000)",
                    "default": 25000,
                },
            },
            "required": ["url"],
        },
        "input_examples": [
            {"url": "https://docs.anthropic.com/en/docs/build-with-claude/extended-thinking"},
            {"url": "https://fastapi.tiangolo.com/tutorial/background-tasks/", "max_tokens": 10000},
        ],
        "defer_loading": True,
        "allowed_callers": ["code_execution_20250825"],
    },
    "crawl4ai_fetch": {
        "name": "crawl4ai_fetch",
        "description": "JavaScript 렌더링이 필요한 SPA 페이지를 크롤링한다. jina_read 실패 시 폴백으로 사용.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "크롤링할 URL",
                },
                "js_render": {
                    "type": "boolean",
                    "description": "JS 렌더링 여부 (기본 true)",
                    "default": True,
                },
            },
            "required": ["url"],
        },
        "input_examples": [
            {"url": "https://example.com/spa-page"},
            {"url": "https://dashboard.example.com", "js_render": True},
        ],
        "defer_loading": True,
    },
    "deep_crawl": {
        "name": "deep_crawl",
        "description": "주제에 대해 검색 후 상위 페이지를 자동 크롤링하고 내용을 종합 분석한다. 시장 조사, 기술 비교, 트렌드 파악에 사용.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색 및 분석할 주제",
                },
                "max_pages": {
                    "type": "integer",
                    "description": "크롤링할 최대 페이지 수 (기본 5)",
                    "default": 5,
                },
                "summarize": {
                    "type": "boolean",
                    "description": "종합 요약 수행 여부 (기본 true)",
                    "default": True,
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "AI 코딩 에이전트 2026 비교", "max_pages": 5},
            {"query": "FastAPI MCP 통합 방법", "max_pages": 3, "summarize": False},
        ],
        "defer_loading": True,
    },
    "generate_directive": {
        "name": "generate_directive",
        "description": (
            "CEO 자연어 설명으로 AADS 형식 지시서를 자동 생성합니다. "
            "TASK_ID를 자동 채번하고, auto_submit=true 시 API로 바로 제출합니다. "
            "지시서 작성이 필요할 때 directive_create 대신 이 도구를 사용하면 "
            "자연어 설명만으로 완성된 지시서를 얻을 수 있습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "CEO가 원하는 작업의 자연어 설명",
                },
                "priority": {
                    "type": "string",
                    "description": "우선순위. 기본 'P1-HIGH'",
                    "enum": ["P0-CRITICAL", "P1-HIGH", "P2-MEDIUM", "P3-LOW"],
                },
                "size": {
                    "type": "string",
                    "description": "작업 크기. 기본 'M'",
                    "enum": ["XS", "S", "M", "L", "XL"],
                },
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트 (TASK_ID 채번에 사용). 기본 'AADS'",
                },
                "auto_submit": {
                    "type": "boolean",
                    "description": "true 시 지시서를 API로 즉시 제출. 기본 false (CEO 확인 후 제출)",
                },
            },
            "required": ["description"],
        },
        "input_examples": [
            {
                "description": "NTV2 헬스체크 엔드포인트가 500 에러 반환. 원인 파악 후 수정 필요.",
                "priority": "P1-HIGH",
                "size": "S",
                "project": "NTV2",
            },
            {
                "description": "KIS 자동매매 일일 손익 리포트를 Telegram으로 전송하는 기능 추가",
                "priority": "P2-MEDIUM",
                "size": "M",
                "project": "KIS",
                "auto_submit": False,
            },
        ],
    },
    # ── AADS-186E-2: PTC 도구 ─────────────────────────────────────────────────
    "code_execution": {
        "type": "code_execution_20250825",
        "name": "code_execution",
        # description/input_schema 등 추가 필드 금지 — Anthropic 내장 도구 타입은 type+name만 허용
        "allowed_callers": ["code_execution_20250825"],
    },
    # ── AADS-186E-2/186E-3: 메모리 도구 ────────────────────────────────────────
    "save_note": {
        "name": "save_note",
        "description": (
            "중요한 정보, 결정, 분석 결과를 영구 저장. "
            "다음 세션에서 recall_notes로 검색 가능. "
            "중요한 결정이나 이슈가 나오면 반드시 호출한다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "노트 제목 (50자 이내)",
                },
                "content": {
                    "type": "string",
                    "description": "노트 내용 (500자 이내)",
                },
                "category": {
                    "type": "string",
                    "description": "카테고리 (선택). 예: 'decision', 'analysis', 'general'",
                },
            },
            "required": ["title", "content"],
        },
        "input_examples": [
            {"title": "마이크로서비스 전환 결정", "content": "6개 서비스 중 KIS와 NTV2를 우선 분리", "category": "decision"},
            {"title": "contabo14 SSH 불안정", "content": "ConnectTimeout=30 설정 필요, 이유: 망 레이턴시", "category": "known_issue"},
        ],
        "defer_loading": True,
    },
    "recall_notes": {
        "name": "recall_notes",
        "description": (
            "이전에 저장한 노트를 키워드로 검색. "
            "지난 세션의 결정, 분석, 메모를 찾을 때 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색 쿼리 (키워드)",
                },
                "limit": {
                    "type": "integer",
                    "description": "반환할 최대 건수 (기본 5, 최대 20)",
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "마이크로서비스"},
            {"query": "KIS 주문", "limit": 3},
        ],
        "defer_loading": True,
    },
    "delete_note": {
        "name": "delete_note",
        "description": (
            "저장된 노트를 삭제. note_id(정확한 ID) 또는 keyword(키워드 매칭)로 삭제. "
            "recall_notes로 먼저 검색하여 ID를 확인한 후 삭제하는 것을 권장."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "note_id": {
                    "type": "integer",
                    "description": "삭제할 노트 ID (recall_notes 결과에서 확인)",
                },
                "keyword": {
                    "type": "string",
                    "description": "키워드로 매칭되는 노트 삭제 (summary/content 검색)",
                },
            },
        },
        "input_examples": [
            {"note_id": 42},
            {"keyword": "NTV2 V2 구조"},
        ],
        "defer_loading": True,
    },
    "learn_pattern": {
        "name": "learn_pattern",
        "description": (
            "CEO 선호도, 프로젝트 특이사항, 반복 패턴을 기억한다. "
            "예: CEO가 항상 한국어로 답하길 원한다, contabo14가 불안정하다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "카테고리. 'ceo_preference' | 'project_pattern' | 'known_issue' | 'decision_history'",
                    "enum": ["ceo_preference", "project_pattern", "known_issue", "decision_history"],
                },
                "key": {
                    "type": "string",
                    "description": "패턴 키 (영문 snake_case, 예: response_language)",
                },
                "value": {
                    "type": "object",
                    "description": "저장할 값 (임의 JSON 객체)",
                },
            },
            "required": ["category", "key", "value"],
        },
        "defer_loading": True,
    },
    # ── AADS-186E-3: 자동 관찰 도구 ────────────────────────────────────────────
    "observe": {
        "name": "observe",
        "description": (
            "CEO 선호도, 반복 패턴, 결정 사항을 자동 관찰 기록. "
            "대화에서 발견한 패턴이나 새로운 정보를 장기 메모리에 저장할 때 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "카테고리",
                    "enum": ["ceo_preference", "project_pattern", "recurring_issue", "decision", "learning"],
                },
                "key": {
                    "type": "string",
                    "description": "관찰 키 (영문 snake_case)",
                },
                "value": {
                    "type": "string",
                    "description": "관찰 내용 (한국어)",
                },
                "confidence": {
                    "type": "number",
                    "description": "확신도 0.0~1.0 (기본 0.5)",
                },
            },
            "required": ["category", "key", "value"],
        },
        "input_examples": [
            {"category": "ceo_preference", "key": "response_language", "value": "한국어 응답 선호", "confidence": 0.9},
            {"category": "recurring_issue", "key": "server_211_ssh", "value": "SSH 자주 타임아웃", "confidence": 0.7},
        ],
        "defer_loading": True,
    },
    # ── AADS-186E-3: 딥리서치 + 코드탐색 도구 ──────────────────────────────────
    "deep_research": {
        "name": "deep_research",
        "description": (
            "주제에 대해 수십 개 웹 소스를 자동 탐색하여 상세 보고서를 생성한다. "
            "시장 분석, 기술 동향, 경쟁 비교에 사용. 3~10분 소요. 비용 $2~5/건. "
            "일일 최대 5건. '딥리서치', '조사해서 보고서 써줘', '깊이 분석해'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "리서치 주제/질문",
                },
                "context": {
                    "type": "string",
                    "description": "추가 배경 컨텍스트 (선택). 예: '우리 회사는 B2B SaaS 스타트업'",
                },
                "format": {
                    "type": "string",
                    "description": "보고서 형식 프리셋. summary=간결요약, detailed=상세분석, report=공식보고서",
                    "enum": ["summary", "detailed", "report"],
                },
                "format_instructions": {
                    "type": "string",
                    "description": "보고서 형식 자유 지시 (선택). 예: '1. 요약 2. 주요 플레이어 3. 비용 비교'",
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "AI 코딩 에이전트 시장 동향 2026", "format": "report"},
            {"query": "FastAPI vs Django 성능 비교 최신", "format": "detailed"},
            {"query": "경쟁사 분석", "context": "우리 회사는 B2B SaaS HR 플랫폼", "format": "summary"},
        ],
        "defer_loading": True,
    },
    "code_explorer": {
        "name": "code_explorer",
        "description": (
            "프로젝트 소스코드의 함수 호출 체인을 추적한다. "
            "'이 함수가 어디서 호출되는지', '이 로직의 전체 흐름' 분석. depth 3까지 재귀 탐색."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명. AADS, KIS, GO100, SF, NTV2, NAS 중 하나.",
                    "enum": SEARCH_PROJECT_ENUM,
                },
                "entry_point": {
                    "type": "string",
                    "description": "진입점. 'file.py::function_name' 형식 (예: app/services/order_service.py::create_order)",
                },
                "depth": {
                    "type": "integer",
                    "description": "추적 깊이 (기본 3, 최대 3)",
                    "default": 3,
                },
            },
            "required": ["project", "entry_point"],
        },
        "input_examples": [
            {"project": "KIS", "entry_point": "app/order_handler.py::process_order", "depth": 3},
            {"project": "AADS", "entry_point": "app/services/chat_service.py::send_message"},
        ],
        "defer_loading": True,
    },
    "analyze_changes": {
        "name": "analyze_changes",
        "description": (
            "프로젝트의 최근 Git 변경사항을 분석하고 위험도를 평가한다. "
            "커밋 카테고리(기능추가/버그수정/리팩터), 핵심 파일 변경 감지, 영향 범위 포함."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명. AADS, KIS, GO100, SF, NTV2, NAS 중 하나.",
                    "enum": SEARCH_PROJECT_ENUM,
                },
                "days": {
                    "type": "integer",
                    "description": "분석 기간 (일 단위, 기본 7)",
                    "default": 7,
                },
            },
            "required": ["project"],
        },
        "input_examples": [
            {"project": "KIS", "days": 7},
            {"project": "AADS", "days": 14},
            {"project": "SF"},
        ],
        "defer_loading": True,
    },
    "search_all_projects": {
        "name": "search_all_projects",
        "description": (
            "6개 프로젝트(AADS/KIS/GO100/SF/NTV2/NAS)의 코드베이스를 동시 검색한다. "
            "중복 코드, 공유 패턴, 특정 함수 위치 파악에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색어 (파일명, 함수명, 클래스명, 키워드)",
                },
                "project": {
                    "type": "string",
                    "description": "검색 대상 프로젝트 필터 (생략 시 전체)",
                    "enum": SEARCH_PROJECT_ENUM,
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "health_check"},
            {"query": "authenticate"},
            {"query": "config.py"},
        ],
        "defer_loading": True,
    },
    # ── AADS-159: 브라우저 도구 (Playwright 기반) ──────────────────────────
    "browser_connect": {
        "name": "browser_connect",
        "description": (
            "CEO 로컬 Chrome 또는 Browser Bridge 세션 상태를 확인하고, "
            "OTP/로그인이 필요한 경우 one-time pairing을 생성하거나 등록된 세션을 선택한다. "
            "PC Agent가 연결된 경우 ensure_pc_cdp로 분리 Chrome CDP 세션을 자동 준비한다. "
            "ensure_work_session으로 업무 키별 전용 세션을 확보한다. "
            "인증이 필요한 페이지를 보기 전 먼저 사용한다."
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
                    "description": "select action에서 활성화할 Browser Bridge session id",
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
                    "description": "준비한 세션을 active로 지정할지 여부",
                    "default": False,
                },
            },
            "required": [],
        },
        "input_examples": [
            {"action": "status"},
            {"action": "create_pairing", "label": "CEO local Chrome"},
            {"action": "ensure_pc_cdp", "label": "VVIC worker A", "preferred_port": 9222},
            {"action": "ensure_work_session", "work_key": "ntv2-china-sourcing-admin"},
        ],
    },
    "browser_navigate": {
        "name": "browser_navigate",
        "description": (
            "Playwright 헤드리스 브라우저로 URL에 접속한다. "
            "AADS 대시보드(aads.newtalk.kr), GitHub 등 허용 도메인만 접근 가능. "
            "로그인 필요 페이지는 tenant_id를 전달하면 Agent Vault 자동 로그인을 시도한다. "
            "'여기 확인해', '이 페이지 봐줘', '화면 열어봐'에 사용. "
            "먼저 smart_browser list 로 승인 레시피를 확인하고 있으면 run, 없으면 browser_* (성공 경로는 자동 기록됨)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "접속할 URL (https://aads.newtalk.kr/chat 등)",
                },
                **browser_session_props(),
                "tenant_id": {
                    "type": "string",
                    "description": "테넌트 UUID. 로그인 필요 페이지에서 Agent Vault 자동 로그인에 필요. 미지정 시 세션에서 자동 주입",
                },
            },
            "required": ["url"],
        },
        "input_examples": [
            {"url": "https://aads.newtalk.kr/chat"},
            {"url": "https://aads.newtalk.kr/ops"},
        ],
    },
    "browser_snapshot": {
        "name": "browser_snapshot",
        "description": (
            "현재 열린 페이지의 접근성 트리를 텍스트로 추출한다. "
            "화면에 보이는 모든 UI 요소(버튼, 텍스트, 입력칸 등)를 파악할 수 있다. "
            "스크린샷 대신 텍스트 기반 분석이므로 LLM이 직접 UI를 이해할 수 있다. "
            "'화면 분석해', '뭐가 보여?', 'UI 구조 알려줘'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
    },
    "browser_screenshot": {
        "name": "browser_screenshot",
        "description": (
            "현재 열린 페이지의 PNG 스크린샷을 촬영한다. base64 인코딩으로 반환. "
            "'스크린샷 찍어', '화면 캡처', '어떻게 보이는지 확인'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
    },
    "capture_screenshot": {
        "name": "capture_screenshot",
        "description": (
            "웹 페이지 스크린샷을 캡처하여 채팅에 이미지로 표시한다. "
            "URL을 입력하면 해당 페이지를 캡처하여 이미지 링크를 반환한다. "
            "CEO에게 화면을 보여줘야 할 때 사용. 허용 도메인: *.newtalk.kr, localhost. "
            "로그인 필요 페이지는 tenant_id를 전달하면 Agent Vault 자동 로그인 후 캡처한다. "
            "'스크린샷 찍어줘', '화면 보여줘', '페이지 캡처해서 보여줘'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "캡처할 웹 페이지 URL (예: https://aads.newtalk.kr/)",
                },
                "full_page": {
                    "type": "boolean",
                    "description": "전체 페이지 캡처 여부 (기본: false, 뷰포트만)",
                },
                **browser_session_props(),
                "tenant_id": {
                    "type": "string",
                    "description": "테넌트 UUID. 로그인 필요 페이지에서 Agent Vault 자동 로그인에 필요. 미지정 시 세션에서 자동 주입",
                },
                "close_on_complete": {
                    "type": "boolean",
                    "description": "캡처 완료 후 브라우저 세션 회수 여부 (기본: true)",
                },
            },
            "required": ["url"],
        },
    },
    "browser_click": {
        "name": "browser_click",
        "description": "현재 페이지에서 CSS selector로 요소를 클릭한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "클릭할 요소의 CSS selector 또는 'text=버튼텍스트'",
                },
                **browser_session_props(),
            },
            "required": ["selector"],
        },
        "input_examples": [
            {"selector": "button:has-text('새 대화')"},
            {"selector": "#submit-btn"},
        ],
        "defer_loading": True,
    },
    "browser_fill": {
        "name": "browser_fill",
        "description": (
            "현재 페이지의 입력 필드에 텍스트를 채운다. Vault 에 저장된 계정은 value 에 "
            "'{{vault:username}}' / '{{vault:password}}' 를 쓰면 서버가 현재 사이트의 계정 값으로 채운다. "
            "비밀번호를 value 에 직접 쓰지 말 것 — Vault 에 계정이 있는 사이트의 비밀번호 칸 평문 입력은 거부된다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {
                    "type": "string",
                    "description": "입력 필드의 CSS selector",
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
        "defer_loading": True,
    },
    "browser_press_key": {
        "name": "browser_press_key",
        "description": "현재 페이지에서 키를 입력한다. selector가 있으면 해당 요소에 포커스 후 입력한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "입력할 키. 예: Enter, Tab, Escape, ArrowDown, a"},
                "selector": {"type": "string", "description": "포커스할 요소 CSS selector (선택)"},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["key"],
        },
        "defer_loading": True,
    },
    "browser_select_option": {
        "name": "browser_select_option",
        "description": "현재 페이지의 select 요소에서 옵션을 선택한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "select 요소 CSS selector"},
                "value": {"type": "string", "description": "선택할 option value 또는 표시 텍스트"},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector", "value"],
        },
        "defer_loading": True,
    },
    "browser_check": {
        "name": "browser_check",
        "description": "현재 페이지의 체크박스 또는 라디오 버튼 상태를 설정한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "checkbox/radio 요소 CSS selector"},
                "checked": {"type": "boolean", "description": "체크 여부", "default": True},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector"],
        },
        "defer_loading": True,
    },
    "browser_upload_file": {
        "name": "browser_upload_file",
        "description": "input[type=file]에 파일 경로를 지정한다. PC Agent 세션에서는 CEO PC 경로, 서버 세션에서는 서버 경로를 사용한다.",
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
        "defer_loading": True,
    },
    "browser_download": {
        "name": "browser_download",
        "description": "다운로드 버튼/링크를 클릭하고 다운로드 완료 파일 경로를 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "다운로드 버튼/링크 CSS selector 또는 text=..."},
                "download_dir": {"type": "string", "description": "저장 디렉터리"},
                "timeout_seconds": {"type": "number", "description": "다운로드 대기 시간", "default": 60},
                **browser_session_props(short_session_desc=True),
            },
            "required": ["selector"],
        },
        "defer_loading": True,
    },
    "browser_tab_list": {
        "name": "browser_tab_list",
        "description": "헤드리스 브라우저에 열린 탭 목록을 조회한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                **browser_session_props(),
            },
            "required": [],
        },
        "defer_loading": True,
    },
    "browser_clear_site_session": {
        "name": "browser_clear_site_session",
        "description": CLEAR_SITE_SESSION_DESCRIPTION,
        "input_schema": clear_site_session_schema(),
        "defer_loading": True,
    },
    "browser_dismiss_site_popups": {
        "name": "browser_dismiss_site_popups",
        "description": DISMISS_SITE_POPUPS_DESCRIPTION,
        "input_schema": dismiss_site_popups_schema(),
        "defer_loading": True,
    },
    "smart_browser": {
        "name": "smart_browser",
        "description": (
            "채팅 세션에서 Smart Browser 승인 레시피를 조회·실행하거나, 화면 E2E가 성공한 "
            "브라우저 단계들을 세션 증거와 함께 승인 대기 레시피로 등록한다. "
            "action=list는 레시피 조회(승인 레시피 recipes + 승인 대기 초안 drafts), run은 자연어 지시에 정확히 매칭되는 승인 레시피 실행, "
            "register_e2e는 화면 증거가 있을 때만 승인 대기 초안으로 등록한다(승인은 별개). 증거는 capture_evidence 로 서버가 읽기 전용 관찰해 발급한 "
            "artifact_id 만 신뢰 증거이며, 직접 적은 screen_verified=true 는 자기신고(self_reported)로만 표시된다. "
            "register_batch 는 단일 목적 조각(pieces) 여러 개를 한 번에 초안으로 등록한다(조각별 결과·멱등, 자동 승인 없음). "
            "browser_* 를 쓰기 전에 먼저 list 로 승인 레시피를 확인하고, 있으면 run, 없으면 browser_* 를 쓴다 "
            "(browser_* 성공 경로는 자동 기록되어 서로 다른 세션에서 반복되면 승인 대기 초안이 된다)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "run", "register_e2e", "register_batch", "capture_evidence"]},
                "url": {"type": "string", "description": "capture_evidence 관찰 대상 URL"},
                "run_id": {"type": "string", "description": "capture_evidence 에 묶을 실행 id(선택)"},
                "work_key": {"type": "string", "description": "register_e2e/register_batch 조각 work_key(spec.metadata 저장)"},
                "idempotency_key": {"type": "string", "description": "register_batch 조각 멱등 키(8자 이상). 생략하면 조각 내용 해시로 만든다"},
                "predecessor": {
                    "type": "object",
                    "description": "선행 조각 {name, version}(spec.metadata 저장)",
                },
                "pieces": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "register_batch 조각 목록(최대 20). 각 항목은 register_e2e 입력과 같다: "
                        "recipe_name, domain, steps, verify, starts_when, succeeds_when, lane, work_key, "
                        "predecessor, idempotency_key, e2e_evidence(artifact_id 권장). 최상위 domain/lane 은 기본값"
                    ),
                },
                "auth_task_id": {"type": "string", "description": "사용자가 auth-resume 한 동일 계정·판본의 checkpoint 작업 id"},
                "directive": {"type": "string", "description": "run 시 실행할 자연어 지시"},
                "inputs": {
                    "type": "object",
                    "description": (
                        "비밀 입력은 평문 value 를 받지 않는다. 승인 레시피 metadata.credential_scope 가 정한 "
                        "{credential_id, field(username|password)} 참조만 허용하며 서버가 Vault 에서 실행 시점에 "
                        "해석한다. 호출자가 value/allowed_domains/allowed_recipes/tenant_id 를 넣으면 거부된다. "
                        "생략하면 승인된 참조를 그대로 쓴다."
                    ),
                },
                "login_contract": {"type": "object", "description": "version=1 접근/인증/팝업 관측 계약. 비밀값 금지"},
                "credential_scope": {"type": "object", "description": "승인본에 보존할 Vault credential_id+field 바인딩"},
                "metadata": {"type": "object", "description": "login_contract/credential_scope 등록 메타데이터"},
                "recipe_name": {"type": "string", "description": "register_e2e 레시피 이름"},
                "domain": {"type": "string", "description": "register_e2e 대상 URL 또는 도메인"},
                "steps": {"type": "array", "items": {"type": "object"}},
                "verify": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "register_e2e 화면 검증 목록(e2e_evidence.verify 도 허용, 둘 다 주면 동일해야 함). "
                        "항목: {assertion: element_visible|url_equals|text_contains, "
                        "expected(element_visible 외 필수), selector(element_visible 필수), "
                        "description, risk=READ, action=snapshot}. 허용 외 assertion 은 등록 오류. "
                        "이 값이 있어야 승인 후 실행 시 화면 검증(GenericVerificationExecutor)을 탄다"
                    ),
                },
                "starts_when": {"type": "string", "description": "register_e2e 시작 조건(spec.metadata 저장)"},
                "succeeds_when": {"type": "string", "description": "register_e2e 성공 조건(spec.metadata 저장)"},
                "lane": {"type": "string", "description": "register_e2e 실행 lane(spec.metadata 저장)"},
                "e2e_evidence": {
                    "type": "object",
                    "description": (
                        "capture_evidence 가 돌려준 {artifact_id, ...} 를 그대로 넣는다(서버가 tenant/session/대상/만료/해시를 재검증, "
                        "위조·만료·타 세션 증거는 거절). artifact_id 가 없으면 screen_verified=true 및 screenshot_url 또는 snapshot_ref 필수(자기신고). "
                        "verify, starts_when, succeeds_when, lane 도 여기에 넣을 수 있다"
                    ),
                },
                "browser_session_id": {"type": "string"},
                "browser_work_key": {"type": "string"},
                "confirmed_draft_id": {
                    "type": "string",
                    "description": (
                        "run 이 status=confirmation_required 카드를 돌려줬고 사용자가 [실행]을 눌렀을 때만, "
                        "그 결과의 draft_id 를 같은 directive 와 함께 넘긴다. 사용자 확인 없이 채우지 않는다"
                    ),
                },
            },
            "required": ["action"],
        },
    },
    "automation_draft": {
        "name": "automation_draft",
        "description": (
            "대화로 업무 자동화를 만든다. 사용자가 '매일 아침 ~해줘' 처럼 반복 업무를 말하면 action=start 로 초안을 만들고, "
            "카드(card)의 문장을 그대로 사용자에게 보여 준다. 사용자가 맞다고 하면 confirm, 로그인 계정을 고르면 credential, "
            "시연을 원하면 demo, 결과가 맞는지 답하면 review, 진행 확인은 status. "
            "비밀번호·토큰은 절대 받지 않는다(로그인은 보안 입력 카드로만). 현재 채팅 사용자 기준으로 동작한다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "confirm", "credential", "demo", "review", "status"]},
                "text": {"type": "string", "description": "start: 사용자가 말한 업무 문장"},
                "draft_id": {"type": "string", "description": "start 외 모든 action 에 필요한 초안 id"},
                "expected_state": {"type": "string", "description": "confirm/demo: 직전 카드의 상태(동시 클릭 방지)"},
                "domain_confirmed": {"type": "boolean", "description": "confirm: 사이트 주소를 사용자가 확인했을 때"},
                "credential_id": {"type": "string", "description": "credential: 고른 계정 id"},
                "request_new": {"type": "boolean", "description": "credential: 새 계정 입력 요청"},
                "ok": {"type": "boolean", "description": "review: 결과가 맞으면 true"},
                "reason_code": {"type": "string", "description": "review ok=false 일 때 사유 코드(영문 소문자)"},
            },
            "required": ["action"],
        },
    },
    # ── AADS-188C Phase 2: 메타 도구 (Orchestrator) ────────────────────────
    "check_task_status": {
        "name": "check_task_status",
        "description": (
            "현재 활성 중이거나 최근 완료된 Pipeline B/C 작업 목록 조회. 기본은 현재 채팅 세션 작업만 조회하고, "
            "`scope=all`일 때만 전체 작업을 조회한다. "
            "'지금 작업 어떻게 돼?', '에이전트 뭐 하고 있어?', '작업 상태', '진행 상황' 등에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "조회 범위. 기본=current_session, 전체 조회 시 all"},
                "session_id": {"type": "string", "description": "특정 채팅 세션 UUID. 기본은 현재 세션"},
            },
            "required": [],
        },
    },
    "read_task_logs": {
        "name": "read_task_logs",
        "description": (
            "특정 작업(task_id)의 실시간 로그 조회. 도구 실행, 출력, 에러 등 상세 기록. "
            "'그 작업 로그 보여줘', '에이전트 로그', '무슨 작업하고 있는지 자세히'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "조회할 작업 ID (예: agent-abc12345, pc-1234567890-abcdef)"},
                "last_n": {"type": "integer", "description": "최근 N줄 (기본 30, 최대 100)"},
                "log_type": {"type": "string", "description": "로그 타입 필터: info, command, output, error, phase_change (생략 시 전체)"},
            },
            "required": ["task_id"],
        },
    },
    "terminate_task": {
        "name": "terminate_task",
        "description": (
            "스톨되거나 문제 있는 작업(에이전트/클로드봇)을 강제 종료. "
            "Pipeline Runner는 원격 프로세스 kill + DB 상태 변경, Pipeline B는 DB 상태 변경. "
            "'그 작업 중단해', '에이전트 종료시켜', '멈춰있는거 죽여', '다시 시작하려면 먼저 종료'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "종료할 작업 ID (예: agent-abc12345, pc-1234567890-abcdef)"},
                "reason": {"type": "string", "description": "종료 사유 (선택, 기본='AI 판단에 의한 강제 종료')"},
            },
            "required": ["task_id"],
        },
    },
    "check_directive_status": {
        "name": "check_directive_status",
        "description": (
            "지시사항 진행 상태 종합 확인. task_history와 get_all_service_status를 "
            "동시 호출하여 작업 이력 + 서비스 상태를 통합 보고한다. "
            "'다른 친구한테 시킨거 됐나?', '진행 확인해줘', '작업 현황 알려줘'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트 필터 (선택). AADS, KIS, GO100, SF, NTV2, NAS",
                },
                "limit": {
                    "type": "integer",
                    "description": "작업 이력 최대 건수 (기본 10)",
                },
            },
            "required": [],
        },
        "input_examples": [
            {},
            {"project": "KIS", "limit": 5},
        ],
    },
    "delegate_to_agent": {
        "name": "delegate_to_agent",
        "description": (
            "복잡한 다단계 작업을 Agent SDK 자율 실행 에이전트에게 위임한다. "
            "코드 분석/수정, 5턴 이상 필요한 복잡 작업에 사용. "
            "'이거 직접 수정해줘', '코드 고쳐서 배포해', '걔한테 시켜'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "위임할 작업 설명",
                },
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트 (기본 'AADS')",
                },
                "model": {
                    "type": "string",
                    "description": "사용할 모델. 작업 복잡도에 따라 선택: 단순작업→claude-sonnet, 복잡분석/아키텍처→claude-opus (기본: claude-sonnet)",
                    "enum": ["claude-sonnet", "claude-opus", "claude-haiku"],
                },
            },
            "required": ["task"],
        },
        "input_examples": [
            {"task": "chat_service.py의 SSE 하트비트 로직 개선", "project": "AADS", "model": "claude-sonnet"},
            {"task": "전체 아키텍처 리팩토링 설계", "project": "KIS", "model": "claude-opus"},
        ],
    },
    "delegate_to_research": {
        "name": "delegate_to_research",
        "description": (
            "심층 리서치를 Deep Research 에이전트에게 위임한다. "
            "시장 분석, 기술 트렌드, 경쟁 분석에 사용. "
            "'시장 조사해서 보고서 써줘', '경쟁사 분석 해줘'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "리서치 주제/질문",
                },
                "context": {
                    "type": "string",
                    "description": "추가 배경 컨텍스트 (선택)",
                },
                "format": {
                    "type": "string",
                    "description": "보고서 형식. summary/detailed/report",
                    "enum": ["summary", "detailed", "report"],
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "AI 코딩 에이전트 시장 동향 2026", "format": "report"},
        ],
    },
    # AADS-190 Phase2-A: 서브에이전트
    "spawn_subagent": {
        "name": "spawn_subagent",
        "description": (
            "독립적 서브에이전트를 실행하여 복잡한 작업을 분할 위임한다. "
            "서브에이전트는 자체 LLM 호출로 작업을 수행하며 읽기 도구를 사용할 수 있다. "
            "'이 부분 분석해줘', '동시에 여러 파일 조사해', '코드 리뷰 해줘'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "서브에이전트에게 위임할 작업 설명",
                },
                "model": {
                    "type": "string",
                    "description": "사용할 모델 (sonnet/opus/haiku, 기본 sonnet)",
                    "enum": ["sonnet", "opus", "haiku"],
                },
                "context": {
                    "type": "string",
                    "description": "추가 컨텍스트 (파일 내용, DB 결과 등)",
                },
                "enable_tools": {
                    "type": "boolean",
                    "description": "도구 사용 허용 여부 (기본 true)",
                },
            },
            "required": ["task"],
        },
        "input_examples": [
            {"task": "KIS 프로젝트의 order_executor.py 분석 후 개선점 보고", "model": "sonnet"},
            {"task": "DB 스키마 분석하고 인덱스 최적화 방안 제시", "enable_tools": True},
        ],
    },
    "spawn_parallel_subagents": {
        "name": "spawn_parallel_subagents",
        "description": (
            "여러 서브에이전트를 병렬로 동시 실행하여 결과를 취합한다. "
            "각 서브에이전트는 독립적으로 LLM 호출을 수행한다. "
            "'4개 프로젝트 동시에 헬스체크해', '여러 파일 동시에 분석해'에 사용."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "task": {"type": "string"},
                            "model": {"type": "string"},
                            "context": {"type": "string"},
                            "enable_tools": {"type": "boolean"},
                        },
                        "required": ["task"],
                    },
                    "description": "실행할 서브에이전트 작업 리스트",
                },
                "max_concurrent": {
                    "type": "integer",
                    "description": "최대 동시 실행 수 (기본 5)",
                },
            },
            "required": ["tasks"],
        },
        "input_examples": [
            {
                "tasks": [
                    {"task": "KIS 프로젝트 헬스체크 및 현황 보고"},
                    {"task": "GO100 프로젝트 최근 에러 로그 분석"},
                    {"task": "AADS 서버 DB 커넥션 상태 확인"},
                ],
            },
        ],
    },
    # AADS-188B: 시맨틱 코드 검색
    "semantic_code_search": {
        "name": "semantic_code_search",
        "description": (
            "ChromaDB 벡터 인덱스로 코드베이스를 시맨틱 검색한다. "
            "'인증 로직 어디 있어?', '헬스체크 함수 찾아줘' 같은 자연어 질의에 "
            "관련 코드 청크(파일, 라인, 스니펫, 유사도 점수)를 반환한다. "
            "index_project를 먼저 실행해야 결과가 나온다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "자연어 검색 질의 (예: '헬스체크 로직', '인텐트 분류 함수')",
                },
                "project": {
                    "type": "string",
                    "description": "프로젝트 필터 (AADS/KIS/GO100/SF/NTV2/NAS). 생략 시 전체 검색.",
                    "enum": SEARCH_PROJECT_ENUM,
                },
                "top_k": {
                    "type": "integer",
                    "description": "반환할 결과 수 (기본 5, 최대 20)",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
        "input_examples": [
            {"query": "헬스체크 로직", "project": "AADS", "top_k": 5},
            {"query": "인텐트 분류", "project": "AADS"},
            {"query": "인증 미들웨어"},
        ],
        "defer_loading": True,
    },
    "aag_findings": {
        "name": "aag_findings",
        "description": "코드를 고치기 전에 그 파일이 어느 라우트·테이블·결함과 닿아 있는지 먼저 확인할 때 사용한다. 최신 AAG 스냅샷의 결함을 조건별로 조회한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트 이름 (예: AADS, ACCT)"},
                "repository_id": {"type": "string", "description": "v2 저장소 식별자 (선택)"},
                "target_ref": {"type": "string", "description": "v2 Git ref (선택)"},
                "governance_scope": {"type": "string", "default": "default", "description": "v2 거버넌스 범위"},
                "rule": {"type": "string", "description": "AAG 규칙 필터"},
                "severity": {"type": "string", "description": "심각도 필터 (예: P1)"},
                "path_prefix": {"type": "string", "description": "파일 경로 접두사 필터"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
            "required": ["project"],
        },
        "defer_loading": True,
    },
    "aag_brief": {
        "name": "aag_brief",
        "description": "코드를 고치기 전에 그 파일이 어느 라우트·테이블·결함과 닿아 있는지 먼저 확인할 때 사용한다. 정본 brief.py로 대상 지시서 또는 파일의 착수 브리프를 만든다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트 이름 (예: AADS, ACCT)"},
                "target": {"type": "string", "description": "지시서 문장 또는 파일 경로"},
                "repository_id": {"type": "string", "description": "v2 저장소 식별자 (선택)"},
                "target_ref": {"type": "string", "description": "v2 Git ref (선택)"},
                "governance_scope": {"type": "string", "default": "default", "description": "v2 거버넌스 범위"},
            },
            "required": ["project", "target"],
        },
        "defer_loading": True,
    },
    # ── Pipeline Runner: 호스트 독립 실행 (권장) ────────────────────────────
    "pipeline_runner_submit": {
        "name": "pipeline_runner_submit",
        "description": "코드 수정/배포 작업을 Pipeline Runner로 제출. 각 서버의 Runner가 독립적으로 Claude Code를 실행. 서버 재시작 무영향. 서버매핑: AADS→contabo116, KIS/GO100→contabo14, SF/NTV2→cafe24_114, ACCT→cafe24_114 (aads-server 저장소, AADS_ACCT_REPO_DIR).",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트",
                    "enum": SSH_PROJECT_ENUM,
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
                "size": {
                    "type": "string",
                    "description": "작업 규모 — 어드민 러너 모델 설정값에서 자동 선택. 기본값: M",
                    "enum": ["XS", "S", "M", "L", "XL"],
                    "default": "M",
                },
                "worker_model": {
                    "type": "string",
                    "description": "직접 실행 모델. 기본 제출에서는 비워두세요. 이전 실패 재시도, 인증/호환성 문제 우회, 또는 CEO가 반드시 특정 모델을 지시한 경우에만 worker_model_reason과 함께 사용합니다.",
                    "default": "",
                },
                "worker_model_reason": {
                    "type": "string",
                    "description": "직접 모델 지정 사유. worker_model을 저장하려면 필수입니다.",
                    "default": "",
                },
            },
            "required": ["project", "instruction"],
        },
        "input_examples": [
            {"project": "KIS", "instruction": "order_executor.py에서 NoneType 에러 방어 코드 추가"},
            {"project": "AADS", "instruction": "헬스체크 API에 디스크 사용량 지표 추가", "max_cycles": 2},
        ],
    },
    "pipeline_runner_status": {
        "name": "pipeline_runner_status",
        "description": "Pipeline Runner 작업 상태 조회. job_id 없으면 기본은 현재 채팅 세션 작업만 조회하고, `scope=all`일 때만 전체 목록을 조회한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "작업 ID (없으면 전체 목록)"},
                "status": {"type": "string", "description": "필터: queued, running, awaiting_approval, done, error"},
                "scope": {"type": "string", "description": "조회 범위. 기본=current_session, 전체 조회 시 all"},
                "session_id": {"type": "string", "description": "특정 채팅 세션 UUID. 기본은 현재 세션"},
            },
        },
        "input_examples": [
            {"job_id": "runner-abc12345"},
            {"status": "awaiting_approval"},
            {"scope": "all", "status": "queued"},
            {},
        ],
    },
    "pipeline_runner_approve": {
        "name": "pipeline_runner_approve",
        "description": "Pipeline Runner 작업 승인 또는 거부. awaiting_approval 상태에서만 가능.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "작업 ID"},
                "action": {"type": "string", "enum": ["approve", "reject"], "description": "승인/거부"},
                "feedback": {"type": "string", "description": "피드백 (거부 시 사유)"},
                "expected_commit_sha": {
                    "type": "string",
                    "pattern": "^[0-9a-fA-F]{40}$",
                    "description": "승인 대상 전체 commit SHA (40자리 hex)",
                },
                "expected_diff_sha256": {
                    "type": "string",
                    "pattern": "^[0-9a-fA-F]{64}$",
                    "description": "승인 대상 전체 git_diff SHA-256",
                },
                "review_id": {
                    "type": "string",
                    "pattern": "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
                    "description": "검수 PASS 근거 code_reviews.id (UUID)",
                },
            },
            "required": ["job_id", "action"],
        },
        "input_examples": [
            {"job_id": "runner-abc12345", "action": "approve"},
            {"job_id": "runner-abc12345", "action": "reject", "feedback": "테스트 코드 누락"},
        ],
    },
    "pipeline_review_adjudicate": {
        "name": "pipeline_review_adjudicate",
        "description": "자동 재검수 상한에 도달한 review_hold 작업을 원 세션이 read-only로 판정합니다. SHA와 diff hash가 일치할 때만 중앙 상태 머신에 결과를 제출하며 배포·push는 수행하지 않습니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "원 세션 판정 요청의 Runner 작업 ID"},
                "expected_commit_sha": {"type": "string", "description": "판정 요청에 고정된 commit SHA"},
                "expected_diff_sha256": {"type": "string", "description": "판정 요청에 고정된 git_diff SHA-256"},
                "verdict": {"type": "string", "enum": ["APPROVE", "REJECT", "UNKNOWN"]},
                "findings": {"type": "string", "description": "read-only 검수 근거 또는 차단 사유"},
            },
            "required": ["job_id", "expected_commit_sha", "expected_diff_sha256", "verdict", "findings"],
        },
        "input_examples": [{
            "job_id": "runner-abc12345",
            "expected_commit_sha": "0123456789abcdef0123456789abcdef01234567",
            "expected_diff_sha256": "0" * 64,
            "verdict": "UNKNOWN",
            "findings": "테스트 증거가 없어 판정 보류",
        }],
    },
    # ── Pipeline Runner: 레거시 Pipeline C 완전 제거 (Runner로 대체) ──────
    # pipeline_c_start/status/approve → 도구 정의 제거됨 (2026-03-16)
    # execute_tool 디스패처에는 남아있어 기존 호출은 에러 메시지 반환
    # ─── Memory Upgrade: F12 Timeline + F5 Tool Recall ───────────────────────
    "query_timeline": {
        "name": "query_timeline",
        "description": "프로젝트별 시간순 이력 조회. memory_facts에서 타임라인 형태로 프로젝트 이벤트, 결정, 변경 이력을 보여줌.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "description": "프로젝트명 (KIS, AADS, GO100, SF, NTV2 등)",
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
    # ─── C4: Decision Dependency Graph ──────────────────────────────────
    "query_decision_graph": {
        "name": "query_decision_graph",
        "description": "결정/사실의 의존관계 트리를 탐색. subject 또는 fact_id로 시작하여 related_facts를 최대 3단계 재귀 탐색.",
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {
                    "type": "string",
                    "description": "검색할 사실의 subject (부분 일치, 선택)",
                },
                "fact_id": {
                    "type": "string",
                    "description": "시작 사실의 UUID (정확히 지정, 선택)",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "탐색 깊이 (1~3, 기본 3)",
                },
            },
            "required": [],
        },
    },
    "recall_tool_result": {
        "name": "recall_tool_result",
        "description": "과거 도구 실행 결과를 검색. 재실행 없이 이전 도구 결과를 즉시 참조.",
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
    "tool_metrics": {
        "name": "tool_metrics",
        "description": "도구 사용 통계 조회 (호출수, 실패율, p95 지연시간)",
        "input_schema": {
            "type": "object",
            "properties": {
                "period": {
                    "type": "string",
                    "description": "조회 기간 (24h, 7d, 30d). 기본 24h",
                    "enum": ["24h", "7d", "30d"],
                    "default": "24h",
                },
                "tool_name": {
                    "type": "string",
                    "description": "특정 도구명 필터 (선택)",
                },
            },
            "required": [],
        },
        "input_examples": [
            {"period": "24h"},
            {"period": "7d", "tool_name": "query_database"},
        ],
    },
    "llm_response_metrics": {
        "name": "llm_response_metrics",
        "description": "채팅 응답, 백그라운드 LLM, Claude/Codex CLI 러너의 모델별 응답속도와 실패율을 통합 조회합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "description": "조회 기간 시간 단위. 기본 24, 최대 168",
                    "default": 24,
                    "minimum": 1,
                    "maximum": 168,
                },
                "model": {
                    "type": "string",
                    "description": "모델명 부분 필터. 예: claude, codex, gpt-5.6-sol",
                },
            },
            "required": [],
        },
        "input_examples": [
            {"hours": 24},
            {"hours": 168, "model": "codex"},
            {"hours": 168, "model": "claude"},
        ],
    },
    "db_safe_write": {
        "name": "db_safe_write",
        "description": "안전한 DB 쓰기 (단일 INSERT/UPDATE/DELETE 문 1개만 허용 — 다중 문장·BEGIN/COMMIT/ROLLBACK/SAVEPOINT/SET/DO/CALL 차단, DDL 차단, 트랜잭션 강제, 전후 카운트 검증, dry-run 지원). saas_users/tenant_memberships/tenants 쓰기는 활성 Vault 자격증명이 참조하는 로그인 계정·멤버십·조직을 비활성화하면 전체 롤백된다",
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "실행할 INSERT/UPDATE/DELETE SQL",
                },
                "params": {
                    "type": "array",
                    "description": "SQL 바인드 파라미터 (선택)",
                    "items": {},
                    "default": [],
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "true면 커밋하지 않고 검증만 (기본 false). 보호 테이블 쓰기는 트랜잭션 안에서 실행해 실제와 같은 보호 판정을 한 뒤 롤백한다",
                    "default": False,
                },
                "project": {
                    "type": "string",
                    "description": "대상 프로젝트 DB (선택). 생략 시 AADS DB. GO100/KIS 는 차단(14번 쓰기는 14번에서 직접). SF/NTV2/ACCT 미지원 (지원 외 값은 차단되며 AADS 로 폴백하지 않음)",
                },
            },
            "required": ["sql"],
        },
    },
    "notify_channel": {
        "name": "notify_channel",
        "description": "다중 채널 알림 전송 (텔레그램/슬랙). 중복 방지(5분 dedup) 내장.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "알림 메시지",
                },
                "channel": {
                    "type": "string",
                    "description": "전송 채널 (telegram/slack/all). 기본 telegram",
                    "enum": ["telegram", "slack", "all"],
                    "default": "telegram",
                },
                "level": {
                    "type": "string",
                    "description": "알림 수준 (info/warn/error/success). 기본 info",
                    "enum": ["info", "warn", "error", "success"],
                    "default": "info",
                },
                "dedup_key": {
                    "type": "string",
                    "description": "중복 방지 키 (선택, 미지정 시 메시지 해시 자동 생성)",
                    "default": "",
                },
            },
            "required": ["message"],
        },
    },
    "tool_layer_audit": {
        "name": "tool_layer_audit",
        "description": "MCP/Registry/Executor 3-Layer 도구 정합성 검사. 누락/불일치 도구를 탐지한다.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    # ─── 첨부파일 재읽기 도구 ─────────────────────────────────────────────────
    "read_uploaded_file": {
        "name": "read_uploaded_file",
        "description": "이전에 업로드된 첨부파일을 다시 읽습니다. 파일명(일부 가능) 또는 워크스페이스 내 전체 파일 목록 조회.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "파일명 또는 검색어 (부분 일치). 비워두면 최근 파일 목록 반환.",
                    "default": "",
                },
                "workspace_id": {
                    "type": "string",
                    "description": "워크스페이스 ID (선택, 현재 세션 워크스페이스 자동 사용).",
                    "default": "",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "최대 읽기 문자 수 (기본 100000).",
                    "default": 100000,
                },
            },
            "required": [],
        },
        "input_examples": [
            {"filename": "DESK-MANAGER"},
            {"filename": "보고서"},
            {"filename": ""},
        ],
    },
    # ── 미디어/생성 ──────────────────────────────────────────────────────────
    "generate_image": {
        "name": "generate_image",
        "description": "이미지 생성. gpt-image-2, imagen-4.0-*, gemini-3.1-flash-image-preview, genspark-image-ui 라우팅 문자열을 인식한다. 구독 경로는 codex-gpt-image-2 또는 agy-nano-banana-2를 model_id에 지정한다. genspark_ui는 로그인된 Browser Bridge/PC Agent 세션으로 생성·다운로드·서버저장 큐를 만든다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "이미지 생성 프롬프트"},
                "size": {"type": "string", "default": "1024x1024", "description": "구독 모델은 auto 또는 정사각형 구도(1024x1024)를 지원하며 실제 픽셀 크기는 생성 결과를 따릅니다."},
                "model_id": {"type": "string", "description": "선택 모델 (예: gpt-image-2, codex-gpt-image-2, agy-nano-banana-2)"},
                "provider": {"type": "string", "description": "선택 provider (openai/google/gemini/genspark_ui/codex/antigravity)"},
                "session_id": {"type": "string", "description": "요청 채팅 세션 ID"},
                "browser_work_key": {"type": "string", "description": "Genspark UI 자동화용 Browser Bridge 업무 키"},
                "target_url": {"type": "string", "description": "Genspark agent/chat URL"},
            },
            "required": ["prompt"],
        },
    },
    "edit_image": {
        "name": "edit_image",
        "description": "이미지 편집 job 생성/실행. DB 기본 라우팅을 우선 사용하고 미설정 시 NOT_CONFIGURED를 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "이미지 편집 지시"},
                "image_path": {"type": "string", "description": "편집할 로컬 이미지 경로"},
                "image_url": {"type": "string", "description": "편집할 이미지 URL 또는 참조"},
                "image_data": {"type": "string", "description": "data URI/base64 이미지"},
                "mask_path": {"type": "string", "description": "선택 마스크 이미지 경로"},
                "size": {"type": "string", "default": "1024x1024"},
                "model_id": {"type": "string", "description": "선택 모델"},
                "provider": {"type": "string", "description": "선택 provider"},
                "session_id": {"type": "string", "description": "요청 채팅 세션 ID"},
            },
            "required": ["prompt"],
        },
    },
    "generate_video": {
        "name": "generate_video",
        "description": "비동기 동영상 생성 job 생성. sora-2, sora-2-pro, veo-3.1-generate-preview, genspark-video-ui 라우팅 문자열을 인식한다. genspark_ui는 로그인된 Browser Bridge/PC Agent 세션으로 생성·다운로드·서버저장 큐를 만든다.",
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
    "video_status": {
        "name": "video_status",
        "description": "동영상 생성 job 상태 조회.",
        "input_schema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "generate_video가 반환한 job_id"}},
            "required": ["job_id"],
        },
    },
    "video_download": {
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
    "local_model_queue_status": {
        "name": "local_model_queue_status",
        "description": "CEO PC 로컬 모델 설치 큐와 PC Agent 연결/lease 상태를 조회한다. scripts/local_model_install_queue.json이 canonical queue다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "선택 PC Agent id"},
                "include_items": {"type": "boolean", "default": True},
            },
        },
    },
    "local_model_install_test": {
        "name": "local_model_install_test",
        "description": "CEO PC 로컬 모델 큐 항목 하나만 prepare/install/test 한다. 대형 모델 병렬 설치는 하지 않으며 설치/다운로드는 명시 플래그가 필요하다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "local_model_queue_status가 반환한 item_id"},
                "action": {"type": "string", "enum": ["status", "prepare", "install", "test", "install_test"], "default": "prepare"},
                "agent_id": {"type": "string"},
                "allow_install": {"type": "boolean", "default": False},
                "allow_download": {"type": "boolean", "default": False},
                "timeout_seconds": {"type": "number", "default": 900},
            },
            "required": ["item_id"],
        },
    },
    "generate_music": {
        "name": "generate_music",
        "description": "CEO PC local_music 비동기 job 생성. 설치/런타임 준비 전에는 queued/prepared 상태만 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "음악/오디오 생성 프롬프트"},
                "input_refs": {"type": "object", "default": {}},
                "model_id": {"type": "string"},
                "provider": {"type": "string", "default": "pc_local"},
                "session_id": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    "generate_three_d_asset": {
        "name": "generate_three_d_asset",
        "description": "CEO PC local_3d 비동기 job 생성. 설치/런타임 준비 전에는 queued/prepared 상태만 반환한다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "3D asset 생성 프롬프트"},
                "input_refs": {"type": "object", "default": {}},
                "model_id": {"type": "string"},
                "provider": {"type": "string", "default": "pc_local"},
                "session_id": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    "media_job_status": {
        "name": "media_job_status",
        "description": "image/video/music/3D 공통 media_generation_jobs 상태 조회.",
        "input_schema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "media job id"}},
            "required": ["job_id"],
        },
    },
    # ── 한국어 검색 ──────────────────────────────────────────────────────────
    "search_naver": {
        "name": "search_naver",
        "description": "네이버 검색 (웹/뉴스/블로그/지식인/백과). 한국어 콘텐츠 검색에 최적.",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "search_type": {"type": "string", "enum": ["webkr","blog","news","kin","encyc","image","shop"], "default": "webkr"}}, "required": ["query"]},
    },
    "search_naver_multi": {
        "name": "search_naver_multi",
        "description": "네이버 다중 검색 (웹+뉴스+블로그 동시). 종합 한국어 검색.",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "types": {"type": "array", "items": {"type": "string"}, "default": ["webkr","news","blog"]}}, "required": ["query"]},
    },
    "search_kakao": {
        "name": "search_kakao",
        "description": "카카오 검색 (웹/블로그/카페).",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "search_type": {"type": "string", "enum": ["web","blog","cafe"], "default": "web"}}, "required": ["query"]},
    },
    "gemini_grounding_search": {
        "name": "gemini_grounding_search",
        "description": "Gemini Grounding 실시간 팩트 검색. Google 검색 기반 근거 있는 답변 생성.",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "context": {"type": "string", "default": ""}}, "required": ["query"]},
    },
    "search_chat_history": {
        "name": "search_chat_history",
        "description": "이전 채팅 히스토리 검색 (키워드+시맨틱). 크로스세션 대화 내용 탐색.",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "project": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 10}}, "required": ["query"]},
    },
    "fetch_url": {
        "name": "fetch_url",
        "description": "URL 페이지 내용 가져오기 (SSRF 방어 적용).",
        "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    },
    # ── 검증/팩트체크 ────────────────────────────────────────────────────────
    "fact_check": {
        "name": "fact_check",
        "description": "팩트체크 — DB 데이터 + 웹 검색 교차 검증으로 주장의 사실 여부 판정.",
        "input_schema": {"type": "object", "properties": {"claim": {"type": "string", "description": "검증할 주장/사실"}}, "required": ["claim"]},
    },
    "fact_check_multiple": {
        "name": "fact_check_multiple",
        "description": "다건 팩트체크 — 여러 주장을 한 번에 검증.",
        "input_schema": {"type": "object", "properties": {"claims": {"type": "array", "items": {"type": "string"}}}, "required": ["claims"]},
    },
    # ── 실행/샌드박스 ────────────────────────────────────────────────────────
    "execute_sandbox": {
        "name": "execute_sandbox",
        "description": "Docker 격리 환경에서 코드 실행 (Python/JS/Bash). 안전한 코드 테스트용.",
        "input_schema": {"type": "object", "properties": {"code": {"type": "string"}, "language": {"type": "string", "enum": ["python","javascript","bash"], "default": "python"}, "timeout": {"type": "integer", "default": 30}}, "required": ["code"]},
    },
    "search_logs": {
        "name": "search_logs",
        "description": "서버 로그 검색 (에러/경고 탐색).",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "service": {"type": "string", "default": ""}, "lines": {"type": "integer", "default": 100}}, "required": ["query"]},
    },
    # ── 알림/커뮤니케이션 ────────────────────────────────────────────────────
    "send_telegram": {
        "name": "send_telegram",
        "description": "CEO 텔레그램으로 메시지 발송. 긴급 알림, 작업 완료 보고 등.",
        "input_schema": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
    },
    "evaluate_alerts": {
        "name": "evaluate_alerts",
        "description": "알림 규칙 평가 — 서버 메트릭 수집 후 임계값 초과 시 자동 알림 발송.",
        "input_schema": {"type": "object", "properties": {}},
    },
    "send_alert_message": {
        "name": "send_alert_message",
        "description": "커스텀 레벨 알림 발송 (info/warning/critical).",
        "input_schema": {"type": "object", "properties": {"message": {"type": "string"}, "level": {"type": "string", "enum": ["info","warning","critical"], "default": "info"}}, "required": ["message"]},
    },
    # ── QA ────────────────────────────────────────────────────────────────────
    "visual_qa_test": {
        "name": "visual_qa_test",
        "description": "UI 비주얼 테스트 (Playwright 기반). 현재 capture_screenshot + 분석 조합 권장.",
        "input_schema": {"type": "object", "properties": {"url": {"type": "string"}, "checks": {"type": "array", "items": {"type": "string"}}}, "required": ["url"]},
    },
    # ── E2E Credential Vault (AADS-VAULT) ──────────────────────────────────
    "credential_list": {
        "name": "credential_list",
        "description": "E2E Credential Vault 자격증명 목록 조회. project/service 필터 지원. 비밀번호 마스킹.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트 필터 (선택)"},
                "service": {"type": "string", "description": "서비스명 필터 (선택)"},
            },
            "required": [],
        },
    },
    "credential_register": {
        "name": "credential_register",
        "description": "새 자격증명 등록 (Fernet 암호화 저장). 동일 service+project+label이면 UPSERT.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string", "description": "서비스명"},
                "username": {"type": "string", "description": "로그인 아이디"},
                "password": {"type": "string", "description": "비밀번호"},
                "project": {"type": "string", "description": "프로젝트명 (선택)"},
                "label": {"type": "string", "description": "라벨 (기본: 기본)"},
                "login_url": {"type": "string", "description": "로그인 URL (선택)"},
                "login_steps": {"type": "array", "description": "자동 로그인 스텝 (선택)", "items": {"type": "object"}},
            },
            "required": ["service", "username", "password"],
        },
    },
    "vault_request_credential_input": {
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
    "credential_delete": {
        "name": "credential_delete",
        "description": "자격증명 소프트 삭제.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string", "description": "삭제할 자격증명 UUID"},
            },
            "required": ["credential_id"],
        },
    },
    "credential_test_login": {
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
    "get_e2e_login_url": {
        "name": "get_e2e_login_url",
        "description": "프로젝트별 E2E 브라우저 자동 로그인 URL 생성. NTV2는 role 지정 가능(admin/md/wholesale/retail 등). NTV1은 폼 로그인 정보 반환.",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트", "enum": ["AADS", "GO100", "NTV2", "SF", "KIS", "NTV1_ADMIN", "NTV1_RETAIL", "NTV1_WHOLESALE"]},
                "redirect": {"type": "string", "description": "로그인 후 이동할 경로 (선택)"},
                "role": {"type": "string", "description": "NTV2 역할 (선택)", "enum": ["admin", "md", "purchaser", "wholesale", "retail", "outsource"]},
            },
            "required": ["project"],
        },
    },
    "google_sheets_register": {
        "name": "google_sheets_register",
        "description": "Google Sheets 서비스계정 JSON을 Vault에 암호화 등록합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service_account_json": {"type": "object", "description": "Google service-account JSON"},
                "project": {"type": "string", "default": "AADS"},
                "label": {"type": "string", "default": "default"},
                "scopes": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["service_account_json"],
        },
    },
    "google_sheets_read": {
        "name": "google_sheets_read",
        "description": "Google Sheets 범위를 읽습니다. spreadsheet_id는 URL 또는 ID 모두 허용.",
        "input_schema": {
            "type": "object",
            "properties": {
                "credential_id": {"type": "string"},
                "spreadsheet_id": {"type": "string"},
                "range_name": {"type": "string"},
                "major_dimension": {"type": "string", "enum": ["ROWS", "COLUMNS"], "default": "ROWS"},
            },
            "required": ["credential_id", "spreadsheet_id", "range_name"],
        },
    },
    "google_sheets_update": {
        "name": "google_sheets_update",
        "description": "Google Sheets 지정 범위를 2D values로 덮어씁니다.",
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
    "google_sheets_append": {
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
    "google_sheets_write_records": {
        "name": "google_sheets_write_records",
        "description": "dict 배열을 표 형태로 Google Sheets에 씁니다.",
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
    "google_sheets_clear": {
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
    "google_sheets_create": {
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
    # ── CEO 아젠다 관리 (AADS-CEO-AGENDA) ────────────────────────────────────
    "add_agenda": {
        "name": "add_agenda",
        "description": (
            "CEO/CTO 아젠다 등록. 전략 논의·미결정 사항을 저장해 나중에 재개할 수 있도록 함. "
            "CTO는 자기 프로젝트만 등록 가능. CEO는 전체 프로젝트 등록 가능."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트 코드", "enum": SEARCH_PROJECT_ENUM},
                "title": {"type": "string", "description": "아젠다 제목 (200자 이하)"},
                "summary": {"type": "string", "description": "핵심 논점 + 옵션 + 미결정 사항 (마크다운)"},
                "priority": {"type": "string", "description": "우선순위", "enum": ["P0", "P1", "P2", "P3"], "default": "P2"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "검색용 태그"},
                "created_by": {"type": "string", "description": "CEO 또는 프로젝트명(CTO)", "default": "CEO"},
                "source_session_id": {"type": "string", "description": "논의가 발생한 세션 ID"},
            },
            "required": ["project", "title", "summary"],
        },
        "input_examples": [
            {"project": "KIS", "title": "RSI 전략 임계값 재설정", "summary": "현재 70/30 → 65/35 또는 68/32 옵션 논의중. 백테스트 필요.", "priority": "P1", "tags": ["RSI", "전략", "임계값"], "created_by": "KIS"},
            {"project": "AADS", "title": "멀티모달 입력 지원 여부", "summary": "이미지 분석 기능 추가 검토. 비용 vs 효과 분석 필요.", "priority": "P2", "created_by": "CEO"},
        ],
    },
    "list_agendas": {
        "name": "list_agendas",
        "description": (
            "아젠다 목록 조회. project=None이면 전체(CEO용), project 지정 시 해당 프로젝트만(CTO용). "
            "우선순위 순 정렬. status/priority 필터 지원."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "프로젝트 필터 (없으면 전체)", "enum": SEARCH_PROJECT_ENUM},
                "status": {"type": "string", "description": "상태 필터", "enum": ["논의중", "보류", "결정", "진행중", "완료"]},
                "priority": {"type": "string", "description": "우선순위 필터", "enum": ["P0", "P1", "P2", "P3"]},
            },
        },
        "input_examples": [
            {"project": "KIS"},
            {"status": "논의중"},
            {"priority": "P0"},
        ],
    },
    "get_agenda": {
        "name": "get_agenda",
        "description": "아젠다 단건 상세 조회. summary, decision 등 전체 내용 반환.",
        "input_schema": {
            "type": "object",
            "properties": {
                "agenda_id": {"type": "integer", "description": "아젠다 ID"},
            },
            "required": ["agenda_id"],
        },
        "input_examples": [{"agenda_id": 1}],
    },
    "update_agenda": {
        "name": "update_agenda",
        "description": (
            "아젠다 상태/내용 업데이트. CTO는 논의중↔보류만 변경 가능. "
            "CEO는 모든 상태 변경 가능."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agenda_id": {"type": "integer", "description": "아젠다 ID"},
                "title": {"type": "string", "description": "새 제목"},
                "summary": {"type": "string", "description": "새 요약 내용"},
                "status": {"type": "string", "description": "새 상태", "enum": ["논의중", "보류", "결정", "진행중", "완료"]},
                "priority": {"type": "string", "description": "새 우선순위", "enum": ["P0", "P1", "P2", "P3"]},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "새 태그 목록"},
            },
            "required": ["agenda_id"],
        },
        "input_examples": [
            {"agenda_id": 1, "status": "보류"},
            {"agenda_id": 2, "priority": "P1", "tags": ["긴급", "리뷰필요"]},
        ],
    },
    "decide_agenda": {
        "name": "decide_agenda",
        "description": (
            "CEO 결정 기록 — status를 '결정'으로 변경하고 결정 내용을 저장. "
            "CEO 세션에서만 사용 가능."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "agenda_id": {"type": "integer", "description": "아젠다 ID"},
                "decision": {"type": "string", "description": "CEO 결정 내용"},
            },
            "required": ["agenda_id", "decision"],
        },
        "input_examples": [
            {"agenda_id": 1, "decision": "RSI 임계값 68/32로 결정. 다음 스프린트에 백테스트 후 반영."},
        ],
    },
    "search_agendas": {
        "name": "search_agendas",
        "description": "아젠다 키워드 검색 — title, summary, tags 대상 ILIKE 검색.",
        "input_schema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "검색 키워드"},
            },
            "required": ["keyword"],
        },
        "input_examples": [
            {"keyword": "RSI"},
            {"keyword": "비용"},
        ],
    },
    "handover_write": {
        "name": "handover_write",
        "description": (
            "현재 테넌트의 프로젝트 핸드오버 정본을 생성하거나 갱신합니다. "
            "entry_key를 재사용하면 멱등 갱신되고 모든 리비전은 감사 이벤트로 보존됩니다. "
            "metadata.policy_broadcast=true 면 metadata.policy_targets 로 지정한 같은 프로젝트 세션에 영향 확인 TODO 생성. "
            "policy_targets 는 문자열 배열(세션 id 앞 8자 이상 / role_key 완전 일치 / 세션 제목 일부, 예 "
            "[\"#119\", \"실매매엔진\"])이며, 생략하거나 빈 배열이면 아무 세션에도 만들지 않고, "
            "매칭 0곳이어도 만들지 않는다. 전 세션은 배열 [\"*\"] 만 가능하다(문자열 \"*\" 는 안 됨, "
            "다른 값과 섞으면 \"*\" 는 무시). 결과는 entry.policy_broadcast(created_sessions, skipped_reason)로 돌려준다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": (
                        "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. "
                        "생략 시 현재 채팅 세션을 사용."
                    ),
                },
                "project": {"type": "string", "description": "프로젝트 키(AADS/GO100/KIS/SF/NTV2 등)"},
                "title": {"type": "string", "description": "핸드오버 항목 제목"},
                "body": {"type": "string", "description": "검증 근거와 다음 행동을 포함한 본문"},
                "entry_key": {"type": "string", "description": "재실행 시 동일 항목을 갱신할 안정 키"},
                "entry_type": {"type": "string", "enum": ["status", "decision", "task", "risk", "verification", "note"], "default": "note"},
                "status": {"type": "string", "enum": ["active", "resolved", "superseded", "archived"], "default": "active"},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"], "default": "P2"},
                "source_task_id": {"type": "string"},
                "source_path": {"type": "string"},
                "summary": {"type": "string"},
                "change_summary": {"type": "string"},
                "expected_revision": {"type": "integer", "minimum": 1},
                "metadata": {"type": "object"},
            },
            "required": ["project", "title", "body"],
        },
        "input_examples": [
            {"project": "GO100", "entry_key": "GO100-310-release", "entry_type": "verification", "title": "#310 운영 검증", "body": "API 200, 서비스 active", "status": "resolved", "priority": "P1"},
        ],
    },
    "canonical_document_register": {
        "name": "canonical_document_register",
        "description": (
            "프로젝트 문서를 정본(project_document_heads)에 **초안 리비전**으로 등록합니다. "
            "기존 document_key 면 새 리비전이 추가되고 승인본(approved_revision_id)은 바뀌지 않습니다. "
            "이미 등록된 문서의 새 판본은 기존 키를 그대로 쓴다(레거시 키 포함). "
            "승인은 이 도구로 할 수 없습니다(기존 승인 경로로만). "
            "document_key 는 소문자 kebab(예: ovis-recipe-spec), 슬래시·날짜·버전 금지. "
            "content 또는 file_path(서버 저장소 기준 docs/·reports/ 상대경로) 중 하나가 필요합니다. "
            "change_summary(작성 사유, 왜 이 문서를 쓰는지 한 줄·10자 이상)는 필수이며, 작성 출처인 현재 채팅 세션은 서버가 자동 기록합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. 생략 시 현재 채팅 세션을 사용.",
                },
                "project": {"type": "string", "description": "프로젝트 키(AADS/GO100/KIS/SF/NTV2 등)"},
                "document_key": {"type": "string", "description": "소문자 kebab 문서 키. 재사용하면 새 리비전으로 처리"},
                "kind": {
                    "type": "string",
                    "enum": ["plan", "prd", "spec", "design", "architecture", "contract", "tasks", "report", "reference"],
                },
                "title": {"type": "string"},
                "content": {"type": "string", "description": "본문. file_path 와 함께 주면 파일 내용과 같아야 함"},
                "file_path": {"type": "string", "description": "저장소 상대경로(docs/… 또는 reports/…). 서버가 읽어 본문으로 사용"},
                "change_summary": {"type": "string", "description": "작성 사유(필수) — 왜 이 문서를 쓰는지 한 줄, 10자 이상"},
                "version": {"type": "string", "description": "x.y.z. 생략 시 1.0.<기존 리비전 수> 자동"},
                "expected_generation": {"type": "integer", "minimum": 0, "description": "생략 시 현재 generation 사용"},
                "source_task_id": {"type": "string", "description": "러너 작업이면 해당 job_id(예: runner-1a2b3c4d). 채팅 세션은 서버가 자동 기록"},
                "goal_id": {"type": "string", "description": "연결할 목표 UUID(같은 프로젝트여야 함)"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["project", "document_key", "kind", "title", "change_summary"],
        },
        "input_examples": [
            {"project": "AADS", "document_key": "ovis-recipe-spec", "kind": "spec", "title": "오비스 레시피 명세",
             "file_path": "docs/plans/PRD-OVIS-RECIPE.md", "change_summary": "오비스 레시피 기능의 요구사항을 정본으로 최초 등록"},
        ],
    },
    "braming_lookup": {
        "name": "braming_lookup",
        "description": (
            "내부 관리자 채팅에서 브레인스토밍 주제를 조회합니다. query로 제목 일부를 검색하거나 "
            "topic_id로 상자 트리를 조회합니다. box_id를 함께 주면 해당 상자의 전문을 반환합니다. "
            "같은 제목의 주제가 여럿이면 사용자에게 어느 주제인지 확인하세요."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "주제 목록을 제목 일부로 검색"},
                "include_archived": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "topic_id": {"type": "string", "description": "브레인스토밍 주제 UUID"},
                "box_id": {"type": "string", "description": "전문을 볼 상자 UUID (topic_id 필요)"},
            },
        },
    },
    "braming_manage": {
        "name": "braming_manage",
        "description": (
            "내부 관리자 채팅에서 브레인스토밍 주제와 상자를 관리합니다. create_topic에는 title이 필요하며 "
            "나머지 작업은 braming_lookup으로 먼저 찾은 topic_id가 필요합니다. 제목이 겹치면 사용자에게 확인하세요. "
            "rename_topic에는 title, add_box에는 label, edit_box에는 box_id와 label 또는 content가 필요합니다. "
            "delete_box에는 box_id가 필요하며 하위 상자도 함께 삭제됩니다. 되살리려면 반환된 batch를 "
            "같은 topic_id의 restore_boxes에 넣으세요. 주제 상자는 archive_topic으로 보관하고 "
            "unarchive_topic으로 되살릴 수 있습니다. synthesize가 in_progress이면 braming_lookup으로 확인하세요."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": [
                    "create_topic", "rename_topic", "archive_topic", "unarchive_topic", "add_box",
                    "edit_box", "delete_box", "restore_boxes", "synthesize",
                ]},
                "topic_id": {"type": "string", "description": "브레인스토밍 주제 UUID"},
                "title": {"type": "string", "description": "새 주제 제목"},
                "box_id": {"type": "string", "description": "수정하거나 삭제할 상자 UUID"},
                "parent_box_id": {"type": "string", "description": "상위 상자 UUID. 생략하면 주제 상자"},
                "box_type": {"type": "string", "enum": ["perspective", "idea", "counter", "expansion"],
                             "description": "생략하면 상위 유형에 따라 관점, 아이디어, 확장 중 선택"},
                "label": {"type": "string", "description": "상자 제목"},
                "content": {"type": "string", "description": "상자 내용. 수정 시 빈 문자열로 비울 수 있음"},
                "batch": {"type": "string", "description": "delete_box가 반환한 삭제 묶음 UUID"},
            },
            "required": ["action"],
        },
    },
    "mockup_review_submit": {
        "name": "mockup_review_submit",
        "description": (
            "목업 검토(mockup review)를 만들고 리비전을 등록해 제출합니다. action: create(검토 생성), "
            "revision(manifest 로 리비전 등록, doc_refs 는 리비전에 기록), submit(최신 리비전 제출 — doc_refs 를 주면 "
            "기록된 것과 같은지 확인), status(조회). **승인·철회(approve/revoke)는 이 도구로 할 수 없습니다** — 기존 승인 경로로만 합니다. "
            "채팅 세션 사용자의 테넌트 멤버십과 프로젝트 문서 grant(쓰기)가 있어야 합니다. "
            "서버 검증 오류(422/409)는 error 코드와 detail(서버 값 포함)로 그대로 돌려줍니다. "
            "doc_refs 는 role(plan|prd|spec)마다 document_key+revision_id+content_hash, 또는 exempt_reason(10자 이상)+exempt_policy_ref."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. 생략 시 현재 채팅 세션을 사용.",
                },
                "action": {"type": "string", "enum": ["create", "revision", "submit", "status"]},
                "project": {"type": "string", "description": "프로젝트 키(AADS/GO100/KIS/SF/NTV2 등)"},
                "review_id": {"type": "string", "description": "revision/submit/status 에 필요한 검토 UUID"},
                "title": {"type": "string", "description": "create 전용 검토 제목"},
                "change_type": {"type": "string", "enum": ["new", "modify", "none"], "description": "create 전용"},
                "goal_id": {"type": "string", "description": "create 전용, 같은 프로젝트의 목표 UUID(선택)"},
                "manifest_path": {
                    "type": "string",
                    "description": "revision 전용. 서버 docs/ 기준 상대경로(예 docs/design/mockups/20261015_goal_strip_dormancy/manifest.json). manifest 와 둘 중 하나",
                },
                "manifest": {"type": "object", "description": "revision 전용 manifest 본문(screens/assets/evidence). manifest_path 와 둘 중 하나"},
                "html_source": {
                    "type": "object",
                    "description": (
                        "revision 전용 편의 입력. HTML 한 장을 목업 asset 으로 가져와 manifest.assets 에 primary 항목으로 덧붙인다. "
                        "url(https, aads.newtalk.kr·v2.newtalk.kr 등 허용 호스트) 또는 upload_path(이 채팅에 올린 .html) 중 하나. "
                        "HTML 안에 외부 주소(http(s)·//·/절대경로)나 상대 경로 참조가 있으면 등록하지 않고 목록과 함께 거절한다 "
                        "— 이미지·폰트를 data: 로 넣은 단일 HTML 이어야 한다. screen_id 는 manifest 화면이 하나뿐이면 생략 가능."
                    ),
                    "properties": {
                        "url": {"type": "string"},
                        "upload_path": {"type": "string"},
                        "screen_id": {"type": "string"},
                        "asset_id": {"type": "string"},
                        "phase": {"type": "string", "enum": ["before", "mockup", "implemented"]},
                        "viewport": {"type": "string", "description": "desktop|mobile|tablet|1440x900 형식. 기본 desktop"},
                        "state": {"type": "string", "description": "기본 default"},
                        "fixture_id": {"type": "string"},
                        "capture_source": {"type": "string"},
                    },
                },
                "doc_refs": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string", "enum": ["plan", "prd", "spec"]},
                            "document_key": {"type": "string"},
                            "revision_id": {"type": "string"},
                            "content_hash": {"type": "string"},
                            "exempt_reason": {"type": "string", "description": "면제 사유(10자 이상)"},
                            "exempt_policy_ref": {"type": "string"},
                        },
                        "required": ["role"],
                    },
                },
                "revision_id": {"type": "string", "description": "submit 대상 리비전. 생략 시 최신 리비전"},
                "parent_revision_id": {"type": "string"},
                "manifest_hash": {"type": "string", "description": "검증용 주장값 — 서버가 다시 계산해 다르면 422"},
                "resolves": {"type": "array", "items": {"type": "object"}, "description": "revision 에서 해소하는 변경요청"},
                "expected_generation": {"type": "integer", "minimum": 0, "description": "생략 시 현재 generation 사용"},
                "idempotency_key": {"type": "string", "description": "8~64자 [A-Za-z0-9._:-]. 생략 시 입력으로 결정적 생성"},
            },
            "required": ["action", "project"],
        },
        "input_examples": [
            {"action": "create", "project": "AADS", "title": "목표 띠 칩 목업", "change_type": "modify"},
            {"action": "revision", "project": "AADS", "review_id": "00000000-0000-0000-0000-000000000000",
             "manifest_path": "docs/design/mockups/20261015_goal_strip_dormancy/manifest.json"},
            {"action": "submit", "project": "AADS", "review_id": "00000000-0000-0000-0000-000000000000"},
        ],
    },
    "skill_find": {
        "name": "skill_find",
        "description": (
            "등록된 스킬(ops_skill_library)을 자연어로 검색합니다(읽기 전용). "
            "slug·등급(risk_tier)·정책과 한글 안내(summary_ko·use_when·guide), 실행 가능 여부(executable)를 돌려주며, "
            "실행은 skill_execute 로 합니다. executable=false 스킬은 실행되지 않습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "찾으려는 작업 설명"},
                "project": {"type": "string"},
                "intent": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
            "required": ["query"],
        },
        "input_examples": [{"query": "배민 로그인 사이트 수집", "project": "AADS"}],
    },
    "skill_load": {
        "name": "skill_load",
        "description": (
            "파일 스킬(.claude/skills/<slug>/SKILL.md)의 지침 본문을 읽기 전용으로 불러옵니다. "
            "skill_find 로 slug 를 찾은 뒤 호출하며, candidate·active 모두 불러옵니다. "
            "본문(instructions)·sha256·위험등급을 돌려줄 뿐 스크립트는 실행하지 않습니다. "
            "받은 지침은 프롬프트이며 CLAUDE.md/L1 규칙(R-AUTH·R-DOCKER 등)이 우선합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "스킬 slug (소문자·숫자·하이픈, 예: systematic-debugging)"},
            },
            "required": ["slug"],
        },
        "input_examples": [{"slug": "systematic-debugging"}],
    },
    "skill_execute": {
        "name": "skill_execute",
        "description": (
            "active 상태의 등록 스킬을 실행하고 ops_skill_runs 에 기록합니다. "
            "read 등급은 즉시 실행하고, write/deploy/auth/financial 은 대표님 승인 카드 승인 후 "
            "같은 호출을 다시 실행해야 합니다(approval_required 응답). "
            "candidate 등 active 가 아닌 버전과 destructive 등급은 실행하지 않습니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "skill": {"type": "string", "description": "스킬 slug 또는 id"},
                "version": {"type": "string", "description": "생략 시 active 버전"},
                "input": {"type": "object", "description": "스킬 input_schema 에 맞는 입력"},
                "idempotency_key": {"type": "string", "description": "8자 이상. 생략 시 필요하면 입력으로 결정적 생성"},
            },
            "required": ["skill"],
        },
        "input_examples": [{"skill": "example-skill-slug", "input": {"query": "상태"}}],
    },
    "canonical_document_review": {
        "name": "canonical_document_review",
        "description": (
            "정본 문서 최신 판본을 초안→검토로 넘깁니다. 승인은 CEO 만 합니다(위임이 부여된 세션은 canonical_document_approve). "
            "PM 역할 세션과 CEO 통합지시 세션에서만 쓸 수 있고, reason(10자 이상)이 필요합니다. "
            "이미 검토 상태면 그대로 성공(멱등)이며 승인·보관된 판본은 거절합니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. 생략 시 현재 채팅 세션을 사용.",
                },
                "project": {"type": "string", "description": "프로젝트 키(AADS/GO100/KIS/SF/NTV2 등)"},
                "document_key": {"type": "string", "description": "검토로 넘길 정본 문서 키"},
                "reason": {"type": "string", "description": "검토로 올리는 사유(10자 이상)"},
            },
            "required": ["project", "document_key", "reason"],
        },
        "input_examples": [{"project": "AADS", "document_key": "ovis-recipe-spec", "reason": "PRD 게이트 점검을 마쳐 CEO 승인 검토를 요청합니다"}],
    },
    "canonical_document_approve": {
        "name": "canonical_document_approve",
        "description": (
            "정본 문서 최신 판본을 위임 승인합니다. 사람이 이 세션(또는 역할)에 승인 위임을 부여했고, "
            "anthropic·openai 교차검수가 모두 pass(reject·blocker·major 0)일 때만 승인됩니다. "
            "조건이 안 맞으면 승인하지 않고 막은 사유 code(delegation_missing, cross_review_major_present 등)를 돌려줍니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. 생략 시 현재 채팅 세션을 사용.",
                },
                "project": {"type": "string", "description": "프로젝트 키(AADS/GO100/KIS/SF/NTV2 등)"},
                "document_key": {"type": "string", "description": "승인할 정본 문서 키"},
                "revision_id": {"type": "string", "description": "승인할 최신 판본의 revision_id(UUID)"},
                "expected_generation": {"type": "integer", "description": "조회로 확인한 문서 generation"},
                "reason": {"type": "string", "description": "승인 사유(10자 이상)"},
            },
            "required": ["project", "document_key", "revision_id", "expected_generation", "reason"],
        },
        "input_examples": [{"project": "AADS", "document_key": "ovis-recipe-spec",
                            "revision_id": "00000000-0000-0000-0000-000000000000", "expected_generation": 3,
                            "reason": "교차검수 두 회사 통과, 위임 범위 안이라 승인합니다"}],
    },
    "canonical_document_lookup": {
        "name": "canonical_document_lookup",
        "description": (
            "문서 정본 등록 여부를 조회합니다(읽기 전용). document_key, query(키·제목 검색어), "
            "file_path(저장소 상대경로) 중 하나로 찾고, latest/approved 리비전과 generation 을 돌려줍니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. 생략 시 현재 채팅 세션을 사용.",
                },
                "project": {"type": "string"},
                "document_key": {"type": "string"},
                "query": {"type": "string"},
                "file_path": {"type": "string"},
            },
            "required": ["project"],
        },
        "input_examples": [{"project": "AADS", "document_key": "ovis-recipe-spec"}, {"project": "AADS", "query": "레시피"}],
    },
    "handover_search": {
        "name": "handover_search",
        "description": "현재 테넌트의 전 프로젝트 핸드오버를 프로젝트·상태·유형·키워드로 검색합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": (
                        "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. "
                        "생략 시 현재 채팅 세션을 사용."
                    ),
                },
                "project": {"type": "string"},
                "query": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "resolved", "superseded", "archived"]},
                "entry_type": {"type": "string", "enum": ["status", "decision", "task", "risk", "verification", "note"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
        "input_examples": [{"project": "GO100", "query": "파동 엔진", "status": "active"}],
    },
    "handover_export": {
        "name": "handover_export",
        "description": "DB 정본에서 프로젝트의 현재 핸드오버 Markdown을 생성합니다.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": (
                        "MCP 브리지 등 채팅 컨텍스트가 없는 호출에서만 명시. "
                        "생략 시 현재 채팅 세션을 사용."
                    ),
                },
                "project": {"type": "string"},
                "include_archived": {"type": "boolean", "default": False},
            },
            "required": ["project"],
        },
        "input_examples": [{"project": "GO100"}],
    },
    "propose_next_steps": {
        "name": "propose_next_steps",
        "description": (
            "보고 끝의 '다음 단계' 를 대표님이 체크해 승인할 수 있는 카드로 올립니다. "
            "승인하시면 그 제안을 이어서 자동 수행합니다. "
            "이미 승인받은 범위 안인 제안은 카드를 만들지 않고 auto 로 돌려줍니다. "
            "조치·배포·조사처럼 '다음에 무엇을 할까' 를 제시할 때 쓰고, "
            "도구가 게이트에 막혔을 때는 쓰지 마십시오 — 그쪽은 카드가 자동으로 뜹니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "제안 1~5건. 많으면 읽지 않고 누르게 되므로 5건까지만 받습니다.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "무엇을 할지 한 줄 (필수)",
                            },
                            "detail": {
                                "type": "string",
                                "description": "왜 필요한지·무엇이 바뀌는지",
                            },
                            "tool": {
                                "type": "string",
                                "description": (
                                    "이 단계에서 쓸 도구 이름. 적어 두면 이미 받아 둔 "
                                    "미션·골 승인이 덮는지 확인해 중복 질문을 건너뜁니다."
                                ),
                            },
                            "tool_input": {
                                "type": "object",
                                "description": (
                                    "이 단계에서 사용할 도구의 입력. 러너 제출은 project와 instruction, "
                                    "정본 초안 등록은 canonical_document_register의 입력을 넣습니다."
                                ),
                            },
                            "estimated_cost_usd": {
                                "type": "number", "minimum": 0,
                                "description": "이 단계의 예상 비용(USD).",
                            },
                            "rollback": {
                                "type": "string",
                                "description": "되돌리는 방법. 읽기·조사면 비워 두십시오.",
                            },
                            "risk": {
                                "type": "string",
                                "enum": ["low", "medium", "high"],
                                "description": "기본 low. 배포·DB 변경은 medium 이상.",
                            },
                        },
                        "required": ["title"],
                    },
                },
                "context": {
                    "type": "string",
                    "description": "제안 전체의 배경 한 줄",
                },
            },
            "required": ["steps"],
        },
    },
    "todo_write": {
        "name": "todo_write",
        "description": (
            "현재 채팅 세션 하단 TODO를 명시적으로 관리합니다. "
            "작업을 시작/완료/실패/건너뜀 처리하거나, 진행 중 새 하위 작업이 생기면 생성합니다. "
            "session_id를 생략하면 현재 채팅 세션에 자동 연결됩니다."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "수행할 작업.",
                    "enum": ["list", "create", "start", "complete", "fail", "skip", "update"],
                },
                "todo_id": {
                    "type": "string",
                    "description": "대상 TODO UUID. 알 수 없으면 title 또는 current=true 사용.",
                },
                "title": {
                    "type": "string",
                    "description": "생성할 제목 또는 기존 TODO 검색/수정 제목.",
                },
                "titles": {
                    "type": "array",
                    "description": "create 전용: 여러 TODO 제목.",
                    "items": {"type": "string"},
                },
                "status": {
                    "type": "string",
                    "description": "update 또는 create 상태. completed는 reason에 완료 근거가 필요합니다.",
                    "enum": ["pending", "in_progress", "completed", "failed", "skipped"],
                },
                "current": {
                    "type": "boolean",
                    "description": "todo_id/title이 없을 때 현재 in_progress 항목을 대상으로 삼습니다.",
                    "default": False,
                },
                "reason": {
                    "type": "string",
                    "description": "완료 시 커밋 SHA·runner id·DB 조회·명령 결과 등 근거를 공백 제외 10자 이상 입력. 실패/건너뜀 사유는 길이 제한 없음.",
                },
                "session_id": {
                    "type": "string",
                    "description": "대상 채팅 세션 UUID. 보통 생략합니다.",
                },
            },
            "required": ["action"],
        },
        "input_examples": [
            {"action": "start", "todo_id": "00000000-0000-0000-0000-000000000000"},
            {"action": "complete", "current": True, "reason": "커밋 abc1234 및 테스트 통과"},
            {"action": "create", "titles": ["배포 상태 확인", "헬스체크 보고"]},
        ],
    },
}


# ─── 그룹 → 도구 매핑 ─────────────────────────────────────────────────────────

_GROUPS: Dict[str, List[str]] = {
    "system": ["health_check", "dashboard_query", "task_history", "server_status"],
    "action": ["goal_register", "directive_create", "create_design_modification_request", "todo_write", "handover_write", "handover_search", "handover_export", "canonical_document_register", "canonical_document_lookup", "canonical_document_review", "canonical_document_approve", "mockup_review_submit", "braming_lookup", "braming_manage", "skill_find", "skill_load", "skill_execute", "read_github_file", "query_database", "query_project_database", "read_remote_file", "list_remote_dir", "cost_report", "export_data", "schedule_task", "read_uploaded_file", "google_sheets_register", "google_sheets_read", "google_sheets_update", "google_sheets_append", "google_sheets_write_records", "google_sheets_clear", "google_sheets_create", "device_command", "generate_image", "edit_image", "generate_video", "video_status", "video_download", "local_model_queue_status", "local_model_install_test", "generate_music", "generate_three_d_asset", "media_job_status", "work_item_change_set_execute", "work_item_change_set_decide", "work_item_change_set_create", "work_item_create", "work_item_bind_job",
               "work_item_evidence_add", "work_item_submit_review"],
    "search": ["search_crawl_match", "search_searxng", "web_search"],
    "workflow": ["inspect_service", "get_all_service_status", "generate_directive"],
    # AADS-159: 브라우저 도구 그룹 (소스 분석 도구도 함께 제공 — Tier 6 원칙)
    "browser": ["read_remote_file", "list_remote_dir", "smart_browser", "automation_draft", "browser_connect", "browser_navigate", "browser_snapshot", "browser_screenshot", "capture_screenshot", "browser_click", "browser_fill", "browser_press_key", "browser_select_option", "browser_check", "browser_upload_file", "browser_download", "browser_tab_list", "browser_clear_site_session", "browser_dismiss_site_popups"],
    # AADS-188C Phase 2: 메타 도구 그룹 (Orchestrator)
    "meta": ["check_directive_status", "check_task_status", "read_task_logs", "terminate_task", "delegate_to_agent", "delegate_to_research", "spawn_subagent", "spawn_parallel_subagents"],
    # 운영/관측 도구 그룹
    "ops": ["tool_metrics", "llm_response_metrics", "deploy_safe", "db_safe_write", "notify_channel", "tool_layer_audit"],
    # AADS-186E-1: 크롤링 도구 그룹
    "crawl": ["jina_read", "crawl4ai_fetch", "deep_crawl"],
    # AADS-186E-2: 메모리 도구 그룹 (+ Memory Upgrade F5/F12)
    "memory": ["save_note", "recall_notes", "delete_note", "learn_pattern", "observe", "query_timeline", "recall_tool_result", "query_decision_graph"],
    # AADS-186E-3 / AADS-188B: 딥리서치 + 코드탐색 + 시맨틱 검색 도구 그룹
    "research": ["deep_research", "code_explorer", "analyze_changes", "search_all_projects", "semantic_code_search", "aag_findings", "aag_brief"],
    # CEO 아젠다 관리 도구 그룹
    "agenda": ["add_agenda", "list_agendas", "get_agenda", "update_agenda", "decide_agenda", "search_agendas"],
    # run_debate is intentionally excluded from broad tool exposure. Debate is
    # started only through an explicit discussion request path.
    "all": [name for name in _TOOLS.keys() if name != "run_debate"],
}

_GROUPS["action"].extend(["managed_cards_list", "managed_card_decide"])

# Phase A: 인텐트별 도구 필터링 — 코어 도구 + 인텐트별 그룹 조합
_CORE_TOOLS = [
    "goal_register",
    "todo_write",
    "handover_write", "handover_search",
    "read_remote_file", "query_database", "query_project_database",
    "list_remote_dir", "run_remote_command", "capture_screenshot",
    "pipeline_runner_submit", "pipeline_runner_status", "pipeline_runner_approve",
    "pipeline_review_adjudicate",
    "check_task_status", "read_task_logs",
]

_INTENT_TOOL_MAP: Dict[str, List[str]] = {
    "search": ["search", "crawl"], "news_search": ["search", "crawl"],
    "blog_search": ["search", "crawl"], "shop_search": ["search", "crawl"],
    "local_search": ["search", "crawl"], "book_search": ["search", "crawl"],
    "image_search": ["search", "crawl"], "encyclopedia_search": ["search", "crawl"],
    "knowledge_search": ["search", "crawl"],
    "code_task": ["action", "research", "meta"], "code_modify": ["action", "research", "meta"],
    "design": ["action", "browser", "meta"], "design_fix": ["action", "browser", "meta"],
    "code_exec": ["action", "research"], "code_explorer": ["action", "research"],
    "analyze_changes": ["action", "research"], "architect": ["action", "research", "meta"],
    "cto_code_analysis": ["action", "research"], "cto_tech_debt": ["action", "research"],
    "directive": ["system", "meta", "workflow", "action"],
    "directive_gen": ["system", "meta", "workflow", "action"],
    "execute": ["system", "meta", "workflow", "action"],
    "pipeline_runner": ["system", "meta", "action"],
    "task_query": ["system", "meta"], "status_check": ["system", "meta", "workflow"],
    "all_service_status": ["system", "workflow"], "health_check": ["system", "workflow"],
    "service_inspection": ["system", "workflow", "action"],
    "cto_directive": ["system", "meta", "workflow", "action"],
    "cto_verify": ["system", "meta", "workflow", "action"],
    "cto_impact": ["system", "meta", "workflow", "action"],
    "system_status": ["system", "action"], "dashboard": ["system", "action"],
    "task_history": ["system", "meta"], "memory_recall": ["memory"],
    "cost_report": ["system", "action"], "file_read": ["action"],
    "server_file": ["action"], "url_read": ["action", "crawl"],
    "url_analyze": ["action", "crawl"], "deep_crawl": ["crawl"],
    "browser": ["browser"], "pc_control": ["browser"],
    "pc_screenshot": ["browser"], "pc_file": ["browser", "action"],
    "pc_kakao": ["browser"],
    "agenda_manage": ["agenda"], "agenda_decide": ["agenda"],
    "agenda_auto_detect": ["agenda"],
    "qa": ["system", "action", "meta"], "execution_verify": ["system", "action", "meta"],
    "workspace_switch": ["system", "meta"], "auto_reaction": ["system", "action", "meta"],
    "diagnosis": ["system", "action", "meta", "workflow"],
    "complex_analysis": ["system", "action", "meta", "research"],
    "search_all_projects": ["action", "research"],
}


class ToolRegistry:
    """Anthropic Tool Use API 포맷으로 도구 목록 반환."""

    def get_tools(self, group: str) -> List[Dict[str, Any]]:
        """
        group에 해당하는 도구 목록을 Anthropic Tool Use 포맷으로 반환.
        input_examples는 Anthropic API 비지원 필드이므로 제외.

        Args:
            group: 'system' | 'action' | 'search' | 'workflow' | 'all' | ''

        Returns:
            Anthropic messages.create(tools=...) 파라미터용 리스트
        """
        if not group:
            return []
        tool_names = _GROUPS.get(group, [])
        result = []
        for name in tool_names:
            if name not in _TOOLS:
                continue
            # Anthropic 내장 도구 (code_execution 등)는 tools 배열에 넣으면 400 에러
            # type이 "tool"이 아닌 특수 타입은 제외
            _tool_type = _TOOLS[name].get("type", "")
            if _tool_type and _tool_type not in ("", "tool"):
                continue
            # input_examples, defer_loading, allowed_callers는 API 전송 시 제외
            _EXCLUDE_KEYS = {"input_examples", "defer_loading", "allowed_callers"}
            tool = {k: v for k, v in _TOOLS[name].items() if k not in _EXCLUDE_KEYS}
            result.append(tool)
        return result

    def get_tools_for_intent(self, intent: str) -> List[Dict[str, Any]]:
        """인텐트별 필요한 도구만 반환. 미등록 인텐트는 eager_tools 폴백."""
        groups = _INTENT_TOOL_MAP.get(intent)
        if not groups:
            return self.get_eager_tools()
        seen: set = set()
        result: list = []
        _EXCLUDE = {"input_examples", "defer_loading", "allowed_callers"}
        for name in _CORE_TOOLS:
            if name in _TOOLS and name not in seen:
                _t = _TOOLS[name].get("type", "")
                if _t and _t not in ("", "tool"):
                    continue
                seen.add(name)
                result.append({k: v for k, v in _TOOLS[name].items() if k not in _EXCLUDE})
        for group in groups:
            for name in _GROUPS.get(group, []):
                if name in _TOOLS and name not in seen:
                    _t = _TOOLS[name].get("type", "")
                    if _t and _t not in ("", "tool"):
                        continue
                    seen.add(name)
                    result.append({k: v for k, v in _TOOLS[name].items() if k not in _EXCLUDE})
        return result

    def get_tool(self, name: str) -> Dict[str, Any]:
        return _TOOLS.get(name, {})

    def get_all_tools(self) -> Dict[str, Dict[str, Any]]:
        """Return the raw registry mapping for tool-layer audits."""
        return dict(_TOOLS)

    def get_tool_examples(self, name: str) -> List[Dict[str, Any]]:
        """도구의 input_examples 반환 (테스트/문서화용)."""
        return _TOOLS.get(name, {}).get("input_examples", [])

    def list_all(self) -> List[str]:
        return list(_TOOLS.keys())

    def list_groups(self) -> Dict[str, List[str]]:
        return dict(_GROUPS)

    # ─── AADS-186D: Tool Search Tool 지원 ──────────────────────────────────

    def get_eager_tools(self) -> List[Dict[str, Any]]:
        """상시 로드 도구 반환 (defer_loading=false). Anthropic API 매 요청 포함."""
        _EXCLUDE = {"input_examples", "defer_loading", "allowed_callers"}
        return [
            {k: v for k, v in _TOOLS[name].items() if k not in _EXCLUDE}
            for name in _TOOLS
            if not _DEFER_LOADING.get(name, True)
            and not (_TOOLS[name].get("type", "") and _TOOLS[name].get("type", "") not in ("", "tool"))
        ]

    def get_deferred_tools(self) -> List[Dict[str, Any]]:
        """온디맨드 도구 반환 (defer_loading=true). Tool Search Tool 검색 결과용."""
        _EXCLUDE = {"input_examples", "defer_loading", "allowed_callers"}
        return [
            {k: v for k, v in _TOOLS[name].items() if k not in _EXCLUDE}
            for name in _TOOLS
            if _DEFER_LOADING.get(name, True)
        ]

    def get_tool_category_guide(self) -> str:
        """시스템 프롬프트 주입용 도구 카테고리 안내 텍스트 반환."""
        return TOOL_CATEGORY_GUIDE

    def is_deferred(self, name: str) -> bool:
        """도구가 온디맨드(defer_loading=true) 여부 반환."""
        return _DEFER_LOADING.get(name, True)
