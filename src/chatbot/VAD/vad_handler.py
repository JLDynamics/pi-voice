from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from queue import Queue
from threading import Event
from typing import TYPE_CHECKING, Any, TypeAlias

from chatbot.pipeline.turn_trace import trace
from chatbot.VAD.endpoint_timing import Endpoints
from chatbot.VAD.speech_segments import MIN_FRAGMENT_MS, SpeechSegments

if TYPE_CHECKING:
    import torch

import numpy as np

from chatbot.api.openai_realtime.runtime_config import RuntimeConfig
from chatbot.baseHandler import BaseHandler
from chatbot.pipeline.events import SpeechStartedEvent, SpeechStoppedEvent
from chatbot.pipeline.handler_types import VADIn, VADOut
from chatbot.pipeline.messages import VADAudio
from chatbot.pipeline.queue_types import TextEventItem
from chatbot.pipeline.speaker_gate import LiveSpeakerGate, gate_settings
from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker
from chatbot.utils.utils import int2float

logger = logging.getLogger(__name__)

VADInput: TypeAlias = bytes | tuple[bytes, RuntimeConfig]


class VADHandler(BaseHandler[VADIn, VADOut]):
    """Voice activity detection for a full-duplex speech pipeline.

    Incoming audio is always inspected: ``should_listen`` is kept set so the
    user can barge in while the assistant is speaking. Echo suppression is
    therefore the Mac client's job (voice processing) plus Silero's speech threshold;
    this handler does not mute the mic when TTS is playing.
    """

    speaker_gate: LiveSpeakerGate | None = None
    _owner_pauses_ms: tuple[int, ...] = ()
    _last_owner_end_ms: int | None = None
    _segment_onset_ms: int | None = None

    def setup(
        self,
        should_listen: Event,
        speculative_turns: SpeculativeTurnTracker,
        thresh: float = 0.55,
        sample_rate: int = 16000,
        min_silence_ms: int = 350,
        min_speech_ms: int = 400,
        min_speech_continuation_ms: int = 192,
        max_speech_ms: float = float("inf"),
        speech_pad_ms: int = 500,
        text_output_queue: Queue[TextEventItem] | None = None,
        speculative_reopen_ms: int = 800,
        unanswered_reopen_ms: int = 7000,
        reopen_complete_window_ms: int = -1,
        reopen_complete_min_speech_ms: int = 0,
        reopen_require_complete: bool = False,
        short_segment_merge_ms: int = 0,
        smart_turn: bool = True,
        smart_turn_model_path: str | None = None,
        smart_turn_threshold: float = 0.5,
        smart_turn_max_wait_ms: int = 2000,
        smart_turn_incomplete_delay_ms: int = 600,
        smart_turn_cpu_count: int = 1,
        response_playing: Event | None = None,
    ) -> None:
        settings = gate_settings()
        if settings.pop("enabled"):
            self.speaker_gate = LiveSpeakerGate(sample_rate, **settings)
        self.should_listen = should_listen
        self.response_playing = response_playing
        self.sample_rate = sample_rate
        self.min_silence_ms = min_silence_ms
        self.min_speech_ms = min_speech_ms
        if reopen_complete_window_ms < -1:
            raise ValueError(
                f"reopen_complete_window_ms must be -1 (follow speculative_reopen_ms), 0 (disable), or positive, got {reopen_complete_window_ms}"
            )
        if reopen_complete_min_speech_ms < 0:
            raise ValueError(f"reopen_complete_min_speech_ms must be at least 0, got {reopen_complete_min_speech_ms}")
        self.reopen_complete_window_ms = reopen_complete_window_ms
        self.reopen_complete_min_speech_ms = reopen_complete_min_speech_ms
        self.reopen_require_complete = reopen_require_complete
        self.min_speech_continuation_ms = self._resolve_min_speech_continuation_ms(
            self.min_speech_ms,
            min_speech_continuation_ms,
        )
        self.max_speech_ms = max_speech_ms
        self.text_output_queue = text_output_queue
        self.speculative_turns = speculative_turns
        self.speculative_reopen_ms = speculative_reopen_ms
        self.short_segment_merge_ms = max(0, short_segment_merge_ms)
        self._last_turn_detection: dict | None = None
        self.smart_turn_analyzer = None
        self.smart_turn_max_wait_ms = smart_turn_max_wait_ms
        self.smart_turn_incomplete_delay_ms = smart_turn_incomplete_delay_ms
        if smart_turn:
            if smart_turn_max_wait_ms <= 0:
                raise ValueError(f"smart_turn_max_wait_ms must be greater than 0, got {smart_turn_max_wait_ms}")
            if smart_turn_incomplete_delay_ms < 0:
                raise ValueError(
                    f"smart_turn_incomplete_delay_ms must be at least 0, got {smart_turn_incomplete_delay_ms}"
                )
            from chatbot.VAD.smart_turn import SmartTurnAnalyzer

            self.smart_turn_analyzer = SmartTurnAnalyzer(
                model_path=smart_turn_model_path,
                threshold=smart_turn_threshold,
                cpu_count=smart_turn_cpu_count,
            )
        self._smart_turn_pool = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="smart-turn")
            if self.smart_turn_analyzer is not None
            else None
        )
        self.unanswered_reopen_ms = max(
            self.speculative_reopen_ms,
            unanswered_reopen_ms,
            self.smart_turn_max_wait_ms if smart_turn else 0,
        )
        import torch

        from chatbot.VAD.vad_iterator import VADIterator

        self.model, _ = torch.hub.load(
            "snakers4/silero-vad:master",
            "silero_vad",
            trust_repo=True,
            skip_validation=True,
        )
        self.iterator = VADIterator(
            self.model,
            threshold=thresh,
            sampling_rate=sample_rate,
            min_silence_duration_ms=min_silence_ms,
            speech_pad_ms=speech_pad_ms,
        )

        # Cumulative sample counter for audio_start_ms / audio_end_ms
        self._total_samples: int = 0

        # Throttled logging state (summary once per second)
        self._last_log_time = 0.0
        self._log_chunks = 0
        self._log_speech_starts = 0
        self._log_speech_ends = 0
        self._speech_started_emitted = False
        self._turn_counter = 0
        self._current_turn_id: str | None = None
        self._current_turn_revision: int | None = None
        self._speculative_audio_prefix: np.ndarray | None = None
        self._speculative_active_speech_ms: float = 0.0
        self._last_final_audio_ms: int | None = None
        self._pending_reopen_candidate: tuple[str, int, int] | None = None

    @cached_property
    def segments(self) -> SpeechSegments:
        return SpeechSegments(self.sample_rate, self.short_segment_merge_ms)

    @cached_property
    def endpoints(self) -> Endpoints:
        return Endpoints()

    @property
    def _audio_ms(self) -> int:
        """Cumulative audio received so far, in milliseconds."""
        return int(self._total_samples / self.sample_rate * 1000)

    def _apply_runtime_turn_detection(self, runtime_config: RuntimeConfig | None = None) -> None:
        """Check RuntimeConfig for turn_detection changes and apply them."""
        audio = runtime_config.session.audio if runtime_config else None
        audio_input = audio.input if audio is not None else None
        if not runtime_config or not audio_input or not audio_input.turn_detection:
            return
        td_raw = audio_input.turn_detection

        # Convert Pydantic models (e.g. OpenAI SDK ServerVad) to dict;
        # plain dicts pass through unchanged.
        if hasattr(td_raw, "model_dump"):
            td = td_raw.model_dump(exclude_none=True)
        elif isinstance(td_raw, dict):
            td = td_raw
        else:
            logger.warning(f"Unexpected turn_detection type: {type(td_raw)}")
            return

        # Compare normalized snapshot (identity on td_raw vs stored dict was wrong after first apply).
        if td == self._last_turn_detection:
            return

        self._last_turn_detection = dict(td)

        if "threshold" in td:
            self.iterator.threshold = td["threshold"]
            logger.info(f"VAD threshold updated to {td['threshold']}")
        if "silence_duration_ms" in td:
            self.iterator.min_silence_samples = self.sample_rate * td["silence_duration_ms"] / 1000
            logger.info(f"VAD silence duration updated to {td['silence_duration_ms']}ms")

    def _start_new_turn(self) -> tuple[str, int]:
        self._cancel_pending_reopen()
        self.endpoints.records.clear()
        self._turn_counter += 1
        self._current_turn_id = f"turn_{self._turn_counter}"
        self._current_turn_revision = 0
        self._speculative_audio_prefix = None
        self._speculative_active_speech_ms = 0.0
        self._last_final_audio_ms = None
        self.speculative_turns.observe(self._current_turn_id, self._current_turn_revision)
        return self._current_turn_id, self._current_turn_revision

    def _speech_buffer_duration_ms(self) -> float:
        # This is polled once per audio chunk, so prefer the iterator's running
        # total over materialising and re-summing the whole chunk list.
        counter = getattr(self.iterator, "speech_buffer_samples", None)
        if counter is not None:
            return counter() / self.sample_rate * 1000
        if not hasattr(self.iterator, "speech_buffer"):
            return 0.0
        buffer_samples = sum(len(t) for t in self.iterator.speech_buffer())
        return buffer_samples / self.sample_rate * 1000

    def _segment_buffer_duration_ms(self) -> float:
        """Duration of the active speech buffer, excluding the pre-speech prefix."""
        counter = getattr(self.iterator, "buffer_samples", None)
        if counter is not None:
            return counter() / self.sample_rate * 1000
        return sum(len(t) for t in self.iterator.buffer) / self.sample_rate * 1000

    def _current_active_speech_duration_ms(self) -> float:
        active_speech_samples = getattr(self.iterator, "active_speech_samples", 0)
        return active_speech_samples / self.sample_rate * 1000

    def _last_utterance_active_speech_duration_ms(self) -> float:
        active_speech_samples = getattr(self.iterator, "last_utterance_active_speech_samples", 0)
        return active_speech_samples / self.sample_rate * 1000

    @staticmethod
    def _resolve_min_speech_continuation_ms(min_speech_ms: int, min_speech_continuation_ms: int) -> int:
        if min_speech_continuation_ms <= 0:
            return min_speech_ms
        return min(
            min_speech_ms,
            max(MIN_FRAGMENT_MS, min_speech_continuation_ms),
        )

    def _active_speech_min_ms(self, start_ms: int) -> float:
        """Duration hysteresis for speech that continues a reopenable turn."""
        reopenable = self._pending_reopen_candidate is not None or self._should_reopen_current_turn(start_ms)
        if reopenable and not self._reopening_completed_turn():
            return self.min_speech_continuation_ms
        if reopenable:
            # Trailing audio after a Smart-Turn-complete turn is a new
            # utterance, not a continuation: it must clear the fresh-turn bar
            # (or the explicit post-complete override) instead of the weak
            # hysteresis, which only bridges pauses inside an unfinished
            # utterance. Ambient noise that could never start a turn must not
            # resurrect one that just ended.
            override_ms = int(getattr(self, "reopen_complete_min_speech_ms", 0) or 0)
            if override_ms > 0:
                return max(MIN_FRAGMENT_MS, override_ms)
        playing = getattr(self, "response_playing", None)
        # Tests that omit response_playing keep the historical min_speech_ms bar.
        # Production always passes the Event: idle greetings use a lower floor;
        # echo while the assistant is talking still needs min_speech_ms.
        if playing is None or playing.is_set():
            return self.min_speech_ms
        # Preserve short idle greetings without lowering the bar during playback.
        return min(int(self.min_speech_ms), 400)

    def _reopening_completed_turn(self) -> bool:
        """Whether the turn a reopen would extend has a Smart Turn complete endpoint.

        Walks back past suppressed noise revisions: once a turn scores
        complete, later audio stays trailing audio until some revision scores
        complete again, so one noise blip cannot launder the next one back
        onto the weak hysteresis path.
        """
        return self.endpoints.latest_complete(self._current_turn_id, self._current_turn_revision) is not None

    def _post_complete_reopen_window_ms(self) -> int:
        configured = int(getattr(self, "reopen_complete_window_ms", -1))
        if configured < 0:
            return int(self.speculative_reopen_ms)
        return configured

    def _should_reopen_current_turn(self, audio_start_ms: int) -> bool:
        if self._current_turn_id is None or self._current_turn_revision is None or self._last_final_audio_ms is None:
            return False

        is_committed = self.speculative_turns.is_committed(
            self._current_turn_id,
            self._current_turn_revision,
        )
        if is_committed:
            return False

        # Elapsed is measured on the audio clock, so the window only advances
        # while the client streams audio (continuous capture behaves like wall
        # time; push-to-talk style gaps freeze it).
        elapsed_ms = max(0, audio_start_ms - self._last_final_audio_ms)
        if self.speculative_turns.awaiting_continuation(self._current_turn_id, self._current_turn_revision):
            return True

        # Within the short grace window, any uncommitted turn may reopen.
        # Beyond it, an unanswered turn (no assistant output committed yet)
        # remains reopenable up to the unanswered_reopen_ms sanity cap, so a
        # user pause longer than speculative_reopen_ms does not orphan a turn
        # the assistant has not replied to. The cap also bounds the
        # empty-transcript case, where no request is queued and the turn would
        # otherwise never commit.
        if self._reopening_completed_turn():
            # A Smart-Turn-complete turn is semantically closed: only the
            # short speculative grace covers its acoustic tail, so late noise
            # cannot resurrect it. Anything later is a new turn. Incomplete
            # turns keep the long unanswered window above.
            window_ms = self._post_complete_reopen_window_ms()
            if window_ms <= 0:
                return False
            return elapsed_ms <= window_ms
        return elapsed_ms <= self.unanswered_reopen_ms

    def _begin_pending_reopen_if_needed(self, audio_start_ms: int) -> None:
        if self._pending_reopen_candidate is not None or not self._should_reopen_current_turn(audio_start_ms):
            return
        candidate_revision = self.speculative_turns.begin_reopen_candidate(
            self._current_turn_id,
            self._current_turn_revision,
        )
        if candidate_revision is None or self._current_turn_id is None or self._current_turn_revision is None:
            return
        self._pending_reopen_candidate = (
            self._current_turn_id,
            self._current_turn_revision,
            candidate_revision,
        )
        logger.info(
            "VAD: pending reopen candidate for speculative turn %s revision %d",
            self._current_turn_id,
            candidate_revision,
        )

    def _cancel_pending_reopen(self) -> None:
        if self._pending_reopen_candidate is None:
            return
        turn_id, _base_revision, candidate_revision = self._pending_reopen_candidate
        self.speculative_turns.cancel_reopen_candidate(turn_id, candidate_revision)
        self._pending_reopen_candidate = None

    def _confirm_pending_reopen(self) -> tuple[str, int, bool] | None:
        if self._pending_reopen_candidate is None:
            return None
        turn_id, base_revision, candidate_revision = self._pending_reopen_candidate
        self._pending_reopen_candidate = None
        if not self.speculative_turns.confirm_reopen_candidate(
            turn_id,
            base_revision,
            candidate_revision,
        ):
            return None
        self._current_turn_id = turn_id
        self._current_turn_revision = candidate_revision
        logger.info("VAD: reopened speculative turn %s revision %d", turn_id, candidate_revision)
        return turn_id, candidate_revision, True

    def _reopen_current_turn(self) -> tuple[str, int, bool] | None:
        if self._current_turn_id is None or self._current_turn_revision is None:
            return None

        turn_id = self._current_turn_id
        base_revision = self._current_turn_revision
        candidate_revision = self.speculative_turns.begin_reopen_candidate(turn_id, base_revision)
        if candidate_revision is None or not self.speculative_turns.confirm_reopen_candidate(
            turn_id,
            base_revision,
            candidate_revision,
        ):
            return None

        self._current_turn_id = turn_id
        self._current_turn_revision = candidate_revision
        logger.info("VAD: reopened speculative turn %s revision %d", turn_id, candidate_revision)
        return turn_id, candidate_revision, True

    def _ensure_turn_for_speech_start(self, audio_start_ms: int) -> tuple[str, int, bool]:
        if (
            self._speech_started_emitted
            and self._current_turn_id is not None
            and self._current_turn_revision is not None
        ):
            return self._current_turn_id, self._current_turn_revision, False

        confirmed_reopen = self._confirm_pending_reopen()
        if confirmed_reopen is not None:
            return confirmed_reopen

        reopened = False
        if self._should_reopen_current_turn(audio_start_ms):
            reopened_turn = self._reopen_current_turn()
            if reopened_turn is not None:
                return reopened_turn

        self._start_new_turn()

        if self._current_turn_id is None or self._current_turn_revision is None:
            raise RuntimeError("VAD failed to allocate turn metadata")
        return self._current_turn_id, self._current_turn_revision, reopened

    def _current_turn_metadata(self) -> tuple[str | None, int | None]:
        return self._current_turn_id, self._current_turn_revision

    def _combined_turn_audio(self, current_segment: np.ndarray) -> np.ndarray:
        if self._speculative_audio_prefix is None:
            return current_segment
        return np.concatenate((self._speculative_audio_prefix, current_segment))

    def _combined_turn_active_speech_ms(self, fragment_ms: float) -> float:
        return float(getattr(self, "_speculative_active_speech_ms", 0.0) or 0.0) + fragment_ms

    def before_emit_output(self, output: VADOut) -> None:
        if isinstance(output, VADAudio):
            self._drop_superseded_vad_audio(output)

    def _drop_superseded_vad_audio(self, latest: VADAudio) -> int:
        if not hasattr(self.queue_out, "mutex") or not hasattr(self.queue_out, "queue"):
            return 0

        dropped = 0
        with self.queue_out.mutex:
            kept: list[Any] = []
            while self.queue_out.queue:
                queued_item = self.queue_out.queue.popleft()
                if isinstance(queued_item, VADAudio) and self._vad_audio_is_superseded(
                    queued_item,
                    latest,
                ):
                    dropped += 1
                else:
                    kept.append(queued_item)
            self.queue_out.queue.extend(kept)
            if dropped:
                self.queue_out.not_full.notify_all()

        if dropped:
            logger.debug(
                "VAD: dropped %d superseded audio chunk(s) before enqueueing turn=%s rev=%s",
                dropped,
                latest.turn_id,
                latest.turn_revision,
            )
        return dropped

    def _vad_audio_is_superseded(self, queued_item: VADAudio, latest: VADAudio) -> bool:
        if queued_item.turn_id is None or queued_item.turn_revision is None:
            return False
        return not self.speculative_turns.is_latest(
            queued_item.turn_id,
            queued_item.turn_revision,
        )

    def _smart_turn_timing_ms(
        self,
        audio: np.ndarray,
        *,
        turn_id: str | None = None,
        turn_revision: int | None = None,
    ) -> tuple[int, int]:
        return self.endpoints.evaluate(
            audio,
            turn_id,
            turn_revision,
            analyzer=self.smart_turn_analyzer,
            pool=getattr(self, "_smart_turn_pool", None),
            sample_rate=self.sample_rate,
            grace_ms=self.speculative_reopen_ms,
            max_wait_ms=self.smart_turn_max_wait_ms,
            delay_ms=self.smart_turn_incomplete_delay_ms,
        )

    def process(self, audio_chunk: VADIn) -> Iterator[VADOut]:
        runtime_config = None
        if isinstance(audio_chunk, tuple):
            audio_chunk, runtime_config = audio_chunk
        self._apply_runtime_turn_detection(runtime_config)

        # Full-duplex: never drop chunks while the assistant is speaking.
        # ``should_listen`` stays set; call sites that ``.set()`` it are
        # leftovers from a half-duplex mute and are intentional no-ops.
        self._log_chunks += 1
        audio_int16 = np.frombuffer(audio_chunk, dtype=np.int16)
        self._total_samples += len(audio_int16)
        audio_float32 = int2float(audio_int16)

        import torch

        was_triggered = self.iterator.triggered
        gate = self.speaker_gate
        frame = torch.from_numpy(audio_float32)
        # A TV speaker can finish just before the owner starts. Close the
        # rejected fragment at a short break so the next voice is scored
        # independently. Final verification still applies to both segments.
        if gate and gate.early_split:
            vad_output = self.iterator(frame, max_silence_ms=192)
        else:
            vad_output = self.iterator(frame)
        if self.iterator.triggered and not was_triggered:
            # Use the first active frame, excluding pre-roll and verification delay.
            self._segment_onset_ms = self._audio_ms - round(len(audio_int16) * 1000 / self.sample_rate)

        # Only Silero-active frames count for identity. STT still gets the
        # original waveform, including its pre-roll and natural pauses.
        if gate and self.iterator.frame_active:
            gate.add_frame(audio_float32)

        # Deferred speech_started: only emit once active VAD speech reaches the valid speech threshold.
        is_triggered_now = self.iterator.triggered
        if is_triggered_now and not self._speech_started_emitted:
            active_speech_duration_ms = self._current_active_speech_duration_ms()
            speech_buffer_duration_ms = self._speech_buffer_duration_ms()
            start_ms = max(0, self._audio_ms - int(speech_buffer_duration_ms))
            effective_start_ms, effective_active_speech_duration_ms = self.segments.onset(
                start_ms,
                active_speech_duration_ms,
            )
            if gate and not gate.allows_onset():
                self.speculative_turns.checking_speaker(gate.checking and active_speech_duration_ms >= 96)
                return
            self._begin_pending_reopen_if_needed(effective_start_ms)
            active_speech_min_ms = self._active_speech_min_ms(effective_start_ms)
            if effective_active_speech_duration_ms >= active_speech_min_ms:
                turn_id, turn_revision, reopened = self._ensure_turn_for_speech_start(effective_start_ms)
                self.speculative_turns.checking_speaker(False)
                self._speech_started_emitted = True
                self._log_speech_starts += 1
                logger.info(
                    "Speech started (confirmed, active=%.0fms, min=%.0fms, segment=%.0fms, turn=%s rev=%s)",
                    effective_active_speech_duration_ms,
                    active_speech_min_ms,
                    self._segment_buffer_duration_ms(),
                    turn_id,
                    turn_revision,
                )
                if self.text_output_queue:
                    # Continuation hysteresis may reopen a soft-ended turn for
                    # STT, but must not cancel TTS. A real barge-in needs a
                    # full min_speech_ms of active speech (echo / "um" was
                    # cutting replies mid-sentence). Reopens of a
                    # Smart-Turn-complete turn already cleared the fresh-turn
                    # bar instead of the hysteresis (see _active_speech_min_ms).
                    self.text_output_queue.put(
                        SpeechStartedEvent(
                            audio_start_ms=effective_start_ms,
                            turn_id=turn_id,
                            turn_revision=turn_revision,
                            reopened=reopened,
                            interrupt_response=effective_active_speech_duration_ms >= self.min_speech_ms,
                        )
                    )
        elif not is_triggered_now and vad_output is None:
            self.segments.expire(self._audio_ms)

        # Log a summary once per second instead of every chunk
        now = time.time()
        if now - self._last_log_time >= 1.0:
            state = "SPEAKING" if is_triggered_now else "silent"
            logger.debug(
                f"VAD: {self._log_chunks} chunks/s | {state} | "
                f"starts={self._log_speech_starts} ends={self._log_speech_ends}"
            )
            self._log_chunks = 0
            self._log_speech_starts = 0
            self._log_speech_ends = 0
            self._last_log_time = now

        try:
            yield from self._process_realtime(vad_output, runtime_config)
        finally:
            if vad_output is not None:
                self.speculative_turns.checking_speaker(False)

    def _process_realtime(
        self,
        vad_output: list[torch.Tensor] | None,
        runtime_config: RuntimeConfig | None = None,
    ) -> Iterator[VADOut]:
        """Emit the finalized utterance when speech ends."""
        # Handle end of speech
        if vad_output is not None:
            if len(vad_output) == 0:
                if self.speaker_gate:
                    self.speaker_gate.clear_segment()
                logger.info("VAD: phantom trigger (empty buffer), closing speech pair")
                if self._speech_started_emitted and self.text_output_queue:
                    turn_id, turn_revision = self._current_turn_metadata()
                    self.text_output_queue.put(
                        SpeechStoppedEvent(
                            audio_end_ms=self._audio_ms,
                            turn_id=turn_id,
                            turn_revision=turn_revision,
                        )
                    )
                if not self._speech_started_emitted:
                    self._cancel_pending_reopen()
                self._speech_started_emitted = False
                self.segments.expire(self._audio_ms)
                return

            import torch

            array = torch.cat(vad_output).cpu().numpy()
            end_ms = self._audio_ms
            raw_active_ms = self._last_utterance_active_speech_duration_ms()
            array, active_speech_duration_ms, start_ms, stitched_short_segment = self.segments.merge(
                array, raw_active_ms, end_ms, self.speaker_gate
            )
            duration_ms = self.segments.duration_ms(array)
            min_active_ms = 0.0 if self._speech_started_emitted else self._active_speech_min_ms(start_ms)

            duration_exceeds_limit = duration_ms > self.max_speech_ms
            gate = self.speaker_gate
            if active_speech_duration_ms < min_active_ms or duration_exceeds_limit:
                if (
                    self.segments.window_ms > 0
                    and raw_active_ms >= MIN_FRAGMENT_MS
                    and active_speech_duration_ms < min_active_ms
                    and duration_ms <= self.max_speech_ms
                ):
                    self.segments.hold(array, active_speech_duration_ms, start_ms, end_ms, gate)
                else:
                    if gate:
                        gate.clear_segment()
                    logger.info(
                        "VAD: discarding segment=%.0fms active=%.0fms (active_min=%sms, segment_max=%sms)",
                        duration_ms,
                        active_speech_duration_ms,
                        min_active_ms,
                        self.max_speech_ms,
                    )
                if self._speech_started_emitted and self.text_output_queue:
                    turn_id, turn_revision = self._current_turn_metadata()
                    self.text_output_queue.put(
                        SpeechStoppedEvent(
                            audio_end_ms=self._audio_ms,
                            turn_id=turn_id,
                            turn_revision=turn_revision,
                        )
                    )
                if not self._speech_started_emitted:
                    self._cancel_pending_reopen()
                self._speech_started_emitted = False
            else:
                # Check each fresh fragment before concatenating earlier audio.
                # A previous owner match must never authorize the next speaker.
                if gate and not gate.finish():
                    if self._speech_started_emitted and self.text_output_queue:
                        self.text_output_queue.put(
                            SpeechStoppedEvent(
                                audio_end_ms=end_ms,
                                turn_id=self._current_turn_id,
                                turn_revision=self._current_turn_revision,
                                speaker_rejected=True,
                            )
                        )
                    self._speech_started_emitted = False
                    self._cancel_pending_reopen()
                    if runtime_config and runtime_config.background.enabled and self.queue_out.empty():
                        # Only the new fragment, never the verified user's prefix.
                        # Bound queued work even for continuous TV speech.
                        yield VADAudio(
                            audio=array[-30 * self.sample_rate :].copy(),
                            runtime_config=runtime_config,
                            background=True,
                        )
                    return
                if stitched_short_segment:
                    logger.info(
                        "VAD: stitched short segment(s) into segment=%.0fms active=%.0fms",
                        duration_ms,
                        active_speech_duration_ms,
                    )
                if not self._speech_started_emitted:
                    turn_id, turn_revision, reopened = self._ensure_turn_for_speech_start(start_ms)
                    if self.text_output_queue:
                        # This path is a final segment that never crossed the
                        # live speech-start bar. Noise below the fragment floor
                        # was already dropped; anything that survived stitching
                        # and the min-active check is a real short command
                        # ("stop"/"wait") and should barge in.
                        self.text_output_queue.put(
                            SpeechStartedEvent(
                                audio_start_ms=start_ms,
                                turn_id=turn_id,
                                turn_revision=turn_revision,
                                reopened=reopened,
                                interrupt_response=active_speech_duration_ms >= 200,
                            )
                        )
                else:
                    turn_id, turn_revision = self._current_turn_metadata()
                self._log_speech_ends += 1
                # STT and Smart Turn both read the same immutable waveform.
                # Reopening allocates a new array, so earlier readers retain their revision.
                output_array = self._combined_turn_audio(array)
                combined_duration_s = len(output_array) / self.sample_rate
                turn_active_ms = self._combined_turn_active_speech_ms(active_speech_duration_ms)
                logger.info(
                    "Speech soft-ended (segment=%.0fms, active=%.0fms, turn_active=%.0fms, turn=%s rev=%s)",
                    duration_ms,
                    active_speech_duration_ms,
                    turn_active_ms,
                    turn_id,
                    turn_revision,
                )
                reopen_grace_ms, processing_delay_ms = self._smart_turn_timing_ms(
                    output_array,
                    turn_id=turn_id,
                    turn_revision=turn_revision,
                )
                if self.text_output_queue:
                    self.text_output_queue.put(
                        SpeechStoppedEvent(
                            duration_s=combined_duration_s,
                            audio_end_ms=end_ms,
                            turn_id=turn_id,
                            turn_revision=turn_revision,
                        )
                    )
                self._speculative_audio_prefix = output_array
                self._speculative_active_speech_ms = turn_active_ms
                silence_ms = self.iterator.last_silence_samples * 1000 / self.sample_rate
                owner_verified = bool(gate and gate.owner_verified)
                trace(turn_id, turn_revision, "endpoint", turn_active_ms)
                if owner_verified:
                    trace(turn_id, turn_revision, "verified")
                if (
                    owner_verified
                    and turn_revision
                    and self._last_owner_end_ms is not None
                    and self._segment_onset_ms is not None
                    and not stitched_short_segment
                ):
                    gap = self._segment_onset_ms - self._last_owner_end_ms
                    if 0 < gap <= 8000:
                        self._owner_pauses_ms = (*self._owner_pauses_ms, gap)[-24:]
                        logger.info("Owner resumed after %dms (session samples=%d)", gap, len(self._owner_pauses_ms))
                self._last_owner_end_ms = end_ms - round(silence_ms) if owner_verified else None
                self._last_final_audio_ms = end_ms
                if getattr(self, "reopen_require_complete", False) and self.endpoints.suppress_reopen(
                    turn_id, turn_revision
                ):
                    # SpeechStopped above still closes the client-side pair;
                    # only the STT trigger is withheld. No reopen grace is
                    # started: nothing downstream waits on this revision.
                    self._speech_started_emitted = False
                    return
                # The grace only delays response commits. Resumed speech
                # follows the existing candidate/revision flow and makes
                # this revision stale before assistant output is released.
                self.speculative_turns.start_reopen_grace(
                    turn_id,
                    turn_revision,
                    reopen_grace_ms / 1000.0,
                )
                yield VADAudio(
                    audio=output_array,
                    runtime_config=runtime_config,
                    owner_verified=owner_verified,
                    owner_pauses_ms=self._owner_pauses_ms if owner_verified else (),
                    endpoint_probability=self.endpoints.probability(turn_id, turn_revision),
                    silence_ms=silence_ms,
                    turn_id=turn_id,
                    turn_revision=turn_revision,
                    processing_delay_s=processing_delay_ms / 1000.0,
                    active_speech_ms=turn_active_ms,
                )
                self._speech_started_emitted = False

    def on_session_end(self):
        self._owner_pauses_ms = ()
        self._last_owner_end_ms = None
        self._segment_onset_ms = None
        if self.speaker_gate:
            self.speaker_gate.reset()
        self.iterator.reset_states()
        self.segments.pending = None
        self.iterator.buffer = []
        self._total_samples = 0
        self._speech_started_emitted = False
        self._turn_counter = 0
        self._current_turn_id = None
        self._current_turn_revision = None
        self._speculative_audio_prefix = None
        self._speculative_active_speech_ms = 0.0
        self._last_final_audio_ms = None
        self._pending_reopen_candidate = None
        self.endpoints.records.clear()
        self.speculative_turns.reset()
        self.should_listen.set()
        logger.debug("VAD session state reset")

    @property
    def min_time_to_debug(self) -> float:
        return 0.00001
