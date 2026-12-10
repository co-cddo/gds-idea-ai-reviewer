import asyncio

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ai_reviewer.techdebt.compare import (
    MIN_SAMPLE_OVERLAP,
    ComparisonOutput,
    apply_first_scanned,
    build_input,
    compare,
    make_comparer,
    verify,
)
from ai_reviewer.techdebt.history import CategoryJudgement, HistoryEntry, Match
from tests.techdebt_support import make_payload, pfinding

PREV_DATE, CUR_DATE = "2026-11-03", "2026-12-10"


def _previous(files=None):
    findings = [
        pfinding(f"{PREV_DATE}/T1", path="src/a.py", first_scanned="2026-09-01"),
        pfinding(f"{PREV_DATE}/T2", path="src/b.py"),
        pfinding(f"{PREV_DATE}/T3", path="src/c.py"),
    ]
    return HistoryEntry(
        issue=5, payload=make_payload(PREV_DATE, findings, files or ["src/a.py", "src/b.py", "src/c.py"])
    )


def _current(files=None, findings=None):
    findings = findings if findings is not None else [pfinding(f"{CUR_DATE}/T1", path="src/a.py")]
    return make_payload(CUR_DATE, findings, files or ["src/a.py", "src/b.py", "src/c.py"])


def _match(prev, cur, status, why="r"):
    return Match(
        previous_id=f"{PREV_DATE}/{prev}", current_id=f"{CUR_DATE}/{cur}" if cur else None, status=status, reasoning=why
    )


def _output(matches, overall="better", categories=None):
    return ComparisonOutput(
        overall=overall,
        overall_reasoning="why",
        categories=categories or [CategoryJudgement(category="docstrings", verdict="better", reasoning="x")],
        matches=matches,
    )


def test_a_clean_comparison_passes_through_with_python_computed_fields():
    out = _output([_match("T1", "T1", "persisting"), _match("T2", None, "resolved"), _match("T3", None, "resolved")])
    current = _current(
        findings=[pfinding(f"{CUR_DATE}/T1", path="src/a.py"), pfinding(f"{CUR_DATE}/T2", path="src/z.py")]
    )
    result = verify(out, _previous(), current)
    assert [m.status for m in result.matches] == ["persisting", "resolved", "resolved"]
    assert result.new_ids == [f"{CUR_DATE}/T2"]
    assert result.warnings == []
    assert (result.previous_issue, result.previous_date, result.overall) == (5, PREV_DATE, "better")
    assert (result.sample.kept, result.sample.added, result.sample.dropped, result.sample.overlap) == (3, 0, 0, 1.0)


def test_unknown_or_repeated_previous_ids_are_dropped_and_skipped_findings_not_rechecked():
    out = _output(
        [
            _match("T1", "T1", "persisting"),
            _match("T1", None, "resolved"),
            Match(previous_id=f"{PREV_DATE}/T99", current_id=None, status="resolved", reasoning="r"),
        ]
    )
    result = verify(out, _previous(), _current())
    assert [(m.previous_id[-2:], m.status) for m in result.matches] == [
        ("T1", "persisting"),
        ("T2", "not_rechecked"),
        ("T3", "not_rechecked"),
    ]
    assert sum("Dropped a match" in w for w in result.warnings) == 2
    assert result.warnings[-1] == "2 of 3 matches were dropped, downgraded or flagged by verification."


def test_persisting_needs_a_real_unshared_current_finding():
    current = _current(findings=[pfinding(f"{CUR_DATE}/T1", path="src/a.py")])
    out = _output(
        [
            _match("T1", "T1", "persisting"),
            _match("T2", "T1", "persisting"),  # already claimed
            _match("T3", "T9", "persisting"),  # does not exist
        ]
    )
    result = verify(out, _previous(), current)
    assert [m.status for m in result.matches] == ["persisting", "not_rechecked", "not_rechecked"]
    assert result.matches[1].current_id is None
    assert result.new_ids == []
    assert "2 of 3 matches" in result.warnings[-1]


def test_persisting_with_a_different_path_is_kept_with_a_warning():
    current = _current(findings=[pfinding(f"{CUR_DATE}/T1", path="src/other.py")])
    result = verify(_output([_match("T1", "T1", "persisting")]), _previous(), current)
    assert result.matches[0].status == "persisting"
    assert any("src/a.py" in w and "src/other.py" in w and "T1" in w for w in result.warnings)
    assert "1 of 1 matches" in result.warnings[-1]


def test_resolved_needs_the_file_to_have_been_read_this_time():
    current = _current(files=["src/a.py", "src/b.py", "src/c.py"])
    ok = verify(_output([_match("T2", None, "resolved")]), _previous(), current)
    assert ok.matches[0].status == "resolved"

    unread = _current(files=["src/a.py", "src/c.py", "src/new.py"], findings=[])
    previous = _previous(["src/a.py", "src/b.py", "src/c.py"])
    result = verify(_output([_match("T2", None, "resolved")]), previous, unread)
    assert result.matches[0].status == "not_rechecked"


def test_unknown_categories_are_dropped():
    cats = [
        CategoryJudgement(category="docstrings", verdict="worse", reasoning="x"),
        CategoryJudgement(category="made_up", verdict="better", reasoning="x"),
    ]
    result = verify(_output([], categories=cats), _previous(), _current())
    assert [c.category for c in result.categories] == ["docstrings"]


def test_low_sample_overlap_forces_unclear_verdicts():
    files = [f"src/new{i}.py" for i in range(3)] + ["src/a.py"]
    result = verify(_output([_match("T1", "T1", "persisting")], overall="worse"), _previous(), _current(files=files))
    assert result.sample.overlap < MIN_SAMPLE_OVERLAP
    assert result.overall == "unclear" and all(c.verdict == "unclear" for c in result.categories)
    assert result.overall_reasoning == "why" and result.categories[0].reasoning == "x"
    assert any("sample changed too much" in w for w in result.warnings)
    assert (result.sample.kept, result.sample.added, result.sample.dropped) == (1, 3, 2)


def test_first_scanned_is_carried_over_only_through_verified_matches():
    out = _output([_match("T1", "T1", "persisting"), _match("T2", "T9", "persisting")])
    current = _current(
        findings=[
            pfinding(f"{CUR_DATE}/T1", first_scanned=CUR_DATE),
            pfinding(f"{CUR_DATE}/T2", first_scanned=CUR_DATE),
        ]
    )
    previous = _previous()
    current.comparison = verify(out, previous, current)
    apply_first_scanned(current, previous.payload)
    assert [f.first_scanned for f in current.findings] == ["2026-09-01", CUR_DATE]


def test_model_input_has_no_first_scanned_and_counts_of_earlier_scans():
    previous, current = _previous(), _current()
    data = build_input(previous.payload, current, [make_payload("2026-10-01")])
    assert "first_scanned" not in data and "2026-09-01" not in data
    assert '"earlier_counts"' in data and "2026-10-01" in data


def _comparer(replies: list[str], seen: list[AgentInfo] | None = None):
    calls = iter(replies)

    def respond(messages, info: AgentInfo) -> ModelResponse:
        if seen is not None:
            seen.append(messages)
        return ModelResponse(parts=[TextPart(next(calls))])

    return make_comparer(FunctionModel(respond))


def _json(prev_id: str, cur_id: str | None = None, status="resolved") -> str:
    match = {"previous_id": prev_id, "current_id": cur_id, "status": status, "reasoning": "r"}
    import json

    return json.dumps({"overall": "better", "overall_reasoning": "w", "categories": [], "matches": [match]})


def test_an_unknown_id_is_retried_once_with_the_error_then_accepted():
    seen: list = []
    comparer = _comparer([_json(f"{CUR_DATE}/T1"), _json(f"{PREV_DATE}/T1")], seen)
    result = asyncio.run(compare(comparer, _previous(), _current(), []))
    assert len(seen) == 2
    assert f"{CUR_DATE}/T1" in str(seen[1][-1])  # the validation error was passed back
    assert result.matches[0].previous_id == f"{PREV_DATE}/T1"


def test_a_second_bad_answer_raises():
    comparer = _comparer([_json(f"{CUR_DATE}/T1"), _json(f"{CUR_DATE}/T1"), _json(f"{CUR_DATE}/T1")])
    with pytest.raises(UnexpectedModelBehavior):
        asyncio.run(compare(comparer, _previous(), _current(), []))
