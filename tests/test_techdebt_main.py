import asyncio
import json

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ai_reviewer.techdebt import __main__ as entry
from ai_reviewer.techdebt.compare import make_comparer
from ai_reviewer.techdebt.history import decode_payload
from ai_reviewer.techdebt.issues import MissingLabelError
from ai_reviewer.techdebt.scan import RepoScan, make_github_client
from ai_reviewer.techdebt.tracked import make_matcher
from tests.techdebt_support import BOT, FakeGitHub, issue_json, make_payload, pfinding, report_issue

TODAY = "2026-12-10"
PREVIOUS_DATE = "2026-11-03"
TOKEN = "ghs_secret_token"


def _settings() -> entry.Settings:
    return entry.Settings(token=TOKEN, repo="o/r")


def _scan_output(*paths: str) -> dict:
    findings = [
        {
            "category": "python_cleanliness",
            "severity": "suggestion",
            "path": path,
            "summary": f"Problem in {path}",
            "recurring_pattern": "a pattern",
            "raised_by": "python_cleanliness_guidance",
        }
        for path in paths
    ]
    return {"stack": "python", "files_examined": ["model-claims.py"], "overall": "Fine.", "findings": findings}


def _scanner(output: dict, reads: tuple[str, ...] = (), seen: list | None = None) -> Agent:
    """A scanner that reads ``reads`` with a stand-in get_file_contents tool and then answers."""
    steps = iter([*[("read", path) for path in reads], ("answer", None)])

    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append(json.dumps([str(p) for m in messages for p in m.parts], default=str))
        kind, path = next(steps)
        if kind == "read":
            return ModelResponse(parts=[ToolCallPart("get_file_contents", {"path": path})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    def get_file_contents(path: str) -> str:
        return "contents"

    return Agent(FunctionModel(respond), output_type=RepoScan, tools=[get_file_contents])


def _unused_scanner() -> Agent:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        raise AssertionError("scanner must not run")

    return Agent(FunctionModel(respond), output_type=RepoScan)


def _comparer(replies: list[str], seen: list | None = None) -> Agent:
    calls = iter(replies)

    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append("\n".join(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
        return ModelResponse(parts=[TextPart(next(calls))])

    return make_comparer(FunctionModel(respond))


def _comparison(matches: list[dict]) -> str:
    return json.dumps({"overall": "better", "overall_reasoning": "why", "matches": matches})


def _persisting(prev: str, cur: str) -> dict:
    return {
        "previous_id": f"{PREVIOUS_DATE}/{prev}",
        "current_id": f"{TODAY}/{cur}",
        "status": "persisting",
        "reasoning": "same",
    }


def _matcher(reply: str | None = None, seen: list | None = None) -> Agent:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append("\n".join(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
        if reply is None:
            raise RuntimeError("matcher is down")
        return ModelResponse(parts=[TextPart(reply)])

    return make_matcher(FunctionModel(respond))


def _links(*pairs: tuple[str, int]) -> str:
    return json.dumps(
        {"links": [{"finding_id": f"{TODAY}/{f}", "issue_number": n, "reasoning": "same"} for f, n in pairs]}
    )


def _run(github: FakeGitHub, scanner, comparer=None, matcher=None) -> int:
    async def go() -> int:
        async with make_github_client(TOKEN, transport=github.transport()) as client:
            return await entry.run_report(
                _settings(), client, scanner, comparer or _comparer([]), matcher or _matcher(_links()), TODAY
            )

    return asyncio.run(go())


def _previous_issue(first_scanned: str = "2026-09-01"):
    payload = make_payload(
        PREVIOUS_DATE,
        [pfinding(f"{PREVIOUS_DATE}/T1", path="src/a.py", summary="Old summary text", first_scanned=first_scanned)],
        files=["src/a.py", "src/old.py"],
    )
    return report_issue(5, payload)


def test_first_run_creates_one_labelled_issue_with_a_payload_and_no_comparison():
    github = FakeGitHub()
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",))) == 0
    assert len(github.created) == 1
    created = github.created[0]
    assert created["labels"] == ["ai-review"]
    assert created["title"] == "Tech debt scan 2026-12"
    payload = decode_payload(created["body"])
    assert payload.comparison is None
    assert payload.date == TODAY
    assert payload.commit_sha == "abc1234def"
    assert payload.files_examined == ["src/a.py"]  # from the tool call, not the model's claim
    assert [f.id for f in payload.findings] == [f"{TODAY}/T1"]


def test_a_prior_payload_feeds_the_scan_sample_and_the_comparison_but_not_the_scanner_findings():
    github = FakeGitHub([_previous_issue()])
    scanner_seen: list = []
    comparer_seen: list = []
    scanner = _scanner(_scan_output("src/a.py", "src/new.py"), reads=("src/a.py",), seen=scanner_seen)
    comparer = _comparer([_comparison([_persisting("T1", "T1")])], comparer_seen)
    assert _run(github, scanner, comparer) == 0

    assert "src/old.py" in scanner_seen[0]
    assert all("Old summary text" not in seen for seen in scanner_seen)
    assert "Old summary text" in comparer_seen[0]
    assert "2026-09-01" not in comparer_seen[0]  # first_scanned never reaches a model

    payload = decode_payload(github.created[0]["body"])
    assert payload.comparison.previous_issue == 5
    by_id = {f.id: f for f in payload.findings}
    assert by_id[f"{TODAY}/T1"].first_scanned == "2026-09-01"  # carried over by a verified persisting match
    assert by_id[f"{TODAY}/T2"].first_scanned == TODAY
    assert payload.comparison.new_ids == [f"{TODAY}/T2"]


def test_a_same_day_rerun_is_refused_before_any_scan_or_issue(capsys):
    earlier = report_issue(5, make_payload(TODAY))
    github = FakeGitHub([earlier])
    assert _run(github, _unused_scanner()) == 1
    assert github.created == []
    assert "already ran" in capsys.readouterr().err
    assert all(r.url.path != "/repos/o/r" for r in github.requests)


def test_an_issue_created_without_the_label_fails_the_run():
    github = FakeGitHub(drop_label=True)
    with pytest.raises(MissingLabelError):
        _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)))


def test_a_failed_scan_raises_and_writes_no_issue():
    scanner = _unused_scanner()  # raises when the scan starts
    github = FakeGitHub()
    with pytest.raises(AssertionError):
        _run(github, scanner)
    assert github.created == []


def test_a_comparison_with_unknown_ids_is_verified_not_retried():
    github = FakeGitHub([_previous_issue()])
    bad = _comparison([{"previous_id": "nope", "current_id": None, "status": "resolved", "reasoning": "r"}])
    seen: list = []
    code = _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), _comparer([bad], seen))
    assert code == 0 and len(seen) == 1
    payload = decode_payload(github.created[0]["body"])
    assert payload.comparison.matches[0].status == "not_rechecked"  # the old finding was never matched
    assert any("Dropped a match" in w for w in payload.comparison.warnings)


def test_a_run_only_reads_and_creates_one_issue():
    github = FakeGitHub([_previous_issue()])
    comparer = _comparer([_comparison([_persisting("T1", "T1")])])
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), comparer) == 0
    calls = {(r.method, r.url.path) for r in github.requests}
    assert calls <= {
        ("GET", "/repos/o/r"),
        ("GET", "/repos/o/r/commits/main"),
        ("GET", "/repos/o/r/issues"),
        ("POST", "/repos/o/r/issues"),
    }


def _human_issue(number: int = 20):
    return issue_json(number, "Tidy up a.py", user="alice", labels=("tech-debt",), title="Tidy a.py")


def test_open_issues_are_matched_and_shown_in_the_report_without_changing_the_payload():
    github = FakeGitHub(
        [_previous_issue(), _human_issue(), issue_json(21, "CLOSED-ISSUE-BODY", user="alice", state="closed")]
    )
    seen: list = []
    matcher = _matcher(_links(("T1", 20)), seen)
    assert (
        _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), _comparer([_comparison([])]), matcher)
        == 0
    )

    body = github.created[0]["body"]
    assert "| Tracked in |" in body and "#20 |" in body
    assert "1 of 1 findings look already raised" in body
    assert len(seen) == 1 and "Tidy a.py" in seen[0]
    assert (
        "CLOSED-ISSUE-BODY" not in seen[0] and '"number": 5' not in seen[0]
    )  # no closed issues, no earlier scan reports
    assert [f.id for f in decode_payload(body).findings] == [f"{TODAY}/T1"]


def test_the_matcher_is_not_called_when_there_are_no_open_issues_to_match():
    seen: list = []
    github = FakeGitHub()
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), matcher=_matcher(_links(), seen)) == 0
    assert seen == []
    assert "Tracked in" not in github.created[0]["body"]


def test_a_failed_matcher_adds_a_notice_and_still_creates_the_report():
    github = FakeGitHub([_human_issue()])
    code = _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), matcher=_matcher(None))
    assert code == 0 and len(github.created) == 1
    body = github.created[0]["body"]
    assert (
        "check for existing open issues failed (UnexpectedModelBehavior)" in body
        or "check for existing open issues failed" in body
    )
    assert "Tracked in" not in body


def test_a_failed_issue_listing_adds_a_notice_and_still_creates_the_report(monkeypatch):
    async def broken(client, repo, limit):
        raise RuntimeError("boom")

    monkeypatch.setattr(entry, "list_open_issues", broken)
    github = FakeGitHub()
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",))) == 0
    assert "check for existing open issues failed (RuntimeError)" in github.created[0]["body"]


def test_missing_required_environment_exits(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("REPO", "o/r")
    with pytest.raises(SystemExit):
        entry.read_settings()


def test_settings_defaults(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("REPO", "o/r")
    for name in ("MAX_FILES", "BOT_LOGIN"):
        monkeypatch.delenv(name, raising=False)
    settings = entry.read_settings()
    assert (settings.max_files, settings.bot_login) == (25, BOT)
