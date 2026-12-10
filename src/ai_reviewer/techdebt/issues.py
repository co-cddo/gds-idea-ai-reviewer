"""GitHub REST calls for issues. A run only lists issues and creates issues and comments."""

from collections.abc import AsyncIterator

import httpx

REVIEW_LABEL = "ai-review"
FAILURE_MARKER = "<!-- ai-reviewer:techdebt-failure -->"
PAGE_SIZE = 10


class MissingLabelError(Exception):
    """GitHub created the issue without the label, so later runs could not find it as history."""


async def iter_issues(
    client: httpx.AsyncClient, repo: str, *, labels: str, state: str, limit: int
) -> AsyncIterator[dict]:
    """Yield up to ``limit`` issues (pull requests included), newest first, fetching one page at a time."""
    seen = 0
    page = 1
    while seen < limit:
        response = await client.get(
            f"/repos/{repo}/issues",
            params={
                "labels": labels,
                "state": state,
                "sort": "created",
                "direction": "desc",
                "per_page": PAGE_SIZE,
                "page": page,
            },
        )
        response.raise_for_status()
        items = response.json()
        for item in items:
            if seen >= limit:
                return
            seen += 1
            yield item
        if len(items) < PAGE_SIZE:
            return
        page += 1


async def create_issue(client: httpx.AsyncClient, repo: str, title: str, body: str) -> dict:
    """Create an issue labelled ``ai-review`` and return GitHub's response.

    Raises:
        MissingLabelError: If the response does not carry the label.
    """
    response = await client.post(f"/repos/{repo}/issues", json={"title": title, "body": body, "labels": [REVIEW_LABEL]})
    response.raise_for_status()
    issue = response.json()
    names = [label if isinstance(label, str) else label.get("name") for label in issue.get("labels", [])]
    if REVIEW_LABEL not in names:
        raise MissingLabelError(
            f"Issue #{issue.get('number')} was created without the '{REVIEW_LABEL}' label; "
            "check the label exists in the repository and the token may apply it"
        )
    return issue


async def create_comment(client: httpx.AsyncClient, repo: str, number: int, body: str) -> None:
    """Add a comment to an issue."""
    response = await client.post(f"/repos/{repo}/issues/{number}/comments", json={"body": body})
    response.raise_for_status()


async def find_open_failure_issue(client: httpx.AsyncClient, repo: str, bot_login: str, limit: int) -> int | None:
    """Return the number of an open failure issue written by ``bot_login``, or None."""
    async for issue in iter_issues(client, repo, labels=REVIEW_LABEL, state="open", limit=limit):
        if "pull_request" in issue or (issue.get("user") or {}).get("login") != bot_login:
            continue
        if FAILURE_MARKER in (issue.get("body") or ""):
            return issue["number"]
    return None
