from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from openai import Stream
from openai.types.realtime.realtime_conversation_item_assistant_message import (
    Content as AssistantContent,
)
from openai.types.responses import (
    ResponseCompletedEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseTextDeltaEvent,
)

from chatbot.LLM.base_openai_compatible_language_model import (
    WARMUP_MAX_RETRIES,
    BaseOpenAICompatibleHandler,
)
from chatbot.LLM.chat import Chat
from chatbot.LLM.compaction_prompt import CompactGenerateFn
from chatbot.LLM.provider_events import (
    AssistantMessage,
    ProviderEvent,
    TextDelta,
    ToolCall,
    Usage,
)
from chatbot.LLM.voice_recall import focus_recall
from chatbot.utils.utils import generate_id

logger = logging.getLogger(__name__)


class ResponsesApiModelHandler(BaseOpenAICompatibleHandler):
    """LLM handler that talks to OpenRouter's ``/v1/responses`` endpoint."""

    def warmup(self) -> None:
        logger.info(f"Warming up {self.__class__.__name__}")
        start = time.time()
        self.client.with_options(max_retries=WARMUP_MAX_RETRIES).responses.create(
            model=self.model_name,
            input=[
                {
                    "type": "message",
                    "role": "system",
                    "content": [{"type": "input_text", "text": "You are a helpful assistant"}],
                },
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            ],
            timeout=self.request_timeout,
        )
        end = time.time()
        logger.info(f"{self.__class__.__name__}:  warmed up! time: {(end - start):.3f} s")

    def _build_compaction_generate_fn(self) -> CompactGenerateFn:
        """Return a generate fn that calls the Responses API for compaction."""
        client = self.client
        model_name = self.model_name
        timeout = self.request_timeout

        def generate(system: str, user: str) -> str:
            response = client.responses.create(
                model=model_name,
                input=[
                    {
                        "type": "message",
                        "role": "system",
                        "content": [{"type": "input_text", "text": system}],
                    },
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": user}],
                    },
                ],
                timeout=timeout,
            )
            return response.output_text

        return generate

    # ── base hooks ──────────────────────────────────────────────────────────--

    def _serialize(self, active_chat: Chat) -> Any:
        items = active_chat.to_responses_api_chat()
        # A minute change in the first system message invalidates the local
        # model's entire prefix cache. Timestamp only the latest request copy.
        if self._stream_turn and self._stream_turn.wants_audio and self.model_name.lower().startswith("omlx/"):
            self._stamp_latest_user(items)
            focus_recall(items)
        return items

    @staticmethod
    def _stamp_latest_user(items: Any) -> None:
        for item in reversed(items):
            if item.get("role") == "user":
                for part in item["content"]:
                    if part["type"] == "input_text":
                        # A timestamp on every greeting prompted unsolicited
                        # bedtime advice. Only supply it for time-sensitive turns.
                        if not re.search(
                            r"\b(?:time|clock|hour|minute|early|late|schedule|alarm|remind|today|tonight|now|"
                            r"morning|afternoon|evening|midnight|noon)\b|几点|时间",
                            part["text"],
                            re.I,
                        ):
                            return
                        clock = datetime.now().astimezone().strftime("%I:%M %p %Z")
                        part["text"] = f"[Local time {clock}]\n{part['text']}"
                        return
                return

    def _build_optional_kwargs(self, req_tools: Any, req_tool_choice: Any) -> dict[str, Any]:
        optional_kwargs: dict[str, Any] = {}
        tools = list(req_tools or [])
        if tools:
            optional_kwargs["tools"] = tools
        if req_tool_choice is not None:
            optional_kwargs["tool_choice"] = req_tool_choice
        return optional_kwargs

    def _request(self, api_input: Any, optional_kwargs: dict[str, Any]) -> Any:
        kwargs: dict[str, Any] = dict(optional_kwargs)
        if self._reasoning_effort:
            # Responses API shape (OpenRouter and OpenAI): ``reasoning: {"effort": ...}``.
            # A low effort keeps the model thinking briefly before speaking instead
            # of spending many seconds of silence on deliberation.
            kwargs["reasoning"] = {"effort": self._reasoning_effort}
        return self.client.responses.create(
            model=self.model_name,
            input=api_input,
            stream=self.stream,
            extra_body=self._extra_body,
            timeout=self.request_timeout,
            **kwargs,
        )

    @staticmethod
    def _assistant_content(content: Any) -> list[AssistantContent]:
        return [
            AssistantContent(type="output_text", text=c.text if c.type == "output_text" else c.refusal) for c in content
        ]

    def _iter_stream_events(self, api_response: Stream) -> Iterator[ProviderEvent]:
        for raw_event in api_response:
            if self._abort_stream_if_needed(api_response):
                return
            mapped = self._map_stream_event(raw_event)
            if mapped is None:
                continue
            # Only the consumer knows whether a delta contains speakable text.
            yield mapped

    @staticmethod
    def _map_stream_event(raw_event: Any) -> ProviderEvent | None:
        if isinstance(raw_event, ResponseTextDeltaEvent):
            return TextDelta(text=raw_event.delta)
        if isinstance(raw_event, ResponseOutputItemDoneEvent):
            item = raw_event.item
            if isinstance(item, ResponseFunctionToolCall):
                item.call_id = generate_id("call")
                item.id = generate_id("fc")
                return ToolCall(item=item)
            if isinstance(item, ResponseOutputMessage):
                return AssistantMessage(content=ResponsesApiModelHandler._assistant_content(item.content))
            return None
        if isinstance(raw_event, ResponseCompletedEvent):
            usage = getattr(raw_event.response, "usage", None)
            if usage:
                return Usage(input_tokens=usage.input_tokens or 0, output_tokens=usage.output_tokens or 0)
        return None

    def _iter_response_events(self, api_response: Any) -> Iterator[ProviderEvent]:
        usage = api_response.usage
        if usage:
            yield Usage(input_tokens=usage.input_tokens or 0, output_tokens=usage.output_tokens or 0)
        for message in api_response.output:
            if isinstance(message, ResponseFunctionToolCall):
                message.call_id = generate_id("call")
                message.id = generate_id("fc")
                yield ToolCall(item=message)
            elif isinstance(message, ResponseOutputMessage):
                yield AssistantMessage(content=self._assistant_content(message.content))
                # Text-only keeps every character; the base applies remove_unspeechable
                # for audio. Only output_text parts are spoken (refusals are stored).
                raw = "".join(c.text for c in message.content if c.type == "output_text")
                yield TextDelta(text=raw)
            else:
                logger.warning(f"Not supported message type: {message.type}")

    def on_session_end(self) -> None:
        logger.debug("OpenAI API language model session state reset")
