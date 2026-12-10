import asyncio
import json

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ai_reviewer.techdebt import __main__ as entry
from ai_reviewer.techdebt.compare import make_comparer
from ai_reviewer.techdebt.history import PAYLOAD_MARKER, decode_payload
from ai_reviewer.techdebt.issues import FAILURE_MARKER
from ai_reviewer.techdebt.scan import RepoScan, make_github_client
from tests.techdebt_support import BOT, FakeGitHub, issue_json, make_payload, pfinding, report_issue

TODAY = "2026-12-10"
PREVIOUS_DATE = "2026-11-03"
TOKEN = "ghs_secret_token"


def _settings(**kwargs) -> entry.Settings:
    return entry.Settings(token=TOKEN, repo="o/r", **kwargs)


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


def _failing_scanner(exc: Exception) -> Agent:
    def respond(messages, info: AgentInfo) -> ModelResponse:
        raise exc

    return Agent(FunctionModel(respond), output_type=RepoScan)


def _comparer(replies: list[str], seen: list | None = None) -> Agent:
    calls = iter(replies)

    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append("\n".join(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
        return ModelResponse(parts=[TextPart(next(calls))])

    return make_comparer(FunctionModel(respond))


def _comparison(matches: list[dict]) -> str:
    return json.dumps({"overall": "better", "overall_reasoning": "why", "categories": [], "matches": matches})


def _persisting(prev: str, cur: str) -> dict:
    return {
        "previous_id": f"{PREVIOUS_DATE}/{prev}",
        "current_id": f"{TODAY}/{cur}",
        "status": "persisting",
        "reasoning": "same",
    }


def _run(github: FakeGitHub, scanner, comparer=None, settings=None) -> int:
    async def go() -> int:
        async with make_github_client(TOKEN, transport=github.transport()) as client:
            return await entry.execute(settings or _settings(), client, scanner, comparer or _comparer([]), TODAY)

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
    assert _run(github, _failing_scanner(AssertionError("scanner must not run"))) == 1
    assert github.created == []
    assert "already ran" in capsys.readouterr().err
    assert all(r.url.path != "/repos/o/r" for r in github.requests)


def test_a_failed_scan_opens_a_failure_issue_without_payload_or_token():
    github = FakeGitHub()
    settings = _settings(server_url="https://github.example", run_id="77")
    exc = RuntimeError(f"boom using {TOKEN} " + "x" * 800)
    assert _run(github, _failing_scanner(exc), settings=settings) == 1
    assert len(github.created) == 1
    created = github.created[0]
    assert created["title"] == "Tech debt scan failed 2026-12"
    assert created["labels"] == ["ai-review"]
    body = created["body"]
    assert FAILURE_MARKER in body
    assert PAYLOAD_MARKER not in body
    assert TOKEN not in body
    assert "RuntimeError" in body
    assert "https://github.example/o/r/actions/runs/77" in body
    assert len(body) < 1_000


def test_a_second_failure_comments_on_the_open_failure_issue():
    existing = issue_json(7, f"{FAILURE_MARKER}\nearlier failure")
    github = FakeGitHub([existing])
    assert _run(github, _failing_scanner(RuntimeError("again"))) == 1
    assert github.created == []
    assert [number for number, _ in github.comments] == [7]


def test_a_failure_issue_that_cannot_be_written_still_exits_non_zero(capsys):
    github = FakeGitHub()
    github.fail_issue_creation = True
    assert _run(github, _failing_scanner(RuntimeError("boom"))) == 1
    assert "could not write the failure issue" in capsys.readouterr().err


def test_an_issue_created_without_the_label_fails_the_run():
    github = FakeGitHub(drop_label=True)
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",))) == 1


def test_a_failed_overflow_comment_only_warns(monkeypatch, capsys):
    monkeypatch.setattr(entry, "render", lambda payload, notices=None: ("body", ["more 1", "more 2"]))
    github = FakeGitHub(fail_comments=True)
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",))) == 0
    assert len(github.created) == 1
    assert "could not post overflow comment" in capsys.readouterr().err


def test_overflow_comments_go_on_the_new_issue(monkeypatch):
    monkeypatch.setattr(entry, "render", lambda payload, notices=None: ("body", ["more 1", "more 2"]))
    github = FakeGitHub()
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",))) == 0
    assert github.comments == [(101, "more 1"), (101, "more 2")]


def test_comparison_with_unknown_ids_is_retried_once_then_succeeds():
    github = FakeGitHub([_previous_issue()])
    bad = _comparison([{"previous_id": "nope", "current_id": None, "status": "resolved", "reasoning": "r"}])
    good = _comparison([_persisting("T1", "T1")])
    seen: list = []
    code = _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), _comparer([bad, good], seen))
    assert code == 0
    assert len(seen) == 2


def test_comparison_that_stays_invalid_fails_the_run_with_a_failure_issue():
    github = FakeGitHub([_previous_issue()])
    bad = _comparison([{"previous_id": "nope", "current_id": None, "status": "resolved", "reasoning": "r"}])
    code = _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), _comparer([bad, bad, bad]))
    assert code == 1
    assert [c["title"] for c in github.created] == ["Tech debt scan failed 2026-12"]


def test_a_run_only_reads_and_creates_issues_and_comments():
    github = FakeGitHub([_previous_issue()])
    comparer = _comparer([_comparison([_persisting("T1", "T1")])])
    assert _run(github, _scanner(_scan_output("src/a.py"), reads=("src/a.py",)), comparer) == 0
    calls = {(r.method, r.url.path) for r in github.requests}
    assert calls <= {
        ("GET", "/repos/o/r"),
        ("GET", "/repos/o/r/commits/main"),
        ("GET", "/repos/o/r/issues"),
        ("POST", "/repos/o/r/issues"),
        ("POST", "/repos/o/r/issues/101/comments"),
    }


def test_missing_required_environment_exits(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("REPO", "o/r")
    with pytest.raises(SystemExit):
        entry.read_settings()


def test_settings_defaults(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("REPO", "o/r")
    for name in ("MAX_FILES", "BOT_LOGIN", "GITHUB_SERVER_URL", "GITHUB_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    settings = entry.read_settings()
    assert (settings.max_files, settings.bot_login) == (25, BOT)
