"""Opt-in pgvector regression; uses only temporary tables in the supplied test DB."""
import os
import random
import sys
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

URL = os.environ.get('AUTO_RAG_TEST_DATABASE_URL')
pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not URL, reason='AUTO_RAG_TEST_DATABASE_URL is not set')]


async def test_postgres_message_search(monkeypatch):
    asyncpg = pytest.importorskip('asyncpg')
    from app.services import auto_rag as rag

    conn = await asyncpg.connect(URL)
    try:
        version = await conn.fetchval("SELECT extversion FROM pg_extension WHERE extname='vector'")
        assert version and tuple(map(int, version.split('.')[:2])) >= (0, 8)
        assert int(await conn.fetchval('SHOW server_version_num')) >= 150000
        # SET LOCAL must work as the first operation on a fresh connection.
        async with conn.transaction():
            await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")
        await conn.execute('''
            CREATE TEMP TABLE chat_workspaces (id uuid PRIMARY KEY, project_key text);
            CREATE TEMP TABLE chat_sessions (id uuid PRIMARY KEY, workspace_id uuid, title text);
            CREATE TEMP TABLE chat_messages (id integer PRIMARY KEY, session_id uuid, role text,
                content text, created_at timestamptz, embedding vector(768), embedding_ver integer);
        ''')
        workspaces = [uuid.uuid4() for _ in range(3)]
        sessions = [uuid.uuid4() for _ in range(3)]
        await conn.executemany('INSERT INTO chat_workspaces VALUES ($1, $2)', list(zip(workspaces, ['BIG', 'SMALL', 'OTHER'])))
        await conn.executemany('INSERT INTO chat_sessions VALUES ($1, $2, $3)', [(sessions[i], workspaces[i], str(i)) for i in range(3)])
        # BIG occupies the nearest neighbourhood; SMALL is deliberately filtered out by
        # the default finite HNSW scan, although it has many eligible vectors.
        rng = random.Random(42)
        records = []
        for i in range(20330):
            group = 0 if i < 20000 else 1 if i < 20300 else 2
            values = [0.0] * 768
            values[0] = 1.0
            values[1] = (0.01 if group == 0 else 0.4) + rng.random() * 0.1
            for j in range(2, 10):
                values[j] = rng.uniform(-0.01, 0.01)
            records.append((i, sessions[group], 'user', 'synthetic', '[' + ','.join(map(str, values)) + ']', 1 if i >= 20320 else 2))
        await conn.executemany('INSERT INTO chat_messages VALUES ($1::integer,$2,$3,$4,now() - ($1::integer * interval \'1 second\'),$5::vector,$6)', records)
        # Version 1 rows in both searched scopes must never be returned.
        await conn.executemany('INSERT INTO chat_messages VALUES ($1,$2,$3,$4,now(),$5::vector,1)',
                               [(20330 + i, sessions[i], 'user', 'old vector', query_vector)
                                for i, query_vector in enumerate([records[0][4], records[20000][4]])])
        await conn.execute('CREATE INDEX ON chat_messages USING hnsw (embedding vector_cosine_ops)')
        await conn.execute('ANALYZE chat_messages')
        query = '[' + ','.join(['1'] + ['0'] * 767) + ']'
        old_sql = '''SELECT m.id FROM chat_messages m JOIN chat_sessions s ON s.id=m.session_id
                     JOIN chat_workspaces w ON w.id=s.workspace_id WHERE m.embedding IS NOT NULL
                     AND m.embedding_ver=2 AND w.project_key=$3
                     ORDER BY m.embedding <=> $1::vector LIMIT $2'''
        async with conn.transaction():
            await conn.execute('SET LOCAL enable_seqscan=off')
            await conn.execute('SET LOCAL enable_sort=off')
            old = await conn.fetch(old_sql, query, 10, 'SMALL')
        assert len(old) < 10

        class Pool:
            @asynccontextmanager
            async def acquire(self):
                yield conn
        monkeypatch.setitem(sys.modules, 'app.core.db_pool', SimpleNamespace(get_pool=lambda: Pool()))
        monkeypatch.setattr(rag, '_RAG_TOP_K', 5)
        rag._MESSAGE_SCOPE_CACHE.clear()
        settings = [await conn.fetchval('SHOW ' + key) for key in ('enable_sort', 'statement_timeout', 'hnsw.iterative_scan')]
        for project, sid, low, high in [('BIG', sessions[0], 0, 20000), ('SMALL', sessions[1], 20000, 20300), (None, sessions[1], 20000, 20300)]:
            found = await rag._search_chat_messages([1] + [0] * 767, str(sid), project)
            assert len(found) == 10
            assert all(low <= int(r['msg_id']) < high for r in found)
        assert settings == [await conn.fetchval('SHOW ' + key) for key in ('enable_sort', 'statement_timeout', 'hnsw.iterative_scan')]
        overlaps = []
        for _ in range(20):
            vector = [1.0] + [rng.uniform(-.01, .01) for _ in range(9)] + [0.0] * 758
            found = await rag._search_chat_messages(vector, str(sessions[0]), 'BIG')
            async with conn.transaction():
                await conn.execute('SET LOCAL enable_indexscan=off')
                exact = await conn.fetch(old_sql, str(vector), 10, 'BIG')
            overlaps.append(len({r['msg_id'] for r in found} & {str(r['id']) for r in exact}) / 10)
        print('mean top-10 overlap:', sum(overlaps) / len(overlaps))
        assert sum(overlaps) / len(overlaps) >= .8
    finally:
        await conn.close()
