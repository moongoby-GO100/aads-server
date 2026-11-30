-- 비파괴 롤백: 플래그를 끈 뒤 이전 코드로 복귀한다. session_missions 및 저장된 버전은 보존한다.
-- 순서(순서가 바뀌면 환경변수 =1 이 DB 끔을 덮어쓴다):
--   1) .env 에 MISSION_CHARTER=0 / MEMORY_RESPONSIBILITY_LEDGER=0 을 '명시'하고 두 슬롯에 반영한다.
--      (2026-11-30 15:34 KST 운영은 두 슬롯 모두 미설정 rc=1 → 미설정은 '미반영'이다.)
--   2) 이 파일 실행(DB 플래그 끔).
--   3) 두 슬롯(aads-server, aads-server-green)에서 확인 명령 3개가 모두 False 인지 확인한다.
--   확인 명령 원문은 docs/reports/20261130_AADS_재작업한도_CEO승인1회예외.md 롤백 절.
BEGIN;
UPDATE feature_flags SET enabled=false
WHERE flag_key IN ('mission_charter', 'memory_responsibility_ledger');
COMMIT;
