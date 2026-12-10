from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart

from ai_reviewer.techdebt.scan import MAX_FINDINGS, MAX_SUMMARY_CHARS, Finding, RepoScan, files_read, normalise_scan


def _finding(severity="suggestion", summary="s", path: str | None = "src/a.py", category="docstrings") -> Finding:
    return Finding(
        category=category, severity=severity, path=path, summary=summary, recurring_pattern="p", raised_by="x"
    )


def _messages(*calls: tuple[str, dict | str]):
    return [
        ModelRequest(parts=[]),
        ModelResponse(parts=[ToolCallPart(tool_name=name, args=args) for name, args in calls]),
    ]


def test_files_read_comes_from_get_file_contents_calls_only():
    messages = _messages(
        ("get_file_contents", {"path": "/src/a.py"}),
        ("get_repository_tree", {"path": "ignored"}),
        ("get_file_contents", '{"path": "README.md"}'),
        ("get_file_contents", {"path": "src/a.py"}),
    )
    assert files_read(messages) == ["src/a.py", "README.md"]


def test_normalise_ignores_the_models_own_file_list_and_dates_ids():
    scan = RepoScan(stack="py", files_examined=["invented.py"], overall="ok", findings=[_finding(path=None)])
    result = normalise_scan(scan, _messages(("get_file_contents", {"path": "src/a.py"})), "2026-12-10")
    assert result.files_examined == ["src/a.py"]
    [finding] = result.findings
    assert (finding.id, finding.first_scanned, finding.path) == ("2026-12-10/T1", "2026-12-10", "")
    assert result.counts.total == 1 and result.counts.by_severity == {"suggestion": 1}


def test_normalise_caps_findings_critical_first_and_counts_the_cut():
    findings = [_finding("nit", f"nit {i}") for i in range(30)]
    findings += [_finding("critical", f"crit {i}") for i in range(5)]
    findings += [_finding("suggestion", f"sug {i}") for i in range(20)]
    result = normalise_scan(RepoScan(stack="py", files_examined=[], overall="ok", findings=findings), [], "2026-12-10")
    assert len(result.findings) == MAX_FINDINGS
    assert result.findings_dropped == 15
    assert [f.severity for f in result.findings[:5]] == ["critical"] * 5
    assert result.findings[5].summary == "sug 0"  # ties keep scan order
    assert result.findings[-1].severity == "nit"
    assert result.counts.total == MAX_FINDINGS


def test_normalise_cuts_long_summaries():
    scan = RepoScan(stack="py", files_examined=[], overall="ok", findings=[_finding(summary="x" * 5000)])
    [finding] = normalise_scan(scan, [], "2026-12-10").findings
    assert len(finding.summary) == MAX_SUMMARY_CHARS and finding.summary.endswith("\u2026")
