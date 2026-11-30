# 목업 설계명세 개정 결과
DOC_REVISION_FILE: docs/specs/rdoc-mockup-review/목업_필수제출_승인_설계명세_개정안-rdoc-mockup-review-spec.md
DOC_CHANGE_SUMMARY: 완료·수용 기준 여섯 항목과 멱등 재전송 및 세대 비교 순서를 명확히 보완
DOC_AUTO_RESOLVE_OF: rdoc-mockup-review-spec rev=ad25f7b9-53fd-4bda-ba59-0f05645acbcd path=card

## STEP 0 기존 구현 조사
수정 전 spec.md, 목업 API·서비스의 함수/클래스/라우트 목록과 마이그레이션 테이블, 기존 테스트 목록을 확인했다. 작업 시작 git status는 clean이었다.

| 분류 | 대상 | 처리 |
|---|---|---|
| 유지 | spec.md 전체: 불변 패키지·상태 전이·채팅 검토·예외·API·보고·롤백·시안 참조 | 기존 파일과 경로 보존 |
| 신규 | 새 개정안 문서 | 저장소 원문을 보존하여 필요한 절만 보완. 한글 파일명·H1 및 기존 document_key 유지 |
| 유지 | app/api/mockup_reviews.py: 생성·목록·HTML·알림·intake·revision·asset·revising·submit·changes·report·approve·revoke·verify 라우트 및 _run | 호출·수정 없음 |
| 유지 | mockup_review_service: AssetProblem/_RefCollector, 자산·manifest·completeness·문서 참조 검증, _lock/_replay/_stale/_event, 생성·수정·제출·승인·회수·verify, 세션·알림·gate·intake·조회 함수군 | 문서 계약의 근거 조회만 수행 |
| 유지 | canonical_documents: RevisionInput/DecisionInput, create_revision_in_tx/create_revision, 조회·review·approve·archive·cross-review·goal/legacy 연결 | 등록·승인·archive 호출 없음 |
| 유지 | DB 접점 mockup_review_heads/revisions/events/change_requests/task_bindings, mockup_gate_decisions 및 정본 heads/revisions | 마이그레이션 조회만, DB 접근·수정 없음 |
| 유지 | 스케줄러·런타임·테스트 코드·HANDOVER.md | 변경 없음, 새 스케줄러 없음 |
| 신규 | 이 RESULT 보고서 | 지시서의 조사·검증 결과와 기계 판독 줄 기록을 위해 추가. 기존 RESULT.md는 보존 |
| 삭제 | 없음 | 호출처 영향·롤백 대상 삭제 없음 |

## 변경과 한계
완료·수용 기준 AC-01~06에 명령·수치·검증 증거·미검증 판정을 명시했다. 멱등 응답 재생을 generation 검사보다 먼저 처리하며 신규 쓰기만 CAS를 적용하도록 범위를 명시했다. API 제안 표의 생성·제출·회수 필드 누락을 보완했다. 과거 운영 확인 문구는 역사적 기록임을 명시했다.
대상 정본 본문은 조회 불가로 저장소 원문과 동일함을 검증하지 못했다. 등록 전 서버 대조가 필요하며 대상 본문을 확보했다고 주장하지 않는다. 기존 판본은 수정하지 않았다. 문서 개정 취소는 새 초안을 채택하지 않는 방식이며 기존 파일·승인본은 유지된다.

## 실제 검증 결과
- python3 문서 구조 검사: PASS (H1/key/대상 판본/AC 6종/예외 계약/원본 존재).
- python3 -m pytest -q tests/unit/test_mockup_reviews.py: exit 1, No module named pytest. 테스트 미검증이며 통과 아님.
- 통합 DB·브라우저 검수: 미실행. 새 문서의 기능 수용 기준이며 이번 문서 전용 작업의 합격 증거로 주장하지 않는다.
- git diff --check: exit 0. 신규 파일 2종은 별도 Python 후행 공백 검사 PASS (untracked 파일은 git diff 검사 대상에서 제외됨).
- 코드·DB 변경, 커밋·push·빌드·배포 명령 실행 없음.

정본 미등록(미완료). 열람 링크 미제공. 정본 등록은 서버가 source_task_id=job_id로 수행한다. 핸드오버 DB 기록은 러너 종료 처리 대상이며 이번 작업에서는 작성하지 않았다.
