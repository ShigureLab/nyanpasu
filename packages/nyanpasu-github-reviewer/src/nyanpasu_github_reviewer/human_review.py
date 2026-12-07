from __future__ import annotations

import re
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


class ReviewInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion: ReviewerSuggestion
    send: bool = False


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


def invitation_status(config: GitHubReviewerConfig, pr: PullRequestRef, login: str, *, send: bool) -> str:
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
    if not send:
        return "preview"
    updated = gh_json(
        ["api", "--method", "POST", f"{pull}/requested_reviewers", "-f", f"reviewers[]={login}"], env=config.gh_env
    )
    if not any(person["login"].casefold() == user for person in updated["requested_reviewers"]):
        raise ValueError("GitHub did not confirm the review request; inspect the PR before retrying")
    return "requested"
