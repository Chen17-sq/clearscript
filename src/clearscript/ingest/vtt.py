"""WebVTT (.vtt) subtitle adapter.

Custom parser (rather than relying on a third-party lib) so we can preserve
``<v Speaker>...</v>`` voice tags — those are the canonical way VTT carries
speaker metadata, and many libraries strip them on parse.
"""

from __future__ import annotations

import re
from pathlib import Path

from clearscript.ingest.base import NormalizedTranscript, Segment, TextAdapter
from clearscript.ingest.subtitles import from_cues, split_speaker

_TIMING_LINE = re.compile(
    r"^\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d{1,3})?)\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\.\d{1,3})?)"
)
_VOICE_TAG_OPEN = re.compile(r"<v\s+([^>]+?)>", re.IGNORECASE)
_VOICE_TAG_CLOSE = re.compile(r"</v>", re.IGNORECASE)
_OTHER_TAGS = re.compile(r"<(?!/?v\b)[^>]+>")


def _hms_to_seconds(s: str) -> float:
    parts = s.split(":")
    if len(parts) == 3:
        h, m, sec = parts
        return int(h) * 3600 + int(m) * 60 + float(sec)
    if len(parts) == 2:
        m, sec = parts
        return int(m) * 60 + float(sec)
    return float(parts[0])


def _voices(text: str, start: float, end: float) -> list[Segment]:
    """A single timed cue may contain several independently labelled speakers."""
    parts = _VOICE_TAG_OPEN.split(text)
    cues = []
    if parts[0].strip():
        speaker, body = split_speaker(parts[0])
        cues.append(Segment(body, speaker, start, end))
    for index in range(1, len(parts), 2):
        speaker = parts[index].strip()
        body = _OTHER_TAGS.sub("", _VOICE_TAG_CLOSE.sub("", parts[index + 1])).strip()
        cues.append(Segment(body, speaker, start, end))
    return cues


class VttAdapter(TextAdapter):
    name = "vtt"
    extensions = (".vtt",)

    def matches(self, path: Path, head: str) -> bool:
        if path.suffix.lower() in self.extensions:
            return True
        return head.lstrip().startswith("WEBVTT")

    def parse_string(self, content: str, source_path: Path | None = None) -> NormalizedTranscript:
        cues: list[Segment] = []

        # Split into blocks separated by blank lines, ignoring the "WEBVTT" header
        blocks = re.split(r"\r?\n\s*\r?\n", content.strip())
        for block in blocks:
            if not block.strip() or block.startswith("WEBVTT"):
                continue
            lines = [ln for ln in block.splitlines() if ln.strip()]
            timing_idx = next((i for i, ln in enumerate(lines) if _TIMING_LINE.match(ln)), None)
            if timing_idx is None:
                continue
            timing_match = _TIMING_LINE.match(lines[timing_idx])
            if not timing_match:
                continue
            start = _hms_to_seconds(timing_match.group(1))
            end = _hms_to_seconds(timing_match.group(2))
            text = " ".join(lines[timing_idx + 1 :]).strip()
            if text:
                cues.extend(_voices(text, start, end))

        return from_cues(cues, self.name, source_path)
