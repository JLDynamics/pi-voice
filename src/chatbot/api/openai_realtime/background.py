"""Short-lived, local background captions. They never become user turns."""

from __future__ import annotations

import os
import re
import time
from collections import deque

_SOURCE = re.compile(
    r"\b(?:background|video|youtube|tv|television|podcast|other (?:people|person|voice|voices|speaker)|"
    r"someone else|somebody else|anyone else|anybody else|another (?:person|voice|speaker)|"
    r"people (?:talking|speaking)|(?:people|voices) (?:in|on)|they (?:actually |just )?(?:say|said|talk|talking)|(?:was|am|were) (?:i|we|you) (?:actually |just )?playing)\b"
)
_ASK = re.compile(
    r"\b(?:what|who|did you hear|do you hear|can you hear|could you hear|have you heard|were there|was there|"
    r"tell me|repeat|summari[sz]e|read back|recap|transcrib\w*)\b"
)


class BackgroundCaptions:
    """One instance per connection. No audio, disk writes or model/tool calls."""

    def __init__(self) -> None:
        self.enabled = os.getenv("VOICE_BACKGROUND", "").lower() in {"1", "on", "true"}
        self._lines: deque[tuple[float, str]] = deque(maxlen=12)

    def close(self) -> None:
        self.enabled = False
        self._lines.clear()

    def remember(self, text: str) -> None:
        if not self.enabled or not any(c.isalnum() for c in text):
            return
        self._lines.append((time.monotonic(), " ".join(text.split())[-1500:]))

    def answer(self, question: str) -> str | None:
        if not self.enabled:
            return None
        q = question.lower()
        if not (_SOURCE.search(q) and _ASK.search(q)):
            return None
        if not re.search(
            r"\b(?:hear|heard|say|said|saying|talk\w*|spea\w*|playing|background|transcri\w*|summari[sz]e|recap|repeat|read back)\b",
            q,
        ):
            return None
        since = time.monotonic() - 180
        recent = [text for timestamp, text in list(self._lines) if timestamp >= since]
        if not recent:
            return "I didn't catch any clear background speech in the last three minutes."
        # A quoted readback, never a prompt. Source and identity are unknown.
        excerpt = " ".join(" ".join(recent[-3:]).split()[-65:])
        return f"I picked up a different-sounding voice. The recent background transcript says, “{excerpt}”"
