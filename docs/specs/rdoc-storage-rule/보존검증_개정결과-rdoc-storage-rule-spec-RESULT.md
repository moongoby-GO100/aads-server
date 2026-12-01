# 문서 저장 규칙 보존 검증 개정 결과

DOC_REVISION_FILE: docs/specs/rdoc-storage-rule/문서_저장_규칙_보존검증_개정판-rdoc-storage-rule-spec.md
DOC_CHANGE_SUMMARY: 보존 비교에서 누락된 15·16항 전체와 하위 절을 포함하도록 검증 절차를 보완한 새 판본 작성
DOC_AUTO_RESOLVE_OF: rdoc-storage-rule-spec rev=95385f6d-1db0-4e1f-8833-d69e5bb91770 path=card

정본 미등록(미완료). 열람 링크 미제공.

## STEP 0 기존 구현 조사 및 변경 전 범위 판단

작업 시작 시 git status는 깨끗했다. 상위·저장소 AGENTS.md와 기존 문서·검증 코드의 접점을 먼저 확인했다. 구체 작업 범위인 문서만 수정 조건을 적용한다.

| 대상 | 분류 | 확인한 접점과 처리 |
|---|---|---|
| spec.md 및 기존 한글 보완판 | 유지 | 함수·클래스·스케줄러 없음. 기존 1~16항 및 경로를 변경하지 않는다. 기존 보완판 검증이 15·16항을 통째로 제외하는 것을 확인했다. |
| 새 보존검증 개정판 | 신규 | 기존 보완판을 복사하고 개정 메타데이터·보존 검증 절만 보완한다. 같은 document_key를 유지한다. |
| 이 결과 문서 | 신규 | 사전 조사·검증 결과·등록용 기계 판독 줄을 기록한다. 기존 RESULT 문서는 보존한다. |
| app/api/canonical_documents.py | 유지 | RevisionInput·DecisionInput 등 입력 클래스, create_revision/create_revision_in_tx, get_document/get_document_content/document_history, approve_document/archive_document, review·goals·legacy-links·cross-review 엔드포인트 확인. project_document_heads/revisions/events/goal_links DB 접점은 호출·수정하지 않는다. |
| app/services/rdoc_registration_metrics.py | 유지 | tenant 검증, collection_quality, classify_new_files, registration_state, build_daily_a/b, coverage_report, 이력 수집 및 upsert_rows 함수 확인. 계산·DB 쓰기 변경 없음. |
| scripts/rdoc_registration_collect.py | 유지 | _connect/_trusted_tenant, collect/report/main과 origin 조회 접점 확인. 실행·변경 없음. |
| 일일 등록률 timer | 유지 | OnCalendar 00:20 Asia/Seoul, Persistent=false 확인. 스케줄러 변경 없음. |
| tests/unit/test_rdoc_docs.py | 유지 | 기존 파일의 버전·해시·키 검사. 새 판본의 전체 보존은 문서 내 재현 명령으로 별도 검증한다. |

삭제 없음. 호출처 영향 없음. 새 판본을 승인하지 않으면 기존 승인본은 유지된다. 롤백을 위한 기존 판본 수정·archive·DB 쓰기는 하지 않는다.

변경 전 사유: 지시서에 새 파일 경로가 없으므로 기존 디렉터리 안에 한글 제목과 동일 document_key를 붙인 새 문서 및 결과 문서를 추가한다. 코드·DB·HANDOVER.md와 기존 결과 파일은 변경하지 않는다.

## 검증 결과

- 새 판본의 검증 명령 절에 수록된 Python 명령을 실제 추출·실행: exit 0. 기존 spec.md와 기존 한글 보완판이 기준 커밋과 바이트 일치. 새 판본 1~16항 전체 일치, 15.1~15.6·16.1~16.6 하위 절 12개 변경 주입 모두 탐지. 단일 H1 및 새 판본 후행 공백 없음 확인.
- 보존 본문 SHA-256: 8e240d29f6741df1c8bb4ef8e1663dcdcc4a7c81c22acbdebf5b56658dfb192e.
- 단위 테스트 실행: bash scripts/run_unit_tests.sh tests/unit/test_rdoc_docs.py → exit 2(unavailable). 샌드박스 안 docker 불가 — 러너 본체 게이트에 위임. 통과·실패로 적지 않는다.
- git diff --check: exit 0. 미추적 신규 문서의 공백은 별도 Python 검사로 확인한다.

## 결과 및 제한

문서 2개만 신규 작성했다. 기존 판본의 계약을 바꾸지 않고 비교 제외 목록을 없앴다. 메타데이터·검증 절을 제외한 기존 보완판의 본문은 모두 보존한다. 대상 DB revision 전문 미제공으로 해당 판본과 저장소 원문의 동일성은 미확인이다. 서버 등록·검수 시 대조가 남아 있으며 자동 검수 통과를 주장하지 않는다.

정본 등록은 서버가 source_task_id=job_id로 수행한다. 정본 테이블 직접 쓰기·기존 판본 수정·승인·archive, 코드·DB·HANDOVER.md 수정, commit·push는 수행하지 않았다. 등록 결과의 view/report_line을 받지 못했다. 정본 미등록(미완료), 열람 링크 미제공.
