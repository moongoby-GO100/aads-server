# 스마트브라우저 공통 업무 실행 엔진 계약명세 개정안 — smart-browser-work-engine-contract

- document_key: smart-browser-work-engine-contract
- kind: spec / version: 1.0.5 / 상태: draft, 사람 승인 없음
- 개정 대상 revision_id: b39df5a2-27ad-49b5-9026-7828fd11bd8b / version: 1.0.4
- 작성 기준: 사용자 제공 smart-browser-work-engine-contract version 1.0.4, revision_id=b39df5a2-27ad-49b5-9026-7828fd11bd8b 전문 하나를 기준으로 절별 개정한다. 과거 계약명세 rev3/rev4라는 별칭은 기준 식별자로 사용하지 않는다. collection 설계 판본은 smart-browser-collection-recipe-design rev4로 구분한다. 기존 판본·경로·key는 유지한다.
- 저장소 상대경로: docs/specs/smart-browser-work-engine/스마트브라우저_공통_업무_실행_엔진_계약명세_개정안-smart-browser-work-engine-contract-20261201.md
- change_summary: 기준 판본과 증거 시점을 통일하고 hash_profile 보존·대사 순서, 고정 해시 벡터, 44개 요구 인수 및 활성화 롤백 조건을 보완한다.
- goal_id: 1a463229-5bbe-4c7e-b020-71b157acc241
- 이력의 기준 저장소 SHA: b838824386f43010dae0b384de1edafae69225aa. 이 SHA에 대한 기존 실측 기록은 이번 실행 결과가 아니다.
- 등록 상태: 정본 미등록(미완료), 열람 링크 미제공. 서버가 source_task_id=job_id로 새 판본을 등록한다. 대상 판본의 승인·archive 또는 정본 테이블 직접 쓰기를 하지 않는다.
- 지적 해소 상태: 요청 해시 정의는 문서에서 보완했다. 승인 head 3종의 실제 ID/content_hash 대조 및 대상 서버 원문 대조는 미완료다. 새 판본 작성 자체를 모든 지적 해소로 처리하지 않는다.
- 증거 시점: 아래 §8 및 기존 수용 기준의 실행·통과 기록은 승계한 이전 실행 이력이다. 이번 실행의 검증 결과는 이번 RESULT에만 기록한다.

## 목표

일반 업무와 수집 업무가 재사용할 Request/Ticket/Error/Checkpoint/Observation/ActionPlan 계약, 소유권, 호환성, 멱등 보존 경계를 정한다. PM-C1~C3, FR-01~18, AC-01~20을 보존하며 문서 계약 인수와 구현 인수를 분리해 판정 가능하게 한다. 이번 판본은 제한된 내부 검증용 계약이다. 유료 LLM·외부 API·실계정 dispatch 없이 고정 fixture와 schema 검증만 허용한다. 미확정 wire를 이유로 요구사항을 삭제하거나 구현 완료를 선언하지 않는다.

## 0. 현재 유효 계약 판정 (본문이 서로 어긋나면 이 표가 우선한다)

| 항목 | 현재 유효 | 대체된 이력 |
|---|---|---|
| 기준 정책 | rev2 정책: §9, 이번 판본은 내부 검증용 | rev1 미확정 서술: §10.2 |
| 원문 미러·contract-v1.json | 정책 기준은 rev2(§1.1); 저장소 실측은 rev1이며 결속 미충족(§8) | rev1 고정 바이트: §10.1 |
| 보존기간 이후 재전송 | §5: 무기한 최소 digest tombstone, 확정 결과 소실 시 410 idempotency_result_expired | rev1 TTL·오류 enum 미확정 |
| records 상한 | 목표 계약: 기본500/최대2000。이전 실행 H1 기록: 기본100/최대1000(§4) | 목표값을 기존 구현값으로 읽지 않음 |
| validator 실행 결과 | H1의 rev1 검증기 264검사 exit 0 기록; rev2 검증기 미존재·미실행(§8) | rev1 성공은 rev2 인수 증거 아님 |
| 정본 등록 상태 | 새 판본 서버 등록 전, 현재 승인 head 미확인 | 과거 draft/미등록 기록은 현재 승인 여부의 근거 아님 |

## 1. 원문과 기존 구현 조사

### 1.1 현재 기준 원문 (rev2, 제공 본문의 DB 조회 기록 2026-11-06)

| 원문 | 문서 key | 기준 revision ID | 기준 SHA256 | 현재 승인 head revision ID | 현재 승인 content_hash | 기준과 일치 |
|---|---|---|---|---|---|---|
| plan rev2 | smart-browser-work-engine-plan | 9fb95a2b-91d0-41aa-baba-fa1e1c4e1a3c | 7ddf4e84f7af024b0f110bf14f364f178f8692738d3082dafa9248e132ddbc30 | 미조회 | 미조회 | 판정 불가 |
| prd rev2 | smart-browser-work-engine-prd | 3487a522-51d5-40fe-abf3-420cdce5c4f4 | 2ad915051e20180f97d069a9303d053b468b66842e4c37def866c9a383bc81c6 | 미조회 | 미조회 | 판정 불가 |
| design rev2 | smart-browser-work-engine-design | 2b7ffa5f-c050-4f11-b5b5-705dd52466b2 | 34629dfa3bd0cfa6f25913b03b67191d2c9e4c1521ff66613c5e002431d62c75 | 미조회 | 미조회 | 판정 불가 |

기준 ID/hash는 제공 본문의 project_document_revisions.content_hash 조회 기록이며 이번 실행의 DB 실측이 아니다. 현재 세션에는 AADS canonical lookup/query_database 도구가 없으며 Google Drive/Pages는 이 DB의 대체 조회원이 아니다. 승인 head 값은 추정하지 않는다. B3/V1이 기존 lookup_documents 경로로 각 project_document_heads.approved_revision_id 및 해당 revision.content_hash를 읽어 표를 채우고 원문 UTF-8 SHA256과 비교해야 한다. 승인 head와 다르면 승인 원문과 rev2의 차이표 및 기준 선택 사유를 같은 key의 후속 초안에 기록하고 사람 검토를 받는다. 그때까지 정책 설계 기준은 제공 rev2로 고정하되 승인본 결속·문서 인수는 미충족이며 외부 공개/실계정 dispatch를 차단한다.

### 1.1.1 승인 원문 결속 증거와 차단 해제

위 표의 기준 revision/hash는 과거 기록이며 승인 head의 증거로 대입할 수 없다. 이번 세션은 승인 정본 조회 결과가 없으므로 plan·prd·design 모두 `blocked_unverified`다. 실제 승인 ID/content_hash를 임의 UUID·저장소 SHA·기준 ID로 채우거나 빈 값끼리 비교해 일치로 계산하지 않는다. 이 지적은 미해결이다.

B3는 기존 권한이 있는 조회 경로로 같은 tenant·project=AADS의 3개 document_key 각각에 대해 다음 증거를 확보하고, V1은 이를 교차 확인한다. 이는 역할별 인수 조건이며 실제 작업 배정이나 실행 완료를 뜻하지 않는다.

| 필수 증거 | 대조 방법 | 차단 조건 |
|---|---|---|
| 조회 시각·tenant/project/key·approved_revision_id | 승인 포인터가 가리키는 revision을 조회; latest/draft를 승인본으로 사용하지 않음 | 누락·권한 실패·승인 포인터 없음이면 차단 |
| 승인 revision의 content_hash 및 원문 전문 | 원문 UTF-8 바이트 SHA-256과 content_hash 대조 | 불일치·미확보이면 차단 |
| 기준 revision/hash와 승인 revision/hash의 차이표 | 3종 각각 절별 차이·계약 영향·선택 사유를 작성 | ID/hash가 다르면 자동 일치 처리 금지; 사람 검토 전 차단 |
| 증거 확인 직후 승인 포인터 재조회 | 첫 조회와 같은 ID/hash인지 확인 | 도중 head 변경이면 3종 결속 다시 확인 |

차단 해제는 세 문서의 실제 승인 ID·64자리 content_hash·본문 바이트 대조 3/3, 차이표와 기준 선택의 검토 증거가 모두 있을 때만 가능하다. 같은 key의 후속 초안에 증거를 기록하며 이번 파일의 미조회 표를 소급해 실측으로 해석하지 않는다. 확보 전에는 문서 계약 인수·외부 공개·실계정 dispatch가 차단된다. 새 판본의 서버 등록은 승인이나 차단 해제와 별개다.

### 1.2 기존 구현 접점 및 이번 변경 분류 (STEP 0)

| 분류 | 기존 접점/산출물 | 결정 |
|---|---|---|
| 유지 | canonical_documents.create_revision/get_document_content, POST documents 및 GET content | 기존 project_document_heads/revisions 트랜잭션·권한 유지. API 신규 작성 없음 |
| 유지 | canonical_document_tools.register_document/lookup_documents/review_document | source_task_id/change_summary 검증과 view/report_line 반환 경로 재사용. 이번 작업 DB 쓰기 없음 |
| 유지 | preflight_checker.run_preflight | 파일 큐 검사이며 live pipeline_jobs·동일 파일 ledger 검사를 대체하지 않음 |
| 유지 | workspace_change_tracker 및 chat_workspace_change_ledger | 변경·쓰기 없음, live 상태 미조회 |
| 유지 | WorkRecipe schema/player/executor, browser gateway/policy, PC queue, collection API/store, 기존 scheduler | 앱 구현·스케줄러·테이블 변경 없음 |
| 유지 | collection_datasets.tenant_scope/datasets/history/runs/records | 기존 GET 3개, tenant 격리 및 collection_datasets/history 조회 유지. main·yeoljeong_main의 기존 /api/v1 mount 유지 |
| 유지 | contract-v1.json, traceability.json, validate_contract.py 및 fixtures | 바이트 변경 없음. rev2 정책과의 불일치를 §8에서 드러냄 |
| 수정 | 본 계약명세 | 위 저장소 상대경로의 기존 파일을 기준 revision 1.0.4 전문에서 절별 개정 |
| 신규 | 없음 | 대상 문서는 이미 존재하며 기존 날짜형 문서·등록 요청 JSON은 이력으로 유지 |
| 삭제 | 없음 | 호출처 영향 없음. 롤백은 새 문서 변경만 되돌리고 등록 판본을 승인하지 않음 |

이전 판본의 산출물 분류는 이력이다: rev1은 validate_contract.py/fixtures 신규 및 traceability 수정, rev2는 validator 입력 번들·판본 결속·PM 오류 검증·contract Error enum·traceability·원문 미러 수정 및 rev2 fixture 신규를 기록했다. 이 변경들이 현재 체크아웃에 존재한다고 간주하지 않는다. 변경 파일은 위 저장소 상대경로의 계약명세 1개다. RESULT는 최종 응답으로만 제출하며 별도 파일을 생성하지 않는다.

## 2. 계약 구조와 검증 범위

contract-v1.json은 JSON Schema draft 2020-12다. 루트는 Request이며 $defs에 Request/Ticket/Error/Checkpoint/Observation/ActionPlan 및 하위 객체를 둔다. DTO의 additionalProperties=false, required, recipe_ref/task_intent 배타 oneOf, ActionPlan의 action/plan 배타 oneOf를 validator로 검사한다. inputs/safe_values만 레시피 선언에 따른 동적 맵이므로 SafeValue 재귀를 허용한다. 임의 추가 DTO 필드를 허용하는 우회로 쓰면 안 된다.

Request의 contract_version은 정수 1이다. recipe_ref는 UUID id·semver version·64자리 소문자 SHA256 hash를 요구한다. 요청은 inputs/location 필수, recipe_ref 또는 task_intent 정확히 하나다. Idempotency-Key는 HTTP 헤더 또는 MCP/SDK 인자로 분리한다. smart-browser-collection-recipe-design rev4의 1~128자 규칙 재사용은 초안이며 일반 실행의 길이 정책은 B1/B3 확인 대상이다. 본문 tenant/project/principal/session_id·평문 secret 필드는 거부한다. user project selector는 인증된 별도 문맥에서 grant에 재검증한다. credential_refs는 vault: 참조만 받으며 실제 Vault 해석·권한을 schema가 보증하지 않는다.

location은 server+device_id=null 또는 pc+비어 있지 않은 device_id다. limits의 시험 기본 상한은 50 action/600초/LLM8회/100페이지/depth3/1000URL/10000행/20MiB이며 관리자 축소만 허용한다. READ 일시오류 재시도2회, selector 복구 후보2회, 쓰기·인증 불명 결과 재시도0회는 런타임 gate다. allow_partial 기본 false의 적용은 서비스 책임이며 JSON Schema default는 값을 삽입하지 않는다. payload의 request_hash는 §2.3의 전체 의미 필드 투영·기본값 확정·정규화 규칙으로 계산한다. inputs·version·location·limits만을 해시하는 축약 정의는 폐기한다. inputs는 선언 레시피 schema에 대해 추가 필드 거부·타입 검증 후 해시하고 selector/domain/credential/risk 덮어쓰기를 차단한다.

Ticket은 설계 §7 최소 예시 필드를 required로 삼고 PRD의 phase/current_step/reason_code/result_ref/evidence_refs/retry_after는 선택 확장한다. 실제 허용 status는 queued/running/waiting_auth/waiting_approval/waiting_device/paused/needs_reconciliation/succeeded/partial/failed/cancelled다. terminal resume 금지, 단조 event_seq, reconciliation 후에만 queued 재진입은 DB·서비스 시험 대상이다. schema의 enum 검사만으로 상태 전이를 입증하지 않는다.

Error는 성공 Ticket과 별도 envelope다. PRD 오류 목록과 설계 §6의 cursor_expired를 허용하며, rev2 정책은 idempotency_result_expired를 요구한다. 현재 저장소 enum에는 누락되어 문서 인수 미충족이다(§8). HTTP 상태·권한 우선순위·retry 결정은 서비스 책임이다. Checkpoint는 검증 단계·recipe hash·context fingerprint·비민감 값/artifact·후조건·증거·시각을 요구한다. raw secret, 인증 원문, 임의 scope 추가는 허용하지 않는다.

Observation은 설계 §8의 origin/url/document_revision/tab/frame/DOM·AX/screenshot/visible controls/page_state/timestamp/redaction manifest를 고정 필드로 표현한다. ActionPlan은 action 하나 또는 최대50개의 plan이며 안정 target_ref·evidence·postcondition·risk·confidence를 요구한다. action/risk 허용값은 아래 기준 SHA의 ALLOWED_ACTIONS/RISK_LEVELS를 재사용한다. URI format은 SSRF 검사가 아니다. 관측 target 일치·origin/IP 검사·revision 변경 시 재관측·승인 범위·foreground·fence는 별도 dispatch 전 검증이다.

미확정 wire 결정: DOM/AX 요약의 상세 구조, redaction manifest 항목 형식, phase vocabulary, recipe별 입력 schema, plan별 action payload 해석은 아직 완전한 외부 wire 정의가 없다. 이번 판본은 아래 고정 범위를 내부 검증 대상으로 정의한다. adapter 실행 결과는 not_run이다. B1/B3/B4가 실제 adapter와 상호 검증하고 새 계약 판본을 등록하기 전 외부 공개/실계정 dispatch를 차단한다. Observation·ActionPlan을 임의 raw selector/action payload로 자동 실행하지 않는다. model fallback도 동일 validator·permission gate를 거친다. 중앙 call_llm_with_fallback()·Auth Token 우선 정책을 유지한다.

### 2.1 enum 기준과 일치 검사

기준 SHA b838824386f43010dae0b384de1edafae69225aa의 app/services/work_recipe/schema.py ALLOWED_ACTIONS는 navigate, click, fill, select, press, upload, download, snapshot, api_call, dismiss_overlays, extract, paginate의 12종이다. RISK_LEVELS는 READ, WRITE_INTERNAL, WRITE_EXTERNAL, IRREVERSIBLE의 4종이다. 검수 데이터의 10종 관측과 이전 실행 H1 기준 SHA의 12종은 구분한다. 이번 판본은 동작을 추가하지 않는다. contract-v1.json의 PlannedAction.action/risk와 AST로 읽은 두 tuple의 집합 일치는 이전 실행 H1에서 확인했다고 기록되어 있다: action 12/12, risk 4/4, exit 0. 재현 절차는 §수용 기준에 둔다. 다른 SHA에서 10종이면 자동 확장하지 않고 불일치로 차단한다.

### 2.2 제한된 내부 wire 범위와 미확정 항목 결정표

아래 valid/invalid는 문서 내 고정 fixture 쌍이다. 현 schema의 넓은 허용 범위가 이번 내부 프로필을 자동 보증하지 않는다. schema 검사와 프로필 검사 둘 다 만족해야 하며, 프로필 검사 자동화는 미실행이다. 각 담당은 결정 산출물과 adapter 왕복 증거를 제출해야 한다.

| 항목 | 이번 내부 허용 범위 | valid fixture / invalid fixture | 담당·결정 산출물 | 차단 해제 조건 |
|---|---|---|---|---|
| DOM/AX | 비민감·비어 있지 않은 요약 문자열만; 구조화 DOM·실페이지 실행 불가 | dom_summary="표", ax_summary="표" / dom_summary={} 또는 ax_summary="" | B4, DOM/AX 필드별 schema 및 두 adapter 왕복 결과 | 쌍방 왕복 값·타입 동일, valid 수용/invalid 거부 100% |
| redaction manifest | 합성 데이터만, redaction_manifest=[]; 실제 민감 관측 금지 | [] / [""] 또는 객체 항목 | B4/B3, 위치·분류·redaction 증거 항목 schema와 양·음성 fixture | 민감 원문 노출0 및 전 항목 schema 검사 통과 |
| phase | 선택 필드 생략 또는 null만; 임의 문자열을 제어 상태로 해석 금지 | phase=null / phase="dispatch_now" | B1/B3, phase vocabulary·status 대응표 | 모든 허용 phase 왕복, 미등록 phase 거부, 전이 시험 통과 |
| recipe inputs | 합성 레시피에서 선언한 period:string만, 비밀값 없음 | inputs={"period":"2026-10"} / inputs={"period":1} 또는 selector 추가 | B1/B3, recipe_ref hash에 결속한 입력 schema | 추가 필드·타입·override 음성 시험 100% 거부 |
| action payload | 합성 ActionPlan(click/button1/artifact:1/ready/READ/0.9) 검사만; dispatch 없음 | {"action":"click","target_ref":"button1","evidence_ref":"artifact:1","postcondition":"ready","risk":"READ","confidence":0.9} / action="arbitrary_exec" 또는 raw selector 추가 | B4/B1, 12종 payload discriminated schema·후조건·target 결속 fixture | 12종별 valid/invalid, revision/권한/fence 시험 전부 통과 |

프로필을 벗어난 입력은 내부 adapter 실행 전 거부한다. 위 합성 fixture의 schema 수용은 실제 클릭·외부쓰기 허용이 아니다. 미확정 항목 전부의 결정 산출물, B1/B3/B4 상호 검증, 새 계약 판본 등록 및 사람 승인 전 외부 공개/실계정 dispatch 차단을 유지한다.

### 2.3 요청 해시 전체 의미 필드 계약

이 절은 종전 축약 해시 서술을 대체하는 새 문서 규범이며 현재 runtime/schema 구현 완료를 뜻하지 않는다. request_hash와 문서 content_hash, recipe_ref.hash는 서로 다른 값이다. request_hash는 검증된 요청의 실행 의미를 비교하고, recipe_ref.hash는 승인된 레시피 바이트를 결속하며, content_hash는 정본 본문 바이트를 결속한다.

해시 프로필 이름은 `aads-work-request-v1`로 고정한다. 인증 scope는 요청 본문에서 받지 않는다. 멱등 원장 조회 키는 인증된 tenant/project/principal 및 별도 Idempotency-Key의 digest 조합이다. request_hash가 같아도 scope가 다른 원장을 공유하지 않으며 현재 권한·dataset 소유권 검사는 원장 반환보다 먼저 수행한다.

검증된 의미 객체는 다음 필드 전부를 포함한다. 미등록 추가 필드는 버리지 않고 거부한다.

| 필드 | 해시 포함 값·규칙 |
|---|---|
| hash_profile | 고정 문자열 aads-work-request-v1; 다른 프로필을 조용히 동일 비교하지 않음 |
| contract_version | 요청의 정수 1; 미지원 버전은 해시 전 거부 |
| recipe_ref 또는 task_intent | 정확히 하나. recipe_ref는 id/version/hash 전체 포함. UUID는 검증 후 표준 소문자 하이픈 형식, version/hash는 유효 값 그대로. task_intent는 검증한 전체 문자열 그대로 포함; 요약·공백 제거 금지 |
| inputs | 레시피 입력 schema로 검증하고 선언된 기본값을 적용한 전체 객체. 임의 필드 제거 금지, 필수 누락 거부; 명시 null은 허용 schema에서만 보존 |
| location | lane/device_id 모두 포함. server의 device_id=null도 포함; pc 기기 변경은 다른 해시 |
| limits | max_actions=50, max_seconds=600, max_llm_calls=8, max_pages=100, max_depth=3, max_urls=1000, max_rows=10000, max_bytes=20971520. 생략 필드를 이 기본값으로 채우고 명시한 유효 축소값을 포함 |
| credential_refs | 생략은 []; 각 vault 참조 문자열 및 배열 순서를 그대로 포함. 참조 변경·순서 변경은 다른 해시. Vault 비밀 원문은 해시 객체·로그·tombstone에 넣지 않음 |
| allow_partial | 생략은 false, 명시 true/false를 포함; true 변경은 다른 해시 |

정규화 순서는 인증·권한 확인 → 중복 JSON key/추가 필드/배타 분기/타입 검증 → 선언 기본값 확정 → 위 의미 객체 생성 → RFC 8785 JCS 직렬화 → UTF-8 바이트의 SHA-256 소문자 64자리 hex다. 일반 JSON sort_keys 출력을 JCS와 같다고 가정하지 않는다. 객체 key 순서는 해시에 영향이 없고 배열 순서·문자열 공백·유니코드 코드포인트는 보존한다. NaN/Infinity·고립 surrogate·JCS 숫자 범위에서 정확하게 표현할 수 없는 값은 거부하며 손실 반올림하지 않는다. 정확한 큰 수·금액이 필요한 레시피는 입력 schema에 문자열 표현을 선언해야 한다.

기본값은 최초 수락 시 고정해 원장에 hash_profile 및 안전한 재검증 참조와 결속한다. 관리자 정책 축소는 매 dispatch 전에 별도 권한/안전 gate로 재검사하며 같은 key의 재전송에서 기본값이나 credential의 실제 비밀값을 재해석해 새 동작으로 바꾸지 않는다. 정책·레시피가 바뀌어 기존 의미를 안전하게 재구성할 수 없으면 §5 순서에 따라 409 needs_reconciliation(reason_code=meaning_unreconstructable)로 차단한다. task_intent로 선택된 실행 레시피/계획은 최초 execution에 결속하며 같은 key 재전송 시 재계획·재클릭하지 않는다.

해시에서 제외하는 값은 전송 추적 request_id/trace_id, 연결 session_id, 수신 시각, 인증 토큰·Vault 비밀 원문과 별도 Idempotency-Key 원문이다. 이들은 본문 허용 필드를 늘리지 않는다. 해시 비교 후에도 현재 권한, 기기, 승인, fence를 재검사한다. 프로필 검증·재구성 가능 여부는 §5를 먼저 적용한다. 같은 프로필에서 의미 해시가 같으면 기존 ticket/만료/대사 규칙을 적용하고 다르면 409 idempotency_conflict이며 신규 execution/outbox/command/dispatch 증가는 0이다. SHA-256 해시가 같다는 사실만으로 권한을 부여하지 않는다.

| 후속 인수 벡터 | 기대 판정 |
|---|---|
| 객체 key 순서만 변경; allow_partial 생략 대 false; limits 생략 대 명시 기본값; credential_refs 생략 대 [] | 같은 request_hash, 기존 ticket 경로 |
| recipe_ref.id/version/hash 각각 변경; task_intent 내용 변경; inputs 값 변경 | 다른 request_hash, 같은 key이면 409 |
| location.lane/device_id, 각 limits 값, credential_refs 내용·순서, allow_partial 각각 변경 | 다른 request_hash, 같은 key이면 409 |
| 원장 scope 변경, 권한 revoke, 다른 tenant, dataset owner 불일치 | 원장 재사용 금지, 기존 403/404·권한 gate 우선 |
| 미지원 버전·중복 JSON key·추가 필드·배타 위반·비정규 숫자 | 해시 계산 전 거부; 원장/외부 effect 증가 0 |
| trace_id/시각만 변경, 비밀 회전, GC 후 동일 key 재전송 | 의미 해시를 새 동작 허가로 해석하지 않음; §5 보존·대사 우선 |

위 벡터는 문서상의 기대값이다. B1/B3의 JCS 상호 운용 고정 바이트·해시 벡터, 동시 재전송·GC·권한 통합 시험은 not_run이다. 현재 rev1 validator의 성공을 이 절의 자동 검증 성공으로 계산하지 않는다. 구현 인수 전에는 MCP/REST/SDK/예약 경로가 동일 의미 객체와 hash_profile을 사용한다는 증거가 필요하다.

### 2.4 고정 요청·JCS 바이트·인수 벡터

아래는 문서 고정 벡터다. 구현·adapter 시험 통과를 뜻하지 않는다. 입력과 JCS 코드 블록은 한 줄 UTF-8이며 BOM·끝 개행은 해시에서 제외한다. 이 fixture의 key/문자열은 ASCII, 숫자는 정확한 정수여서 표시 바이트가 JCS와 일치한다. 일반 Unicode·부동소수점 JCS 적합성을 이 제한 벡터로 대체하지 않는다. task_intent 합성 입력 schema는 period:string 필수·추가 필드 금지·기본값 없음으로 고정한다.

H0 고정 요청 JSON:

```json
{"contract_version":1,"task_intent":"collect","inputs":{"period":"2026-10"},"location":{"lane":"server","device_id":null}}
```

H0 JCS 바이트:

```json
{"allow_partial":false,"contract_version":1,"credential_refs":[],"hash_profile":"aads-work-request-v1","inputs":{"period":"2026-10"},"limits":{"max_actions":50,"max_bytes":20971520,"max_depth":3,"max_llm_calls":8,"max_pages":100,"max_rows":10000,"max_seconds":600,"max_urls":1000},"location":{"device_id":null,"lane":"server"},"task_intent":"collect"}
```

H0 기대 SHA256: `c3e8614343e435f693f0b9359e61e61d6bb283162413a51cfe4f8aa7aadaa324`

H1P JCS 바이트 (H0에서 allow_partial=true만 변경):

```json
{"allow_partial":true,"contract_version":1,"credential_refs":[],"hash_profile":"aads-work-request-v1","inputs":{"period":"2026-10"},"limits":{"max_actions":50,"max_bytes":20971520,"max_depth":3,"max_llm_calls":8,"max_pages":100,"max_rows":10000,"max_seconds":600,"max_urls":1000},"location":{"device_id":null,"lane":"server"},"task_intent":"collect"}
```

H1P 기대 SHA256: `4053feb79f5f6e69d286f07d209237b2fb80972a978ac91eacf6c40dad273b3e`

H1P 요청은 H0 요청에 allow_partial=true를 추가한 정확한 변형이다. 입력→기본값 확정→위 바이트→digest를 각각 비교한다. 나머지 전체 의미 필드 및 거부 벡터는 §2.3 표의 전 행을 유지하며 다음 독립 인수로 검사한다.

| 시험 이름(예정) | 명령(예정) | 담당 | 정량 합격 기준 | 상태 |
|---|---|---|---|---|
| test_request_hash_fixed_bytes | pytest -q tests -k test_request_hash_fixed_bytes | B1/B3/V1 | H0/H1P 요청·JCS 바이트·SHA256 2/2 정확 일치 | not_run |
| test_request_hash_semantics | pytest -q tests -k test_request_hash_semantics | B1/B3/V1 | §2.3 동일·상이·거부 각 행의 모든 열거 사례 100%, 누락0; recipe id/version/hash·lane/device·limits 8개·credential 순서 각각 독립 변형; 거부와 같은 key 재전송 effect 증가0 | not_run |
| test_request_hash_entrypoints | pytest -q tests -k test_request_hash_entrypoints | B1/B3/V1 | MCP/REST/내부 모듈/SDK/예약 5/5에서 H0/H1P의 JCS·hash_profile·digest 동일, 같은 key 동시20건 execution1, 후속 dispatch 증가0 | not_run |
| test_request_hash_gc_profile | pytest -q tests -k test_request_hash_gc_profile | B1/B3/V1 | GC 전후 profile 누락/상이/미지원/재구성불가/unknown/충돌/보존결과/결과소실 8분기 전부 §5 상태·코드·순서 일치, 권한 revoke 우선, 새 effect 증가0 | not_run |

각 시험은 최소1개 수집·exit0·skip/xfail0이며 원본 node ID/입력 바이트/기대·실제 digest/환경/tested_sha/로그를 제출한다. 사례별 분모를 제출하고 미수집을 성공으로 세지 않는다. JCS 일반 적합성은 B1/B3가 RFC 8785의 Unicode key 정렬·escape·숫자 벡터를 별도로 모두 통과시켜야 한다.

## 3. 추가 권한 경계 — PM-C1

일반 업무의 같은 tenant 명시 execute grant는 collection 소유권 규칙을 대체하지 않는다. collection run/schedule은 dataset 소유 project에 바인딩된 execute/schedule 권한과 dataset allowlist를 모두 만족해야 한다. 공유받은 project는 read grant로 조회만 가능하며 일반 recipe execute 공유를 이용한 수집 실행은 403이다. recipe가 여러 dataset을 포함하거나 일반 업무와 수집을 혼합해도 각 dataset 소유권을 dispatch 전 및 public commit 전에 재검사한다. body project 위조는 403 scope_mismatch, 다른 tenant는 404 은닉, 빈 allowlist는 거부다. 권한 검사는 cache·멱등 원장 반환보다 먼저 한다.

PM-C1-T1: MCP/REST/내부 모듈/SDK/예약마다 owner project 정상 실행, shared project collection run 403, 위조 project 403, 다른 tenant 404를 검사한다. 거부 요청의 execution/outbox/dispatch/공개 commit 증가 0을 대사한다.
PM-C1-T2: 혼합 recipe·다중 dataset·dispatch 직전/commit 직전 revoke·빈 allowlist를 시험한다. 일반 execute 우회와 무권한 공개 변경 0, 정상 일반 업무 grant 회귀 0이 기준이다. B1/B2/B3 담당, V1 통합; 모두 not_run이다.

## 4. endpoint별 호환·변환·거부 — PM-C2

| endpoint/영역 | 유지·변환 계약 | 거부·복구와 인수 조건 |
|---|---|---|
| 기존 collection records/fetch_records | 목표 계약(smart-browser-collection-recipe-design rev4): 기본500/최대2000, 기존 rows/next_cursor/gap 유지 | 2000 허용·2001 기존 오류. 신규410을 기존 응답에 추가하지 않음 |
| 신규 changes | 기본500/최대1000, 변경 snapshot 및 고정 high_watermark | 1001 거부; 만료 410 cursor_expired/gap=true/full_snapshot 복구 |
| 신규 snapshot | 기본500/최대1000, DB snapshot 또는 immutable manifest | 만료 410 cursor_expired/gap=true, 일관 snapshot 다시 시작 |
| cursor | endpoint 종류+tenant/project/dataset/filter/schema version 바인딩 | records↔changes↔snapshot 교차 사용과 scope 변조 거부, 자동 변환 금지 |
| 기존 money | 유한 Decimal 무손실 내부 변환; 외부 type tag money 유지 | 손실 float 반올림 금지; key 태그를 decimal로 바꾸지 않음 |
| 기존 number | 유한 Decimal 무손실 내부 변환; number 태그 유지 | NaN/Infinity·변환 실패는 제외/명시 사유; int로 임의 축소 금지 |
| 기존 url | 기존 NFC·명시 url 태그/정규화 유지 | 신규 crawl URL 정규화로 기존 record_key 재작성 금지 |
| 신규 decimal 및 공통 text/int/bool/date/datetime | 설계 §6 신규 schema; 기존 타입을 제거하는 목록 아님 | 시간대 없는 datetime 거부, bool/int 구분, key 순서/타입 불변 |

이전 실행 H1이 기준 SHA b838824386f43010dae0b384de1edafae69225aa에서 확인했다고 기록한 app/api/collection_datasets.py records 구현은 기본100/최대1000·last_seen 정렬이며 smart-browser-collection-recipe-design rev4 목표 계약과 차이가 있다. 목표 계약(smart-browser-collection-recipe-design rev4·PM rev2)은 기본500/최대2000이다. 목표와 실측을 혼동하지 않는다. 이를 이미 limit2000/gap 구현이 완료됐다고 해석하지 않는다. B2/B3가 기존 공식 입구·클라이언트와 migration 호환을 조사하고 smart-browser-collection-recipe-design rev4 요구를 충족했다는 증거를 남기기 전 기존 API를 자동 교체하지 않는다. 선택 필드 변환 실패는 null+사유, 필수/key 실패는 행 제외이며 무손실 성공으로 위장하지 않는다. 기존 dataset key를 자동 이전하지 않는다.

PM-C2-T1: money/number/url 및 신규 타입 fixture로 명시 타입·유효값·record_key 유지, 손실 변환 오류, 키 자동 재작성0을 검사한다.
PM-C2-T2: records 2000/2001, 신규 생략/1000/1001, 만료/gap, 교차 endpoint cursor를 시험한다. B2/B3 담당, V1 통합; not_run이다. 1001행 500/500/1과 snapshot 중 새 변경이 기존 watermark에 섞이지 않음도 AC-08에 포함한다.

## 5. 보존기간 종료와 재실행 차단 — PM-C3 (현재 유효: rev2 정책)

collection의 기존 24시간 응답 cache와 외부 effect 중복방지 원장을 구분한다. cache/receipt/응답 본문이 만료됐다는 이유만으로 과거 key/command를 새 dispatch로 취급하면 안 된다. 원래 승인도 새 동작 승인으로 재활용하지 않는다. 과거 외부쓰기의 수행 여부가 불명하면 needs_reconciliation과 읽기 대사/기존 사람 확인 경로로 전환하고 자동 재클릭·새 key 발급은 0회다.

확정 정책은 다음과 같다.

- 최소 비민감 scope/principal/key digest·hash_profile(필수)·request hash·effect state·안전 재검증 참조는 digest tombstone으로 남기며 초기에는 자동삭제하지 않는다. 원문 입력/secret은 넣지 않는다.
- receipt/artifact/result GC가 tombstone을 연쇄삭제하지 않는다.
- 판정 순서: 현재 권한 검사(403/404 우선) → hash_profile 누락·불일치·미지원 또는 고정 의미 재구성 불가이면 409 needs_reconciliation(reason_code=hash_profile_missing/hash_profile_mismatch/hash_profile_unsupported/meaning_unreconstructable) → 같은 프로필에서 재구성 가능한 request hash 충돌이면 409 idempotency_conflict → effect unknown이면 409 needs_reconciliation(reason_code=effect_unknown) → 보존된 확정 결과는 기존 ticket 반환 → 확정 결과 소실은 410 idempotency_result_expired. 프로필 불일치는 바이트 digest만으로 충돌 판정하지 않는다. 모든 409 대사는 자동 retry=false이며 새 execution/outbox/command/dispatch 증가0이다. 기존 legacy tombstone의 프로필을 추정하거나 기본값으로 덮어쓰지 않는다.
- 동일 key는 execution/outbox/command/dispatch 증가 0이다. 다른 key의 의미 중복 완전 차단은 주장하지 않는다.
- 안전한 중복 식별 근거가 없으면 실행을 거부/차단하고 정책 추가결정 및 대사를 요구한다.

PM-C3-T1: 24h 직전/직후·receipt/artifact GC 전후·동일 key 동시 재전송·payload 변경을 시험해 신규 execution/outbox/command/외부 dispatch 증가0을 확인한다.
PM-C3-T2: succeeded/failed/cancelled/unknown, ACK 소실·worker 재시작·revoke 조합에서 권한 우선·unknown 대사·최소 digest 유지·민감 원문0을 확인한다. B1/B3 담당, V1 전체 GC 회귀; not_run이다. GC 안전기준이 실제 시험으로 확인되기 전에는 해당 정리 기능과 외부쓰기 재개를 활성화하지 않는다.

## 6. 추적표와 예정·실측 구분

traceability.json은 FR-01~18/AC-01~20 원문 요구행을 모두 보존하고 담당 slice/job, 예정 구현 경로, test_name, command, exit_code, artifact_ref, tested_sha, environment, status, not_run_reason을 둔다. 예정 경로는 실제 구현 존재의 증거가 아니다. 구현 시험 38개와 PM6개는 전부 not_run이며 command/exit_code/tested_sha는 null이다. V1은 E0/U1/B1~4의 실제 완료 SHA와 증거를 각각 확인해야 한다.

FR-01~18의 규범 요구·담당은 docs/specs/smart-browser-work-engine/traceability.json, document_key=smart-browser-work-engine-traceability, SHA256=e49858132a5edca391730f1f1b4d88d49d95a99d49ecc32297ff19ca491ae325의 requirements에서 id별 source_requirement/slice/job_id를 고정 참조한다. 다른 hash면 검토 없이 대체하지 않고 인수를 차단한다. 이 파일의 planned_command와 null command는 실행 증거가 아니다. V1은 FR18+AC20+PM6=44개 전부에 실제 수집 node ID·확정 명령·exit0·skip/xfail0·원문 정량 기준 충족 로그·tested_sha·environment·artifact_ref를 제출해야 한다. FR 각 행의 command 확정·원문 합격 기준별 대조표가 하나라도 없으면 44개 인수는 실패다. 해시 프로필 4개 독립 시험은 이 44개에 추가된다.

| slice | 담당 job | 현재 판정 |
|---|---|---|
| D0 | runner-2c331979 | 문서 복구 이력. 구현 인수 아님 |
| E0 | runner-801f00fd | successor 연결 확인; 구현·운영 인수 not_run |
| B1 | runner-2c77a119 | runtime/권한/fence/checkpoint/effect 시험 예정 |
| B2 | runner-8e90a992 | 품질/atomic commit/feed/예약 시험 예정 |
| B3 | runner-34040ef1 | REST/MCP/모듈/SDK/권한 시험 예정 |
| B4 | runner-6bcb8321 | 관측/계획/복구/crawler 시험 예정 |
| U1 | runner-0a64318e | 기존 dashboard PC/모바일·SSE 시험 예정 |
| V1 | runner-1ee1919b | PG·통합·비교·PM 회귀 예정 |

이전 실행 H1이 보고한 검증 범위는 번들/미러 바이트·해시, JSON parse/meta-schema/$ref/required/oneOf/상태/대표 valid-invalid, 요구 coverage 및 whitespace 검사다. 실제 PG 경쟁·crash·GC·권한 API·PC·Aside 실증을 문서 validator로 대체하지 않는다. 비용은 미측정이며 유료 LLM/외부 API 실행 없음이다. 위 slice 판정은 제공 snapshot 기재 시점 값이며 이번 판본에서 pipeline_jobs를 재조회하지 않았다.

## 7. 등록 상태와 남은 인수

- 같은 document_key의 새 초안을 서버가 push 이후 source_task_id=job_id로 등록한다. 작업자는 DOC_REVISION_FILE/DOC_CHANGE_SUMMARY만 보고한다. 새 API·직접 테이블 쓰기·기존 판본 수정·승인·archive·review 상태 생성은 하지 않는다.
- 서버 등록 후 lookup으로 revision/content_hash를 다시 조회하고 view/report_line을 반환해야 한다. 현재 정본 미등록(미완료), 열람 링크 미제공이다.
- 남은 인수: 승인 head 조회·원문 대조, rev2 결속 복구 후 validator 재실행, 자동 교차 검수, 사람 승인, B1~B4/U1/V1 구현과 실제 PG·PC·GC 시험. 문서 validator 성공은 PostgreSQL/PC/API/GC 인수가 아니다.
- 핸드오버(R-001)는 DB에만 기록한다. HANDOVER.md를 수정하지 않는다. 현재 handover_write 도구 미제공으로 핸드오버 DB 미기록이며 Runner의 upsert·재조회 대상이다.

## 8. 결속 해시와 검증 상태

### 8.1 rev2 기대값과 이전 실행 H1 기록값

아래 기대값과 기록값은 기준 revision 1.0.4에서 승계한 이전 실행 H1 이력이다. H1 실행 일시=미제공, source_task_id=미제공, tested_sha=b838824386f43010dae0b384de1edafae69225aa(기준 본문의 기재값이며 실행 SHA 독립 확인 없음). 누락 식별자는 추정하지 않는다. §2.1 enum, §4 records, §8의 모든 실행 기록과 수용 기준의 승계 결과에 이 식별자가 적용된다. 식별 증거 보충 전 현재 판본 인수의 통과 증거로 사용할 수 없다. 이번 작업의 재실행은 RESULT에만 기록한다.

| 파일 | rev2 기대 SHA256 | H1 기록 SHA256 | 일치 |
|---|---|---|---|
| contract-v1.json | 71996ffd6ed868f44fbff6c59403b4ac79c0d5900c34a9aa93bcceb2a4293ddf | 82506afb225f3d6713cfb361124eb00e1a33ee82a417804773b9c434620b859a | 불일치 |
| traceability.json | 0b46e0272843c0c01c01d58e6b8d6576543ed72f442208b5bb354e333f66cb27 | e49858132a5edca391730f1f1b4d88d49d95a99d49ecc32297ff19ca491ae325 | 불일치 |
| validate_contract.py | 002bd318bbd9a43151b06957fe33c74f0f18d95856f6b0657f67ed78f4676518 | c21b0da2ef30a664d76d728547d84b2398225cf4fcecc198c9767cb926620b71 | 불일치 |
| fixtures/rev1-source.json | be353cb5a1a1496d4c2122a50a8aa55e16793f4904cc47712fbfbd67156c970b | be353cb5a1a1496d4c2122a50a8aa55e16793f4904cc47712fbfbd67156c970b | 일치 |
| fixtures/rev2-source.json | 32d2ba11e6a93b861afe3e9feab139aa020eba148c8a0b244bc601feb30fde07 | 파일 없음 | 불일치 |
| fixtures/review-jobs.json | d41d2245b242904855cdfc0729bc5c82c9cef2fd49725dc984c4056538c85e5e | d41d2245b242904855cdfc0729bc5c82c9cef2fd49725dc984c4056538c85e5e | 일치 |
| fixtures/assignments.json | df9cbfc8cc9b59de81b7b2a1bc65be3bc897a0d1cb8898b3478314b6fe64804a | df9cbfc8cc9b59de81b7b2a1bc65be3bc897a0d1cb8898b3478314b6fe64804a | 일치 |

재현 명령: `sha256sum docs/specs/smart-browser-work-engine/contract-v1.json docs/specs/smart-browser-work-engine/traceability.json docs/specs/smart-browser-work-engine/validate_contract.py docs/specs/smart-browser-work-engine/fixtures/*.json`. H1 기록: 존재하는 6개 파일 계산 exit 0. 이는 기대값 일치 판정의 성공을 뜻하지 않는다. rev2-source.json 미존재와 핵심 3개 불일치로 rev2 결속은 실패다.

### 8.2 검증 실행 상태

| 검증 | 상태 | 실제 결과와 범위 |
|---|---|---|
| H1 저장소 validator | 승계 이력 | python3 docs/specs/smart-browser-work-engine/validate_contract.py, exit 0, TOTAL 264 checks |
| rev2 validator(SHA 002bd318…) | not_run | 현재 파일 SHA는 c21b0da2…; rev2 검증기 미존재 |
| enum 일치 | 승계 이력 | AST와 JSON 비교, action 12/12, risk 4/4, exit 0 |
| rev2 원문·승인 head·fixture 결속 | 미충족 | 승인 head 미조회, rev2 fixture 없음, rev1 미러만 존재 |
| 새 지정 문서와 기존 validator의 결속 | 미충족 | validator는 날짜형 rev1 문서와 기존 등록 요청 JSON만 검사하며 새 지정 문서를 검사하지 않음 |
| 문서 등록 후 content_hash 재조회 | not_run | 서버 등록 직후 수행, 결과는 서버 보고에 기록 |

현재 Error enum에 idempotency_result_expired가 없어 rev2 정책 구현 인수도 미충족이다. H1의 264검사 기록은 rev1 문서/schema에 한정되며 기준 revision 1.0.4 또는 새 판본 전체 결속 통과가 아니다. /tmp/cd01-contract-validation.log는 H1이 기재한 경로이며 이번 작업에서 존재·내용을 확인한 로그가 아니다. 문서 전용 작업 범위에서 코드·JSON·fixture는 수정하지 않았다.

## 9. PM rev2 계약 차이와 현재 인수 경계 (현재 유효)

작성 출처(rev2) source_task_id=runner-2c77a119. document_key=smart-browser-work-engine-contract를 유지한다. 이 절이 rev1의 미확정 정책을 대체한다. rev1 fixture와 이전 작업 배정/증거는 이력으로 보존한다. rev2 원문은 본문 UTF-8 바이트 그대로 미러해야 하며 기획/PRD/설계의 DB 새 판본은 생성하지 않는다. 현재 저장소에는 rev1 미러가 있으므로 rev2 원문 미러 완료를 주장하지 않는다. review는 사람 승인이 아니다.

PM-C1: collection run/schedule 및 mixed recipe dataset write는 dataset owner project만 허용한다. 일반 execute 공유는 유지하되 수집 소유권으로 확대하지 않는다. 인증 context의 tenant/project/principal을 사용하며 다른 tenant 404, 같은 tenant의 무권한 공유/위조 403. 빈 allowlist 거부, 모든 dataset dispatch 전/commit 직전 재검사, revoke 시 공개 변경 0.

PM-C2: money/number/url과 기존 명시 타입·값·복합키를 무손실 보존한다. 목표 계약 상한 2000 적용(기본500). 이는 현재 구현 완료를 뜻하지 않으며, 이전 실행 H1 기록은 기본100/최대1000이다(§0·§4). gap/오류 호환 계약은 유지한다. 새 changes/snapshot만 기본500/상한1000, 1001거부, 만료410 cursor_expired, endpoint 교차 cursor 거부. 기존 dataset key 재작성 금지. PM-C2-T2는 not_run이다.

PM-C3: §5와 같다.

FR18/AC20 및 기존 slice/job/승인 경계는 보존한다. PM-C1-T1/T2, PM-C2-T1/T2, PM-C3-T1/T2는 별도 6행으로 추적하고 원문 설계 rev2와 FR/AC를 연결한다. runtime 구현과 실제 PG 시험은 not_run이다. B1 runtime 구현을 완료로 처리하지 않는다.

rev2 당시 변경 영향은 validator 입력 번들/판본 결속/PM 오류 검증, contract Error enum, traceability, 원문 미러, 계약명세 수정 및 rev2 원문 fixture 신규였다. 이번 산출물은 위 저장소 상대경로의 계약명세 1개와 파일로 저장하지 않는 RESULT 응답이다. §1.2의 이전 파일 생성 기록은 승계 이력이다. 삭제 없음, 호출처 영향 없음, API/스케줄러/운영 DB 변경 없음. 롤백은 이 문서 변경만 되돌리고 새 판본을 승인하지 않는 것이다. 기존 승인본은 변경하지 않는다.

### 9.1 구현 활성화 실패 시 중단·되돌림 계약

이 절은 후속 구현의 필수 운영 인수 조건이며 실제 토글·운영 명령이 존재하거나 이번에 실행했다는 뜻이 아니다. 담당자는 활성화 전에 기존 제어 경로와 복구 리허설 증거를 제출한다. 제어 경로가 없으면 활성화 자체를 차단한다.

| 활성화 항목 | 중단 신호 | 비활성화·되돌림 절차 | 보존·재개 조건 | 담당 |
|---|---|---|---|---|
| hash_profile 적용 | 입구별 바이트/digest 차이, false conflict, 프로필 미확인 원장 재실행 | 신규 수락·dispatch를 기존 승인 제어로 중단; 이전 reader로 복귀하되 읽을 수 없는 profile은 409 needs_reconciliation; 기존 원장을 새 profile로 재해시/덮어쓰기 금지 | 원장·tombstone·profile·effect state·안전 참조 전부 보존; §2.4 전 시험·대사·사람 승인 후 재개 | B1/B3/V1 |
| records 기본500/최대2000 | 누락/중복, cursor 호환 실패, 클라이언트 오류·자원 한도 초과 | 신규 상한 rollout 중단, 검증된 기존100/1000 호환 경로로 복귀; 진행 cursor를 다른 endpoint로 변환하지 않고 호환 불가이면 기존 오류·재조회 절차 적용 | dataset key/records 불변, PM-C2-T1/T2 및 클라이언트 호환 재검증 후 재개 | B2/B3/V1 |
| GC | tombstone/profile 손실, digest 대사 실패, 확정 결과 오판 | GC 스케줄의 신규 claim 중단, 진행 batch 경계에서 정지; 읽기 전용 대사와 검증된 백업 복구, 자동 연쇄삭제 금지 | 원장·tombstone을 삭제/축약하지 않음; 복구 불확정 key는 409 needs_reconciliation, PM-C3 재검증 후 재개 | B1/B3/V1 |
| 외부쓰기 | 중복 dispatch, ACK 불명, fence/권한 실패, 민감 원문 노출 | 신규 외부쓰기 dispatch·예약 claim 차단, 기존 in-flight는 안전 경계에서 동결·읽기 대사; 자동 재클릭·새 key 발급 금지 | 승인·fence·effect 기록 보존, unknown 대사 및 PM-C1/C3·보안 회귀·사람 승인 후 재개 | B1/B2/B3/B4/V1 |

문서만 되돌리는 것은 위 구현 복구의 대체가 아니다. 되돌림 중에도 현재 권한 검사가 우선이며 과거 승인 재사용·원장 삭제로 신규 실행을 허용하지 않는다.

## 10. 이력 (현재 판정 기준 아님)

### 10.1 rev1 원문 결속 (rev1 시점)

rev1 번들은 /tmp/aads-sb-c7ed1499-source.json(bundle SHA256 be353cb5a1a1496d4c2122a50a8aa55e16793f4904cc47712fbfbd67156c970b)이며 documents[].content의 UTF-8 바이트를 정규화 없이 저장했다.

| 원문 | revision ID | SHA256 |
|---|---|---|
| plan rev1 | c70dde6b-e5cf-4a77-b313-45bfcd841024 | 6228f19b34670609d75266d66af126c8e8e3495f62cbe8a2d98eeb045a341bb8 |
| prd rev1 | c0957334-b960-4d9a-877c-88eb0b03e339 | dabf341001bd53df0bae72e9dd7f20b8352e283514978e9e5d8f4a84d9870310 |
| design rev1 | 9c75f903-26a9-468d-944c-481de7fa4259 | cd160213e2415fef432e03e56fc116a8d1e0f7e3db88054f29dfabb5f5dcccd9 |
| smart-browser-collection-recipe-design rev4 (참조만) | 59745def-8780-4f63-8a72-24e72f350aef | 0df770b758bef03e17933406c6d3f79b9ae0d4b6762c0a076681603d1b143386 |

### 10.2 rev1 시점의 미확정 서술 (rev2가 대체)

rev1 판본은 24시간 이후 재전송에 대해 보존기간·tombstone 삭제 조건·만료 HTTP code가 확정되지 않았다고 적었고, 임의 TTL이나 새 오류 enum을 확정하지 않았다. 당시 별도 PM rev2 자료의 무기한 digest tombstone과 idempotency_result_expired 제안은 고정 rev1 번들 밖이라 미러와 오류 enum에 반영하지 않았다. rev2(§9)가 이를 반영해 대체했으므로 이 서술은 현재 계약이 아니다.

### 10.3 rev1 시점 검증과 해시

- 이전 이력 contract-v1.json SHA256(당시): 82506afb225f3d6713cfb361124eb00e1a33ee82a417804773b9c434620b859a
- 이전 이력 traceability.json SHA256(당시): e49858132a5edca391730f1f1b4d88d49d95a99d49ecc32297ff19ca491ae325
- 이전 이력 validate_contract.py SHA256(당시): c21b0da2ef30a664d76d728547d84b2398225cf4fcecc198c9767cb926620b71
- 이전 이력 fixtures/rev1-source.json, review-jobs.json, assignments.json SHA256은 §8.1과 같은 값이다.
- 당시 실행 식별: source_task_id=runner-2c331979(D0 승계 기록), 실행 일시=미제공, tested_sha=미제공. 독립 실행 증거가 없어 현재 인수에는 사용하지 않는다.
- 당시 실행 결과: 264 검사 통과(exit 0), git diff --check exit 0. 원 검증 120개에 부정시험 144개를 추가한 합이다. 이것은 rev1 validator 기준이다.

### 10.4 rev1 D0 복구 이력

- D0 작업 runner-2c331979는 runner-0bbaf3f7을 계승(SUPERSEDES/REWORK_OF)해 보존 산출물 11개 파일과 staged.patch 해시를 검증하고 복구했다. 원 작업 runner-c7ed1499는 rejected_done이었다.
- E0 계보: runner-0dc26357(error) → runner-087dac9a(rejected_done) → runner-801f00fd. 과거 ai_review SHA c3b04b0b76e1fde053c950e9a8ce45cc549f0b14는 연결 근거이며 완료·인수 증거가 아니다.
- 검증기 중복 대입 수정: 오류사전 runner.d0_validator_duplicate_assignment의 원인은 모듈 최상위 bad=copy.deepcopy(request)/bad=copy.deepcopy(t) 반복 대입이다. 목적별 helper(request_case, reject_deleted_e0)로 분리해 검사 의미를 유지했다.
- 당시 기록 미완료 사항(rev1 시점): 오류사전 document_validator.null_job_false_pass 등록(psql 실행 파일 부재로 실패), 핸드오버 DB upsert, live jobs·ledger 확인. 이 항목들의 현재 상태는 이번 판본에서 재조회하지 않았다.

## 수용 기준

### 문서 계약 수용 기준

모든 조건을 동시에 만족해야 문서 계약을 인수한다. 실패/미조회/not_run은 통과로 계산하지 않는다.

| 조건 | 실행 명령·확인 방법 | 기대 exit·통과 수치 | 승계 결과·현재 인수 상태 |
|---|---|---|---|
| 요청 해시 문서 벡터 | §2.4 H0/H1P의 명시 바이트와 SHA256 대조 | 2/2 정확 일치, 프로필 및 기본값 누락0 | 문서 벡터만 검사; runtime not_run |
| 로컬 문서/schema 회귀 | python3 docs/specs/smart-browser-work-engine/validate_contract.py | exit 0, 264/264; 유효 fixture 수용·음성 거부 100% | H1 승계: rev1 성공 기록; 현재 새 문서 결속 미충족 |
| rev2 파일 결속 | §8.1 sha256sum 명령 후 rev2 기대값과 비교, rev2-source.json 개별 계산 | 계산 exit 0 및 7/7 해시 일치, 미존재0 | 3개 불일치·1개 없음으로 미충족 |
| rev2 검증기 재실행 | 위 validator 명령; 실행 전 SHA=002bd318… 확인 | exit 0, 실제 TOTAL 기록, 기존 264검사 누락0 및 PM6 정책·rev2 원문 결속 전부 통과 | rev2 파일 미존재로 not_run, 검사 수 추정 금지 |
| 승인 원문 결속 | 기존 lookup_documents로 §1.1의 3개 승인 head ID/hash 및 바이트 비교 | 승인 원문 3/3 확인, 선택 기준·차이표 누락0 | 미조회, 미충족 |
| enum 호환 | 아래 AST/JSON 비교 명령 | exit 0, action 12/12·risk 4/4 일치 | H1 승계 성공 기록; 현재 인수 증거 미확인 |
| wire 내부 프로필 | §2.2의 5개 fixture 쌍을 각 adapter에 왕복·거부 검사 | valid 5/5 수용, invalid 5/5 거부, 실제 dispatch0 | 명세 고정, adapter 시험 not_run |
| 새 문서 등록 결속 | 서버 등록 후 lookup revision/content_hash와 새 파일 SHA256 비교 | 동일 key·새 revision·본문 hash 일치 1/1, 기존 revision 변경0 | 서버 등록 전 |

enum 비교 재현 명령(앱 import·DB·유료 API 없음):

```bash
python3 - <<'PYCODE'
import ast, json
from pathlib import Path
m = ast.parse(Path('app/services/work_recipe/schema.py').read_text())
v = {n.target.id: ast.literal_eval(n.value) for n in m.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id in ('ALLOWED_ACTIONS', 'RISK_LEVELS')}
s = json.loads(Path('docs/specs/smart-browser-work-engine/contract-v1.json').read_text())['$defs']['PlannedAction']['properties']
assert set(v['ALLOWED_ACTIONS']) == set(s['action']['enum'])
assert set(v['RISK_LEVELS']) == set(s['risk']['enum'])
print('action', len(v['ALLOWED_ACTIONS']), 'risk', len(v['RISK_LEVELS']))
PYCODE
```

### 구현 수용 기준 — FR18·AC20·PM6 및 요청 해시 독립 시험

요청 해시 구현은 §2.4의 4개 독립 시험 전부를 추가 인수한다. 바이트·동일/상이/거부·5개 입구·GC 프로필 판정 100%, effect 증가0이어야 하며 문서 벡터 계산만으로 통과하지 않는다.

아래 command는 구현 담당이 등록해야 할 시험 이름에 대한 예정 선택 명령이다. 실제 테스트 존재·수집은 아직 검증하지 않았으며 이번 실행 결과가 아니다. V1은 각 command에서 최소1개 시험 수집, exit 0, skip/xfail 0, 요구 수치 전부 만족 및 tested_sha/environment/artifact_ref를 요구한다. pytest exit 5(미수집)는 실패다. 계획 명령은 새 API/경로를 만드는 근거가 아니다. 현재 traceability.json의 command/exit_code/tested_sha=null 및 status=not_run을 유지하며, 아래 표로 구현 완료를 선언하지 않는다.

| 요구 | test_name(예정) | command(예정) | 정량 합격 기준·원문 요구 | 담당 | 상태 |
|---|---|---|---|---|---|
| AC-01 | test_ac_01 | pytest -q tests -k test_ac_01 | 동일 tenant/project의 세션 A와 B, 허용된 결과 조회; 같은 execution과 결과; 다른 tenant는 존재 은닉 | B3/V1 | not_run |
| AC-02 | test_ac_02 | pytest -q tests -k test_ac_02 | SDK token의 프로젝트/tenant를 본문으로 바꿈; 403 scope_mismatch, 실행·artifact 생성 0 | B3/V1 | not_run |
| AC-03 | test_ac_03 | pytest -q tests -k test_ac_03 | 같은 principal과 key로 동시 20 요청; execution 1, 같은 ticket; payload 차이는 409 | B1/V1 | not_run |
| AC-04 | test_ac_04 | pytest -q tests -k test_ac_04 | worker1 lease 만료 후 worker2 소유권 획득; epoch 증가, worker1 dispatch/기록/commit 전부 거부 | B1/V1 | not_run |
| AC-05 | test_ac_05 | pytest -q tests -k test_ac_05 | save_as 후 worker 강제 종료·재개; 검증된 값 복원, 단계 중복 없음, secret 재해결 | B1/V1 | not_run |
| AC-06 | test_ac_06 | pytest -q tests -k test_ac_06 | 외부 쓰기 완료 직후 응답 소실; 자동 재클릭 0, needs_reconciliation; 읽기 증거로만 확정 | B1/V1 | not_run |
| AC-07 | test_ac_07 | pytest -q tests -k test_ac_07 | 승인 토큰 만료·selector/origin 변경·재사용; 차단, 승인 범위 확대·우회 0 | B1/V1 | not_run |
| AC-08 | test_ac_08 | pytest -q tests -k test_ac_08 | 정상 1,001행을 500개씩 읽음; 500/500/1, 누락·중복 0, cursor scope 검증 | B2/V1 | not_run |
| AC-09 | test_ac_09 | pytest -q tests -k test_ac_09 | 같은 데이터 두 번 후 한 행 변경; 두 번째 new/changed=0; 세 번째 changed=1 | B2/V1 | not_run |
| AC-10 | test_ac_10 | pytest -q tests -k test_ac_10 | 키/필수 변환 실패 6%, 또는 3페이지째 실패; 전체 records 변경 0, 사유별 집계 일치 | B2/V1 | not_run |
| AC-11 | test_ac_11 | pytest -q tests -k test_ac_11 | 0행+빈 표지, 행 존재+빈 표지, 전부 탈락; 첫 경우만 no_records, 나머지 실패 | B2/V1 | not_run |
| AC-12 | test_ac_12 | pytest -q tests -k test_ac_12 | 두 필드의 구분자·NFC·타입 충돌 입력; 동일 정규값만 같은 키; text/int 구분 | B2/V1 | not_run |
| AC-13 | test_ac_13 | pytest -q tests -k test_ac_13 | 같은 업무를 예약·MCP·SDK가 동시 요청; 정책에 따라 병합, cooldown·paused 명시 | B2/V1 | not_run |
| AC-14 | test_ac_14 | pytest -q tests -k test_ac_14 | 버튼 위치 변경·지연·허용 팝업; 검증된 후보만 진행, 모호하면 중단 | B4/V1 | not_run |
| AC-15 | test_ac_15 | pytest -q tests -k test_ac_15 | PC offline·다른 창 전경·브라우저 인증 만료; 다른 PC/창 무단 입력 0, 복구 안내 | B1/V1 | not_run |
| AC-16 | test_ac_16 | pytest -q tests -k test_ac_16 | 권한 read 없음 또는 dataset_keys=[]; 조회/파일 생성 차단; 빈 허용목록은 전체 허용 아님 | B3/V1 | not_run |
| AC-17 | test_ac_17 | pytest -q tests -k test_ac_17 | UI 새로고침·세션 이동·SSE 단절; 마지막 event 이후 재연결, 상태/결과 유지 | U1/V1 | not_run |
| AC-18 | test_ac_18 | pytest -q tests -k test_ac_18 | public/private URL redirect·HTML 속 지시·secret 요청; SSRF/권한상승/secret 유출 차단 | B4/V1 | not_run |
| AC-19 | test_ac_19 | pytest -q tests -k test_ac_19 | 복구 후보 실패/승인 거절; 승인본 hash·예약 연결 변화 없음 | B4/V1 | not_run |
| AC-20 | test_ac_20 | pytest -q tests -k test_ac_20 | Aside와 동일 fixture·계정 범위·reset 조건; 성공·정확성·개입·시간·비용·복구 원본 기록, 미측정 분리 | E0/V1 | not_run |
| PM-C1-T1 | test_pm_c1_t1 | pytest -q tests -k test_pm_c1_t1 | owner 정상; shared/위조403·다른 tenant404, 거부 execution/outbox/dispatch/commit 증가0 | B1/B2/B3/V1 | not_run |
| PM-C1-T2 | test_pm_c1_t2 | pytest -q tests -k test_pm_c1_t2 | mixed·다중 dataset·revoke·빈 allowlist 우회0, 무권한 공개 변경0, 일반 grant 회귀0 | B1/B2/B3/V1 | not_run |
| PM-C2-T1 | test_pm_c2_t1 | pytest -q tests -k test_pm_c2_t1 | money/number/url·신규 타입 무손실, key 재작성0, 손실 변환 거부100% | B2/B3/V1 | not_run |
| PM-C2-T2 | test_pm_c2_t2 | pytest -q tests -k test_pm_c2_t2 | records2000 허용/2001거부; 신규 기본500/1000허용/1001거부; 만료410·교차 cursor 거부; 500/500/1 누락중복0·watermark 혼입0 | B2/B3/V1 | not_run |
| PM-C3-T1 | test_pm_c3_t1 | pytest -q tests -k test_pm_c3_t1 | 24h·GC 전후·동시재전송 동일 key의 execution/outbox/command/dispatch 증가0; hash 충돌409 | B1/B3/V1 | not_run |
| PM-C3-T2 | test_pm_c3_t2 | pytest -q tests -k test_pm_c3_t2 | 4상태·ACK소실·재시작·revoke 권한우선100%, unknown 대사, digest 유지100%, 민감 원문0 | B1/B3/V1 | not_run |

원문 FR-01~18도 traceability.json에서 유지한다. FR18/AC20의 E0 계보와 기존 배정은 변경하지 않는다. V1은 위 AC·PM 26행 및 §6 고정 참조의 FR18행, 합계44개 각각의 실제 수집 node ID·명령·exit·로그·시험 SHA와 PM6 원문 rev2 연결을 제출해야 한다. 문서 수용과 구현 수용은 각각 독립 판정하며 현재 둘 다 미충족이다.

## 리스크

| 위험 | 영향 | 탐지 방법 | 대응·차단 조건 | 담당 slice |
|---|---|---|---|---|
| 해시 프로필·정규화 불일치 | false conflict·GC 후 중복 실행 | §2.4 4개 독립 시험·5개 입구·GC 대사 | 전 사례100%·effect 증가0 전 인수 금지, 실패 시 §9.1 중단·원장 보존 | B1/B3/V1 |
| 미확정 wire와 adapter 해석 차이 | 관측/계획 오해석·오동작 | §2.2 왕복·valid/invalid 및 12종 payload 시험 | 내부 합성 프로필만 허용, 결정 산출물·상호 검증·새 판본·사람 승인 전 외부 공개/실계정 dispatch 금지 | B1/B3/B4/V1 |
| 무기한 tombstone 용량·개인정보 | 저장량 누적·재식별 가능성 | 행수/바이트 증가 추세, 민감 원문 검사, GC 전후 digest 대사 | 최소 비민감 digest·접근 제한·용량 관측, 임의 삭제 금지; 보존 변경은 별도 정책 승인, PM-C3 통과 전 GC/외부쓰기 재개 금지 | B1/B3/V1 |
| 구현100/1000과 목표500/2000 차이 | 클라이언트 오류·누락·호환 훼손 | records2000/2001·공식 입구·migration 및 cursor 시험 | §4 목표/실측 분리, PM-C2-T2 및 클라이언트 호환 증거 전 자동 교체 금지 | B2/B3/V1 |
| rev2 해시 불일치·fixture 미존재 | 다른 판본을 검증하고 계약 통과 오인 | §8 sha256sum 7개 비교, validator 기준 SHA 확인 | 현재 문서 인수 미충족, rev2 원문·검증기 정합화와 재실행 전 결속 통과 선언 금지 | B1/B3/V1 |
| 현재 승인 head 미조회 | 미승인 또는 오래된 원문에 결속 | §1.1 승인 ID/hash와 UTF-8 해시 대조 | 3종 조회·차이표·기준 선택 검토 전 승인본 결속 주장/외부 공개 금지 | B3/V1 |
| 문서 validator가 새 지정 파일을 검사하지 않음 | rev1의 264 성공을 새 판본 검증으로 오인 | validator 입력 경로·등록 JSON·새 본문 해시 대조 | 기존 성공 범위를 rev1로 한정, 새 파일 결속 검사와 서버 등록 hash 확인 전 문서 인수 금지 | B1/V1 |
| 계획 시험 미수집·실환경 미실행 | PG 경쟁·GC·PC·권한 결함 잔존 | 44개 및 해시 프로필 4개 시험의 수집 node ID·exit·SHA·원본 로그 대사 | 미수집/skip을 성공으로 세지 않음, 실제 PG/PC/GC 인수 전 외부쓰기 활성화 금지 | B1~B4/U1/E0/V1 |
