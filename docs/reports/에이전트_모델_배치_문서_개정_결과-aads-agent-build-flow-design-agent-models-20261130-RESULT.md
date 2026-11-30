# 에이전트 모델 배치 문서 개정 결과

DOC_REVISION_FILE: docs/design/에이전트_구축_흐름과_디자인_에이전트_모델_배치_개정안-aads-agent-build-flow-design-agent-models-20261130.md
DOC_CHANGE_SUMMARY: 결정적 초안과 향후 모델 정책을 구분하고 독립 이미지 비평 후보 소진 시 감사 보류 기준을 명시
DOC_AUTO_RESOLVE_OF: aads-agent-build-flow-design-agent-models rev=e79e41d1-b67a-4571-96b9-870e8ba26705 path=card

## STEP 0 기존 구현 조사

수정 전 /root/aads/AGENTS.md, 저장소 AGENTS.md, 동명 기존 문서와 관련 코드를 조회했다. 작업 시작 시 git status --short 출력은 비어 있었다.

| 대상 항목 | 분류 | 확인 결과 |
|---|---|---|
| 기존 20261104 동명 문서 전체 | 유지 | 원본 파일·key·경로 보존. 대상 revision 서버 원문은 미제공으로 동일성 확인 불가 |
| 새 판본의 구축 흐름·런타임·모델 배치·완료 기준 절 | 수정 | 기존 내용을 기반으로 현재 구현과 목표 정책 구분, 폴백 소진 조건 보완 |
| 새 판본 파일 | 신규 | 기존 판본을 변경하지 않고 검수할 문서 산출물 |
| runner.py: noop, handle_manual, BriefBlocked, _norm, handle_new_screen, HANDLERS, process_one | 유지 | 새 화면 브리프·tenant/project/screen 확인과 blocked 반환/failed DB 기록 확인. 자동 시작 훅·스케줄러 없음 |
| generate.py: extract_tokens, build_direction_drafts, handle_generate | 유지 | 모델 호출 없이 토큰 추출·3방향 결정적 draft 생성 |
| audit.py: scan_project, score_of, group_violations, build_request, handle_deploy_audit 및 정량 계산 헬퍼 | 유지 | 정량 감사와 요청 draft, 정성 모델 비평 아님 |
| intake.py: save_question, record_answer, confirm_brief, assert_brief_confirmed | 유지 | 브리프 확인과 변경 시 확인 해제 |
| design_intake.py: AnswerRequest, ConfirmRequest, 조회·답변·확인 핸들러 | 유지 | GET /api/v1/design/intake/by-chat/{chat_session_id}, GET /{session_id}, POST /{session_id}/answers, POST /{session_id}/confirm |
| handoff.py: DesignHandoffRejected, resolve_approved, apply_design_gate 및 헤더 헬퍼 | 유지 | 승인 토큰 version·sha256 인계 구현 존재 |
| queue/budget/writer/config/skills 및 중앙 call_llm_with_fallback | 유지 | 큐·예산·draft 제한·기본 비활성 설정·기존 호출 경로 보존 |
| DB 접점 | 유지 | design_agent_triggers/runs, design_intake_sessions/questions, design_token_sets, design_audit_runs, design_modification_requests 및 모델 설정 llm_models. 코드 정적 조회만 수행, DB 접속·쓰기 없음 |
| 삭제 대상 | 없음 | 파일·함수·클래스·엔드포인트 삭제 없음, 호출처 영향·삭제 롤백 해당 없음 |

## 변경 범위와 사유

신규 문서 1개와 이 결과 보고서 1개만 작성했다. 지시서에 파일 경로가 없어 기존 docs/design 아래 한글 제목+동일 document_key의 새 경로를 선택했다. 결과 보고서는 STEP 0·검증 결과·기계 판독 줄 보존을 위해 추가했으며 기존 RESULT.md가 타 작업 결과임을 확인하고 보존했다. 이 사유는 파일 생성 전 작업 안내에 명시했다.

기존 판본의 승인·archive·정본 테이블 변경, 코드·DB·HANDOVER.md 수정은 없다. 새 문서가 마음에 들지 않으면 승인하지 않으면 되며 기존 판본은 유지된다.

## 검증 결과

- python3 문서 검사: rc=0. 원본 문서가 git show HEAD 원문과 바이트 단위 일치, 한글 H1·document_key·대상 revision·두 지적 반영·원문 미확인 고지·코드펜스 균형 확인. 기존 추적 파일 변경 없음 확인.
- git diff --check: rc=0. 신규 파일은 이 명령 대상이 아니므로 별도 공백 검사를 수행한다.
- 문서의 scripts/run_unit_tests.sh 기준은 후속 모델 구현 완료 기준이다. 이번 작업은 문서만 변경하므로 런타임 단위 테스트를 실행하지 않았으며 통과를 주장하지 않는다.
- 금지된 commit/push/build/deploy 명령 실행 없음. 서버 정본 등록·핸드오버 DB 기록을 수행하지 않았다.
- 정본 미등록(미완료). 열람 링크 미제공. 등록은 서버가 source_task_id=job_id로 수행한다.
- 신규 파일 2개 UTF-8 읽기·후행 공백 검사: rc=0 통과.
