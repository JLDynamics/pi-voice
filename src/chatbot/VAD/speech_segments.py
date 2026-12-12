"""Stitch short fragments on the audio clock, preserving speaker evidence."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from chatbot.pipeline.speaker_gate import LiveSpeakerGate

logger = logging.getLogger(__name__)


@dataclass
class _PendingShortSegment:
    audio: np.ndarray
    active_ms: float
    start_ms: int
    end_ms: int
    speaker_audio: np.ndarray | None = None


# Fragments with less active speech than this are treated as noise and never
# held for stitching, so sub-threshold bursts cannot sum past min_speech_ms
# and fire a false barge-in.
MIN_FRAGMENT_MS = 100


@dataclass
class SpeechSegments:
    sample_rate: int
    window_ms: int
    pending: _PendingShortSegment | None = None

    def duration_ms(self, audio: np.ndarray) -> float:
        return len(audio) / self.sample_rate * 1000

    def expire(self, now_ms: int) -> None:
        if self.pending and self.window_ms > 0 and now_ms - self.pending.end_ms > self.window_ms:
            logger.info("VAD: held short segment expired (active=%.0fms)", self.pending.active_ms)
            self.pending = None

    def _eligible(self, start_ms: int, active_ms: float) -> _PendingShortSegment | None:
        # Use the same floor at onset and finalization. A noise blip must
        # neither consume the held fragment nor trigger an interruption.
        if self.pending and active_ms >= MIN_FRAGMENT_MS and self.window_ms > 0:
            if start_ms - self.pending.end_ms <= self.window_ms:
                return self.pending
        return None

    def onset(self, start_ms: int, active_ms: float) -> tuple[int, float]:
        prior = self._eligible(start_ms, active_ms)
        return (prior.start_ms, prior.active_ms + active_ms) if prior else (start_ms, active_ms)

    def merge(
        self, audio: np.ndarray, active_ms: float, end_ms: int, gate: LiveSpeakerGate | None
    ) -> tuple[np.ndarray, float, int, bool]:
        start_ms = max(0, end_ms - int(self.duration_ms(audio)))
        prior = self._eligible(start_ms, active_ms)
        if prior is None:
            if active_ms >= MIN_FRAGMENT_MS:
                self.expire(start_ms)
            return audio, active_ms, start_ms, False
        self.pending = None
        if gate and prior.speaker_audio is not None:
            gate.prepend(prior.speaker_audio)
        silence = int(max(0, start_ms - prior.end_ms) * self.sample_rate / 1000)
        parts = [prior.audio]
        if silence:
            parts.append(np.zeros(silence, dtype=audio.dtype))
        parts.append(audio)
        return np.concatenate(parts), prior.active_ms + active_ms, prior.start_ms, True

    def hold(
        self, audio: np.ndarray, active_ms: float, start_ms: int, end_ms: int, gate: LiveSpeakerGate | None
    ) -> None:
        self.pending = _PendingShortSegment(audio, active_ms, start_ms, end_ms, gate.take_audio() if gate else None)
        logger.info("VAD: holding short segment=%.0fms active=%.0fms", self.duration_ms(audio), active_ms)
