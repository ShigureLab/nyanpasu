from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from nyanpasu_github.gh import gh_json

if TYPE_CHECKING:
    from collections.abc import Mapping


def automated_contribution(author: dict, body: str, agent_login: str | None) -> bool:
    login = (author.get("login") or "").casefold()
    return bool(
        author.get("type") == "Bot"
        or login == (agent_login or "").casefold()
        or re.search(r"(?:^|[-_])bot(?:$|[-_])", login)
        or re.search(
            r"<sup>\s*(?:this comment is replied by codex\b|powered by (?:<a [^>]+>)?nyanpasu\b)", body, re.IGNORECASE
        )
    )


def review_participation(repo: str, category: str, item: dict, agent_login: str | None) -> dict | None:
    author = item.get("user") or {}
    body = (item.get("body") or "").strip()
    state = (item.get("state") or "").lower()
    stamp = item.get("updated_at") or item.get("submitted_at") or item.get("created_at")
    if (
        category not in {"inline comment", "review"}
        or author.get("type") != "User"
        or not author.get("login")
        or automated_contribution(author, body, agent_login)
        or not (body or state in {"approved", "changes_requested"})
        or state in {"pending", "dismissed"}
        or not stamp
        or not item.get("html_url")
    ):
        return None
    return {
        "repository": repo,
        "actor": author["login"],
        "role": state or category,
        "path": item.get("path") or "",
        "detail": body[:4000],
        "observed_at": stamp,
        "url": item["html_url"],
    }


def fetch_review_feedback(
    repo: str, number: int, *, agent_login: str | None, cutoff: float, gh_env: Mapping[str, str] | None
) -> list[dict[str, Any]]:
    """Recover original feedback bodies absent from native history, bounded by source completion."""
    records = []
    for endpoint, category in (
        (f"repos/{repo}/pulls/{number}/reviews", "review"),
        (f"repos/{repo}/pulls/{number}/comments", "inline comment"),
        (f"repos/{repo}/issues/{number}/comments", "comment"),
    ):
        pages = gh_json(["api", "--paginate", "--slurp", endpoint + "?per_page=100"], env=gh_env)
        for page in pages:
            for item in page:
                author = item.get("user") or {}
                body = item.get("body") or ""
                if automated_contribution(author, body, agent_login):
                    continue
                created = item.get("created_at") or item.get("submitted_at")
                updated = item.get("updated_at") or created
                state = item.get("state", "").upper()
                recorded_review = category == "review" and state in {"APPROVED", "CHANGES_REQUESTED"}
                if (not body.strip() and not recorded_review) or created is None:
                    continue
                if any(datetime.fromisoformat(value).timestamp() > cutoff for value in (created, updated)):
                    continue
                records.append(
                    {
                        "kind": "github_feedback",
                        "title": f"GitHub {category} by {author.get('login') or 'unknown author'}",
                        "origin": "github",
                        "reference": item["html_url"],
                        "blocks": [
                            json.dumps(
                                {
                                    "author": author.get("login"),
                                    "account_type": author.get("type"),
                                    "created_at": created,
                                    "updated_at": updated,
                                    "url": item["html_url"],
                                    "body": body,
                                    "state": state,
                                    "path": item.get("path"),
                                },
                                ensure_ascii=False,
                            )
                        ],
                    }
                )
                if point := review_participation(repo, category, item, agent_login):
                    records[-1]["participation"] = point
    return sorted(records, key=lambda item: (json.loads(item["blocks"][0])["created_at"], item["reference"]))
