"""Run a transcript edit and expose identical results to sync and streaming clients.

Each chunk uses the user's vocabulary and tentative substitutions from earlier
chunks in this recording. A single optional review operates on the assembled
markdown. Only the caller can promote suggestions into the persistent library.
"""

from __future__ import annotations

import re
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from clearscript.core.chunking import (
    DEFAULT_HARD_MAX_TOKENS,
    DEFAULT_TARGET_TOKENS,
    DEFAULT_TRIGGER_TOKENS,
    plan_chunks,
)
from clearscript.core.edits import (
    CHANGELOG_DELIMITER,
    SUGGESTIONS_DELIMITER,
    remember_substitutions,
    split_output,
)
from clearscript.core.edits import (
    dedupe_suggestions as _dedupe_suggestions,
)
from clearscript.core.self_review import Diagnostics, apply_review, review_messages
from clearscript.ingest import NormalizedTranscript, parse
from clearscript.prompts import compose_edit_prompt
from clearscript.providers import ChatMessage, ChatResponse, LLMProvider

if TYPE_CHECKING:
    from clearscript.library import Library


@dataclass
class StreamEvent:
    """One event emitted by the streaming pipeline.

    The frontend renders ``plan`` to size the progress bar, ``chunk_start``
    / ``chunk_done`` to advance it (with running diff and token counters),
    ``complete`` to render the final EditResult, and ``error`` for failures.
    """

    name: str
    data: dict[str, object]


class EditPayload(TypedDict):
    """Fields shared by the API and project store. Raw model replies stay private."""

    edited_markdown: str
    change_log: list[dict[str, object]]
    suggestions: list[dict[str, object]]
    input_tokens: int
    output_tokens: int
    model: str
    provider: str
    num_chunks: int
    self_review: Diagnostics | None


@dataclass
class EditResult:
    edited_markdown: str
    change_log: list[dict[str, object]] = field(default_factory=list)
    suggestions: list[dict[str, object]] = field(default_factory=list)
    raw_response: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    provider: str = ""
    num_chunks: int = 1
    self_review: Diagnostics | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def as_dict(self) -> EditPayload:
        return {
            "edited_markdown": self.edited_markdown,
            "change_log": self.change_log,
            "suggestions": self.suggestions,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "model": self.model,
            "provider": self.provider,
            "num_chunks": self.num_chunks,
            "self_review": self.self_review,
        }


# Heuristic: extract candidate entities from briefing text.
_ENTITY_PATTERN = re.compile(
    r"[A-Z][a-zA-Z0-9]{2,}(?:[A-Z][a-zA-Z0-9]+)*"
    r"|[A-Z]{2,}(?:-?\d+)?"
    r"|[一-鿿]{2,4}"
)


@dataclass
class Pipeline:
    provider: LLMProvider
    model: str
    library: Library | None = None
    briefing_context: str = ""
    temperature: float = 0.0
    max_tokens: int = 16384
    chunk_target_tokens: int = DEFAULT_TARGET_TOKENS
    chunk_trigger_tokens: int = DEFAULT_TRIGGER_TOKENS
    chunk_hard_max_tokens: int = DEFAULT_HARD_MAX_TOKENS
    enable_self_review: bool = True
    # Bound the single extra call on long recordings.
    self_review_max_chars: int = 100_000

    # Retain the parser entry point used by earlier integrations.
    _split_output = staticmethod(split_output)

    def run(self, input_path: Path) -> EditResult:
        transcript = parse(input_path)
        return self.run_on_transcript(transcript)

    def run_on_transcript(self, transcript: NormalizedTranscript) -> EditResult:
        """Synchronous entry point. Returns the final EditResult.

        Internally drives the same generator as ``iter_events`` but discards
        intermediate events. Useful for CLI / scripting / tests.
        """
        for event in self.iter_events(transcript):
            if event.name == "complete":
                result = event.data["result"]
                if isinstance(result, EditResult):
                    return result
            elif event.name == "error":
                raise RuntimeError(str(event.data.get("detail", "pipeline error")))
        raise RuntimeError("pipeline ended without a complete event")

    def iter_events(self, transcript: NormalizedTranscript) -> Iterator[StreamEvent]:
        """Plan → stream chunks → optionally review → emit one final result."""
        try:
            plan = plan_chunks(
                transcript,
                target_tokens=self.chunk_target_tokens,
                trigger_tokens=self.chunk_trigger_tokens,
                hard_max_tokens=self.chunk_hard_max_tokens,
            )
        except Exception as exc:
            yield StreamEvent("error", {"detail": f"chunk planning failed: {exc}"})
            return

        yield StreamEvent(
            "plan",
            {
                "num_chunks": plan.num_chunks,
                "total_input_tokens_estimate": plan.total_tokens,
            },
        )

        result = EditResult(edited_markdown="", num_chunks=plan.num_chunks)
        edited_parts: list[str] = []
        runtime_mappings: dict[str, str] = {}
        for idx, chunk in enumerate(plan.chunks, start=1):
            yield StreamEvent("chunk_start", {"chunk": idx, "total": plan.num_chunks})
            try:
                messages = self._build_messages(
                    chunk,
                    runtime_mappings=runtime_mappings,
                    chunk_index=idx,
                    chunk_total=plan.num_chunks,
                )
                response = yield from self._stream_chunk(messages, idx, plan.num_chunks)
                edited, changes, suggestions = self._split_output(response.text)
            except Exception as exc:
                yield StreamEvent(
                    "error",
                    {
                        "detail": f"chunk {idx} failed: {exc}",
                        "chunk": idx,
                        "total": plan.num_chunks,
                    },
                )
                return

            if edited:
                edited_parts.append(edited)
            for change in changes:
                change["chunk"] = idx
            remember_substitutions(runtime_mappings, changes)
            result.change_log.extend(changes)
            result.suggestions.extend(suggestions)
            result.input_tokens += response.input_tokens
            result.output_tokens += response.output_tokens
            result.model, result.provider = response.model, response.provider

            yield StreamEvent(
                "chunk_done",
                {
                    "chunk": idx,
                    "total": plan.num_chunks,
                    "edited_partial": edited,
                    "changes_in_chunk": len(changes),
                    "changes_so_far": len(result.change_log),
                    "suggestions_so_far": len(result.suggestions),
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "input_tokens_so_far": result.input_tokens,
                    "output_tokens_so_far": result.output_tokens,
                },
            )

        result.edited_markdown = "\n\n".join(edited_parts)
        result.suggestions = _dedupe_suggestions(result.suggestions)
        if (
            self.enable_self_review
            and 0 < len(result.edited_markdown) <= self.self_review_max_chars
        ):
            yield from self._review(result)

        yield StreamEvent("complete", {"result": result, **result.as_dict()})

    def _stream_chunk(
        self, messages: list[ChatMessage], index: int, total: int
    ) -> Generator[StreamEvent, None, ChatResponse]:
        """Forward progress without buffering a second copy of the response."""
        chars = 0
        for kind, payload in self.provider.chat_with_progress(
            messages, self.model, temperature=self.temperature, max_tokens=self.max_tokens
        ):
            if kind == "done" and isinstance(payload, ChatResponse):
                return payload
            if kind == "delta" and isinstance(payload, str) and payload:
                chars += len(payload)
                yield StreamEvent(
                    "chunk_delta",
                    {"chunk": index, "total": total, "delta": payload, "chars_so_far": chars},
                )
        raise RuntimeError("stream ended without 'done' event")

    def _review(self, result: EditResult) -> Iterator[StreamEvent]:
        yield StreamEvent(
            "self_review_start",
            {"chars": len(result.edited_markdown), "model": self.model},
        )
        try:
            response = self.provider.chat(
                review_messages(
                    result.edited_markdown, result.change_log, self.briefing_context, self.library
                ),
                model=self.model,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
            # Even malformed review JSON incurs the usage reported by the provider.
            result.input_tokens += response.input_tokens
            result.output_tokens += response.output_tokens
            review = apply_review(result.edited_markdown, response.text)
        except Exception as exc:
            yield StreamEvent("self_review_error", {"detail": f"self-review skipped: {exc}"})
            return

        result.edited_markdown = review.markdown
        result.change_log.extend(review.changes)
        result.self_review = review.diagnostics
        yield StreamEvent(
            "self_review_done",
            {
                "additional_changes": len(review.changes),
                "rollbacks_flagged": len(review.diagnostics["rollbacks"]),
                "promotions": len(review.diagnostics["promotions_to_user_review"]),
                "data_conflicts": len(review.diagnostics["data_conflicts"]),
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
            },
        )

    def _build_messages(
        self,
        chunk: NormalizedTranscript,
        *,
        runtime_mappings: dict[str, str] | None = None,
        chunk_index: int = 1,
        chunk_total: int = 1,
    ) -> list[ChatMessage]:
        """Build the system + user message pair for one chunk's LLM call.

        ``runtime_mappings`` carries Mode-C decisions from earlier chunks
        (alias → canonical pairs the model already committed to). Pass it
        through so the system prompt can mention them and the model stays
        consistent across the whole transcript.

        ``chunk_index``/``chunk_total`` tell L2 whether this chunk contains
        the real head/tail of the transcript. Without them, L2 trimmed
        "opening pleasantries" off the start of EVERY chunk — deleting
        mid-transcript content on long recordings.
        """
        system_prompt = compose_edit_prompt(
            briefing_context=self.briefing_context,
            library_context=self._collect_library_context(chunk),
        )
        if runtime_mappings:
            # The library block says its terms are mandatory and user-confirmed.
            # An earlier model inference has neither property.
            hints = "\n".join(f"- {old!r} → `{new}`" for old, new in runtime_mappings.items())
            system_prompt += (
                "\n\n## Earlier chunks in this same run\n"
                "Use these tentative substitutions only if the context agrees. "
                "The user's terminology library takes precedence.\n" + hints
            )
        return [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(
                role="user",
                content=self._build_user_prompt(
                    chunk, chunk_index=chunk_index, chunk_total=chunk_total
                ),
            ),
        ]

    def _build_user_prompt(
        self,
        transcript: NormalizedTranscript,
        *,
        chunk_index: int = 1,
        chunk_total: int = 1,
    ) -> str:
        # L2 head/tail trimming must only fire on the actual head/tail of
        # the recording. On middle chunks the "start" is mid-conversation —
        # trimming it would delete real content.
        if chunk_total <= 1:
            position_note = ""
        else:
            is_first = chunk_index == 1
            is_last = chunk_index == chunk_total
            if is_first:
                scope = (
                    "This is the FIRST chunk: L2 may trim opening pleasantries "
                    "at the START, but the end of this chunk is mid-conversation "
                    "— do NOT trim anything from the end."
                )
            elif is_last:
                scope = (
                    "This is the LAST chunk: L2 may trim closing farewells at "
                    "the END, but the start of this chunk is mid-conversation "
                    "— do NOT trim anything from the start."
                )
            else:
                scope = (
                    "This is a MIDDLE chunk: both its start and end are "
                    "mid-conversation. L2 head/tail trimming does NOT apply — "
                    "only strip embedded AI-summary blocks if present."
                )
            position_note = f"\n\nChunk position: {chunk_index} of {chunk_total}. {scope}"
        return (
            "Apply the layered edit pipeline (L1 through L6, including L3.5) to the transcript "
            "below. Output the cleaned markdown transcript first, then the line "
            f"`{CHANGELOG_DELIMITER}` on its own line, then the JSON change log, then the line "
            f"`{SUGGESTIONS_DELIMITER}`, then the JSON list of library suggestions."
            f"{position_note}\n\n"
            "Raw transcript:\n\n"
            "```\n"
            f"{transcript.to_markdown()}\n"
            "```"
        )

    def _collect_library_context(self, transcript: NormalizedTranscript) -> str:
        """Build the library-context block sent in the system prompt.

        Lookups, in order of priority:

        1. **Detected speakers** in this chunk — match against the speakers
           table so the model uses canonical names.
        2. **Entities in the transcript itself** — this is the one that
           actually catches "Tabby" in the raw text. Previously we only
           scanned the briefing, so a user with no briefing got an empty
           library context and the seed pack was effectively dead weight.
        3. **Entities in the briefing** — additional hints from context the
           user provided up front.

        Capped at a sane number of term lines to keep the prompt small;
        otherwise a library with 500 terms could blow the context budget.
        """
        if self.library is None:
            return ""

        sections: list[str] = []
        seen_canonicals: set[str] = set()
        term_lines: list[str] = []
        briefing_speaker_lines: list[str] = []
        max_term_lines = 60

        speaker_lines: list[str] = []
        for spk in transcript.detected_speakers:
            hit = self.library.lookup_speaker(spk)
            if hit:
                speaker_lines.append(
                    f"- ASR speaker {spk!r} → use canonical label `{hit.display_label}` "
                    f"(real name: {hit.canonical_name})"
                )
        if speaker_lines:
            sections.append("Known speakers (from your library):\n" + "\n".join(speaker_lines))

        # Pass 1 — entities actually present in this chunk (or the briefing).
        # These get the high-emphasis, context-specific lines.
        for source_text in (transcript.to_markdown(), self.briefing_context or ""):
            if not source_text:
                continue
            for token in self._extract_entities(source_text):
                if len(term_lines) >= max_term_lines:
                    break
                term_hit = self.library.lookup_alias(token)
                if term_hit and term_hit.canonical not in seen_canonicals:
                    if token == term_hit.canonical:
                        # Token is already the canonical — tell the model the
                        # term exists (so it preserves spelling) but don't
                        # frame it as a substitution.
                        term_lines.append(
                            f"- {term_hit.canonical!r} is a known {term_hit.type or 'term'} "
                            f"in your library (confidence {term_hit.confidence:.2f})"
                        )
                    else:
                        term_lines.append(
                            f"- ASR may write {token!r} → canonical `{term_hit.canonical}` "
                            f"({term_hit.type or 'term'}, confidence {term_hit.confidence:.2f})"
                        )
                    seen_canonicals.add(term_hit.canonical)
                    continue
                spk_hit = self.library.lookup_speaker(token)
                if spk_hit and spk_hit.canonical_name not in seen_canonicals:
                    briefing_speaker_lines.append(
                        f"- {token!r} → speaker label `{spk_hit.display_label}` "
                        f"(real name: {spk_hit.canonical_name})"
                    )
                    seen_canonicals.add(spk_hit.canonical_name)

        if term_lines:
            sections.append("Term mappings from your library:\n" + "\n".join(term_lines))
        if briefing_speaker_lines:
            sections.append(
                "Speakers mentioned in context, found in your library:\n"
                + "\n".join(briefing_speaker_lines)
            )

        # Pass 2 — VOCAB PRIMER: the rest of the vocabulary (canonical +
        # every alias) so the model can phonetic-match NEW misspellings the
        # regex extractor can't catch (transcript says "Tabbey", library
        # only knows "Tabby" → "Tavily"). Filter deprecated BEFORE the cap
        # so dead entries don't consume slots, rank by usage so a large
        # library keeps its most load-bearing terms, and exclude canonicals
        # already emphasised in Pass 1 to avoid paying for them twice.
        vocab_lines: list[str] = []
        try:
            all_terms = self.library.list_terms(limit=500)
        except Exception:
            all_terms = []
        active_terms = [
            t
            for t in all_terms
            if t.get("status") != "deprecated"
            and t.get("canonical")
            and t["canonical"] not in seen_canonicals
        ]
        active_terms.sort(key=lambda t: (-(t.get("times_used") or 0), str(t["canonical"]).lower()))
        for t in active_terms[:200]:
            aliases = t.get("aliases") or []
            alias_str = ", ".join(f"`{a}`" for a in aliases) if aliases else "—"
            type_str = f" [{t.get('type')}]" if t.get("type") else ""
            vocab_lines.append(f"- **{t['canonical']}**{type_str} ← {alias_str}")
        if vocab_lines:
            sections.append(
                "Your full vocabulary (canonical ← known ASR variants). "
                "Watch for any of these forms — AND any phonetic neighbours "
                "of these canonicals — in the transcript:\n" + "\n".join(vocab_lines)
            )

        return "\n\n".join(sections)

    @staticmethod
    def _extract_entities(text: str) -> list[str]:
        """Heuristic extraction of candidate entity tokens from briefing text."""
        seen: set[str] = set()
        ordered: list[str] = []
        for match in _ENTITY_PATTERN.finditer(text):
            token = match.group(0).strip()
            if len(token) < 2 or token in seen:
                continue
            if token.lower() in {"the", "and", "for", "with", "from", "into", "this", "that"}:
                continue
            seen.add(token)
            ordered.append(token)
        return ordered
