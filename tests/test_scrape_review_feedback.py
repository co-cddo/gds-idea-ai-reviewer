"""Test the review-feedback scraper: finding the AI review, human items, code changes and output (offline)."""

import importlib.util
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scrape_review_feedback.py"
_spec = importlib.util.spec_from_file_location("scrape_review_feedback", _SCRIPT)
scraper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scraper)

BOT = scraper.DEFAULT_BOT_LOGIN
REVIEWED_SHA = "a" * 40
HEAD_SHA = "b" * 40


def _raw(
    body: str | None = "hello",
    *,
    id: int = 1,
    login: str = "alice",
    user_type: str = "User",
    ts: str = "2026-10-01T12:00:00Z",
    **extra,
) -> dict:
    return {
        "id": id,
        "html_url": f"https://github.com/o/r/pull/7#x-{id}",
        "created_at": ts,
        "user": {"login": login, "type": user_type},
        "body": body,
        **extra,
    }


def _item(source: str = "conversation", **kwargs) -> dict:
    pr_author = kwargs.pop("pr_author", "carol")
    return scraper.normalise(_raw(**kwargs), source, pr_author)


def _ai_review(ts: str = "2026-10-01T10:00:00Z", body: str = "Findings:\n1. Missing check in a.py") -> dict:
    """A bot review with no header of any kind, as the reviewer now posts."""
    return scraper.normalise(
        _raw(body, id=100, login=BOT, user_type="Bot", ts=ts, commit_id=REVIEWED_SHA), "review_body", "carol"
    )


def _pr(number: int = 7, repo: str = "o/r", author: str = "carol") -> dict:
    return {
        "number": number,
        "repository": {"nameWithOwner": repo},
        "state": "merged",
        "url": f"https://github.com/{repo}/pull/{number}",
        "title": "A PR",
        "author": {"login": author},
    }


def _file(path: str, patch_lines: int | None = 3, status: str = "modified") -> dict:
    raw = {"filename": path, "status": status, "additions": 2, "deletions": 1}
    if patch_lines is not None:
        raw["patch"] = "\n".join(f"line {n}" for n in range(patch_lines))
    return raw


def _commit(sha: str, message: str = "fix it", date: str = "2026-10-02T09:00:00Z") -> dict:
    return {
        "sha": sha,
        "html_url": f"https://github.com/o/r/commit/{sha}",
        "commit": {"message": message, "committer": {"date": date}},
    }


def _compare_page(files: list[dict], commits: list[dict] | None = None, total_commits: int | None = None) -> dict:
    commits = [_commit("c" * 40)] if commits is None else commits
    return {
        "commits": commits,
        "files": files,
        "total_commits": len(commits) if total_commits is None else total_commits,
    }


class FakeGh:
    """Stand-in for run_gh that serves canned GitHub REST payloads by endpoint and records every call."""

    def __init__(
        self,
        *,
        prs: list[dict],
        reviews: list[dict] | None = None,
        conversation: list[dict] | None = None,
        inline: list[dict] | None = None,
        head: str = HEAD_SHA,
        compare: list[dict] | Exception | None = None,
    ) -> None:
        self.prs = prs
        self.reviews = reviews if reviews is not None else []
        self.conversation = conversation or []
        self.inline = inline or []
        self.head = head
        self.compare = compare if compare is not None else [_compare_page([_file("a.py")])]
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[0] == "search":
            return json.dumps(self.prs)
        path = next(a for a in args if a.startswith("repos/"))
        if "/compare/" in path:
            if isinstance(self.compare, Exception):
                raise self.compare
            return json.dumps(self.compare)
        if path.endswith("/issues/7/comments"):
            return json.dumps([self.conversation])
        if path.endswith("/pulls/7/reviews"):
            return json.dumps([self.reviews])
        if path.endswith("/pulls/7/comments"):
            return json.dumps([self.inline])
        if path.endswith("/pulls/7"):
            return self.head + "\n"
        raise AssertionError(f"unexpected gh call: {args}")

    @property
    def compare_calls(self) -> list[list[str]]:
        return [c for c in self.calls if any("/compare/" in a for a in c)]


def _scrape(fake: FakeGh) -> tuple[list[dict], int, list[str], list[str]]:
    with patch.object(scraper, "run_gh", fake):
        return scraper.scrape("o", "ai-review", BOT)


def _bot_review_raw(body: str = "Findings:\n1. Missing check in a.py", **extra) -> dict:
    return _raw(body, id=100, login=BOT, user_type="Bot", ts="2026-10-01T10:00:00Z", commit_id=REVIEWED_SHA, **extra)


# 1. The review is anchored by bot author, never by a header.
def test_review_without_any_header_is_anchored_by_author_and_commit() -> None:
    """A bot review body with no header is the AI review, and its commit_id is kept."""
    fake = FakeGh(prs=[_pr()], reviews=[_bot_review_raw("Looks fine overall, one nit.")])

    bundles, *_ = _scrape(fake)

    review = bundles[0]["ai_review"]
    assert review["body"] == "Looks fine overall, one nit."
    assert review["commit_id"] == REVIEWED_SHA
    assert review["author"] == BOT
    assert "is_marked_feedback" not in review


# 2. Bot output other than the first review is never read.
def test_run_cost_comment_and_later_bot_reviews_are_not_items_or_the_review() -> None:
    """The run-cost comment and a second bot review stay out of human_items and are not the AI review."""
    cost_comment = _raw("<!-- ai-reviewer:run-cost -->\n<details>cost</details>", id=20, login=BOT, user_type="Bot")
    later = _raw("second review", id=101, login=BOT, user_type="Bot", ts="2026-10-05T10:00:00Z", commit_id=HEAD_SHA)
    human = _raw("thanks", id=21, ts="2026-10-01T13:00:00Z")
    fake = FakeGh(
        prs=[_pr()], reviews=[later, _bot_review_raw()], conversation=[cost_comment, human], head=REVIEWED_SHA
    )

    bundles, *_ = _scrape(fake)

    assert bundles[0]["ai_review"]["id"] == 100
    assert [i["id"] for i in bundles[0]["human_items"]] == [21]


def test_human_items_are_filtered_ordered_and_after_the_review() -> None:
    """Bots, empty review shells and pre-review items are dropped; the rest are oldest first."""
    ai = _ai_review()
    items = [
        ai,
        _item(id=2, ts="2026-10-02T00:00:00Z", body="later"),
        _item(id=3, ts="2026-10-01T11:00:00Z", body="earlier"),
        _item(id=4, ts="2026-10-01T09:00:00Z", body="before the review"),
        _item(id=5, login="github-actions[bot]", user_type="Bot", ts="2026-10-01T11:30:00Z"),
        _item("review_body", id=6, ts="2026-10-01T11:40:00Z", body="  "),
        _item("inline", id=7, ts="2026-10-01T12:00:00Z", body="inline note", path="a.py"),
    ]

    bundle = scraper.build_bundle(_pr(), items, BOT)

    assert [i["id"] for i in bundle["human_items"]] == [3, 7, 2]
    assert all("commit_id" not in i for i in bundle["human_items"])


def test_pr_without_ai_review_has_no_items_and_no_changes() -> None:
    """With no anchor, items are skipped, ai_review is None and changes_status is none."""
    bundle = scraper.build_bundle(_pr(), [_item(body="LGTM")], BOT)

    assert bundle["ai_review"] is None
    assert bundle["human_items"] == []
    assert (bundle["changes_status"], bundle["changes"]) == ("none", None)
    assert bundle["pr_author"] == "carol"


def test_normalise_handles_each_source_and_missing_user() -> None:
    """Reviews use submitted_at and keep commit_id; inline keeps location; a deleted user does not crash."""
    review = scraper.normalise(
        {
            "id": 5,
            "html_url": "u",
            "submitted_at": "2026-10-02T00:00:00Z",
            "user": {"login": "bob"},
            "body": "x",
            "commit_id": "abc",
        },
        "review_body",
        "carol",
    )
    inline = scraper.normalise(_raw(path="src/x.py", line=40, diff_hunk="@@", in_reply_to_id=9), "inline", "carol")
    ghost = scraper.normalise({"id": 3, "body": "x", "user": None, "created_at": "t"}, "conversation", "carol")

    assert (review["created_at"], review["path"], review["commit_id"]) == ("2026-10-02T00:00:00Z", None, "abc")
    assert (inline["path"], inline["line"], inline["diff_hunk"], inline["in_reply_to_id"]) == ("src/x.py", 40, "@@", 9)
    assert ghost["author"] == ""
    assert _item(login="carol")["author_is_pr_author"] is True


# 3. Nothing pushed after the review.
def test_head_equal_to_reviewed_commit_means_no_changes_and_no_compare_call() -> None:
    """When the head is the commit the bot reviewed, changes_status is none and compare is never called."""
    fake = FakeGh(prs=[_pr()], reviews=[_bot_review_raw()], head=REVIEWED_SHA)

    bundles, *_ = _scrape(fake)

    assert (bundles[0]["changes_status"], bundles[0]["changes"]) == ("none", None)
    assert fake.compare_calls == []


# 4. Compare payload becomes Changes.
def test_compare_payload_becomes_changes_with_ignored_files_removed_and_commits_kept() -> None:
    """uv.lock is dropped; commits keep sha, url, date and message; links point at the compare view."""
    pages = [
        _compare_page([_file("uv.lock"), _file("src/a.py")], commits=[_commit("c1" * 20, "first"), _commit("c2" * 20)])
    ]
    fake = FakeGh(prs=[_pr()], reviews=[_bot_review_raw()], compare=pages)

    bundles, *_ = _scrape(fake)

    bundle = bundles[0]
    changes = bundle["changes"]
    assert bundle["changes_status"] == "ok"
    assert changes["base_sha"] == REVIEWED_SHA and changes["head_sha"] == HEAD_SHA
    assert changes["compare_url"] == f"https://github.com/o/r/compare/{REVIEWED_SHA}...{HEAD_SHA}"
    assert changes["complete"] is True
    assert [f["path"] for f in changes["files"]] == ["src/a.py"]
    assert changes["commits"][0] == {
        "sha": "c1" * 20,
        "url": f"https://github.com/o/r/commit/{'c1' * 20}",
        "date": "2026-10-02T09:00:00Z",
        "message": "first",
    }
    assert [c["sha"] for c in changes["commits"]] == ["c1" * 20, "c2" * 20]


def test_patches_are_capped_per_file_then_in_total_and_missing_patch_is_marked() -> None:
    """A 200-line patch keeps 150 lines (file_cap); files past the total cap lose their patch; no patch is flagged."""
    files = [_file("big.py", patch_lines=200)]
    files += [_file(f"f{n}.py", patch_lines=150) for n in range(9)]  # 150 + 9*150 = 1500 exactly
    files += [_file("late.py", patch_lines=5), _file("binary.png", patch_lines=None)]
    fake = FakeGh(prs=[_pr()], reviews=[_bot_review_raw()], compare=[_compare_page(files)])

    bundles, *_ = _scrape(fake)

    by_path = {f["path"]: f for f in bundles[0]["changes"]["files"]}
    assert len(by_path["big.py"]["patch"].splitlines()) == scraper.PATCH_LINES_PER_FILE == 150
    assert by_path["big.py"]["patch_omitted"] == "file_cap"
    assert by_path["f8.py"]["patch_omitted"] is None and by_path["f8.py"]["patch"] is not None
    assert (by_path["late.py"]["patch"], by_path["late.py"]["patch_omitted"]) == (None, "total_cap")
    assert by_path["binary.png"]["patch_omitted"] == "no_patch"  # GitHub sent no patch at all
    assert sum(len(f["patch"].splitlines()) for f in by_path.values() if f["patch"]) <= scraper.PATCH_LINES_TOTAL
    assert all(f["additions"] == 2 and f["deletions"] == 1 for f in by_path.values())


def test_file_without_patch_is_marked_no_patch() -> None:
    """A file GitHub returns without a patch (binary or too large) is listed with no_patch."""
    fake = FakeGh(prs=[_pr()], reviews=[_bot_review_raw()], compare=[_compare_page([_file("logo.png", None)])])

    bundles, *_ = _scrape(fake)

    only = bundles[0]["changes"]["files"][0]
    assert (only["patch"], only["patch_omitted"]) == (None, "no_patch")


def test_changes_incomplete_when_github_caps_commits_or_files() -> None:
    """complete is False when the commit total exceeds what came back, or the file list hit GitHub's limit."""
    short_commits = [_compare_page([_file("a.py")], commits=[_commit("c" * 40)], total_commits=400)]
    many_files = [_compare_page([_file(f"f{n}.py", 1) for n in range(3)])]

    with patch.object(scraper, "COMPARE_MAX_FILES", 3):
        a = scraper.build_changes("o/r", REVIEWED_SHA, HEAD_SHA, short_commits)
        b = scraper.build_changes("o/r", REVIEWED_SHA, HEAD_SHA, many_files)

    assert a["complete"] is False
    assert b["complete"] is False


def test_pages_are_merged_without_duplicate_files_or_commits() -> None:
    """A paginated compare is flattened; a file or commit repeated across pages appears once."""
    page1 = _compare_page([_file("a.py")], commits=[_commit("c1" * 20)], total_commits=2)
    page2 = _compare_page([_file("a.py"), _file("b.py")], commits=[_commit("c2" * 20)], total_commits=2)

    changes = scraper.build_changes("o/r", REVIEWED_SHA, HEAD_SHA, [page1, page2])

    assert [f["path"] for f in changes["files"]] == ["a.py", "b.py"]
    assert [c["sha"] for c in changes["commits"]] == ["c1" * 20, "c2" * 20]
    assert changes["complete"] is True


# 5. A failing compare falls back to comments only.
def test_failing_compare_is_unavailable_keeps_items_and_is_listed(capsys: pytest.CaptureFixture[str]) -> None:
    """After a force-push the compare 404s: the PR keeps its items, is flagged unavailable and is reported."""
    boom = subprocess.CalledProcessError(1, "gh", stderr="HTTP 404: No common ancestor")
    fake = FakeGh(
        prs=[_pr()],
        reviews=[_bot_review_raw()],
        conversation=[_raw("fixed it", id=21, ts="2026-10-01T13:00:00Z")],
        compare=boom,
    )

    bundles, scanned, failed, unavailable = _scrape(fake)

    assert bundles[0]["changes_status"] == "unavailable"
    assert bundles[0]["changes"] is None
    assert [i["id"] for i in bundles[0]["human_items"]] == [21]
    assert (scanned, failed) == (1, [])
    assert unavailable == ["o/r#7: HTTP 404: No common ancestor"]
    err = capsys.readouterr().err
    assert "o/r#7 changes unavailable: HTTP 404: No common ancestor" in err


def test_review_without_commit_id_is_unavailable() -> None:
    """A review that carries no commit_id cannot anchor a compare."""
    raw = _bot_review_raw()
    del raw["commit_id"]
    fake = FakeGh(prs=[_pr()], reviews=[raw])

    bundles, _scanned, _failed, unavailable = _scrape(fake)

    assert bundles[0]["changes_status"] == "unavailable"
    assert len(unavailable) == 1
    assert fake.compare_calls == []


def test_comment_load_failure_gives_an_empty_bundle_and_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    """A PR whose comments fail to load gets an empty bundle; the run continues and reports it."""
    error = subprocess.CalledProcessError(1, "gh", stderr="HTTP 404")

    class Broken(FakeGh):
        def __call__(self, args: list[str]) -> str:
            if any(a.endswith("/issues/7/comments") for a in args):
                raise error
            return super().__call__(args)

    bundles, scanned, failed, _unavailable = _scrape(Broken(prs=[_pr()], reviews=[_bot_review_raw()]))

    assert bundles[0]["ai_review"] is None and bundles[0]["human_items"] == []
    assert scanned == 1
    assert failed == ["o/r#7: HTTP 404"]
    assert "o/r#7 FAILED: HTTP 404" in capsys.readouterr().err


def test_scrape_prints_progress_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    """Search and per-PR progress lines go to stderr; stdout stays clean."""
    _scrape(FakeGh(prs=[_pr()], reviews=[_bot_review_raw()], head=REVIEWED_SHA))

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Searching o for PRs labelled 'ai-review'..." in captured.err
    assert "Found 1 labelled PRs." in captured.err
    assert "[1/1] o/r#7 fetching..." in captured.err
    assert "[1/1] o/r#7 done: AI review yes, 0 human items, changes none" in captured.err


def test_fetch_helpers_flatten_pages_and_hit_the_right_endpoints() -> None:
    """Paginated --slurp output becomes one flat list, per endpoint; head and compare use their own paths."""
    with patch.object(scraper, "run_gh", return_value='[[{"id": 1}, {"id": 2}], [{"id": 3}]]') as run_gh:
        assert [c["id"] for c in scraper.fetch_issue_comments("o/r", 7)] == [1, 2, 3]
        scraper.fetch_reviews("o/r", 7)
        scraper.fetch_review_comments("o/r", 7)
        scraper.fetch_compare("o/r", "base", "head")

    paths = [next(a for a in call.args[0] if a.startswith("repos/")) for call in run_gh.call_args_list]
    assert paths[:3] == ["repos/o/r/issues/7/comments", "repos/o/r/pulls/7/reviews", "repos/o/r/pulls/7/comments"]
    assert paths[3].startswith("repos/o/r/compare/base...head")


def test_write_bundles_json_keeps_review_items_and_changes(tmp_path: Path) -> None:
    """JSON output is one bundle per PR carrying the review, the items and the change status."""
    out = tmp_path / "out.json"
    bundle = scraper.build_bundle(_pr(), [_ai_review(), _item(id=2)], BOT)

    scraper.write_bundles([bundle], out)

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data[0]["ai_review"]["commit_id"] == REVIEWED_SHA
    assert [i["id"] for i in data[0]["human_items"]] == [2]
    assert data[0]["changes_status"] == "none"


def test_main_summary_lists_unavailable_changes(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """The stderr summary counts PRs, items, PRs without a review, load failures and unavailable changes."""
    bundles = [
        scraper.build_bundle(_pr(1), [_ai_review(), _item(id=2)], BOT),
        scraper.build_bundle(_pr(2), [], BOT),
    ]
    result = (bundles, 2, ["o/r#2: HTTP 404"], ["o/r#1: HTTP 404: no common ancestor"])
    with patch.object(scraper, "scrape", return_value=result):
        assert scraper.main(["--out", str(tmp_path / "o.json")]) == 0

    err = capsys.readouterr().err
    assert (
        "Labelled PRs: 2 | with human items: 1 | human items: 1 | no AI review found: 1 | "
        "comments failed to load: 1 | changes unavailable: 1" in err
    )
    assert "o/r#2: HTTP 404" in err
    assert "o/r#1: HTTP 404: no common ancestor" in err


def test_main_passes_bot_login_and_has_no_csv_or_mode_options(tmp_path: Path) -> None:
    """--bot-login reaches scrape(); --format and --mode no longer exist."""
    with patch.object(scraper, "scrape", return_value=([], 0, [], [])) as scrape:
        scraper.main(["--bot-login", "other[bot]", "--out", str(tmp_path / "o.json")])
    assert scrape.call_args.args == ("co-cddo", "ai-review", "other[bot]")

    for option in (["--mode", "marked"], ["--format", "csv"]):
        with pytest.raises(SystemExit):
            scraper.parse_args(option)


def test_main_reports_missing_gh(capsys: pytest.CaptureFixture[str]) -> None:
    """A missing gh binary gives a clear error and a non-zero exit code."""
    with patch.object(scraper, "scrape", side_effect=FileNotFoundError):
        assert scraper.main([]) == 1

    assert "gh CLI is not installed" in capsys.readouterr().err
