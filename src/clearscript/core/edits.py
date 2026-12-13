"""Decode a model's first pass and combine edits across transcript chunks."""

from __future__ import annotations

import json
import re

CHANGELOG_DELIMITER = "---CHANGELOG---"
SUGGESTIONS_DELIMITER = "---SUGGESTIONS---"

# The prompt reserves delimiter lines. Inline mentions can also appear in
# the transcript, quoted speech, or the JSON values themselves.
_CHANGELOG_LINE = re.compile(rf"^[ \t]*{CHANGELOG_DELIMITER}[ \t]*\r?$", re.MULTILINE)
_SUGGESTIONS_LINE = re.compile(rf"^[ \t]*{SUGGESTIONS_DELIMITER}[ \t]*\r?$", re.MULTILINE)


def strip_json_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        text = "\n".join(lines).strip()
    return text


def parse_json_list(text: str) -> list[dict[str, object]]:
    try:
        parsed = json.loads(strip_json_fence(text))
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def split_output(text: str) -> tuple[str, list[dict[str, object]], list[dict[str, object]]]:
    """Read the trailing metadata sections, retaining the original markdown."""
    markers = list(_CHANGELOG_LINE.finditer(text))
    if not markers:
        return text.strip(), [], []
    last = markers[-1]
    edited = text[: last.start()].strip()
    sections = _SUGGESTIONS_LINE.split(text[last.end() :], maxsplit=1)
    changes = parse_json_list(sections[0])
    suggestions = parse_json_list(sections[1]) if len(sections) == 2 else []

    # Older prompt overrides emitted before/after. Preserve both keys for
    # consumers of those overrides while using old/new throughout the pipeline.
    for change in changes:
        if "old" not in change and "new" not in change and "before" in change and "after" in change:
            change.update(old=change["before"], new=change["after"])
    return edited, changes, suggestions


def needs_confirmation(change: dict[str, object]) -> bool:
    """Respect the L3 threshold and treat malformed confidence flags conservatively."""
    # Older prompt overrides omitted confidence and needs_user_review.
    confidence = change.get("confidence", 1.0)
    return (
        change.get("needs_user_review", False) is not False
        or isinstance(confidence, bool)
        or not isinstance(confidence, (float, int))
        or not 0.75 <= confidence <= 1
    )


def remember_substitutions(mappings: dict[str, str], changes: list[dict[str, object]]) -> None:
    """Carry only confident word corrections into later chunks of this run."""
    for change in changes:
        if len(mappings) >= 40:
            break
        if str(change.get("layer")).upper() != "L3" or needs_confirmation(change):
            continue
        old, new = change.get("old"), change.get("new")
        if not isinstance(old, str) or not isinstance(new, str):
            continue
        old, new = old.strip(), new.strip()
        if old != new and 0 < len(old) <= 30 and 0 < len(new) <= 30:
            mappings.setdefault(old, new)


def dedupe_suggestions(items: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep the first suggestion for each kind and canonical name or title."""
    seen_keys: set[tuple[str, str]] = set()
    out: list[dict[str, object]] = []
    for item in items:
        kind = str(item.get("kind", "")).lower()
        identity = item.get("canonical") or item.get("canonical_name") or item.get("title") or ""
        key = (kind, str(identity).lower())
        if not identity or key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(item)
    return out
