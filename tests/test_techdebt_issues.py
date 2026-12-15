import asyncio

from ai_reviewer.techdebt.issues import list_issues, list_open_issues
from ai_reviewer.techdebt.scan import make_github_client
from tests.techdebt_support import FakeGitHub, issue_json


def _list(github: FakeGitHub, call, limit: int = 100) -> list[dict]:
    async def go():
        async with make_github_client("t", transport=github.transport()) as client:
            return await call(client, "o/r", limit)

    return asyncio.run(go())


def test_open_issues_ignore_labels_and_closed_issues():
    github = FakeGitHub(
        [
            issue_json(1, "x", labels=(), user="someone"),
            issue_json(2, "x", labels=("bug",), user="someone"),
            issue_json(3, "x", labels=("ai-review",), state="closed"),
        ]
    )
    assert [i["number"] for i in _list(github, list_open_issues)] == [1, 2]
    request = github.requests[0]
    assert request.url.params["state"] == "open"
    assert "labels" not in request.url.params


def test_open_issues_respect_the_limit():
    github = FakeGitHub([issue_json(n, "x", labels=()) for n in range(1, 6)])
    assert len(_list(github, list_open_issues, limit=3)) == 3


def test_history_listing_still_filters_by_label():
    github = FakeGitHub([issue_json(1, "x", labels=()), issue_json(2, "x", labels=("ai-review",))])
    assert [i["number"] for i in _list(github, list_issues)] == [2]
