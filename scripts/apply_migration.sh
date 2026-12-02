#!/bin/bash
# Apply SQL files once and record their checksums in schema_migrations.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PG_CONTAINER="${PG_CONTAINER:-aads-postgres}"
PGUSER="${PGUSER:-aads}"
PGDATABASE="${PGDATABASE:-aads}"
AADS_MIGRATION_LOCK_TIMEOUT="${AADS_MIGRATION_LOCK_TIMEOUT-5s}"
force=false
dry_run=false
files=()

usage() {
    echo "Usage: $0 [--force] [--dry-run] <sql-file>..." >&2
}

sql_literal() {
    local value="$1"
    printf "'%s'" "${value//\'/\'\'}"
}

migration_name() {
    local file="$1"
    if [[ "$file" == "$REPO_ROOT/"* ]]; then
        printf '%s' "${file#"$REPO_ROOT/"}"
    else
        basename "$file"
    fi
}

while (($#)); do
    case "$1" in
        --force) force=true ;;
        --dry-run) dry_run=true ;;
        -h|--help) usage; exit 0 ;;
        --) shift; files+=("$@"); break ;;
        -*) echo "Unknown option: $1" >&2; usage; exit 2 ;;
        *) files+=("$1") ;;
    esac
    shift
done

if ((${#files[@]} == 0)); then
    usage
    exit 2
fi

validate_lock_timeout() {
    if [[ ! "$1" =~ ^[1-9][0-9]*(ms|s|min)$ ]]; then
        echo "AADS_MIGRATION_LOCK_TIMEOUT 형식 오류: 1 이상 정수 + ms|s|min (예: 5s, 250ms, 1min)" >&2
        return 1
    fi
}

validate_lock_timeout "$AADS_MIGRATION_LOCK_TIMEOUT" || exit 2

# Validate the entire invocation before the first DB call (also with --force).
# Ordered absolute filename:content-sha256 lines bind the marker to these files.
gate_manifest() {
    local input absolute
    for input in "$@"; do
        [[ -f "$input" ]] || { echo "SQL file not found: $input" >&2; return 2; }
        absolute="$(cd "$(dirname "$input")" && pwd)/$(basename "$input")"
        printf '%s:%s\n' "$absolute" "$(sha256sum "$absolute" | awk '{print $1}')"
    done
}

if ! $dry_run; then
    manifest_rows="$(gate_manifest "${files[@]}")" || exit 2
    expected_gate="$(printf '%s\n' "$manifest_rows" | sha256sum | awk '{print $1}')"
    if [[ "${AADS_MIGRATION_GATE_MANIFEST:-}" != "$expected_gate" ]]; then
        if ! python3 - "$REPO_ROOT/scripts" "${files[@]}" <<'PYGATE'
import sys
from pathlib import Path

message = "BLOCK-CEO-APPROVAL: direct apply_migration.sh 는 자동 검증 통과 또는 apply_release_migrations.sh 경유가 필요합니다"
try:
    sys.path.insert(0, sys.argv[1])
    from release_migration_autoverify import classify_files
    reasons = classify_files([Path(name) for name in sys.argv[2:]])
except Exception as exc:
    reasons = [f"자동 검증 판정 실패: {exc}"]
if reasons:
    print(message, file=sys.stderr)
    for reason in reasons:
        print(reason, file=sys.stderr)
    sys.exit(7)
PYGATE
        then
            exit 7
        fi
    fi
fi

for input_file in "${files[@]}"; do
    if [[ ! -f "$input_file" ]]; then
        echo "SQL file not found: $input_file" >&2
        exit 2
    fi

    file="$(cd "$(dirname "$input_file")" && pwd)/$(basename "$input_file")"
    filename="$(migration_name "$file")"
    sha256="$(sha256sum "$file" | awk '{print $1}')"
    filename_sql="$(sql_literal "$filename")"
    sha256_sql="$(sql_literal "$sha256")"

    existing_sha=""
    table_exists="$(docker exec "$PG_CONTAINER" psql -U "$PGUSER" -d "$PGDATABASE" -qAtc \
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='schema_migrations');")"
    if [[ "$table_exists" == "t" ]]; then
        existing_sha="$(docker exec "$PG_CONTAINER" psql -U "$PGUSER" -d "$PGDATABASE" -qAtc \
            "SELECT sha256 FROM schema_migrations WHERE filename=${filename_sql};")"
    fi

    if [[ -n "$existing_sha" && "$existing_sha" == "$sha256" ]]; then
        echo "SKIP $filename (same sha256)"
        continue
    fi
    if [[ -n "$existing_sha" && "$existing_sha" != "$sha256" ]] && ! $force; then
        echo "BLOCK $filename: sha256 mismatch (recorded=$existing_sha current=$sha256); use --force to apply" >&2
        exit 3
    fi

    if $dry_run; then
        if [[ -n "$existing_sha" && "$existing_sha" != "$sha256" ]]; then
            echo "DRY-RUN APPLY $filename (forced sha256 update)"
        else
            echo "DRY-RUN APPLY $filename"
        fi
        continue
    fi

    # precheck 결과(JSON, apply_release_migrations.sh 가 전달). 없으면 note 는 NULL.
    note_sql="NULL"
    if [[ -n "${AADS_MIGRATION_NOTE:-}" ]]; then
        note_sql="$(sql_literal "$AADS_MIGRATION_NOTE")"
    fi
    # <이름>.verify.sql 이 있으면 COMMIT 전에 같은 트랜잭션에서 실행한다. RAISE EXCEPTION 이면
    # ON_ERROR_STOP 으로 psql 이 COMMIT 없이 끝나 마이그레이션과 적용 기록이 함께 ROLLBACK 된다.
    verify_file="${file%.sql}.verify.sql"
    if [[ ! -f "$verify_file" ]]; then
        echo "WARN $filename: ${verify_file##*/} 없음 — COMMIT 전 정의 검증 없이 적용" >&2
    fi
    echo "APPLY $filename"
    echo "LOCK_TIMEOUT $AADS_MIGRATION_LOCK_TIMEOUT"
    {
        printf '%s\n' 'BEGIN;'
        # 파일 안의 SET LOCAL lock_timeout 이 뒤에 실행되므로 그 값이 우선한다.
        printf "%s\n" "SET LOCAL lock_timeout = '$AADS_MIGRATION_LOCK_TIMEOUT';"
        # Some legacy migrations contain their own COMMIT. Keep the timer at
        # session scope so the checksum ledger can still be written afterward.
        printf "%s\n" "SELECT set_config('aads.migration_started_at', clock_timestamp()::text, false);"
        sed -e '$a\' "$file"
        printf '%s\n' \
            "INSERT INTO schema_migrations (filename, sha256, applied_by, source, duration_ms, note)" \
            "VALUES (${filename_sql}, ${sha256_sql}, current_user, 'runtime'," \
            "        GREATEST(0, EXTRACT(EPOCH FROM (clock_timestamp() - current_setting('aads.migration_started_at')::timestamptz)) * 1000)::integer," \
            "        ${note_sql})" \
            "ON CONFLICT (filename) DO UPDATE" \
            "SET sha256 = EXCLUDED.sha256," \
            "    applied_at = now()," \
            "    applied_by = EXCLUDED.applied_by," \
            "    source = EXCLUDED.source," \
            "    duration_ms = EXCLUDED.duration_ms," \
            "    note = EXCLUDED.note;"
        if [[ -f "$verify_file" ]]; then
            printf '%s\n' '-- verify.sql: 실패하면 COMMIT 에 도달하지 못한다'
            sed -e '$a\' "$verify_file"
        fi
        # 검증 성공 직후 같은 트랜잭션에서 소유권 지문을 기록한다.
        case "${file##*/}" in
            20261111_canonical_document_approval_delegation.sql|20261112_code_review_requests_revert_of_verified.sql)
                [[ -f "$verify_file" ]] || { echo "Required verify.sql missing" >&2; exit 8; }
                cat "$REPO_ROOT/migrations/release_object_fingerprint.verify.sql"
                printf '%s\n' "UPDATE schema_migrations SET note = (coalesce(note::jsonb, '{}'::jsonb) || pg_temp.release_object_fingerprint($(sql_literal "${file##*/}")))::text WHERE filename = ${filename_sql};"
                ;;
        esac
        printf '%s\n' 'COMMIT;'
    } | docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -U "$PGUSER" -d "$PGDATABASE"
    echo "APPLIED $filename"
done
