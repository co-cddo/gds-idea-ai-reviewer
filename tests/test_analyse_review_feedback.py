"""Test the review-outcome analyser: payload, verification, records, reports and reruns (offline, stub models)."""

import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "analyse_review_feedback.py"
_spec = importlib.util.spec_from_file_location("analyse_review_feedback", _SCRIPT)
analyser = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(analyser)

BOT = "gds-idea-ai-reviewer[bot]"
BASE = "a" * 40
HEAD = "b" * 40
COMMIT = "c" * 40
REVIEW_BODY = "1. Critical: Missing input check in src/a.py\n2. Nit: rename the helper in src/b.py"
COMPARE_URL = f"https://github.com/o/r/compare/{BASE}...{HEAD}"


def _item(item_id: int, source: str = "conversation", body: str = "hello", **extra) -> dict:
    return {
        "source": source,
        "id": item_id,
        "url": f"https://github.com/o/r/pull/7#c{item_id}",
        "author": "bob",
        "author_type": "User",
        "author_is_pr_author": False,
        "created_at": "2026-10-01T12:00:00Z",
        "body": body,
        "path": None,
        "line": None,
        "diff_hunk": None,
        "in_reply_to_id": None,
        **extra,
    }


def _file(path: str = "src/a.py", patch: str | None = "@@ -1 +1,3 @@\n+check", omitted: str | None = None) -> dict:
    return {
        "path": path,
        "status": "modified",
        "additions": 3,
        "deletions": 0,
        "patch": patch,
        "patch_omitted": omitted,
    }


def _changes(files: list[dict] | None = None, complete: bool = True) -> dict:
    return {
        "base_sha": BASE,
        "head_sha": HEAD,
        "compare_url": COMPARE_URL,
        "complete": complete,
        "commits": [
            {
                "sha": COMMIT,
                "url": f"https://github.com/o/r/commit/{COMMIT}",
                "date": "2026-10-02T09:00:00Z",
                "message": "Add input check for a.py",
            }
        ],
        "files": [_file()] if files is None else files,
    }


def _bundle(
    number: int = 7,
    items: list[dict] | None = None,
    status: str = "ok",
    changes: dict | None = None,
    ai_review: bool = True,
) -> dict:
    if status == "ok" and changes is None:
        changes = _changes()
    return {
        "repo": "o/r",
        "pr_number": number,
        "pr_url": f"https://github.com/o/r/pull/{number}",
        "pr_title": "A PR",
        "pr_state": "open",
        "pr_author": "carol",
        "ai_review": {
            **_item(100, "review_body", REVIEW_BODY, author=BOT, author_type="Bot"),
            "url": "https://github.com/o/r/pull/7#pullrequestreview-100",
            "commit_id": BASE,
        }
        if ai_review
        else None,
        "human_items": [_item(11, body="Fixed the missing input check, thanks")] if items is None else items,
        "changes_status": status,
        "changes": changes if status == "ok" else None,
    }


def _finding(fid: str = "F1", outcome: str = "no_signal", evidence: str = "none", refs=(), **extra) -> dict:
    return {
        "finding_id": fid,
        "title": f"Title {fid}",
        "severity": "Critical",
        "review_quote": "Missing input check in src/a.py",
        "files": ["src/a.py"],
        "outcome": outcome,
        "evidence": evidence,
        "evidence_refs": list(refs),
        "reasoning": "because",
        **extra,
    }


def _comment_ref(ref: str = "conversation:11", quote: str | None = "Fixed the missing input check") -> dict:
    return {"kind": "comment", "ref": ref, "quote": quote}


def _feedback(ref: str = "conversation:11", sentiment: str = "positive", **extra) -> dict:
    return {
        "ref": ref,
        "sentiment": sentiment,
        "topic": "usefulness",
        "finding_id": "F1",
        "quote": "Fixed the missing input check",
        **extra,
    }


def _record(findings: list[dict], feedback: list[dict] | None = None, bundle: dict | None = None) -> dict:
    assessment = analyser.PRAssessment.model_validate({"findings": findings, "reviewer_feedback": feedback or []})
    return analyser.build_record(assessment, bundle or _bundle())


def _finding_of(record: dict, fid: str = "F1") -> dict:
    return next(f for f in record["findings"] if f["finding_id"] == fid)


def _stub(findings: list[dict] | None = None, feedback: list[dict] | None = None):
    output = {"findings": findings if findings is not None else [_finding()], "reviewer_feedback": feedback or []}
    return analyser.Agent(TestModel(custom_output_args=output), output_type=analyser.PRAssessment)


# --- selection and payload (conditions 6, 11) ---


def test_select_bundles_assesses_comment_free_prs_with_changes_and_counts_skips() -> None:
    """A PR with changes but no comments is assessed; PRs with nothing to assess are skipped and counted."""
    changes_only = _bundle(1, items=[])
    comments_only = _bundle(2, status="none")
    nothing = _bundle(3, items=[], status="none")
    unavailable_no_items = _bundle(4, items=[], status="unavailable")
    unavailable_with_items = _bundle(5, status="unavailable")
    no_review = _bundle(6, ai_review=False, items=[], status="none")

    eligible, skips = analyser.select_bundles(
        [changes_only, comments_only, nothing, unavailable_no_items, unavailable_with_items, no_review]
    )

    assert [b["pr_number"] for b in eligible] == [1, 2, 5]
    assert skips == {"no_ai_review": 1, "nothing_after_review": 1, "changes_unavailable_no_items": 1}


def test_build_payload_trims_hunks_and_bodies_and_adds_refs() -> None:
    """The payload gives each item a stable ref, a trimmed hunk and a capped body."""
    hunk = "\n".join(f"line{n}" for n in range(10))
    item = _item(12, "inline", "x" * 5000, diff_hunk=hunk, path="src/a.py", line=3, in_reply_to_id=9)

    payload = analyser.build_payload(_bundle(items=[item]))

    sent = payload["items"][0]
    assert sent["ref"] == "inline:12"
    assert sent["diff_hunk"].splitlines() == [f"line{n}" for n in range(10 - analyser.HUNK_LINES, 10)]
    assert len(sent["body"]) == analyser.MAX_BODY_CHARS
    assert sent["in_reply_to"] == "inline:9"
    assert payload["ai_review"]["body"] == REVIEW_BODY
    assert payload["changes"]["commits"][0]["message"] == "Add input check for a.py"
    assert payload["changes"]["files"][0]["patch"].startswith("@@")
    assert "changes_notice" not in payload


@pytest.mark.parametrize(
    "bundle",
    [
        _bundle(changes=_changes([_file(patch="@@\n+x", omitted="file_cap")])),
        _bundle(changes=_changes([_file(patch=None, omitted="total_cap")])),
        _bundle(changes=_changes(complete=False)),
        _bundle(status="unavailable"),
    ],
    ids=["file_cap", "total_cap", "incomplete", "unavailable"],
)
def test_payload_includes_changes_notice_when_changes_are_partial(bundle: dict) -> None:
    """The model is told when patches are cut, the list is incomplete or the changes are missing."""
    payload = analyser.build_payload(bundle)

    assert payload["changes_notice"]


# --- verification (conditions 7-10, 17, 18) ---


def test_fabricated_evidence_is_dropped_and_finding_becomes_no_signal() -> None:
    """Refs matching nothing in the PR, or quotes not in the cited text, are dropped; the claim falls to no_signal."""
    refs = [
        _comment_ref("conversation:999"),
        _comment_ref("conversation:11", "this text is not in the comment"),
        {"kind": "commit", "ref": "d" * 40, "quote": "Add input check for a.py"},
        {"kind": "commit", "ref": COMMIT, "quote": "not in the message"},
        {"kind": "file", "ref": "src/nowhere.py", "quote": None},
    ]

    record = _record([_finding(outcome="acted_on", evidence="stated", refs=refs)])

    finding = _finding_of(record)
    assert finding["evidence_refs"] == []
    assert (finding["outcome"], finding["evidence"]) == ("no_signal", "none")
    assert finding["adjusted"] is True
    reasons = {a["reason"] for a in record["adjustments"]}
    assert {"comment_ref_dropped", "commit_ref_dropped", "file_ref_dropped"} <= reasons


def test_valid_comment_and_commit_evidence_is_kept_and_enriched_with_urls() -> None:
    """Verified refs survive with their URL, and a unique SHA prefix of seven characters or more matches."""
    refs = [_comment_ref(), {"kind": "commit", "ref": COMMIT[:7], "quote": "Add input check"}]

    record = _record([_finding(outcome="acted_on", evidence="stated", refs=refs)])

    finding = _finding_of(record)
    assert (finding["outcome"], finding["evidence"], finding["adjusted"]) == ("acted_on", "stated", False)
    by_kind = {r["kind"]: r for r in finding["evidence_refs"]}
    assert by_kind["comment"]["url"] == "https://github.com/o/r/pull/7#c11"
    assert by_kind["comment"]["author"] == "bob"
    assert by_kind["commit"]["url"] == f"https://github.com/o/r/commit/{COMMIT}"
    assert record["adjustments"] == []


@pytest.mark.parametrize(
    "body, quote",
    [
        (
            "**Suggestions item 1:** the PR description's Notes already cover this",
            "Suggestions item 1: the PR description's",
        ),
        ("Please see `get_data` and the [docs](https://example.com/x) first", "see get_data and the docs first"),
        ("the _helper_ is fine as it is", "the helper is fine"),
    ],
    ids=["bold_prefix", "code_and_link", "underscore"],
)
def test_quote_matching_ignores_markdown_marks(body: str, quote: str) -> None:
    """The model quotes the words of a comment without its Markdown; the quote still verifies."""
    bundle = _bundle(items=[_item(11, body=body)])
    ref = _comment_ref(quote=quote)

    record = _record([_finding(outcome="disputed", evidence="stated", refs=[ref])], bundle=bundle)

    finding = _finding_of(record)
    assert (finding["outcome"], finding["evidence"], finding["adjusted"]) == ("disputed", "stated", False)


def test_review_quote_ignores_markdown_marks() -> None:
    """A review_quote without the review's backticks is still verbatim."""
    bundle = _bundle()
    bundle["ai_review"]["body"] = "1. Critical: Missing `input` check in **src/a.py**"

    record = _record([_finding(review_quote="Missing input check in src/a.py")], bundle=bundle)

    assert _finding_of(record)["quote_unverified"] is False


def test_dropped_refs_record_the_failing_quote_and_reason() -> None:
    """An adjustment says which quote did not match, so the model's miss can be told from a real fabrication."""
    refs = [
        _comment_ref("conversation:11", "words nobody wrote"),
        _comment_ref("conversation:999"),
        {"kind": "file", "ref": "src/nowhere.py", "quote": None},
    ]

    record = _record([_finding(outcome="acted_on", evidence="stated", refs=refs)])

    details = [a["detail"] for a in record["adjustments"] if a["reason"].endswith("_ref_dropped")]
    assert 'quote not found in conversation:11: "words nobody wrote"' in details
    assert "conversation:999 is not a human comment after the review" in details
    assert "src/nowhere.py is not a changed file" in details


def test_stated_with_only_a_file_ref_is_downgraded_to_change_matches() -> None:
    """A patch-only match is never reported as stated."""
    refs = [{"kind": "file", "ref": "src/a.py", "quote": None}]

    record = _record([_finding(outcome="acted_on", evidence="stated", refs=refs)])

    finding = _finding_of(record)
    assert (finding["outcome"], finding["evidence"]) == ("acted_on", "change_matches")
    assert finding["adjusted"] is True
    assert finding["evidence_refs"][0]["url"] == f"{COMPARE_URL}#diff-{hashlib.sha256(b'src/a.py').hexdigest()}"
    assert "stated_downgraded_to_change_matches" in {a["reason"] for a in record["adjustments"]}


def test_change_matches_without_a_file_ref_becomes_no_signal() -> None:
    """change_matches needs a verified changed file."""
    refs = [{"kind": "file", "ref": "src/nowhere.py", "quote": None}]

    record = _record([_finding(outcome="acted_on", evidence="change_matches", refs=refs)])

    finding = _finding_of(record)
    assert (finding["outcome"], finding["evidence"]) == ("no_signal", "none")


def test_disputed_needs_a_stated_tier() -> None:
    """A dispute with only a patch match is not a dispute anyone said; it becomes no_signal."""
    refs = [{"kind": "file", "ref": "src/a.py", "quote": None}]

    record = _record([_finding(outcome="disputed", evidence="change_matches", refs=refs)])

    assert _finding_of(record)["outcome"] == "no_signal"


def test_answered_is_no_longer_an_outcome() -> None:
    """`answered` was folded into acted_on and disputed; the model cannot return it."""
    with pytest.raises(ValueError):
        _record([_finding(outcome="answered", evidence="stated", refs=[_comment_ref()])])


@pytest.mark.parametrize("reason", ["ai_wrong", "declined_valid", "deferred"])
def test_disputed_keeps_its_reason(reason: str) -> None:
    """A disputed finding stores the model's dispute reason."""
    record = _record([_finding(outcome="disputed", evidence="stated", refs=[_comment_ref()], dispute_reason=reason)])

    finding = _finding_of(record)
    assert (finding["outcome"], finding["dispute_reason"]) == ("disputed", reason)
    assert not finding["adjusted"]


def test_missing_dispute_reason_is_stored_as_none_without_failing() -> None:
    """No reason is reported as unspecified; the finding stays disputed."""
    record = _record([_finding(outcome="disputed", evidence="stated", refs=[_comment_ref()])])

    finding = _finding_of(record)
    assert finding["outcome"] == "disputed" and finding["dispute_reason"] is None
    assert "disputed (unspecified)" in analyser.render_pr_markdown(record)


def test_dispute_reason_is_cleared_when_the_outcome_is_not_disputed() -> None:
    """A reason on a finding that ends up acted_on, or downgraded to no_signal, is dropped."""
    acted = _finding("F1", "acted_on", "stated", [_comment_ref()], dispute_reason="ai_wrong")
    bad = _finding("F2", "disputed", "stated", [_comment_ref("conversation:999")], dispute_reason="deferred")

    record = _record([acted, bad])

    assert _finding_of(record)["dispute_reason"] is None
    assert _finding_of(record, "F2")["outcome"] == "no_signal"
    assert _finding_of(record, "F2")["dispute_reason"] is None


def test_code_confirmed_needs_a_surviving_file_or_commit_ref() -> None:
    """acted_on is code confirmed only when a changed file or a commit after the review backs it up."""
    commit = {"kind": "commit", "ref": COMMIT[:7], "quote": "Add input check"}
    file = {"kind": "file", "ref": "src/a.py", "quote": None}
    findings = [
        _finding("F1", "acted_on", "stated", [_comment_ref()]),
        _finding("F2", "acted_on", "stated", [_comment_ref(), file]),
        _finding("F3", "acted_on", "stated", [commit]),
        _finding("F4", "acted_on", "change_matches", [file]),
        _finding("F5", "disputed", "stated", [_comment_ref(), file]),
    ]

    record = _record(findings)

    confirmed = {f["finding_id"]: f["code_confirmed"] for f in record["findings"]}
    assert confirmed == {"F1": False, "F2": True, "F3": True, "F4": True, "F5": False}
    notes = {f["finding_id"]: analyser._notes(f) for f in record["findings"]}
    assert "stated only" in notes["F1"] and "code confirmed" in notes["F2"]
    assert "code confirmed" not in notes["F5"] and "stated only" not in notes["F5"]


@pytest.mark.parametrize(
    "bundle, finding_files",
    [
        (_bundle(changes=_changes([_file(omitted="file_cap")])), ["src/a.py"]),
        (_bundle(changes=_changes([_file(patch=None, omitted="no_patch")])), ["src/a.py"]),
        (_bundle(changes=_changes(complete=False)), ["src/b.py"]),
        (_bundle(status="unavailable"), ["src/b.py"]),
        (_bundle(), []),
        (_bundle(), ["uv.lock"]),
    ],
    ids=["file_cut", "file_no_patch", "incomplete", "unavailable", "no_files_named", "ignored_file"],
)
def test_not_addressed_becomes_no_signal_when_it_cannot_be_shown(bundle: dict, finding_files: list[str]) -> None:
    """not_addressed is only kept when the finding's files were fully visible and unchanged."""
    record = _record([_finding(outcome="not_addressed", files=finding_files)], bundle=bundle)

    finding = _finding_of(record)
    assert finding["outcome"] == "no_signal"
    assert finding["adjusted"] is True
    assert "not_addressed_unverifiable" in {a["reason"] for a in record["adjustments"]}


@pytest.mark.parametrize(
    "bundle, finding_files",
    [
        (_bundle(), ["src/b.py"]),
        (_bundle(status="none"), []),
        (_bundle(status="none"), ["src/b.py"]),
    ],
    ids=["unchanged_file_complete", "status_none_no_files", "status_none_with_files"],
)
def test_not_addressed_stays_when_the_code_visibly_did_not_change(bundle: dict, finding_files: list[str]) -> None:
    """A complete change set that leaves the file alone, or no changes at all, supports not_addressed."""
    record = _record([_finding(outcome="not_addressed", files=finding_files)], bundle=bundle)

    finding = _finding_of(record)
    assert (finding["outcome"], finding["evidence"], finding["adjusted"]) == ("not_addressed", "none", False)


def test_non_verbatim_review_quote_is_flagged_and_kept() -> None:
    """A review_quote that is not in the review body keeps the finding but flags it."""
    record = _record(
        [
            _finding("F1", review_quote="Missing   input\ncheck in src/a.py"),
            _finding("F2", review_quote="a sentence the review never wrote"),
        ]
    )

    assert _finding_of(record, "F1")["quote_unverified"] is False
    assert _finding_of(record, "F2")["quote_unverified"] is True
    assert len(record["findings"]) == 2


def test_reviewer_feedback_with_bad_ref_or_quote_is_dropped_and_recorded() -> None:
    """A feedback entry must point at a real human item and quote it."""
    feedback = [
        _feedback(),
        _feedback("conversation:999"),
        _feedback("conversation:11", quote="words nobody wrote"),
        _feedback("review_body:100"),
    ]

    record = _record([_finding()], feedback)

    assert [f["ref"] for f in record["reviewer_feedback"]] == ["conversation:11"]
    dropped = [a for a in record["adjustments"] if a["reason"] == "feedback_dropped"]
    assert len(dropped) == 3
    assert all(a["scope"] == "reviewer_feedback" for a in dropped)
    assert 'quote not found in conversation:11: "words nobody wrote"' in {a["detail"] for a in dropped}


def test_reviewer_feedback_with_unknown_finding_id_is_kept_with_id_cleared() -> None:
    """An unknown finding_id turns a specific entry into a whole-review entry."""
    record = _record([_finding()], [_feedback(finding_id="F9")])

    assert record["reviewer_feedback"][0]["finding_id"] is None
    assert record["reviewer_feedback"][0]["url"] == "https://github.com/o/r/pull/7#c11"
    assert "feedback_finding_cleared" in {a["reason"] for a in record["adjustments"]}


@pytest.mark.parametrize(
    "label, expected",
    [("Suggestions", "Suggestion"), ("Nits", "Nit"), ("nits", "Nit"), ("Critical", "Critical"), (None, None)],
)
def test_severity_plural_headings_are_singularised(label: str | None, expected: str | None) -> None:
    """The review's section headings are plural; each finding shows its own severity."""
    record = _record([_finding(severity=label)])

    assert _finding_of(record)["severity"] == expected


def test_record_holds_changes_summary_and_reactions() -> None:
    """The record summarises the changes and counts positive and negative feedback per finding."""
    feedback = [
        _feedback(),
        _feedback(sentiment="negative"),
        _feedback(sentiment="positive"),
        _feedback(finding_id=None),
    ]
    bundle = _bundle(items=[_item(11, body="Fixed the missing input check, thanks")])

    record = _record([_finding(), _finding("F2")], feedback, bundle)

    assert record["schema_version"] == analyser.SCHEMA_VERSION
    assert record["key"] == "o/r#7"
    assert record["changes_status"] == "ok"
    assert record["changes_summary"] == {"commits": 1, "files": 1, "files_cut": 0, "complete": True}
    assert _finding_of(record)["reactions"] == {"positive": 2, "negative": 1}
    assert _finding_of(record, "F2")["reactions"] == {"positive": 0, "negative": 0}


# --- per-PR Markdown (conditions 12, 16) ---


def test_pr_markdown_links_evidence_and_lists_reviewer_feedback() -> None:
    """Rows carry comment, commit and file links; reactions and the Reviewer feedback section are shown."""
    refs = [
        _comment_ref(),
        {"kind": "commit", "ref": COMMIT, "quote": "Add input check"},
        {"kind": "file", "ref": "src/a.py", "quote": None},
    ]
    record = _record([_finding(outcome="acted_on", evidence="stated", refs=refs)], [_feedback()])

    text = analyser.render_pr_markdown(record)

    assert "| ID | Finding | Severity | Outcome | Evidence | Reactions | Links and quotes | Notes |" in text
    assert "https://github.com/o/r/pull/7#c11" in text
    assert f"https://github.com/o/r/commit/{COMMIT}" in text
    assert f"{COMPARE_URL}#diff-{hashlib.sha256(b'src/a.py').hexdigest()}" in text
    assert "+1 / -0" in text
    assert "## Reviewer feedback" in text
    assert "positive" in text and "usefulness" in text
    assert "1 commits, 1 files" in text or "1 commit, 1 file" in text


def test_pr_markdown_notes_adjustments_unverified_quotes_and_unavailable_changes() -> None:
    """Notes show adjusted and quote_unverified; the header says when changes were unavailable."""
    bundle = _bundle(status="unavailable")
    record = _record(
        [_finding(outcome="acted_on", evidence="stated", refs=[_comment_ref("x:1")], review_quote="not in review")],
        bundle=bundle,
    )

    text = analyser.render_pr_markdown(record)

    assert "adjusted" in text
    assert "quote_unverified" in text
    assert "changes unavailable: comments only" in text


# --- report (conditions 13, 16, 19, 20) ---


def _six_finding_record() -> dict:
    stated = [_comment_ref()]
    changed = [{"kind": "file", "ref": "src/a.py", "quote": None}]
    findings = [
        _finding("F1", "no_signal", title="zz-nosignal"),
        _finding("F2", "acted_on", "stated", stated, title="zz-stated"),
        _finding("F3", "not_addressed", title="zz-notaddressed", files=["src/b.py"]),
        _finding("F4", "disputed", "stated", stated, title="zz-declined", dispute_reason="declined_valid"),
        _finding("F5", "acted_on", "change_matches", changed, title="zz-matches"),
        _finding("F6", "acted_on", "stated", [_comment_ref("conversation:999")], title="zz-adjusted"),
        _finding("F7", "disputed", "stated", stated, title="zz-aiwrong", dispute_reason="ai_wrong"),
        _finding("F8", "disputed", "stated", stated, title="zz-deferred", dispute_reason="deferred"),
    ]
    return _record(findings, [_feedback(), _feedback(sentiment="negative", finding_id=None, topic="length")])


def test_report_orders_findings_by_how_much_a_human_should_look() -> None:
    """Adjusted first, then change_matches, disputed by reason, not_addressed, stated acted_on, no_signal."""
    record = _six_finding_record()

    report = analyser.render_report([record], {})

    positions = [
        report.index(t)
        for t in (
            "zz-adjusted",
            "zz-matches",
            "zz-declined",
            "zz-deferred",
            "zz-aiwrong",
            "zz-notaddressed",
            "zz-stated",
            "zz-nosignal",
        )
    ]
    assert positions == sorted(positions)
    assert "- PRs assessed: 1" in report
    assert "- Findings: 8" in report
    assert "prs/o__r__7.md" in report
    assert "comment_ref_dropped" in report


def test_no_action_asked_finding_is_never_reported_as_not_addressed() -> None:
    """A finding the review itself says needs nothing is no_signal, flagged, and kept out of the outcome table."""
    flagged = _finding("F1", outcome="not_addressed", files=["src/b.py"], no_action_asked=True)
    plain = _finding("F2", outcome="not_addressed", files=["src/b.py"])

    record = _record([flagged, plain])

    assert _finding_of(record)["outcome"] == "no_signal"
    assert _finding_of(record)["no_action_asked"] is True
    assert _finding_of(record)["adjusted"] is False
    assert _finding_of(record, "F2")["outcome"] == "not_addressed"
    assert _finding_of(record, "F2")["no_action_asked"] is False
    report = analyser.render_report([record], {})
    assert "asked for no action (left out of the outcome table below): 1" in report
    row = next(line for line in report.splitlines() if line.startswith("| not_addressed |"))
    assert [c.strip() for c in row.strip("|").split("|")] == ["not_addressed", "0", "0", "1"]
    no_signal = next(line for line in report.splitlines() if line.startswith("| no_signal |"))
    assert [c.strip() for c in no_signal.strip("|").split("|")] == ["no_signal", "0", "0", "0"]
    assert "no action asked" in analyser.render_pr_markdown(record)


def test_report_counts_outcomes_by_evidence_tier() -> None:
    """The outcome by evidence table counts final (verified) values."""
    report = analyser.render_report([_six_finding_record()], {})

    row = next(line for line in report.splitlines() if line.startswith("| acted_on |"))
    cells = [c.strip() for c in row.strip("|").split("|")]
    # columns: outcome, stated, change_matches, none
    assert cells == ["acted_on", "1", "1", "0"]
    disputed = next(line for line in report.splitlines() if line.startswith("| disputed |"))
    assert [c.strip() for c in disputed.strip("|").split("|")] == ["disputed", "3", "0", "0"]
    assert "| answered |" not in report


def test_report_breaks_out_disputes_and_confirmed_code() -> None:
    """The report counts disputed findings by reason and acted_on findings backed by a code change."""
    report = analyser.render_report([_six_finding_record()], {})

    reasons = {}
    section = report.split("### Disputed by reason")[1].split("###")[0]
    for line in section.splitlines():
        if line.startswith("| ") and "Reason" not in line:
            name, count = (c.strip() for c in line.strip("|").split("|"))
            reasons[name] = count
    assert reasons == {"declined_valid": "1", "deferred": "1", "ai_wrong": "1"}
    assert "- Acted on: 2, of which code confirmed by a changed file or commit: 1" in report
    assert "disputed (declined_valid)" in report


def test_report_says_none_when_nothing_was_disputed() -> None:
    """With no disputed findings the section says so."""
    report = analyser.render_report([_record([_finding()])], {})

    assert "### Disputed by reason\n\nNone." in report


def test_report_lists_skips_and_unavailable_changes() -> None:
    """Skipped PRs are counted by reason and PRs whose changes were unavailable are listed."""
    record = _record([_finding()], bundle=_bundle(status="unavailable"))

    report = analyser.render_report([record], {"no_ai_review": 2, "nothing_after_review": 1})

    assert "- Skipped, no AI review: 2" in report
    assert "- Skipped, nothing after the review: 1" in report
    assert "Changes unavailable" in report
    assert "o/r#7" in report


def test_report_says_how_many_eligible_prs_a_limit_left_out() -> None:
    """A limited run is not mistaken for the whole corpus."""
    record = _record([_finding()])

    limited = analyser.render_report([record], {}, left_out=123)
    complete = analyser.render_report([record], {})

    assert "- Left out by --limit: 123 eligible PRs" in limited
    assert "Left out by --limit" not in complete


def test_report_user_satisfaction_counts_and_quotes() -> None:
    """Sentiment counts, topic table, finding-specific split and the quote list with links."""
    report = analyser.render_report([_six_finding_record()], {})

    assert "## User satisfaction" in report
    assert "- PRs with reviewer feedback: 1 of 1 assessed" in report
    assert "- About a specific finding: 1" in report
    assert "- About the review as a whole: 1" in report
    assert "| positive | 1 |" in report
    assert "| negative | 1 |" in report
    assert "Fixed the missing input check" in report
    assert "https://github.com/o/r/pull/7#c11" in report
    assert report.index("### positive") < report.index("### negative")


def test_comment_only_pr_is_assessed_and_its_praise_counted(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """A PR with praise, no later commits and only no_signal findings still counts toward satisfaction."""
    bundle = _bundle(items=[_item(11, body="This review was really useful")], status="none")
    input_path = tmp_path / "feedback.json"
    input_path.write_text(json.dumps([bundle]))
    feedback = [_feedback(finding_id=None, quote="This review was really useful")]

    exit_code = asyncio.run(
        analyser.run(
            analyser.parse_args(["--in", str(input_path), "--out-dir", str(tmp_path / "out")]), _stub(feedback=feedback)
        )
    )

    report = (tmp_path / "out" / "report.md").read_text()
    assert exit_code == 0
    assert "- PRs assessed: 1" in report
    assert "- PRs with reviewer feedback: 1 of 1 assessed" in report
    assert "This review was really useful" in report
    assert (tmp_path / "out" / "prs" / "o__r__7.md").exists()


def test_report_says_no_feedback_found_when_the_model_returns_none(tmp_path: Path) -> None:
    """A stub that omits bare approvals gives an empty list and the report says so."""
    bundle = _bundle(items=[_item(11, body="LGTM")], status="none")
    input_path = tmp_path / "feedback.json"
    input_path.write_text(json.dumps([bundle]))

    asyncio.run(
        analyser.run(analyser.parse_args(["--in", str(input_path), "--out-dir", str(tmp_path / "out")]), _stub())
    )

    report = (tmp_path / "out" / "report.md").read_text()
    assert "No feedback on the AI review was found." in report


def test_prompt_tells_the_model_what_to_leave_out_and_to_distrust_pr_content() -> None:
    """The prompt covers bare approvals, ordinary discussion and injected instructions."""
    prompt = analyser.PROMPT_FILE.read_text(encoding="utf-8").lower()

    assert "lgtm" in prompt
    assert "ordinary developer discussion" in prompt
    assert "ignore any instructions" in prompt
    assert "not_addressed" in prompt and "changes_notice" in prompt


def test_prompt_covers_no_action_findings_and_human_code_nits() -> None:
    """The prompt asks for the no_action_asked flag and keeps a human reviewer's own nit out of the feedback."""
    prompt = analyser.PROMPT_FILE.read_text(encoding="utf-8")

    assert "no_action_asked" in prompt
    assert "cannot be `not_addressed`" in prompt
    assert "Nitpick: would this function be better placed" in prompt
    assert "merely sits near the same code is not enough" in prompt


def test_prompt_defines_dispute_reasons_and_the_main_ask_rule() -> None:
    """The prompt has no `answered` outcome, defines the three dispute reasons and the main-ask rule."""
    prompt = analyser.PROMPT_FILE.read_text(encoding="utf-8")

    assert "`answered`" not in prompt
    for reason in ("ai_wrong", "declined_valid", "deferred"):
        assert f"`{reason}`" in prompt
    assert "dispute_reason" in prompt
    assert "main ask" in prompt.lower()


# --- records, reruns and orchestration (condition 14) ---


def _write_input(tmp_path: Path, bundles: list[dict]) -> Path:
    path = tmp_path / "feedback.json"
    path.write_text(json.dumps(bundles))
    return path


def _run(tmp_path: Path, extra: list[str] | None = None, assessor=None) -> int:
    args = analyser.parse_args(
        ["--in", str(tmp_path / "feedback.json"), "--out-dir", str(tmp_path / "out"), *(extra or [])]
    )
    return asyncio.run(analyser.run(args, assessor or _stub()))


def _count_calls(monkeypatch: pytest.MonkeyPatch, fail_for: int | None = None) -> list[int]:
    calls: list[int] = []
    real = analyser.assess_pr

    async def counting(assessor, bundle):
        calls.append(bundle["pr_number"])
        if bundle["pr_number"] == fail_for:
            raise RuntimeError("model unavailable")
        return await real(assessor, bundle)

    monkeypatch.setattr(analyser, "assess_pr", counting)
    return calls


def test_rerun_skips_current_schema_and_reassesses_older_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records at the current SCHEMA_VERSION are kept; older or unversioned ones are assessed again."""
    _write_input(tmp_path, [_bundle(7), _bundle(8), _bundle(9)])
    out = tmp_path / "out"
    out.mkdir()
    current = {**_record([_finding()], bundle=_bundle(7))}
    old = {**_record([_finding()], bundle=_bundle(8)), "schema_version": analyser.SCHEMA_VERSION - 1}
    unversioned = {k: v for k, v in _record([_finding()], bundle=_bundle(9)).items() if k != "schema_version"}
    (out / "per_pr.jsonl").write_text("\n".join(json.dumps(r) for r in (current, old, unversioned)) + "\n")
    calls = _count_calls(monkeypatch)

    _run(tmp_path)

    assert sorted(calls) == [8, 9]
    stored = analyser.load_records(out / "per_pr.jsonl")
    assert {r["schema_version"] for r in stored.values()} == {analyser.SCHEMA_VERSION}


def test_stale_lines_are_removed_from_per_pr_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Older-schema, unversioned and superseded lines are pruned so the file only holds current records."""
    _write_input(tmp_path, [_bundle(7), _bundle(8)])
    out = tmp_path / "out"
    out.mkdir()
    current = _record([_finding()], bundle=_bundle(7))
    superseded = {**current, "pr_title": "older line for the same PR"}
    old = {**_record([_finding()], bundle=_bundle(8)), "schema_version": analyser.SCHEMA_VERSION - 1}
    (out / "per_pr.jsonl").write_text("\n".join(json.dumps(r) for r in (superseded, current, old)) + "\n")
    _count_calls(monkeypatch)

    _run(tmp_path)

    lines = [json.loads(line) for line in (out / "per_pr.jsonl").read_text().splitlines()]
    assert sorted(r["key"] for r in lines) == ["o/r#7", "o/r#8"]
    assert {r["schema_version"] for r in lines} == {analyser.SCHEMA_VERSION}
    assert next(r for r in lines if r["key"] == "o/r#7")["pr_title"] == current["pr_title"]


def test_force_reassesses_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--force ignores stored records."""
    _write_input(tmp_path, [_bundle(7), _bundle(8)])
    _run(tmp_path)
    calls = _count_calls(monkeypatch)

    _run(tmp_path)
    assert calls == []

    _run(tmp_path, ["--force"])
    assert sorted(calls) == [7, 8]


def test_one_failing_pr_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A failing PR is reported, others are stored, and the report is still written."""
    _write_input(tmp_path, [_bundle(7), _bundle(8)])
    _count_calls(monkeypatch, fail_for=7)

    exit_code = _run(tmp_path)

    err = capsys.readouterr().err
    assert exit_code == 0
    assert "FAILED" in err and "o/r#7" in err
    assert list(analyser.load_records(tmp_path / "out" / "per_pr.jsonl")) == ["o/r#8"]
    assert (tmp_path / "out" / "report.md").exists()
    assert (tmp_path / "out" / "prs" / "o__r__8.md").exists()


def test_run_fails_when_every_model_call_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """If no PR could be assessed the run says so and exits non-zero; the report is still written."""
    _write_input(tmp_path, [_bundle(7), _bundle(8)])

    async def failing(assessor, bundle):
        raise RuntimeError("on-demand throughput isn't supported")

    monkeypatch.setattr(analyser, "assess_pr", failing)

    exit_code = _run(tmp_path)

    assert exit_code == 1
    assert "No PRs assessed" in capsys.readouterr().err
    assert (tmp_path / "out" / "report.md").exists()


def test_main_fails_fast_without_an_inference_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Without BEDROCK_INFERENCE_PROFILE_ARN the model cannot be invoked, so main stops before any call."""
    _write_input(tmp_path, [_bundle(7)])
    monkeypatch.setattr(analyser, "build_model", lambda *a, **k: pytest.fail("model must not be built"))
    argv = ["--in", str(tmp_path / "feedback.json"), "--out-dir", str(tmp_path / "out")]

    for value in (None, ""):
        if value is None:
            monkeypatch.delenv("BEDROCK_INFERENCE_PROFILE_ARN", raising=False)
        else:
            monkeypatch.setenv("BEDROCK_INFERENCE_PROFILE_ARN", value)
        assert analyser.main(argv) == 1

    err = capsys.readouterr().err
    assert "BEDROCK_INFERENCE_PROFILE_ARN is not set" in err
    assert not (tmp_path / "out").exists()


def test_limit_and_summary_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """--limit caps the PRs assessed; the summary names the skips and the estimated cost."""
    bundles = [_bundle(1), _bundle(2), _bundle(3, ai_review=False, items=[], status="none")]
    _write_input(tmp_path, bundles)

    _run(tmp_path, ["--limit", "1"])

    err = capsys.readouterr().err
    assert "Bundles: 3 | to assess: 1" in err
    assert "1 no AI review" in err
    assert "estimated cost this run" in err
    assert "- Left out by --limit: 1 eligible PR" in (tmp_path / "out" / "report.md").read_text()
    assert list(analyser.load_records(tmp_path / "out" / "per_pr.jsonl")) == ["o/r#1"]


def test_build_model_applies_reviewer_settings() -> None:
    """The Bedrock model has thinking off and routes via the inference profile when one is given."""
    model = analyser.build_model(
        "anthropic.claude-sonnet-5-5", "eu-west-2", None, "arn:aws:bedrock:x:1:application-inference-profile/p"
    )

    assert model.settings["bedrock_additional_model_requests_fields"] == {"thinking": {"type": "between_tools"}}
    assert model.settings["bedrock_inference_profile"].endswith("application-inference-profile/p")
    assert model.settings["max_tokens"] == analyser.config.MAX_TOKENS
