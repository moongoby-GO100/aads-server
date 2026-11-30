# 오비서 직원 계약서 포털 업무 계층

- document_key: obys-employee-portal-work-breakdown · 판본: rev10 (대상 version 1.0.8, revision_id acb4cabf-31d3-4103-a9e0-c9acdc553612의 보완 초안; rev9 보존)
- 목표: 451a2432-e350-4054-8d3e-a95e1ce947b6
- 프로젝트: AADS (목표·문서·업무 원장), 운영 서비스: ACCT/app / https://fb.newtalk.kr/
- 작성 근거: CEO 2026-11-03 추가 지시(업무계층 보강), 2026-11-06 대표님 결정 카드(지적 반영 새 판본). 러너 3회 실패(runner-8252225e·044ea505·27c11cd0) 뒤 CEO 지시("러너 2번 이상 실패하면 직접 조치")에 따라 CTO 가 직접 작성했다.
- 기준 목업: app/static/apps/obys/mockup-employee-contract-v1.html.
- 기존 기획 참조: obys-employee-contract-sign-screen (승인 상태는 이 판본에서 재확인하지 않음).
- rev9 실측 시점: 2026-11-06 14:2x KST. 이 시점 이후 값은 재조회 전까지 확인되지 않은 값이다. rev10은 문서 보완만 수행하며 새 운영 조회·시험·증거 확보를 수행했다고 주장하지 않는다.
- rev10 변경: M1 상태 복구 범위 명시, 현재 운영 고정 후 이전 복구 후보 순회, T11 health 영구 증거 확보, 완료 전 새 증거 판본 등록·재조회, 시험 릴리스 일치 및 화면별 완료기준 대응을 반영했다. 정본 등록은 서버가 source_task_id=job_id로 수행하며 기존 판본 수정·승인·archive는 하지 않는다.
- rev9 변경(rev8 openai·anthropic 지적 반영):
  1. 종결 절차의 순환 의존을 없앴다. T13 과 그 상위 업무(portal-12·11)를 맨 마지막에 순서대로 닫는다.
  2. 롤백 대상을 '실행 시점의 직전 인증 릴리스' 하나의 규칙으로 통일했다. r74 는 역사 기록으로만 남긴다.
  3. 롤백 전에 이미지·컨테이너 존재를 확인하도록 했다.
  4. #5952 의 감시 300초를 적었다.
  5. T1·T2 를 이전 판정 보존 예외로 명시했다.
  6. 증거 확보를 1a/1b 로 나눴다.
  7. 배포 결과 연결 유형을 release 로 정했다.
  8. 잘못 완료 처리한 업무의 재오픈 절차를 넣었다.

## 대상 사용자와 업무 경로

- 직원: 로그인 후 본인 계약서 홈·목록으로 들어가 전문 읽기 → 동의 → 서명 → 완료 PDF 확인을 수행한다. 반복 사용 시 서명 대기·완료 상태와 PDF를 같은 맥락에서 확인한다.
- 관리자: 기존 V4.1을 유지한다. 직원 포털 미리보기는 읽기 전용이다.
- 실패 복구: 세션 만료·권한 부족·네트워크 실패는 재로그인·재조회·안전한 재시도 경로를 제공해야 한다.
- 모바일: 하단 탐색과 큰 터치 영역, 줄바꿈, 재실행 후 상태 복구를 검증한다.

## 작업 목록: 마일스톤과 실제 업무계층

| 마일스톤 | DB 상태(2026-11-06) | epic/story/task | 검증 범위 |
|---|---|---|---|
| M1 직원 진입 분리 | completed | 1/1/4 | 직원 첫 화면과 관리자 V4.1 유지 |
| M2 직원 포털 화면 | completed (기존 판정 보존) | 1/3/6 | 목업 1~5, 본인 계약 권한, 읽기·서명·PDF, 관리자 미리보기 |
| M3 운영 릴리스·E2E | completed (기존 판정 보존) | 1/1/3 | 릴리스 인증, 300초 감시, 직원·관리자 화면 근거 |

목표 전체는 epic 3, story 5, task 13, 합계 21건이다.
- 기존 6건(M1): m1-737e1136-epic·story·t1~t4.
- 신규 15건(M2·M3): portal-451a2432-20261103-1~15. 2026-11-03 단일 INSERT 트랜잭션(ON CONFLICT DO NOTHING)으로 추가했다.
- 두 묶음은 키가 겹치지 않는다. 신규 추가는 기존 업무를 덮어쓰지 않았다.

마일스톤은 completed 인데 하위 업무가 in_progress·ready·blocked 다. 이 상태 차이는 아래 '상태 정합성 종결 절차'로 닫는다. 기존 판정을 철회하지 않고, 목표를 완료 처리하지도 않는다.

### 업무 21건 전체 (work_items 2026-11-06 조회)

| 고정 키 | 유형 | 마일스톤 | 부모 | 제목 | DB 상태 | task 번호 |
|---|---|---|---|---|---|---|
| m1-737e1136-epic | epic | M1 | — | M1 직원 진입 분리 | in_progress | — |
| m1-737e1136-story | story | M1 | m1 epic | S1 운영 반영·직원/관리자 진입 검증 | in_progress | — |
| m1-737e1136-t1 | task | M1 | m1 story | aac3dc0f 운영 반영 확인 | completed | T1 |
| m1-737e1136-t2 | task | M1 | m1 story | test_obys_employee_skip_v41 통과 | completed | T2 |
| m1-737e1136-t3 | task | M1 | m1 story | 직원 로그인 첫 화면 V4.1 아님 E2E | blocked | T3 |
| m1-737e1136-t4 | task | M1 | m1 story | 관리자 로그인 V4.1 유지 E2E | blocked | T4 |
| portal-451a2432-20261103-1 | epic | M2 | — | M2 직원 계약서 포털 화면과 서명 흐름 검증 | ready | — |
| portal-451a2432-20261103-2 | story | M2 | portal-1 | 직원 홈과 내 계약서 목록 확인 | ready | — |
| portal-451a2432-20261103-3 | task | M2 | portal-2 | 직원 홈과 PC·모바일 탐색 검증 | ready | T5 |
| portal-451a2432-20261103-4 | task | M2 | portal-2 | 본인 계약 목록·필터·PDF 권한 검증 | ready | T6 |
| portal-451a2432-20261103-5 | story | M2 | portal-1 | 계약 전문 읽기·동의·서명·완료 검증 | ready | — |
| portal-451a2432-20261103-6 | task | M2 | portal-5 | 계약 전문과 끝까지 읽기 조건 검증 | ready | T7 |
| portal-451a2432-20261103-7 | task | M2 | portal-5 | PC·모바일 서명과 완료 PDF 검증 | ready | T8 |
| portal-451a2432-20261103-8 | story | M2 | portal-1 | 관리자 직원 미리보기와 회귀 검증 | ready | — |
| portal-451a2432-20261103-9 | task | M2 | portal-8 | 관리자 읽기 전용 미리보기 검증 | ready | T9 |
| portal-451a2432-20261103-10 | task | M2 | portal-8 | 직원 포털 단위테스트 재검증 | ready | T10 |
| portal-451a2432-20261103-11 | epic | M3 | — | M3 운영 릴리스 인증과 직원·관리자 화면 근거 연결 | ready | — |
| portal-451a2432-20261103-12 | story | M3 | portal-11 | 운영 릴리스·화면 E2E와 회귀 근거 정리 | ready | — |
| portal-451a2432-20261103-13 | task | M3 | portal-12 | 릴리스 인증과 5분 감시 근거 연결 | ready | T11 |
| portal-451a2432-20261103-14 | task | M3 | portal-12 | 직원 PC·모바일과 관리자 회귀 E2E 연결 | ready | T12 |
| portal-451a2432-20261103-15 | task | M3 | portal-12 | 목표·문서·검증 결과 정본 연결 | ready | T13 |

부모 열은 이 판본 작성 때 업무 제목·마일스톤으로 대응시킨 것이다. 종결 절차 0단계에서 work_items.parent_id 로 다시 대조한다.

### task 13건 추적표

- 인수기준 원문은 work_items.acceptance_criteria(JSON 배열)이고, 아래는 그 요지다.
- "완료기준" 열은 이 문서 완료기준 번호와의 대응이다.
- "독립 검토" 열은 4단계 검토 역할이며 책임 역할과 같지 않다.

| # | 고정 키 | 인수기준 요지 | 완료기준 | 책임 역할 | 독립 검토 |
|---|---|---|---|---|---|
| T1 | m1-737e1136-t1 | 운영 릴리스에 aac3dc0f 포함(merge-base, curl 200) | 7 | — (이전 판정 보존) | — |
| T2 | m1-737e1136-t2 | 테스트 통과(2026-10-22 7 passed) | 1 | — (이전 판정 보존) | — |
| T3 | m1-737e1136-t3 | 직원 첫 화면 캡처가 계약서·서류 화면 | 4-진입 | Developer | CTO |
| T4 | m1-737e1136-t4 | 관리자 첫 화면 캡처가 V4.1, 세션 중 쓰기 요청 0건 | 6 | Developer | CTO |
| T5 | portal-…-3 | 목업 화면 1과 employee-portal.js 대조, PC·모바일 홈 캡처 | 4-홈 | Developer | CTO |
| T6 | portal-…-4 | 본인 조회 성공·타인 차단 API 증거, 목록·정렬·필터·PDF 버튼 | 4-목록, 5 | Developer | CTO |
| T7 | portal-…-6 | 전문·핵심조건·진행률, 끝까지 읽기 전후 서명 버튼 캡처 | 4-읽기 | Developer | CTO |
| T8 | portal-…-7 | 서명 패널·모바일 시트, 완료 시각과 PDF 일치, 테스트 계정·문서만 | 4-서명·PDF | Developer | CTO |
| T9 | portal-…-9 | 미리보기에서 서명 실행 차단, 쓰기 요청 0건 | 6 | Developer | CTO |
| T10 | portal-…-10 | pytest 종료코드 0, 호스트 node 사용 테스트 failed 0·skip 0 | 1 | Developer | CTO |
| T11 | portal-…-13 | release_certified, monitor passed·300초 이상, /health/live 200 영구 증거·대상 릴리스 일치, 재릴리스 금지 | 7 | CTO | QA |
| T12 | portal-…-14 | 직원 전 경로·관리자 V4.1 캡처, 권한·세션 만료 복구, 실패 시 API 폴백 | 4-전체, 5, 6 | Developer | CTO |
| T13 | portal-…-15 | 모든 마일스톤 epic→story→task, 빈 기준 0, 최신 판본·목표 연결 | 2, 3, 8 | CTO | QA |

T1·T2 는 완료기준 10 이 생기기 전(2026-10-22) completed 로 판정된 업무다. 이 판본은 그 판정을 철회하지 않는다. 완료기준 10 은 이 판본 이후 새로 completed 로 올리는 task(T3~T13)에 적용한다. T2 근거는 T10 재실행 결과(같은 명령에 test_obys_employee_skip_v41.py 포함)로 보강해 함께 연결한다.

쓰기 요청 0건 확인 방법(T4·T9)
- 브라우저 시험에서 관리자 세션 동안의 네트워크 요청을 결과 JSON 에 기록한다.
- 앱 API(/api/) 대상 POST·PUT·PATCH·DELETE 건수가 0이어야 한다.
- 로그인 요청 1건은 세는 대상에서 제외하고, 제외 사실을 JSON 에 적는다.
- 판정 JSON 이 없는 캡처만으로는 인정하지 않는다.

DB 재조회 결과(2026-11-06): 빈 인수기준 0, 빈 마일스톤 완료기준 0, 부모 누락·잘못된 부모 유형·마일스톤 불일치 0, assignment_id 는 task 13건 모두 NULL.

## 완료기준

각 기준은 명령·수치·상태로 판정한다. 완료기준 10을 만족하는 근거만 PASS 로 센다(T1·T2 예외는 위 참조).

1. 단위테스트
   - `bash scripts/run_unit_tests.sh tests/unit/test_obys_employee_portal.py tests/unit/test_obys_employee_skip_v41.py` 종료코드 0, FAIL 0건.
   - 실행 명령과 포함 파일을 결과 메타에 남긴다.
   - T10 은 추가로 호스트 node 가 있는 환경에서 skip 0건이어야 한다.
2. 업무 계층
   - 모든 마일스톤에 epic→story→task 각 1건 이상, 빈 인수기준 0건.
   - 부모 누락·부모 유형 오류·마일스톤 불일치 0건.
   - DB 재조회로 확인한다.
3. 업무 등록 멱등
   - 위 21건 표의 고정 키가 각 1건씩 존재한다.
   - 신규 15건은 epic 2·story 4·task 9, 기존 6건은 epic 1·story 1·task 4다.
4. 직원 화면 E2E
   - PC 1920×911과 모바일 390×844 에서 로그인 → 목록 → 전문 읽기 → 동의 → 서명 → 완료 PDF 확인이 테스트 계정·테스트 문서로 PASS 다.
   - JS 오류 0건이다.
   - 화면 단위 대응: 4-진입(T3)은 로그인 후 계약서·서류 첫 화면, 4-홈(T5)은 홈·PC·모바일 탐색, 4-목록(T6)은 목록·정렬·필터·PDF 버튼, 4-읽기(T7)은 전문·핵심조건·진행률·끝까지 읽기 전후 조건, 4-서명·PDF(T8)은 동의·서명·완료 시각·PDF 일치다.
   - 위 하위 항목은 각각 PC·모바일과 JS 오류 0건을 확인한다. 4-전체(T12)는 하위 항목 전부를 같은 운영 릴리스에서 연속 수행하고 세션 만료·네트워크 실패 복구까지 검증한다. 화면 단위 PASS만으로 완료기준 4 전체 PASS를 대신하지 않는다.
5. 권한
   - 본인 외 계약서 조회·PDF 접근은 HTTP 403 또는 404다.
   - 무인증 요청은 HTTP 401이다.
6. 관리자 회귀
   - 관리자 V4.1 진입과 직원 미리보기 읽기 전용 확인이 PASS 다.
   - 위 확인 방법으로 쓰기 요청 0건이다.
7. 릴리스 감시
   - 배포 결과 success / release_certified, 감시 300초 passed.
   - `/health/live` HTTP 200.
   - T11은 1c에서 시험 시점 현재 운영 릴리스의 배포 결과(success / release_certified, monitor passed·300초 이상)와 `/health/live` 응답을 함께 확보한다. 응답 상태코드·응답 본문·측정 시각(시간대 포함)·대상 전체 SHA·release id·요청 URL·실행 범위를 `/root/aads/runner-artifacts/<job_id>/t11-health/`에 저장하고 sha256을 산출한다. 전후 운영 릴리스 확인 기록도 보존하여 같은 릴리스의 응답임을 검증한다.
   - 배포 결과 파일과 health 증거 각각의 영구 경로·sha256·대상 SHA·실행 범위를 2a에서 새 판본에 등록·재조회하기 전에는 완료기준 7 전체 및 T11 완료를 인정하지 않는다. 역사적 curl 보고는 대체 증거가 아니다.
8. 상태 일치. 두 번 나눠 판정한다.
   - 8a 사전 검사(7단계 시작 전): T13 과 그 상위 업무 portal-12·portal-11 을 뺀 18건에서 업무·마일스톤 상태 불일치 0건.
   - 8b 사후 검사(7단계 마지막): 21건 전체에서 불일치 0건.
   - 각 task 는 새 완료 증거(완료기준 10 충족) 1건 이상을 연결한 뒤에만 completed 로 올린다.
9. 범위 보존
   - 삭제·덮어쓰기 0건, 기존 판본 보존.
   - 기존 업무 6건 보존, 신규 15건 추가, 합계 21건.
10. 근거 보존
    - PASS 로 인용하는 결과는 `/root/aads/` 아래 영구 경로(`runner-artifacts/`, `state/acct-app-release-results/`)에 파일이 있어야 한다.
    - 이 문서에 sha256·대상 SHA·실행 범위가 적혀 있어야 한다.
    - `/tmp` 경로만 있거나 해시가 없는 결과는 '당시 보고'로만 남기고 완료 판정에서 제외한다.

## 근거 원장 (완료기준 10 기준 재분류, 2026-11-06 확인)

### PASS 로 인정하는 근거

| 근거 | 대상 SHA·범위 | 영구 경로 | sha256 | 완료기준 |
|---|---|---|---|---|
| 배포 #5948: monitor passed, 300초 | 7ee05379093928811c28e18e86585edd4effb200 | `state/acct-app-release-results/acct-app-5948.json` | 7850be6e4477edda204b8bab1b9245cd5da53141c49d21a50e9ba13a20d3f97c | 7 |
| 배포 #5949: monitor passed, 300초 (r72→r73) | cac992bf52794e8e139fed74e6e8f1038a30e15f | `state/acct-app-release-results/acct-app-5949.json` | 7de85cd459a9b49e26e6e844f170d4397702f5c0b2cf00aa0307895e814f35bc | 7 |
| 배포 #5952: monitor passed, 300초 (r73→r74) | ab7795f1806c70d997e306a8f646e803cdfdde95, 이미지 acct-candidate:ab7795f1 | `state/acct-app-release-results/acct-app-5952.json` | bc1e88ba736b5ce6ab337e956c759f24240a51b89f799166c97d84912584e163 | 7 |
| 배포 #5954: monitor passed, 300초 (r74→r75) | 8bf02433d29c9ec6ff6749880c0212dce02e48d0 | `state/acct-app-release-results/acct-app-5954.json` | afac035db98c91b3ecd83e40d86f2c084062612a3c5ef87b7e27a12f98720084 | 7 |
| 호스트 폴백 PC·모바일 26개 체크 26/26 PASS (합성 호스트 fb.test) | ab7795f1 앱 자산, 합성 데이터 | `runner-artifacts/obys-employee-session-e2e-20261103/runner-449d3619/host-fallback/host-candidate-result.json` | 36913b32cfe842723f0bdfb6ae541c6c45f42ce6a8b267aa079cc9414083cc70 | 아래 체크 목록 범위만 |
| 같은 시험의 `result.json` | 같음 | 같은 폴더 `result.json` | d9114967659713d70bb076c6f9b09d60c3952faee242e0139ba8a44cb336cc99 | 같음 |

- 감시 초는 각 결과 파일의 `monitor.seconds` 값이다(2026-11-06 확인).
- deploy_runs 조회(2026-11-06): 5948·5949·5952·5954 모두 success / release_certified.
- 위 네 배포 결과의 인정 범위는 해당 역사적 릴리스의 인증·300초 감시다. `/health/live`의 영구 응답 증거가 없으므로 완료기준 7 전체 및 T11 완료 근거로는 아직 부족하다. 현재 운영 릴리스의 결과와 health 증거는 1c에서 별도로 확보하며, 다른 SHA의 응답을 과거 릴리스의 증거로 소급하지 않는다.

26개 체크는 아래 13개를 PC·모바일에서 각각 시험한 것이다.
1. 직원 현황에 승인 직원 계약 섹션·계약 작성 버튼
2. 삭제 취소 시 API 호출 없음
3. 삭제 후 서버 보관 목록 재조회
4. 복구 후 새로고침 보존
5. 같은 페이지에서 편집기 열림
6. 직원·회사·점포 문맥 고정 표시
7. 용역 종료일 자동반영
8. 업무범위 자동반영
9. 용역비·기간 정산문구 반영
10. 6개월 자동반영
11. 직접 수정 약정 보존
12. 변경 용역비 자동반영
13. 화면 JS 오류 없음

이 시험은 관리자 화면의 직원 보관·복구와 프리랜서 계약 입력 회귀만 뒷받침한다. 직원 포털 전 경로(완료기준 4)는 뒷받침하지 않는다.

시험 대상 ab7795f1 과 운영 반영 8bf02433 의 차이는 2개 파일 11줄이다(git diff --stat).
- `app/services/yeoljeong_finance_service.py` 1줄: 보관(archived) 가입요청을 세션 소속 계산에서 제외.
- `tests/unit/test_obys_employee_archive_settlement.py` +10줄.
- 화면 자산(JS·HTML) 변경은 0건이다.
- 서버 1줄 변경은 체크 2~4(보관 흐름)에 영향을 줄 수 있다. 그래서 그 세 항목은 운영 SHA 에서 다시 확인하기 전까지 '대상 SHA 차이 있음'으로 표시한다(U7).

### 부분 충족 — 완료 판정 보류

T11: 배포 #5948·5949·5952·5954의 인증·감시 근거는 보존되어 있지만 health 영구 증거는 미확보다. health 경로·sha256을 확보한 것으로 기재하지 않는다. 1c·2a·3·4 완료 전까지 완료 판정은 보류한다.

| 근거 | 영구 경로·sha256 | 충족한 것 | 미충족 | 다시 인정받는 조건 |
|---|---|---|---|---|
| 직원 포털 단위테스트 재실행 2026-11-06 13:27 KST, aads-server HEAD b71ac546, dirty 0 | `runner-artifacts/obys-employee-portal-pytest-20261106/pytest.log` 1b77c90921131396cb99e4fd85b35d103b404e2a60746c5acf51a63db85136bf, `meta.txt` ef32d36e2a9b4a1521ba493efc9699dcc1de9f3391f624b8475ae5559994d874 | 종료코드 0, FAIL 0 | ① 실행 명령·포함 파일이 meta.txt 에 없음(head, dirty_scope, exit, at 4개뿐), ② 3 skipped 사유가 로그에 없음(요약 줄만 있음) | 완료기준 1의 명령을 `-rs` 옵션으로 재실행하고 명령·파일·skip 사유를 meta 에 남긴다. 호스트 node 환경에서 skip 0이면 T10 도 충족 |

### 당시 보고 — 완료 판정에서 제외

| 결과 | 제외 사유 | 다시 인정받는 조건 |
|---|---|---|
| 2026-11-03 pytest 18 passed | 로그 파일 미보존 | 위 부분 충족 건의 재실행으로 대체 |
| 주요 묶음 348 PASS/2 SKIP, 회귀 407 PASS, 집중 회귀 17 PASS, 세션 보존 15 PASS | 로그·해시 미보존, 서로 겹치는 묶음 | 재실행 결과를 runner-artifacts 에 저장 |
| 프리랜서 정산 화면 캡처 2장 (freelancer-payroll-1920.png sha256 ed3963ba…4d10, -390.png 1a36b888…8d77) | 이미지만 있고 체크별 판정 JSON 없음 | 판정 JSON 생성 |
| `/tmp/obys-session-contract-save-evidence/result.json` | 소실 | U4 |
| `/tmp/obys-session-live-evidence/result.json` | 소실 | U4 |
| runner-449d3619 화면 시험 | sandbox Chromium EPERM 으로 실패, review_failed | 사용하지 않음 |

## 상태 정합성 종결 절차

현재 불일치: M1·M2·M3 은 completed 인데 다음 업무가 열려 있다.
- m1 epic·story: in_progress
- T3·T4: blocked
- T5~T13 과 portal epic·story: ready

마일스톤 completed 표기는 되돌리지 않는다. 미완료 task 11건(T3~T13)과 상위 업무 8건을 아래 순서로 닫아 불일치를 0으로 만든다. 직접 UPDATE 로 상태만 바꾸지 않는다. 지원되는 업무 상태 변경 경로만 쓴다.

시험 대상 고정: 0단계에서 실제 라우팅 중인 현재 운영 릴리스의 id·전체 SHA·컨테이너·이미지 digest를 배포 이력·결과 파일과 대조하여 기록한다(최신 성공 행만으로 운영이라고 단정하지 않는다). 1a·1b·1c 및 U7은 이 운영 릴리스를 공통 대상으로 한다. 각 시험 전후 같은 릴리스인지 확인하고 결과 메타에 남긴다. 운영 릴리스가 바뀌면 혼합 증거로 전체 PASS를 선언하지 않고 새 현재 운영 릴리스로 대상을 다시 고정하여 1a·1b·1c·U7을 재실행한다. T10은 시험 코드의 전체 SHA·명령·파일·환경을 별도로 기록한다. 아래 1a·1b·1c·2의 완료기준 10은 파일·해시 확보를 뜻하며, 문서 기재 요건까지 충족하는 시점은 2a다.

| 순서 | 단계 | 대상 | 수행 역할 | 선행 | 종결 판정 |
|---|---|---|---|---|---|
| 0 | 시험 대상 운영 릴리스 고정 및 배정·부모 대조: assignment_id 를 책임 역할로 채우고, parent_id 를 21건 표와 대조 | T3~T13 | CTO | 없음 | assignment_id NULL 0건, 부모 불일치 0건 |
| 1a | 증거 확보(화면 단위): 0에서 고정한 현재 운영 릴리스에서 테스트 계정·문서로 직원·관리자 E2E 실행. 결과 JSON·캡처·네트워크 기록과 대상 id·전체 SHA를 runner-artifacts 에 저장 | T3~T9 | Developer | 0 | 각 task의 4 하위 항목·5·6 및 10의 파일·해시 확보 |
| 1b | 증거 확보(전 경로 회귀): 1a의 모든 화면이 PASS이고 동일 운영 릴리스임을 확인한 뒤 직원 전 경로·관리자 회귀, 같은 운영 SHA의 U7 재확인 포함 | T12 | Developer | 1a | 완료기준 4-전체·5·6 및 10의 파일·해시 확보 |
| 1c | T11 증거 확보: 고정한 현재 운영 릴리스의 인증·300초 감시 결과와 health 응답·전후 릴리스 확인 기록을 영구 보존하고 각각 sha256 산출. 재릴리스 없이 조회만 수행 | T11 | CTO | 0 | 완료기준 7 및 10의 파일·해시 확보, release id·전체 SHA 일치 |
| 2 | T10 재실행: `-rs` 로 skip 사유를 남기고 호스트 node 환경에서 skip 0 | T10 (T2 보강 포함) | Developer | 0 (1a와 병렬) | 완료기준 1 + 10 |
| 2a | 증거 판본 등록: 1a·1b·1c·2의 새 증거별 영구 경로·sha256·대상 전체 SHA·release id(해당 시)·실행 범위·명령·시각·연결 task를 이 문서 근거 원장에 반영하여 같은 document_key의 새 판본으로 서버 등록. 기존 판본 보존 | T3~T12 | CTO | 1b·1c·2 | 새 revision_id·version·열람 참조를 수신하고 등록 본문을 재조회하여 전 증거 필드·해시 일치 확인, 완료기준 10 충족. 미등록이면 3~5 진행 금지 |
| 3 | 공식 연결: 증거를 만든 러너 job 은 goal_task_links(task_type=pipeline_job), 배포 결과 4건(#5948·5949·5952·5954)과 1c의 현재 운영 배포 결과는 task_type=release 로 해당 마일스톤에 연결(동일 id는 중복 연결하지 않음). 2a의 revision_id도 증거에 연결 | T3~T12 | CTO | 2a | 연결 대상 job·release 의 goal_id·milestone_id NULL 0건 |
| 4 | 독립 검토: '독립 검토' 역할이 연결된 증거와 2a 등록 판본을 재조회하여 완료기준 10 및 대상 릴리스 일치를 확인. Developer 작성분은 CTO, T11 은 QA | T3~T12 | CTO / QA | 3 | task 마다 검토 기록 1건 이상, 검토자≠책임자 |
| 5 | 업무 완료 | T3~T12 (10건) | 각 책임 역할 | 4 | 10건 completed |
| 6 | 상위 업무 정리: 하위 task 가 모두 completed 인 상위 업무를 닫음. **portal-12·portal-11 은 제외**(T13 이 아직 열려 있음) | story 4(m1-story, portal-2·5·8)·epic 2(m1-epic, portal-1) | CTO | 5 | 6건 completed, 완료기준 8a |
| 6a | T13 증거 판본 등록: 완료기준 2·3·8a의 DB 재조회 결과와 문서·목표 연결 결과를 영구 보존하고 경로·sha256·전체 SHA·실행 범위를 근거 원장에 반영하여 같은 key의 새 판본으로 서버 등록·재조회 | T13 | CTO | 6 | 새 revision_id·version·열람 참조 및 근거 필드 일치 확인, 완료기준 10 충족 |
| 7-1 | T13 검토: 완료기준 2·3·8a 결과와 6a 등록 판본·문서·목표 연결을 QA 가 확인 | T13 | QA | 6a | 검토 기록 1건 |
| 7-2 | T13 완료 | T13 | CTO | 7-1 | completed |
| 7-3 | M3 상위 업무 완료: portal-12(story) → portal-11(epic) 순서 | portal-12·11 | CTO | 7-2 | 2건 completed |
| 7-4 | 최종 재조회: 마일스톤·목표·업무 21건 상태 대조 | 전체 | CTO | 7-3 | 완료기준 8b, 결과 SELECT 를 runner-artifacts 에 저장하고 경로·sha256·대상 SHA·실행 범위를 같은 key의 새 판본에 서버 등록·재조회. revision_id·열람 참조 확인까지 절차 종결 보류 |

- T11은 역사적 배포 결과만으로 완료하지 않는다. 1c의 같은 현재 운영 릴리스 인증·감시·health 증거 확보, 2a의 새 판본 등록·재조회, 3단계 연결, 4단계 QA 검토를 모두 마친 뒤 5단계에서 닫는다. 재릴리스는 하지 않는다.
- T13 의 인수기준 중 '상태 일치'는 7-1 에서 8a(사전)로 판정한다. 7-4 의 8b(사후)는 절차 전체의 종결 판정이다. T13 자신이 8b 를 기다리지 않으므로 순환하지 않는다.

### 잘못 완료 처리한 업무의 재오픈

- 대상: 이 종결 절차로 상태를 바꾼 T3~T13 및 상위 업무 8건 중 completed로 올린 뒤 증거 결함(해시 불일치, 대상 SHA 착오, 검토자=책임자)이 발견된 업무. 기존 M1의 m1-737e1136-t3·m1-737e1136-t4·m1-737e1136-story·m1-737e1136-epic 4건도 포함한다. T1·T2는 이전 판정 보존 예외로 이 재오픈 대상에서 제외한다.
- 절차
  1. 지원되는 업무 상태 변경 경로로 completed → in_progress 로 되돌린다. 사유와 결함 근거를 기록한다.
  2. 그 업무의 상위 story·epic 이 completed 면 같은 방식으로 in_progress 로 되돌린다.
  3. 결함 업무의 증거 확보 단계(1a·1b·1c·2 또는 T13의 6a)부터 다시 진행하고 새 판본 등록·연결·독립 검토를 거쳐 완료한다. 상위 업무는 6·7-3 순서를 다시 따른다.
- 직접 UPDATE 는 쓰지 않는다. 재오픈도 4단계와 같은 독립 검토를 거친다.

## 의존과 완료 판정

- M1 직원·관리자 로그인 진입 검증(T3·T4)은 1a 의 첫 항목이다.
- M2의 홈·목록 검증과 관리자 읽기 전용 검증은 1a 안에서 독립적으로 확인할 수 있다. 서명은 테스트 계정·테스트 문서에서만 수행한다.
- M3의 직원 화면 E2E(T12)는 1b 로, 1a 가 모두 PASS 한 뒤에만 판정한다.
- 이미 인증된 배포를 이유 없이 반복하지 않는다. 새 배포·재시작은 승인된 경로만 사용한다.
- 이 문서는 작업 상태를 기록하는 정본이며 변경을 실행하지 않는다.

## 배포 5947 진단과 관측 (역사 기록, 2026-11-03 14:44 KST 시점)

- 5947은 worker_terminated / failed, SIGTERM/143으로 인증 전 종료. 종료 신호 발신자와 최초 원인은 미확인이다.
- 후속 5948은 동일 SHA 7ee05379의 공식 재시도이며 success / release_certified 다.
- 5949는 SHA cac992bf, success / release_certified, r72→r73.
- 당시 curl
  - /health/live HTTP 200.
  - /api/v1/health 무인증 HTTP 401. 인증된 API 정상 여부를 입증하지 않는다.
- 서버 Playwright: 기존 인증 세션으로 admin.html#home V4.1 ARIA 를 확인했다. 비밀번호 입력·신규 로그인은 없었다. 공개 진입 캡처는 참고용이다(판정 JSON 없음).
- 원 worker 로그는 조회되지 않았다.
- 이 진단 구간에서는 재배포·재시작·코드 수정·커밋·푸시를 하지 않았다. 이후 구현은 아래 17:15 절이 현재 상태다.

## 프리랜서 계약서 코드 진단 (역사 기록, 2026-11-03 작성 시점, 변경 전 코드)

1. contract-autofill.js compute()는 freelancer를 NON_WORK_TYPES로 분류하고 applies:false로 조기 반환했다.
2. contract-core.js 프리랜서 검증은 payDate·endDate를 필수로 검사하지 않았다.
3. 용역비는 공통 wage, 기간은 startDate/endDate, 정산은 payDate와 freelancerSettlementTerms, 업무범위는 freelancerScope를 쓴다.

이 진단은 ab7795f1 이전 코드 기준이다. 이후 구현으로 1·2는 해소됐다(아래 절, 26개 체크 7~12). 2026-11-06 의 프리랜서 용역비 산정 기준(건별·시급·일급·월정액) 변경은 이 목표 범위 밖이며, 별도 러너 runner-c45d5a5a 로 진행 중이다.

## 직접 구현 및 운영 반영 (2026-11-03 17:15 KST)

- 커밋 ab7795f1(배포 #5952, r74)과 후속 8bf02433(배포 #5954, r75)을 origin/main 에 푸시했다.
- 근태: 원본 타각 증거를 보존하고 계산용 정정 datetime 을 재구성한다.
- 직원
  - 같은 이메일·사업자 중복을 표시한다.
  - 해당 소속만 보관하는 삭제/복구 API·확인창·보관목록을 둔다.
  - 동시 가입은 공유 DB 잠금으로 직렬화한다.
- 프리랜서: 용역기간·확정 용역비·업무내용을 문구에 반영한다. 서명원본은 덮어쓰지 않는다. 정산 초안 API/UI 를 둔다.
- 배포 #5954: 카페24 r75, 이미지 sha256:8f81a01936b052db28b68746567b6ba26499a123ed74523fd489545699dbd23f. 새 DB 마이그레이션은 없다.
- 이 업무 범위(근태·직원 보관·프리랜서)는 이 목표의 task 키에 대응하지 않는다. 회귀 근거로만 기록한다.

## 리스크와 롤백

### 복구 대상 규칙 (하나로 통일)

롤백 대상은 **실행 시점의 현재 운영 릴리스를 고정한 뒤, 그보다 이전의 인증 릴리스를 최신순으로 검사하여 처음으로 모든 복구 요건을 만족한 릴리스**다. 직전 인증 릴리스를 우선하며, 탈락 사유를 기록한 경우에만 더 이전 후보로 진행한다.

1. 현재 운영 고정 및 후보 조회. 실제 라우팅 대상·운영 상태 표식·배포 결과 파일을 대조하여 현재 운영의 `current_release_id`, 전체 SHA, 컨테이너, image digest를 고정하고 기록한다. 최신 인증 행이 실제 운영이라는 가정은 하지 않는다. 고정한 id가 아래 인증 조회에 없거나 라우팅 정보와 불일치하면 중단하고 CTO에게 보고한다.

        SELECT id, release_sha, status, phase FROM deploy_runs WHERE project='ACCT' AND id=:current_release_id AND status='success' AND phase='release_certified';

   첫 `candidate_cursor_id`는 `current_release_id`다. 다음 쿼리의 바인딩 값으로 이전 후보 한 건을 얻는다.

        SELECT id, release_sha, status, phase FROM deploy_runs WHERE project='ACCT' AND status='success' AND phase='release_certified' AND id < :candidate_cursor_id ORDER BY id DESC LIMIT 1;

   후보가 탈락할 때마다 `candidate_cursor_id=탈락한 후보 id`로 갱신하여 이 후보 조회만 반복한다. `current_release_id`는 바꾸지 않는다. id가 엄격히 감소하므로 같은 최신 2건을 반복하지 않는다.
2. 결과 파일 확인. 후보의 `state/acct-app-release-results/acct-app-<후보 id>.json`에서 release id·SHA·컨테이너·이미지 식별 정보, `monitor.status=passed`, `monitor.seconds≥300`을 확인한다. 직전 후보는 현재 운영 결과 파일의 `previous.container`와 대조한다. 더 이전 후보는 중간 릴리스 결과 파일의 previous 연결을 따라 후보 컨테이너까지 이력을 확인한다. 현재 운영의 previous.container와 더 이전 후보가 직접 같아야 하는 것은 아니다. 결과 파일 부재·인증/감시 미충족·SHA 또는 이력 불일치면 탈락 사유를 기록하고 커서를 갱신하여 1의 후보 조회로 돌아간다. 검증 불가를 PASS로 처리하지 않는다.
3. 이미지·컨테이너 존재 확인(cafe24_114). 원격 조회는 timeout으로 제한한다.
   - `timeout 60 docker image inspect acct-candidate:<후보 SHA 앞 8자>`로 image_id·digest를 결과 파일과 대조한다. 이미지가 없거나 불일치하면 `image_missing` 또는 `image_mismatch`로 탈락시킨다.
   - `timeout 60 docker ps -a` 및 `timeout 60 docker inspect <후보 컨테이너>`로 컨테이너 존재와 이미지 id 일치를 확인한다. 컨테이너가 없으면 `container_missing`, 이미지가 다르면 `container_image_mismatch`로 탈락시킨다. 없는 컨테이너를 임의 생성하거나 직접 재시작하지 않는다.
   - 어느 하나라도 탈락하면 후보 id·SHA·사유·조회 시각을 기록하고 커서를 그 후보 id로 낮춘 뒤 1의 후보 조회부터 2~3을 반복한다. 조회 오류·timeout은 부재로 단정하지 않고 중단·보고한다.
   - 후보 조회가 0행이면 `no_usable_certified_release`로 중단한다. 운영 라우팅·컨테이너를 그대로 보존하고 전체 탈락 후보·사유·고정 운영 정보를 CTO/대표에게 보고한다. 미인증 릴리스를 선택하거나 임의 빌드·재시작하지 않는다.
4. 모든 요건을 만족한 첫 후보에 대해 아래 보관 직원 세션 판정의 포함 커밋·대표 승인 조건을 확인하고 승인된 ACCT 배포 경로로 복구 대상을 재지정한다. 실행 직전에도 현재 라우팅·id·SHA가 1의 고정값과 같은지 확인한다. 바뀌었으면 중단하고 현재 운영 고정부터 새로 검증한다. 직접 컨테이너 재시작은 금지한다.

2026-11-06 14:2x KST 실측값(참고)
- 현재 운영: #6074, b057f524, 컨테이너 acct-app-candidate-r91.
- 복구 대상: #6035, 808afc39, acct-app-candidate-r90. 결과 파일 monitor passed 300초, #6074 의 previous.container=r90 이다.
- r86~r91 컨테이너가 존재한다.

r74(#5952, ab7795f1, image sha256:31bcac00660104510459a12a7b0c06302ffa923be72ae8ab5d426c72c4e047b0)는 #5954 당시의 직전 릴리스다. 역사 기록으로만 둔다. 이미지는 2026-11-06 에도 cafe24_114 에 남아 있다.

### 상황별 판정·복구

| 상황 | 장애 판정 조건 | 복구 절차 | 복구 후 검증 |
|---|---|---|---|
| 직원 포털·관리자 화면 장애(인증 이후 발견) | /health/live 비200, 직원 로그인 후 목록 로드 실패, 관리자 V4.1 진입 실패 중 하나가 5분 이상 | 위 '복구 대상 규칙' 1~4 | 300초 감시 passed, 직원·관리자 첫 화면 캡처, 아래 보관 직원 세션 판정 |
| 근태 정정 계산 오류 | 정정 결과가 원본 타각과 모순(순근무 음수·24h 초과) | 원본 타각 증거는 보존돼 있으므로 정정값만 개별 재계산. 일괄 삭제 금지 | 해당 직원 월 근무시간 재조회 |
| 직원 보관(삭제) 오작동 | 다른 소속 권한·세션이 사라짐 | 보관 목록에서 해당 소속 개별 복구 API 사용 | 복구 직원 로그인·권한 재확인 |
| 정산 초안 중복·오류 | 같은 계약·월 초안 2건 이상 | 초안은 지급 전이므로 개별 취소. 확정분은 정정 항목으로 처리 | 계약·월당 초안 1건 |

보관 직원 세션 판정
- 8bf02433 의 1줄 수정(보관된 가입요청을 세션 소속에서 제외, 오류사전 obys.employee.archive-session-shadow)은 808afc39·b057f524 에 모두 포함돼 있다(`git merge-base --is-ancestor` 확인). 따라서 2026-11-06 기준 복구 대상으로 되돌려도 이 수정은 유지된다.
- 복구 대상이 8bf02433 을 포함하지 않는 릴리스(r74 이전)로 정해지면 롤백 전에 대표 승인을 받는다.
- 복구 후 판정: 한 소속이 보관되고 다른 소속은 활성인 테스트 직원으로 로그인한다. 세션 소속 목록에 활성 소속만 있고 보관 소속이 0건이면 정상이다.

데이터 원칙
- 앱 버전을 되돌려도 이미 저장된 근태 정정·직원 보관·정산 초안은 지우지 않고 보존한다. 문제 건만 개별 복구한다.
- 업무 상태 복구 범위는 이 절차로 상태를 바꾼 T3~T13과 상위 업무 8건이다. M1의 m1-737e1136-t3·m1-737e1136-t4·m1-737e1136-story·m1-737e1136-epic 4건도 포함하며, 잘못 완료한 경우 위 '재오픈' 절차와 독립 검토를 적용한다. T1·T2의 이전 completed 판정은 보존하고 이 복구 대상에서 제외한다.
- 신규 업무 생성 취소의 범위는 portal-451a2432-20261103-1~15 15건으로 한정한다. 이는 기존 M1의 상태 복구 범위를 제한하는 규칙이 아니다. 생성 취소가 별도로 승인되더라도 지원되는 취소·상태 변경 경로로 이력·고정 키를 보존하며 직접 DELETE·덮어쓰기를 하지 않는다. 기존 M1 6건은 생성 취소 대상이 아니다.
- 문서는 같은 document_key 의 새 판본으로 정정하고 기존 판본을 덮어쓰지 않는다.

## 미검증 항목과 종결 조건

| ID | 항목 | 사유 | 종결 조건 | 연결 task |
|---|---|---|---|---|
| U1 | 직원 본인 계정 PC·모바일 전 경로 E2E | 실직원 서명은 데이터 보호상 미실행, 테스트 계정 결과가 영구 근거로 없음 | 완료기준 4 + 10 | T3·T5~T8·T12 |
| U2 | 실직원 삭제·지급·명세 발송 | 운영 데이터 변경 위험으로 의도적 미실행 | 합성 데이터 시험으로 대체, 실데이터는 CEO 별도 지시 시만 | — (범위 밖) |
| U3 | 서명·PDF·인증 복구 확장 시나리오 | 전체 통과를 주장하지 않음 | U1 시험에 포함해 판정 | T8·T12 |
| U4 | 소실된 `/tmp` 두 시험 재실행 | 근거 소실 | 재실행 결과를 runner-artifacts 에 저장하고 sha256 을 새 판본에 기록 | T6·T12 |
| U5 | 자동 재작업 runner-362d1dfc | 2026-11-06 조회 결과 status=error, 산출물 없음 | 종결(근거로 쓰지 않음). 같은 검증은 1b 에서 새 job 으로 수행 | T12 |
| U6 | T10 skip 3건의 사유 | 로그에 사유가 남지 않음 | `-rs` 재실행으로 사유 기록, 호스트 node 환경 skip 0 | T10 |
| U7 | 26개 체크 중 2~4(보관 흐름)의 운영 SHA 일치 | 시험 대상 ab7795f1 과 운영 사이 서버 1줄 차이 | 1a·1b와 같은 고정 현재 운영 id·전체 SHA로 1b에서 3개 체크 재실행, 운영 변경 시 다시 고정·재시험 | T12 |
| U8 | T11 health 영구 증거 및 현재 운영 인증·감시 대조 | 역사적 curl만 있고 응답 영구 경로·sha256 없음 | 1c 확보 → 2a 새 판본 등록·재조회 → 3 연결 → 4 QA 검토, 완료기준 7 + 10 | T11 |

DB 핸드오버: AADS/status/obys-session-direct-completion-20261103, AADS/status/acct-obys-offboarding-companion-portal-rev8-20261106. 공용 오류사전: obys.freelancer.autofill-excluded, obys.attendance.corrected-midnight-evidence-date, obys.employee.archive-session-shadow, runner.doc_revision_unregistered. 이 판본은 초안이며 CEO 승인본이 아니다.
