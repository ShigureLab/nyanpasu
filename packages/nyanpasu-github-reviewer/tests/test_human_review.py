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
    comment_url = pr["url"] + "#discussion_r51"
    comment = {
        "html_url": comment_url,
        "user": {"login": "robot"},
        "path": selection.path,
        "body": selection.inline_body() + "\n\n<div>disclosure</div>",
        "pull_request_review_id": 61,
    }
    review = {"submitted_at": "2026-12-07T00:00:00Z"}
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
        if args[-1] == "repos/org/repo/pulls/comments/51":
            return comment
        if args[-1] == "repos/org/repo/pulls/2/reviews/61":
            return review
        if args[-1] == "repos/org/repo/issues/events?per_page=100":
            requested = {
                "event": "review_requested",
                "requested_reviewer": {"login": "ada"},
                "created_at": "2026-12-06T10:00:00Z",
                "issue": {"number": 17},
            }
            return [
                {"event": "closed"},
                dict(requested, issue={"number": pr["number"]}),
                dict(requested, requested_reviewer={"login": "other"}),
                dict(requested, requested_reviewer=None, requested_team={"slug": "compiler"}),
                requested,
            ]
        if "--paginate" in args:
            return [[], timeline]
        assert args[-1] == "repos/org/repo/pulls/2"
        return current

    monkeypatch.setattr(human_review, "gh_json", gh)

    def call(send=False, inline_url=comment_url):
        return plugin._review_invite(task, ReviewInvitation(suggestion=selection, send=send, inline_url=inline_url))

    return call, plugin, current, actor, timeline, comment, review, writes


@pytest.mark.parametrize("reply", [False, True])
def test_invitation_uses_published_inline_question_and_deduplicates(invitation, reply):
    call, _, _, _, _, comment, _, writes = invitation
    result = call(inline_url=None)
    assert result["status"] == "preview" and not writes
    assert result["recent_review_requests"] == [{"pr": 17, "requested_at": "2026-12-06T10:00:00Z"}]
    assert result["inline_body"] == (
        "`Ada` When is the constraint bound?\n\n"
        "<details><summary>相关贡献</summary>\n\n"
        "[Reviewed this pass order.](https://github.com/org/repo/pull/1#discussion_r42)\n\n</details>"
    )
    if reply:
        comment.update(in_reply_to_id=50, commit_id="b" * 40)
    assert call(True)["status"] == "requested"
    assert call(True)["status"] == "already_involved"
    assert len(writes) == 1


@pytest.mark.parametrize(
    "url",
    [None, "https://github.com/org/repo/pull/2#issuecomment-51", "https://github.com/org/repo/pull/3#discussion_r51"],
)
def test_request_requires_inline_permalink_on_this_pr(invitation, url):
    call, *_, writes = invitation
    with pytest.raises(ValueError, match="permalink"):
        call(True, inline_url=url)
    assert not writes


@pytest.mark.parametrize("condition", ["other_pr", "other_path", "other_author", "unfolded", "pending"])
def test_request_checks_published_comment(invitation, condition):
    call, _, _, _, _, comment, review, writes = invitation
    if condition == "other_pr":
        comment["html_url"] = "https://github.com/org/repo/pull/3#discussion_r51"
    if condition == "other_path":
        comment["path"] = "other.py"
    if condition == "other_author":
        comment["user"] = {"login": "other"}
    if condition == "unfolded":
        comment["body"] = comment["body"].replace("<details>", "")
    if condition == "pending":
        review["submitted_at"] = None
    with pytest.raises(ValueError, match="inline comment"):
        call(True)
    assert not writes


@pytest.mark.parametrize(
    "condition", ["removed", "reviewed", "author", "skip", "changed_head", "wrong_actor", "dry_run"]
)
def test_invitation_rejections_do_not_notify(invitation, condition):
    call, plugin, current, actor, timeline, _, _, writes = invitation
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
        assert call(True)["status"] in {"already_involved", "ineligible"}
    else:
        with pytest.raises(ValueError):
            call(True)
    assert not writes
