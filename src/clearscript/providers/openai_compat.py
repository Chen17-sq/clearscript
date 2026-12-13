"""OpenAI and OpenAI-compatible providers (DeepSeek, Moonshot, Together, Groq, etc.)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, NotRequired, TypedDict

from clearscript.providers._options import temperature, token_limit
from clearscript.providers.base import ChatMessage, ChatResponse, _BaseProvider, time_ms

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam


class _Request(TypedDict):
    model: str
    messages: list[ChatCompletionMessageParam]
    temperature: float
    max_tokens: NotRequired[int]


def _message(message: ChatMessage) -> ChatCompletionMessageParam:
    # Each SDK role is a distinct TypedDict with its own allowed content.
    if message.role == "system":
        return {"role": "system", "content": message.content}
    if message.role == "user":
        return {"role": "user", "content": message.content}
    if message.role == "assistant":
        return {"role": "assistant", "content": message.content}
    raise ValueError("Unsupported chat role")


def _request(messages: list[ChatMessage], model: str, options: Mapping[str, object]) -> _Request:
    request: _Request = {
        "model": model,
        "messages": [_message(m) for m in messages],
        "temperature": temperature(options),
    }
    limit = options.get("max_tokens")
    if limit is not None:
        request["max_tokens"] = token_limit(limit)
    return request


class OpenAICompatProvider(_BaseProvider):
    """Single adapter for native OpenAI and OpenAI-compatible endpoints.

    Configure via ``base_url`` to point at any compatible service: DeepSeek,
    Moonshot/Kimi, Qwen API, Together, Groq, Fireworks, Mistral, OpenRouter,
    Perplexity, Zhipu, MiniMax, StepFun, 01.AI, Cohere, SambaNova, etc.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        provider_name: str = "openai-compat",
    ) -> None:
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key, base_url=base_url or None)
        self.name = provider_name

    def chat(self, messages: list[ChatMessage], model: str, **kwargs: object) -> ChatResponse:
        request = _request(messages, model, kwargs)
        start = time_ms()
        result = self._client.chat.completions.create(**request)
        latency = time_ms() - start

        text = result.choices[0].message.content or ""
        usage = result.usage
        return ChatResponse(
            text=text,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
            model=model,
            provider=self.name,
            latency_ms=latency,
            raw=result,
        )

    def stream(self, messages: list[ChatMessage], model: str, **kwargs: object) -> Iterator[str]:
        request = _request(messages, model, kwargs)
        for chunk in self._client.chat.completions.create(**request, stream=True):
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta

    def chat_with_progress(
        self, messages: list[ChatMessage], model: str, **kwargs: object
    ) -> Iterator[tuple[str, object]]:
        """Stream deltas, then emit ('done', ChatResponse) with real usage info.

        Uses ``stream_options={"include_usage": True}`` so the final stream
        chunk carries OpenAI-compatible usage tokens. Falls back to estimates
        if the provider doesn't honor that option.
        """
        request = _request(messages, model, kwargs)
        accumulated = ""
        usage = None
        start = time_ms()
        for chunk in self._client.chat.completions.create(
            **request, stream=True, stream_options={"include_usage": True}
        ):
            # Final usage chunk (DeepSeek/OpenAI/etc.) has empty choices but
            # carries .usage; intermediate text chunks have choices but no usage.
            if chunk.choices:
                delta = chunk.choices[0].delta.content
                if delta:
                    accumulated += delta
                    yield ("delta", delta)
            if getattr(chunk, "usage", None):
                usage = chunk.usage
        latency = time_ms() - start

        if usage is not None:
            input_tokens = usage.prompt_tokens
            output_tokens = usage.completion_tokens
        else:
            from clearscript.core.chunking import estimate_tokens

            input_tokens = estimate_tokens("\n".join(m.content for m in messages))
            output_tokens = estimate_tokens(accumulated)

        yield (
            "done",
            ChatResponse(
                text=accumulated,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=model,
                provider=self.name,
                latency_ms=latency,
            ),
        )
