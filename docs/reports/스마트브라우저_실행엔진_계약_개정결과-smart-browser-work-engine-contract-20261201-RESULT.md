# 스마트브라우저 실행 엔진 계약 개정 결과

DOC_REVISION_FILE: docs/specs/smart-browser-work-engine/스마트브라우저_공통_업무_실행_엔진_계약명세_개정안-smart-browser-work-engine-contract-20261201.md
DOC_CHANGE_SUMMARY: 멱등 요청 해시를 전체 의미 필드에 결속하고 승인 원문 3종 대조의 증거 및 미충족 차단 조건을 명시
DOC_AUTO_RESOLVE_OF: smart-browser-work-engine-contract rev=4170f6e0-f931-458c-a31f-f794e8535398 path=card

## STEP 0 기존 구현 조사 및 변경 전 사유

변경 전 상위·저장소 AGENTS.md와 기존 계약명세 두 파일, 등록 요청 JSON, schema, validator, 관련 코드 선언을 조회했다. 시작 git status --short는 비어 있었다. 대상 서버 revision 전문과 승인 head 조회 결과는 제공되지 않았으며 사용 가능한 도구에 AADS 정본 조회 도구가 없다. 저장소 기존 rev4 초안을 보존·승계하며 대상 서버 판본과 동일하다고 단정하지 않는다.

| 항목 | 분류 | 처리 |
|---|---|---|
| 기존 계약명세 두 파일·등록 요청 JSON | 유지 | key·경로·바이트 보존 |
| 새 판본 머리말·승인 결속·요청 해시 절 | 수정 | 저장소 rev4를 바탕으로 필요한 문서 개선만 반영 |
| 새 판본·이번 RESULT | 신규 | 경로 미지정이므로 기존 specs 하위에 한글 제목+동일 key로 새 파일 선정. 필수 조사·검증 보고를 위해 reports에 별도 RESULT 작성하며 기존 RESULT.md 보존. 이 사유를 새 판본 생성 전에 기록 |
| canonical_documents의 RevisionInput/create_revision_in_tx/create_revision/get_document/get_document_content 및 등록·조회·승인·archive 엔드포인트 | 유지 | 코드 정적 조사만 수행. 기존 등록·권한·교차 검수 경로 유지 |
| canonical_document_tools의 register_document/lookup_documents/review_document 및 승인 보조 함수 | 유지 | 기존 view/report_line 반환·검증 경로 유지 |
| schema의 WorkRecipe/RecipeInput/RecipeStep/resolve_inputs 및 player의 RecipePlayer/play_recipe, executor의 BrowserRecipeExecutor/execute_step | 유지 | 함수·클래스 교체 없음 |
| collection_datasets API·preflight_checker.run_preflight | 유지 | 기존 조회·실행 계약, 사전 검사 유지 |
| 기존 scheduler 및 DB 접점 | 유지 | 신규 스케줄러 없음. project_document_heads/revisions 및 기존 collection 테이블 쓰기·스키마 변경 없음 |
| contract-v1.json/traceability.json/validate_contract.py/fixtures | 유지 | rev1 증거와 구현 미완료 상태 보존 |
| 삭제 | 없음 | 호출처 영향 없음. 롤백은 이번 신규 문서 채택을 취소하고 기존 판본을 유지 |

## 변경 결과

문서 2개만 신규 작성했다. 새 판본은 기존 계약의 §3~6 권한·호환·보존·추적 정책과 §10 이력을 그대로 보존하며, 승인 결속 증거 절과 전체 의미 해시 규범을 추가했다. recipe_ref/task_intent, credential_refs, allow_partial 등 누락 가능 필드를 포함하고 기본값·정규화·scope·충돌·재전송·비밀 회전 경계를 정의했다. 기존 코드·DB·HANDOVER.md·기존 판본은 수정하지 않았다.

승인 head ID/content_hash 3종과 대상 서버 revision 전문은 확보하지 못했다. 따라서 승인 원문 결속 지적은 미해결이며 전체 검수 해소·문서 인수 완료를 주장하지 않는다. 후속 확보 증거와 차단 해제 조건을 새 판본 §1.1.1에 명시했다. 새 해시 규범의 runtime/JCS 상호 운용·PG·GC 시험은 not_run이다.

## 검증

- python3 docs/specs/smart-browser-work-engine/validate_contract.py: exit 0, TOTAL 264 checks. 기존 rev1 문서/schema/fixture 회귀만 검증하며 새 판본의 해시 규범·승인 head 결속 통과를 뜻하지 않는다.
- git diff --check: exit 0. 미추적 신규 문서는 별도 Python 검사로 확인했다.
- Python 문서 정적 검사: exit 0. 신규 2개 UTF-8·한글 H1·document_key·후행 공백·코드펜스, Request 8개 필드 포함, 대상 revision/차단 상태 명시, 기존 §3~6 및 §10 본문 일치, 기존 specs 추적 파일 HEAD 바이트 일치와 추적 파일 변경 없음 확인.
- 새 계약명세 UTF-8 SHA256: 23183d16c08e60aaa6a6f7b8139c59f715e902379fa466a982b5d15b1a21ff0e
- 구현 수용 기준의 AC/PM 시험 명령은 승계한 후속 구현 계획이다. 이번 문서 전용 변경에서 실행하거나 통과로 보고하지 않았다.

## 등록 및 실행 경계

금지된 staging/commit/push/build/deploy 명령은 실행하지 않았다. 정본 등록은 서버가 source_task_id=job_id로 수행한다. 기존 revision 수정·승인·archive 및 직접 정본 테이블 쓰기 없음. 정본 미등록(미완료), 열람 링크 미제공. handover_write 도구 미제공으로 핸드오버 DB 미기록이며 Runner의 DB upsert·재조회 대상이다.
