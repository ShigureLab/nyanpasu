from __future__ import annotations

import importlib

import pytest

from nyanpasu.models import AgentTask, TaskAction
from nyanpasu_github_reviewer import human_review
from nyanpasu_github_reviewer.human_review import ReviewerSuggestion, ReviewInvitation
from nyanpasu_github_reviewer.models import GitHubReviewerConfig, RepoSettings
from nyanpasu_github_reviewer.plugin import GitHubReviewerPlugin


@pytest.fixture
def invitation(tmp_path, monkeypatch):
    repo = "org/repo"
    pr = {
        "repo": repo,
        "number": 2,
        "url": "https://github.com/org/repo/pull/2",
        "base_ref": "main",
        "head_ref": "feature",
        "head_sha": "a" * 40,
        "state": "open",
        "draft": False,
    }
    selection = ReviewerSuggestion(
        login="Ada",
        path="compiler.py",
        question="When is the constraint bound?",
        reason="Reviewed this pass order.",
        evidence="https://github.com/org/repo/pull/1#discussion_r42",
    )
    plugin = GitHubReviewerPlugin(
        GitHubReviewerConfig(
            github_login="robot", repos={repo: RepoSettings(local_path=tmp_path, human_review="request")}
        )
    )
    source = {"head_sha": pr["head_sha"], "base_ref": "main", "merge_base_sha": "b" * 40, "inventory_id": "c" * 64}
    task = AgentTask(
        task_id="r",
        kind="github_reviewer.review",
        context_key="pr",
        action=TaskAction.RUN,
        prompt="review",
        metadata={"pull_request": pr, "review_inventory": dict(source, files=[{"path": "compiler.py"}])},
    )
    module = importlib.import_module("nyanpasu_github_reviewer.plugin")
    monkeypatch.setattr(plugin, "_verify_review", lambda _: {"source": source})
    monkeypatch.setattr(module, "_has_skip_review_label", lambda *_: False)
    dashboard = {"source": source, "human_review": [selection.model_dump()]}
    monkeypatch.setattr(module, "read_review_dashboard", lambda *_: {"data": dashboard})
    current = {
        "state": "open",
        "draft": False,
        "head": {"sha": pr["head_sha"]},
        "base": {"ref": "main"},
        "labels": [],
        "user": {"login": "author"},
        "requested_reviewers": [],
    }
    actor = {"login": "Ada", "type": "User"}
    timeline = []
    writes = []

    def gh(args, *, env):
        if "POST" in args:
            assert args[-1] == "reviewers[]=Ada"
            writes.append(args)
            current["requested_reviewers"] = [actor]
            return current
        if "pulls/comments/42" in args[-1]:
            return {"html_url": selection.evidence, "body": "Bind the constraint before lowering.", "user": actor}
        if "--paginate" in args:
            return [[], timeline]
        assert args[-1] == "repos/org/repo/pulls/2"
        return current

    monkeypatch.setattr(human_review, "gh_json", gh)

    def call(send=False):
        return plugin._review_invite(task, ReviewInvitation(suggestion=selection, send=send))["status"]

    return call, plugin, current, actor, timeline, dashboard, writes


def test_request_checks_evidence_dashboard_current_pr_and_deduplicates(invitation):
    call, _, _, _, _, dashboard, writes = invitation
    assert call() == "preview" and not writes
    saved = dashboard.pop("human_review")
    with pytest.raises(ValueError, match="dashboard"):
        call(True)
    dashboard["human_review"] = saved
    assert call(True) == "requested"
    assert call(True) == "already_involved"
    assert len(writes) == 1


@pytest.mark.parametrize(
    "condition", ["removed", "reviewed", "author", "skip", "changed_head", "wrong_actor", "dry_run"]
)
def test_invitation_rejections_do_not_notify(invitation, condition):
    call, plugin, current, actor, timeline, _, writes = invitation
    if condition == "removed":
        timeline.append({"event": "review_request_removed", "requested_reviewer": actor})
    if condition == "reviewed":
        timeline.append({"event": "reviewed", "user": actor})
    if condition == "author":
        current["user"] = actor
    if condition == "skip":
        current["labels"] = [{"name": "nyanpasu: skip-review"}]
    if condition == "changed_head":
        current["head"] = {"sha": "b" * 40}
    if condition == "wrong_actor":
        actor["login"] = "SomeoneElse"
    if condition == "dry_run":
        plugin.config = plugin.config.model_copy(update={"dry_run": True})
    if condition in {"removed", "reviewed", "author"}:
        assert call(True) in {"already_involved", "ineligible"}
    else:
        with pytest.raises(ValueError):
            call(True)
    assert not writes
