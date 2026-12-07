from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from dataclasses import asdict

import pytest
from jsonschema import Draft202012Validator
from nyanpasu_memory.consolidation import (
    BLOCK_LIMIT,
    EVIDENCE_BUDGET,
    EXTRACTION_WINDOW_BYTES,
    MEMORY_TASK_KINDS,
    extraction_windows,
    input_digest,
)
from nyanpasu_memory.context import MEMORY_CONTEXT_MAX_BYTES, build_memory_context
from nyanpasu_memory.store import (
    SUMMARY_MAX_BYTES,
    MemoryAccess,
    MemoryDenied,
    MemoryNotFound,
    MemoryService,
    summary_block,
)

from nyanpasu.models import TaskRunResult, TaskStatus
from nyanpasu.task_control import call_control
from tests.session_source import MemorySessionSource, tool, turn
from tests.test_agent import FakeCodex
from tests.test_hybrid_memory import ALICE, BOB, PUBLIC, config_for, make_agent, task
from tests.test_memory import legacy_sources

ROOT_EXTRACTION_ID = f"memory:{hashlib.sha256(b'root').hexdigest()}"
SOURCE_EXTRACTION_ID = f"memory:{hashlib.sha256(b'source').hexdigest()}"


def test_multibyte_evidence_keeps_checkpoint_boundaries_when_packing_calls():
    small = {"text": "短"}
    medium = {"text": "证" * 12_000}
    large = {"text": "据" * 24_000}
    chunks = [[small], [medium], [medium], [large], [small]]
    assert list(extraction_windows(chunks, 0)) == [
        (2, [small, medium]),
        (3, [medium]),
        (4, [large]),
        (5, [small]),
    ]


class MemoryModel(FakeCodex):
    """A JSON-producing external model with observable inputs and injected failures."""

    def __init__(self):
        super().__init__(new_session_id="memory-model")
        self.events = []
        self.fail_at: set[int] = set()
        self.responses: dict[int, str] = {}

    async def run_turn(self, *, output_schema=None, **kwargs):
        assert output_schema is not None
        result = await super().run_turn(**kwargs)
        material = json.loads(kwargs["prompt"][kwargs["prompt"].index("{") :])
        extraction = "topics" in output_schema["properties"]
        self.events.append(("extraction" if extraction else "summary", material))
        number = len(self.events)
        if number in self.fail_at:
            raise RuntimeError("injected model failure")
        if number in self.responses:
            return result.model_copy(update={"final_message": self.responses[number]})
        if extraction:
            previous = material["previous_account"] or {}
            snippets = [item["text"][:64] for item in material["evidence"]]
            output = {
                "title": "Source task history",
                "body": previous.get("body", "") + "\n" + "\n".join(snippets),
                "topics": ["testing"],
            }
        else:
            references = sorted(
                set(material["draft"]["source_ids"]) | {item["id"] for item in material["source_accounts"]}
            )
            output = {
                "body": "\n".join(f"- [Prior task](memory:{identity})" for identity in references),
                "source_ids": references,
            }
        return result.model_copy(update={"final_message": json.dumps(output)})


class FreshMemoryModel(MemoryModel):
    async def run_turn(self, **kwargs):
        self.sessions.clear()
        self.new_session_id = f"memory-session-{len(self.events)}"
        return await super().run_turn(**kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize("oversized_summary", [False, True])
async def test_memory_sessions_are_archived_before_the_next_chunk_or_summary_attempt(tmp_path, oversized_summary):
    from nyanpasu.config import CodexBackendConfig

    config = config_for(tmp_path, consolidate=True)
    backend = CodexBackendConfig()
    config = config.model_copy(update={"backends": {**config.backends, "cheap": backend}})

    class ArchiveBeforeNextCall(FreshMemoryModel):
        async def run_turn(self, **kwargs):
            assert set(self.archived) == {f"memory-session-{index}" for index in range(len(self.events))}
            return await super().run_turn(**kwargs)

    model = ArchiveBeforeNextCall()
    if oversized_summary:
        model.responses[2] = json.dumps({"body": "x" * (2 * SUMMARY_MAX_BYTES), "source_ids": []})
    evidence = [] if oversized_summary else [tool("large", "proof" * EVIDENCE_BUDGET)]
    source = MemorySessionSource([turn("turn-1", *evidence)])
    agent = make_agent(config, cheap=model, source=source)
    try:
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        summary = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert summary.status is TaskStatus.COMPLETED
        sessions = {
            row["thread_id"]
            for identity in [SOURCE_EXTRACTION_ID, f"{SOURCE_EXTRACTION_ID}:summary"]
            for row in agent.store.task_turns(identity)
        }
        assert len(sessions) == len(model.events) > 2
        assert set(model.archived) == sessions
        assert len(model.archived) == len(sessions)
        if oversized_summary:
            assert [kind for kind, _ in model.events] == ["extraction", "summary", "summary"]
        assert agent.memory.list_summaries(ALICE)
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_archive_failure_does_not_lose_published_memory_or_summary(tmp_path):
    class UnavailableArchive(FreshMemoryModel):
        async def archive(self, thread_id):
            raise RuntimeError("archive unavailable")

    agent = make_agent(
        config_for(tmp_path, consolidate=True), cheap=UnavailableArchive(), source=MemorySessionSource([turn("turn-1")])
    )
    try:
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        result = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert result.status is TaskStatus.COMPLETED
        assert agent.memory.list_sources(ALICE) and agent.memory.list_summaries(ALICE)
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_interrupted_memory_session_is_kept_for_recovery(tmp_path):
    started = asyncio.Event()

    class InterruptedMemory(FreshMemoryModel):
        async def run_turn(self, **kwargs):
            await super().run_turn(**kwargs)
            started.set()
            await asyncio.Event().wait()

    model = InterruptedMemory()
    agent = make_agent(
        config_for(tmp_path, consolidate=True), cheap=model, source=MemorySessionSource([turn("turn-1")])
    )
    try:
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        async with asyncio.timeout(3):
            await started.wait()
    finally:
        await agent.shutdown()
    assert model.archived == []
    assert agent.store.task_status(SOURCE_EXTRACTION_ID) == TaskStatus.QUEUED


def publish_source(
    service,
    access,
    source_id,
    *,
    body="verified source history",
    title=None,
    context_key=None,
    context_generation=1,
    source_order=0,
    **overrides,
):
    fields = {
        "context_key": context_key or source_id,
        "context_generation": context_generation,
        "source_order": source_order,
        "input_digest": f"digest:{source_id}",
        "cursor": 1,
        "complete": True,
        "title": title or source_id,
        "body": body,
        "topics": ["testing"],
        "sources": [f"tool:{source_id}"],
    }
    return service.checkpoint_source(access, source_id, **(fields | overrides))


def publish_summary(service, access, body, *, context_key="source", context_generation=1):
    snapshot = service.snapshot_context(access, context_key, context_generation)
    return service.publish_summary(
        access,
        context_key,
        context_generation,
        body=body,
        source_ids=[source.id for source in snapshot.sources],
        source_revisions=snapshot.source_revisions,
        input_digest=snapshot.input_digest,
        expected_revision=snapshot.summary.revision if snapshot.summary else None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("access", "enabled", "maintained"),
    [
        (ALICE, True, True),
        (MemoryAccess(("public",)), True, False),
        (MemoryAccess(), True, False),
        (PUBLIC, False, False),
    ],
)
async def test_completed_root_runs_read_only_background_pipeline(tmp_path, monkeypatch, access, enabled, maintained):
    config = config_for(tmp_path, consolidate=True, enabled=enabled)
    model = MemoryModel()
    source = MemorySessionSource([turn("turn-1", tool("verified-build", "Build exited successfully"))])
    worker = FakeCodex(new_session_id="codex-session")
    agent = make_agent(config, codex=worker, cheap=model, source=source)
    controls = []
    injected = []
    original_turn = agent.control.turn

    @contextlib.asynccontextmanager
    async def recorded_control(identity):
        controls.append(identity)
        async with original_turn(identity) as control:
            injected.append(json.loads(json.dumps(asdict(control.memory_context))))
            yield control

    monkeypatch.setattr(agent.control, "turn", recorded_control)
    publish_source(agent.memory, PUBLIC, "shared-unrelated", body="PUBLIC NAV MUST NOT ENTER PRIVATE MAINTENANCE")
    try:
        completed = await agent.run_now(task("root", kind="review", memory=access))
        await agent.sweep_memory()
        assert completed.status is TaskStatus.COMPLETED
        if maintained:
            last = await agent.wait_for_memory(ROOT_EXTRACTION_ID)
            assert last.status is TaskStatus.COMPLETED and last.kind == "memory_consolidation"
            assert [kind for kind, _ in model.events] == ["extraction", "summary"]
            extraction = agent.store.task_request(ROOT_EXTRACTION_ID)
            assert extraction.memory == MemoryAccess((access.write_domain,), access.write_domain)
            assert extraction.execution is not None
            assert extraction.execution.backend == "cheap"
            assert all(thread_id is None for _, thread_id in model.calls)
            assert all("Nyanpasu task control" not in text for text in model.instructions)
            assert "PUBLIC NAV MUST NOT ENTER PRIVATE MAINTENANCE" not in json.dumps(model.events)
            checkpoint = agent.memory.source_state(access, "root")
            assert checkpoint is not None and checkpoint.complete
            recalled = agent.memory.read(access, checkpoint.id)
            assert "Build exited successfully" in recalled.body
            assert agent.memory.list_summaries(access)[-1].sources == (recalled.id,)
            assert {entry.task_id for entry in agent.store.recent_tasks()} == {
                "root",
                ROOT_EXTRACTION_ID,
                f"{ROOT_EXTRACTION_ID}:summary",
            }
        else:
            assert agent.store.task_status(ROOT_EXTRACTION_ID) is None
            assert model.events == []
        assert controls == ["root"]
        saved_turns = agent.store.task_turns("root")
        assert len(saved_turns) == 1
        assert json.loads(saved_turns[0]["memory_context_json"]) == injected[0]
        assert injected[0]["prompt"] in worker.instructions[0]
        assert injected[0]["bytes"] == len(injected[0]["prompt"].encode("utf-8")) <= MEMORY_CONTEXT_MAX_BYTES
        for background in agent.store.recent_tasks():
            if background.kind in MEMORY_TASK_KINDS:
                assert all(row["memory_context_json"] is None for row in agent.store.task_turns(background.task_id))
        assert agent.store.unfinished_tasks() == []
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_extraction_retains_ordered_bound_evidence_and_resumes_committed_chunks(tmp_path):
    config = config_for(tmp_path, consolidate=True)
    model = MemoryModel()
    model.fail_at.add(2)
    records = [tool(f"proof-{index}", f"piece-{index}:" + "evidence" * BLOCK_LIMIT) for index in range(6)]
    source = MemorySessionSource(
        [turn("unrelated", tool("foreign", "PRIVATE UNBOUND HISTORY")), turn("turn-1", *records)]
    )
    agent = make_agent(config, cheap=model, source=source)
    try:
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        failed = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert failed.status is TaskStatus.FAILED
        checkpoint = agent.memory.source_state(ALICE, "source")
        assert checkpoint is not None
        assert checkpoint.cursor > 1 and not checkpoint.complete
        assert agent.memory.list_sources(ALICE) == []
        with pytest.raises(MemoryNotFound):
            agent.memory.read(ALICE, checkpoint.id)
        first_chunk = model.events[0][1]["evidence"]
        unfinished_chunk = model.events[1][1]["evidence"]
        retry = await agent.rebuild_memory("source")
        completed = await agent.wait_for_memory(retry.task_id)
        assert completed.status is TaskStatus.COMPLETED
        assert model.events[2][1]["evidence"] == unfinished_chunk
        assert model.events[2][1]["previous_account"]["body"] == checkpoint.body
        chunks = [material["evidence"] for kind, material in model.events if kind == "extraction"]
        assert sum(chunk == first_chunk for chunk in chunks) == 1
        assert all(
            len(json.dumps(chunk, ensure_ascii=False, separators=(",", ":")).encode()) <= EXTRACTION_WINDOW_BYTES
            for chunk in chunks
        )
        assert "PRIVATE UNBOUND HISTORY" not in json.dumps(model.events)
        # The last verified evidence survives even after processing many earlier chunks.
        saved = agent.memory.source_state(ALICE, "source")
        assert saved is not None and saved.complete and saved.cursor > 2
        assert "piece-0" in saved.body and "piece-5" in saved.body
        assert saved.id == checkpoint.id
        assert len(agent.memory.list_sources(ALICE)) == 1
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "response", ["not JSON", json.dumps({"title": "bad", "body": "x", "topics": [], "sources": ["other:secret"]})]
)
async def test_invalid_model_output_never_commits_a_source(tmp_path, response):
    model = MemoryModel()
    model.responses[1] = response
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "verified result"))]),
    )
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        result = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert result.status is TaskStatus.FAILED
        assert agent.store.task_status("source") == "completed"
        assert agent.memory.source_state(PUBLIC, "source") is None
        assert agent.store.task_status(f"{SOURCE_EXTRACTION_ID}:summary") is None
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "configured, expected_limit, expected_target, fresh",
    [
        ({}, 16_000, 12_000, False),
        ({"source_body_max_chars": 1200}, 1200, 900, False),
        ({"source_body_max_chars": 26_000, "source_body_target_chars": 18_000}, 26_000, 18_000, True),
    ],
)
async def test_extraction_accepts_bodies_above_the_prompt_target_within_the_hard_limit(
    tmp_path, configured, expected_limit, expected_target, fresh
):
    config = config_for(tmp_path, consolidate=True)
    if configured:
        settings = config.model_dump()
        settings["memory"].pop("source_body_target_chars", None)
        settings["memory"].update(configured)
        config = type(config).model_validate(settings)
    body = "源" * expected_limit

    class SchemaValidatingModel(MemoryModel):
        async def run_turn(self, *, output_schema=None, **kwargs):
            assert output_schema is not None
            result = await super().run_turn(output_schema=output_schema, **kwargs)
            if "topics" in output_schema["properties"]:
                assert f"aim for a Markdown body of at most {expected_target} characters" in kwargs["prompt"]
                validator = Draft202012Validator(output_schema)
                payload = json.loads(result.final_message)
                validator.validate(payload)
                assert not validator.is_valid({**payload, "body": "源" * (expected_limit + 1)})
            return result

    model = SchemaValidatingModel()
    model.responses[1] = json.dumps({"title": "Long account", "body": body, "topics": []})
    agent = make_agent(config, cheap=model, source=MemorySessionSource([turn("turn-1")]))
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        result = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert result.status is TaskStatus.COMPLETED, result.error
        assert [source.body for source in agent.memory.list_sources(PUBLIC)] == [body]
        if fresh:
            rebuilt_body = "新" * expected_limit
            model.responses[3] = json.dumps({"title": "Rebuilt account", "body": rebuilt_body, "topics": []})
            retry = await agent.rebuild_memory("source", fresh=True)
            result = await agent.wait_for_memory(retry.task_id)
            assert result.status is TaskStatus.COMPLETED, result.error
            assert [source.body for source in agent.memory.list_sources(PUBLIC)] == [rebuilt_body]
        with pytest.raises(ValueError, match=str(expected_limit)):
            publish_source(agent.memory, PUBLIC, "outside-limit", body="源" * (expected_limit + 1))
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_service_preserves_all_input_references_without_model_copying(tmp_path):
    model = MemoryModel()
    long_id = "call_4600894c412c44868c8833f3"
    paths = "/workspace/review-output.md and /workspace/review-workflow.md"
    records = [tool(long_id, f"Read {paths}")]
    records += [tool(f"call-{index}", f"Verified result {index}") for index in range(130)]
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", *records)]),
    )
    # The model can retain paths and even imperfect identifiers in prose; source
    # metadata must come from the input records, not text it happens to produce.
    prose = f"Read {paths}; the assistant mentioned call_4600894c412c44868c8833f."
    model.responses[1] = json.dumps({"title": "Review history", "body": prose, "topics": ["review"]})
    try:
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        assert (await agent.wait_for_memory(SOURCE_EXTRACTION_ID)).status is TaskStatus.COMPLETED
        saved = agent.memory.source_state(ALICE, "source")
        assert saved is not None and saved.complete
        expected = {f"codex:codex-session:turn-1:call-{index}" for index in range(130)}
        expected |= {f"codex:codex-session:turn-1:{long_id}", "task:source"}
        assert set(saved.sources) == expected
        assert paths in saved.body
        assert all(
            "reference" not in item
            for kind, material in model.events
            if kind == "extraction"
            for item in material["evidence"]
        )
        assert all(
            "sources" not in (material["previous_account"] or {})
            for kind, material in model.events
            if kind == "extraction"
        )
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_resume_reconstructs_provenance_missing_from_prior_checkpoint(tmp_path):
    model = MemoryModel()
    records = [tool(f"call-{index}", f"piece-{index}:" + "x" * 40_000) for index in range(8)]
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", *records)]),
    )
    request = agent._admit(task("source", memory=ALICE))
    agent.store.record_task(request)
    agent.store.bind_task_execution(request.task_id, "codex-session", "turn-1", "codex")
    agent.store.mark_task_done(
        TaskRunResult(
            task_id=request.task_id,
            status=TaskStatus.COMPLETED,
            backend="codex",
            thread_id="codex-session",
            turn_id="turn-1",
            final_message="done",
        )
    )
    try:
        chunks = await agent.memory_plugin._source_chunks(request)
        assert len(chunks) > 5
        checkpoint = agent.memory.checkpoint_source(
            ALICE,
            request.task_id,
            input_digest=input_digest(chunks),
            cursor=5,
            complete=False,
            title="Earlier partial account",
            body="Already processed five chunks",
            topics=["review"],
            sources=[],
        )
        assert checkpoint.sources == ("task:source",)
        retry = await agent.rebuild_memory(request.task_id)
        assert (await agent.wait_for_memory(retry.task_id)).status is TaskStatus.COMPLETED
        extraction = [material for kind, material in model.events if kind == "extraction"]
        assert len(extraction) < len(chunks) - 5
        assert [item["text"] for call in extraction for item in call["evidence"]] == [
            item["text"] for chunk in chunks[5:] for item in chunk
        ]
        assert extraction[0]["previous_account"]["body"] == checkpoint.body
        assert extraction[0]["evidence"][0]["text"] == chunks[5][0]["text"]
        saved = agent.memory.source_state(ALICE, request.task_id)
        assert saved is not None and saved.complete and saved.cursor == len(chunks)
        assert set(saved.sources) == {"task:source"} | {
            f"codex:codex-session:turn-1:call-{index}" for index in range(8)
        }
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_summary_failure_retries_only_summary_and_preserves_prior_summary(tmp_path):
    model = MemoryModel()
    model.fail_at.add(2)
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "verified result"))]),
    )
    old = publish_source(agent.memory, PUBLIC, "older", context_key="source")
    prior = publish_summary(agent.memory, PUBLIC, f"[Older task](memory:{old.id})")
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        failed = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert failed.kind == "memory_consolidation" and failed.status is TaskStatus.FAILED
        unchanged = agent.memory.list_summaries(PUBLIC)[0]
        assert unchanged.revision == prior.revision and unchanged.stale
        retry = await agent.rebuild_memory("source")
        assert retry.kind == "memory_consolidation"
        assert (await agent.wait_for_memory(retry.task_id)).status is TaskStatus.COMPLETED
        assert [kind for kind, _ in model.events].count("extraction") == 1
        assert agent.memory.list_summaries(PUBLIC)[0].stale is False
        assert agent.store.task_status(failed.task_id) == "failed"
        # An unchanged rebuild reuses the publication receipt and makes no model call.
        calls = len(model.events)
        again = await agent.rebuild_memory("source")
        assert (await agent.wait_for_memory(again.task_id)).status is TaskStatus.COMPLETED
        assert len(model.events) == calls
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_restart_after_source_commit_recovers_without_regeneration(tmp_path, monkeypatch):
    config = config_for(tmp_path, consolidate=True)
    model = MemoryModel()
    source = MemorySessionSource([turn("turn-1", tool("proof", "verified result"))])
    agent = make_agent(config, cheap=model, source=source)
    original_done = agent.store.mark_task_done
    extraction_id = SOURCE_EXTRACTION_ID

    def stop_after_commit(result, **kwargs):
        if result.task_id == extraction_id:
            raise asyncio.CancelledError
        return original_done(result, **kwargs)

    monkeypatch.setattr(agent.store, "mark_task_done", stop_after_commit)
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        for _ in range(200):
            checkpoint = agent.memory.source_state(PUBLIC, "source")
            if checkpoint is not None and checkpoint.complete and agent.store.task_status(extraction_id) == "queued":
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("source checkpoint was not committed before the interruption")
        assert [kind for kind, _ in model.events] == ["extraction"]
    finally:
        await agent.shutdown()
    recovered = make_agent(config, cheap=model, source=source)
    try:
        await recovered.startup()
        last = await recovered.wait_for_memory(extraction_id)
        assert last.status is TaskStatus.COMPLETED
        assert last.task_id == f"{extraction_id}:summary"
        assert [kind for kind, _ in model.events] == ["extraction", "summary"]
        assert len(recovered.memory.list_sources(PUBLIC)) == 1
    finally:
        await recovered.shutdown()


@pytest.mark.anyio
async def test_model_memory_capabilities_are_read_only_and_domain_scoped(tmp_path):
    agent = make_agent(config_for(tmp_path))
    shared = publish_source(agent.memory, PUBLIC, "shared", body="public history")
    private = publish_source(agent.memory, ALICE, "private", body="alice history " * 100)
    hidden = publish_source(agent.memory, BOB, "hidden", body="bob private history")
    public_summary = publish_summary(agent.memory, PUBLIC, "PUBLIC SUMMARY", context_key="shared")
    private_summary = publish_summary(agent.memory, ALICE, "ALICE SUMMARY", context_key="private")
    publish_summary(agent.memory, BOB, "BOB SUMMARY", context_key="hidden")
    actors = [
        task("off", memory=MemoryAccess()),
        task("reader", memory=MemoryAccess(ALICE.read_domains)),
        task("contributor", memory=ALICE),
    ]
    actors = [
        actor.model_copy(update={"metadata": {"memory_related_contexts": ["shared", "private", "hidden"]}})
        for actor in actors
    ]
    for actor in actors:
        agent.store.record_task(agent._admit(actor))
        agent.store.mark_task_running(actor.task_id, None)
    try:
        for actor in actors:
            async with agent.control.turn(actor.task_id) as control:

                async def call(action, payload):
                    return await asyncio.to_thread(call_control, control.file, {"action": action, "input": payload})

                assert "BOB SUMMARY" not in control.prompt
                if actor.memory.read_domains:
                    found = await call("memory.search", {"query": "", "limit": 1000})
                    assert {item["id"] for item in found} == {shared.id, private.id}
                    assert all(len(item["body"]) <= 800 for item in found)
                    assert "ALICE SUMMARY" in control.prompt and "PUBLIC SUMMARY" in control.prompt
                    assert {entry.id for entry in control.memory_context.selected} == {
                        public_summary.id,
                        private_summary.id,
                    }
                    assert (await call("memory.read", {"source_id": private.id}))["body"] == private.body
                    with pytest.raises(ValueError, match="not found"):
                        await call("memory.read", {"source_id": hidden.id})
                else:
                    for action, payload in (
                        ("memory.search", {"query": ""}),
                        ("memory.read", {"source_id": hidden.id}),
                        ("memory.describe", {}),
                    ):
                        assert action not in control.control_prompt
                        with pytest.raises(ValueError, match="not available"):
                            await call(action, payload)
                for action in ("memory.write", "memory.merge", "memory.delete"):
                    with pytest.raises(ValueError, match="unknown task action"):
                        await call(action, {"source_id": shared.id, "access": ALICE.to_dict()})
                with pytest.raises(ValueError):
                    await call("memory.search", {"query": "", "domain": "private:bob"})
                with pytest.raises(ValueError):
                    await call("memory.read", {"note_id": private.id})
        rendered = build_memory_context(actors[1], agent.memory.list_summaries(ALICE))
        assert len(rendered.prompt.encode("utf-8")) == rendered.bytes <= MEMORY_CONTEXT_MAX_BYTES
        assert {entry.id for entry in rendered.selected} == {public_summary.id, private_summary.id}
        assert len(MemoryService(agent.config.memory_dir).list_sources(ALICE)) == 2
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_memory_read_keeps_full_body_and_original_links_with_opt_in_native_trace(tmp_path):
    agent = make_agent(config_for(tmp_path))
    body = "Earlier background. " * 100 + "Checkpoint receipt digest verification failed. " + "Later background. " * 50
    source = publish_source(
        agent.memory,
        PUBLIC,
        "verified-account",
        body=body,
        sources=[f"tool:session:turn:{index}:" + "x" * 100 for index in range(300)]
        + ["https://github.com/Org/Repo/pull/258#pullrequestreview-1"],
    )
    request = task("reader")
    agent.store.record_task(agent._admit(request))
    agent.store.mark_task_running(request.task_id, None)
    try:
        async with agent.control.turn(request.task_id) as control:
            found = await asyncio.to_thread(
                call_control,
                control.file,
                {"action": "memory.search", "input": {"query": "checkpoint receipt digest"}},
            )
            assert len(found) == 1 and found[0]["id"] == source.id
            assert "Checkpoint receipt digest verification failed." in found[0]["body"]
            assert len(found[0]["body"]) <= 800
            assert len(json.dumps(found).encode()) < 2_000
            detail = await asyncio.to_thread(
                call_control,
                control.file,
                {"action": "memory.read", "input": {"source_id": found[0]["id"]}},
            )
            assert detail["body"] == source.body
            assert detail["sources"] == [
                "https://github.com/Org/Repo/pull/258#pullrequestreview-1",
                "task:verified-account",
            ]
            assert detail["omitted_trace_references"] == 300
            assert len(json.dumps(detail).encode()) < 5_000
            assert detail["revision"] == found[0]["revision"]
            audit = await asyncio.to_thread(
                call_control,
                control.file,
                {"action": "memory.read", "input": {"source_id": source.id, "include_trace": True}},
            )
            assert audit["body"] == source.body
            assert audit["sources"] == list(source.sources)
            assert audit["omitted_trace_references"] == 0
            # Presentation does not discard the authoritative audit trail.
            assert agent.memory.read(PUBLIC, source.id).sources == source.sources
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["submit", "run_now"])
async def test_ordinary_admission_cannot_claim_generated_memory_task_ids(tmp_path, operation):
    model = FakeCodex()
    agent = make_agent(config_for(tmp_path), codex=model)
    claimed_id = "memory:source:summary"
    try:
        with pytest.raises(MemoryDenied, match="reserved"):
            await getattr(agent, operation)(task(claimed_id, memory=MemoryAccess()))
        assert agent.store.task_status(claimed_id) is None
        assert model.calls == []
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_source_names_cannot_collide_with_another_sources_summary(tmp_path):
    model = MemoryModel()
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "verified result"))]),
    )
    jobs = set()
    try:
        for source_id in ("source", "source:summary"):
            await agent.run_now(task(source_id))
            await agent.sweep_memory()
            extractions = [
                item
                for item in agent.store.recent_tasks()
                if item.kind == "memory_extraction"
                and agent.store.task_request(item.task_id).metadata["memory_source_task_id"] == source_id
            ]
            assert len(extractions) == 1
            last = await agent.wait_for_memory(extractions[0].task_id)
            assert last.status is TaskStatus.COMPLETED and last.kind == "memory_consolidation"
            jobs.update((extractions[0].task_id, last.task_id))
        assert len(jobs) == 4
        assert {source.task_id for source in agent.memory.list_sources(PUBLIC)} == {"source", "source:summary"}
        assert [kind for kind, _ in model.events] == ["extraction", "summary", "extraction", "summary"]
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_background_kinds_cannot_be_requested_and_have_no_control(tmp_path):
    agent = make_agent(config_for(tmp_path))
    agent.store.record_task(agent._admit(task("source")))
    try:
        for kind in MEMORY_TASK_KINDS:
            with pytest.raises(MemoryDenied, match="reserved"):
                await agent.run_now(task(f"forged-{kind}", kind=kind))
            background = agent.memory_plugin._memory_task("source", "public", task_id=kind, kind=kind)
            agent.store.record_task(background)
            agent.store.mark_task_running(background.task_id, None)
            with pytest.raises(MemoryDenied, match="no task control"):
                async with agent.control.turn(background.task_id):
                    pytest.fail("background jobs cannot receive a control capability")
            for action in ("create", "inspect", "memory.read", "memory.write"):
                with pytest.raises(MemoryDenied, match="no task control"):
                    await agent.control.dispatch(background.task_id, action, {})
        assert not agent.control._tokens
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_extraction_reads_only_bound_turns_across_backend_handoffs(tmp_path):
    from nyanpasu.backends import Backend, Backends

    config = config_for(tmp_path)
    first = MemorySessionSource(
        [
            turn("unrelated", tool("foreign", "PRIVATE UNRELATED TASK")),
            turn("first", tool("failure", "first observed failure")),
            turn(
                "second",
                tool("success", "verified recovery"),
                {"id": "reasoning", "type": "reasoning", "summary": ["INTERNAL REASONING"]},
                {"id": "summary", "type": "agentMessage", "text": "assistant interpretation"},
            ),
        ]
    )
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        "".join(
            json.dumps(record) + "\n"
            for record in [
                {
                    "type": "session_meta",
                    "payload": {"id": "shared", "base_instructions": {"text": "FIXED INSTRUCTIONS NOT EVIDENCE"}},
                },
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "first"}},
                {
                    "type": "response_item",
                    "payload": {
                        "role": "developer",
                        "content": [{"type": "input_text", "text": "REINJECTED MEMORY NOT EVIDENCE"}],
                    },
                },
            ]
        )
    )
    first.metadata["path"] = str(rollout)
    last = MemorySessionSource(
        [
            turn("resumed", tool("last", "final observed tool result")),
            turn("unbound", tool("later", "OTHER TASK LATER")),
        ]
    )
    agent = make_agent(config)
    agent.backends = Backends(
        config,
        {
            "codex": Backend(FakeCodex(), first),
            "cheap": Backend(FakeCodex(), last),
        },
    )
    request = agent._admit(task("source", memory=ALICE))
    agent.store.record_task(request)
    for backend, session, identity in [
        ("codex", "shared", "first"),
        ("codex", "shared", "second"),
        ("cheap", "resumed-session", "resumed"),
    ]:
        agent.store.bind_task_execution(request.task_id, session, identity, backend)
    try:
        chunks = await agent.memory_plugin._source_chunks(request)
        material = json.dumps(chunks)
        assert all(
            value not in material
            for value in (
                "PRIVATE UNRELATED TASK",
                "OTHER TASK LATER",
                "INTERNAL REASONING",
                "FIXED INSTRUCTIONS NOT EVIDENCE",
                "REINJECTED MEMORY NOT EVIDENCE",
            )
        )
        references = {item["reference"] for chunk in chunks for item in chunk}
        assert references == {
            "task:source",
            "codex:shared:first:failure",
            "codex:shared:second:success",
            "codex:shared:second:summary",
            "cheap:resumed-session:resumed:last",
        }
        assert (
            material.index("first observed failure")
            < material.index("verified recovery")
            < material.index("final observed tool result")
        )
        assert [call for call in first.calls if call[0] == "read"] == [("read", "shared", None)]
        assert [call for call in last.calls if call[0] == "read"] == [("read", "resumed-session", None)]
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("raise_limit_on_retry", [False, True])
async def test_migrated_account_is_compacted_in_bounded_chunks_before_new_evidence(tmp_path, raise_limit_on_retry):
    config = config_for(tmp_path, consolidate=True)
    model = MemoryModel()
    native = MemorySessionSource([turn("turn-1", tool("proof", "verified result"))])
    agent = make_agent(config, cheap=model, source=native)
    prior = [
        publish_source(
            agent.memory,
            ALICE,
            f"history-{index}",
            body=f"Lesson {index}\n" + "history " * 1600,
            topics=[f"topic-{index}-{number}".ljust(128, "x") for number in range(32)],
        )
        for index in range(7)
    ]
    legacy_sources(
        agent.memory, ALICE, contexts={item.task_id: ("source", 1, index) for index, item in enumerate(prior)}
    )
    agent.memory.bind_source_contexts(ALICE, {})
    merged = agent.memory.read(ALICE, prior[0].id)
    hidden = publish_source(agent.memory, PUBLIC, "outside-domain", body="PUBLIC HISTORY OUTSIDE MAINTENANCE DOMAIN")
    unrelated = publish_source(agent.memory, ALICE, "another-context", body="PRIVATE UNRELATED CONTEXT")
    next_generation = publish_source(agent.memory, ALICE, "new-generation", context_key="source", context_generation=2)
    try:
        if raise_limit_on_retry:
            model.fail_at.add(2)
        await agent.run_now(task("source", memory=ALICE))
        await agent.sweep_memory()
        result = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        if raise_limit_on_retry:
            assert result.status is TaskStatus.FAILED
            assert agent.memory.read(ALICE, merged.id) == merged
            await agent.shutdown()
            settings = config.model_dump()
            settings["memory"]["source_body_max_chars"] = 100_000
            model.fail_at.clear()
            failed_event = model.events.pop()
            agent = make_agent(type(config).model_validate(settings), cheap=model, source=native)
            retry = await agent.rebuild_memory("source")
            result = await agent.wait_for_memory(retry.task_id)
            assert model.events[1][1]["evidence"] == failed_event[1]["evidence"]
        assert result.status is TaskStatus.COMPLETED, result.error
        extractions = [material for kind, material in model.events if kind == "extraction"]
        retained = [
            item for material in extractions for item in material["evidence"] if item["kind"] == "retained_memory"
        ]
        assert len(retained) > 1
        assert "".join(item["text"] for item in retained) == merged.body
        assert all(
            len(json.dumps(material["evidence"], ensure_ascii=False, separators=(",", ":")).encode())
            <= EXTRACTION_WINDOW_BYTES
            for material in extractions
        )
        assert extractions[0]["previous_account"] is None
        assert "Lesson 0" in extractions[-1]["previous_account"]["body"]
        batches = [material["source_accounts"] for kind, material in model.events if kind == "summary"]
        seen = {source["id"] for batch in batches for source in batch}
        snapshot = agent.memory.snapshot_context(ALICE, "source", 1)
        assert set(seen) == set(snapshot.source_revisions)
        assert seen == {merged.id}
        assert hidden.id not in seen
        assert unrelated.id not in seen and next_generation.id not in seen
        assert {material["context_key"] for kind, material in model.events if kind == "summary"} == {"source"}
        assert all(
            sum(len(json.dumps(item, ensure_ascii=False)) for item in batch) <= EVIDENCE_BUDGET for batch in batches
        )
        assert snapshot.summary is not None
        assert set(snapshot.summary.sources) == set(seen)
        assert all(original.body in merged.body for original in prior)
        assert snapshot.sources[0].id == merged.id
        assert len(snapshot.sources[0].body) <= agent.config.memory.source_body_max_chars
        assert set(merged.sources) <= set(snapshot.sources[0].sources)
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_startup_migrates_large_accounts_and_refreshes_summaries_without_native_history(tmp_path):
    model = MemoryModel()
    native = MemorySessionSource()
    agent = make_agent(config_for(tmp_path, consolidate=True), cheap=model, source=native)
    originals = []
    for index in range(7):
        name = f"historical-{index}"
        request = agent._admit(task(name, memory=ALICE).model_copy(update={"context_key": "conversation"}))
        agent.store.record_task(request)
        agent.store.mark_task_running(name, None)
        agent.store.mark_task_done(
            TaskRunResult(task_id=name, status=TaskStatus.COMPLETED, thread_id=None, turn_id=None, final_message="done")
        )
        originals.append(
            publish_source(
                agent.memory,
                ALICE,
                name,
                body=f"Historical lesson {index}\n" + "evidence " * 1200,
                topics=[f"topic-{index}-{number}".ljust(128, "x") for number in range(32)],
            )
        )
    legacy_sources(agent.memory, ALICE)
    try:
        await agent.startup()
        jobs = [item for item in agent.store.recent_tasks() if item.kind == "memory_consolidation"]
        assert len(jobs) == 1
        assert (await agent.wait_for_memory(jobs[0].task_id)).status is TaskStatus.COMPLETED
        assert native.calls == []
        assert {kind for kind, _ in model.events} == {"summary"}
        batches = [material["source_accounts"] for _, material in model.events]
        assert len(batches) > 1
        assert all(
            sum(len(json.dumps(item, ensure_ascii=False)) for item in batch) <= EVIDENCE_BUDGET for batch in batches
        )
        snapshot = agent.memory.snapshot_context(ALICE, "conversation", 1)
        assert len(snapshot.sources) == 1
        merged = snapshot.sources[0]
        assert "".join(item["body"] for batch in batches for item in batch) == merged.body
        assert all(original.body in merged.body for original in originals)
        assert {item["id"] for batch in batches for item in batch} == {merged.id}
        assert snapshot.summary is not None and not snapshot.summary.stale
        assert snapshot.summary.sources == (merged.id,)
        assert len(summary_block(snapshot.summary).encode()) <= SUMMARY_MAX_BYTES
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_summary_refreshes_from_the_updated_rolling_account(tmp_path):
    model = MemoryModel()
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "verified follow-up result"))]),
    )
    old = publish_source(agent.memory, PUBLIC, "older", context_key="source", source_order=10)
    prior = publish_summary(agent.memory, PUBLIC, f"# Prior result\n[Verified history](memory:{old.id})")
    unrelated = publish_source(agent.memory, PUBLIC, "unrelated", body="DO NOT REPLAY ANOTHER CONTEXT")
    unrelated_summary = publish_summary(agent.memory, PUBLIC, "Unrelated summary", context_key="unrelated")
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        assert (await agent.wait_for_memory(SOURCE_EXTRACTION_ID)).status is TaskStatus.COMPLETED
        current = agent.memory.source_state(PUBLIC, "source")
        assert current is not None
        calls = [material for kind, material in model.events if kind == "summary"]
        assert len(calls) == 1
        assert calls[0]["draft"] == {"body": "", "source_ids": []}
        assert [item["id"] for item in calls[0]["source_accounts"]] == [current.id]
        assert current.id == old.id
        assert old.body in calls[0]["source_accounts"][0]["body"]
        assert model.events[0][1]["previous_account"]["body"] == old.body
        assert "DO NOT REPLAY ANOTHER CONTEXT" not in json.dumps(model.events)
        snapshot = agent.memory.snapshot_context(PUBLIC, "source", 1)
        assert snapshot.summary is not None and not snapshot.summary.stale
        assert snapshot.summary.source_revisions == {current.id: current.content_revision}
        assert snapshot.summary.id == prior.id and snapshot.summary.revision != prior.revision
        assert snapshot.summary.sources == (current.id,)
        assert agent.memory.snapshot_context(PUBLIC, unrelated.context_key, 1).summary == unrelated_summary
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["corrected", "withdrawn"])
async def test_corrected_or_withdrawn_account_refreshes_only_its_context(tmp_path, change):
    model = MemoryModel()
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "current verified result"))]),
    )
    old = publish_source(agent.memory, PUBLIC, "older", context_key="source", source_order=10)
    publish_source(agent.memory, PUBLIC, "unrelated", body="UNRELATED EVIDENCE MUST NOT BE REPLAYED")
    other = publish_summary(agent.memory, PUBLIC, "Untouched other context", context_key="unrelated")
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        assert (await agent.wait_for_memory(SOURCE_EXTRACTION_ID)).status is TaskStatus.COMPLETED
        current = agent.memory.source_state(PUBLIC, "source")
        assert current is not None
        publish_source(
            agent.memory,
            PUBLIC,
            current.task_id,
            context_key=current.context_key,
            source_order=current.source_order,
            input_digest="corrected-evidence",
            body="Verified correction" if change == "corrected" else "",
            expected_revision=current.revision,
        )
        expected = agent.memory.snapshot_context(PUBLIC, "source", 1)
        assert expected.summary is not None and expected.summary.stale
        model.events.clear()
        retry = await agent.rebuild_memory("source")
        assert (await agent.wait_for_memory(retry.task_id)).status is TaskStatus.COMPLETED
        if change == "corrected":
            assert [kind for kind, _ in model.events] == ["summary"]
            material = model.events[0][1]
            assert material["draft"] == {"body": "", "source_ids": []}
            assert [item["id"] for item in material["source_accounts"]] == [old.id]
            assert material["source_accounts"][0]["body"] == "Verified correction"
            assert "UNRELATED EVIDENCE MUST NOT BE REPLAYED" not in json.dumps(material)
        else:
            assert model.events == []
        summary = agent.memory.snapshot_context(PUBLIC, "source", 1).summary
        assert summary is not None and not summary.stale
        assert summary.source_revisions == expected.source_revisions
        if change == "withdrawn":
            assert summary.body == "" and summary.sources == ()
        assert agent.memory.snapshot_context(PUBLIC, "unrelated", 1).summary == other
    finally:
        await agent.shutdown()


@pytest.mark.anyio
async def test_noop_followup_can_preserve_prior_useful_summary_while_advancing_coverage(tmp_path):
    model = MemoryModel()
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("noop", "No additional verified changes"))]),
    )
    old = publish_source(
        agent.memory, PUBLIC, "older", context_key="source", body="Recovery was verified at revision abc"
    )
    prior = publish_summary(agent.memory, PUBLIC, f"# Recovery\nVerified at revision abc. [Evidence](memory:{old.id})")
    # This fixture exercises carried-forward evidence and publication, not the
    # model's ability to decide whether a natural-language change is a no-op.
    model.responses[1] = json.dumps({"title": old.title, "body": old.body, "topics": list(old.topics)})
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        assert (await agent.wait_for_memory(SOURCE_EXTRACTION_ID)).status is TaskStatus.COMPLETED
        assert [kind for kind, _ in model.events] == ["extraction"]
        assert model.events[0][1]["previous_account"]["body"] == old.body
        current = agent.memory.source_state(PUBLIC, "source")
        assert current is not None
        assert current.revision != old.revision
        assert current.content_revision == old.content_revision
        assert "source" in current.task_digests and "task:source" in current.sources
        snapshot = agent.memory.snapshot_context(PUBLIC, "source", 1)
        assert snapshot.summary is not None
        assert snapshot.summary.body == prior.body and snapshot.summary.sources == prior.sources
        assert snapshot.summary.source_revisions == {current.id: current.content_revision}
        assert snapshot.summary == prior
        assert not snapshot.summary.stale
        calls = len(model.events)
        retry = await agent.rebuild_memory("source")
        assert (await agent.wait_for_memory(retry.task_id)).status is TaskStatus.COMPLETED
        assert len(model.events) == calls
    finally:
        await agent.shutdown()


@pytest.mark.anyio
@pytest.mark.parametrize("compresses", [True, False])
async def test_oversized_summary_gets_one_compression_attempt_and_preserves_atomic_publication(tmp_path, compresses):
    model = MemoryModel()
    agent = make_agent(
        config_for(tmp_path, consolidate=True),
        cheap=model,
        source=MemorySessionSource([turn("turn-1", tool("proof", "verified follow-up"))]),
    )
    old = publish_source(agent.memory, PUBLIC, "older", context_key="source")
    prior = publish_summary(agent.memory, PUBLIC, f"# Prior verified result\n[Evidence](memory:{old.id})")
    model.responses[2] = json.dumps({"body": "汉" * 400, "source_ids": [old.id]})
    replacement = f"# Updated history\n[Verified evidence](memory:{old.id})"
    model.responses[3] = json.dumps({"body": replacement if compresses else "🙂" * 300, "source_ids": [old.id]})
    try:
        await agent.run_now(task("source"))
        await agent.sweep_memory()
        result = await agent.wait_for_memory(SOURCE_EXTRACTION_ID)
        assert result.status is (TaskStatus.COMPLETED if compresses else TaskStatus.FAILED)
        assert [kind for kind, _ in model.events] == ["extraction", "summary", "summary"]
        original, retry = model.events[1][1], model.events[2][1]
        assert original["size_feedback"] is None and retry["size_feedback"]
        assert retry["draft"] == original["draft"]
        assert retry["source_accounts"] == original["source_accounts"]
        assert retry["context_key"] == original["context_key"] == "source"
        snapshot = agent.memory.snapshot_context(PUBLIC, "source", 1)
        assert snapshot.summary is not None
        source = agent.memory.source_state(PUBLIC, "source")
        assert source is not None and source.complete
        if compresses:
            assert snapshot.summary.body == replacement
            assert snapshot.summary.revision != prior.revision and not snapshot.summary.stale
            assert len(summary_block(snapshot.summary).encode("utf-8")) <= SUMMARY_MAX_BYTES
        else:
            assert snapshot.summary.revision == prior.revision and snapshot.summary.stale
            assert snapshot.summary.body == prior.body
            assert result.error is not None and "1024" in result.error
    finally:
        await agent.shutdown()
