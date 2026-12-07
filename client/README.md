# MemPalace Cloudflare Remote Backend Plugin

Lets the local MemPalace CLI use a palace deployed on Cloudflare Workers.
Hooks that call `mempalace mine` do not. See below.

## Installation

```bash
pip install -e client/
```

## Configuration

Set environment variables:

```bash
export MEMPALACE_BACKEND=cloudflare-remote
export MEMPALACE_CLOUDFLARE_URL=https://mempalace-cf.<your-subdomain>.workers.dev
export MEMPALACE_CLOUDFLARE_TOKEN=your-secret-api-key
```

`mempalace search` and `mempalace status` can then use the Worker. Do not point
`mempalace mine` at this backend. `get()` applies only the `wing` and `room`
filters, so the miner can treat an unrelated drawer as already filed and write
nothing. Cursor capture uses `hooks/cloudflare/cursor_upload_hook.py`, which
posts the transcript to `POST /api/transcripts`.

If the Worker is behind Cloudflare Access, set both `CF_ACCESS_CLIENT_ID` and
`CF_ACCESS_CLIENT_SECRET`, or neither. Setting only one makes the plugin stop.
