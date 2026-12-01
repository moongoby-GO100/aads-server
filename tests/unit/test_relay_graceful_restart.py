"""Drain admission and retry contract without starting CLI subprocesses."""
import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from scripts import claude_relay_server as relay


class DrainTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old_draining = relay._DRAINING
        relay._DRAINING = False
        self.reservations = patch.object(relay, "_reserved_slots_needed_for_others", return_value=0)
        self.reservations.start()

    async def asyncTearDown(self):
        relay._DRAINING = self.old_draining
        self.reservations.stop()

    def request(self, path, authenticated=True):
        return SimpleNamespace(path=path, headers={
            'X-Claude-Relay-Secret': 'test' if authenticated else ''})

    async def dispatch(self, path, handler, authenticated=True):
        with patch.object(relay, '_load_relay_secret', return_value='test'):
            return await relay.relay_secret_middleware(self.request(path, authenticated), handler)

    async def test_auth_and_health(self):
        response = await self.dispatch('/admin/drain', relay.handle_drain, False)
        self.assertEqual(response.status, 403)
        self.assertFalse(relay._DRAINING)
        await self.dispatch('/admin/drain', relay.handle_drain)
        response = await self.dispatch('/health', relay.handle_health, False)
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.text)['draining'])
        with patch.object(relay, '_read_oauth_tokens', return_value=('', '', '', '', '')), patch.object(relay, '_DIRECT_OAUTH_ENABLED', False):
            response = await self.dispatch('/health', relay.handle_health)
        self.assertEqual(response.status, 200)
        self.assertTrue(json.loads(response.text)['draining'])
        self.assertGreater(json.loads(response.text)['process_started_at'], 0)

    async def test_existing_lease_survives_and_undrain_recovers(self):
        sem = asyncio.Semaphore(2)
        async with relay._SemaphoreLease(sem, 1, 'claude', 'existing') as lease:
            await self.dispatch('/admin/drain', relay.handle_drain)
            self.assertIn(lease._lease_id, relay._LEASE_REGISTRY)
            for name in ('claude', 'codex', 'antigravity'):
                with self.assertRaises(web.HTTPServiceUnavailable) as caught:
                    async with relay._SemaphoreLease(sem, 1, name, 'new'):
                        self.fail('admitted during drain')
                self.assertEqual(caught.exception.status, 503)
                self.assertEqual(caught.exception.headers['Retry-After'], '3')
                self.assert_retryable(caught.exception.text)
            await self.dispatch('/admin/undrain', relay.handle_drain)
            async with relay._SemaphoreLease(sem, 1, 'codex', 'recovered'):
                pass
        self.assertNotIn(lease._lease_id, relay._LEASE_REGISTRY)
        self.assertEqual(sem._value, 2)

    async def test_stream_paths_reject_before_handler(self):
        await self.dispatch('/admin/drain', relay.handle_drain)
        async def handler(request):
            return web.json_response({'ok': True})
        for path in ('/stream', '/codex-stream', '/antigravity-stream'):
            with self.assertRaises(web.HTTPServiceUnavailable):
                await self.dispatch(path, handler)
        for path in ('/models', '/antigravity-models', '/leases'):
            self.assertEqual((await self.dispatch(path, handler)).status, 200)

    async def test_waiting_acquisition_cannot_enter_after_drain(self):
        sem = asyncio.Semaphore(0)
        task = asyncio.create_task(relay._SemaphoreLease(sem, 3, 'codex', 'queued').__aenter__())
        await asyncio.sleep(0)
        await self.dispatch('/admin/drain', relay.handle_drain)
        sem.release()
        with self.assertRaises(web.HTTPServiceUnavailable):
            await task
        self.assertEqual(sem._value, 1)

    def assert_retryable(self, body):
        # Execute the actual classifier and constants without importing the app's
        # unrelated database/LLM dependencies.
        tree = ast.parse(Path('app/services/model_selector.py').read_text())
        names = {'_RELAY_RETRYABLE_ERROR_MARKERS', '_RELAY_NON_RETRYABLE_ERROR_MARKERS'}
        nodes = [n for n in tree.body if (
            isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets)
        ) or (isinstance(n, ast.FunctionDef) and n.name == '_is_relay_retryable_error')]
        namespace = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), '<classifier>', 'exec'), namespace)
        self.assertTrue(namespace['_is_relay_retryable_error'](body))


# ---------------------------------------------------------------------------
# Real-shell tests of scripts/restart-claude-relay-when-idle.sh with stubbed
# curl/systemctl/sleep/logger/date and a fake clock (no wall-clock dependence).
# ---------------------------------------------------------------------------
import os
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'restart-claude-relay-when-idle.sh'

_STUB_PY = r'''#!/usr/bin/env python3
import json, os, sys
root = os.environ["STUB_ROOT"]
name = os.path.basename(sys.argv[0])
def clock():
    return int(open(root + "/clock").read())
def advance(n):
    new = clock() + int(n)  # read before open("w") truncates the file
    open(root + "/clock", "w").write(str(new))
def log(line):
    open(root + "/calls.log", "a").write(line + "\n")
def cfg():
    return json.load(open(root + "/cfg.json"))
def nth(key):
    """Return the next entry of a per-call sequence (last entry repeats)."""
    path = root + "/n_" + key
    n = int(open(path).read()) if os.path.exists(path) else 0
    open(path, "w").write(str(n + 1))
    seq = cfg().get(key) or [{}]
    return seq[min(n, len(seq) - 1)]

if name == "date":
    print(clock())
elif name == "sleep":
    advance(float(sys.argv[1]))
elif name == "logger":
    log("logger " + " ".join(sys.argv[1:]))
elif name == "curl":
    args = sys.argv[1:]
    method, out, write, url = "GET", None, None, args[-1]
    for i, a in enumerate(args):
        if a == "-X": method = args[i + 1]
        if a == "-o": out = args[i + 1]
        if a == "-w": write = args[i + 1]
    path = "/" + url.split("//", 1)[1].split("/", 1)[1]
    log("curl %s %s" % (method, path))
    key = {"/admin/drain": "drain", "/admin/undrain": "undrain",
           "/leases": "leases", "/health": "health"}[path]
    e = nth(key)
    advance(e.get("advance", 0))
    if e.get("rc"):
        sys.exit(e["rc"])
    code = e.get("code", 200)
    body = e.get("body", "")
    if out:
        open(out, "w").write(body)
    if write:
        sys.stdout.write(str(code))
    elif code >= 400:
        sys.exit(22)
    else:
        sys.stdout.write(body)
elif name == "systemctl":
    if sys.argv[1] == "show":
        log("systemctl show")
        e = nth("show")
        advance(e.get("advance", 0))
        if e.get("rc"):
            sys.exit(e["rc"])
        print("ActiveEnterTimestampMonotonic=%s" % e.get("value", ""))
    else:
        log("systemctl " + " ".join(sys.argv[1:]))
        advance(cfg().get("restart_advance", 0))
'''

CLOCK0 = 1000000


def _health(started=None):
    return json.dumps({'status': 'ok', 'draining': False, 'process_started_at': started})


def _leases(total):
    return json.dumps({'total': total, 'leases': []})


def _run(tmp_path, cfg, max_wait=100):
    stubs = tmp_path / 'bin'
    stubs.mkdir()
    for n in ('curl', 'systemctl', 'sleep', 'logger', 'date'):
        f = stubs / n
        f.write_text(_STUB_PY)
        f.chmod(0o755)
    (tmp_path / 'clock').write_text(str(CLOCK0))
    (tmp_path / 'cfg.json').write_text(json.dumps(cfg))
    env = dict(os.environ, PATH='%s:%s' % (stubs, os.environ['PATH']), STUB_ROOT=str(tmp_path),
               CLAUDE_RELAY_SHARED_SECRET='s3cret', CLAUDE_RELAY_URL='http://relay.test',
               AADS_RELAY_RESTART_LOCK=str(tmp_path / 'lock'))
    proc = subprocess.run(['bash', str(SCRIPT), str(max_wait)], env=env, capture_output=True,
                          text=True, timeout=60)
    calls = (tmp_path / 'calls.log').read_text().splitlines() if (tmp_path / 'calls.log').exists() else []
    return proc, calls


def _count(calls, text):
    return sum(1 for c in calls if c == text)


NOT_FOUND = [{'code': 404}]


def test_fallback_idle_restart_ok(tmp_path):  # (a)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND, 'leases': [{'body': _leases(0)}],
        'show': [{'value': '500'}], 'health': [{'body': _health(CLOCK0 + 50)}]})
    assert proc.returncode == 0, proc.stderr
    assert _count(calls, 'curl POST /admin/drain') == 1
    assert _count(calls, 'curl GET /leases') == 3
    assert _count(calls, 'systemctl restart claude-relay.service') == 1


def test_fallback_timeout_before_idle(tmp_path):  # (b)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND, 'leases': [{'body': _leases(2)}]}, max_wait=20)
    assert proc.returncode == 2
    assert not any(c.startswith('systemctl restart') for c in calls)
    assert _count(calls, 'curl POST /admin/drain') == 1


def test_fallback_deadline_passes_during_third_lease_poll(tmp_path):  # (b2)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND,
        'leases': [{'body': _leases(0)}, {'body': _leases(0)}, {'body': _leases(0), 'advance': 1000}],
        'show': [{'value': '500'}]}, max_wait=100)
    assert proc.returncode == 2
    assert _count(calls, 'curl GET /leases') == 3
    assert not any(c.startswith('systemctl restart') for c in calls)


def test_fallback_deadline_rechecked_right_before_restart(tmp_path):  # (b3)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND, 'leases': [{'body': _leases(0)}],
        'show': [{'value': '500', 'advance': 1000}]}, max_wait=100)
    assert proc.returncode == 2
    assert _count(calls, 'systemctl show') == 1
    assert _count(calls, 'curl GET /leases') == 3
    assert not any(c.startswith('systemctl restart') for c in calls)


def test_drain_200_uses_existing_drain_path(tmp_path):  # (c)
    proc, calls = _run(tmp_path, {
        'drain': [{'body': json.dumps({'draining': True})}],
        'health': [{'body': json.dumps({'draining': True, 'lease_count': 0})},
                   {'body': json.dumps({'status': 'ok', 'draining': False,
                                        'process_started_at': CLOCK0 + 50})}]})
    assert proc.returncode == 0, proc.stderr
    assert _count(calls, 'curl POST /admin/drain') == 1
    assert _count(calls, 'curl GET /leases') == 0
    assert _count(calls, 'systemctl restart claude-relay.service') == 1


def test_drain_connection_failure_attempts_undrain(tmp_path):  # (d)
    proc, calls = _run(tmp_path, {'drain': [{'rc': 7}], 'undrain': [{'rc': 7}]})
    assert proc.returncode == 1
    assert _count(calls, 'curl POST /admin/drain') == 1
    assert _count(calls, 'curl POST /admin/undrain') == 1
    assert _count(calls, 'curl GET /leases') == 0
    assert not any(c.startswith('systemctl restart') for c in calls)


def test_restart_unverified_without_baseline_is_rc3(tmp_path):  # (e)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND, 'leases': [{'body': _leases(0)}],
        'show': [{'rc': 1}], 'health': [{'body': _health(None)}]})
    assert proc.returncode == 3
    assert _count(calls, 'systemctl restart claude-relay.service') == 1
    assert any('unverified' in c for c in calls)


def test_null_started_at_verified_by_monotonic_increase(tmp_path):  # (f)
    proc, calls = _run(tmp_path, {
        'drain': NOT_FOUND, 'leases': [{'body': _leases(0)}],
        'show': [{'value': '500'}, {'value': '900'}], 'health': [{'body': _health(None)}]})
    assert proc.returncode == 0, proc.stderr
    assert _count(calls, 'systemctl restart claude-relay.service') == 1
    assert _count(calls, 'systemctl show') == 2
