"""Tests for Track B hardening: HNSW/storage circuit breaker, Antigravity normalize, single-file hooks."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mempalace import convo_miner, format_miner, miner, normalize
from mempalace.palace import file_already_mined, is_fatal_storage_error


class InternalError(Exception):
    """Mimics chromadb.errors.InternalError without requiring live ChromaDB failure."""


def test_is_fatal_storage_error_detects_compactor_and_sqlite_corruption():
    assert is_fatal_storage_error(
        InternalError(
            "Error executing plan: Error sending backfill request to compactor: "
            "Failed to apply logs to the hnsw segment writer"
        )
    )
    assert is_fatal_storage_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert is_fatal_storage_error(RuntimeError("Failed to apply logs to the hnsw segment writer"))
    assert not is_fatal_storage_error(OSError("permission denied"))
    assert not is_fatal_storage_error(ValueError("bad encoding"))


def test_file_already_mined_reraises_fatal_storage_error_instead_of_swallowing():
    col = MagicMock()
    col.get.side_effect = InternalError("Failed to apply logs to the hnsw segment writer")
    with pytest.raises(InternalError):
        file_already_mined(col, "/tmp/session.jsonl", check_mtime=False)


def test_convo_miner_aborts_on_fatal_purge_error_instead_of_looping(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("hello", encoding="utf-8")

    col = MagicMock()
    # file_already_mined returns False on first check, then _source_file_delete_ids triggers InternalError
    col.get.side_effect = [
        {"ids": [], "metadatas": []},
        InternalError("Error sending backfill request to compactor"),
    ]
    with pytest.raises(InternalError):
        convo_miner._file_chunks_locked(
            col,
            str(transcript),
            [{"content": "chunk text long enough to store", "chunk_index": 0}],
            "wing_test",
            "technical",
            "mempalace",
            "exchange",
        )


def test_project_miner_aborts_on_fatal_purge_error(tmp_path):
    f = tmp_path / "doc.md"
    f.write_text("x" * 200, encoding="utf-8")
    col = MagicMock()
    col.get.return_value = {"ids": [], "metadatas": []}
    col.delete.side_effect = InternalError("Failed to apply logs to the hnsw segment writer")

    with pytest.raises(InternalError):
        miner.process_file(
            f,
            tmp_path,
            col,
            "wing_test",
            [{"name": "general", "description": "general"}],
            "mempalace",
            False,
        )


def test_format_miner_aborts_on_fatal_purge_and_skips_without_upsert_on_non_fatal(tmp_path):
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"pdf")

    fatal_col = MagicMock()
    fatal_col.get.return_value = {"ids": [], "metadatas": []}
    fatal_col.delete.side_effect = InternalError("Failed to apply logs to the hnsw segment writer")
    with pytest.raises(InternalError):
        format_miner._file_chunks_locked(
            fatal_col,
            str(f),
            [{"content": "hello world content", "chunk_index": 0}],
            "wing_test",
            "docs",
            "mempalace",
            None,
        )

    transient_col = MagicMock()
    transient_col.get.return_value = {"ids": [], "metadatas": []}
    transient_col.delete.side_effect = RuntimeError("temporary lock timeout")
    added, skipped = format_miner._file_chunks_locked(
        transient_col,
        str(f),
        [{"content": "hello world content", "chunk_index": 0}],
        "wing_test",
        "docs",
        "mempalace",
        None,
    )
    assert (added, skipped) == (0, True)
    transient_col.upsert.assert_not_called()


def test_normalize_parses_antigravity_jsonl_without_raw_fallback(tmp_path):
    p = tmp_path / "transcript.jsonl"
    p.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": "How does hybrid search work?",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "content": "giant tool dump that must be ignored",
                    }
                ),
                json.dumps(
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "thinking": "secret chain of thought",
                        "content": "Vectorize top 50 union D1 FTS5 top 50, then BM25.",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out = normalize.normalize(str(p))
    assert "> How does hybrid search work?" in out
    assert "Vectorize top 50 union D1 FTS5 top 50, then BM25." in out
    assert "giant tool dump" not in out
    assert "secret chain of thought" not in out


@pytest.mark.parametrize(
    "rel_path",
    [
        "hooks/antigravity/mempal_save_hook_antigravity.sh",
        "hooks/cursor/mempal_save_hook_cursor.sh",
        "hooks/cursor/mempal_precompact_hook_cursor.sh",
        "hooks/mempal_save_hook.sh",
        "hooks/mempal_precompact_hook.sh",
    ],
)
def test_shell_hooks_never_mine_dirname_of_transcript(rel_path):
    repo_root = Path(__file__).resolve().parent.parent
    src = (repo_root / rel_path).read_text(encoding="utf-8")
    non_comment = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    assert 'dirname "$TRANSCRIPT_PATH"' not in non_comment
    assert 'dirname "$MEMPAL_TRANSCRIPT"' not in non_comment


def test_format_miner_mine_formats_aborts_on_first_file_fatal_error(tmp_path, monkeypatch):
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    files = [docs_dir / f"doc_{i}.txt" for i in range(3)]
    for f in files:
        f.write_text("sample content", encoding="utf-8")

    col = MagicMock()
    col.get.side_effect = InternalError("Failed to apply logs to the hnsw segment writer")

    monkeypatch.setattr(format_miner, "scan_formats", lambda _path: files)
    monkeypatch.setattr(format_miner, "get_collection", lambda _path: col)
    monkeypatch.setattr(format_miner, "mine_yield_point", lambda: None)

    with pytest.raises(InternalError):
        format_miner.mine_formats(
            str(docs_dir),
            wing="wing_test",
            palace_path=str(tmp_path / "palace"),
        )
    assert col.get.call_count == 1
