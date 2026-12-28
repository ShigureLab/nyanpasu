"""Prepare review fields and let gh-slate apply a revision-checked dashboard update."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Self

from nyanpasu_github.gh import GitHubCommandError
from pydantic import Field, model_validator

from nyanpasu.control_tools import EmptyInput
from nyanpasu_github_reviewer.ci_dashboard import _slate
from nyanpasu_github_reviewer.prompt import TEMPLATES_DIR

if TYPE_CHECKING:
    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, PullRequestRef


class DashboardInput(EmptyInput):
    data: dict | None = None
    revision: int | None = Field(default=None, strict=True, ge=1)
    inventory_id: str | None = None
    changes: dict | None = None
    preview: bool = False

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
    """Older boards may list interfaces without grouping them by kind and name."""
    groups = focus.get("interfaces", {})
    if not isinstance(groups, dict) or not all(
        isinstance(group, dict) and all(isinstance(row, dict) for row in group.values()) for group in groups.values()
    ):
        return None
    return groups


def board_fields(request: DashboardInput, source: dict, previous: dict) -> dict:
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

    focus = _review_focus(previous.get("review_focus", {}), fields.pop("review_focus", {}))
    if focus or "review_focus" in previous:
        fields["review_focus"] = focus
    return fields


def _review_focus(previous: dict, changes: dict | None) -> dict | None:
    """Replace supplied sections and retire generated content from older boards."""
    if changes is None:
        return None
    if not isinstance(changes, dict) or "architecture_projections" in changes:
        raise ValueError("Supply review_focus sections as in review.schema.json")
    focus = {k: v for k, v in (previous | changes).items() if v is not None or k == "similar_prs"}
    focus.pop("architecture_projections", None)
    groups = interface_groups(focus)
    if groups is None:
        raise ValueError("Group review_focus.interfaces by kind and name as in review.schema.json")
    focus.pop("interfaces", None)
    interfaces = {}
    for group, rows in groups.items():
        # Public code symbols share one section on the slate.
        kind = "api" if group in {"class", "method", "function", "functions", "python"} else group
        for key, row in rows.items():
            if "projection" not in row:
                interfaces.setdefault(kind, {})[key] = row
    if interfaces:
        focus["interfaces"] = interfaces
    return focus or None


def board_patch(previous: dict, fields: dict) -> list[dict]:
    """Patch existing discussions by ID and replace other changed fields in one batch."""
    patch = []

    def emit(old: dict, updates: dict, *parents: str) -> None:
        for key, value in updates.items():
            path = "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in (*parents, key))
            if value is None:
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
        else:
            emit(previous, {key: value})
    return patch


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
