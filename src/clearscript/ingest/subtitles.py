"""Shared subtitle speaker detection and turn assembly."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from clearscript.ingest.base import NormalizedTranscript, Segment

_INLINE_SPEAKER_PATTERNS = [
    re.compile(r"^\s*\[([^\]]{1,40})\]\s*[:：]?\s*(.*)$"),
    re.compile(r"^\s*([^\s:：]{1,20}(?:\s[^\s:：]{1,20})?)\s*[:：]\s+(.+)$"),
]
# Strip subtitle styling: <i>, <b>, {\an1}, etc.
_STYLE_TAGS = re.compile(r"</?[a-zA-Z][^>]*>|\{[^}]+\}")


def split_speaker(text: str) -> tuple[str | None, str]:
    text = _STYLE_TAGS.sub("", text).strip()
    for pat in _INLINE_SPEAKER_PATTERNS:
        m = pat.match(text)
        if m:
            speaker = m.group(1).strip()
            content = m.group(2).strip()
            if speaker and len(speaker) <= 25 and content:
                return speaker, content
    return None, text


def from_cues(
    cues: Iterable[Segment], source_format: str, source_path: Path | None
) -> NormalizedTranscript:
    """Unlabelled continuations belong to the most recent speaker."""
    turns: list[Segment] = []
    speakers: list[str] = []
    lines: list[str] = []
    duration = None
    for cue in cues:
        duration = cue.end_sec
        if not cue.text:
            continue
        if not turns or (cue.speaker_raw and cue.speaker_raw != turns[-1].speaker_raw):
            if turns:
                turns[-1].text = " ".join(lines)
            lines = []
            if cue.speaker_raw and cue.speaker_raw not in speakers:
                speakers.append(cue.speaker_raw)
            turns.append(Segment("", speaker_raw=cue.speaker_raw, start_sec=cue.start_sec))
        turns[-1].end_sec = cue.end_sec
        lines.append(cue.text)
    if turns:
        turns[-1].text = " ".join(lines)
    return NormalizedTranscript(
        segments=turns,
        source_format=source_format,
        source_path=source_path,
        detected_speakers=speakers,
        duration_sec=duration,
    )
