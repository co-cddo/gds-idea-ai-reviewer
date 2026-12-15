"""GitHub REST calls for issues: list by label (history), list open issues (any label), create one."""

import httpx

REVIEW_LABEL = "ai-review"


class MissingLabelError(Exception):
    """GitHub created the issue without the label, so later runs could not find it as history."""


async def list_issues(client: httpx.AsyncClient, repo: str, limit: int) -> list[dict]:
    """Return the newest ``limit`` issues labelled ``ai-review`` (pull requests included), newest first.

    ``limit`` is at most GitHub's page size of 100, so one request is enough.
    """
    response = await client.get(
        f"/repos/{repo}/issues",
        params={"labels": REVIEW_LABEL, "state": "all", "sort": "created", "direction": "desc", "per_page": limit},
    )
    response.raise_for_status()
    return response.json()


async def list_open_issues(client: httpx.AsyncClient, repo: str, limit: int) -> list[dict]:
    """Return the ``limit`` most recently updated open issues, whatever their labels (pull requests included).

    ``limit`` is at most GitHub's page size of 100, so one request is enough.
    """
    response = await client.get(
        f"/repos/{repo}/issues",
        params={"state": "open", "sort": "updated", "direction": "desc", "per_page": limit},
    )
    response.raise_for_status()
    return response.json()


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
