<!-- spec-version: v1; document_key: spec:304b66102a6f; source_revision: 0c54db2b-a6f5-4269-8e5f-6fd6874d44d9; source_version: 1.0.5; updated: 2026-12-02 -->
# 급여 현황·명세 승인 명세 — obys-v4-approve

## 의도(무엇/왜)
직원·급여 메뉴의 급여 현황에서 사업자·급여월·직원별 지급액, 공제, 실수령액을 검토하고 초안 작성부터 명세 확정(승인), 지급 기록, 교부까지 처리한다. `approve`는 기존 문서 식별자이며 별도 통합 승인함을 뜻하지 않는다. document_key와 저장소 경로는 유지한다. 이번 개정은 문서 보완이며 애플리케이션 코드를 변경하지 않는다. 승인된 PRD 전문은 제공되지 않았으므로 PRD와 일치하거나 승인 완료된 것으로 단정하지 않는다.

## 목표
- 원본 급여 화면 소유 메뉴는 **직원·급여 → 급여 현황 1개**, 실행 화면은 `app/static/apps/obys/admin.html#payroll` 1개다. 다른 메뉴의 진입은 같은 화면 링크만 허용한다.
- 아래 계약표의 HTTP 메서드·경로가 기존 서버 라우트와 **누락 0개, 불일치 0개**로 대응해야 한다. 현재 급여 목록의 실제 호출은 `records`이며 `summary`를 호출한다고 기록하지 않는다.
- 권한 없는 급여 관리 요청은 403, 타 테넌트 명세 접근은 403 또는 404로 차단하며, 직원 조회에서 타인 명세·draft 노출은 **0건**이어야 한다.
- 확정 명세 수정 시 원본 금액 보존율 **100%**, 신규 버전 생성, 최신 확정본만 최초 지급 처리 가능하고 실제 지급액 정정은 최신 지급본만 가능, 중복 최초 교부 호출의 발송 횟수 **1회**를 기존 격리 테스트로 검증한다.

## 범위경계
소유는 직원·급여다. 급여 목록·월 필터·직원별 상세, 계약 기준값 조회, 공제 미리보기, 직접 등록·수정·저장, 계약/승인 근태 기반 초안, 명세 확정, 버전 이력, 지급액·차액 정산 기록, PDF와 명세서 발송을 포함한다. 기존 초안 삭제와 직원 교부 동의 API도 계약에 포함한다. 기존 기능을 제거하거나 축소하지 않는다.

| 역할 | 허용 액션 | 경계 |
| --- | --- | --- |
| 소속 owner/admin(급여 서비스 관리자 미충족) | 사업자 범위 내 workspace 목록·상세 조회 | 활성 workspace membership와 조회 역할을 검사. 이 역할명만으로 finance 관리 권한을 부여하지 않으며 변경 API는 403 |
| 급여 서비스 관리자 | 허용된 테넌트·사업자의 목록·상세·계약 기준값·버전·PDF 조회, 공제 검증, 직접 등록·수정·저장, 근태/계약 초안 생성, 확정, 지급 기록·지급액 정정, 차액 처리 저장·완료·취소, 교부·명시적 재발송, 초안 삭제 | UI는 session의 permissions.can_manage_onboarding가 true일 때 편집 진입. 서버는 독립적으로 _is_admin 및 테넌트·직원 소속 검증 |
| 일반 직원 | 본인 확정/지급 명세 조회·PDF, 본인 교부 동의 | 직원 화면에서 수행, 관리자 급여 화면 및 변경 API는 차단 |
| viewer·미인증·타 테넌트 | 급여 관리 불가 | 각각 권한 거절·재로그인·접근 거절 |

급여 서비스 관리자는 별도 신설 직함이 아니라 기존 finance 서비스 권한 판정 결과다. `_is_admin`은 특권 주체(`is_internal_admin` 또는 `user_role=ceo/admin/system`)가 아닌 경우, 활성·동일 테넌트 membership와 이메일에 연결된 approved 직원 가입요청이 있으면 그 직원 역할이 admin인지 우선 판정한다. 이 경우 직원 역할이 employee/member/viewer이면 workspace owner/admin이더라도 관리자로 승격하지 않는다. 해당 직원 판정이 없으면 기존 is_admin/is_internal_admin, tenant_role 또는 current_membership.role의 owner/admin, user_role의 ceo/admin/system 조건으로 판정한다. `/session`은 비특권 주체에 자기 가입요청이 있으면 그 요청의 상태·역할 권한을 우선 사용하고, 그 외 서비스 관리자에게 can_manage_onboarding=true를 제공한다. 따라서 workspace owner/admin과 서비스 관리자는 겹칠 수 있으나 동일 집합으로 가정하지 않는다. UI 허용만으로 서버 권한을 대체하지 않으며 두 판정이 모두 허용된 계정으로 변경 성공을 수용한다.

### 비목표
실제 은행 송금 실행, 세무 신고 실행, 별도 급여 원본 화면 신설은 포함하지 않는다. 지급 완료는 지급 사실의 기록이다. `audit-history`(승인·알림), `access-log`(설정)는 전사 감사로그 화면으로 본 급여 명세의 화면 소유 판정 대상 밖이다. 급여 변경 감사 이벤트의 기록·보존 검증은 포함하며, 전사 감사 화면 중복 문제 자체는 아래 알려진 불일치에서 추적한다.

PRD 7절 원문과 승인된 PRD 전문은 제공되지 않아 자동연동 실패 자료 등록의 급여 적용 여부와 파일 업로드 제외 가능성을 확인할 수 없다. 현재 구현에서 확인되는 수동 대안은 **직접 입력 → 공제 검증 → 초안 저장 → 확정**이다. 이것이 PRD 요구를 충족하거나 업로드 요구를 대체한다고 확정하지 않는다. 현재 급여 편집기에 업로드 세션·파일 컬럼 매핑·파일 검증 API 호출은 없으며, `paid_source=sheet`는 지급액 출처 값이다. 이 구현 상태는 요구사항상 제외 승인 근거가 아니다. 요구가 확인되면 미구현 상태로 다루고 아래 `ACCT-PAYROLL-PRD7-IMPORT`에서 적용 여부·구현 또는 제외 결정을 추적한다. 파일 수입이 요구되면 세션 생성·매핑 저장·검증·임시저장·승인 5단계 각각의 실제 메서드/경로/오류/권한 계약과 테스트를 개정해야 한다. 현재 존재하지 않는 업로드 API를 기존 계약표에 기재하지 않는다.

## 기존 구현 조사
문서 자체에는 함수·클래스·엔드포인트·스케줄러·DB 쓰기 접점이 없다. 아래는 계약 근거이며 모두 코드 유지다.

| 분류 | 기존 접점 | 문서 반영 |
| --- | --- | --- |
| 유지 | `admin.html`: `menu`, `configs.payroll`, `loadLiveRoute`, `peopleLoadV41`, `workspaceApi`, `financeApiV41` | 소유 메뉴, 실제 호출과 메타데이터 구별 |
| 유지 | `modules/payroll-admin.js`: `mount`, 직원 연결 판정, 저장·확정·지급·교부 핸들러 | 구체적 사용자 흐름과 요청 연결 |
| 유지 | `obys_workspaces.py`: `workspace_records`, `workspace_summary`, 상세 조회, `_require_route_read`, `_source_rows` | 조회·권한·사업자·월·페이지 계약 |
| 유지 | `obys_finance.py` 급여 라우트와 `yeoljeong_finance_service.py` 저장·확정·지급·교부·버전 함수 | 아래 HTTP 계약과 상태기계 |
| 유지 | `yeoljeong_payroll_statements` 및 고용 감사 로그, OBYS 전용 DB/기존 파일 fixture 경로 | 금액·버전·감사 보존, 신규 DB/스케줄러 없음 |
| 수정 | 이 명세의 역할표·PRD 근거·지급 흐름/계약·불일치 추적·완료 기준·검증 | 이번 재검수 지적 6건을 기존 본문에 반영 |
| 신규 | 문서 내 미결 추적 항목과 역할별 수용 절차 | 기존 절을 보완하며 코드·DB·스케줄러 신규 없음 |

구현 삭제는 없다. 기존 러너 경고의 정보는 아래 표로 이관하며, 원래 판본·다른 명세·HANDOVER.md는 수정하지 않는다.

## 사용자 흐름
1. 관리자 로그인 후 사업자를 선택하고 직원·급여 → 급여 현황(`admin.html#payroll`)에 진입한다. 실제 화면 제목은 **급여 현황**이다. 초기 목록은 전체 조회 후 최신 급여월을 선택하며, 사용자가 월을 고르면 해당 월의 `date_from/date_to`로 조회한다.
2. 목록은 `peopleLoadV41`에서 페이지당 500건으로 끝까지 읽는다. `has_more=true`인데 `next_offset`이 증가하지 않으면 오류로 중단한다. 행의 원본 `raw`와 직원 연결을 확인하고 직원·명세를 선택한다. 금액이 없으면 미집계로 표시한다.
3. 계약 기준값과 승인·퇴근 완료 근태로 초안을 만들거나 지급·공제 항목을 직접 입력한다. 프리랜서 용역 정산은 계약 유형에 따라 계약 초안을 사용하고 일괄 용역금액은 관리자 금액 확인 후 저장한다. 미연결·모호한 직원은 확인 전 변경을 진행하지 않는다.
4. 저장한 초안을 재검토한 뒤 명세 확정을 실행한다. 미저장 변경은 먼저 저장한다. 서버가 `draft → confirmed`를 검증한다. 확정/지급본 수정은 원본을 덮어쓰지 않고 새 draft 버전을 만든다. 새 버전 확정 시 이전 버전은 이력으로 보존한다.
5. 최신 confirmed 명세에서 `/pay`로 실제 지급액·일자·출처를 기록하고 paid로 전환한다. 이미 paid인 최신 명세의 실제 지급 기록을 고칠 때만 `/payout`을 사용하며 status와 명세 금액은 보존한다. 두 API 모두 대체된 구버전을 거절한다. 차액은 추가 지급/다음 달 지급 또는 다음 달 회수/직원 반환으로 기록·완료·취소한다. PDF 확인 후 동의한 직원에게 명세서를 교부한다. 교부 실패와 지급 기록 성공을 구별해 표시한다.

## 데이터 계약
기본 접두사는 `/api/v1`이다. 표의 경로는 접두사를 포함한 실제 HTTP 경로다. `business_id`는 선택한 사업자, `statement_id`는 저장된 명세 id다. 모든 요청은 기존 인증 헤더와 same-origin 자격을 사용하며, 테넌트 식별·권한은 서버가 확정한다. 화면 해시 `payroll`과 구형 시안 `employees/approve`는 API 경로가 아니다.

### 공통 필드와 상태
- 명세 입력: `id`(수정 시), `business_id`, `branch`, `employee_request_id`, `employee_email`, `employee_name`, `payroll_month`(YYYY-MM), `pay_date`, `gross_pay`, `taxable_pay`, `tax_withholding`, `insurance_deduction`, `other_deduction`, `pay_items`, `deduction_items`. 직원 식별은 기존 가입요청/계약 연결 규칙을 따른다.
- 항목 배열 원소: `code`, `label`, `amount`(원 단위 0 이상 정수), `calc_note`; 공제 계산 편집에는 기존 `formula`, `source`, `confirmed` 등을 사용한다. `period` 별칭과 `payroll_month`가 충돌하면 400이다. 공제 합계가 총지급액을 초과하면 400이다.
- 명세 출력 S: `id`, 직원·사업자·급여월, 지급·공제 항목/합계, `net_pay`, `status`, `version`, `root_id`, 후속 버전의 `supersedes_id`, 대체된 버전의 `superseded_by`. 확정·지급 시 서버의 `confirmed_at/by`, `paid_at/by` 등 상태 메타데이터가 추가된다. 입력의 위조된 버전·상태 메타데이터는 신뢰하지 않는다.
- 목록 record R: `id`, `status`, `display`, `raw` 등 기존 정규화 결과. `raw`에는 급여월·직원·지점·총지급·공제·실수령 필드가 들어간다. 금액 누락을 0원으로 치환하지 않는다. 삭제/대체된 명세는 기본 최신 목록에서 제외한다.

### 화면 동작별 HTTP 대응표
요청 없음은 body 없음이며, GET 행의 필드는 query다. 응답은 주요 계약 필드를 명시한다. 모든 성공 JSON은 기존 라우트의 200이며 PDF도 200이다.

| 동작 | 메서드 | 경로 | 요청 | 응답 | 실제 연결 |
| --- | --- | --- | --- | --- | --- |
| 급여 목록 | GET | `/api/v1/workspaces/{business_id}/payroll/records` | date_from/date_to(월 선택 시), limit=500, offset; 서버 search/status/include_history 지원 | business, route, records:R[], count, has_more, next_offset, source{name,live} | peopleLoadV41 → workspaceApi → workspace_records |
| 조회 요약(호환) | GET | `/api/v1/workspaces/{business_id}/payroll/summary` | date_from/date_to, include_history=false | business, route, metrics, source | workspace_summary; 현재 급여 목록은 호출하지 않음 |
| 상세(호환) | GET | `/api/v1/workspaces/{business_id}/payroll/records/{record_id}` | 없음 | record:R, business, route | 서버 상세 조회; 현재 편집은 목록 raw/finance 명세 선택 |
| 직원 선택 | GET | `/api/v1/yeoljeong-finance/employees/approved` | business_id | employees[]: id, name/email, business_id, branch 등 | mount/직원 연결 조회 |
| 편집 명세 목록 | GET | `/api/v1/yeoljeong-finance/payroll` | payroll_month, include_history=false | statements:S[] | mount/refresh; 사업자·직원 선택으로 화면 제한 |
| 계약 기준값 | GET | `/api/v1/yeoljeong-finance/payroll/defaults` | employee_email, employee_request_id, payroll_month | employee_email, employee_request_id, contract_terms, basis 등 계약 기준값 | defaults/초안 버튼 |
| 공제 검증 | POST | `/api/v1/yeoljeong-finance/payroll/deductions/preview` | payroll_month, taxable_pay, 직원 식별, deduction_items, family | deduction_items, tax_withholding, insurance_deduction, other_deduction, total_deductions, pending_codes, monthly_scheduled_hours, short_time_exclusion, deduction_basis | 편집 공제 재계산; DB 저장 없음 |
| 직접 등록·수정·임시저장 | POST | `/api/v1/yeoljeong-finance/payroll` | 명세 입력; status=draft(초안), 기존 confirmed 요청은 서버 전이 검증 | statement:S | 폼 저장 → save_payroll |
| 근태 초안 | POST | `/api/v1/yeoljeong-finance/payroll/draft-from-attendance` | business_id, employee_email, employee_request_id, payroll_month | statement:S(draft), 근태 산정 근거 | draft 버튼/계약 유형 분기 |
| 계약·용역 초안 | POST | `/api/v1/yeoljeong-finance/payroll/draft-from-contract` | 위 직원·월 식별; 일괄금액 계약은 gross_pay, amount_confirmed=true | statement:S(draft), 계약 산정 근거 | settlement/계약 유형 분기 |
| 명세 승인·확정 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/confirm` | 없음 | statement:S(confirmed) | confirm 버튼 |
| 지급 완료 기록 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/pay` | paid_amount, paid_date, paid_source(manual/bank/sheet) | statement:S(paid); 최신 confirmed → paid, 그 외/대체본 409 | pay 버튼; 최초 지급 완료 기록 |
| 실제 지급액 정정 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/payout` | paid_amount(필수), paid_date, paid_source | statement:S(paid), 지급 비교 필드; 최신 paid → paid, 그 외/대체본 409 | 기존 지급액 정정 API |
| 차액 처리 저장 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/payout-diff-resolution` | method(extra_pay/next_month_pay/next_month_recover/direct_refund), memo(200자 이하), scheduled_date(직접 지급/반환 예정일) | statement:S, payout_diff_resolution | 급여 차액 패널 |
| 차액 처리 취소 | DELETE | `/api/v1/yeoljeong-finance/payroll/{statement_id}/payout-diff-resolution` | 없음 | statement:S | 급여 차액 패널 |
| 차액 처리 완료 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/payout-diff-resolution/complete` | date | statement:S | 급여 차액 패널 |
| 변경 이력 | GET | `/api/v1/yeoljeong-finance/payroll/{statement_id}/versions` | 없음 | versions:S[] | versions 버튼 |
| PDF | GET | `/api/v1/yeoljeong-finance/payroll/{statement_id}/pdf` | 없음 | application/pdf, Content-Disposition, Cache-Control:no-store | pdf 버튼 → downloadPdf |
| 명세서 교부 | POST | `/api/v1/yeoljeong-finance/payroll/{statement_id}/deliver` | resend=false(query); 재발송은 true | status, duplicate, delivery_count 등 교부 결과 | deliver 버튼; 최초 중복 발송 방지 |
| 직원 교부 동의 | POST | `/api/v1/yeoljeong-finance/payroll/delivery-consent` | agree, consent_version(서버 현행 버전) | consent{agreed,version} | 직원 본인 동의; 관리자 편집 폼 외부 |
| 초안 삭제 | DELETE | `/api/v1/yeoljeong-finance/payroll/{statement_id}` | 없음 | ok:true | 기존 삭제 API; 확정/지급본 삭제 불가 |

`/pay`는 최신 confirmed에만 허용하며 draft·paid·대체본은 409다. paid_amount 생략 시 이전 버전에서 이어받은 payout이 있으면 보존하고, 없으면 net_pay 전액을 기록한다. `/payout`은 최신 paid에만 허용하며 draft·confirmed·대체본은 409, 빈 paid_amount는 400이다. 지급액 정정은 gross_pay·공제·net_pay·status·paid_at/by를 바꾸지 않고 payout과 updated_at 및 지급 비교 결과를 갱신한다. 두 API는 각각 payroll.paid / payroll.payout_corrected 감사 이벤트를 남긴다. 날짜·출처 생략 시 `/pay`의 신규 기록은 당일/manual, `/payout`은 기존 값을 우선 사용한다. 기존 차액 처리와 충돌하는 입력은 거절한다.

### 오류와 복구 계약
JSON 오류는 `detail`(문자열 또는 기존 구조체)로 전달한다. 400은 월·금액·항목·차액 방식 오류로 입력을 보존하고 수정 후 재요청한다. 401은 세션 복구/재로그인, 403은 권한 또는 소속 거절로 권한 확인 전 변경 재시도 금지, 404는 대상 소실/접근 경계로 목록 재조회, 409는 구버전 수정·확정 전 지급·근태 미완료·교부 동의 미충족 등 상태 충돌로 최신 명세/근거 재조회 후 명시적 재실행한다. 422는 요청 형식 검증 실패로 필드를 고친다.

조회 네트워크/5xx 실패는 조회 실패와 재조회 버튼을 표시하고 0건·0원 성공으로 표현하지 않는다. POST 응답 유실은 성공을 단정하거나 무조건 재전송하지 않고 명세 목록·버전·지급·교부 이력을 먼저 재조회한다. 급여 저장/지급 전체에 범용 멱등 키가 있다고 가정하지 않는다. 교부의 최초 중복 호출만 기존 멱등 동작을 사용한다. 교부 `status=failed`는 HTTP 성공과 구별하고 실패 원인을 해소한 후 재시도한다. 이미 교부된 건의 재발송은 관리자가 명시적으로 요청한다.

## 알려진 불일치
2026-11-05 runner-b9b1036e/6e4b2ab2/a5a6d5a1/9c365e5f의 반복 경고는 아래 항목으로 추적하고 공용 잔여 항목과 PRD 미결 항목을 구분한다. 추적 식별자는 이 문서 내 관리 키이며 외부 작업 생성·승인 완료를 뜻하지 않는다. 경고의 판정 제외 여부는 이 명세의 수용 근거로 사용하지 않는다.

| 항목 | 현재 근거·영향 | 해소 계획·담당·종료 조건 |
| --- | --- | --- |
| 정적 source.api와 실제 호출 혼동 | configs.payroll.source는 finance/payroll 원천을 설명하지만 목록은 workspace records, 편집은 finance/payroll을 사용. 일반 로더 summary/records를 급여에도 적용하면 계약 오류 | ACCT 급여 UI/API 담당이 위 표와 실제 로더·라우트를 대조. 아래 경로 검사와 월/권한 테스트 통과 시 본 급여 문서 불일치 해소. 공용 잔여 정합성은 다음 별도 행으로 추적하며 완료로 추정하지 않음 |
| 공용 메뉴 전체 계약 정합성 (`ACCT-COMMON-MENU-CONTRACT`) | 급여 21개 계약 검사는 공용 메뉴 전체 source.api/summary/records 정합성을 증명하지 못함; 미해소 | ACCT 공용 메뉴 UI/API 담당이 후속 공용 메뉴 계약 명세(이 추적 키 참조)에 전체 메뉴별 실제 로더·메서드·경로·라우트 대조표와 불일치 조치를 작성. ACCT 제품 책임자가 범위를 확인하고 전체 계약 검사 누락·불일치 0개 증거를 수용하면 종료 |
| PRD 7절 급여 파일 수입 적용 미결 (`ACCT-PAYROLL-PRD7-IMPORT`) | 원문 미제공으로 급여 적용·업로드 제외 승인 근거 없음. 업로드 5단계는 현 편집기에서 미구현이며 직접 입력만으로 요구 충족 판정 불가 | ACCT 요구사항/급여 담당이 승인된 PRD 7절 원문·revision과 급여 적용 근거를 확보. 승인권자는 CEO(제품 범위 결정). 적용 시 5단계 계약·권한·오류·테스트·브라우저 증거 및 구현 수용, 제외 시 원문에 근거한 제외 범위·사유·승인 기록을 이 키에 연결하고 본 명세를 재개정해야 종료. 그 전에는 요구 정합성 수용 미확정 |
| 전사 감사 원본 중복 | audit-history/access-log가 같은 감사 원천을 사용. 급여 화면이 아니므로 본 문서에서 소유를 임의 변경하지 않음 | ACCT 전사 감사/권한 담당이 별도 감사 명세에서 단일 원본 소유와 나머지 링크를 확정하고 메뉴 중복 검사 제출. 그때까지 미해소로 추적; 급여 감사 이벤트 보존 기준은 그대로 적용 |

## 리스크
| 위험 | 사용자 결과·대응·재시도 조건 | 복구·롤백 |
| --- | --- | --- |
| API 계약/월 필터 불일치 | 다른 월 명세 또는 조회 실패; 실제 호출·급여월 필터 테스트로 차단, 조회 실패 표시 | UI/API를 함께 검증된 직전 호환 릴리스로 복귀. 실패 POST는 먼저 재조회 |
| 메뉴 중복 소유 | 상이한 급여 원본을 오인; 소유 1개 검사, 다른 메뉴는 동일 해시 링크 | 중복 진입 변경을 직전 메뉴 정의로 복구; DB 데이터 삭제 없음 |
| 권한·직원 연결 오류 | 타인 급여 노출/오지급 위험; 403/404, 변경 중단, 소속과 직원 연결 확인 | 정보 노출 또는 잘못된 변경 1건이라도 확인되면 릴리스 중단·직전 검증 버전 복귀, 감사 이벤트로 영향 id 확인 |
| 저장·확정·지급 실패/응답 유실 | 실패 또는 결과 미확인 표시; 입력 보존·최신 버전 조회 후 재시도 | 확정본 직접 덮어쓰기/삭제 금지. 잘못된 금액은 수정 버전 작성·재확정, 실제 지급 차액은 정산 기록으로 보정 |
| PDF·교부 실패 | 다운로드/발송 실패 표시; 동의·최신 명세·발송 상태 확인 후 재시도 | 금액·상태를 되돌려 발송하지 않음. 기존 발송 이력과 PDF 근거 보존 |

릴리스 후 급여 진입 불가, 계약 회귀 테스트 실패, 권한 노출, 금액/버전 불일치 중 하나라도 발생하면 ACCT 릴리스 담당이 전환을 중단하고 검증된 직전 UI/API 쌍으로 기존 롤백 절차를 수행한다. 복귀 후 동일 검사를 다시 실행하고 급여 조회·권한·금액 보존이 회복될 때 종료한다. DB 스키마/데이터를 되돌리는 작업은 이 문서 개정에 없으며 명세·감사 이력을 보존한다. 이번 문서 오류는 제시된 원 revision을 보존한 채 후속 문서 수정으로 복구하며 정본 테이블을 직접 변경하지 않는다.

## 완료 기준
소유 원본 1개, 계약표 경로 전부 일치, 필수 절 존재, 기존 기능 테스트 실패 0개, 지정 문서 외 변경 0개, 역할별 브라우저 수용 전 항목 성공이 합격 조건이다. 알려진 불일치의 미결 요구를 완료로 간주하지 않는다. 검사 생략/환경 오류/skip은 해당 검증의 통과가 아니며 수용을 확정하지 않는다. 실행 명령은 아래 검증 절에만 둔다.

## 검증
저장소 루트에서 다음 명령을 실행하고 각 종료코드·출력·실행/미실행 사유를 작업 RESULT에 기록한다.

1. 다음 검사는 **실제 menu/configs/로더/서버 라우트와 이 문서의 계약표**를 대조한다. 종료코드 0 및 `PASS` 출력이 필요하다. summary는 호환 계약으로 존재를 검사하되 현재 급여 목록의 호출로 세지 않는다.

```bash
python3 - <<'PY'
import ast
import re
from pathlib import Path
root = Path('.')
doc = (root / 'docs/specs/정본 문서 obys-v4approve  spec__spec:304b66102a6f.md').read_text()
html = (root / 'app/static/apps/obys/admin.html').read_text()
for heading in ('의도(무엇/왜)', '목표', '범위경계', '사용자 흐름', '데이터 계약', '완료 기준', '리스크'):
    assert '\n## ' + heading + '\n' in doc, heading
menu = html.split('const menu=', 1)[1].split('const rows=', 1)[0]
assert menu.count('["급여 현황","payroll"]') == 1
owners = [line for line in menu.splitlines() if '["급여 현황","payroll"]' in line]
assert len(owners) == 1 and 'label:"직원·급여"' in owners[0]
assert len(re.findall(r'^\s*payroll:C\(', html, re.M)) == 1
load = next(line for line in html.splitlines() if 'async function peopleLoadV41()' in line)
assert '/${route}/records?' in load and '/summary' not in load
assert 'route==="payroll"' in load and 'date_from' in load and 'date_to' in load
assert '/api/v1/workspaces${path}' in html
assert 'BIZDOC_API_V41="/api/v1/yeoljeong-finance"' in html
routes = set()
for file, prefix in [('obys_workspaces.py', '/api/v1/workspaces'),
                     ('obys_finance.py', '/api/v1/yeoljeong-finance')]:
    tree = ast.parse((root / 'app/api' / file).read_text())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not isinstance(deco, ast.Call) or not isinstance(deco.func, ast.Attribute):
                continue
            if getattr(deco.func.value, 'id', '') != 'router' or not deco.args:
                continue
            method = deco.func.attr.upper()
            if method not in ('GET', 'POST', 'DELETE', 'PUT', 'PATCH'):
                continue
            path = ast.literal_eval(deco.args[0]).replace('{route}', 'payroll')
            routes.add((method, prefix + path))
contracts = re.findall(r'^\| [^|]+ \| (GET|POST|DELETE) \| `([^`]+)` \|', doc, re.M)
assert len(contracts) == 21, len(contracts)
assert len(set(contracts)) == 21
finance_payroll = {(method, path) for method, path in routes
                   if path.startswith("/api/v1/yeoljeong-finance/payroll")}
assert finance_payroll <= set(contracts), finance_payroll - set(contracts)
assert not (set(contracts) - routes), set(contracts) - routes
print('PASS: 필수 절, 급여 원본 소유 1개, 실제 목록 records 호출, HTTP 계약 21개')
PY
```

2. 다음 기존 테스트를 실행하고 종료코드 0, 실패 0개를 확인한다. 메뉴/금액 렌더링, 실제 조회 경로와 응답, 급여월(생성월과 다름), 본인·테넌트·관리자 경계, 초안→확정→지급·버전·교부 멱등·지급 차액을 검증한다. 공식 게이트는 scripts/run_unit_tests.sh이며 종료코드 2는 실행 불가(게이트 미작동)로 통과가 아니다. Codex 샌드박스에서 docker 불가로 2가 나오면 테스트 실패로 기록하지 않고 RESULT에 “샌드박스 안 docker 불가 — 러너 본체 게이트에 위임”으로 기록한다. 러너 본체에서 동일 대상 종료코드 0·실패 0개 결과를 확보해야 수용을 확정한다.

```bash
bash scripts/run_unit_tests.sh tests/unit/test_obys_menu_payroll_slice.py tests/unit/test_obys_v41_route_contract.py tests/unit/test_obys_payroll_month_filter.py tests/unit/test_obys_v41_payroll_permissions.py tests/unit/test_obys_payroll_state_machine.py tests/unit/test_obys_payroll_payout_settlement.py
```

3. 문서 변경 무결성과 변경 파일 범위는 각각 아래 명령으로 검사한다. diff --check는 공백 무결성만 검사한다. status는 tracked/untracked 및 staged/unstaged 파일을 포함해 지정 문서 외 변경이 없는지 별도 판정한다. 시작 시 기존 변경이 있다면 보존하고 구분해 기록하며, 외부 변경이 남아 있으면 “지정 문서 외 변경 0개” 전체 판정을 통과로 쓰지 않는다.

```bash
set -e
git diff --check
git status --porcelain --untracked-files=all
python3 - <<'PY_SCOPE'
import subprocess
path = 'docs/specs/정본 문서 obys-v4approve  spec__spec:304b66102a6f.md'
entries = subprocess.check_output(['git', 'status', '--porcelain=v1', '-z', '--untracked-files=all']).split(b'\0')
entries = [entry for entry in entries if entry]
assert entries, '변경 문서 없음'
assert all(entry[:2] in (b' M', b'M ', b'MM', b'??') and entry[3:].decode() == path for entry in entries), entries
print('PASS: 지정 문서 외 변경 0개 (staged/unstaged/untracked 포함)')
PY_SCOPE
```

4. 실제 브라우저 수용은 합격 필수 조건이다. ACCT 급여 QA 담당이 격리 데이터로 아래 역할별 검사를 수행하고 작업 RESULT(러너 본체 수행 시 같은 작업의 검증 결과)에 환경·시각·역할 판정값·비식별 fixture id·단계·기대/실제 결과·HTTP 상태·증거 참조를 기록한다. 계정 토큰·급여 개인정보는 기록하지 않는다. 수행 불가/미실행은 사유와 미확정 상태를 기록하며 정적 경로 검사나 단위 테스트로 대체하지 않는다.

| 수용 계정 | 필수 절차와 기대 결과 |
| --- | --- |
| 급여 서비스 관리자(UI와 서버 모두 허용, 소속 사업자 접근 가능) | admin.html#payroll 제목 급여 현황, 월 선택·상세·계약 기준값·공제 검증·초안 저장/생성·확정 성공. 최신 confirmed의 /pay 성공 및 paid 전환, 최신 paid의 /payout 정정 성공과 명세 금액·status 보존. 버전 이력·차액 저장/완료/취소·PDF·동의 후 교부 및 최초 중복 발송 1회·명시적 재발송·초안 삭제를 계약대로 확인. draft의 /pay, paid의 /pay, confirmed의 /payout, 대체본의 양 API는 409 |
| workspace owner/admin이나 서비스 관리자 미충족 | 소속 사업자의 workspace 목록·월·상세 조회 성공. can_manage_onboarding=false이면 편집 진입 불가. 직접 호출한 저장·근태/계약 초안·확정·지급·지급액 정정·차액 변경·교부·삭제는 403, 데이터·감사 상태에 성공 변경 없음. 서비스 관리자도 겸하는 owner/admin은 위 성공 행 적용 |
| 일반 직원 | 직원 화면에서 본인 confirmed/paid 조회·PDF·본인 동의 성공. 타인·draft 노출 0건. 관리자 화면과 관리 API 거절, 타 테넌트 대상 403/404 |
| viewer·미인증·타 테넌트 | viewer 관리 거절, 미인증 재로그인/401, 타 테넌트 목록·상세·변경·PDF 접근 403/404; 노출·변경 0건 |

이 정적 경로 검사는 실제 브라우저 수용이나 전체 필드 스키마 검증을 대체하지 않는다. PRD와 공용 계약 잔여 항목은 위 추적 키별 종료 증거를 별도로 남긴다.
