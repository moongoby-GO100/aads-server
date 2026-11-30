# 목업 필수 제출·승인 — 설계 명세 개정안
- 프로젝트: AADS · 작성일: 2026-11-30 · 상태: 새 판본 등록용 초안
- 개정 대상 revision_id: ad25f7b9-53fd-4bda-ba59-0f05645acbcd
- 기준 자료: 저장소 spec.md(2.0.0). 대상 정본 본문은 조회 불가하여 동일 본문임을 검증하지 못했다. 서버는 등록 전 대상 판본과 대조하고 차이가 있으면 검토 대상으로 남긴다. 새 version·generation은 서버가 현재 head를 조회해 결정하며 추정하지 않는다.
- 변경 사유: 완료·수용 기준 신설과 예외 계약의 멱등 재전송·세대 비교 순서 명확화. 기존 key·원본 경로·기존 판본·승인 포인터는 유지한다.
- 상태: 검토용 초안(draft). 문서 작성 지시는 승인됐지만 이 설계·시안의 구현 승인은 아직 없다. 기존 승인본 지정은 바꾸지 않았다.
- 상위 목표: 0361c451-cc03-4bd1-a423-76051b0546b2 (기존 R-DOC 목표, 조회 확인)
- 근거: CEO의 “화면 구현이 필요한 기획·설계·PRD는 목업까지, 기존 화면 수정은 전후 페이지까지 보고” 지시.
- 이 패키지는 R-DOC의 목업 제출·승인 기능에 대한 독립 승인 단위다. 기존 저장 규칙 문서를 복제하거나 기존 document_key/승인본을 교체하지 않는다.

- document_key: rdoc-mockup-review-spec
- 연결: [기획](../../plans/20261003_AADS_RDOC_MOCKUP_REVIEW_PLAN.md), [PRD](../../prd/20261003_AADS_RDOC_MOCKUP_REVIEW_PRD.md), [v2 검증 기록](VERIFICATION-v2.md)
- 아래 API·DB·상태·게이트는 신규 설계다. 실제 존재하는 기능은 “현재 기반”에만 적는다.

## 목표
- 화면 구현이 필요한 기획·설계·PRD는 실제로 열리는 목업까지, 기존 화면 수정은 변경 전후 페이지까지 채팅에서 보고하고, 대표님이 확인·승인한 동일 버전(review_id·screen_id·revision·해시)만 구현에 쓰이게 한다.
- 대표님은 문서와 시안을 한 채팅 화면에서 보고 승인하거나 수정 요청한다. PM은 화면 목록과 제출 누락을 확인하고, 디자이너·개발자는 어떤 버전으로 만들지 확인하며, QA는 승인 시안과 구현 화면의 차이를 검증한다.
- 이 명세는 위 목표를 이루기 위한 불변 패키지 계약, 상태 전이, 예외 계약, 실행 경로별 강제, 롤아웃·롤백을 정한다. 문서 승인·목업 승인·착수 승인·배포 승인은 서로 분리한다.

## 이전 설계 본문 해석 범위
이하 기존 절의 “이번 턴”, “실재 확인”, “조회 확인”, 등록·검증 기록과 URL은 2026-10-03 저장소 원문에서 보존한 과거 기록이다. 이번 작업의 운영 검증 또는 대상 정본 판본 확인을 뜻하지 않는다. 현재 저장소에는 mockup_review_service와 API·마이그레이션이 존재한다. 기존 신규 제안은 설계 이력으로 읽으며 이번 개정은 런타임 구현을 변경하지 않는다.

## 현재 기반과 확장 경계
app/api/canonical_documents.py는 문서 revision, expected_generation, tenant/project 권한, approve/review와 감사 이벤트를 지원한다. 이를 문서 참조와 권한 모델의 기반으로 재사용한다. design_modifications.py의 상태 문자열 approved 존재만으로 목업 승인 전이를 구현했다고 판단하지 않는다.
기존 canonical_gate의 shadow/enforce 파싱은 신규 강제 게이트 대체물이 아니다. 별도 검증 서비스와 실행 진입점 연결, 실패 차단 검증이 필요하다.
AAG 최신 snapshot/coverage는 이번에 검증하지 않았다. 구현 전 현재 SHA 기준 대조를 요구하며 “AAG 통과”로 표기하지 않는다.

## 화면과 조작
**주 경로(v2): MR-C1 채팅 메시지 목업 카드 → 같은 채팅 아티팩트 패널**(아래 §채팅 중심 검토 경로). 아래 MR-01 은 확대·공유용 보조 경로다.
MR-01 /design/reviews/{review_id} 신규 페이지(보조): 상단에는 프로젝트·화면명·revision·검토 상태, 본문에는 전체 목업/변경 전후 비교·모바일 보기·변경점, 옆에는 연결 문서·제출 조건·의견·승인/수정 버튼을 둔다.
초기 진입은 해당 검토 본문이다. 관리자 설정 메뉴로 먼저 보내지 않는다. 모바일은 단일 열과 넓은 버튼, 키보드 포커스와 오류 알림을 제공한다.
v1 시안(별도 페이지 중심, 보존): https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v1/index.html
v2 시안(채팅 중심): https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v2/index.html
데모에는 synthetic 예시 내용만 포함하며 승인 저장과 네트워크 요청은 하지 않는다. 클릭해도 운영 승인되지 않음을 상단/완료 표시 모두에 쓴다.

## 불변 패키지 계약
- scope: tenant_id, project, goal_id, review_id, change_type, screens[].screen_id/route/requirement_ids.
- 문서 참조: plan/prd/spec 각각 document_key + revision_id + content_hash. 역할상 불필요한 문서는 사유와 승인된 면제 정책 참조.
- assets[]: asset_id, immutable_uri, sha256, byte_size, mime, screen_id, phase(before/mockup/implemented), viewport, fixture_id, state, captured_at(KST 표시), capture_source, redaction_status.
- mockup_revision: 단조 증가 revision, parent_revision_id, manifest_hash, design_tokens_version, source_sha(있을 때), created_by/at.
- evidence[]: 브라우저 캡처/스냅샷, 로그인 사용 여부(비밀값 제외), route, 성공/실패, fallback HTTP/API/process 결과.
- submit의 manifest_hash는 서버가 정규화한 manifest와 실제 asset bytes의 해시로 계산한다. 클라이언트가 보낸 해시만 신뢰하지 않는다.
- 승인 아티팩트는 덮어쓰기 불가. 최신 링크는 탐색용이며 승인 기록에는 불변 revision URL만 저장한다. 모든 자식 파일/CSS/JS/이미지 해시까지 포함해 HTML만 고정하는 우회 방지.
- 비공개 실운영 캡처에는 개인정보를 마스킹하고 테넌트 권한을 적용한다. 불특정 공개 파일 경로로 올리지 않는다. 파일 fetch는 허용된 내부 객체 저장소만, 임의 URL SSRF 차단.

## 상태 전이
draft → review_ready: 필수 증거·문서 참조 검사 통과. draft 자체 저장은 허용한다.
review_ready → changes_requested: 승인권자 사유·대상 화면·revision 기록.
changes_requested → revising(수정중) → 새 draft revision → review_ready: 수정 항목 결과 보고 후 재제출; 과거 revision 불변. revising 은 change_request 단위 진행 표시이며 승인 상태가 아니다.
review_ready → approved: 승인권한 + 최신 generation + 문서/asset hash 일치 + 최종 확인. 같은 idempotency_key 재요청은 같은 결과.
approved → revoked: 권한 있는 명시 회수와 사유. 이력 보존. 구현 전 재검증 실패.
blocked_evidence/stale_revision/unauthorized/error는 표시·판정 결과이며 감사 상태와 분리한다.
새 초안은 이전 승인 이력을 삭제하지 않는다. 기존 승인본에 이미 고정된 작업은 자동으로 새 초안으로 이동하지 않는다. 동일 변경건의 수정 요청/회수 시 미실행 작업을 보류하고, 이미 실행 중인 작업은 체크포인트에서 정지/재검토한다. 임의 프로세스 kill은 하지 않는다.

## 채팅 중심 검토 경로 (v2)
### 고정 식별자
카드·패널·수정 요청·승인 요청은 모두 message_id, artifact_id, review_id, screen_id, revision, manifest/아티팩트 해시를 함께 싣는다. 사용자에게는 카드 머리에 같은 값을 표기한다(해시는 앞 12자 이상). 이 값이 하나라도 다르면 같은 대상으로 보지 않는다.

### 카드와 패널
- 카드: 화면명·revision·판정(검토 가능/증거 부족)·미승인 표시·“패널에서 열기”·(새 버전이 있으면) “v1/v2 비교”.
- 패널: 같은 채팅 아티팩트 패널(html_preview). 탭은 미리보기·비교·변경점. 구버전을 열면 “구버전 열람 중”과 최신 버전 이동을 항상 표시한다. 모바일은 같은 대화 문맥의 전체화면 패널이며 “대화로” 복귀 버튼을 둔다(대화 밖 별도 이동 아님).
- 패널의 정적 HTML 은 iframe sandbox="" + CSP script-src 'none' 안에서만 그려진다(현행 ChatArtifactPanel.tsx:2621-2622, htmlPolicy.ts). 따라서 패널 내용은 읽기 전용 문서이고 상호작용은 신뢰 영역이 맡는다.

### 신뢰 영역(승인 버튼 위치)
최종 승인·수정 요청 버튼은 **iframe 밖** 채팅 UI/서버 렌더 영역에 둔다. 이 영역은 승인 대상(review_id·screen_id·revision·해시)을 서버 값으로 직접 표시하고, 승인 요청은 서버가 revision·manifest_hash·expected_generation 을 재검증한다. HTML 안의 버튼·링크·postMessage 는 승인 근거가 아니다. sandbox 속성·CSP 를 완화하지 않으며(allow-scripts/allow-same-origin 금지) 승인 UI 구현을 위해 HTML 신뢰 범위를 넓히지 않는다.

### “방금 것 수정” 대상 결정
1. 답장(reply_to_id)으로 가리킨 카드, 없으면 현재 패널에서 선택·열람 중인 아티팩트를 대상으로 한다.
2. 그 문맥이 없고 같은 세션에 후보가 둘 이상이면 버전 선택을 **한 번만** 묻는다. 선택 결과는 해당 change_request 에 고정되어 같은 질문을 반복하지 않는다.
3. 후보 범위는 같은 세션·같은 review 로 한정한다. 다른 세션이나 다른 screen_id 는 “최신이라서”라는 이유로 선택하지 않는다.
4. 후보가 없으면 접수하지 않고 거절 사유를 표시한다.

### 수정 요청 기록과 흐름
- 기록: change_request_id, source_message_id(요청 메시지), base_revision, 대상 review_id/screen_id, 요청 본문, idempotency_key, 접수 시각(서버). 수정 요청은 **승인이 아니며 구현 명령이 아니다**.
- 흐름: 접수(원본 보존) → 수정중 → 새 불변 revision 생성 → 요청별 “반영/미반영+사유” 보고 → v1↔v2 전후 비교 → 재검토 요청. 새 revision 은 미승인이며 이전 승인을 승계하지 않는다.
- 같은 변경건 영향: 새 revision 이 생기면 그 변경건의 미실행 구현 작업은 보류, 실행 중 작업은 영향·체크포인트 재검토. 프로세스 kill/restart 는 하지 않는다. 승인된 번들 자체는 새 revision 이 승인되기 전까지 바뀌지 않는다.

## 예외 계약 (v2)
공통 규칙(목업 검토 상태를 바꾸는 쓰기): idempotency_key와 expected_generation을 필수로 받는다. 생성은 expected_generation=0, 기존 head는 현재 generation과 일치해야 새 변경을 반영한다. 조회·순수 검증과 알림 읽음 처리를 이 상태 변경 계약과 혼동하지 않는다.

처리 순서는 권한·tenant/project 확인 → head 잠금 → 동일 키의 저장 결과 조회 → 신규 요청의 generation 검사 → 검증·원자적 저장이다. 같은 범위(head, 키)의 동일 action·동일 요청 해시는 현재 generation이 달라졌어도 저장 응답만 재생하며 generation·revision·승인 이벤트 증가량은 모두 0이다. 같은 키로 다른 action/본문을 보내면 409 idempotency_key_conflict, 변경량 0이다. 재전송 조회는 쓰기 재실행이 아니므로 세대 일치 조건의 예외가 아니다. 새 키의 오래된 generation은 409로 거절하고 최신 참조를 반환한다. 권한 없는 사용자는 저장 응답도 조회할 수 없다.

예외 표의 대기열·보관은 최신 포인터 갱신 권한을 주지 않는다. 대기 작업은 최신 head를 재조회하고 새 입력·키·generation으로 제출한다. 구버전 결과 보관도 별도 멱등 보관 계약으로 처리하며 최신 승인 포인터를 변경하지 않는다. 타임아웃으로 저장 여부가 불명확하면 같은 키·원래 입력으로 재조회/재시도하고 새 키로 중복 승인하지 않는다.
| 상황 | 계약 | 사용자 표시 |
|---|---|---|
| 생성 중 추가 요청 | 진행 중 작업의 입력 집합은 접수 시점에 고정. 새 요청은 새 change_request_id 로 대기열에 들어가고 완료 뒤 base_revision 을 최신으로 재계산 | “대기” 표시, 사용자 확인은 한 번 |
| 완료 직후 추가 요청 | head.generation 을 비교해 최신 기준이면 즉시 접수 | 접수 카드 |
| 오래된 카드로 승인 | revision·manifest_hash·expected_generation 중 하나라도 다르면 409 stale_revision, 승인 이벤트 0건 | 거절 + 최신 버전 열기 |
| 중복 전송 | 같은 change_request_id/idempotency_key 는 같은 결과를 반환, 새 revision·이벤트 증가 0 | “이미 접수됨” |
| 연속 요청 | source_message 서버 순서로 정렬(서버 시각 + message id). 같은 base 충돌은 순서대로 한 revision 으로 묶거나 다음 revision 으로 넘김 | 요청별 처리 결과 |
| 세션 재진입·재연결 | head 를 다시 조회, 대상 선택·미전송 입력 복원, 승인 상태는 서버 기준 | 복구 안내 |
| 승인 저장 실패 | 서버에 기록이 없음을 확인한 뒤 같은 idempotency_key 로 재시도, 중복 이벤트 금지. 실패 중에는 승인됨을 표시하지 않음 | 오류 + 입력·대상 유지 |
| 늦게 도착한 구버전 결과 | 결과의 generation 이 head 보다 낮으면 최신 포인터를 덮어쓰지 않고 보관만 | “덮어쓰지 않음” |
| 승인된 작업 진행 중 같은 변경건 수정 | 미실행 보류, 실행 중은 체크포인트 영향 재검토, kill/restart 금지 | 보류/재검토 표시 |

## 재사용 진입점(실재 확인, 이번에 구현하지 않음)
| 용도 | 위치 |
|---|---|
| 답장 대상·멱등 키 전송 필드 | aads-server app/models/chat.py:128-129 (reply_to_id, idempotency_key ≤64) |
| 채팅 아티팩트 조회·저장 | app/routers/chat.py:4590 GET /chat/artifacts, app/services/chat_service.py:11106 INSERT INTO chat_artifacts, :16248 list_artifacts |
| 패널 렌더·샌드박스 | aads-dashboard src/app/chat/ChatArtifactPanel.tsx:2621-2622, src/features/chat/rendering/htmlPolicy.ts(staticArtifactHtml, CSP), src/hooks/useArtifactPanel.ts |
| 문서 정본(버전·동시성) | app/api/canonical_documents.py (expected_generation, idempotency_key, content_hash) |
이 진입점은 위치 확인만 했고 운영 기능으로 구현하지 않았다. 문서 저장 규칙(R-DOC)은 복제하지 않고 기존 정본 문서를 따른다.

## 문서 의무·시연·운영 강제의 구분
- 문서 의무: 이 plan/prd/spec 이 요구하는 제출 규칙.
- 시연: mockup-v2.html(동작 데모), artifact-v2.html(정적 문서). 저장·네트워크·운영 승인 없음.
- 운영 강제: 서버 승인 게이트·실행 직전 검증·채팅 UI 변경. **이번에 구현하지 않았다.**

## 제안 API와 저장
기존 정본 API와 별도로 /api/v1/projects/{project}/mockup-reviews 경로를 제안한다.
| Method/하위 경로 | 계약 | 거절 |
|---|---|---|
| POST / | 초안 생성, goal/doc references, scope, idempotency_key, expected_generation=0 | 403 scope |
| POST /{id}/revisions | 불변 manifest + expected_generation + idempotency_key | 409 conflict |
| POST /{id}/submit | 전 화면·상태 증거 검사, idempotency_key, expected_generation | 422 missing_artifacts |
| GET /{id} | 최신 초안·승인본·변경점·미해결 의견 | 403 scope |
| POST /{id}/changes | revision(base_revision) + comment + source_message_id + change_request_id + idempotency_key + expected_generation | 422 empty_comment / 409 stale |
| POST /{id}/approve | revision + manifest_hash + expected_generation + idempotency_key | 409 stale_revision |
| POST /{id}/revoke | approval_id + reason + expected_generation + idempotency_key | 403/409 |
| POST /{id}/verify | task scope·승인 번들 대조(내부 실행 권한) | 409 approval_required |

제안 테이블: mockup_review_heads, mockup_review_revisions, mockup_review_events, mockup_review_task_bindings. tenant/project 복합 외래키·중복 키·리비전 불변 제약 적용. 승인 저장은 head FOR UPDATE → generation 검사 → 서버 해시 검사 → 승인 이벤트/포인터/증가를 단일 트랜잭션으로 처리한다.
게이트 검증 증표는 짧은 유효기간과 approval generation을 갖고 실행 직전 재확인한다. DB 불가 시 affected UI task만 fail-closed; 전체 조회·운영 API를 중단하지 않는다.
이는 테이블을 생성하라는 실행 지시가 아니다. 기존 스키마·AAG 대조 후 마이그레이션을 별도 구현한다.

## 실행 경로별 강제
- 채팅: UI 작업 보고 필수 필드 검사, 미첨부면 검토 준비 미완료 표시. L1 규칙은 보조이며 서버 게이트와 구분.
- Runner: submit + worker 실행 직전 승인 번들 검증. pending 코드가 새 버전을 사용하면 재승인 요구.
- CLI/직접 작업: 공용 실행 명령과 CI에서 동일 검증. 임의 root 파일 쓰기까지 막는 보안 경계라고 주장하지 않는다.
- 정본 등록: 초안 저장을 차단하지 않는다. approved_ready/구현 착수와 혼동 금지.
- QA/배포: 구현 화면 비교 합격과 코드/배포 승인 별개. API 200은 시각 합격이 아니다.

## 보고 템플릿과 증거
필수 보고 순서: 판정(검토 가능/증거 부족) → 문서 3종 링크/키/리비전 → 화면 목록 → 신규 전체 목업 또는 실제 Before/After → 미리보기 → 변경점 → 승인 대상 정확한 버전 → 검증/미검증 → 요청 결정.
신규는 Before=해당 없음/신규 사유. 기존은 Before 출처·route·viewport·실측 KST가 반드시 있어야 한다. 캡처 실패 시 HTTP→API health→프로세스 순 폴백을 보고하되 시각 검수 미완료는 해제하지 않는다.
문서 등록·UI 승인·구현·배포 상태를 구분한다. 이 패키지 자체도 미리보기·데스크톱/모바일 캡처·manifest·동작 검증을 함께 제공해야 제출 완료다.

## 롤아웃·롤백
이번 턴: 문서 3종 v2 초안과 v2 시안 등록/검증만. mockup은 화면 설계 산출물이며 실제 승인 API가 아니다. 기존 승인본 지정은 변경하지 않는다.
구현 후: 대상 프로젝트에서 shadow 증거 수집 → 거절 시나리오 검증 → 명시 승인된 범위에서 enforcement 활성화. 전 세션 반영은 provenance와 진입점 통합 테스트로 입증한다.
API 릴리스는 기존 bluegreen 계약을 따른다. 롤백은 운영 라우팅 복귀, 신규 gate mode 복구 및 승인 대상 UI 작업 보류; 감사 데이터는 삭제하지 않는다. 문서 롤백은 새 revision으로 복원하며 기존 승인본 유지.


## 리스크
이 명세의 예외 계약·실행 경로별 강제·롤아웃·롤백 관점에서 정리한 위험이며, 상위 기획의 리스크 절과 같은 범위다. 새 수치는 정하지 않았고 측정되지 않은 값은 "[미측정] — 대표님 결정"으로 둔다.
| 구분 | 내용 | 대응(이 명세의 해당 절) |
|---|---|---|
| 오차단 | 목업이 필요 없는 backend-only 변경이나 이미 승인된 범위의 작업을 UI 변경으로 분류해 막는다. | 분류 근거(PM 기록)를 남기고 막힌 사유와 해제 경로를 보인다. 오차단은 기록해 집계한다. 오차단률 상한은 [미측정] — 대표님 결정. |
| 누락 | UI 변경이 backend-only 로 분류되거나, 다른 revision 의 승인으로 통과한다. 늦게 도착한 구버전 결과가 최신 포인터를 덮어쓴다. | 승인은 revision·manifest_hash·expected_generation 이 모두 일치할 때만 유효하고, 다르면 409 stale_revision 으로 승인 이벤트 0건이다. 구버전 결과는 보관만 한다. 불확실하면 UI 필요로 분류한다. 채팅·Runner·CLI·QA 경로별 강제로 우회 경로를 줄이며, root 파일 쓰기까지 막는 보안 경계라고 주장하지 않는다. |
| 중복·경합 | 중복 전송이나 타임아웃으로 승인이 중복 기록되거나 저장 여부가 불명확해진다. | idempotency_key 와 expected_generation 을 필수로 받고, 같은 키·같은 요청은 저장 응답만 재생한다. 같은 키에 다른 본문은 409 idempotency_key_conflict 로 변경량 0이다. |
| 게이트 장애 | 게이트 서비스·DB 오류로 판정이 불가능하다. | shadow 증거 수집 뒤 승인된 범위에서만 enforcement 를 켠다. 강제 단계의 fail-open/fail-closed 는 [미측정] — 대표님 결정. 장애 구간의 통과·차단 건은 사후 검토 목록에 올린다. |
| 승인 지연 | 대표님 확인이 늦어 착수가 밀린다. | 대기 카드를 채팅에 유지하고 대기 시간을 기록한다. 지연 허용 한도와 긴급 예외 절차는 [미측정] — 대표님 결정. 포괄적 "진행"을 승인으로 추정하지 않는다. |
| 롤백 | 롤백 중 승인 기록이 사라지거나 되돌린 구간의 UI 작업이 미검증으로 남는다. | 롤백은 운영 라우팅 복귀와 gate mode 복구이며 감사 데이터는 삭제하지 않는다. 문서 롤백은 새 revision 으로 복원하고 기존 승인본을 유지한다. 되돌린 구간 작업은 승인 목업과 사후 대조한다. |

## 검토 패키지 v1
- [클릭 가능한 목업](https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v1/index.html) · [데스크톱 전체 캡처](https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v1/evidence-v1/desktop.png) · [모바일 전체 캡처](https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v1/evidence-v1/mobile.png)
- 원본 HTML: `docs/specs/rdoc-mockup-review/mockup-v1.html`. 게시 사본은 같은 바이트로 보존하고 manifest로 대조한다.
- 시연 승인과 실제 승인은 분리한다. 이 문서와 시안은 초안이며 승인본 자동 지정·운영 강제 게이트 활성화를 수행하지 않았다.

## 검토 패키지 v2 (채팅 중심 개정)
- 동작 시안(별도 페이지, 보조): https://aads.newtalk.kr/screenshots/rdoc-mockup-review-v2/index.html · 원본 `mockup-v2.html`
- 채팅 아티팩트용 정적 문서(CSS 전용): `artifact-v2.html` (src: `artifact-v2.src.html`, 생성기: `build_v2.py`)
- 증거: `evidence-v2/` — 데스크톱 1440×900·모바일 390×844 흐름 캡처, 패널 렌더 캡처, 실제 /chat Before 시도(로그인 화면 이동 → blocked_evidence) 캡처, verification-v2.json. 요약은 `VERIFICATION-v2.md`, 해시는 `manifest-v2.json`.
- 실제 /chat Before 는 마스킹된 로그인 세션이 없어 확보하지 못했다(blocked_evidence). 합성 화면을 Before 로 표기하지 않는다.
- v1 패키지는 변경하지 않았다. 공통 HANDOVER.md·docs/HANDOVER.md 는 runner-ff043498 완료 전이라 수정하지 않았고, 기록은 HANDOVER-v2.md 와 DB 핸드오버에 있다.

## 완료·수용 기준
이 절은 설계의 합격 판정 계약이다. 문서 보완 완료와 기능 구현 합격은 별도 판정한다. 아래 테스트 명령을 문서에 적었다는 이유로 실행·통과로 간주하지 않는다.

| 기준 | 실행·확인 방법 | 수치와 합격 조건 |
|---|---|---|
| AC-01 제출 증거 | `python3 -m pytest -q tests/unit/test_mockup_reviews.py` | 실패 0, 모든 대상 화면의 desktop/mobile 및 필수 상태 증거 또는 승인된 면제 사유 존재. 기존 화면 Before 누락·해시 위조·마스킹 미완료는 제출 거절 |
| AC-02 멱등·세대 | `python3 -m pytest -q tests/integration/test_mockup_reviews_postgres.py`의 replay/concurrent/exception/retry 테스트 | 동일 요청 2회 결과 동일, 재전송 revision/승인 이벤트/generation 증가 0. 같은 generation의 신규 동시 승인 2건 중 성공 1건, 다른 1건 409. 같은 키 다른 본문 409, 추가 변경 0 |
| AC-03 원자성·불변성 | 같은 통합 파일의 audit_is_atomic/new_revision/tampering 테스트 | 승인 저장 실패 시 이벤트·포인터·generation 변경 0. 새 판본 승인 승계 0, 과거 bytes 변경 0. 승인 후 자산 변조 시 실행 허용 0 |
| AC-04 권한·실행 | 같은 통합 파일의 permissions/verify_binds_tasks 테스트와 `python3 -m pytest -q tests/unit/test_mockup_execution_gate.py` | 다른 tenant/project 접근 허용 0. 회수·수정 대상 미실행 작업 실행 0. DB 불가 시 영향 UI 작업은 차단 |
| AC-05 화면 검수 | 검토자가 1440×900, 390×844에서 카드→패널→수정→비교→재검토 흐름 확인 | 두 viewport 모두 대상 revision·해시 앞 12자 이상 표시. 구버전 승인 성공 0, iframe 내부 승인 권한 0. 저장 실패 중 승인됨 표시 0 |
| AC-06 재접속·연속 요청 | 세션 복귀 및 요청 2건 연속 입력 후 head·요청별 결과 대조 | 대상 오선택 0, 요청 유실 0, 재접수 중복 이벤트 0. 미전송 입력 복원, 최신 포인터 구버전 덮어쓰기 0 |

기능 합격에는 AC-01~06 전부의 증거가 필요하다. 통합 테스트는 격리된 PostgreSQL에서 수행하며 운영 DB를 사용하지 않는다. skip·수집 실패·환경 unavailable은 미검증이고 합격으로 세지 않는다. 기록 항목은 실행 명령, SHA, 환경, 종료 코드, passed/failed/skipped 수, 관측한 전후 generation·revision·이벤트 수와 화면 캡처다. 미충족 항목이 하나라도 있으면 기능 합격을 보류한다.

문서 보완 완료는 기존 본문 보존, 예외 처리 순서·적용 범위 명시, AC-01~06 및 명령·수치·미검증 처리 명시를 로컬 문서 검사로 확인한다. 등록 완료는 서버가 source_task_id=job_id로 같은 document_key의 새 판본을 등록하고 view/report_line을 반환해야 한다. 직접 정본 테이블 쓰기·기존 판본 수정·승인·archive는 수행하지 않는다. 새 판본은 승인 전 효력이 없으며 채택하지 않으면 기존 판본이 유지된다.
