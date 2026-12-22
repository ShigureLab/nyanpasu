from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from nyanpasu_github_reviewer.memory_evidence import automated_contribution
from nyanpasu_github_reviewer.models import PullRequestRef, ReviewAction, ReviewEvent


def _repo_full_name(payload: dict[str, Any]) -> str:
    repository = payload.get("repository")
    if not isinstance(repository, dict) or not isinstance(repository.get("full_name"), str):
        raise ValueError("payload.repository.full_name is required")
    return repository["full_name"]


def _pr_ref(payload: dict[str, Any]) -> PullRequestRef:
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        raise ValueError("payload.pull_request is required")
    head = pr.get("head")
    base = pr.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        raise ValueError("payload.pull_request.head/base are required")
    return PullRequestRef.from_github(_repo_full_name(payload), pr)


def _issue_pr_ref(payload: dict[str, Any]) -> PullRequestRef:
    issue = payload.get("issue")
    if not isinstance(issue, dict):
        raise ValueError("payload.issue is required")
    return PullRequestRef(
        repo=_repo_full_name(payload),
        number=int(issue["number"]),
        url=str(issue.get("html_url") or issue.get("url") or ""),
        base_ref="",
        head_ref="",
        head_sha="",
        state=str(issue.get("state", "open")).lower(),
        draft=False,
    )


def _unquoted(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))


def mentions_login(text: str, login: str | None) -> bool:
    if not login:
        return False
    pattern = rf"(?<![A-Za-z0-9-])@{re.escape(login)}(?![A-Za-z0-9-])"
    return re.search(pattern, _unquoted(text), flags=re.IGNORECASE) is not None


def _contains_review_command(text: str) -> bool:
    return re.search(r"(?<![\w/])/review(?![\w/-])", _unquoted(text), flags=re.IGNORECASE) is not None


def _comment_context(payload: dict[str, Any], *, trigger: str, summary: str) -> dict[str, Any]:
    comment = payload.get("comment")
    if not isinstance(comment, dict):
        comment = {}
    user_raw = comment.get("user")
    user = user_raw if isinstance(user_raw, dict) else {}
    return _with_nyanpasu_context(
        payload,
        trigger=trigger,
        trigger_summary=summary,
        actor=str(user.get("login") or ""),
        comment_url=str(comment.get("html_url") or comment.get("url") or ""),
        comment_id=comment.get("id"),
        path=str(comment.get("path") or ""),
        line=comment.get("line") or comment.get("original_line"),
        in_reply_to_id=comment.get("in_reply_to_id"),
        pull_request_review_id=comment.get("pull_request_review_id"),
    )


def requested_login(reviewer: Any, agent_login: str | None) -> str:
    if not isinstance(reviewer, dict):
        return ""
    login = reviewer.get("login")
    if not isinstance(login, str) or not login:
        return ""
    if login.casefold() == (agent_login or "").casefold():
        return login
    if reviewer.get("type", "User") != "User" or automated_contribution(reviewer, "", agent_login):
        return ""
    return login


def _comment_author(payload: dict[str, Any]) -> str:
    comment = payload.get("comment")
    if not isinstance(comment, dict):
        return ""
    user = comment.get("user")
    if not isinstance(user, dict):
        return ""
    return str(user.get("login") or "")


def _review_context(payload: dict[str, Any], *, trigger: str, summary: str) -> dict[str, Any]:
    review = payload.get("review")
    if not isinstance(review, dict):
        review = {}
    user = review.get("user")
    if not isinstance(user, dict):
        user = {}
    return _with_nyanpasu_context(
        payload,
        trigger=trigger,
        trigger_summary=summary,
        actor=str(user.get("login") or ""),
        comment_url=str(review.get("html_url") or ""),
        pull_request_review_id=review.get("id"),
    )


def _with_nyanpasu_context(payload: dict[str, Any], **context: Any) -> dict[str, Any]:
    raw = dict(payload)
    existing = raw.get("nyanpasu")
    raw["nyanpasu"] = (existing if isinstance(existing, dict) else {}) | context
    return raw


def parse_github_event(
    github_event: str,
    delivery_id: str,
    payload: dict[str, Any],
    *,
    agent_login: str | None = None,
) -> ReviewEvent:
    action_name = str(payload.get("action", ""))
    if github_event == "pull_request":
        pr = _pr_ref(payload)
        if action_name in {"closed", "merged"} or pr.state == "closed":
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.CLEANUP,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        if (
            action_name == "review_requested"
            and not pr.draft
            and (reviewer_login := requested_login(payload.get("requested_reviewer"), agent_login))
        ):
            direct = reviewer_login.casefold() == (agent_login or "").casefold()
            raw = _with_nyanpasu_context(
                payload,
                trigger="review_requested" if direct else "reviewer_perspective",
                requested_reviewer=reviewer_login,
                trigger_summary=f"`{reviewer_login}` was explicitly requested as a reviewer.",
                actor=str(payload.get("sender", {}).get("login", ""))
                if isinstance(payload.get("sender"), dict)
                else "",
            )
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.REVIEW,
                pr=pr,
                after_sha=pr.head_sha,
                raw=raw,
            )
        if action_name in {"opened", "reopened", "ready_for_review", "synchronize", "edited"} and not pr.draft:
            raw = _with_nyanpasu_context(
                payload,
                trigger=f"pull_request_{action_name}",
                trigger_summary=f"Pull request `{action_name}` event.",
            )
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.REVIEW,
                pr=pr,
                after_sha=pr.head_sha,
                raw=raw,
            )
        return ReviewEvent(
            delivery_id=delivery_id,
            github_event=github_event,
            action=ReviewAction.IGNORED,
            pr=pr,
            after_sha=None,
            raw=payload,
        )

    if github_event == "issue_comment":
        issue = payload.get("issue")
        comment = payload.get("comment")
        if not isinstance(issue, dict) or not isinstance(issue.get("pull_request"), dict):
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=None,
                after_sha=None,
                raw=payload,
            )
        pr = _issue_pr_ref(payload)
        if agent_login and _comment_author(payload).casefold() == agent_login.casefold():
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        body = str(comment.get("body") or "") if isinstance(comment, dict) else ""
        review_command = _contains_review_command(body)
        if action_name in {"created", "edited"} and (review_command or mentions_login(body, agent_login)):
            raw = _comment_context(
                payload,
                trigger="review_command" if review_command else "mentioned_issue_comment",
                summary="A PR comment explicitly requested review with `/review`."
                if review_command
                else f"A PR comment explicitly mentioned `@{agent_login}`.",
            )
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.REVIEW,
                pr=pr,
                after_sha=None,
                raw=raw,
            )
        return ReviewEvent(
            delivery_id=delivery_id,
            github_event=github_event,
            action=ReviewAction.IGNORED,
            pr=pr,
            after_sha=None,
            raw=payload,
        )

    if github_event == "pull_request_review_comment":
        pr = _pr_ref(payload)
        if action_name not in {"created", "edited", "updated"}:
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        author = _comment_author(payload)
        if agent_login and author.casefold() == agent_login.casefold():
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        comment = payload.get("comment")
        body = str(comment.get("body") or "") if isinstance(comment, dict) else ""
        is_reply = isinstance(comment, dict) and comment.get("in_reply_to_id") is not None
        review_command = _contains_review_command(body)
        if is_reply or review_command or mentions_login(body, agent_login):
            raw = _comment_context(
                payload,
                trigger="review_command" if review_command else "review_thread_comment",
                summary="A PR review comment explicitly requested review with `/review`."
                if review_command
                else "A user replied in a PR review thread or mentioned the agent in a review comment.",
            )
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.REVIEW,
                pr=pr,
                after_sha=pr.head_sha,
                raw=raw,
            )
        return ReviewEvent(
            delivery_id=delivery_id,
            github_event=github_event,
            action=ReviewAction.IGNORED,
            pr=pr,
            after_sha=None,
            raw=payload,
        )

    if github_event == "pull_request_review":
        pr = _pr_ref(payload)
        review = payload.get("review")
        if action_name not in {"submitted", "edited", "created", "updated"} or not isinstance(review, dict):
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        author = review.get("user")
        author_login = str(author.get("login") or "") if isinstance(author, dict) else ""
        if agent_login and author_login.casefold() == agent_login.casefold():
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.IGNORED,
                pr=pr,
                after_sha=None,
                raw=payload,
            )
        body = str(review.get("body") or "")
        review_command = _contains_review_command(body)
        if review_command or mentions_login(body, agent_login):
            raw = _review_context(
                payload,
                trigger="review_command" if review_command else "mentioned_pull_request_review",
                summary="A PR review body explicitly requested review with `/review`."
                if review_command
                else f"A PR review body explicitly mentioned `@{agent_login}`.",
            )
            return ReviewEvent(
                delivery_id=delivery_id,
                github_event=github_event,
                action=ReviewAction.REVIEW,
                pr=pr,
                after_sha=pr.head_sha,
                raw=raw,
            )
        return ReviewEvent(
            delivery_id=delivery_id,
            github_event=github_event,
            action=ReviewAction.IGNORED,
            pr=pr,
            after_sha=None,
            raw=payload,
        )

    if github_event == "push":
        after_sha = payload.get("after")
        prs = payload.get("pull_requests")
        if isinstance(prs, list) and prs:
            first = prs[0]
            if isinstance(first, dict):
                number = first.get("number")
                if number is not None:
                    ref = str(payload.get("ref", "")).removeprefix("refs/heads/")
                    pr = PullRequestRef(
                        repo=_repo_full_name(payload),
                        number=int(number),
                        url=str(first.get("html_url") or first.get("url") or ""),
                        base_ref=str(first.get("base", {}).get("ref", ""))
                        if isinstance(first.get("base"), dict)
                        else "",
                        head_ref=ref,
                        head_sha=str(after_sha or ""),
                        state=str(first.get("state", "open")).lower(),
                        draft=bool(first.get("draft", False)),
                    )
                    raw = _with_nyanpasu_context(
                        payload,
                        trigger="push_pull_request",
                        trigger_summary="A push payload referenced this pull request.",
                    )
                    return ReviewEvent(
                        delivery_id=delivery_id,
                        github_event=github_event,
                        action=ReviewAction.REVIEW,
                        pr=pr,
                        after_sha=str(after_sha),
                        raw=raw,
                    )
        return ReviewEvent(
            delivery_id=delivery_id,
            github_event=github_event,
            action=ReviewAction.IGNORED,
            pr=None,
            after_sha=str(after_sha) if after_sha else None,
            raw=payload,
        )

    return ReviewEvent(
        delivery_id=delivery_id,
        github_event=github_event,
        action=ReviewAction.IGNORED,
        pr=None,
        after_sha=None,
        raw=payload,
    )


def event_dedupe_key(event: ReviewEvent) -> str:
    """Identify a logical event across webhook and polling deliveries."""
    context = event.raw.get("nyanpasu")
    if event.github_event == "pull_request" and event.pr is not None:
        action = str(event.raw.get("action") or event.github_event)
        if action == "synchronize":
            return f"pull_request:synchronize:{event.pr.key}:{event.after_sha}"
        if action == "opened":
            return f"pull_request:{action}:{event.pr.key}:{event.after_sha or event.pr.head_sha}"
        # Separate deliveries can be deliberate requests on the same PR head.
        return f"pull_request:{action}:{event.pr.key}:{event.delivery_id}"
    if isinstance(context, dict):
        for field, item_field in (("comment_id", "comment"), ("pull_request_review_id", "review")):
            value = context.get(field)
            item = event.raw.get(item_field)
            if value and isinstance(item, dict):
                version = json.dumps(
                    [
                        item.get("updated_at") or item.get("submitted_at") or item.get("created_at") or "",
                        item.get("body") or "",
                    ],
                    ensure_ascii=False,
                )
                digest = hashlib.sha256(version.encode("utf-8")).hexdigest()
                return f"{event.github_event}:{value}:{digest}"
        repo_event_id = context.get("repo_event_id")
        if repo_event_id:
            return f"{event.github_event}:{repo_event_id}"
    return event.delivery_id
