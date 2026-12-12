"""Read only numeric turn diagnostics from a backend log.

Run with python -m chatbot.pipeline.turn_trace /tmp/chatbot-server.log
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from pathlib import Path
from typing import Iterable, Iterator, Literal

logger = logging.getLogger(__name__)

Stage = Literal["endpoint", "verified", "stt", "wait", "cue", "admit", "model_text", "audio"]
_ROW = re.compile(r"voice-timing (turn_\d+) (\d+) (endpoint|verified|stt|wait|cue|admit|model_text|audio) (\d+)$")


def trace(turn: str | None, revision: int | None, stage: Stage, ms: float = 0) -> None:
    """Record server-generated speech turns only. No text, tool payloads or voiceprints."""
    if turn and re.fullmatch(r"turn_\d+", turn) and revision is not None:
        logger.info("voice-timing %s %d %s %d", turn, revision, stage, max(0, round(ms)))


def timeline(lines: Iterable[str]) -> Iterator[dict[str, str | int]]:
    """Rebuild an allowlisted view, never forwarding raw lines, even on malformed input."""
    for line in lines:
        match = _ROW.search(line.rstrip())
        if not match:
            continue
        turn, revision, stage, ms = match.groups()
        row: dict[str, str | int] = {"turn": turn, "revision": int(revision), "stage": stage}
        if stage in {"endpoint", "stt", "wait", "model_text", "audio"}:
            row["ms"] = int(ms)
        yield row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--turn", help="Filter by a server turn ID, for example turn_3")
    args = parser.parse_args()
    with args.log.open(errors="replace") as source:
        for row in timeline(source):
            if not args.turn or row["turn"] == args.turn:
                print(json.dumps(row))


if __name__ == "__main__":
    main()
