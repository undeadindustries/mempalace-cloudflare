#!/usr/bin/env python3
"""Unified Cloudflare upload & wake hook for Antigravity, Sagittarius, Grok Build, and Claude.

Replaces local ChromaDB `mempalace mine` hooks with a zero-dependency,
stdlib-only uploader that reads ONLY the single active transcript file,
extracts verbatim user/assistant prose locally (dropping tool outputs,
thinking traces, and system chrome), and POSTs the messages to the MemPalace
Cloudflare Worker's `/api/transcripts` endpoint.

Why extract prose client-side:
  Antigravity `transcript.jsonl` files routinely reach 50+ MB because 97% of
  the JSONL is tool output (`MODEL/GENERIC`) and `thinking`/`tool_calls`.
  Streaming line-by-line locally shrinks a 52 MB file to ~1.5 MB of verbatim
  prose — staying far under the Worker's 25 MB request limit and 128 MB RAM
  ceiling without summarizing or losing a single human or assistant word.

Behaviour contract:
  * Fail-open. Hook invocations always print valid JSON (`{}` on save/drain)
    and exit 0 so they can never block or crash the host harness.
  * Single-file only. Never touches `dirname(transcript_path)`.
  * Idempotent. The Worker deduplicates by deterministic chunk ID.
  * Debounced with a trailing edge on turn events; immediate on compaction
    and session-end events.

Usage:
  Upload hook:  python3 upload_hook.py --harness <name> [--event <ev>] [--config FILE]
  Wake hook:    python3 upload_hook.py --wake --harness <name>
  Drain spool:  python3 upload_hook.py --drain --harness <name> [--config FILE]
  Install:      python3 upload_hook.py --install --harness <name|all> [--config FILE]
                                       [--keep-local] [--dry-run] [--target DIR]
  Uninstall:    python3 upload_hook.py --uninstall --harness <name|all> [--dry-run] [--target DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

USER_AGENT = "mempalace-cloudflare-upload-hook/0.2.0"
SUPPORTED_HARNESSES = ("antigravity", "sagittarius", "grok", "cursor", "claude")
ALL_INSTALL_HARNESSES = ("antigravity", "sagittarius", "grok", "claude")

DEFAULT_INTERVAL_SECONDS = 60.0
PENDING_GRACE_SECONDS = 300.0
REQUEST_TIMEOUT_SECONDS = 120
MAX_ATTEMPTS = 3
MAX_UPLOAD_ROUNDS = 500  # 500 * 100 = 50k chunks; guarded by strict progress check
MAX_TRANSCRIPT_BYTES = 25 * 1024 * 1024  # mirrors Worker payload cap
MAX_RAW_FILE_BYTES = 500 * 1024 * 1024  # streaming line-by-line raw file safety cap
FALLBACK_CA_BUNDLES = ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt")
KILL_SWITCH_ENVS = ("MEMPAL_DISABLE_HOOK", "MEMPALACE_CF_UPLOAD_DISABLED")

DEFAULT_WINGS: Dict[str, str] = {
    "antigravity": "antigravity_session",
    "sagittarius": "sagittarius_session",
    "grok": "cursor_session",
    "cursor": "cursor_session",
    "claude": "claude_session",
}

IMMEDIATE_EVENTS = frozenset({"precompact", "precompress", "sessionend"})

STATE_DIR = Path(os.environ.get("MEMPAL_STATE_DIR", "~/.mempalace/hook_state")).expanduser()
LOG_PATH = STATE_DIR / "cloudflare_upload.log"
SPOOL_PATH = STATE_DIR / "cloudflare_unmined.spool"

# ── Streaming verbatim prose extractors (stdlib-only) ────────────────────

_ROLES = frozenset({"user", "assistant"})
_CLAUDE_RECORD_TYPES = frozenset({"user", "assistant", "human"})
_CURSOR_SKIP_TYPES = frozenset({"turn_ended"})

_CURSOR_INJECTED_TAGS = (
    "system_reminder",
    "timestamp",
    "manually_attached_skills",
    "dynamic_tool_catalog",
    "hooks_context",
    "attached_files",
    "system_notification",
)
_CURSOR_INJECTED_RES = [
    re.compile(rf"<{tag}(?:\s[^>]*)?>[\s\S]*?</{tag}>") for tag in _CURSOR_INJECTED_TAGS
]
_CURSOR_USER_QUERY_RE = re.compile(r"<user_query(?:\s[^>]*)?>([\s\S]*?)</user_query>")

_CLAUDE_NOISE_TAGS = (
    "system-reminder",
    "command-message",
    "command-name",
    "task-notification",
    "user-prompt-submit-hook",
    "hook_output",
)
_CLAUDE_NOISE_TAG_RES = [
    re.compile(rf"(?m)^(?:> )?<{tag}(?:\s[^>]*)?>(?:(?!\n\s*\n)[\s\S])*?</{tag}>[ \t]*\n?")
    for tag in _CLAUDE_NOISE_TAGS
]
_CLAUDE_NOISE_PREFIXES = (
    "CURRENT TIME:",
    "VERIFIED FACTS (do not contradict)",
    "AGENT SPECIALIZATION:",
    "Checking verified facts...",
    "Injecting timestamp...",
    "Starting background pipeline...",
    "Checking emotional weights...",
    "Auto-save reminder...",
    "Checking pipeline...",
    "MemPalace auto-save checkpoint.",
    "MemPalace save checkpoint.",
    "MemPalace wake-up.",
)
_CLAUDE_NOISE_LINE_RES = [
    re.compile(rf"(?m)^(?:> )?{re.escape(p)}.*\n?") for p in _CLAUDE_NOISE_PREFIXES
]


def log(message: str) -> None:
    """Append one line to the hook log; logging must never raise."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def log_exception(context: str) -> None:
    log(f"ERROR {context}\n{traceback.format_exc().rstrip()}")


def is_hook_disabled(config_file: Optional[str] = None) -> bool:
    """Check env and config.json kill switches."""
    for name in KILL_SWITCH_ENVS:
        val = os.environ.get(name, "").strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
    auto_env = os.environ.get("MEMPALACE_HOOKS_AUTO_SAVE", "").strip().lower()
    if auto_env in ("false", "0", "no", "off"):
        return True
    cfg_path = _resolve_config_path(config_file)
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            hooks_cfg = data.get("hooks")
            if isinstance(hooks_cfg, dict) and hooks_cfg.get("auto_save") is False:
                return True
    except (OSError, ValueError):
        pass
    return False


def infer_wing(workspace: str, harness: str = "grok") -> str:
    """Derive a clean lowercase wing slug from workspace basename (no wing_ prefix)."""
    override = os.environ.get("MEMPAL_CF_WING", "").strip()
    if override:
        return override
    default_wing = DEFAULT_WINGS.get(harness, "cursor_session")
    trimmed = workspace.rstrip("/\\")
    if not trimmed:
        return "root" if workspace.startswith("/") else default_wing
    base = re.split(r"[/\\]", trimmed)[-1].lower()
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", base)).strip("_")
    return slug or default_wing


def is_valid_transcript(path: str) -> bool:
    """Accept only an existing regular .json/.jsonl file without '..' traversal."""
    if not path or not path.endswith((".jsonl", ".json")):
        return False
    p = Path(path).expanduser()
    if ".." in p.parts:
        return False
    return p.is_file()


def _resolve_config_path(config_file: Optional[str] = None) -> Path:
    if config_file:
        return Path(config_file).expanduser()
    directory = os.environ.get("MEMPALACE_CONFIG_DIR", "").strip() or "~/.mempalace"
    return Path(directory).expanduser() / "config.json"


def load_config(config_file: Optional[str] = None) -> Dict[str, str]:
    """Resolve Worker URL and credentials from env, then the config file."""
    path = _resolve_config_path(config_file)
    stored: Dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            stored = loaded
    except (OSError, ValueError):
        pass

    def pick(env_names: List[str], key: str) -> str:
        for name in env_names:
            if os.environ.get(name):
                return os.environ[name].strip()
        return str(stored.get(key) or "").strip()

    return {
        "url": pick(["MEMPALACE_CLOUDFLARE_URL"], "cloudflare_url").rstrip("/"),
        "token": pick(["MEMPALACE_CLOUDFLARE_TOKEN", "MEMPALACE_API_KEY"], "cloudflare_token"),
        "access_id": pick(["CF_ACCESS_CLIENT_ID"], "cloudflare_access_client_id"),
        "access_secret": pick(["CF_ACCESS_CLIENT_SECRET"], "cloudflare_access_client_secret"),
    }


def config_problem(config: Dict[str, str]) -> Optional[str]:
    """Return why the config cannot be used, or None when it is complete."""
    if not config["url"] or not config["token"]:
        return "cloudflare_url and cloudflare_token are required"
    if bool(config["access_id"]) != bool(config["access_secret"]):
        return "Cloudflare Access needs both client id and client secret"
    return None


def tls_context() -> ssl.SSLContext:
    """Default TLS context, falling back to a system CA file when Python has none."""
    context = ssl.create_default_context()
    if context.cert_store_stats().get("x509_ca", 0) > 0:
        return context
    for bundle in FALLBACK_CA_BUNDLES:
        if os.path.isfile(bundle):
            return ssl.create_default_context(cafile=bundle)
    return context


# ── Prose extraction helpers ─────────────────────────────────────────────


def _strip_cursor_noise(text: str) -> str:
    for pattern in _CURSOR_INJECTED_RES:
        text = pattern.sub("", text)
    queries = [part.strip() for part in _CURSOR_USER_QUERY_RE.findall(text) if part.strip()]
    if queries:
        text = "\n".join(queries)
    return text.strip()


def _strip_claude_noise(text: str) -> str:
    for pattern in _CLAUDE_NOISE_TAG_RES:
        text = pattern.sub("", text)
    for pattern in _CLAUDE_NOISE_LINE_RES:
        text = pattern.sub("", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def _extract_prose_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        return str(content.get("text", "")).strip()
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
    return "\n".join(part for part in parts if part).strip()


def _append_msg(messages: List[Dict[str, str]], role: str, body: str) -> None:
    if not body:
        return
    if role == "user":
        messages.append({"role": "user", "text": body})
    elif messages and messages[-1]["role"] == "assistant":
        messages[-1]["text"] = f"{messages[-1]['text']}\n{body}"
    else:
        messages.append({"role": "assistant", "text": body})


def _handle_cursor_entry(entry: Dict[str, Any], messages: List[Dict[str, str]]) -> bool:
    """Process one Cursor/Grok JSONL record. Returns False if file is Claude-shaped."""
    record_type = entry.get("type", "")
    if record_type in _CLAUDE_RECORD_TYPES:
        return False
    if record_type in _CURSOR_SKIP_TYPES:
        return True
    role = entry.get("role")
    message = entry.get("message")
    if role not in _ROLES or not isinstance(message, dict):
        return True
    body = _extract_prose_blocks(message.get("content", ""))
    if body:
        body = _strip_cursor_noise(body)
    _append_msg(messages, role, body)
    return True


def _handle_antigravity_entry(entry: Dict[str, Any], messages: List[Dict[str, str]]) -> None:
    source = entry.get("source")
    step_type = entry.get("type")
    if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
        content = entry.get("content")
        if isinstance(content, str):
            _append_msg(messages, "user", content.strip())
    elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
        content = entry.get("content")
        if isinstance(content, str):
            _append_msg(messages, "assistant", content.strip())


def _handle_sagittarius_entry(entry: Dict[str, Any], messages: List[Dict[str, str]]) -> None:
    record_type = entry.get("type", "")
    if record_type not in ("user", "gemini"):
        return
    blocks = entry.get("content")
    if not isinstance(blocks, list):
        return
    parts = [
        block["text"].strip()
        for block in blocks
        if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"].strip()
    ]
    if parts:
        role = "user" if record_type == "user" else "assistant"
        _append_msg(messages, role, "\n".join(parts))


def _handle_claude_entry(entry: Dict[str, Any], messages: List[Dict[str, str]]) -> None:
    record_type = entry.get("type", "")
    if record_type not in _CLAUDE_RECORD_TYPES:
        return
    message = entry.get("message")
    if not isinstance(message, dict):
        return
    content = message.get("content", "")
    if record_type in ("human", "user"):
        if isinstance(content, list) and all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            return
        body = _extract_prose_blocks(content)
        if body:
            body = _strip_claude_noise(body)
        _append_msg(messages, "user", body)
    elif record_type == "assistant":
        body = _extract_prose_blocks(content)
        if body:
            body = _strip_claude_noise(body)
        _append_msg(messages, "assistant", body)


def extract_messages_from_file(transcript_path: str, harness: str) -> List[Dict[str, str]]:
    """Stream one transcript JSONL file and return verbatim ``[{role, text}, ...]``.

    Never loads the entire raw file into memory at once so 50+ MB Antigravity
    logs with massive tool outputs remain fast and small.
    """
    path = Path(transcript_path).expanduser()
    size = path.stat().st_size
    if size > MAX_RAW_FILE_BYTES:
        raise RuntimeError(f"transcript is {size} bytes, over the {MAX_RAW_FILE_BYTES} raw limit")

    messages: List[Dict[str, str]] = []
    has_sagittarius_header = False

    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            if harness in ("grok", "cursor"):
                if not _handle_cursor_entry(entry, messages):
                    return []
            elif harness == "antigravity":
                _handle_antigravity_entry(entry, messages)
            elif harness == "sagittarius":
                if "sessionId" in entry and ("kind" in entry or "projectHash" in entry):
                    has_sagittarius_header = True
                elif has_sagittarius_header:
                    _handle_sagittarius_entry(entry, messages)
            elif harness == "claude":
                _handle_claude_entry(entry, messages)

    if harness == "sagittarius" and not has_sagittarius_header:
        return []
    return messages


def extract_cwd_from_claude_jsonl(transcript_path: str) -> str:
    """Scan up to 200 lines of a Claude Code JSONL transcript for its `cwd`."""
    try:
        path = Path(transcript_path).expanduser()
        if not path.is_file():
            return ""
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for idx, line in enumerate(handle):
                if idx >= 200:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                cwd = entry.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    norm = cwd.replace("\\", "/").rstrip("/")
                    if "/.claude/worktrees/" in norm:
                        norm = norm.split("/.claude/worktrees/", 1)[0]
                    return norm
    except OSError:
        pass
    return ""


# ── HTTP transport & pagination ──────────────────────────────────────────


def post_payload(config: Dict[str, str], payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST one upload request to `/api/transcripts`; retry network, 429, and 5xx."""
    headers = {
        "Authorization": f"Bearer {config['token']}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if config["access_id"]:
        headers["CF-Access-Client-Id"] = config["access_id"]
        headers["CF-Access-Client-Secret"] = config["access_secret"]
    body = json.dumps(payload).encode("utf-8")
    if len(body) > MAX_TRANSCRIPT_BYTES:
        raise RuntimeError(
            f"upload payload is {len(body)} bytes, over the {MAX_TRANSCRIPT_BYTES} limit"
        )
    request = urllib.request.Request(
        f"{config['url']}/api/transcripts",
        data=body,
        headers=headers,
        method="POST",
    )
    last_error: Optional[Exception] = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(
                request, timeout=REQUEST_TIMEOUT_SECONDS, context=tls_context()
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code != 429 and exc.code < 500:
                raise RuntimeError(f"Worker rejected upload: HTTP {exc.code}: {detail}") from exc
            last_error = RuntimeError(f"HTTP {exc.code}: {detail}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
        if attempt < MAX_ATTEMPTS:
            time.sleep(2**attempt)
    raise RuntimeError(f"upload failed after {MAX_ATTEMPTS} attempts: {last_error}")


def upload_transcript(
    config: Dict[str, str],
    wing: str,
    transcript_path: str,
    harness: str = "grok",
) -> Dict[str, int]:
    """Extract verbatim prose from one file and upload until `remaining == 0`."""
    messages = extract_messages_from_file(transcript_path, harness)
    if not messages:
        return {"stored": 0, "already_filed": 0, "parsed_chunks": 0}

    payload: Dict[str, Any] = {
        "wing": wing,
        "source_file": transcript_path,
        "harness": harness,
        "messages": messages,
    }
    totals = {"stored": 0, "already_filed": 0, "parsed_chunks": 0}
    prev_remaining: Optional[int] = None

    for _ in range(MAX_UPLOAD_ROUNDS):
        result = post_payload(config, payload)
        totals["stored"] += int(result.get("stored", 0))
        totals["already_filed"] = int(result.get("already_filed", 0))
        totals["parsed_chunks"] = int(result.get("parsed_chunks", 0))
        remaining = int(result.get("remaining", 0))
        if remaining <= 0:
            return totals
        if prev_remaining is not None and remaining >= prev_remaining:
            raise RuntimeError(
                f"upload made no progress: remaining stayed at {remaining} (previous {prev_remaining})"
            )
        prev_remaining = remaining
    raise RuntimeError(f"still chunks remaining after {MAX_UPLOAD_ROUNDS} rounds")


# ── Debounce, spool, and detached worker ─────────────────────────────────


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value) or "unknown"


def claim_upload(
    state_dir: Path,
    harness: str,
    conversation_id: str,
    now: float,
    interval: float,
) -> Optional[float]:
    """Decide whether this invocation should spawn a worker, and after what delay."""
    state_dir.mkdir(parents=True, exist_ok=True)
    name = f"{_safe_name(harness)}_{_safe_name(conversation_id)}"
    pending = state_dir / f"{name}.cf_pending"
    last = state_dir / f"{name}.cf_last"
    if interval <= 0:
        pending.unlink(missing_ok=True)
        os.close(os.open(pending, os.O_CREAT | os.O_WRONLY, 0o600))
        return 0.0
    try:
        if now - pending.stat().st_mtime < interval + PENDING_GRACE_SECONDS:
            return None
        pending.unlink()
    except FileNotFoundError:
        pass
    try:
        os.close(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        return None
    try:
        since_last = now - last.stat().st_mtime
    except FileNotFoundError:
        return 0.0
    return max(0.0, interval - since_last)


def spool_failed_upload(harness: str, transcript_path: str, wing: str) -> None:
    """Append a failed upload to the retry spool for later drain."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(SPOOL_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"{harness}|{transcript_path}|{wing}\n")
    except OSError:
        pass


def drain_spool(config_file: Optional[str] = None) -> int:
    """Retry any spooled uploads; keep failures spooled and return count uploaded."""
    if not SPOOL_PATH.is_file() or SPOOL_PATH.stat().st_size == 0:
        return 0
    config = load_config(config_file)
    problem = config_problem(config)
    if problem:
        log(f"ERROR drain skipped: {problem}")
        return 0
    claim = SPOOL_PATH.with_suffix(f".spool.{os.getpid()}")
    try:
        SPOOL_PATH.rename(claim)
    except OSError:
        return 0
    succeeded = 0
    try:
        seen = set()
        for raw in claim.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line in seen:
                continue
            seen.add(line)
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            harness, transcript_path, wing = parts
            if harness not in SUPPORTED_HARNESSES or not is_valid_transcript(transcript_path):
                continue
            try:
                totals = upload_transcript(config, wing, transcript_path, harness=harness)
                log(f"drain harness={harness} wing={wing} uploaded {totals}")
                succeeded += 1
            except Exception:
                spool_failed_upload(harness, transcript_path, wing)
                log_exception(f"drain harness={harness} failed for {transcript_path}")
    finally:
        try:
            claim.unlink()
        except OSError:
            pass
    return succeeded


def run_worker(
    harness: str,
    conversation_id: str,
    transcript_path: str,
    wing: str,
    delay: float,
) -> None:
    """Detached uploader: wait, serialize per conversation, then upload."""
    name = f"{_safe_name(harness)}_{_safe_name(conversation_id)}"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if delay > 0:
        time.sleep(delay)

    lock_path = STATE_DIR / f"{name}.cf_upload.lock"
    pending_path = STATE_DIR / f"{name}.cf_pending"
    last_path = STATE_DIR / f"{name}.cf_last"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        pending_path.unlink(missing_ok=True)
        last_path.touch()
        config = load_config(os.environ.get("MEMPAL_CF_CONFIG") or None)
        problem = config_problem(config)
        if problem:
            log(f"ERROR harness={harness} conv={conversation_id} not uploading: {problem}")
            spool_failed_upload(harness, transcript_path, wing)
            return
        try:
            totals = upload_transcript(config, wing, transcript_path, harness=harness)
            log(f"harness={harness} conv={conversation_id} wing={wing} uploaded {totals}")
        except Exception:
            spool_failed_upload(harness, transcript_path, wing)
            log_exception(
                f"harness={harness} conv={conversation_id} wing={wing} upload failed for {transcript_path}"
            )
    finally:
        try:
            last_path.touch()
        except OSError:
            pass
        if fcntl is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(lock_fd)


def spawn_worker(
    harness: str,
    conversation_id: str,
    transcript_path: str,
    wing: str,
    delay: float,
) -> None:
    """Start the uploader detached so the hook returns to the harness immediately."""
    command = [
        sys.executable,
        os.path.abspath(__file__),
        "--worker",
        harness,
        conversation_id,
        transcript_path,
        wing,
        str(delay),
    ]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "ab") as sink:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=sink,
            start_new_session=True,
            close_fds=True,
        )


def spawn_drain() -> None:
    """Run spool drain in a detached background process."""
    command = [sys.executable, os.path.abspath(__file__), "--drain-worker"]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "ab") as sink:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=sink,
            start_new_session=True,
            close_fds=True,
        )


# ── Per-harness event dispatch ───────────────────────────────────────────


def _parse_event_fields(
    data: Dict[str, Any], harness: str, event: Optional[str] = None
) -> Optional[Tuple[str, str, str, bool]]:
    """Return ``(conversation_id, transcript_path, workspace, immediate)`` or None to skip."""
    event_name = (event or str(data.get("hook_event_name") or "")).strip().lower()
    immediate = event_name in IMMEDIATE_EVENTS

    if harness == "antigravity":
        fully_idle_raw = data.get("fullyIdle")
        fully_idle = fully_idle_raw is True or str(fully_idle_raw).lower() in ("true", "1", "yes")
        if not fully_idle:
            return None
        if str(data.get("terminationReason") or "").lower() == "error":
            return None
        conv_id = str(data.get("conversationId") or "unknown")
        transcript = str(data.get("transcriptPath") or "")
        wp = data.get("workspacePaths") or []
        workspace = str(wp[0]) if isinstance(wp, list) and wp else ""
        return conv_id, transcript, workspace, immediate

    if harness in ("grok", "cursor"):
        if int(data.get("loop_count") or 0) > 0:
            return None
        conv_id = str(data.get("conversation_id") or data.get("session_id") or "unknown")
        transcript = str(
            data.get("transcript_path") or os.environ.get("CURSOR_TRANSCRIPT_PATH", "")
        )
        roots = data.get("workspace_roots") or []
        workspace = (
            str(roots[0])
            if isinstance(roots, list) and roots
            else os.environ.get("CURSOR_PROJECT_DIR") or os.getcwd()
        )
        return conv_id, transcript, workspace, immediate

    if harness == "sagittarius":
        conv_id = str(data.get("session_id") or "unknown")
        transcript = str(data.get("transcript_path") or "")
        workspace = (
            str(data.get("cwd") or "")
            or os.environ.get("SAGITTARIUS_CWD")
            or os.environ.get("SAGITTARIUS_PROJECT_DIR")
            or os.getcwd()
        )
        return conv_id, transcript, workspace, immediate

    if harness == "claude":
        conv_id = str(data.get("session_id") or "unknown")
        transcript = str(data.get("transcript_path") or "")
        workspace = str(data.get("cwd") or "")
        if not workspace and transcript:
            workspace = extract_cwd_from_claude_jsonl(transcript)
        if not workspace:
            workspace = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        return conv_id, transcript, workspace, immediate

    raise ValueError(f"unsupported harness: {harness}")


def handle_hook_event(
    stdin_text: str,
    harness: str,
    event: Optional[str] = None,
    now: Optional[float] = None,
) -> None:
    """React to one hook event; raises nothing the caller must handle."""
    if is_hook_disabled(os.environ.get("MEMPAL_CF_CONFIG") or None):
        return
    data = json.loads(stdin_text)
    if not isinstance(data, dict):
        raise ValueError("hook stdin is not a JSON object")
    parsed = _parse_event_fields(data, harness, event=event)
    if parsed is None:
        return
    conv_id, transcript, workspace, immediate = parsed
    transcript = os.path.expanduser(transcript)
    if not is_valid_transcript(transcript):
        log(f"skip harness={harness}: no usable transcript_path ({transcript!r})")
        return
    interval = (
        0.0
        if immediate
        else float(os.environ.get("MEMPAL_CF_UPLOAD_INTERVAL") or DEFAULT_INTERVAL_SECONDS)
    )
    delay = claim_upload(STATE_DIR, harness, conv_id, now or time.time(), interval)
    if delay is None:
        return
    spawn_worker(harness, conv_id, transcript, infer_wing(workspace, harness=harness), delay)


def handle_wake_event(stdin_text: str, harness: str) -> Dict[str, Any]:
    """Emit a zero-ChromaDB, Cloudflare-safe memory wake pointer."""
    if is_hook_disabled(os.environ.get("MEMPAL_CF_CONFIG") or None):
        return {}
    try:
        data = json.loads(stdin_text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}

    if harness == "antigravity":
        try:
            invocation_num = int(data.get("invocationNum", 0))
        except (TypeError, ValueError):
            invocation_num = 0
        if invocation_num != 1:
            return {}
        conv_id = _safe_name(str(data.get("conversationId") or "unknown"))
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        marker = STATE_DIR / f"antigravity_cf_woke_{conv_id}"
        try:
            marker.mkdir(exist_ok=False)
        except OSError:
            return {}
        wp = data.get("workspacePaths") or []
        workspace = str(wp[0]) if isinstance(wp, list) and wp else ""
        wing = infer_wing(workspace, harness="antigravity")
        msg = (
            f"MemPalace wake-up (Cloudflare MCP). This workspace maps to wing={wing}. "
            f"Before answering questions about past work, call mempalace_search "
            f"(wing={wing}, query=<keywords>) and mempalace_diary_read "
            f"(wing={wing}, agent_name=antigravity, last_n=10). Quote recalled "
            f"memories verbatim."
        )
        return {"injectSteps": [{"ephemeralMessage": msg}]}

    if harness in ("grok", "cursor"):
        roots = data.get("workspace_roots") or []
        workspace = (
            str(roots[0])
            if isinstance(roots, list) and roots
            else os.environ.get("CURSOR_PROJECT_DIR") or os.getcwd()
        )
        wing = infer_wing(workspace, harness="grok")
        ctx = (
            f"MemPalace wake-up (Cloudflare MCP). This workspace maps to wing={wing}. "
            f"Before answering anything that touches past work in this project, call "
            f"mempalace_search (wing={wing}, query=<relevant keywords>) and "
            f"mempalace_diary_read (wing={wing}, agent_name=grok-build, last_n=10). "
            f"Use what you find verbatim where it answers the question; never "
            f"summarise the user's own words."
        )
        return {"additional_context": ctx}

    return {}


# ── Migration installer / uninstaller ────────────────────────────────────

_LEGACY_CURSOR_MARKERS = (
    "mempal_save_hook_cursor.sh",
    "mempal_precompact_hook_cursor.sh",
    "mempal_wake_hook_cursor.sh",
    "cursor_upload_hook.py",
    "upload_hook.py",
)
_LEGACY_SAGITTARIUS_MARKERS = (
    "mempal_save_hook_sagittarius.sh",
    "mempal_precompress_hook_sagittarius.sh",
    "mempal_session_end_hook_sagittarius.sh",
    "mempal_drain_hook_sagittarius.sh",
    "mempal_session_end_hook.sh",
    "mempal-autosave.sh",
    "upload_hook.py",
)
_LEGACY_CLAUDE_MARKERS = (
    "mempal_save_hook.sh",
    "mempal_precompact_hook.sh",
    "mempal_session_end_hook.sh",
    "mempal-stop-hook.sh",
    "mempal-precompact-hook.sh",
    "mempal-session-end-hook.sh",
    "upload_hook.py",
)


def _cmd_matches_any(command: str, markers: Tuple[str, ...]) -> bool:
    return any(marker in command for marker in markers)


def _build_command(
    script: Path,
    *,
    harness: str,
    config_file: Optional[str] = None,
    event: Optional[str] = None,
    wake: bool = False,
    drain: bool = False,
) -> str:
    parts = ["python3", shlex.quote(str(script))]
    if wake:
        parts.append("--wake")
    elif drain:
        parts.append("--drain")
    parts.extend(["--harness", harness])
    if event:
        parts.extend(["--event", event])
    if config_file and not wake:
        resolved_cfg = os.path.abspath(os.path.expanduser(config_file))
        parts.extend(["--config", shlex.quote(resolved_cfg)])
    return " ".join(parts)


def _write_json_with_backup(path: Path, document: Dict[str, Any], dry_run: bool) -> str:
    rendered = json.dumps(document, indent=2) + "\n"
    if dry_run:
        return f"DRY-RUN would write {path}:\n{rendered}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copyfile(path, f"{path}.bak-{int(time.time())}")
    path.write_text(rendered, encoding="utf-8")
    return f"updated: {path}"


def _install_antigravity(
    script: Path,
    config_file: Optional[str],
    *,
    keep_local: bool,
    dry_run: bool,
    uninstall: bool,
) -> str:
    plugin_dir = Path("~/.gemini/config/plugins/mempalace").expanduser()
    hooks_path = plugin_dir / "hooks.json"
    document: Dict[str, Any] = {}
    if hooks_path.exists():
        document = json.loads(hooks_path.read_text(encoding="utf-8"))

    if uninstall:
        for key in list(document.keys()):
            val = document.get(key)
            if isinstance(val, dict) and any(
                "upload_hook.py" in str(entry.get("command", ""))
                for entries in val.values()
                if isinstance(entries, list)
                for entry in entries
                if isinstance(entry, dict)
            ):
                document.pop(key, None)
        return _write_json_with_backup(hooks_path, document, dry_run)

    save_cmd = _build_command(script, harness="antigravity", config_file=config_file)
    wake_cmd = _build_command(script, harness="antigravity", wake=True)

    if not keep_local:
        document["mempalace-save"] = {
            "Stop": [{"type": "command", "command": save_cmd, "timeout": 30}]
        }
        document["mempalace-wake"] = {
            "PreInvocation": [{"type": "command", "command": wake_cmd, "timeout": 5}]
        }
    else:
        document["mempalace-cloudflare-save"] = {
            "Stop": [{"type": "command", "command": save_cmd, "timeout": 30}]
        }

    return _write_json_with_backup(hooks_path, document, dry_run)


def _install_grok_or_cursor(
    script: Path,
    config_file: Optional[str],
    *,
    hooks_path: Path,
    keep_local: bool,
    dry_run: bool,
    uninstall: bool,
) -> str:
    document: Dict[str, Any] = {"version": 1, "hooks": {}}
    if hooks_path.exists():
        document = json.loads(hooks_path.read_text(encoding="utf-8"))
    hooks = document.setdefault("hooks", {})

    markers = ("upload_hook.py",) if (uninstall or keep_local) else _LEGACY_CURSOR_MARKERS
    for ev in ("stop", "preCompact", "sessionStart"):
        existing = hooks.get(ev)
        if isinstance(existing, list):
            hooks[ev] = [
                e
                for e in existing
                if not (
                    isinstance(e, dict) and _cmd_matches_any(str(e.get("command", "")), markers)
                )
            ]

    if not uninstall:
        stop_cmd = _build_command(script, harness="grok", config_file=config_file)
        pre_cmd = _build_command(
            script, harness="grok", event="preCompact", config_file=config_file
        )
        wake_cmd = _build_command(script, harness="grok", wake=True)
        hooks.setdefault("stop", []).append({"command": stop_cmd})
        hooks.setdefault("preCompact", []).append({"command": pre_cmd})
        if not keep_local:
            hooks.setdefault("sessionStart", []).append({"command": wake_cmd})

    return _write_json_with_backup(hooks_path, document, dry_run)


def _filter_nested_hook_groups(groups: List[Any], markers: Tuple[str, ...]) -> List[Any]:
    cleaned: List[Any] = []
    for group in groups:
        if not isinstance(group, dict):
            cleaned.append(group)
            continue
        inner = group.get("hooks")
        if not isinstance(inner, list):
            cleaned.append(group)
            continue
        kept = [
            h
            for h in inner
            if not (isinstance(h, dict) and _cmd_matches_any(str(h.get("command", "")), markers))
        ]
        if kept:
            new_group = dict(group)
            new_group["hooks"] = kept
            cleaned.append(new_group)
    return cleaned


def _install_sagittarius(
    script: Path,
    config_file: Optional[str],
    *,
    settings_path: Path,
    keep_local: bool,
    dry_run: bool,
    uninstall: bool,
) -> str:
    document: Dict[str, Any] = {}
    if settings_path.exists():
        document = json.loads(settings_path.read_text(encoding="utf-8"))
    hooks = document.setdefault("hooks", {})

    markers = ("upload_hook.py",) if (uninstall or keep_local) else _LEGACY_SAGITTARIUS_MARKERS
    for ev in ("AfterAgent", "PreCompress", "SessionEnd", "SessionStart"):
        if isinstance(hooks.get(ev), list):
            hooks[ev] = _filter_nested_hook_groups(hooks[ev], markers)

    if not uninstall:
        specs = [
            (
                "AfterAgent",
                "mempalace-cf-autosave",
                _build_command(
                    script, harness="sagittarius", event="AfterAgent", config_file=config_file
                ),
                5,
            ),
            (
                "PreCompress",
                "mempalace-cf-precompress",
                _build_command(
                    script, harness="sagittarius", event="PreCompress", config_file=config_file
                ),
                5,
            ),
            (
                "SessionEnd",
                "mempalace-cf-session-end",
                _build_command(
                    script, harness="sagittarius", event="SessionEnd", config_file=config_file
                ),
                5,
            ),
            (
                "SessionStart",
                "mempalace-cf-drain",
                _build_command(script, harness="sagittarius", drain=True, config_file=config_file),
                5,
            ),
        ]
        for ev, name, cmd, timeout in specs:
            hooks.setdefault(ev, []).append(
                {
                    "hooks": [
                        {
                            "type": "command",
                            "name": name,
                            "command": cmd,
                            "timeout": timeout,
                        }
                    ]
                }
            )

    return _write_json_with_backup(settings_path, document, dry_run)


def _install_claude(
    script: Path,
    config_file: Optional[str],
    *,
    settings_path: Path,
    keep_local: bool,
    dry_run: bool,
    uninstall: bool,
) -> str:
    document: Dict[str, Any] = {}
    if settings_path.exists():
        document = json.loads(settings_path.read_text(encoding="utf-8"))
    hooks = document.setdefault("hooks", {})

    markers = ("upload_hook.py",) if (uninstall or keep_local) else _LEGACY_CLAUDE_MARKERS
    for ev in ("Stop", "PreCompact", "SessionEnd"):
        if isinstance(hooks.get(ev), list):
            hooks[ev] = _filter_nested_hook_groups(hooks[ev], markers)

    if not uninstall:
        stop_cmd = _build_command(script, harness="claude", event="Stop", config_file=config_file)
        pre_cmd = _build_command(
            script, harness="claude", event="PreCompact", config_file=config_file
        )
        end_cmd = _build_command(
            script, harness="claude", event="SessionEnd", config_file=config_file
        )
        hooks.setdefault("Stop", []).append(
            {"matcher": "*", "hooks": [{"type": "command", "command": stop_cmd, "timeout": 10}]}
        )
        hooks.setdefault("PreCompact", []).append(
            {"hooks": [{"type": "command", "command": pre_cmd, "timeout": 10}]}
        )
        hooks.setdefault("SessionEnd", []).append(
            {"hooks": [{"type": "command", "command": end_cmd, "timeout": 5}]}
        )

    return _write_json_with_backup(settings_path, document, dry_run)


def install_harnesses(
    harness: str,
    config_file: Optional[str] = None,
    *,
    keep_local: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    target_dir: Optional[str] = None,
    grok_hooks_path: Optional[str] = None,
) -> List[str]:
    """Install or uninstall Cloudflare hooks for one harness or all harnesses."""
    targets = list(ALL_INSTALL_HARNESSES) if harness == "all" else [harness]
    source = Path(__file__).resolve()
    destination = Path("~/.mempalace/hooks/cloudflare/upload_hook.py").expanduser()

    reports: List[str] = []
    if not uninstall and not dry_run:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source != destination.resolve():
            shutil.copyfile(source, destination)
        destination.chmod(0o755)
        reports.append(f"installed script: {destination}")

    for item in targets:
        if item == "antigravity":
            reports.append(
                _install_antigravity(
                    destination,
                    config_file,
                    keep_local=keep_local,
                    dry_run=dry_run,
                    uninstall=uninstall,
                )
            )
        elif item in ("grok", "cursor"):
            cursor_hooks = (
                Path(grok_hooks_path).expanduser()
                if grok_hooks_path
                else Path("~/.cursor/hooks.json").expanduser()
            )
            reports.append(
                _install_grok_or_cursor(
                    destination,
                    config_file,
                    hooks_path=cursor_hooks,
                    keep_local=keep_local,
                    dry_run=dry_run,
                    uninstall=uninstall,
                )
            )
            grok_native = Path("~/.grok/hooks.json").expanduser()
            if not grok_hooks_path and grok_native.exists():
                reports.append(
                    _install_grok_or_cursor(
                        destination,
                        config_file,
                        hooks_path=grok_native,
                        keep_local=keep_local,
                        dry_run=dry_run,
                        uninstall=uninstall,
                    )
                )
        elif item == "sagittarius":
            sag_path = (
                Path(target_dir).expanduser() / ".sagittarius" / "settings.json"
                if target_dir
                else Path("~/.sagittarius/settings.json").expanduser()
            )
            reports.append(
                _install_sagittarius(
                    destination,
                    config_file,
                    settings_path=sag_path,
                    keep_local=keep_local,
                    dry_run=dry_run,
                    uninstall=uninstall,
                )
            )
        elif item == "claude":
            claude_path = (
                Path(target_dir).expanduser() / ".claude" / "settings.local.json"
                if target_dir
                else Path("~/.claude/settings.json").expanduser()
            )
            reports.append(
                _install_claude(
                    destination,
                    config_file,
                    settings_path=claude_path,
                    keep_local=keep_local,
                    dry_run=dry_run,
                    uninstall=uninstall,
                )
            )
        else:
            raise ValueError(f"unsupported harness: {item}")

    return reports


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--harness",
        default="grok",
        choices=SUPPORTED_HARNESSES + ("all",),
        help="Target harness (or 'all' for --install/--uninstall)",
    )
    parser.add_argument("--event", help="Hook event name (e.g. PreCompress, SessionEnd)")
    parser.add_argument("--config", help="config.json holding the cloudflare_* keys")
    parser.add_argument("--wake", action="store_true", help="Emit Cloudflare-safe wake context")
    parser.add_argument("--drain", action="store_true", help="Spawn background retry spool drain")
    parser.add_argument("--drain-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--install", action="store_true", help="Install Cloudflare hooks")
    parser.add_argument("--uninstall", action="store_true", help="Remove Cloudflare hooks")
    parser.add_argument(
        "--keep-local",
        action="store_true",
        help="Keep legacy local ChromaDB hooks alongside Cloudflare hooks",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview install/uninstall edits")
    parser.add_argument("--target", help="Project root for project-scoped Sagittarius/Claude hooks")
    parser.add_argument("--grok-hooks-path", help="Override path to Grok/Cursor hooks.json")
    parser.add_argument(
        "--worker",
        nargs=5,
        metavar=("HARNESS", "CONV", "TRANSCRIPT", "WING", "DELAY"),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    if args.config:
        os.environ["MEMPAL_CF_CONFIG"] = args.config

    if args.worker:
        harness, conv, transcript, wing, delay = args.worker
        run_worker(harness, conv, transcript, wing, float(delay))
        return 0

    if args.drain_worker:
        drain_spool(os.environ.get("MEMPAL_CF_CONFIG") or None)
        return 0

    if args.install or args.uninstall:
        for line in install_harnesses(
            args.harness,
            config_file=args.config,
            keep_local=args.keep_local,
            dry_run=args.dry_run,
            uninstall=args.uninstall,
            target_dir=args.target,
            grok_hooks_path=args.grok_hooks_path,
        ):
            print(line)
        return 0

    if args.harness == "all":
        print("{}")
        return 0

    if args.wake:
        try:
            payload = handle_wake_event(sys.stdin.read(), args.harness)
            # Antigravity guard: never emit a 'decision' field from PreInvocation.
            if args.harness == "antigravity" and "decision" in payload:
                payload = {}
            print(json.dumps(payload))
        except Exception:
            log_exception(f"wake hook failed ({args.harness})")
            print("{}")
        return 0

    if args.drain:
        try:
            _ = sys.stdin.read()
            if (
                not is_hook_disabled(os.environ.get("MEMPAL_CF_CONFIG") or None)
                and SPOOL_PATH.is_file()
                and SPOOL_PATH.stat().st_size > 0
            ):
                spawn_drain()
        except Exception:
            log_exception(f"drain hook failed ({args.harness})")
        print("{}")
        return 0

    try:
        handle_hook_event(sys.stdin.read(), args.harness, event=args.event)
    except Exception:
        log_exception(f"hook event failed ({args.harness})")
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
