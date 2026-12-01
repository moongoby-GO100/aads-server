#!/usr/bin/env python3
"""Bounded foreground pilot execution. No resident worker."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.design_agent.config import Config
from app.services.design_agent.runner import process_one


async def run(args, config):
    if not config.enabled:
        return [{'status': 'blocked_disabled'}]
    if not config.projects_for(args.tenant):
        return [{'status': 'blocked_out_of_scope'}]
    from app.core import db_pool
    pool = await db_pool.init_pool()
    try:
        results = []
        for _ in range(args.max):
            result = await process_one(pool, args.tenant, config)
            if result is None:
                break
            results.append(result)
        return results
    finally:
        await pool.close()


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant', required=True)
    parser.add_argument('--max', type=positive_int, default=1)
    parser.add_argument('--timeout', type=positive_int, default=300)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(asyncio.wait_for(run(args, Config.from_env()), args.timeout))))
    except (ValueError, TimeoutError) as exc:
        print(json.dumps({'status': 'failed', 'reason': str(exc) or 'timeout'}))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
