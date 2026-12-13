"""Apply the current projection snapshot within the parent's revision-checked dashboard update."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import re
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Annotated
from urllib.parse import quote, urlsplit

from nyanpasu_github.gh import GitHubCommandError, gh_json, resolve_branch_sha
from pydantic import Field

from nyanpasu.control_tools import EmptyInput
from nyanpasu_github_reviewer.ci_dashboard import _slate
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

if TYPE_CHECKING:
    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, ProjectionAssets, PullRequestRef


class ProjectionBoardInput(EmptyInput):
    data: dict
    revision: int | None = None
    preview: bool = False
    summaries: dict[str, Annotated[str, Field(pattern=r"\S")]] = Field(
        default_factory=dict,
        description="Select only useful architecture candidates by ID and explain each in one sentence. Empty omits all.",
    )


def interface_groups(focus: dict) -> dict | None:
    """Only grouped interfaces can carry projection metadata."""
    groups = focus.get("interfaces", {})
    if not isinstance(groups, dict) or not all(isinstance(group, dict) for group in groups.values()):
        return None
    return groups


def selected_diagrams(request: ProjectionBoardInput, results: dict) -> dict[str, Path]:
    candidates = {
        key: (result, candidate)
        for result in results.values()
        for key, candidate in result.get("candidates", {}).items()
    }
    unknown = request.summaries.keys() - candidates.keys()
    if unknown:
        raise ValueError(f"unknown architecture candidates: {', '.join(sorted(unknown))}. Check review-inventory.")
    diagrams = {}
    for key in request.summaries:
        result, candidate = candidates[key]
        if diagram := candidate.get("diagram"):
            diagrams[key] = Path(result["comparison"]).with_name(diagram)
    return diagrams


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
    focus["architecture_projections"] = {
        key: {"summary": summary, **({"image": urls[key]} if key in urls else {})}
        for key, summary in request.summaries.items()
    }
    for name, result in results.items():
        if result["status"] != "changed" or result["section"] == "architecture":
            continue
        section = result["section"]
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


_VIEWER_REPOS = """query($endCursor: String) {
  viewer {
    login
    repositories(first: 100, after: $endCursor, affiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER],
                 orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes { databaseId nameWithOwner viewerPermission visibility isArchived isDisabled
              owner { login } parent { databaseId isFork } }
    }
  }
}"""


def _attachment_repository(repo: str, env: dict | None, restricted_fallback: str | None) -> int:
    target = gh_json(["api", f"repos/{repo}"], env=env)
    if target["permissions"].get("push") and not (target["archived"] or target["disabled"]):
        return target["id"]
    visibility = target["visibility"].upper()
    if visibility != "PUBLIC" and not restricted_fallback:
        raise ValueError("set restricted_fallback to a writable repository with the same intended audience")
    network = target.get("source", target)["id"]
    fallback = None
    pages = gh_json(["api", "graphql", "--paginate", "--slurp", "-f", f"query={_VIEWER_REPOS}"], env=env)
    for page in pages:
        viewer = page["data"]["viewer"]
        for candidate in viewer["repositories"]["nodes"]:
            name = candidate["nameWithOwner"]
            if (
                candidate["viewerPermission"] not in {"WRITE", "MAINTAIN", "ADMIN"}
                or candidate["visibility"] != visibility
                or candidate["isArchived"]
                or candidate["isDisabled"]
                or (visibility != "PUBLIC" and name.casefold() != (restricted_fallback or "").casefold())
            ):
                continue
            parent = candidate["parent"]
            if parent and parent["databaseId"] in {target["id"], network}:
                return candidate["databaseId"]
            if parent and parent["isFork"]:
                # A nested fork's parent can be another fork anywhere in the same network.
                fork = gh_json(["api", f"repos/{name}"], env=env)
                if fork.get("source", {}).get("id") == network:
                    return candidate["databaseId"]
            if fallback is None and candidate["owner"]["login"] == viewer["login"]:
                fallback = candidate["databaseId"]
    if fallback is None:
        raise ValueError(f"no writable fork or owned repository suitable for attachments from {repo}")
    return fallback


def publish_attachment(pr: PullRequestRef, file: Path, env: dict | None, restricted_fallback: str | None) -> str:
    if urlsplit(pr.url).hostname != "github.com":
        raise ValueError("native attachment upload requires a GitHub.com pull request")
    env = (env or {}) | {"GH_HOST": "github.com"}
    target = _attachment_repository(pr.repo, env, restricted_fallback)
    # Each render has its own immutable directory. Bind reuse to the selected repository as well.
    cached = file.with_suffix(f".attachment-{target}.url")
    with cached.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        uploaded = not cached.exists()
        if not uploaded:
            url = cached.read_text().strip()
        else:
            data = gh_json(
                [
                    "api",
                    "--method",
                    "POST",
                    "https://uploads.github.com/user-attachments/assets",
                    "--input",
                    str(file),
                    "-H",
                    "Content-Type: application/octet-stream",
                    "-f",
                    f"repository_id={target}",
                    "-f",
                    f"name={file.name}",
                    "-f",
                    "content_type=image/png",
                ],
                env=env,
                timeout=180,
            )
            url = data.get("url") or ""
        if not re.fullmatch(
            r"https://github\.com/user-attachments/assets/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", url
        ):
            raise ValueError("unexpected GitHub image attachment URL")
        if uploaded:
            pending = cached.with_suffix(".tmp")
            pending.write_text(url)
            pending.replace(cached)
        return url


def apply_board(config: GitHubReviewerConfig, pr: PullRequestRef, revision: int | None, data: dict) -> dict:
    args = ["--config", str(TEMPLATES_DIR / "boards.toml"), "--profile", "review", "--data", "-"]
    args.extend(["--mode", "create"] if revision is None else ["--mode", "update", "--if-revision", str(revision)])
    response = _slate(config, pr, "apply", "--json", *args, input_text=json.dumps(data, ensure_ascii=False))
    if response.returncode:
        raise GitHubCommandError(response.args, response.returncode, response.stdout, response.stderr)
    return json.loads(response.stdout)
