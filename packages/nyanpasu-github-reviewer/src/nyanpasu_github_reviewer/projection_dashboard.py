"""Prepare review fields and let gh-slate apply a revision-checked dashboard update."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Self
from urllib.parse import quote, urlsplit

from nyanpasu_github.gh import GitHubCommandError, gh_json, resolve_branch_sha
from pydantic import Field, model_validator

from nyanpasu.control_tools import EmptyInput
from nyanpasu_github_reviewer.ci_dashboard import _slate
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

if TYPE_CHECKING:
    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, ProjectionAssets, PullRequestRef


class ProjectionBoardInput(EmptyInput):
    data: dict | None = None
    revision: int | None = Field(default=None, strict=True, ge=1)
    inventory_id: str | None = None
    changes: dict | None = None
    preview: bool = False
    summaries: dict[str, Annotated[str, Field(pattern=r"\S")]] = Field(
        default_factory=dict,
        description="Select only useful architecture candidates by ID and explain each in one sentence. Empty omits all.",
    )

    @model_validator(mode="after")
    def check_mode(self) -> Self:
        if not self.model_fields_set:
            return self
        if self.revision is None:
            if self.data is None or self.changes is not None or self.inventory_id is not None:
                raise ValueError("Create with complete data only. Updates require the observed revision.")
        elif self.data is not None or self.changes is None or not self.inventory_id:
            raise ValueError("Update with revision, inventory_id and changes only.")
        return self


def interface_groups(focus: dict) -> dict | None:
    """Only grouped interfaces can carry projection metadata."""
    groups = focus.get("interfaces", {})
    if not isinstance(groups, dict) or not all(
        isinstance(group, dict) and all(isinstance(row, dict) for row in group.values()) for group in groups.values()
    ):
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


def board_fields(request: ProjectionBoardInput, source: dict, previous: dict, results: dict) -> dict:
    """Prepare only the supplied fields and the facts owned by this review."""
    fields = dict(request.data or request.changes or {})
    if request.data is not None:
        fields.setdefault("findings", {})
        if "source" in fields and fields["source"] != source:
            raise ValueError("dashboard source must match the pinned review inventory")
    elif "source" in fields:
        raise ValueError("source is derived from the pinned inventory")
    fields["source"] = source
    if fields.get("status") in {"approved", "comment", "changes_requested"}:
        # Progress belongs to the live review. Findings and CI have their own lifecycle.
        stages = fields.pop("stages", None)
        if stages is not None:
            if not isinstance(stages, dict) or not all(isinstance(stage, dict) for stage in stages.values()):
                raise ValueError("Expected review stages by name")
            if any(stage.get("status") in {"pending", "running", "incomplete"} for stage in stages.values()):
                raise ValueError("Finish pending review work or report the review as incomplete")
        if "stages" in previous:
            fields["stages"] = None
    # A review update installs the new profile even when it only changes one finding.
    legacy = previous.get("simplification", {})
    if "simplification" not in fields and "production" in legacy:
        fields["simplification"] = {"tests": legacy["tests"]} if "tests" in legacy else None

    findings = fields.get("findings", {})
    if not isinstance(findings, dict) or not all(isinstance(row, dict) for row in findings.values()):
        raise ValueError("Supply finding fields by ID and retain historical discussions")
    for key, row in findings.items():
        old = previous.get("findings", {}).get(key)
        if old is not None and "url" in row and row["url"] != old["url"]:
            raise ValueError(f"Keep the original discussion URL for {key}")

    before = previous.get("review_focus", {})
    focus = fields.get("review_focus", {})
    if not isinstance(focus, dict) or (request.changes is not None and "architecture_projections" in focus):
        raise ValueError("Supply review_focus sections and select architecture projections via summaries")
    groups = interface_groups(focus if "interfaces" in focus else before)
    if groups is None:
        raise ValueError("Group review_focus.interfaces by kind and name as in review.schema.json")
    interfaces = {}
    for group, rows in groups.items():
        # Public code symbols share one section on the slate.
        kind = "api" if group in {"class", "method", "function", "functions", "python"} else group
        for key, row in rows.items():
            if "projection" not in row:
                interfaces.setdefault(kind, {})[key] = row
    for name, result in results.items():
        if result["status"] != "changed" or result["section"] == "architecture":
            continue
        for key, entry in result["entries"].items():
            interfaces.setdefault(result["section"], {})[key] = {**entry, "projection": name}

    if "review_focus" in fields or before or interfaces or request.summaries:
        focus = {**focus, "interfaces": interfaces}
        if results or "architecture_projections" in before or "architecture_projections" in focus:
            focus["architecture_projections"] = {k: {"summary": v} for k, v in request.summaries.items()}
        fields["review_focus"] = focus
    return fields


def board_patch(previous: dict, fields: dict) -> list[dict]:
    """Address existing discussions by ID and focus sections by name. gh-slate applies the batch."""
    patch = []

    def emit(old: dict, updates: dict, *parents: str) -> None:
        for key, value in updates.items():
            path = "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in (*parents, key))
            if value is None and key != "similar_prs":
                if key in old:
                    patch.append({"op": "remove", "path": path})
            elif key not in old or old[key] != value:
                patch.append({"op": "add", "path": path, "value": value})

    for key, value in fields.items():
        if key == "findings":
            for fid, row in value.items():
                if fid in previous[key]:
                    emit(previous[key][fid], row, key, fid)
                else:
                    emit(previous[key], {fid: row}, key)
        elif key == "review_focus" and key in previous:
            emit(previous[key], value, key)
        else:
            emit(previous, {key: value})
    return patch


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


def apply_board(
    config: GitHubReviewerConfig,
    pr: PullRequestRef,
    revision: int | None,
    payload: dict | list[dict],
    *,
    preview: bool = False,
) -> dict:
    args = ["--config", str(TEMPLATES_DIR / "boards.toml"), "--profile", "review"]
    if revision is None:
        args.extend(["--mode", "create", "--data", "-"])
    else:
        args.extend(["--patch", "-", "--mode", "update", "--if-revision", str(revision)])
    if preview:
        args.extend(["--dry-run", "--diff" if config.can_publish else "--full"])
    response = _slate(config, pr, "apply", "--json", *args, input_text=json.dumps(payload, ensure_ascii=False))
    if response.returncode:
        raise GitHubCommandError(response.args, response.returncode, response.stdout, response.stderr)
    result = json.loads(response.stdout)
    if not config.can_publish:
        return {"data": result["data"]}
    return result
