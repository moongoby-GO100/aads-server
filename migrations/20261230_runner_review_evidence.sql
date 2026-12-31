-- 추가형 전용: 러너 검수 요청을 커밋·변경 내용 해시·검수 기록에 묶는 표 1개를 만든다. 기존 표의 행과 열은 바꾸지 않는다.
-- One reservation per execution. Only the async completion transaction can
-- attach its newly inserted review. Legacy reviews require no backfill.
-- 적용 주체: deploy.sh 가 부르는 scripts/apply_release_migrations.sh 와 scripts/apply_migration.sh. 배포 승인은 별도로 받는다.
-- 트랜잭션: 적용기가 파일마다 BEGIN … COMMIT 으로 감싸고 schema_migrations 기록도 같은 트랜잭션에 남긴다. 이 파일에는 BEGIN/COMMIT 이 없다.
-- 적용 전 확인: 적용기가 같은 이름의 표·색인이 이미 있는지 조회하고, 하나라도 있으면 적용하지 않는다.
-- 실패 시: 문장이 하나라도 실패하면 이 파일 전체와 적용 기록이 취소된다. 앞서 COMMIT 된 다른 파일은 남는다.
--   배포는 API 전환 전에 멈춘다. 같은 자리에서 재시도하지 않고, 남은 상태를 AADS CTO 세션이 조회해 대표님께 보고한다.
-- 잠금: 외래키를 만드는 동안 code_reviews 쓰기가 기다릴 수 있다. 잠금 대기는 5초, 문장 실행은 60초로 제한한다.
-- 쓰는 주체: 러너 스크립트 scripts/pipeline-runner.sh 가 행을 넣고, API 가 검수 결과 연결과 1회 사용 표시를 한다.
-- 저장 데이터: 작업·테넌트·세션 식별자, 러너 호스트 이름과 프로세스 번호, 커밋 번호, 해시, 바뀐 파일 이름.
--   코드 본문, 지시문 원문, 비밀값, 이메일·이름·전화번호를 담는 전용 열은 없다. 자동 삭제와 보존 기한은 없다.
-- 되돌리기: migrations/rollback/20261230_runner_review_evidence.down.sql. 행이 1건이라도 있으면 거부한다.
--   API 만 이전 판으로 되돌리면 표는 남고, 러너 스크립트는 따로 되돌리기 전까지 행을 계속 넣을 수 있다.
--   review_id 가 채워진 행이 있으면 해당 code_reviews 행의 삭제를 외래키가 막는다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS runner_review_evidence (
    request_id uuid PRIMARY KEY,
    job_id text NOT NULL,
    tenant_id uuid NOT NULL,
    session_id text NOT NULL,
    project text NOT NULL,
    runner_host text NOT NULL,
    runner_pid bigint NOT NULL CHECK (runner_pid > 0),
    started_at timestamptz NOT NULL,
    base_sha text NOT NULL CHECK (base_sha ~ '^[0-9a-f]{40}$'),
    commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$' AND commit_sha <> base_sha),
    full_diff_sha256 text NOT NULL CHECK (full_diff_sha256 ~ '^[0-9a-f]{64}$'),
    diff_sha256 text NOT NULL CHECK (diff_sha256 ~ '^[0-9a-f]{64}$'),
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    instruction_sha256 text NOT NULL CHECK (instruction_sha256 ~ '^[0-9a-f]{64}$'),
    wire_sha256 text NOT NULL CHECK (wire_sha256 ~ '^[0-9a-f]{64}$'),
    files_changed jsonb NOT NULL CHECK (jsonb_typeof(files_changed) = 'array'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    review_id uuid UNIQUE REFERENCES code_reviews(id),
    payload_sha256 text,
    completed_at timestamptz,
    consumed_at timestamptz,
    UNIQUE (job_id, started_at),
    CHECK ((review_id IS NULL) = (completed_at IS NULL)),
    CHECK ((review_id IS NULL) = (payload_sha256 IS NULL)),
    CHECK (consumed_at IS NULL OR review_id IS NOT NULL)
);
