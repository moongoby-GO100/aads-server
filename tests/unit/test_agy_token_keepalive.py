"""agy token keepalive must avoid auto-update on filesystems with little free space."""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "agy_token_keepalive.sh"


def _run_keepalive(tmp_path, *, free_mb="20", df_fails=False, token_valid=True, agy_rc=0):
    token = tmp_path / "token.json"
    expiry = datetime.now(timezone.utc) + timedelta(hours=1 if token_valid else -1)
    token.write_text(json.dumps({"token": {"refresh_token": "fixture", "expiry": expiry.isoformat()}}))
    received_env = tmp_path / "agy-env"
    agy = tmp_path / "agy"
    agy.write_text(
        "#!/bin/bash\n"
        "printf '%s' \"${AGY_CLI_DISABLE_AUTO_UPDATE-<unset>}\" > \"$AGY_KEEPALIVE_TEST_ENV_OUT\"\n"
        "exit \"$AGY_KEEPALIVE_TEST_AGY_RC\"\n"
    )
    agy.chmod(0o755)
    df = tmp_path / "df"
    df.write_text(
        "#!/bin/bash\n"
        "[ \"$AGY_KEEPALIVE_TEST_DF_FAILS\" = 1 ] && exit 1\n"
        "printf 'Filesystem 1M-blocks Used Available Use%% Mounted on\\nmock 100 20 %s 20%% /\\n' \"$AGY_KEEPALIVE_TEST_FREE_MB\"\n"
    )
    df.chmod(0o755)
    log = tmp_path / "keepalive.log"
    env = {
        **os.environ,
        "AGY_KEEPALIVE_TOKEN_FILE": str(token),
        "AGY_KEEPALIVE_LOG_FILE": str(log),
        "AGY_KEEPALIVE_LOCK_FILE": str(tmp_path / "keepalive.lock"),
        "AGY_KEEPALIVE_AGY_BIN": str(agy),
        "AGY_KEEPALIVE_DF_BIN": str(df),
        "AGY_KEEPALIVE_LOG_DIR": str(tmp_path / "agy-log"),
        "AGY_KEEPALIVE_UPDATE_MIN_FREE_MB": "10240",
        "AGY_KEEPALIVE_TEST_ENV_OUT": str(received_env),
        "AGY_KEEPALIVE_TEST_DF_FAILS": "1" if df_fails else "0",
        "AGY_KEEPALIVE_TEST_FREE_MB": str(free_mb),
        "AGY_KEEPALIVE_TEST_AGY_RC": str(agy_rc),
    }
    env.pop("AGY_CLI_DISABLE_AUTO_UPDATE", None)
    proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=10)
    return proc, received_env.read_text(), log.read_text()


class AgyTokenKeepaliveTests(unittest.TestCase):
    def test_disk_gate_preserves_status_output_and_exit_code(self):
        disk_cases = [
            ("20", False, "true", "update=off(free=20MB)"),
            ("20000", False, "<unset>", None),
            ("20", True, "true", "update=off(free=unknownMB)"),
        ]
        status_cases = [(True, 0, "OK "), (False, 2, "FAIL rc=")]
        for free_mb, df_fails, expected_env, suffix in disk_cases:
            for token_valid, expected_rc, output_prefix in status_cases:
                with self.subTest(free_mb=free_mb, df_fails=df_fails, token_valid=token_valid):
                    with tempfile.TemporaryDirectory() as temp_dir:
                        proc, actual_env, log = _run_keepalive(
                            Path(temp_dir), free_mb=free_mb, df_fails=df_fails, token_valid=token_valid
                        )

                    self.assertEqual(proc.returncode, expected_rc)
                    self.assertTrue(proc.stdout.startswith(output_prefix), proc.stdout)
                    self.assertEqual(proc.stderr, "")
                    self.assertEqual(actual_env, expected_env)
                    if suffix:
                        self.assertIn(suffix, log)
                    else:
                        self.assertNotIn("update=off(", log)

    def test_agy_exit_status_does_not_change_keepalive_result(self):
        for token_valid, expected_rc in [(True, 0), (False, 2)]:
            with self.subTest(token_valid=token_valid):
                with tempfile.TemporaryDirectory() as temp_dir:
                    proc, _actual_env, _log = _run_keepalive(
                        Path(temp_dir), free_mb="20000", token_valid=token_valid, agy_rc=2
                    )

                self.assertEqual(proc.returncode, expected_rc)
                self.assertTrue(proc.stdout.startswith("OK " if token_valid else "FAIL rc="))


if __name__ == "__main__":
    unittest.main()
