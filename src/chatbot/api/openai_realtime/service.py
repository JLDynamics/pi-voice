import logging
import os
from collections.abc import Mapping
from queue import Queue
from threading import Event as ThreadingEvent
from time import monotonic
from typing import Any, Callable, Literal, Optional, Union

from openai.types.realtime import (
    ConversationItem,
    ConversationItemCreatedEvent,
    ConversationItemCreateEvent,
    ConversationItemInputAudioTranscriptionCompletedEvent,
    ConversationItemInputAudioTranscriptionDeltaEvent,
    InputAudioBufferAppendEvent,
    InputAudioBufferCommitEvent,
    InputAudioBufferSpeechStartedEvent,
    InputAudioBufferSpeechStoppedEvent,
    OutputAudioBufferClearEvent,
    RealtimeConversationItemFunctionCall,
    RealtimeError,
    RealtimeErrorEvent,
    RealtimeSessionCreateRequest,
    ResponseAudioDeltaEvent,
    ResponseAudioDoneEvent,
    ResponseAudioTranscriptDeltaEvent,
    ResponseAudioTranscriptDoneEvent,
    ResponseCancelEvent,
    ResponseCreatedEvent,
    ResponseCreateEvent,
    ResponseDoneEvent,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseTextDeltaEvent,
    ResponseTextDoneEvent,
    SessionCreatedEvent,
    SessionUpdatedEvent,
    SessionUpdateEvent,
)
from openai.types.realtime.realtime_response_create_params import RealtimeResponseCreateParams
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from chatbot.api.openai_realtime.handlers import (
    AudioHandler,
    ConversationHandler,
    ResponseHandler,
    SessionHandler,
)
from chatbot.api.openai_realtime.runtime_config import RuntimeConfig, parse_thinker
from chatbot.api.openai_realtime.service_metrics import GlobalUsageMetrics, UsageMetrics
from chatbot.LLM.chat import Chat
from chatbot.LLM.chat_factories import make_user_message
from chatbot.pipeline.events import (
    AssistantTextEvent,
    ListeningCueEvent,
    PipelineEvent,
    ResponseFailedEvent,
    SpeechStartedEvent,
    SpeechStoppedEvent,
    TokenUsageEvent,
    ToolActivityEvent,
    TranscriptionCompletedEvent,
)
from chatbot.pipeline.messages import GenerateResponseRequest
from chatbot.pipeline.queue_types import TextPromptItem
from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker
from chatbot.pipeline.turn_admission import TurnAdmission, TurnAdmissionSink
from chatbot.pipeline.turn_trace import trace
from chatbot.utils.utils import generate_id

logger = logging.getLogger(__name__)


class ResponseSpeakEvent(BaseModel):
    type: Literal["response.speak"] = "response.speak"
    text: str


class ListeningAudioEvent(BaseModel):
    type: Literal["input_audio_buffer.listening"] = "input_audio_buffer.listening"
    event_id: str
    audio: str


class InputAudioBufferTurnAdmittedEvent(BaseModel):
    type: Literal["input_audio_buffer.turn_admitted"] = "input_audio_buffer.turn_admitted"
    event_id: str
    admission_id: str
    item_id: str
    interrupt_output: bool


PIPELINE_SAMPLE_RATE = 16000
CHUNK_SAMPLES = 512
BYTES_PER_SAMPLE = 2
CHUNK_SIZE_BYTES = CHUNK_SAMPLES * BYTES_PER_SAMPLE

_ResponseStatus = Literal["completed", "cancelled", "failed", "incomplete", "in_progress"]
_StatusReason = Literal["turn_detected", "client_cancelled", "max_output_tokens", "content_filter"]

_EVENT_TYPE_TO_MODEL: dict[str, type[BaseModel]] = {
    "input_audio_buffer.append": InputAudioBufferAppendEvent,
    "input_audio_buffer.commit": InputAudioBufferCommitEvent,
    "output_audio_buffer.clear": OutputAudioBufferClearEvent,
    "session.update": SessionUpdateEvent,
    "conversation.item.create": ConversationItemCreateEvent,
    "response.create": ResponseCreateEvent,
    "response.speak": ResponseSpeakEvent,
    "response.cancel": ResponseCancelEvent,
}

ClientEvent = Union[
    InputAudioBufferAppendEvent,
    InputAudioBufferCommitEvent,
    OutputAudioBufferClearEvent,
    SessionUpdateEvent,
    ConversationItemCreateEvent,
    ResponseCreateEvent,
    ResponseSpeakEvent,
    ResponseCancelEvent,
]

ServerEvent = Union[
    SessionCreatedEvent,
    SessionUpdatedEvent,
    RealtimeErrorEvent,
    InputAudioBufferSpeechStartedEvent,
    InputAudioBufferSpeechStoppedEvent,
    InputAudioBufferTurnAdmittedEvent,
    ListeningAudioEvent,
    ConversationItemCreatedEvent,
    ConversationItemInputAudioTranscriptionDeltaEvent,
    ConversationItemInputAudioTranscriptionCompletedEvent,
    ResponseCreatedEvent,
    ResponseDoneEvent,
    ResponseAudioDeltaEvent,
    ResponseAudioDoneEvent,
    ResponseAudioTranscriptDeltaEvent,
    ResponseAudioTranscriptDoneEvent,
    ResponseFunctionCallArgumentsDoneEvent,
    ResponseTextDeltaEvent,
    ResponseTextDoneEvent,
]

RealtimeEvent = Union[ClientEvent, ServerEvent]


class ConnState(BaseModel):
    """Per-connection mutable state, including all protocol-level IDs."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    session_id: str = Field(default_factory=lambda: generate_id("session"))
    conversation_id: str = Field(default_factory=lambda: generate_id("conv"))
    runtime_config: RuntimeConfig = Field(default_factory=RuntimeConfig)
    listening_cues: bool = False
    last_cue_turn: str | None = None
    next_cue_at: float = 0.0
    in_response: bool = False
    response_pending: bool = False
    audio_buffer_has_data: bool = False
    audio_remainder: bytes = b""
    current_response_id: Optional[str] = None
    current_item_id: Optional[str] = None
    content_index: int = 0
    input_audio_duration_s: float = 0.0
    last_item_id: Optional[str] = None
    current_response_params: RealtimeResponseCreateParams | None = None
    pending_output_text_parts: list[str] = Field(default_factory=list)
    pending_assistant_item_id: Optional[str] = None
    pending_assistant_output_index: Optional[int] = None
    # Function calls the model has requested during the current response, so
    # response.done's output can include them per the OpenAI Realtime protocol.
    pending_function_calls: list[RealtimeConversationItemFunctionCall] = Field(default_factory=list)
    response_usage: UsageMetrics = Field(default_factory=UsageMetrics)
    speculative_turn_id: Optional[str] = None
    speculative_turn_revision: Optional[int] = None
    speculative_user_turn_id: Optional[str] = None
    speculative_user_turn_revision: Optional[int] = None
    speculative_user_speech_stopped_at_s: Optional[float] = None
    speculative_user_item_id: Optional[str] = None
    speculative_input_item_id: Optional[str] = None
    speculative_audio_duration_s: float = 0.0
    recent_admission_ids: list[str] = Field(default_factory=list)
    # Client conversation.item.create items that arrived while a response was
    # generating. Applying them mid-generation races the LLM handler's chat
    # write-back (cross-thread), so they are buffered here and flushed in order
    # once the response completes. See ConversationHandler.flush_deferred_items.
    deferred_items: list[ConversationItem] = Field(default_factory=list)


class RealtimeService:
    """Translates between OpenAI Realtime protocol events and internal pipeline messages.

    Each PipelineUnit owns one instance and uses it for the WebSocket session
    currently claiming that unit. Per-session response and audio
    state is keyed by connection id.
    """

    def __init__(
        self,
        text_prompt_queue: Queue[TextPromptItem] | None = None,
        should_listen: ThreadingEvent | None = None,
        chat_size: int = 20,
        speculative_turns: SpeculativeTurnTracker | None = None,
        default_instructions: str | None = None,
    ) -> None:
        self.text_prompt_queue = text_prompt_queue
        self.should_listen = should_listen
        self._chat_size = chat_size
        self.speculative_turns = speculative_turns
        self._default_instructions = default_instructions
        self.turn_admissions: TurnAdmissionSink | None = None
        self._conns: dict[str, ConnState] = {}
        self.total_usage = GlobalUsageMetrics()

        self.audio = AudioHandler(self)
        self.session = SessionHandler(self)
        self.response = ResponseHandler(self)
        self.conversation = ConversationHandler(self)

        self._pipeline_dispatch: dict[type[PipelineEvent], Callable[..., list[ServerEvent]]] = {
            ListeningCueEvent: self._on_listening_cue,
            SpeechStartedEvent: self.audio.on_speech_started,
            SpeechStoppedEvent: self.audio.on_speech_stopped,
            TokenUsageEvent: self._on_token_usage,
            TranscriptionCompletedEvent: self._on_transcription_completed,
            ResponseFailedEvent: self._on_response_failed,
            ToolActivityEvent: self.response.on_tool_activity,
        }

    # ── Connection lifecycle ─────────────────────

    def register(self) -> str:
        """Register a new connection and return its session_id."""
        if self.speculative_turns:
            self.speculative_turns.reset()
        state = ConnState(
            runtime_config=RuntimeConfig(
                chat=Chat(self._chat_size),
                session=RealtimeSessionCreateRequest(
                    type="realtime",
                    instructions=self._default_instructions,
                ),
            )
        )
        self._conns[state.session_id] = state
        self.total_usage.connections += 1
        return state.session_id

    def unregister(self, conn_id: str) -> None:
        st = self._conns.pop(conn_id, None)
        if st is not None:
            # Suppress any in-flight compaction splice so a daemon worker can't
            # mutate a Chat tied to a closed session, and don't make further
            # billable LLM calls on its behalf once the splice is suppressed.
            st.runtime_config.chat.close()
            st.runtime_config.background.close()
            self.total_usage += st.response_usage
            logger.info(
                "Session %s unregistered — cumulative: input_tokens=%d, output_tokens=%d, audio=%.2fs",
                conn_id,
                self.total_usage.input_tokens,
                self.total_usage.output_tokens,
                self.total_usage.audio_duration_s,
            )

    def _state(self, conn_id: str) -> ConnState:
        return self._conns[conn_id]

    @property
    def connection_ids(self) -> list[str]:
        return list(self._conns)

    # ── Client event parsing ─────────────────────

    @staticmethod
    def _next_event_id() -> str:
        return generate_id("event")

    def parse_client_event(self, raw: Mapping[str, object]) -> Optional[ClientEvent]:
        raw_type = raw.get("type")
        event_type: Optional[str] = raw_type if isinstance(raw_type, str) else None
        if event_type is None:
            logger.warning("Client event missing 'type' field")
            return None
        model_cls = _EVENT_TYPE_TO_MODEL.get(event_type)
        if model_cls is None:
            logger.warning(f"Unknown client event type: {event_type}")
            return None
        try:
            return model_cls.model_validate(raw)  # type: ignore[return-value]
        except ValidationError as e:
            logger.error(f"Invalid {event_type} payload: {e}")
            return None

    # ── Client event handlers ────────────────────

    def build_session_created(self, conn_id: str) -> SessionCreatedEvent:
        return self.session.build_session_created(conn_id)

    def build_session_updated(self, conn_id: str) -> SessionUpdatedEvent:
        return self.session.build_session_updated(conn_id)

    def handle_session_update(self, conn_id: str, event: SessionUpdateEvent) -> Optional[RealtimeErrorEvent]:
        error = self.session.handle_session_update(conn_id, event)
        requested = getattr(event.session, "listening_cues", None)
        if not error and requested is not None:
            self._state(conn_id).listening_cues = requested is True and os.getenv(
                "VOICE_LISTENING_CUES", "on"
            ).lower() not in {"off", "0", "false"}
        return error

    def apply_thinker(self, conn_id: str, value: object) -> RealtimeErrorEvent | None:
        """Set the per-session thinker from a client session.update field."""
        if not isinstance(value, str):
            return self.make_error("thinker must be 'luna' or 'pi'", "invalid_thinker")
        try:
            self._state(conn_id).runtime_config.thinker = parse_thinker(value)
        except ValueError as exc:
            return self.make_error(str(exc), "invalid_thinker")
        return None

    def handle_audio_append(self, conn_id: str, event: InputAudioBufferAppendEvent) -> list[bytes]:
        return self.audio.handle_audio_append(conn_id, event)

    def append_pcm(self, conn_id: str, pcm_bytes: bytes, src_rate: int) -> list[bytes]:
        return self.audio.append_pcm(conn_id, pcm_bytes, src_rate)

    def handle_audio_commit(self, conn_id: str) -> RealtimeErrorEvent | None:
        return self.audio.handle_audio_commit(conn_id)

    def begin_audio_response(self, conn_id: str) -> tuple[str, str, list[ServerEvent]]:
        return self.audio.begin_audio_response(conn_id)

    def begin_audio_output(self, conn_id: str) -> tuple[str, str, int, list[ServerEvent]]:
        return self.audio.begin_audio_output(conn_id)

    def encode_audio_chunk(self, conn_id: str, audio: bytes) -> list[ServerEvent]:
        return self.audio.encode_audio_chunk(conn_id, audio)

    def handle_response_create(self, conn_id: str, event: ResponseCreateEvent) -> ServerEvent | None:
        return self.response.handle_response_create(conn_id, event)

    def handle_response_speak(self, conn_id: str, event: ResponseSpeakEvent) -> ServerEvent | None:
        return self.response.handle_response_speak(conn_id, event)

    def handle_response_cancel(self, conn_id: str) -> list[ServerEvent]:
        return self.response.handle_response_cancel(conn_id)

    def finish_response(
        self,
        conn_id: str,
        status: _ResponseStatus = "completed",
        reason: _StatusReason | None = None,
    ) -> list[ServerEvent]:
        return self.response.finish_response(conn_id, status, reason)

    def handle_conversation_item_create(self, conn_id: str, event: ConversationItemCreateEvent) -> list[ServerEvent]:
        return self.conversation.handle_conversation_item_create(conn_id, event)

    def dispatch_pipeline_event(self, conn_id: str, event: PipelineEvent) -> list[ServerEvent]:
        """Route a pipeline text_output_queue event to the appropriate handler."""
        events = self._dispatch_pipeline_event(conn_id, event, wait_for_pending_reopen=True)
        return [] if events is None else events

    def try_dispatch_pipeline_event(self, conn_id: str, event: PipelineEvent) -> list[ServerEvent] | None:
        """Non-blocking dispatch.

        Returns ``None`` when dispatch must be retried after a speculative
        reopen candidate resolves.
        """
        return self._dispatch_pipeline_event(conn_id, event, wait_for_pending_reopen=False)

    def should_defer_pipeline_event(self, event: PipelineEvent) -> bool:
        if self.speculative_turns is None or not isinstance(event, (AssistantTextEvent, TokenUsageEvent)):
            return False
        return self.speculative_turns.has_pending_reopen_or_grace(
            getattr(event, "turn_id", None),
            getattr(event, "turn_revision", None),
        )

    def _dispatch_pipeline_event(
        self,
        conn_id: str,
        event: PipelineEvent,
        *,
        wait_for_pending_reopen: bool,
    ) -> list[ServerEvent] | None:
        is_stale = self._is_stale_turn_event(event, wait_for_pending_reopen=wait_for_pending_reopen)
        if is_stale is None:
            return None
        if is_stale:
            logger.info(
                "Ignoring stale %s for turn=%s rev=%s",
                event.type,
                getattr(event, "turn_id", None),
                getattr(event, "turn_revision", None),
            )
            return []

        self._observe_turn_event(event)
        if isinstance(event, AssistantTextEvent):
            return self.response.on_assistant_text(
                conn_id,
                event,
                wait_for_pending_reopen=wait_for_pending_reopen,
            )
        handler = self._pipeline_dispatch.get(type(event))
        if handler is None:
            logger.debug("Unhandled pipeline event type: %s", type(event).__name__)
            return []
        return handler(conn_id, event)

    def _is_stale_turn_event(self, event: PipelineEvent, *, wait_for_pending_reopen: bool = True) -> bool | None:
        if self.speculative_turns is None:
            return False
        if not isinstance(
            event,
            (
                TranscriptionCompletedEvent,
                AssistantTextEvent,
                TokenUsageEvent,
                ToolActivityEvent,
            ),
        ):
            return False
        turn_id = getattr(event, "turn_id", None)
        turn_revision = getattr(event, "turn_revision", None)
        if isinstance(event, (AssistantTextEvent, TokenUsageEvent)):
            is_latest: bool | None
            if wait_for_pending_reopen:
                is_latest = self.speculative_turns.is_latest(turn_id, turn_revision)
            else:
                is_latest = self.speculative_turns.try_is_latest_after_reopen_grace(turn_id, turn_revision)
            if is_latest is None:
                return None
            return not is_latest
        return not self.speculative_turns.is_latest(turn_id, turn_revision)

    def _observe_turn_event(self, event: PipelineEvent) -> None:
        if self.speculative_turns is None or isinstance(event, ListeningCueEvent):
            return
        self.speculative_turns.observe(
            getattr(event, "turn_id", None),
            getattr(event, "turn_revision", None),
        )

    # ── STT → LM bridge ────────────────────────────

    def _remember_admission(self, st: ConnState, admission_id: str) -> bool:
        if not admission_id or admission_id in st.recent_admission_ids:
            return False
        st.recent_admission_ids.append(admission_id)
        if len(st.recent_admission_ids) > 32:
            st.recent_admission_ids = st.recent_admission_ids[-32:]
        return True

    def _admit_turn(
        self,
        conn_id: str,
        st: ConnState,
        event: TranscriptionCompletedEvent,
        events: list[ServerEvent],
    ) -> list[ServerEvent]:
        interrupt_output = st.runtime_config.interrupt_response_enabled
        item_id = st.speculative_user_item_id or st.speculative_input_item_id or event.turn_id or ""
        admission_id = (
            f"{event.turn_id or ''}:{event.turn_revision if event.turn_revision is not None else 0}:{item_id}"
        )
        admitted: list[ServerEvent] = []
        if interrupt_output and st.in_response:
            admitted.extend(self.response.finish_response(conn_id, status="cancelled", reason="turn_detected"))
        if self._remember_admission(st, admission_id):
            trace(event.turn_id, event.turn_revision, "admit")
            admitted.append(
                InputAudioBufferTurnAdmittedEvent(
                    event_id=generate_id("event"),
                    admission_id=admission_id,
                    item_id=item_id,
                    interrupt_output=interrupt_output,
                )
            )
            if self.turn_admissions is not None:
                self.turn_admissions.on_turn_admitted(
                    TurnAdmission(admission_id=admission_id, interrupt_output=interrupt_output)
                )
        return admitted + events

    def _on_listening_cue(self, conn_id: str, event: ListeningCueEvent) -> list[ServerEvent]:
        st = self._state(conn_id)
        now = monotonic()
        if (
            not st.listening_cues
            or not st.runtime_config.allows_think
            or st.in_response
            or st.response_pending
            or st.last_cue_turn == event.turn_id
            or now < st.next_cue_at
            or now >= event.expires_at
            or (st.speculative_turn_id, st.speculative_turn_revision) != (event.turn_id, event.turn_revision)
            or not self.speculative_turns
            or not self.speculative_turns.can_signal_listening(event.turn_id, event.turn_revision)
        ):
            return []
        st.last_cue_turn = event.turn_id
        st.next_cue_at = now + 45
        trace(event.turn_id, event.turn_revision, "cue")
        return [ListeningAudioEvent(event_id=self._next_event_id(), audio=event.audio)]

    def _on_transcription_completed(self, conn_id: str, event: TranscriptionCompletedEvent) -> list[ServerEvent]:
        """Handle a final STT transcription: emit protocol event, append to chat, trigger LM."""
        if event.transcript and not any(ch.isalnum() for ch in event.transcript):
            # Punctuation alone ("." from a cough or a distant voice) has no words
            # to answer. It used to reach the model, which replied to it out loud.
            event = event.model_copy(update={"transcript": ""})
        st = self._state(conn_id)
        same_speculative_turn = event.turn_id is not None and event.turn_id == st.speculative_user_turn_id
        if same_speculative_turn:
            st.response_usage.audio_duration_s -= st.speculative_audio_duration_s
        else:
            st.speculative_audio_duration_s = 0.0

        cfg = st.runtime_config
        transcript = event.transcript
        # Every transcript that reaches here is answered. The word-level gate
        # that used to sit at this point — filler lists, ASR number bursts,
        # one-word blips, echo and duplicate detection — was removed: upstream
        # runs without it, and it could not reject the speech that actually
        # interrupts (a person in another room, speaking whole sentences),
        # while it could reject filler-heavy speech that was genuinely meant.
        response_transcript = transcript
        events = self.conversation.on_transcription_completed(conn_id, event)
        if event.turn_id is not None:
            st.speculative_audio_duration_s = st.input_audio_duration_s

        if response_transcript:
            if same_speculative_turn and st.speculative_user_item_id:
                replaced = cfg.chat.replace_user_message_text(st.speculative_user_item_id, response_transcript)
                if not replaced:
                    item = cfg.chat.add_item(make_user_message(response_transcript))
                    st.speculative_user_item_id = item.id
            else:
                item = cfg.chat.add_item(make_user_message(response_transcript))
                st.speculative_user_item_id = item.id
        elif same_speculative_turn and st.speculative_user_item_id:
            # An empty final for a turn already painted speculatively: take the
            # speculative message back out rather than leave a bubble the model
            # will answer. This used to also cover transcripts the word gate
            # hid; nothing is hidden now, so only a genuinely empty one lands.
            cfg.chat.remove_user_message(st.speculative_user_item_id)
            st.speculative_user_item_id = None
        elif event.turn_id is not None and event.turn_id != st.speculative_user_turn_id:
            st.speculative_user_item_id = None

        if event.turn_id is not None:
            st.speculative_user_turn_id = event.turn_id
            st.speculative_user_turn_revision = event.turn_revision
            st.speculative_user_speech_stopped_at_s = event.speech_stopped_at_s

        queue = self.text_prompt_queue
        if response_transcript:
            events = self._admit_turn(conn_id, st, event, events)
            if not cfg.allows_think:
                return events
            if queue:
                st.response_pending = True
                queue.put(
                    GenerateResponseRequest(
                        runtime_config=cfg,
                        speak_text=cfg.background.answer(response_transcript) if event.owner_verified else None,
                        language_code=event.language_code,
                        turn_id=event.turn_id,
                        turn_revision=event.turn_revision,
                        speech_stopped_at_s=event.speech_stopped_at_s,
                    )
                )
        else:
            # No LLM turn: tell the client to leave "processing" so the orb
            # does not sit on thinking after filler, empty STT, or an STT fault.
            if event.error:
                events.append(self.make_error(event.error, "stt_failed"))
            else:
                # Only an empty transcript reaches here now that nothing
                # suppresses a turn on its wording.
                events.append(self.make_error("Turn ignored (no_text)", "turn_ignored"))

        return events

    # ── Metrics ────────────────────────────────────

    def _on_token_usage(self, conn_id: str, event: TokenUsageEvent) -> list[ServerEvent]:
        """Accumulate input/output token counts on the connection's usage metrics."""
        if self.speculative_turns and not self.speculative_turns.is_latest(
            event.turn_id,
            event.turn_revision,
        ):
            logger.debug("Dropping stale token usage for turn=%s rev=%s", event.turn_id, event.turn_revision)
            return []
        st = self._state(conn_id)
        st.response_usage.input_tokens += event.input_tokens
        st.response_usage.output_tokens += event.output_tokens
        logger.info(
            "Token usage (response): input=%d, output=%d",
            st.response_usage.input_tokens,
            st.response_usage.output_tokens,
        )
        return []

    def _on_response_failed(self, conn_id: str, event: ResponseFailedEvent) -> list[ServerEvent]:
        """Surface the failure to the client and close the response as ``failed``.

        Emitted when generation failed (e.g. invalid out-of-band input, or the
        provider rejecting an empty context). A top-level ``error`` event carries
        the human-readable reason — ``response.done.status_details.error`` only
        has code/type, no message — then ``finish_response`` closes the slot.

        Idempotent: gated on an active or pending response. Pending implicit
        responses are announced and promoted to active so ``finish_response``
        can emit terminal events for a response the client already knows about.
        Once closed, a later EndOfResponse-driven close does nothing.
        """
        logger.info("Response failed: %s", event.message)
        st = self._state(conn_id)
        if not (st.in_response or st.response_pending):
            return []
        events: list[ServerEvent] = []
        if st.response_pending:
            _, _, created_events = self.audio.begin_audio_response(conn_id)
            events.extend(created_events)
        events.append(self.make_error(event.message, "response_failed"))
        events.extend(self.response.finish_response(conn_id, status="failed"))
        return events

    def get_usage(self) -> dict[str, Any]:
        """Return cumulative usage metrics across all completed responses."""
        data = self.total_usage.model_dump()
        data["total_tokens"] = data["input_tokens"] + data["output_tokens"]
        data["total_errors"] = self.total_usage.total_errors
        return data

    # ── Error ───────────────────────────────────

    def make_error(self, message: str, _type: str) -> RealtimeErrorEvent:
        self.total_usage.record_error(_type)
        return build_error_event(message, _type)


def build_error_event(message: str, error_type: str) -> RealtimeErrorEvent:
    """Construct a RealtimeErrorEvent without touching any service-instance state.

    Used by the websocket route handler on pool rejection, where no unit's
    service should be charged with the error in its usage metrics.
    """
    return RealtimeErrorEvent(
        type="error",
        error=RealtimeError(message=message, type=error_type),
        event_id=generate_id("event"),
    )
