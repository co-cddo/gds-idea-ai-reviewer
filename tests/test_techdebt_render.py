from ai_reviewer.techdebt import render as render_module
from ai_reviewer.techdebt.history import Comparison, Match, decode_payload
from ai_reviewer.techdebt.render import BODY_BUDGET, render, report_title
from ai_reviewer.techdebt.tracked import TrackedLink
from tests.techdebt_support import make_payload, pfinding


def _comparison(**kwargs):
    base = dict(
        previous_issue=5,
        previous_date="2026-11-03",
        overall="worse",
        overall_reasoning="More debt.",
        matches=[
            Match(previous_id="2026-11-03/T1", current_id="2026-12-10/T1", status="persisting", reasoning="r"),
            Match(previous_id="2026-11-03/T2", current_id=None, status="resolved", reasoning="r"),
        ],
        new_ids=["2026-12-10/T2"],
        warnings=["3 of 12 matches were dropped or downgraded by verification."],
    )
    return Comparison(**{**base, **kwargs})


def test_title_uses_the_month():
    assert report_title("2026-12-10") == "Tech debt scan 2026-12"


def test_first_run_has_no_comparison_section_and_explains_the_date():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1")])
    body = render(payload)
    assert "Compared with" not in body and "first scan" in body
    assert decode_payload(body) == payload


def test_comparison_shows_counts_warnings_and_orders_new_before_persisting():
    findings = [
        pfinding("2026-12-10/T1", severity="suggestion", first_scanned="2026-09-01"),
        pfinding("2026-12-10/T2", severity="suggestion"),
        pfinding("2026-12-10/T3", severity="critical"),
    ]
    payload = make_payload("2026-12-10", findings, comparison=_comparison())
    body = render(payload, notices=["Issue #7 could not be read."])
    assert "New: 1, resolved: 1, persisting: 1, not rechecked: 0." in body
    assert "3 of 12 matches were dropped" in body and "Issue #7 could not be read." in body
    assert body.index("| T3 |") < body.index("| T2 |") < body.index("| T1 |")  # critical, new, persisting
    assert "2026-09-01 (100 days)" in body and "Oldest carried-over finding: T1" in body
    assert decode_payload(body) == payload


def test_pipes_and_newlines_in_summaries_do_not_break_the_table():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1", summary="a | b\nc")])
    body = render(payload)
    assert "a \\| b c" in body


def test_an_oversized_report_keeps_the_payload_and_says_how_many_rows_it_left_out(monkeypatch):
    monkeypatch.setattr(render_module, "BODY_BUDGET", 25_000)
    findings = [pfinding(f"2026-12-10/T{i}", summary="word " * 100) for i in range(1, 31)]
    payload = make_payload("2026-12-10", findings)
    body = render_module.render(payload)
    shown = body.count("| word")
    assert len(body) <= 25_000 and 0 < shown < 30
    assert f"{30 - shown} more findings do not fit here" in body
    assert decode_payload(body) == payload  # every finding is still in the payload


def test_a_full_scan_fits_the_body_budget():
    findings = [pfinding(f"2026-12-10/T{i}", summary="x" * 600) for i in range(1, 41)]
    body = render(make_payload("2026-12-10", findings))
    assert len(body) < BODY_BUDGET and "do not fit here" not in body


def test_tracked_findings_get_a_column_a_summary_line_and_stay_listed():
    findings = [pfinding("2026-12-10/T1"), pfinding("2026-12-10/T2"), pfinding("2026-12-10/T3")]
    payload = make_payload("2026-12-10", findings)
    tracked = {
        "2026-12-10/T1": [
            TrackedLink(finding_id="2026-12-10/T1", issue_number=7, reasoning="r"),
            TrackedLink(finding_id="2026-12-10/T1", issue_number=9, reasoning="r"),
        ],
        "2026-12-10/T2": [],
    }
    body = render(payload, tracked=tracked)
    assert "1 of 3 findings look already raised in open issues" in body
    assert "| First scanned | Tracked in |" in body
    rows = {line.split("|")[1].strip(): line for line in body.splitlines() if line.startswith("| T")}
    assert rows["T1"].endswith("| #7, #9 |")
    assert rows["T2"].endswith("|  |") and rows["T3"].endswith("|  |")
    assert decode_payload(body) == payload


def test_no_tracked_findings_leaves_the_table_unchanged():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1")])
    for tracked in (None, {}, {"2026-12-10/T1": []}):
        body = render(payload, tracked=tracked)
        assert "Tracked in" not in body and "open issues" not in body


def _link(finding_id, number, reasoning):
    return TrackedLink(finding_id=finding_id, issue_number=number, reasoning=reasoning)


def test_tracked_links_are_explained_in_a_section_after_the_table():
    findings = [pfinding("2026-12-10/T1"), pfinding("2026-12-10/T2")]
    payload = make_payload("2026-12-10", findings)
    tracked = {
        "2026-12-10/T2": [_link("2026-12-10/T2", 15, "Issue says a | b\nis stale."), _link("2026-12-10/T2", 9, "Part.")]
    }
    body = render(payload, tracked=tracked)
    assert "## Already raised in open issues" in body
    assert "- T2 -> #15: Issue says a \\| b is stale." in body
    assert "- T2 -> #9: Part." in body
    assert "T1 ->" not in body
    assert body.index("| T2 |") < body.index("## Already raised in open issues") < body.index("ai-reviewer")
    assert decode_payload(body) == payload


def test_no_links_means_no_reasoning_section():
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1")])
    assert "Already raised" not in render(payload)
    assert "Already raised" not in render(payload, tracked={"2026-12-10/T1": []})


def test_an_over_long_reasoning_list_is_left_out_but_the_column_stays(monkeypatch):
    monkeypatch.setattr(render_module, "TRACKED_SECTION_BUDGET", 100)
    payload = make_payload("2026-12-10", [pfinding("2026-12-10/T1")])
    body = render_module.render(payload, tracked={"2026-12-10/T1": [_link("2026-12-10/T1", 4, "r" * 200)]})
    assert "Already raised" not in body and "| #4 |" in body


def test_the_reasoning_section_counts_against_the_body_budget(monkeypatch):
    monkeypatch.setattr(render_module, "BODY_BUDGET", 40_000)
    findings = [pfinding(f"2026-12-10/T{i}", summary="word " * 100) for i in range(1, 31)]
    payload = make_payload("2026-12-10", findings)
    tracked = {f.id: [_link(f.id, 1, "y" * 300)] for f in findings[:15]}
    body = render_module.render(payload, tracked=tracked)
    assert len(body) <= 40_000 and "Already raised" in body and "do not fit here" in body
    assert decode_payload(body) == payload
