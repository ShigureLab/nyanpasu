"""Apply the current projection snapshot within the parent's revision-checked dashboard update."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from copy import deepcopy
from typing import TYPE_CHECKING
from urllib.parse import quote

from nyanpasu_github.gh import GitHubCommandError, gh_json, resolve_branch_sha

from nyanpasu.control_tools import EmptyInput
from nyanpasu_github_reviewer.ci_dashboard import _slate
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

if TYPE_CHECKING:
    from pathlib import Path

    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, ProjectionAssets, PullRequestRef


class ProjectionBoardInput(EmptyInput):
    data: dict
    revision: int | None = None
    preview: bool = False
    summaries: dict[str, str] = {}


def board_data(request: ProjectionBoardInput, results: dict, urls: dict[str, str]) -> dict:
    data = deepcopy(request.data)
    focus = data.setdefault("review_focus", {"interfaces": {}, "similar_prs": None})
    interfaces = focus.setdefault("interfaces", {})
    # Rebuild only derived entries. Keep manually reviewed interfaces in the same group.
    for group, previous in list(interfaces.items()):
        entries = {key: row for key, row in previous.items() if "projection" not in row}
        if entries:
            interfaces[group] = entries
        else:
            interfaces.pop(group, None)
    focus["architecture_projections"] = {}
    for name, result in results.items():
        if result["status"] != "changed":
            continue
        section = result["section"]
        if section == "architecture":
            diagram = {"summary": request.summaries.get(name) or result["summary"]}
            if name in urls:
                diagram["image"] = urls[name]
            focus["architecture_projections"][name] = diagram
        else:
            for key, entry in result["entries"].items():
                interfaces.setdefault(section, {})[key] = {**entry, "projection": name}
    if "review_focus" not in request.data and not (interfaces or focus.get("architecture_projections")):
        data.pop("review_focus")
    return data


def publish_image(assets: ProjectionAssets, repo: str, inventory: dict, name: str, file: Path, env: dict | None) -> str:
    image = file.read_bytes()
    digest = hashlib.sha256(image).hexdigest()
    path = f"projections/{repo}/{inventory['merge_base_sha']}..{inventory['head_sha']}/{name}-{digest}.png"
    endpoint = f"repos/{assets.repository}/contents/{path}"

    # A GET at a branch tip pins the read and the raw URL to the same immutable commit.
    def existing() -> str | None:
        commit = resolve_branch_sha(assets.repository, quote(assets.branch, safe="/"), env=env)
        try:
            record = gh_json(["api", f"{endpoint}?ref={commit}", "--jq", "{sha}"], env=env)
        except GitHubCommandError as exc:
            if "HTTP 404" in exc.stderr:
                return None
            raise
        blob = hashlib.sha1(f"blob {len(image)}\0".encode() + image).hexdigest()
        if record["sha"] != blob:
            raise ValueError("content-addressed projection asset has unexpected bytes")
        history = gh_json(["api", f"repos/{assets.repository}/commits?sha={commit}&path={path}&per_page=1"], env=env)
        return history[0]["sha"]

    commit = existing()
    if commit is None:
        payload = {
            "branch": assets.branch,
            "message": f"Publish {repo} {name} at {inventory['head_sha']}",
            "content": base64.b64encode(image).decode(),
        }
        with tempfile.NamedTemporaryFile(mode="w+") as body:
            json.dump(payload, body)
            body.flush()
            try:
                commit = gh_json(["api", "-X", "PUT", endpoint, "--input", body.name], env=env)["commit"]["sha"]
            except GitHubCommandError:
                # Another worker or an ambiguous response may have created the identical asset.
                commit = existing()
                if commit is None:
                    raise
    return f"https://raw.githubusercontent.com/{assets.repository}/{commit}/{path}"


def publish_attachment(config: GitHubReviewerConfig, repo: str, file: Path, session_file: Path) -> str:
    # The renderer gives each repository, comparison range and definition its own immutable directory.
    # Serialize uploads of the same render across reviewer workers, including board revision retries.
    cached = file.with_suffix(".attachment-url")
    with file.with_suffix(".attachment-lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        uploaded = not cached.exists()
        if not uploaded:
            url = cached.read_text().strip()
        else:
            session = session_file.read_text().strip()
            if not session:
                raise ValueError("empty GitHub web session file")
            result = subprocess.run(
                [config.gh_llm_bin, "attachment", "upload", str(file), "--repo", repo],
                env=os.environ | (config.gh_env or {}) | {"GH_SESSION_TOKEN": session},
                capture_output=True,
                text=True,
                check=False,
                timeout=250,
            )
            if result.returncode:
                raise ValueError(
                    "gh-llm attachment upload failed; check the installed uploader, bot session and repository access"
                )
            url = result.stdout.strip()
        if not re.fullmatch(
            r"https://github\.com/user-attachments/assets/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", url
        ):
            raise ValueError("unexpected GitHub image attachment URL")
        if uploaded:
            pending = cached.with_suffix(".attachment-url.tmp")
            pending.write_text(url)
            pending.replace(cached)
        return url


def apply_board(config: GitHubReviewerConfig, pr: PullRequestRef, revision: int | None, data: dict) -> dict:
    args = ["--config", str(TEMPLATES_DIR / "boards.toml"), "--profile", "review", "--data", "-"]
    args.extend(["--mode", "create"] if revision is None else ["--mode", "update", "--if-revision", str(revision)])
    response = _slate(config, pr, "apply", *args, input_text=json.dumps(data, ensure_ascii=False))
    if response.returncode:
        raise GitHubCommandError(response.args, response.returncode, response.stdout, response.stderr)
    return json.loads(response.stdout)
