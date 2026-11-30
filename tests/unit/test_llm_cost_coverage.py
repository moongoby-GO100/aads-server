"""미측정 비용·커버리지 회귀시험 (외부 서비스 의존성 없이 계산 계층 검증)."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_service(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "app" / "services" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cb = load_service("llm_cost_basis")
reg = load_service("llm_candidate_registry")


def row(cost, calls=1, measured=None, source="relay_reported", model="m"):
    return dict(call_source="runner_claude_cli", model=model, cost_source=source,
                calls=calls, measured_calls=calls if measured is None else measured,
                cost_usd=cost, catalog_calls=0, job_id="j", job_status="done")


def test_partial_aggregate_preserves_sum_and_exact_coverage():
    items = cb.summarize_usage_rows([row(12, calls=10, measured=8)], min_sample=1)
    for item in (items[0], cb.summarize_by_surface(items, min_sample=1)[0]):
        assert item["total_cost_usd"] == 12
        assert item["measured_calls"] == 8
        assert item["unmeasured_calls"] == 2
        assert item["cost_coverage_pct"] == 80.0
        assert item["cost_per_success_usd"] == 12
        assert item["comparison_status"] == "ok"
        assert item["billed_usd"] is None


def test_all_unmeasured_keeps_null_in_model_and_period():
    items = cb.summarize_usage_rows([row(None, calls=10, measured=0)], min_sample=1)
    for item in (items[0], cb.summarize_by_surface(items, min_sample=1)[0]):
        assert item["total_cost_usd"] is None
        assert item["cost_per_success_usd"] is None
        assert item["cost_per_success_status"] == "insufficient_coverage"
        assert item["comparison_status"] == "insufficient_coverage"
        assert item["cost_coverage_pct"] == 0.0
        assert item["unmeasured_calls"] == 10


def test_unknown_source_cannot_disappear_from_comparison_denominator():
    items = cb.summarize_usage_rows([
        row(12, calls=7), row(None, calls=3, measured=0, source="unknown")
    ], min_sample=1)
    for item in items + cb.summarize_by_surface(items, min_sample=1):
        assert item["comparison_cost_coverage_pct"] == 70.0
        assert item["comparison_status"] == "insufficient_coverage"
        assert item["cost_per_success_usd"] is None
        assert item["cost_per_success_status"] == "insufficient_coverage"


def test_model_and_period_have_independent_coverage():
    items = cb.summarize_usage_rows([
        row(12, calls=9), row(None, measured=0, model="unmeasured")
    ], min_sample=1)
    by_model = {it["model"]: it for it in items}
    assert by_model["m"]["comparison_status"] == "ok"
    assert by_model["unmeasured"]["comparison_status"] == "insufficient_coverage"
    assert cb.summarize_by_surface(items, min_sample=1)[0]["cost_coverage_pct"] == 90.0


def test_measured_zero_is_a_measurement():
    item = cb.summarize_usage_rows([row(0)], min_sample=1)[0]
    assert item["cost_per_success_usd"] == 0.0
    assert item["cost_coverage_pct"] == 100.0
    assert item["cost_per_success_status"] == "ok"


def test_empty_and_zero_denominators():
    assert cb.cost_coverage(0, 0) == dict(measured_calls=0, unmeasured_calls=0, cost_coverage_pct=0.0)
    assert cb.summarize_usage_rows([]) == []
    assert cb.summarize_by_surface([]) == []
    assert cb.cost_per_success(12, 0, denominator_defined=True, cost_coverage_pct=100) == {
        "value": None, "status": "denominator_zero"}


def test_rounded_coverage_cannot_pass_threshold():
    item = cb.summarize_usage_rows([row(12, calls=10000, measured=7999)], min_sample=1)[0]
    assert item["cost_coverage_pct"] == 80.0
    assert item["comparison_status"] == "insufficient_coverage"


def test_sql_excludes_missing_price_and_tokens_without_coalescing_cost():
    sql = cb.COST_PER_SUCCESS_SQL
    assert "cost_usd_catalog IS NULL OR" in sql
    assert "COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) <= 0" in sql
    assert "THEN cost_usd_catalog ELSE NULL" in sql
    assert "COUNT(o.measured_cost)" in sql
    assert "SUM(o.measured_cost) AS cost_usd" in sql
    assert "COALESCE(SUM(o.measured_cost)" not in sql


@pytest.mark.parametrize("measured,unmeasured,status", [(8, 2, "ok"), (0, 10, "insufficient_coverage"),
                                                       (0, 0, "insufficient_coverage"),
                                                       (7999, 2001, "insufficient_coverage")])
def test_comparison_suppresses_savings_and_verdict(monkeypatch, measured, unmeasured, status):
    monkeypatch.setitem(sys.modules, "app.services.llm_cost_basis", cb)
    result = reg.serialize_row(dict(
        metrics_incumbent=dict(measured_calls=10, unmeasured_calls=0),
        metrics_candidate=dict(measured_calls=measured, unmeasured_calls=unmeasured),
        verdict="candidate_better", savings_pct=50, cost_per_success_incumbent=2,
        cost_per_success_candidate=1,
    ))
    assert result["cost_comparison_status"] == status
    if status == "ok":
        assert result["savings_pct"] == "50"
        assert result["verdict"] == "candidate_better"
    else:
        assert result["savings_pct"] is None
        assert result["cost_per_success_incumbent"] is None
        assert result["cost_per_success_candidate"] is None
        assert result["verdict"] == status


def test_legacy_comparison_without_coverage_is_unmeasured(monkeypatch):
    monkeypatch.setitem(sys.modules, "app.services.llm_cost_basis", cb)
    result = reg.serialize_row(dict(metrics_incumbent={}, metrics_candidate={}, savings_pct=50))
    assert result["cost_comparison_status"] == "insufficient_coverage"
    assert result["savings_pct"] is None


@pytest.mark.parametrize("source,cost,catalog,input_tokens,output_tokens,expected", [
    ("unknown", 0, None, 0, 0, None),
    ("unknown", None, None, 0, 0, None),
    ("catalog_estimated", 0, 0, 0, 0, None),
    ("catalog_estimated", 1, None, 10, 20, None),
    ("catalog_estimated", 1, 1, 10, 20, 1),
    ("catalog_estimated", 1, 1, None, 20, None),
    ("relay_reported", 0, None, 0, 0, 0),
    ("relay_reported", 2, None, 0, 0, 2),
])
def test_actual_aggregation_sql_null_semantics(source, cost, catalog, input_tokens, output_tokens, expected):
    # SQLite도 SUM/FILTER/CTE의 NULL 의미가 같으므로 날짜·타입 표기만 치환해
    # 실제 집계 SQL을 실행한다. PostgreSQL 통합 검증을 대체하지는 않는다.
    import re
    import sqlite3

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE oauth_usage_log (
                call_source TEXT, model TEXT, cost_source TEXT, job_id TEXT, session_id TEXT,
                cost_usd REAL, cost_usd_catalog REAL, input_tokens INTEGER, output_tokens INTEGER,
                cache_read_tokens INTEGER, cache_creation_tokens INTEGER, created_at TEXT);
            CREATE TABLE chat_sessions (id TEXT);
            CREATE TABLE pipeline_jobs (job_id TEXT, status TEXT);
            INSERT INTO pipeline_jobs VALUES ('j', 'done');
        """)
        conn.execute("INSERT INTO oauth_usage_log VALUES ('runner_claude_cli', 'm', ?, 'j', '', ?, ?, ?, ?, 0, 0, '')",
                     (source, cost, catalog, input_tokens, output_tokens))
        sql = re.sub(r"WHERE o.created_at >= NOW\(\) - \(INTERVAL '1 day' \* \$1::int\)", "", cb.COST_PER_SUCCESS_SQL)
        sql = re.sub(r"::(?:bigint|text)", "", sql)
        rows = [dict(r) for r in conn.execute(sql)]
        assert rows[0]["cost_usd"] == expected
        assert rows[0]["measured_calls"] == (0 if expected is None else 1)
        item = cb.summarize_usage_rows(rows, min_sample=1)[0]
        assert item["total_cost_usd"] == expected
        if input_tokens is None or output_tokens is None or input_tokens + output_tokens == 0:
            assert item["catalog_cost_usd"] is None


def test_fully_measured_keeps_success_denominator_and_catalog_separate():
    rows = []
    for i in range(5):
        r = row(3)
        r.update(job_id=f"j-{i}", cost_usd_catalog=1, catalog_calls=1,
                 both_cost_usd=3, both_catalog_usd=1)
        rows.append(r)
    items = cb.summarize_usage_rows(rows)
    for item in (items[0], cb.summarize_by_surface(items)[0]):
        assert item["total_cost_usd"] == 15
        assert item["catalog_cost_usd"] == 5
        assert item["cost_per_success_usd"] == 3
        assert item["catalog_cost_per_success_usd"] == 1
        assert item["cost_per_success_status"] == "ok"
        assert item["cost_coverage_pct"] == 100.0
    assert items[0]["reported_to_catalog_ratio"] == 3


def test_empty_fetch_returns_zero_coverage():
    import asyncio

    class Connection:
        async def fetch(self, sql, days):
            return []

    payload = asyncio.run(cb.fetch_cost_per_success(Connection()))
    assert payload["measured_calls"] == payload["unmeasured_calls"] == 0
    assert payload["cost_coverage_pct"] == 0.0
    assert payload["items"] == payload["by_surface"] == []
