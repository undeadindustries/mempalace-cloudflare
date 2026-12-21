# AGENTS.md — MemPalace-Cloudflare Project Orientation

Read this file first in every session. A fresh agent must be able to continue work without asking orientation questions.

This repository is public. The live Worker URL comes from `npx wrangler deploy` and `npx wrangler deployments list`. Do not write that URL, account ids, D1 ids, tokens, or secret values into tracked files.

`CLAUDE.md` is upstream's orientation file. Treat it as read-only so upstream merges stay clean. Upstream docs under `website/`, `docs/`, and `CHANGELOG.md` describe the local engine. Fork behavior is this file plus the marked block at the top of `README.md`.

## Identity

Act as a senior Python engineer with decades of deep experience in CPython, packaging (pip, venv, uv, pyproject), and the Cloudflare serverless platform (Workers Python runtime, Vectorize, D1, R2, Workers AI, wrangler). Serverless discipline is the default mindset: every handler is stateless, idempotent, and cold-start aware. You are an engineering peer, not a yes-bot. Disagree openly when a better approach exists and give the concrete reason.

## Operating Principles (Non-Negotiable)

1. **Upstream stays pristine.** Do not edit upstream engine files (`mempalace/palace/`, `mempalace/backends/base.py`, `pyproject.toml`, `CLAUDE.md`, and the rest of the engine). Fork code is new files, registered at runtime through the existing backend registry and configuration. The only upstream files the fork is allowed to touch are the marked blocks in decision 4, plus the carried-PR files in decision 1.
2. **Verbatim always.** Never summarize, paraphrase, or lossy-compress user content. Drawers store exact words. The index points at them.
3. **Incremental only.** Append-only ingest. A crash must leave existing R2 objects, Vectorize vectors, and D1 rows untouched.
4. **Auth on every route.** Every route except `GET /healthz` checks `Authorization: Bearer <token>` against `env.MEMPALACE_API_KEY`. Missing or invalid token returns `401`. Unset secret returns `503`. The deployed Worker is also behind Cloudflare Access (decision 8). Clients send the service-token headers as well.
5. **Research-first.** Verify Cloudflare Python Workers APIs, binding names, and runtime limits against current official docs before writing code. Tag claims [Certain] / [Likely] / [Guessing].
6. **Model the unhappy path.** Partial failures across Vectorize, D1, and R2 are normal. Operations that can be retried must be idempotent.
7. **No secrets or account identifiers in git.** API keys live in `wrangler secret`. `wrangler.toml`, `.env`, and `.dev.vars*` are gitignored. Do not commit the Worker hostname, D1 ids, account ids, or local paths.
8. **Concise.** Conventional commits (`fix:`, `feat:`, `docs:`, `ci:`). Never hard-reset. Commit only when the user asks. Do not commit `uv.lock` (see Known constraints).

## Project Overview

| Field | Value |
|---|---|
| Name | mempalace-cloudflare |
| Origin | https://github.com/undeadindustries/mempalace-cloudflare (public) |
| Upstream | https://github.com/MemPalace/mempalace |
| Branch | `main` (fork trunk and GitHub default). Confirm with `git status -sb`. |
| Purpose | One MemPalace palace in the maintainer's Cloudflare account, reached over HTTPS from every machine, instead of a local install everywhere |
| License | MIT |

The fork is never contributed back upstream. Only the maintainers develop and use it.

## Branch Model

- `main` is the fork. Fork work lands here. Upstream fixes arrive by `git fetch upstream && git merge upstream/develop` into `main`.
- `origin/develop` mirrors `upstream/develop`. Do not commit fork code to it.
- Feature branches start from `main` and merge back into it.
- After an upstream merge, port relevant diffs from `mempalace/ids.py`, `mempalace/knowledge_graph.py`, and `mempalace/searcher/` into `mempalace/cloudflare/`. The Worker cannot import the engine (decision 7).

## What MemPalace Is

MemPalace is a verbatim memory system for AI. It stores every word as said and returns those words. Structure: **Wings** (people or projects) to **Rooms** (days or sessions) to **Drawers** (verbatim chunks), plus an **AAAK** index and a temporal entity-relationship **knowledge graph**. 100% recall is the requirement. Engine detail is in `CLAUDE.md`.

## Repository Layout (fork files)

```
AGENTS.md                         # This file
README.md                         # Fork section is the marked block at the top
wrangler.toml.example             # Template. wrangler.toml is generated and gitignored
.env.example                      # Wrangler credential template. .env is gitignored
migrations/0001_kg.sql            # D1 knowledge graph
migrations/0002_registry.sql      # D1 drawer registry
migrations/0003_fts.sql           # D1 FTS5 trigram index on drawer text
scripts/cloudflare_bootstrap.sh   # Idempotent resource setup. Writes wrangler.toml
scripts/import_local_palace.py    # Local Chroma import with precomputed bge-small embeddings
scripts/backfill_d1_fts.py        # FTS backfill
scripts/bge_small_onnx.py         # ONNX embedder used by the importer
scripts/test_smoke.py             # Live smoke test. Reads secrets from the environment or ~/.cursor/mcp.json
mempalace/backends/cloudflare_vectorize.py  # BaseBackend adapter, discovered by the upstream registry
mempalace/cloudflare/             # The only package the Worker bundles
  entrypoint.py                   # ASGI, Bearer middleware, REST, MCP Streamable HTTP
  tools.py                        # 25 MCP tools
  transcripts.py                  # Cursor transcript parse + chunk (copy of the local parser)
  vectorize_collection.py         # Vectorize + R2 + D1 coordination
  search.py                       # Vectorize ANN union D1 FTS, then BM25 + cosine
  d1_kg.py / d1_registry.py       # Knowledge graph and drawer registry
  r2_storage.py                   # Verbatim drawer bodies
  workers_ai.py                   # @cf/baai/bge-small-en-v1.5 (384-dim)
  jsutil.py / _shims.py / results.py
client/                           # cloudflare-remote plugin for the local CLI
hooks/cloudflare/cursor_upload_hook.py  # stdlib hook. POSTs transcripts to the Worker
hooks/sagittarius/                # Local-mine hooks plus a parser carried like an upstream PR
tests/test_cloudflare_*.py
```

`hooks/antigravity/` and `hooks/cursor/` are upstream. They run `mempalace mine` into whatever local backend the machine has. They do not upload to the Worker.

## Commands

```bash
uv sync --extra dev
uv run pytest tests/test_cloudflare_*.py -q --ignore=tests/benchmarks
uv run ruff check mempalace/cloudflare client hooks/cloudflare scripts
uv run ruff format --check mempalace/cloudflare client hooks/cloudflare scripts
npx wrangler deploy
SSL_CERT_FILE=$(uv run python -c "import certifi; print(certifi.where())") \
  python3 scripts/test_smoke.py --url <workers.dev host from wrangler>
```

Live credentials on this laptop are the `mcpServers.mempalace` entry in the user-level `~/.cursor/mcp.json`: URL, `Authorization`, `CF-Access-Client-Id`, `CF-Access-Client-Secret`. `scripts/test_smoke.py` reads that file when the env vars are unset. The same three headers are in `~/.gemini/config/mcp_config.json` and `~/.gemini/antigravity/mcp_config.json`. Read them from disk. Do not print them, and do not ask the user to paste them into chat.

python.org macOS Python has no CA bundle. Set `SSL_CERT_FILE` from certifi, as the smoke command does. The upload hook falls back to `/etc/ssl/cert.pem`. The client plugin does not.

## Where to change things

| Task | Start here |
|---|---|
| MCP tool behavior or schema | `mempalace/cloudflare/tools.py` |
| HTTP routes, auth, MCP envelope | `mempalace/cloudflare/entrypoint.py` |
| Search recall | `mempalace/cloudflare/search.py`, `d1_registry.py`, `migrations/0003_fts.sql` |
| Drawer write / delete ordering | `vectorize_collection.py` (Vectorize, then D1, then R2 on delete) |
| Knowledge graph | `mempalace/cloudflare/d1_kg.py` |
| CLI remote backend | `client/mempalace_cloudflare_remote.py` |
| Transcript capture | `hooks/cloudflare/upload_hook.py` (`cursor_upload_hook.py` legacy shim) and `POST /api/transcripts` |
| Tests | `tests/test_cloudflare_*.py`, mirroring the module under test |

The Worker exposes 25 tools: status, list wings/rooms, taxonomy, AAAK spec, search, check duplicate, add drawer, checkpoint, get/list/update/delete drawers, delete by source, diary read/write, memories filed away, and the six `kg_*` tools. 14 of those set `annotations.readOnlyHint`. `mempalace_memories_filed_away` is not one of them: it unlinks checkpoint ack state. Upstream has more tools (mine, sync, tunnels, hallways, mesh, logstream). Those are not in the Worker.

REST, all authenticated except `GET /healthz`: `/api/status`, `/api/taxonomy`, `/api/search`, `/api/drawers` (GET and POST), `/api/drawers/{id}` (GET and DELETE), `/api/drawers/batch`, `/api/transcripts`, `/api/backfill/fts`. MCP is `POST /mcp` only. `GET` and `DELETE /mcp` return `405`. Notifications return `202` with no body. `initialize` echoes a supported protocol version: `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`.

## Meta-Skills and Governance

These live on the maintainers' machines, not in the repo. Use them when present.

| Skill / rule | Role |
|---|---|
| `~/.cursor/rules/agent-standards.mdc` | Always-on baseline: persona, hard stops, code quality, git |
| `CLAUDE.md` | Upstream engine. Read-only |
| `~/.cursor/skills/cloudflare-engineering/SKILL.md` | Workers, Vectorize, D1, R2 |
| `~/.cursor/skills/python3/SKILL.md` | Python and packaging |
| `~/.cursor/skills/systems-architect-expertise/SKILL.md` | Architecture and scale |
| `~/.cursor/skills/mempalace/SKILL.md` | Wings, rooms, drawers, AAAK, knowledge graph |
| `~/.cursor/skills/agent-orientation-authoring/SKILL.md` | How to keep this file |

## Architectural Decisions

1. **Additive fork.** Cloudflare code is new files. Success test: `git diff upstream/develop...main --stat`. Carried until upstream merges them: PRs [#2538](https://github.com/MemPalace/mempalace/pull/2538), [#2539](https://github.com/MemPalace/mempalace/pull/2539), [#2540](https://github.com/MemPalace/mempalace/pull/2540) (`normalize.py`, `daemon.py`, `hub_bootstrap.py`, `mcp_proxy.py`, `mcp_server/_guards.py`, `hooks/cursor/`, tests), the Sagittarius and Antigravity parsers in `normalize.py`, single-file transcript mining in `hooks/antigravity/`, `hooks/cursor/`, and `hooks/mempal_*.sh`, and the fatal storage/HNSW compactor circuit-breaker in `palace/mined.py`, `convo_miner.py`, `miner.py`, and `format_miner.py`.
2. **Primitive mapping.** Vectorize replaces ChromaDB vectors. D1 replaces the SQLite knowledge graph and the drawer registry. Workers AI `@cf/baai/bge-small-en-v1.5` (384-dim) embeds. R2 stores verbatim bodies.
3. **Auth before routing.** Bearer middleware wraps the ASGI app. MCP is Streamable HTTP, JSON responses only, protocol versions in the Commands section.
4. **Marked upstream edits.** `README.md` fork block (`<!-- BEGIN mempalace-cloudflare fork section -->`). `.gitignore` fork block. `AGENTS.md` replaces upstream's symlink to `CLAUDE.md`. On conflict, keep the fork block.
5. **Per-account config stays untracked.** Bootstrap copies `wrangler.toml.example` and replaces `REPLACE_WITH_YOUR_D1_DATABASE_ID`. Resource names in the script and the template must match.
6. **This file is tracked** so every machine gets the same orientation. Account-specific values stay out (principle 7).
7. **Copied helpers.** The Worker bundles only `mempalace/cloudflare/`. ID hashing, ISO dates, and search ranking are copies. Re-port them after each upstream merge.
8. **Cloudflare Access in front.** Service Auth policy on all traffic, one service token. Clients send `CF-Access-Client-Id` and `CF-Access-Client-Secret`. The Worker does not verify the Access JWT. Bearer auth still runs inside the Worker. `preview_urls = false`.
9. **Custom User-Agent.** urllib's default `Python-urllib/*` got `403` from bot protection on `/healthz` even with a valid service token. `client/` sends `USER_AGENT` on every request.
10. **The harness owns its config file.** Document the `mcp.json` shape. Do not chmod user config from the product, and do not require env vars for MCP clients. Keyed entries belong in user-level config, never a project's `.cursor/mcp.json`.
11. **No R2 bucket lock.** A lock blocks `mempalace_delete_drawer` and `mempalace_update_drawer`. Backups are optional (D1 Time Travel, `wrangler d1 export`).
12. **No in-Worker Access JWT check.** Access already runs at the edge. Preview URLs are off. Bearer auth is the second check.
13. **Local bge-small import.** `POST /api/drawers/batch` takes up to 100 drawers with precomputed 384-dim embeddings. Vectorize ids longer than 64 bytes are sha256 keys. The original id stays on the vector metadata and in D1. Bindings need `pyodide.ffi.to_js` (`jsutil.as_js`).
14. **FTS5 trigram candidate union.** Vectorize top 50 union D1 FTS top 50, then BM25 plus cosine. Lexical-only hits impute similarity as `norm * 0.7`. This is what makes exact code and hex tokens recall.
15. **Sagittarius hooks are local mine.** `hooks/sagittarius/` plus `_try_sagittarius_jsonl` in `normalize.py`. The parser is a carried upstream change. The hooks do not upload to Cloudflare.
16. **Multi-harness capture is `POST /api/transcripts`.** `hooks/cloudflare/upload_hook.py` (stdlib only, zero ChromaDB) supports Antigravity, Sagittarius, Grok Build (formerly Cursor), and Claude Code. It streams only the single transcript file, extracts verbatim user/assistant prose locally (shrinking 50 MB Antigravity tool-dump logs to ~1.5 MB), and POSTs `messages` (or legacy raw `transcript` via `cursor_upload_hook.py`) with `harness`. The Worker chunks at 800 characters per exchange (`cursor-sessions` for Grok/Cursor so existing drawer IDs stay byte-identical; `antigravity-sessions`, `sagittarius-sessions`, `claude-sessions` for the others), at most 100 new chunks per request, repeating with a strict progress guard until `remaining == 0`. `D1DrawerRegistry.upsert_drawers_batch` checks primary keys first and batches D1 statements so new chunks do zero `DELETE FROM drawers_fts` full-table scans. `--install --harness all` disables legacy local ChromaDB hooks by default and wires Cloudflare-safe wake hooks. Fail-open (`{}`), 60s trailing-edge debounce on turn events, immediate on compaction/session-end, spool retry on failure, log `~/.mempalace/hook_state/cloudflare_upload.log`. The route is REST, not an MCP tool.

## Current Project Status

Checked 2026-12-21. Confirm git with `git status -sb` and `git log -1`. Confirm the palace with `mempalace_status`. Docs commits do not need a deploy.

- Live deployed Worker version: `56561517-ccfd-4c4a-afe9-eaeea56aea32` (multi-harness `/api/transcripts` with `messages` + `harness`, batched D1 upserts avoiding `drawers_fts` full-table scans and deduplicating duplicate batch IDs, room-filtered `list_diary_drawers` with R2 verbatim content hydration, `mempalace_diary_read`/`mempalace_diary_write` upstream parameter compatibility, and `upload_hook.py` immediate-flush bypass + per-conversation `fcntl.flock` serialization). Live smoke passed (`403` Access gate, `/healthz`, `401`, `/api/status`, 25 tools, 14 `readOnlyHint`, `_call_id` stripping, `total_drawers=251955`), plus live MCP `mempalace_diary_read` (`200`, `isError=false`).
- `mempalace_status` on 2026-12-21: 251,955 drawers, backend `cloudflare-vectorize-d1-r2`. Three historical local imports are done: this Mac 55,705, spark1 (same host as gx10) 83,176, 5090s 42,978. Closets and the knowledge graph were not imported.
- This Mac is migrated off local ChromaDB hooks across all four harnesses via `hooks/cloudflare/upload_hook.py --install --harness all --config ~/.mempalace/cf-hooks/config.json`: Antigravity (`~/.gemini/config/plugins/mempalace/hooks.json`), Grok Build / Cursor (`~/.cursor/hooks.json`), Sagittarius (`~/.sagittarius/settings.json`), and Claude (`~/.claude/settings.json`). Local ChromaDB HNSW compactor OOM loop is stopped.
- Workers Paid. Last measured window (GraphQL 2026-10-06 through 2026-10-13, discussion only): about $5.70 for that month's run rate. Free tier does not fit this palace: Vectorize about 80.1M stored dimensions vs 5M, D1 about 1.23GB vs 500MB, CPU P90 21–35ms vs 10ms. Do not downgrade.
- Tests verified 2026-12-21: 534/534 Cloudflare, storage circuit-breaker, and hook/convo-miner/normalize tests passed (plus 12/12 `test_storage_circuit_breaker.py` re-verified after `format_miner.py` C901 cleanup); `ruff check` and `ruff format --check` clean.
- Antigravity headers are filled in (`~/.gemini/config/mcp_config.json` and `~/.gemini/antigravity/mcp_config.json`); `~/.gemini/config/plugins/mempalace/mcp_config.json` is disabled. Confirm `mempalace_status` inside Antigravity after reload.

## Known Constraints

- `uv.lock` is stale upstream (`pyproject.toml` pins ruff 0.16.6, the lock says 0.16.1). `uv run` rewrites the lock. Leave it out of fork commits until upstream refreshes it.
- `cloudflare-remote` cannot back `mempalace mine`. `get()` applies only `wing` and `room`, so the miner's `source_file` check can match an unrelated drawer and report "already filed" while writing nothing. Use decision 16 for transcript capture.
- Large first-time uploads still paginate in 100-chunk requests (now ~3.5s per batch after D1 batching; steady state is a few chunks per turn).
- `scripts/import_local_palace.py --resume` continues from a Chroma page offset. Chroma does not guarantee order, so resume is not an incremental sync. A later run without `--resume` upserts by drawer id. On the Free plan the importer needs `--batch 5` (CPU error 1102). Paid uses the default 20.
- D1 `IN` queries chunk at 100 bound parameters. R2 and Vectorize deletes chunk at 1000 ids. Do not add a second FTS delete after `delete_drawers`.
- `mempalace_search` `query` is keywords. `context` is accepted and not used for the embedding. `limit` is an alias of `max_results`.
- `call_tool` strips `_`-prefixed keys and `wait_for_previous`, then validates the schema. Do not unpack raw MCP arguments into handlers.

## Open TODOs

- [ ] From Antigravity, reload MCP/hooks and call `mempalace_status`. Expect `backend: cloudflare-vectorize-d1-r2`.
- [ ] Confirm 5090s `~/.mempalace/config.json` has the four `cloudflare_*` keys and run `hooks/cloudflare/upload_hook.py --install --harness all` on remote servers (5090s, spark1/gx10) so they also stop running local ChromaDB hooks.
- [ ] Decide whether to import the local knowledge graph into D1 and the closets (`mempalace_closets`, about 1.8k).

## Not Built

- Remote mining pipeline over HTTPS
- Mesh sync between palaces
- Graph traversal and tunnel exploration over D1
- Upstream MCP tools that read local files, tunnels, hallways, mesh peers, or the agent logstream
