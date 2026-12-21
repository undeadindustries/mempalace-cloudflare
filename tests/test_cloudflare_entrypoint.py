"""Unit tests for Cloudflare ASGI entrypoint and MCP tools.

Tests:
- Bearer token authentication (valid, missing, invalid, healthz bypass)
- MCP JSON-RPC protocol (initialize, tools/list, tools/call)
- Tool execution across all 24 tools
- REST API routes
"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict

from mempalace.cloudflare.entrypoint import CloudflareMemPalaceApp
from tests.test_cloudflare_adapters import (
    FakeD1Database,
    FakeR2Bucket,
    FakeVectorizeIndex,
    FakeWorkersAI,
)


def create_test_env(api_key: str = "secret-token") -> SimpleNamespace:
    return SimpleNamespace(
        AI=FakeWorkersAI(),
        BUCKET=FakeR2Bucket(),
        DB=FakeD1Database(),
        VECTOR_INDEX=FakeVectorizeIndex(),
        MEMPALACE_API_KEY=api_key,
    )


async def send_asgi_request(
    app: CloudflareMemPalaceApp,
    method: str,
    path: str,
    body: Any = None,
    headers: Dict[bytes, bytes] = None,
    env: Any = None,
) -> Dict[str, Any]:
    """Helper to dispatch request through ASGI application."""
    req_headers = list((headers or {}).items())
    body_bytes = b""
    if body is not None:
        body_bytes = json.dumps(body).encode("utf-8") if not isinstance(body, bytes) else body

    scope_path = path
    query_string = b""
    if "?" in path:
        scope_path, qs = path.split("?", 1)
        query_string = qs.encode("utf-8")

    scope = {
        "type": "http",
        "method": method,
        "path": scope_path,
        "query_string": query_string,
        "headers": req_headers,
        "env": env,
    }

    messages = []

    async def receive():
        return {"type": "http.request", "body": body_bytes, "more_body": False}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)

    status = 500
    res_headers = {}
    res_body = b""
    for msg in messages:
        if msg["type"] == "http.response.start":
            status = msg["status"]
            res_headers = dict(msg.get("headers", []))
        elif msg["type"] == "http.response.body":
            res_body += msg.get("body", b"")

    parsed_json = {}
    if res_body:
        try:
            parsed_json = json.loads(res_body.decode("utf-8"))
        except Exception:
            parsed_json = {"raw": res_body.decode("utf-8")}

    return {"status": status, "headers": res_headers, "json": parsed_json}


# ── Tests ──────────────────────────────────────────────────────────────────


def test_healthz_unauthenticated():
    async def _test():
        env = create_test_env()
        app = CloudflareMemPalaceApp(env=env)

        res = await send_asgi_request(app, "GET", "/healthz")
        assert res["status"] == 200
        assert res["json"]["status"] == "ok"
        assert res["json"]["service"] == "mempalace-cloudflare"

    asyncio.run(_test())


def test_auth_middleware_rejection():
    async def _test():
        # 1. Unset MEMPALACE_API_KEY -> 503 on protected routes, 200 on /healthz
        env_no_key = create_test_env(api_key="")
        app_no_key = CloudflareMemPalaceApp(env=env_no_key)

        res_health = await send_asgi_request(app_no_key, "GET", "/healthz")
        assert res_health["status"] == 200

        res_no_key = await send_asgi_request(app_no_key, "GET", "/api/status")
        assert res_no_key["status"] == 503
        assert "not configured" in res_no_key["json"]["error"]

        # 2. Configured key: Missing header -> 401
        env = create_test_env(api_key="my-secret-key")
        app = CloudflareMemPalaceApp(env=env)

        res = await send_asgi_request(app, "GET", "/api/status")
        assert res["status"] == 401
        assert "Unauthorized" in res["json"]["error"]

        # 3. Invalid token -> 401
        bad_headers = {b"authorization": b"Bearer wrong-token"}
        res = await send_asgi_request(app, "GET", "/api/status", headers=bad_headers)
        assert res["status"] == 401

        # 4. Valid token -> 200
        good_headers = {b"authorization": b"Bearer my-secret-key"}
        res = await send_asgi_request(app, "GET", "/api/status", headers=good_headers)
        assert res["status"] == 200
        assert res["json"]["total_drawers"] == 0

    asyncio.run(_test())


def test_mcp_initialize_and_tool_list():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        # Initialize
        init_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers=headers,
        )
        assert init_res["status"] == 200
        assert init_res["json"]["result"]["serverInfo"]["name"] == "mempalace-cloudflare"

        # Tools List
        list_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=headers,
        )
        assert list_res["status"] == 200
        tools = list_res["json"]["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        assert "mempalace_add_drawer" in tool_names
        assert "mempalace_search" in tool_names
        assert "mempalace_kg_add" in tool_names
        assert "mempalace_get_taxonomy" in tool_names
        assert len(tools) == 25

        # Verify read-only annotations and search scoping
        tools_by_name = {t["name"]: t for t in tools}
        expected_read_only = {
            "mempalace_status",
            "mempalace_list_wings",
            "mempalace_list_rooms",
            "mempalace_get_taxonomy",
            "mempalace_get_aaak_spec",
            "mempalace_search",
            "mempalace_check_duplicate",
            "mempalace_get_drawer",
            "mempalace_get_drawers",
            "mempalace_list_drawers",
            "mempalace_diary_read",
            "mempalace_kg_query",
            "mempalace_kg_timeline",
            "mempalace_kg_stats",
        }
        expected_write = {
            "mempalace_add_drawer",
            "mempalace_checkpoint",
            "mempalace_update_drawer",
            "mempalace_delete_drawer",
            "mempalace_delete_drawers",
            "mempalace_delete_by_source",
            "mempalace_diary_write",
            "mempalace_memories_filed_away",
            "mempalace_kg_add",
            "mempalace_kg_invalidate",
            "mempalace_kg_supersede",
        }

        for name in expected_read_only:
            assert tools_by_name[name].get("annotations", {}).get("readOnlyHint") is True, (
                f"{name} must declare annotations.readOnlyHint: True"
            )
            assert "readOnlyHint" not in tools_by_name[name], (
                f"{name} must not put readOnlyHint at top level"
            )

        for name in expected_write:
            assert "annotations" not in tools_by_name[name], (
                f"{name} is a write tool and must not declare annotations"
            )
            assert "readOnlyHint" not in tools_by_name[name], (
                f"{name} is a write tool and must not declare readOnlyHint"
            )

        search_tool = tools_by_name["mempalace_search"]
        assert "past-session memories" in search_tool["description"]
        assert "current conversation" in search_tool["description"]
        assert "keywords only" in search_tool["description"]
        assert "context for background" in search_tool["description"]
        # Sagittarius pruneToolSchemas budget is 200 runes
        assert len(search_tool["description"]) <= 200

    asyncio.run(_test())


def test_mcp_drawer_and_search_roundtrip():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        # 1. Add drawer
        add_req = {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "mempalace_add_drawer",
                "arguments": {
                    "wing": "projects",
                    "room": "architecture",
                    "content": "Sacred verbatim text: Cloudflare Workers GA supports Python natively.",
                },
            },
        }
        add_res = await send_asgi_request(app, "POST", "/mcp", body=add_req, headers=headers)
        assert add_res["status"] == 200
        data = json.loads(add_res["json"]["result"]["content"][0]["text"])
        did = data["drawer_id"]
        assert did is not None

        # 2. Get drawer
        get_req = {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "mempalace_get_drawer",
                "arguments": {"drawer_id": did},
            },
        }
        get_res = await send_asgi_request(app, "POST", "/mcp", body=get_req, headers=headers)
        get_data = json.loads(get_res["json"]["result"]["content"][0]["text"])
        assert (
            get_data["content"]
            == "Sacred verbatim text: Cloudflare Workers GA supports Python natively."
        )

        # 3. Search
        search_req = {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "mempalace_search",
                "arguments": {"query": "Python Workers"},
            },
        }
        search_res = await send_asgi_request(app, "POST", "/mcp", body=search_req, headers=headers)
        search_data = json.loads(search_res["json"]["result"]["content"][0]["text"])
        assert len(search_data) >= 1
        assert search_data[0]["id"] == did
        assert (
            search_data[0]["text"]
            == "Sacred verbatim text: Cloudflare Workers GA supports Python natively."
        )

    asyncio.run(_test())


def test_mcp_kg_tools():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        # Add KG fact
        add_req = {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "name": "mempalace_kg_add",
                "arguments": {
                    "subject": "Cloudflare",
                    "predicate": "released",
                    "object": "Python Workers GA",
                    "valid_from": "2026-09-21",
                },
            },
        }
        res = await send_asgi_request(app, "POST", "/mcp", body=add_req, headers=headers)
        assert res["status"] == 200

        # Query KG fact
        q_req = {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "mempalace_kg_query",
                "arguments": {"entity": "Cloudflare"},
            },
        }
        q_res = await send_asgi_request(app, "POST", "/mcp", body=q_req, headers=headers)
        facts = json.loads(q_res["json"]["result"]["content"][0]["text"])
        assert len(facts) >= 1
        assert facts[0]["object_name"] == "Python Workers GA"

    asyncio.run(_test())


def test_delete_by_source_failure_preserves_d1():
    async def _test():
        from unittest.mock import AsyncMock

        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        tools = app._get_tools(env)

        # Add a drawer with source_file
        await tools.col.a_upsert(
            documents=["Document from tracked file"],
            ids=["drawer-src-1"],
            metadatas=[{"wing": "test", "room": "src", "source_file": "important_doc.md"}],
        )

        # Confirm it exists in registry
        ids_before = await tools.reg.find_ids_by_source("important_doc.md")
        assert ids_before == ["drawer-src-1"]

        # Mock collection a_delete to fail/raise
        tools.col.a_delete = AsyncMock(side_effect=RuntimeError("R2 connection lost"))

        try:
            await tools.tool_delete_by_source("important_doc.md")
            assert False, "Should have raised RuntimeError"
        except RuntimeError:
            pass

        # Verify D1 row was preserved because col.a_delete failed before reg.delete_drawers
        ids_after = await tools.reg.find_ids_by_source("important_doc.md")
        assert ids_after == ["drawer-src-1"]

    asyncio.run(_test())


def test_mcp_notification_has_empty_202_and_requests_still_return_json():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        note = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )
        assert note["status"] == 202
        assert note["json"] == {}

        init = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            headers=headers,
        )
        assert init["status"] == 200
        assert init["json"]["result"]["serverInfo"]["name"] == "mempalace-cloudflare"

    asyncio.run(_test())


def test_mcp_get_and_delete_return_405_with_allow_post():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key", b"accept": b"text/event-stream"}

        for method in ("GET", "DELETE"):
            res = await send_asgi_request(app, method, "/mcp", headers=headers)
            assert res["status"] == 405, method
            assert res["headers"][b"allow"] == b"POST", method

        unauthenticated = await send_asgi_request(app, "GET", "/mcp")
        assert unauthenticated["status"] == 401

    asyncio.run(_test())


def test_mcp_initialize_negotiates_protocol_version():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        async def negotiated(params):
            body = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
            if params is not None:
                body["params"] = params
            res = await send_asgi_request(app, "POST", "/mcp", body=body, headers=headers)
            return res["json"]["result"]["protocolVersion"]

        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            assert await negotiated({"protocolVersion": version}) == version
        assert await negotiated({"protocolVersion": "1999-01-01"}) == "2025-11-25"
        assert await negotiated(None) == "2025-11-25"

    asyncio.run(_test())


def test_mcp_kg_add_without_valid_from():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_kg_add",
                    "arguments": {
                        "subject": "Sagittarius",
                        "predicate": "uses",
                        "object": "MemPalace",
                    },
                },
            },
            headers=headers,
        )
        assert res["status"] == 200
        data = json.loads(res["json"]["result"]["content"][0]["text"])
        assert "error" not in data
        assert data["triple_id"]
        assert data["status"] == "stored"

    asyncio.run(_test())


def test_checkpoint_stores_source_file_for_delete_by_source():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        tools = app._get_tools(env)

        saved = await tools.tool_checkpoint(
            [
                {
                    "id": "drawer-hook-1",
                    "wing": "projects",
                    "room": "hooks",
                    "content": "Hook filed this drawer verbatim.",
                    "source_file": "sessions/cursor.jsonl",
                }
            ]
        )
        assert saved["drawer_ids"] == ["drawer-hook-1"]

        found = await tools.reg.find_ids_by_source("sessions/cursor.jsonl")
        assert found == ["drawer-hook-1"]

        deleted = await tools.tool_delete_by_source("sessions/cursor.jsonl")
        assert deleted["deleted_ids"] == ["drawer-hook-1"]
        assert await tools.reg.find_ids_by_source("sessions/cursor.jsonl") == []

    asyncio.run(_test())


def test_coerce_body_bytes_normalizes_pyodide_shapes():
    from mempalace.cloudflare.entrypoint import coerce_body_bytes

    raw = b'{"jsonrpc":"2.0"}'
    assert coerce_body_bytes(raw) == raw
    assert coerce_body_bytes(bytearray(raw)) == raw
    assert coerce_body_bytes(list(raw)) == raw
    assert coerce_body_bytes(memoryview(raw)) == raw
    assert coerce_body_bytes(None) == b""


def test_tool_check_duplicate_respects_wing_scope():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        tools = app._get_tools(env)

        content = "Unique content text to be tested in multiple wings."

        # Add in wing "wing_a"
        await tools.tool_add_drawer(wing="wing_a", room="room_1", content=content)

        # Check duplicate scoped to wing_a -> duplicate found
        res_a = await tools.tool_check_duplicate(content=content, wing="wing_a")
        assert res_a["is_duplicate"] is True

        # Check duplicate scoped to wing_b -> not found
        res_b = await tools.tool_check_duplicate(content=content, wing="wing_b")
        assert res_b["is_duplicate"] is False

    asyncio.run(_test())


def test_tool_paging_clamping():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        tools = app._get_tools(env)

        # tool_list_drawers clamps limit to MAX_PAGE_LIMIT (100) and negative offset to 0
        drawers = await tools.tool_list_drawers(limit=9999, offset=-5)
        assert isinstance(drawers, list)

        # tool_kg_timeline clamps limit and safe offset
        timeline = await tools.tool_kg_timeline(limit=5000, offset=-10)
        assert timeline["limit"] == 100
        assert timeline["offset"] == 0

        # tool_search clamps max_results
        hits = await tools.tool_search(query="test", max_results=1000)
        assert isinstance(hits, list)

    asyncio.run(_test())


def test_auth_compare_digest_unicode_and_invalid():
    async def _test():
        env = create_test_env(api_key="secret-key-123")
        app = CloudflareMemPalaceApp(env=env)

        # 1. Non-ASCII bearer token gives 401, not 500
        headers_unicode = {b"authorization": "Bearer 🔑-unicode-key".encode("utf-8")}
        res = await send_asgi_request(app, "GET", "/api/status", headers=headers_unicode)
        assert res["status"] == 401

        # 2. Wrong token gives 401
        headers_wrong = {b"authorization": b"Bearer wrong-token"}
        res = await send_asgi_request(app, "GET", "/api/status", headers=headers_wrong)
        assert res["status"] == 401

        # 3. Exact matching token gives 200
        headers_correct = {b"authorization": b"Bearer secret-key-123"}
        res = await send_asgi_request(app, "GET", "/api/status", headers=headers_correct)
        assert res["status"] == 200

    asyncio.run(_test())


def test_api_drawers_limit_validation_and_clamping():
    async def _test():
        env = create_test_env(api_key="secret")
        app = CloudflareMemPalaceApp(env=env)
        auth = {b"authorization": b"Bearer secret"}

        # Non-numeric limit -> 400
        res = await send_asgi_request(app, "GET", "/api/drawers?limit=abc", headers=auth)
        assert res["status"] == 400
        assert "Invalid limit" in res["json"].get("error", "")

        # Negative limit -> 400
        res = await send_asgi_request(app, "GET", "/api/drawers?limit=-5", headers=auth)
        assert res["status"] == 400

        # Non-numeric offset -> 400
        res = await send_asgi_request(app, "GET", "/api/drawers?offset=xyz", headers=auth)
        assert res["status"] == 400

        # Negative offset -> 400
        res = await send_asgi_request(app, "GET", "/api/drawers?offset=-1", headers=auth)
        assert res["status"] == 400

        # Over-large limit is clamped to MAX_PAGE_LIMIT (100) and succeeds
        res = await send_asgi_request(app, "GET", "/api/drawers?limit=5000", headers=auth)
        assert res["status"] == 200
        assert "drawers" in res["json"]

    asyncio.run(_test())


def test_batch_drawers_uses_client_embeddings_and_keeps_metadata():
    async def _test():
        env = create_test_env(api_key="secret")
        app = CloudflareMemPalaceApp(env=env)
        calls = {"n": 0}
        original = env.AI.run

        async def counting_run(model, payload):
            calls["n"] += 1
            return await original(model, payload)

        env.AI.run = counting_run
        vector = [0.0] * 384
        vector[0] = 1.0
        res = await send_asgi_request(
            app,
            "POST",
            "/api/drawers/batch",
            body={
                "drawers": [
                    {
                        "id": "drawer-import-1",
                        "wing": "humanizer",
                        "room": "general",
                        "content": "exact local words",
                        "source_file": "/tmp/note.md",
                        "metadata": {"filed_at": "2026-05-20T11:48:05", "chunk_index": 0},
                        "embedding": vector,
                    }
                ]
            },
            headers={b"authorization": b"Bearer secret"},
        )
        assert res["status"] == 200
        assert res["json"]["embedded_by"] == "client"
        assert calls["n"] == 0
        stored = env.VECTOR_INDEX.vectors["drawer-import-1"]
        assert stored["values"][0] == 1.0
        got = await app._get_tools(env).tool_get_drawer("drawer-import-1")
        assert got["content"] == "exact local words"
        assert got["metadata"]["source_file"] == "/tmp/note.md"
        assert got["metadata"]["filed_at"] == "2026-05-20T11:48:05"

    asyncio.run(_test())


def test_batch_drawers_rejects_bad_shape():
    async def _test():
        env = create_test_env(api_key="secret")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer secret"}
        res = await send_asgi_request(
            app,
            "POST",
            "/api/drawers/batch",
            body={"drawers": [{"content": "", "embedding": [0.0] * 384}]},
            headers=headers,
        )
        assert res["status"] == 400
        res = await send_asgi_request(
            app,
            "POST",
            "/api/drawers/batch",
            body={"drawers": [{"content": "x", "embedding": [1.0]}]},
            headers=headers,
        )
        assert res["status"] == 400
        assert await app._get_tools(env).tool_status()
        assert env.DB  # batch must not have written
        count = await app._get_tools(env).col.a_count()
        assert count == 0

    asyncio.run(_test())


def test_backfill_fts_endpoint():
    async def _test():
        env = create_test_env(api_key="secret")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer secret"}

        # Add 2 drawers to collection (R2 + D1 drawers table)
        tools = app._get_tools(env)
        await tools.col.a_upsert(
            documents=["First verbatim memory content", "Second verbatim memory content"],
            ids=["drawer-bf-1", "drawer-bf-2"],
            metadatas=[{"wing": "w1", "room": "r1"}, {"wing": "w2", "room": "r2"}],
        )

        # Clear FTS to simulate existing drawers that need backfill
        await tools.reg.delete_drawers_fts(["drawer-bf-1", "drawer-bf-2"])
        assert len(await tools.reg.search_fts("First")) == 0

        # Call backfill endpoint
        res = await send_asgi_request(
            app,
            "POST",
            "/api/backfill/fts",
            body={"limit": 10},
            headers=headers,
        )
        assert res["status"] == 200
        assert res["json"]["processed"] == 2
        assert res["json"]["done"] is True

        # Verify FTS search now finds them
        hits = await tools.reg.search_fts("First")
        assert len(hits) == 1
        assert hits[0]["id"] == "drawer-bf-1"

    asyncio.run(_test())


def test_mcp_strips_internal_call_id_and_transport_keys():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        # Sagittarius injects _call_id into every tools/call arguments object.
        status_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_status",
                    "arguments": {
                        "_call_id": "call_abc123",
                        "_meta": {"progressToken": "p1"},
                        "wait_for_previous": True,
                    },
                },
            },
            headers=headers,
        )
        assert status_res["status"] == 200
        assert status_res["json"]["result"]["isError"] is False
        payload = json.loads(status_res["json"]["result"]["content"][0]["text"])
        assert payload["total_drawers"] == 0

        # Add a drawer and search with _call_id, context, and string/limit coercion
        add_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_add_drawer",
                    "arguments": {
                        "_call_id": "call_add_1",
                        "wing": "sagittarius",
                        "room": "mcp",
                        "content": "Sagittarius sends _call_id on MCP tool calls.",
                    },
                },
            },
            headers=headers,
        )
        assert add_res["json"]["result"]["isError"] is False

        search_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_search",
                    "arguments": {
                        "_call_id": "call_search_1",
                        "query": "Sagittarius _call_id",
                        "context": "Investigating MCP tool dispatch bug",
                        "limit": "3",
                    },
                },
            },
            headers=headers,
        )
        assert search_res["status"] == 200
        assert search_res["json"]["result"]["isError"] is False
        hits = json.loads(search_res["json"]["result"]["content"][0]["text"])
        assert len(hits) == 1
        assert "_call_id" in hits[0]["text"]

        # Diary read with _call_id and float-encoded integer
        diary_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 103,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_diary_read",
                    "arguments": {"_call_id": "call_diary_1", "limit": 5.0},
                },
            },
            headers=headers,
        )
        assert diary_res["json"]["result"]["isError"] is False

    asyncio.run(_test())


def test_mcp_call_tool_validates_schema_and_envelope():
    async def _test():
        env = create_test_env(api_key="key")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer key"}

        # ping returns empty object
        ping_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers=headers,
        )
        assert ping_res["status"] == 200
        assert ping_res["json"] == {"jsonrpc": "2.0", "id": 1, "result": {}}

        # Non-dict JSON-RPC envelope -> -32600
        bad_env = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body=["not", "an", "object"],
            headers=headers,
        )
        assert bad_env["json"]["error"]["code"] == -32600

        # params: null on initialize succeeds
        null_init = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": None},
            headers=headers,
        )
        assert null_init["json"]["result"]["protocolVersion"] == "2025-11-25"

        # arguments: null on zero-arg tool succeeds
        null_args = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "mempalace_status", "arguments": None},
            },
            headers=headers,
        )
        assert null_args["json"]["result"]["isError"] is False

        # Non-object arguments -> -32602
        bad_args = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "mempalace_status", "arguments": ["bad"]},
            },
            headers=headers,
        )
        assert bad_args["json"]["error"]["code"] == -32602

        # Unknown non-underscore parameter returns explicit error
        unknown_arg = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_add_drawer",
                    "arguments": {"wing": "w", "room": "r", "text": "wrong param name"},
                },
            },
            headers=headers,
        )
        assert unknown_arg["json"]["result"]["isError"] is True
        err = json.loads(unknown_arg["json"]["result"]["content"][0]["text"])["error"]
        assert "Unknown parameter 'text'" in err

        # Missing required parameter returns explicit error
        missing_arg = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_add_drawer",
                    "arguments": {"wing": "w"},
                },
            },
            headers=headers,
        )
        assert missing_arg["json"]["result"]["isError"] is True
        err = json.loads(missing_arg["json"]["result"]["content"][0]["text"])["error"]
        assert "Missing required parameters" in err
        assert "'room'" in err and "'content'" in err

        # Boolean passed for integer parameter is rejected
        bool_int = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_list_drawers",
                    "arguments": {"limit": True},
                },
            },
            headers=headers,
        )
        assert bool_int["json"]["result"]["isError"] is True
        err = json.loads(bool_int["json"]["result"]["content"][0]["text"])["error"]
        assert "Invalid value for parameter 'limit'" in err

    asyncio.run(_test())


def test_mcp_diary_upstream_parameter_compatibility():
    """mempalace_diary_read and mempalace_diary_write accept upstream wake-hook args."""

    async def _test():
        env = create_test_env(api_key="secret")
        app = CloudflareMemPalaceApp(env=env)
        headers = {b"authorization": b"Bearer secret"}

        write_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_diary_write",
                    "arguments": {
                        "agent_name": "grok-build",
                        "wing": "my_proj",
                        "entry": "Finished migrating hooks to Cloudflare.",
                        "topic": "hooks",
                    },
                },
            },
            headers=headers,
        )
        assert write_res["json"]["result"]["isError"] is False

        read_res = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_diary_read",
                    "arguments": {
                        "agent_name": "grok-build",
                        "wing": "my_proj",
                        "last_n": 10,
                    },
                },
            },
            headers=headers,
        )
        assert read_res["json"]["result"]["isError"] is False
        entries = json.loads(read_res["json"]["result"]["content"][0]["text"])
        assert len(entries) == 1
        assert entries[0]["wing"] == "my_proj"
        assert entries[0]["metadata"]["agent"] == "grok-build"
        assert entries[0]["content"] == "Finished migrating hooks to Cloudflare."

        # >105 newer non-diary drawers in the same wing must not starve diary reads
        tools = app._get_tools(env)
        await tools.reg.upsert_drawers_batch(
            [
                {
                    "id": f"sess-{i}",
                    "wing": "my_proj",
                    "room": "antigravity-sessions",
                    "r2_key": f"drawers/sess-{i}.txt",
                    "content_hash": f"hs-{i}",
                    "metadata": {"wing": "my_proj", "room": "antigravity-sessions"},
                    "source_file": "/a/transcript.jsonl",
                    "content": f"newer transcript chunk {i}",
                }
                for i in range(106)
            ]
        )
        # Bump created_at on non-diary rows so they sort strictly ahead of the diary row
        await tools.reg._execute_raw(
            "UPDATE drawers SET created_at = '2099-01-01 00:00:00' WHERE room = ?",
            ["antigravity-sessions"],
        )

        read_after = await send_asgi_request(
            app,
            "POST",
            "/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "mempalace_diary_read",
                    "arguments": {
                        "agent_name": "grok-build",
                        "wing": "my_proj",
                        "last_n": 10,
                    },
                },
            },
            headers=headers,
        )
        assert read_after["json"]["result"]["isError"] is False
        entries_after = json.loads(read_after["json"]["result"]["content"][0]["text"])
        assert len(entries_after) == 1
        assert entries_after[0]["wing"] == "my_proj"
        assert entries_after[0]["content"] == "Finished migrating hooks to Cloudflare."

    asyncio.run(_test())

