"""Anthropic Claude provider."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NotRequired, TypedDict

from clearscript.providers._options import (
    DEFAULT_MAX_TOKENS,
    system_instruction,
    temperature,
    token_limit,
)
from clearscript.providers.base import ChatMessage, ChatResponse, _BaseProvider, time_ms

if TYPE_CHECKING:
    from anthropic.types import MessageParam


class _Request(TypedDict):
    model: str
    messages: list[MessageParam]
    max_tokens: int
    temperature: float
    system: NotRequired[str]


def _request(messages: list[ChatMessage], model: str, options: Mapping[str, object]) -> _Request:
    request: _Request = {
        "model": model,
        "messages": [
            {"role": m.role, "content": m.content} for m in messages if m.role != "system"
        ],
        "max_tokens": token_limit(options.get("max_tokens", DEFAULT_MAX_TOKENS)),
        "temperature": temperature(options),
    }
    system = system_instruction(messages)
    if system is not None:
        request["system"] = system
    return request


class AnthropicProvider(_BaseProvider):
    name = "anthropic"

    def __init__(self, api_key: str, base_url: str | None = None) -> None:
        from anthropic import Anthropic

        self._client = Anthropic(api_key=api_key, base_url=base_url or None)

    def chat(self, messages: list[ChatMessage], model: str, **kwargs: object) -> ChatResponse:
        request = _request(messages, model, kwargs)
        start = time_ms()
        result = self._client.messages.create(**request)
        latency = time_ms() - start
        text = "".join(block.text for block in result.content if block.type == "text")

        return ChatResponse(
            text=text,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            model=model,
            provider=self.name,
            latency_ms=latency,
            raw=result,
        )

    def stream(self, messages: list[ChatMessage], model: str, **kwargs: object) -> Iterator[str]:
        with self._client.messages.stream(**_request(messages, model, kwargs)) as stream:
            yield from stream.text_stream

    def chat_with_progress(
        self, messages: list[ChatMessage], model: str, **kwargs: object
    ) -> Iterator[tuple[str, object]]:
        """Stream deltas, then emit a final ('done', ChatResponse) with real Anthropic usage info."""
        request = _request(messages, model, kwargs)
        accumulated = ""
        start = time_ms()
        with self._client.messages.stream(**request) as stream:
            for chunk in stream.text_stream:
                accumulated += chunk
                yield ("delta", chunk)
            final_message = stream.get_final_message()

        latency = time_ms() - start
        yield (
            "done",
            ChatResponse(
                text=accumulated,
                input_tokens=final_message.usage.input_tokens,
                output_tokens=final_message.usage.output_tokens,
                model=model,
                provider=self.name,
                latency_ms=latency,
                raw=final_message,
            ),
        )
