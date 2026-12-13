"""ASR transcript ingestion."""

from clearscript.ingest.base import IngestAdapter, NormalizedTranscript, Segment, TextAdapter
from clearscript.ingest.registry import detect_format, parse, parse_text, supported_extensions

__all__ = [
    "IngestAdapter",
    "NormalizedTranscript",
    "Segment",
    "TextAdapter",
    "detect_format",
    "parse",
    "parse_text",
    "supported_extensions",
]
