"""Unit tests for Cloudflare adapters: Workers AI, R2 Storage, D1 KG, D1 Registry, Vectorize.

Uses in-memory fake Cloudflare bindings to test all CRUD, search, and graph operations.
"""

import asyncio
import math
import sqlite3
from typing import Any, Dict, List, Optional

from mempalace.backends.base import PalaceRef
from mempalace.backends.cloudflare_vectorize import (
    CloudflareVectorizeBackend,
    CloudflareVectorizeCollection,
)
from mempalace.cloudflare.d1_kg import D1KnowledgeGraph
from mempalace.cloudflare.d1_registry import D1DrawerRegistry
from mempalace.cloudflare.r2_storage import R2DrawerStorage
from mempalace.cloudflare.search import execute_hybrid_search
from mempalace.cloudflare.vectorize_collection import (
    CloudflareVectorizeCollection as VectorizeCollection,
    vectorize_id,
)
from mempalace.cloudflare.workers_ai import EMBEDDING_DIMENSION, WorkersAIEmbedder


# ── In-Memory Fake Cloudflare Bindings ─────────────────────────────────────


class FakeWorkersAI:
    """Fake Workers AI binding producing deterministic 384-dim embeddings."""

    async def run(self, model: str, payload: dict) -> dict:
        texts = payload.get("text", [])
        data = []
        for text in texts:
            # Generate deterministic unit vector of size 384
            vec = [0.0] * EMBEDDING_DIMENSION
            words = text.lower().split()
            for w in words:
                idx = hash(w) % EMBEDDING_DIMENSION
                vec[idx] += 1.0
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0:
                vec = [v / norm for v in vec]
            else:
                vec[0] = 1.0
            data.append(vec)
        return {"data": data}


class FakeR2Object:
    def __init__(self, content: str):
        self._content = content

    async def text(self) -> str:
        return self._content


class FakeR2Bucket:
    """Fake R2 bucket storing objects in a Python dictionary."""

    def __init__(self):
        self.store: Dict[str, str] = {}

    async def put(self, key: str, value: str):
        self.store[key] = value

    async def get(self, key: str) -> Optional[FakeR2Object]:
        if key not in self.store:
            return None
        return FakeR2Object(self.store[key])

    async def delete(self, keys: Any):
        if isinstance(keys, list):
            for k in keys:
                self.store.pop(k, None)
        else:
            self.store.pop(keys, None)


class FakeD1Statement:
    def __init__(self, conn: sqlite3.Connection, sql: str, params: Optional[list] = None):
        self.conn = conn
        self.sql = sql
        self.params = params or []

    def bind(self, *params):
        return FakeD1Statement(self.conn, self.sql, list(params))

    async def all(self) -> dict:
        cur = self.conn.cursor()
        cur.execute(self.sql, self.params)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchall()
        return {"results": [dict(zip(cols, r)) for r in rows]}

    async def run(self) -> dict:
        cur = self.conn.cursor()
        cur.execute(self.sql, self.params)
        self.conn.commit()
        return {"success": True}


class FakeD1Database:
    """Fake D1 database backed by SQLite."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self._init_schemas()
        self.batch_calls: List[List[FakeD1Statement]] = []

    def _init_schemas(self):
        with open("migrations/0001_kg.sql") as f:
            self.conn.executescript(f.read())
        with open("migrations/0002_registry.sql") as f:
            self.conn.executescript(f.read())
        with open("migrations/0003_fts.sql") as f:
            self.conn.executescript(f.read())
        self.conn.commit()

    def prepare(self, sql: str) -> FakeD1Statement:
        return FakeD1Statement(self.conn, sql)

    async def batch(self, statements: List[FakeD1Statement]) -> List[dict]:
        self.batch_calls.append(statements)
        results = []
        for stmt in statements:
            cur = self.conn.cursor()
            cur.execute(stmt.sql, stmt.params)
            self.conn.commit()
            results.append({"success": True})
        return results


class FakeVectorizeIndex:
    """Fake Vectorize vector index supporting cosine similarity search & filters."""

    def __init__(self):
        self.vectors: Dict[str, dict] = {}

    async def upsert(self, vectors: List[dict]):
        for v in vectors:
            self.vectors[v["id"]] = v

    async def deleteByIds(self, ids: List[str]):
        for did in ids:
            self.vectors.pop(did, None)

    async def query(
        self, vector: List[float], topK: int = 10, filter: Optional[dict] = None, **kwargs
    ) -> dict:
        matches = []
        for vid, item in self.vectors.items():
            meta = item.get("metadata", {})
            # Check filter
            if filter:
                matched = True
                for k, condition in filter.items():
                    val = meta.get(k)
                    if isinstance(condition, dict) and "$eq" in condition:
                        if val != condition["$eq"]:
                            matched = False
                            break
                    elif val != condition:
                        matched = False
                        break
                if not matched:
                    continue

            # Compute cosine similarity
            ivec = item["values"]
            dot = sum(a * b for a, b in zip(vector, ivec))
            matches.append({"id": vid, "score": dot, "metadata": meta})

        matches.sort(key=lambda m: m["score"], reverse=True)
        return {"matches": matches[:topK]}


# ── Tests ──────────────────────────────────────────────────────────────────


def test_long_drawer_id_round_trips_through_vectorize_hash():
    async def _test():
        long_id = "diary_clinic-report-ingestion_20260814_163701084038_2cea76042ec1_chunk_000000"
        assert len(long_id) > 64
        assert len(vectorize_id(long_id)) == 64

        col = VectorizeCollection(
            vector_index=FakeVectorizeIndex(),
            ai_embedder=WorkersAIEmbedder(FakeWorkersAI()),
            r2_storage=R2DrawerStorage(FakeR2Bucket()),
            d1_registry=D1DrawerRegistry(FakeD1Database()),
        )
        await col.a_upsert(
            documents=["verbatim chunk"],
            ids=[long_id],
            metadatas=[{"wing": "clinic", "room": "diary"}],
        )
        assert long_id not in col.vector_index.vectors
        assert vectorize_id(long_id) in col.vector_index.vectors

        found = await col.a_query(query_texts=["verbatim chunk"], n_results=1)
        assert found.ids[0] == [long_id]
        assert found.documents[0] == ["verbatim chunk"]

        await col.a_delete(ids=[long_id])
        assert col.vector_index.vectors == {}
        assert (await col.a_get(ids=[long_id])).ids == []

    asyncio.run(_test())


def test_match_drawer_id_reads_proxied_vectorize_metadata():
    from types import SimpleNamespace

    from mempalace.cloudflare.vectorize_collection import _match_drawer_id

    class ProxiedMeta:
        """Stands in for a JsProxy: attribute access, no dict interface."""

        drawer_id = "drawer_original_long_id"
        wing = "w"

    hashed = SimpleNamespace(id="a" * 64, metadata=ProxiedMeta())
    assert _match_drawer_id(hashed) == "drawer_original_long_id"
    plain = SimpleNamespace(id="short-id", metadata=SimpleNamespace(wing="w"))
    assert _match_drawer_id(plain) == "short-id"
    assert _match_drawer_id({"id": "x", "metadata": {"drawer_id": "orig"}}) == "orig"


def test_registry_stores_drawer_without_source_file_as_null():
    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)
        await reg.upsert_drawer("d-nosrc", "w", "r", "drawers/d-nosrc.txt", "h", {}, None)
        row = db.conn.execute("SELECT source_file FROM drawers WHERE id = 'd-nosrc'").fetchone()
        assert row[0] is None

    asyncio.run(_test())


def test_workers_ai_embedder():
    async def _test():
        ai = FakeWorkersAI()
        embedder = WorkersAIEmbedder(ai)
        vectors = await embedder.embed(["hello world", "test memory"])
        assert len(vectors) == 2
        assert len(vectors[0]) == 384
        assert len(vectors[1]) == 384

        q_vec = await embedder.embed_query("query")
        assert len(q_vec) == 384

    asyncio.run(_test())


def test_r2_storage_verbatim():
    async def _test():
        bucket = FakeR2Bucket()
        r2 = R2DrawerStorage(bucket)

        content = "Verbatim Sacred User Memory: Exactly as spoken."
        key = await r2.put_drawer("drawer-1", content)
        assert key == "drawers/drawer-1.txt"

        fetched = await r2.get_drawer("drawer-1")
        assert fetched == content

        # Batch get
        await r2.put_drawer("drawer-2", "Second memory")
        batch = await r2.get_drawers(["drawer-1", "drawer-2"])
        assert batch["drawer-1"] == content
        assert batch["drawer-2"] == "Second memory"

        # Delete
        await r2.delete_drawer("drawer-1")
        assert await r2.get_drawer("drawer-1") is None

    asyncio.run(_test())


def test_d1_knowledge_graph():
    async def _test():
        db = FakeD1Database()
        kg = D1KnowledgeGraph(db)

        # 1. Add fact
        t_id = await kg.add_triple("Max", "child_of", "Alice", valid_from="2020-01-01")
        assert t_id is not None

        # 2. Query entity
        facts = await kg.query_entity("Max")
        assert len(facts) == 1
        assert facts[0]["subject_name"] == "Max"
        assert facts[0]["object_name"] == "Alice"

        # 3. Supersede fact
        await kg.supersede(
            "Max", "works_at", "CompanyA", "Max", "works_at", "CompanyB", boundary="2026-01-01"
        )
        # Verify db.batch was called with batched statements
        assert len(db.batch_calls) >= 1
        cur_facts = await kg.query_entity("Max", as_of="2026-06-01")
        preds = [f["object_name"] for f in cur_facts if f["predicate"] == "works_at"]
        assert "CompanyB" in preds
        assert "CompanyA" not in preds

        # 4. Stats
        stats = await kg.stats()
        assert stats["triple_count"] >= 2
        assert stats["entity_count"] >= 2

    asyncio.run(_test())


def test_d1_registry_and_taxonomy():
    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)

        await reg.upsert_drawer(
            "d1", "tech", "python", "drawers/d1.txt", "hash1", {"author": "rob"}
        )
        await reg.upsert_drawer("d2", "tech", "python", "drawers/d2.txt", "hash2")
        await reg.upsert_drawer("d3", "tech", "rust", "drawers/d3.txt", "hash3")
        await reg.upsert_drawer("d4", "personal", "travel", "drawers/d4.txt", "hash4")

        # Count
        assert await reg.count() == 4
        assert await reg.count(wing="tech") == 3
        assert await reg.count(wing="tech", room="python") == 2

        # Taxonomy
        tax = await reg.get_taxonomy()
        assert tax["tech"]["python"] == 2
        assert tax["tech"]["rust"] == 1
        assert tax["personal"]["travel"] == 1

        # Exact dup check
        assert await reg.check_duplicate("hash1") == "d1"
        assert await reg.check_duplicate("nonexistent") is None

        # Wing/room scoped duplicate check
        await reg.upsert_drawer("d5", "personal", "notes", "drawers/d5.txt", "hash1")
        assert await reg.check_duplicate("hash1", wing="tech") == "d1"
        assert await reg.check_duplicate("hash1", wing="personal") == "d5"
        assert await reg.check_duplicate("hash1", wing="nonexistent_wing") is None

    asyncio.run(_test())


def test_cloudflare_vectorize_collection_full_crud():
    async def _test():
        ai = FakeWorkersAI()
        r2 = FakeR2Bucket()
        db = FakeD1Database()
        vec = FakeVectorizeIndex()

        embedder = WorkersAIEmbedder(ai)
        r2_storage = R2DrawerStorage(r2)
        d1_reg = D1DrawerRegistry(db)

        # Missing upsert raises RuntimeError
        bad_col = CloudflareVectorizeCollection(
            vector_index=object(),
            ai_embedder=embedder,
            r2_storage=R2DrawerStorage(FakeR2Bucket()),
            d1_registry=D1DrawerRegistry(FakeD1Database()),
        )
        try:
            await bad_col.a_upsert(
                documents=["doc without vectorize"],
                ids=["bad-id"],
                metadatas=[{"wing": "test", "room": "err"}],
            )
            assert False, "Should have raised RuntimeError for missing upsert"
        except RuntimeError as e:
            assert "Vectorize binding missing 'upsert'" in str(e)

        col = CloudflareVectorizeCollection(
            vector_index=vec,
            ai_embedder=embedder,
            r2_storage=r2_storage,
            d1_registry=d1_reg,
        )

        docs = [
            "MemPalace stores every word verbatim without lossy summarization.",
            "Cloudflare Workers provides edge computing with low latency.",
        ]
        ids = ["doc-1", "doc-2"]
        metas = [
            {"wing": "projects", "room": "mempalace"},
            {"wing": "tech", "room": "cloudflare"},
        ]

        # Upsert
        await col.a_upsert(documents=docs, ids=ids, metadatas=metas)
        assert await col.a_count() == 2

        # Get
        get_res = await col.a_get(ids=["doc-1"])
        assert get_res.ids == ["doc-1"]
        assert get_res.documents[0] == docs[0]

        # Query
        q_res = await col.a_query(query_texts=["verbatim memory"], n_results=5)
        assert len(q_res.ids[0]) == 2
        assert q_res.ids[0][0] == "doc-1"
        assert q_res.documents[0][0] == docs[0]

        # Hybrid search
        ranked = await execute_hybrid_search(col, query="verbatim memory", n_results=2)
        assert len(ranked) == 2
        assert ranked[0]["id"] == "doc-1"
        assert ranked[0]["text"] == docs[0]

        # Delete
        await col.a_delete(ids=["doc-1"])
        assert await col.a_count() == 1
        assert (await col.a_get(ids=["doc-1"])).ids == []

    asyncio.run(_test())


def test_delete_removes_vectorize_before_d1_and_r2():
    async def _test():
        ai = FakeWorkersAI()
        r2 = FakeR2Bucket()
        db = FakeD1Database()
        vec = FakeVectorizeIndex()
        order: List[str] = []

        embedder = WorkersAIEmbedder(ai)
        r2_storage = R2DrawerStorage(r2)
        d1_reg = D1DrawerRegistry(db)
        col = CloudflareVectorizeCollection(
            vector_index=vec,
            ai_embedder=embedder,
            r2_storage=r2_storage,
            d1_registry=d1_reg,
        )

        await col.a_upsert(
            documents=["A drawer that will be deleted."],
            ids=["doc-del"],
            metadatas=[{"wing": "projects", "room": "cleanup"}],
        )

        original_delete_by_ids = vec.deleteByIds
        original_d1_delete = d1_reg.delete_drawers
        original_r2_delete = r2_storage.delete_drawers

        async def record_vectorize(ids):
            order.append("vectorize")
            await original_delete_by_ids(ids)

        async def record_d1(ids):
            order.append("d1")
            await original_d1_delete(ids)

        async def record_r2(ids):
            order.append("r2")
            await original_r2_delete(ids)

        vec.deleteByIds = record_vectorize
        d1_reg.delete_drawers = record_d1
        r2_storage.delete_drawers = record_r2

        await col.a_delete(ids=["doc-del"])
        assert order == ["vectorize", "d1", "r2"]

    asyncio.run(_test())


def test_query_drops_vectorize_hits_missing_from_d1():
    async def _test():
        ai = FakeWorkersAI()
        r2 = FakeR2Bucket()
        db = FakeD1Database()
        vec = FakeVectorizeIndex()
        col = CloudflareVectorizeCollection(
            vector_index=vec,
            ai_embedder=WorkersAIEmbedder(ai),
            r2_storage=R2DrawerStorage(r2),
            d1_registry=D1DrawerRegistry(db),
        )

        await col.a_upsert(
            documents=["Ghost drawer still indexed by Vectorize."],
            ids=["doc-ghost"],
            metadatas=[{"wing": "projects", "room": "ghosts"}],
        )
        await col.d1.delete_drawers(["doc-ghost"])

        q_res = await col.a_query(query_texts=["ghost drawer"], n_results=5)
        assert "doc-ghost" not in q_res.ids[0]
        assert q_res.documents[0] == []
        assert q_res.metadatas[0] == []
        assert q_res.distances[0] == []

    asyncio.run(_test())


def test_backend_factory_registration():
    ai = FakeWorkersAI()
    r2 = FakeR2Bucket()
    db = FakeD1Database()
    vec = FakeVectorizeIndex()

    backend = CloudflareVectorizeBackend(
        options={"ai": ai, "bucket": r2, "db": db, "vector_index": vec}
    )
    palace = PalaceRef(id="test-palace")
    col = backend.get_collection(palace=palace, collection_name="drawers")
    assert isinstance(col, CloudflareVectorizeCollection)
    assert backend.health().ok is True


def test_d1_registry_fts_crud_and_search():
    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)

        # 1. Upsert drawer into FTS
        await reg.upsert_drawer_fts(
            drawer_id="did-code-1",
            wing="coding",
            room="tui",
            content="func renderFooter(status ui.StatusBar, th t) {\n  draw()\n}",
        )

        # 2. Search exact code fragment
        hits = await reg.search_fts("renderFooter(status")
        assert len(hits) == 1
        assert hits[0]["id"] == "did-code-1"
        assert hits[0]["wing"] == "coding"
        assert "renderFooter" in hits[0]["content"]

        # 3. Search with wing filter
        w_hits = await reg.search_fts("renderFooter", wing="coding")
        assert len(w_hits) == 1
        w_miss = await reg.search_fts("renderFooter", wing="other_wing")
        assert len(w_miss) == 0

        # 4. Search with words < 3 chars returns empty
        short_hits = await reg.search_fts("ui th")
        assert len(short_hits) == 0

        # 5. Delete drawer from FTS
        await reg.delete_drawer_fts("did-code-1")
        del_hits = await reg.search_fts("renderFooter")
        assert len(del_hits) == 0

    asyncio.run(_test())


def test_candidate_union_surfaces_lexical_only_hits():
    async def _test():
        ai = FakeWorkersAI()
        r2 = FakeR2Bucket()
        db = FakeD1Database()
        vec = FakeVectorizeIndex()
        col = CloudflareVectorizeCollection(
            vector_index=vec,
            ai_embedder=WorkersAIEmbedder(ai),
            r2_storage=R2DrawerStorage(r2),
            d1_registry=D1DrawerRegistry(db),
        )

        # Add regular semantic document through collection upsert (goes to Vectorize + R2 + D1 + FTS)
        await col.a_upsert(
            documents=["General software engineering and application architecture."],
            ids=["doc-sem-1"],
            metadatas=[{"wing": "arch", "room": "general"}],
        )

        # Simulate a document that Vectorize missed (only in D1 registry + FTS)
        await col.d1.upsert_drawer(
            drawer_id="doc-lex-1",
            wing="spark1_code",
            room="tui",
            r2_key="drawers/doc-lex-1.txt",
            content_hash="hash-lex",
            metadata={"wing": "spark1_code", "room": "tui", "authored_at": "2026-09-24T00:00:00"},
        )
        await col.d1.upsert_drawer_fts(
            drawer_id="doc-lex-1",
            wing="spark1_code",
            room="tui",
            content="func renderFooter(status ui.StatusBar, th t) {\n  draw()\n}",
        )

        # Search for the exact code fragment
        results = await execute_hybrid_search(
            collection=col,
            query="renderFooter(status ui.StatusBar",
            n_results=5,
        )

        # The lexical-only hit should be surfaced via FTS candidate union and ranked #1
        assert len(results) >= 1
        assert results[0]["id"] == "doc-lex-1"
        assert results[0]["matched_via"] == "fts"
        assert "renderFooter" in results[0]["text"]

    asyncio.run(_test())


def test_d1_registry_chunks_over_100_bound_params():
    async def _test():
        db = FakeD1Database()
        max_params_seen = 0
        orig_prepare = db.prepare

        class CheckingStmt:
            def __init__(self, inner):
                self._inner = inner

            def bind(self, *params):
                nonlocal max_params_seen
                assert len(params) <= 100, f"D1 statement exceeded 100 params: {len(params)}"
                max_params_seen = max(max_params_seen, len(params))
                return CheckingStmt(self._inner.bind(*params))

            async def all(self):
                return await self._inner.all()

            async def run(self):
                return await self._inner.run()

        db.prepare = lambda sql: CheckingStmt(orig_prepare(sql))
        reg = D1DrawerRegistry(db)

        ids = [f"drawer-chunk-{i:03d}" for i in range(155)]
        for did in ids:
            await reg.upsert_drawer(
                drawer_id=did,
                wing="w",
                room="r",
                r2_key=f"drawers/{did}.txt",
                content_hash=f"h-{did}",
                metadata={"wing": "w", "room": "r"},
            )
            await reg.upsert_drawer_fts(drawer_id=did, wing="w", room="r", content=f"text {did}")

        fetched = await reg.get_drawers(ids)
        assert len(fetched) == 155
        assert max_params_seen == 100

        await reg.delete_drawers(ids)
        assert await reg.count() == 0
        assert await reg.search_fts("drawer") == []

    asyncio.run(_test())


def test_r2_and_vectorize_chunk_over_1000_deletes_without_duplicate_fts_delete():
    async def _test():
        r2_batches: List[int] = []
        vec_batches: List[int] = []

        class RecordingR2(FakeR2Bucket):
            async def delete(self, keys: Any):
                r2_batches.append(len(keys) if isinstance(keys, list) else 1)
                await super().delete(keys)

        class RecordingVec(FakeVectorizeIndex):
            async def deleteByIds(self, ids: List[str]):
                vec_batches.append(len(ids))
                await super().deleteByIds(ids)

        db = FakeD1Database()
        reg = D1DrawerRegistry(db)
        fts_delete_calls = 0
        orig_del_fts = reg.delete_drawers_fts

        async def tracked_del_fts(drawer_ids: List[str]):
            nonlocal fts_delete_calls
            fts_delete_calls += 1
            await orig_del_fts(drawer_ids)

        reg.delete_drawers_fts = tracked_del_fts  # type: ignore[method-assign]

        col = VectorizeCollection(
            vector_index=RecordingVec(),
            ai_embedder=WorkersAIEmbedder(FakeWorkersAI()),
            r2_storage=R2DrawerStorage(RecordingR2()),
            d1_registry=reg,
        )

        ids = [f"d-{i:04d}" for i in range(1050)]
        await col.a_delete(ids=ids)
        assert r2_batches == [1000, 50]
        assert vec_batches == [1000, 50]
        assert fts_delete_calls == 1

    asyncio.run(_test())


def test_d1_kg_supersede_preserves_entity_metadata_and_normalizes_boundary():
    async def _test():
        db = FakeD1Database()
        kg = D1KnowledgeGraph(db)

        await kg.add_entity("Alice", entity_type="person", properties={"role": "staff"})
        await kg.add_entity("V1", entity_type="service", properties={"tier": 1})
        await kg.add_entity("V2", entity_type="service", properties={"tier": 2})
        await kg.add_triple("Alice", "owns", "V1", valid_from="2026-01-01")

        # Supersede with date-only boundary: must normalize to T00:00:00Z so
        # as_of on the boundary date returns only the successor, and must not
        # clobber Alice's or V2's existing type/properties.
        await kg.supersede("Alice", "owns", "V1", "Alice", "owns", "V2", boundary="2026-06-01")

        alice = await kg._first_raw("SELECT type, properties FROM entities WHERE id = ?", ["alice"])
        v2 = await kg._first_raw("SELECT type, properties FROM entities WHERE id = ?", ["v2"])
        assert alice == {"type": "person", "properties": '{"role": "staff"}'}
        assert v2 == {"type": "service", "properties": '{"tier": 2}'}

        at_boundary = await kg.query_entity("Alice", direction="outgoing", as_of="2026-06-01")
        assert len(at_boundary) == 1
        assert at_boundary[0]["object_name"] == "V2"
        assert at_boundary[0]["valid_from"] == "2026-06-01T00:00:00Z"

        before_boundary = await kg.query_entity("Alice", direction="outgoing", as_of="2026-05-31")
        assert len(before_boundary) == 1
        assert before_boundary[0]["object_name"] == "V1"

        # Supersede with default boundary (None) produces a UTC timestamp
        await kg.supersede("Alice", "owns", "V2", "Alice", "owns", "V3")
        all_rows = await kg.query_entity("Alice", direction="outgoing")
        v3_row = next(r for r in all_rows if r["object_name"] == "V3")
        assert v3_row["valid_from"].endswith("Z")
        assert "T" in v3_row["valid_from"]

    asyncio.run(_test())


def test_upsert_drawers_batch_skips_fts_delete_for_new_drawers():
    """New drawer batches must not run N full-table DELETE FROM drawers_fts scans."""

    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)
        fts_deleted_batches: List[List[str]] = []
        orig_del = reg.delete_drawers_fts

        async def track_del(drawer_ids: List[str]):
            fts_deleted_batches.append(list(drawer_ids))
            await orig_del(drawer_ids)

        reg.delete_drawers_fts = track_del  # type: ignore[method-assign]

        new_items = [
            {
                "id": f"new-{i}",
                "wing": "proj",
                "room": "antigravity-sessions",
                "r2_key": f"drawers/new-{i}.txt",
                "content_hash": f"h-{i}",
                "metadata": {"wing": "proj", "room": "antigravity-sessions"},
                "source_file": "/a/transcript.jsonl",
                "content": f"verbatim message number {i} for fts search",
            }
            for i in range(10)
        ]
        await reg.upsert_drawers_batch(new_items)
        # Zero FTS deletes for brand-new drawers!
        assert fts_deleted_batches == []
        assert await reg.count() == 10
        assert len(await reg.search_fts("verbatim message")) == 10

        # Updating 2 existing + 1 brand-new deletes ONLY the 2 pre-existing IDs in one batch
        mixed = [
            dict(new_items[0], content="updated verbatim message zero"),
            dict(new_items[1], content="updated verbatim message one"),
            {
                "id": "new-10",
                "wing": "proj",
                "room": "antigravity-sessions",
                "r2_key": "drawers/new-10.txt",
                "content_hash": "h-10",
                "metadata": {"wing": "proj", "room": "antigravity-sessions"},
                "source_file": "/a/transcript.jsonl",
                "content": "brand new message ten",
            },
        ]
        await reg.upsert_drawers_batch(mixed)
        assert len(fts_deleted_batches) == 1
        assert set(fts_deleted_batches[0]) == {"new-0", "new-1"}
        assert await reg.count() == 11

    asyncio.run(_test())


def test_upsert_drawers_batch_deduplicates_duplicate_ids_last_write_wins():
    """Duplicate drawer IDs in one batch must not insert duplicate drawers_fts rows."""

    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)
        items = [
            {
                "id": "dup-1",
                "wing": "proj",
                "room": "antigravity-sessions",
                "r2_key": "drawers/dup-1.txt",
                "content_hash": "h-old",
                "metadata": {"wing": "proj", "room": "antigravity-sessions"},
                "source_file": "/a/t.jsonl",
                "content": "first draft content",
            },
            {
                "id": "dup-1",
                "wing": "proj",
                "room": "antigravity-sessions",
                "r2_key": "drawers/dup-1.txt",
                "content_hash": "h-new",
                "metadata": {"wing": "proj", "room": "antigravity-sessions"},
                "source_file": "/a/t.jsonl",
                "content": "final winning content",
            },
        ]
        await reg.upsert_drawers_batch(items)
        assert await reg.count() == 1
        stored = await reg.get_drawer("dup-1")
        assert stored is not None
        assert stored["content_hash"] == "h-new"
        fts_row = await reg._first_raw(
            "SELECT COUNT(*) as c FROM drawers_fts WHERE id = ?", ["dup-1"]
        )
        assert fts_row is not None and fts_row["c"] == 1
        hits = await reg.search_fts("final winning content")
        assert len(hits) == 1
        assert hits[0]["id"] == "dup-1"

    asyncio.run(_test())


def test_list_diary_drawers_matches_exact_and_dated_diary_rooms_only():
    """list_diary_drawers must ignore non-diary rooms and prefix collisions like diaryfoo."""

    async def _test():
        db = FakeD1Database()
        reg = D1DrawerRegistry(db)
        await reg.upsert_drawers_batch(
            [
                {
                    "id": "d-exact",
                    "wing": "proj",
                    "room": "diary",
                    "r2_key": "drawers/d-exact.txt",
                    "content_hash": "h1",
                    "metadata": {"wing": "proj", "room": "diary"},
                    "source_file": None,
                    "content": "exact diary room",
                },
                {
                    "id": "d-dated",
                    "wing": "proj",
                    "room": "diary_2026-12-21",
                    "r2_key": "drawers/d-dated.txt",
                    "content_hash": "h2",
                    "metadata": {"wing": "proj", "room": "diary_2026-12-21"},
                    "source_file": None,
                    "content": "dated diary room",
                },
                {
                    "id": "not-diary-prefix",
                    "wing": "proj",
                    "room": "diaryfoo",
                    "r2_key": "drawers/not-diary-prefix.txt",
                    "content_hash": "h3",
                    "metadata": {"wing": "proj", "room": "diaryfoo"},
                    "source_file": None,
                    "content": "should not match",
                },
                {
                    "id": "session-chunk",
                    "wing": "proj",
                    "room": "antigravity-sessions",
                    "r2_key": "drawers/session-chunk.txt",
                    "content_hash": "h4",
                    "metadata": {"wing": "proj", "room": "antigravity-sessions"},
                    "source_file": "/a/t.jsonl",
                    "content": "session transcript",
                },
            ]
        )
        diary = await reg.list_diary_drawers(wing="proj", limit=10)
        assert {d["id"] for d in diary} == {"d-exact", "d-dated"}

    asyncio.run(_test())

