#!/usr/bin/env python3
"""Read-only host quota service; independent of in-flight model relay calls."""
import asyncio
import hmac
import logging
import os
import sys
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.account_login import _antigravity_binding, ANTIGRAVITY_BIN
from scripts.agy_usage import UsageCollector
from scripts import agy_login

collector = UsageCollector(timeout=25)
SECRET_PATH = Path('/root/aads/aads-server/scripts/claude_relay_secret.txt')
REFRESH_LEAD_SECONDS = 30.0
REFRESH_MAX_DELAY = 90.0
REFRESH_MIN_DELAY = 5.0
REFRESH_IDLE_INTERVAL = 30.0
logger = logging.getLogger(__name__)


@web.middleware
async def authorize(request, handler):
    secret = SECRET_PATH.read_text().strip()
    if not secret or not hmac.compare_digest(request.headers.get('X-Claude-Relay-Secret', ''), secret):
        raise web.HTTPForbidden()
    return await handler(request)


def _usage_env():
    env = {k: v for k, v in os.environ.items() if k in ('HOME', 'PATH', 'LANG', 'LC_ALL', 'TZ')}
    env['TERM'] = 'xterm-256color'
    return env


async def usage(request):
    binding = _antigravity_binding()
    env = _usage_env()
    observation = await collector.get(binding, str(ANTIGRAVITY_BIN), env, [], wait_timeout=.2)
    latest = _antigravity_binding()
    if any(binding.get(k) != latest.get(k) for k in ('account', 'bound', 'needs_login')):
        collector.observe_binding(latest, env)
        return web.json_response(dict(latest, usage_status='unknown', groups=[], quota_account=None))
    binding.update(observation)
    if observation.get('runtime_auth_status') == 'login_required':
        binding.update(bound=False, needs_login=True, account_verified=False)
    else:
        binding['account_verified'] = observation.get('runtime_auth_status') == 'verified'
        if not observation.get('quota_account'):
            binding['bound'] = False
    return web.json_response(binding)


async def login(request):
    try:
        login_id = request.match_info.get('login_id')
        if not login_id:
            return web.json_response(await agy_login.start())
        if request.method == 'DELETE':
            return web.json_response(await agy_login.cancel(login_id))
        if request.method == 'POST':
            body = await request.json()
            return web.json_response(await agy_login.submit(login_id, str(body.get('code', ''))))
        return web.json_response(agy_login.public(agy_login.get(login_id)))
    except ValueError as exc:
        return web.json_response({'error': str(exc)}, status=400)


async def refresh_once():
    binding = _antigravity_binding()
    env = _usage_env()
    result = await collector.refresh_if_due(binding, str(ANTIGRAVITY_BIN), env, [], lead_time=REFRESH_LEAD_SECONDS)
    latest = _antigravity_binding()
    if any(binding.get(k) != latest.get(k) for k in ('account', 'bound', 'needs_login')):
        collector.observe_binding(latest, env)
    return result


async def _background_refresh_ctx(app):
    async def refresh_loop():
        while True:
            try:
                await refresh_once()
                delay = collector.next_refresh_delay(lead_time=REFRESH_LEAD_SECONDS,
                    idle_interval=REFRESH_IDLE_INTERVAL, min_delay=REFRESH_MIN_DELAY,
                    max_delay=REFRESH_MAX_DELAY)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning('AGY quota background refresh failed', exc_info=True)
                delay = REFRESH_IDLE_INTERVAL
            await asyncio.sleep(delay)

    task = asyncio.create_task(refresh_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await collector.close()


def create_app(*, enable_background_refresh=True):
    app = web.Application(middlewares=[authorize])
    app.router.add_get('/usage', usage)
    app.router.add_post('/account-login', login)
    app.router.add_get('/account-login/{login_id}', login)
    app.router.add_post('/account-login/{login_id}/code', login)
    app.router.add_delete('/account-login/{login_id}', login)
    if enable_background_refresh:
        app.cleanup_ctx.append(_background_refresh_ctx)
    return app


def main():
    app = create_app()
    web.run_app(app, host=os.getenv('AGY_USAGE_BIND', '127.0.0.1'), port=8206, access_log=None)


if __name__ == '__main__':
    main()
