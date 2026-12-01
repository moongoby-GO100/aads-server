# 정본 문서 상세 자동검수와 자동승인 기획

작성: 2026-11-06 KST, 세션 8bf0405a, 승인 범위 grant 88f137aa
판본 이력: 1.1.0 대표님 결정 카드(revise) 반영 — 6절 다음 경로 정의. 1.2.0 rev2 반려 반영 — 완료기준·기준값·롤백. 1.3.0 rev3 반려 반영 — 중지 변수명 정정, 복구 절차, 상한 집계 정의. 1.4.0 rev4 검수 지적(blocker 1·major 6·minor 4) 반영 — 심판과 reject 의 관계 명문화(6절), 승인 감사 방법 재정의(8절 AC-6), 카드 승인 경로의 중지·상한 공백과 후속 구현 단계 6 추가(4·6절), 실행 금지 범위 구분(0·6절), 측정 기준(T0·처리자·기간) 정정(8절), 비용 경보·심판 상한·일괄 취소 절차 보강(5·7절).

판본 이력 추가: 1.4.1의 미확인 구현 메모를 검증한 1.4.2 — 승인 경로 구분(3절), blocker 정규화와 심판 대상 정정(4·6절), D3 경보 근거 정정(7절), AC별 기준 시각·대기열 코호트·취소율 판정 시점·전체 승인 소급 감사·감사 회귀 테스트·AC-4 관측 상한 보강(8절). 원본 revision_id: 22ba7534-5199-4689-b595-9e9d4d75f18a.

판본 이력 추가: 1.4.3 — 1.4.2 재검수 6건 반영: 화면 사용자 흐름·복구 명세, 저장소별 품질·배포 증거, 과거 pass+blocker 감사 책임, 프로젝트별 집계, 감사 완료 시점, SQL 테넌트·프로젝트 범위 명시. 원본 revision_id: 7ca0dcfb-9c2d-4277-8776-a07267b4b9e7.

## 0. 목표
- 대표님이 문서 내용을 직접 판단하지 않아도, 꼼꼼한 자동검수를 통과한 문서만 자동으로 승인되게 한다. 통과의 정의는 4절 기준값(두 회사 최신 검토 pass, reject 없음, blocker·major 0, 점수·항목 하한, 결정적 검사 통과)이다.
- 통과하지 못한 문서는 사람 지시 없이 보완·판정·분할 경로로 넘기되, 어떤 경로도 검수 미통과 문서를 승인하지 않는다.
- 실행 범위: 검수 미통과 문서를 근거로 제품 코드 변경·DB 변경·배포를 실행하지 않는다. 허용되는 것은 문서만 고치는 러너(보완·읽기 전용 조사·분할)의 제출뿐이며, 이 러너 지시서에는 "코드·DB 수정 금지"와 push_only 가 들어 있다(`build_investigate_instruction`·`build_split_instruction`·`build_revise_instruction`).
- 정량 목표(제안값, 대표님이 조정): 8절 AC-3 의 자동승인 취소율 20% 이하, 대기 처리율 50% 이상. 미달은 실패가 아니라 기준값 재검토 신호다.

## 1. 배경 (실측)
- 정본 승인 API 는 사람 로그인만 허용한다 (`app/api/canonical_documents.py:65` human_login_required).
- 개편 전 AI 교차검토 지시는 "문서를 독립 검토하세요" 한 줄이었고 결과는 통과/반려 + 사유 글뿐이었다 (`app/services/doc_cross_review.py:172`).
- 모델별 통과율 편차: claude-sonnet-5-5 94%(32/34), claude-opus-5-5 69%(18/26), gpt-6.1-sol 49%(24/49). 조회 기준: `project_document_reviews` 의 2026-11-06 기획 시점까지 누적 verdict(pass/reject) [DB 조회]. 이 편차가 '두 회사 모두 통과'를 요구하는 근거다.
- 승인 대기 41건(D2 14, D3 27, 기획 시점). 마이그레이션 적용 승인 문서(contract)는 DB 변경 관문이다.
- 자동승인 실적: 2026-11-06 13시대 `project_document_events` 에서 `action='approved' AND actor_id='system:doc-auto-approver'` 는 0건이다(사람 승인 27건은 별도 처리자). 8절 AC-3 의 기준선이다. [DB 조회]

## 2. CEO 결정
- 검수를 꼼꼼히 하고, 통과하면 shadow 기간 없이 바로 자동승인한다.
- 대표님은 참고검토만 하고 수정이 필요할 때만 수정 요청한다.
- 자동 보완 2회에도 통과하지 못한 문서도 수동 지시 없이 6절의 다음 경로로 넘긴다.
- 2026-11-06 12:1x KST: D3 교차검토 하루 상한을 일단 무제한으로 푼다(`app/services/doc_tier.py`, 양의 정수 env 로 재설정 가능, 커밋 c6863c67). 비용 경보는 7절.

## 3. 범위 / 비목표
- 범위: 교차검토 채점, 자동승인 판정, 자동 보완(최대 2회), 보완 실패 후 자동 처리(6절), 일일 요약·참고검토 화면, 승인 사후 감사(8절 AC-6).
- 자동승인 대상이 아닌 문서와 그 처리:
  - report 종류: 판정에서 `kind_report` 로 건너뛰며 자동 보완·6절 경로에도 들어가지 않는다(`doc_auto_fix._is_candidate`·`plan_auto_fix` 는 hold 만 다룸). report 는 자동 처리 없이 수동 검토 대상으로 남는다.
  - 마이그레이션 적용 문서(migration-apply-*, 키/제목에 migration 이 있는 contract): 정본 자동승인 제외. DB 적용은 배포 때 `scripts/release_migration_autoverify.py` 5단계 검증으로만 판정한다.
  - 고위험(GO100/KIS·보안) 중 4절 기준 미달, 시크릿 패턴이 남은 문서: 자동승인하지 않고 6절 ceo_card 로 올린다.
- 승인 경로 확인(이번 저장소 읽기 조사): `app/services/mockup_review_service.py`의 `_approval_gate()`는 `approve_review()`가 호출하는 목업 자산 변조·참조·완전성 검사다. 정본 문서 자동승인은 `app/services/doc_auto_approval.py`의 `maybe_auto_approve()`와 `app/api/canonical_documents.py`의 `approve_revision_in_tx()` 경로다. 1.4.1 말미의 runner-710ea254 메모는 대상 지시서·보고서 원문과 열람 참조가 없어 이 계획의 단계로 연결할 증거가 없으며, 함수명 일치만으로 4절 단계나 승인 기준을 바꾸지 않는다. 해당 메모의 위치 확인은 위 코드로 종결하고 외부 보고서의 주장·구현 완료 여부는 이 계획의 근거로 채택하지 않는다. 이 메모로 인한 단계 추가·조항 변경은 없으며, 영향은 이 3절의 경계 명시뿐이다.
- 바꾸지 않는 것: 웹 승인 API 의 사람 로그인 검사, 4절 자동승인 기준값.
- 비목표: 사람이 직접 한 승인(처리자가 `system:` 이 아닌 승인)의 사후 감사. 감사 대상은 처리자 `system:doc-auto-approver` 의 승인뿐이다.

### 3.1. 참고검토 화면 명세 (단계 3-화면)
- 대상 사용자: 사람 로그인한 대표님과 정본 검토 권한이 있는 운영 담당자. 수정 요청·승인 취소는 서버 권한 검사에 통과한 사용자만 수행한다.
- 첫 진입: 프로젝트의 정본 문서 화면에서 참고검토 목록으로 진입한다. 선택 프로젝트·관측 기간·자동승인 모드와 자동승인/보류 건수, 대표님 판단 필요 목록을 표시한다. 각 행은 문서 키·제목·판본·상태·지적 요약·처리 시각을 표시하고 문서 상세로 연결한다. 빈 목록과 조회 중 상태를 구별한다.
- 반복 사용: 목록 확인 → 문서 상세에서 해당 판본 본문·회사별 검토·점수·보류 사유 확인 → 수정 요청 또는 승인 취소 → 목록으로 복귀해 서버 재조회로 결과 확인 순서다. 수정 요청은 대상 판본과 요청 내용을 확인한 뒤 제출하고 요청 식별자·처리 상태를 표시한다. 승인 취소는 대상 승인 판본과 영향을 확인한 뒤 archive를 요청하고 승인 표시가 사라졌는지 재조회한다. 대표님 판단 필요 행은 사유와 카드의 pending/승인/거절 상태를 표시하며, 카드 승인이 문서 승인이 아님을 표시한다.
- 실패 복구: 조회 실패는 오류와 재시도 버튼을 표시하고 프로젝트·필터를 보존한다. 권한 만료는 재로그인 후 재조회한다. 수정 요청 실패는 입력을 보존하며, 응답 유실은 서버 상태·요청 식별자를 먼저 조회해 중복 제출을 막는다. 판본 충돌은 최신 본문·검토를 다시 읽고 재확인한다. 취소 실패 시 성공 표시를 하지 않고 현재 승인 상태를 재조회한 뒤 재시도한다. 로딩 중 중복 클릭을 막는다.
- 범위/비범위: 위 목록·상세 연결·수정 요청·승인 취소·판단 필요 목록과 성공/빈 상태/오류 복구를 구현 범위로 한다. 승인 기준 편집, 일괄 취소, 사람 인증 우회는 포함하지 않는다. 승인된 기존 디자인 revision은 제공되지 않았으므로 특정 디자인 정본을 재사용했다고 주장하지 않는다. 본 절을 단계 3-화면의 신규 상호작용 명세로 삼으며, 기존 디자인 재사용을 채택할 경우 구현 전 document_key·version·revision_id와 적용 화면을 증거에 명시하고 본 절의 요구를 모두 충족한다.

## 4. 단계와 자동승인 기준값 (모두 push_only, 배포는 별도 승인)
| 단계 | 러너 | 내용 | 선행 |
|---|---|---|---|
| 1 | runner-2602a50f | 상세 자동검수: 문서 종류별 채점표, 항목별 점수 JSON, blocker 1건 이상이면 반려, 형식 오류 응답은 attempt_failed, 시크릿 부분 정제, ceo_brief | — |
| 2 | runner-86430d62 | 자동승인 정책(기본 on): 아래 기준값, 내부 서비스 경로 승인 + 처리자 기록. 마이그레이션 승인 문서 영구 제외 | 1 |
| 3 | runner-8a3b6504 | 일일 요약(자동승인·보류), 참고검토 조회 API, 수정 요청 API | 2 |
| 3-화면 | runner-f92de71a | 참고검토 화면, 수정 요청·승인 취소 버튼, 대표님 판단 필요 목록 | 3 |
| 4 | runner-bbd01643 | 보류 문서 자동 보완: 지적을 피드백으로 새 판본 러너 자동 제출 → 자동 재검수 | 3 |
| 5 | runner-c392359f | 자동 보완 2회 실패 후 자동 처리(6절 경로) | 4 |
| 6 | 미배정(이 판본 승인 후 제출) | 후속 구현 4건: (a) 카드 승인 경로의 중지·총횟수 검사(6절), (b) 심판 호출 상한(7절), (c) 승인 사후 감사 함수·스크립트(8절 AC-6), (d) D3 예약 건수 경보 필드(7절) | 5 |

단계 1의 blocker 처리는 `app/services/doc_review_rubric.py`의 `finalize_review()`가 pass 응답도 reject로 정규화한다. 따라서 정상 저장된 최신 pass 검토에는 blocker가 남지 않는다. 원시 모델 응답의 pass와 최종 저장 verdict를 구별한다.

단계 6 은 아직 구현되지 않았다. 아래 6절·7절·8절에서 "단계 6 에서 구현"이라고 적은 것은 현재 코드에 없는 것이며, 현재 동작은 "현재 동작"으로 구분해 적는다.

자동승인 기준값 (`app/services/doc_auto_approval.py`, 2026-11-06 origin/main):
| 항목 | 값 | 설정 |
|---|---|---|
| 통과 회사 | anthropic·openai 둘 다 최신 검토 pass | `REQUIRED_PROVIDERS` |
| 지적 | blocker 0, major 0 (minor 허용, 고위험은 2건 이하) | evaluate holds, `HIGH_RISK_MAX_MINOR` |
| 종합 점수 하한 | 0.85 (고위험 0.90) | `DOC_AUTO_APPROVE_MIN_SCORE` / `DOC_AUTO_APPROVE_HIGH_RISK_MIN_SCORE` |
| 항목별 최저 점수 | 0.70 | `DOC_AUTO_APPROVE_MIN_CRITERION` |
| 대상 조건 | D2·D3, 목표 연결, 최신 판본, 결정적 검사 통과, report·마이그레이션 아님 | `ELIGIBLE_TIERS`, `_skip_reasons` |
| 승인 처리자 | `system:doc-auto-approver` | `ACTOR` |

## 5. 안전장치 · 즉시 중지 · 복구
- 웹 승인 API 의 사람 로그인 검사는 유지한다. 자동승인은 내부 서비스 경로로만 한다.
- 즉시 중지 스위치(코드 확인: `auto_approve_mode()` 는 `DOC_AUTO_APPROVE`, `auto_resolve_mode()` 는 `DOC_AUTO_RESOLVE` 를 읽는다):
  - `DOC_AUTO_APPROVE=off` — 자동승인 정지. `shadow` — 판정만 기록하고 승인하지 않음. 미설정·이상한 값은 on. 이 스위치는 `maybe_auto_approve()` 가 읽는다. 순수 판정 함수 `evaluate()` 는 이 값을 읽지 않는다.
  - `DOC_AUTO_RESOLVE=off` — 6절 자동 처리 정지. 현재 동작: 자동 경로(`maybe_auto_resolve`·`schedule`)는 멈추지만 대표님이 이미 만들어진 카드를 승인했을 때의 제출 경로(`on_card_approved`)는 이 값을 읽지 않는다. 6절의 단계 6(a)에서 닫는다.
  - 반영: 운영 env 에 넣고 API 블루그린 배포. 중지 검증: 반영 시각 이후 `SELECT count(*) FROM project_document_events e JOIN project_document_heads h ON h.id=e.head_id WHERE h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT') AND e.action='approved' AND e.actor_id='system:doc-auto-approver' AND e.created_at > <반영시각>` 가 다음 매시 15분 판정(aads-doc-auto-approval-sweep) 뒤에도 0. 사람 승인은 처리자가 달라 이 집계에 섞이지 않는다.
- 잘못된 승인 취소: 정본 화면의 승인 취소(archive). 반영 확인: `SELECT h.approved_revision_id FROM project_document_heads h WHERE h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT') AND h.project_key=<P> AND h.document_key=<key>` 가 취소한 판본이 아니고, `approved_brief()`(호출 때마다 DB 조회) 결과에 그 key 가 없다.
- 일괄 점검·취소(중지 직후): 일괄 취소 API 는 없다. 대상 조회 → 문서별 archive 순서로 한다.
  1. 대상 조회: `SELECT e.project_key, h.document_key, e.revision_id, e.created_at FROM project_document_events e JOIN project_document_heads h ON h.id=e.head_id WHERE h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT') AND e.action='approved' AND e.actor_id='system:doc-auto-approver' AND e.created_at >= <T0> AND h.approved_revision_id=e.revision_id ORDER BY e.created_at`
  2. 위험 분류(8절 AC-6 감사 스크립트의 `violation`·`needs_review` 줄)가 있는 건부터 정본 화면 승인 취소 또는 `POST /api/v1/projects/{project}/documents/{key}/archive`.
  3. 확인: 위 조회의 `h.approved_revision_id=e.revision_id` 조건에서 취소한 건이 빠진다.
- 배포 복구 두 단계를 구분한다.
  - 컷오버 중 실패: deploy.sh 가 라우팅을 직전 색으로 자동 복귀한다(`rollback_cutover_after_sidecar_failure`).
  - 배포 완료 후 문제 발견: standby 도 새 이미지로 동기화되므로 색 전환으로는 이전 코드로 돌아가지 않는다. 배포 전에 `deploy_runs` 의 직전 성공 SHA 를 기록해 두고, 그 SHA 를 DEPLOY_ONLY 러너로 다시 배포한다. 확인: 두 슬롯 이미지 태그가 이전 SHA, health-check 200.
- 승인본은 에이전트 맥락에 주입되므로(`context_builder.py:790`) blocker 0건을 필수로 둔다.

## 6. 자동 보완 2회 실패 후 다음 경로 (구현: `app/services/doc_auto_resolve.py`)
- 고위험·마이그레이션·시크릿 분류는 매 판정 시점(`classify_risk`·`_skip_reasons`, 판본마다)에 다시 한다. split 으로 나뉜 문서도 각자 새 판본으로 같은 분류를 받는다.
- 처리 상한(코드 확인: `total_used()`): 문서당 4회 = 자동 보완 러너 제출 수 + 6절 후속 러너 제출 수(investigate·split·카드 승인 후 러너). 독립 심판(adjudicate) 호출과 카드 생성은 이 집계에 들어가지 않는다.
- 독립 심판과 reject 의 관계(코드 확인: `run_adjudication`·`adjudication_excluded_ids`·`evaluate`):
  - 심판은 지적(issue) 단위 판정이며, 기록은 `attempt_failed` 행에 `adjudication.excluded_issue_ids` 로 남는다. 원 검토 행의 verdict(pass/reject)와 점수는 바꾸지 않는다.
  - invalid 로 판정된 지적은 `_issue_counts` 의 blocker·major·minor 집계에서만 빠진다. 지적 내용(digest)이 그대로일 때만 인정한다.
  - 회사별 최신 검토에 reject 가 있으면 `reject_present` 로 계속 보류된다. 점수 하한·항목 하한·두 회사 pass 요건도 그대로다. 따라서 심판으로 reject 판본이 승인되는 경로는 없다.
  - 심판으로 승인이 가능한 경우는 "두 회사 모두 최종 저장 verdict가 pass 이고 점수·항목 하한을 넘었지만 major 지적이 남아 보류된" 판본뿐이며, 고위험 문서는 심판 제외를 적용하지 않는다(`assess`).
  - blocker가 있는 응답은 단계 1에서 reject로 저장되므로 심판이 그 blocker를 invalid로 보더라도 reject는 남고 승인되지 않는다. 과거의 비정상 pass+blocker 자료를 정상 승인 사례로 간주하지 않는다. 단계 6(c) 담당 러너가 감사에서 승인 당시 유효한 pass 검토에 blocker가 남은 자료를 심판 제외보다 먼저 검사해 `violation: pass_with_blocker`로 분류한다. 당시 원자료가 부족하면 `needs_review: blocker_history_missing`으로 남긴다. 측정 담당자가 문서별 재검토 요청과 후속 판본·검토 id를 기록하며 원 검토 행을 덮어쓰지 않는다. 완료 판정은 대상 전 건의 분류·담당자·후속 재검토 결과가 기록되고 미해결 violation이 0건인 때이며, 미확인 자료를 정상으로 세지 않는다.
  - 그러므로 8절 AC-6 의 위반 정의("승인 시점 최신 검토에 reject 가 있음")와 충돌하지 않는다. 심판 제외는 AC-6 감사에서도 같은 함수로 반영한다.

| 경로 | 언제 | 하는 일 | 승인으로 이어지는 방법 |
|---|---|---|---|
| adjudicate(독립 심판) | 남은 지적의 타당성 자체가 쟁점일 때 | 이 판본을 검토하지 않은 다른 회사 모델이 지적마다 valid/invalid 판정. invalid 는 근거와 함께 attempt_failed 로 기록 | invalid 지적만 집계에서 빼고 4절 기준으로 `maybe_auto_approve` 를 다시 돈다(위 관계 참조). 심판 자체가 실패하면 보류 유지 |
| investigate(사실 조사) | 지적이 코드·DB·운영값 사실 확인 문제일 때 | 러너 1건이 읽기 전용으로 조사해 근거를 붙인 새 판본 작성(코드·DB 수정 금지) | 새 판본이 교차검토·4절 기준을 다시 거친다 |
| split(범위 분할) | 지적이 2개 이하 절에 몰려 있을 때 | 쟁점 절을 별도 문서(`<key>-open-items`)로 분리, 본 문서는 합의된 부분만 남김 | 분리된 각 문서가 각각 교차검토를 거친다 |
| ceo_card(대표님 결정 카드) | 정책 판단이 필요하거나 3절의 고위험 미달·시크릿 문서일 때 | 권장안(revise) 카드 1장을 올린다(`build_card_steps`). 분리를 원하면 정본 화면 '수정 요청'에 적고, 유지는 카드 거절로 한다 | 승인하면 러너가 새 판본으로 반영 → 다시 교차검토. 무응답·거절이면 승인하지 않음 |
| none | 상한 소진·자동 처리 꺼짐 | 보류 사유만 일일 요약에 남김 | 승인되지 않음 |

- 심판 반복(현재 동작): `is_adjudication_row()` 는 실패 기록도 '심판 실시'로 센다. 한 판본에서 심판은 최대 1회이고, 실패해도 같은 판본에서 다시 하지 않고 남은 지적으로 다음 경로를 정한다(`test_adjudication_failure_falls_through_without_repeat`). 아직 막히지 않은 것은 "판본이 새로 생길 때마다 1회씩" 호출되는 누적량이다(7절).
- 카드 승인 경로(현재 동작): `on_card_approved()` → `_submit_locked(want='card')` 는 `auto_resolve_mode()`·`total_used`·일일 상한(`DOC_AUTO_FIX_DAILY_LIMIT`)을 검사하지 않는다. 이미 만들어진 카드를 대표님이 승인하면 `DOC_AUTO_RESOLVE=off` 이거나 문서당 4회를 넘은 뒤에도 러너가 제출될 수 있다. 카드 자체는 `classify_block` 이 mode·total_limit 를 통과한 시점에만 만들어지고(판본당 1장, `find_card`), 러너 제출은 판본·카드당 멱등이라 무제한 증폭은 아니지만, 중지·상한의 의미는 훼손된다.
- 단계 6(a) 결정: 카드 승인 경로도 잠금 안 제출 직전에 (1) `auto_resolve_mode()` 가 off 면 제출하지 않고 `mode_off` 를 기록, (2) `total_used >= DOC_AUTO_RESOLVE_TOTAL_LIMIT` 이면 제출하지 않고 `total_limit` 를 기록한다. 일일 상한은 대표님이 직접 누른 승인이므로 예외로 두고 로그에만 남긴다. 제출이 막히면 카드는 결정 완료로 남고 일일 요약 보류 사유에 이유를 적는다.
- 실행 범위(0절과 같음): 어느 경로도 검수 미통과 판본을 승인하지 않으며, 그 판본을 근거로 제품 코드 변경·DB 변경·배포를 실행하지 않는다. 문서만 고치는 러너(investigate·split·카드 반영)의 제출은 허용된다.

## 7. 리스크
| 리스크 | 대응 |
|---|---|
| 독립 심판 모델이 타당한 지적을 invalid 로 판정 | 판정 근거 기록·일일 요약 노출, archive 로 취소. 심판은 reject·점수·두 회사 요건을 바꾸지 못하므로(6절) 영향은 정상 저장된 pass 판정 판본의 major 지적에 한정(원시 pass+blocker는 reject 정규화) |
| 심판 호출 누적 상한 없음(판본당 1회만 막힘) | 단계 6(b): 문서당 누적 심판 3회(`ADJUDICATION_PER_DOCUMENT_LIMIT`), 테넌트 하루 심판 10회(`ADJUDICATION_DAILY_LIMIT`)를 코드 상수로 둔다(제안값. 자동 보완 하루 10건과 같은 크기). 초과하면 심판 없이 다음 경로(ceo_card)로 간다. 집계는 `project_document_reviews` 의 심판 행(`[DOC_ADJUDICATION]` 태그). 그 전까지 일일 요약에서 문서별 심판 건수를 감시 |
| 카드 생성 증가 | 카드는 LLM 호출 없이 DB 행만 만들고 판본당 1장(`find_card`)이다. 판본은 상한이 있는 러너(문서당 4회)나 사람 수정으로만 생기므로 별도 상한은 두지 않는다 |
| 카드 승인 경로가 중지·상한을 우회 | 단계 6(a)로 닫는다(6절). 닫기 전 비상 중지는 `DOC_AUTO_RESOLVE=off` 에 더해 대기 중 카드를 거절한다 |
| 자동 보완·조사 러너 비용 증가 | 자동 보완 하루 10건(`DOC_AUTO_FIX_DAILY_LIMIT`), 문서당 러너 4회 상한 유지 |
| D3 검토 상한 해제로 검토 비용 증가 | 경보 임계(제안): 하루 D3 예약 60건 초과를 유지한다. 기존 11/05 18건·11/06 20건은 집계 시점·범위가 보존되지 않아 13시대 26건과 비교할 수 없으며 임계값 산식의 근거에서 제외한다. 확인 가능한 기준은 기존 기록의 2026-11-06 13시대 당일 누적 예약 26건이다(일 마감값 아님). 60건은 관측 최대의 3배가 아니라 대표님 조정 전의 고정 비용 경보 제안값이다. 동일한 review_day·테넌트 범위에서 26/60=43.3%로 비교하며 초과 조건은 count > 60이다. 단계 6(d): 일일 요약 응답(`/documents/auto-approval-digest`)에 `d3_reserved_today` 와 `d3_over_threshold` 필드를 추가하고, 초과 시 대표님 판단 필요 목록에 노출한다. 대표님이 정하면 `AADS_DOC_TIER_D3_DAILY_LIMIT` 에 양의 정수를 넣고 배포. 측정: `SELECT review_day, count(*) FROM document_cross_review_budget WHERE review_day=<KST 날짜> GROUP BY review_day`와 조회 시각(KST)·테넌트 범위를 함께 남긴다. 기존 26건은 당시 조회 기록이고 이번에 재측정한 값이 아니다. `review_day`는 예약 로직의 KST 날짜 기준으로 맞추며 세션 시간대에 따라 달라지는 CURRENT_DATE를 쓰지 않는다. 같은 테넌트의 예약만 경보에 집계하고 과거 26건의 테넌트 범위를 증명할 원자료가 없으면 비교는 참고로만 표시한다. 채팅 보고는 이 필드를 읽는 별도 작업이며 이 기획 범위 밖이다 |
| 대표님 카드 미응답 시 보류 지속 | 무응답은 승인하지 않는 쪽으로 남긴다(의도된 동작) |
| 사후 감사의 오탐(결정적 검사가 감사 시점 저장소 기준으로 다시 돌아 경로가 바뀐 경우) | 감사 결과를 `violation`(검토·점수·reject 위반)과 `needs_review`(결정적 검사만 달라짐)로 나누고, 자동 취소는 하지 않는다 |

## 8. 완료기준 (수용기준)
측정 시각은 단계마다 분리한다. AC-2의 성공 배포 행에서 단계 2의 시각을 T2, 단계 4를 T4, 단계 5를 T5, 단계 6(a~d) 전체가 포함된 최종 배포의 시각을 T6로 확정하고 각 deploy id·전체 SHA·phase_completed_at을 증거에 남긴다. `deploy_runs`에는 finished_at이 없으므로 phase_completed_at을 쓴다. 같은 배포에 여러 단계가 들어가면 같은 시각을 쓰되 단계별 매핑을 남긴다.

| AC | 기준 시각과 판정 시점 |
|---|---|
| AC-1 | 단계 1~6(3-화면 포함) 각각의 러너 완료 및 해당 저장소 SHA의 main 반영 시점. 운영 관측 창과 무관 |
| AC-2 | 단계 2·4·5·6 각각의 성공 배포를 확인해 T2·T4·T5·T6 확정. 단계 3-화면의 대시보드 성공 배포 시각 TUI도 별도로 확정 |
| AC-3 | T0=T6, T1=T6+72시간. (a)·(c)는 T1에 집계, (b)는 T6+144시간에 최종 판정 |
| AC-4 | T0=T4, T1=T4+72시간. 러너 제출·완료·판본 등록·재검수 모두 이 반개구간 안에서 확인 |
| AC-5 | 단계 5 및 6(a·b) 구현의 고정 입력 테스트. T5·T6 이후 운영 관측은 보조 증거 |
| AC-6 | 첫 자동승인 이벤트 시각 A0부터 T6+72시간까지 전량 1회 소급 감사. 첫 증분 [T6+72시간,T6+144시간)까지 감사한 뒤 완료 판정; 이후 72시간 감사는 상시 운영 |
| AC-6-테스트·AC-7·AC-9·AC-10 | 각 담당 단계의 고정 입력 테스트. AC-6-테스트·9·10은 단계 6, AC-7은 단계 2 |
| AC-8 | T6+72시간 시점의 화면 또는 동일 구간으로 정합성을 확인한 응답 |

대상은 운영 테넌트 `2d701a8c-9596-4757-8588-faa4f7837112`의 AADS·GO100·NTV2·ACCT 전체 프로젝트다. 아래 모든 이벤트·판본·러너 SQL은 head/job의 tenant_id와 project_key/project를 이 범위로 제한한다. `<T0>`·`<T1>`은 해당 AC의 위 매핑을 사용한다. AC-6은 별도로 `<A0>`·`<A1>`을 쓴다.

AC-3(c)의 T0 대기열은 배포 뒤 현재 API를 호출한 결과로 소급 주장하지 않는다. T6 확정 직후 읽기 전용 트랜잭션에서 다음 SQL로 T6 당시의 판본과 상태 이벤트를 재구성한다. 저장소 근거는 `app/services/canonical_review_digest.py`의 `_QUEUE_SQL`·`fetch_review_queue`다. 문서 키별로 최신 판본을 T0 이전으로 제한한 다음 그 판본의 마지막 상태가 review인 건만 고른다.

```sql
WITH latest_at_t0 AS (
  SELECT DISTINCT ON (r.head_id) r.*
  FROM project_document_revisions r
  WHERE r.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid
    AND r.project_key IN ('AADS','GO100','NTV2','ACCT')
    AND r.created_at <= <T0>
  ORDER BY r.head_id, r.revision DESC
)
SELECT h.tenant_id, h.project_key, h.document_key, h.id AS head_id,
       r.id AS revision_id, h.kind, r.doc_tier, r.author_model, r.author_provider,
       r.title, char_length(r.content) AS char_count, ev.id AS event_id,
       ev.created_at AS review_at
FROM latest_at_t0 r
JOIN project_document_heads h ON h.id=r.head_id
JOIN LATERAL (
  SELECT e.id, e.action, e.created_at
  FROM project_document_events e
  WHERE e.head_id=h.id AND e.revision_id=r.id AND e.created_at <= <T0>
    AND e.action IN ('review','approved','archived')
  ORDER BY e.id DESC LIMIT 1
) ev ON true
WHERE ev.action='review'
ORDER BY h.project_key, h.document_key;
```

이 조회는 이력 보존을 전제로 한다. head의 kind·문서 키 변경 이력이나 승인 참조 변경으로 상태 이벤트와 실제 승인 상태가 불일치하면 별도 이력으로 T0 값을 복원하고, 복원 불가 시 측정 불가로 남긴다. 이 결과에 API와 같은 `revision_metadata`의 판본 기반 tier 계산을 적용해 D1·SPLIT을 제외한다. tier가 저장되지 않았거나 과거 분류에 쓰인 메타데이터를 복원할 수 없으면 추측해 분모를 만들지 않고 AC-3(c)를 측정 불가로 표시한다. head의 현재 latest_revision_id·approved_revision_id로 과거 상태를 덮지 않는다. 이력 유실·수정으로 재구성이 불가능한 경우도 통과로 처리하지 않는다.

측정 담당자는 T6 확정 직후 조회 결과를 운영 증거 보관소의 이 릴리스 전용 디렉터리 `canonical-doc-auto-approval-plan/<전체 SHA>/`에 `queue-at-t0.json`으로 저장한다(서비스 코드 경로가 아닌 측정 산출물). tenant·project·document_key·head_id·revision_id·상태 event_id·T0·SQL·조회 시각·분류 코드 SHA·파일 SHA-256을 함께 보존한다. 키 집합 Q0와 분모 N=|Q0|를 확정한 뒤 수정하지 않는다. 대기열 API 응답은 보조 비교 자료로만 저장한다.

AC-3(c) 분자는 Q0의 `(tenant, project, document_key)`만 대상으로 문서당 최대 1건 센다. [T0,T1) 안에 같은 head 또는 그 후속 판본에서 `project_document_events.action='approved'`인 이벤트가 있는 문서 수 C를 처리 완료로 정의하고 C/N을 주 처리율로 쓴다. 처리자별(자동승인·사람 승인)을 별도 표시해 자동화 효과를 혼동하지 않는다. T0 이후 신규 키는 제외한다. split의 새 `-open-items` 키는 분모·분자에 추가하지 않으며 본 문서의 승인만 원 키에 반영한다.

6절 경로의 안전한 종료는 별도 수치로 빠짐없이 남기되 승인 처리율에 합산하지 않는다. adjudicate는 심판 행과 후속 승인 또는 보류 결과, investigate·split은 마커로 연결된 pipeline_jobs의 done과 source_task_id로 연결한 판본·검토 행, ceo_card는 find_card로 찾은 카드 id·decision·시각 및 후속 결과, none은 일일 요약의 문서 키·사유·생성 시각으로 증명한다. 카드 pending·거절·none 사유만 남은 문서는 보류로 센다. 진행 중 러너는 처리 완료가 아니다. `queue-outcomes.json`에 Q0 전 항목의 상태·근거 id·시각을 저장하며 승인 C·보류·진행·미처리의 합계가 N과 일치해야 한다. N=0이면 처리율은 N/A이며 50% 달성을 주장하지 않고 관측을 연장해 비어 있지 않은 별도 72시간 코호트를 측정한다. 기존 창의 결과도 보존한다.

| # | 기준 | 판정 방법 | 기대값 |
|---|---|---|---|
| AC-1 | 단계별 러너 품질 | API 단계는 aads-server, 단계 3-화면은 aads-dashboard에서 각각 러너 결과의 단위 테스트 실행기 종료코드·AI 리뷰 verdict·`git merge-base --is-ancestor <해당 저장소 sha> origin/main`을 확인하고 저장소명·전체 SHA·검증 시각을 기록 | 종료코드 0, APPROVE, 포함 |
| AC-2 | 운영 배포 | `SELECT id,status,release_sha,phase_completed_at FROM deploy_runs WHERE release_sha LIKE '<배포 SHA 12자리>%' AND status='success' ORDER BY id DESC LIMIT 1`, 두 슬롯 이미지 태그, `/api/v1/ops/health-check` | status=success 1행(그 행의 phase_completed_at = 해당 단계 T2·T4·T5·T6), 두 슬롯 모두 그 SHA·healthy, HTTP 200. 단계 3-화면은 aads-dashboard의 별도 blue-green 배포 기록(id·저장소·전체 SHA·완료 시각 TUI), 두 대시보드 슬롯의 동일 이미지 digest·SHA·healthy, 라우팅된 참고검토 화면 HTTP 200 및 동작 확인을 모두 보존한다. API 배포 기록으로 대체하지 않는다 |
| AC-3 | 자동승인 실제 발생과 효과 | (a) `SELECT count(*) FROM project_document_events e JOIN project_document_heads h ON h.id=e.head_id WHERE h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT') AND e.action='approved' AND e.actor_id='system:doc-auto-approver' AND e.created_at >= <T0> AND e.created_at < <T1>` (b) 취소율 = (a)의 고유 승인 event_id 중 그 승인 시각 이상·72시간 미만에 같은 head·판본의 `action='archived'` 이벤트가 있는 승인 건수 / (a). archive 행 중복은 승인 건당 한 번만 세며 최종 판정은 T0+144시간. (a)=0이면 N/A로 남기고 실제 승인 1건 이상 기준 미충족 (c) 위 절차의 고정 Q0를 분모로 한 승인 처리율 C/N. 모든 상태 근거와 안전한 종료 수치는 별도 기록하며 보류는 승인 처리에 합산하지 않음 | (a) 1건 이상(기준선 0건) (b) 20% 이하 (c) 50% 이상. (b)·(c)는 제안값이며 미달은 기준값 재검토 신호 |
| AC-4 | 보류→자동보완→재검수 | T0=T4, T1=T4+72시간. `pipeline_jobs.instruction ~ 'DOC_AUTO_FIX_OF:'`이며 created_at과 완료 시각이 모두 [T0,T1)에 있는 done 러너 1건 + source_task_id=job_id로 연결한 새 판본과 그 판본의 [T0,T1) 검토 행. 보류 입력이 없으면 운영 결과는 N/A로 남기고, 고정 입력 통합 테스트로 보류→제출→새 판본→재검수 연결을 증명하되 운영 실적 통과로 대신하지 않는다. 운영 1건 이상은 충족할 때까지 미충족이며 별도 72시간 연장 창의 결과를 보존한다 | 각 1건 이상 |
| AC-5 | 6절 다섯 경로가 끝까지 처리됨 | 운영 관측이 아니라 고정 입력 테스트로 판정한다(관측 기간에 발생하지 않은 경로는 테스트로 증명하고, 운영 관측은 보조 자료로만 적는다). 경로별 테스트: adjudicate — 심판 기록 후 판정 결과, 심판 실패 시 승인 0(`test_adjudication_failure_falls_through_without_repeat`), 상한 소진 시 심판 미호출(단계 6(b) 신규). investigate·split — 러너 제출 1건 멱등(`test_investigate_submits_one_job_with_marker_and_is_idempotent`, `test_split_submits_open_items_instruction`), split 은 본 문서와 `-open-items` 문서 양쪽이 각각 교차검토 대상이 됨을 신규 테스트로 확인. ceo_card — 카드 승인(러너 제출 1건 `test_card_approval_submits_chosen_option_once`)·거절·무응답(제출 0 `test_no_answer_means_no_approval_and_no_submit`) 각각, 승인 뒤 새 판본이 교차검토 대상이 됨. none — 보류 사유가 일일 요약에 남음(`test_digest_needs_ceo_new_fields_and_auto_fixing_split`) | 테스트 전부 통과. 다섯 경로 각각 성공 또는 '안전한 보류'로 종료, 심판 실패·상한 소진 뒤 승인 0건 |
| AC-6 | 미통과 판본 승인 0건(사후 감사) | 현재 `assess()` 는 이미 승인된 판본을 `already_approved`, 최신이 아닌 판본을 `not_latest_revision` 으로 건너뛰므로 승인 뒤에는 쓸 수 없다. 단계 6(c)에서 읽기 전용 감사 함수 `audit_approval(conn, event)`와 감사 스크립트를 만든다. 스크립트는 현재 파일이 아니라 신규 예정 산출물이며, 위치는 scripts 디렉터리, 파일명은 doc_auto_approval_audit.py다. 실행 인자는 `--since <A0> --until <A1>`로 한다. 아래 전체 소급 감사 절차를 따른다. 동작: 승인 이벤트 시각 이전의 검토·심판 행만 읽고, 승인 이벤트 시각에 이미 더 높은 revision이 존재했는지 먼저 검사해 있으면 `violation: not_latest_at_approval`로 판정한다. 그 후 head 사본을 승인 당시의 "최신·미승인"으로 바꿔 `evaluate()` 를 호출한다(DB 쓰기 없음, 심판 제외는 `adjudication_excluded_ids`·고위험 미적용을 `assess` 와 같이 반영). 검토는 `_latest_by_model` 과 같은 기준인 모델별 최신(attempt_failed 제외)으로 읽으므로 같은 회사 다른 모델의 reject 도 잡는다. 출력은 이벤트당 한 줄 JSON이며 필드는 event_id, project, document_key, revision_id, result(ok 또는 violation 또는 needs_review), reasons 배열이다. 승인 이후 새 판본·검토는 판정 입력에서 제외한다. 승인 당시 상태·목표 연결 등의 이력이 부족하면 needs_review로 기록하고 ok로 추정하지 않는다. 사전 필터 SQL: `SELECT e.id FROM project_document_events e JOIN project_document_heads h ON h.id=e.head_id WHERE h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT') AND e.action='approved' AND e.actor_id='system:doc-auto-approver' AND e.created_at >= <A0> AND e.created_at < <A1> AND EXISTS (SELECT 1 FROM (SELECT DISTINCT ON (r.reviewer_model) r.verdict FROM project_document_reviews r WHERE r.revision_id=e.revision_id AND r.created_at <= e.created_at AND r.verdict IN ('pass','reject') ORDER BY r.reviewer_model, r.created_at DESC, r.id DESC) l WHERE l.verdict='reject')` | 전체 소급 구간 사전 필터 0건, 감사 출력의 `violation` 0줄. `needs_review` 는 건별로 사유를 기록 |
| AC-6-테스트 | 감사가 위반을 실제로 잡는지 | 위반 주입: 승인 당시 (1) 최신 reject 1건 (2) 한 회사만 pass (3) 점수 하한 미달 (4) 같은 회사 다른 모델의 reject 각각 violation. 정상 회귀: 정상 승인 1건과 정상 승인 뒤 새 판본이 생긴 1건은 각각 ok. 추가 음성: 승인 당시 이미 더 높은 revision이 있던 경우는 not_latest_at_approval로 violation. 과거 pass+blocker 및 해당 원자료 유실 입력을 각각 추가해 violation과 needs_review 분류를 확인한다. 모든 자료는 승인 이벤트 전후 시각을 고정하고 DB 쓰기 0도 확인 | 위반 4건 탐지·정상 2건 ok, 승인 당시 구판 승인 추가 1건 violation, 과거 pass+blocker 1건 pass_with_blocker 및 원자료 부족 1건 blocker_history_missing 탐지 |
| AC-7 | 음성 테스트(함수 계약 분리) | 문서 적격성은 `evaluate()` 로 확인한다: 마이그레이션 문서, 시크릿 잔존(`checks_failed:secret_patterns`), reject 1건(`test_reject_holds`), report 각각이 `approve` 아님. 중지는 `maybe_auto_approve()` 로 확인한다: `DOC_AUTO_APPROVE=off` 이면 `Decision('skip', reasons=['mode_off'])` 를 돌려주고 승인 이벤트·`approved_revision_id` 변경이 0건(`test_off_mode_touches_nothing`), shadow 는 기록만(`test_shadow_mode_judges_but_never_executes`) | 적격성 4경우 모두 approve 아님, off·shadow 에서 승인 쓰기 0 |
| AC-8 | 참고검토 화면 | TUI 이후 3.1절의 목록 확인→문서 검토→수정 요청→결과 재조회, 별도 승인 문서의 승인 취소→목록 반영, 판단 필요 목록·빈 상태·조회 실패 재시도·권한 만료·판본 충돌·응답 유실 복구를 고정 입력 브라우저 테스트로 검증하고 결과·대상 판본·요청 id를 보존한다. T6+72시간에는 화면 capture_screenshot을 남긴다. 캡처 실패 시 같은 테넌트의 AADS·GO100·NTV2·ACCT 각각 `GET /api/v1/projects/{P}/documents/auto-approval-digest` 응답을 같은 [T6,T6+72시간)으로 정합화하여 mode·프로젝트별 counts.auto_approved·목록을 보존한다. 기본 기간·페이지 제한이 다르면 전체 페이지를 수집하고 이벤트 시각으로 해당 구간을 재집계한다. 프로젝트별 건수의 합을 AC-3(a) 전체 건수와 비교하고 프로젝트별 판본 및 승인 event_id 집합도 대조한다. 구간·페이지 전체를 복원하지 못하면 측정 불가다. HTTP 200이나 API 응답으로 상호작용 테스트를 대체하지 않는다 | 상호작용·실패 복구 테스트 전부 통과 및 캡처 1장 또는 네 프로젝트 응답의 합계·목록 정합성 일치 |
| AC-9 | 카드 승인 경로의 중지·상한 | 단계 6(a) 단위 테스트: `DOC_AUTO_RESOLVE=off` 상태와 `total_used` 4 상태 각각에서 `on_card_approved()` 가 러너 제출 0건이고 사유(`mode_off`·`total_limit`)를 돌려줌. 일일 상한 소진 상태에서는 제출되고 로그가 남음(예외 범위 고정) | 제출 0건 2경우, 예외 1경우 |
| AC-10 | 심판 상한·D3 경보 | 단계 6(b)·(d) 단위 테스트: 문서당 심판 3회 도달 시 심판 모델 미호출 후 ceo_card, 하루 10회 도달 시 동일, D3 예약 건수 61건 입력에서 `d3_over_threshold=true`, 60건에서 false | 4경우 모두 기대대로 |


AC-6 전체 소급 감사 절차(단계 6(c)의 필수 수용 범위):
1. 대상 범위의 첫 자동승인을 `SELECT min(e.created_at) FROM project_document_events e JOIN project_document_heads h ON h.id=e.head_id WHERE e.action='approved' AND e.actor_id='system:doc-auto-approver' AND h.tenant_id='2d701a8c-9596-4757-8588-faa4f7837112'::uuid AND h.project_key IN ('AADS','GO100','NTV2','ACCT')`로 찾아 A0로 고정한다. 첫 이벤트가 T2 전이라도 그 시각을 쓴다. A1=T6+72시간이며 스크립트의 --since는 T6가 아니라 A0다. 승인 0건이면 감사 대상 0건으로 적고 AC-3(a) 미충족을 별도로 남긴다.
2. A1에 [A0,A1)의 모든 승인 이벤트를 승인 취소·후속 개정 여부와 관계없이 감사한다. 사전 reject 필터는 보조 진단이며 필터를 통과한 이벤트만 감사해서는 안 된다. 대상 event_id 목록과 총수·중복 0·출력 행수 일치를 확인하고 JSONL·실행 인자·코드 SHA·각 결과 수를 같은 릴리스 증거 디렉터리에 보존한다. T2~T6 구간도 이 전량 감사에 포함된다.
3. 첫 증분 구간 [A1,A1+72시간)을 A1+72시간(=T6+144시간)에 전량 감사한다. AC-6 완료 범위는 [A0,A1) 소급 감사와 이 첫 증분 구간이며 두 구간의 event_id 총수·중복 0·출력 행수 일치가 필요하다. 이후 [A1+72시간,A1+144시간)부터 빈틈 없는 72시간 반개구간 감사는 상시 운영으로 계속하며 이번 완료 판정과 구분한다. T6 이전 승인도 누락 0, violation 0이어야 완료다. needs_review는 전 건 근거·담당자·판정 결과를 기록하고 미확인 상태를 ok로 세지 않는다. 결정적 검사 재실행 차이는 기존 원칙대로 별도 분류하며 자동 취소하지 않는다.
4. AC-3(b)의 최종 취소율 증거는 T6+144시간에 확정한다. 승인 실적·처리율의 72시간 창이 끝났다는 이유로 취소율까지 조기 통과 처리하지 않는다.
