# 마이그레이션 자동검증 GRANT 오탐 수정 R3 결과

document_key: migration-autoverify-grant-fp-r3-result

## 변경 요약
- `scripts/release_migration_autoverify.py`: DO 분기 앞에 `_is_grant_only_do()` 면제 판정 하나를 추가했습니다. 면제가 아니면 기존 BANNED_WORDS 검사로 그대로 갑니다.
- 면제 조건: 문장 shape 가 정확히 `DO $BODY$`이고, bodies 가 1개이며, 본문이 8KB 이하이고, 외곽 `DO $태그$ … $태그$` 매칭은 대소문자를 구분하지 않으며(`do $g$ … $g$;` 도 면제 대상), 공백 정규화한 본문 전체가 좁은 GRANT/REVOKE 문법에 `re.fullmatch`(IGNORECASE|ASCII)할 때만 안전으로 봅니다.
- 문자열 가리기·문장 분할·주석 제거 함수는 새로 만들지 않았습니다. 허용 리터럴은 GUARD 의 `rolname='…'` 한 곳뿐입니다.

## STEP 0 기존 구현 분류
| 항목 | 분류 |
|---|---|
| `split_statements`, `_norm`, `_top_level_commas` | 유지 |
| `classify_statement` DO 분기 BANNED_WORDS 검사 | 유지 (앞에 면제만 추가 → 수정) |
| `_is_grant_only_do` 및 문법 상수 | 신규 |
| 삭제 | 없음 |

## 판단 변경 전후
| 입력 | 전 | 후 |
|---|---|---|
| migrations/20261130_obys_notifications.sql | 차단(오탐) | 안전 |
| GUARD 없는 GRANT 2문장 / REVOKE 1문장 / 대소문자 혼합 | 차단(오탐) | 안전 |
| EXECUTE 로 감싼 문자열 GRANT (일반·format·E''·비ASCII 태그·$q$) | 차단 | 차단(동일) |
| GRANT + UPDATE 문 혼합, UPDATE/DELETE 단독 | 차단 | 차단(동일) |
| GUARD 안 UPDATE 혼입, rolname 리터럴 속 `';UPDATE`, 주석 `-- '` 혼입 | 차단 | 차단(동일) |
| 8KB 초과 GRANT 반복 본문 | 차단 | 차단(동일, 면제 미시도) |
| 따옴표 식별자 `ON "t"` GRANT | 차단 | 차단(동일, 남은 오탐) |

## 반려 세 사례 대응
- 21d08de7 (따옴표 경계 무시), 656b4d9e (E'' 백슬래시), 6d84814e (비ASCII 달러 태그)는 모두 '본문 일부를 정적 문장으로 가려서 빼는' 방식이라 뚫렸습니다. 이번에는 가리기 자체가 없고, 본문에 `'`(GUARD 제외)·`$`·`"`·`\`·`--`·`/*`가 하나라도 있으면 fullmatch 가 실패해 기존 검사로 갑니다. 각각 `test_rejected_attack_*` 시험으로 고정했습니다.

## 남은 오탐 1건
- 따옴표 식별자 GRANT(`ON "t"`)는 계속 차단됩니다. 시험 `test_quoted_identifier_grant_remains_false_positive_blocked`.

## 검증 (실제 실행)
- `bash scripts/run_unit_tests.sh tests/unit/test_release_migration_autoverify.py` → 103 passed, 종료코드 0
- `ruff check --select F821,F811 …` → All checks passed, rc=0

## 되돌리는 법
러너 커밋 revert.

## 정본 등록
- 채팅 세션이 migration-autoverify-grant-fp-r3-result rev1 로 등록함(source_task_id=runner-3e65e9c5).

## 재작업 리뷰 지적 처리
1. 외곽 DO 정규식에 `re.IGNORECASE` 추가(`scripts/release_migration_autoverify.py`). 시험 `test_grant_only_do_is_exempt` 에 소문자 `do $g$ …`, 혼합 `Do $G$ …` 케이스를 추가했습니다.
2. 결과문서의 source_task_id 를 `runner-50b2f164` 로 교정했습니다. 등록 자체는 위 사유로 수행하지 못했습니다.
