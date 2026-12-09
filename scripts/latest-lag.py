#!/usr/bin/env python3
"""How far has the `latest` tag fallen behind `main`?

`tag-latest.yml` moves `latest` to the revision that passed the consumer smoke
test, and every example that writes `@latest` resolves to it. A workflow that
*skips* is green everywhere anyone looks, though: in December 2026 the smoke
test was red for three days, the tag workflow skipped every run, `latest` stayed
35 commits behind, and every consumer kept getting the stale review workflow.
Nothing said so.

This file says so. It measures the gap and can write the issue that reports it;
`.github/workflows/latest-lag.yml` runs it on a schedule and keeps one issue
open while the gap is wider than the threshold.

    python3 scripts/latest-lag.py --check                # exit 1 when lagging
    python3 scripts/latest-lag.py --report DIR           # write title.txt, body.md, status.json

Two sources, on purpose: the remote says which SHAs `latest` and `main` point
at (`git ls-remote`), and the local commit graph says whether one is behind the
other. A tag main has never had is *diverged*, not behind — calling it "behind"
would send the reader looking for a smoke run that never happened.

The checkout must already have both revisions; nothing here fetches.
`actions/checkout` with `fetch-depth: 0` clones every branch and tag.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# The issue title is the marker the workflow searches for. It is stable on
# purpose: `gh issue list` matches on it, and an edited title must not make the
# guard open a second issue.
TITLE = "release: latest is behind main"

# A smoke test takes minutes, and a handful of commits can land while it runs.
# Past this many, the tag is not keeping up rather than still catching up.
DEFAULT_THRESHOLD = 3

# An issue with 300 bullets is not read. The count stays honest in the prose;
# the list is a sample.
MAX_COMMITS = 30


class GitError(RuntimeError):
    """git could not answer, and a guess would be worse than a failure."""


@dataclass
class Lag:
    status: str  # ok | missing | behind | diverged
    threshold: int
    latest: str | None = None
    main: str | None = None
    ahead: int = 0
    main_date: str | None = None
    commits: list[str] = field(default_factory=list)


def run(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)


def git(repo: str, *args: str) -> str:
    done = run(repo, *args)
    if done.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {done.stderr.strip() or done.returncode}")
    return done.stdout


def advertised(repo: str, remote: str) -> tuple[str | None, str | None]:
    """The SHAs the remote advertises for refs/tags/latest and refs/heads/main."""
    out = git(repo, "ls-remote", remote, "refs/tags/latest", "refs/heads/main")
    latest = main = None
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == "refs/tags/latest":
            latest = sha
        elif ref == "refs/heads/main":
            main = sha
    return latest, main


def commit_of(repo: str, sha: str) -> str:
    """The commit a ref points at — `latest` may one day be an annotated tag."""
    done = run(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    if done.returncode != 0 or not done.stdout.strip():
        raise GitError(
            f"{sha} is advertised by the remote but is not in this checkout — "
            "fetch it (actions/checkout with fetch-depth: 0 fetches every tag)"
        )
    return done.stdout.strip()


def is_ancestor(repo: str, older: str, newer: str) -> bool:
    done = run(repo, "merge-base", "--is-ancestor", older, newer)
    if done.returncode not in (0, 1):
        raise GitError(f"git merge-base --is-ancestor: {done.stderr.strip()}")
    return done.returncode == 0


def measure(repo: str = ".", remote: str = "origin", threshold: int = DEFAULT_THRESHOLD) -> Lag:
    latest_sha, main_sha = advertised(repo, remote)
    if main_sha is None:
        raise GitError(f"{remote} advertises no main branch")
    main = commit_of(repo, main_sha)
    main_date = git(repo, "log", "-1", "--format=%cs", main).strip() or None
    if latest_sha is None:
        return Lag("missing", threshold, main=main, main_date=main_date)
    latest = commit_of(repo, latest_sha)
    # The tag counts as behind only when the graph says it is behind. Anything
    # else is a tag main never had, which is a different problem with the same
    # issue: the examples resolve to a revision nobody merged.
    if not is_ancestor(repo, latest, main):
        return Lag("diverged", threshold, latest=latest, main=main, main_date=main_date)
    ahead = int(git(repo, "rev-list", "--count", f"{latest}..{main}").strip() or 0)
    commits = git(
        repo, "log", f"--max-count={MAX_COMMITS}", "--format=%h %s", f"{latest}..{main}"
    ).splitlines()
    return Lag(
        "behind" if ahead > threshold else "ok",
        threshold,
        latest=latest,
        main=main,
        ahead=ahead,
        main_date=main_date,
        commits=commits,
    )


def report_body(lag: Lag) -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    lines = [
        "<!-- latest-lag-guard -->",
        "",
        "Every example in this repository that writes `@latest` resolves to the commit below.",
        "`.github/workflows/tag-latest.yml` moves the tag only after the consumer smoke test",
        "passes, so an issue here means that has stopped happening.",
        "",
        "| ref | commit |",
        "| --- | --- |",
        f"| `latest` | `{lag.latest or 'missing'}` |",
        f"| `main` | `{lag.main or 'missing'}` |",
        "",
    ]
    if lag.status == "missing":
        lines.append(
            "The `latest` tag does not exist: `tag-latest.yml` has never completed, or the tag "
            "was deleted. Until it is back, `@latest` resolves to nothing in every consumer."
        )
    elif lag.status == "diverged":
        lines.append(
            f"`latest` points at `{lag.latest}`, which is not an ancestor of `main`. The tag sits "
            "on a revision `main` has never had, so no smoke run on `main` can have produced it."
        )
    else:
        lines.append(
            f"`main` is **{lag.ahead} commits ahead** of `latest`; the guard speaks up past "
            f"{lag.threshold}."
        )
        if lag.main_date:
            lines.append(f"The newest commit on `main` is from {lag.main_date}.")
        if lag.commits:
            lines.extend([
                "",
                "<details><summary>commits on `main` that `latest` does not have</summary>",
                "",
            ])
            for commit in lag.commits:
                sha, _, subject = commit.partition(" ")
                lines.append(f"- `{sha}` {subject}")
            if lag.ahead > len(lag.commits):
                lines.append(f"- … and {lag.ahead - len(lag.commits)} more")
            lines.extend(["", "</details>"])
    if repository:
        lines.extend([
            "",
            f"[The consumer smoke test](https://github.com/{repository}/actions/workflows/smoke.yml) "
            "is what moves the tag, so a red run — or one that never started — is why this is open. "
            "This issue is updated every six hours and closed when `latest` catches up.",
        ])
    return "\n".join(lines) + "\n"


def write_report(directory: str, lag: Lag) -> None:
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    (out / "title.txt").write_text(TITLE + "\n")
    (out / "body.md").write_text(report_body(lag))
    (out / "status.json").write_text(json.dumps({
        "status": lag.status,
        "title": TITLE,
        "latest": lag.latest,
        "main": lag.main,
        "ahead": lag.ahead,
        "threshold": lag.threshold,
        "main_date": lag.main_date,
        "commits": lag.commits,
    }, indent=2) + "\n")


def describe(lag: Lag) -> str:
    if lag.status == "missing":
        return "missing: the remote advertises no `latest` tag"
    latest = (lag.latest or "missing")[:12]
    main = (lag.main or "missing")[:12]
    if lag.status == "diverged":
        return f"diverged: latest {latest} is not an ancestor of main {main}"
    commits = "commit" if lag.ahead == 1 else "commits"
    verdict = "behind" if lag.status == "behind" else "ok"
    return f"{verdict}: latest {latest} trails main {main} by {lag.ahead} {commits} (threshold {lag.threshold})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure how far the latest tag trails main.")
    parser.add_argument(
        "--check", action="store_true",
        help="exit 1 when latest is missing, diverged, or more than --threshold commits behind",
    )
    parser.add_argument(
        "--report", metavar="DIR",
        help="write title.txt, body.md and status.json into DIR (exits 0 unless the measurement fails)",
    )
    parser.add_argument("--repo", default=".", help="the checkout to read (default: .)")
    parser.add_argument("--remote", default="origin", help="the remote to ask (default: origin)")
    parser.add_argument(
        "--threshold", type=int, default=DEFAULT_THRESHOLD,
        help=f"commits main may run ahead before it counts as a lag (default: {DEFAULT_THRESHOLD})",
    )
    args = parser.parse_args(argv)

    try:
        lag = measure(args.repo, args.remote, args.threshold)
    except GitError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.report:
        write_report(args.report, lag)
    print(describe(lag))
    if args.check:
        return 0 if lag.status == "ok" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
