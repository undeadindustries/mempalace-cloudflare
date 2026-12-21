"""Parse and chunk agent transcripts inside the Worker.

Why this exists: clients (laptops, desktops, and remote servers running
Antigravity, Sagittarius, Grok Build / Cursor, or Claude Code) should not need
a local MemPalace install to capture sessions into the shared palace. They
either POST pre-extracted verbatim prose messages or raw JSONL to
``/api/transcripts``, and the Worker chunks and files them idempotently.

The Worker bundles only ``mempalace/cloudflare/``, so the small amount of
upstream parsing/chunking logic needed here is copied, the same way ID hashing
and ranking are (AGENTS.md decision 7).

Deliberate differences from the local miner, all in the direction of keeping
more of the user's exact words:

* No spellcheck pass: the local miner rewrites user text, this never does.
* Tool calls, tool results, and thinking traces are dropped. Only verbatim
  prose the user and the assistant actually wrote is filed.
* One fixed room per harness (``HARNESS_ROOMS``) instead of keyword-guessed
  rooms, so a drawer id never depends on a heuristic that could change.

All functions are pure: no I/O, no clock, no bindings.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

TRANSCRIPT_ROOM = "cursor-sessions"
HARNESS_ROOMS: Dict[str, str] = {
    "cursor": TRANSCRIPT_ROOM,
    "grok": TRANSCRIPT_ROOM,
    "antigravity": "antigravity-sessions",
    "sagittarius": "sagittarius-sessions",
    "claude": "claude-sessions",
}
SUPPORTED_HARNESSES = frozenset(HARNESS_ROOMS.keys())

CHUNK_CHARS = 800  # matches convo_miner.CHUNK_SIZE so drawers look alike
MIN_CHUNK_CHARS = 30  # matches convo_miner.MIN_CHUNK_SIZE: below this is noise
MAX_WING_CHARS = 64  # Vectorize metadata values are truncated at 64 chars

_ROLES = frozenset({"user", "assistant"})
_CLAUDE_CODE_RECORD_TYPES = frozenset({"user", "assistant", "human"})
_SKIP_RECORD_TYPES = frozenset({"turn_ended"})

# Blocks Cursor / Grok Build injects into user messages around <user_query>.
_INJECTED_TAGS = (
    "system_reminder",
    "timestamp",
    "manually_attached_skills",
    "dynamic_tool_catalog",
    "hooks_context",
    "attached_files",
    "system_notification",
)
_INJECTED_TAG_RES = [re.compile(rf"<{tag}(?:\s[^>]*)?>[\s\S]*?</{tag}>") for tag in _INJECTED_TAGS]
_USER_QUERY_RE = re.compile(r"<user_query(?:\s[^>]*)?>([\s\S]*?)</user_query>")

# Line-anchored Claude Code noise tags (mirrors mempalace/normalize.py).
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

_WING_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_. -]*$")

Message = Tuple[str, str]


def validate_wing(wing: object) -> Optional[str]:
    """Return an error phrase when ``wing`` is not safe to use in ids, else None."""
    if not isinstance(wing, str) or not wing:
        return "wing must be a non-empty string"
    if len(wing) > MAX_WING_CHARS:
        return f"wing is longer than {MAX_WING_CHARS} characters"
    if not _WING_RE.match(wing):
        return "wing may only contain letters, digits, underscore, dot, space and hyphen"
    return None


def validate_harness(harness: object) -> Optional[str]:
    """Return an error phrase when ``harness`` is unsupported, else None."""
    if harness is None:
        return None
    if not isinstance(harness, str) or harness not in SUPPORTED_HARNESSES:
        allowed = ", ".join(sorted(SUPPORTED_HARNESSES))
        return f"harness must be one of: {allowed}"
    return None


def resolve_harness_room(harness: Optional[str]) -> str:
    """Map a harness name to its canonical session room."""
    if harness and harness in HARNESS_ROOMS:
        return HARNESS_ROOMS[harness]
    return TRANSCRIPT_ROOM


def _strip_cursor_noise(text: str) -> str:
    """Drop Cursor-injected blocks and unwrap ``<user_query>``; inner text is verbatim."""
    for pattern in _INJECTED_TAG_RES:
        text = pattern.sub("", text)
    queries = [part.strip() for part in _USER_QUERY_RE.findall(text) if part.strip()]
    if queries:
        text = "\n".join(queries)
    return text.strip()


def _strip_claude_noise(text: str) -> str:
    """Drop line-anchored Claude Code system tags and hook boilerplate."""
    for pattern in _CLAUDE_NOISE_TAG_RES:
        text = pattern.sub("", text)
    for pattern in _CLAUDE_NOISE_LINE_RES:
        text = pattern.sub("", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def _message_text(content: Any) -> str:
    """Join the prose (``text``) blocks of one message, ignoring tool blocks."""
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


def _append_message(messages: List[Message], role: str, body: str) -> None:
    """Append a message, merging consecutive assistant turns with a newline."""
    if not body:
        return
    if role == "user":
        messages.append(("user", body))
    elif messages and messages[-1][0] == "assistant":
        previous_role, previous_body = messages[-1]
        messages[-1] = (previous_role, f"{previous_body}\n{body}")
    else:
        messages.append(("assistant", body))


def parse_cursor_jsonl(text: str) -> List[Message]:
    """Turn a Cursor / Grok Build agent transcript into ``[(role, text), ...]``.

    Returns an empty list when the input is not Cursor-shaped. Claude Code
    records use a top-level ``type`` of user/assistant/human, so seeing one
    means this is the wrong parser and nothing should be filed from it.
    """
    messages: List[Message] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        record_type = entry.get("type", "")
        if record_type in _CLAUDE_CODE_RECORD_TYPES:
            return []
        if record_type in _SKIP_RECORD_TYPES:
            continue
        role = entry.get("role")
        message = entry.get("message")
        if role not in _ROLES or not isinstance(message, dict):
            continue
        body = _message_text(message.get("content", ""))
        if body:
            body = _strip_cursor_noise(body)
        _append_message(messages, role, body)
    return messages


def parse_antigravity_jsonl(text: str) -> List[Message]:
    """Turn an Antigravity ``transcript.jsonl`` into ``[(role, text), ...]``.

    Antigravity writes step records with ``source`` and ``type``:
    - ``USER_EXPLICIT`` / ``USER_INPUT`` carries user prose in ``content``.
    - ``MODEL`` / ``PLANNER_RESPONSE`` carries assistant prose in ``content``
      (skipping ``thinking`` and ``tool_calls``).
    - ``MODEL`` / ``GENERIC`` (tool outputs) and ``SYSTEM`` / ``*`` are skipped.
    """
    messages: List[Message] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        source = entry.get("source")
        step_type = entry.get("type")
        if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
            content = entry.get("content")
            if isinstance(content, str):
                _append_message(messages, "user", content.strip())
        elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
            content = entry.get("content")
            if isinstance(content, str):
                _append_message(messages, "assistant", content.strip())
    return messages


def parse_sagittarius_jsonl(text: str) -> List[Message]:
    """Turn a Sagittarius ``session-*.jsonl`` into ``[(role, text), ...]``.

    Requires the leading session header (``sessionId`` with ``kind`` or
    ``projectHash``). Extracts ``text`` blocks from ``user`` and ``gemini``
    records, skipping ``$set`` metadata updates and ``functionCall`` /
    ``functionResponse`` tool traffic.
    """
    messages: List[Message] = []
    has_session_header = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if "sessionId" in entry and ("kind" in entry or "projectHash" in entry):
            has_session_header = True
            continue
        if not has_session_header:
            continue
        record_type = entry.get("type", "")
        if record_type not in ("user", "gemini"):
            continue
        content_blocks = entry.get("content")
        if not isinstance(content_blocks, list):
            continue
        parts = []
        for block in content_blocks:
            if not isinstance(block, dict):
                continue
            part = block.get("text")
            if isinstance(part, str) and part.strip():
                parts.append(part.strip())
        if not parts:
            continue
        role = "user" if record_type == "user" else "assistant"
        _append_message(messages, role, "\n".join(parts))
    return messages if has_session_header else []


def parse_claude_code_jsonl(text: str) -> List[Message]:
    """Turn a Claude Code session JSONL into ``[(role, text), ...]``.

    Skips tool-result-only user records and tool_use/thinking blocks; strips
    line-anchored Claude Code system tags while keeping user/assistant prose
    verbatim.
    """
    messages: List[Message] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        record_type = entry.get("type", "")
        if record_type not in _CLAUDE_CODE_RECORD_TYPES:
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if record_type in ("human", "user"):
            if isinstance(content, list) and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue
            body = _message_text(content)
            if body:
                body = _strip_claude_noise(body)
            _append_message(messages, "user", body)
        elif record_type == "assistant":
            body = _message_text(content)
            if body:
                body = _strip_claude_noise(body)
            _append_message(messages, "assistant", body)
    return messages


def parse_transcript(text: str, harness: Optional[str] = None) -> List[Message]:
    """Parse raw transcript text using an explicit harness or auto-detection."""
    if harness in ("cursor", "grok"):
        return parse_cursor_jsonl(text)
    if harness == "antigravity":
        return parse_antigravity_jsonl(text)
    if harness == "sagittarius":
        return parse_sagittarius_jsonl(text)
    if harness == "claude":
        return parse_claude_code_jsonl(text)

    for parser in (
        parse_cursor_jsonl,
        parse_sagittarius_jsonl,
        parse_antigravity_jsonl,
        parse_claude_code_jsonl,
    ):
        parsed = parser(text)
        if parsed:
            return parsed
    return []


def normalize_messages(raw_messages: object) -> Tuple[List[Message], Optional[str]]:
    """Validate and normalize pre-extracted verbatim ``messages`` from a hook.

    Accepts a list of ``{"role": "user"|"assistant", "text": "..."}`` objects
    or ``[role, text]`` pairs. Returns ``(messages, error)``.
    """
    if not isinstance(raw_messages, list):
        return [], "messages must be a list"
    messages: List[Message] = []
    for index, item in enumerate(raw_messages):
        if isinstance(item, dict):
            role = item.get("role")
            body = item.get("text")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            role, body = item[0], item[1]
        else:
            return [], f"messages[{index}] must be a {{role, text}} object or [role, text] pair"
        if role not in _ROLES:
            return [], f"messages[{index}].role must be 'user' or 'assistant'"
        if not isinstance(body, str):
            return [], f"messages[{index}].text must be a string"
        stripped = body.strip()
        if stripped:
            _append_message(messages, role, stripped)
    return messages, None


def _emit_bounded(chunks: List[str], content: str) -> None:
    """Append ``content`` in slices of at most CHUNK_CHARS, dropping only noise.

    The floor gates the whole exchange, never a slice, so a short trailing
    remainder of a long reply is kept instead of silently lost.
    """
    if len(content.strip()) <= MIN_CHUNK_CHARS:
        return
    for start in range(0, len(content), CHUNK_CHARS):
        chunks.append(content[start : start + CHUNK_CHARS])


def chunk_messages(messages: List[Message]) -> List[str]:
    """Chunk by exchange: one user turn plus the assistant reply that follows it."""
    chunks: List[str] = []
    index = 0
    while index < len(messages):
        role, body = messages[index]
        if role == "user":
            content = f"> {body}"
            if index + 1 < len(messages) and messages[index + 1][0] == "assistant":
                content = f"{content}\n{messages[index + 1][1]}"
                index += 1
            _emit_bounded(chunks, content)
        else:
            _emit_bounded(chunks, body)
        index += 1
    return chunks


def make_chunk_id(
    wing: str,
    source_file: str,
    chunk_index: int,
    content: str,
    room: str = TRANSCRIPT_ROOM,
) -> str:
    """Stable drawer id: same transcript position and words always give the same id.

    The room is left out of the hash on purpose so the hash survives a future
    change of room naming. Length-prefixing keeps field boundaries unambiguous.
    """
    key = "".join(
        f"{len(part)}:{part}" for part in (wing, source_file, str(chunk_index), content)
    ).encode("utf-8")
    return f"drawer_{wing}_{room}_{hashlib.sha256(key).hexdigest()[:24]}"


def build_drawers_from_messages(
    wing: str,
    source_file: str,
    messages: List[Message],
    *,
    harness: Optional[str] = None,
    room: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return drawer dicts from pre-parsed verbatim ``[(role, text), ...]``."""
    target_room = room or resolve_harness_room(harness)
    ingest_tag = (
        f"{harness}-transcript-upload"
        if harness and harness != "cursor"
        else "cursor-transcript-upload"
    )
    chunks = chunk_messages(messages)
    return [
        {
            "id": make_chunk_id(wing, source_file, index, content, room=target_room),
            "wing": wing,
            "room": target_room,
            "content": content,
            "source_file": source_file,
            "metadata": {"chunk_index": index, "ingest": ingest_tag},
        }
        for index, content in enumerate(chunks)
    ]


def build_drawers(
    wing: str,
    source_file: str,
    transcript: str,
    *,
    harness: Optional[str] = None,
    room: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return drawer dicts (id, wing, room, content, source_file, metadata) for a transcript.

    Transcripts are append-only, so earlier exchanges keep their index and
    therefore their id on every re-upload; only new exchanges produce new ids.
    """
    messages = parse_transcript(transcript, harness=harness)
    return build_drawers_from_messages(
        wing,
        source_file,
        messages,
        harness=harness,
        room=room,
    )
