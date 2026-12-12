"""Convert normalized provider events into speech and ordered tool activity."""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass

from openai.types.realtime.conversation_item import (
    RealtimeConversationItemFunctionCall,
    RealtimeConversationItemFunctionCallOutput,
)
from openai.types.responses import ResponseFunctionToolCall

from chatbot.LLM.generation import GenerationState, Turn
from chatbot.LLM.provider_events import (
    AssistantMessage,
    ProviderEvent,
    TextDelta,
    ToolCall,
    Usage,
)
from chatbot.LLM.sentence_batcher import SentenceBatcher
from chatbot.LLM.server_tools import ServerToolExecutor
from chatbot.LLM.utils import remove_unspeechable
from chatbot.pipeline.handler_types import LLMOut
from chatbot.pipeline.messages import ToolActivity

logger = logging.getLogger(__name__)


@dataclass
class ResponseDelivery:
    server_tools: ServerToolExecutor | None
    stream_batch_sentences: int
    note_spoken_token: Callable[[], None]

    def _runs_server_side(self, tool_name: str) -> bool:
        return self.server_tools is not None and self.server_tools.handles(tool_name)

    def split_tool_calls(
        self, calls: list[ResponseFunctionToolCall]
    ) -> tuple[list[ResponseFunctionToolCall], list[ResponseFunctionToolCall]]:
        """Partition one round's tool calls into (server-side, client-side)."""
        server_calls = [call for call in calls if self._runs_server_side(call.name)]
        client_calls = [call for call in calls if not self._runs_server_side(call.name)]
        return server_calls, client_calls

    # ── output helpers ──────────────────────────────────────────────────────--

    @staticmethod
    def _spoken_text(turn: Turn, raw: str) -> str:
        """Text the client should speak: verbatim for text-only turns, TTS-filtered for audio."""
        return raw if not turn.wants_audio else remove_unspeechable(raw)

    @staticmethod
    def _fold_bookkeeping_event(event: ProviderEvent, state: GenerationState) -> bool:
        """Fold Usage/AssistantMessage events into the state. Returns True if handled."""
        if isinstance(event, Usage):
            state.note_usage(event)
            return True
        if isinstance(event, AssistantMessage):
            state.buffer_assistant(event.content)
            return True
        return False

    def _flush_batch(self, turn: Turn, batch: list[str]) -> Iterator[LLMOut]:
        """Emit one sentence batch unless the turn went stale while it was filling."""
        if not batch:
            return
        if not turn.can_release():
            logger.info("LLM generation cancelled (stale speculative turn)")
            return
        yield turn.chunk(text=" ".join(batch))

    def _record_tool_call(self, state: GenerationState, turn: Turn, item: ResponseFunctionToolCall) -> Iterator[LLMOut]:
        """Persist a tool call (and any assistant text seen so far) and announce it.

        The function_call must already exist in the conversation by the time the
        client returns its ``function_call_output``; otherwise a fast client
        races ahead of the deferred end-of-turn write-back and the output is
        rejected ("No function_call with call_id ... found"), which makes the
        model re-issue the same tool call. The call lands in ``_pending_tool_calls``
        (not serialized until its output pairs it), so eager recording is safe.

        Tools the server runs itself are announced as :class:`ToolActivity`
        (the client shows them, it does not execute them); everything else is
        forwarded in a chunk for the client to run. A stale turn records nothing."""
        state.tools.append(item)
        fc_item = RealtimeConversationItemFunctionCall(
            type="function_call",
            name=item.name,
            arguments=item.arguments,
            call_id=item.call_id,
            id=item.id,
            status=item.status,
        )
        if not turn.can_release():
            logger.info("LLM generation cancelled (stale speculative turn)")
            return
        # Flush assistant text accumulated before this call first (so history
        # order matches what the client received), then persist the call —
        # all before anything leaves for the client.
        state.record(turn, [*state.pending, fc_item])
        state.pending.clear()
        if self._runs_server_side(item.name):
            yield ToolActivity(
                status="started",
                call_id=item.call_id,
                item_id=fc_item.id or "",
                name=item.name,
                arguments=item.arguments or "{}",
                turn_id=turn.turn_id,
                turn_revision=turn.turn_revision,
                cancel_generation=turn.gen,
            )
            return
        yield turn.chunk(tools=[item])

    def run_server_tools(
        self,
        calls: list[ResponseFunctionToolCall],
        state: GenerationState,
        turn: Turn,
    ) -> Generator[LLMOut, None, bool]:
        """Execute this round's server-side calls, append their outputs, report them.

        Returns False when the turn was interrupted while tools were running; the
        outputs are then dropped and the response ends without another model call."""
        assert self.server_tools is not None

        def interrupted() -> bool:
            return turn.interrupted()

        outputs = self.server_tools.run_many(calls, is_cancelled=interrupted)
        if any(output is None for output in outputs) or interrupted():
            logger.info("LLM generation cancelled while tools were running")
            return False
        for call, output in zip(calls, outputs, strict=True):
            assert output is not None
            output_item = RealtimeConversationItemFunctionCallOutput(
                type="function_call_output",
                call_id=call.call_id,
                output=output,
            )
            state.record(turn, [output_item])
            yield ToolActivity(
                status="finished",
                call_id=call.call_id,
                item_id=output_item.id or "",
                name=call.name,
                arguments=call.arguments or "{}",
                output=output,
                turn_id=turn.turn_id,
                turn_revision=turn.turn_revision,
                cancel_generation=turn.gen,
            )
        return True

    # ── consumption ─────────────────────────────────────────────────────────--

    def consume_streaming(
        self,
        events: Iterator[ProviderEvent],
        state: GenerationState,
        turn: Turn,
    ) -> Generator[LLMOut, None, bool]:
        cancelled = False
        batcher = SentenceBatcher(self.stream_batch_sentences)

        for event in events:
            if turn.interrupted():
                logger.info("LLM generation cancelled (interruption)")
                cancelled = True
                break

            if self._fold_bookkeeping_event(event, state):
                continue
            if isinstance(event, ToolCall):
                # Flush any pending spoken text before emitting the tool call.
                pending = batcher.drain()
                if pending:
                    if not turn.latest():
                        logger.info("LLM generation cancelled (stale speculative turn)")
                        cancelled = True
                        break
                    yield from self._flush_batch(turn, pending)
                yield from self._record_tool_call(state, turn, event.item)
            elif isinstance(event, TextDelta):
                if event.text.strip():
                    self.note_spoken_token()
                if not turn.wants_audio:
                    # Text-only: forward verbatim. Keep every character (no
                    # remove_unspeechable, which strips TTS-unfriendly symbols) and
                    # don't sentence-split (sent_tokenize collapses newlines/markdown).
                    state.saw_text |= bool(event.text)
                    if event.text:
                        if not turn.latest():
                            logger.info("LLM generation cancelled (stale speculative turn)")
                            cancelled = True
                            break
                        yield turn.chunk(text=event.text)
                    continue
                filtered = self._spoken_text(turn, event.text)
                state.saw_text |= bool(filtered)
                for ready in batcher.add(filtered):
                    if not turn.latest():
                        logger.info("LLM generation cancelled (stale speculative turn)")
                        cancelled = True
                        break
                    yield from self._flush_batch(turn, ready)
                if cancelled:
                    break

        if turn.interrupted():
            cancelled = True
        if not cancelled:
            pending = batcher.drain()
            if pending:
                if turn.stale_generation():
                    logger.info("LLM generation cancelled (interruption)")
                else:
                    yield from self._flush_batch(turn, pending)
        return not cancelled and not turn.interrupted()

    def consume_nonstreaming(
        self,
        events: Iterator[ProviderEvent],
        state: GenerationState,
        turn: Turn,
    ) -> Generator[LLMOut, None, bool]:
        if turn.interrupted():
            logger.info("LLM generation cancelled (interruption)")
            return False
        for event in events:
            if self._fold_bookkeeping_event(event, state):
                continue
            if isinstance(event, ToolCall):
                yield from self._record_tool_call(state, turn, event.item)
            elif isinstance(event, TextDelta):
                spoken = self._spoken_text(turn, event.text)
                state.saw_text |= bool(spoken)
                out = spoken if not turn.wants_audio else spoken.strip()
                if out and turn.can_release():
                    yield turn.chunk(text=out)
        return not turn.interrupted()
