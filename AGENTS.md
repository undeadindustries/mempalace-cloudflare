# AGENTS.md — MemPalace-Cloudflare Project Orientation

Read this file first in every session. A fresh agent must be able to continue work without asking orientation questions.

This repository is public. The live Worker URL is printed by `npx wrangler deploy` and listed by `npx wrangler deployments list`; do not write it, or any other account-specific value, into tracked files.

`CLAUDE.md` is upstream's orientation file. Treat it as read-only so upstream merges stay clean.

## Identity

Act as a senior Python engineer with decades of deep experience in CPython, packaging (pip, venv, uv, pyproject), and the Cloudflare serverless platform (Workers Python runtime, Vectorize, D1, R2, Workers AI, wrangler). Serverless discipline is the default mindset: every handler is stateless, idempotent, and cold-start aware. You are an engineering peer, not a yes-bot. Disagree openly when a better approach exists and give the concrete reason.

## Operating Principles (Non-Negotiable)

1. **Upstream stays pristine.** Zero modifications to upstream engine files (`mempalace/palace/`, `mempalace/backends/base.py`, `pyproject.toml`, `CLAUDE.md`, etc.). All fork code is additive: new files only, registered dynamically at runtime via the existing backend registry and configuration — never hardcoded into upstream logic.
2. **Verbatim always.** Inherited engine invariant: never summarize, paraphrase, or lossy-compress user content. Drawers store exact words; the index points at them.
3. **Incremental only.** Append-only ingest. A crash mid-operation must leave existing data untouched — in this fork, that includes R2 objects, Vectorize vectors, and D1 rows.
4. **Auth on every route.** Every route except `/healthz` validates `Authorization: Bearer <token>` against `env.MEMPALACE_API_KEY` (Cloudflare secret). Missing or invalid token → `401`. Unset secret → `503`. The deployed Worker is also behind Cloudflare Access (decision 8), so every client must send the service-token headers too.
5. **Research-first.** Verify Cloudflare Python Workers APIs, binding names, and runtime limits against current official docs before writing code. Tag claims [Certain] / [Likely] / [Guessing].
6. **Model the unhappy path.** Partial failures across Vectorize/D1/R2 are the norm, not the exception. Design for retryable, idempotent operations.
7. **No secrets or account identifiers in git.** API keys live in `wrangler secret`. `wrangler.toml`, `.env` and `.dev.vars*` are gitignored. Do not commit the Worker hostname, D1 ids, account ids, or local paths.
8. **Concise.** No filler, no preamble. Conventional commits (`fix:`, `feat:`, `docs:`, `ci:`). Never hard-reset.

## Project Overview

| Field | Value |
|---|---|
| Name | mempalace-cloudflare |
| Origin | https://github.com/undeadindustries/mempalace-cloudflare (public) |
| Upstream | https://github.com/MemPalace/mempalace |
| Fork trunk | `main` (GitHub default branch) |
| Purpose | Host MemPalace on Cloudflare Workers (Python runtime) so developers who work on many machines keep one palace in their own Cloudflare account instead of installing MemPalace everywhere |
| License | MIT |

The fork is never contributed back upstream. Only the maintainers develop and use it.

## Branch Model

- `main` — the fork. All fork work lands here. Upstream fixes arrive by `git fetch upstream && git merge upstream/develop` into `main`.
- `origin/develop` — a mirror of `upstream/develop`. Do not commit fork code to it.
- `origin/main` before the fork landed was upstream's stale 3.3.6 release branch; it is now the fork trunk.
- Feature branches branch from `main` and merge back into it.

## What MemPalace Is (Upstream Engine)

MemPalace is a verbatim memory system for AI — not a search engine or RAG wrapper. It stores every word exactly as said and returns exact words. Structure: **Wings** (people/projects) → **Rooms** (days/sessions) → **Drawers** (verbatim chunks), with an **AAAK** compressed index layer and a temporal entity-relationship **knowledge graph**. 100% recall is the design requirement. Full engine details live in `CLAUDE.md`.

## Repository Layout (fork files only)

```
AGENTS.md                      # This file (tracked)
wrangler.toml.example          # Worker config template; wrangler.toml is generated and gitignored
.env.example                   # Wrangler credential template; .env is gitignored
migrations/0001_kg.sql         # D1 knowledge graph tables
migrations/0002_registry.sql   # D1 drawer registry table
scripts/cloudflare_bootstrap.sh  # Idempotent resource setup; writes wrangler.toml
scripts/test_smoke.py          # Live smoke test (Access 403, healthz, 401, status, MCP tools/list); secrets from env
mempalace/backends/cloudflare_vectorize.py  # BaseBackend adapter, registered via the upstream registry
mempalace/cloudflare/          # Everything bundled into the Worker
  entrypoint.py                # ASGI app, Bearer middleware, REST routes, MCP Streamable HTTP
  tools.py                     # 25 MCP tools
  vectorize_collection.py      # Vectorize + R2 + D1 coordination
  search.py                    # Vectorize ANN candidates + BM25 re-ranking
  d1_kg.py / d1_registry.py    # Knowledge graph and drawer registry on D1
  r2_storage.py                # Verbatim drawer bodies in R2
  workers_ai.py                # @cf/baai/bge-small-en-v1.5 embeddings (384-dim)
  _shims.py / results.py       # Pyodide import shims, result shapes
client/                        # cloudflare-remote backend plugin for the mempalace CLI
tests/test_cloudflare_*.py     # Fork tests
```

## Meta-Skills and Governance

These live on the maintainers' machines, not in the repo. Use them when present.

| Skill / rule | Role |
|---|---|
| `~/.cursor/rules/agent-standards.mdc` | Always-on baseline: persona, hard stops, code quality, git discipline |
| `CLAUDE.md` (repo root) | Upstream engine architecture, invariants, conventions — read-only |
| `~/.cursor/skills/cloudflare-engineering/SKILL.md` | Workers/Vectorize/D1/R2 domain expertise — apply to all fork code |
| `~/.cursor/skills/python3/SKILL.md` | Python idioms and packaging standards |
| `~/.cursor/skills/systems-architect-expertise/SKILL.md` | Architecture and scale review |
| `~/.cursor/skills/mempalace/SKILL.md` | Engine domain knowledge (wings/rooms/drawers, AAAK, KG) |

## Architectural Decisions

1. **Additive-only fork pattern.** All Cloudflare functionality is in new files: one backend adapter in `mempalace/backends/cloudflare_vectorize.py` (beside sibling backends for registry discovery), everything else under `mempalace/cloudflare/`, `client/`, `migrations/`, `scripts/`. Registration is dynamic via `backends/registry.py` + config/env. Success test: `git diff upstream/develop...main --stat` lists only fork files plus the marked blocks in decision 4. Known exception: `main` also carries the maintainers' open upstream PRs [#2538](https://github.com/MemPalace/mempalace/pull/2538), [#2539](https://github.com/MemPalace/mempalace/pull/2539) and [#2540](https://github.com/MemPalace/mempalace/pull/2540) (lease-holder message, loopback hub via `--ensure-hub`, Cursor transcript parser and silent save hook), merged ahead of upstream. Their files (`normalize.py`, `daemon.py`, `hub_bootstrap.py`, `mcp_proxy.py`, `mcp_server/_guards.py`, `hooks/cursor/`, and tests) show in that diff until upstream merges them; after that they drop out on the next upstream merge.
2. **Cloudflare primitive mapping.** Vectorize = vector search (replaces ChromaDB); D1 = knowledge graph + drawer registry (replaces local SQLite); Workers AI `@cf/baai/bge-small-en-v1.5` (384-dim) = embeddings; R2 = verbatim drawer bodies.
3. **ASGI entrypoint with Bearer middleware.** Auth runs before routing, so no route can ship unauthenticated by omission. MCP is Streamable HTTP on `POST /mcp` with JSON responses only: `GET`/`DELETE /mcp` return `405` with `Allow: POST`, notifications return `202` with no body, and `initialize` echoes the client's protocol version when supported (2025-06-18, 2025-03-26, 2024-11-05).
4. **Upstream files the fork edits, each in a marked block.** `README.md` (fork docs between `<!-- BEGIN mempalace-cloudflare fork section -->` and `<!-- END ... -->`; on conflict keep the block, take upstream below it) and `.gitignore` (`# BEGIN/END mempalace-cloudflare fork`; on conflict keep both). `AGENTS.md` replaces upstream's `AGENTS.md` → `CLAUDE.md` symlink with this real file; if upstream ever changes that symlink, resolve the conflict by keeping this file.
5. **Per-account config is never committed.** `wrangler.toml` and `.env` are gitignored; only `.example` templates are tracked. The bootstrap generates `wrangler.toml` by replacing `REPLACE_WITH_YOUR_D1_DATABASE_ID`. Resource names are duplicated as constants at the top of the bootstrap script and must match the template.
6. **AGENTS.md is tracked.** Reversed from an earlier local-only decision: AGENTS.md is the cross-tool standard (Linux Foundation Agentic AI Foundation; read by Cursor, Codex, Copilot, Gemini CLI), and the maintainers work across many machines. Account-specific values stay out of it (see principle 7).
7. **Copied helpers.** Cloudflare Python Workers bundle only `mempalace/cloudflare/`, so the Worker cannot import the upstream engine at runtime. ID hashing, ISO date validation and search ranking are copied. After each upstream merge, check the diff of `mempalace/ids.py`, `mempalace/knowledge_graph.py` and `mempalace/searcher/` and port relevant fixes.
8. **Cloudflare Access service token in front of the Worker.** Without it, junk requests still invoke the Worker (and get `401`), so a flood could exhaust the free plan's daily request allowance. Access checks each request at the edge before the Worker runs. Configured in the dashboard, not in code: Worker Access on **all traffic** (production and previews) with a **Service Auth** policy (an Allow policy would send callers to a browser login) holding one service token. Clients send `CF-Access-Client-Id` / `CF-Access-Client-Secret`, read from `CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET`; the client plugin raises `ValueError` if only one is set. The Worker does not validate the `Cf-Access-Jwt-Assertion` header itself; the bearer token remains the in-Worker check. `preview_urls = false` is set in the template so only the production hostname exists.
9. **Client requests always send a custom User-Agent.** Cloudflare's bot protection returned `403` to urllib's default `Python-urllib/*` agent on `/healthz` even with a valid service token. Every request in `client/` uses `USER_AGENT`.
10. **The harness owns its config file.** Docs say what goes in the MCP client's config (`mcp.json` headers as plain values; `${env:NAME}` shown only as an alternative). Protecting that file is the harness's job; the fork does not check file permissions or require environment variables for MCP clients. Keyed entries belong in user-level config, never in a project's `.cursor/mcp.json`.
11. **R2 bucket lock rejected.** A bucket lock prevents deleting and overwriting objects within retention periods, directly conflicting with verbatim drawer operations `mempalace_delete_drawer` and `mempalace_update_drawer`. Backups remain optional (via D1 Time Travel and manual exports).
12. **In-Worker Access JWT verification dropped.** Access checks every request at Cloudflare's edge on all hostnames. Preview URLs are disabled, and Worker Bearer token validation provides defence in depth. Validating RS256 JWT signatures inside the Worker Python runtime would require manual WebCrypto JWKS fetching on cold starts without significant security benefit.
13. **Local bge-small import.** `POST /api/drawers/batch` accepts up to 100 drawers with precomputed 384-dim embeddings so a palace import does not spend Workers AI neurons. `scripts/import_local_palace.py` reads the local Chroma palace and embeds with ONNX `Xenova/bge-small-en-v1.5`. Vectorize and Workers AI bindings must receive `pyodide.ffi.to_js` values (`jsutil.as_js`). Vectorize ids longer than 64 bytes are sha256 keys; the original id is stored on the vector metadata and in D1.
14. **D1 FTS5 Trigram Candidate Union for 100% Recall.** Vectorize's `topK <= 50` limit and dense embedding blindspots on exact mechanical tokens (code snippets, logs, hex IDs) caused a recall gap. Solved via SQLite FTS5 with `tokenize='trigram'` in `drawers_fts` on D1 (`migrations/0003_fts.sql`). In `execute_hybrid_search()`, Vectorize ANN candidates (top 50) and D1 FTS candidates (top 50) are fetched concurrently via `asyncio.gather()`, unioned by drawer ID, and re-ranked with Okapi BM25 and cosine similarity. Lexical-only candidates impute similarity from lexical alignment (`norm * 0.7`) so exact keyword matches decisively surface into top results alongside semantic matches.
15. **Sagittarius hooks + transcript parser (carried-PR-style).** `hooks/sagittarius/` (save/drain/precompress/session-end + `lib/common.sh` + `install.sh`, mirroring `hooks/cursor/`) and `_try_sagittarius_jsonl` in `mempalace/normalize.py` with tests. The parser change touches an upstream engine file, so it is carried exactly like the open upstream PRs in decision 1 (files: `normalize.py`, `tests/test_normalize.py`): intended to go upstream as a PR, drops out of the fork diff once merged. Everything else is additive fork files. The previous `SessionEnd` wiring (`mempal_session_end_hook.sh` with `MEMPALACE_HOOK_HARNESS=sagittarius`) never worked — `hooks_cli.py` rejects that harness — and is retired by the installer.
16. **Cursor transcripts reach the palace through the Worker, not a local `mempalace mine`.** `mempalace mine` is a local CLI that files into whatever backend the machine is configured for, so Cursor's stock save hook never reached Cloudflare. `hooks/cloudflare/cursor_upload_hook.py` (python3 stdlib only) POSTs the raw transcript to `POST /api/transcripts`; the Worker parses (`transcripts.py`, a copy of the Cursor parser and `chunk_exchanges`), chunks at 800 chars per exchange, and files drawers with ids derived from `(wing, source_file, chunk_index, content)`. Re-uploading the whole file is safe and only new exchanges cost embeddings; each request files at most 100 new chunks and returns `remaining`, and the hook repeats the identical request until it is 0. Differences from the local miner, all toward keeping more of the user's words: no spellcheck, tool calls and results dropped, fixed room `cursor-sessions` (the id excludes the room). The hook is fail-open (always prints `{}`), debounced to one upload per 60 s per conversation with a trailing edge so the last turn of a session still uploads, and logs to `~/.mempalace/hook_state/cloudflare_upload.log`. Setup on any machine: copy the one file, put the `cloudflare_*` keys in `~/.mempalace/config.json`, run `python3 cursor_upload_hook.py --install`. The route is REST only, not an MCP tool, so agents cannot call it.

## Current Project Status

Handoff (2026-12-03). `main` equals `origin/main` at `11839a1`. Working tree was clean. Nothing is in flight in git. Do not redeploy or re-push unless the next change needs it.

- Cloudflare-native MemPalace v1 is deployed behind Cloudflare Access. The `11839a1` Worker version is `577d8131-cc8b-4232-b572-f7c094a0f95a`. Live smoke passed (Access 403 without the service token, then healthz, 401, status, 25 MCP tools). Cursor on this laptop calls it after an MCP reload. Sagittarius on 5090s was reported working against the same deploy (`_call_id` is stripped before dispatch).
- Live `mempalace_status` at this handoff: 249,149 drawers, 112 wings, 2,878 rooms, backend `cloudflare-vectorize-d1-r2`. Three palace imports are done and verified: this Mac 55,705, spark1 (same host as gx10) 83,176, 5090s 42,978 (181,859). Later Cursor uploads make up the rest. Closets (`mempalace_closets`) and the knowledge graphs were not imported.
- Hardened ASGI entrypoint: constant-time `hmac.compare_digest` on bearer tokens, generic 500 responses with request correlation IDs, validated and clamped paging (`MAX_PAGE_LIMIT = 100`) on REST and MCP tools, and Workers observability enabled.
- D1 FTS5 trigram candidate union deployed and verified: exact keyword and code fragment matches (`renderFooter`, `probe-large-file`) reliably match via `matched_via: fts` or `both` and rank at the top, closing the search recall gap on mechanical and structured tokens.
- Workers Paid. Last measured window (GraphQL Oct 6–13, discussion only, no change made): about $5.70/month. Free tier does not fit: Vectorize ~80.1M stored dimensions vs 5M, D1 ~1.23GB vs 500MB, CPU P90 21–35ms vs 10ms, D1 rows read ~222M/day vs 5M. Do not downgrade.
- 100/100 Cloudflare tests passed on `11839a1` (adapters, entrypoint, MCP protocol, client plugin, verbatim fidelity, hardening, config resolution, batch import, FTS candidate union, transcript uploader, `_call_id`/schema validation, D1/R2/Vectorize batch chunking, KG supersede parity). A wider pytest run in that same session passed 207.
- Antigravity on this laptop is not connected. `~/.gemini/config/mcp_config.json` and `~/.gemini/antigravity/mcp_config.json` have the Worker URL and `CF-Access-Client-Id`, but `CF-Access-Client-Secret` is still the literal `REPLACE_WITH_CF_ACCESS_CLIENT_SECRET` and there is no `Authorization` bearer header. The working three headers are already in `~/.cursor/mcp.json` under `mcpServers.mempalace.headers`. Copy those three values into both Gemini files (do not ask the user to paste secrets into chat), `chmod 600` both files, reload MCP, and call `mempalace_status`. `~/.gemini/config/plugins/mempalace/mcp_config.json` still registers a local stdio server named `mempalace` (`command: mempalace-mcp`); that name collides with the Worker entry. Disable that plugin entry if Antigravity should talk only to the Worker. Upstream `hooks/antigravity/` mines locally via `mempalace mine`; there is no Cloudflare transcript uploader for Antigravity. Do not write the Worker hostname, bearer token, or Access secret into this file.
- Known constraint: `uv.lock` is stale upstream (`pyproject.toml` pins ruff 0.16.6, lock says 0.16.1), so `uv run` rewrites it locally. Leave it out of fork commits until upstream brings a fresh lock.
- Known constraint: the `cloudflare-remote` client plugin cannot back `mempalace mine`. Its `get()` ignores every filter except `wing` and `room`, so the miner's `source_file` check matched an unrelated drawer and reported "already filed" while filing nothing; the miner's duplicate prefetch would also page through the whole palace on each run. Use the transcript uploader (decision 16) for capture. The plugin now reads `config.json` from `MEMPALACE_CONFIG_DIR` like the engine. It also fails certificate verification on python.org macOS Python (no CA bundle); the hook falls back to `/etc/ssl/cert.pem`, the plugin does not.
- Known constraint: the first upload of a long transcript is slow (about 100 chunks per 50 s round; a 2 MB, 729-chunk session took about 11 minutes). Steady state is a few chunks per turn.
- Known constraint: `scripts/import_local_palace.py --resume` continues from a Chroma page offset, and Chroma does not guarantee insertion order, so it is not an incremental sync. To pick up drawers added locally after the import, run it without `--resume`; batches upsert by drawer id.

## Completed Milestones

- [x] Adapters: Workers AI, R2, D1 knowledge graph, D1 registry, Vectorize backend
- [x] Hybrid search (Vectorize candidates + edge BM25 re-ranking)
- [x] ASGI entrypoint + Bearer middleware + MCP Streamable HTTP (25 tools)
- [x] `client/` cloudflare-remote plugin with options > env > `~/.mempalace/config.json` priority
- [x] Bootstrap script, migrations, smoke test
- [x] Fix 7 Bugbot findings (auth fail-closed, remote ID preservation, verbatim hydration, Vectorize upsert, delete-by-source ordering, duplicate scoping, atomic D1 supersede)
- [x] Fix 5 Bugbot findings (202 notifications, `kg_add` without `valid_from`, Vectorize → D1 → R2 delete order with ghost-hit filtering, checkpoint `source_file`, request body bytes)
- [x] Config templates: `wrangler.toml` gitignored and scrubbed from history before first push; `wrangler.toml.example` + `.env.example`; idempotent bootstrap that generates `wrangler.toml`
- [x] `GET`/`DELETE /mcp` → 405; MCP protocol version negotiation
- [x] Cloudflare Access service token: client plugin, smoke test and README send the headers; preview URLs off
- [x] Security hardening: `hmac.compare_digest`, generic 500 with request id, clamped paging, Workers observability
- [x] Verified Cursor client configuration in `~/.cursor/mcp.json`
- [x] Imported the local palace (55,705 drawers) with local bge-small embeddings, 0 Workers AI neurons. 34,232 drawer ids exceed Vectorize's 64-byte id limit; those use a sha256 vector key while D1 and R2 keep the original id. On the Free plan the importer needs `--batch 5` (CPU limit, error 1102); the default of 20 is for Paid.
- [x] Imported a second machine's palace (83,176 drawers) with `--palace <snapshot dir> --progress <separate file>`, about 2.5 hours, no retries.
- [x] Imported a third machine's palace (42,978 drawers) with `--palace /tmp/5090s-palace --progress ~/.mempalace/cloudflare-import-progress-5090s.json --resume`. Done with 0 errors.
- [x] D1 FTS5 trigram candidate union (`migrations/0003_fts.sql`, `d1_registry.py`, `search.py`, `vectorize_collection.py`, `scripts/backfill_d1_fts.py`) to close the search recall gap on code snippets, log fragments, and exact identifiers.
- [x] Sagittarius hooks (`hooks/sagittarius/`: AfterAgent/SessionStart/PreCompress/SessionEnd, wing inference from `cwd`, stateless `turn_index` gating, single-file mines) + `_try_sagittarius_jsonl` parser. Live-wired into `~/.sagittarius/settings.json` (retired `mempal-autosave.sh`/`mempal-drain.sh` wiring and the broken harness-based session-end).
- [x] Scoped `mempalace_search` description to past sessions (<200 runes) and annotated read-only tools with `readOnlyHint: true` for Sagittarius AD-133 trust mode admission. Corrected per upstream PR #2653: dropped `readOnlyHint` from `mempalace_memories_filed_away` (which unlinks checkpoint ack state) leaving 14 hinted tools in the Cloudflare Worker (22 upstream), and restored the keyword vs. context rule in `mempalace_search` (`query is keywords only; use context for background`, 188 runes). Merged upstream develop + PR #2653, deployed, and verified via smoke test.

- [x] Cursor transcript upload (`POST /api/transcripts`, `transcripts.py`, `hooks/cloudflare/cursor_upload_hook.py`, 22+23 tests). Deployed; verified live on this Mac (729 drawers filed verbatim, re-upload filed 0, search finds the exact user words via FTS and vector). Installed in this Mac's `~/.cursor/hooks.json` beside the stock hook, which still mines into the local palace.
- [x] Fixed Sagittarius `_call_id` MCP dispatch blocker and fork review/Bugbot defects: stripped `_`-prefixed transport keys (`_call_id`, `_meta`) and `wait_for_previous` with schema validation/coercion in `tools.py`; added `context` param and `limit` alias to `mempalace_search`; moved `readOnlyHint` into MCP standard `annotations.readOnlyHint`; added `ping`, `2025-11-25` protocol negotiation, and null/malformed JSON-RPC guards in `entrypoint.py`; chunked `>100`-param D1 `IN` queries and `>1000`-ID R2/Vectorize deletes while removing duplicate FTS delete calls; raised on MCP errors and paginated `get()` in `client/mempalace_cloudflare_remote.py`; fixed `D1KnowledgeGraph.supersede` entity preservation (`INSERT OR IGNORE`) and UTC boundary normalization; fixed `cursor_upload_hook.py` self-install `SameFileError` and config path quoting; cleaned `CHANGELOG.md` conflict marker, `README.md` setup/mining notes, and `hooks/sagittarius/STDIN_SHAPE.md` local paths. Deployed and verified live via smoke test.

## Open TODOs

- [ ] Finish Antigravity on this laptop: copy the three `mcpServers.mempalace.headers` from `~/.cursor/mcp.json` into `~/.gemini/config/mcp_config.json` and `~/.gemini/antigravity/mcp_config.json`, `chmod 600`, disable the local stdio plugin at `~/.gemini/config/plugins/mempalace/mcp_config.json`, reload MCP, confirm `mempalace_status`. No repo change required. Do not put the secret in chat or in git.
- [ ] Confirm 5090s `~/.mempalace/config.json` has the four `cloudflare_*` keys. Its Cursor hook files are installed under `~/.mempalace/hooks`, but an earlier check found those keys missing, so the uploader would log and file nothing.
- [ ] Install the Cursor uploader on any remaining servers. Already installed: this Mac (`~/.cursor/hooks.json`) and spark1/gx10 (one live upload verified).
- [ ] Decide whether to keep the stock local-mine Cursor hook on machines that also run the uploader (it double-files into the local palace).
- [ ] Cloudflare upload hooks for Sagittarius and Antigravity. Both still run `mempalace mine` into the local palace.
- [ ] Decide whether to import the local knowledge graph (SQLite) into D1 and the closets (`mempalace_closets`, ~1.8k).

## Future Roadmap (v2 / Post-v1)

- [ ] Remote mining pipeline over HTTPS / chunked upload
- [ ] Mesh synchronization between multiple palaces
- [ ] Graph traversal and tunnel exploration over D1 recursive queries
