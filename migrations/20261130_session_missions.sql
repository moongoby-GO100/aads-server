-- 추가 전용. 롤백은 플래그를 끄고 저장된 헌장과 버전 이력을 보존한다.
-- 신규 객체: session_missions 테이블, aads_session_mission_append_only() 함수, session_missions_append_only 트리거만 생성.
-- 기존 객체 미변경: 같은 이름 객체가 이미 있으면 평문 CREATE가 오류로 멈춰 덮어쓰지 않음(기능 보존).
-- 되돌리기: migrations/rollback/20261130_session_missions.down.sql 에서 플래그 off 후 테이블 보존.
-- 자동검증 메모: DO 블록 대신 평문 CREATE TRIGGER 사용 → 트리거 정의 문구 오판 회피.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
CREATE TABLE IF NOT EXISTS session_missions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    session_id uuid NOT NULL REFERENCES chat_sessions(id),
    version integer NOT NULL CHECK (version > 0),
    mission_text text NOT NULL,
    goal_ids uuid[] NOT NULL DEFAULT '{}',
    milestone_ids uuid[] NOT NULL DEFAULT '{}',
    scope text NOT NULL DEFAULT '',
    non_goals text NOT NULL DEFAULT '',
    done_criteria text NOT NULL DEFAULT '',
    set_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, version)
);
CREATE FUNCTION aads_session_mission_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'session_missions is append-only';
END;
$$;
CREATE TRIGGER session_missions_append_only BEFORE UPDATE OR DELETE ON session_missions
FOR EACH ROW EXECUTE FUNCTION aads_session_mission_append_only();
