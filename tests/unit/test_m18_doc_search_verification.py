import asyncio
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest


def test_mode_loader_and_rollback():
    # Each mode gets a fresh import with its own environment, without runner credentials.
    def run_mode(mode, qwen_behavior):
        root = Path(__file__).resolve().parents[2]
        # The runner mounts pytest separately from the runtime site-packages.
        pytest_packages = Path(pytest.__file__).resolve().parents[1]
        process = subprocess.run(
            [sys.executable, __file__, qwen_behavior],
            cwd=root,
            env={
                "DOC_SEARCH_MODE": mode,
                "PYTHONPATH": os.pathsep.join(map(str, (root, pytest_packages))),
                "PYTHONUTF8": "1",
            },
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(process.stdout.splitlines()[-1])

    candidate = run_mode(" QwEn3 ", "ok")
    assert candidate == {"mode": "qwen3", "paths": ["qwen"], "calls": ["qwen_embed", "qwen_db"]}

    rollback = run_mode(" Legacy ", "forbidden")
    assert rollback == {"mode": "legacy", "paths": ["legacy"], "calls": ["legacy_db"]}

    for behavior, qwen_calls in [
        ("empty", ["qwen_embed", "qwen_db"]),
        ("timeout", ["qwen_embed"]),
        ("embedding_error", ["qwen_embed"]),
        ("retrieval_error", ["qwen_embed", "qwen_db"]),
    ]:
        fallback = run_mode("qwen3", behavior)
        assert fallback["mode"] == "qwen3"
        assert fallback["paths"] == rollback["paths"]
        assert fallback["calls"] == qwen_calls + ["legacy_db"]
        print(f"{behavior}: {fallback}")
    print(f"candidate: {candidate}\nrollback: {rollback}")


async def run_fixture(qwen_behavior):
    from app.core import db_pool
    from app.services import doc_index

    scope = doc_index.DocSearchScope("00000000-0000-0000-0000-000000000000", "")
    calls = []
    row = {
        "doc_path": "legacy", "server": "", "project": "AADS", "title": "",
        "heading": "", "content": "", "similarity": 0.99, "doc_sha256": "",
        "label": "", "mtime": None, "indexed_at": None,
    }

    class FixtureConnection:
        async def fetch(self, sql, *args):
            assert args[1:3] == (5, "AADS")
            assert args[-3:] == (scope.tenant_id, scope.user_id, scope.elevated)
            if "FROM doc_chunk_embeddings_qwen3" in sql:
                calls.append("qwen_db")
                if qwen_behavior == "retrieval_error":
                    raise RuntimeError("fixture retrieval error")
                return [] if qwen_behavior == "empty" else [{**row, "doc_path": "qwen"}]
            assert "FROM doc_chunks" in sql
            calls.append("legacy_db")
            return [row]

    async def fixture_qwen_embedding(query):
        calls.append("qwen_embed")
        assert query == "같은 질문"
        if qwen_behavior == "forbidden":
            pytest.fail("legacy mode called the Qwen3 embedder")
        if qwen_behavior == "timeout":
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.01)
        if qwen_behavior == "embedding_error":
            raise RuntimeError("fixture embedding error")
        return [1.0] * doc_index.QWEN_DIMENSION

    vector = [1.0] * 768
    options = {"top_k": 5, "project": "AADS", "scope": scope}
    with (
        patch.object(db_pool, "_pool", FixtureConnection()),
        patch.object(doc_index, "embed_qwen_query", fixture_qwen_embedding),
    ):
        legacy_rows = await doc_index.search_docs_legacy(vector, **options)
        calls.clear()
        rows = await doc_index.search_docs(vector, query_text="같은 질문", **options)

    if qwen_behavior != "ok":
        assert rows == legacy_rows
    print(json.dumps({
        "mode": doc_index._QWEN_MODE,
        "paths": [result["doc_path"] for result in rows],
        "calls": calls,
    }))


def test_recall_counts_documents_in_first_five_chunks_and_requires_revision_match():
    from scripts.eval_doc_search_recall import score

    labels = {"D1": ("one", "sha1"), "D2": ("two", "sha2")}
    rows = [
        {"doc_path": "one", "doc_sha256": "sha1"},
        {"doc_path": "one", "doc_sha256": "sha1"},
        {"doc_path": "two", "doc_sha256": "other-revision"},
        {"doc_path": "other", "doc_sha256": "sha"},
        {"doc_path": "other", "doc_sha256": "sha"},
        {"doc_path": "two", "doc_sha256": "sha2"},
    ]
    assert score(rows, labels) == {"status": "ok", "matched": ["D1"], "hits": 1}
    assert score([], labels) == {"status": "empty", "matched": [], "hits": 0}


def test_macro_recall_and_errors_use_the_fixed_denominator():
    from scripts.eval_doc_search_recall import summarize

    report = {"queries": [
        {"relevant_documents": 1, "legacy": {"status": "ok", "hits": 1},
         "qwen3": {"status": "ok", "hits": 1}},
        {"relevant_documents": 2, "legacy": {"status": "empty", "hits": 0},
         "qwen3": {"status": "ok", "hits": 1}},
    ]}
    assert summarize(report) == 0.25
    assert report["legacy"]["macro_recall_at_5"] == 0.5
    assert report["legacy"]["empty"] == 1
    assert report["qwen3"]["macro_recall_at_5"] == 0.75

    report["queries"][1]["qwen3"] = {"status": "retrieval_error"}
    assert summarize(report) is None
    assert report["qwen3"] == {
        "scored": 1, "empty": 0, "errors": 1, "not_run": 0, "macro_recall_at_5": None,
    }


@pytest.mark.asyncio
async def test_measurement_excludes_swallowed_retrieval_failure():
    from asyncpg import UndefinedColumnError

    from app.services import doc_index
    from scripts.eval_doc_search_recall import retrieve

    class FixtureConnection:
        def transaction(self):
            return nullcontext()

        async def fetch(self, sql, *args):
            if "FROM doc_chunk_embeddings_qwen3" in sql:
                raise UndefinedColumnError("fixture retrieval error")
            return []

    scope = doc_index.DocSearchScope("00000000-0000-0000-0000-000000000000", "")
    fixture = {"queries": [{"id": "Q1", "relevant": {"D1": "evidence"}}]}
    report = {"queries": [{"id": "Q1", "relevant_documents": 1}]}
    vectors = {("Q1", "legacy"): [1.0] * 768, ("Q1", "qwen3"): [1.0] * 1024}
    await retrieve(
        doc_index, FixtureConnection(), fixture, {"D1": ("one", "sha1")}, vectors, report,
        {"top_k": 5, "project": "AADS", "scope": scope},
    )

    row = report["queries"][0]
    assert row["legacy"] == {"status": "empty", "matched": [], "hits": 0, "recall_at_5": 0}
    assert row["qwen3"] == {
        "status": "retrieval_error", "error_type": "UndefinedColumnError", "sqlstate": "42703",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("qwen_dimensions", [1024, 768])
async def test_evaluation_audits_corpus_in_retrieval_snapshot(monkeypatch, qwen_dimensions):
    import asyncpg

    from app.services import chat_embedding_service, doc_index
    from scripts.eval_doc_search_recall import EvaluationUnavailable, evaluate

    calls = []
    read_only_snapshot = {"isolation": "repeatable_read", "readonly": True}

    class FixtureConnection:
        def transaction(self, **options):
            assert options in (read_only_snapshot, {})
            calls.append("snapshot" if options else "savepoint")
            return nullcontext()

        async def fetchrow(self, sql, *args):
            assert doc_index._HEAD_JOIN in sql
            assert doc_index._visible_sql(4, 5, 6) in sql
            assert args[:3] == ("AADS", doc_index.QWEN_MODEL_ID, doc_index.QWEN_INSTRUCTION_VERSION)
            assert args[6:] == (["D1"], ["/root/aads/aads-server/docs/fixture.md"], ["sha1"])
            calls.append("audit")
            return {
                "transaction_read_only": "on", "transaction_isolation": "repeatable read",
                "visible_chunks": 1, "canonical_chunks": 0, "legacy_chunks": 1,
                "qwen3_chunks": 1, "common_chunks": 1, "indexed_gold_ids": ["D1"],
                "legacy_min_dimensions": 768, "legacy_max_dimensions": 768,
                "qwen3_min_dimensions": qwen_dimensions, "qwen3_max_dimensions": qwen_dimensions,
            }

        async def fetch(self, sql, *args):
            assert args[1:3] == (5, "AADS")
            calls.append("qwen3" if "FROM doc_chunk_embeddings_qwen3" in sql else "legacy")
            return []

    class FixturePool:
        async def fetchval(self, sql):
            assert sql == "SHOW transaction_read_only"
            return "on"

        def acquire(self):
            return nullcontext(FixtureConnection())

    def create_pool(dsn, *, min_size, max_size, timeout, server_settings):
        assert min_size == max_size == 1
        assert server_settings["default_transaction_read_only"] == "on"
        return nullcontext(FixturePool())

    def embedding(dimension):
        async def embed(query):
            assert query == "같은 질문"
            return [1.0] * dimension

        return embed

    async def get_route_candidates(_route):
        return []

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PGHOST", "fixture.invalid")
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(chat_embedding_service, "get_route_candidates", get_route_candidates)
    monkeypatch.setattr(doc_index, "_QWEN_TOP_N", 5)
    monkeypatch.setattr(doc_index, "embed_query", embedding(768))
    monkeypatch.setattr(doc_index, "embed_qwen_query", embedding(1024))
    fixture = {
        "project": "AADS", "documents": {"D1": ["docs/fixture.md", "sha1"]},
        "queries": [{"id": "Q1", "query": "같은 질문", "relevant": {"D1": "근거"}}],
    }
    report = {"queries": [{"id": "Q1", "relevant_documents": 1}]}

    if qwen_dimensions == 768:
        with pytest.raises(EvaluationUnavailable, match="unexpected_qwen3_corpus_dimensions"):
            await evaluate(fixture, report)
        assert report["phase"] == "corpus_check"
        assert calls == ["snapshot", "audit"]
    else:
        await evaluate(fixture, report)
        assert report["phase"] == "complete"
        assert calls == ["snapshot", "audit", "savepoint", "legacy", "savepoint", "qwen3"]
    assert report["corpus"]["indexed_gold_ids"] == ["D1"]


if __name__ == "__main__":
    asyncio.run(run_fixture(sys.argv[1]))
