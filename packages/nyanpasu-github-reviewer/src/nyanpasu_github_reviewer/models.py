from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from nyanpasu_github.models import (
    GitHubRepoConfig as RepoConfig,
    GitHubRepoSettings,
    InstructionDocumentSettings,
    PullRequestRef,
    as_str_tuple,
    repo_configs_from_settings,
)
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationInfo, field_validator


class ReviewAction(StrEnum):
    REVIEW = "review"
    CLEANUP = "cleanup"
    IGNORED = "ignored"


class GitHubReviewerModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ReviewEvent(GitHubReviewerModel):
    delivery_id: str
    github_event: str
    action: ReviewAction
    pr: PullRequestRef | None
    after_sha: str | None
    raw: dict[str, Any]


class ReviewTrigger(GitHubReviewerModel):
    kind: str
    summary: str = ""
    edit_notice: str = ""
    actor: str = ""
    comment_url: str = ""
    body: str = Field(default="", validation_alias=AliasChoices("body", "body_excerpt"))

    @property
    def explicit_request(self) -> bool:
        return self.kind in {
            "manual_review",
            "mentioned_issue_comment",
            "mentioned_pull_request_review",
            "review_command",
            "review_requested",
            "review_thread_comment",
        }


class PollEventCursor(GitHubReviewerModel):
    repo: str
    last_event_created_at: str
    cursor_event_ids: tuple[str, ...] = ()
    initialized_at: float
    updated_at: float


class PullRequestUpdatedCursor(GitHubReviewerModel):
    repo: str
    last_updated_at: str
    pr_node_ids: tuple[str, ...] = ()
    initialized_at: float
    updated_at: float


class PullRequestTimelineCursor(GitHubReviewerModel):
    repo: str
    pr_number: int
    last_item_updated_at: str
    item_ids: tuple[str, ...] = ()
    initialized_at: float
    updated_at: float


class PullRequestSnapshot(PullRequestRef):
    node_id: str
    head_repo: str
    title: str | None = None
    title_hash: str
    body_hash: str
    created_at: str
    updated_at: str


class GitHubEventJournalStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class GitHubEventJournalRecord(GitHubReviewerModel):
    delivery_id: str
    dedupe_key: str
    source: str
    repo: str
    pr_number: int | None = None
    github_event: str
    action: ReviewAction
    event_created_at: str
    event: ReviewEvent
    status: GitHubEventJournalStatus = GitHubEventJournalStatus.PENDING
    result_json: str | None = None
    error: str | None = None
    created_at: float
    updated_at: float


class PollCycleResult(GitHubReviewerModel):
    submitted: int
    duplicates: int
    ignored: int
    baselined: int
    repos: tuple[str, ...]


class Projection(GitHubReviewerModel):
    id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
    section: Literal["architecture", "cli", "env", "commands", "config", "api", "http", "formats", "ui"]
    paths: tuple[str, ...] = Field(min_length=1)
    # Interface projections can select the public declarations from a mixed extraction.
    entity_kinds: tuple[str, ...] = ()
    trust: bool = False

    @field_validator("entity_kinds")
    @classmethod
    def _interface_kinds(cls, kinds: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        if kinds and info.data.get("section") == "architecture":
            raise ValueError("entity_kinds applies only to user interface projections")
        return kinds


class ProjectionAssets(GitHubReviewerModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    branch: str = Field(min_length=1)


class AttachmentAssets(GitHubReviewerModel):
    model_config = ConfigDict(extra="forbid")
    session_file: Path

    @field_validator("session_file")
    @classmethod
    def _absolute_file(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("session_file must be an absolute path to a service secret")
        return value


class RepoProjections(GitHubReviewerModel):
    definitions: Path
    enabled: tuple[Projection, ...]
    assets: ProjectionAssets | AttachmentAssets | None = None

    @field_validator("definitions")
    @classmethod
    def _absolute_directory(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("definitions must be a trusted absolute directory outside PR worktrees")
        return path

    @field_validator("enabled")
    @classmethod
    def _unique_ids(cls, enabled: tuple[Projection, ...]) -> tuple[Projection, ...]:
        if len({projection.id for projection in enabled}) != len(enabled):
            raise ValueError("projection IDs must be unique")
        return enabled


class RepoSettings(GitHubRepoSettings):
    projections: RepoProjections | None = None


class GitHubReviewerConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    repos: dict[str, RepoSettings] = Field(default_factory=dict)
    github_login: str | None = None
    webhook_secret: str | None = None
    gh_llm_bin: str = "gh-llm"
    agent_name: str = "Nyanpasu"
    instruction_docs: tuple[InstructionDocumentSettings, ...] = ()
    review_language: str = "Chinese"
    auto_collapse_author_logins: tuple[str, ...] = ()
    poll_enabled: bool = True
    poll_interval_seconds: int = 600
    ci_poll_interval_seconds: int = Field(default=120, ge=0)
    poll_event_pages: int = 3
    poll_max_events_per_cycle: int = 0
    dry_run: bool = False
    post_reviews: bool = True
    request_changes_on_findings: bool = True
    codenip_skill: Path | None = None
    gh_env: dict[str, str] | None = Field(default=None, repr=False)

    @field_validator("codenip_skill")
    @classmethod
    def _absolute_codenip_path(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("codenip_skill must be an absolute path to the installed SKILL.md")
        return value

    @field_validator("auto_collapse_author_logins", mode="before")
    @classmethod
    def _auto_collapse_author_logins(cls, value: Any) -> tuple[str, ...]:
        return as_str_tuple(value)

    @property
    def repo_configs(self) -> dict[str, RepoConfig]:
        return repo_configs_from_settings(self.repos)

    @property
    def can_publish(self) -> bool:
        return self.post_reviews and not self.dry_run
