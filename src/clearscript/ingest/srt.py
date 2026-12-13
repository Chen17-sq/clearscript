"""SubRip (.srt) subtitle adapter.

Subtitles come with start/end timestamps per cue. We preserve those on each
``Segment`` and attempt to extract a speaker label from the cue text using
common conventions (``John: hello``, ``[John] hello``, ``- hello``).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import srt

from clearscript.ingest.base import NormalizedTranscript, Segment, TextAdapter
from clearscript.ingest.subtitles import from_cues, split_speaker


def _cues(content: str) -> Iterator[Segment]:
    try:
        for cue in srt.parse(content):
            speaker, text = split_speaker((cue.content or "").replace("\n", " "))
            yield Segment(text, speaker, cue.start.total_seconds(), cue.end.total_seconds())
    except srt.SRTParseError as exc:
        raise ValueError("Invalid SRT timing or cue sequence.") from exc


class SrtAdapter(TextAdapter):
    name = "srt"
    extensions = (".srt",)

    def matches(self, path: Path, head: str) -> bool:
        return path.suffix.lower() in self.extensions

    def parse_string(self, content: str, source_path: Path | None = None) -> NormalizedTranscript:
        return from_cues(_cues(content), self.name, source_path)
