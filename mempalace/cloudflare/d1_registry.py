"""Cloudflare D1 drawer registry adapter.

Provides structured metadata indexing, enumeration, taxonomy, exact-duplicate
checking, and count queries for MemPalace drawers stored in Cloudflare D1.
Complements Vectorize (ANN) and R2 (verbatim bodies).
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_FTS_TOKEN_RE = re.compile(r"\b\w+\b")
# Cloudflare D1 caps bound parameters at 100 per SQL statement.
D1_MAX_BOUND_PARAMS = 100

try:
    from .jsutil import as_js, bind_params
except (ImportError, ValueError):
    from jsutil import as_js, bind_params  # type: ignore


def _to_py_dict(obj: Any) -> Any:
    """Convert a JsProxy, D1 result, or dict into plain Python values.

    D1's ``all()`` result is a JS object. ``Object.entries`` on its ``results``
    array yields a dict with numeric keys, which the caller would drop. Arrays
    are turned into lists before that happens.
    """
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "to_py"):
        try:
            converted = obj.to_py()
        except Exception:
            converted = None
        if converted is not None and converted is not obj:
            return _to_py_dict(converted)
    if isinstance(obj, dict):
        return {key: _to_py_dict(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_py_dict(value) for value in obj]
    length = getattr(obj, "length", None)
    if isinstance(length, int) and not isinstance(obj, (str, bytes)):
        return [_to_py_dict(obj[index]) for index in range(length)]
    try:
        import js

        entries = js.Object.entries(obj)
        if hasattr(entries, "to_py"):
            entries = entries.to_py()
        return {str(entry[0]): _to_py_dict(entry[1]) for entry in entries}
    except Exception:
        return obj


class D1DrawerRegistry:
    """Manages drawer metadata, taxonomy, and exact-duplicate indexing in D1."""

    def __init__(self, db_binding: Any):
        self.db = db_binding

    async def _query_raw(
        self, sql: str, params: Optional[List[Any]] = None
    ) -> List[Dict[str, Any]]:
        stmt = self.db.prepare(sql)
        if params:
            stmt = bind_params(stmt, params)

        res = getattr(stmt, "all", None)
        if res is not None:
            raw = res()
            if hasattr(raw, "__await__"):
                raw = await raw
        else:
            raise RuntimeError("D1 statement does not support 'all' method")

        raw = _to_py_dict(raw)

        rows = []
        if isinstance(raw, dict):
            rows = raw.get("results", [])
        elif hasattr(raw, "results"):
            rows = raw.results
        elif isinstance(raw, list):
            rows = raw

        rows = _to_py_dict(rows)
        if isinstance(rows, dict) and rows and all(str(key).isdigit() for key in rows):
            rows = [rows[key] for key in sorted(rows, key=lambda key: int(key))]
        if isinstance(rows, list):
            return [_to_py_dict(row) for row in rows]
        return []

    async def _first_raw(
        self, sql: str, params: Optional[List[Any]] = None
    ) -> Optional[Dict[str, Any]]:
        rows = await self._query_raw(sql, params)
        return rows[0] if rows else None

    async def _execute_raw(self, sql: str, params: Optional[List[Any]] = None) -> Any:
        stmt = self.db.prepare(sql)
        if params:
            stmt = bind_params(stmt, params)

        run_fn = getattr(stmt, "run", None)
        if run_fn is not None:
            res = run_fn()
            if hasattr(res, "__await__"):
                return await res
            return res

        res = stmt.all()
        if hasattr(res, "__await__"):
            return await res
        return res

    async def upsert_drawer(
        self,
        drawer_id: str,
        wing: str,
        room: str,
        r2_key: str,
        content_hash: str,
        metadata: Optional[Dict[str, Any]] = None,
        source_file: Optional[str] = None,
    ) -> None:
        """Upsert a drawer record into the D1 registry."""
        meta_json = json.dumps(metadata or {})
        sql = """
            INSERT INTO drawers (id, wing, room, r2_key, content_hash, metadata_json, source_file)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                wing = excluded.wing,
                room = excluded.room,
                r2_key = excluded.r2_key,
                content_hash = excluded.content_hash,
                metadata_json = excluded.metadata_json,
                source_file = excluded.source_file
        """
        await self._execute_raw(
            sql,
            [drawer_id, wing, room, r2_key, content_hash, meta_json, source_file],
        )

    async def get_drawer(self, drawer_id: str) -> Optional[Dict[str, Any]]:
        """Fetch metadata for a single drawer."""
        sql = "SELECT * FROM drawers WHERE id = ?"
        row = await self._first_raw(sql, [drawer_id])
        if not row:
            return None
        return self._format_drawer_row(row)

    async def get_drawers(self, drawer_ids: List[str]) -> List[Dict[str, Any]]:
        """Fetch metadata for multiple drawers, chunked to D1's 100-param limit."""
        if not drawer_ids:
            return []
        results: List[Dict[str, Any]] = []
        for start in range(0, len(drawer_ids), D1_MAX_BOUND_PARAMS):
            chunk = drawer_ids[start : start + D1_MAX_BOUND_PARAMS]
            placeholders = ",".join(["?"] * len(chunk))
            sql = f"SELECT * FROM drawers WHERE id IN ({placeholders})"
            rows = await self._query_raw(sql, chunk)
            results.extend(self._format_drawer_row(r) for r in rows)
        return results

    async def delete_drawers(self, drawer_ids: List[str]) -> None:
        """Remove drawers from the registry and FTS5 index in D1-safe chunks."""
        if not drawer_ids:
            return
        for start in range(0, len(drawer_ids), D1_MAX_BOUND_PARAMS):
            chunk = drawer_ids[start : start + D1_MAX_BOUND_PARAMS]
            placeholders = ",".join(["?"] * len(chunk))
            sql = f"DELETE FROM drawers WHERE id IN ({placeholders})"
            await self._execute_raw(sql, chunk)
        await self.delete_drawers_fts(drawer_ids)

    async def upsert_drawer_fts(
        self,
        drawer_id: str,
        wing: str,
        room: str,
        content: str,
    ) -> None:
        """Upsert a single drawer into the FTS5 index."""
        await self.delete_drawers_fts([drawer_id])
        sql = "INSERT INTO drawers_fts (id, wing, room, content) VALUES (?, ?, ?, ?)"
        try:
            await self._execute_raw(sql, [drawer_id, wing, room, content])
        except Exception:
            logger.warning("Failed to insert drawer %s into drawers_fts", drawer_id, exc_info=True)

    async def delete_drawers_fts(self, drawer_ids: List[str]) -> None:
        """Remove drawers from the FTS5 index in D1-safe chunks."""
        if not drawer_ids:
            return
        for start in range(0, len(drawer_ids), D1_MAX_BOUND_PARAMS):
            chunk = drawer_ids[start : start + D1_MAX_BOUND_PARAMS]
            placeholders = ",".join(["?"] * len(chunk))
            sql = f"DELETE FROM drawers_fts WHERE id IN ({placeholders})"
            try:
                await self._execute_raw(sql, chunk)
            except Exception:
                logger.warning(
                    "Failed to delete %d drawers from drawers_fts", len(chunk), exc_info=True
                )

    async def delete_drawer_fts(self, drawer_id: str) -> None:
        """Remove a single drawer from the FTS5 index."""
        await self.delete_drawers_fts([drawer_id])

    async def _batch_execute(self, statements: List[tuple[str, List[Any]]]) -> Any:
        """Execute multiple SQL statements in batches of at most 100 statements."""
        if not statements:
            return []

        MAX_D1_BATCH = 100
        all_results = []
        batch_fn = getattr(self.db, "batch", None)

        for i in range(0, len(statements), MAX_D1_BATCH):
            chunk = statements[i : i + MAX_D1_BATCH]
            if batch_fn is not None:
                prepared_stmts = []
                for sql, params in chunk:
                    stmt = self.db.prepare(sql)
                    if params:
                        stmt = bind_params(stmt, params)
                    prepared_stmts.append(stmt)
                res = batch_fn(as_js(prepared_stmts))
                if hasattr(res, "__await__"):
                    res = await res
                all_results.append(res)
            else:
                for sql, params in chunk:
                    all_results.append(await self._execute_raw(sql, params))

        return all_results

    async def get_existing_ids(self, drawer_ids: List[str]) -> set[str]:
        """Return the subset of ``drawer_ids`` already present in ``drawers`` (PK lookup)."""
        if not drawer_ids:
            return set()
        found: set[str] = set()
        for start in range(0, len(drawer_ids), D1_MAX_BOUND_PARAMS):
            chunk = drawer_ids[start : start + D1_MAX_BOUND_PARAMS]
            placeholders = ",".join(["?"] * len(chunk))
            rows = await self._query_raw(
                f"SELECT id FROM drawers WHERE id IN ({placeholders})", chunk
            )
            for row in rows:
                if row.get("id") is not None:
                    found.add(str(row["id"]))
        return found

    async def upsert_drawers_batch(
        self,
        items: List[Dict[str, Any]],
        *,
        include_fts: bool = True,
    ) -> None:
        """Batch-upsert drawer registry rows and FTS5 entries without N full-table FTS scans.

        ``drawers_fts.id`` is UNINDEXED, so deleting per-drawer on every insert
        triggers N full-table scans (~250k rows each) and trips Cloudflare D1's
        10-second resource-overload limit. Checking ``drawers`` by primary key
        first skips the FTS delete completely for brand-new drawers and issues
        one combined delete only for IDs that actually existed.
        """
        if not items:
            return

        deduped: Dict[str, Dict[str, Any]] = {}
        for it in items:
            did = str(it["id"])
            if did in deduped:
                del deduped[did]
            deduped[did] = it
        items = list(deduped.values())

        existing_ids: set[str] = set()
        if include_fts:
            existing_ids = await self.get_existing_ids([str(it["id"]) for it in items])

        upsert_sql = """
            INSERT INTO drawers (id, wing, room, r2_key, content_hash, metadata_json, source_file)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                wing = excluded.wing,
                room = excluded.room,
                r2_key = excluded.r2_key,
                content_hash = excluded.content_hash,
                metadata_json = excluded.metadata_json,
                source_file = excluded.source_file
        """
        drawer_stmts: List[tuple[str, List[Any]]] = [
            (
                upsert_sql,
                [
                    it["id"],
                    it["wing"],
                    it["room"],
                    it["r2_key"],
                    it["content_hash"],
                    json.dumps(it.get("metadata") or {}),
                    it.get("source_file"),
                ],
            )
            for it in items
        ]
        await self._batch_execute(drawer_stmts)

        if include_fts:
            if existing_ids:
                await self.delete_drawers_fts(list(existing_ids))
            fts_stmts: List[tuple[str, List[Any]]] = [
                (
                    "INSERT INTO drawers_fts (id, wing, room, content) VALUES (?, ?, ?, ?)",
                    [it["id"], it["wing"], it["room"], it["content"]],
                )
                for it in items
            ]
            try:
                await self._batch_execute(fts_stmts)
            except Exception:
                logger.warning(
                    "Failed to batch-insert %d drawers into drawers_fts",
                    len(items),
                    exc_info=True,
                )

    async def batch_upsert_drawers_fts(
        self,
        drawers: List[Dict[str, str]],
    ) -> int:
        """Upsert a list of drawers into drawers_fts in a single batch."""
        if not drawers:
            return 0
        stmts: List[tuple[str, List[Any]]] = []
        for d in drawers:
            stmts.append(("DELETE FROM drawers_fts WHERE id = ?", [d["id"]]))
            stmts.append(
                (
                    "INSERT INTO drawers_fts (id, wing, room, content) VALUES (?, ?, ?, ?)",
                    [
                        d["id"],
                        d.get("wing", "general"),
                        d.get("room", "inbox"),
                        d.get("content", ""),
                    ],
                )
            )
        await self._batch_execute(stmts)
        return len(drawers)

    async def search_fts(
        self,
        query: str,
        wing: Optional[str] = None,
        room: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Search drawers_fts using FTS5 trigram MATCH and return candidate dicts."""
        tokens = [t for t in _FTS_TOKEN_RE.findall(query) if len(t) >= 3]
        if not tokens:
            return []
        seen = set()
        unique_tokens = [t for t in tokens if not (t in seen or seen.add(t))][:30]
        if not unique_tokens:
            return []
        match_expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in unique_tokens)

        clauses = ["drawers_fts MATCH ?"]
        params: List[Any] = [match_expr]
        if wing:
            clauses.append("wing = ?")
            params.append(wing)
        if room:
            clauses.append("room = ?")
            params.append(room)

        sql = f"SELECT id, wing, room, content FROM drawers_fts WHERE {' AND '.join(clauses)} ORDER BY rank LIMIT ?"
        params.append(limit)

        try:
            rows = await self._query_raw(sql, params)
            return [
                {
                    "id": str(r["id"]),
                    "wing": r.get("wing"),
                    "room": r.get("room"),
                    "content": r.get("content", ""),
                }
                for r in rows
            ]
        except Exception:
            logger.debug("search_fts failed or drawers_fts not available", exc_info=True)
            return []

    async def find_ids_by_source(self, source_file: str) -> List[str]:
        """Find all drawer IDs originating from a given source_file without deleting them."""
        find_sql = "SELECT id FROM drawers WHERE source_file = ?"
        rows = await self._query_raw(find_sql, [source_file])
        return [r["id"] for r in rows]

    async def delete_by_source(self, source_file: str) -> List[str]:
        """Delete all drawers originating from a given source_file and return their IDs."""
        ids = await self.find_ids_by_source(source_file)
        if ids:
            await self.delete_drawers(ids)
        return ids

    async def check_duplicate(
        self,
        content_hash: str,
        wing: Optional[str] = None,
        room: Optional[str] = None,
    ) -> Optional[str]:
        """Check if identical content hash exists; returns existing drawer_id or None."""
        params: List[Any] = [content_hash]
        where_clauses: List[str] = ["content_hash = ?"]
        if wing:
            where_clauses.append("wing = ?")
            params.append(wing)
        if room:
            where_clauses.append("room = ?")
            params.append(room)

        where = " AND ".join(where_clauses)
        sql = f"SELECT id FROM drawers WHERE {where} LIMIT 1"
        row = await self._first_raw(sql, params)
        return row["id"] if row else None

    async def count(self, wing: Optional[str] = None, room: Optional[str] = None) -> int:
        """Count total drawers, optionally filtered by wing and/or room."""
        params: List[Any] = []
        where_clauses: List[str] = []
        if wing:
            where_clauses.append("wing = ?")
            params.append(wing)
        if room:
            where_clauses.append("room = ?")
            params.append(room)

        where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        sql = f"SELECT COUNT(*) as count FROM drawers {where}"
        row = await self._first_raw(sql, params)
        return row["count"] if row else 0

    async def list_drawers(
        self,
        wing: Optional[str] = None,
        room: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """List drawers ordered by creation time descending."""
        params: List[Any] = []
        where_clauses: List[str] = []
        if wing:
            where_clauses.append("wing = ?")
            params.append(wing)
        if room:
            where_clauses.append("room = ?")
            params.append(room)

        where = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        sql = f"SELECT * FROM drawers {where} ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = await self._query_raw(sql, params)
        return [self._format_drawer_row(r) for r in rows]

    async def list_diary_drawers(
        self,
        wing: str,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """List diary drawers for a wing without letting non-diary rooms crowd them out."""
        sql = r"""
            SELECT * FROM drawers
            WHERE wing = ? AND (room = 'diary' OR room LIKE 'diary\_%' ESCAPE '\')
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """
        rows = await self._query_raw(sql, [wing, limit, offset])
        return [self._format_drawer_row(r) for r in rows]

    async def list_wings(self) -> List[Dict[str, Any]]:
        """List wings with drawer counts."""
        sql = "SELECT wing, COUNT(*) as drawer_count FROM drawers GROUP BY wing ORDER BY wing ASC"
        rows = await self._query_raw(sql)
        return [{"wing": r["wing"], "drawer_count": r["drawer_count"]} for r in rows]

    async def list_rooms(self, wing: Optional[str] = None) -> List[Dict[str, Any]]:
        """List rooms with drawer counts, optionally for a specific wing."""
        params: List[Any] = []
        where = ""
        if wing:
            where = "WHERE wing = ?"
            params.append(wing)

        sql = f"""
            SELECT wing, room, COUNT(*) as drawer_count
            FROM drawers
            {where}
            GROUP BY wing, room
            ORDER BY wing ASC, room ASC
        """
        rows = await self._query_raw(sql, params)
        return [
            {"wing": r["wing"], "room": r["room"], "drawer_count": r["drawer_count"]} for r in rows
        ]

    async def get_taxonomy(self) -> Dict[str, Dict[str, int]]:
        """Return full wing -> room -> drawer_count tree."""
        rows = await self.list_rooms()
        taxonomy: Dict[str, Dict[str, int]] = {}
        for r in rows:
            w = r["wing"]
            rm = r["room"]
            cnt = r["drawer_count"]
            if w not in taxonomy:
                taxonomy[w] = {}
            taxonomy[w][rm] = cnt
        return taxonomy

    async def get_all_metadata(self) -> List[Dict[str, Any]]:
        """Return all drawer metadata rows."""
        sql = "SELECT * FROM drawers ORDER BY created_at DESC"
        rows = await self._query_raw(sql)
        return [self._format_drawer_row(r) for r in rows]

    def _format_drawer_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        meta = {}
        if row.get("metadata_json"):
            try:
                meta = json.loads(row["metadata_json"])
            except Exception:
                meta = {}
        meta["wing"] = row["wing"]
        meta["room"] = row["room"]
        if row.get("source_file"):
            meta["source_file"] = row["source_file"]

        return {
            "id": row["id"],
            "wing": row["wing"],
            "room": row["room"],
            "r2_key": row.get("r2_key"),
            "content_hash": row.get("content_hash"),
            "created_at": row.get("created_at"),
            "source_file": row.get("source_file"),
            "metadata": meta,
        }
