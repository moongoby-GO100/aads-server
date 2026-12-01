"""deploy.sh must apply a release's new migrations through the ledger.

2026-09-29 866df31a: deploy.sh applied three hard-coded SQL files only, so
migrations/20260929_goal_pause_all_paths.sql shipped without its schema and
goal dispatch failed with "column paused_at does not exist".
"""

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[2]
RUNNER = ROOT / "scripts/apply_release_migrations.sh"
BASELINE = ROOT / "scripts/migrations_auto_apply_baseline.txt"
DEPLOY = ROOT / "deploy.sh"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_down_migrations_are_kept_out_of_migrations_root():
    assert list(ROOT.glob("migrations/*.down.sql")) == []


@pytest.fixture
def release(tmp_path):
    """A release tree plus a fake apply_migration.sh that records into the ledger file."""
    (tmp_path / "migrations").mkdir()
    (tmp_path / "scripts").mkdir()
    # Regression tests exercise application mechanics with a trusted-source stub.
    # This modifies only the disposable test copy; production has no bypass.
    script = RUNNER.read_text()
    start = script.index('    local approval_manifest rc=0')
    end = script.index('\n}', start)
    script = script[:start] + '    return 0' + script[end:]
    start = script.index('read_ledger() {')
    end = script.index('\n}', start)
    script = script[:start] + 'read_ledger() {\n    cat "$AADS_MIGRATION_LEDGER_FILE"' + script[end:]
    script = script.replace('BASELINE_FILE="${ROOT}/scripts/migrations_auto_apply_baseline.txt"',
                            'BASELINE_FILE="$AADS_MIGRATION_BASELINE_FILE"')
    (tmp_path / "scripts/apply_release_migrations.sh").write_text(script)
    (tmp_path / "scripts/release_migration_approval.py").write_bytes(
        (ROOT / "scripts/release_migration_approval.py").read_bytes())
    # The application runner invokes this production scanner before planning/apply.
    (tmp_path / 'scripts/release_migration_destructive.py').write_bytes(
        (ROOT / 'scripts/release_migration_destructive.py').read_bytes())
    ledger = tmp_path / "ledger.txt"
    ledger.write_text("")
    calls = tmp_path / "calls.txt"
    fake_apply = tmp_path / "fake_apply.sh"
    fake_apply.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'name="migrations/$(basename "$1")"\n'
        f'echo "$name" >> "{calls}"\n'
        'if grep -q FAIL_ME "$1"; then exit 1; fi\n'
        f'echo "$name|$(sha256sum "$1" | cut -d" " -f1)" >> "{ledger}"\n'
    )
    fake_apply.chmod(0o755)
    baseline = tmp_path / "baseline.txt"
    baseline.write_text("")

    class Release:
        root = tmp_path

        def write(self, name: str, sql: str) -> Path:
            path = tmp_path / "migrations" / name
            path.write_text(sql)
            return path

        def record(self, name: str, digest: str) -> None:
            with ledger.open("a") as fh:
                fh.write(f"{name}|{digest}\n")

        def hold(self, name: str) -> None:
            baseline.write_text(baseline.read_text() + f"migrations/{name}\n")

        def applied(self) -> list[str]:
            return calls.read_text().split() if calls.exists() else []

        def run(self, *args: str) -> subprocess.CompletedProcess:
            env = dict(
                os.environ,
                AADS_RELEASE_SHA=os.environ.get("AADS_RELEASE_SHA", "a" * 40),
                AADS_MIGRATION_LEDGER_FILE=str(ledger),
                AADS_APPLY_MIGRATION_BIN=str(fake_apply),
                AADS_MIGRATION_BASELINE_FILE=str(baseline),
            )
            return subprocess.run(
                ["bash", str(tmp_path / "scripts/apply_release_migrations.sh"), "--root", str(tmp_path), *args],
                env=env, capture_output=True, text=True, timeout=60,
            )

    return Release()


def test_new_migration_is_applied_in_filename_order(release):
    release.write("20260929_b.sql", "ALTER TABLE t ADD COLUMN IF NOT EXISTS b int;\n")
    release.write("20260929_a.sql", "ALTER TABLE t ADD COLUMN IF NOT EXISTS paused_at timestamptz;\n")

    result = release.run()

    assert result.returncode == 0, result.stderr
    assert release.applied() == ["migrations/20260929_a.sql", "migrations/20260929_b.sql"]
    assert "APPLY migrations/20260929_a.sql" in result.stdout
    assert "applied=2" in result.stdout


def test_applied_migration_is_not_reapplied(release):
    old = release.write("150_old.sql", "CREATE TABLE IF NOT EXISTS old(id int);\n")
    release.record("migrations/150_old.sql", sha(old))
    release.write("20260929_new.sql", "CREATE INDEX IF NOT EXISTS ix ON old(id);\n")

    first = release.run()
    second = release.run()

    assert first.returncode == 0 and second.returncode == 0
    assert release.applied() == ["migrations/20260929_new.sql"]
    assert "SKIP migrations/150_old.sql" in first.stdout
    assert "SKIP migrations/20260929_new.sql" in second.stdout
    assert "pending=0 applied=0" in second.stdout


def test_basename_ledger_row_counts_as_applied(release):
    # The 2026-09-29 manual recovery recorded the bare file name.
    path = release.write("20260929_goal_pause_all_paths.sql", "SELECT 1;\n")
    release.record("20260929_goal_pause_all_paths.sql", sha(path))

    result = release.run()

    assert result.returncode == 0
    assert release.applied() == []


def test_changed_applied_migration_is_reported_not_rerun(release):
    release.write("20260919_drift.sql", "SELECT 2;\n")
    release.record("migrations/20260919_drift.sql", "0" * 64)

    result = release.run()

    assert result.returncode == 0
    assert release.applied() == []
    assert "DRIFT migrations/20260919_drift.sql" in result.stdout


def test_verify_rollback_and_baseline_files_are_not_auto_applied(release):
    release.write("20260920_x.verify.sql", "SELECT 1;\n")
    release.write("20260919_hr_rollback.sql", "DROP TABLE hr;\n")
    release.write("20260919_manual.sql", "INSERT INTO seed VALUES (1);\n")
    release.hold("20260919_manual.sql")
    (release.root / "migrations/rollback").mkdir()
    (release.root / "migrations/rollback/20260929_a.down.sql").write_text("DROP TABLE a;\n")

    result = release.run()

    assert result.returncode == 0, result.stdout
    assert release.applied() == []
    assert "EXCLUDE migrations/20260920_x.verify.sql" in result.stdout
    assert "EXCLUDE migrations/20260919_hr_rollback.sql" in result.stdout
    assert "HOLD migrations/20260919_manual.sql" in result.stdout
    assert "down.sql" not in result.stdout


@pytest.mark.parametrize(
    "sql, reason",
    [
        ("DROP TABLE goals;\n", "DROP TABLE"),
        ("ALTER TABLE goals\n    DROP COLUMN paused_at;\n", "DROP COLUMN"),
        ("TRUNCATE goals;\n", "TRUNCATE"),
        ("DELETE FROM goals;\n", "DELETE without WHERE"),
        ("delete from goals where id = 1;\ndelete from goals;\n", "DELETE without WHERE"),
    ],
)
def test_destructive_sql_blocks_before_anything_is_applied(release, sql, reason):
    release.write("20260929_a_safe.sql", "ALTER TABLE t ADD COLUMN IF NOT EXISTS a int;\n")
    release.write("20260929_b_bad.sql", sql)

    for args in ((), ("--plan",)):
        result = release.run(*args)
        assert result.returncode == 4
        assert f"BLOCK-DESTRUCTIVE migrations/20260929_b_bad.sql: {reason}" in result.stdout
    # The safe file sorts first but must not be applied either.
    assert release.applied() == []


def test_non_destructive_look_alikes_pass(release):
    release.write(
        "20260929_ok.sql",
        "-- rollback: DROP TABLE x; TRUNCATE y;\n"
        "CREATE TABLE x (id int REFERENCES y(id) ON DELETE CASCADE);\n"
        "DELETE FROM x\n  WHERE id < 0;\n"
        "DROP INDEX IF EXISTS ix_old;\n",
    )

    result = release.run()

    assert result.returncode == 0, result.stdout
    assert release.applied() == ["migrations/20260929_ok.sql"]


def test_failed_migration_stops_later_ones(release):
    release.write("20260929_a.sql", "SELECT 'FAIL_ME';\n")
    release.write("20260929_b.sql", "SELECT 1;\n")

    result = release.run()

    assert result.returncode == 5
    assert "FAILED migrations/20260929_a.sql" in result.stderr
    assert release.applied() == ["migrations/20260929_a.sql"]


def test_plan_applies_nothing(release):
    release.write("20260929_a.sql", "SELECT 1;\n")

    result = release.run("--plan")

    assert result.returncode == 0
    assert "PENDING migrations/20260929_a.sql" in result.stdout
    assert release.applied() == []


def test_actual_release_inventory_defers_obys_and_keeps_aads_pending(release, monkeypatch):
    # Exercise business DB separation with real SQL bytes and policy.
    names = (
        "20261030_collection_datasets.sql",
        "20261030_goal_work_item_sync.sql",
        "20261030_obys_work_schedules.sql",
        "20261102_obys_attendance_corrections.sql",
        "20261201_obys_attendance_month_close.sql",
        "20261030_spec_first_stale_events.sql",
        "20261102_design_intake_questions_chat_session.sql",
    )
    for name in names:
        release.write(name, (ROOT / "migrations" / name).read_text())
    (release.root / "baseline.txt").write_bytes(BASELINE.read_bytes())
    (release.root / "scripts/migrations_auto_apply_baseline.txt").write_bytes(BASELINE.read_bytes())
    expected = [f"migrations/{name}" for name in names if "obys" not in name]

    # Only the disposable test's read-only schema transport is simulated.
    docker = release.root / "docker"
    docker.write_text('#!/bin/bash\nprintf "0\\n"\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{release.root}:{os.environ['PATH']}")

    result = release.run("--plan")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEFER migrations/20261030_obys_work_schedules.sql" in result.stdout
    assert "DEFER migrations/20261102_obys_attendance_corrections.sql" in result.stdout
    assert [line.split()[1] for line in result.stdout.splitlines()
            if line.startswith("PENDING ")] == expected
    assert release.applied() == []

    # The independent approval inventory must agree with the shell plan.
    spec = importlib.util.spec_from_file_location(
        "release_approval", ROOT / "scripts/release_migration_approval.py")
    approval = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(approval)
    items = approval.inventory(release.root, {})
    assert items == [{"file": name, "sha256": sha(ROOT / name)} for name in expected]
    with pytest.raises(approval.Rejected, match="not_approved"):
        approval.verify(release.root, "a" * 40, items, {"document": None})
    applied = release.run()
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert release.applied() == expected
    assert "DEFER migrations/20261102_obys_attendance_corrections.sql" in applied.stdout
    assert [x["file"] for x in approval.inventory(release.root, {}, "acct_business")] == [
        "migrations/20261030_obys_work_schedules.sql",
        "migrations/20261102_obys_attendance_corrections.sql",
        "migrations/20261201_obys_attendance_month_close.sql",
    ]


def test_only_limits_to_named_files(release):
    release.write("150_obs.sql", "SELECT 1;\n")
    release.write("20260929_other.sql", "SELECT 2;\n")

    result = release.run("--only", "migrations/150_obs.sql")

    assert result.returncode == 0
    assert release.applied() == ["migrations/150_obs.sql"]


def test_baseline_entries_exist_and_never_hold_the_absorbed_files():
    entries = [
        line.split()[0]
        for line in BASELINE.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert entries
    for entry in entries:
        assert (ROOT / entry).is_file(), entry
    for absorbed in (
        "migrations/150_deploy_observability_v1.sql",
        "migrations/20260921_deploy_session_callbacks.sql",
        "migrations/20260922_next_step_dispatch_dedupe.sql",
        "migrations/20260929_goal_pause_all_paths.sql",
        "migrations/20260929_milestone_directive_draft_lookup.sql",
    ):
        assert absorbed not in entries


def test_deploy_applies_all_migrations_before_candidate_start():
    script = DEPLOY.read_text()

    # No hard-coded file is piped straight into psql any more.
    assert "psql -U aads -d aads -v ON_ERROR_STOP=1 -q \\\n        < " not in script
    assert "scripts/apply_release_migrations.sh" in script
    assert "git -C \"$COMPOSE_DIR\" archive --format=tar HEAD migrations" in script

    plan = script.index('apply_release_schema_migrations "schema_migration_plan" --plan')
    build = script.index('deploy_phase_start "build_candidate_image"')
    apply = script.index('apply_release_schema_migrations "schema_migrations"\n')
    start = script.index('deploy_phase_start "start_candidate_container"')
    assert plan < build < apply < start

    body = script[script.index("apply_release_schema_migrations() {"):]
    body = body[: body.index("\n}\n")]
    assert 'deploy_phase_end "$phase" "blocked" "$DEPLOY_LAST_FAIL_ERROR"' in body
    assert 'record_deploy "blocked"' in body
    assert "exit 1" in body


def test_observability_schema_goes_through_the_ledger():
    script = DEPLOY.read_text()
    body = script[script.index("ensure_deploy_observability_schema() {"):]
    body = body[: body.index("\n}\n")]

    assert "run_release_migrations" in body
    for name in (
        "migrations/150_deploy_observability_v1.sql",
        "migrations/20260921_deploy_session_callbacks.sql",
        "migrations/20260922_next_step_dispatch_dedupe.sql",
    ):
        assert f"--only {name}" in body
    assert "docker exec -i aads-postgres" not in body


def test_concurrent_retry_reads_ledger_under_lock(release):
    from concurrent.futures import ThreadPoolExecutor

    release.write('20261029_serial.sql', 'SELECT 1;\n')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: release.run(), range(2)))
    assert [r.returncode for r in results] == [0, 0]
    assert release.applied() == ['migrations/20261029_serial.sql']


def test_plan_output_contract_is_unchanged(release):
    release.write('20261029_plan.sql', 'SELECT 1;\n')
    result = release.run('--plan')
    assert result.returncode == 0
    assert result.stdout == (
        'PENDING migrations/20261029_plan.sql\n'
        'SUMMARY pending=1 applied=0 skipped=0 drift=0 held=0 excluded=0 plan=true\n'
    )


def test_empty_inventory_needs_no_approval(release):
    script = release.root / 'scripts/apply_release_migrations.sh'
    script.write_text(script.read_text().replace('    return 0\n}', '    return 1\n}'))
    assert release.run().returncode == 0
    assert release.applied() == []


def test_unknown_database_blocks_before_apply(release, monkeypatch):
    release.write('001.sql', 'SELECT 1;')
    monkeypatch.setenv('PGDATABASE', 'unknown')
    result = release.run()
    assert result.returncode == 2
    assert 'BLOCK-TARGET' in result.stderr
    assert release.applied() == []


def test_unknown_classification_blocks_before_apply(release):
    release.write('001.sql', 'SELECT 1;')
    module = release.root / 'scripts/release_migration_approval.py'
    module.write_text(module.read_text().replace("MIGRATION_TARGETS = {", "MIGRATION_TARGETS = {'migrations/001.sql': 'unknown',"))
    result = release.run()
    assert result.returncode == 2
    assert release.applied() == []
