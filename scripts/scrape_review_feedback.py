"""Track PRs using the AI review label across a GitHub organisation, and scrape what followed the review.

Lists every PR in the organisation that currently carries the review label. For each PR it
reads the conversation comments, review bodies and inline review comments and finds the AI
reviewer's first review by its author (``--bot-login``), never by a header. The bundle for the
PR holds that review, every human item posted after it, and the code changes pushed since the
commit the bot reviewed (commits plus capped per-file patches).

Output is JSON: one bundle per PR (see ``Bundle`` below), read by ``analyse_review_feedback.py``.
Nothing is posted to GitHub.

Limitations:
    - PRs that had the label removed after the review ran are not found, because the
      search only sees the current labels.
    - Only repositories readable with the authenticated ``gh`` login are scanned. PRs whose
      comments fail to load are listed on stderr and get no items.
    - A PR with no review from ``--bot-login`` has no anchor, so its human items are skipped.
      Only the first AI review is the anchor; later ones are dropped as bot items.
    - If the compare fails (for example after a force-push) the PR keeps its comments and is
      marked ``changes_status: "unavailable"``.
    - Patches are cut to ``PATCH_LINES_PER_FILE`` lines per file and ``PATCH_LINES_TOTAL`` lines
      overall, in the order GitHub lists the files.

Usage:
    uv run python scripts/scrape_review_feedback.py --out feedback.json
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal, TypedDict

from ai_reviewer.diff_filter import is_ignored

DEFAULT_ORG = "co-cddo"
DEFAULT_LABEL = "ai-review"
DEFAULT_BOT_LOGIN = "gds-idea-ai-reviewer[bot]"

# gh caps search results at 1000; hitting it means the scrape is probably incomplete.
SEARCH_LIMIT = 1000

# Bounds on how much patch text a PR contributes (and so on the analyser's model input).
PATCH_LINES_PER_FILE = 150
PATCH_LINES_TOTAL = 1500
MAX_BODY_CHARS = 3000

# The most commits and files GitHub's compare endpoint will list; reaching either means the list is cut short.
COMPARE_MAX_COMMITS = 10_000
COMPARE_MAX_FILES = 3_000

ChangesStatus = Literal["ok", "none", "unavailable"]


class Item(TypedDict):
    """One conversation comment, review body or inline comment, flattened."""

    source: Literal["conversation", "review_body", "inline"]
    id: int
    url: str
    author: str
    author_type: str
    author_is_pr_author: bool
    created_at: str
    body: str
    path: str | None
    line: int | None
    diff_hunk: str | None
    in_reply_to_id: int | None


class Commit(TypedDict):
    """A commit pushed after the AI review."""

    sha: str
    url: str
    date: str
    message: str


class ChangedFile(TypedDict):
    """A file changed after the AI review, with its patch unless that was omitted."""

    path: str
    status: str
    additions: int
    deletions: int
    patch: str | None
    patch_omitted: Literal["file_cap", "total_cap", "no_patch"] | None


class Changes(TypedDict):
    """Everything pushed between the commit the bot reviewed and the PR's head."""

    base_sha: str
    head_sha: str
    compare_url: str
    complete: bool
    commits: list[Commit]
    files: list[ChangedFile]


class Bundle(TypedDict):
    """One labelled PR: the AI review, the human items after it and the later code changes."""

    repo: str
    pr_number: int
    pr_url: str
    pr_title: str
    pr_state: str
    pr_author: str
    ai_review: dict | None  # an Item plus "commit_id"
    human_items: list[Item]
    changes_status: ChangesStatus
    changes: Changes | None


def _progress(message: str) -> None:
    """Print a progress line to stderr, flushed so it shows immediately (stdout may carry the output)."""
    print(message, file=sys.stderr, flush=True)


def run_gh(args: list[str]) -> str:
    """Run a ``gh`` command and return its stdout.

    Raises:
        subprocess.CalledProcessError: If ``gh`` exits non-zero.
    """
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=True)
    return result.stdout


def search_labelled_prs(org: str, label: str) -> list[dict]:
    """Return the PRs in ``org`` that currently carry ``label``, in any state."""
    output = run_gh(
        [
            "search",
            "prs",
            "--owner",
            org,
            "--label",
            label,
            "--limit",
            str(SEARCH_LIMIT),
            "--json",
            "number,repository,state,url,title,author",
        ]
    )
    return json.loads(output)


def _fetch_pages(path: str) -> list:
    """Return the pages of a paginated REST endpoint, one decoded JSON value per page."""
    return json.loads(run_gh(["api", "--paginate", "--slurp", path]))


def _fetch_paginated(path: str) -> list[dict]:
    """Return every item from a paginated REST list endpoint."""
    return [item for page in _fetch_pages(path) for item in page]


def fetch_issue_comments(repo: str, pr_number: int) -> list[dict]:
    """Return every conversation comment on a PR."""
    return _fetch_paginated(f"repos/{repo}/issues/{pr_number}/comments")


def fetch_reviews(repo: str, pr_number: int) -> list[dict]:
    """Return every review on a PR (the review body, not its inline comments)."""
    return _fetch_paginated(f"repos/{repo}/pulls/{pr_number}/reviews")


def fetch_review_comments(repo: str, pr_number: int) -> list[dict]:
    """Return every inline (diff line) review comment on a PR."""
    return _fetch_paginated(f"repos/{repo}/pulls/{pr_number}/comments")


def fetch_head_sha(repo: str, pr_number: int) -> str:
    """Return the SHA of the PR's current head commit."""
    return run_gh(["api", f"repos/{repo}/pulls/{pr_number}", "--jq", ".head.sha"]).strip()


def fetch_compare(repo: str, base_sha: str, head_sha: str) -> list[dict]:
    """Return every page of the compare between two commits (each page has commits and files)."""
    return _fetch_pages(f"repos/{repo}/compare/{base_sha}...{head_sha}?per_page=100")


def normalise(raw: dict, source: str, pr_author: str) -> dict:
    """Flatten a conversation comment, review body or inline comment into one shape.

    Review bodies also keep ``commit_id`` (the commit the review was written against).

    Args:
        raw: The item as returned by the GitHub REST API.
        source: ``conversation``, ``review_body`` or ``inline``.
        pr_author: Login of the PR author, used to flag their own comments.
    """
    user = raw.get("user") or {}
    item = {
        "source": source,
        "id": raw["id"],
        "url": raw.get("html_url", ""),
        "author": user.get("login", ""),
        "author_type": user.get("type", ""),
        "author_is_pr_author": user.get("login") == pr_author,
        # Reviews carry submitted_at; the other two carry created_at.
        "created_at": raw.get("created_at") or raw.get("submitted_at") or "",
        "body": raw.get("body") or "",
        "path": raw.get("path"),
        "line": raw.get("line") or raw.get("original_line"),
        "diff_hunk": raw.get("diff_hunk"),
        "in_reply_to_id": raw.get("in_reply_to_id"),
    }
    if source == "review_body":
        item["commit_id"] = raw.get("commit_id")
    return item


def find_ai_review(items: list[dict], bot_login: str) -> dict | None:
    """Return the earliest review body written by the AI reviewer, or None."""
    reviews = [i for i in items if i["source"] == "review_body" and i["author"] == bot_login]
    return min(reviews, key=lambda i: i["created_at"], default=None)


def select_human_items(items: list[dict], ai_review: dict, bot_login: str) -> list[dict]:
    """Keep human items posted at or after the AI review, oldest first.

    Drops bots (including the AI reviewer and its run-cost comment) and empty review bodies, which GitHub
    creates as containers for inline comments.
    """
    kept = []
    for item in items:
        if item["author"] == bot_login or item["author_type"] == "Bot":
            continue
        if item["source"] == "review_body" and not item["body"].strip():
            continue
        # GitHub timestamps are UTC ISO-8601 in a fixed format, so strings sort chronologically.
        if item["created_at"] < ai_review["created_at"]:
            continue
        kept.append({k: v for k, v in item.items() if k != "commit_id"})
    return sorted(kept, key=lambda i: i["created_at"])


def build_bundle(pr: dict, items: list[dict], bot_login: str) -> Bundle:
    """Combine a PR, its AI review and the human items that followed it into one record.

    ``ai_review`` is None, and ``human_items`` empty, when the PR has no review from ``bot_login``.
    The code changes are attached separately by ``attach_changes``.
    """
    ai_review = find_ai_review(items, bot_login)
    return {
        "repo": pr["repository"]["nameWithOwner"],
        "pr_number": pr["number"],
        "pr_url": pr["url"],
        "pr_title": pr["title"],
        "pr_state": pr["state"],
        "pr_author": (pr.get("author") or {}).get("login", ""),
        "ai_review": ai_review,
        "human_items": select_human_items(items, ai_review, bot_login) if ai_review else [],
        "changes_status": "none",
        "changes": None,
    }


def _cap_patches(files: list[dict]) -> list[ChangedFile]:
    """Turn compare file entries into ChangedFiles with patches cut to the per-file and total line caps."""
    capped: list[ChangedFile] = []
    used = 0
    exhausted = False
    for raw in files:
        entry: ChangedFile = {
            "path": raw["filename"],
            "status": raw.get("status", ""),
            "additions": raw.get("additions", 0),
            "deletions": raw.get("deletions", 0),
            "patch": None,
            "patch_omitted": None,
        }
        patch = raw.get("patch")
        if not patch:
            entry["patch_omitted"] = "no_patch"
        else:
            lines = patch.splitlines()
            cut = len(lines) > PATCH_LINES_PER_FILE
            kept = lines[:PATCH_LINES_PER_FILE]
            if exhausted or used + len(kept) > PATCH_LINES_TOTAL:
                exhausted = True
                entry["patch_omitted"] = "total_cap"
            else:
                used += len(kept)
                entry["patch"] = "\n".join(kept)
                entry["patch_omitted"] = "file_cap" if cut else None
        capped.append(entry)
    return capped


def build_changes(repo: str, base_sha: str, head_sha: str, pages: list[dict]) -> Changes:
    """Build the Changes block from the pages of a compare response.

    Files that ``ai_reviewer.diff_filter.is_ignored`` matches are removed. Commits and files repeated across
    pages are listed once.
    """
    commits: dict[str, Commit] = {}
    files: dict[str, dict] = {}
    for page in pages:
        for raw in page.get("commits", []):
            detail = raw.get("commit", {})
            date = (detail.get("committer") or detail.get("author") or {}).get("date", "")
            commits.setdefault(
                raw["sha"],
                {
                    "sha": raw["sha"],
                    "url": raw.get("html_url", ""),
                    "date": date,
                    "message": detail.get("message", "")[:MAX_BODY_CHARS],
                },
            )
        for raw in page.get("files", []):
            files.setdefault(raw["filename"], raw)
    total_commits = max((page.get("total_commits", 0) for page in pages), default=0)
    complete = len(commits) >= total_commits and len(commits) < COMPARE_MAX_COMMITS and len(files) < COMPARE_MAX_FILES
    kept_files = [f for path, f in files.items() if not is_ignored(path)]
    return {
        "base_sha": base_sha,
        "head_sha": head_sha,
        "compare_url": f"https://github.com/{repo}/compare/{base_sha}...{head_sha}",
        "complete": complete,
        "commits": list(commits.values()),
        "files": _cap_patches(kept_files),
    }


def attach_changes(bundle: Bundle) -> str | None:
    """Fill in ``changes_status`` and ``changes`` on a bundle that has an AI review.

    Returns:
        A reason string when the changes are unavailable, otherwise None.
    """
    review = bundle["ai_review"]
    if review is None:
        return None
    repo, number = bundle["repo"], bundle["pr_number"]
    base_sha = review.get("commit_id")
    if not base_sha:
        bundle["changes_status"] = "unavailable"
        return "the AI review has no commit_id"
    try:
        head_sha = fetch_head_sha(repo, number)
        if head_sha == base_sha:
            bundle["changes_status"] = "none"
            return None
        bundle["changes"] = build_changes(repo, base_sha, head_sha, fetch_compare(repo, base_sha, head_sha))
    except subprocess.CalledProcessError as exc:
        bundle["changes_status"] = "unavailable"
        return exc.stderr.strip() or str(exc)
    bundle["changes_status"] = "ok"
    return None


def write_bundles(bundles: list[Bundle], out: Path | None) -> None:
    """Write bundles as JSON to ``out``, or to stdout when ``out`` is None."""
    handle = out.open("w", encoding="utf-8") if out else sys.stdout
    try:
        json.dump(bundles, handle, indent=2)
        handle.write("\n")
    finally:
        if out:
            handle.close()


def scrape(org: str, label: str, bot_login: str) -> tuple[list[Bundle], int, list[str], list[str]]:
    """Collect one bundle for every labelled PR.

    A PR whose comments could not be loaded gets a bundle with no AI review and no items. A PR whose
    compare failed keeps its items and is marked ``unavailable``.

    Returns:
        Tuple of (bundles, number of PRs scanned, PRs whose comments failed to load, PRs whose changes
        were unavailable), the last two as ``repo#number: reason`` strings.
    """
    _progress(f"Searching {org} for PRs labelled '{label}'...")
    prs = search_labelled_prs(org, label)
    _progress(f"Found {len(prs)} labelled PRs.")
    if len(prs) >= SEARCH_LIMIT:
        print(f"Warning: search returned {SEARCH_LIMIT} PRs, the cap; results may be incomplete.", file=sys.stderr)

    bundles: list[Bundle] = []
    failed: list[str] = []
    unavailable: list[str] = []
    for index, pr in enumerate(prs, start=1):
        repo = pr["repository"]["nameWithOwner"]
        number = pr["number"]
        author = (pr.get("author") or {}).get("login", "")
        label_text = f"[{index}/{len(prs)}] {repo}#{number}"
        _progress(f"{label_text} fetching...")
        started = time.monotonic()
        try:
            items = (
                [normalise(c, "conversation", author) for c in fetch_issue_comments(repo, number)]
                + [normalise(r, "review_body", author) for r in fetch_reviews(repo, number)]
                + [normalise(c, "inline", author) for c in fetch_review_comments(repo, number)]
            )
        except subprocess.CalledProcessError as exc:
            reason = exc.stderr.strip() or str(exc)
            failed.append(f"{repo}#{number}: {reason}")
            _progress(f"{label_text} FAILED: {reason}")
            items = []
        bundle = build_bundle(pr, items, bot_login)
        reason = attach_changes(bundle)
        if reason is not None:
            unavailable.append(f"{repo}#{number}: {reason}")
            _progress(f"{label_text} changes unavailable: {reason}")
        bundles.append(bundle)
        _progress(
            f"{label_text} done: AI review {'yes' if bundle['ai_review'] else 'no'}, "
            f"{len(bundle['human_items'])} human items, changes {bundle['changes_status']} "
            f"({time.monotonic() - started:.1f}s)"
        )
    return bundles, len(prs), failed, unavailable


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", default=DEFAULT_ORG, help="GitHub organisation to search (default: %(default)s)")
    parser.add_argument("--label", default=DEFAULT_LABEL, help="PR label to search for (default: %(default)s)")
    parser.add_argument(
        "--bot-login",
        default=DEFAULT_BOT_LOGIN,
        help="Login of the AI reviewer, used to find its review (default: %(default)s)",
    )
    parser.add_argument("--out", type=Path, help="Output JSON file (default: stdout)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Track labelled PRs, their human feedback and later code changes, and write them out. Returns the exit code."""
    args = parse_args(argv)
    try:
        bundles, scanned, failed, unavailable = scrape(args.org, args.label, args.bot_login)
    except FileNotFoundError:
        print("Error: the gh CLI is not installed or not on PATH.", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"Error: gh failed (is it authenticated? try `gh auth status`): {exc.stderr.strip()}", file=sys.stderr)
        return 1

    write_bundles(bundles, args.out)

    with_items = [b for b in bundles if b["human_items"]]
    no_ai_review = [b for b in bundles if b["ai_review"] is None]
    print(
        f"Labelled PRs: {scanned} | with human items: {len(with_items)} | "
        f"human items: {sum(len(b['human_items']) for b in bundles)} | "
        f"no AI review found: {len(no_ai_review)} | comments failed to load: {len(failed)} | "
        f"changes unavailable: {len(unavailable)}",
        file=sys.stderr,
    )
    if failed:
        print("PRs whose comments could not be read (listed with no items):", file=sys.stderr)
        for line in failed:
            print(f"  {line}", file=sys.stderr)
    if unavailable:
        print("PRs whose code changes could not be fetched (comments only):", file=sys.stderr)
        for line in unavailable:
            print(f"  {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
