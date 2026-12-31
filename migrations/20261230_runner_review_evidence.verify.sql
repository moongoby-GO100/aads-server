-- PostgreSQL 15의 카탈로그 정의를 적용 기록과 같은 트랜잭션에서 대조한다.
-- 참조 표와 색인의 스키마 표기를 호출자의 search_path와 무관하게 고정한다.
SET LOCAL search_path = pg_catalog, public, pg_temp;

DO $$
DECLARE
    target record;
    rel oid;
    mismatch record;
BEGIN
    -- 열은 [이름, format_type, NOT NULL, pg_get_expr] 순서다.
    -- 제약은 자동 생성 이름을 제외하고 정의와 검증 상태로 비교한다.
    FOR target IN
        SELECT * FROM (VALUES
            ('runner_review_evidence',
             '[
                ["request_id", "uuid", true, null],
                ["job_id", "text", true, null],
                ["tenant_id", "uuid", true, null],
                ["session_id", "text", true, null],
                ["project", "text", true, null],
                ["runner_host", "text", true, null],
                ["runner_pid", "bigint", true, null],
                ["started_at", "timestamp with time zone", true, null],
                ["base_sha", "text", true, null],
                ["commit_sha", "text", true, null],
                ["full_diff_sha256", "text", true, null],
                ["diff_sha256", "text", true, null],
                ["input_sha256", "text", true, null],
                ["instruction_sha256", "text", true, null],
                ["wire_sha256", "text", true, null],
                ["files_changed", "jsonb", true, null],
                ["created_at", "timestamp with time zone", true, "clock_timestamp()"],
                ["review_id", "uuid", false, null],
                ["payload_sha256", "text", false, null],
                ["completed_at", "timestamp with time zone", false, null],
                ["consumed_at", "timestamp with time zone", false, null]
             ]'::jsonb,
             ARRAY[
                'PRIMARY KEY (request_id)',
                'UNIQUE (review_id)',
                'FOREIGN KEY (review_id) REFERENCES code_reviews(id)',
                'UNIQUE (job_id, started_at)',
                'CHECK (runner_pid > 0)',
                'CHECK (base_sha ~ ''^[0-9a-f]{40}$''::text)',
                'CHECK (commit_sha ~ ''^[0-9a-f]{40}$''::text AND commit_sha <> base_sha)',
                'CHECK (full_diff_sha256 ~ ''^[0-9a-f]{64}$''::text)',
                'CHECK (diff_sha256 ~ ''^[0-9a-f]{64}$''::text)',
                'CHECK (input_sha256 ~ ''^[0-9a-f]{64}$''::text)',
                'CHECK (instruction_sha256 ~ ''^[0-9a-f]{64}$''::text)',
                'CHECK (wire_sha256 ~ ''^[0-9a-f]{64}$''::text)',
                'CHECK (jsonb_typeof(files_changed) = ''array''::text)',
                'CHECK ((review_id IS NULL) = (completed_at IS NULL))',
                'CHECK ((review_id IS NULL) = (payload_sha256 IS NULL))',
                'CHECK (consumed_at IS NULL OR review_id IS NOT NULL)'
             ],
             ARRAY[]::text[])
        ) AS expected_table(table_name, columns, constraints, indexes)
    LOOP
        SELECT c.oid INTO rel
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = target.table_name AND c.relkind = 'r';
        IF rel IS NULL THEN
            RAISE EXCEPTION 'VERIFY_FAIL 20261230 public.%: missing ordinary table (relkind r)', target.table_name;
        END IF;

        -- 양방향 EXCEPT ALL로 누락, 추가, 같은 정의의 중복까지 검출한다.
        WITH expected(kind, definition) AS (
            SELECT 'column', value FROM jsonb_array_elements(target.columns)
            UNION ALL
            SELECT 'constraint', jsonb_build_array(definition, true)
            FROM unnest(target.constraints) AS d(definition)
            UNION ALL
            SELECT 'index', jsonb_build_array(definition, true, true)
            FROM unnest(target.indexes) AS d(definition)
        ), actual(kind, definition) AS (
            SELECT 'column', jsonb_build_array(a.attname, format_type(a.atttypid, a.atttypmod),
                                              a.attnotnull, pg_get_expr(d.adbin, d.adrelid))
            FROM pg_attribute a
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE a.attrelid = rel AND a.attnum > 0 AND NOT a.attisdropped
            UNION ALL
            SELECT 'constraint', jsonb_build_array(pg_get_constraintdef(k.oid, true), k.convalidated)
            FROM pg_constraint k WHERE k.conrelid = rel
            UNION ALL
            SELECT 'index', jsonb_build_array(pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready)
            FROM pg_index i
            WHERE i.indrelid = rel AND NOT EXISTS (
                SELECT 1 FROM pg_constraint k
                WHERE k.conrelid = rel AND k.contype IN ('p', 'u') AND k.conindid = i.indexrelid
            )
        ), differences AS (
            SELECT 'missing' AS issue, * FROM (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual) m
            UNION ALL
            SELECT 'unexpected', * FROM (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected) x
        )
        SELECT issue, kind, definition INTO mismatch FROM differences LIMIT 1;
        IF FOUND THEN
            RAISE EXCEPTION 'VERIFY_FAIL 20261230 public.%: % % %',
                target.table_name, mismatch.issue, mismatch.kind, mismatch.definition;
        END IF;

        IF EXISTS (
            SELECT 1 FROM pg_constraint k
            LEFT JOIN pg_index i ON i.indexrelid = k.conindid AND i.indrelid = rel
            WHERE k.conrelid = rel AND k.contype IN ('p', 'u')
              AND (i.indisvalid IS NOT TRUE OR i.indisready IS NOT TRUE)
        ) THEN
            RAISE EXCEPTION 'VERIFY_FAIL 20261230 public.%: invalid or unready PK/UNIQUE index', target.table_name;
        END IF;
    END LOOP;
END $$;

SELECT 'VERIFY_OK' AS verification_status;
