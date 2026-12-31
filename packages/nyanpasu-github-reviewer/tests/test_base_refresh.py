from __future__ import annotations

import subprocess

import pytest

from nyanpasu.models import WorkspaceRef
from nyanpasu_github_reviewer.base_refresh import is_base_refresh
from nyanpasu_github_reviewer.models import PullRequestRef


@pytest.mark.parametrize(
    ("update", "expected"),
    [
        ("base_only", True),
        ("changed_merge_base", False),
        ("rebase", False),
        ("merge", False),
        ("empty_commit", False),
    ],
)
def test_reviewed_base_refresh_with_real_git(tmp_path, update, expected):
    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True)

    def commit(path, content):
        (tmp_path / path).write_text(content)
        git("add", path)
        git("commit", "-m", f"Update {path}")
        return git("rev-parse", "HEAD").stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Refresh fixture")
    git("config", "user.email", "fixture@example.com")
    git("config", "commit.gpgsign", "false")
    old_base = commit("base.txt", "base")
    git("checkout", "-b", "feature")
    first = commit("feature.txt", "first")
    old_head = commit("feature.txt", "second")
    git("checkout", "main")
    if update == "changed_merge_base":
        git("merge", "--ff-only", first)
    base = commit("upstream.txt", "upstream")
    git("checkout", "feature")
    if update == "rebase":
        git("rebase", "main")
    elif update == "merge":
        git("merge", "--no-edit", "main")
    elif update == "empty_commit":
        git("commit", "--allow-empty", "-m", "new head")

    head = git("rev-parse", "HEAD").stdout.strip()
    pr = PullRequestRef(
        repo="ExampleOrg/ExampleRepo",
        number=1,
        url="",
        base_ref="main",
        base_sha=base,
        head_ref="feature",
        head_sha=head,
        state="open",
        draft=False,
    )
    source = {"base_ref": "main", "head_sha": old_head, "merge_base_sha": old_base, "inventory_id": "reviewed"}
    workspace = WorkspaceRef(key=pr.repo, local_path=tmp_path)

    assert is_base_refresh(workspace, pr, source) is expected
    assert git("rev-parse", "HEAD").stdout.strip() == head
