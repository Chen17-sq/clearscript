"""Run endpoints: sync run, SSE streaming run, file upload, export, cost."""

from __future__ import annotations

import contextlib
import tempfile
import time
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse

from clearscript.api.deps import AppState
from clearscript.api.models import (
    EstimateCostRequest,
    ExportRequest,
    RunRequest,
    RunResponse,
)
from clearscript.api.slugs import _slug_hint_from_input
from clearscript.api.streaming import stream_edit
from clearscript.core.cost import estimate_cost
from clearscript.core.pipeline import Pipeline
from clearscript.export import write_docx
from clearscript.ingest import NormalizedTranscript, parse_text, supported_extensions
from clearscript.ingest import parse as parse_path
from clearscript.storage import ProjectStore


def _parse_request(req: RunRequest) -> NormalizedTranscript:
    if not req.transcript.strip():
        raise HTTPException(400, "Transcript is empty.")
    try:
        return parse_text(req.transcript, req.format)
    except ValueError as exc:
        raise HTTPException(400, f"Failed to parse {req.format!r}: {exc}") from exc


def build_router(state: AppState) -> APIRouter:
    router = APIRouter()

    def _run_with_transcript(
        transcript_obj,
        llm,
        chosen_model: str,
        briefing: str,
        *,
        title: str | None = None,
        format_: str = "txt",
        save_input_text: str | None = None,
        save_input_bytes: bytes | None = None,
        save_input_filename: str | None = None,
    ) -> RunResponse:
        library = state.open_library()
        t0 = time.time()
        try:
            pipeline = Pipeline(
                provider=llm,
                model=chosen_model,
                library=library,
                briefing_context=briefing or "",
            )
            try:
                result = pipeline.run_on_transcript(transcript_obj)
            except Exception as exc:
                raise HTTPException(500, f"Pipeline error: {exc}") from exc
        finally:
            library.close()
        duration = time.time() - t0

        # Persist as a project so the user can browse it later.
        project_slug: str | None = None
        try:
            store = ProjectStore(state.cfg().projects_root)
            slug_hint = _slug_hint_from_input(
                save_input_text,
                save_input_filename,
                title=title,
                briefing=briefing,
            )
            project = store.create(slug_hint)
            project.save_run(
                title=title,
                format_=format_,
                **result.as_dict(),
                input_text=save_input_text,
                input_bytes=save_input_bytes,
                input_filename=save_input_filename,
                briefing=briefing or "",
                duration_sec=duration,
            )
            project_slug = project.slug
        except OSError:
            # Persistence failure should not break the user's primary flow.
            project_slug = None

        return RunResponse(
            **result.as_dict(),
            project_slug=project_slug,
        )

    @router.post("/api/run", response_model=RunResponse)
    def run_pipeline(req: RunRequest) -> RunResponse:
        transcript_obj = _parse_request(req)
        llm, chosen_model = state.resolve_pipeline_pieces(req.provider, req.model)

        return _run_with_transcript(
            transcript_obj,
            llm,
            chosen_model,
            req.briefing or "",
            title=req.title,
            format_=transcript_obj.source_format,
            save_input_text=req.transcript,
        )

    @router.post("/api/run-stream")
    def run_pipeline_stream(req: RunRequest) -> StreamingResponse:
        """Server-Sent Events version of /api/run.

        Emits events: ``plan``, ``chunk_start``, ``chunk_delta``,
        ``chunk_done``, ``self_review_start/done/error``, ``complete``,
        ``saved``, ``error``. Keeps the connection open while the pipeline
        runs so the UI can show real progress instead of a blind spinner.

        Same input contract as /api/run; same project persistence; same
        library side-effects. The only difference is the wire format.
        """
        transcript_obj = _parse_request(req)
        llm, chosen_model = state.resolve_pipeline_pieces(req.provider, req.model)

        return stream_edit(
            state, transcript_obj, llm=llm, model=chosen_model, provider=req.provider,
            input_text=req.transcript, title=req.title, briefing=req.briefing or "",
        )

    @router.post("/api/run-file", response_model=RunResponse)
    async def run_pipeline_file(
        file: UploadFile = File(...),
        provider: str | None = Form(None),
        model: str | None = Form(None),
        title: str | None = Form(None),
        briefing: str | None = Form(None),
    ) -> RunResponse:
        """Run on an uploaded file (used for binary formats like .docx)."""
        if not file.filename:
            raise HTTPException(400, "Missing filename")

        suffix = Path(file.filename).suffix or ".bin"
        if suffix.lower() not in supported_extensions():
            raise HTTPException(
                400,
                f"Unsupported file type {suffix}. Supported: {', '.join(supported_extensions())}",
            )

        llm, chosen_model = state.resolve_pipeline_pieces(provider, model)

        file_bytes = await file.read()
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(file_bytes)

        try:
            try:
                transcript_obj = parse_path(tmp_path)
            except ValueError as exc:
                raise HTTPException(400, f"Failed to parse {suffix}: {exc}") from exc

            return _run_with_transcript(
                transcript_obj,
                llm,
                chosen_model,
                briefing or "",
                title=title,
                format_=transcript_obj.source_format,
                save_input_bytes=file_bytes,
                save_input_filename=file.filename,
            )
        finally:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()

    @router.post("/api/export/docx")
    def export_docx(req: ExportRequest) -> Response:
        if not req.markdown.strip():
            raise HTTPException(400, "Nothing to export.")

        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            out_path = Path(tmp.name)
        try:
            write_docx(req.markdown, out_path, title=req.title)
            data = out_path.read_bytes()
        finally:
            with contextlib.suppress(FileNotFoundError):
                out_path.unlink()

        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": 'attachment; filename="clearscript-output.docx"'},
        )

    @router.post("/api/estimate-cost")
    def estimate_cost_endpoint(req: EstimateCostRequest) -> dict:
        c = state.cfg()
        try:
            provider_cfg = c.get_provider(req.provider)
        except KeyError as exc:
            raise HTTPException(400, str(exc)) from exc
        chosen_model = req.model or provider_cfg.default_model or ""
        est = estimate_cost(
            transcript_text=req.transcript,
            provider_type=provider_cfg.type,
            model=chosen_model,
        )
        return {
            "provider": provider_cfg.name,
            "provider_type": provider_cfg.type,
            "model": chosen_model,
            **est.as_dict(),
        }

    return router
