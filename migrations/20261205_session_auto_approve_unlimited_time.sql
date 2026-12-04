-- 대상: public.session_auto_approve_policies.expires_at. 기존 정책 데이터는 변경하지 않는다.
-- 롤백: 모든 NULL 만료 정책에 유한 만료를 지정한 뒤 NOT NULL을 복원한다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE public.session_auto_approve_policies ALTER COLUMN expires_at DROP NOT NULL;
