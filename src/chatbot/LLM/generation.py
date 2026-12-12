"""One model turn, its speculative output gate, and transactional history writes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Optional

from openai.types.realtime.conversation_item import (
    RealtimeConversationItemAssistantMessage,
    RealtimeConversationItemFunctionCall,
    RealtimeConversationItemFunctionCallOutput,
)
from openai.types.realtime.realtime_conversation_item_assistant_message import (
    Content as AssistantContent,
)
from openai.types.responses import ResponseFunctionToolCall
from pydantic import BaseModel, ConfigDict, Field

from chatbot.LLM.chat import Chat, CompactFn, SupportedItem
from chatbot.LLM.provider_events import Usage
from chatbot.pipeline.cancel_scope import CancelScope
from chatbot.pipeline.messages import LLMResponseChunk
from chatbot.pipeline.speculative_turns import SpeculativeTurnTracker
from chatbot.utils.utils import is_out_of_band


class Turn(BaseModel):
    """Per-request context threaded through generation (immutable for the turn)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    language_code: Optional[str]
    gen: int | None
    runtime_config: Any
    response: Any
    turn_id: str | None
    turn_revision: int | None
    speech_stopped_at_s: float | None
    wants_audio: bool

    cancel_scope: CancelScope | None
    tracker: SpeculativeTurnTracker | None

    def latest(self) -> bool:
        return self.tracker is None or self.tracker.is_latest(self.turn_id, self.turn_revision)

    def stale_generation(self) -> bool:
        return self.cancel_scope is not None and self.gen is not None and self.cancel_scope.is_stale(self.gen)

    def interrupted(self) -> bool:
        return self.stale_generation() or not self.latest()

    def can_release(self) -> bool:
        """Apply the same pause guard to speech, tool calls and retries."""
        if self.wants_audio and self.tracker is not None:
            if not self.tracker.release_reply(self.turn_id, self.turn_revision):
                return False
        return not self.interrupted()

    def chunk(
        self,
        *,
        text: str = "",
        tools: list[ResponseFunctionToolCall] | None = None,
        language_code: Optional[str] = None,
    ) -> LLMResponseChunk:
        return LLMResponseChunk(
            text=text,
            language_code=language_code if language_code is not None else self.language_code,
            tools=tools or [],
            runtime_config=self.runtime_config,
            response=self.response,
            turn_id=self.turn_id,
            turn_revision=self.turn_revision,
            speech_stopped_at_s=self.speech_stopped_at_s,
            cancel_generation=self.gen,
        )


class GenerationState(BaseModel):
    """Mutable accumulators collected while consuming a turn's events."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # The chat serialised for each model call this response. Items recorded
    # mid-response (assistant text, tool calls, tool outputs) are appended here
    # so the next server-side tool round sees them.
    active_chat: Chat | None = None
    tools: list[ResponseFunctionToolCall] = Field(default_factory=list)
    pending: list[SupportedItem] = Field(default_factory=list)
    recorded_item_ids: set[str] = Field(default_factory=set)
    recorded_call_ids: set[str] = Field(default_factory=set)
    saw_text: bool = False  # Never retry after emitting text. Do not retain a second transcript.
    input_tokens: int = 0  # summed over every model call in the response
    output_tokens: int = 0

    def note_usage(self, event: Usage) -> None:
        """Accumulate token accounting from one model call."""
        self.input_tokens += event.input_tokens
        self.output_tokens += event.output_tokens

    def buffer_assistant(self, content: list[AssistantContent]) -> None:
        """Queue a complete assistant message for the end-of-turn write-back."""
        self.pending.append(RealtimeConversationItemAssistantMessage(type="message", role="assistant", content=content))

    def record(self, turn: Turn, items: list[SupportedItem]) -> None:
        """Append items to the chat the model reads next round and, for in-band
        turns, to the default conversation.

        ``self.active_chat`` is the per-response working copy: server-side tool
        rounds re-serialise it, so it must see assistant text, function calls and
        their outputs as they happen. Out-of-band turns stop there (their context
        is a throwaway); in-band turns also persist to the default conversation
        so a client ``function_call_output`` can pair with its call."""
        for item in items:
            recorded = self.active_chat.add_item(item) if self.active_chat is not None else item
            if not is_out_of_band(turn.response):
                recorded = turn.runtime_config.chat.add_item(item)
            if recorded.id is not None:
                self.recorded_item_ids.add(recorded.id)
            if (
                isinstance(recorded, (RealtimeConversationItemFunctionCall, RealtimeConversationItemFunctionCallOutput))
                and recorded.call_id
            ):
                self.recorded_call_ids.add(recorded.call_id)


class GenerationTransaction:
    """Tracks whether a transactional generation wrote history it must roll back."""

    def __init__(self, original_chat: Chat, user_message_id: str | None) -> None:
        self._original_chat = original_chat
        self._user_message_id = user_message_id
        self.committed = False
        self._rolled_back = False

    def rollback(self, state: GenerationState) -> None:
        """Remove this generation's provisional writes unless it committed. Idempotent."""
        if self._user_message_id is None or self.committed or self._rolled_back:
            return
        self._original_chat.rollback_generation(
            self._user_message_id,
            item_ids=state.recorded_item_ids,
            call_ids=state.recorded_call_ids,
        )
        self._rolled_back = True

    def commit(
        self,
        compactor: CompactFn | None,
        state: GenerationState,
        turn: Turn,
        consumed_image_ids: set[str],
        history_commit_fn: Callable[[], None] | None,
    ) -> None:
        """Write trailing items back to the default conversation (raises on failure)."""
        # Out-of-band responses emit output and usage but never write back to the
        # default conversation (their context was a throwaway chat).
        if is_out_of_band(turn.response):
            self.committed = True
            return
        # Tool calls (and any assistant text preceding them) were already
        # written eagerly in _record_tool_call; only trailing items remain.
        for item in state.pending:
            recorded = self._original_chat.add_item(item)
            if recorded.id is not None:
                state.recorded_item_ids.add(recorded.id)
        self._original_chat.strip_images(consumed_image_ids)
        if history_commit_fn is not None:
            history_commit_fn()
        self._original_chat.trim_if_needed(compactor)
        self.committed = True
