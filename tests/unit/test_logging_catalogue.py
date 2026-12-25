"""``LOGGING.md`` lists every event this library emits, and no event it does not."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_catalogue_and_the_code_name_the_same_events():
    emitted = {event for path in (ROOT / "cogno_mcp").rglob("*.py")
               for event in re.findall(r'"event=(\w+)', path.read_text("utf-8"))}
    listed = set(re.findall(r"^\| `(\w+)`", (ROOT / "LOGGING.md").read_text("utf-8"), re.M))
    assert emitted == listed == {"agent_package_failed", "agent_database_failed"}
