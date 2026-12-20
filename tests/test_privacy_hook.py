"""Only synthetic files: never inspect the developer's real captures."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).parent / "checks" / "check_private_data.py"


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("request_dump_sample.json", {}),
        (".env.local", {}),
        ("renamed.json", {"session_id": "a", "request": {"body": {"input": ["sample-private-text"]}}}),
        ("export.json", {"meta": {}, "messages": [], "request": {}, "analysis": {}}),
    ],
)
def test_private_data_is_rejected_without_echoing_content(tmp_path, name, payload):
    target = tmp_path / name
    target.write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run([sys.executable, str(HOOK), name], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1
    assert name in result.stderr
    assert "sample-private-text" not in result.stderr + result.stdout


def test_synthetic_structure_and_env_example_are_allowed(tmp_path):
    for name in ("fixture.json", ".env.example"):
        (tmp_path / name).write_text('{"before": [], "after": []}', encoding="utf-8")
    subprocess.run([sys.executable, str(HOOK), "fixture.json", ".env.example"], cwd=tmp_path, check=True)
