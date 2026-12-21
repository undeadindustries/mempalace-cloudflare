"""Tests for hooks/cloudflare/upload_hook.py across Antigravity, Sagittarius, Grok, and Claude."""

import importlib.util
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HOOK_PATH = Path(__file__).resolve().parent.parent / "hooks" / "cloudflare" / "upload_hook.py"


@pytest.fixture
def hook(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cf_upload_hook", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(module, "LOG_PATH", tmp_path / "state" / "cloudflare_upload.log")
    monkeypatch.setattr(module, "SPOOL_PATH", tmp_path / "state" / "cloudflare_unmined.spool")
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    for name in (
        "MEMPAL_DISABLE_HOOK",
        "MEMPALACE_CF_UPLOAD_DISABLED",
        "MEMPALACE_HOOKS_AUTO_SAVE",
        "MEMPAL_CF_WING",
        "MEMPAL_CF_UPLOAD_INTERVAL",
        "MEMPAL_CF_CONFIG",
        "MEMPALACE_CLOUDFLARE_URL",
        "MEMPALACE_CLOUDFLARE_TOKEN",
        "MEMPALACE_API_KEY",
        "CF_ACCESS_CLIENT_ID",
        "CF_ACCESS_CLIENT_SECRET",
        "MEMPALACE_CONFIG_DIR",
        "CURSOR_TRANSCRIPT_PATH",
        "CURSOR_PROJECT_DIR",
        "SAGITTARIUS_CWD",
        "SAGITTARIUS_PROJECT_DIR",
        "CLAUDE_PROJECT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    return module


class _Stub:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers["Content-Length"])
                stub.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(self.rfile.read(length)),
                    }
                )
                status, payload = stub.replies.pop(0)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    created = []

    def make(replies):
        item = _Stub(replies)
        created.append(item)
        return item

    yield make
    for item in created:
        item.close()


def _config(url, **extra):
    base = {"url": url, "token": "tok", "access_id": "", "access_secret": ""}
    base.update(extra)
    return base


def test_extract_antigravity_drops_giant_tool_and_thinking_dumps_preserving_prose(hook, tmp_path):
    t = tmp_path / "transcript.jsonl"
    lines = [
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "Why did Jetsam kill Python?",
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "thinking": "t" * 50_000,
                "tool_calls": [{"name": "shell", "args": {"cmd": "x" * 10_000}}],
            }
        ),
    ]
    # Add 100 heavy GENERIC tool output lines (~1 MB total)
    for i in range(100):
        lines.append(
            json.dumps(
                {
                    "step_index": i + 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "content": f"tool output {i} " + ("z" * 10_000),
                }
            )
        )
    lines.append(
        json.dumps(
            {
                "step_index": 200,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Because the hook mined dirname and hit an HNSW compactor loop.",
            }
        )
    )
    t.write_text("\n".join(lines) + "\n", encoding="utf-8")

    msgs = hook.extract_messages_from_file(str(t), "antigravity")
    assert msgs == [
        {"role": "user", "text": "Why did Jetsam kill Python?"},
        {
            "role": "assistant",
            "text": "Because the hook mined dirname and hit an HNSW compactor loop.",
        },
    ]
    # Extracted JSON payload is orders of magnitude smaller than the raw JSONL
    assert len(json.dumps(msgs)) < 500
    assert t.stat().st_size > 1_000_000


def test_extract_sagittarius_grok_and_claude_transcripts(hook, tmp_path):
    sag = tmp_path / "sag.jsonl"
    sag.write_text(
        "\n".join(
            [
                json.dumps({"sessionId": "s1", "kind": "main"}),
                json.dumps({"type": "user", "content": [{"text": "hello sag"}]}),
                json.dumps(
                    {
                        "type": "gemini",
                        "content": [
                            {"functionCall": {"name": "ls"}},
                            {"text": "hi from sag"},
                        ],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert hook.extract_messages_from_file(str(sag), "sagittarius") == [
        {"role": "user", "text": "hello sag"},
        {"role": "assistant", "text": "hi from sag"},
    ]

    grok = tmp_path / "grok.jsonl"
    grok.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "role": "user",
                        "message": {
                            "content": [
                                {"type": "text", "text": "<user_query>hello grok</user_query>"}
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "role": "assistant",
                        "message": {"content": [{"type": "text", "text": "hi from grok"}]},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert hook.extract_messages_from_file(str(grok), "grok") == [
        {"role": "user", "text": "hello grok"},
        {"role": "assistant", "text": "hi from grok"},
    ]

    claude = tmp_path / "claude.jsonl"
    claude.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "cwd": "/Users/u/src/my-app",
                        "message": {
                            "content": "<system-reminder>noise</system-reminder>\nhello claude"
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "hi from claude"}]},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert hook.extract_messages_from_file(str(claude), "claude") == [
        {"role": "user", "text": "hello claude"},
        {"role": "assistant", "text": "hi from claude"},
    ]
    assert hook.extract_cwd_from_claude_jsonl(str(claude)) == "/Users/u/src/my-app"


def test_upload_pagination_supports_over_50_rounds_and_aborts_on_no_progress(hook, stub, tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "long conversation trigger",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 60 rounds (exceeds old 50-round ceiling) succeeds when remaining decreases
    replies = [
        (
            200,
            {
                "stored": 100,
                "already_filed": i * 100,
                "parsed_chunks": 6000,
                "remaining": 5900 - i * 100,
            },
        )
        for i in range(60)
    ]
    server = stub(replies)
    totals = hook.upload_transcript(_config(server.url), "proj", str(t), harness="antigravity")
    assert totals["stored"] == 6000
    assert len(server.requests) == 60
    assert server.requests[0]["body"]["harness"] == "antigravity"
    assert "messages" in server.requests[0]["body"]
    assert "transcript" not in server.requests[0]["body"]

    # Stalled server (remaining does not decrease) aborts on round 2 instead of looping
    stalled = stub(
        [
            (200, {"stored": 0, "already_filed": 0, "parsed_chunks": 500, "remaining": 500}),
            (200, {"stored": 0, "already_filed": 0, "parsed_chunks": 500, "remaining": 500}),
        ]
    )
    with pytest.raises(RuntimeError, match="no progress"):
        hook.upload_transcript(_config(stalled.url), "proj", str(t), harness="antigravity")
    assert len(stalled.requests) == 2


def test_event_handling_for_all_four_harnesses(hook, tmp_path, monkeypatch):
    spawned = []
    monkeypatch.setattr(hook, "spawn_worker", lambda *args: spawned.append(args))

    t = tmp_path / "session.jsonl"
    t.write_text('{"cwd": "/Users/u/src/claude-proj"}\n', encoding="utf-8")

    # Antigravity: skipped when fullyIdle=False or terminationReason=error, spawns when idle
    hook.handle_hook_event(
        json.dumps(
            {
                "conversationId": "ag1",
                "transcriptPath": str(t),
                "workspacePaths": ["/Users/u/src/sagittarius"],
                "fullyIdle": False,
            }
        ),
        harness="antigravity",
        now=1000.0,
    )
    hook.handle_hook_event(
        json.dumps(
            {
                "conversationId": "ag1",
                "transcriptPath": str(t),
                "workspacePaths": ["/Users/u/src/sagittarius"],
                "fullyIdle": True,
                "terminationReason": "error",
            }
        ),
        harness="antigravity",
        now=1000.0,
    )
    assert spawned == []

    hook.handle_hook_event(
        json.dumps(
            {
                "conversationId": "ag1",
                "transcriptPath": str(t),
                "workspacePaths": ["/Users/u/src/sagittarius"],
                "fullyIdle": True,
                "terminationReason": "model_stop",
            }
        ),
        harness="antigravity",
        now=1000.0,
    )
    assert spawned[-1] == ("antigravity", "ag1", str(t), "sagittarius", 0.0)

    # Sagittarius: AfterAgent vs immediate SessionEnd
    hook.handle_hook_event(
        json.dumps(
            {
                "session_id": "sag1",
                "transcript_path": str(t),
                "cwd": "/Users/u/src/my-repo",
                "hook_event_name": "SessionEnd",
            }
        ),
        harness="sagittarius",
        event="SessionEnd",
        now=1000.0,
    )
    assert spawned[-1] == ("sagittarius", "sag1", str(t), "my_repo", 0.0)

    # Grok: loop_count > 0 ignored, loop_count == 0 spawns
    hook.handle_hook_event(
        json.dumps(
            {
                "conversation_id": "g1",
                "transcript_path": str(t),
                "workspace_roots": ["/Users/u/src/Grok-App"],
                "loop_count": 1,
            }
        ),
        harness="grok",
        now=1000.0,
    )
    assert len(spawned) == 2
    hook.handle_hook_event(
        json.dumps(
            {
                "conversation_id": "g1",
                "transcript_path": str(t),
                "workspace_roots": ["/Users/u/src/Grok-App"],
                "loop_count": 0,
            }
        ),
        harness="grok",
        now=1000.0,
    )
    assert spawned[-1] == ("grok", "g1", str(t), "grok_app", 0.0)

    # Claude: falls back to cwd inside JSONL
    hook.handle_hook_event(
        json.dumps({"session_id": "cl1", "transcript_path": str(t)}),
        harness="claude",
        event="Stop",
        now=1000.0,
    )
    assert spawned[-1] == ("claude", "cl1", str(t), "claude_proj", 0.0)


def test_wake_hooks_are_zero_chromadb_and_harness_compliant(hook):
    # Antigravity invocationNum=1 fires once, never contains 'decision'
    ag_in = json.dumps(
        {
            "conversationId": "c-wake",
            "invocationNum": 1,
            "workspacePaths": ["/Users/u/src/mempalace-cloudflare"],
        }
    )
    first = hook.handle_wake_event(ag_in, "antigravity")
    assert "injectSteps" in first
    assert "decision" not in first
    msg = first["injectSteps"][0]["ephemeralMessage"]
    assert "wing=mempalace_cloudflare" in msg
    assert "mempalace_diary_read" in msg
    # Second invocation with same conversationId is gated out by atomic marker
    assert hook.handle_wake_event(ag_in, "antigravity") == {}
    # invocationNum=2 is ignored
    ag2 = json.dumps({"conversationId": "c-wake-2", "invocationNum": 2, "workspacePaths": []})
    assert hook.handle_wake_event(ag2, "antigravity") == {}

    # Grok wake emits additional_context
    grok_wake = hook.handle_wake_event(
        json.dumps({"workspace_roots": ["/Users/u/src/team-app"]}), "grok"
    )
    assert "additional_context" in grok_wake
    assert "wing=team_app" in grok_wake["additional_context"]


def test_spool_and_drain_recovers_failed_upload(hook, stub, tmp_path):
    t = tmp_path / "sag.jsonl"
    t.write_text(
        "\n".join(
            [
                json.dumps({"sessionId": "s1", "kind": "main"}),
                json.dumps({"type": "user", "content": [{"text": "a real user prompt"}]}),
                json.dumps({"type": "gemini", "content": [{"text": "a real assistant reply"}]}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "cf.json"
    server = stub([(200, {"stored": 1, "already_filed": 0, "parsed_chunks": 1, "remaining": 0})])
    cfg.write_text(json.dumps({"cloudflare_url": server.url, "cloudflare_token": "tok"}))

    hook.spool_failed_upload("sagittarius", str(t), "proj")
    assert hook.SPOOL_PATH.is_file()
    count = hook.drain_spool(str(cfg))
    assert count == 1
    assert not hook.SPOOL_PATH.exists()


def test_install_all_replaces_local_chromadb_hooks_and_preserves_other_settings(
    hook, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))

    # Pre-populate legacy local hooks for all 4 harnesses + unrelated user config
    ag_hooks = tmp_path / ".gemini" / "config" / "plugins" / "mempalace" / "hooks.json"
    ag_hooks.parent.mkdir(parents=True)
    ag_hooks.write_text(
        json.dumps(
            {
                "mempalace-save": {
                    "Stop": [{"type": "command", "command": "/old/mempal_save_hook_antigravity.sh"}]
                },
                "mempalace-wake": {
                    "PreInvocation": [
                        {"type": "command", "command": "/old/mempal_wake_hook_antigravity.sh"}
                    ]
                },
                "other-plugin-hook": {"Stop": [{"type": "command", "command": "/other/hook.sh"}]},
            }
        )
    )

    cursor_hooks = tmp_path / ".cursor" / "hooks.json"
    cursor_hooks.parent.mkdir(parents=True)
    cursor_hooks.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "sessionStart": [{"command": "/old/mempal_wake_hook_cursor.sh"}],
                    "stop": [
                        {"command": "/old/mempal_save_hook_cursor.sh", "loop_limit": 1},
                        {"command": "python3 /old/cursor_upload_hook.py"},
                        {"command": "/user/custom_stop.sh"},
                    ],
                    "preCompact": [{"command": "/old/mempal_precompact_hook_cursor.sh"}],
                },
            }
        )
    )

    sag_settings = tmp_path / ".sagittarius" / "settings.json"
    sag_settings.parent.mkdir(parents=True)
    sag_settings.write_text(
        json.dumps(
            {
                "model": "gemini-4-neon",
                "hooks": {
                    "AfterAgent": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/old/mempal_save_hook_sagittarius.sh",
                                },
                                {"type": "command", "command": "/user/keep.sh"},
                            ]
                        }
                    ]
                },
            }
        )
    )

    claude_settings = tmp_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True)
    claude_settings.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": "/old/mempal_save_hook.sh"}],
                        }
                    ]
                },
            }
        )
    )

    cfg = tmp_path / "cf.json"
    cfg.write_text("{}")

    # Dry-run writes nothing
    dry = hook.install_harnesses("all", config_file=str(cfg), dry_run=True)
    assert any("DRY-RUN" in line for line in dry)
    assert "mempal_save_hook_antigravity.sh" in ag_hooks.read_text()

    # Real install migrates all 4 harnesses and disables local ChromaDB hooks
    hook.install_harnesses("all", config_file=str(cfg))

    ag_doc = json.loads(ag_hooks.read_text())
    assert "upload_hook.py" in ag_doc["mempalace-save"]["Stop"][0]["command"]
    assert "--harness antigravity" in ag_doc["mempalace-save"]["Stop"][0]["command"]
    assert "--wake --harness antigravity" in ag_doc["mempalace-wake"]["PreInvocation"][0]["command"]
    assert "other-plugin-hook" in ag_doc
    assert "mempal_save_hook_antigravity.sh" not in ag_hooks.read_text()

    cur_doc = json.loads(cursor_hooks.read_text())
    stop_cmds = [e["command"] for e in cur_doc["hooks"]["stop"]]
    assert "/user/custom_stop.sh" in stop_cmds
    assert not any("mempal_save_hook_cursor.sh" in c for c in stop_cmds)
    assert not any("cursor_upload_hook.py" in c for c in stop_cmds)
    assert any("upload_hook.py" in c and "--harness grok" in c for c in stop_cmds)
    assert any("--wake --harness grok" in e["command"] for e in cur_doc["hooks"]["sessionStart"])

    sag_doc = json.loads(sag_settings.read_text())
    assert sag_doc["model"] == "gemini-4-neon"
    sag_after_cmds = [h["command"] for g in sag_doc["hooks"]["AfterAgent"] for h in g["hooks"]]
    assert "/user/keep.sh" in sag_after_cmds
    assert not any("mempal_save_hook_sagittarius.sh" in c for c in sag_after_cmds)
    assert any("--harness sagittarius" in c for c in sag_after_cmds)
    assert sag_doc["hooks"]["SessionStart"][0]["hooks"][0]["name"] == "mempalace-cf-drain"

    cl_doc = json.loads(claude_settings.read_text())
    assert cl_doc["theme"] == "dark"
    cl_stop_cmds = [h["command"] for g in cl_doc["hooks"]["Stop"] for h in g["hooks"]]
    assert not any("mempal_save_hook.sh" in c for c in cl_stop_cmds)
    assert any("--harness claude" in c for c in cl_stop_cmds)

    # Uninstall removes upload_hook.py cleanly while keeping unrelated hooks
    hook.install_harnesses("all", uninstall=True)
    assert "upload_hook.py" not in ag_hooks.read_text()
    assert "other-plugin-hook" in json.loads(ag_hooks.read_text())
    assert "/user/custom_stop.sh" in [
        e["command"] for e in json.loads(cursor_hooks.read_text())["hooks"]["stop"]
    ]
    assert "/user/keep.sh" in [
        h["command"]
        for g in json.loads(sag_settings.read_text())["hooks"]["AfterAgent"]
        for h in g["hooks"]
    ]


def test_main_always_fail_open_on_bad_stdin(hook, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not-json"))
    assert hook.main(["--harness", "antigravity"]) == 0
    assert capsys.readouterr().out.strip() == "{}"


def test_claim_upload_immediate_bypasses_sleeping_debounce_marker(hook, tmp_path):
    state = tmp_path / "state"
    # First debounced turn claims pending and returns 0.0 (no prior .cf_last)
    assert hook.claim_upload(state, "antigravity", "conv-1", now=1000.0, interval=60.0) == 0.0
    # Second debounced turn inside grace window is suppressed
    assert hook.claim_upload(state, "antigravity", "conv-1", now=1005.0, interval=60.0) is None
    # Immediate event (PreCompact / PreCompress / SessionEnd) must bypass sleeping marker
    assert hook.claim_upload(state, "antigravity", "conv-1", now=1005.0, interval=0.0) == 0.0
    assert (state / "antigravity_conv-1.cf_pending").exists()


def test_run_worker_locks_clears_pending_and_updates_last(hook, tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(hook, "STATE_DIR", state)
    monkeypatch.setattr(hook, "LOG_PATH", state / "upload.log")
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps({"cloudflare_url": "https://example.workers.dev", "cloudflare_token": "tok"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMPAL_CF_CONFIG", str(cfg))

    pending = state / "antigravity_conv-2.cf_pending"
    pending.touch()
    seen_during_upload = {}

    def fake_upload(config, wing, transcript_path, harness="grok"):
        seen_during_upload["pending_exists"] = pending.exists()
        seen_during_upload["lock_exists"] = (state / "antigravity_conv-2.cf_upload.lock").exists()
        return {"stored": 1, "already_filed": 0, "parsed_chunks": 1}

    monkeypatch.setattr(hook, "upload_transcript", fake_upload)
    hook.run_worker("antigravity", "conv-2", str(tmp_path / "t.jsonl"), "proj", 0.0)

    assert seen_during_upload == {"pending_exists": False, "lock_exists": True}
    assert not pending.exists()
    assert (state / "antigravity_conv-2.cf_last").exists()
