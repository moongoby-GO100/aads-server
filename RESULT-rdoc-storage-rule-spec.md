# 문서 저장 규칙 명세 보완 작업 결과

DOC_REVISION_FILE: docs/specs/rdoc-storage-rule/문서 저장 규칙 명세 보완판_rdoc-storage-rule-spec.md
DOC_CHANGE_SUMMARY: 기존 UI QA와 M5 연속 수집 기준을 보존하고 목표·완료기준/수용기준·리스크 절을 보완한 새 판본 작성
DOC_AUTO_RESOLVE_OF: rdoc-storage-rule-spec rev=bfdc3d09-94cc-4ff5-a386-72b22d42e45d path=card

정본 미등록(미완료). 열람 링크 미제공. 서버 등록과 대상 DB 판본 원문 대조는 확인되지 않았다.

## STEP 0 기존 구현 조사

수정 전에 /root/aads/AGENTS.md, 저장소 AGENTS.md, git status, 기존 spec 본문, 관련 테스트와 API·계측 함수·타이머를 읽었다. 시작 시 작업 트리는 깨끗했다. 문서 전용 작업이므로 구체 지시의 코드·DB 수정 금지를 적용했다.

| 대상 | 분류 | 조사 결과 및 영향 |
|---|---|---|
| docs/specs/rdoc-storage-rule/spec.md | 유지 | 1~16항 저장·등록·게이트·UI QA·명명·계측 계약. 함수·클래스 없음. 경로·본문 변경 없음. |
| 새 명세 파일의 목표·완료기준/수용기준·리스크 | 신규 | 필수 절을 명시하고 기존 11항·16.3~16.4항 기준과 연결. 기존 본문을 그대로 수록. |
| 새 명세의 적용 우선순위 | 신규 | 과거 ASCII 권장·수동 등록 서술과 이번 한글 제목·서버 등록 지시의 적용 관계 명시. |
| app/api/canonical_documents.py | 유지 | RevisionInput, create_revision, get_document/get_document_content, document_history, approve_document, archive_document 등 정본 등록·조회·승인·보관 접점 확인. /projects/{project_key}/documents 계열 엔드포인트와 project_document_heads/revisions/events/goal_links 등 DB 접점은 변경·호출하지 않음. |
| app/services/rdoc_registration_metrics.py | 유지 | parse_tenant_uuid/resolve_trusted_tenant, 날짜·품질·비율 함수, classify_new_files/registration_state/build_daily_a/build_daily_b/coverage_report, git 이력 수집 함수, upsert_rows 확인. 지표 계산 및 rdoc_registration_daily 쓰기 경로 변경 없음. |
| scripts/rdoc_registration_collect.py | 유지 | _connect/_trusted_tenant, collect/report/main 및 origin 조회 접점 확인. DB 접속·수집 실행 없음. |
| scripts/pending_units/aads-rdoc-registration-daily.timer | 유지 | 매일 00:20 Asia/Seoul, Persistent=false 템플릿 확인. 설치·실행·설정 변경 없음. |
| tests/unit/test_rdoc_docs.py | 유지 | 기존 명세 경로·버전·해시·키 규칙 검사 확인. 변경 없음. |
| RESULT-rdoc-storage-rule-spec.md | 신규 | 제출·검증 결과 기록. 기존 RESULT.md는 다른 작업 결과이므로 보존. |

삭제 대상 없음. 기존 호출처 영향 없음. 새 문서를 채택하지 않으면 기존 판본이 유지된다. 이번 작업은 archive·승인·DB 직접 쓰기 없이 끝낸다.

변경 전 범위 판단: 지시서가 새 판본의 저장소 상대경로를 지정하지 않았으므로 기존 spec 디렉터리에 한글 제목과 동일 document_key를 붙인 새 파일을 선택했다. 별도 RESULT 파일은 필수 조사·검증·기계 판독 줄을 기록하고 기존 결과 파일을 보존하기 위한 문서 산출물이다. 그 밖의 파일은 변경하지 않는다.

## 변경 내용

목표, 완료기준/수용기준, 리스크를 추가했다. UI QA 기준이 이미 존재함을 명시하고 M5의 7일 연속 on_time 조건과 누락·지연·부분 수집의 연속 단절 조건을 보존했다. 저장소 1.5.0 본문 전체를 유지했으며 과거 관측값을 현재 실측으로 주장하지 않는다. 대상 DB revision 원문과의 동일성은 미확인이므로 등록 검수 시 대조해야 한다.

## 실제 검증 결과

- Python 문서 정적 검사: exit 0. 필수 절 3개, 단일 H1, 대상 revision 식별자, M5 조건, 기존 본문 전체 보존 확인. git show HEAD의 원본과 기존 spec 파일 바이트 일치 확인.
- bash scripts/run_unit_tests.sh tests/unit/test_rdoc_docs.py: exit 2(unavailable). 샌드박스 안 docker 불가 — 러너 본체 게이트에 위임. 테스트 통과·실패로 판정하지 않음.
- git diff --check: exit 0. 신규 파일은 별도 Python 검사로 각 줄의 후행 공백 부재를 확인했다.

코드·DB·HANDOVER.md 수정 없음. commit/push 및 빌드·배포 명령 실행 없음. 정본 등록은 서버가 push 이후 source_task_id=job_id로 수행하며 작업자는 직접 쓰지 않았다.
