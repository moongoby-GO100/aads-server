"""Measure M18 Recall@5 with the production retrieval functions in a read-only session.

Run from the repository root with `python -m scripts.eval_doc_search_recall`.
Use the existing DB connection environment and approved server Ollama configuration.
Only aggregate counts, fixture IDs and sanitized error types are printed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
from fractions import Fraction
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/m18_doc_search_ko_v1.json"
INDEX_ROOT = "/root/aads/aads-server"
TOP_K = 5
MODELS = ("legacy", "qwen3")
LEGACY_MODEL = "nomic-embed-text"


class EvaluationUnavailable(RuntimeError):
    """A known prerequisite failed, with a safe reason for the result."""


def load_fixture():
    raw = FIXTURE.read_bytes()
    fixture = json.loads(raw)
    documents = fixture["documents"]
    queries = fixture["queries"]
    if not queries or len({item["id"] for item in queries}) != len(queries):
        raise EvaluationUnavailable("invalid_query_ids")
    if len({tuple(identity) for identity in documents.values()}) != len(documents):
        raise EvaluationUnavailable("duplicate_document_identity")
    if any(not item["relevant"] or set(item["relevant"]) - documents.keys() for item in queries):
        raise EvaluationUnavailable("invalid_relevance_labels")
    return fixture, hashlib.sha256(raw).hexdigest()


def score(rows, labels):
    # Apply the retrieval cutoff before deduplicating chunks of the same document.
    retrieved = {(row["doc_path"], row["doc_sha256"]) for row in rows[:TOP_K]}
    matched = sorted(doc_id for doc_id, identity in labels.items() if identity in retrieved)
    return {"status": "ok" if rows else "empty", "matched": matched, "hits": len(matched)}


def summarize(report):
    scores = {}
    for model in MODELS:
        observations = [row[model] for row in report["queries"]]
        scored = [
            Fraction(result["hits"], row["relevant_documents"])
            for row, result in zip(report["queries"], observations)
            if "hits" in result
        ]
        macro = None
        if scored and len(scored) == len(observations):
            macro = sum(scored) / len(scored)
        scores[model] = macro
        report[model] = {
            "scored": len(scored),
            "empty": sum(result["status"] == "empty" for result in observations),
            "errors": sum(result["status"].endswith("_error") for result in observations),
            "not_run": sum(result["status"] == "not_run" for result in observations),
            "macro_recall_at_5": float(macro) if macro is not None else None,
        }
    legacy, qwen = (scores[model] for model in MODELS)
    difference = qwen - legacy if qwen is not None and legacy is not None else None
    report["qwen3_minus_legacy"] = float(difference) if difference is not None else None
    return difference


async def embed_queries(index, queries, results):
    vectors = {}
    routes = {
        "legacy": (index.embed_query, 768),
        "qwen3": (index.embed_qwen_query, index.QWEN_DIMENSION),
    }
    for query, result in zip(queries, results):
        for model, (embed, dimension) in routes.items():
            try:
                vector = await asyncio.wait_for(embed(query["query"]), timeout=30)
                if len(vector) != dimension or not all(map(math.isfinite, vector)) or not any(vector):
                    raise ValueError("invalid_query_vector")
                vectors[(query["id"], model)] = vector
            except Exception as exc:  # noqa: BLE001 - provider failures vary by route
                result[model] = {"status": "embedding_error", "error_type": type(exc).__name__}
    return vectors


async def audit_corpus(conn, index, scope, project, documents):
    return dict(await conn.fetchrow(
        f"""
        SELECT current_setting('transaction_read_only') AS transaction_read_only,
               current_setting('transaction_isolation') AS transaction_isolation,
               count(*) AS visible_chunks,
               count(*) FILTER (WHERE d.doc_path LIKE 'canonical://%') AS canonical_chunks,
               count(d.embedding) AS legacy_chunks,
               count(q.embedding) AS qwen3_chunks,
               count(q.embedding) FILTER (WHERE d.embedding IS NOT NULL) AS common_chunks,
               min(vector_dims(d.embedding)) AS legacy_min_dimensions,
               max(vector_dims(d.embedding)) AS legacy_max_dimensions,
               min(vector_dims(q.embedding)) AS qwen3_min_dimensions,
               max(vector_dims(q.embedding)) AS qwen3_max_dimensions,
               array_agg(DISTINCT gold.doc_id ORDER BY gold.doc_id) FILTER (
                   WHERE d.embedding IS NOT NULL AND q.embedding IS NOT NULL
                     AND gold.doc_id IS NOT NULL
               ) AS indexed_gold_ids
        FROM doc_chunks d
        {index._HEAD_JOIN}
        LEFT JOIN doc_chunk_embeddings_qwen3 q
          ON q.chunk_id = d.id AND q.state = 'ready'
         AND q.model_id = $2 AND q.instruction_version = $3
        LEFT JOIN unnest($7::text[], $8::text[], $9::text[]) AS gold(doc_id, path, sha)
          ON gold.path = d.doc_path AND gold.sha = d.doc_sha256
        WHERE d.project = $1 AND {index._visible_sql(4, 5, 6)}
        """,
        project, index.QWEN_MODEL_ID, index.QWEN_INSTRUCTION_VERSION,
        scope.tenant_id, scope.user_id, scope.elevated,
        list(documents), [path for path, _ in documents.values()],
        [sha for _, sha in documents.values()],
    ))


class ObservedSearchConnection:
    """Distinguish swallowed DB failures from real empty retrievals."""

    def __init__(self, connection):
        self.connection = connection
        self.error = None

    async def fetch(self, sql, *args):
        try:
            # A failed statement rolls back only its own savepoint.
            async with self.connection.transaction():
                return await self.connection.fetch(sql, *args)
        except Exception as exc:
            self.error = error_details(exc)
            raise


def error_details(exc):
    details = {"error_type": type(exc).__name__}
    if isinstance(exc, OSError) and exc.errno is not None:
        details["errno"] = exc.errno
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate:
        details["sqlstate"] = sqlstate
    return details


async def retrieve(index, conn, fixture, documents, vectors, report, options):
    from app.core import db_pool

    searches = {"legacy": index.search_docs_legacy, "qwen3": index.search_docs_qwen3}
    observed = ObservedSearchConnection(conn)
    with patch.object(db_pool, "_pool", observed):
        for query, result in zip(fixture["queries"], report["queries"]):
            labels = {doc_id: documents[doc_id] for doc_id in query["relevant"]}
            for model, search in searches.items():
                vector = vectors.get((query["id"], model))
                if vector is None:
                    continue
                observed.error = None
                try:
                    rows = await search(vector, **options)
                    if observed.error:
                        result[model] = {"status": "retrieval_error", **observed.error}
                    else:
                        result[model] = score(rows, labels)
                        result[model]["recall_at_5"] = result[model]["hits"] / len(labels)
                except Exception as exc:  # noqa: BLE001 - retain the rest of the paired observations
                    result[model] = {"status": "retrieval_error", **error_details(exc)}


async def evaluate(fixture, report):
    import asyncpg

    from app.core import db_pool, local_embedding_bridge
    from app.services import chat_embedding_service, doc_index

    report["embedding_contract"] = {
        "legacy": {"model": LEGACY_MODEL, "dimensions": 768},
        "qwen3": {
            "model": doc_index.QWEN_MODEL_ID, "dimensions": doc_index.QWEN_DIMENSION,
            "document_instruction": doc_index.QWEN_INSTRUCTION_VERSION,
        },
    }
    if not (os.getenv("DATABASE_URL") or os.getenv("PGHOST")):
        raise EvaluationUnavailable("db_connection_unconfigured")
    if doc_index._QWEN_TOP_N < TOP_K:
        raise EvaluationUnavailable("qwen_top_n_below_5")

    # The nil tenant and empty user grant no private-document access.
    scope = doc_index.DocSearchScope("00000000-0000-0000-0000-000000000000", "")
    documents = {
        key: (f"{INDEX_ROOT}/{path}", sha) for key, (path, sha) in fixture["documents"].items()
    }
    project = fixture["project"]
    options = {"top_k": TOP_K, "project": project, "scope": scope}
    server_settings = {"default_transaction_read_only": "on", "statement_timeout": "10000"}
    report["phase"] = "db_connect"
    async with asyncpg.create_pool(
        os.getenv("DATABASE_URL") or None, min_size=1, max_size=1, timeout=5,
        server_settings=server_settings,
    ) as pool:
        report["phase"] = "read_only_check"
        if await pool.fetchval("SHOW transaction_read_only") != "on":
            raise EvaluationUnavailable("db_session_not_read_only")

        report["phase"] = "embedding"
        with patch.object(db_pool, "_pool", pool):
            candidates = await chat_embedding_service.get_route_candidates("embedding")
        local_candidates = [
            candidate for candidate in candidates
            if candidate.provider in {"local", "ollama", "pc_ollama"}
            and candidate.runtime_model in {LEGACY_MODEL, f"{LEGACY_MODEL}:latest"}
        ]
        # Use the configured server bridge and strict legacy embedding entry point.
        # Exclude the PC Agent command submission and external provider branches.
        with (
            patch.object(chat_embedding_service, "get_route_candidates", return_value=local_candidates),
            patch.object(local_embedding_bridge, "_pc_agent_embed", new=AsyncMock(return_value=None)),
        ):
            vectors = await embed_queries(doc_index, fixture["queries"], report["queries"])

        report["phase"] = "corpus_check"
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            corpus = await audit_corpus(conn, doc_index, scope, project, documents)
            report["corpus"] = corpus
            if (corpus["transaction_read_only"], corpus["transaction_isolation"]) != ("on", "repeatable read"):
                raise EvaluationUnavailable("unexpected_audit_transaction")
            if corpus["canonical_chunks"]:
                raise EvaluationUnavailable("unexpected_canonical_visibility")
            missing = sorted(set(documents) - set(corpus["indexed_gold_ids"] or ()))
            if missing:
                report["missing_gold_ids"] = missing
                raise EvaluationUnavailable("gold_documents_not_indexed_for_both")
            if not corpus["legacy_chunks"] == corpus["qwen3_chunks"] == corpus["common_chunks"]:
                raise EvaluationUnavailable("retrieval_corpora_differ")
            dimensions = {"legacy": 768, "qwen3": doc_index.QWEN_DIMENSION}
            for model, dimension in dimensions.items():
                if (corpus[f"{model}_min_dimensions"], corpus[f"{model}_max_dimensions"]) != (dimension, dimension):
                    raise EvaluationUnavailable(f"unexpected_{model}_corpus_dimensions")
            report["phase"] = "retrieval"
            await retrieve(doc_index, conn, fixture, documents, vectors, report, options)
    report["phase"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-fixture", action="store_true", help="Check fixed labels against local source")
    args = parser.parse_args()
    fixture, digest = load_fixture()
    report = {
        "fixture": fixture["version"], "fixture_sha256": digest,
        "project": fixture["project"], "visibility": fixture["visibility"], "top_k": TOP_K,
        "planned_queries": len(fixture["queries"]),
        "relevance_judgments": sum(len(query["relevant"]) for query in fixture["queries"]),
    }
    if args.check_fixture:
        mismatched = [
            doc_id for doc_id, (path, sha) in fixture["documents"].items()
            if not (ROOT / path).is_file()
            or hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != sha
        ]
        report.update(fixture_checked=len(fixture["documents"]), missing_or_changed=mismatched)
        print(json.dumps(report))
        return 1 if mismatched else 0

    import structlog

    # Production logs may include exception strings, model URLs or internal metadata.
    structlog.configure(processors=[structlog.stdlib.filter_by_level],
                        logger_factory=structlog.stdlib.LoggerFactory())
    logging.disable(logging.CRITICAL)
    report["queries"] = [
        {"id": query["id"], "relevant_documents": len(query["relevant"]),
         **{model: {"status": "not_run"} for model in MODELS}}
        for query in fixture["queries"]
    ]
    report["phase"] = "setup"
    try:
        asyncio.run(evaluate(fixture, report))
    except EvaluationUnavailable as exc:
        report["unmet_reason"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - emit a result without connection or provider details
        details = error_details(exc)
        report["unmet_reason"] = details.pop("error_type")
        report.update(details)
    difference = summarize(report)
    if "unmet_reason" not in report:
        if difference is None:
            report["unmet_reason"] = "incomplete_measurement"
        elif difference < 0:
            report["unmet_reason"] = "qwen3_below_legacy"
    report["verdict"] = "unmet" if "unmet_reason" in report else "met"
    print(json.dumps(report))
    return 1 if report["verdict"] == "unmet" else 0


if __name__ == "__main__":
    raise SystemExit(main())
