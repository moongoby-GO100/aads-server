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
            ('approval_delegation_ledgers',
             '[
                ["tenant_id", "uuid", true, null],
                ["paused", "boolean", true, "false"],
                ["version_no", "bigint", true, "0"],
                ["updated_by", "text", true, null],
                ["updated_at", "timestamp with time zone", true, "clock_timestamp()"]
             ]'::jsonb,
             ARRAY[
                'PRIMARY KEY (tenant_id)',
                'FOREIGN KEY (tenant_id) REFERENCES tenants(id)',
                'CHECK (version_no >= 0)',
                'CHECK (length(btrim(updated_by)) > 0)'
             ],
             ARRAY[]::text[]),
            ('approval_delegation_grants',
             '[
                ["id", "uuid", true, "gen_random_uuid()"],
                ["tenant_id", "uuid", true, null],
                ["ledger_version", "bigint", true, null],
                ["project_key", "text", true, null],
                ["session_ids", "uuid[]", true, null],
                ["goal_id", "uuid", false, null],
                ["actions", "text[]", true, null],
                ["service", "text", false, null],
                ["secret_change_id", "uuid", false, null],
                ["retry_limit", "integer", true, "0"],
                ["cost_limit_usd", "numeric(12,4)", true, "0"],
                ["models", "text[]", true, "ARRAY[]::text[]"],
                ["expires_at", "timestamp with time zone", true, null],
                ["max_count", "integer", true, null],
                ["used_count", "integer", true, "0"],
                ["reserved_count", "integer", true, "0"],
                ["used_cost_usd", "numeric(12,4)", true, "0"],
                ["reserved_cost_usd", "numeric(12,4)", true, "0"],
                ["created_by", "text", true, null],
                ["created_at", "timestamp with time zone", true, "clock_timestamp()"],
                ["revoked_at", "timestamp with time zone", false, null],
                ["revoked_by", "text", false, null]
             ]'::jsonb,
             ARRAY[
                'PRIMARY KEY (id)',
                'FOREIGN KEY (tenant_id) REFERENCES tenants(id)',
                'CHECK (ledger_version >= 1)',
                'CHECK (project_key ~ ''^[A-Z0-9][A-Z0-9_-]{0,63}$''::text)',
                'CHECK (cardinality(session_ids) >= 1 AND cardinality(session_ids) <= 100)',
                'CHECK (cardinality(actions) >= 1 AND cardinality(actions) <= 8 AND NOT (''change_policy''::text = ANY (actions)))',
                'CHECK (retry_limit >= 0 AND retry_limit <= 10)',
                'CHECK (cost_limit_usd >= 0::numeric AND cost_limit_usd <= 1000::numeric)',
                'CHECK (max_count >= 1 AND max_count <= 1000)',
                'CHECK (used_count >= 0)',
                'CHECK (reserved_count >= 0)',
                'CHECK (used_cost_usd >= 0::numeric)',
                'CHECK (reserved_cost_usd >= 0::numeric)',
                'CHECK (length(btrim(created_by)) > 0)',
                'CHECK ((used_count + reserved_count) <= max_count)',
                'CHECK ((used_cost_usd + reserved_cost_usd) <= cost_limit_usd)',
                'CHECK (expires_at > created_at)',
                'CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))'
             ],
             ARRAY[
                'CREATE INDEX idx_approval_delegation_grants_active ON public.approval_delegation_grants USING btree (tenant_id, project_key, created_at DESC) WHERE (revoked_at IS NULL)'
             ]),
            ('approval_delegation_reservations',
             '[
                ["id", "uuid", true, "gen_random_uuid()"],
                ["tenant_id", "uuid", true, null],
                ["grant_id", "uuid", true, null],
                ["idempotency_key", "text", true, null],
                ["request_fingerprint", "text", true, null],
                ["project_key", "text", true, null],
                ["session_id", "uuid", true, null],
                ["goal_id", "uuid", false, null],
                ["action", "text", true, null],
                ["service", "text", false, null],
                ["secret_change_id", "uuid", false, null],
                ["retry_count", "integer", true, "0"],
                ["reserved_cost_usd", "numeric(12,4)", true, "0"],
                ["consumed_cost_usd", "numeric(12,4)", false, null],
                ["model", "text", false, null],
                ["executor", "text", true, null],
                ["status", "text", true, null],
                ["reserved_at", "timestamp with time zone", true, "clock_timestamp()"],
                ["consumed_at", "timestamp with time zone", false, null],
                ["released_at", "timestamp with time zone", false, null],
                ["release_reason", "text", false, null]
             ]'::jsonb,
             ARRAY[
                'PRIMARY KEY (id)',
                'FOREIGN KEY (tenant_id) REFERENCES tenants(id)',
                'FOREIGN KEY (grant_id) REFERENCES approval_delegation_grants(id)',
                'UNIQUE (tenant_id, idempotency_key)',
                'CHECK (length(btrim(idempotency_key)) >= 1 AND length(btrim(idempotency_key)) <= 255)',
                'CHECK (length(request_fingerprint) = 64)',
                'CHECK (project_key ~ ''^[A-Z0-9][A-Z0-9_-]{0,63}$''::text)',
                'CHECK (action <> ''change_policy''::text)',
                'CHECK (retry_count >= 0)',
                'CHECK (reserved_cost_usd >= 0::numeric)',
                'CHECK (consumed_cost_usd IS NULL OR consumed_cost_usd >= 0::numeric)',
                'CHECK (length(btrim(executor)) > 0)',
                'CHECK (status = ANY (ARRAY[''reserved''::text, ''consumed''::text, ''released''::text]))'
             ],
             ARRAY[
                'CREATE INDEX idx_approval_delegation_reservations_grant_status ON public.approval_delegation_reservations USING btree (tenant_id, grant_id, status)',
                'CREATE UNIQUE INDEX uq_approval_delegation_single_reference ON public.approval_delegation_reservations USING btree (tenant_id, secret_change_id) WHERE ((secret_change_id IS NOT NULL) AND (status = ANY (ARRAY[''reserved''::text, ''consumed''::text])))'
             ]),
            ('approval_delegation_audit_logs',
             '[
                ["id", "uuid", true, "gen_random_uuid()"],
                ["tenant_id", "uuid", true, null],
                ["ledger_version", "bigint", false, null],
                ["grant_id", "uuid", false, null],
                ["reservation_id", "uuid", false, null],
                ["event_kind", "text", true, null],
                ["outcome", "text", true, null],
                ["actor", "text", true, null],
                ["reason_code", "text", false, null],
                ["details", "jsonb", true, "''{}''::jsonb"],
                ["created_at", "timestamp with time zone", true, "clock_timestamp()"]
             ]'::jsonb,
             ARRAY[
                'PRIMARY KEY (id)',
                'FOREIGN KEY (tenant_id) REFERENCES tenants(id)',
                'CHECK (length(btrim(event_kind)) > 0)',
                'CHECK (length(btrim(outcome)) > 0)',
                'CHECK (length(btrim(actor)) > 0)'
             ],
             ARRAY[
                'CREATE INDEX idx_approval_delegation_audit_tenant_created ON public.approval_delegation_audit_logs USING btree (tenant_id, created_at DESC)'
             ])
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
