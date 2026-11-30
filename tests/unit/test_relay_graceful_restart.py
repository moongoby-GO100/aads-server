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
