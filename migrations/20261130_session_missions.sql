-- 추가 전용. 롤백은 플래그를 끄고 저장된 헌장과 버전 이력을 보존한다.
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
CREATE OR REPLACE FUNCTION aads_session_mission_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'session_missions is append-only';
END;
$$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='session_missions_append_only'
                   AND tgrelid='session_missions'::regclass) THEN
        CREATE TRIGGER session_missions_append_only BEFORE UPDATE OR DELETE ON session_missions
        FOR EACH ROW EXECUTE FUNCTION aads_session_mission_append_only();
    END IF;
END;
$$;
