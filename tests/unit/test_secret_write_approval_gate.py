"""Fake approval rows and command strings only. No SSH or database connections."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import db_pool
from app.services import agent_hooks, server_registry, session_auto_approve_policy
from app.services import live_trading_guard as guard
from app.services import secret_write_gate as gate

TOOL = "run_remote_command"
APPEND = r"""printf 'SIGNING_ITEM=%s\n' "$TEST_SOURCE" >> /srv/app/.env"""
COMMAND = (
    f"run_secret_op --commit {'a' * 40} --script scripts/secret_ops/example.sh "
    f"--sha256 {'b' * 64} --path /srv/app/.env --item SIGNING_ITEM"
)
INPUT = {"project": "AADS", "session_id": "session", "tenant_id": "tenant", "command": COMMAND}
READS = [
    "grep '>' .env", "cat .env | grep '>'", """grep -rn "open('.env','w')" app""",
    "grep -rn 'run_secret_op' app", "touch -r .env normal", "sed -i 's/.env/.env.example/' app/settings",
    "cd /root/.secrets && cat file 2>&1", "cd /root/.secrets && touch /tmp/other",
    "cat .env", "grep ITEM .env", "cut -d= -f2 .env", "docker compose --env-file .env config",
    "ssh -i /root/.ssh/key host uptime", "scp -i /root/.ssh/key a host:/tmp/",
    "GIT_SSH_COMMAND='ssh -i /root/.ssh/key' git fetch", "docker run --rm --env-file /x/.env img true",
    "docker compose --env-file .env up -d --no-deps x 2>&1 | tail -5",
    "AADS_RUNTIME_ENV_FILE=/x/.env bash deploy.sh bluegreen", "ls -l .env 2>&1",
    "grep -c '^A=' .env", r'grep -rn "\.env" app', "echo A=1 >> .env.example",
    "ssh -o IdentityFile=/root/.ssh/key host 'ls /tmp 2>/dev/null'",
    "scp -oIdentityFile=/root/.ssh/key .env host:/tmp/x", "sftp -i ~/.ssh/key server",
    "rsync -e 'ssh -i /root/.ssh/key' .env host:/tmp/x", "rsync .env /tmp/out",
    "ssh -i ~/.ssh/key host 'touch /tmp/test'", "bash -c 'cat .env 2>&1'",
    "docker run -v /srv/.env:/app/.env:ro image", "cp .env /tmp/x", "install .env /tmp/x",
    "cat .env >/tmp/out", "dd if=.env of=/tmp/x", "openssl x509 -in file.p12 -out /tmp/cert",
    "keytool -list -keystore /root/.secrets/test.jks", "keytool -importkeystore -srckeystore x.p12 -destkeystore /tmp/new",
    "git commit -m 'describe .env' -- app/main.py", "echo 'echo A=1 >> .env'", "ls '.env",
    """python3 -c "print(open('.env','r').read())" """, "python3 -c 'import secrets'",
    "AADS_RUNTIME_ENV_FILE=/x/.env bash deploy.sh bluegreen > /tmp/d-$(date +%s).log 2>&1",
    "X=$(ssh -i /root/.ssh/key h uptime); rm /tmp/f",
    "ssh -i /root/.ssh/key h uptime > $LOG",
    r'ssh -i /root/.ssh/key h "cp a \$D"',
    "ssh -i /root/.ssh/key h 'bash -s' <<'E'\nmkdir -p /tmp/a\nE",
    'docker run --rm --env-file /x/.env img true > "$OUT"',
    "X=`ssh -i /root/.ssh/key h uptime`; rm /tmp/f",
    "ssh -o IdentityFile=/root/.ssh/key h uptime > $LOG",
    "scp -i /root/.ssh/key a h:/tmp/ > $LOG",
    "sftp -oIdentityFile=/root/.ssh/key h > $LOG",
    "rsync -i /root/.ssh/key h:/tmp/ > $LOG",
    "rsync -e 'ssh -i /root/.ssh/key' a h:/tmp/ > $LOG",
    "GIT_SSH_COMMAND='ssh -i /root/.ssh/key' git fetch > $LOG",
    "docker compose --env-file=/x/.env config > $OUT",
    'X="$(ssh -i /root/.ssh/key h uptime)"; rm /tmp/f',
    'echo "$(ssh -i /root/.ssh/key h uptime)" > "$LOG"',
    "sudo ssh -i /root/.ssh/key h uptime > $LOG",
    "env AADS_RUNTIME_ENV_FILE=/x/.env bash deploy.sh bluegreen > $LOG",
    'ssh -i "/root/.ssh/my key" h uptime > $LOG',
    'ssh -i "$HOME/.ssh/key" h uptime > $LOG',
    'AADS_RUNTIME_ENV_FILE=/x/.env; cat "$AADS_RUNTIME_ENV_FILE" > "$LOG"',
    'AADS_RUNTIME_ENV_FILE=/x/.env; docker run --env-file "$AADS_RUNTIME_ENV_FILE" img true > "$OUT"',
]


@pytest.mark.parametrize("command", [
    APPEND, 'echo "ITEM=$VAR" | tee -a .env >/dev/null', "sed -i 's/A/B/' .env.local",
    "cp sample .env", "python3 -c \"open('.env', 'a').write('DEMO=x')\"",
    "touch /root/.secrets/item", 'printf "%s\\n" "$VAR" > /root/.secrets/ITEM',
    "ssh host 'echo ITEM=demo >> .env'", 'p=.env; printf demo >> "$p"',
    "echo demo > ~/.ssh/config", "rm id_rsa", "mv x id_ed25519", "touch id_ecdsa",
    "cp x ~/.aws/credentials", "rm .netrc", "touch credentials.json",
    "touch demo.p12", "touch demo.jks", "touch demo.keystore", "git add .env",
    "cd /root/.secrets && touch example", "cd /root/.secrets; echo demo > key",
    "cd /root/.secrets && bash -c 'touch new'", "bash scripts/secret_ops/demo.sh",
    "git commit .env", "ls .env && rm .env", "mv .env /tmp/x", "install src /srv/.env",
    "scp -i ~/.ssh/k a host:/root/.secrets/key", "rsync -av a host:/root/.secrets/",
    "truncate -s 0 .env", "chmod 600 .env", "chown user .env", "ln -s x .env",
    "mkdir /root/.secrets", "dd if=/tmp/src of=.env", "openssl pkcs12 -out file.p12",
    "keytool -genkeypair -keystore /root/.secrets/demo", "keytool -importkeystore -destkeystore demo.jks",
    "sh -c 'tee -a .env'", "bash -lc 'echo demo>.env'", "ssh -i ~/.ssh/key host 'echo A=1 >> .env'",
    "sudo -u root touch .env", "timeout 5 bash -c 'echo x > .env'", "cp -t /root/.secrets x",
    "git -C /tmp/repo add -- .env", "git commit -m msg -- .env", "echo 1 >> '.env",
    "python -c \"open('.env','a')\"", "python - <<'PY'\nopen('.env', 'w')\nPY",
    "P=.env; touch \"$P\"", "P=/root/.secrets/x; cp a \"$P\"", "foo=1; echo ok >.env",
    "ls .env; echo demo > .env 2>&1", "docker run -v /srv/.env:/app/.env:rw image",
    "ssh -i /root/.ssh/key h 'echo A=1 >> .env'",
    "X=$(ssh -i /root/.ssh/key h 'echo A=1 >> .env')",
    "ssh -i /root/.ssh/key h 'bash -s' <<'E'\necho A=1 >> /srv/.env\nE",
    'AADS_RUNTIME_ENV_FILE=/x/.env; echo A=1 >> "$AADS_RUNTIME_ENV_FILE"',
    'echo "-i /root/.ssh/key" > /root/.ssh/config',
    "ssh -i /root/.ssh/key h uptime > /root/.ssh/key",
    "ssh -i /root/.ssh/key h uptime; rm /root/.ssh/key",
    'AADS_RUNTIME_ENV_FILE=/x/.env; cp a "${AADS_RUNTIME_ENV_FILE}"',
    'P=/root/.ssh/key; ssh -i /root/.ssh/key h "touch $P"',
    'echo "-i /root/.ssh/key" > "$LOG"',
    'docker run --env-file /x/.env img true > /x/.env',
    'GIT_SSH_COMMAND="ssh -i /root/.ssh/key" git fetch; rm /root/.ssh/key',
    "rsync -e 'ssh -i /root/.ssh/key' a h:/root/.ssh/key",
    'X="$(ssh -i /root/.ssh/key h "echo A=1 >> .env")"',
    'sudo ssh -i /root/.ssh/key h uptime > /root/.ssh/key',
    'OTHER_RUNTIME_ENV_FILE=/x/.env; touch "$P"',
    'AADS_RUNTIME_ENV_FILE=/x/.env; P=$AADS_RUNTIME_ENV_FILE; touch "$P"',
    'ssh -i /root/.ssh/key h "echo -i /root/.ssh/key > $P"',
    'AADS_RUNTIME_ENV_FILE=/x/.env; bash -c \'touch "$AADS_RUNTIME_ENV_FILE"\'',
    'AADS_RUNTIME_ENV_FILE=/x/.env; echo A=1 >> "$AADS_RUNTIME_ENV_FILE" <<E\nE',
    """AADS_RUNTIME_ENV_FILE=/x/.env python3 -c "open(os.environ['AADS_RUNTIME_ENV_FILE'], 'a')" """,
])
async def test_secret_commands_are_critical_even_with_trading_gate_disabled(monkeypatch, command):
    monkeypatch.setattr(guard, "_ENABLED", False)
    inp = {**INPUT, "command": command}
    assert (await guard.classify_execution_tier(TOOL, inp))[:2] == (guard.TIER_APPROVE, "critical")
    monkeypatch.setattr(db_pool, "get_pool", Mock(side_effect=RuntimeError("offline")))
    assert json.loads(await guard.check(TOOL, inp))["blocked"]
    assert inp["command"] == command


@pytest.mark.parametrize("command", [
    "ls -l .env", "stat /root/.secrets/ITEM", "test -f .env.local",
    "grep -c '^ITEM=' .env", "cut -d= -f1 .env", "cut -d '=' -f 1 .env | wc -l",
    "sed -i 's/A/B/' .env.example", "touch .env.prod.template", "touch .env.sample",
    "sed -i 's/A/B/' tests/unit/test_secret_x.py", "python3 -c 'import secrets'",
    "docker compose --env-file .env up -d", "docker compose --env-file=.env ps",
    "docker compose --env-file=.env config --quiet",
    "touch my.env", "touch credentials.json.bak", "touch id_rsa_notes", "touch a.p12.md",
    "echo secret_name > docs/secrets.md",
    *READS,
])
def test_read_and_normal_work_pass(command):
    assert guard.classify_tier(TOOL, {"command": command})[0] == guard.TIER_PASS


@pytest.mark.parametrize(("tool", "inp"), [
    ("Bash", {"command": APPEND}), ("pc_execute", {"params": {"command": APPEND}}),
    ("pc_execute", {"command_type": "file_write", "params": {"path": ".env"}}),
    ("device_command", {"command": APPEND}), ("execute_sandbox", {"code": "open('.env','w')"}),
    ("Write", {"file_path": ".env"}), ("Edit", {"file_path": ".ssh/config"}),
    ("write_remote_file", {"path": "cert.p12"}), ("patch_remote_file", {"path": "credentials.json"}),
    ("git_remote_add", {"files": ".env"}),
])
async def test_other_tools_cannot_bypass_gate(tool, inp):
    assert guard.classify_tier(tool, inp)[:2] == (guard.TIER_APPROVE, "critical")
    assert json.loads(await guard.check(tool, inp))["blocked"]
    if tool != "git_remote_add":
        result = await agent_hooks.pre_tool_use_hook({"tool_name": tool, "tool_input": inp})
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


class Cards:
    """Fake the conditional row lock and update, including competition for one approval."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.card = None
        self.decision = None
        self.owner = True

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def transaction(self):
        return self.lock

    async def fetchval(self, sql, *args):
        if "INSERT INTO agent_permission_requests" in sql:
            self.card = args
            return "card"
        if "UPDATE agent_permission_requests" in sql:
            assert self.lock.locked() and "RETURNING id" in sql
            assert "approval_scope->'used' = '0'::jsonb" in sql
            self.decision = None
            return "card"
        return None

    async def fetchrow(self, sql, *args):
        if "FROM tenant_memberships" in sql:
            return {
                "email": "admin@example.test", "user_role": "ceo", "membership_id": "member",
                "membership_role": "owner" if self.owner else "admin", "tenant_kind": "internal",
            }
        assert self.lock.locked() and "FOR UPDATE OF a" in sql
        assert "a.max_executions = 1" in sql and "approval_scope->>'scope' = 'single'" in sql
        assert "approval_scope->>'target' = $1" in sql
        assert "a.decided_by NOT LIKE '%:%'" in sql and "policy_review" in sql
        if not self.decision or args[0] != self.card[1]:
            return None
        user, scope, maximum = self.decision
        if ":" in user or scope != "single" or maximum != 1:
            return None
        await asyncio.sleep(0)
        return {"id": "card", "tenant_id": "tenant", "decided_by": user}


@pytest.fixture
def cards(monkeypatch):
    from app import auth
    from app.services import next_step_proposals

    pool = Cards()
    monkeypatch.setattr(auth, "ADMIN_EMAIL", "admin@example.test")
    monkeypatch.setattr(db_pool, "get_pool", lambda: pool)
    monkeypatch.setattr(next_step_proposals, "_current_bubble_id", AsyncMock(return_value=None))
    monkeypatch.setattr(session_auto_approve_policy, "try_apply_policy", AsyncMock())
    monkeypatch.setattr(guard, "goal_policy_allows", AsyncMock(return_value="goal"))
    return pool


async def test_card_only_contains_path_and_item_and_skips_auto_approval(cards):
    result = json.loads(await guard.check(TOOL, INPUT.copy()))
    assert result["blocked"] and result["request_id"] == "card"
    assert cards.card[6:10] == ("critical", "pending", "live_trading", "approve")
    assert "/srv/app/.env" in cards.card[3] and "SIGNING_ITEM" in cards.card[3]
    assert "TEST_SOURCE" not in str(cards.card) and COMMAND not in str(cards.card)
    assert "scripts/secret_ops/example.sh" in cards.card[3]
    assert "a" * 40 in cards.card[3] and "b" * 64 in cards.card[3]
    assert "contabo116" in cards.card[3]
    scope = json.loads(cards.card[5])
    assert scope["target"] == cards.card[1] and scope["policy_class_reason"] == "credentials"
    session_auto_approve_policy.try_apply_policy.assert_not_awaited()
    guard.goal_policy_allows.assert_not_awaited()


async def test_card_discards_caller_reason_and_forces_manual_scope(cards):
    await guard.request_approval(
        TOOL, INPUT, "ITEM=dummy-value", session_id="session", tenant_id="tenant",
        risk_level="low", gate_source="goal_policy",
    )
    assert "dummy-value" not in str(cards.card)
    assert cards.card[6:10] == ("critical", "pending", "live_trading", "approve")
    assert not await guard.request_approval(
        TOOL, INPUT, "scheduled", session_id="session", scheduled_scope={"job_id": "job"},
    )


async def test_full_command_binding_and_atomic_single_use(cards):
    inp = {**INPUT, "command": COMMAND + " " * 500 + "--item FINAL"}
    await guard.check(TOOL, inp.copy())
    cards.decision = ("owner", "single", 1)
    for changed in (
        {"command": inp["command"].replace("FINAL", "OTHER")},
        {"command": inp["command"].replace("b" * 64, "b" * 63 + "c")},
        {"command": inp["command"].replace("a" * 40, "a" * 39 + "c")},
        {"command": inp["command"].replace("  ", " ", 1)},
        {"project": "KIS"}, {"session_id": "other"},
    ):
        other = {**inp, **changed}
        assert not await guard.is_approved(TOOL, other, other["session_id"])
        assert not await guard._consume_secret_approval(TOOL, other, other["session_id"])
    attempts = [inp.copy(), inp.copy()]
    results = await asyncio.gather(*(guard.check(TOOL, attempt) for attempt in attempts))
    assert results.count(None) == 1
    assert json.loads(next(result for result in results if result))["blocked"]
    executed = attempts[results.index(None)]["command"]
    assert "python3 -I -c" in executed and "git show " + "a" * 40 + ":scripts/run_secret_op.py" in executed
    assert executed.index("merge-base") < executed.index("git show") < executed.index("python3 -I")
    assert "--item FINAL" in executed
    assert json.loads(await guard.check(TOOL, inp.copy()))["blocked"]


@pytest.mark.parametrize("decision", [
    ("manager:1", "single", 1), ("policy:1", "single", 1), ("CEO(text):s", "single", 1),
    ("owner", "mission", 20), ("owner", "session", 20), ("owner", "project", 20),
    ("owner", "goal", 20), ("owner", "single", 20),
])
async def test_auto_proxy_and_wide_decisions_are_not_authority(cards, decision):
    await guard.check(TOOL, INPUT.copy())
    cards.decision = decision
    assert not await guard.is_approved(TOOL, INPUT, "session")
    assert not await guard._consume_secret_approval(TOOL, INPUT, "session")
    assert not await guard.is_approved(TOOL, INPUT, "session", scheduled_scope={})


async def test_nonowner_and_lookup_failure_block(cards, monkeypatch):
    await guard.check(TOOL, INPUT.copy())
    cards.decision = ("owner", "single", 1)
    cards.owner = False
    assert not await guard.is_approved(TOOL, INPUT, "session")
    assert not await guard._consume_secret_approval(TOOL, INPUT, "session")
    monkeypatch.setattr(cards, "fetchrow", AsyncMock(side_effect=RuntimeError("dummy-value")))
    result = await guard.check(TOOL, INPUT.copy())
    assert json.loads(result)["blocked"] and "dummy-value" not in result


@pytest.mark.parametrize("command", [
    APPEND, 'echo "$TEST_SOURCE" > /root/.secrets/ITEM', "echo 'ITEM=dummy-value' >> .env", 'echo "ITEM=$VAR" > .env',
    'echo "ITEM=$VAR" >> .ssh/.env', 'echo "ITEM=$VAR" >> .env; cat .env',
    'echo "ITEM=$VAR" | tee -a .env', "rm .env", "cp src .env", "git commit .env",
])
async def test_unsafe_forms_block_even_if_approved(monkeypatch, command):
    monkeypatch.setattr(guard, "is_approved", AsyncMock(return_value=True))
    result = await guard.check(TOOL, {**INPUT, "command": command})
    assert json.loads(result)["blocked"] and "dummy-value" not in result


@pytest.mark.parametrize("prefix", ["", "mcp__aads__", "mcp__aads-tools__"])
async def test_hook_never_consumes_and_only_forwards_valid_remote_form(cards, monkeypatch, prefix):
    consume = AsyncMock(side_effect=AssertionError("hook must not consume"))
    monkeypatch.setattr(guard, "_consume_secret_approval", consume)

    async def decision(tool, **args):
        result = await agent_hooks.pre_tool_use_hook({"tool_name": prefix + tool, "tool_input": args})
        return result["hookSpecificOutput"]["permissionDecision"]

    assert await decision(TOOL, **INPUT) == "allow"
    assert await decision("Bash", **INPUT) == "deny"
    sdk_input = SimpleNamespace(tool_name=prefix + TOOL, tool_input={"command": "touch .env"})
    assert (await agent_hooks.pre_tool_use_hook(sdk_input))["hookSpecificOutput"]["permissionDecision"] == "deny"
    for command in READS:
        # Native Bash retains the independent destructive-dd prohibition.
        expected = "deny" if command.startswith("dd if=") else "allow"
        native = await agent_hooks.pre_tool_use_hook({"tool_name": "Bash", "tool_input": {"command": command}})
        assert native["hookSpecificOutput"]["permissionDecision"] == expected
        if prefix:
            assert await decision("Bash", command=command) == "allow"
    for tool in ("Bash", TOOL):
        assert await decision(tool, command="ssh host 'touch .env'") == "deny"
        assert await decision(tool, command=COMMAND + "; echo x") == "deny"
    for tool in ("Write", "Edit", "write_remote_file", "patch_remote_file"):
        assert await decision(tool, path="/srv/app/.env") == "deny"
        assert await decision(tool, file_path="foo.p12") == "deny"
        assert await decision(tool, file_path="safe", path=".env") == "deny"
        assert await decision(tool, path=".env.example") == "allow"
    consume.assert_not_awaited()
    assert cards.card is None


@pytest.mark.parametrize("prefix", ["", "mcp__aads__", "mcp__aads-tools__"])
@pytest.mark.parametrize(("tool", "inp"), [
    (TOOL, {"command": "rm -rf /tmp/x"}),
    (TOOL, {"command": "DELETE FROM demo"}),
    (TOOL, {"command": "dd if=/tmp/a of=/tmp/b"}),
    (TOOL, {"command": "git push origin main --force"}),
    ("query_project_database", {"query": "DELETE FROM demo"}),
])
async def test_hook_nonsecret_checks_use_original_tool_name(prefix, tool, inp):
    sdk_input = SimpleNamespace(tool_name=prefix + tool, tool_input=inp)
    result = await agent_hooks.pre_tool_use_hook(sdk_input)
    assert result["hookSpecificOutput"]["permissionDecision"] == ("allow" if prefix else "deny")


@pytest.mark.parametrize("command", [
    COMMAND + suffix for suffix in (";", "; true", " | cat", " $(id)", " extra", " --value demo",
                                    " --path /x/.env", " --item SIGNING_ITEM", "\ntrue", " `id`")
] + [
    COMMAND.replace("/srv/app/.env", value) for value in (
        ".env", "/srv/../.env", "/x/.env.example", "/x/.env.prod.template", "/x/.env.dist", "/x/.env.sample",
        "/root/.ssh/.env", "/root/.secrets/id_ed25519", "/root/.secrets/id_ecdsa_sk", "/root/.secrets/.ssh/key", "/tmp/key.p12",
        "/root/.secrets/../key", "/root/.secrets", "/tmp/file", "/x/.env;true",
    )
] + [
    COMMAND.replace("a" * 40, "a" * 39), COMMAND.replace("b" * 64, "z" * 64),
    COMMAND.replace("example.sh", "../escape.sh"), COMMAND.replace("SIGNING_ITEM", "X=dummy"),
    COMMAND + " --host unregistered", COMMAND.replace("--item", "--host"),
])
async def test_malformed_request_cannot_create_or_consume_card(cards, command):
    inp = {**INPUT, "command": command}
    cards.decision = ("owner", "single", 1)
    result = json.loads(await guard.check(TOOL, inp))
    assert result["error"] == "secret_write_blocked" and "run_secret_op --commit" in result["message"]
    assert cards.card is None and cards.decision and inp["command"] == command
    assert not await guard.request_approval(TOOL, inp, "ignore", session_id="session", tenant_id="tenant")


async def test_symlink_in_target_is_rejected_before_card(cards, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    command = COMMAND.replace("/srv/app/.env", str(link / ".env"))
    assert json.loads(await guard.check(TOOL, {**INPUT, "command": command}))["blocked"]
    assert cards.card is None


@pytest.mark.parametrize("signing_path", [
    "/root/.secrets/sign.p12", "/root/.secrets/ohvis-android/release.p12",
])
async def test_signing_shape_with_registered_backup_and_four_items(cards, monkeypatch, signing_path):
    command = COMMAND.replace("--item SIGNING_ITEM", (
        f"--path {signing_path} --item STORE_PATH --item STORE_PASS "
        "--item KEY_ALIAS --item KEY_PASS --host contabo42"
    ))
    inp = {**INPUT, "command": command, "reason": "dummy-value"}
    assert json.loads(await guard.check(TOOL, inp))["request_id"] == "card"
    assert "dummy-value" not in str(cards.card)
    for field in ("/srv/app/.env", signing_path, "STORE_PATH", "STORE_PASS",
                  "KEY_ALIAS", "KEY_PASS", "contabo42"):
        assert field in cards.card[3]
    cards.decision = ("owner", "single", 1)
    monkeypatch.setattr(server_registry, "is_server_decommissioning", lambda host: host == "contabo42")
    assert json.loads(await guard.check(TOOL, inp))["blocked"] and cards.decision


@pytest.mark.parametrize("host", ["jinah244", "unregistered", "116", "Contabo42"])
async def test_invalid_ledger_host_cannot_create_or_consume_card(cards, host):
    inp = {**INPUT, "command": COMMAND + f" --host {host}"}
    assert json.loads(await guard.check(TOOL, inp))["error"] == "secret_write_blocked"
    assert cards.card is None
    # Simulate an already approved row with the exact binding, including the invalid host.
    cards.card = (None, "secret:" + guard._secret_binding("session", TOOL, inp))
    cards.decision = ("owner", "single", 1)
    assert not await guard._consume_secret_approval(TOOL, inp, "session")
    assert cards.decision


async def test_only_execution_check_can_use_direct_approval(cards):
    await guard.check(TOOL, INPUT.copy())
    cards.decision = ("owner", "single", 1)
    assert not await guard.is_approved(TOOL, INPUT, "session", scheduled_scope={"job_id": "job"})
    assert not await guard.is_approved(TOOL, INPUT, "session")
    assert cards.decision and await guard.check(TOOL, INPUT.copy()) is None


def test_gate_protects_its_own_code_and_retains_policy():
    for path in ("app/services/secret_write_gate.py", "scripts/run_secret_op.py", "scripts/secret_ops/key.sh"):
        assert guard.is_approval_protected_path(path)
    policy = agent_hooks._HIGH_RISK_ACTION_APPROVAL_POLICY
    assert "secret_write" in policy["approval_required"] and "secret_write" not in policy["always_deny"]
    assert guard.secret_write_required is gate.secret_write_required


@pytest.mark.parametrize("changed", [
    {"session_id": "other"}, {"project": "KIS"},
    {"command": COMMAND.replace("SIGNING_ITEM", "OTHER")},
    {"command": COMMAND.replace("b" * 64, "f" + "b" * 63)},
])
async def test_changed_request_gets_a_new_binding_and_stays_blocked(cards, changed):
    await guard.check(TOOL, INPUT.copy())
    previous = cards.card[1]
    cards.decision = ("owner", "single", 1)
    result = json.loads(await guard.check(TOOL, {**INPUT, **changed}))
    assert result["blocked"] and result["request_id"] == "card"
    assert cards.card[1] != previous and cards.decision


async def test_registry_failure_cannot_grant_or_record_a_request(cards, monkeypatch):
    monkeypatch.setattr(server_registry, "is_server_decommissioning",
                        Mock(side_effect=RuntimeError("dummy-registry-error")))
    inp = {**INPUT, "command": COMMAND + " --host contabo42"}
    result = await guard.check(TOOL, inp)
    assert json.loads(result)["blocked"] and "dummy-registry-error" not in result and cards.card is None
    assert not await guard.request_approval(TOOL, inp, "unused", session_id="session", tenant_id="tenant")
    assert cards.card is None


async def test_missing_session_or_project_does_not_issue_a_card(cards):
    for field in ("session_id", "project"):
        result = json.loads(await guard.check(TOOL, {**INPUT, field: ""}))
        assert result["blocked"] and cards.card is None


@pytest.mark.parametrize("command", [
    "perl -pi -e 's/a/b/' .env", "ruby -i -pe 'x' .env",
    "awk '{print > \".env\"}' a", "docker cp a c:/app/.env",
    "curl -o /x/.env http://a", "curl --output /x/.env http://a",
    "curl --output=/x/.env http://a", "curl -o/x/.env http://a",
    "wget -O /x/.env http://a", "wget --output-document /x/.env http://a",
    "wget --output-document=/x/.env http://a",
    "tar -xf a -C /root/.ssh", "tar -xf a --directory /root/.ssh",
    "tar -xf a --directory=/root/.ssh",
    "find /x -name .env -delete", "find /x -name .env -exec rm {} +",
    "ssh-keygen -f /root/.ssh/id_rsa", "cp a .env #x",
    "git checkout -- .env", "git restore .env", "cp a /tmp/a#x .env",
    "cp a /tmp/x # comment\ncp a .env",
    'P=.env; echo a > "$P"',
])
def test_requested_secret_writes(command):
    assert gate.secret_write_required(TOOL, {"command": command})


@pytest.mark.parametrize("command", [
    "docker compose -p aads --env-file /x/.env ps > $OUT",
    "set -a; . /x/.env; set +a; bash run.sh > $OUT",
    "stat -c %a .env; date > /tmp/$X",
    "docker cp c:/app/.env /tmp/a", "curl -T .env",
    "tar -cf /tmp/a.tar .env", "find /x -name .env",
    "find /x -name .env -exec stat {} +", "git diff -- .env.example",
    "ssh-keygen -l -f /root/.ssh/id_rsa", "ssh-keygen -y -f /root/.ssh/id_rsa",
    "ssh-keygen -F host -f /root/.ssh/known_hosts",
    "echo foo#bar > /tmp/out", "echo '# .env' > /tmp/out", 'cp a .env "#x"',
])
def test_requested_reads_and_safe_commands(command):
    assert not gate.secret_write_required(TOOL, {"command": command})


def test_long_command_finishes_within_half_second():
    from time import perf_counter

    command = "echo " + "word " * 20_000 + "> .env"
    start = perf_counter()
    assert gate.secret_write_required(TOOL, {"command": command})
    assert perf_counter() - start < 2


@pytest.mark.parametrize(("command", "expected"), [
    ("for f in .env x; do echo A=1 >> $f; done", True),
    ('for f in /x/.env; do echo a > "$f"; done', True),
    ("set -- .env; echo a > $1", True),
    ("ls .env | while read f; do echo a > $f; done", True),
    ("find /x -name .env | while read f; do echo a >> $f; done", True),
    ("stat -c %n .env | while read f; do echo a > $f; done", True),
    ("(stat -c %n .env) | while read f; do echo a > $f; done", True),
    ("(stat -c %n .env; echo b) | while read f; do echo a > $f; done", True),
    ("stat -c %n .env > /tmp/l; while read f; do echo a > $f; done < /tmp/l", True),
    ("printf -v P .env; echo a > $P", True),
    ("export P=.env; bash -c 'echo a > $P'", True),
    ("P=/x/.env bash -c 'echo a >> $P'", True),
    ('P=.env; ssh h "echo a > $P"', True),
    ('P=.env; sudo bash -c "echo a > $P"', True),
    (". /x/.env; P=.env; echo a > $P", True),
    ("perl -i -e 'open(F,\">.env\")' x", True),
    ("perl -pi -e 's/a/b/' .env", True),
    ("perl -i.bak -pe 's/a/b/' .env", True),
    ("perl -0pi -e 's/a/b/' .env", True),
    ("perl -0777pi -e 's/a/b/' .env", True),
    ("perl -wpi -e 's/a/b/' .env", True),
    ("perl -MFile::Basename -ne 'print' .env", False),
    ("perl -0777 -ne 'print' .env", False),
    ("perl -ne 'print if /x/' .env", False),
    ("AADS_RUNTIME_ENV_FILE=/x/.env perl -e 'open(F,\">$ENV{AADS_RUNTIME_ENV_FILE}\")'", True),
    ("AADS_RUNTIME_ENV_FILE=/x/.env; perl -e 'open(F,\">$ENV{AADS_RUNTIME_ENV_FILE}\")'", True),
    ("AADS_RUNTIME_ENV_FILE=/x/.env ruby -e 'File.write(ENV[\"AADS_RUNTIME_ENV_FILE\"],1)'", True),
    ("curl -so /x/.env http://a", True),
    ("curl -sLo .env http://a", True),
    ("wget -qO .env http://a", True),
    ("awk -F: '{print > \".env\"}' a", True),
    ("tar -C /root/.ssh -xf a", True),
    ("find /x -name .env -exec /bin/rm {} ;", True),
    ("find /x -name .env -exec sed -i s/a/b/ {} +", True),
    ("curl -so /dev/null http://a", False),
    ("wget -qO- http://a", False),
    ("awk -F= '{print $1}' .env", False),
    ("tar -C /root/.ssh -cf /tmp/a.tar .", False),
    ("find /x -name .env -exec stat {} +", False),
    ("find /x -name .env -exec cp {} /tmp/a ;", False),
    ("bash -c 'stat .env; echo a > $P'", True),
    ("stat .env > $OUT", False),
])
def test_r2_secret_write_regressions(command, expected):
    assert gate.secret_write_required(TOOL, {"command": command}) is expected
