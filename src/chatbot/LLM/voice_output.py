"""Filter provider text before it reaches either the speaker or voice history."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from chatbot.LLM.provider_events import AssistantMessage, ProviderEvent, TextDelta

# Some local gateways flatten a model's private channel into output_text.
# Recognize the openings seen on voice calls, without censoring a reference
# to "the user" midway through an ordinary answer.
_PLANNING = re.compile(
    r"^(?:(?:so|okay|ok|alright)[, .]+)?the user (?:is|wants|asked|has|just|said|seems)\b"
    r"|^(?:analysis|internal (?:reasoning|monologue)|thinking process)\s*:"
    r"|^I (?:should|need to) (?:respond|reply|answer|acknowledge|tell the user)\b",
    re.I,
)
_TAG_NAMES = ("think", "thinking", "reasoning", "analysis")
_TAG = re.compile(r"<(/?)(" + "|".join(_TAG_NAMES) + r")>", re.I)
_OPENINGS = (
    "the user",
    "so",
    "okay",
    "ok",
    "alright",
    "analysis",
    "thinking process",
    "internal",
    "i should",
    "i need to",
)
_TAGS = tuple(f"<{slash}{name}>" for name in _TAG_NAMES for slash in ("", "/"))


class PlanningDetected(Exception):
    """No safe answer boundary. The caller may retry before any output."""


class _SpeechFilter:
    def __init__(self) -> None:
        self.pending = ""
        self.hidden: list[str] = []
        self.opening = ""
        self.checked = False
        self.had_private_block = False

    def feed(self, delta: str, *, final: bool = False) -> str:
        # Hold incomplete tags across arbitrary SSE boundaries. Discard the
        # contents of open blocks immediately, even if the model never closes.
        text = self.pending + delta
        self.pending = ""
        partial = text.rfind("<")
        if partial >= 0 and any(tag.startswith(text[partial:].lower()) and not text.endswith(">") for tag in _TAGS):
            self.pending = text[partial:]
            text = text[:partial]
        visible = []
        start = 0
        for tag in _TAG.finditer(text):
            if not self.hidden:
                visible.append(text[start : tag.start()])
            name = tag[2].lower()
            if not tag[1]:
                self.hidden.append(name)
                self.had_private_block = True
            elif self.hidden and self.hidden[-1] == name:
                self.hidden.pop()
            start = tag.end()
        if not self.hidden:
            visible.append(text[start:])
        result = "".join(visible)
        if self.checked:
            return result
        self.opening += result
        prefix = self.opening.lstrip()
        if _PLANNING.match(prefix) or (final and self.had_private_block and not prefix):
            raise PlanningDetected
        # Release normal greetings immediately. Only ambiguous openings
        # need a few more tokens before the sentence batcher can see them.
        lower = prefix.lower()
        if (
            not final
            and len(lower) < 48
            and any(word.startswith(lower) or lower.startswith(word) for word in _OPENINGS)
        ):
            return ""
        self.checked = True
        return self.opening


def voice_events(events: Iterator[ProviderEvent]) -> Iterator[ProviderEvent]:
    """Filter both streamed deltas and the independent completed history item."""
    speech = _SpeechFilter()
    for event in events:
        if isinstance(event, TextDelta):
            if text := speech.feed(event.text):
                yield TextDelta(text=text)
            continue
        if tail := speech.feed("", final=True):
            yield TextDelta(text=tail)
        speech = _SpeechFilter()
        if isinstance(event, AssistantMessage):
            raw = "".join(part.text or "" for part in event.content)
            clean = _SpeechFilter().feed(raw, final=True)
            if not clean.strip():
                continue
            if clean != raw:
                event = AssistantMessage(content=[event.content[0].model_copy(update={"text": clean})])
        yield event
    if tail := speech.feed("", final=True):
        yield TextDelta(text=tail)


def direct_answer_retry(items: list[Any]) -> list[Any]:
    """Reinforce the speech boundary without replacing the question with a new user turn."""
    reminder = (
        "Speak your final answer directly to the person in one short sentence. "
        "If context is missing, ask for the specific missing detail. "
        "Never describe the user, the request, your reasoning or your plan."
    )
    if items and items[0].get("role") == "system":
        system = items[0]
        content = [*system["content"], {"type": "input_text", "text": reminder}]
        return [{**system, "content": content}, *items[1:]]
    return [{"role": "system", "type": "message", "content": [{"type": "input_text", "text": reminder}]}, *items]
