"""Static checks for the two 20261230 pre-commit verifiers."""
import hashlib
import re
from pathlib import Path

import pytest

from scripts.release_migration_approval import manifest_hash

ROOT = Path(__file__).resolve().parents[2]
FORWARD_HASHES = {
    "migrations/20261230_approval_delegations.sql": "540871606c7784c3d1d655cd042dd77e610df21bc71e13874b39bb6e833cf799",
    "migrations/20261230_runner_review_evidence.sql": "98a08e5e5e404634d2fd29f478c7b36b622ef3b1f770c31baf9bd4611e87f675",
}


def test_forward_manifest():
    items = []
    for filename in sorted(FORWARD_HASHES):
        sha256 = hashlib.sha256((ROOT / filename).read_bytes()).hexdigest()
        assert sha256 == FORWARD_HASHES[filename]
        items.append({"file": filename, "sha256": sha256})
    assert manifest_hash(items).startswith("f8b9b4232418")


@pytest.mark.parametrize("filename", FORWARD_HASHES)
def test_verifier_covers_forward_names(filename):
    forward = (ROOT / filename).read_text()
    verify = (ROOT / filename).with_suffix(".verify.sql").read_text()
    verify = re.sub(r"(?m)^\s*--.*$", "", verify)
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\);", forward, re.DOTALL)
    assert tables
    for table, body in tables:
        assert f"'{table}'" in verify
        columns = re.findall(r"(?m)^\s+(\w+)\s+\w+", body)
        assert columns
        for column in columns:
            assert f'["{column}",' in verify, (table, column)
    for index in re.findall(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", forward):
        assert re.search(rf"\bINDEX {index} ON public\.", verify), index
    assert re.search(r"\bRAISE\s+EXCEPTION\b", verify, re.IGNORECASE)


@pytest.mark.parametrize("filename", FORWARD_HASHES)
def test_verifier_is_read_only(filename):
    verify = (ROOT / filename).with_suffix(".verify.sql").read_text()
    # The PL/pgSQL block delimiter and quoted index definitions are not SQL statements.
    code = re.sub(r"--[^\n]*|'(?:''|[^'])*'", "", verify)
    assert "\\" not in code
    assert not re.search(
        r"\b(?:COMMIT|ROLLBACK|START\s+TRANSACTION|SAVEPOINT|RELEASE|END\s+TRANSACTION|"
        r"CREATE|ALTER|DROP|TRUNCATE|COMMENT|GRANT|REVOKE|INSERT|UPDATE|DELETE|MERGE|"
        r"COPY|CALL|EXECUTE|RESET|DISCARD|set_config)\b|\bSET\s+(?!LOCAL\b)",
        code, re.IGNORECASE,
    )
    # Only the procedural BEGIN inside the DO block is allowed.
    assert len(re.findall(r"\bBEGIN\b", code, re.IGNORECASE)) == 1
    assert re.search(r"DO\s+\$\$\s*DECLARE\b[^$]*\bBEGIN\b(?!\s*;)", code, re.IGNORECASE)
    assert not re.search(r"\bEND\s*;", code, re.IGNORECASE)
    assert len(re.findall(r"\bSET\s+LOCAL\b", code, re.IGNORECASE)) == 1
    assert re.search(r"\bSET\s+LOCAL\s+search_path\s*=", code, re.IGNORECASE)
