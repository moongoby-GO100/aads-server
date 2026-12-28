# AADS — 자율 AI 개발 시스템 (서버 68)

## 릴리스 규칙의 원본은 AGENTS.md 다 (R-RELEASE)

빌드·배포·블루그린에 관한 규칙은 **`/root/aads/AGENTS.md` 가 유일한 원본**이고,
저장소별 세부는 각 저장소의 `AGENTS.md` 에 있다. 이 문서는 그것을 요약하거나
대체하지 않는다 — 배포 전에 직접 읽어라.

| 파일 | 범위 |
|---|---|
| `/root/aads/AGENTS.md` | 전역 블루/그린 릴리스 계약 11개 조항 |
| `aads-server/AGENTS.md` | API 릴리스 |
| `aads-dashboard/AGENTS.md` | 대시보드 릴리스 + 실제 실패 사례 |

**왜 이렇게 두는가.** 2026-09-13, 이 문서에는 대시보드 배포가
`docker compose build && up -d` 로 적혀 있었고 그대로 따랐다가 헛빌드를 했다.
정작 맞는 규칙("one image build per release SHA", "clean committed release
worktree")은 AGENTS.md 에만 있었다. 규칙을 두 벌로 유지하면 한쪽이 반드시
낡고, 낡은 쪽을 읽는 쪽이 사고를 낸다.

## 기술 스택
FastAPI 0.115, PostgreSQL 15, LangGraph 1.0.10, Docker Compose, Python 3.11, Next.js 16

## CEO 절대 규칙
- CEO-DIRECTIVES: https://raw.githubusercontent.com/moongoby-GO100/aads-docs/main/CEO-DIRECTIVES.md
- 핵심: Supavisor 금지, langgraph-supervisor 금지, LLM 15회/task, 비용 효율 최우선
- 핸드오버는 DB(`handover_write` 또는 `POST /api/v1/handovers`)에만 기록한다. `HANDOVER.md` 파일 수정 금지 — 러너 커밋에서 자동 제외된다 (R-001, 2026-10-08 개정)
  - 개정 이유: 2026-10-08 origin/main 커밋 10건 중 6건이 HANDOVER.md 를 수정해 병행 러너가 stale_base 를 반복했다(runner-da20bef8, runner-8abceeea). runner-1869c109 는 HANDOVER.md 에 코드 250줄을 붙여넣어 반려됐다.
  - 조항 원문은 `AGENTS.md` 의 "핸드오버 기록" 이다(R-RELEASE: 규칙 두 벌 금지). 여기에 다시 적지 않는다.
- GitHub 브라우저 경로로 보고 (R-008)

## API 키 보안 절대 규칙 (R-KEY)
- **절대 API 키를 소스코드/docker-compose/yaml에 하드코딩하지 않는다**
- 모든 시크릿은 `.env` 파일에만 저장하고, docker-compose에서는 `${VAR:-}` 참조
- 예외: 허용 목록에 있는 서버 비밀값은 관리자 화면에서 생성해 암호화 저장소(`server_runtime_secrets`)에 둘 수 있다. 하드코딩 금지와 AI 세션의 시크릿 경로 쓰기 차단은 그대로다.
- `.env`는 `.gitignore`에 포함되어 있으므로 git에 커밋되지 않음
- 커밋/푸시 전 pre-commit hook이 API 키 패턴을 자동 감지하여 차단
- 위반 시: Google 등 제공사가 키를 leaked 처리하여 영구 비활성화됨

## 인증 토큰 절대 규칙 (R-AUTH)
- **AADS는 Anthropic OAuth만** — `ANTHROPIC_AUTH_TOKEN` (sk-ant-oat01-…), `ANTHROPIC_AUTH_TOKEN_2` (2계정)
- docker-compose는 이 이름들을 **`.env` 경유로만** 주입(sk-ant-api03 API 키 금지)
- **2순위 폴백**: `ANTHROPIC_AUTH_TOKEN` → `ANTHROPIC_AUTH_TOKEN_2` → Gemini LiteLLM
- **원격 `claude` CLI**(pipeline_c 등): 셸에서 `ANTHROPIC_AUTH_TOKEN` 우선 export 후, 레거시 바이너리 호환용으로 동일 값을 `ANTHROPIC_API_KEY`에 **복사만** (값은 OAuth)
- 앱 Python 코드에서 `os.getenv("ANTHROPIC_API_KEY")` **신규 사용 금지** — `anthropic_client`·`ANTHROPIC_AUTH_TOKEN` 사용
- **Gemini/DeepSeek**: LiteLLM 프록시 경유 (`LITELLM_BASE_URL`)
- **중앙**: `app/core/anthropic_client.py` `call_llm_with_fallback()`

## FLOW 프레임워크
Find→Layout→Operate→Wrap up. 상세: .claude/rules/flow-rules.md

## 공유 교훈
docs/shared-lessons/INDEX.md 참조. 작업 전 관련 교훈 확인 필수.

## AADS 전용 지식
docs/knowledge/AADS-KNOWLEDGE.md — 아키텍처, 파이프라인, 교차검증, 함정

## 메모리 자동 주입 시스템 (AADS-186E, 2026-03-09)
- **모듈**: `app/core/memory_recall.py` — 5섹션 메모리 빌더 (session_notes/preferences/tool_strategy/directives/discoveries)
- **프로젝트별 필터**: ai_observations.project 컬럼으로 AADS/KIS/GO100/SF/NTV2/NAS 분리 주입
- **자동 축적**: 20턴마다 session_notes 저장 + CEO 패턴 관찰, 에이전트 완료 시 discovery 기록
- **시드 데이터**: 37건 (공통 12 + 프로젝트별 25) — `scripts/init_memory_schema.sql`
- **DB 테이블**: session_notes, ai_observations (project 컬럼), ai_meta_memory

## AADS-190: 원격 쓰기/실행 + 서브에이전트 (2026-03-10)
- **Phase 0**: 에러 리포팅(`/chat/errors/report`), StreamManager(멀티세션), CEO Chat 메모리 주입, 임베딩 검증
- **Phase 1**: 9개 원격 도구 — write_remote_file, patch_remote_file, run_remote_command, git 5종
  - 보안: blocked regex → whitelist → pipe 제한, 민감 경로 차단, force push 차단
- **Phase 2**: 서브에이전트(`spawn_subagent`, `spawn_parallel_subagents`), 턴 100/예산 $50, 압축 환경변수화
  - 서브에이전트: 독립 LLM 호출, 읽기 도구 7종, asyncio.gather 병렬 실행
- **리포트**: `reports/20260310_AADS190_phase0_phase1_phase2_report.md`

## 커밋 절대 규칙 (R-COMMIT)
- **`--no-verify` 절대 금지** — pre-commit hook은 API 키 유출·코드 품질을 보호한다. 우회하면 보안 사고.
- **hook 차단 시 원인을 수정**한 후 재커밋. 우회 방법을 찾지 마라.
- **인증 핵심 파일** (`auth_provider.py`, `model_selector.py`, `claude_relay_server.py`, `docker-compose.yml`) 수정 시: `ALLOW_AUTH_COMMIT=1 git commit -m "..."`
- **테스트 실패 시 테스트를 삭제하지 말고 수정**. 코드 변경으로 기존 테스트가 깨지면, 코드 + 테스트를 같이 수정하여 커밋.
- **커밋 전 반드시 확인**: `git log -1`로 커밋 성공 확인. "완료" 보고는 커밋+푸시 후에만.

## push 가 "서명 없음" 으로 막힐 때 (R-PUSH)

**`ALLOW_FORCE_PUSH=1` 을 먼저 떠올리지 마라.** 거의 항상 rebase 때문이다.

2026-09-17 실측. pre-push 가 세 커밋을 "pre-commit 서명이 없다"고 막았는데,
셋 다 `--no-verify` 로 만든 것이 아니었다. reflog 에 답이 있었다.

```
HEAD@{03:35:04}: pull --rebase --autostash origin main (pick): …
```

같은 제목·같은 초로 SHA 가 둘씩 생겼다 — `1d871e4a→5b8764c1`,
`71432ec0→f1f2987e`, `3edf27c3→76679cb7`. 앞쪽(서명 있음)은 rebase 로
사라지고 뒤쪽(서명 없음)만 남았다. **rebase 가 만든 커밋은 pre-commit 을
거치지 않으므로 새 서명도 생기지 않는다.**

방아쇠는 **push 경합**이다. 다른 세션이 먼저 push 하면 non-fast-forward 가
나고, 에이전트가 반사적으로 `git pull --rebase` 를 친다. 그 순간 아직
push 안 된 **남의 커밋까지** 재작성되어 서명이 날아간다.

막혔을 때 순서.

1. **`git reflog | head -20`** — `pull --rebase` 가 보이면 이 경우다.
2. **`ls -l .git/hooks/post-rewrite`** — 이 훅이 서명을 새 SHA 로 옮긴다.
   없으면 `cp scripts/hooks/post-rewrite .git/hooks/ && chmod +x .git/hooks/post-rewrite`.
3. 그래도 없으면 **정말 `--no-verify`** 다. `git commit --amend --no-edit`.

`ALLOW_FORCE_PUSH=1` 은 CEO 승인 사항이다. **게이트가 거짓 양성을 내면
무력화된다** — 우회가 습관이 되면 진짜 위반도 같이 통과한다. 훅 자신이
2026-09-14 에 같은 경고를 남겼고, 그 오진이 실제로 우회를 불렀다.

서명은 `.git/hook_verified/<sha>` 다. 워크트리에서 커밋하면
`.git/worktrees/<name>/hook_verified/<sha>` 에 쓰이므로 pre-push 는 양쪽을
본다(2026-09-17 보강). 오류 사전: `git.rebase_strips_precommit_signature`.

## Docker 절대 규칙 (R-DOCKER)
- **`docker compose up -d` 전체 실행 절대 금지** — postgres/litellm/aads-server가 동시 재생성되어 채팅 시스템 전체가 중단됨.
- **단일 서비스만 재시작**: `docker compose up -d --no-deps <서비스명>` 또는 `docker compose restart <서비스명>`
- **대시보드 빌드/배포**: `cd /root/aads/aads-dashboard && bash deploy.sh` (blue-green 무중단)
  - 세부 규칙과 실패 사례는 `aads-dashboard/AGENTS.md` — 배포 전에 읽어라. 여기에 다시 적지 않는다(R-RELEASE).
  - aads-server compose 파일 사용 금지.
- **aads-server 재시작 필요 시 (무중단 배포 필수)**:
  - Python 코드만 변경: `docker exec aads-server bash /app/scripts/reload-api.sh` (0ms 다운타임)
  - 이미지 리빌드 필요: `bash /root/aads/aads-server/deploy.sh bluegreen` (0초 무중단)
  - **`supervisorctl restart aads-api` 직접 실행 절대 금지** — 활성 SSE 스트림이 전부 끊김
- **docker-compose.yml 환경변수 수정 후**: 즉시 `docker compose up -d`하지 말고 CEO 승인 후 점검 창구에서 실행.

## 백그라운드 작업 규칙 (R-BG)

내가 띄운 것은 내가 회수한다. 2026-09-14 세 건이 한꺼번에 드러났다.

- `python3 -` 한 개가 **10시간 12분** 동안 CPU 99% 를 태우고 출력은 0바이트였다.
  원인은 내가 쓴 정규식의 파국적 백트래킹 —
  `(?:# .*\n|_CODEX.*\n|\n)*` 중첩 반복을 `re.S|re.M` 으로 대용량 파일에 적용했다.
- `python3 -m http.server` 2개가 하루 넘게, 정리 스크립트 2개가 2.5일째 떠 있었다.
- 에이전트들이 닫지 않은 `tail`/`grep` 이 40개, 최장 **123일**.

규칙 넷.

1. **시간 상한을 건다.** 백그라운드로 띄우는 모든 작업에 `timeout` 을 붙인다.
   끝나야 할 시점을 모르면 그건 띄우면 안 되는 작업이다.
2. **진행을 확인한다.** 오래 걸리는 작업은 출력이 늘고 있는지 본다.
   10시간 동안 0바이트였다는 것은 첫 1분에도 알 수 있었다.
3. **정규식에 중첩 반복을 쓰지 않는다.** `(?:A|B|C)*` 뒤에 `.*?` 를 붙이고
   대용량 입력에 `re.S|re.M` 을 함께 쓰면 백트래킹이 폭발한다.
   파일을 줄 단위로 훑는 편이 느려 보여도 끝난다.
4. **세션 종료 전 회수한다.** 내가 만든 프로세스 목록을 확인하고 정리한다.
   그물로 `scripts/reap_stale_processes.sh` 가 매시 돌지만, 그물은 마지막 수단이다.


## 오류 사전 (R-ERRBOOK)

원인을 밝혔으면 사전에 넣는다. 넣지 않으면 다음 사람이 같은 추적을 처음부터
반복한다. 2026-09-14, 같은 실패를 세 세션이 "러너 계정 문제" 로 보고했다.
실제 원인은 호스트/컨테이너 경로 불일치였다.

사전은 DB 한 벌(`ohvis_wiki_error_book`)이고 모든 서버가 같은 것을 본다.
contabo116 은 컨테이너 경유, 원격 서버는 PGHOST 터널로 붙는다 — 도구는
`scripts/error_book.py` 하나다. **서버별 사본을 만들지 마라.**

    # 이 오류가 알려진 것인가 (조사 시작할 때 먼저)
    error_book.py match <오류파일|->

    # 원인을 밝혔을 때 — 자동 기록된 후보를 채운다
    error_book.py list --candidates
    error_book.py promote --key auto.xxxx \
        --cause "..." --prevention "..." \
        --fix-commit <sha> --fix-file <경로> --fix-note "무엇을 고쳤나"

    # 후보가 없는 새 항목
    error_book.py register --key <영역>.<증상> --symptom "..." \
        --cause "..." --prevention "..." --signature "<정규식>" \
        --fix-commit <sha> --fix-note "..."

세 가지를 지킨다.

1. **추측을 넣지 않는다.** 확인한 원인만 넣는다. 틀린 사전은 없느니만 못하다 —
   다음 사람이 잘못된 원인을 믿고 엉뚱한 데를 판다. 모르면 candidate 로 둔다.
2. **prevention 과 fix 를 구분한다.** prevention 은 "앞으로 이렇게 해라",
   fix 는 "이번에 무엇을 고쳤나(커밋)". fix 가 없으면 재발했을 때 고친 것이
   되돌아간 건지 다른 경로가 같은 버그를 밟은 건지 알 수 없다.
3. **코드가 막는 것과 문서 규칙을 구분해 적는다.** 이 서버에서 명령을 실행하는
   것은 거의 전부 에이전트다 — `docker compose build` 를 친 것도, 샤드를 늘린
   것도 사람이 아니라 세션이다. 그리고 에이전트는 **자기가 쓴 규칙도 어긴다.**
   2026-09-14 "릴리스 중 병행 빌드 금지" 를 AGENTS.md 에 써넣은 세션이 같은 날
   그 규칙을 어겨 배포 #414 를 죽였다.

   그러니 fix 에 "규칙으로만 기록" 이라고 적힌 항목은 **"또 일어난다"** 로
   읽어야 한다. 두 번 이상 어긴 규칙은 코드 차단으로 옮긴다 — 중복·병행 빌드는
   그렇게 deploy.sh 로 옮겼다(a679652).

러너·프론트 진단기·채팅 오류 보고는 실패 시 자동으로 조회하고, 모르는 오류는
`status=candidate` 로 남긴다. 조사해서 알아낸 것은 자동으로 들어오지 않으므로
사람이 promote 해야 한다.

> 이 절은 `/root/aads/AGENTS.md` 와 같은 내용이다. 한쪽만 고치지 마라.

## 코드 품질 규칙 (R-QUALITY)
- **자동 생성 코드(`check_tool_consistency --fix` 등) 실행 후 반드시 테스트** — 자동 생성이 들여쓰기, 클래스 소속을 잘못 만들 수 있음.
- **테스트 추가 시 반드시 실행 확인**: `bash scripts/run_unit_tests.sh tests/unit/test_tools_and_pipeline.py` — 전체 PASS 확인 후 커밋.
  - 런타임 이미지에 pytest가 없어 `docker exec aads-server python3 -m pytest`는 더 이상 동작하지 않는다. 이 스크립트가 운영 이미지 + 워킹트리 마운트로 실행한다.
  - 종료코드 0=통과 / 1=실패 / 2=실행 불가. 2는 게이트 미작동이므로 pre-commit이 커밋을 차단한다.
- **기존 테스트가 실패하면 방치하지 말고 즉시 수정** — 실패하는 테스트가 쌓이면 테스트 시스템 전체가 무력화됨.
- **pre-commit hook**: ①API 키 탐지 ②구문 검사 ③ruff 정적 분석 ④Docker import 검증 ⑤단위 테스트 ⑥중복 재적용 차단(`scripts/dup_guard.py`) — 모두 통과해야 커밋 가능.
  - ③은 **지금 실제로 돈다** — `ruff 0.16.7` 이 `/usr/local/bin/ruff` 에 설치돼 있다(2026-09-17 실측). 검사 범위는 스테이징된 파일의 `F821`(정의 안 된 이름)·`F811`(중복 정의) 두 규칙뿐이고, 나머지 8천여 건(대부분 `I001` import 정렬)은 게이트가 보지 않는다.
  - 2026-09-15 에는 ruff 가 없어 이 단계가 한 번도 돌지 않았고, 그 사이 F811 이 잡히지 않아 같은 패치가 세 번 커밋됐다. **이 문서가 "돈다"고 적고 있는 동안 실제로는 건너뛰고 있었던 것**이 사고의 원인이었으므로, 설치 상태가 바뀌면 이 줄을 반드시 같이 고쳐라. 확인은 `command -v ruff` 한 줄이다.
  - 건너뛰는 경우(ruff 미설치)에는 hook 이 노란 경고를 남긴다 — 조용히 통과하지 않는다.
- **commit-msg: 같은 제목의 커밋이 최근 3일 안에 있으면 차단**. 중단된 턴이 재개되며 이미 커밋한 패치를 다시 얹는 사고가 2026-09-15 하루에 세 번 있었고(a9603307 이 되돌림), 같은 제목이 유일한 사전 신호였다.
  - 이어지는 별개 작업이면 제목을 구분하거나 `ALLOW_DUP_COMMIT=1 git commit -m "..."`. 중복 검사 자체를 넘기는 것도 같은 변수다.
  - hook 은 `scripts/hooks/` 가 정본이고 `.git/hooks/` 는 설치본이다. **저장소본만 고치면 게이트는 옛 코드로 돈다** — 고친 뒤 `cp scripts/hooks/{pre-commit,commit-msg,pre-push,post-rewrite} .git/hooks/`. 동기화 여부는 `tests/unit/test_dup_guard.py` 가 검사한다.

## 현재 상태
- Phase: Phase 2 운영
- 최근: AADS-190(원격 쓰기+서브에이전트), AADS-186E(메모리 자동 주입), AADS-188C(도구 우선순위)
- 긴급: 없음

## 빌드/배포
docker compose -f docker-compose.prod.yml up -d --build aads-server
curl -s https://aads.newtalk.kr/api/v1/ops/health-check | python3 -m json.tool
