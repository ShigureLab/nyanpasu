from __future__ import annotations

import importlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from nyanpasu_memory.context import build_memory_context
from nyanpasu_memory.knowledge import KnowledgePoint
from nyanpasu_memory.store import KnowledgeBatch
from test_github_events import issue_comment_payload, pr_payload, pull_request_review_payload, review_comment_payload

from nyanpasu.config import CodexBackendConfig, MemoryAgentConfig, ModelSettings, NyanpasuConfig, TaskPolicy
from nyanpasu.control_tools import EmptyInput
from nyanpasu.models import AgentContext, AgentTask, TaskAction
from nyanpasu.store import StateStore
from nyanpasu_github_reviewer.events import parse_github_event
from nyanpasu_github_reviewer.models import GitHubReviewerConfig, RepoSettings, ReviewAction, ReviewTrigger
from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin, manual_review_event
from nyanpasu_github_reviewer.prompt import review_testing_instructions

if TYPE_CHECKING:
    from pathlib import Path


def _plugin(tmp_path: Path) -> GitHubReviewerPlugin:
    plugin = GitHubReviewerPlugin(
        GitHubReviewerConfig(
            repos={"ExampleOrg/ExampleRepo": RepoSettings(local_path=tmp_path / "repo", base_branches=("main",))},
            github_login="review-bot",
            dry_run=True,
        )
    )
    plugin.runtime = Mock(
        config=NyanpasuConfig(
            state_dir=tmp_path,
            backends={"codex": CodexBackendConfig(defaults=ModelSettings(model="runtime-model", reasoning="high"))},
        )
    )
    return plugin


def _pr_payload(action: str, sha: str = "head-a") -> dict[str, Any]:
    return {
        "action": action,
        "repository": {"full_name": "ExampleOrg/ExampleRepo"},
        "pull_request": {
            "number": 1,
            "html_url": "https://github.com/ExampleOrg/ExampleRepo/pull/1",
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"ref": "feature", "sha": sha},
        },
    }


def _task(plugin: GitHubReviewerPlugin, action: str, sha: str):
    task = plugin.event_to_task(
        parse_github_event("pull_request", f"{action}-{sha}", _pr_payload(action, sha), agent_login="review-bot")
    )
    return _admit(plugin, task)


def _admit(plugin: GitHubReviewerPlugin, task: AgentTask) -> AgentTask:
    assert plugin.runtime is not None
    return task.model_copy(update={"execution": plugin.runtime.config.resolve_execution(task.kind)})


def _live_pr(**updates):
    return {
        "number": 1,
        "url": "https://github.com/ExampleOrg/ExampleRepo/pull/1",
        "state": "OPEN",
        "draft": False,
        "base": {"ref": "main", "sha": "base-a"},
        "head": {"ref": "feature", "sha": "head-b"},
        **updates,
    }


def _stub_github(monkeypatch, *, files=(), **updates):
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "gh_json", lambda *args, **kwargs: _live_pr(**updates))
    monkeypatch.setattr(module, "_has_skip_review_label", lambda *args: False)
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: None)
    monkeypatch.setattr(
        module,
        "build_inventory",
        lambda config, task: {
            "inventory_id": task.workspace.revision,
            "head_sha": task.workspace.revision,
            "base_ref": task.metadata["pull_request"]["base_ref"],
            "merge_base_sha": "base-a",
            "files": [{"path": path, "additions": 1, "deletions": 0, "binary": False} for path in files],
        },
    )


def test_event_conversion_defers_session_and_target_decisions(tmp_path: Path) -> None:
    task = _task(_plugin(tmp_path), "opened", "head-a")

    assert task.coalesce_key
    assert task.developer_instructions == ""
    assert "head-a" not in task.prompt
    assert "review_mode" not in task.metadata
    assert "previous_head_sha" not in task.metadata
    assert task.metadata["triggers"]


@pytest.mark.anyio
@pytest.mark.parametrize("reverse", [False, True])
async def test_preparation_uses_current_pr_head_for_merged_events(tmp_path: Path, monkeypatch, reverse: bool) -> None:
    plugin = _plugin(tmp_path)
    assert plugin.config is not None
    plugin.config = plugin.config.model_copy(update={"dry_run": False, "post_reviews": True})
    opened = _task(plugin, "opened", "head-a")
    updated = _task(plugin, "synchronize", "head-b")
    first, second = (updated, opened) if reverse else (opened, updated)
    _stub_github(monkeypatch)

    prepared = await plugin.prepare_task(first, (second,), None)

    assert prepared.task_id == first.task_id
    assert prepared.workspace is not None and prepared.workspace.revision == "head-b"
    assert prepared.metadata["pull_request"]["head_sha"] == "head-b"
    assert len(prepared.metadata["triggers"]) == 2
    assert "head-a" not in prepared.prompt
    assert "`review-dashboard`" in prepared.developer_instructions
    assert prepared.developer_instructions.count(review_testing_instructions().strip()) == 1
    assert next(tool for tool in plugin.task_control_tools() if tool.name == "review-dashboard").available(prepared)
    formatter = next(tool for tool in plugin.task_control_tools() if tool.name == "review-message")
    assert "Powered by" not in prepared.developer_instructions
    message = await formatter.invoke(prepared, {"body": "Reviewed."})
    assert message["body"].startswith("Reviewed.\n\n")
    assert (
        'Powered by <a href="https://github.com/ShigureLab/nyanpasu">Nyanpasu</a> with runtime-model high'
        in message["body"]
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "enabled,files,previous,required",
    [
        (False, ("a.py",), None, False),
        (True, (), None, False),
        (True, ("a.py",), None, True),
        (True, ("a.py",), "head-a", True),
        (True, ("a.py",), "head-b", False),
    ],
)
async def test_codenip_only_for_configured_new_ranges(tmp_path, monkeypatch, enabled, files, previous, required):
    plugin = _plugin(tmp_path)
    assert plugin.runtime is not None and plugin.config is not None
    # Old configuration must not bring back either retired reviewer.
    for role in ("maintainability-review", "correctness-review"):
        plugin.runtime.config.tasks.kinds[f"github_reviewer.{role}"] = TaskPolicy()
    if enabled:
        plugin.config = plugin.config.model_copy(update={"codenip_skill": tmp_path / "SKILL.md"})
    _stub_github(monkeypatch, files=files)
    if previous:
        module = importlib.import_module("nyanpasu_github_reviewer.plugin")
        monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": {}})
        delta = {"previous_source": {"head_sha": previous}, "open_findings": []}
        monkeypatch.setattr(module, "build_review_delta", lambda *args: delta)

    prepared = await plugin.prepare_task(_task(plugin, "synchronize", "head-b"), (), None)

    assert ("codenip" in prepared.prompt) is required
    assert "maintainability-review" not in prepared.prompt and "correctness-review" not in prepared.prompt
    assert prepared.metadata["review_from_sha"] == ("head-a" if previous == "head-a" else "base-a")


@pytest.mark.anyio
@pytest.mark.parametrize("interfaces", [[], ["old entry"]])
async def test_review_rebuilds_outdated_interfaces_without_losing_the_review_delta(tmp_path, monkeypatch, interfaces):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    data = {"review_focus": {"interfaces": interfaces}}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": data})
    delta = Mock(return_value={"previous_source": {"head_sha": "head-a"}, "open_findings": []})
    monkeypatch.setattr(module, "build_review_delta", delta)

    prepared = await plugin.prepare_task(_task(plugin, "synchronize", "head-b"), (), None)

    assert "git diff head-a..head-b" in prepared.prompt
    assert "review-dashboard.md" in prepared.prompt and "review.schema.json" in prepared.prompt
    assert delta.call_args.args[-1] == {"review_focus": {"interfaces": interfaces}}

    context = AgentContext(
        context_key=prepared.context_key,
        thread_id="thread",
        revision="head-a",
        session_worktree=tmp_path,
        workspace_key="repo",
    )
    resumed = await plugin.prepare_task(_task(plugin, "synchronize", "head-b"), (), context)
    assert resumed.prompt == "请跟进以下更新：\n新增改动：git diff head-a..head-b"
    assert "review_focus.interfaces" in resumed.metadata["review_followup"]["dashboard_update"]


@pytest.mark.anyio
@pytest.mark.parametrize("same_review, other_trigger", [(True, False), (False, False), (True, True)])
async def test_followup_reports_title_and_only_new_commits(tmp_path, monkeypatch, same_review, other_trigger):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch, files=("a.py",), requested_reviewers=[{"login": "Ada"}])
    assert plugin.config and plugin.runtime
    plugin.config = plugin.config.model_copy(update={"codenip_skill": tmp_path / "SKILL.md"})
    plugin.runtime.config.tasks.kinds["github_reviewer.maintainability-review"] = TaskPolicy()
    plugin.state_store = Mock()
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    payload = _pr_payload("edited", "head-b")
    payload["changes"] = {"title": {"from": "Old"}}
    payload["pull_request"].update(title="New")
    event = parse_github_event("pull_request", "title", payload)
    edit = _admit(plugin, plugin.event_to_task(event))
    previous_head = "head-b" if same_review else "head-a"
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": {}})
    monkeypatch.setattr(
        module,
        "build_review_delta",
        lambda *args: {"previous_source": {"head_sha": previous_head}, "open_findings": []},
    )
    context = AgentContext(
        context_key=edit.context_key,
        thread_id="review",
        revision=previous_head,
        session_worktree=tmp_path,
        workspace_key="repo",
    )
    coalesced = (_task(plugin, "synchronize", "head-b"),) if other_trigger else ()
    prepared = await plugin.prepare_task(edit, coalesced, context)
    lines = ["请跟进以下更新："]
    if not same_review:
        lines.append("新增改动：git diff head-a..head-b")
    assert prepared.prompt == "\n".join([*lines, edit.prompt])
    assert prepared.metadata["reviewer_scope"]["requested"] == ["Ada"]
    inventory = await plugin.review_inventory_control(prepared, EmptyInput())
    assert inventory["required_subtasks"] == ([] if same_review else ["codenip"])


@pytest.mark.anyio
@pytest.mark.parametrize("changes", [{"body": {}}, {"base": {}, "body": {}}])
async def test_same_head_followup_checks_publication_and_revisits_affected_feedback(tmp_path, monkeypatch, changes):
    plugin = _plugin(tmp_path)
    assert plugin.config is not None
    plugin.config = plugin.config.model_copy(update={"dry_run": False})
    _stub_github(monkeypatch)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    board = {"status": "changes_requested", "source": {"head_sha": "head-b"}}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"data": board})
    delta = {"previous_source": board["source"], "open_findings": []}
    monkeypatch.setattr(module, "build_review_delta", lambda *_: delta)
    payload = _pr_payload("edited", "head-b") | {"changes": changes}
    edit = _admit(plugin, plugin.event_to_task(parse_github_event("pull_request", "body", payload)))
    context = AgentContext(
        context_key=edit.context_key,
        thread_id="review",
        revision="head-b",
        session_worktree=tmp_path,
        workspace_key="repo",
    )

    prepared = await plugin.prepare_task(edit, (), context)
    assert "PR 正文已更新" in prepared.prompt and "git diff" not in prepared.prompt
    assert "更新涉及此前意见或判断依据" in prepared.prompt

    # A completed dashboard alone cannot establish that the final review was submitted.
    board["status"] = "approved"
    retry = await plugin.prepare_task(_task(plugin, "synchronize", "head-b"), (), context)
    assert "当前 SHA 上提交正式 review" in retry.prompt
    assert "git diff" not in retry.prompt


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        ("issue_comment", issue_comment_payload("@review-bot can we retry?")),
        ("pull_request_review_comment", review_comment_payload(body="@review-bot fixed")),
        ("pull_request_review", pull_request_review_payload("/review the retry path")),
        ("pull_request", pr_payload("review_requested") | {"requested_reviewer": {"login": "review-bot"}}),
        ("pull_request", pr_payload("ready_for_review")),
        ("pull_request", pr_payload("reopened")),
    ],
)
async def test_same_range_events_deliver_the_notice_to_a_live_or_resumed_review(
    tmp_path, monkeypatch, event_type, payload
):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch, number=123)
    raw = dict(payload)
    if "pull_request" in raw:
        raw["pull_request"] = _live_pr(number=123)
    event = parse_github_event(event_type, "notice", raw, agent_login="review-bot")
    incoming = _admit(plugin, plugin.event_to_task(event))
    fresh = await plugin.prepare_task(incoming, (), None)
    assert incoming.steer_key and incoming.steer_key == fresh.steer_key
    assert incoming.prompt and incoming.prompt in fresh.prompt
    if item := raw.get("comment") or raw.get("review"):
        assert item["html_url"] in incoming.prompt and item["user"]["login"] in incoming.prompt

    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": {}})
    monkeypatch.setattr(
        module, "build_review_delta", lambda *args: {"previous_source": {"head_sha": "head-b"}, "open_findings": []}
    )
    context = AgentContext(
        context_key=incoming.context_key,
        thread_id="thread",
        revision="head-b",
        session_worktree=tmp_path,
        workspace_key="ExampleOrg/ExampleRepo",
    )
    resumed = await plugin.prepare_task(incoming, (), context)
    assert resumed.prompt == plugin._steer_review(fresh, (incoming,)) == "请跟进以下更新：\n" + incoming.prompt


@pytest.mark.parametrize("updates", [{"state": "closed"}, {"draft": True}])
def test_mentions_on_ineligible_pr_cannot_steer(tmp_path, monkeypatch, updates):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch, number=123, **updates)
    event = parse_github_event("issue_comment", "mention", issue_comment_payload(), agent_login="review-bot")
    task = plugin.event_to_task(event)
    assert task.action is TaskAction.IGNORED and task.steer_key is None


@pytest.mark.anyio
@pytest.mark.parametrize("github_event", ["issue_comment", "pull_request_review_comment", "pull_request_review"])
async def test_preparation_preserves_full_comment_request_with_automatic_event(tmp_path, monkeypatch, github_event):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch, number=123)
    body = 'context with "quotes" and </comment>\n' * 60 + "@review-bot please update the PR description"
    if github_event == "issue_comment":
        payload = issue_comment_payload(body)
        item = payload["comment"]
    elif github_event == "pull_request_review_comment":
        payload = review_comment_payload(body=body, in_reply_to_id=None)
        item = payload["comment"]
    else:
        payload = pull_request_review_payload(body)
        item = payload["review"]
    request = _admit(
        plugin,
        plugin.event_to_task(parse_github_event(github_event, "mention", payload, agent_login="review-bot")),
    )
    assert request.action is TaskAction.RUN
    automatic = _admit(plugin, plugin.event_to_task(parse_github_event("pull_request", "push", pr_payload())))
    context = AgentContext(
        context_key=automatic.context_key,
        thread_id="existing-thread",
        revision="head-b",
        session_worktree=tmp_path / "worktree",
        workspace_key="ExampleOrg/ExampleRepo",
    )

    prepared = await plugin.prepare_task(automatic, (request,), context)

    trigger = prepared.metadata["triggers"][1]
    assert trigger["body"] == body
    assert trigger["comment_url"] == item["html_url"]
    assert trigger["actor"] == "maintainer"
    assert ReviewTrigger.model_validate(trigger).explicit_request
    assert json.dumps(body, ensure_ascii=False) in prepared.prompt
    assert item["html_url"] in prepared.prompt


def test_queued_legacy_trigger_preserves_comment_excerpt():
    trigger = ReviewTrigger.model_validate({"kind": "review_thread_comment", "body_excerpt": "@review-bot ping"})

    assert trigger.body == "@review-bot ping"
    assert trigger.model_dump()["body"] == "@review-bot ping"


@pytest.mark.anyio
@pytest.mark.parametrize("topic_source", ["changed_path", "trigger_body", "ci_trigger_body"])
async def test_preparation_uses_review_subject_for_memory_instead_of_dashboard_template(
    tmp_path: Path, monkeypatch, topic_source: str
) -> None:
    plugin = _plugin(tmp_path)
    queued = _task(plugin, "synchronize", "head-b")
    _stub_github(monkeypatch, files=("src/lora/adapters.py",) if topic_source == "changed_path" else ())
    if topic_source != "changed_path":
        trigger = ReviewTrigger(
            kind="ci_changed" if topic_source == "ci_trigger_body" else "review_thread_comment",
            body="Verify the LoRA adapter receipt.",
        )
        queued = queued.model_copy(update={"metadata": {**queued.metadata, "triggers": [trigger.model_dump()]}})
    if topic_source == "ci_trigger_body":
        from nyanpasu_github_reviewer.ci import CISnapshot

        module = importlib.import_module("nyanpasu_github_reviewer.plugin")
        monkeypatch.setattr(module, "fetch_ci_snapshot", lambda *args: CISnapshot(head_sha="head-b"))
        monkeypatch.setattr(module, "_has_skip_review_label", lambda *args: False)
        monkeypatch.setattr(module, "read_review_dashboard", lambda *args: None)

    def points(text: str):
        return (KnowledgePoint(subject=text, body=text, topics=[], paths=[], symbols=[], audience="project"),)

    unrelated = KnowledgeBatch(
        id="a" * 32,
        domain="shared:github:ExampleOrg/ExampleRepo",
        context_key="github:ExampleOrg/ExampleRepo#2",
        context_generation=1,
        points=points("Dashboard publication and verification state."),
        source_revisions={"source": "v1"},
        revision="dashboard-revision",
        updated_at="2026-10-04T00:00:00+00:00",
    )
    relevant = replace(
        unrelated,
        id="b" * 32,
        context_key="github:ExampleOrg/ExampleRepo#3",
        points=points("LoRA adapter receipts verify the loaded weights."),
        revision="adapter-revision",
    )

    prepared = await plugin.prepare_task(queued, (), None)
    result = build_memory_context(prepared, [unrelated, relevant], MemoryAgentConfig())

    assert [entry.id for entry in result.selected] == [next(relevant.entries()).id]
    assert not result.skipped
    assert "memory_query" in prepared.metadata


@pytest.mark.anyio
@pytest.mark.parametrize("updates", [{"state": "CLOSED"}, {"draft": True}, {"base": {"ref": "other"}}])
async def test_no_review_when_pr_becomes_ineligible_in_queue(tmp_path: Path, monkeypatch, updates) -> None:
    plugin = _plugin(tmp_path)
    queued = _task(plugin, "opened", "head-a")
    _stub_github(monkeypatch, **updates)

    prepared = await plugin.prepare_task(queued, (), None)

    assert prepared.action is TaskAction.IGNORED


def test_manual_review_preserves_explicit_request(tmp_path: Path, monkeypatch) -> None:
    _stub_github(monkeypatch)
    plugin = _plugin(tmp_path)
    assert plugin.config is not None
    task = plugin.event_to_task(manual_review_event("ExampleOrg/ExampleRepo", 1))

    assert task.metadata["triggers"][0]["kind"] == "manual_review"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["push", "review_command", "manual_review", "ci_changed"])
async def test_skip_review_label_prevents_runtime_admission(tmp_path, monkeypatch, kind):
    plugin = _plugin(tmp_path)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    assert plugin.runtime is not None
    submit = AsyncMock()
    run_now = AsyncMock()
    monkeypatch.setattr(plugin.runtime, "submit", submit)
    monkeypatch.setattr(plugin.runtime, "run_now", run_now)
    monkeypatch.setattr(module, "_fetch_pr_data", lambda *args: _live_pr(labels=[{"name": "nyanpasu: skip-review"}]))
    if kind == "review_command":
        event = parse_github_event("issue_comment", "request", issue_comment_payload("/review"))
    elif kind == "manual_review":
        event = manual_review_event("ExampleOrg/ExampleRepo", 1)
    else:
        event = parse_github_event("pull_request", "update", _pr_payload("synchronize", "head-b"))
        if kind == "ci_changed":
            event = event.model_copy(update={"raw": {"nyanpasu": {"trigger": "ci_changed"}}})

    result = await plugin.dispatch_event(event, wait_for_review=kind == "manual_review")

    assert result["ignored"] is True
    assert result["reason"] == "skip_review_label"
    submit.assert_not_awaited()
    run_now.assert_not_awaited()


@pytest.mark.anyio
async def test_malformed_live_labels_defer_admission(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    assert plugin.runtime is not None
    submit = AsyncMock()
    monkeypatch.setattr(plugin.runtime, "submit", submit)
    monkeypatch.setattr(module, "_fetch_pr_data", lambda *args: _live_pr(labels={}))

    result = await plugin.dispatch_event(manual_review_event("ExampleOrg/ExampleRepo", 1))

    assert result["deferred"] is True
    submit.assert_not_awaited()


@pytest.mark.anyio
async def test_label_added_after_admission_skips_before_inventory(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    _stub_github(monkeypatch)
    monkeypatch.setattr(module, "_has_skip_review_label", lambda *args: True)
    inventory = Mock()
    monkeypatch.setattr(module, "build_inventory", inventory)

    prepared = await plugin.prepare_task(_task(plugin, "synchronize", "head-b"), (), None)

    assert prepared.action is TaskAction.IGNORED
    inventory.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("main", True),
        ("stack", True),
        ("queued_ci", True),
        ("opened", False),
        ("synchronize", False),
        ("explicit", False),
        ("edited_body", False),
        ("unreviewed", False),
        ("incomplete_scope", False),
        ("queued_review", False),
        ("outdated_event", False),
    ],
)
async def test_base_refresh_admission_preserves_other_review_work(tmp_path, monkeypatch, case, expected):
    plugin = _plugin(tmp_path)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    plugin.state_store = StateStore(tmp_path / "admission.sqlite")
    assert plugin.runtime is not None
    submit = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr(plugin.runtime, "submit", submit)
    pr = _live_pr(labels=[])
    if case == "stack":
        pr.update(base={"ref": "lower", "sha": "base-a"}, stack={"number": 7, "base": {"ref": "main"}})
    monkeypatch.setattr(module, "_fetch_pr_data", lambda *args: pr)
    data = {"status": "comment", "source": {"head_sha": "head-b"}}
    if case == "unreviewed":
        data["status"] = "reviewing"
    if case == "incomplete_scope":
        data["scope"] = {"round": {"groups": [{"decision": "defer"}]}}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": data})
    proof = Mock(return_value=True)
    monkeypatch.setattr(module, "is_base_refresh", proof)
    if case in {"queued_review", "queued_ci"}:
        queued = _task(plugin, "synchronize", "head-a")
        if case == "queued_ci":
            queued = queued.model_copy(update={"metadata": {**queued.metadata, "triggers": [{"kind": "ci_changed"}]}})
        assert plugin.state_store.record_task(_admit(plugin, queued))
    action = case if case in {"opened", "synchronize"} else "edited"
    payload = _pr_payload(action, "head-a" if case == "outdated_event" else "head-b")
    if action == "edited":
        payload["changes"] = {"base": {}}
    if case == "edited_body":
        payload["changes"]["body"] = {}
    event = parse_github_event("pull_request", "refresh", payload)
    assert event.action is ReviewAction.REVIEW
    if case == "explicit":
        event = manual_review_event("ExampleOrg/ExampleRepo", 1)

    result = await plugin.dispatch_event(event)

    assert bool(result.get("ignored")) is expected
    assert proof.call_count == int(expected)
    assert submit.await_count == int(not expected)


@pytest.mark.parametrize("github_event", ["issue_comment", "pull_request_review_comment", "pull_request_review"])
@pytest.mark.parametrize("body", ["/review", "context " * 200 + "\n/review"])
def test_review_command_becomes_runnable_explicit_request(tmp_path: Path, monkeypatch, github_event: str, body: str):
    _stub_github(monkeypatch)
    if github_event == "issue_comment":
        payload = issue_comment_payload(body)
    elif github_event == "pull_request_review_comment":
        payload = review_comment_payload(body=body, in_reply_to_id=None)
    else:
        payload = pull_request_review_payload(body)
    event = parse_github_event(github_event, "command-1", payload, agent_login="review-bot")

    task = _plugin(tmp_path).event_to_task(event)

    assert task.action is TaskAction.RUN
    assert not task.coalesce_until_started
    assert ReviewTrigger.model_validate(task.metadata["triggers"][0]).explicit_request
    assert task.metadata["triggers"][0]["kind"] == "review_command"


@pytest.mark.parametrize(
    ("base", "trunk", "expected"),
    [
        ("lower", "main", TaskAction.RUN),
        ("lower", "release", TaskAction.IGNORED),
        ("main", "release", TaskAction.IGNORED),
    ],
)
def test_stack_eligibility_uses_trunk(tmp_path, base, trunk, expected):
    payload = _pr_payload("opened")
    payload["pull_request"]["base"] = {"ref": base, "sha": "lower-head"}
    payload["pull_request"]["stack"] = {"number": 7, "base": {"ref": trunk}}
    task = _plugin(tmp_path).event_to_task(parse_github_event("pull_request", "stack-open", payload))

    assert task.action is expected
    assert task.metadata["pull_request"]["base_ref"] == base
    assert task.metadata["pull_request"]["stack"] == {"number": 7, "base_ref": trunk}


@pytest.mark.anyio
async def test_hydration_and_preparation_refresh_stack_membership(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    payload = _pr_payload("opened")
    payload["pull_request"]["base"] = {"ref": "lower"}
    stack = {"number": 7, "base": {"ref": "main"}}
    _stub_github(monkeypatch, base={"ref": "lower", "sha": "lower-head"}, stack=stack)

    queued = plugin.event_to_task(parse_github_event("pull_request", "stack-open", payload))
    queued = _admit(plugin, queued)
    prepared = await plugin.prepare_task(queued, (), None)
    assert prepared.action is TaskAction.RUN
    assert prepared.metadata["pull_request"]["base_ref"] == "lower"
    assert prepared.metadata["review_inventory"]["base_ref"] == "lower"

    # Leaving the stack while queued cannot inherit the old trunk's permission.
    _stub_github(monkeypatch, base={"ref": "lower", "sha": "lower-head"}, stack=None)
    assert (await plugin.prepare_task(queued, (), None)).action is TaskAction.IGNORED


def test_fetch_pr_reads_stack_and_base_from_rest(tmp_path, monkeypatch):
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    calls = []

    def github(args, **kwargs):
        calls.append(args)
        return _live_pr(stack={"number": 7, "base": {"ref": "main"}})

    monkeypatch.setattr(module, "gh_json", github)
    config = _plugin(tmp_path).config
    assert config is not None
    pr = module._fetch_pr(config, "ExampleOrg/ExampleRepo", 1)
    assert calls == [["api", "repos/ExampleOrg/ExampleRepo/pulls/1"]]
    assert pr.base_sha == "base-a"
    assert pr.stack is not None and pr.stack.number == 7


@pytest.mark.anyio
async def test_publication_verification_stops_on_new_skip_label(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch)
    task = await plugin.prepare_task(_task(plugin, "opened", "head-b"), (), None)
    verified = await plugin.review_verify_control(task, EmptyInput())
    assert verified["source"]["head_sha"] == "head-b"
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "_has_skip_review_label", lambda *_: True)
    with pytest.raises(ValueError, match="skipped by label"):
        await plugin.review_verify_control(task, EmptyInput())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "updates",
    [
        {"state": "closed"},
        {"draft": True},
        {"stack": {"number": 7, "base": {"ref": "release"}}},
    ],
)
async def test_publication_verification_rechecks_eligibility(tmp_path, monkeypatch, updates):
    plugin = _plugin(tmp_path)
    task = _task(plugin, "opened", "head-a")
    task = task.model_copy(update={"metadata": {**task.metadata, "review_inventory": {"inventory_id": "id"}}})
    _stub_github(monkeypatch, **updates)
    with pytest.raises(ValueError, match="no longer eligible"):
        await plugin.review_verify_control(task, EmptyInput())


@pytest.mark.parametrize(
    "github_event,payload,item_field",
    [
        ("issue_comment", issue_comment_payload("/review"), "comment"),
        ("pull_request_review_comment", review_comment_payload(body="/review"), "comment"),
        ("pull_request_review", pull_request_review_payload("/review"), "review"),
    ],
)
def test_distinct_comment_requests_remain_admissible(tmp_path, monkeypatch, github_event, payload, item_field):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch)
    store = StateStore(tmp_path / "state.sqlite3")

    def submit(delivery, raw):
        event = parse_github_event(github_event, delivery, raw, agent_login="review-bot")
        task = plugin.event_to_task(event)
        admitted = _admit(plugin, task)
        return store.record_task(admitted)

    assert submit("original", payload)
    assert not submit("redelivery", payload)
    edited = payload | {"action": "edited", item_field: payload[item_field] | {"body": "/review again"}}
    assert submit("edited", edited)
    assert not submit("edited-redelivery", edited)
    another = payload | {item_field: payload[item_field] | {"id": 900}}
    assert submit("another-comment", another)
    if item_field == "comment":
        # A later edit may repeat the original body and still request a new turn.
        updated = payload | {
            "action": "edited",
            item_field: payload[item_field] | {"updated_at": "2026-05-30T10:10:00Z"},
        }
        assert submit("later-edit", updated)


def test_explicit_review_requests_on_same_head_remain_admissible(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    _stub_github(monkeypatch)
    store = StateStore(tmp_path / "state.sqlite3")
    payload = pr_payload("review_requested") | {"requested_reviewer": {"login": "review-bot"}}
    for delivery in ("request-1", "request-2"):
        event = parse_github_event("pull_request", delivery, payload, agent_login="review-bot")
        task = plugin.event_to_task(event)
        admitted = _admit(plugin, task)
        assert store.record_task(admitted)
        assert not store.record_task(admitted)
    assert plugin.config is not None
    for _ in range(2):
        task = plugin.event_to_task(manual_review_event("ExampleOrg/ExampleRepo", 123))
        assert store.record_task(_admit(plugin, task))


def test_requested_perspective_rechecks_active_users_and_reopens_same_head(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path)
    assert plugin.config is not None
    plugin.config = plugin.config.model_copy(update={"codenip_skill": tmp_path / "SKILL.md"})
    raw = _pr_payload("review_requested", "head-b") | {"requested_reviewer": {"login": "ada"}}
    event = parse_github_event("pull_request", "new-perspective", raw, agent_login="review-bot")
    task = _admit(plugin, plugin.event_to_task(event))
    assert not task.steer_key
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    _stub_github(
        monkeypatch,
        files=("a.py",),
        labels=[],
        user={"login": "author"},
        requested_reviewers=[
            {"login": "Lin"},
            {"login": "Ada"},
            {"login": "review-bot"},
            {"login": "author"},
            {"login": "ci", "type": "Bot"},
        ],
    )
    assert plugin._check_admission(event)[1] is None
    monkeypatch.setattr(module, "read_review_dashboard", lambda *args: {"data": {}})
    monkeypatch.setattr(
        module, "build_review_delta", lambda *args: {"previous_source": {"head_sha": "head-b"}, "open_findings": []}
    )
    prepared = plugin._prepare_review(task, (), None)
    assert prepared.metadata["reviewer_scope"]["requested"] == ["Ada", "Lin"]
    assert prepared.metadata["pull_request_author"] == "author"
    assert "Ada, Lin" in prepared.prompt and "unchanged head" in prepared.prompt
    assert "keep them private" not in prepared.prompt
    assert "codenip" not in prepared.prompt
    assert "without speaking for them" in prepared.developer_instructions
    assert "This range was reviewed" not in prepared.prompt
    assert prepared.metadata["review_from_sha"] == "base-a"
    context = AgentContext(
        context_key=task.context_key,
        thread_id="review",
        revision="head-b",
        session_worktree=tmp_path,
        workspace_key="repo",
    )
    resumed = plugin._prepare_review(task, (), context)
    assert resumed.prompt == "请跟进以下更新：\n完整审查范围：head-b 相对 main 的改动。\n新增审查人：Ada。"
    assert resumed.metadata["review_from_sha"] == "base-a"
    assert resumed.metadata["review_followup"]["required_subtasks"] == []
    _stub_github(monkeypatch, labels=[], requested_reviewers=[{"login": "Lin"}])
    assert plugin._check_admission(event)[1] == "review_request_withdrawn"
    assert plugin._prepare_review(task, (), None).action is TaskAction.IGNORED
    mixed = plugin._prepare_review(task, (_task(plugin, "synchronize", "head-b"),), None)
    assert mixed.action is TaskAction.RUN and "Lin" in mixed.prompt and "Ada" not in mixed.prompt


def test_steer_names_new_reviewers_without_recalling_memory(tmp_path, monkeypatch):
    from nyanpasu_memory.store import MemoryAccess, MemoryService

    plugin = _plugin(tmp_path)
    task = _task(plugin, "opened", "head-b")
    scope = {"repository": "ExampleOrg/ExampleRepo", "requested": ["Ada"]}
    active = task.model_copy(
        update={
            "memory": MemoryAccess(read_domains=("public",)),
            "metadata": {"reviewer_scope": scope, "memory_query": "checkpoint"},
        }
    )

    def request(login):
        trigger = ReviewTrigger(kind="reviewer_perspective", reviewer=login)
        return task.model_copy(update={"metadata": {"triggers": [trigger.model_dump()]}})

    profiles = Mock()
    monkeypatch.setattr(MemoryService, "reviewer_profiles", profiles)
    assert plugin._steer_review(active, (request("ada"),)) == ""
    profiles.assert_not_called()
    message = plugin._steer_review(active, (request("Ada"), request("Lin"), request("Mo")))
    assert "Lin, Mo" in message and "Ada" not in message
    profiles.assert_not_called()
    assert active.metadata["reviewer_scope"]["requested"] == ["Ada"]
