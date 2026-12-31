from __future__ import annotations

import re
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nyanpasu.models import WorkspaceRef
    from nyanpasu_github_reviewer.models import PullRequestRef


def is_base_refresh(workspace: WorkspaceRef, pr: PullRequestRef, source: dict) -> bool:
    old_base = source.get("merge_base_sha")
    head, base = pr.head_sha, pr.base_sha
    if (
        source.get("head_sha") != head
        or source.get("base_ref") != pr.base_ref
        or not source.get("inventory_id")
        or not isinstance(old_base, str)
        or old_base == base
        or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (old_base, head, base))
    ):
        return False

    def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], cwd=workspace.local_path, capture_output=True, check=check, timeout=30)

    try:
        missing = [sha for sha in (head, base) if git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode]
        if missing:
            git("fetch", "--no-tags", "--no-write-fetch-head", workspace.remote or "origin", *missing)
        return git("merge-base", "--all", head, base).stdout.decode().splitlines() == [old_base]
    except (OSError, subprocess.SubprocessError):
        # If the range can't be verified, keep the event eligible.
        return False
