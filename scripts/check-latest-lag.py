#!/usr/bin/env python3
"""The lag guard, checked against throwaway repositories.

    python3 scripts/check-latest-lag.py

`scripts/latest-lag.py` decides what `.github/workflows/latest-lag.yml` puts in
an issue, so the number in the issue is worth reading only if it is right.
Three mistakes are easy to make and quiet:

  * calling a smoke test still in flight a release problem — a tag a couple of
    commits behind `main` is normal, which is what the threshold is for;
  * calling a tag that `main` never had "behind", sending the reader looking
    for a smoke run that never happened — it is diverged;
  * reporting zero when the checkout does not have the tag's commit, because
    `ls-remote` answered but the graph cannot.

Every case here is a real git repository: commits, a tag, a `main` that moved.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("latest-lag.py")
_spec = importlib.util.spec_from_file_location("latest_lag", SCRIPT)
latest_lag = importlib.util.module_from_spec(_spec)
# dataclasses resolves string annotations through sys.modules; a module that
# was loaded but never registered is None there, and every dataclass fails.
sys.modules[_spec.name] = latest_lag
_spec.loader.exec_module(latest_lag)

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    if ok:
        print(f"ok   {name}")
    else:
        failures += 1
        print(f"FAIL {name}{f' — {detail}' if detail else ''}")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=check@example.com", "-c", "user.name=check", *args],
        cwd=repo, capture_output=True, text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def make_repo(tmp: Path, commits: int = 2) -> tuple[Path, list[str]]:
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    shas = []
    for number in range(1, commits + 1):
        (repo / "log.txt").write_text("".join(f"line {i}\n" for i in range(1, number + 1)))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", f"commit {number}")
        shas.append(git(repo, "rev-parse", "HEAD").strip())
    return repo, shas


def cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


def case_within_threshold(tmp: Path) -> None:
    repo, shas = make_repo(tmp, commits=4)
    git(repo, "tag", "latest", shas[0])
    lag = latest_lag.measure(str(repo), remote=str(repo), threshold=3)
    check(
        "a tag three commits behind is inside the threshold",
        lag.status == "ok" and lag.ahead == 3,
        f"{lag.status} ahead={lag.ahead}",
    )


def case_behind(tmp: Path) -> None:
    repo, shas = make_repo(tmp, commits=5)
    git(repo, "tag", "latest", shas[0])
    lag = latest_lag.measure(str(repo), remote=str(repo), threshold=3)
    check(
        "four commits behind is a lag",
        lag.status == "behind" and lag.ahead == 4,
        f"{lag.status} ahead={lag.ahead}",
    )
    subjects = [commit.split(" ", 1)[1] for commit in lag.commits]
    check(
        "  every missing commit is listed, newest first",
        subjects == ["commit 5", "commit 4", "commit 3", "commit 2"],
        str(subjects),
    )
    check("  the measurement carries the threshold it applied", lag.threshold == 3, str(lag.threshold))


def case_up_to_date(tmp: Path) -> None:
    repo, shas = make_repo(tmp)
    git(repo, "tag", "latest", shas[-1])
    lag = latest_lag.measure(str(repo), remote=str(repo), threshold=3)
    check(
        "a tag at main is up to date",
        lag.status == "ok" and lag.ahead == 0,
        f"{lag.status} ahead={lag.ahead}",
    )


def case_missing_tag(tmp: Path) -> None:
    repo, shas = make_repo(tmp)
    lag = latest_lag.measure(str(repo), remote=str(repo), threshold=3)
    check(
        "a missing tag is missing",
        lag.status == "missing" and lag.latest is None,
        f"{lag.status} latest={lag.latest}",
    )
    check("  main is still reported", lag.main == shas[-1], f"{lag.main} != {shas[-1]}")

    out = tmp / "report"
    done = cli("--report", str(out), "--repo", str(repo), "--remote", str(repo))
    body = (out / "body.md").read_text() if (out / "body.md").exists() else ""
    check(
        "  the report says the tag does not exist",
        done.returncode == 0 and "does not exist" in body,
        body[:200] or done.stderr,
    )


def case_diverged(tmp: Path) -> None:
    repo, shas = make_repo(tmp)
    git(repo, "tag", "latest", shas[0])
    git(repo, "checkout", "-q", "-b", "side", shas[0])
    (repo / "log.txt").write_text("side\n")
    git(repo, "commit", "-qam", "side commit")
    side = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "tag", "-f", "latest", side)
    git(repo, "checkout", "-q", "main")
    lag = latest_lag.measure(str(repo), remote=str(repo), threshold=1)
    check(
        "a tag main never had is diverged, not behind",
        lag.status == "diverged" and lag.latest == side,
        f"{lag.status} latest={lag.latest}",
    )


def case_cli(tmp: Path) -> None:
    repo, shas = make_repo(tmp, commits=5)
    git(repo, "tag", "latest", shas[0])
    behind = cli("--check", "--repo", str(repo), "--remote", str(repo), "--threshold", "3")
    check(
        "--check exits 1 when there is something to say",
        behind.returncode == 1 and behind.stdout.startswith("behind:"),
        f"exit {behind.returncode}: {behind.stdout.strip()}{behind.stderr.strip()}",
    )
    git(repo, "tag", "-f", "latest", shas[-1])
    ok = cli("--check", "--repo", str(repo), "--remote", str(repo), "--threshold", "3")
    check(
        "--check exits 0 when the tag is current",
        ok.returncode == 0 and ok.stdout.startswith("ok:"),
        f"exit {ok.returncode}: {ok.stdout.strip()}{ok.stderr.strip()}",
    )


def case_report(tmp: Path) -> None:
    repo, shas = make_repo(tmp, commits=5)
    git(repo, "tag", "latest", shas[0])
    out = tmp / "report"
    done = cli("--report", str(out), "--repo", str(repo), "--remote", str(repo), "--threshold", "3")
    check("--report writes the issue files", done.returncode == 0, done.stderr)
    title = (out / "title.txt").read_text().strip()
    body = (out / "body.md").read_text()
    status = json.loads((out / "status.json").read_text())
    check(
        "  the title is the stable marker the workflow searches for",
        title == latest_lag.TITLE,
        title,
    )
    check(
        "  the body names both commits",
        shas[0] in body and shas[-1] in body,
        body[:200],
    )
    check(
        "  the body lists every missing commit by subject",
        all(f"commit {n}" in body for n in (2, 3, 4, 5)),
        body,
    )
    check(
        "  status.json agrees with the measurement",
        status["status"] == "behind" and status["ahead"] == 4,
        json.dumps(status),
    )


def case_missing_objects(tmp: Path) -> None:
    upstream, shas = make_repo(tmp)
    git(upstream, "tag", "latest", shas[0])
    clone = tmp / "clone"
    # `file://`, not the bare path: git ignores --depth on a local clone and
    # copies every object, which would leave the tag's commit present and this
    # case testing nothing.
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "--no-tags", f"file://{upstream}", str(clone)],
        check=True, capture_output=True, text=True,
    )
    try:
        latest_lag.measure(str(clone), remote="origin", threshold=3)
    except latest_lag.GitError as error:
        check(
            "a checkout without the tag's commit fails instead of guessing",
            "fetch" in str(error),
            str(error),
        )
    else:
        check("a checkout without the tag's commit fails instead of guessing", False, "measure returned a value")
    done = cli("--check", "--repo", str(clone), "--remote", "origin", "--threshold", "3")
    check(
        "  the CLI exits 2, so the scheduled job fails loudly",
        done.returncode == 2,
        f"exit {done.returncode}: {done.stderr.strip()}",
    )


CASES = [
    ("within the threshold", case_within_threshold),
    ("behind", case_behind),
    ("up to date", case_up_to_date),
    ("missing tag", case_missing_tag),
    ("diverged", case_diverged),
    ("cli exit codes", case_cli),
    ("report files", case_report),
    ("missing objects", case_missing_objects),
]


def main() -> int:
    for name, case in CASES:
        with tempfile.TemporaryDirectory() as directory:
            try:
                case(Path(directory))
            except Exception as error:  # a broken fixture is a failure, not a crash
                check(name, False, f"{type(error).__name__}: {error}")
    print(f"\n{len(CASES)} cases, {failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
