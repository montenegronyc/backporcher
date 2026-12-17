"""A scripted stand-in for the review agent, shared by the issue tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

APPROVE = {"verdict": "approve", "blocking": [], "notes": []}

#: Saves each prompt it is sent, and plays the replies in order.
SCRIPT = """
import json, pathlib, sys

here = pathlib.Path(sys.argv[1])
turn = len(list(here.glob("prompt-*.txt")))
(here / f"prompt-{turn}.txt").write_text(sys.stdin.read())
reply = json.loads((here / "replies.json").read_text())[turn]
if reply == "rate-limited":
    sys.exit('API Error: 429 {"type":"rate_limit_error"}')
if reply == "signed-out":
    sys.exit("Failed to authenticate: OAuth session expired and could not be refreshed")
print(reply if isinstance(reply, str) else "I read it.\\n```json\\n" + json.dumps(reply) + "\\n```")
"""


class FakeReviewer:
    def __init__(self, folder: Path, replies: list):
        folder.mkdir()
        self.folder = folder
        (folder / "replies.json").write_text(json.dumps(replies))
        (folder / "reviewer.py").write_text(SCRIPT)
        self.models: list[str] = []

    def build_command(self, model: str) -> list[str]:
        self.models.append(model)
        return [sys.executable, str(self.folder / "reviewer.py"), str(self.folder)]

    @property
    def prompts(self) -> list[str]:
        count = len(list(self.folder.glob("prompt-*.txt")))
        return [(self.folder / f"prompt-{n}.txt").read_text() for n in range(count)]


def always_approve(model: str) -> list[str]:
    return [sys.executable, "-c", f"print('```json\\n' + {json.dumps(APPROVE)!r} + '\\n```')"]
