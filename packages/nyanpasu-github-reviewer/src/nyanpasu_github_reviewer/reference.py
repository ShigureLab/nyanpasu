from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from nyanpasu.targets import ExecutionOverride
from nyanpasu_github_reviewer.prompt import review_testing_instructions
from nyanpasu_github_reviewer.scope import build_inventory

if TYPE_CHECKING:
    from nyanpasu.config import NyanpasuConfig
    from nyanpasu.models import AgentTask, SubtaskRequest

INSTRUCTIONS = Path(__file__).with_name("instructions")
MAINTAINABILITY_REVIEW = "maintainability-review"
MAINTAINABILITY_KIND = f"github_reviewer.{MAINTAINABILITY_REVIEW}"


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    source: str = Field(min_length=1)
    provenance: Literal["explicit", "base-contract", "inferred"]


class DesignInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1)
    requirements: list[Requirement] = Field(min_length=1)
    constraints: list[str] = Field(default_factory=list)
    non_goals: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


def prepare_reference(config: NyanpasuConfig, parent: AgentTask, request: SubtaskRequest) -> SubtaskRequest:
    """Pin common inputs after the reviewer decides that a reference is useful."""
    if request.purpose == MAINTAINABILITY_REVIEW:
        if MAINTAINABILITY_KIND not in config.tasks.kinds:
            raise ValueError("paired review is not configured")
        return request.model_copy(
            update={
                "kind": MAINTAINABILITY_KIND,
                "execution": ExecutionOverride(),
                "workspace_mode": "worktree",
                "memory_enabled": False,
                "developer_instructions": (INSTRUCTIONS / f"{request.purpose}.md").read_text(),
            }
        )
    if request.purpose != "independent-design":
        role = "test-review.md" if request.purpose == "test-audit" else "investigator.md"
        instructions = (INSTRUCTIONS / role).read_text()
        if request.purpose in {"redundancy-review", "startup-mode-contract"}:
            instructions += "\n" + (INSTRUCTIONS / f"{request.purpose}.md").read_text()
        if request.purpose == "convention-review":
            instructions += f"\nReview criteria: {INSTRUCTIONS / 'design-comparison.md'}\n"
        return request.model_copy(
            update={
                "developer_instructions": instructions,
            }
        )
    if parent.spawned_by_task_id is not None:
        raise ValueError("independent design must be requested by the root reviewer")
    inputs = DesignInputs.model_validate(request.inputs)
    workspace = parent.workspace
    if workspace is None:
        raise ValueError("independent design requires a repository")
    inventory = parent.metadata.get("review_inventory") or build_inventory(config, parent)
    source = inventory["merge_base_sha"]
    policy = (INSTRUCTIONS / "independent-design.md").read_text() + "\n\n" + review_testing_instructions()
    requirements = json.dumps(inputs.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    manifest = {
        "head_sha": inventory["head_sha"],
        "target_base_sha": inventory["target_base_sha"],
        "merge_base_sha": source,
        "source_tree_sha": inventory["source_tree_sha"],
        "requirements_sha256": hashlib.sha256(requirements.encode()).hexdigest(),
        "policy_sha256": hashlib.sha256(policy.encode()).hexdigest(),
        "isolation": "base-tree-only; filesystem and network are not isolated",
        "requirements": inputs.model_dump(mode="json"),
    }
    return request.model_copy(
        update={
            "revision": source,
            "workspace_mode": "snapshot",
            "inputs": manifest,
            "developer_instructions": policy,
            "prompt": "Design from this base snapshot and the requirements below. "
            "The original source SHA is "
            + source
            + ". The snapshot commit is a different local identity.\n"
            + requirements,
        }
    )
