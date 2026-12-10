"""Builders and a fake GitHub for the tech-debt issue tests (not a test module)."""

import json

import httpx

from ai_reviewer.techdebt.history import (
    SCHEMA_VERSION,
    Counts,
    Payload,
    PayloadFinding,
    encode_payload,
)

BOT = "gds-idea-ai-reviewer[bot]"


def pfinding(
    id: str = "2026-11-03/T1",
    *,
    path: str = "src/a.py",
    severity: str = "suggestion",
    category: str = "python_cleanliness",
    summary: str = "A problem.",
    first_scanned: str | None = None,
) -> PayloadFinding:
    return PayloadFinding(
        id=id,
        category=category,
        severity=severity,
        path=path,
        summary=summary,
        recurring_pattern="a pattern",
        first_scanned=first_scanned or id.split("/")[0],
    )


def counts_for(findings: list[PayloadFinding]) -> Counts:
    by_severity: dict = {}
    by_category: dict = {}
    for f in findings:
        by_severity[f.severity] = by_severity.get(f.severity, 0) + 1
        by_category[f.category] = by_category.get(f.category, 0) + 1
    return Counts(by_severity=by_severity, by_category=by_category, total=len(findings))


def make_payload(
    date: str = "2026-11-03",
    findings: list[PayloadFinding] | None = None,
    files: list[str] | None = None,
    comparison=None,
) -> Payload:
    findings = findings if findings is not None else [pfinding(f"{date}/T1")]
    return Payload(
        schema_version=SCHEMA_VERSION,
        repo="o/r",
        date=date,
        ref="main",
        commit_sha="abc1234def",
        stack="python",
        overall="Fine.",
        files_examined=files if files is not None else ["src/a.py", "src/b.py"],
        findings=findings,
        findings_dropped=0,
        counts=counts_for(findings),
        comparison=comparison,
    )


def issue_json(number: int, body: str, *, user: str = BOT, pull_request: bool = False, labels=("ai-review",)) -> dict:
    item = {"number": number, "body": body, "user": {"login": user}, "labels": [{"name": n} for n in labels]}
    if pull_request:
        item["pull_request"] = {}
    return item


def report_issue(number: int, payload: Payload, **kwargs) -> dict:
    return issue_json(number, f"Readable text\n\n{encode_payload(payload)}", **kwargs)


class FakeGitHub:
    """Records every request and answers the few endpoints a run uses."""

    def __init__(self, issues: list[dict] | None = None, *, drop_label: bool = False, fail_comments: bool = False):
        self.issues = issues or []
        self.requests: list[httpx.Request] = []
        self.created: list[dict] = []
        self.comments: list[tuple[int, str]] = []
        self.drop_label = drop_label
        self.fail_comments = fail_comments
        self.fail_issue_creation = False
        self.next_number = 100

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/repos/o/r":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and path.startswith("/repos/o/r/commits/"):
            return httpx.Response(200, json={"sha": "abc1234def"})
        if request.method == "GET" and path == "/repos/o/r/issues":
            params = request.url.params
            page, per_page = int(params["page"]), int(params["per_page"])
            wanted = [i for i in self.issues if params.get("state") != "open" or i.get("state", "open") == "open"]
            return httpx.Response(200, json=wanted[(page - 1) * per_page : page * per_page])
        if request.method == "POST" and path == "/repos/o/r/issues":
            if self.fail_issue_creation:
                return httpx.Response(500, json={})
            data = json.loads(request.content)
            self.next_number += 1
            labels = [] if self.drop_label else [{"name": n} for n in data["labels"]]
            self.created.append(data)
            return httpx.Response(201, json={"number": self.next_number, "labels": labels})
        if request.method == "POST" and path.endswith("/comments"):
            if self.fail_comments:
                return httpx.Response(500, json={})
            self.comments.append((int(path.split("/")[-2]), json.loads(request.content)["body"]))
            return httpx.Response(201, json={})
        return httpx.Response(404, json={})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
