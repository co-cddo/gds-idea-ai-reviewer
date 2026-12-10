import asyncio

import pytest

from ai_reviewer.techdebt.history import (
    HISTORY_ISSUES,
    HISTORY_SCAN_LIMIT,
    decode_payload,
    encode_payload,
    load_history,
)
from ai_reviewer.techdebt.issues import MissingLabelError, create_issue, find_open_failure_issue
from ai_reviewer.techdebt.scan import make_github_client
from tests.techdebt_support import BOT, FakeGitHub, issue_json, make_payload, pfinding, report_issue


def _load(github: FakeGitHub, bot: str = BOT):
    async def go():
        async with make_github_client("t", github.transport()) as client:
            return await load_history(client, "o/r", bot)

    return asyncio.run(go())


def test_payload_round_trips_with_comment_closers_in_text():
    finding = pfinding(summary="uses --> and -- and --- in text")
    payload = make_payload(findings=[finding])
    encoded = encode_payload(payload)
    assert encoded.count("-->") == 1 and encoded.endswith("-->")
    assert decode_payload(f"intro\n\n{encoded}") == payload


def test_decode_returns_none_without_marker_and_raises_for_a_bad_payload():
    assert decode_payload("just text") is None
    with pytest.raises(ValueError):
        decode_payload("<!-- ai-reviewer:techdebt-payload {not json} -->")
    with pytest.raises(ValueError):
        decode_payload('<!-- ai-reviewer:techdebt-payload {"schema_version": 1} -->')
    with pytest.raises(ValueError, match="schema_version"):
        decode_payload(encode_payload(make_payload()).replace('"schema_version":1', '"schema_version":2'))


def test_history_ignores_prs_unmarked_other_authors_and_failure_issues():
    good = make_payload("2026-11-03")
    github = FakeGitHub(
        [
            report_issue(9, make_payload("2026-11-20"), pull_request=True),
            issue_json(8, "A human wrote this"),
            report_issue(7, make_payload("2026-11-19"), user="someone-else"),
            issue_json(6, "failure\n<!-- ai-reviewer:techdebt-failure -->"),
            report_issue(5, good),
        ]
    )
    history = _load(github)
    assert [e.issue for e in history.entries] == [5]
    assert history.previous.payload == good
    assert history.warnings == []


def test_unreadable_payload_warns_and_falls_back_to_an_older_one():
    github = FakeGitHub(
        [
            issue_json(7, "text <!-- ai-reviewer:techdebt-payload {broken} -->"),
            report_issue(5, make_payload("2026-10-03")),
        ]
    )
    history = _load(github)
    assert [e.issue for e in history.entries] == [5]
    assert len(history.warnings) == 1 and "#7" in history.warnings[0]


def test_only_unreadable_payloads_means_first_run_with_a_warning():
    history = _load(FakeGitHub([issue_json(7, "<!-- ai-reviewer:techdebt-payload {broken} -->")]))
    assert history.previous is None and len(history.warnings) == 1


def test_history_stops_after_enough_valid_payloads():
    issues = [report_issue(100 - i, make_payload(f"2026-0{i + 1}-01")) for i in range(6)]
    history = _load(FakeGitHub(issues))
    assert len(history.entries) == HISTORY_ISSUES
    assert [e.issue for e in history.entries] == [100, 99, 98]


def test_history_pages_through_unrelated_issues_up_to_the_scan_limit():
    noise = [issue_json(500 - i, "unrelated") for i in range(25)]
    github = FakeGitHub([*noise, report_issue(7, make_payload("2026-10-03"))])
    history = _load(github)
    assert [e.issue for e in history.entries] == [7]
    pages = [r.url.params["page"] for r in github.requests if r.url.path.endswith("/issues")]
    assert pages == ["1", "2", "3"]

    far = FakeGitHub(
        [*[issue_json(900 - i, "unrelated") for i in range(HISTORY_SCAN_LIMIT)], report_issue(7, make_payload())]
    )
    assert _load(far).previous is None


def test_history_requests_the_review_label_newest_first():
    github = FakeGitHub()
    _load(github)
    params = github.requests[0].url.params
    assert (params["labels"], params["state"], params["direction"]) == ("ai-review", "all", "desc")


def test_create_issue_fails_loudly_when_the_label_is_dropped():
    github = FakeGitHub(drop_label=True)

    async def go():
        async with make_github_client("t", github.transport()) as client:
            await create_issue(client, "o/r", "t", "b")

    with pytest.raises(MissingLabelError):
        asyncio.run(go())


def test_find_open_failure_issue_checks_marker_and_author():
    marker = "<!-- ai-reviewer:techdebt-failure -->"
    github = FakeGitHub(
        [
            issue_json(4, f"x {marker}", user="someone-else"),
            issue_json(3, "no marker"),
            issue_json(2, f"x {marker}"),
        ]
    )

    async def go():
        async with make_github_client("t", github.transport()) as client:
            return await find_open_failure_issue(client, "o/r", BOT, 30)

    assert asyncio.run(go()) == 2
