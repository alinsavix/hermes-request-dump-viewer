"""Reject accidental captures before commit. pre-commit supplies staged files."""

import json
import sys
from pathlib import Path


def is_private(path: Path) -> bool:
    name = path.name.casefold()
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    if name.startswith("request_dump_") and name.endswith(".json"):
        return True
    if name in {"auth.json", "state.db", "state.db-wal", "state.db-shm"}:
        return True
    if path.suffix.lower() != ".json":
        return False
    # Reject renamed dumps and redacted exports too: both can contain prompts.
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        return True  # Fail closed; check-json reports syntax errors separately.
    if not isinstance(data, dict) or not isinstance(data.get("request"), dict):
        return False
    return ("session_id" in data and "body" in data["request"]) or {"meta", "messages", "analysis"} <= data.keys()


if __name__ == "__main__":
    blocked = [name for name in sys.argv[1:] if is_private(Path(name))]
    for name in blocked:
        print(f"Refusing possible private data or invalid JSON: {name!r}. Use a synthetic fixture instead.", file=sys.stderr)
    sys.exit(bool(blocked))
