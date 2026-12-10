from ai_reviewer.techdebt import render as render_module
from ai_reviewer.techdebt.history import Comparison, Match, SampleChange, decode_payload
from ai_reviewer.techdebt.render import COMMENT_BUDGET, failure_title, render, report_title
from tests.techdebt_support import make_payload, pfinding


def _comparison(**kwargs):
    base = dict(
        previous_issue=5,
        previous_date="2026-11-03",
        overall="worse",
        overall_reasoning="More debt.",
        categories=[],
        matches=[
            Match(previous_id="2026-11-03/T1", current_id="2026-12-10/T1", status="persisting", reasoning="r"),
            Match(previous_id="2026-11-03/T2", current_id=None, status="resolved", reasoning="r"),
        ],
        new_ids=["2026-12-10/T2"],
        sample=SampleChange(kept=2, added=1, dropped=0, overlap=1.0),
        warnings=["3 of 12 matches were dropped, downgraded or flagged by verification."],
    )
    return Comparison(**{**base, **kwargs})


def test_titles_use_the_month():
    assert report_title("2026-12-10") == "Tech debt scan 2026-12"
    assert failure_title("2026-12-10") == "Tech debt scan failed 2026-12"


def test_first_run_has_no_comparison_section_and_explains_the_date():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1")])
    body, comments = render(payload)
    assert comments == []
    assert "Compared with" not in body and "first scan" in body
    assert decode_payload(body) == payload


def test_comparison_shows_counts_warnings_and_orders_new_before_persisting():
    findings = [
        pfinding("2026-12-10/T1", severity="suggestion", first_scanned="2026-09-01"),
        pfinding("2026-12-10/T2", severity="suggestion"),
        pfinding("2026-12-10/T3", severity="critical"),
    ]
    payload = make_payload("2026-12-10", findings, comparison=_comparison())
    body, _ = render(payload, notices=["Issue #7 could not be read."])
    assert "New: 1, resolved: 1, persisting: 1, not rechecked: 0." in body
    assert "3 of 12 matches were dropped" in body and "Issue #7 could not be read." in body
    assert body.index("| T3 |") < body.index("| T2 |") < body.index("| T1 |")  # critical, new, persisting
    assert "2026-09-01 (100 days)" in body and "Oldest carried-over finding: T1" in body
    assert decode_payload(body) == payload


def test_pipes_and_newlines_in_summaries_do_not_break_the_table():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1", summary="a | b\nc")])
    body, _ = render(payload)
    assert "a \\| b c" in body


def test_an_oversized_report_keeps_the_payload_in_the_body_and_overflows_into_comments(monkeypatch):
    monkeypatch.setattr(render_module, "BODY_BUDGET", 25_000)
    monkeypatch.setattr(render_module, "COMMENT_BUDGET", 3_000)
    findings = [pfinding(f"2026-12-10/T{i}", summary="word " * 100) for i in range(1, 31)]
    payload = make_payload("2026-12-10", findings)
    body, comments = render_module.render(payload)
    assert len(body) <= 25_000 and decode_payload(body) == payload
    assert comments and all(len(c) <= 3_000 for c in comments)
    shown = body.count("| word") + sum(c.count("| word") for c in comments)
    assert shown == 30
    assert "More findings follow" in body
    ids = [
        int(line.split("|")[1].strip()[1:])
        for text in [body, *comments]
        for line in text.splitlines()
        if line.startswith("| T") and line[3].isdigit()
    ]
    assert ids == list(range(1, 31))  # same order throughout


def test_a_report_that_fits_posts_no_comments():
    payload = make_payload("2026-12-10", [pfinding(f"2026-12-10/T{i}") for i in range(1, 41)])
    body, comments = render(payload)
    assert comments == [] and len(body) < COMMENT_BUDGET
