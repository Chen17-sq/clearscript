"""Regression coverage for the boundaries between transcript editing stages."""

from __future__ import annotations

import json

import pytest

from clearscript.core.pipeline import Pipeline
from clearscript.ingest.txt import TxtAdapter
from tests.unit.test_pipeline_self_review import TwoPassProvider


@pytest.mark.parametrize("use_library", [True, False])
def test_only_confident_word_edits_carry_over_between_chunks(
    mock_provider, tmp_library, use_library
) -> None:
    changes = [
        {"layer": "L3", "old": "QuorraX", "new": "KorraX", "confidence": 0.8, "chunk": 99},
        {"layer": "L3", "before": "Qorby", "after": "Korby"},
        {"layer": "L3.5", "before": "bad sentence", "after": "fixed sentence"},
        {"layer": "L3", "old": "GuessA", "new": "GuessB", "confidence": 0.7},
        {"layer": "L3", "old": "GuessC", "new": "GuessD", "needs_user_review": True},
        {"layer": "L3", "old": ["weird"], "new": "OtherGuess"},
    ]
    mock_provider.response_text = "KorraX and Korby\n---CHANGELOG---\n" + json.dumps(changes)
    pipeline = Pipeline(
        provider=mock_provider,
        model="test",
        library=tmp_library if use_library else None,
        chunk_target_tokens=20,
        chunk_trigger_tokens=20,
        chunk_hard_max_tokens=100,
        enable_self_review=False,
    )
    transcript = TxtAdapter().parse_string(
        "Speaker 1: " + "word " * 50 + "\nSpeaker 2: " + "more " * 50
    )
    result = pipeline.run_on_transcript(transcript)
    assert result.num_chunks >= 2
    assert "Earlier chunks in this same run" not in mock_provider.calls[0][0].content
    second = mock_provider.calls[1][0].content
    assert "'QuorraX' → `KorraX`" in second and "'Qorby' → `Korby`" in second
    assert "Your terminology library — APPLY AGGRESSIVELY" not in second
    for excluded in ("bad sentence", "GuessB", "GuessD", "OtherGuess"):
        assert excluded not in second
    assert result.change_log[0]["chunk"] == 1
    assert result.change_log[1]["new"] == result.change_log[1]["after"] == "Korby"

    # A pipeline may be reused for a different recording.
    pipeline.run_on_transcript(TxtAdapter().parse_string("Speaker 1: hello"))
    assert "KorraX" not in mock_provider.calls[-1][0].content


def test_marker_in_transcript_or_change_value_is_literal() -> None:
    original = "Speaker 1: I said ---CHANGELOG--- today.\nKeep this too."
    changes = [{"layer": "L3", "old": "---SUGGESTIONS---", "new": "marker"}]
    response = f"{original}\r\n---CHANGELOG---\r\n{json.dumps(changes)}\r\n---SUGGESTIONS---\r\n[]"
    assert Pipeline._split_output(response) == (original, changes, [])


def review_events(markdown: str, review: str):
    provider = TwoPassProvider(markdown + "\n---CHANGELOG---\n[]", review)
    pipeline = Pipeline(provider=provider, model="test")
    return list(pipeline.iter_events(TxtAdapter().parse_string("Speaker 1: Hello.")))


def test_review_replacements_use_first_pass_coordinates() -> None:
    review = {
        "additional_corrections": [
            {"old": "Alpha", "new": "Beta"},
            {"old": "Beta", "new": "Gamma"},
            {"old": "Gamma", "new": "invented"},
        ]
    }
    events = review_events("Alpha plus Beta", json.dumps(review))
    result = events[-1].data["result"]
    assert result.edited_markdown == "Beta plus Gamma"
    assert [c["old"] for c in result.change_log] == ["Alpha", "Beta"]


def test_ambiguous_edits_stay_visible_without_altering_first_pass() -> None:
    review = {
        "additional_corrections": [
            {"old": "New York", "new": "NYC"},
            {"old": "York", "new": "Jersey"},
            {"old": "哈哈", "new": "呵呵"},
            {"old": "town", "new": "city"},
        ]
    }
    events = review_events("New York town 哈哈哈", json.dumps(review))
    result = events[-1].data["result"]
    assert result.edited_markdown == "New York city 哈哈哈"
    assert [c["old"] for c in result.change_log] == ["town"]
    assert result.self_review == events[-1].data["self_review"]
    assert len(result.self_review["promotions_to_user_review"]) == 3
    assert events[-2].data["promotions"] == 3


@pytest.mark.parametrize(
    "review",
    [
        "not JSON",
        "null",
        '{"additional_corrections":[{"old":"keep","new":"bad"}],"data_conflicts":1}',
    ],
)
def test_broken_review_cannot_partially_change_text_or_hide_usage(review) -> None:
    events = review_events("keep me", review)
    assert [e.name for e in events[-2:]] == ["self_review_error", "complete"]
    result = events[-1].data["result"]
    assert result.edited_markdown == "keep me"
    assert result.change_log == []
    assert events[-1].data["self_review"] is None
    assert (result.input_tokens, result.output_tokens) == (200, 100)


@pytest.mark.parametrize(
    "held",
    [
        {"old": "Elm", "new": "Oak", "needs_user_review": True},
        {"old": "Elm", "new": ["Oak"]},
        {"old": "Elm", "new": ""},
        {"old": "Elm", "new": "Oak", "confidence": "unknown"},
        {"old": "Elm", "new": "Oak", "confidence": 0.4},
    ],
)
@pytest.mark.parametrize("target", ["Elm", "Elm Street"])
def test_confident_edit_cannot_override_held_passage(held, target) -> None:
    review = {
        "additional_corrections": [
            {"old": target, "new": "Maple", "confidence": 0.98},
            held,
            {"old": "house", "new": "home"},
        ]
    }
    events = review_events("Elm Street house", json.dumps(review))
    result = events[-1].data["result"]
    assert result.edited_markdown == "Elm Street home"
    assert [c["old"] for c in result.change_log] == ["house"]
    assert len(result.self_review["promotions_to_user_review"]) == 2


def test_uncertain_proposals_and_repeated_fragments_block_conflicting_edits() -> None:
    review = {
        "additional_corrections": [
            {"old": "Oak", "new": "Elm"},
            {"old": "Oak Street", "new": "Broadway"},
            {"old": "Park", "new": "Plaza", "confidence": 0.3},
            {"old": "Bridge", "new": "Road", "needs_user_review": []},
        ]
    }
    events = review_events("Oak Park, Oak Street, Bridge", json.dumps(review))
    result = events[-1].data["result"]
    assert result.edited_markdown == "Oak Park, Oak Street, Bridge"
    assert len(result.self_review["promotions_to_user_review"]) == 4
