# 문서 저장 규칙 효력 구분 개정 결과

DOC_REVISION_FILE: docs/specs/rdoc-storage-rule/20261201_AADS_문서_저장_규칙_효력구분_개정판-rdoc-storage-rule-spec.md
DOC_CHANGE_SUMMARY: 날짜·프로젝트 접두를 유지하고 ASCII 변환 예의 효력 범위를 구분하여 반려 지적 세 항목 교정
DOC_AUTO_RESOLVE_OF: rdoc-storage-rule-spec rev=22528b6c-b9e1-48e6-95f4-0361acf2bc24 path=card

정본 미등록(미완료). 열람 링크 미제공.

## STEP 0 기존 구현 조사

수정 전 상위 및 저장소 AGENTS.md, 기존 명세·결과 문서, 관련 함수·클래스·엔드포인트·스케줄러 목록과 테스트를 확인했다. 시작 시 작업 트리는 깨끗했다. 문서 전용 지시에 따라 코드·DB는 수정하지 않았다.

| 대상 | 분류 | 조사 내용 |
|---|---|---|
| spec.md·기존 보완판·보존검증 개정판 및 기존 RESULT | 유지 | 함수·클래스·DB 실행 접점 없음. 기존 판본은 보존한다. 보존검증 판본은 원문 전체 비교와 별도 효력 우선순위 사이의 의미 구분이 부족했다. |
| 효력구분 개정판 | 신규 | 메타데이터, AC-DOC-2, 검증 설명, 규범 효력 변경 허용 목록을 보완한다. 1~16항 원문 바이트는 유지한다. |
| 이 RESULT | 신규 | 필수 조사·실제 검증·등록용 기계 판독 줄 기록. |
| app/api/canonical_documents.py | 유지 | RevisionInput·DecisionInput 등 입력 클래스, create_revision/create_revision_in_tx, 조회·content·history, approve/archive, review·goals·legacy-links·cross-review·delegation 엔드포인트 확인. project_document_heads/revisions/events/goal_links 접점을 호출·수정하지 않았다. |
| app/services/rdoc_registration_metrics.py | 유지 | tenant 검증, collection_quality, classify_new_files, registration_state, build_daily_a/b, coverage_report, 이력 수집, upsert_rows 확인. DB 쓰기 실행 없음. |
| scripts/rdoc_registration_collect.py | 유지 | _connect/_trusted_tenant, collect/report/main, origin 조회 접점 확인. 실행하지 않음. |
| 일일 등록률 timer | 유지 | OnCalendar 00:20 Asia/Seoul, Persistent=false. 변경 없음. |
| tests/unit/test_rdoc_docs.py | 유지 | 기존 문서·해시·키 검사. 새 파일의 보존은 문서 내 Python 명령으로 별도 확인. |

변경 전 범위 판단: 새 판본 경로가 지정되지 않아 기존 디렉터리에 한글 제목과 동일 document_key를 붙인 새 명세를 선택했다. 별도 RESULT는 필수 조사·검증 보고를 위해 추가하며 기존 결과 파일을 덮어쓰지 않는다. 삭제 대상과 호출처 영향은 없다. 새 판본을 승인하지 않으면 기존 승인본이 유지된다.

## 변경 내용

원문 바이트 보존을 규범 효력 불변으로 해석하지 않도록 수정했다. N-1은 2·5·15.3항의 명명, N-2는 3항 4번·15.3항의 갱신, N-3은 3·5·15.5항의 등록 주체를 명시한다. 승인 전 초안임을 유지하며 다른 계약·UI QA·M5 조건은 변경하지 않는다. 대상 DB revision 전문과 저장소 본문의 동일성은 미확인으로 남겼다.

## 자동 재작업 지적별 처리

출발 커밋 8f8f384f76d5faaccea4e7b1e1544b2012dad2a1의 두 문서를 git show로 읽어 깨끗한 origin/main 기준 작업 트리에 이어서 반영했다. 기존 구현을 다시 작성하지 않았다.

1. N-1: ASCII 제목 제한만 한글 제목으로 대체하며 YYYYMMDD_{PROJECT}_ 형식을 유지하도록 교정했다. .claude/rules/flow-rules.md의 L1 R-DOC 파일명 규칙 완화 문장을 제거했다.
2. 새 판본에 20261201_AADS_ 접두를 붙이고 문서 내 검증 스크립트의 new 경로와 DOC_REVISION_FILE을 일치시켰다. 이 RESULT도 같은 날짜·프로젝트 접두 형식으로 추가했다. 반려 산출물의 접두 없는 두 경로는 현재 HEAD에 없으므로 삭제·기존 판본 개명은 없다. 호출처 영향은 없고 제출 철회로 롤백할 수 있다.
3. N-1 영향 조항에 15.3 새 head 변환 예를 명시했다. ASCII 예는 과거 ASCII 파일명에만 적용하고 한글 파일명에는 적용하지 않는다. 새 head는 15.1에 맞는 영문 키를 명시하고 기존 head는 15.2의 키 보존을 따른다. 보존 원문은 변경하지 않았다.

변경 전 범위 판단: 지적 2가 요구한 새 명세 경로와 필수 RESULT만 추가한다. 별도 코드·검증 스크립트 파일은 변경하지 않고 기존 문서 내부 검증 명령의 경로만 수정한다. 함수·클래스·엔드포인트·스케줄러·DB 접점은 위 표대로 전부 유지한다. _todo 디렉터리는 없어 관련 TPP를 확인할 수 없었다.

## 실제 검증 결과

- 새 판본의 검증 명령 절에 있는 Python 보존 검사를 실제 실행: exit 0. 기준 커밋 대비 기존 두 파일 불변, 1~16항 전체 일치, 15·16항 하위 절 12개 변경 주입 탐지, 단일 H1·후행 공백 검사 통과.
- 보존 본문 SHA-256: 8e240d29f6741df1c8bb4ef8e1663dcdcc4a7c81c22acbdebf5b56658dfb192e.
- 추가 Python 검사: exit 0. 반려 출발 커밋 대비 1~16항 일치, 기존 디렉터리의 기존 문서 전부 HEAD와 바이트 일치, N-1의 접두 유지·15.3 영향 범위·한글 파일명 변환 제외 및 검증 경로 확인.
- 단위 테스트 래퍼 실제 실행: exit 2(unavailable). 샌드박스 안 docker 불가 — 러너 본체 게이트에 위임. 통과나 실패로 판정하지 않는다.
- git diff --check: exit 0. 신규 파일은 별도 Python 후행 공백 검사도 수행했다.

문서 2개만 추가했다. 코드·DB·HANDOVER.md 수정과 commit·push·승인·archive는 수행하지 않았다. 서버가 source_task_id=job_id로 정본을 등록한다. 정본 미등록(미완료). 열람 링크 미제공.
