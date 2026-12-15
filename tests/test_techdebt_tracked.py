import asyncio
import json

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ai_reviewer.techdebt.history import PAYLOAD_MARKER
from ai_reviewer.techdebt.tracked import (
    BODY_CHARS,
    MAX_LINKS_PER_FINDING,
    REASONING_CHARS,
    Candidate,
    TrackedLink,
    TrackedOutput,
    build_input,
    candidates,
    find_tracked,
    make_matcher,
    verify,
)
from tests.techdebt_support import issue_json, make_payload, pfinding

DATE = "2026-12-10"
F1, F2 = f"{DATE}/T1", f"{DATE}/T2"


def _findings():
    return [pfinding(F1, path="src/a.py", first_scanned="2026-09-01"), pfinding(F2, path="src/b.py")]


def _issues():
    return [
        Candidate(number=7, title="Fix a", labels=["bug"], body="b"),
        Candidate(number=8, title="Fix b", labels=[], body="b"),
    ]


def _link(finding_id, number, why="r"):
    return TrackedLink(finding_id=finding_id, issue_number=number, reasoning=why)


def test_candidates_leave_out_pull_requests_and_scan_reports():
    raw = [
        issue_json(1, "plain body", user="alice", labels=("bug",), title="Real"),
        issue_json(2, "a PR", pull_request=True),
        issue_json(3, f"report {PAYLOAD_MARKER}{{}} -->"),
        issue_json(4, None, user="bob", labels=()),
    ]
    result = candidates(raw)
    assert [(c.number, c.title, c.labels) for c in result] == [(1, "Real", ["bug"]), (4, "An issue", [])]
    assert result[1].body == ""


def test_candidate_bodies_are_cut():
    result = candidates([issue_json(1, "x" * 5000, user="alice")])
    assert len(result[0].body) == BODY_CHARS


def test_model_input_has_no_first_scanned():
    data = build_input(_findings(), _issues())
    assert "first_scanned" not in data and "2026-09-01" not in data
    parsed = json.loads(data)
    assert [f["id"] for f in parsed["findings"]] == [F1, F2]
    assert [i["number"] for i in parsed["open_issues"]] == [7, 8]


def test_good_links_pass_through_grouped_by_finding():
    out = TrackedOutput(links=[_link(F1, 7), _link(F1, 8), _link(F2, 8)])
    result = verify(out, _findings(), _issues())
    assert {k: [link.issue_number for link in v] for k, v in result.items()} == {F1: [7, 8], F2: [8]}


def test_unknown_ids_and_repeated_pairs_are_dropped():
    out = TrackedOutput(links=[_link("nope", 7), _link(F1, 99), _link(F1, 7), _link(F1, 7, "again")])
    result = verify(out, _findings(), _issues())
    assert list(result) == [F1]
    assert [(link.issue_number, link.reasoning) for link in result[F1]] == [(7, "r")]


def test_links_per_finding_and_reasoning_length_are_capped():
    issues = [Candidate(number=n, title="t", labels=[], body="") for n in range(1, 8)]
    out = TrackedOutput(links=[_link(F1, n, "y" * 1000) for n in range(1, 8)])
    result = verify(out, _findings(), issues)
    assert len(result[F1]) == MAX_LINKS_PER_FINDING
    assert all(len(link.reasoning) <= REASONING_CHARS for link in result[F1])


def _matcher(reply: str, seen: list | None = None):
    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append(messages)
        return ModelResponse(parts=[TextPart(reply)])

    return make_matcher(FunctionModel(respond))


def test_find_tracked_runs_the_model_and_verifies_its_answer():
    reply = json.dumps(
        {
            "links": [
                {"finding_id": F1, "issue_number": 1, "reasoning": "same"},
                {"finding_id": F1, "issue_number": 42, "reasoning": "bogus"},
            ]
        }
    )
    seen: list = []
    payload = make_payload(DATE, _findings(), ["src/a.py"])
    result = asyncio.run(find_tracked(_matcher(reply, seen), payload, [issue_json(1, "text", user="alice")]))
    assert {k: [link.issue_number for link in v] for k, v in result.items()} == {F1: [1]}
    assert len(seen) == 1


def test_find_tracked_skips_the_model_without_findings_or_candidates():
    seen: list = []
    matcher = _matcher('{"links": []}', seen)
    payload = make_payload(DATE, _findings(), ["src/a.py"])
    only_prs = [issue_json(2, "a PR", pull_request=True)]
    assert asyncio.run(find_tracked(matcher, payload, only_prs)) == {}
    assert asyncio.run(find_tracked(matcher, payload, [])) == {}
    empty = make_payload(DATE, [], [])
    assert asyncio.run(find_tracked(matcher, empty, [issue_json(1, "x", user="alice")])) == {}
    assert seen == []
