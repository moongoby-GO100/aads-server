#!/usr/bin/env python3
"""기억 회수율 계측 — SELECT 출력 및 구조화 로그의 경로별 합산 (DB 쓰기 없음)."""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

COVERAGE_SQL = """SELECT COUNT(*) AS created_7d,
       COUNT(*) FILTER (WHERE referenced_count > 0) AS recalled_7d,
       ROUND(100.0 * COUNT(*) FILTER (WHERE referenced_count > 0)
             / NULLIF(COUNT(*), 0), 2) AS recall_percent
FROM memory_facts
WHERE created_at >= NOW() - INTERVAL '7 days';"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', help='JSON-lines application log, timestamp required; last 7 days')
    args = parser.parse_args()
    print(COVERAGE_SQL)
    if args.log:
        hits, unique = Counter(), Counter()
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        with open(args.log) as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    stamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
                    if stamp.tzinfo is None:
                        continue
                    if stamp < cutoff or row.get('event') != 'memory_fact_recall_hit':
                        continue
                    hits[row['path']] += int(row['hits'])
                    unique[row['path']] += int(row['unique_hits'])
                except (ValueError, KeyError, TypeError):
                    continue
        print(json.dumps({'path_hits_7d': hits, 'unique_fact_turns_7d': unique}, ensure_ascii=False))


if __name__ == '__main__':
    main()
