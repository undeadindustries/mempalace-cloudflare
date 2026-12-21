"""Tests for the Worker-side Cursor transcript parser and chunker."""

import json

import pytest

from mempalace.cloudflare import transcripts as tr


def _line(role: str, text: str) -> str:
    return json.dumps({"role": role, "message": {"content": [{"type": "text", "text": text}]}})


def _jsonl(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def test_parse_unwraps_user_query_and_keeps_words_verbatim():
    text = _jsonl(
        _line("user", "<user_query>\nfix the  login bug,  please\n</user_query>"),
        _line("assistant", "Looking at `auth.py` now."),
    )
    assert tr.parse_cursor_jsonl(text) == [
        ("user", "fix the  login bug,  please"),
        ("assistant", "Looking at `auth.py` now."),
    ]


def test_parse_drops_injected_blocks_and_tool_blocks():
    user = (
        "<system_reminder>secret harness text</system_reminder>"
        "<user_query>real question</user_query>"
        "<timestamp>Friday</timestamp>"
    )
    assistant_blocks = {
        "role": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "answer part one"},
                {"type": "tool_use", "name": "Shell", "input": {"command": "ls"}},
                {"type": "text", "text": "answer part two"},
            ]
        },
    }
    text = _jsonl(_line("user", user), json.dumps(assistant_blocks))
    assert tr.parse_cursor_jsonl(text) == [
        ("user", "real question"),
        ("assistant", "answer part one\nanswer part two"),
    ]


def test_parse_merges_consecutive_assistant_messages_and_skips_noise_lines():
    text = _jsonl(
        _line("user", "<user_query>q</user_query>"),
        "not json at all",
        json.dumps({"type": "turn_ended"}),
        _line("assistant", "first"),
        _line("assistant", "second"),
    )
    assert tr.parse_cursor_jsonl(text) == [("user", "q"), ("assistant", "first\nsecond")]


def test_parse_rejects_claude_code_shaped_records():
    text = _jsonl(json.dumps({"type": "user", "message": {"content": "hi"}}))
    assert tr.parse_cursor_jsonl(text) == []


def test_chunks_pair_each_user_turn_with_its_reply():
    chunks = tr.chunk_messages(
        [
            ("user", "first question about the deployment"),
            ("assistant", "first answer with enough words to pass the floor"),
            ("user", "second question about rollback"),
            ("assistant", "second answer, also long enough to be kept"),
        ]
    )
    assert chunks == [
        "> first question about the deployment\nfirst answer with enough words to pass the floor",
        "> second question about rollback\nsecond answer, also long enough to be kept",
    ]


def test_chunks_split_long_reply_without_losing_a_character():
    reply = "x" * (tr.CHUNK_CHARS * 2 + 50)
    chunks = tr.chunk_messages([("user", "a question long enough to count"), ("assistant", reply)])
    assert len(chunks) == 3
    assert all(len(c) <= tr.CHUNK_CHARS for c in chunks)
    assert "".join(chunks) == "> a question long enough to count\n" + reply


def test_chunks_drop_exchanges_at_or_below_the_noise_floor():
    assert tr.chunk_messages([("user", "ok"), ("assistant", "k")]) == []


def test_chunks_keep_assistant_text_before_first_user_turn():
    chunks = tr.chunk_messages([("assistant", "a leading assistant message that is long enough")])
    assert chunks == ["a leading assistant message that is long enough"]


def test_build_drawers_ids_are_stable_and_scoped_to_source_and_position():
    transcript = _jsonl(
        _line("user", "<user_query>a question that is long enough</user_query>"),
        _line("assistant", "an answer that is long enough to keep"),
    )
    first = tr.build_drawers("proj", "/a/t.jsonl", transcript)
    again = tr.build_drawers("proj", "/a/t.jsonl", transcript)
    other = tr.build_drawers("proj", "/b/t.jsonl", transcript)

    assert [d["id"] for d in first] == [d["id"] for d in again]
    assert first[0]["id"] != other[0]["id"]
    assert first[0]["id"].startswith(f"drawer_proj_{tr.TRANSCRIPT_ROOM}_")
    assert first[0]["wing"] == "proj"
    assert first[0]["room"] == tr.TRANSCRIPT_ROOM
    assert first[0]["source_file"] == "/a/t.jsonl"
    assert first[0]["metadata"]["chunk_index"] == 0


def test_build_drawers_earlier_ids_survive_appended_turns():
    base = [
        _line("user", "<user_query>question number one is here</user_query>"),
        _line("assistant", "answer number one is here too"),
    ]
    extended = base + [
        _line("user", "<user_query>question number two is here</user_query>"),
        _line("assistant", "answer number two is here too"),
    ]
    before = tr.build_drawers("p", "s", _jsonl(*base))
    after = tr.build_drawers("p", "s", _jsonl(*extended))
    assert after[0]["id"] == before[0]["id"]
    assert len(after) == 2


@pytest.mark.parametrize("wing", ["", " ", "a" * 65, "bad/wing", "x\ny"])
def test_validate_wing_rejects_unsafe_names(wing):
    assert tr.validate_wing(wing) is not None


def test_validate_wing_accepts_normal_slug():
    assert tr.validate_wing("mempalace_cloudflare") is None


def test_parse_antigravity_jsonl_keeps_verbatim_prose_and_drops_tool_and_thinking_noise():
    text = _jsonl(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "Why is macOS running out of memory?",
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "thinking": "internal chain of thought that should not be filed",
                "tool_calls": [{"name": "run_command", "args": {"cmd": "ps"}}],
            }
        ),
        json.dumps(
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "content": "32 MB of raw tool stdout",
            }
        ),
        json.dumps(
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": "system boilerplate",
            }
        ),
        json.dumps(
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "thinking": "more hidden thoughts",
                "content": "Found it: the Antigravity hook mines dirname.",
            }
        ),
        json.dumps(
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Fix it by passing the single transcript file.",
            }
        ),
    )
    assert tr.parse_antigravity_jsonl(text) == [
        ("user", "Why is macOS running out of memory?"),
        (
            "assistant",
            "Found it: the Antigravity hook mines dirname.\n"
            "Fix it by passing the single transcript file.",
        ),
    ]
    assert tr.parse_transcript(text) == tr.parse_antigravity_jsonl(text)


def test_parse_sagittarius_jsonl_requires_header_and_drops_tool_traffic():
    text = _jsonl(
        json.dumps({"sessionId": "sag-1", "projectHash": "abc", "kind": "main"}),
        json.dumps({"$set": {"model": "gemini-4-neon"}}),
        json.dumps({"type": "user", "content": [{"text": "Check the Worker routes"}]}),
        json.dumps(
            {
                "type": "gemini",
                "content": [
                    {"functionCall": {"name": "read_file", "args": {}}},
                    {"text": "Reading entrypoint.py now."},
                ],
            }
        ),
        json.dumps(
            {
                "type": "user",
                "content": [{"functionResponse": {"name": "read_file", "response": {}}}],
            }
        ),
        json.dumps({"type": "gemini", "content": [{"text": "All 25 tools are registered."}]}),
    )
    assert tr.parse_sagittarius_jsonl(text) == [
        ("user", "Check the Worker routes"),
        ("assistant", "Reading entrypoint.py now.\nAll 25 tools are registered."),
    ]
    assert tr.parse_transcript(text) == tr.parse_sagittarius_jsonl(text)

    no_header = _jsonl(json.dumps({"type": "user", "content": [{"text": "orphan"}]}))
    assert tr.parse_sagittarius_jsonl(no_header) == []


def test_parse_claude_code_jsonl_skips_tool_results_and_strips_system_tags():
    text = _jsonl(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": "<system-reminder>hidden</system-reminder>\nFix the hook bug"
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                        {"type": "text", "text": "Checking hooks/mempal_save_hook.sh."},
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "raw"}]
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "Done."}]},
            }
        ),
    )
    assert tr.parse_claude_code_jsonl(text) == [
        ("user", "Fix the hook bug"),
        ("assistant", "Checking hooks/mempal_save_hook.sh.\nDone."),
    ]
    assert tr.parse_transcript(text) == tr.parse_claude_code_jsonl(text)


def test_grok_harness_keeps_cursor_drawer_ids_byte_identical():
    transcript = _jsonl(
        _line("user", "<user_query>a question that is long enough</user_query>"),
        _line("assistant", "an answer that is long enough to keep"),
    )
    legacy = tr.build_drawers("proj", "/a/t.jsonl", transcript)
    grok = tr.build_drawers("proj", "/a/t.jsonl", transcript, harness="grok")
    from_msgs = tr.build_drawers_from_messages(
        "proj",
        "/a/t.jsonl",
        tr.parse_cursor_jsonl(transcript),
        harness="grok",
    )
    assert [d["id"] for d in grok] == [d["id"] for d in legacy]
    assert [d["id"] for d in from_msgs] == [d["id"] for d in legacy]
    assert grok[0]["room"] == "cursor-sessions"


def test_harness_rooms_and_normalize_messages():
    msgs, err = tr.normalize_messages(
        [
            {"role": "user", "text": "a question long enough to survive"},
            ["assistant", "first assistant sentence long enough"],
            {"role": "assistant", "text": "second assistant sentence"},
        ]
    )
    assert err is None
    assert len(msgs) == 2
    drawers = tr.build_drawers_from_messages("proj", "/a/t.jsonl", msgs, harness="antigravity")
    assert drawers[0]["room"] == "antigravity-sessions"
    assert drawers[0]["id"].startswith("drawer_proj_antigravity-sessions_")
    assert drawers[0]["metadata"]["ingest"] == "antigravity-transcript-upload"

    _, bad = tr.normalize_messages([{"role": "system", "text": "nope"}])
    assert bad is not None

