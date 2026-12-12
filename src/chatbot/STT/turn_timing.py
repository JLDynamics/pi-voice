"""Turn taking for native English speech. Timing is relative to the audio endpoint."""

import math
import os
import re
from dataclasses import dataclass

_DEFAULT_MAX_MS = 5500
_UNFINISHED = re.compile(
    r"\b(?:u+h+|u+m+|e+r+m*|h+m+|you know|i mean|let me think|give me a second|"
    r"and(?: then| also)?|or|but|because|so that|if|whether|when i|"
    r"i was|i'm being|i want to|i was going to|able to|going to|trying to|"
    r"i think|i guess|i'm thinking|i'm trying|what i mean is|like|so|"
    r"can you|could you|would you|i can|you can|the|a|an|to|with|for|about|already)$"
)
_SHORT = re.compile(r"(?:yes|no|stop|cancel|wait|thanks|thank you|goodbye|bye|hello|hi|that's all|i'm done)")
_HESITATION = re.compile(r"\b(?:u+h+|u+m+|e+r+m+|you know|i mean|(\w+) \1)\b")
_DIRECT_REQUEST = re.compile(r"^(?:please )?(?:tell me|explain|summarize|can you|could you|would you|do you) .+")
_QUESTION = re.compile(
    r"\b(?:what|where|who|why|when|how|which|can you|could you|would you|do you|did you|have you|are you|is there)\b"
)


def thinking_pause_ms() -> int:
    try:
        return max(0, min(8000, int(os.getenv("VOICE_THINKING_PAUSE_MS", str(_DEFAULT_MAX_MS)))))
    except ValueError:
        return _DEFAULT_MAX_MS


def _words(text: str) -> str:
    return " ".join(re.findall(r"[\w']+", text.lower().replace("’", "'")))


def hesitation_only(text: str) -> bool:
    tokens = _words(text).split()
    return bool(tokens) and all(re.fullmatch(r"u+h+m*|u+m+|e+r+m+", token) for token in tokens)


def pause_budget_s(
    text: str,
    probability: float | None,
    silence_ms: float,
    maximum_ms: int,
    *,
    pauses_ms: tuple[int, ...] = (),
    revision: int = 0,
) -> float:
    """Estimate time to resume from this speaker's recent within-turn gaps.

    Keep a cold-start prior until there are several observations. The upper
    quantile covers slower pauses and avoids chasing a single long outlier.
    The transcript is cumulative, so consider the ending for hand-offs and
    the wider stretch for restarts. Time spent in STT counts toward the wait.
    """
    words = _words(text)
    if not words or not maximum_ms or _SHORT.fullmatch(words) or words.endswith((" that's all", " i'm done")):
        return 0
    if _UNFINISHED.search(words) or text.rstrip().endswith(("...", "…", ",", "—")):
        target = maximum_ms
    else:
        tail = " ".join(words.split()[-16:])
        hesitations = len(_HESITATION.findall(tail))
        if text.rstrip().endswith("?") and (_QUESTION.search(tail) or not (hesitations or revision)):
            return 0
        # Recognition can end a direct request with a period. Only take
        # this shortcut on a fluent, confident, single-segment request.
        if not (hesitations or revision) and (probability or 0) >= 0.85 and _DIRECT_REQUEST.fullmatch(words):
            return 0
        if probability is None and not (hesitations or revision or pauses_ms):
            return 0

        samples = sorted((*pauses_ms, 1700, 2100, 2400))
        typical = samples[math.ceil(0.85 * len(samples)) - 1]
        # Even a confident acoustic endpoint can be a pause in an explanation.
        # Give more room when the speaker has repeatedly picked up the thread.
        uncertainty = 1 - (probability if probability is not None else 0.5)
        target = min(maximum_ms, typical + round(1100 * uncertainty) + 450 * min(4, hesitations + revision))
    return max(0.0, (target - silence_ms) / 1000)


def listening_pause(text: str, active_ms: float, probability: float | None, remaining: float) -> bool:
    """A sparse backchannel for a long unfinished explanation, never a word of assent."""
    if active_ms < 10000 or remaining < 1.35 or text.rstrip().endswith("?"):
        return False
    words = _words(text)
    if re.search(
        r"\b(?:hold on|let me think|give me a (?:second|moment)|be quiet|don.t interrupt|do not interrupt)\b"
        r"|(?:^|\b(?:please|just|can you|could you) )(?:wait|stop)\b|\b(?:wait|stop)$",
        words,
    ):
        return False
    return bool(_UNFINISHED.search(words) or (probability is not None and probability < 0.35))


@dataclass(frozen=True)
class PausePlan:
    wait_s: float
    guard_s: float | None
    cue: bool


def plan_pause(
    text: str,
    *,
    probability: float | None,
    silence_ms: float,
    maximum_ms: int,
    pauses_ms: tuple[int, ...],
    revision: int,
    elapsed_s: float,
    verified: bool,
    active_ms: float,
) -> PausePlan:
    """Decide when to draft, when to release and whether to signal listening.

    Any time already spent in detection, queueing or STT counts toward the
    pause. Only verified speakers get speculative drafting and listening cues.
    """
    budget = pause_budget_s(text, probability, silence_ms, maximum_ms, pauses_ms=pauses_ms, revision=revision)
    wait = max(0.0, budget - elapsed_s)
    if not verified or not maximum_ms:
        return PausePlan(wait, None, False)
    earliest = (min(maximum_ms, 1400) - silence_ms) / 1000
    release = max(wait, earliest - elapsed_s)
    wait = max(0.0, release - 0.65)
    return PausePlan(wait, release - wait, listening_pause(text, active_ms, probability, wait))
