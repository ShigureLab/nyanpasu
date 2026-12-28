from __future__ import annotations

import ast
import base64
import hashlib
import importlib
import json
import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
from gh_slate.codec import canonical_json_bytes
from gh_slate.patching import apply_data_patch
from jsonschema import validate
from nyanpasu_github.gh import GitHubCommandError

from nyanpasu.config import NyanpasuConfig
from nyanpasu.control_tools import EmptyInput
from nyanpasu.models import AgentTask, TaskAction
from nyanpasu_github_reviewer import projection_dashboard, projection_runner, python_graph
from nyanpasu_github_reviewer.models import (
    GitHubReviewerConfig,
    Projection,
    ProjectionAssets,
    PullRequestRef,
    RepoProjections,
)
from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin
from nyanpasu_github_reviewer.projection_dashboard import ProjectionBoardInput
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/relax"
REPO = "redai-studio/Relax"
BASE = "a" * 40
HEAD = "b" * 40


def config_for(repo, trusted, **kwargs):
    raw = tomllib.loads((EXAMPLE / "reviewer.toml").read_text())["plugins"]["settings"]["github_reviewer"]
    raw["repos"][REPO].update(local_path=repo, github_remote=str(repo))
    raw["repos"][REPO]["projections"]["definitions"] = trusted
    return GitHubReviewerConfig.model_validate(raw | kwargs)


def test_static_registrations(monkeypatch):
    monkeypatch.setitem(sys.modules, "projections", Mock())
    extract = runpy.run_path(str(EXAMPLE / ".github/projections/declarations/extract.py"))
    direct = 'parser.add_argument("--rate", type=int, default=2, required=True, choices=[1, 2])'
    helper = direct.replace("parser.add_argument(", "reset_arg(parser, ")
    assert extract["cli"](ast.parse(direct)) == extract["cli"](ast.parse(helper))
    wrapped = "def interval(parser, name):\n    reset_arg(parser, name, type=int, default=2)\n"
    assert extract["cli"](ast.parse(wrapped + 'interval(parser, "--rate")'))["--rate"][0] == {
        "type": "int",
        "default": 2,
    }
    aliases = direct.replace('"--rate"', '"-r", "--rate"') + '\nreset_arg(parser, "--rate", default=4, type=str)'
    assert extract["cli"](ast.parse(aliases))["--rate"][0] == {
        "aliases": ["-r"],
        "choices": [1, 2],
        "default": 4,
        "required": True,
        "type": "int",
    }


def test_asset_retries_reuse_an_immutable_commit(tmp_path, monkeypatch):
    image = tmp_path / "animation.png"
    image.write_bytes(b"sample")
    settings = ProjectionAssets(repository="example/assets", branch="media")
    inventory = {"merge_base_sha": BASE, "head_sha": HEAD}
    monkeypatch.setattr(projection_dashboard, "resolve_branch_sha", Mock(return_value="c" * 40))
    writes = []

    def api(args, **kwargs):
        if "PUT" in args:
            payload = json.loads(Path(args[-1]).read_text())
            assert payload["branch"] == settings.branch
            assert base64.b64decode(payload["content"]) == image.read_bytes()
            writes.append(args)
            return {"commit": {"sha": "d" * 40}}
        if "commits?" in args[1]:
            return [{"sha": "d" * 40}]
        if not writes:
            raise GitHubCommandError(args, 1, "", "gh: Not Found (HTTP 404)")
        return {"sha": hashlib.sha1(b"blob 6\0sample").hexdigest()}

    monkeypatch.setattr(projection_dashboard, "gh_json", api)
    args = settings, REPO, inventory, "graph", image, {}
    url = projection_dashboard.publish_image(*args)
    assert url.startswith(
        f"https://raw.githubusercontent.com/example/assets/{'d' * 40}/projections/{REPO}/{BASE}..{HEAD}/"
    )
    assert url == projection_dashboard.publish_image(*args) and len(writes) == 1


def board_task(results, **kwargs):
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
            "review_projections": results,
        },
    )
    return task, ProjectionBoardInput(data={"source": source}, **kwargs)


def apply_patch(data, patch):
    return json.loads(canonical_json_bytes(apply_data_patch(data, patch)))


def graph_task(tmp_path):
    result = {
        "section": "architecture",
        "status": "changed",
        "comparison": str(tmp_path / "comparison.json"),
        "candidates": {"graph": {"diagram": "comparison.json", "summary": "Edge changed"}},
    }
    (tmp_path / "comparison.png").write_bytes(b"cached")
    return board_task({"graph": result}, summaries={"graph": "Edge changed"})


@pytest.mark.parametrize("interfaces", [["old entry"], {"api": ["call"]}, {"api": {"call": "text"}}])
def test_projected_board_rejects_malformed_interfaces_before_render(tmp_path, monkeypatch, interfaces):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    render = Mock(side_effect=AssertionError("unexpected render"))
    monkeypatch.setattr(importlib.import_module("nyanpasu_github_reviewer.plugin"), "render_diagram", render)
    task, request = graph_task(tmp_path)
    request.data["review_focus"] = {"interfaces": interfaces}
    with pytest.raises(ValueError, match="review_focus.interfaces"):
        plugin._projection_board(task, request)
    render.assert_not_called()


def test_agent_selects_only_relevant_components_on_each_apply(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    render = Mock(return_value=tmp_path / "selected.png")
    upload = Mock(return_value="https://example.com/selected.png")
    slate = Mock(return_value={"action": "created", "revision": 1})
    monkeypatch.setattr(module, "render_diagram", render)
    monkeypatch.setattr(module, "publish_attachment", upload)
    monkeypatch.setattr(module, "apply_board", slate)
    monkeypatch.setattr(plugin, "_verify_review", Mock(return_value={}))
    task, request = board_task(
        {
            "python-calls": {
                "section": "architecture",
                "status": "changed",
                "comparison": str(tmp_path / "comparison.json"),
                "candidates": {
                    "selected": {"summary": "Moved", "diagram": "selected.json"},
                    "unrelated": {"summary": "Other change", "diagram": "other.json"},
                    "single": {"summary": "Helper added"},
                },
            },
            "cli": {"section": "cli", "status": "changed", "entries": {"--flag": {"change": "Added"}}},
        }
    )
    with pytest.raises(ValueError, match="unknown architecture candidates"):
        plugin._projection_board(task, request.model_copy(update={"summaries": {"selected": "One", "stale": "Two"}}))
    with pytest.raises(ValueError):
        ProjectionBoardInput(data=request.data, summaries={"selected": " "})
    slate.assert_not_called()
    plugin._projection_board(task, request)
    focus = slate.call_args.args[-1]["review_focus"]
    assert not focus["architecture_projections"]
    assert "--flag" in focus["interfaces"]["cli"]
    render.assert_not_called()
    upload.assert_not_called()

    notes = {"selected": "Check ownership after the move.", "single": "One new helper."}
    selected = request.model_copy(update={"summaries": notes})
    plugin._projection_board(task, selected)
    render.assert_called_once_with(tmp_path / "selected.json")
    upload.assert_called_once()
    board = slate.call_args.args[-1]
    assert board["review_focus"]["architecture_projections"] == {
        "selected": {"summary": notes["selected"], "image": upload.return_value},
        "single": {"summary": notes["single"]},
    }
    board["review_focus"]["architecture"] = ["Manual"]
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 3, "data": board})
    cleared = plugin._projection_board(
        task, ProjectionBoardInput(revision=3, inventory_id=board["source"]["inventory_id"], changes={}, preview=True)
    )
    assert cleared["preview_assets"] == {}
    assert slate.call_args.kwargs["preview"]
    updated = apply_patch(board, slate.call_args.args[-1])
    assert updated["review_focus"] == {**focus, "architecture": ["Manual"]}
    assert render.call_count == upload.call_count == 1


def test_selected_render_failure_keeps_text_and_can_retry(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions", dry_run=True))
    task, request = graph_task(tmp_path)
    (tmp_path / "comparison.png").unlink()

    def render(checkout, comparison, output, **kwargs):
        output.write_bytes(b"partial")
        raise ValueError("browser unavailable")

    monkeypatch.setattr(projection_runner, "_render", render)
    preview = plugin._projection_board(task, request)
    assert preview["attachment_warnings"] == {"graph": "browser unavailable"}
    assert preview["data"]["review_focus"]["architecture_projections"]["graph"] == {"summary": "Edge changed"}
    assert not preview["preview_assets"] and not (tmp_path / "comparison.png").exists()
    monkeypatch.setattr(projection_runner, "_render", lambda *args, **kwargs: args[2].write_bytes(b"complete"))
    assert plugin._projection_board(task, request)["preview_assets"] == {"graph.png": str(tmp_path / "comparison.png")}


@pytest.mark.parametrize("mode", [{"dry_run": True}, {"post_reviews": False}])
def test_read_only_projected_dashboard_has_portable_preview_and_no_writes(tmp_path, monkeypatch, mode):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions", **mode))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    forbidden = Mock(side_effect=AssertionError("unexpected external write"))
    monkeypatch.setattr(module, "publish_attachment", forbidden)
    monkeypatch.setattr(module, "apply_board", forbidden)
    task, request = graph_task(tmp_path)
    result = plugin._projection_board(task, request)
    assert not result["published"] and result["preview_assets"] == {"graph.png": str(tmp_path / "comparison.png")}
    assert result["data"]["review_focus"]["architecture_projections"]["graph"]["image"] == "graph.png"
    forbidden.assert_not_called()


def test_verified_publication_rechecks_after_upload(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    verify = Mock(side_effect=[{}, ValueError("review range changed")])
    monkeypatch.setattr(plugin, "_verify_review", verify)
    monkeypatch.setattr(module, "publish_attachment", Mock(return_value="https://example.com/image.png"))
    slate = Mock()
    monkeypatch.setattr(module, "apply_board", slate)
    task, request = graph_task(tmp_path)
    with pytest.raises(ValueError, match="range changed"):
        plugin._projection_board(task, request)
    slate.assert_not_called()
    assert verify.call_count == 2


def test_publish_projected_board_uses_observed_slate_revision(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(plugin, "_verify_review", Mock(return_value={}))
    url = "https://github.com/user-attachments/assets/003c187e-6490-459e-81b7-21993500ac5a"
    monkeypatch.setattr(module, "publish_attachment", Mock(return_value=url))
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"action":"updated","revision":13}', ""))
    monkeypatch.setattr(projection_dashboard, "_slate", slate)
    task, request = graph_task(tmp_path)
    board = request.data
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 12, "data": board})
    update = ProjectionBoardInput(
        revision=12, inventory_id=board["source"]["inventory_id"], changes={}, summaries=request.summaries
    )
    assert plugin._projection_board(task, update) == {"action": "updated", "revision": 13}
    args, kwargs = slate.call_args
    assert args[2] == "apply" and args[-4:] == ("--mode", "update", "--if-revision", "12")
    assert "--patch" in args and "--data" not in args
    updated = apply_patch(board, json.loads(kwargs["input_text"]))
    assert updated["review_focus"]["architecture_projections"]["graph"]["image"] == url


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
        ProjectionBoardInput.model_validate(payload)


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
    request = ProjectionBoardInput(
        revision=6, inventory_id=source["inventory_id"], changes={"findings": {"F1": {"status": "resolved"}}}
    )
    fields = projection_dashboard.board_fields(request, source, board, {})
    result = apply_patch(board, projection_dashboard.board_patch(board, fields))
    validate(result, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))

    assert result["findings"]["F1"] == {**board["findings"]["F1"], "status": "resolved"}
    if with_tests:
        assert result["simplification"] == {"tests": audit["tests"]}
    else:
        assert "simplification" not in result


@pytest.mark.anyio
async def test_review_dashboard_without_projections_previews_and_publishes_one_patch(tmp_path, monkeypatch):
    config = config_for(tmp_path, tmp_path / "definitions")
    config.repos[REPO] = config.repos[REPO].model_copy(update={"projections": None})
    plugin = GitHubReviewerPlugin(config)
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, create = board_task({})
    del task.metadata["review_projections"]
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
    monkeypatch.setattr(projection_dashboard, "_slate", slate)
    update = {
        "inventory_id": create.data["source"]["inventory_id"],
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
    assert result["source"] == create.data["source"]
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
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions", dry_run=True))
    task, create = board_task({})
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 3, "data": create.data})
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"data":{"summary":"new"}}', ""))
    monkeypatch.setattr(projection_dashboard, "_slate", slate)
    update = ProjectionBoardInput(
        revision=3, inventory_id=create.data["source"]["inventory_id"], changes={"summary": "new"}
    )
    assert plugin._projection_board(task, update) == {
        "published": False,
        "preview_assets": {},
        "data": {"summary": "new"},
    }
    assert slate.call_args.args[-2:] == ("--dry-run", "--full")


def test_dashboard_rejects_stale_or_destructive_changes_before_upload(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, create = graph_task(tmp_path)
    board = {"findings": {"F1": {"url": "https://example.org/old"}}}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"revision": 3, "data": board})
    forbidden = Mock(side_effect=AssertionError("unexpected render or write"))
    for name in ("render_diagram", "publish_attachment", "apply_board"):
        monkeypatch.setattr(module, name, forbidden)
    base = {
        "revision": 3,
        "inventory_id": create.data["source"]["inventory_id"],
        "summaries": create.summaries,
        "changes": {},
    }
    for invalid, message in [
        ({"revision": 2}, "revision"),
        ({"inventory_id": "old"}, "inventory_id"),
        ({"changes": {"source": {}}}, "source"),
        ({"changes": {"findings": {"F1": None}}}, "finding"),
        ({"changes": {"findings": {"F1": {"url": "https://example.org/new"}}}}, "discussion"),
        ({"changes": {"review_focus": {"architecture_projections": {}}}}, "summaries"),
    ]:
        with pytest.raises(ValueError, match=message):
            plugin._projection_board(task, ProjectionBoardInput.model_validate(base | invalid))
    forbidden.assert_not_called()


def test_create_fills_pinned_source_and_current_disclosure(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    task, _ = board_task({})
    request = ProjectionBoardInput(data={"summary": "Initial review", "disclosure": "stale"}, preview=True)
    slate = Mock(return_value=subprocess.CompletedProcess([], 0, '{"size_bytes":{"visible":42}}', ""))
    monkeypatch.setattr(projection_dashboard, "_slate", slate)
    result = plugin._projection_board(task, request)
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
        plugin._projection_board(task, ProjectionBoardInput(data={"source": {}}, preview=True))


def test_attachment_publication_reuses_url_for_same_render_and_target(tmp_path, monkeypatch):
    url = "https://github.com/user-attachments/assets/e088409f-7c00-4216-9ada-688212433295"
    image = tmp_path / "animation.png"
    image.write_bytes(b"image")
    repo = {"id": 10, "permissions": {"push": True}, "archived": False, "disabled": False}
    api = Mock(side_effect=[repo, {"url": url}, repo, dict(repo, id=20), {"url": url}])
    monkeypatch.setattr(projection_dashboard, "gh_json", api)
    env = {"GH_TOKEN": "example-api"}
    task, _ = board_task({})
    pr = PullRequestRef.model_validate(task.metadata["pull_request"])
    for _ in range(3):
        assert projection_dashboard.publish_attachment(pr, image, env, None) == url
    uploads = [c for c in api.call_args_list if "POST" in c.args[0]]
    assert len(uploads) == 2
    for call, target in zip(uploads, [10, 20], strict=True):
        args = call.args[0]
        assert "https://uploads.github.com/user-attachments/assets" in args
        assert args[args.index("--input") + 1] == str(image)
        assert f"repository_id={target}" in args and "content_type=image/png" in args
        assert call.kwargs["env"] == env | {"GH_HOST": "github.com"}
    schema = json.loads((TEMPLATES_DIR / "review.schema.json").read_text())
    validate(
        {"summary": "changed", "image": url},
        schema["properties"]["review_focus"]["properties"]["architecture_projections"]["additionalProperties"],
    )


@pytest.mark.parametrize(
    ("parent_id", "is_nested", "visibility", "restricted", "expected"),
    [
        (42, False, "PUBLIC", None, 12),
        (80, True, "PUBLIC", None, 12),
        (80, False, "PUBLIC", None, 11),
        (42, False, "PRIVATE", "team/renamed-fork", 12),
        (42, False, "PRIVATE", "bot/notes", 11),
    ],
)
def test_attachment_fork_before_owned_repo_across_pages(
    monkeypatch, parent_id, is_nested, visibility, restricted, expected
):
    target = {"id": 42, "visibility": visibility.lower(), "permissions": {"push": False}}
    details = {
        "databaseId": 11,
        "viewerPermission": "ADMIN",
        "visibility": visibility,
        "isArchived": False,
        "isDisabled": False,
    }
    owned = dict(details, nameWithOwner="bot/notes", owner={"login": "bot"}, parent=None)
    fork = dict(
        details,
        databaseId=12,
        nameWithOwner="team/renamed-fork",
        owner={"login": "team"},
        parent={"databaseId": parent_id, "isFork": is_nested},
    )
    excluded = [
        dict(owned, visibility="INTERNAL"),
        dict(owned, isArchived=True),
        dict(fork, isDisabled=True),
        dict(fork, viewerPermission="MODERATE"),
    ]
    pages = [
        {"data": {"viewer": {"login": "bot", "repositories": {"nodes": nodes}}}}
        for nodes in (excluded + [owned], [fork])
    ]
    api = Mock(side_effect=[target, pages, {"source": {"id": 42}}])
    monkeypatch.setattr(projection_dashboard, "gh_json", api)
    assert projection_dashboard._attachment_repository(REPO, {}, restricted) == expected
    assert "--paginate" in api.call_args_list[1].args[0]


def test_private_attachment_requires_matching_fallback_audience(monkeypatch):
    api = Mock(return_value={"id": 42, "visibility": "private", "permissions": {"push": False}})
    monkeypatch.setattr(projection_dashboard, "gh_json", api)
    with pytest.raises(ValueError, match="restricted_fallback"):
        projection_dashboard._attachment_repository(REPO, {}, None)
    api.assert_called_once()


def test_no_writable_destination_keeps_summary_and_reports_failure(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    api = Mock(side_effect=[{"id": 42, "visibility": "public", "permissions": {"push": False}}, []])
    monkeypatch.setattr(projection_dashboard, "gh_json", api)
    monkeypatch.setattr(plugin, "_verify_review", Mock(return_value={}))
    slate = Mock(return_value={"action": "created", "revision": 1})
    monkeypatch.setattr(module, "apply_board", slate)
    task, request = graph_task(tmp_path)
    assert "graph" in plugin._projection_board(task, request)["attachment_warnings"]
    assert slate.call_args.args[-1]["review_focus"]["architecture_projections"] == {
        "graph": {"summary": "Edge changed"}
    }
    assert not list(tmp_path.glob("*.url"))


def test_interface_field_deltas_preserve_json_types():
    assert projection_runner._field_changes({"default": False}, {"default": 0}) == "default false → 0"
    assert projection_runner._field_changes({}, {"propagate": True}) == "propagate 未声明 → true"


@pytest.fixture
def history(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.org")
    git("config", "user.name", "test")

    def commit(message):
        git("add", ".")
        git("commit", "-m", message)
        return git("rev-parse", "HEAD")

    def write(path, source):
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source)

    return repo, git, commit, write


def test_python_graphs_resolve_internal_references_without_importing_source(history):
    repo, _, _, write = history
    write("src/app/__init__.py", "")
    write("src/app/domain/__init__.py", "")
    write("src/app/domain/models.py", "class Base: pass\ndef run(): pass\n")
    write("src/app/domain/local.py", "def helper(): pass")
    write("src/app/domain/logging.py", "def log(): pass")
    write("src/app/ui/peer.py", "async def peer(): pass")
    write(
        "src/app/ui/check.py",
        """
from typing import TYPE_CHECKING
from ..domain.models import Base as Parent, run as execute
from ..domain import logging
from .peer import peer
import app.domain.models
import third_party

if TYPE_CHECKING:
    from ..domain.local import helper

class View(Parent[int]):
    async def run(self):
        execute()
        execute()
        await peer()
        self.unknown()
        logging.log()

def delegated(execute):
    execute()

def rebound():
    execute = third_party.run
    execute()

def local_import():
    from ..domain import models as m
    m.run()

def qualified():
    app.domain.models.run()

raise RuntimeError("PR code must never execute")
""",
    )
    files = [path.relative_to(repo).as_posix() for path in repo.rglob("*.py")]
    inputs = {"roots": ["src"], "paths": ["src/*.py"], "ignore": ["app.domain.logging"]}
    _, imports = python_graph.extract(repo, files, graph="python-imports", **inputs)
    assert set(imports) == {"imports:app.ui.check->app.domain.models"}
    nodes, calls = python_graph.extract(repo, files, graph="python-calls", **inputs)
    assert set(calls) == {
        "inherits:app.ui.check.View->app.domain.models.Base",
        "calls:app.ui.check.View.run->app.domain.models.run",
        "calls:app.ui.check.View.run->app.ui.peer.peer",
        "calls:app.ui.check.local_import->app.domain.models.run",
        "calls:app.ui.check.qualified->app.domain.models.run",
    }
    assert nodes["app.domain.models.run"]["evidence"][0]["location"]["line"] == 2
    assert calls["calls:app.ui.check.View.run->app.domain.models.run"]["evidence"][0]["location"]["line"] == 14


def test_python_candidates_group_fan_in_and_bound_diagram_size(tmp_path, monkeypatch):
    def document(links):
        edges = [{"id": f"{a}->{b}", "from": a, "to": b, "kind": "calls"} for a, b in links]
        nodes = [{"id": name, "kind": "module"} for name in sorted({item for pair in links for item in pair})]
        unchanged = {"id": "shared->other", "from": "shared", "to": "other", "kind": "calls"}
        return {
            "before": {"extraction": {"entities": nodes, "relationships": [unchanged]}},
            "after": {"extraction": {"entities": nodes, "relationships": [unchanged, *edges]}},
            "comparison": {
                "changes": [
                    {"collection": "relationships", "status": "added", "before": [], "after": [e["id"]]} for e in edges
                ]
            },
        }

    def compare(args, checkout):
        after = json.loads(Path(args[args.index("--after-extraction") + 1]).read_text())
        assert {node["id"] for node in after["entities"]} == {"a", "b", "shared"}
        assert {edge["to"] for edge in after["relationships"]} == {"shared"}
        return "{}"

    monkeypatch.setattr(projection_runner, "_run", compare)
    links = [
        ("a", "shared"),
        ("b", "shared"),
        ("other", "helper"),
        *((f"caller{i}", "large") for i in range(8)),
        *((f"a{i}", f"b{j}") for i in range(3) for j in range(4)),
    ]
    checkout = tmp_path / "repo"
    result = projection_runner._python_candidates(checkout, "python-calls", document(links), tmp_path)
    assert result["changes"] == len(links)
    groups = result["candidates"]
    assert len(groups) == 4
    (diagram,) = [key for key, item in groups.items() if "diagram" in item]
    assert "2 个调用方新增了对 shared 的调用" in groups[diagram]["summary"]
    # The same component is selectable after another group changes or the input order changes.
    updated = projection_runner._python_candidates(
        checkout, "python-calls", document(links[::-1] + [("c", "d")]), tmp_path
    )
    assert updated["candidates"][diagram] == groups[diagram]


@pytest.mark.skipif(not shutil.which("projections"), reason="requires Projections CLI 0.4.0 on PATH")
def test_packaged_graphs_follow_pinned_python_dependencies(history, tmp_path, monkeypatch):
    repo, _, commit, write = history
    write("src/app/model.py", "def load(): pass\n")
    source = "from app.model import load\ndef handler(): load()\n"
    write("src/web/page.py", source)
    write("src/other/irrelevant.py", "from app.model import load\nload()\n")
    base = commit("base")
    write(".github/projections/python-calls.json", "invalid definition from PR")
    write("src/app/service.py", "def read(): pass\n")
    changed = "from app.service import read\ndef handler(): read()\n"
    write("src/web/page.py", changed)
    head = commit("change dependency")
    write("src/web/page.py", "invalid local contents!")
    config = NyanpasuConfig(state_dir=tmp_path)
    settings = RepoProjections.model_validate(
        {
            "python_roots": ["src"],
            "enabled": [
                {"id": name, "section": "architecture", "paths": ["src/*.py"]}
                for name in ("python-imports", "python-calls")
            ],
        }
    )
    previews = []

    def render(checkout, comparison, output, *, python_graph):
        assert python_graph
        previews.append(json.loads(comparison.read_bytes()))
        output.write_bytes(b"preview")

    monkeypatch.setattr(projection_runner, "_render", render)

    def compare(sha, options=settings):
        inventory = {"merge_base_sha": base, "head_sha": sha, "files": [{"path": "src/web/page.py"}]}
        return projection_runner.compare_projections(options, REPO, repo, inventory, config)

    results = compare(head)
    assert {r["status"] for r in results.values()} == {"changed"}, results
    assert results["python-imports"]["changes"] == 2
    candidate = next(iter(results["python-calls"]["candidates"].values()))
    assert "app.service.read" in candidate["summary"]
    assert compare(head) == results
    assert not previews
    for result in results.values():
        (item,) = result["candidates"].values()
        path = Path(result["comparison"]).with_name(item["diagram"])
        assert projection_runner.render_diagram(path).read_bytes() == b"preview"
        assert projection_runner.render_diagram(path).read_bytes() == b"preview"
    assert len(previews) == 2
    for graph, expected in zip(
        previews,
        [
            {"imports:web.page->app.model", "imports:web.page->app.service"},
            {"calls:web.page.handler->app.model.load", "calls:web.page.handler->app.service.read"},
        ],
        strict=True,
    ):
        assert {c["id"] for c in graph["comparison"]["changes"] if c["collection"] == "relationships"} == expected
        assert all("irrelevant" not in node["id"] for node in graph["before"]["extraction"]["entities"])
    ignored = settings.model_copy(update={"python_ignore": ("app.*",)})
    assert {r["status"] for r in compare(head, ignored).values()} == {"empty"}
    write("src/web/page.py", source.replace("load()", "pass"))
    call_only = compare(commit("remove call, keep import"))
    assert call_only["python-imports"]["status"] == "empty"
    assert call_only["python-calls"]["changes"] == 1
    (removed,) = call_only["python-calls"]["candidates"].values()
    assert "移除" in removed["summary"] and "diagram" not in removed
    write("src/web/page.py", "\n" + source)
    assert {r["status"] for r in compare(commit("restore original edges")).values()} == {"empty"}
    assert len(previews) == 2


def test_typer_visible_command_names(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "projections", Mock())
    example = EXAMPLE.with_name("nyanpasu")
    commands = runpy.run_path(str(example / ".github/projections/commands/extract.py"))["commands"]
    (tmp_path / "pyproject.toml").write_text('[project.scripts]\ntool = "nyanpasu.__main__:app"')
    source = tmp_path / "src/nyanpasu/__main__.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        '@app.command(name="list")\ndef ls(): pass\n'
        "@app.command(hidden=True)\ndef internal(): pass\n"
        "@app.command()\ndef run_job(): pass\n"
    )
    assert set(commands(tmp_path)) == {"tool list", "tool run-job"}


@pytest.mark.parametrize("section", ["commands", "config", "api", "http", "formats", "ui"])
def test_public_declarations_replace_only_derived_rows(section):
    projection = Projection(id="surface", section=section, paths=("src/*",))
    item = {"id": "public", "label": "entry", "kind": "decl", "evidence": [{"source": "src/a.py"}]}
    document = {
        "before": {"extraction": {"entities": [item | {"data": {"required": False}}]}},
        "after": {"extraction": {"entities": [item | {"data": {"required": True}}]}},
        "comparison": {
            "steps": [],
            "changes": [{"collection": "entities", "status": "modified", "before": ["public"], "after": ["public"]}],
        },
    }
    result = projection_runner._facts(document, projection, REPO, {"head_sha": HEAD, "merge_base_sha": BASE})
    manual = {"change": "手工审查", "url": "https://example.org/source"}
    data = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    data["review_focus"]["interfaces"] = {section: {"manual": manual, "obsolete": {**manual, "projection": "old"}}}
    board = projection_dashboard.board_fields(
        ProjectionBoardInput(data=data), data["source"], {}, {"surface": {**result, "section": section}}
    )
    validate(board, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
    assert board["review_focus"]["interfaces"][section] == {
        "entry": {
            "change": "声明改变（required false → true）",
            "url": f"https://github.com/{REPO}/blob/{HEAD}/src/a.py",
            "projection": "surface",
        },
        "manual": manual,
    }
    cleared = projection_dashboard.board_fields(ProjectionBoardInput(data=board), board["source"], {}, {})
    assert cleared["review_focus"]["interfaces"][section] == {"manual": manual}


@pytest.mark.skipif(not shutil.which("projections"), reason="requires Projections CLI 0.4.0 on PATH")
def test_builtin_openapi_routes_use_pinned_sources_and_filter_schemas(history, tmp_path):
    repo, _, commit, write = history
    path = "api/openapi.yaml"
    spec = """openapi: 3.0.3
info: {title: Example, version: '1'}
paths:
  /old:
    get:
      operationId: getRecord
      responses: {'200': {description: OK}}
components:
  schemas:
    Metadata: {type: string}
"""
    write(path, spec)
    base = commit("base")
    ex = EXAMPLE.with_name("openapi")
    raw = tomllib.loads((ex / "reviewer.toml").read_text())["plugins"]["settings"]["github_reviewer"]
    settings = GitHubReviewerConfig.model_validate(raw).repos["YOUR-ORG/YOUR-REPO"].projections
    assert settings is not None
    settings = settings.model_copy(update={"definitions": ex / ".github/projections"})

    def compare(head):
        return projection_runner.compare_projections(
            settings,
            REPO,
            repo,
            {"merge_base_sha": base, "head_sha": head, "files": [{"path": path}]},
            NyanpasuConfig(state_dir=tmp_path),
        )["http-routes"]

    write(path, spec.replace("/old", "/new").replace("type: string", "type: number"))
    head = commit("move route and change schema")
    result = compare(head)
    assert result["status"] == "changed", result
    assert set(result["entries"]) == {"GET /old", "GET /new"}
    assert result["entries"]["GET /old"]["url"].endswith(f"{base}/{path}#L5")
    assert result["entries"]["GET /new"]["url"].endswith(f"{head}/{path}#L5")
    write(path, spec.replace("type: string", "type: number"))
    assert compare(commit("restore route, keep schema edit"))["status"] == "empty"


@pytest.mark.skipif(not shutil.which("projections"), reason="requires Projections CLI 0.4.0 on PATH")
@pytest.mark.anyio
async def test_four_pushes_replace_full_pr_projections(tmp_path, monkeypatch, history):
    repo, git, commit, write = history

    cli, env = "relax/utils/arguments.py", "relax/utils/env.py"
    service, runtime = "relax/agentic/session/service.py", "relax/agentic/pipeline/runtime.py"
    flag = 'parser.add_argument("--legacy", action="store_true", default=False)\n'
    registry = (
        "class EnvProperty:\n    def __init__(self, env, dtype, default=None, *, propagate=False): pass\n"
        "class Envs:\n    pass\n"
    )
    adapter = (
        "class SGLangBackendAdapter:\n    def release(self):\n"
        '        post(f"{self._router_url}/seal")\n        post(f"{url}/close")\n'
    )
    write(cli, flag)
    write(env, registry)
    write(service, "def _cleanup_session_once(self):\n    self._generation_backend.release()\n")
    write("relax/agentic/session/base.py", "class SessionBackend: pass\n")
    write(runtime, adapter)
    base = commit("base")
    trusted = tmp_path / "trusted"
    shutil.copytree(EXAMPLE / ".github/projections", trusted)
    config = config_for(repo, trusted, dry_run=True)
    plugin = GitHubReviewerPlugin(config)
    core = NyanpasuConfig(state_dir=tmp_path)
    plugin.runtime = Mock(config=core)
    plugin.state_store = Mock()
    driver = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(driver, "_has_skip_review_label", lambda *args: False)
    render = Mock(side_effect=lambda checkout, document, output, **kwargs: output.write_bytes(b"rendered"))
    monkeypatch.setattr(projection_runner, "_render", render)
    pr = PullRequestRef(
        repo=REPO,
        number=1,
        url=f"https://github.com/{REPO}/pull/1",
        base_ref="main",
        head_ref="feature",
        head_sha=base,
        base_sha=base,
        state="open",
        draft=False,
    )
    monkeypatch.setattr(driver, "_fetch_pr", lambda *args: pr)
    dashboard = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    dashboard["review_focus"] = {"interfaces": {}, "similar_prs": None}
    monkeypatch.setattr(driver, "read_review_dashboard", lambda *args: {"revision": push, "data": dashboard})

    def preview(config, pr, revision, patch, *, preview):
        assert preview and revision == push
        return {"data": apply_patch(dashboard, patch)}

    monkeypatch.setattr(driver, "apply_board", preview)

    git("switch", "-c", "feature")
    for push in range(1, 5):
        if push == 1:
            # A contribution can change both a definition and its code. The runner reads neither as a program.
            write(".github/projections/session-release.json", (trusted / "session-release.json").read_text())
            write(".github/projections/session-release/extract.py", 'raise RuntimeError("wrong definition")')
            write(cli, "")
            updated = adapter.replace('        post(f"{url}/close")\n', "").replace(
                "SGLangBackendAdapter:", "SGLangBackendAdapter(SessionBackend):"
            )
            write(runtime, "from ..session.base import SessionBackend\n" + updated)
        elif push == 2:
            write("README.md", "documentation only")
        elif push == 3:
            write(cli, flag)
            write(env, registry + '    NEW = EnvProperty("NEW", bool, True, propagate=True)\n')
        else:
            write(env, registry)
            write(runtime, adapter)
        head = commit(f"push {push}")
        pr = pr.model_copy(update={"head_sha": head})
        task = AgentTask(
            task_id=str(push),
            action=TaskAction.RUN,
            context_key="review",
            kind="github_reviewer.review",
            execution=core.resolve_execution(),
            prompt="review",
            metadata={"pull_request": pr.model_dump(mode="json"), "triggers": [{"kind": "pull_request_synchronize"}]},
        )
        prepared = await plugin.prepare_task(task, (), None)
        observed = await plugin.review_inventory_control(prepared, EmptyInput())
        assert observed["source"]["merge_base_sha"] == base and observed["source"]["head_sha"] == head
        assert next(tool for tool in plugin.task_control_tools() if tool.name == "review-dashboard").available(prepared)
        assert all(result["status"] != "failed" for result in observed["projections"].values()), observed["projections"]
        selections = {
            key: candidate["summary"]
            for result in observed["projections"].values()
            for key, candidate in result.get("candidates", {}).items()
        }
        request = ProjectionBoardInput(
            revision=push, inventory_id=observed["source"]["inventory_id"], changes={}, summaries=selections
        )
        dashboard = (await plugin.projection_board_control(prepared, request))["data"]
        assert dashboard["source"] == observed["source"]
        validate(dashboard, json.loads((TEMPLATES_DIR / "review.schema.json").read_text()))
        focus = dashboard["review_focus"]
        paths = set(git("diff", "--name-only", base, head).splitlines())
        assert set(focus["interfaces"].get("cli", {})) == ({"--legacy"} if cli in paths else set())
        assert set(focus["interfaces"].get("env", {})) == ({"NEW"} if env in paths else set())
        graphs = focus["architecture_projections"]
        assert len(graphs) == (3 if runtime in paths else 0)
        if runtime in paths:
            assert any("继承" in graph["summary"] for graph in graphs.values())
            assert [graph["image"] for graph in graphs.values() if "image" in graph] == ["session-release.png"]
            graph = json.loads(Path(observed["projections"]["session-release"]["comparison"]).read_text())
            assert {row["id"] for row in graph["comparison"]["changes"]} == {
                "Worker:POST:/close",
                "adapter->Worker:POST:/close",
            }
            assert len(graph["after"]["extraction"]["relationships"]) == 2
        if push == 1:
            first = prepared
            assert focus["interfaces"]["cli"]["--legacy"]["url"].endswith(f"{base}/{cli}#L1")
            repeat = await plugin.prepare_task(task, (), None)
            assert repeat.metadata["review_projections"] == observed["projections"]
            assert render.call_count == 1
        if push == 2:
            # A stale render attempting to submit a previous candidate fails the live inventory check.
            with pytest.raises(ValueError, match="range changed"):
                await plugin.review_verify_control(first, EmptyInput())
        if push == 3:
            assert focus["interfaces"]["env"]["NEW"]["url"].endswith(f"{head}/{env}#L5")
        if push == 4:
            assert render.call_count == 3
            assert not (focus["interfaces"] or focus["architecture_projections"])

    # A text-only board can carry projected rows without an architecture section.
    focus.pop("architecture_projections")
    focus["interfaces"]["commands"] = {
        "tool run": {"projection": "commands", "change": "新增声明", "url": "https://example.org/source"}
    }
    cleanup = await plugin.prepare_task(task, (), None)
    assert "review_projections" in cleanup.metadata
    dashboard = (await plugin.projection_board_control(cleanup, request))["data"]
    assert dashboard["review_focus"]["interfaces"] == {}
    unrelated = await plugin.prepare_task(task, (), None)
    assert "review_projections" not in unrelated.metadata

    # Changed source, identical structure: compare succeeds and never launches a browser.
    write(runtime, adapter + "\n# comment\n")
    head = commit("same structure")
    pr = pr.model_copy(update={"head_sha": head})
    empty = await plugin.prepare_task(task, (), None)
    assert empty.metadata["review_projections"]["session-release"]["status"] == "empty"
    assert render.call_count == 3

    # Failure and a corrected implementation at the very same inventory must both be visible.
    extractor = trusted / "session-release/extract.py"
    extractor.write_text("raise ValueError('missing contract')")
    failed = await plugin.prepare_task(task, (), None)
    assert (
        failed.action == TaskAction.RUN
        and failed.metadata["review_projections"]["session-release"]["status"] == "failed"
    )
    extractor.write_text((EXAMPLE / ".github/projections/session-release/extract.py").read_text() + "\n# v2\n")
    recovered = await plugin.prepare_task(task, (), None)
    result = recovered.metadata["review_projections"]["session-release"]
    assert (
        result["status"] == "empty"
        and result["comparison"] != empty.metadata["review_projections"]["session-release"]["comparison"]
    )


def test_dashboard_read_only_does_not_publish(tmp_path, monkeypatch):
    plugin = GitHubReviewerPlugin(config_for(tmp_path, tmp_path / "definitions"))
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    task, _ = board_task({})
    existing = {"revision": 3, "data": {"summary": "prior"}, "url": "https://example.org/slate"}
    read = Mock(side_effect=[None, existing, ValueError("visible drift")])
    monkeypatch.setattr(module, "read_review_dashboard", read)
    monkeypatch.setattr(module, "apply_board", Mock(side_effect=AssertionError("unexpected write")))
    assert plugin._projection_board(task, ProjectionBoardInput()) == {"dashboard": None}
    assert plugin._projection_board(task, ProjectionBoardInput()) == {"dashboard": existing}
    with pytest.raises(ValueError, match="visible drift"):
        plugin._projection_board(task, ProjectionBoardInput())


def test_finishing_review_removes_stale_progress_and_keeps_discussions():
    board = json.loads((TEMPLATES_DIR / "review.example.json").read_text())
    source = board["source"]
    request = ProjectionBoardInput(
        revision=6, inventory_id=source["inventory_id"], changes={"status": "comment", "summary": "补充了一处建议。"}
    )
    fields = projection_dashboard.board_fields(request, source, board, {})
    result = apply_patch(board, projection_dashboard.board_patch(board, fields))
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
    fields = projection_dashboard.board_fields(ProjectionBoardInput(data=data), source, {}, {})
    assert fields["review_focus"]["interfaces"] == {"api": {**existing, "get_mopd_reward": entry}}


@pytest.mark.parametrize("state", ["pending", "running", "incomplete"])
def test_terminal_board_does_not_hide_outstanding_work(state):
    progress = {"correctness": {"status": state, "summary": "核对调用路径。"}}
    data = {"status": "approved", "summary": "已检查。", "stages": progress}
    with pytest.raises(ValueError, match="incomplete"):
        projection_dashboard.board_fields(ProjectionBoardInput(data=data), {}, {}, {})
    progress["correctness"]["status"] = "completed"
    fields = projection_dashboard.board_fields(ProjectionBoardInput(data=data), {}, {}, {})
    assert "stages" not in fields
    data["status"] = "reviewing"
    assert projection_dashboard.board_fields(ProjectionBoardInput(data=data), {}, {}, {})["stages"] == progress
