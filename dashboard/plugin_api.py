"""Read-only backend for the Hermes request-dump desktop viewer."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from bisect import bisect_left
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

try:
    from hermes_constants import get_hermes_home
except ImportError:  # pragma: no cover - local test fallback

    def get_hermes_home() -> Path:
        return Path.home() / ".hermes"


class EscapedJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        # JSON can carry escaped lone surrogate code units, but UTF-8 cannot.
        # Escape them on the wire instead of replacing/removing original data;
        # this applies to keys, normal views and the intentional raw export.
        return json.dumps(content, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


router = APIRouter(default_response_class=EscapedJSONResponse)
_FILE_RE = re.compile(r"^request_dump_[A-Za-z0-9_.-]+\.json$")
_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_SECRET_KEYS = {
    "authorization",
    "proxy_authorization",
    "api_key",
    "x_api_key",
    "cookie",
    "set_cookie",
    "access_token",
    "client_secret",
    "password",
    "token",
    "x_auth_token",
    "refresh_token",
}
_REDACTED = "••••••••"
_MAX_FILE_BYTES = 32 * 1024 * 1024
_STATE_FILE = "request-dump-viewer-state.json"


class CaptureState(BaseModel):
    enabled: bool = Field(strict=True)


def _root() -> Path:
    return Path(get_hermes_home()) / "sessions"


def _state_path() -> Path:
    try:
        from plugins.plugin_storage import plugin_data_dir
    except ImportError:  # pragma: no cover - local test fallback
        return Path(get_hermes_home()) / "plugin-data" / "request-dump-viewer" / _STATE_FILE
    return plugin_data_dir("request-dump-viewer") / _STATE_FILE


def _check_state_path(path: Path) -> None:
    """Reject links/special files in the control path under the trusted home."""
    for target, expected in ((path.parent, stat.S_ISDIR), (path, stat.S_ISREG)):
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            continue
        if not expected(mode):
            raise OSError("Unsafe capture state path type")


def _read_capture_state() -> tuple[bool, str]:
    try:
        path = _state_path()
        _check_state_path(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
            return data["enabled"], "control_file"
        return False, "invalid"
    except FileNotFoundError:
        return False, "missing"
    except (ValueError, UnicodeError):
        return False, "invalid"
    except OSError:
        return False, "unavailable"


def _write_capture_state(enabled: bool) -> None:
    path = _state_path()
    payload = json.dumps({"enabled": enabled}, indent=2) + "\n"
    tmp_name: str | None = None
    try:
        _check_state_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            tmp_name = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        _check_state_path(path)
        os.replace(tmp_name, path)
    except OSError as exc:
        if tmp_name:
            with contextlib.suppress(OSError):
                Path(tmp_name).unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Could not save capture state: {exc}") from exc


@router.get("/capture")
def get_capture_state():
    enabled, source = _read_capture_state()
    # This is requested state, not acknowledgement from any gateway process.
    # In particular this process cannot inspect the gateway startup environment.
    return {"enabled": enabled, "source": source, "effective_enabled": None}


@router.put("/capture")
def set_capture_state(state: CaptureState):
    _write_capture_state(state.enabled)
    return get_capture_state()


def _dump_path(name: str) -> Path:
    if not _FILE_RE.fullmatch(name):
        raise HTTPException(status_code=400, detail="Invalid request dump filename")
    path = _root() / name
    if path.is_symlink() or not path.is_file():
        raise HTTPException(status_code=404, detail="Request dump not found")
    if path.stat().st_size > _MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Request dump exceeds 32 MiB viewer limit")
    return path


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Nonfinite JSON number")
    return value


def _strict_json_loads(text: str) -> Any:
    # parse_float also rejects exponent overflow; parse_constant alone does not.
    return json.loads(text, parse_float=_finite_float, parse_constant=_finite_float)


def _load(name: str) -> dict[str, Any]:
    try:
        value = _strict_json_loads(_dump_path(name).read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(status_code=422, detail=f"{name}: invalid UTF-8 JSON") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail=f"{name}: request dump root must be an object")
    return value


def _redact(value: Any, key: str = "") -> Any:
    if key.casefold().replace("-", "_") in _SECRET_KEYS:
        return _REDACTED
    if isinstance(value, dict):
        return {k: _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        # Tool arguments/results often embed structured credentials in JSON
        # strings. Preserve their transport type (and untouched formatting).
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            pass
        else:
            safe = _redact(parsed)
            if safe != parsed:
                return json.dumps(safe, ensure_ascii=False)
    if isinstance(value, str):
        if value.startswith(("/", "?")) and not any(character.isspace() for character in value):
            return _redact_url(value)
        return _redact_urls_in_text(value)
    return value


_URL_MARKER_RE = re.compile(r"://|(?<!\S)//")
_SCHEME_CHAR_RE = re.compile(r"[a-z0-9+.-]", re.IGNORECASE)
_SCHEME_START_RE = re.compile(r"\b[a-z]", re.IGNORECASE)
_URL_TAIL_RE = re.compile(r"[^\s<>\"']+")


def _redact_urls_in_text(value: str) -> str:
    # Find the delimiter FIRST. Trying an unbounded scheme at every word
    # boundary makes ordinary dot-separated text quadratic. Backward scheme
    # scans stop at delimiters; consumed URL bodies are never scanned again.
    chunks = []
    copied = cursor = 0
    while match := _URL_MARKER_RE.search(value, cursor):
        cursor = match.end()
        start = match.start()
        if match.group() == "://":
            while start > copied and _SCHEME_CHAR_RE.fullmatch(value[start - 1]):
                start -= 1
            scheme = _SCHEME_START_RE.search(value, start, match.start())
            if scheme is None:
                continue
            start = scheme.start()
        tail = _URL_TAIL_RE.match(value, cursor)
        if tail is None:
            continue
        cursor = tail.end()
        chunks.extend((value[copied:start], _redact_url(value[start:cursor])))
        copied = cursor
    if not chunks:
        return value
    chunks.append(value[copied:])
    return "".join(chunks)


def _redact_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        query = parse_qsl(parts.query, keep_blank_values=True)
        safe_query = [
            (name, _REDACTED if name.casefold().replace("-", "_") in _SECRET_KEYS | {"key"} else item) for name, item in query
        ]
        netloc = _REDACTED + "@" + parts.netloc.rsplit("@", 1)[1] if "@" in parts.netloc else parts.netloc
        if safe_query != query or netloc != parts.netloc:
            return urlunsplit((parts.scheme, netloc, parts.path, urlencode(safe_query), parts.fragment))
    except ValueError:
        # Unparseable authorities may contain credentials: clear only this
        # unsafe URL token, not the diagnostic text around it.
        return _REDACTED
    return value


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, indent=2)


_BODY_CONTENT_KEYS = frozenset({"messages", "input", "instructions", "tools"})


def _has_top_level_system(body: dict[str, Any]) -> bool:
    return isinstance(body.get("messages"), list) and body.get("system") not in (None, "", [])


def _body_options(body: dict[str, Any]) -> dict[str, Any]:
    """Request fields other than the prompt, history and tool schemas."""
    folded = _BODY_CONTENT_KEYS | ({"system"} if _has_top_level_system(body) else set())
    return {key: value for key, value in body.items() if key not in folded}


def _normalized_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return one viewer shape for Chat Completions and Responses requests.

    Responses requests put the system/developer-equivalent prompt in the
    top-level ``instructions`` field and put history in ``input``.  Fold the
    instructions into a synthetic system message so the existing message
    viewer can display it without changing the Chat Completions path.
    """
    # Non-object request/body values have no message fields. Normal views
    # consistently treat them as empty; raw access retains the original shape.
    if not isinstance(body, dict):
        return []
    messages = body.get("messages")
    if isinstance(messages, list):
        normalized_messages = [item for item in messages if isinstance(item, dict)]
        if _has_top_level_system(body):
            # Anthropic Messages and Bedrock Converse carry the system prompt in
            # a top-level ``system`` field (a string or a list of blocks) rather
            # than as a message. Fold it in like Responses ``instructions``.
            normalized_messages.insert(0, {"role": "system", "content": body["system"], "_request_field": "system"})
        return _link_tool_results(normalized_messages)

    inputs = body.get("input")
    if isinstance(inputs, str):
        inputs = [{"role": "user", "content": inputs}]
    normalized: list[dict[str, Any]] = []
    instructions = body.get("instructions")
    if instructions is not None:
        normalized.append(
            {
                "role": "system",
                "content": instructions,
                "_responses_kind": "instructions",
            }
        )

    if not isinstance(inputs, list):
        return normalized

    # Responses API output records carry only call_id; recover the human tool
    # name from the matching function_call record elsewhere in the input.
    call_names = {
        str(item.get("call_id")): str(item.get("name"))
        for item in inputs
        if isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("call_id") is not None
        and item.get("name") is not None
    }

    for item in inputs:
        if not isinstance(item, dict):
            normalized.append({"role": "input", "content": item})
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            normalized.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": item.get("call_id"),
                            "type": "function",
                            "function": {
                                "name": item.get("name"),
                                "arguments": item.get("arguments", "{}"),
                            },
                        }
                    ],
                }
            )
        elif item_type == "function_call_output":
            call_id = item.get("call_id")
            normalized.append(
                {
                    "role": "tool",
                    "name": call_names.get(str(call_id)) if call_id is not None else None,
                    "content": item.get("output", ""),
                    "tool_call_id": call_id,
                }
            )
        elif item_type == "reasoning":
            # Keep the provider's reasoning record visible, but label it
            # explicitly.  encrypted_content is intentionally not decoded.
            normalized.append(
                {
                    "role": "reasoning",
                    "content": {
                        "summary": item.get("summary", []),
                        "encrypted_content": item.get("encrypted_content"),
                    },
                }
            )
        elif item_type == "message":
            normalized.append(
                {
                    "role": item.get("role", "assistant"),
                    "content": item.get("content", ""),
                    **({"status": item["status"]} if "status" in item else {}),
                    **({"phase": item["phase"]} if "phase" in item else {}),
                }
            )
        elif "role" in item:
            normalized.append(item)
        else:
            normalized.append(
                {
                    "role": str(item_type or "input"),
                    "content": {k: v for k, v in item.items() if k != "type"},
                }
            )
    return _link_tool_results(normalized)


def _link_tool_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach each result's originating call for compact UI labels."""
    calls_by_id: dict[str, dict[str, Any]] = {}
    for message in messages:
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_id = call.get("id") or call.get("call_id")
            if call_id is not None:
                calls_by_id[str(call_id)] = call

    linked: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        call_id = item.get("tool_call_id")
        matching_call = calls_by_id.get(str(call_id)) if call_id is not None else None
        if item.get("role") == "tool" and matching_call is not None:
            item["_tool_call"] = matching_call
            fn = matching_call.get("function")
            if not item.get("name") and isinstance(fn, dict) and fn.get("name"):
                item["name"] = fn["name"]
        linked.append(item)
    return linked


def _persisted_session_messages(session_id: str) -> list[dict[str, Any]]:
    """Read the session's persisted records without blocking or modifying Hermes."""
    database = Path(get_hermes_home()) / "state.db"
    if not database.is_file():
        return []
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(messages)")}
        required = {"id", "session_id", "role", "content", "timestamp", "active"}
        if not required <= columns:
            return []
        visibility = "(active = 1 OR compacted = 1)" if "compacted" in columns else "active = 1"
        optional = {
            name: name if name in columns else f"NULL AS {name}"
            for name in ("tool_calls", "tool_name", "tool_call_id", "_compressed_summary")
        }
        rows = connection.execute(
            "SELECT id, role, content, timestamp, "
            f"{optional['tool_calls']}, {optional['tool_name']}, {optional['tool_call_id']}, "
            f"{optional['_compressed_summary']} "
            # Insertion order, as Hermes uses for model history. ``display_order``
            # is the chat transcript's order: compaction gives rewritten rows
            # their original slots, which no longer matches what the model saw.
            f"FROM messages WHERE session_id = ? AND {visibility} ORDER BY id",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        if connection is not None:
            connection.close()

    messages = []
    for row in rows:
        tool_calls = row["tool_calls"]
        if isinstance(tool_calls, str):
            with contextlib.suppress(ValueError, TypeError):
                tool_calls = json.loads(tool_calls)
        message = {"role": row["role"], "content": row["content"]}
        if isinstance(tool_calls, list):
            message["tool_calls"] = tool_calls
        if row["tool_name"] is not None:
            message["name"] = row["tool_name"]
        if row["tool_call_id"] is not None:
            message["tool_call_id"] = row["tool_call_id"]
        messages.append(
            {
                "id": row["id"],
                "timestamp": row["timestamp"],
                "context_compressed": bool(row["_compressed_summary"]),
                "message": message,
            }
        )
    return messages


def _attach_persisted_timestamps(session_id: Any, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add persisted timestamps to request entries when their session records match."""
    if not isinstance(session_id, str):
        return messages
    persisted = _persisted_session_messages(session_id)
    if not persisted:
        return messages

    enriched = [dict(message) for message in messages]
    cursor = 0
    for message in enriched:
        identity = _message_identity(message)
        fingerprint = _message_fingerprint(message)
        match_index = next(
            (
                index
                for index in range(cursor, len(persisted))
                if (
                    (identity is not None and _message_identity(persisted[index]["message"]) == identity)
                    or (identity is None and _message_fingerprint(persisted[index]["message"]) == fingerprint)
                )
            ),
            None,
        )
        if match_index is None:
            continue
        record = persisted[match_index]
        timestamp = record["timestamp"]
        message["state_message_id"] = record["id"]
        if isinstance(timestamp, (int, float)) and math.isfinite(timestamp):
            message["persisted_at"] = timestamp
        cursor = match_index + 1
    # A compression summary is recognized by its content alone, so a message
    # that failed to match earlier cannot hide the boundary.
    summaries = {
        (record["message"]["role"], _content_text(record["message"]["content"]))
        for record in persisted
        if record["context_compressed"] and _content_text(record["message"]["content"]).strip()
    }
    for message in enriched:
        if summaries and (message.get("role"), _content_text(message.get("content"))) in summaries:
            message["context_compressed"] = True
    return enriched


def _compact_text(value: Any) -> str:
    """Return stable text for request-size estimates and UI previews."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


def _estimated_tokens(characters: int) -> int:
    """Cheap provider-neutral token estimate, explicitly labelled in the UI."""
    return (max(0, characters) + 3) // 4


def _message_characters(message: dict[str, Any]) -> int:
    return len(_compact_text(message))


def _prompt_category(title: str) -> str:
    value = title.casefold()
    if value == "core instructions":
        return "Core prompt"
    if value == "project context" or _PROMPT_CONTEXT_FILE_RE.match(f"## {title}"):
        return "Project context"
    if value.startswith("plugin context:"):
        return "Plugin context"
    if "memory" in value and "tool" not in value:
        return "Persistent memory"
    if "user profile" in value:
        return "User profile"
    if "session context" in value:
        return "Session context"
    if "skill" in value or "available_skills" in value:
        return "Skills"
    if any(token in value for token in ("soul", "who you are", "identity", "voice style")):
        return "Identity & voice"
    if any(
        token in value
        for token in (
            "finishing the job",
            "parallel tool",
            "tool-use enforcement",
            "execution discipline",
            "skill safety",
            "verification",
            "prerequisite",
            "missing context",
            "missing_context",
        )
    ):
        return "Operating rules"
    if "tool" in value:
        return "Tool instructions"
    return "Injected instructions"


_INSTRUCTION_ROLES = ("system", "developer")


def _prompt_blocks(content: Any) -> list[str]:
    """Instruction text per provider block, leaving the blocks intact in Messages.

    Bedrock Converse text blocks have no ``type``; its ``cachePoint`` blocks
    carry no text and are skipped.
    """
    if not isinstance(content, list):
        return [_content_text(content)]
    blocks = []
    for block in content:
        if isinstance(block, str):
            blocks.append(block)
        elif isinstance(block, dict) and block.get("type", "text") in ("input_text", "text") and isinstance(block.get("text"), str):
            blocks.append(block["text"])
    return blocks


def _prompt_text(content: Any) -> str:
    """Read the actual instruction text, leaving provider blocks intact in Messages."""
    return "\n".join(_prompt_blocks(content))


_PROMPT_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_PROMPT_BARE_TITLE_RE = re.compile(
    r"^(MEMORY \(your personal notes\)|USER PROFILE \(who the user is\)|Current Session Context)(?:\s+\[[^\]]+\])?\s*$",
    re.IGNORECASE,
)
# Hermes frames each built-in memory block (MEMORY.md / USER.md) with a rule of
# box-drawing characters above and below the title line.
_PROMPT_MEMORY_RULE_RE = re.compile(r"^═{10,}\s*$")
# Project context files are rendered as ``## <label>`` where the label is the
# file name or its path relative to the working directory.
_PROMPT_CONTEXT_FILE_RE = re.compile(
    r"^##\s+((?:.*[\\/])?(?:AGENTS\.override\.md|AGENTS\.md|agents\.md|CLAUDE\.md|claude\.md|"
    r"\.hermes\.md|HERMES\.md|\.cursorrules|[^\\/]+\.mdc))\s*$"
)
# Hermes-generated headings that can follow a context file. A file's own
# headings stay inside its entry; these mark where the file ends.
_PROMPT_HERMES_HEADINGS = frozenset(
    {"project context", "skills", "skills (mandatory)", "pruned skills", "hermes runtime environment"}
)
# SOUL.md (or the default identity) is the unheaded first block of the system
# prompt. Hermes always places this help paragraph directly after it.
# Anthropic OAuth requests rename "Hermes Agent" to "Claude Code" in the system prompt.
_PROMPT_HELP_GUIDANCE_RE = re.compile(r"^For help with (?:Hermes Agent|Claude Code) itself\b")
_OAUTH_IDENTITY_REPLACEMENTS = (("Hermes Agent", "Claude Code"), ("Hermes agent", "Claude Code"), ("Nous Research", "Anthropic"))
_PROMPT_WORKSPACE_PREFIX = "Workspace (snapshot at session start"
_PROMPT_SESSION_PREFIXES = ("Active Hermes profile:", "Conversation started:")
_PROMPT_SESSION_TITLE = "Session context"
# Plugin system-prompt sections: a start/end container holding one
# ``## Plugin Context: <id>`` block per plugin, each with a length marker.
_PROMPT_PLUGIN_START = "<!-- hermes-plugin-sections:start -->"
_PROMPT_PLUGIN_END = "<!-- hermes-plugin-sections:end -->"
_PROMPT_PLUGIN_HEADING_RE = re.compile(r"^## (Plugin Context: [a-z0-9][a-z0-9._-]{0,127})\s*$")
_PROMPT_PLUGIN_CHARS_RE = re.compile(r"^<!-- hermes-plugin-section-chars:\d+ -->\s*$")


def _default_agent_identity() -> str | None:
    """Hermes's built-in identity, used when SOUL.md is missing; None outside Hermes."""
    try:
        from agent.prompt_builder import DEFAULT_AGENT_IDENTITY
    except Exception:
        return None
    return DEFAULT_AGENT_IDENTITY if isinstance(DEFAULT_AGENT_IDENTITY, str) else None


def _identity_span(lines: list[str], block_starts: list[int]) -> tuple[int, int] | None:
    """``(start, end)`` line span of the SOUL.md slot, or None if not found.

    The slot runs from the start of the provider block holding the help
    paragraph up to that paragraph. Earlier blocks (such as the Claude Code
    prefix Anthropic OAuth adds) are not part of it.
    """
    for index, line in enumerate(lines):
        if _PROMPT_HELP_GUIDANCE_RE.match(line):
            start = max((value for value in block_starts if value <= index), default=0)
            if index > start and not lines[index - 1].strip() and any(value.strip() for value in lines[start:index]):
                return start, index
            return None
    return None


def _identity_title(content: str) -> str:
    default = _default_agent_identity()
    renamed = default
    for old, new in _OAUTH_IDENTITY_REPLACEMENTS:
        renamed = renamed.replace(old, new) if renamed else renamed
    if default and content.strip() in (default.strip(), renamed.strip()):
        # Hermes uses this text when SOUL.md is absent; a seeded SOUL.md can match it exactly.
        return "SOUL.md / default identity"
    return "SOUL.md"


def _prompt_sections(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Split system/instructions messages into recognizable injected sections.

    Each injected file (SOUL.md, AGENTS.md and other project context files,
    MEMORY.md, USER.md) gets one entry, even when the file has its own headings.
    """
    heading = _PROMPT_HEADING_RE
    bare = _PROMPT_BARE_TITLE_RE
    sections: list[dict[str, Any]] = []

    def append_section(title: str, lines: list[str], message_index: int) -> None:
        content = "\n".join(lines).strip()
        if not content:
            return
        sections.append(
            {
                "id": f"prompt-{message_index}-{len(sections)}",
                "title": title,
                "category": _prompt_category(title),
                "content": content,
                "characters": len(content),
                "estimated_tokens": _estimated_tokens(len(content)),
                "message_index": message_index,
            }
        )

    def scan(lines: list[str], message_index: int, current_title: str) -> None:
        current_lines: list[str] = []
        # Inside a project context file or plugin section, the source's own
        # headings stay in its entry. Memory blocks still end at a heading so
        # an external memory provider's block is not credited to USER.md.
        in_file = False
        for index, line in enumerate(lines):
            if _PROMPT_MEMORY_RULE_RE.match(line):
                neighbours = (lines[index - 1] if index else "", lines[index + 1] if index + 1 < len(lines) else "")
                if any(bare.match(value) for value in neighbours):
                    continue  # frame of a memory block, not content of the previous section
            if _PROMPT_PLUGIN_CHARS_RE.match(line):
                continue
            file_match = _PROMPT_CONTEXT_FILE_RE.match(line) or _PROMPT_PLUGIN_HEADING_RE.match(line)
            heading_match = heading.match(line)
            bare_match = bare.match(line)
            if line.strip() in (_PROMPT_PLUGIN_START, _PROMPT_PLUGIN_END):
                title, keep_line, next_in_file = "Injected instructions", False, False
            elif file_match or bare_match:
                title, keep_line, next_in_file = (file_match or bare_match).group(1).strip(), False, bool(file_match)
            elif line.startswith(_PROMPT_WORKSPACE_PREFIX):
                title, keep_line, next_in_file = "Workspace snapshot", True, False
            elif line.startswith(_PROMPT_SESSION_PREFIXES) and current_title != _PROMPT_SESSION_TITLE:
                title, keep_line, next_in_file = _PROMPT_SESSION_TITLE, True, False
            elif heading_match and not (in_file and heading_match.group(1).strip().casefold() not in _PROMPT_HERMES_HEADINGS):
                title, keep_line, next_in_file = heading_match.group(1).strip(), False, False
            else:
                current_lines.append(line)
                continue
            append_section(current_title, current_lines, message_index)
            current_title, current_lines, in_file = title, [line] if keep_line else [], next_in_file
        append_section(current_title, current_lines, message_index)

    first_instruction = True
    for message_index, message in enumerate(messages):
        if message.get("role") not in _INSTRUCTION_ROLES:
            continue
        lines: list[str] = []
        block_starts: list[int] = []
        for block in _prompt_blocks(message.get("content")):
            block_starts.append(len(lines))
            lines.extend(block.splitlines())
        span = _identity_span(lines, block_starts) if first_instruction else None
        first_instruction = False
        if span is None:
            scan(lines, message_index, "Core instructions")
            continue
        start, end = span
        scan(lines[:start], message_index, "System prefix")
        append_section(_identity_title("\n".join(lines[start:end])), lines[start:end], message_index)
        scan(lines[end:], message_index, "Core instructions")
    return sections


def _parsed_arguments(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return _strict_json_loads(value)
    except (ValueError, TypeError):
        # Invalid/nonfinite embedded JSON is diagnostic text, not a parsed
        # object. Preserve it rather than emitting non-JSON response numbers.
        return value


def _tool_flow(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair tool calls with result messages using their provider call IDs."""
    results_by_id: dict[str, list[dict[str, Any]]] = {}
    all_results: list[dict[str, Any]] = []
    for message_index, message in enumerate(messages):
        if message.get("role") != "tool":
            continue
        result = {
            "call_id": message.get("tool_call_id"),
            "message_index": message_index,
            "name": message.get("name"),
            "content": message.get("content"),
        }
        all_results.append(result)
        if result["call_id"] is not None:
            results_by_id.setdefault(str(result["call_id"]), []).append(result)

    interactions: list[dict[str, Any]] = []
    known_ids: set[str] = set()
    for message_index, message in enumerate(messages):
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call_index, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else call
            raw_id = call.get("id") or call.get("call_id")
            call_id = str(raw_id) if raw_id is not None else f"message-{message_index}-call-{call_index}"
            if raw_id is not None:
                known_ids.add(call_id)
            results = results_by_id.get(call_id, []) if raw_id is not None else []
            status = "matched" if len(results) == 1 else "multiple_results" if len(results) > 1 else "missing_result"
            interactions.append(
                {
                    "call_id": call_id,
                    "name": fn.get("name") or call.get("name") or "tool call",
                    "call_message_index": message_index,
                    "call_index": call_index,
                    "arguments": _parsed_arguments(fn.get("arguments", call.get("arguments"))),
                    "results": [{key: result[key] for key in ("message_index", "name", "content")} for result in results],
                    "status": status,
                }
            )

    orphaned = [result for result in all_results if str(result.get("call_id")) not in known_ids]
    return interactions, orphaned


def _analyze_request(body: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Build provider-neutral composition, prompt-map, and tool-flow data."""
    instruction_indices = [i for i, message in enumerate(messages) if message.get("role") in _INSTRUCTION_ROLES]
    user_indices = [i for i, message in enumerate(messages) if message.get("role") == "user"]
    current_user_indices = user_indices[-1:] if user_indices else []
    excluded = set(instruction_indices + current_user_indices)
    history_indices = [i for i in range(len(messages)) if i not in excluded]

    option_body = _body_options(body)
    part_specs = [
        (
            "instructions",
            "Instructions / system",
            instruction_indices,
            sum(_message_characters(messages[i]) for i in instruction_indices),
        ),
        (
            "history",
            "Conversation history",
            history_indices,
            sum(_message_characters(messages[i]) for i in history_indices),
        ),
        (
            "current_user",
            "Current user input",
            current_user_indices,
            sum(_message_characters(messages[i]) for i in current_user_indices),
        ),
        ("tools", "Tool schemas", [], len(_compact_text(body.get("tools") or []))),
        ("options", "Request options", [], len(_compact_text(option_body))),
    ]
    parts = [
        {
            "key": key,
            "label": label,
            "characters": characters,
            "estimated_tokens": _estimated_tokens(characters),
            "message_indices": indices,
        }
        for key, label, indices, characters in part_specs
    ]
    total_characters = sum(part["characters"] for part in parts)
    interactions, orphaned = _tool_flow(messages)
    return {
        "composition": {
            "parts": parts,
            "total_characters": total_characters,
            "estimated_tokens": _estimated_tokens(total_characters),
            "estimation": "Characters use compact JSON; tokens use a provider-neutral 4 characters/token estimate.",
        },
        "prompt_sections": _prompt_sections(messages),
        "tool_interactions": interactions,
        "orphan_tool_results": orphaned,
    }


def _tool_names(messages: list[Any]) -> list[str]:
    names: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict):
                fn = call.get("function") or {}
                name = fn.get("name") if isinstance(fn, dict) else None
                if name and name not in names:
                    names.append(str(name))
    return names


def _summary(path: Path, include_preview: bool = False) -> dict[str, Any]:
    stat = path.stat()
    out: dict[str, Any] = {
        "file": path.name,
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
    }
    try:
        data = _load(path.name)
        request = data.get("request") if isinstance(data.get("request"), dict) else {}
        body = request.get("body") if isinstance(request.get("body"), dict) else {}
        messages = _normalized_messages(body) if isinstance(body, dict) else []
        instructions = body.get("instructions") if isinstance(body, dict) else None
        inputs = body.get("input") if isinstance(body, dict) else None
        out.update(
            {
                "timestamp": data.get("timestamp"),
                "session_id": data.get("session_id"),
                "reason": data.get("reason"),
                "method": request.get("method") if isinstance(request, dict) else None,
                # The list endpoint is fetched automatically by the dashboard;
                # never expose credentials embedded in provider URLs here.
                "url": _redact(request.get("url")) if isinstance(request, dict) else None,
                "model": body.get("model") if isinstance(body, dict) else None,
                "message_count": len(messages),
                "tool_schema_count": len(body.get("tools") or []) if isinstance(body, dict) else 0,
                "tool_names": _tool_names(messages),
                "input_format": "responses" if "input" in body else "chat_completions" if "messages" in body else "unknown",
                "instruction_length": len(instructions) if isinstance(instructions, str) else 0,
                "input_item_count": len(inputs) if isinstance(inputs, list) else (1 if isinstance(inputs, str) else 0),
            }
        )
        if include_preview:
            user = next(
                (m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"),
                None,
            )
            out["preview"] = _content_text(_redact(user.get("content")))[:240] if user else ""
    except Exception as exc:
        out["parse_error"] = str(exc)
    return _redact(out)


def _dump_sort_key(data: dict[str, Any], path: Path) -> tuple[float, str]:
    """Order dumps by their embedded timestamp, falling back to mtime."""
    try:
        sort_time = datetime.fromisoformat(str(data.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        sort_time = path.stat().st_mtime
    return sort_time, path.name


_NATIVE_DUMP_RE = re.compile(r"^request_dump_(?P<component>[A-Za-z0-9_-]+)_(?P<stamp>[0-9]{8}_[0-9]{6}_[0-9]{6})\.json$")


def _session_filename_component(session_id: str) -> str:
    """Return the stable, path-safe component used in request-dump filenames."""
    import hashlib

    raw = str(session_id or "").strip()
    sanitized = re.sub(r"[^\w-]", "_", raw).strip("._")[:96] or "session"
    if raw and sanitized == raw:
        return sanitized
    return f"{sanitized}_{hashlib.sha256(raw.encode('utf-8', errors='surrogatepass')).hexdigest()[:12]}"


def _filename_identity(path: Path) -> tuple[str, float] | None:
    # Anchor the timestamp at the RIGHT: native session IDs contain underscores.
    match = _NATIVE_DUMP_RE.fullmatch(path.name)
    if match is None:
        return None
    try:
        timestamp = datetime.strptime(match["stamp"], "%Y%m%d_%H%M%S_%f").timestamp()
    except ValueError:
        return None
    return match["component"], timestamp


def _eligible_dump_paths(root: Path) -> list[Path]:
    paths = []
    for path in root.glob("request_dump_*.json"):
        if not _FILE_RE.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_FILE_BYTES:
            paths.append(path)
    return paths


@router.get("/dumps")
def list_dumps(limit: int = Query(200, ge=1, le=1000)):
    root = _root()
    if not root.exists():
        return {"items": [], "count": 0, "total_bytes": 0, "dump_count": 0}
    paths = _eligible_dump_paths(root)

    groups: dict[str, list[Path]] = {}
    summaries: list[tuple[Path, dict[str, Any], int]] = []
    for path in paths:
        identity = _filename_identity(path)
        if identity is None:
            summaries.append((path, _summary(path, include_preview=True), 1))
        else:
            groups.setdefault(identity[0], []).append(path)
    # Validate one representative per group even beyond the response limit:
    # legacy/misfiled JSON can share a session and affect its returned count.
    for component, group in groups.items():
        group.sort(key=lambda path: path.name, reverse=True)
        failures = []
        for index, path in enumerate(group):
            summary = _summary(path, include_preview=True)
            if "parse_error" in summary:
                failures.append((path, summary, 1))
                continue
            session_id = summary.get("session_id")
            if not isinstance(session_id, str) or _session_filename_component(session_id) != component:
                # A renamed/misfiled representative invalidates the filename
                # assumption for this group. Parse it conservatively by JSON;
                # never attribute all its files to the mismatching session.
                summaries.extend(failures)
                summaries.append((path, summary, 1))
                summaries.extend((older, _summary(older, include_preview=True), 1) for older in group[index + 1 :])
                break
            # Recognized cumulative snapshots use eligible FILE count, not
            # parsed history count (including corrupt files). Old files are
            # deliberately not read or validated.
            summaries.append((path, summary, len(group)))
            break
        else:
            # With no usable representative retain the existing error rows.
            summaries.extend(failures)
    summaries.sort(
        key=lambda entry: ((_filename_identity(entry[0]) or (None, entry[0].stat().st_mtime))[1], entry[0].name),
        reverse=True,
    )
    request_counts: dict[str, int] = {}
    for _, summary, file_count in summaries:
        session_id = summary.get("session_id")
        if session_id is not None and "parse_error" not in summary:
            key = str(session_id)
            request_counts[key] = request_counts.get(key, 0) + file_count

    items: list[dict[str, Any]] = []
    seen_sessions: set[str] = set()
    for path, item, _ in summaries:
        key = str(item.get("session_id") or f"file:{path.name}")
        if key in seen_sessions:
            continue
        seen_sessions.add(key)
        item["request_count"] = request_counts.get(key, 1)
        items.append(item)
        if len(items) >= limit:
            break

    return {
        "items": items,
        "count": len(items),
        "total_bytes": sum(i["size"] for i in items),
        "dump_count": len(paths),
    }


@router.get("/sessions/{session_id}/timeline")
def get_session_timeline(session_id: str):
    """Return safe, compact metrics for each request in one session."""
    if not _SESSION_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    root = _root()
    candidates = _eligible_dump_paths(root)

    timeline: list[dict[str, Any]] = []
    component = _session_filename_component(session_id)
    # Filename filtering is only an index hint; every loaded JSON must still
    # match the requested session below. Misfiled JSON in another recognized
    # component cannot be discovered without scanning that unrelated history.
    for path in candidates:
        identity = _filename_identity(path)
        if identity is not None and identity[0] != component:
            continue
        try:
            data = _load(path.name)
        except HTTPException:
            continue
        if data.get("session_id") != session_id:
            continue
        request = data.get("request") if isinstance(data.get("request"), dict) else {}
        body = request.get("body") if isinstance(request.get("body"), dict) else None
        messages = _normalized_messages(body) if body is not None else []
        messages = _attach_persisted_timestamps(session_id, messages)
        composition = _analyze_request(body, messages)["composition"] if body is not None else None
        timestamp = data.get("timestamp")
        timeline.append(
            {
                "_sort_key": _dump_sort_key(data, path),
                "file": path.name,
                "timestamp": timestamp,
                "model": body.get("model") if body is not None else None,
                "reason": data.get("reason"),
                "message_count": len(messages),
                "size": path.stat().st_size,
                "characters": composition["total_characters"] if composition is not None else None,
                "estimated_tokens": composition["estimated_tokens"] if composition is not None else None,
            }
        )

    timeline.sort(key=lambda item: item["_sort_key"])
    compression_timestamps = sorted(
        record["timestamp"]
        for record in _persisted_session_messages(session_id)
        if record["context_compressed"] and isinstance(record["timestamp"], (int, float)) and math.isfinite(record["timestamp"])
    )
    compression_index = 0
    previous_sort_time: float | None = None
    for index, item in enumerate(timeline):
        sort_time = item.pop("_sort_key")[0]
        item["context_compressed"] = False
        while compression_index < len(compression_timestamps) and compression_timestamps[compression_index] <= sort_time:
            if previous_sort_time is not None and compression_timestamps[compression_index] > previous_sort_time:
                item["context_compressed"] = True
            compression_index += 1
        previous_sort_time = sort_time
        item["sequence"] = index + 1
        previous = timeline[index - 1] if index else None
        item["size_delta"] = item["size"] - previous["size"] if previous is not None else None
        current_tokens = item["estimated_tokens"]
        previous_tokens = previous["estimated_tokens"] if previous is not None else None
        item["token_delta"] = (
            current_tokens - previous_tokens if current_tokens is not None and previous_tokens is not None else None
        )
        item["previous_file"] = previous["file"] if previous is not None else None
        item["next_file"] = timeline[index + 1]["file"] if index + 1 < len(timeline) else None
    return _redact({"session_id": session_id, "items": timeline, "count": len(timeline)})


@router.get("/sessions/{session_id}/outcome")
def get_session_outcome(session_id: str):
    """Return the final stored assistant response for a Hermes session."""
    if not _SESSION_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid session id")
    database = Path(get_hermes_home()) / "state.db"
    if not database.is_file():
        return {"session_id": session_id, "found": False, "reason": "Session database unavailable"}
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        session = connection.execute("SELECT source, ended_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
        message = connection.execute(
            "SELECT id, content, timestamp FROM messages "
            "WHERE session_id = ? AND role = 'assistant' AND active = 1 "
            "AND TRIM(COALESCE(content, '')) <> '' ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        connection.close()
    except sqlite3.Error:
        return {"session_id": session_id, "found": False, "reason": "Session database unreadable"}
    if message is None:
        return _redact(
            {
                "session_id": session_id,
                "found": False,
                "reason": "No stored assistant response",
                "source": session["source"] if session else None,
                "ended": bool(session and session["ended_at"] is not None),
            }
        )
    return _redact(
        {
            "session_id": session_id,
            "found": True,
            "content": message["content"],
            "message_id": message["id"],
            "timestamp": message["timestamp"],
            "source": session["source"] if session else None,
            "ended": bool(session and session["ended_at"] is not None),
        }
    )


@router.delete("/dumps")
def delete_all_dumps():
    """Delete every request_dump_*.json file in the sessions directory.

    Destructive and intentionally coarse (no per-file selection) — this
    mirrors the "clean up when I'm done exploring" workflow the viewer was
    built for. Filenames are re-validated against the same pattern used for
    single-file reads so this can never touch anything outside the dump
    naming convention, even though it already only globs request_dump_*.json.
    """
    root = _root()
    if not root.exists():
        return {"deleted": 0, "failed": 0, "errors": []}
    deleted = 0
    errors: list[str] = []
    for path in sorted(root.glob("request_dump_*.json")):
        if not path.is_file() or not _FILE_RE.fullmatch(path.name):
            continue
        try:
            path.unlink()
            deleted += 1
        except OSError as exc:
            errors.append(f"{path.name}: {exc}")
    return {"deleted": deleted, "failed": len(errors), "errors": errors}


@router.get("/dumps/{name}/raw")
def get_raw_dump(name: str):
    """Return the exact on-disk request dump after normal filename and size checks."""
    return _load(name)


@router.get("/dumps/{name}")
def get_dump(name: str):
    data = _load(name)
    request = data.get("request") if isinstance(data.get("request"), dict) else {}
    body = request.get("body") if isinstance(request.get("body"), dict) else {}
    messages = _normalized_messages(body)
    messages = _attach_persisted_timestamps(data.get("session_id"), messages)
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    response = data.get("response")
    return {
        "meta": _redact(_summary(_dump_path(name), include_preview=False)),
        "request": {
            "method": _redact(request.get("method")),
            "url": _redact(request.get("url")),
            "headers": _redact(request.get("headers") or {}),
            "body_options": _redact(_body_options(body)),
        },
        "messages": _redact(messages),
        "tools": _redact(tools),
        "analysis": _redact(_analyze_request(body, messages)),
        "response": _redact(response),
        "error": _redact(data.get("error")),
    }


def _message_matching_value(message: Any) -> Any:
    if not isinstance(message, dict):
        return message
    value = dict(message)
    value.pop("_tool_call", None)
    value.pop("id", None)
    if isinstance(value.get("tool_calls"), list):
        calls = []
        for call in value["tool_calls"]:
            if isinstance(call, dict):
                call = dict(call)
                call.pop("id", None)
                call.pop("call_id", None)
                if isinstance(call.get("function"), dict):
                    fn = dict(call["function"])
                    if "arguments" in fn:
                        fn["arguments"] = _parsed_arguments(fn["arguments"])
                    call["function"] = fn
                elif "arguments" in call:
                    call["arguments"] = _parsed_arguments(call["arguments"])
            calls.append(call)
        value["tool_calls"] = calls
    value.pop("tool_call_id", None)
    return value


def _message_fingerprint(message: Any) -> str:
    return json.dumps(_message_matching_value(message), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _message_identity(message: Any) -> tuple | None:
    """Provider identity is namespaced: a call and its result are not one row."""
    if not isinstance(message, dict):
        return None
    if message.get("role") == "tool" and message.get("tool_call_id") is not None:
        return ("stable_result_id", str(message["tool_call_id"]))
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        ids = [call.get("id") or call.get("call_id") for call in calls if isinstance(call, dict)]
        if len(ids) == len(calls) and all(ids):
            return ("stable_call_id", tuple(str(value) for value in ids))
    return None


def _monotonic_backbone(pairs: dict[int, int]) -> set[int]:
    # Longest increasing subsequence of old indices in new order. Absolute
    # index shifts caused by insertions/deletions are not moves. Ties choose
    # the lower old-index tail, deterministically.
    tails: list[int] = []
    tail_rows: list[int] = []
    parents: dict[int, int | None] = {}
    for after_index in sorted(pairs):
        before_index = pairs[after_index]
        slot = bisect_left(tails, before_index)
        parents[after_index] = tail_rows[slot - 1] if slot else None
        if slot == len(tails):
            tails.append(before_index)
            tail_rows.append(after_index)
        else:
            tails[slot] = before_index
            tail_rows[slot] = after_index
    backbone: set[int] = set()
    cursor = tail_rows[-1] if tail_rows else None
    while cursor is not None:
        backbone.add(cursor)
        cursor = parents[cursor]

    return backbone


def _aligned_message_diff(previous: list[Any], current: list[Any]) -> dict[str, Any]:
    """Align raw occurrences; redact only at the response boundary.

    ``timeline`` contains one message row per logical occurrence. Move-source
    rows are references, never additional messages and never summary counts.
    ``unchanged`` excludes moved-only rows; ``modified`` and ``moved`` overlap
    for edited moves, so their sum alone is not a retained-message count.
    Removals and move sources stay in old order immediately before the next
    surviving in-order anchor, or at the tail when no such anchor remains.
    Legacy aggregate views below are compatibility-only; consumers use rows.
    """
    previous_keys = [_message_fingerprint(message) for message in previous]
    current_keys = [_message_fingerprint(message) for message in current]
    pairs: dict[int, int] = {}
    bases: dict[int, str] = {}
    used: set[int] = set()
    old_identities: dict[tuple, list[int]] = {}
    new_identities: dict[tuple, list[int]] = {}
    for messages, identities in ((previous, old_identities), (current, new_identities)):
        for index, message in enumerate(messages):
            identity = _message_identity(message)
            if identity is not None:
                identities.setdefault(identity, []).append(index)
    for identity, new_indices in new_identities.items():
        old_indices = old_identities.get(identity, [])
        # Unique identities are anchors, even when their payload changed.
        # Reused identities must wait until these anchors are all reserved.
        if len(old_indices) == len(new_indices) == 1:
            before_index, after_index = old_indices[0], new_indices[0]
            pairs[after_index] = before_index
            bases[after_index] = identity[0]
            used.add(before_index)

    # Bound Hunt-Szymanski's match-pair work across the entire request, not
    # per anchor gap. Above this budget keep a monotonic exact subset only;
    # ambiguous leftovers remain removed/added rather than speculative moves.
    # This conservative fallback need not produce a minimal edit script.
    match_budget = 250_000
    limited_old: set[int] = set()
    limited_new: set[int] = set()

    def match_exact(old_indices, new_indices, old_keys, new_keys, basis):
        nonlocal match_budget
        old_indices = [i for i in old_indices if i not in limited_old]
        new_indices = [i for i in new_indices if i not in limited_new]
        # Keys absent on the opposite side cannot participate in any LCS.
        common = {old_keys[i] for i in old_indices} & {new_keys[i] for i in new_indices}
        old_indices = [i for i in old_indices if old_keys[i] in common]
        new_indices = [i for i in new_indices if new_keys[i] in common]

        def retain(before_index, after_index):
            pairs[after_index] = before_index
            bases[after_index] = basis
            used.add(before_index)

        # Safe common edges make identical/repetitive requests linear.
        start = 0
        while start < min(len(old_indices), len(new_indices)) and old_keys[old_indices[start]] == new_keys[new_indices[start]]:
            retain(old_indices[start], new_indices[start])
            start += 1
        old_end, new_end = len(old_indices), len(new_indices)
        while old_end > start and new_end > start and old_keys[old_indices[old_end - 1]] == new_keys[new_indices[new_end - 1]]:
            old_end -= 1
            new_end -= 1
            retain(old_indices[old_end], new_indices[new_end])
        old_indices, new_indices = old_indices[start:old_end], new_indices[start:new_end]
        if not old_indices or not new_indices:
            return

        # A deletion/insertion-only subsequence has an exact linear solution,
        # even if neither edge matched. Do not approximate its move counts.
        def subsequence(short, long, short_keys, long_keys):
            matches = []
            cursor = 0
            for index in long:
                if short_keys[short[cursor]] == long_keys[index]:
                    matches.append((short[cursor], index))
                    cursor += 1
                    if cursor == len(short):
                        return matches
            return None

        if len(new_indices) <= len(old_indices):
            matches = subsequence(new_indices, old_indices, new_keys, old_keys)
            if matches is not None:
                for after_index, before_index in matches:
                    retain(before_index, after_index)
                return
        if len(old_indices) <= len(new_indices):
            matches = subsequence(old_indices, new_indices, old_keys, new_keys)
            if matches is not None:
                for before_index, after_index in matches:
                    retain(before_index, after_index)
                return

        positions: dict[Any, list[int]] = {}
        for index in old_indices:
            positions.setdefault(old_keys[index], []).append(index)
        work = sum(len(positions.get(new_keys[i], [])) for i in new_indices)
        if work > match_budget:
            cursor = -1
            for after_index in new_indices:
                candidates = positions.get(new_keys[after_index], [])
                slot = bisect_left(candidates, cursor + 1)
                if slot < len(candidates):
                    cursor = candidates[slot]
                    retain(cursor, after_index)
            limited_old.update(i for i in old_indices if i not in used)
            limited_new.update(i for i in new_indices if i not in pairs)
            return
        match_budget -= work
        # Hunt-Szymanski LCS for the bounded, nontrivial middle.
        tails = []
        links = []
        for after_index in new_indices:
            for before_index in reversed(positions.get(new_keys[after_index], [])):
                slot = bisect_left(tails, before_index)
                link = (before_index, after_index, links[slot - 1] if slot else None)
                if slot == len(tails):
                    tails.append(before_index)
                    links.append(link)
                else:
                    tails[slot] = before_index
                    links[slot] = link
        link = links[-1] if links else None
        while link is not None:
            before_index, after_index, link = link
            retain(before_index, after_index)
        # Reverse once, pop from the end: FIFO recovery must not shift a
        # repetitive list on every removal (another quadratic operation).
        remaining: dict[Any, list[int]] = {}
        for index in reversed(old_indices):
            if index not in used:
                remaining.setdefault(old_keys[index], []).append(index)
        for index in new_indices:
            candidates = remaining.get(new_keys[index], [])
            if index not in pairs and candidates:
                retain(candidates.pop(), index)

    def match_anchored_exact(old_indices, new_indices, old_keys, new_keys, basis):
        if not old_indices or not new_indices:
            return
        # Repeated equal payloads prefer their occurrence on the correct side
        # of surviving stable-ID anchors, rather than stealing an earlier copy.
        anchors = [(pairs[index], index) for index in sorted(_monotonic_backbone(pairs))]
        old_start = new_start = -1
        for old_end, new_end in [*anchors, (len(previous), len(current))]:
            match_exact(
                [
                    i
                    for i in old_indices[bisect_left(old_indices, old_start + 1) : bisect_left(old_indices, old_end)]
                    if i not in used
                ],
                [
                    i
                    for i in new_indices[bisect_left(new_indices, new_start + 1) : bisect_left(new_indices, new_end)]
                    if i not in pairs
                ],
                old_keys,
                new_keys,
                basis,
            )
            old_start, new_start = old_end, new_end
        # Exact occurrences crossing an anchor can still be real moves.
        match_exact(
            [i for i in old_indices if i not in used], [i for i in new_indices if i not in pairs], old_keys, new_keys, basis
        )

    shared_identities = old_identities.keys() & new_identities.keys()

    def exact_key(message, fingerprint, side, index):
        identity = _message_identity(message)
        if identity is None and isinstance(message, dict) and message.get("role") == "tool":
            # Unknown result provenance cannot be inferred from equal output.
            return (side, index)
        return (identity, fingerprint)

    # Align ALL exact evidence together before reserving reused identities.
    # A prefix/suffix in a tool-only projection is not a safe common edge:
    # it can steal an occurrence across an intervening ordinary message.
    # Strict IDs plus fingerprints preserve that order without rekeying calls
    # or guessing edits; unique-ID edits above remain reserved anchors.
    old_exact_keys = [exact_key(message, previous_keys[i], "old", i) for i, message in enumerate(previous)]
    new_exact_keys = [exact_key(message, current_keys[i], "new", i) for i, message in enumerate(current)]
    match_anchored_exact(
        [i for i in range(len(previous)) if i not in used],
        [i for i in range(len(current)) if i not in pairs],
        old_exact_keys,
        new_exact_keys,
        "canonical_exact",
    )
    for after_index in pairs:
        identity = _message_identity(current[after_index])
        if identity is not None:
            bases[after_index] = identity[0]
    for identity in sorted(shared_identities):
        old_remaining = [i for i in old_identities[identity] if i not in used and i not in limited_old]
        new_remaining = [i for i in new_identities[identity] if i not in pairs and i not in limited_new]
        if len(old_remaining) == len(new_remaining) == 1:
            before_index, after_index = old_remaining[0], new_remaining[0]
            pairs[after_index] = before_index
            bases[after_index] = identity[0]
            used.add(before_index)

    # A leftover occurrence of a surviving identity cannot be rekeyed to a
    # conflicting call merely because its ID-stripped payload is equal.
    def canonical_key(message, fingerprint):
        identity = _message_identity(message)
        return (fingerprint, identity if identity in shared_identities else None)

    # Calls must be aligned before results: equal generic outputs such as "ok"
    # are not identity evidence when they originate from unrelated calls.
    def is_result(message):
        return isinstance(message, dict) and message.get("role") == "tool"

    match_anchored_exact(
        [i for i, message in enumerate(previous) if i not in used and not is_result(message)],
        [i for i, message in enumerate(current) if i not in pairs and not is_result(message)],
        [canonical_key(message, previous_keys[i]) for i, message in enumerate(previous)],
        [canonical_key(message, current_keys[i]) for i, message in enumerate(current)],
        "canonical_exact",
    )
    old_provenance = {}
    new_provenance = {}
    for after_index, before_index in pairs.items():
        old_identity = _message_identity(previous[before_index])
        new_identity = _message_identity(current[after_index])
        if old_identity and new_identity and old_identity[0] == new_identity[0] == "stable_call_id":
            for offset, (old_id, new_id) in enumerate(zip(old_identity[1], new_identity[1], strict=True)):
                old_provenance[old_id] = (before_index, after_index, offset)
                new_provenance[new_id] = (before_index, after_index, offset)

    def result_key(message, fingerprint, provenance, side, index):
        call_id = message.get("tool_call_id")
        origin = provenance.get(str(call_id)) if call_id is not None else None
        # Unknown provenance is deliberately not guessed from name/output.
        return (fingerprint, origin if origin is not None else (side, index))

    old_result_keys = {
        i: result_key(message, previous_keys[i], old_provenance, "old", i)
        for i, message in enumerate(previous)
        if is_result(message)
    }
    new_result_keys = {
        i: result_key(message, current_keys[i], new_provenance, "new", i) for i, message in enumerate(current) if is_result(message)
    }
    match_anchored_exact(
        [i for i in old_result_keys if i not in used],
        [i for i in new_result_keys if i not in pairs],
        old_result_keys,
        new_result_keys,
        "canonical_exact_provenance",
    )

    # The sole system/developer message at the same absolute slot is an
    # explicit instruction-slot identity, not a generic same-role edit guess.
    for role in ("system", "developer"):
        old_slots = [i for i, message in enumerate(previous) if isinstance(message, dict) and message.get("role") == role]
        new_slots = [i for i, message in enumerate(current) if isinstance(message, dict) and message.get("role") == role]
        if len(old_slots) == len(new_slots) == 1 and old_slots == new_slots:
            index = old_slots[0]
            if index not in used and index not in pairs:
                pairs[index] = index
                bases[index] = "unique_instruction_slot"
                used.add(index)

    backbone = _monotonic_backbone(pairs)

    rows = []
    for after_index, message in enumerate(current):
        before_index = pairs.get(after_index)
        status = ["added"]
        if before_index is not None:
            changed = previous_keys[before_index] != current_keys[after_index]
            status = ["modified"] if changed else []
            if after_index not in backbone:
                status.append("moved")
            if not status:
                status = ["unchanged"]
        rows.append(
            {
                "kind": "message",
                "id": f"message-{before_index}-{after_index}",
                "before_index": before_index,
                "after_index": after_index,
                "before": previous[before_index] if before_index is not None else None,
                "after": message,
                "status": status,
                "match_basis": bases.get(after_index, "unmatched"),
            }
        )

    destinations = {before_index: after_index for after_index, before_index in pairs.items()}
    gaps: dict[int, list[dict[str, Any]]] = {}
    next_anchor = len(current)
    for before_index in reversed(range(len(previous))):
        after_index = destinations.get(before_index)
        if after_index in backbone:
            next_anchor = after_index
            continue
        if after_index is None:
            row = {
                "kind": "message",
                "id": f"message-{before_index}-none",
                "before_index": before_index,
                "after_index": None,
                "before": previous[before_index],
                "after": None,
                "status": ["removed"],
                "match_basis": "unmatched",
            }
        else:
            row = {
                "kind": "move_source",
                "id": f"source-{before_index}-{after_index}",
                "target_id": rows[after_index]["id"],
                "before_index": before_index,
                "after_index": after_index,
            }
        gaps.setdefault(next_anchor, []).append(row)
    timeline = []
    for after_index, row in enumerate(rows):
        timeline.extend(reversed(gaps.get(after_index, [])))
        timeline.append(row)
    timeline.extend(reversed(gaps.get(len(current), [])))
    summary = {
        key: sum(key in row.get("status", []) for row in timeline) for key in ("unchanged", "modified", "moved", "added", "removed")
    }
    return {
        "timeline": timeline,
        "summary": summary,
        "unchanged_count": summary["unchanged"],
        "unchanged_blocks": [
            {"before_start": row["before_index"], "after_start": row["after_index"], "count": 1}
            for row in timeline
            if row.get("status") == ["unchanged"]
        ],
        "moved_messages": [row for row in rows if "moved" in row["status"]],
        "edited_messages": [row for row in timeline if "modified" in row.get("status", [])],
        "removed_messages": [
            {"index": row["before_index"], "message": row["before"]} for row in timeline if "removed" in row.get("status", [])
        ],
        "added_messages": [
            {"index": row["after_index"], "message": row["after"]} for row in timeline if "added" in row.get("status", [])
        ],
    }


@router.get("/dumps/{name}/diff")
def get_diff(name: str):
    current_path = _dump_path(name)
    current = _load(name)
    session_id = current.get("session_id")
    session_dumps: list[tuple[tuple[float, str], Path]] = []
    for path in _root().glob("request_dump_*.json"):
        if path.is_symlink() or not path.is_file() or not _FILE_RE.fullmatch(path.name):
            continue
        try:
            candidate = _load(path.name)
            if candidate.get("session_id") == session_id:
                session_dumps.append((_dump_sort_key(candidate, path), path))
        except HTTPException:
            continue
    session_dumps.sort(key=lambda item: item[0])
    current_index = next(
        (index for index, (_, path) in enumerate(session_dumps) if path == current_path),
        None,
    )
    previous_path = session_dumps[current_index - 1][1] if current_index is not None and current_index > 0 else None
    current_request = current.get("request")
    current_body = current_request.get("body") if isinstance(current_request, dict) else {}
    current_messages = _normalized_messages(current_body)
    previous_messages: list[Any] = []
    if previous_path:
        previous = _load(previous_path.name)
        previous_request = previous.get("request")
        previous_body = previous_request.get("body") if isinstance(previous_request, dict) else {}
        previous_messages = _normalized_messages(previous_body)
    # Match raw payloads first: credential-only changes must not disappear.
    # Redact the entire response, including every compatibility view and row.
    diff = _aligned_message_diff(previous_messages, current_messages)
    return _redact(
        {
            "schema_version": 2,
            "previous_file": previous_path.name if previous_path else None,
            "previous_sequence": current_index if current_index is not None and current_index > 0 else None,
            "previous_count": len(previous_messages),
            "current_count": len(current_messages),
            **diff,
        }
    )
