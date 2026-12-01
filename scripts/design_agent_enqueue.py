#!/usr/bin/env python3
"""Explicit, pilot-scoped enqueue; never starts a worker."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.design_agent.config import Config
from app.services.design_agent.queue import enqueue_trigger


def validate(args, config):
    if not config.enabled or not config.allows(args.tenant, args.project):
        raise ValueError('blocked_out_of_scope' if config.enabled else 'blocked_disabled')
    payload = json.loads(args.payload_json)
    if not isinstance(payload, dict):
        raise ValueError('payload must be a JSON object')
    return payload


async def enqueue(args, config):
    payload = validate(args, config)
    from app.core import db_pool
    pool = await db_pool.init_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                trigger_id = await enqueue_trigger(conn, args.tenant, args.project,
                    args.event, args.dedupe_key, payload)
        return {'id': str(trigger_id), 'status': 'queued'}
    finally:
        await pool.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant', required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--event', required=True,
                        choices=['new_screen_requested', 'screen_change_requested'])
    parser.add_argument('--dedupe-key', required=True)
    parser.add_argument('--payload-json', required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(asyncio.wait_for(enqueue(args, Config.from_env()), 300))))
    except (ValueError, TimeoutError) as exc:
        print(json.dumps({'status': 'rejected', 'reason': str(exc)}))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
