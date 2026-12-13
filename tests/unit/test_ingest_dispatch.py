"""The same input should survive file upload, paste and reruns."""

from __future__ import annotations

from pathlib import Path

import pytest

from clearscript.ingest import (
    NormalizedTranscript,
    Segment,
    TextAdapter,
    parse,
    parse_text,
    registry,
)


@pytest.mark.parametrize(
    ("extension", "text"),
    [
        ("txt", "Speaker 1: 你好"),
        ("markdown", "## Summary\nremove this\n## Transcript\nSpeaker 1: 你好"),
        ("json", '{"text":"Speaker 1: 你好"}'),
        ("vtt", "WEBVTT\n\n00:00.000 --> 00:01.000\n<v Speaker 1>你好</v>"),
        ("srt", "1\n00:00:00,000 --> 00:00:01,000\nSpeaker 1: 你好\n"),
    ],
)
def test_file_and_text_have_the_same_parser(tmp_path: Path, extension: str, text: str):
    path = tmp_path / f"interview.{extension}"
    path.write_text(text, encoding="utf-8-sig")
    file_result = parse(path)
    paste_result = parse_text("\ufeff" + text, "." + extension.upper())
    assert file_result.segments == paste_result.segments
    assert file_result.source_format == paste_result.source_format
    assert file_result.source_path == path and paste_result.source_path is None
    assert "你好" in paste_result.to_markdown()
    assert "remove this" not in paste_result.to_markdown()


def test_webvtt_splits_voice_tags_inside_one_cue_and_keeps_continuation():
    transcript = parse_text(
        "WEBVTT\n\n00:00.500 --> 00:02.000\n"
        "<v Host>First?</v>\n<v Guest>Yes.</v>\n\n"
        "00:02.000 --> 00:05.000\nAnd another thing.",
        "vtt",
    )
    assert transcript.detected_speakers == ["Host", "Guest"]
    assert transcript.segments == [
        Segment("First?", "Host", 0.5, 2),
        Segment("Yes. And another thing.", "Guest", 0.5, 5),
    ]


def test_new_text_adapter_handles_pasted_text_and_files(monkeypatch, tmp_path):
    class Custom(TextAdapter):
        name = "custom"
        extensions = (".demo",)

        def matches(self, path, head):
            return path.suffix == ".demo"

        def parse_string(self, content, source_path=None):
            return NormalizedTranscript([Segment(content)], self.name, source_path)

    monkeypatch.setattr(registry, "_ADAPTERS", registry._ADAPTERS.copy())
    registry.register_adapter(Custom())
    path = tmp_path / "recording.demo"
    path.write_text("sample")
    assert parse_text("sample", "demo").segments == parse(path).segments
    assert parse_text("sample", "custom").source_format == "custom"
    assert parse_text("sample", "unknown").source_format == "txt"


def test_invalid_srt_is_a_parse_error():
    with pytest.raises(ValueError, match="Invalid SRT"):
        parse_text("bad subtitle", "srt")
