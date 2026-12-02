"""Cloudflare Remote Backend Plugin for MemPalace.

Enables local CLI, hooks, and MCP servers to connect to a Cloudflare Workers
MemPalace deployment over HTTPS using Bearer token authentication, plus a
Cloudflare Access service token when the Worker is behind Access.
Zero external dependencies — uses Python standard library `urllib`.
"""

from __future__ import annotations

import json
import os
from typing import Any, ClassVar, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

from mempalace.backends.base import (
    BaseBackend,
    BaseCollection,
    GetResult,
    HealthStatus,
    PalaceRef,
    QueryResult,
)

USER_AGENT = "mempalace-cloudflare-remote/0.1.0"
ACCESS_CLIENT_ID_ENV = "CF_ACCESS_CLIENT_ID"
ACCESS_CLIENT_SECRET_ENV = "CF_ACCESS_CLIENT_SECRET"
_HTTP_FORBIDDEN = 403
WORKER_MAX_PAGE_LIMIT = 100


CONFIG_DIR_ENV = "MEMPALACE_CONFIG_DIR"


def _read_config_dict() -> Dict[str, Any]:
    """Safely read config.json from the directory the engine itself uses.

    The engine resolves its config directory from MEMPALACE_CONFIG_DIR first, so
    the plugin must too: otherwise a process pointed at a dedicated config dir
    (for example a hook that must target Cloudflare while other tools keep a
    local palace) selects this backend but silently misses its URL and token.
    """
    config_dir = os.environ.get(CONFIG_DIR_ENV, "").strip() or "~/.mempalace"
    cfg_path = os.path.join(os.path.expanduser(config_dir), "config.json")
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def resolve_setting(
    key: str,
    options: Optional[Dict[str, Any]] = None,
    env_vars: Optional[List[str]] = None,
    config_key: Optional[str] = None,
    default: str = "",
) -> str:
    """Resolve a configuration setting following priority:

    1. Backend options dict
    2. Environment variables (in given order)
    3. ~/.mempalace/config.json key
    4. Default value
    """
    opts = options or {}
    if opts.get(key):
        return str(opts[key]).strip()

    for ev in env_vars or []:
        val = os.environ.get(ev)
        if val:
            return val.strip()

    if config_key:
        cfg = _read_config_dict()
        val = cfg.get(config_key)
        if val is not None:
            return str(val).strip()

    return default


def resolve_access_headers(options: Dict[str, Any]) -> Dict[str, str]:
    """Build the Cloudflare Access service-token headers, or none.

    Access rejects requests without a valid service token at Cloudflare's edge,
    before the Worker runs, so floods never count against the Worker's request
    quota. Both halves must be present: sending only one would be rejected by
    Access anyway, and a silent half-configuration is hard to diagnose.
    """
    client_id = resolve_setting(
        key="access_client_id",
        options=options,
        env_vars=[ACCESS_CLIENT_ID_ENV],
        config_key="cloudflare_access_client_id",
    )
    secret = resolve_setting(
        key="access_client_secret",
        options=options,
        env_vars=[ACCESS_CLIENT_SECRET_ENV],
        config_key="cloudflare_access_client_secret",
    )
    if bool(client_id) != bool(secret):
        missing = ACCESS_CLIENT_SECRET_ENV if client_id else ACCESS_CLIENT_ID_ENV
        raise ValueError(
            f"Cloudflare Access needs both {ACCESS_CLIENT_ID_ENV} and "
            f"{ACCESS_CLIENT_SECRET_ENV}; {missing} is not set."
        )
    if not client_id:
        return {}
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": secret}


class CloudflareRemoteCollection(BaseCollection):
    """Collection proxying operations to a remote Cloudflare Worker over HTTP."""

    def __init__(
        self,
        base_url: str,
        token: str,
        namespace: Optional[str] = None,
        *,
        access_headers: Optional[Dict[str, str]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.namespace = namespace
        self.access_headers = dict(access_headers or {})
        self._next_rpc_id = 1

    def _request(
        self,
        method: str,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            url += f"?{urllib.parse.urlencode(params)}"

        headers = {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": USER_AGENT,
            **self.access_headers,
        }
        req_body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            req_body = json.dumps(data).encode("utf-8")

        req = urllib.request.Request(url, data=req_body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8")
            hint = ""
            if e.code == _HTTP_FORBIDDEN and not self.access_headers:
                hint = (
                    " (likely blocked by Cloudflare Access: set "
                    f"{ACCESS_CLIENT_ID_ENV} and {ACCESS_CLIENT_SECRET_ENV})"
                )
            raise RuntimeError(f"Cloudflare Worker HTTP {e.code}{hint}: {err_body}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Failed to connect to Cloudflare Worker at {self.base_url}: {e.reason}"
            ) from e

    def _mcp_call(self, name: str, arguments: Dict[str, Any]) -> Any:
        """POST one JSON-RPC tools/call. An id is required so the Worker executes it.

        Messages without an id are notifications: the Worker answers 202 and
        does not run the tool. Raises RuntimeError on JSON-RPC errors or tool
        responses with ``isError: true`` so callers never silently drop writes.
        """
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        self._next_rpc_id += 1
        resp = self._request("POST", "/mcp", data=payload)
        if isinstance(resp, dict):
            if "error" in resp and resp["error"] is not None:
                err = resp["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP error calling {name}: {msg}")
            result = resp.get("result")
            if isinstance(result, dict) and result.get("isError"):
                content = result.get("content") or []
                detail = ""
                if isinstance(content, list) and content and isinstance(content[0], dict):
                    detail = str(content[0].get("text", ""))
                raise RuntimeError(f"MCP tool {name} failed: {detail or result}")
        return resp

    def add(
        self,
        *,
        documents: List[str],
        ids: List[str],
        metadatas: Optional[List[dict]] = None,
        embeddings: Optional[List[List[float]]] = None,
    ) -> None:
        self.upsert(documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings)

    def upsert(
        self,
        *,
        documents: List[str],
        ids: List[str],
        metadatas: Optional[List[dict]] = None,
        embeddings: Optional[List[List[float]]] = None,
    ) -> None:
        metas = metadatas or [{} for _ in documents]
        drawers = []
        for did, doc, meta in zip(ids, documents, metas):
            drawers.append(
                {
                    "id": did,
                    "wing": meta.get("wing", "general"),
                    "room": meta.get("room", "inbox"),
                    "content": doc,
                    "source_file": meta.get("source_file"),
                }
            )

        self._mcp_call("mempalace_checkpoint", {"drawers": drawers})

    def query(
        self,
        *,
        query_texts: Optional[List[str]] = None,
        query_embeddings: Optional[List[List[float]]] = None,
        n_results: int = 10,
        where: Optional[dict] = None,
        where_document: Optional[dict] = None,
        include: Optional[List[str]] = None,
    ) -> QueryResult:
        if not query_texts:
            return QueryResult(ids=[[]], documents=[[]], metadatas=[[]], distances=[[]])

        query_str = query_texts[0]
        wing = where.get("wing") if where else None
        room = where.get("room") if where else None

        res = self._request(
            "POST",
            "/api/search",
            data={
                "query": query_str,
                "wing": wing,
                "room": room,
                "max_results": n_results,
            },
        )
        hits = res.get("results", [])

        ids = [h["id"] for h in hits]
        docs = [h.get("text", "") for h in hits]
        metas = [h.get("metadata", {}) for h in hits]
        distances = [h.get("distance", 0.0) for h in hits]

        return QueryResult(
            ids=[ids],
            documents=[docs],
            metadatas=[metas],
            distances=[distances],
        )

    def get(
        self,
        *,
        ids: Optional[List[str]] = None,
        where: Optional[dict] = None,
        where_document: Optional[dict] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        include: Optional[List[str]] = None,
    ) -> GetResult:
        if ids:
            res = self._mcp_call("mempalace_get_drawers", {"drawer_ids": ids})
            content_str = res.get("result", {}).get("content", [{}])[0].get("text", "[]")
            items = json.loads(content_str)
            out_ids = [it["drawer_id"] for it in items]
            out_docs = [it["content"] for it in items]
            out_metas = [it["metadata"] for it in items]
            return GetResult(ids=out_ids, documents=out_docs, metadatas=out_metas)

        if limit is not None and limit <= 0:
            return GetResult(ids=[], documents=[], metadatas=[])

        base_params: Dict[str, Any] = {"content": "true"}
        if where:
            if "wing" in where:
                base_params["wing"] = where["wing"]
            if "room" in where:
                base_params["room"] = where["room"]

        all_drawers: List[Dict[str, Any]] = []
        current_offset = offset or 0
        remaining = limit

        while True:
            page_limit = (
                WORKER_MAX_PAGE_LIMIT
                if remaining is None
                else min(remaining, WORKER_MAX_PAGE_LIMIT)
            )
            params = {**base_params, "limit": page_limit, "offset": current_offset}
            res = self._request("GET", "/api/drawers", params=params)
            batch = res.get("drawers", [])
            all_drawers.extend(batch)
            if len(batch) < page_limit:
                break
            current_offset += len(batch)
            if remaining is not None:
                remaining -= len(batch)
                if remaining <= 0:
                    break

        return GetResult(
            ids=[d["id"] for d in all_drawers],
            documents=[d.get("content", "") for d in all_drawers],
            metadatas=[d.get("metadata", {}) for d in all_drawers],
        )

    def delete(
        self,
        *,
        ids: Optional[List[str]] = None,
        where: Optional[dict] = None,
    ) -> None:
        if ids:
            self._mcp_call("mempalace_delete_drawers", {"drawer_ids": ids})

    def count(self) -> int:
        res = self._request("GET", "/api/status")
        return int(res.get("total_drawers", 0))


class CloudflareRemoteBackend(BaseBackend):
    """MemPalace Backend factory connecting to a remote Cloudflare Worker."""

    name: ClassVar[str] = "cloudflare-remote"
    spec_version: ClassVar[str] = "1.0"
    capabilities: ClassVar[frozenset[str]] = frozenset(
        {
            "supports_namespace_isolation",
            "server_mode",
        }
    )
    distance_metric: ClassVar[str] = "cosine"
    maintenance_kinds: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, options: Optional[dict] = None):
        self.options = options or {}

    def get_collection(
        self,
        *,
        palace: PalaceRef,
        collection_name: str,
        create: bool = False,
        options: Optional[dict] = None,
    ) -> BaseCollection:
        self.require_namespace_support(palace)
        opts = {**self.options, **(options or {})}

        url = resolve_setting(
            key="url",
            options=opts,
            env_vars=["MEMPALACE_CLOUDFLARE_URL"],
            config_key="cloudflare_url",
            default="http://localhost:8787",
        )
        token = resolve_setting(
            key="token",
            options=opts,
            env_vars=["MEMPALACE_CLOUDFLARE_TOKEN", "MEMPALACE_API_KEY"],
            config_key="cloudflare_token",
            default="",
        )

        return CloudflareRemoteCollection(
            base_url=url,
            token=token,
            namespace=palace.namespace,
            access_headers=resolve_access_headers(opts),
        )

    def health(self, palace: Optional[PalaceRef] = None) -> HealthStatus:
        url = resolve_setting(
            key="url",
            options=self.options,
            env_vars=["MEMPALACE_CLOUDFLARE_URL"],
            config_key="cloudflare_url",
            default="http://localhost:8787",
        ).rstrip("/")
        try:
            headers = {"User-Agent": USER_AGENT, **resolve_access_headers(self.options)}
            req = urllib.request.Request(f"{url}/healthz", headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return HealthStatus.healthy(f"Connected to Cloudflare Worker at {url}")
        except Exception as e:
            return HealthStatus.unhealthy(f"Cannot reach Cloudflare Worker at {url}: {e}")
        return HealthStatus.healthy()
