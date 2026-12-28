"""Tests ensuring AADS DB passwords are not hardcoded in source, scripts, or compose files."""
from __future__ import annotations

import asyncio
import importlib
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

SCOPE_FILES: tuple[str, ...] = (
    "app/api/briefing.py",
    "app/api/debate_logs.py",
    "app/api/lessons.py",
    "app/api/ops.py",
    "app/api/strategy.py",
    "app/services/chat_tools.py",
    "app/services/cross_validator.py",
    "app/services/deploy_lock.py",
    "app/services/health_checker.py",
    "conversations_standalone.py",
    "docker-compose.prod.yml",
    "docker-compose.yml",
    "scripts/backfill_chat_embeddings.py",
    "scripts/build_kg.py",
    "scripts/error_book.py",
    "scripts/extract_stamp_image.py",
    "scripts/frontend_diagnostics.py",
    "scripts/generate_now.py",
    "scripts/import_claude_code_session.py",
    "scripts/index_docs.py",
    "scripts/migrate_handover.py",
    "scripts/save_photo.py",
    "scripts/thinking_e2e_check.py",
    "scripts/tmp_register_antigravity.py",
)

_PG_URL_RE = re.compile(
    r"postgres(?:ql)?(?:\+[a-z0-9_]+)?://([^:/@\s\"']+):([^@\s\"']+)@",
    re.IGNORECASE,
)
_ENV_ASSIGN_RE = re.compile(
    r"(?:^|[\s,\-(])(?:export\s+)?(PGPASSWORD|POSTGRES_PASSWORD|PG_PASSWORD)\s*[:=]\s*([\"']?)([^\s\"'#),;]+)\2"
)
_COMPOSE_DEFAULT_RE = re.compile(
    r"\$\{(?:PGPASSWORD|POSTGRES_PASSWORD|PG_PASSWORD):-([^}]+)\}"
)

_PLACEHOLDER_EXACT = {
    "",
    "pass",
    "password",
    "passwd",
    "pwd",
    "pw",
    "secret",
    "test",
    "testpass",
    "test_pass",
    "test_password",
    "fake",
    "fakepass",
    "fake_password",
    "dummy",
    "dummypass",
    "dummy_password",
    "example",
    "changeme",
    "change_me",
    "your_password",
    "your-password",
    "your_db_password",
    "your-db-password",
    "postgres",
    "aads",
    "user",
    "admin",
    "local",
    "localhost",
    "dev",
    "devpass",
    "dbpass",
    "redacted",
    "placeholder",
    "none",
    "null",
    "xxx",
    "xxxx",
    "...",
    "1234",
    "123456",
}

_PLACEHOLDER_PREFIXES = (
    "fake",
    "dummy",
    "test_",
    "test-",
    "example",
    "your_",
    "your-",
    "placeholder",
    "redacted",
    "changeme",
    "***",
)


def _is_safe_value(raw: str) -> bool:
    val = raw.strip()
    if not val:
        return True
    # Variable references, templates, regexes, or bracketed placeholders
    if any(ch in val for ch in ("$", "{", "}", "<", ">", "[", "]", "%", "\\", "*")):
        return True
    lower = val.lower()
    if lower in _PLACEHOLDER_EXACT:
        return True
    if any(lower.startswith(p) for p in _PLACEHOLDER_PREFIXES):
        return True
    return False


def scan_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Return list of (1-based line number, rule_id) without ever returning secret values."""
    findings: list[tuple[int, str]] = []
    for lineno, line in enumerate(lines, 1):
        # 1) Compose/shell default fallback with literal password: ${POSTGRES_PASSWORD:-literal}
        for m in _COMPOSE_DEFAULT_RE.finditer(line):
            default_val = m.group(1)
            if not _is_safe_value(default_val):
                findings.append((lineno, "compose_default_literal"))

        # 2) postgresql://user:password@
        for m in _PG_URL_RE.finditer(line):
            pw = m.group(2)
            if not _is_safe_value(pw):
                findings.append((lineno, "pg_url_literal_password"))

        # 3) Direct assignment to PGPASSWORD / POSTGRES_PASSWORD / PG_PASSWORD
        for m in _ENV_ASSIGN_RE.finditer(line):
            val = m.group(3)
            # Ignore Python/shell expressions like os.getenv(...) or env.get(...)
            if val.startswith(("os.", "env.", "settings.", "getattr(", "None", "True", "False")):
                continue
            if not _is_safe_value(val):
                findings.append((lineno, f"env_literal_{m.group(1)}"))
    return findings


def scan_file(path: Path) -> list[tuple[int, str]]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return scan_lines(text.splitlines())


def format_findings(rel_path: str, findings: list[tuple[int, str]]) -> list[str]:
    """Format findings with ONLY filename, line number, and rule id (never values)."""
    return [f"{rel_path}:{lineno} ({rule})" for lineno, rule in findings]


def test_scope_files_have_no_hardcoded_db_password():
    violations: list[str] = []
    for rel in SCOPE_FILES:
        full = REPO_ROOT / rel
        assert full.exists(), f"Missing scope file: {rel}"
        found = scan_file(full)
        violations.extend(format_findings(rel, found))
    assert not violations, "Hardcoded DB password detected:\n" + "\n".join(violations)


def test_scanner_detects_hardcoded_values_without_leaking_value():
    synthetic_secret = "SyntheticS3cr3t999"
    bad_lines = [
        f'DATABASE_URL = "postgresql://aads:{synthetic_secret}@aads-postgres:5432/aads"',
        f'PGPASSWORD="{synthetic_secret}"',
        f"POSTGRES_PASSWORD={synthetic_secret}",
        f"POSTGRES_PASSWORD=${{POSTGRES_PASSWORD:-{synthetic_secret}}}",
    ]
    found = scan_lines(bad_lines)
    assert len(found) >= 4
    formatted = "\n".join(format_findings("synthetic.py", found))
    assert "synthetic.py:1" in formatted
    assert "synthetic.py:2" in formatted
    assert "synthetic.py:3" in formatted
    assert "synthetic.py:4" in formatted
    assert synthetic_secret not in formatted

    safe_lines = [
        'DATABASE_URL = os.getenv("DATABASE_URL", "")',
        'url = f"postgresql://aads:{pw}@localhost:5433/aads"',
        'PSQL = \'PGPASSWORD="$POSTGRES_PASSWORD" exec psql "$@"\'',
        "- POSTGRES_PASSWORD=${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}",
        'TEST_URL = "postgresql://u:testpass@localhost:5432/testdb"',
    ]
    assert scan_lines(safe_lines) == []


def test_compose_prod_requires_postgres_password():
    content = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "${POSTGRES_PASSWORD:-}" not in content
    assert "${POSTGRES_PASSWORD:?" in content


def test_app_modules_import_and_fail_clearly_when_database_url_empty(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    for mod_name, fn_name in [
        ("app.api.debate_logs", "_get_conn"),
        ("app.api.lessons", "_get_conn"),
        ("app.api.strategy", "_get_conn"),
    ]:
        mod = importlib.import_module(mod_name)
        monkeypatch.setattr(mod, "DATABASE_URL", "")
        with pytest.raises(RuntimeError, match="DATABASE_URL"):
            asyncio.run(getattr(mod, fn_name)())

    chat_tools = importlib.import_module("app.services.chat_tools")
    monkeypatch.setattr(chat_tools, "_DATABASE_URL", "")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        chat_tools._require_db_url()

    health_checker = importlib.import_module("app.services.health_checker")
    monkeypatch.setattr(health_checker, "DATABASE_URL", "")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        health_checker._require_db_url()


def test_import_claude_code_session_redacts_and_avoids_empty_pgpassword(monkeypatch):
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    mod = importlib.import_module("import_claude_code_session")

    # Redaction works on URLs containing credentials
    redacted = mod.redact("connect postgresql://aads:SomeSecret99@host:5432/aads ok")
    assert "SomeSecret99" not in redacted
    assert "[REDACTED]" in redacted

    # When AADS_PG_PASSWORD and PGPASSWORD are unset, do not pass empty PGPASSWORD
    monkeypatch.setattr(mod, "PG_PASSWORD", "")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    fake_proc = MagicMock(returncode=0, stdout="ok\n", stderr="")
    with patch.object(subprocess, "run", return_value=fake_proc) as mock_run:
        out = mod.psql("SELECT 1;")
        assert out == "ok"
        cmd = mock_run.call_args.args[0]
        env = mock_run.call_args.kwargs["env"]
        assert "-e" not in cmd
        assert "PGPASSWORD" not in env
