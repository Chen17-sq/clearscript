"""Server-sent events for both new transcript edits and project replays."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import closing

from fastapi.responses import StreamingResponse

from clearscript.api.deps import AppState
from clearscript.api.slugs import _slug_hint_from_input, _sse_format
from clearscript.core.cost import actual_cost
from clearscript.core.pipeline import EditResult, Pipeline
from clearscript.ingest import NormalizedTranscript
from clearscript.providers import LLMProvider
from clearscript.storage import ProjectStore

logger = logging.getLogger(__name__)


def stream_edit(
    state: AppState,
    transcript: NormalizedTranscript,
    *,
    llm: LLMProvider,
    model: str,
    provider: str | None,
    input_text: str,
    title: str | None,
    briefing: str,
    rerun_of: str | None = None,
) -> StreamingResponse:
    def persist(result: EditResult, duration: float) -> dict:
        saved: dict = {"project_slug": None, "actual_cost": None}
        if rerun_of:
            saved["rerun_of"] = rerun_of
        try:
            saved["actual_cost"] = actual_cost(
                provider_type=state.cfg().get_provider(provider).type,
                model=result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            ).as_dict()
        except (KeyError, ValueError, TypeError):
            logger.warning("Could not price this edit")
        try:
            store = ProjectStore(state.cfg().projects_root)
            if rerun_of:
                project = store.create_rerun_of(rerun_of)
            else:
                hint = _slug_hint_from_input(input_text, None, title=title, briefing=briefing)
                project = store.create(hint)
            project.save_run(
                title=title,
                format_=transcript.source_format,
                **result.as_dict(),
                input_text=input_text,
                briefing=briefing,
                duration_sec=duration,
                rerun_of=rerun_of,
                actual_cost=saved["actual_cost"],
            )
            saved["project_slug"] = project.slug
        except Exception as exc:
            # Keep the completed transcript available even when storage fails.
            logger.warning("Could not save this edit (%s)", type(exc).__name__)
        return saved

    def events() -> Iterator[str]:
        started = time.monotonic()
        try:
            with closing(state.open_library()) as library:
                pipeline = Pipeline(
                    provider=llm, model=model, library=library, briefing_context=briefing
                )
                for event in pipeline.iter_events(transcript):
                    payload = {k: v for k, v in event.data.items() if k != "result"}
                    if event.name == "complete":
                        result = event.data.get("result")
                        if not isinstance(result, EditResult):
                            raise RuntimeError("Missing final edit result")
                        # A disconnect immediately after 'complete' must not lose the project.
                        saved = persist(result, time.monotonic() - started)
                        yield _sse_format("complete", payload)
                        yield _sse_format("saved", saved)
                        return
                    yield _sse_format(event.name, payload)
                    if event.name == "error":
                        return
        except Exception as exc:
            yield _sse_format("error", {"detail": f"pipeline error: {exc}"})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
