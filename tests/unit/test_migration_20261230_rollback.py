"""Static safety checks for the two 20261230 rollback scripts."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def sql(path):
    return re.sub(r"(?m)^\s*--.*$", "", path.read_text())


@pytest.mark.parametrize("name", ["approval_delegations", "runner_review_evidence"])
def test_rollback_guards_and_order(name):
    filename = f"20261230_{name}"
    forward = sql(ROOT / "migrations" / f"{filename}.sql")
    down = sql(ROOT / "migrations" / "rollback" / f"{filename}.down.sql")
    create = list(re.finditer(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(\w+)\s*\((.*?)\n\);", forward, re.I | re.S))
    assert create
    prefix = forward[:create[0].start()]
    for setting, value in (("lock_timeout", "5s"), ("statement_timeout", "60s")):
        assert re.search(rf"SET\s+LOCAL\s+{setting}\s*=\s*'{value}'\s*;", prefix, re.I)

    tables = {m[1].lower() for m in create}
    drops = list(re.finditer(r"DROP\s+TABLE\s+public\.(\w+)\s*;", down, re.I))
    dropped = [m[1].lower() for m in drops]
    assert len(dropped) == len(tables) and set(dropped) == tables
    assert not re.search(r"\bCASCADE\b", down, re.I)
    for table in create:
        for reference in re.findall(r"\bREFERENCES\s+(?:public\.)?(\w+)", table[2], re.I):
            if reference.lower() in tables:
                assert dropped.index(table[1].lower()) < dropped.index(reference.lower())

    first_drop = drops[0].start()
    guard = re.search(r"IF\s+NOT\s+EXISTS\s*\(.*?filename\s*=\s*'migrations/" + filename + r"\.sql'.*?note::jsonb\s*->>\s*'precheck'\s*=\s*'absent'.*?\)\s*THEN\s*RAISE\s+EXCEPTION", down, re.I | re.S)
    lock = re.search(r"LOCK\s+TABLE\s+(.*?)\s+IN\s+ACCESS\s+EXCLUSIVE\s+MODE\s*;", down, re.I | re.S)
    rows = re.search(r"IF\s+(EXISTS\s*\(SELECT\s+1\s+FROM\s+public\.\w+\)(?:\s+OR\s+EXISTS\s*\(SELECT\s+1\s+FROM\s+public\.\w+\))*)\s+THEN\s+RAISE\s+EXCEPTION", down, re.I | re.S)
    assert guard and lock and rows
    assert guard.end() < lock.start() < rows.start() < first_drop
    assert {t.strip().lower() for t in lock[1].split(',')} == {f'public.{t}' for t in tables}
    assert set(re.findall(r"FROM\s+public\.(\w+)", rows[1], re.I)) == tables
    begins = list(re.finditer(r"(?m)^BEGIN;\s*$", down))
    commits = list(re.finditer(r"(?m)^COMMIT;\s*$", down))
    assert len(begins) == len(commits) == 1
    delete = re.search(r"DELETE\s+FROM\s+public\.schema_migrations\s+WHERE\s+filename\s*=\s*'migrations/" + filename + r"\.sql'\s*;", down, re.I)
    assert delete and begins[0].start() < guard.start() and drops[-1].end() < delete.start() < commits[0].start()
