from __future__ import annotations

import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterator
from typing import Any, Optional

import httpx
from openai import OpenAI

from chatbot.baseHandler import BaseHandler
from chatbot.LLM.chat import Chat, ChatItemError
from chatbot.LLM.chat_factories import build_active_chat, make_system_message, make_user_message
from chatbot.LLM.compaction_prompt import CompactGenerateFn, build_compactor
from chatbot.LLM.generation import GenerationState, GenerationTransaction, Turn
from chatbot.LLM.provider_events import ProviderEvent
from chatbot.LLM.response_delivery import ResponseDelivery
from chatbot.LLM.server_tools import MAX_TOOL_ROUNDS, TOOL_TIME_BUDGET_S, ServerToolExecutor
from chatbot.LLM.text_prompt import build_text_system_prompt
from chatbot.LLM.utils import resolve_auto_language
from chatbot.LLM.voice_output import PlanningDetected, voice_events
from chatbot.LLM.voice_prompt import build_voice_system_prompt
from chatbot.pipeline.cancel_scope import CancelScope
from chatbot.pipeline.handler_types import LLMIn, LLMOut
from chatbot.pipeline.messages import (
    EndOfResponse,
    LLMResponseChunk,
    TokenUsage,
)
from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker
from chatbot.pipeline.turn_trace import trace
from chatbot.utils.utils import is_out_of_band, response_wants_audio

logger = logging.getLogger(__name__)

# About 18–24 seconds of default SDK backoff before warmup fails.
WARMUP_MAX_RETRIES = 6
# Spoken turns cannot sit on provider reasoning/keep-alives that reset the HTTP
# read timeout without ever emitting a TextDelta. After this many seconds with
# no speakable token, the turn ends with the same apology as a ReadTimeout.
FIRST_SPOKEN_TOKEN_S = 8.0
# A keyless local OpenAI-compatible gateway (e.g. magpie) ignores whatever Bearer
# token arrives; the SDK still needs a non-empty string to build a client.
LOCAL_GATEWAY_API_KEY = "not-needed"

SerializeFn = Callable[[Chat], Any]
RequestFn = Callable[[Any, dict[str, Any]], Any]
EventIteratorFn = Callable[[Any], Iterator[ProviderEvent]]


class BaseOpenAICompatibleHandler(BaseHandler[LLMIn, LLMOut], ABC):
    """Shared lifecycle for OpenAI-compatible LLM backends (Responses & Chat
    Completions).

    Subclasses implement four hooks — :meth:`warmup`,
    :meth:`_build_compaction_generate_fn`, :meth:`_serialize`, :meth:`_request`,
    :meth:`_iter_events` and :meth:`_build_optional_kwargs` — and inherit the
    request/response orchestration: speculative-turn gating, cancellation,
    sentence batching, text-only vs audio handling, history write-back, token
    usage, out-of-band handling and error termination.
    """

    # ── setup ─────────────────────────────────────────────────────────────────

    def setup(
        self,
        model_name: str = "anthropic/claude-haiku-5.5",
        device: str = "cuda",
        gen_kwargs: dict[str, Any] = {},
        base_url: str = "https://openrouter.ai/api/v1",
        api_key: Optional[str] = None,
        stream: bool = True,
        user_role: str = "user",
        cancel_scope: CancelScope | None = None,
        speculative_turns: SpeculativeTurnTracker | None = None,
        disable_thinking: bool = True,
        reasoning_effort: Optional[str] = None,
        request_timeout_s: float = 20.0,
        stream_batch_sentences: int = 3,
        enable_lang_prompt: bool = False,
        compact_history: bool = False,
        **_kwargs: Any,
    ) -> None:
        self.cancel_scope = cancel_scope
        self.speculative_turns = speculative_turns
        self.model_name = model_name
        self.stream = stream
        self.stream_batch_sentences = max(1, stream_batch_sentences)
        self.enable_lang_prompt = enable_lang_prompt
        self.gen_kwargs = dict(gen_kwargs)
        self.base_url = base_url
        self.request_timeout_s = float(request_timeout_s)
        self.request_timeout = httpx.Timeout(
            self.request_timeout_s,
            connect=min(10.0, self.request_timeout_s),
        )

        self.user_role = user_role
        if api_key is None:
            api_key = os.environ.get("OPENROUTER_API_KEY")
        if api_key is None and base_url and "openrouter.ai" not in base_url:
            # An explicitly configured non-OpenRouter endpoint (e.g. a local magpie
            # gateway) carries no credential; if it really wanted one, warmup()
            # fails loudly at startup rather than mid-conversation.
            api_key = LOCAL_GATEWAY_API_KEY
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self._reasoning_effort = (reasoning_effort or "").strip().lower() or None
        self._extra_body = self._build_extra_body(base_url, disable_thinking, self._reasoning_effort)
        if self._reasoning_effort == "none" and model_name.lower().startswith("omlx/qwen"):
            self._extra_body = {"chat_template_kwargs": {"enable_thinking": False}}
        self.compactor = build_compactor(self._build_compaction_generate_fn()) if compact_history else None
        # Research runs in this process now; there is no service to point at.
        self.server_tools = ServerToolExecutor()
        self.first_spoken_token_s = FIRST_SPOKEN_TOKEN_S
        self.warmup()

    # Class-level defaults so partially-initialised handlers (tests build them
    # with object.__new__) still have every attribute _request() reads.
    _reasoning_effort: Optional[str] = None
    _extra_body: Optional[dict[str, Any]] = None
    server_tools: ServerToolExecutor | None = None
    first_spoken_token_s: float = FIRST_SPOKEN_TOKEN_S
    _stream_turn: Turn | None = None
    _stream_speak_deadline: float | None = None
    _stream_speak_pending: bool = False

    @classmethod
    def _build_extra_body(
        cls,
        base_url: Optional[str],
        disable_thinking: bool,
        reasoning_effort: Optional[str],
    ) -> Optional[dict[str, Any]]:
        """Build the provider-specific ``extra_body`` used to turn reasoning off.

        When a ``reasoning_effort`` is configured it is sent as the standard
        ``reasoning: {effort}`` request parameter (see :meth:`_request`) and no
        extra body is needed. Otherwise, for providers that only understand the
        chat-template flag (vLLM/Qwen), ``disable_thinking`` sends
        ``chat_template_kwargs.enable_thinking=false``.
        """
        if reasoning_effort:
            return None
        if disable_thinking:
            return {"chat_template_kwargs": {"enable_thinking": False}}
        return None

    # ── subclass hooks ──────────────────────────────────────────────────────--

    @abstractmethod
    def warmup(self) -> None:
        """Issue a cheap request so the model/connection is ready before serving."""
        ...

    @abstractmethod
    def _build_compaction_generate_fn(self) -> CompactGenerateFn:
        """Return a ``(system, user) -> text`` fn used to compact long histories."""
        ...

    @abstractmethod
    def _serialize(self, active_chat: Chat) -> Any:
        """Serialise the chat to the backend's request payload (input/messages)."""
        ...

    @abstractmethod
    def _request(self, api_input: Any, optional_kwargs: dict[str, Any]) -> Any:
        """Issue the create() call and return the response or stream."""
        ...

    @abstractmethod
    def _iter_stream_events(self, api_response: Any) -> Iterator[ProviderEvent]:
        """Map a streaming response to normalised :data:`ProviderEvent`s."""
        ...

    @abstractmethod
    def _iter_response_events(self, api_response: Any) -> Iterator[ProviderEvent]:
        """Map a non-streaming response to normalised :data:`ProviderEvent`s."""
        ...

    def _iter_events(self, api_response: Any) -> Iterator[ProviderEvent]:
        """Dispatch to the stream/non-stream mapper. ``self.stream`` is the single
        source of truth (it set the request's ``stream=`` flag), so the response
        type always matches it."""
        if self.stream:
            yield from self._iter_stream_events(api_response)
        else:
            yield from self._iter_response_events(api_response)

    @abstractmethod
    def _build_optional_kwargs(self, req_tools: Any, req_tool_choice: Any) -> dict[str, Any]:
        """Build the per-request tools/tool_choice kwargs in the backend's shape."""
        ...

    # ── speculative-turn / cancellation gating ─────────────────────────────────

    def _turn_output_allowed(self, turn_id: str | None, turn_revision: int | None) -> bool:
        if self.speculative_turns is None:
            return True
        return self.speculative_turns.is_latest(turn_id, turn_revision)

    def _abort_stream_if_needed(self, api_response: Any) -> bool:
        """Stop a stream that was cancelled or that never started speaking.

        ``cancel_scope.cancel()`` cannot abort a blocked httpx read. It *can*
        be observed on every SSE event, including reasoning/keep-alive events
        that ``_iter_stream_events`` otherwise skips — those events reset the
        HTTP read timeout without ever reaching ``_consume_streaming``.
        """
        turn = self._stream_turn
        if turn is not None and turn.interrupted():
            logger.info("LLM generation cancelled (interruption)")
            self._close_response(api_response)
            return True
        if self._stream_speak_pending and self._stream_speak_deadline is None:
            # First event: the stream is live, so start the speaking clock.
            self._stream_speak_deadline = time.monotonic() + float(self.first_spoken_token_s)
        deadline = self._stream_speak_deadline
        if deadline is not None and time.monotonic() > deadline:
            logger.warning(
                "No spoken token after %.1fs; ending the current response",
                self.first_spoken_token_s,
            )
            self._close_response(api_response)
            raise httpx.ReadTimeout("first spoken token")
        return False

    def _note_spoken_token(self) -> None:
        turn = self._stream_turn
        if self._stream_speak_pending and turn and turn.speech_stopped_at_s is not None:
            trace(
                turn.turn_id, turn.turn_revision, "model_text", 1000 * (time.perf_counter() - turn.speech_stopped_at_s)
            )
        self._stream_speak_pending = False
        self._stream_speak_deadline = None

    def _apply_config(
        self,
        chat: Chat,
        instructions: Optional[str],
        wants_audio: bool = True,
        tool_names: Optional[list[str]] = None,
    ) -> None:
        if instructions:
            if wants_audio:
                full_instructions = build_voice_system_prompt(
                    instructions, tool_names=tool_names, clock_in_turn=self.model_name.lower().startswith("omlx/")
                )
            else:
                full_instructions = build_text_system_prompt(instructions)
            logger.info(
                "Applied %s system prompt (%d chars, conversation_partner=%s)",
                "voice" if wants_audio else "text",
                len(full_instructions),
                "conversation partner" in full_instructions.lower(),
            )
            chat.add_item(make_system_message(full_instructions))

    def _round_kwargs(
        self,
        tool_round: int,
        research_started: float,
        optional_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """Per-round request kwargs: force a final answer once the research budget is spent."""
        research_s = time.monotonic() - research_started
        out_of_rounds = tool_round == MAX_TOOL_ROUNDS
        out_of_time = tool_round > 0 and research_s > TOOL_TIME_BUDGET_S
        if (out_of_rounds or out_of_time) and "tools" in optional_kwargs:
            logger.warning("Research budget reached (round %d, %.1fs); forcing a final answer", tool_round, research_s)
            return {**optional_kwargs, "tool_choice": "none"}
        return optional_kwargs

    def _pump_tool_rounds(
        self,
        active_chat: Chat,
        turn: Turn,
        optional_kwargs: dict[str, Any],
        state: GenerationState,
        consumed_image_ids: set[str],
        serialize_fn: SerializeFn | None,
        request_fn: RequestFn | None,
        event_iterator_fn: EventIteratorFn | None,
    ) -> Generator[LLMOut, None, tuple[bool, str | None]]:
        """Run model call → consume → server-tool rounds until the turn ends.

        Returns ``(generation_completed, error_message)``. Each round streams
        text (spoken as it arrives) and may end in tool calls. Tools the server
        runs itself are executed here and the loop continues with their outputs
        in context; a tool the client must run ends the loop (the client posts
        its output and asks for a new response).
        """
        error_message: str | None = None
        generation_completed = False
        delivery = ResponseDelivery(self.server_tools, self.stream_batch_sentences, self._note_spoken_token)
        research_started = time.monotonic()
        api_response: Any = None
        self._stream_turn = turn
        # Armed on the first stream event, not here: this budget is for a
        # stream that is alive but never speaks (reasoning, keep-alives),
        # and starting it at request time charged it for connect and
        # provider queueing too. Median time to first byte here is 0.9s but
        # the tail reaches 10s, so one slow connection in seven spent the
        # whole budget before the model had said anything, and the user got
        # a canned apology instead of the reply.
        self._stream_speak_pending = bool(turn.wants_audio)
        self._stream_speak_deadline = None
        try:
            for tool_round in range(MAX_TOOL_ROUNDS + 1):
                api_input = (serialize_fn or self._serialize)(active_chat)
                # Images the model actually sees this turn; only these are stripped on
                # write-back, so an image a fast client injects mid-generation for the
                # next turn survives (it is not in this serialized snapshot).
                consumed_image_ids |= active_chat.image_message_ids()
                if not api_input:
                    # Nothing to send: empty `instructions` and no `input` (in the response,
                    # the default conversation, or the out-of-band context). The provider
                    # would reject this; fail with a clear message instead of an opaque error.
                    error_message = "Cannot generate a response: no instructions and no input were provided."
                    break
                round_kwargs = self._round_kwargs(tool_round, research_started, optional_kwargs)
                first_new_tool = len(state.tools)
                consume = delivery.consume_streaming if self.stream else delivery.consume_nonstreaming
                for attempt in range(2):
                    api_response = (request_fn or self._request)(api_input, round_kwargs)
                    if api_response is None:
                        return False, None
                    events = (event_iterator_fn or self._iter_events)(api_response)
                    try:
                        generation_completed = yield from consume(
                            voice_events(events) if turn.wants_audio else events, state, turn
                        )
                        break
                    except PlanningDetected:
                        self._close_response(api_response)
                        api_response = None
                        if turn.interrupted():
                            return False, None
                        # Never repeat a tool or an already spoken sentence.
                        if state.saw_text or state.tools or state.pending:
                            return False, None
                        if attempt:
                            if turn.can_release():
                                yield turn.chunk(text="Could you say that another way?")
                            return False, None
                        logger.warning("Withheld planning from voice output. Retrying once for a direct answer.")
                        api_input = [
                            *api_input,
                            {
                                "role": "user",
                                "type": "message",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": "Answer me directly in one short sentence. Omit all analysis.",
                                    }
                                ],
                            },
                        ]
                self._close_response(api_response)
                api_response = None
                if not generation_completed:
                    break
                server_calls, client_calls = delivery.split_tool_calls(state.tools[first_new_tool:])
                if server_calls:
                    logger.info(
                        "Tool round %d: running %s server-side",
                        tool_round + 1,
                        ", ".join(call.name for call in server_calls),
                    )
                    generation_completed = yield from delivery.run_server_tools(server_calls, state, turn)
                    if not generation_completed:
                        break
                # A client-side tool in the same round still has to
                # finish on the client before the model can continue.
                if client_calls or not server_calls:
                    break
        finally:
            self._stream_turn = None
            self._stream_speak_pending = False
            self._stream_speak_deadline = None
            self._close_response(api_response)
        return generation_completed, error_message

    def _timeout_apology(self, turn: Turn) -> Iterator[LLMOut]:
        """Canned fallback when the provider read times out (skipped when stale)."""
        if not turn.can_release():
            return
        # Canned apology carries no language_code (mirrors the prior handlers).
        yield LLMResponseChunk(
            text="Wow I'm a bit slow today, could you repeat that?",
            runtime_config=turn.runtime_config,
            response=turn.response,
            turn_id=turn.turn_id,
            turn_revision=turn.turn_revision,
            speech_stopped_at_s=turn.speech_stopped_at_s,
            cancel_generation=turn.gen,
        )

    def _finish_turn(
        self,
        state: GenerationState,
        turn: Turn,
        history_committed: bool,
        error_message: str | None,
    ) -> Iterator[LLMOut]:
        """Emit token usage (when anything was committed) and the terminal response."""
        if history_committed and (state.input_tokens or state.output_tokens):
            yield TokenUsage(
                input_tokens=state.input_tokens,
                output_tokens=state.output_tokens,
                turn_id=turn.turn_id,
                turn_revision=turn.turn_revision,
            )
        yield EndOfResponse(
            turn_id=turn.turn_id,
            turn_revision=turn.turn_revision,
            cancel_generation=turn.gen,
            error=error_message,
        )

    # ── orchestration ─────────────────────────────────────────────────────────

    def _generate(
        self,
        active_chat: Chat,
        original_chat: Chat,
        turn: Turn,
        optional_kwargs: dict[str, Any],
        *,
        serialize_fn: SerializeFn | None = None,
        request_fn: RequestFn | None = None,
        event_iterator_fn: EventIteratorFn | None = None,
        transactional_user_message_id: str | None = None,
        history_commit_fn: Callable[[], None] | None = None,
    ) -> Generator[LLMOut, None, bool]:
        state = GenerationState(active_chat=active_chat)
        tx = GenerationTransaction(original_chat, transactional_user_message_id)
        consumed_image_ids: set[str] = set()
        error_message: str | None = None
        generation_completed = False

        try:
            try:
                generation_completed, error_message = yield from self._pump_tool_rounds(
                    active_chat,
                    turn,
                    optional_kwargs,
                    state,
                    consumed_image_ids,
                    serialize_fn,
                    request_fn,
                    event_iterator_fn,
                )
            except httpx.ReadTimeout:
                logger.warning(
                    "OpenAI API read timed out after %.1fs; ending the current response",
                    self.request_timeout_s,
                )
                yield from self._timeout_apology(turn)
            except Exception as exc:
                # Any other generation failure must still terminate the response: record
                # the error and fall through to the EndOfResponse below. Without this the
                # exception would escape process() and no EndOfResponse would be emitted,
                # leaving st.in_response stuck and locking every subsequent response.
                logger.exception("LLM generation failed; ending the current response")
                if error_message is None:
                    error_message = f"Language model generation failed: {exc}"

            if error_message is None and generation_completed and not turn.interrupted():
                try:
                    tx.commit(self.compactor, state, turn, consumed_image_ids, history_commit_fn)
                except Exception as exc:
                    logger.exception("LLM history commit failed; rolling back the current response")
                    error_message = f"Language model history commit failed: {exc}"

            tx.rollback(state)
            yield from self._finish_turn(state, turn, tx.committed, error_message)
            return tx.committed
        finally:
            tx.rollback(state)

    @staticmethod
    def _close_response(api_response: Any) -> None:
        if api_response is not None and hasattr(api_response, "close"):
            try:
                api_response.close()
            except Exception:
                pass

    def process(self, request: LLMIn) -> Iterator[LLMOut]:
        """Process a language model request and yield LLMResponseChunks."""
        runtime_config = request.runtime_config
        response = request.response
        turn_id = request.turn_id
        turn_revision = request.turn_revision
        speech_stopped_at_s = request.speech_stopped_at_s
        if request.speak_text is not None:
            if request.speak_text and (
                not self.speculative_turns or self.speculative_turns.release_reply(turn_id, turn_revision)
            ):
                yield LLMResponseChunk(
                    text=request.speak_text,
                    language_code=request.language_code,
                    runtime_config=runtime_config,
                    response=response,
                    turn_id=turn_id,
                    turn_revision=turn_revision,
                    speech_stopped_at_s=speech_stopped_at_s,
                    cancel_generation=self.cancel_scope.generation if self.cancel_scope else None,
                )
            yield EndOfResponse(
                turn_id=turn_id,
                turn_revision=turn_revision,
                cancel_generation=self.cancel_scope.generation if self.cancel_scope else None,
            )
            return
        if not self._turn_output_allowed(turn_id, turn_revision):
            logger.info("Skipping stale LLM request for turn=%s rev=%s", turn_id, turn_revision)
            yield EndOfResponse(
                turn_id=turn_id,
                turn_revision=turn_revision,
                cancel_generation=self.cancel_scope.generation if self.cancel_scope else None,
            )
            return

        original_chat = runtime_config.chat
        if is_out_of_band(response):
            try:
                active_chat = build_active_chat(original_chat, response)
            except ChatItemError as exc:
                logger.info("Out-of-band response rejected: %s", exc)
                yield EndOfResponse(
                    turn_id=turn_id,
                    turn_revision=turn_revision,
                    cancel_generation=self.cancel_scope.generation if self.cancel_scope else None,
                    error=str(exc),
                )
                return
        else:
            active_chat = original_chat.copy()
        language_code = request.language_code
        instructions = (
            response.instructions if response and response.instructions else runtime_config.session.instructions
        ) or ""
        req_tools = response.tools if response and response.tools else runtime_config.session.tools
        req_tool_choice = (
            response.tool_choice if response and response.tool_choice else runtime_config.session.tool_choice
        )
        wants_audio = response_wants_audio(response)
        tool_names = [name for tool in req_tools or [] if (name := getattr(tool, "name", None))]
        self._apply_config(active_chat, instructions, wants_audio, tool_names)
        language_code, lang_name = resolve_auto_language(language_code)
        if lang_name and self.enable_lang_prompt:
            active_chat.add_item(make_user_message(f"Please reply to my message in {lang_name}."))

        optional_kwargs = self._build_optional_kwargs(req_tools, req_tool_choice)

        # CancelScope.is_stale(gen) is checked when the stream iterator advances; a
        # blocked read inside httpx cannot be aborted by cancel_scope.cancel() from
        # the websocket router. Mitigations: request_timeout_s / ReadTimeout.
        gen = self.cancel_scope.generation if self.cancel_scope else None

        turn = Turn(
            cancel_scope=self.cancel_scope,
            tracker=self.speculative_turns,
            language_code=language_code,
            gen=gen,
            runtime_config=runtime_config,
            response=response,
            turn_id=turn_id,
            turn_revision=turn_revision,
            speech_stopped_at_s=speech_stopped_at_s,
            wants_audio=wants_audio,
        )
        yield from self._generate(active_chat, original_chat, turn, optional_kwargs)

    @property
    def timing_log_level(self) -> int:
        return logging.INFO

    def should_log_timing(self, output: LLMOut) -> bool:
        return isinstance(output, LLMResponseChunk) and self.last_time > self.min_time_to_debug
