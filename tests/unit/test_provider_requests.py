"""Verify requests at each SDK boundary without sending transcript data anywhere."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from clearscript.providers.anthropic import AnthropicProvider
from clearscript.providers.base import ChatMessage, ChatResponse
from clearscript.providers.google import GoogleProvider
from clearscript.providers.ollama import OllamaProvider
from clearscript.providers.openai_compat import OpenAICompatProvider

MESSAGES = [
    ChatMessage("system", "first"),
    ChatMessage("system", "second"),
    ChatMessage("user", "question"),
    ChatMessage("assistant", "answer"),
]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, 8192),
        ({"max_tokens": 16384}, 16384),
        ({"max_tokens": "4096"}, 4096),
        ({"max_tokens": 4096, "max_output_tokens": "512"}, 512),
    ],
)
def test_gemini_respects_pipeline_limit_and_native_override(options, expected):
    sdk = MagicMock()
    with patch.dict(
        "sys.modules", {"google": SimpleNamespace(generativeai=sdk), "google.generativeai": sdk}
    ):
        provider = GoogleProvider("fixture")

    generate = sdk.GenerativeModel.return_value.generate_content
    generate.side_effect = [SimpleNamespace(text="ok"), [SimpleNamespace(text="ok")]]
    assert provider.chat(MESSAGES, "demo", temperature="0.2", **options).text == "ok"
    assert list(provider.stream(MESSAGES, "demo", temperature="0.2", **options)) == ["ok"]
    assert (
        sdk.GenerativeModel.call_args_list
        == [call(model_name="demo", system_instruction="first\n\nsecond")] * 2
    )
    history = [{"role": "user", "parts": ["question"]}, {"role": "model", "parts": ["answer"]}]
    config = {"max_output_tokens": expected, "temperature": 0.2}
    assert generate.call_args_list == [
        call(history, generation_config=config, stream=False),
        call(history, generation_config=config, stream=True),
    ]


def test_openai_limit_is_optional_and_only_progress_requests_usage():
    with patch("openai.OpenAI") as sdk:
        provider = OpenAICompatProvider("fixture")
    create = sdk.return_value.chat.completions.create
    create.return_value.choices[0].message.content = "ok"
    assert provider.chat(MESSAGES, "demo", max_tokens=None).text == "ok"
    assert list(provider.stream(MESSAGES, "demo", max_tokens="128")) == []
    events = list(provider.chat_with_progress(MESSAGES, "demo", max_tokens=128))
    assert len(events) == 1 and events[0][0] == "done"
    assert isinstance(events[0][1], ChatResponse)
    request = {
        "model": "demo",
        "messages": [{"role": m.role, "content": m.content} for m in MESSAGES],
        "temperature": 0.0,
    }
    assert create.call_args_list == [
        call(**request),
        call(**request, max_tokens=128, stream=True),
        call(**request, max_tokens=128, stream=True, stream_options={"include_usage": True}),
    ]


def test_anthropic_omits_absent_system_and_shares_stream_parameters():
    with patch("anthropic.Anthropic") as sdk:
        provider = AnthropicProvider("fixture")
    api = sdk.return_value.messages
    provider.chat(MESSAGES[2:], "demo")
    assert "system" not in api.create.call_args.kwargs
    assert api.create.call_args.kwargs["max_tokens"] == 8192
    list(provider.stream(MESSAGES, "demo", max_tokens="256"))
    list(provider.chat_with_progress(MESSAGES, "demo", max_tokens=256))
    assert (
        api.stream.call_args_list
        == [
            call(
                model="demo",
                system="first\n\nsecond",
                messages=[
                    {"role": "user", "content": "question"},
                    {"role": "assistant", "content": "answer"},
                ],
                max_tokens=256,
                temperature=0.0,
            )
        ]
        * 2
    )


def test_ollama_uses_native_option_names_and_preserves_negative_sentinel():
    with patch("httpx.Client") as client:
        provider = OllamaProvider()
    http = client.return_value
    http.post.return_value.json.return_value = {"message": {"content": "ok"}}
    assert provider.chat(MESSAGES, "demo", max_tokens=-1).text == "ok"
    assert list(provider.stream(MESSAGES, "demo", max_tokens=-1)) == []
    payload = http.post.call_args.kwargs["json"]
    assert payload["stream"] is False
    assert payload["options"] == {"temperature": 0.0, "num_predict": -1}
    assert http.stream.call_args.kwargs["json"] == {**payload, "stream": True}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_tokens", True),
        ("max_tokens", 10.25),
        ("max_tokens", "invalid"),
        ("max_tokens", {}),
        ("temperature", False),
        ("temperature", "NaN"),
        ("temperature", float("inf")),
        ("temperature", []),
    ],
)
def test_invalid_options_fail_before_request(key, value):
    with patch("openai.OpenAI") as sdk:
        provider = OpenAICompatProvider("fixture")
    with pytest.raises((TypeError, ValueError), match=key):
        list(provider.chat_with_progress(MESSAGES, "demo", **{key: value}))
    sdk.return_value.chat.completions.create.assert_not_called()
