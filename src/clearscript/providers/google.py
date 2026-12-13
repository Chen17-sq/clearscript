"""Google Gemini provider."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

from clearscript.providers._options import (
    DEFAULT_MAX_TOKENS,
    system_instruction,
    temperature,
    token_limit,
)
from clearscript.providers.base import ChatMessage, ChatResponse, _BaseProvider, time_ms

if TYPE_CHECKING:
    from google.generativeai.types.content_types import ContentDict
    from google.generativeai.types.generation_types import GenerateContentResponse


class GoogleProvider(_BaseProvider):
    name = "google"

    def __init__(self, api_key: str) -> None:
        import google.generativeai as genai

        genai.configure(api_key=api_key)
        self._genai = genai

    def _generate(
        self,
        messages: list[ChatMessage],
        model: str,
        options: Mapping[str, object],
        *,
        stream: bool,
    ) -> GenerateContentResponse:
        history: list[ContentDict] = [
            {"role": "user" if m.role == "user" else "model", "parts": [m.content]}
            for m in messages
            if m.role != "system"
        ]
        # Keep the Gemini-specific override while accepting the common pipeline option.
        limit = options.get("max_output_tokens", options.get("max_tokens", DEFAULT_MAX_TOKENS))
        gen_model = self._genai.GenerativeModel(
            model_name=model, system_instruction=system_instruction(messages)
        )
        return gen_model.generate_content(
            history,
            generation_config={
                "temperature": temperature(options),
                "max_output_tokens": token_limit(limit),
            },
            stream=stream,
        )

    def chat(self, messages: list[ChatMessage], model: str, **kwargs: object) -> ChatResponse:
        start = time_ms()
        result = self._generate(messages, model, kwargs, stream=False)
        latency = time_ms() - start

        text = result.text or ""
        usage = getattr(result, "usage_metadata", None)
        in_tokens = getattr(usage, "prompt_token_count", 0) if usage else 0
        out_tokens = getattr(usage, "candidates_token_count", 0) if usage else 0
        return ChatResponse(
            text=text,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            model=model,
            provider=self.name,
            latency_ms=latency,
            raw=result,
        )

    def stream(self, messages: list[ChatMessage], model: str, **kwargs: object) -> Iterator[str]:
        for chunk in self._generate(messages, model, kwargs, stream=True):
            if chunk.text:
                yield chunk.text
