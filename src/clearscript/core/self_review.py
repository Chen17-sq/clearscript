"""Compose the review request and resolve proposed edits against a fixed first pass."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from clearscript.core.edits import needs_confirmation, strip_json_fence
from clearscript.prompts import compose_self_review_prompt
from clearscript.providers import ChatMessage

if TYPE_CHECKING:
    from clearscript.library import Library

Diagnostics = dict[str, list[dict[str, object]]]
_DIAGNOSTIC_FIELDS = ("rollbacks", "promotions_to_user_review", "data_conflicts", "format_issues")


@dataclass
class ReviewOutcome:
    markdown: str
    changes: list[dict[str, object]]
    diagnostics: Diagnostics


def review_messages(
    markdown: str,
    change_log: list[dict[str, object]],
    briefing: str,
    library: Library | None,
) -> list[ChatMessage]:
    system_prompt = compose_self_review_prompt()
    # Build the library context fresh — the review pass needs the
    # full vocabulary too so it can catch missed proper nouns.
    library_block = ""
    if library is not None:
        try:
            all_terms = library.list_terms(limit=200)
            vocab_lines = []
            for t in all_terms:
                if t.get("status") == "deprecated":
                    continue
                canonical = t.get("canonical")
                if not canonical:
                    continue
                aliases = t.get("aliases") or []
                alias_str = ", ".join(f"`{a}`" for a in aliases) if aliases else "—"
                type_str = f" [{t.get('type')}]" if t.get("type") else ""
                vocab_lines.append(f"- **{canonical}**{type_str} ← {alias_str}")
            if vocab_lines:
                library_block = (
                    "Your full vocabulary (canonical ← aliases). Audit "
                    "the document for any phonetic neighbour of these "
                    "that the first pass left uncorrected:\n" + "\n".join(vocab_lines)
                )
        except Exception:
            library_block = ""

    # Plain sections rather than JSON-wrapping the whole transcript:
    # double-encoding the document inside a JSON string escaped every
    # quote/newline (token-expensive) and tied review quality to the
    # model's willingness to read a giant string literal.
    changelog_json = json.dumps(change_log[:200], ensure_ascii=False)
    briefing_part = f"## Session briefing\n\n{briefing}\n\n" if briefing else ""
    library_part = f"## Library vocabulary\n\n{library_block}\n\n" if library_block else ""
    user_msg = (
        "Run the self-review routine. Output the JSON object specified "
        "in the system prompt — raw JSON preferred; a ```json fence is "
        "tolerated but add no other prose.\n\n"
        f"{briefing_part}"
        f"{library_part}"
        "## First-pass change log (JSON)\n\n"
        f"{changelog_json}\n\n"
        "## Cleaned transcript (between the markers; do NOT echo it back)\n\n"
        "<<<TRANSCRIPT_START>>>\n"
        f"{markdown}\n"
        "<<<TRANSCRIPT_END>>>"
    )

    return [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="user", content=user_msg),
    ]


def _parse_review(text: str) -> Diagnostics:
    """Validate every list before applying any corrections."""
    try:
        parsed = json.loads(strip_json_fence(text))
    except json.JSONDecodeError:
        raise ValueError(f"self-review returned unparseable output ({len(text)} chars)") from None
    if isinstance(parsed, list) and len(parsed) == 1:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("self-review expected a JSON object")

    result = {}
    for key in (*_DIAGNOSTIC_FIELDS, "additional_corrections"):
        rows = parsed.get(key, [])
        if not isinstance(rows, list):
            raise ValueError(f"self-review expected an array for {key}")
        result[key] = [row for row in rows if isinstance(row, dict)]
    return result


def apply_review(markdown: str, response: str) -> ReviewOutcome:
    """Apply non-overlapping replacements once, never re-editing inserted text."""
    diagnostics = _parse_review(response)
    promotions = diagnostics["promotions_to_user_review"]
    # Keyed by the exact span and replacement so duplicate proposals agree.
    candidates: dict[tuple[int, int, str], dict[str, object]] = {}
    # A held phrase can occur anywhere, including inside a different proposed
    # correction. Reserve its original characters before deciding what to apply.
    held = bytearray(len(markdown))
    for change in diagnostics.pop("additional_corrections"):
        old, new = change.get("old"), change.get("new")
        if not isinstance(old, str) or not old.strip() or old == new:
            continue
        start = markdown.find(old)
        if start == -1:
            continue
        if not isinstance(new, str) or not new.strip():
            issue = "self-review proposed removing text or supplied no valid replacement"
        elif markdown.find(old, start + 1) != -1:
            # str.count misses overlapping occurrences such as 哈哈 in 哈哈哈.
            issue = "the original appears multiple times"
        elif needs_confirmation(change):
            issue = "the proposed correction needs confirmation"
        else:
            candidates.setdefault((start, start + len(old), new), change)
            continue
        while start != -1:
            held[start : start + len(old)] = b"\x01" * len(old)
            start = markdown.find(old, start + 1)
        promotions.append(
            {
                "location": f"text {old[:60]!r}",
                "issue": issue,
                "options": [old, new]
                if isinstance(new, str) and new.strip()
                else ["keep original", "delete"],
            }
        )

    # Reject every member of a conflict, independent of proposal order.
    spans = sorted(candidates)
    farthest_end = cursor = 0
    parts: list[str] = []
    changes: list[dict[str, object]] = []
    for i, (start, end, new) in enumerate(spans):
        overlaps = start < farthest_end or (i + 1 < len(spans) and spans[i + 1][0] < end)
        farthest_end = max(farthest_end, end)
        if overlaps or any(held[start:end]):
            old = markdown[start:end]
            promotions.append(
                {
                    "location": f"text {old[:60]!r}",
                    "issue": "overlaps another proposed correction",
                    "options": [old, new],
                }
            )
            continue
        parts.extend((markdown[cursor:start], new))
        cursor = end
        changes.append({**candidates[start, end, new], "stage": "self_review"})
    parts.append(markdown[cursor:])
    return ReviewOutcome("".join(parts), changes, diagnostics)
