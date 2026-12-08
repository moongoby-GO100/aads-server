#!/usr/bin/env python3
"""기억 회수율 계측 — SELECT 출력 및 구조화 로그의 경로별 합산 (DB 쓰기 없음)."""
import argparse
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

COVERAGE_SQL = """-- 분모: 현재 남아 있는 fact 중 최근 7일 생성된 전체 행(대체된 행 포함).
-- 분자: 같은 행 중 생성 시각부터 지금까지 DB에 참조가 기록된 행.
-- 자동 후보: 현재 미대체 행 중 Auto-RAG, 프리로드 또는 CEO 요약의 정적 조건 충족.
-- CEO 핵심 프로젝트는 기본값이다. 요청별 프로젝트, 유사도, 순위, 예산은 별도 적용된다.
-- DB 카운터에는 기존 도구 참조도 포함된다. 경로별 히트는 --log로 집계한다.
WITH recent AS (
    SELECT referenced_count > 0 AND last_referenced_at BETWEEN created_at AND NOW() AS recalled,
           superseded_by IS NULL AND (
               (embedding IS NOT NULL AND confidence > 0.3)
               OR (project <> '' AND confidence > 0.4
                   AND NOT (category = 'discovery' AND confidence < 0.5))
               OR (project IN ('AADS', 'KIS', 'GO100', 'SF', 'NTV2', 'NAS')
                   AND category IN ('feature_change', 'architecture_decision',
                                    'error_resolution', 'ceo_instruction'))
           ) AS automatic_candidate
    FROM memory_facts
    WHERE created_at BETWEEN NOW() - INTERVAL '7 days' AND NOW()
)
SELECT COUNT(*) AS created_7d,
       COUNT(*) FILTER (WHERE recalled) AS recalled_7d,
       ROUND(100.0 * COUNT(*) FILTER (WHERE recalled) / NULLIF(COUNT(*), 0), 2) AS recall_percent,
       COUNT(*) FILTER (WHERE automatic_candidate) AS automatic_candidates_7d,
       COUNT(*) FILTER (WHERE automatic_candidate AND recalled) AS automatic_candidates_recalled_7d
FROM recent;"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', help='JSON-lines application log, timestamp required; last 7 days')
    args = parser.parse_args()
    print(COVERAGE_SQL)
    if args.log:
        hits, unique = Counter(), Counter()
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=7)
        with open(args.log) as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    stamp = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
                    if stamp.tzinfo is None:
                        continue
                    if not cutoff <= stamp <= now:
                        continue
                    # Keep historical log files readable during the event name change.
                    event = row.get('event')
                    if event not in ('memory_fact_hit', 'memory_fact_recall_hit'):
                        continue
                    n = int(row['n'] if event == 'memory_fact_hit' else row['hits'])
                    fresh = int(row['unique_hits'])
                    hits[row['path']] += n
                    unique[row['path']] += fresh
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    continue
        print(json.dumps({'path_hits_7d': hits, 'unique_fact_turns_7d': unique}, ensure_ascii=False))


if __name__ == '__main__':
    main()
