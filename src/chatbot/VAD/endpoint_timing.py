"""One turn's acoustic endpoints and the policy for trailing noise."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from chatbot.VAD.smart_turn import SmartTurnAnalyzer

logger = logging.getLogger(__name__)


@dataclass
class Endpoints:
    records: dict[tuple[str, int], tuple[bool, float]] = field(default_factory=dict)

    def probability(self, turn: str | None, revision: int | None) -> float | None:
        if turn is None or revision is None:
            return None
        result = self.records.get((turn, revision))
        return result[1] if result else None

    def latest_complete(
        self,
        turn_id: str | None,
        at_or_below_rev: int | None,
    ) -> tuple[int, float] | None:
        if turn_id is None or at_or_below_rev is None:
            return None
        best: tuple[int, float] | None = None
        for (recorded_turn, recorded_rev), (complete, probability) in self.records.items():
            if recorded_turn != turn_id or recorded_rev > at_or_below_rev or not complete:
                continue
            if best is None or recorded_rev > best[0]:
                best = (recorded_rev, probability)
        return best

    def suppress_reopen(
        self,
        turn_id: str | None,
        turn_revision: int | None,
    ) -> bool:
        """Whether a reopened revision must not supersede a complete turn.

        When the soft-ended base turn scored Smart Turn complete and the
        reopened audio scores incomplete, emitting it would re-transcribe the
        whole turn over noise and replace the committed transcript with a
        worse one. The audio stays in the turn prefix (so a genuine
        continuation that completes later still carries it) but nothing is
        sent to STT. Fail-open: without Smart Turn, or when it errors, emit
        exactly as before.
        """
        if turn_id is None or turn_revision is None or turn_revision <= 0:
            return False
        base = self.latest_complete(turn_id, turn_revision - 1)
        if base is None:
            return False
        reopened = self.records.get((turn_id, turn_revision))
        if reopened is None or reopened[0]:
            return False
        base_rev, base_p = base
        logger.info(
            "VAD: suppressing reopen emission for turn=%s rev=%s "
            "(turn scored complete at rev=%s p=%.3f; reopened audio scores incomplete p=%.3f); "
            "audio retained, nothing sent to STT",
            turn_id,
            turn_revision,
            base_rev,
            base_p,
            reopened[1],
        )
        return True

    def evaluate(
        self,
        audio: np.ndarray,
        turn_id: str | None,
        turn_revision: int | None,
        *,
        analyzer: SmartTurnAnalyzer | None,
        pool: ThreadPoolExecutor | None,
        sample_rate: int,
        grace_ms: int,
        max_wait_ms: int,
        delay_ms: int,
    ) -> tuple[int, int]:
        """Return the response grace and pre-processing delay for this endpoint.

        When the soft-ended turn identity is given, the verdict is also
        recorded for the post-complete noise gate. Failures record nothing,
        so the gate fails open toward emitting (historical behavior).
        """
        if analyzer is None:
            return grace_ms, 0

        try:
            if pool is None:
                result = analyzer.predict(audio, sample_rate=sample_rate)
            else:
                future = pool.submit(analyzer.predict, audio, sample_rate=sample_rate)
                # Bound how long the VAD thread waits so incoming chunks keep moving.
                result = future.result(timeout=min(0.08, max(0.01, max_wait_ms / 1000.0)))
        except FuturesTimeout:
            logger.warning("Smart Turn still running; using the default speculative reopen grace")
            return grace_ms, 0
        except Exception:
            # A transient classifier failure falls back to the ordinary short
            # speculative window instead of delaying the response for seconds.
            logger.exception("Smart Turn inference failed; using the default speculative reopen grace")
            return grace_ms, 0

        if turn_id is not None and turn_revision is not None:
            self.records[(turn_id, turn_revision)] = (result.complete, result.probability)

        if result.complete:
            logger.info(
                "Smart Turn: complete (p=%.3f, %.1fms); using %dms speculative reopen grace",
                result.probability,
                result.inference_ms,
                grace_ms,
            )
            return grace_ms, 0

        processing_delay_ms = min(delay_ms, max_wait_ms)
        logger.info(
            "Smart Turn: incomplete (p=%.3f, %.1fms); using %dms speculative reopen grace "
            "and delaying processing by %dms",
            result.probability,
            result.inference_ms,
            max_wait_ms,
            processing_delay_ms,
        )
        return max_wait_ms, processing_delay_ms
