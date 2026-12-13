"""End-to-end HTTP tests for the FastAPI server.

These tests exercise the full request → response flow with a TestClient,
mocking out only the LLM provider so we don't make real network calls.
Config and storage paths are redirected to a per-test tmp dir so we
don't touch the user's real ~/Documents/clearscript/.

Covers:
- Health, providers, supported-formats, example, cost preview
- /api/run (sync) + /api/run-stream (SSE)
- /api/run-file (multipart upload)
- /api/projects CRUD: list, get, delete, transcript md
- /api/projects/{slug}/rerun (the v0.0.11 feature)
- /api/library CRUD: stats, terms (list/add/update/delete), speakers,
  patterns, negatives, suggestions accept
- /api/export/docx
- /api/estimate-cost
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from clearscript.providers.base import ChatMessage, ChatResponse


class StubProvider:
    """A provider that returns a canned three-section response.

    Captures all calls so tests can assert what was sent.
    """

    name = "stub"

    def __init__(self, response_text: str | None = None) -> None:
        self.response_text = response_text or (
            "Speaker A: Cleaned text here.\n"
            "---CHANGELOG---\n"
            '[{"layer": "L3", "before": "Tabby", "after": "Tavily", "reason": "company"}]\n'
            "---SUGGESTIONS---\n"
            '[{"kind": "term", "canonical": "Tavily", "aliases": ["Tabby"]}]'
        )
        self.calls: list[list[ChatMessage]] = []

    def chat(self, messages, model, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(list(messages))
        return ChatResponse(
            text=self.response_text,
            input_tokens=120,
            output_tokens=80,
            model=model,
            provider=self.name,
            latency_ms=1.0,
        )

    def stream(self, messages, model, **kwargs):  # type: ignore[no-untyped-def]
        yield self.response_text

    def chat_with_progress(self, messages, model, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(list(messages))
        # Two delta events so we can verify the SSE stream emits multiple.
        mid = len(self.response_text) // 2
        yield ("delta", self.response_text[:mid])
        yield ("delta", self.response_text[mid:])
        yield (
            "done",
            ChatResponse(
                text=self.response_text,
                input_tokens=120,
                output_tokens=80,
                model=model,
                provider=self.name,
                latency_ms=1.0,
            ),
        )


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    """Build a TestClient with config/storage redirected to a tmp dir.

    The provider factory is patched so requests don't hit a real LLM.
    Returns ``(client, stub_provider)`` so tests can inspect what got sent.

    IMPORTANT: ``projects_root`` defaults to ``~/Documents/clearscript/projects``
    via the Config dataclass — NOT DATA_DIR. So we must drop a real
    ``config.toml`` into the patched CONFIG_DIR that overrides projects_root,
    otherwise tests will write to the user's real ~/Documents.
    """
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    projects_root = tmp_path / "projects"
    cfg_dir.mkdir()
    data_dir.mkdir()
    projects_root.mkdir()
    monkeypatch.setattr("clearscript.config.CONFIG_DIR", cfg_dir)
    monkeypatch.setattr("clearscript.config.DATA_DIR", data_dir)
    cfg_file = cfg_dir / "config.toml"
    monkeypatch.setattr("clearscript.config.CONFIG_FILE", cfg_file)
    monkeypatch.setattr(
        "clearscript.config.PROVIDERS_FILE", cfg_dir / "providers.toml"
    )

    # Override projects_root via the config TOML — Config's default_factory
    # for projects_root uses Path.home() directly, so we can't redirect it
    # purely with attribute patches.
    # Use TOML literal strings (single-quoted) so Windows backslashes in
    # paths don't get interpreted as escape sequences. \U... in
    # "C:\Users\..." otherwise triggers "Invalid hex value" on the CI
    # Windows runner.
    cfg_file.write_text(
        f"projects_root = '{projects_root}'\n"
        f"library_path = '{data_dir / 'library' / 'library.db'}'\n",
        encoding="utf-8",
    )

    stub = StubProvider()
    monkeypatch.setattr("clearscript.api.deps.build_provider", lambda _cfg: stub)

    # create_app must be imported AFTER monkeypatch is applied so the
    # patched build_provider is captured in the closure.
    from clearscript.server import create_app

    app = create_app()
    client = TestClient(app)
    return client, stub


# ============ Smoke / discovery endpoints ============


def test_health(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert "version" in body


def test_set_provider_api_key_writes_to_keyring(app_client, monkeypatch) -> None:
    """POST /api/providers/{name}/api-key writes to the OS keyring.

    We mock the keyring module so tests don't poke the real system
    keychain — just verify our endpoint calls set_password with the
    right args.
    """
    client, _ = app_client
    saved: dict = {}

    class FakeKeyring:
        @staticmethod
        def set_password(service, account, password):  # type: ignore[no-untyped-def]
            saved[(service, account)] = password

        @staticmethod
        def get_password(service, account):  # type: ignore[no-untyped-def]
            return saved.get((service, account))

        @staticmethod
        def delete_password(service, account):  # type: ignore[no-untyped-def]
            saved.pop((service, account), None)

    import sys

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring)

    res = client.post(
        "/api/providers/claude/api-key",
        json={"api_key": "sk-ant-test-key-123"},
    )
    assert res.status_code == 201
    assert res.json()["source"] == "keyring"
    assert saved[("clearscript", "claude")] == "sk-ant-test-key-123"


def test_set_provider_api_key_rejects_empty(app_client) -> None:
    client, _ = app_client
    res = client.post("/api/providers/claude/api-key", json={"api_key": "   "})
    assert res.status_code == 400


def test_set_provider_api_key_404_for_unknown_provider(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/providers/imaginary-provider/api-key",
        json={"api_key": "sk-..."},
    )
    assert res.status_code == 404


def test_delete_provider_api_key_clears_keyring(app_client, monkeypatch) -> None:
    client, _ = app_client
    store: dict = {("clearscript", "openai"): "sk-old"}

    class FakeKeyring:
        @staticmethod
        def set_password(service, account, password):  # type: ignore[no-untyped-def]
            store[(service, account)] = password

        @staticmethod
        def get_password(service, account):  # type: ignore[no-untyped-def]
            return store.get((service, account))

        @staticmethod
        def delete_password(service, account):  # type: ignore[no-untyped-def]
            if (service, account) not in store:
                # Simulate the real keyring's behavior.
                raise FakeErrors.PasswordDeleteError("not found")
            del store[(service, account)]

    # Real keyring has a nested errors module — simulate just enough to satisfy
    # the server's try/except.
    class FakeErrors:
        class PasswordDeleteError(Exception):
            pass

    FakeKeyring.errors = FakeErrors  # type: ignore[attr-defined]

    import sys

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring)

    res = client.delete("/api/providers/openai/api-key")
    assert res.status_code == 204
    assert ("clearscript", "openai") not in store


def test_provider_listing_exposes_key_source(app_client, monkeypatch) -> None:
    """/api/providers must report 'env' / 'keyring' / 'inline' / None so the
    UI can show where each key came from.
    """
    client, _ = app_client
    # ANTHROPIC_API_KEY in env should surface as key_source='env' for claude.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake-test")
    res = client.get("/api/providers")
    assert res.status_code == 200
    claude = next(p for p in res.json()["providers"] if p["name"] == "claude")
    assert claude["has_key"]
    assert claude["key_source"] in ("env", "keyring", "inline")


def test_providers_lists_builtins(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/providers")
    assert res.status_code == 200
    body = res.json()
    names = [p["name"] for p in body["providers"]]
    # The five built-in adapters should always be listed.
    for expected in ("claude", "openai", "deepseek", "gemini", "ollama"):
        assert expected in names, f"missing builtin provider: {expected}"


def test_supported_formats_lists_all_text_formats(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/supported-formats")
    assert res.status_code == 200
    exts = res.json()["extensions"]
    assert ".txt" in exts
    assert ".srt" in exts
    assert ".vtt" in exts
    assert ".json" in exts
    assert ".md" in exts


def test_example_endpoint_returns_a_transcript(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/example")
    assert res.status_code == 200
    body = res.json()
    assert "transcript" in body
    assert len(body["transcript"]) > 100  # not just placeholder


def test_serve_index_returns_html(app_client) -> None:
    client, _ = app_client
    res = client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    # The Bauhaus title chunk should always be present in the SPA shell.
    assert "clearscript" in res.text.lower()


# ============ /api/run (sync) ============


def test_run_happy_path(app_client) -> None:
    client, stub = app_client
    res = client.post(
        "/api/run",
        json={
            "transcript": "Speaker 1: Hello there.\nSpeaker 2: Hi.",
            "format": "txt",
            "title": "Test run",
            "briefing": "",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["edited_markdown"]
    assert body["model"]
    assert body["provider"] == "stub"
    assert body["project_slug"]  # saved to disk
    # A malformed review still incurs the tokens reported by the provider.
    assert len(stub.calls) == 2
    assert (body["input_tokens"], body["output_tokens"]) == (240, 160)
    assert body["self_review"] is None
    saved = client.get(f"/api/projects/{body['project_slug']}").json()
    assert saved["total_tokens"] == 400


@pytest.mark.parametrize("endpoint", ["run", "run-file", "run-stream", "rerun"])
def test_review_findings_survive_api_and_project_history(app_client, monkeypatch, endpoint):
    client, stub = app_client
    original_chat = stub.chat

    def review(*args, **kwargs):
        response = original_chat(*args, **kwargs)
        response.text = '{"data_conflicts":[{"metric":"Headcount","values":["30","40"]}]}'
        return response

    monkeypatch.setattr(stub, "chat", review)
    payload = {"transcript": "Speaker 1: sample"}
    if endpoint in {"run", "run-file"}:
        if endpoint == "run-file":
            files = {"file": ("sample.txt", b"Speaker 1: sample", "text/plain")}
            response = client.post("/api/run-file", files=files)
        else:
            response = client.post("/api/run", json=payload)
        assert response.status_code == 200
        result = response.json()
        slug = result["project_slug"]
    else:
        if endpoint == "rerun":
            original = client.post("/api/run", json=payload).json()["project_slug"]
            response = client.post(f"/api/projects/{original}/rerun", json={})
        else:
            response = client.post("/api/run-stream", json=payload)
        events = {}
        for block in response.text.strip().split("\n\n"):
            name, data = block.split("\n", 1)
            events[name.removeprefix("event: ")] = json.loads(data.removeprefix("data: "))
        result = events["complete"]
        slug = events["saved"]["project_slug"]
    assert result["self_review"]["data_conflicts"][0]["values"] == ["30", "40"]
    assert "raw_response" not in result
    saved = client.get(f"/api/projects/{slug}").json()
    assert saved["self_review"] == result["self_review"]
    assert saved["total_tokens"] == result["input_tokens"] + result["output_tokens"] == 400
    assert saved["num_chunks"] == result["num_chunks"] == 1


def test_run_rejects_empty_transcript(app_client) -> None:
    client, _ = app_client
    res = client.post("/api/run", json={"transcript": "   \n\n"})
    assert res.status_code == 400
    assert "empty" in res.json()["detail"].lower()


def test_run_rejects_bad_format(app_client) -> None:
    client, _ = app_client
    # JSON adapter on plain text raises ValueError → 400
    res = client.post(
        "/api/run",
        json={"transcript": "not json at all", "format": "json"},
    )
    assert res.status_code == 400


def test_run_unknown_provider_returns_400(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/run",
        json={"transcript": "Speaker 1: hi.", "provider": "doesnotexist"},
    )
    assert res.status_code == 400


# ============ /api/run-stream (SSE) ============


def test_run_stream_emits_expected_events(app_client) -> None:
    """SSE stream must yield plan → chunk_start → chunk_delta+ → chunk_done → complete → saved."""
    client, _ = app_client
    with client.stream(
        "POST",
        "/api/run-stream",
        json={"transcript": "Speaker 1: Hi.\nSpeaker 2: Hello.", "format": "txt"},
    ) as res:
        assert res.status_code == 200
        assert "text/event-stream" in res.headers["content-type"]
        body = "".join(res.iter_text())

    # Parse event names out of the SSE body.
    event_names = [
        line.split("event: ", 1)[1].strip()
        for line in body.splitlines()
        if line.startswith("event: ")
    ]
    assert "plan" in event_names
    assert "chunk_start" in event_names
    assert "chunk_delta" in event_names
    assert "chunk_done" in event_names
    assert "complete" in event_names
    assert "saved" in event_names
    # plan must come first, saved last.
    assert event_names[0] == "plan"
    assert event_names[-1] == "saved"


def test_run_stream_forwards_self_review_events(app_client) -> None:
    """v0.0.20's headline feature must be visible at the HTTP layer —
    the SSE stream carries self_review_start and a terminal
    self_review_done OR self_review_error before complete.
    """
    client, _ = app_client
    with client.stream(
        "POST",
        "/api/run-stream",
        json={"transcript": "Speaker 1: Hi there friend.", "format": "txt"},
    ) as res:
        body = "".join(res.iter_text())
        assert res.status_code == 200

    event_names = [
        line.split("event: ", 1)[1].strip()
        for line in body.splitlines()
        if line.startswith("event: ")
    ]
    assert "self_review_start" in event_names
    assert ("self_review_done" in event_names) or ("self_review_error" in event_names)
    # Review events come after the last chunk_done, before complete.
    assert event_names.index("self_review_start") > event_names.index("chunk_done")
    assert event_names.index("self_review_start") < event_names.index("complete")


def test_accept_suggestions_handles_jargon_kind(app_client) -> None:
    """Bootstrap emits kind='jargon' — accept-suggestions used to silently
    skip those. They land as terms with type defaulting to 'jargon'."""
    client, _ = app_client
    res = client.post(
        "/api/library/accept-suggestions",
        json={
            "suggestions": [
                # NOT in the seed pack — a fresh canonical so the type
                # assertion tests the new insert, not a seed-pack merge.
                {"kind": "jargon", "canonical": "world-model-pretraining", "aliases_seen": ["WMP"]},
            ]
        },
    )
    assert res.status_code == 200
    assert res.json()["accepted"]["terms"] == 1
    assert res.json()["accepted"]["skipped"] == 0
    listing = client.get("/api/library/terms?q=world-model-pretraining").json()["terms"]
    entry = next(t for t in listing if t["canonical"] == "world-model-pretraining")
    assert entry["type"] == "jargon"


def test_run_stream_rejects_empty(app_client) -> None:
    client, _ = app_client
    res = client.post("/api/run-stream", json={"transcript": ""})
    assert res.status_code == 400


# ============ /api/run-file (multipart upload) ============


def test_run_file_with_txt_upload(app_client) -> None:
    client, _ = app_client
    files = {"file": ("test.txt", b"Speaker 1: hello world\n", "text/plain")}
    res = client.post("/api/run-file", files=files, data={"title": "Upload"})
    assert res.status_code == 200
    body = res.json()
    assert body["edited_markdown"]
    assert body["project_slug"]


def test_run_file_rejects_unsupported_extension(app_client) -> None:
    client, _ = app_client
    files = {"file": ("test.xyz", b"random bytes", "application/octet-stream")}
    res = client.post("/api/run-file", files=files)
    assert res.status_code == 400


# ============ /api/projects ============


def test_projects_lifecycle_list_get_delete(app_client) -> None:
    client, _ = app_client
    # Create a project via /api/run.
    res = client.post(
        "/api/run",
        json={"transcript": "Speaker 1: project test.\n", "title": "Lifecycle"},
    )
    slug = res.json()["project_slug"]

    # List should include it.
    res = client.get("/api/projects")
    assert res.status_code == 200
    projects = res.json()["projects"]
    assert any(p["slug"] == slug for p in projects)

    # Detail should round-trip.
    res = client.get(f"/api/projects/{slug}")
    assert res.status_code == 200
    detail = res.json()
    assert detail["slug"] == slug
    assert detail["title"] == "Lifecycle"
    assert "cleaned_markdown" in detail

    # Markdown download.
    res = client.get(f"/api/projects/{slug}/transcript.md")
    assert res.status_code == 200
    assert b"Cleaned text" in res.content

    # Delete.
    res = client.delete(f"/api/projects/{slug}")
    assert res.status_code == 204
    res = client.get(f"/api/projects/{slug}")
    assert res.status_code == 404


def test_project_transcript_patch_updates_cleaned_md(app_client) -> None:
    client, _ = app_client
    slug = client.post(
        "/api/run", json={"transcript": "Speaker 1: edit me.\n"}
    ).json()["project_slug"]

    res = client.patch(
        f"/api/projects/{slug}/transcript",
        json={"cleaned_markdown": "Manually edited content."},
    )
    assert res.status_code == 200

    res = client.get(f"/api/projects/{slug}")
    assert res.json()["cleaned_markdown"].strip() == "Manually edited content."


def test_project_404_for_unknown_slug(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/projects/this-slug-does-not-exist")
    assert res.status_code == 404


# ============ /api/projects/{slug}/rerun (v0.0.11) ============


def test_project_rerun_creates_sibling(app_client) -> None:
    """Re-running a project produces a NEW project with rerun_of set."""
    client, _stub = app_client
    # Original run.
    orig_slug = client.post(
        "/api/run",
        json={
            "transcript": "Speaker 1: Original content with Tabby.\n",
            "title": "Original",
        },
    ).json()["project_slug"]

    # Re-run via SSE.
    with client.stream(
        "POST",
        f"/api/projects/{orig_slug}/rerun",
        json={},
    ) as res:
        body = "".join(res.iter_text())
        assert res.status_code == 200, f"rerun status {res.status_code}: {body}"

    # The saved event payload carries the new slug.
    saved_lines = [
        line for line in body.splitlines() if line.startswith("data: ")
    ]
    assert saved_lines, "no SSE data lines came back"
    # Parse the last data line (paired with saved event).
    # Easier: just verify a new project appeared in the list.
    projects = client.get("/api/projects").json()["projects"]
    slugs = [p["slug"] for p in projects]
    rerun_slugs = [s for s in slugs if s.endswith("-rerun")]
    assert rerun_slugs, "expected a -rerun sibling project"
    assert orig_slug in slugs, "original must be preserved"

    # The new project's meta should carry rerun_of pointer.
    rerun_slug = rerun_slugs[0]
    detail = client.get(f"/api/projects/{rerun_slug}").json()
    assert detail.get("rerun_of") == orig_slug


def test_project_rerun_404_for_missing_slug(app_client) -> None:
    client, _ = app_client
    res = client.post("/api/projects/no-such-slug/rerun", json={})
    assert res.status_code == 404


# ============ /api/library CRUD ============


def test_library_stats(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/library/stats")
    assert res.status_code == 200
    stats = res.json()
    # Seed pack auto-installs on first library open, so terms should be > 0.
    assert stats["terms"] >= 15
    assert stats["negative_rules"] >= 3


def test_library_terms_crud(app_client) -> None:
    client, _ = app_client

    # Add a term.
    res = client.post(
        "/api/library/terms",
        json={
            "canonical": "TestCorp",
            "type": "company",
            "domain": "test",
            "aliases": ["TestCo", "Test Corp"],
        },
    )
    assert res.status_code == 201
    new_term = res.json()
    term_id = new_term["id"]

    # List includes the new term.
    res = client.get("/api/library/terms?q=TestCorp")
    assert res.status_code == 200
    terms = res.json()["terms"]
    assert any(t["id"] == term_id for t in terms)

    # Update.
    res = client.patch(
        f"/api/library/terms/{term_id}",
        json={"canonical": "TestCorp", "domain": "updated", "aliases": ["TestCo"]},
    )
    assert res.status_code == 200

    # Delete.
    res = client.delete(f"/api/library/terms/{term_id}")
    assert res.status_code == 204
    # Confirm gone.
    res = client.get("/api/library/terms?q=TestCorp")
    assert all(t["id"] != term_id for t in res.json()["terms"])


def test_library_term_lookup_finds_seed_pack_aliases(app_client) -> None:
    """Smoke test: seed pack got installed and is reachable via the lookup endpoint."""
    client, _ = app_client
    # Search for an alias of a seeded term.
    res = client.get("/api/library/terms?q=Tabby")
    assert res.status_code == 200
    terms = res.json()["terms"]
    # 'Tabby' is a seeded alias for 'Tavily'.
    canonicals = {t["canonical"] for t in terms}
    assert "Tavily" in canonicals or any(
        "Tabby" in (t.get("aliases") or []) for t in terms
    )


# ============ /api/estimate-cost ============


def test_estimate_cost_returns_breakdown(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/estimate-cost",
        json={"transcript": "Speaker 1: hi.\n" * 200, "provider": "claude"},
    )
    assert res.status_code == 200
    body = res.json()
    # CostEstimate.as_dict() shape — see clearscript.core.cost.CostEstimate.
    for key in (
        "input_tokens",
        "output_tokens_estimate",
        "input_cost_usd",
        "output_cost_usd",
        "total_cost_usd",
        "pricing_known",
    ):
        assert key in body, f"missing key {key} in cost response"
    assert body["input_tokens"] > 0
    assert body["total_cost_usd"] >= 0


# ============ /api/export/docx ============


def test_library_speakers_crud(app_client) -> None:
    client, _ = app_client
    # Add a speaker.
    res = client.post(
        "/api/library/speakers",
        json={
            "canonical_name": "Siqi Chen",
            "display_label": "Siqi：",
            "primary_language": "zh",
            "aliases": ["Speaker 1", "host"],
        },
    )
    assert res.status_code == 201
    sid = res.json()["id"]

    # List.
    res = client.get("/api/library/speakers")
    assert res.status_code == 200
    speakers = res.json()["speakers"]
    assert any(s["id"] == sid for s in speakers)

    # Update.
    res = client.patch(
        f"/api/library/speakers/{sid}",
        json={
            "canonical_name": "Siqi Chen",
            "display_label": "Siqi (host)：",
            "primary_language": "zh",
            "aliases": [],
        },
    )
    assert res.status_code == 200

    # Delete.
    res = client.delete(f"/api/library/speakers/{sid}")
    assert res.status_code == 204


def test_library_patterns_crud(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/library/patterns",
        json={
            "title": "Drop redundant openers",
            "trigger_desc": "Sentences starting with '其实就是'",
            "action": "Strip the opener, keep the substantive content",
            "rationale": "L2 trim — speaker fillers are noise",
            "domain": "vc",
        },
    )
    assert res.status_code == 201
    pid = res.json()["id"]

    res = client.get("/api/library/patterns")
    assert res.status_code == 200
    assert any(p["id"] == pid for p in res.json()["patterns"])

    res = client.delete(f"/api/library/patterns/{pid}")
    assert res.status_code == 204


def test_library_accept_suggestions_landed_in_db(app_client) -> None:
    """Mode B harvest: posting LLM suggestions into the library."""
    client, _ = app_client
    res = client.post(
        "/api/library/accept-suggestions",
        json={
            "suggestions": [
                {
                    "kind": "term",
                    "canonical": "NewCorp",
                    "aliases_seen": ["new-corp", "NewCorpInc"],
                    "type": "company",
                    "domain": "test",
                },
                {
                    "kind": "speaker",
                    "canonical_name": "Jane Doe",
                    "display_label": "Jane：",
                    "aliases_seen": ["Speaker 2"],
                },
                {
                    "kind": "edit_pattern",
                    "title": "Trim filler 你知道",
                    "trigger_desc": "你知道 mid-sentence",
                    "action": "remove",
                    "rationale": "filler",
                },
                # Skipped: missing required fields.
                {"kind": "term"},
            ]
        },
    )
    assert res.status_code == 200
    accepted = res.json()["accepted"]
    assert accepted["terms"] == 1
    assert accepted["speakers"] == 1
    assert accepted["patterns"] == 1
    assert accepted["skipped"] == 1

    # Verify the term ended up searchable.
    res = client.get("/api/library/terms?q=NewCorp")
    assert any(t["canonical"] == "NewCorp" for t in res.json()["terms"])


def test_project_download_input_returns_binary(app_client) -> None:
    """The /input endpoint must return the raw file as-is (binary-safe)."""
    client, _ = app_client
    slug = client.post(
        "/api/run", json={"transcript": "raw bytes here"}
    ).json()["project_slug"]
    res = client.get(f"/api/projects/{slug}/input")
    assert res.status_code == 200
    assert b"raw bytes here" in res.content


def test_rerun_with_explicit_provider_override(app_client) -> None:
    """Caller can override provider/model in the rerun body."""
    client, _ = app_client
    orig_slug = client.post(
        "/api/run", json={"transcript": "Speaker 1: original.\n"}
    ).json()["project_slug"]
    # Explicitly request claude — stub stays bound to build_provider.
    with client.stream(
        "POST",
        f"/api/projects/{orig_slug}/rerun",
        json={"provider": "claude", "model": "claude-opus-4-7"},
    ) as res:
        body = "".join(res.iter_text())
        assert res.status_code == 200, f"got {res.status_code}: {body}"
    # The 'saved' event must reference a real new slug.
    assert "event: saved" in body
    assert "project_slug" in body


def test_library_bootstrap_endpoint_streams_candidates(app_client) -> None:
    """POST /api/library/bootstrap with N transcripts streams SSE events
    ending in a 'complete' carrying the aggregated candidate list.
    """
    client, stub = app_client

    stub.response_text = (
        '[{"kind":"term","canonical":"BootstrapHit",'
        '"aliases_seen":["bh"],"type":"company","confidence":0.85}]'
    )

    with client.stream(
        "POST",
        "/api/library/bootstrap",
        json={
            "transcripts": [
                "Speaker 1: bh is a great tool.",
                "Speaker 2: I used bh too.",
            ],
        },
    ) as res:
        body = "".join(res.iter_text())
        assert res.status_code == 200

    event_names = [
        line.split("event: ", 1)[1].strip()
        for line in body.splitlines()
        if line.startswith("event: ")
    ]
    assert "plan" in event_names
    assert event_names.count("transcript_start") == 2
    assert event_names.count("transcript_done") == 2
    assert event_names[-1] == "complete"
    # The complete event body should contain our test canonical.
    assert "BootstrapHit" in body


def test_library_bootstrap_rejects_empty_list(app_client) -> None:
    client, _ = app_client
    res = client.post("/api/library/bootstrap", json={"transcripts": []})
    assert res.status_code == 400


def test_library_bootstrap_rejects_oversized_batch(app_client) -> None:
    """Hard cap at 50 transcripts per call to avoid runaway model spend."""
    client, _ = app_client
    res = client.post(
        "/api/library/bootstrap",
        json={"transcripts": ["x"] * 51},
    )
    assert res.status_code == 400
    assert "50" in res.json()["detail"]


def test_library_bootstrap_then_accept_compounds_library(app_client) -> None:
    """End-to-end: bootstrap → accept → next /api/run sees the term in
    its system prompt. This is the headline 'cold-start gap closed' test.
    """
    client, stub = app_client

    stub.response_text = (
        '[{"kind":"term","canonical":"CoolNewCo",'
        '"aliases_seen":["CulCo","KulCo"],"type":"company","confidence":0.9}]'
    )

    # Run bootstrap.
    with client.stream(
        "POST",
        "/api/library/bootstrap",
        json={"transcripts": ["Speaker 1: CulCo is awesome."]},
    ) as res:
        body = "".join(res.iter_text())
        assert res.status_code == 200

    # Parse the complete event to extract candidates.
    import json as _json

    candidates: list = []
    for line in body.splitlines():
        if line.startswith("data: "):
            try:
                payload = _json.loads(line[6:])
                if isinstance(payload, dict) and "candidates" in payload:
                    candidates = payload["candidates"]
            except (ValueError, _json.JSONDecodeError):
                pass

    assert candidates, "bootstrap should have emitted at least one candidate"
    suggestions = [c["as_suggestion"] for c in candidates]

    # Accept them — same shape the inbox uses.
    res = client.post(
        "/api/library/accept-suggestions",
        json={"suggestions": suggestions},
    )
    assert res.status_code == 200
    assert res.json()["accepted"]["terms"] >= 1

    # CoolNewCo should now be findable in the library.
    listing = client.get("/api/library/terms?q=CoolNewCo").json()["terms"]
    assert any(t["canonical"] == "CoolNewCo" for t in listing)


def test_library_export_returns_download(app_client) -> None:
    """The /api/library/export endpoint must return a JSON download with
    the right Content-Disposition so browsers prompt 'Save As'.
    """
    client, _ = app_client
    # Add a term first so the export has something to serialize.
    client.post(
        "/api/library/terms",
        json={"canonical": "Tavily", "aliases": ["Tabby"], "type": "company"},
    )
    res = client.get("/api/library/export")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    assert "clearscript-library.json" in res.headers.get(
        "content-disposition", ""
    )
    body = res.json()
    assert body["format"] == "clearscript-library-export"
    canonicals = {t["canonical"] for t in body["terms"]}
    assert "Tavily" in canonicals


def test_library_export_then_import_into_self_is_idempotent(app_client) -> None:
    """Exporting and re-importing the same payload must merge cleanly,
    not duplicate. The library's UNIQUE constraints handle it.
    """
    client, _ = app_client
    client.post(
        "/api/library/terms",
        json={"canonical": "Manus", "aliases": ["Minus"], "type": "company"},
    )
    export = client.get("/api/library/export").json()
    before = client.get("/api/library/stats").json()["terms"]

    res = client.post("/api/library/import", json=export)
    assert res.status_code == 200
    assert "summary" in res.json()

    after = client.get("/api/library/stats").json()["terms"]
    assert after == before  # idempotent — no duplicate rows


def test_library_import_rejects_garbage_payload(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/library/import",
        json={"random": "shape", "without": "format marker"},
    )
    assert res.status_code == 400


def test_library_bulk_delete_endpoint(app_client) -> None:
    client, _ = app_client
    # Create three terms.
    ids = []
    for canonical in ("Alpha", "Beta", "Gamma"):
        res = client.post(
            "/api/library/terms",
            json={"canonical": canonical, "aliases": []},
        )
        ids.append(res.json()["id"])

    res = client.post(
        "/api/library/terms/bulk-delete",
        json={"ids": ids[:2]},  # delete Alpha + Beta
    )
    assert res.status_code == 200
    assert res.json()["deleted"] == 2

    # Gamma still there.
    listing = client.get("/api/library/terms").json()["terms"]
    canonicals = {t["canonical"] for t in listing}
    assert "Gamma" in canonicals
    assert "Alpha" not in canonicals
    assert "Beta" not in canonicals


def test_library_bulk_delete_rejects_non_int_ids(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/library/terms/bulk-delete",
        json={"ids": ["not-an-int", 5]},
    )
    assert res.status_code == 400


def test_suggestions_inbox_aggregates_across_runs(app_client) -> None:
    """Two runs that both emit the same suggestion → inbox merges them
    into one row with times_seen=2 and both source slugs.
    """
    client, stub = app_client

    # Use a canonical that is NOT in the seed pack so the inbox doesn't
    # filter it out as "already in library".
    suggestion_payload = (
        "Cleaned\n---CHANGELOG---\n[]\n"
        '---SUGGESTIONS---\n[{"kind": "term", "canonical": "BrandNewCorp", "aliases_seen": ["BNC"], "type": "company"}]'
    )

    stub.response_text = suggestion_payload
    res1 = client.post("/api/run", json={"transcript": "Speaker 1: BNC thing.\n"})
    assert res1.status_code == 200

    # Second run, same suggestion.
    stub.response_text = suggestion_payload
    res2 = client.post("/api/run", json={"transcript": "Speaker 1: BNC again.\n"})
    assert res2.status_code == 200

    inbox = client.get("/api/library/suggestions/inbox").json()
    rows = inbox["suggestions"]
    # Should be exactly one merged entry for BrandNewCorp.
    hits = [r for r in rows if r.get("canonical") == "BrandNewCorp"]
    assert len(hits) == 1
    assert hits[0]["times_seen"] == 2
    assert len(hits[0]["source_slugs"]) == 2


def test_suggestions_inbox_excludes_already_accepted(app_client) -> None:
    """If the suggested term is already in the library, hide it from the inbox."""
    client, stub = app_client

    # NOT in the seed pack — has to be a fresh canonical to test the
    # excluded-after-accept behavior cleanly.
    stub.response_text = (
        "Cleaned\n---CHANGELOG---\n[]\n"
        '---SUGGESTIONS---\n[{"kind": "term", "canonical": "FreshTerm", "aliases_seen": ["ft"]}]'
    )
    client.post("/api/run", json={"transcript": "Speaker 1: ft stuff.\n"})

    # Inbox shows it.
    inbox = client.get("/api/library/suggestions/inbox").json()
    assert any(r.get("canonical") == "FreshTerm" for r in inbox["suggestions"])

    # Accept.
    client.post(
        "/api/library/accept-suggestions",
        json={"suggestions": [{"kind": "term", "canonical": "FreshTerm", "aliases_seen": ["ft"]}]},
    )

    # Inbox no longer shows it.
    inbox = client.get("/api/library/suggestions/inbox").json()
    assert not any(r.get("canonical") == "FreshTerm" for r in inbox["suggestions"])


def test_suggestions_inbox_dismiss_filters_subsequent_calls(app_client) -> None:
    """Dismissed suggestions stay dismissed across calls."""
    client, stub = app_client

    stub.response_text = (
        "Cleaned\n---CHANGELOG---\n[]\n"
        '---SUGGESTIONS---\n[{"kind": "term", "canonical": "NotUseful"}]'
    )
    client.post("/api/run", json={"transcript": "Speaker 1: not useful.\n"})

    assert any(
        r.get("canonical") == "NotUseful"
        for r in client.get("/api/library/suggestions/inbox").json()["suggestions"]
    )

    # Dismiss.
    res = client.post(
        "/api/library/suggestions/inbox/dismiss",
        json={"kind": "term", "identity": "NotUseful"},
    )
    assert res.status_code == 200

    # Gone.
    assert not any(
        r.get("canonical") == "NotUseful"
        for r in client.get("/api/library/suggestions/inbox").json()["suggestions"]
    )


def test_suggestions_inbox_dismiss_validates_payload(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/library/suggestions/inbox/dismiss",
        json={"kind": "term"},  # missing identity
    )
    assert res.status_code == 400


def test_suggestions_inbox_clear_dismissals_resets(app_client) -> None:
    """DELETE /api/library/suggestions/inbox/dismissed wipes the file."""
    client, stub = app_client

    stub.response_text = (
        "Cleaned\n---CHANGELOG---\n[]\n"
        '---SUGGESTIONS---\n[{"kind": "term", "canonical": "ResetMe"}]'
    )
    client.post("/api/run", json={"transcript": "Speaker 1: x.\n"})
    client.post(
        "/api/library/suggestions/inbox/dismiss",
        json={"kind": "term", "identity": "ResetMe"},
    )
    # Confirm dismissed.
    assert not any(
        r.get("canonical") == "ResetMe"
        for r in client.get("/api/library/suggestions/inbox").json()["suggestions"]
    )

    res = client.delete("/api/library/suggestions/inbox/dismissed")
    assert res.status_code == 204

    # Re-appears.
    assert any(
        r.get("canonical") == "ResetMe"
        for r in client.get("/api/library/suggestions/inbox").json()["suggestions"]
    )


def test_library_negatives_crud(app_client) -> None:
    """List → add → list (sees new) → delete → list (gone)."""
    client, _ = app_client

    # Initial state — seed pack ships 3 negatives.
    initial = client.get("/api/library/negatives").json()["negatives"]
    initial_count = len(initial)

    # Add a new one.
    res = client.post(
        "/api/library/negatives",
        json={
            "text": "其实就是",
            "do_not_change_to": "就是",
            "domain": "vc",
            "reason": "preserve speaker's filler",
        },
    )
    assert res.status_code == 201

    listing = client.get("/api/library/negatives").json()["negatives"]
    assert len(listing) == initial_count + 1
    new_rule = next(n for n in listing if n["text"] == "其实就是")
    assert new_rule["do_not_change_to"] == "就是"
    assert new_rule["domain"] == "vc"

    # Delete it.
    res = client.delete(f"/api/library/negatives/{new_rule['id']}")
    assert res.status_code == 204
    final = client.get("/api/library/negatives").json()["negatives"]
    assert len(final) == initial_count


def test_library_negative_add_rejects_empty_text(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/library/negatives",
        json={"text": "   "},  # whitespace only
    )
    assert res.status_code == 400


def test_library_negative_delete_404_for_missing_id(app_client) -> None:
    client, _ = app_client
    res = client.delete("/api/library/negatives/99999")
    assert res.status_code == 404


def test_project_compare_returns_diff(app_client) -> None:
    """GET /api/projects/{left}/compare?with=<right> returns both sides + diff."""
    client, stub = app_client

    # Make one project.
    slug_a = client.post(
        "/api/run", json={"transcript": "Speaker 1: First content.\n"}
    ).json()["project_slug"]

    # Change the stub's output so the second project's cleaned_md differs.
    stub.response_text = (
        "Speaker B: DIFFERENT cleaned text.\n"
        "---CHANGELOG---\n[]\n"
        "---SUGGESTIONS---\n[]"
    )
    slug_b = client.post(
        "/api/run", json={"transcript": "Speaker 1: Second content.\n"}
    ).json()["project_slug"]

    res = client.get(f"/api/projects/{slug_a}/compare?with={slug_b}")
    assert res.status_code == 200
    body = res.json()
    assert body["left"]["slug"] == slug_a
    assert body["right"]["slug"] == slug_b
    assert body["left"]["cleaned_markdown"]
    assert body["right"]["cleaned_markdown"]
    assert "unified_diff" in body
    assert "+" in body["unified_diff"] or "-" in body["unified_diff"]
    assert body["stats"]["identical"] is False
    assert body["stats"]["added"] + body["stats"]["removed"] > 0


def test_project_compare_identical_when_same_output(app_client) -> None:
    client, _ = app_client
    slug_a = client.post(
        "/api/run", json={"transcript": "Speaker 1: Same.\n"}
    ).json()["project_slug"]
    slug_b = client.post(
        "/api/run", json={"transcript": "Speaker 2: Same.\n"}
    ).json()["project_slug"]
    res = client.get(f"/api/projects/{slug_a}/compare?with={slug_b}")
    assert res.status_code == 200
    # Same stub response means cleaned_markdown is identical.
    assert res.json()["stats"]["identical"] is True


def test_project_compare_404_if_either_missing(app_client) -> None:
    client, _ = app_client
    slug = client.post(
        "/api/run", json={"transcript": "Speaker 1: hi.\n"}
    ).json()["project_slug"]

    res = client.get(f"/api/projects/{slug}/compare?with=no-such-slug")
    assert res.status_code == 404

    res = client.get(f"/api/projects/no-such-slug/compare?with={slug}")
    assert res.status_code == 404


def test_library_health_endpoint_returns_summary(app_client) -> None:
    """GET /api/library/health returns the shape expected by the UI."""
    client, _ = app_client
    # Force a duplicate alias so the report has content to verify.
    client.post(
        "/api/library/terms",
        json={"canonical": "Foo", "aliases": ["x"]},
    )
    client.post(
        "/api/library/terms",
        json={"canonical": "Bar", "aliases": ["x"]},  # same alias 'x'
    )
    res = client.get("/api/library/health")
    assert res.status_code == 200
    body = res.json()
    for key in (
        "duplicate_aliases",
        "low_confidence_terms",
        "stale_terms",
        "summary",
    ):
        assert key in body, f"missing key {key}"
    # The duplicate we created shows up.
    aliases_listed = [d["alias"] for d in body["duplicate_aliases"]]
    assert "x" in aliases_listed


def test_library_health_respects_stale_days_query(app_client) -> None:
    client, _ = app_client
    res = client.get("/api/library/health?stale_days=7")
    assert res.status_code == 200
    assert res.json()["stale_days_threshold"] == 7


def test_library_export_md_endpoint_returns_markdown(app_client) -> None:
    """GET /api/library/export.md serves a markdown download."""
    client, _ = app_client
    client.post(
        "/api/library/terms",
        json={"canonical": "MarkdownMe", "aliases": ["mm"], "type": "company"},
    )
    res = client.get("/api/library/export.md")
    assert res.status_code == 200
    assert "text/markdown" in res.headers["content-type"]
    assert ".md" in res.headers.get("content-disposition", "")
    body = res.text
    assert body.startswith("# clearscript library")
    assert "MarkdownMe" in body


def test_project_summary_carries_rerun_of_pointer(app_client) -> None:
    """A reran project must surface rerun_of in /api/projects so the UI
    can render the provenance badge.
    """
    client, _ = app_client
    orig = client.post(
        "/api/run", json={"transcript": "Speaker 1: original.\n"}
    ).json()["project_slug"]
    with client.stream(
        "POST", f"/api/projects/{orig}/rerun", json={}
    ) as res:
        "".join(res.iter_text())
        assert res.status_code == 200

    projects = client.get("/api/projects").json()["projects"]
    rerun_entries = [p for p in projects if p.get("rerun_of") == orig]
    assert rerun_entries, "rerun_of must be exposed in project list"


def test_export_docx_returns_binary(app_client) -> None:
    client, _ = app_client
    res = client.post(
        "/api/export/docx",
        json={
            "markdown": "# Title\n\nSpeaker A:\n- Hello.\n",
            "title": "Doc Title",
        },
    )
    assert res.status_code == 200
    assert "officedocument" in res.headers["content-type"]
    # .docx files are zip archives — first bytes are PK.
    assert res.content[:2] == b"PK"


@pytest.mark.parametrize("endpoint", ["run", "run-stream"])
def test_invalid_srt_is_rejected_before_model_call(app_client, endpoint):
    client, stub = app_client
    response = client.post(f"/api/{endpoint}", json={"transcript": "bad subtitle", "format": "srt"})
    assert response.status_code == 400
    assert stub.calls == []


def test_markdown_alias_survives_file_upload_and_replay(app_client):
    client, stub = app_client
    original = b"## Summary\nremove from prompt\n## Transcript\nSpeaker 1: Keep this."
    response = client.post("/api/run-file", files={"file": ("meeting.markdown", original, "text/markdown")})
    assert response.status_code == 200
    project = "/api/projects/" + response.json()["project_slug"]
    assert client.get(project).json()["format"] == "md"
    assert client.get(project + "/input").content == original
    assert client.post(project + "/rerun", json={}).status_code == 200
    assert len(stub.calls) == 4
    for messages in stub.calls[::2]:
        assert "Keep this." in messages[-1].content
        assert "remove from prompt" not in messages[-1].content


def test_docx_original_can_be_downloaded_from_history(app_client):
    from io import BytesIO

    from docx import Document

    client, _ = app_client
    stream = BytesIO()
    doc = Document()
    doc.add_paragraph("Speaker 1: Hello.")
    doc.save(stream)
    data = stream.getvalue()
    response = client.post("/api/run-file", files={"file": ("会议记录.docx", data)})
    assert response.status_code == 200
    project = "/api/projects/" + response.json()["project_slug"]
    assert client.get(project).json()["raw_input"] == ""
    result = client.get(project + "/input")
    assert result.status_code == 200
    assert result.content == data


@pytest.mark.parametrize("rerun", [False, True])
def test_failed_stream_never_reports_a_saved_project(app_client, monkeypatch, rerun):
    client, stub = app_client
    payload = {"transcript": "Speaker 1: sample."}
    path = "/api/run-stream"
    if rerun:
        slug = client.post("/api/run", json=payload).json()["project_slug"]
        path = f"/api/projects/{slug}/rerun"
        payload = {}

    def fail(*args, **kwargs):
        raise RuntimeError("simulated provider failure")

    monkeypatch.setattr(stub, "chat_with_progress", fail)
    response = client.post(path, json=payload)
    assert "event: error" in response.text
    assert "event: saved" not in response.text and "event: complete" not in response.text
    assert len(client.get("/api/projects").json()["projects"]) == int(rerun)
