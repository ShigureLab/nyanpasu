from __future__ import annotations

import re
from html import escape
from typing import TYPE_CHECKING

from nyanpasu_github.gh import gh_json
from pydantic import BaseModel, ConfigDict, Field

from nyanpasu_github_reviewer.memory_evidence import automated_contribution

if TYPE_CHECKING:
    from nyanpasu_github_reviewer.models import GitHubReviewerConfig, PullRequestRef


class ReviewerSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    login: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
    path: str = Field(min_length=1, max_length=4096)
    question: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=1, max_length=1024)
    reason_heading: str = Field(default="相关贡献", min_length=1, max_length=80, description="In the review language")

    def inline_body(self) -> str:
        return (
            f"`{self.login}` {self.question}\n\n"
            f"<details><summary>{escape(self.reason_heading)}</summary>\n\n"
            f"[{self.reason}]({self.evidence})\n\n</details>"
        )


class ReviewInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion: ReviewerSuggestion
    send: bool = False
    inline_url: str | None = Field(default=None, description="Permalink of the published inline invitation")


def evidence_actor(repo: str, suggestion: ReviewerSuggestion, config: GitHubReviewerConfig) -> str:
    """Resolve a public, same-repository permalink and verify its attributed account."""
    base = f"https://github.com/{repo}/"
    if not suggestion.evidence.casefold().startswith(base.casefold()):
        raise ValueError("evidence must be a permalink in this repository")
    path = suggestion.evidence[len(base) :]
    if commit := re.fullmatch(r"commit/([0-9a-f]{40})", path):
        endpoint = f"commits/{commit[1]}"
        key = "author"
    elif comment := re.fullmatch(r"pull/(\d+)#(discussion_r|pullrequestreview-|issuecomment-)(\d+)", path):
        number, kind, identity = comment.groups()
        endpoint = {
            "discussion_r": f"pulls/comments/{identity}",
            "pullrequestreview-": f"pulls/{number}/reviews/{identity}",
            "issuecomment-": f"issues/comments/{identity}",
        }[kind]
        key = "user"
    else:
        raise ValueError("cite an original review, comment or full commit permalink")
    item = gh_json(["api", f"repos/{repo}/{endpoint}"], env=config.gh_env)
    if key == "user" and not (item.get("body") or "").strip():
        raise ValueError("an empty review alone cannot explain this invitation")
    actor = item.get(key) or {}
    if (
        item["html_url"].casefold() != suggestion.evidence.casefold()
        or actor.get("type") != "User"
        or actor["login"].casefold() != suggestion.login.casefold()
        or automated_contribution(actor, item.get("body") or "", config.github_login)
    ):
        raise ValueError("the evidence does not establish this person's contribution")
    return actor["login"]


def verify_inline_invitation(
    config: GitHubReviewerConfig, pr: PullRequestRef, request: ReviewInvitation, own_login: str
) -> None:
    prefix = f"{pr.url}#discussion_r"
    match = re.fullmatch(re.escape(prefix) + r"(\d+)", request.inline_url or "", re.IGNORECASE)
    if not match:
        raise ValueError("provide the published inline comment's permalink on this PR")
    comment = gh_json(["api", f"repos/{pr.repo}/pulls/comments/{match[1]}"], env=config.gh_env)
    if (
        comment["html_url"].casefold() != match[0].casefold()
        or comment["path"] != request.suggestion.path
        or comment["user"]["login"].casefold() != own_login.casefold()
        or not comment["body"].replace("\r\n", "\n").strip().startswith(request.suggestion.inline_body())
    ):
        raise ValueError("the inline comment must contain this invitation on the selected file under your account")
    review = gh_json(
        ["api", f"repos/{pr.repo}/pulls/{pr.number}/reviews/{comment['pull_request_review_id']}"], env=config.gh_env
    )
    if not review.get("submitted_at"):
        raise ValueError("submit the pending inline comment before requesting review")


def recent_review_requests(config: GitHubReviewerConfig, pr: PullRequestRef, login: str) -> list[dict]:
    """Sample direct requests across PRs, including requests the reviewer already answered."""
    events = gh_json(["api", f"repos/{pr.repo}/issues/events?per_page=100"], env=config.gh_env)
    return [
        {"pr": event["issue"]["number"], "requested_at": event["created_at"]}
        for event in events
        if event["event"] == "review_requested"
        and (event.get("requested_reviewer") or {}).get("login", "").casefold() == login.casefold()
        and event["issue"]["number"] != pr.number
    ]


def invitation_status(config: GitHubReviewerConfig, pr: PullRequestRef, login: str, request: ReviewInvitation) -> str:
    api = f"repos/{pr.repo}"
    pull = f"{api}/pulls/{pr.number}"
    user = login.casefold()
    # A removed request or a submitted review also consumes the original invitation.
    events = gh_json(
        ["api", "--paginate", "--slurp", f"{api}/issues/{pr.number}/timeline?per_page=100"], env=config.gh_env
    )
    for page in events:
        for event in page:
            if event.get("event") in {"review_requested", "review_request_removed"}:
                participant = event.get("requested_reviewer") or {}
            elif event.get("event") == "reviewed":
                participant = event.get("user") or {}
            else:
                continue
            if participant.get("login", "").casefold() == user:
                return "already_involved"
    own_login = config.github_login or gh_json(["api", "user"], env=config.gh_env)["login"]
    current = gh_json(["api", pull], env=config.gh_env)
    if (
        current["state"] != "open"
        or current["draft"]
        or current["head"]["sha"] != pr.head_sha
        or current["base"]["ref"] != pr.base_ref
        or any(label["name"] == "nyanpasu: skip-review" for label in current["labels"])
    ):
        raise ValueError("the PR is no longer eligible for this invitation")
    if user in {own_login.casefold(), current["user"]["login"].casefold()}:
        return "ineligible"
    if any(person["login"].casefold() == user for person in current["requested_reviewers"]):
        return "already_involved"
    if not request.send:
        return "preview"
    verify_inline_invitation(config, pr, request, own_login)
    updated = gh_json(
        ["api", "--method", "POST", f"{pull}/requested_reviewers", "-f", f"reviewers[]={login}"], env=config.gh_env
    )
    if not any(person["login"].casefold() == user for person in updated["requested_reviewers"]):
        raise ValueError("GitHub did not confirm the review request; inspect the PR before retrying")
    return "requested"
