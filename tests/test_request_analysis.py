from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

MODULE_PATH = Path(__file__).parents[1] / "dashboard" / "plugin_api.py"
spec = importlib.util.spec_from_file_location("request_dump_viewer_api", MODULE_PATH)
api = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(api)


def sample_body():
    return {
        "model": "test-model",
        "temperature": 0.2,
        "messages": [
            {
                "role": "system",
                "content": "Hermes preamble.\n\n# Finishing the job\nFinish the mission.\n\n## Skills (mandatory)\nLoad useful skills.\n\n════════════════════\nMEMORY (your personal notes)\nFavorite snack: waffles.\n\nUSER PROFILE (who the user is)\nName: Alinsa\n\n## Current Session Context\nSource: Discord",
            },
            {"role": "user", "content": "Earlier question"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call-1", "type": "function", "function": {"name": "waffle_lookup", "arguments": '{"crispy":true}'}},
                    {"id": "call-2", "type": "function", "function": {"name": "taco_lookup", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "name": "waffle_lookup", "tool_call_id": "call-1", "content": '{"count":3}'},
            {"role": "tool", "name": "ghost_tool", "tool_call_id": "orphan-9", "content": "boo"},
            {"role": "user", "content": "Current question"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "waffle_lookup",
                    "description": "Count waffles",
                    "parameters": {"type": "object", "properties": {"crispy": {"type": "boolean"}}},
                },
            }
        ],
    }


def _write_dump(
    root: Path, name: str, *, session_id: str, timestamp: str, messages: list[dict] | None = None, mtime: float
) -> Path:
    path = root / "sessions" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "timestamp": timestamp,
                "session_id": session_id,
                "reason": "completion",
                "request": {
                    "method": "POST",
                    "url": "https://example.test/v1/chat/completions",
                    "headers": {"authorization": "Bearer should-not-leak"},
                    "body": {"model": "test-model", "messages": messages or [{"role": "user", "content": "hello"}]},
                },
            }
        ),
        encoding="utf-8",
    )
    os.utime(path, (mtime, mtime))
    return path


def test_dump_messages_include_matching_persisted_timestamps():
    messages = [
        {"role": "system", "content": "Injected prompt"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "function": {"name": "lookup", "arguments": "{}"}}]},
        {"role": "tool", "name": "lookup", "tool_call_id": "call-1", "content": '{"result":"ok"}'},
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        dump = _write_dump(
            root, "request_dump_times.json", session_id="times", timestamp="2026-01-01T00:00:00Z", messages=messages, mtime=100
        )
        with closing(sqlite3.connect(root / "state.db")) as db, db:
            db.executescript(
                "CREATE TABLE messages("
                "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, "
                "tool_name TEXT, tool_call_id TEXT, platform_message_id TEXT, timestamp REAL, active INTEGER, display_order INTEGER);"
            )
            db.executemany(
                "INSERT INTO messages VALUES (?, 'times', ?, ?, ?, ?, ?, NULL, ?, 1, ?)",
                [
                    (1, "user", "Hello", None, None, None, 101.25, 1),
                    (2, "assistant", "", json.dumps(messages[2]["tool_calls"]), None, None, 102.5, 2),
                    (3, "tool", '{"result":"ok"}', None, "lookup", "call-1", 103.75, 3),
                ],
            )
        with patch.object(api, "get_hermes_home", return_value=root):
            detail = api.get_dump(dump.name)
    assert "persisted_at" not in detail["messages"][0]
    assert [message["persisted_at"] for message in detail["messages"][1:]] == [101.25, 102.5, 103.75]
    assert [message["state_message_id"] for message in detail["messages"][1:]] == [1, 2, 3]


def test_compression_summary_is_found_after_compaction_rewrites_display_order():
    # Compaction archives the originals and writes the kept messages again.
    # Rewritten rows take their original display slots, but some (here the
    # tool result) keep their own id, so display order no longer matches
    # what the model saw. Matching must follow insertion order like Hermes.
    call = {"id": "call-x", "function": {"name": "lookup", "arguments": "{}"}}
    messages = [
        {"role": "system", "content": "Injected prompt"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call-x", "content": "pruned output"},
        {"role": "assistant", "content": "Summary of earlier turns"},
        {"role": "user", "content": "Next"},
    ]
    rows = [
        # id, role, content, tool_calls, tool_call_id, timestamp, active, compacted, summary, display_order
        (1, "user", "Hello", None, None, 1.0, 0, 1, 0, 1),
        (2, "assistant", "", json.dumps([call]), None, 2.0, 0, 1, 0, 2),
        (3, "user", "Old turn", None, None, 3.0, 0, 1, 0, 3),
        (4, "assistant", "Old reply", None, None, 4.0, 0, 1, 0, 4),
        (5, "user", "Hello", None, None, 1.0, 1, 0, 0, 1),
        (6, "assistant", "", json.dumps([call]), None, 2.0, 1, 0, 0, 2),
        (7, "tool", "pruned output", None, "call-x", 5.0, 1, 0, 0, 7),
        (8, "assistant", "Summary of earlier turns", None, None, 6.0, 1, 0, 1, 3),
        (9, "user", "Next", None, None, 7.0, 1, 0, 0, 9),
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        dump = _write_dump(
            root,
            "request_dump_rewritten.json",
            session_id="rewritten",
            timestamp="1970-01-01T00:00:10Z",
            messages=messages,
            mtime=10,
        )
        with closing(sqlite3.connect(root / "state.db")) as db, db:
            db.executescript(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
                "tool_calls TEXT, tool_name TEXT, tool_call_id TEXT, timestamp REAL, active INTEGER, "
                "compacted INTEGER, _compressed_summary INTEGER, display_order INTEGER);"
            )
            db.executemany("INSERT INTO messages VALUES (?, 'rewritten', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)", rows)
        with patch.object(api, "get_hermes_home", return_value=root):
            detail = api.get_dump(dump.name)
    assert [m.get("context_compressed", False) for m in detail["messages"]] == [False, False, False, False, True, False]
    assert [m.get("state_message_id") for m in detail["messages"]] == [None, 1, 2, 7, 8, 9]


def test_compression_summary_is_flagged_even_when_matching_skips_past_it():
    # "Hello" matches a row stored after the summary, which moves the forward
    # matching cursor past it. The summary is still recognized by content, and
    # an empty flagged row never marks empty messages.
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        dump = _write_dump(
            root,
            "request_dump_skip.json",
            session_id="skip",
            timestamp="1970-01-01T00:00:10Z",
            messages=[
                {"role": "user", "content": "Hello"},
                {"role": "user", "content": "Summary"},
                {"role": "user", "content": ""},
            ],
            mtime=10,
        )
        with closing(sqlite3.connect(root / "state.db")) as db, db:
            db.executescript(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
                "timestamp REAL, active INTEGER, _compressed_summary INTEGER);"
                "INSERT INTO messages VALUES (1, 'skip', 'user', 'Summary', 1.0, 1, 1);"
                "INSERT INTO messages VALUES (2, 'skip', 'user', 'Hello', 2.0, 1, 0);"
                "INSERT INTO messages VALUES (3, 'skip', 'user', '', 3.0, 1, 1);"
            )
        with patch.object(api, "get_hermes_home", return_value=root):
            detail = api.get_dump(dump.name)
    assert [m.get("context_compressed", False) for m in detail["messages"]] == [False, True, False]


def test_compression_summary_marks_detail_and_first_request_timeline_entry_only():
    before_compression = [
        {"role": "system", "content": "Injected prompt"},
        {"role": "user", "content": "Before compression"},
    ]
    first_after_compression = [
        {"role": "system", "content": "Injected prompt"},
        {"role": "user", "content": "Conversation summary"},
        {"role": "user", "content": "Continue from the summary"},
    ]
    later_after_compression = [
        *first_after_compression,
        {"role": "user", "content": "Later follow-up"},
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _write_dump(
            root,
            "request_dump_before_compression.json",
            session_id="compressed",
            timestamp="1970-01-01T00:01:40Z",
            messages=before_compression,
            mtime=100,
        )
        first_dump = _write_dump(
            root,
            "request_dump_first_after_compression.json",
            session_id="compressed",
            timestamp="1970-01-01T00:01:42Z",
            messages=first_after_compression,
            mtime=101,
        )
        _write_dump(
            root,
            "request_dump_later_after_compression.json",
            session_id="compressed",
            timestamp="1970-01-01T00:01:43Z",
            messages=later_after_compression,
            mtime=102,
        )
        with closing(sqlite3.connect(root / "state.db")) as db, db:
            db.executescript(
                "CREATE TABLE messages("
                "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL, "
                "active INTEGER, _compressed_summary INTEGER);"
            )
            db.executemany(
                "INSERT INTO messages VALUES (?, 'compressed', 'user', ?, ?, 1, ?)",
                [
                    (0, "Context before the captured timeline", 50.0, 1),
                    (1, "Conversation summary", 101.25, 1),
                    (2, "Continue from the summary", 102.5, 0),
                    (3, "Later follow-up", 103.75, 0),
                ],
            )
        with patch.object(api, "get_hermes_home", return_value=root):
            detail = api.get_dump(first_dump.name)
            timeline = api.get_session_timeline("compressed")
    assert detail["messages"][1]["context_compressed"] is True
    assert "context_compressed" not in detail["messages"][2]
    assert [item.get("context_compressed", False) for item in timeline["items"]] == [False, True, False]


def test_compression_summary_does_not_match_a_reused_tool_call_id():
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "historical-call", "function": {"name": "patch", "arguments": "{}"}}],
        }
    ]
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        with closing(sqlite3.connect(root / "state.db")) as db, db:
            db.executescript(
                "CREATE TABLE messages("
                "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT, "
                "timestamp REAL, active INTEGER, _compressed_summary INTEGER);"
            )
            db.execute(
                "INSERT INTO messages VALUES (1, 'compressed', 'assistant', ?, ?, 101.25, 1, 1)",
                (
                    "Persisted context summary",
                    json.dumps(messages[0]["tool_calls"]),
                ),
            )
        with patch.object(api, "get_hermes_home", return_value=root):
            enriched = api._attach_persisted_timestamps("compressed", messages)
    assert enriched[0]["state_message_id"] == 1
    assert "context_compressed" not in enriched[0]


def test_redacted_detail_masks_common_credentials_and_sensitive_url_parameters():
    secret_keys = ("api_key", "access_token", "client_secret", "password", "token", "x-auth-token", "refresh_token")
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        path = _write_dump(root, "request_dump_redaction.json", session_id="alpha", timestamp="2026-08-16T10:00:00Z", mtime=100)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["request"]["url"] = "https://example.test/v1?api_key=url-api-secret&access_token=url-token-secret&view=full"
        data["request"]["body"]["credentials"] = {key: f"secret-{index}" for index, key in enumerate(secret_keys)}
        data["request"]["body"]["messages"][0]["metadata"] = {"password": "message-secret"}  # pragma: allowlist secret (synthetic)
        path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(api, "get_hermes_home", return_value=root):
            detail = api.get_dump(path.name)
    serialized = json.dumps(detail, ensure_ascii=False)
    for index, _key in enumerate(secret_keys):
        assert f"secret-{index}" not in serialized
    assert "url-api-secret" not in serialized
    assert "url-token-secret" not in serialized
    assert "message-secret" not in serialized
    assert "view=full" in detail["request"]["url"]
    assert "••••••••" in serialized


def test_raw_download_returns_the_exact_dump_object():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        path = _write_dump(root, "request_dump_alpha_raw.json", session_id="alpha", timestamp="2026-08-16T10:00:00Z", mtime=100)
        expected = json.loads(path.read_text(encoding="utf-8"))
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_raw_dump(path.name)
    assert result == expected
    assert result["request"]["headers"]["authorization"] == "Bearer should-not-leak"


def test_session_outcome_returns_latest_nonempty_active_assistant_response():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        connection = sqlite3.connect(root / "state.db")
        connection.executescript(
            "\n                CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, ended_at REAL);\n                CREATE TABLE messages (\n                    id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,\n                    timestamp REAL, active INTEGER\n                );\n                INSERT INTO sessions VALUES ('subagent-1', 'subagent', 123.0);\n                INSERT INTO messages VALUES (1, 'subagent-1', 'assistant', '', 100.0, 1);\n                INSERT INTO messages VALUES (2, 'subagent-1', 'assistant', 'older response', 110.0, 1);\n                INSERT INTO messages VALUES (3, 'subagent-1', 'assistant', 'stale response', 115.0, 0);\n                INSERT INTO messages VALUES (4, 'subagent-1', 'assistant', 'final response', 120.0, 1);\n            "
        )
        connection.commit()
        connection.close()
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_session_outcome("subagent-1")
    assert result["content"] == "final response"
    assert result["message_id"] == 4
    assert result["source"] == "subagent"
    assert result["ended"]


def test_session_outcome_reports_missing_session_database():
    with tempfile.TemporaryDirectory() as temp_dir, patch.object(api, "get_hermes_home", return_value=Path(temp_dir)):
        result = api.get_session_outcome("subagent-1")
    assert result == {"session_id": "subagent-1", "found": False, "reason": "Session database unavailable"}


def test_raw_download_rejects_dump_symlinks():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        outside = root / "outside.json"
        outside.write_text('{"secret":"escape"}', encoding="utf-8")  # pragma: allowlist secret (synthetic)
        sessions = root / "sessions"
        sessions.mkdir()
        link = sessions / "request_dump_escape.json"
        link.symlink_to(outside)
        with patch.object(api, "get_hermes_home", return_value=root), pytest.raises(api.HTTPException) as raised:
            api.get_raw_dump(link.name)
    assert raised.value.status_code == 404


def test_list_dumps_ignores_symlinks_and_oversized_files_before_parsing():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        sessions = root / "sessions"
        sessions.mkdir()
        outside = root / "outside.json"
        outside.write_text('{"session_id":"escaped"}', encoding="utf-8")
        (sessions / "request_dump_link.json").symlink_to(outside)
        oversized = sessions / "request_dump_oversized.json"
        oversized.write_text("x" * 33, encoding="utf-8")
        with (
            patch.object(api, "get_hermes_home", return_value=root),
            patch.object(api, "_MAX_FILE_BYTES", 32),
            patch.object(api, "_summary", wraps=api._summary) as summary,
        ):
            result = api.list_dumps(limit=200)
    assert result["items"] == []
    assert result["dump_count"] == 0
    summary.assert_not_called()


def test_list_dumps_exposes_request_count_for_each_session():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _write_dump(root, "request_dump_alpha_1.json", session_id="alpha", timestamp="2026-08-16T10:00:00Z", mtime=100)
        _write_dump(root, "request_dump_alpha_2.json", session_id="alpha", timestamp="2026-08-16T10:01:00Z", mtime=200)
        _write_dump(root, "request_dump_beta_1.json", session_id="beta", timestamp="2026-08-16T10:02:00Z", mtime=300)
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.list_dumps(limit=200)
    counts = {item["session_id"]: item["request_count"] for item in result["items"]}
    assert counts == {"beta": 1, "alpha": 2}


def test_session_timeline_returns_chronological_request_metrics_and_links():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        first = _write_dump(
            root,
            "request_dump_alpha_1.json",
            session_id="alpha",
            timestamp="2026-08-16T10:00:00Z",
            messages=[{"role": "user", "content": "short"}],
            mtime=100,
        )
        _write_dump(root, "request_dump_beta_1.json", session_id="beta", timestamp="2026-08-16T10:00:30Z", mtime=150)
        second = _write_dump(
            root,
            "request_dump_alpha_2.json",
            session_id="alpha",
            timestamp="2026-08-16T10:01:00Z",
            messages=[{"role": "user", "content": "short"}, {"role": "assistant", "content": "a much longer answer"}],
            mtime=200,
        )
        first_size = first.stat().st_size
        second_size = second.stat().st_size
        invalid = root / "sessions" / "request_dump_broken.json"
        invalid.write_text("[]", encoding="utf-8")
        os.utime(invalid, (175, 175))
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_session_timeline("alpha")
    assert result["session_id"] == "alpha"
    assert result["count"] == 2
    items = result["items"]
    assert [item["sequence"] for item in items] == [1, 2]
    assert [item["file"] for item in items] == [first.name, second.name]
    assert [item["timestamp"] for item in items] == ["2026-08-16T10:00:00Z", "2026-08-16T10:01:00Z"]
    assert items[0]["previous_file"] is None
    assert items[0]["next_file"] == second.name
    assert items[1]["previous_file"] == first.name
    assert items[1]["next_file"] is None
    assert items[0]["size"] == first_size
    assert items[1]["size_delta"] == second_size - first_size
    assert items[0]["size_delta"] is None
    assert items[0]["characters"] > 0
    assert items[1]["estimated_tokens"] > items[0]["estimated_tokens"]
    assert items[0]["token_delta"] is None
    assert items[1]["token_delta"] == items[1]["estimated_tokens"] - items[0]["estimated_tokens"]
    assert items[1]["message_count"] == 2
    assert items[1]["model"] == "test-model"
    assert items[1]["reason"] == "completion"
    assert "should-not-leak" not in json.dumps(result)


def test_session_timeline_rejects_unsafe_session_ids():
    with pytest.raises(api.HTTPException) as raised:
        api.get_session_timeline("alpha/../../secrets")
    assert raised.value.status_code == 400
    assert raised.value.detail == "Invalid session id"


def test_session_timeline_does_not_follow_dump_symlinks_outside_sessions():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        outside = _write_dump(root, "outside.json", session_id="alpha", timestamp="2026-08-16T10:00:00Z", mtime=100)
        outside = outside.rename(root / "outside.json")
        sessions = root / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / "request_dump_link.json").symlink_to(outside)
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_session_timeline("alpha")
    assert result["items"] == []


def test_session_timeline_uses_dump_timestamps_for_chronological_order():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _write_dump(root, "request_dump_later.json", session_id="alpha", timestamp="2026-08-16T10:01:00Z", mtime=100)
        _write_dump(root, "request_dump_earlier.json", session_id="alpha", timestamp="2026-08-16T10:00:00Z", mtime=200)
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_session_timeline("alpha")
    assert [item["file"] for item in result["items"]] == ["request_dump_earlier.json", "request_dump_later.json"]


def test_aligned_diff_represents_true_reordering_without_add_remove_duplicates():
    previous = [
        {"role": "system", "content": "system"},
        {"role": "assistant", "tool_calls": [{"id": "call-1", "function": {"name": "skill_view"}}]},
        {"role": "user", "content": "question"},
    ]
    current = [previous[0], previous[2], previous[1]]

    result = api._aligned_message_diff(previous, current)

    assert result["unchanged_count"] == 2
    assert result["unchanged_blocks"] == [
        {"before_start": 0, "after_start": 0, "count": 1},
        {"before_start": 1, "after_start": 2, "count": 1},
    ]
    # The old assertion encoded a reorder as deletion + insertion; schema v2
    # retains one logical occurrence and adds only a lightweight source reference.
    assert len(result["moved_messages"]) == 1
    assert result["moved_messages"][0]["before_index"] == 2
    assert result["moved_messages"][0]["after_index"] == 1
    assert result["edited_messages"] == []
    assert result["removed_messages"] == result["added_messages"] == []


def test_aligned_diff_ignores_transport_ids_and_derived_tool_links():
    previous = [
        {
            "role": "assistant",
            "tool_calls": [{"id": "call-before", "function": {"name": "skill_view", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call-before",
            "name": "skill_view",
            "content": "result",
        },
    ]
    current = [
        {
            "role": "assistant",
            "tool_calls": [{"id": "call-after", "function": {"name": "skill_view", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call-after",
            "name": "skill_view",
            "content": "result",
            "_tool_call": {"id": "call-after"},
        },
    ]

    result = api._aligned_message_diff(previous, current)

    assert result["unchanged_count"] == 2
    assert result["moved_messages"] == []
    assert result["removed_messages"] == []
    assert result["added_messages"] == []


def test_aligned_diff_does_not_invent_identity_for_unrelated_user_prompts():
    previous = [{"role": "user", "content": "before"}]
    current = [{"role": "user", "content": "after"}]

    result = api._aligned_message_diff(previous, current)

    # Same role/position alone is not evidence that two prompts are edits.
    assert result["edited_messages"] == []
    assert result["removed_messages"] == [{"index": 0, "message": previous[0]}]
    assert result["added_messages"] == [{"index": 0, "message": current[0]}]


def test_diff_uses_embedded_timestamps_when_mtime_order_disagrees():
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _write_dump(
            root,
            "request_dump_alpha_oldest.json",
            session_id="alpha",
            timestamp="2026-08-16T10:00:00Z",
            messages=[{"role": "user", "content": "oldest"}],
            mtime=400,
        )
        previous = _write_dump(
            root,
            "request_dump_alpha_previous.json",
            session_id="alpha",
            timestamp="2026-08-16T10:01:00Z",
            messages=[{"role": "user", "content": "previous"}],
            mtime=300,
        )
        current = _write_dump(
            root,
            "request_dump_alpha_current.json",
            session_id="alpha",
            timestamp="2026-08-16T10:02:00Z",
            messages=[{"role": "user", "content": "current"}],
            mtime=100,
        )
        with patch.object(api, "get_hermes_home", return_value=root):
            result = api.get_diff(current.name)
    assert result["previous_file"] == previous.name
    assert result["removed_messages"][0]["message"]["content"] == "previous"
    assert result["added_messages"][0]["message"]["content"] == "current"
    assert result["edited_messages"] == []


def test_composition_separates_request_sources_and_marks_message_indices():
    body = sample_body()
    messages = api._normalized_messages(body)
    composition = api._analyze_request(body, messages)["composition"]
    parts = {part["key"]: part for part in composition["parts"]}
    assert list(parts) == ["instructions", "history", "current_user", "tools", "options"]
    assert parts["instructions"]["message_indices"] == [0]
    assert parts["history"]["message_indices"] == [1, 2, 3, 4]
    assert parts["current_user"]["message_indices"] == [5]
    assert parts["tools"]["characters"] > 0
    assert parts["options"]["characters"] > 0
    assert composition["total_characters"] == sum(part["characters"] for part in composition["parts"])
    assert composition["estimated_tokens"] == (composition["total_characters"] + 3) // 4


def test_prompt_map_recognizes_injected_source_sections():
    body = sample_body()
    messages = api._normalized_messages(body)
    sections = api._analyze_request(body, messages)["prompt_sections"]
    by_title = {section["title"]: section for section in sections}
    assert by_title["Core instructions"]["category"] == "Core prompt"
    assert by_title["Finishing the job"]["category"] == "Operating rules"
    assert by_title["Skills (mandatory)"]["category"] == "Skills"
    assert by_title["MEMORY (your personal notes)"]["category"] == "Persistent memory"
    assert by_title["USER PROFILE (who the user is)"]["category"] == "User profile"
    assert by_title["Current Session Context"]["category"] == "Session context"
    assert all(section["characters"] == len(section["content"]) for section in sections)
    assert all(section["message_index"] == 0 for section in sections)


def test_prompt_map_splits_memory_headings_with_live_usage_suffixes():
    messages = [
        {
            "role": "system",
            "content": (
                "## Skills\n<available_skills>\n  local:\n    - useful: Helpful.\n"
                "</available_skills>\n\n"
                "════════════════════\n"
                "MEMORY (your personal notes) [94% — 2,080/2,200 chars]\n"
                "Durable note.\n\n"
                "USER PROFILE (who the user is) [96% — 1,323/1,375 chars]\n"
                "User preference."
            ),
        }
    ]
    sections = api._prompt_sections(messages)
    by_title = {section["title"]: section for section in sections}
    assert by_title["Skills"]["category"] == "Skills"
    assert by_title["MEMORY (your personal notes)"]["category"] == "Persistent memory"
    assert by_title["MEMORY (your personal notes)"]["content"] == "Durable note."
    assert by_title["USER PROFILE (who the user is)"]["category"] == "User profile"
    assert by_title["USER PROFILE (who the user is)"]["content"] == "User preference."


SOUL_TEXT = "You are a robot.\n\n# Voice\nTerse."
HELP_TEXT = "For help with Hermes Agent itself — configuring, setting up, using, extending, or troubleshooting it — read the docs."


def test_prompt_map_gives_soul_md_its_own_entry_including_its_headings():
    messages = [{"role": "system", "content": f"{SOUL_TEXT}\n\n{HELP_TEXT}\n\n# Finishing the job\nFinish."}]
    sections = api._prompt_sections(messages)
    assert [(s["title"], s["category"]) for s in sections] == [
        ("SOUL.md", "Identity & voice"),
        ("Core instructions", "Core prompt"),
        ("Finishing the job", "Operating rules"),
    ]
    assert sections[0]["content"] == SOUL_TEXT
    assert sections[1]["content"] == HELP_TEXT


def test_prompt_map_labels_the_builtin_identity_when_it_matches_hermes_default():
    messages = [{"role": "system", "content": f"Default persona.\n\n{HELP_TEXT}"}]
    with patch.object(api, "_default_agent_identity", return_value="Default persona."):
        sections = api._prompt_sections(messages)
    assert sections[0]["title"] == "SOUL.md / default identity"
    assert sections[0]["category"] == "Identity & voice"


def test_prompt_map_only_splits_identity_from_the_first_instruction_message():
    messages = [
        {"role": "system", "content": "No help paragraph here."},
        {"role": "developer", "content": f"Later block.\n\n{HELP_TEXT}"},
    ]
    sections = api._prompt_sections(messages)
    assert [s["title"] for s in sections] == ["Core instructions", "Core instructions"]
    assert all("SOUL" not in s["title"] for s in sections)


def test_prompt_map_keeps_each_context_file_whole_and_memory_blocks_clean():
    rule = "═" * 46
    messages = [
        {
            "role": "system",
            "content": (
                f"{SOUL_TEXT}\n\n{HELP_TEXT}\n\n"
                "# Project Context\n\nThe following project context files have been loaded and should be followed:\n\n"
                "## AGENTS.md\n\n# Repo rules\nUse tabs.\n\n## Testing\nRun pytest.\n"
                "## sub/AGENTS.md\n\nSubdir rule.\n\n"
                "Workspace (snapshot at session start — re-check with `git` before acting on it):\n- Root: /repo\n\n"
                "## Skills\nUse skills.\n\n"
                f"{rule}\nMEMORY (your personal notes) [9% — 10/100 chars]\n{rule}\nA note.\n"
                f"§\nB note.\n\n{rule}\nUSER PROFILE (who the user is) [1% — 5/500 chars]\n{rule}\nAlice\n\n"
                "<!-- hermes-plugin-sections:start -->\n## Plugin Context: demo-plugin\n"
                "<!-- hermes-plugin-section-chars:20 -->\n\n# Own heading\nBody.\n"
                "<!-- hermes-plugin-sections:end -->\n\n"
                "Active Hermes profile: default.\n\nConversation started: Sunday\nModel: test\n\n"
                "# Hermes runtime environment\nHost: Linux"
            ),
        }
    ]
    sections = api._prompt_sections(messages)
    by_title = {s["title"]: s for s in sections}
    assert [s["title"] for s in sections] == [
        "SOUL.md",
        "Core instructions",
        "Project Context",
        "AGENTS.md",
        "sub/AGENTS.md",
        "Workspace snapshot",
        "Skills",
        "MEMORY (your personal notes)",
        "USER PROFILE (who the user is)",
        "Plugin Context: demo-plugin",
        "Session context",
        "Hermes runtime environment",
    ]
    assert by_title["AGENTS.md"]["content"] == "# Repo rules\nUse tabs.\n\n## Testing\nRun pytest."
    assert by_title["AGENTS.md"]["category"] == "Project context"
    assert by_title["sub/AGENTS.md"]["content"] == "Subdir rule."
    assert by_title["Workspace snapshot"]["content"].startswith("Workspace (snapshot at session start")
    assert by_title["Skills"]["content"] == "Use skills."
    assert by_title["MEMORY (your personal notes)"]["content"] == "A note.\n§\nB note."
    assert by_title["USER PROFILE (who the user is)"]["content"] == "Alice"
    assert by_title["Plugin Context: demo-plugin"]["content"] == "# Own heading\nBody."
    assert by_title["Plugin Context: demo-plugin"]["category"] == "Plugin context"
    assert by_title["Session context"]["content"] == (
        "Active Hermes profile: default.\n\nConversation started: Sunday\nModel: test"
    )


def test_anthropic_top_level_system_string_is_folded_into_instructions():
    body = {
        "model": "claude-test",
        "system": f"{SOUL_TEXT}\n\n{HELP_TEXT}\n\n# Finishing the job\nFinish.",
        "messages": [
            {"role": "user", "content": "Earlier"},
            {"role": "assistant", "content": "Reply"},
            {"role": "user", "content": "Latest"},
        ],
        "max_tokens": 10,
    }
    messages = api._normalized_messages(body)
    assert messages[0] == {"role": "system", "content": body["system"], "_request_field": "system"}
    analysis = api._analyze_request(body, messages)
    assert [s["title"] for s in analysis["prompt_sections"]] == ["SOUL.md", "Core instructions", "Finishing the job"]
    assert {s["message_index"] for s in analysis["prompt_sections"]} == {0}
    parts = {part["key"]: part for part in analysis["composition"]["parts"]}
    assert parts["instructions"]["message_indices"] == [0]
    assert parts["history"]["message_indices"] == [1, 2]
    assert parts["current_user"]["message_indices"] == [3]
    assert api._body_options(body) == {"model": "claude-test", "max_tokens": 10}


def test_anthropic_oauth_system_blocks_keep_the_claude_code_prefix_out_of_soul_md():
    system = [
        {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
        {
            "type": "text",
            "text": (
                "You are Claude Code, built by Anthropic.\n\n"
                "For help with Claude Code itself — read the docs.\n\n# Finishing the job\nFinish."
            ),
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": "## Skills\nUse skills."},
    ]
    body = {"system": system, "messages": [{"role": "user", "content": "Hi"}]}
    messages = api._normalized_messages(body)
    assert messages[0]["content"] == system
    with patch.object(api, "_default_agent_identity", return_value="You are Hermes Agent, built by Nous Research."):
        sections = api._prompt_sections(messages)
    assert [(s["title"], s["content"]) for s in sections] == [
        ("System prefix", "You are Claude Code, Anthropic's official CLI for Claude."),
        ("SOUL.md / default identity", "You are Claude Code, built by Anthropic."),
        ("Core instructions", "For help with Claude Code itself — read the docs."),
        ("Finishing the job", "Finish."),
        ("Skills", "Use skills."),
    ]


def test_bedrock_system_text_blocks_without_type_feed_the_prompt_map():
    body = {
        "system": [{"text": f"{SOUL_TEXT}\n\n{HELP_TEXT}"}, {"cachePoint": {"type": "default"}}],
        "messages": [{"role": "user", "content": [{"text": "Hi"}]}],
        "inferenceConfig": {"maxTokens": 10},
    }
    messages = api._normalized_messages(body)
    sections = api._prompt_sections(messages)
    assert [(s["title"], s["content"]) for s in sections] == [("SOUL.md", SOUL_TEXT), ("Core instructions", HELP_TEXT)]
    assert api._body_options(body) == {"inferenceConfig": {"maxTokens": 10}}


@pytest.mark.parametrize("system", [None, "", []])
def test_empty_top_level_system_adds_no_message(system):
    body = {"system": system, "messages": [{"role": "user", "content": "Hi"}]}
    assert [m["role"] for m in api._normalized_messages(body)] == ["user"]
    assert "system" in api._body_options(body)


def test_dump_detail_moves_top_level_system_from_options_to_messages(tmp_path):
    hermes_home = tmp_path / "home"
    (hermes_home / "sessions").mkdir(parents=True)
    dump = {
        "timestamp": "2026-12-20T00:00:00",
        "session_id": "s",
        "request": {"body": {"model": "m", "system": "Persona.", "messages": [{"role": "user", "content": "Hi"}]}},
    }
    name = "request_dump_s_20261220_000000_000000.json"
    (hermes_home / "sessions" / name).write_text(json.dumps(dump), encoding="utf-8")
    with patch.object(api, "get_hermes_home", return_value=hermes_home):
        detail = api.get_dump(name)
    assert detail["request"]["body_options"] == {"model": "m"}
    assert detail["messages"][0]["_request_field"] == "system"
    assert detail["meta"]["message_count"] == 2


def test_tool_flow_pairs_results_and_reports_missing_and_orphaned_results():
    body = sample_body()
    messages = api._normalized_messages(body)
    analysis = api._analyze_request(body, messages)
    flows = {flow["call_id"]: flow for flow in analysis["tool_interactions"]}
    assert flows["call-1"]["name"] == "waffle_lookup"
    assert flows["call-1"]["call_message_index"] == 2
    assert flows["call-1"]["status"] == "matched"
    assert flows["call-1"]["arguments"] == {"crispy": True}
    assert flows["call-1"]["results"] == [{"message_index": 3, "name": "waffle_lookup", "content": '{"count":3}'}]
    assert flows["call-2"]["status"] == "missing_result"
    assert flows["call-2"]["results"] == []
    assert analysis["orphan_tool_results"] == [{"call_id": "orphan-9", "message_index": 4, "name": "ghost_tool", "content": "boo"}]


def test_responses_function_outputs_inherit_tool_name_from_matching_call_id():
    body = {
        "model": "gpt-test",
        "input": [
            {"type": "function_call", "call_id": "call-1", "name": "search_files", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call-1", "output": '{"total_count": 3}'},
        ],
    }
    messages = api._normalized_messages(body)
    assert messages[0]["tool_calls"][0]["function"]["name"] == "search_files"
    assert messages[1]["role"] == "tool"
    assert messages[1]["name"] == "search_files"
    assert messages[1]["tool_call_id"] == "call-1"


def test_tool_results_inherit_matching_call_arguments_for_collapsed_headers():
    body = {
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-skill",
                        "type": "function",
                        "function": {"name": "skill_view", "arguments": '{"name":"local:github-local-patterns"}'},
                    },
                    {
                        "id": "call-file",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"/tmp/example.md"}'},
                    },
                ],
            },
            {"role": "tool", "name": "skill_view", "tool_call_id": "call-skill", "content": '{"success":true}'},
            {"role": "tool", "name": "read_file", "tool_call_id": "call-file", "content": "file contents"},
        ]
    }
    messages = api._normalized_messages(body)
    assert messages[1]["_tool_call"]["function"]["arguments"] == '{"name":"local:github-local-patterns"}'
    assert messages[2]["_tool_call"]["function"]["arguments"] == '{"path":"/tmp/example.md"}'


def test_responses_instructions_and_input_get_composition_and_prompt_map():
    body = {
        "model": "gpt-test",
        "instructions": "Base instructions\n\n# Tool-use enforcement\nUse tools.",
        "input": [
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": "Answer"},
            {"role": "user", "content": "Latest"},
        ],
        "tools": [],
    }
    messages = api._normalized_messages(body)
    analysis = api._analyze_request(body, messages)
    parts = {part["key"]: part for part in analysis["composition"]["parts"]}
    assert parts["instructions"]["message_indices"] == [0]
    assert parts["history"]["message_indices"] == [1, 2]
    assert parts["current_user"]["message_indices"] == [3]
    assert [section["title"] for section in analysis["prompt_sections"]] == ["Core instructions", "Tool-use enforcement"]


@pytest.mark.parametrize(
    "field,role,block_type",
    [("input", "developer", "input_text"), ("messages", "developer", "text"), ("messages", "system", "text")],
)
def test_prompt_map_reads_instruction_blocks_without_counting_them_as_history(field, role, block_type):
    body = {
        field: [
            {"role": "user", "content": "Old prompt"},
            {
                "type": "message",
                "role": role,
                "content": [
                    {"type": block_type, "text": "Core policy.\n# Skills\nUse the catalog."},
                    {"type": block_type, "text": "# Execution discipline\nVerify results."},
                ],
            },
            {"role": "user", "content": "# Not instructions\nQuestion"},
        ]
    }
    messages = api._normalized_messages(body)
    analysis = api._analyze_request(body, messages)
    assert [(s["message_index"], s["title"], s["content"]) for s in analysis["prompt_sections"]] == [
        (1, "Core instructions", "Core policy."),
        (1, "Skills", "Use the catalog."),
        (1, "Execution discipline", "Verify results."),
    ]
    parts = {part["key"]: part["message_indices"] for part in analysis["composition"]["parts"]}
    assert parts["instructions"] == [1]
    assert parts["history"] == [0]
    assert parts["current_user"] == [2]
    assert messages[1]["content"] == body[field][1]["content"]
