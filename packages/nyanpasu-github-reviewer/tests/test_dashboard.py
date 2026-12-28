from __future__ import annotations

import importlib
import json
import subprocess
from unittest.mock import Mock

import pytest
from gh_slate.codec import canonical_json_bytes
from gh_slate.patching import apply_data_patch
from jsonschema import validate

from nyanpasu.config import NyanpasuConfig
from nyanpasu.models import AgentTask, TaskAction
from nyanpasu_github_reviewer import dashboard
from nyanpasu_github_reviewer.dashboard import DashboardInput
from nyanpasu_github_reviewer.models import (
    GitHubReviewerConfig,
    PullRequestRef,
    RepoSettings,
)
from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

REPO = "redai-studio/Relax"
BASE = "a" * 40
HEAD = "b" * 40


def config_for(repo, **kwargs):
    return GitHubReviewerConfig(repos={REPO: RepoSettings(local_path=repo)}, **kwargs)


def board_task():
    pr = PullRequestRef(
        repo=REPO,
        number=1,
        url=f"https://github.com/{REPO}/pull/1",
        base_ref="main",
        head_ref="test",
        head_sha=HEAD,
        base_sha=BASE,
        state="open",
        draft=False,
    )
    source = {"merge_base_sha": BASE, "head_sha": HEAD, "base_ref": "main", "inventory_id": "0" * 64}
    task = AgentTask(
        task_id="test",
        action=TaskAction.RUN,
        context_key="test",
        prompt="review",
        execution=NyanpasuConfig().resolve_execution(),
        metadata={
            "pull_request": pr.model_dump(mode="json"),
            "review_inventory": source,
        },
    )
    return task, source


def apply_patch(data, patch):
    return json.loads(canonical_json_bytes(apply_data_patch(data, patch)))


@pytest.mark.parametrize(
    "payload",
    [
        {"revision": 2, "data": {}},
        {"data": {}, "inventory_id": "x", "revision": 2, "changes": {}},
        {"inventory_id": "x", "changes": {}},
        {"revision": 2, "changes": {}},
        {"revision": 2, "inventory_id": "x", "patch": []},
        {"revision": True, "inventory_id": "x", "changes": {}},
    ],
)
def test_dashboard_requires_a_single_update_contract(payload):
    with pytest.raises(ValueError):
        DashboardInput.model_validate(payload)


@pytest.mark.parametrize("with_tests", [False, True])
def test_review_update_retires_only_the_legacy_production_section(with_tests):
    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    audit = board["simplification"]
    audit["production"] = {
        "status": "recommended",
        "summary": "删除重复缓存。",
        "entries": [dict(audit["tests"]["entries"][0], decision="remove")],
    }
    if not with_tests:
        del audit["tests"]
    source = board["source"]
    request = DashboardInput(
        revision=6, inventory_id=source["inventory_id"], changes={"findings": {"F1": {"status": "resolved"}}}
    )
    fields = dashboard.board_fields(request, source, board)
    result = apply_patch(board, dashboard.board_patch(board, fields))
    validate(result, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))

    assert result["findings"]["F1"] == {**board["findings"]["F1"], "status": "resolved"}
    if with_tests:
        assert result["simplification"] == {"tests": audit["tests"]}
    else:
        assert "simplification" not in result


@pytest.mark.anyio
async def test_review_dashboard_previews_and_publishes_one_patch(tmp_path, monkeypatch):
    config = config_for(tmp_path)
    plugin = GitHubReviewerPlugin(config)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, source = board_task()
    tool = next(tool for tool in plugin.task_control_tools() if tool.name == "review-dashboard")
    assert tool.available(task)
    assert not tool.available(task.model_copy(update={"spawned_by_task_id": "parent"}))
    assert not tool.available(task.model_copy(update={"metadata": {**task.metadata, "ci_snapshot": {}}}))

    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    board["findings"]["a/b~c"] = dict(board["findings"]["F1"], url="https://example.org/other")
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 6, "data": board})
    verify = Mock()
    monkeypatch.setattr(plugin, "_verify_review", verify)
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"action":"updated","revision":7}', ""))
    monkeypatch.setattr(dashboard, "_slate", slate)
    update = {
        "inventory_id": source["inventory_id"],
        "revision": 6,
        "changes": {
            "findings": {
                "a/b~c": {"status": "resolved"},
                "F3": dict(board["findings"]["F1"], url="https://example.org/new"),
            },
            "review_focus": {"similar_prs": None, "architecture_diagram": None},
            "simplification": None,
            "ci": None,
        },
    }
    preview = await tool.invoke(task, {**update, "preview": True})
    assert preview["published"] is False and "data" not in preview
    verify.assert_not_called()
    assert await tool.invoke(task, update) == {"action": "updated", "revision": 7}
    verify.assert_called_once_with(task)
    dry, live = slate.call_args_list
    assert dry.args == (*live.args, "--dry-run", "--diff")
    assert "--data" not in live.args and "--patch" in live.args and live.args[-2:] == ("--if-revision", "6")
    assert dry.kwargs == live.kwargs
    patch = json.loads(live.kwargs["input_text"])
    assert {"op": "add", "path": "/findings/a~1b~0c/status", "value": "resolved"} in patch
    result = apply_patch(board, patch)
    validate(result, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    assert result["source"] == source
    assert result["disclosure"] == "Powered by Nyanpasu with codex CLI default, please check the suggestions carefully."
    assert result["findings"] == {
        **board["findings"],
        "a/b~c": {**board["findings"]["a/b~c"], "status": "resolved"},
        "F3": update["changes"]["findings"]["F3"],
    }
    focus = result["review_focus"]
    assert focus["similar_prs"] is None and "architecture_diagram" not in focus
    assert focus["interfaces"] == board["review_focus"]["interfaces"]
    assert "ci" not in result and "simplification" not in result


def test_read_only_update_requests_portable_preview_without_publication(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, dry_run=True))
    task, source = board_task()
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 3, "data": {"source": source}})
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"data":{"summary":"new"}}', ""))
    monkeypatch.setattr(dashboard, "_slate", slate)
    update = DashboardInput(revision=3, inventory_id=source["inventory_id"], changes={"summary": "new"})
    assert plugin._review_dashboard(task, update) == {
        "published": False,
        "data": {"summary": "new"},
    }
    assert slate.call_args.args[-2:] == ("--dry-run", "--full")


def test_dashboard_rejects_stale_or_destructive_changes_before_publication(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, source = board_task()
    board = {"findings": {"F1": {"url": "https://example.org/old"}}}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 3, "data": board})
    forbidden = Mock(side_effect=AssertionError("unexpected render or write"))
    monkeypatch.setattr(module, "apply_board", forbidden)
    base = {
        "revision": 3,
        "inventory_id": source["inventory_id"],
        "changes": {},
    }
    for invalid, message in [
        ({"revision": 2}, "revision"),
        ({"inventory_id": "old"}, "inventory_id"),
        ({"changes": {"source": {}}}, "source"),
        ({"changes": {"findings": {"F1": None}}}, "finding"),
        ({"changes": {"findings": {"F1": {"url": "https://example.org/new"}}}}, "discussion"),
        ({"changes": {"review_focus": {"architecture_projections": {}}}}, "review_focus"),
    ]:
        with pytest.raises(ValueError, match=message):
            plugin._review_dashboard(task, DashboardInput.model_validate(base | invalid))
    forbidden.assert_not_called()


def test_create_fills_pinned_source_and_current_disclosure(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path))
    task, _ = board_task()
    request = DashboardInput(data={"summary": "Initial review", "disclosure": "stale"}, preview=True)
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"size_bytes":{"visible":42}}', ""))
    monkeypatch.setattr(dashboard, "_slate", slate)
    result = plugin._review_dashboard(task, request)
    assert not result["published"] and result["size_bytes"]["visible"] == 42
    args, kwargs = slate.call_args
    assert args[-6:] == ("--mode", "create", "--data", "-", "--dry-run", "--diff")
    assert json.loads(kwargs["input_text"]) == {
        "summary": "Initial review",
        "findings": {},
        "source": task.metadata["review_inventory"],
        "disclosure": "Powered by Nyanpasu with codex CLI default, please check the suggestions carefully.",
    }
    with pytest.raises(ValueError, match="source"):
        plugin._review_dashboard(task, DashboardInput(data={"source": {}}, preview=True))


def test_dashboard_read_only_does_not_publish(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, _ = board_task()
    existing = {"revision": 3, "data": {"summary": "prior"}, "url": "https://example.org/slate"}
    read = Mock(side_effect=[None, existing, ValueError("visible drift")])
    monkeypatch.setattr(module, "read_review_dashboard", read)
    monkeypatch.setattr(module, "apply_board", Mock(side_effect=AssertionError("unexpected write")))
    assert plugin._review_dashboard(task, DashboardInput()) == {"dashboard": None}
    assert plugin._review_dashboard(task, DashboardInput()) == {"dashboard": existing}
    with pytest.raises(ValueError, match="visible drift"):
        plugin._review_dashboard(task, DashboardInput())


def test_finishing_review_removes_stale_progress_and_keeps_discussions():
    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    source = board["source"]
    request = DashboardInput(
        revision=6, inventory_id=source["inventory_id"], changes={"status": "comment", "summary": "补充了一处建议。"}
    )
    fields = dashboard.board_fields(request, source, board)
    result = apply_patch(board, dashboard.board_patch(board, fields))
    validate(result, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    assert "stages" not in result
    assert result["findings"] == board["findings"]
    assert result["ci"] == board["ci"]


@pytest.mark.parametrize("kind", ["class", "method", "function", "functions", "python"])
def test_dashboard_groups_reported_symbols_under_public_api(kind):
    source = json.loads((TEMPLATES_DIR / "review.example.json").read_text())["source"]
    entry = {"change": "优先读取框内答案。", "url": "https://example.org/mopd.py"}
    existing = {"MetricsClient.__init__": {"change": "新增可选参数。", "url": "https://example.org/client.py"}}
    data = {"review_focus": {"interfaces": {"api": existing, kind: {"get_mopd_reward": entry}}}}
    fields = dashboard.board_fields(DashboardInput(data=data), source, {})
    assert fields["review_focus"]["interfaces"] == {"api": {**existing, "get_mopd_reward": entry}}


@pytest.mark.parametrize("state", ["pending", "running", "incomplete"])
def test_terminal_board_does_not_hide_outstanding_work(state):
    progress = {"correctness": {"status": state, "summary": "核对调用路径。"}}
    data = {"status": "approved", "summary": "已检查。", "stages": progress}
    with pytest.raises(ValueError, match="incomplete"):
        dashboard.board_fields(DashboardInput(data=data), {}, {})
    progress["correctness"]["status"] = "completed"
    fields = dashboard.board_fields(DashboardInput(data=data), {}, {})
    assert "stages" not in fields
    data["status"] = "reviewing"
    assert dashboard.board_fields(DashboardInput(data=data), {}, {})["stages"] == progress


@pytest.mark.parametrize("interfaces", [["old entry"], {"api": ["call"]}, {"api": {"call": "text"}}])
def test_dashboard_rejects_malformed_interfaces(interfaces):
    with pytest.raises(ValueError, match="review_focus.interfaces"):
        dashboard.board_fields(DashboardInput(data={"review_focus": {"interfaces": interfaces}}), {}, {})


def test_update_removes_legacy_images_and_generated_entries_only():
    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    original = board["review_focus"]
    old = {
        **board,
        "review_focus": {
            **original,
            "architecture_projections": {"graph": {"summary": "Old diagram", "image": "old.png"}},
            "interfaces": {
                **original["interfaces"],
                "cli": {
                    **original["interfaces"]["cli"],
                    "--legacy": {"projection": "cli", "change": "Old", "url": "https://example.org/old"},
                },
            },
        },
    }
    source = board["source"]
    request = DashboardInput(revision=3, inventory_id=source["inventory_id"], changes={"summary": "Updated"})
    patch = dashboard.board_patch(old, dashboard.board_fields(request, source, old))
    result = apply_patch(old, patch)
    assert result == {**board, "summary": "Updated"}
    validate(result, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))


def test_read_only_mermaid_preview_is_self_contained(tmp_path):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, dry_run=True))
    task, _ = board_task()
    focus = {"architecture_diagram": "flowchart LR\nWatcher --> Store"}
    request = DashboardInput(data={"status": "approved", "summary": "Reload settings.", "review_focus": focus})
    preview = plugin._review_dashboard(task, request)
    assert preview["published"] is False
    assert preview["data"]["review_focus"] == focus
    validate(preview["data"], json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))


def test_clear_optional_focus_without_placeholders():
    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    source = board["source"]
    diagram = {"architecture_diagram": "flowchart LR\nWatcher --> Store"}
    board["review_focus"] = {**diagram, "interfaces": board["review_focus"]["interfaces"]}

    def update(previous, changes):
        request = DashboardInput(revision=3, inventory_id=source["inventory_id"], changes={"review_focus": changes})
        fields = dashboard.board_fields(request, source, previous)
        return apply_patch(previous, dashboard.board_patch(previous, fields))

    without_interfaces = update(board, {"interfaces": None})
    assert without_interfaces == {**board, "review_focus": diagram}
    bare = update(without_interfaces, {"architecture_diagram": None})
    assert "review_focus" not in bare
    assert update(board, None) == bare
    assert update(bare, {**diagram, "interfaces": None}) == without_interfaces
