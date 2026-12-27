#!/usr/bin/env python3
"""Static checks on this repository's workflow files.

ai-review.yml is the most consequential file here and the least exercised: it
triggers on workflow_call, pull_request and workflow_dispatch, and a push to main
produces a run with zero jobs. So a broken ai-review.yml sits on main until
somebody opens a pull request — which happened three times in two days, every
time to me.

Each of those three was statically decidable, and none needed a model, a key or
a network call:

  1. `env:` with nothing under it parses as env: null, which is not a mapping.
     Deleting a key from `env:` leaves the key behind.
  2. The `env` context is not available in a `uses:` step's `with:`. Reaching for
     it fails workflow validation with zero jobs.
  3. `uses: owner/repo@<ref>` with a comment welded onto the ref silently stops
     being a ref.

This reads YAML, so it reports the job and step rather than a line number —
which is also the unit that has to change.

Exits non-zero on the first failure with the file named.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

# `env` is unavailable in `with:` for `uses:` steps. Matched on the context only,
# not the whole expression, so `format('{0}', inputs.env)` is not a false hit.
FORBIDDEN_IN_WITH = ("env.",)

# `runner` is only available once a job has a runner; a workflow- or job-level
# `env:` using it fails workflow validation with zero jobs.
FORBIDDEN_IN_STATIC_ENV = ("runner.",)

KNOWN_LOCAL_PREFIXES = "./", ".github/"

# `${{ ... }}` is not bash: the runner replaces it before the shell sees it.
# A syntax check has to do the same, or every expression reads as a broken
# brace.
EXPRESSION = re.compile(r"\$\{\{[^}]*\}\}")

# A `gh` call needs a repository. In a job that never checks the repository
# out, `gh` has none to work in — and the call fails before it does anything.
# This was found by a real run: `gh label create` without `--repo` failed, the
# label was never created, and the pull request that followed could not carry
# it.
GH_NEEDS_REPO = re.compile(r"\bgh\s+(pr|issue|label|release)\b")
REPO_FLAG = re.compile(r"(--repo|-R)(\s|=)")

# A reusable workflow reaches a secret through `${{ secrets.NAME }}` and can
# only reach the ones it declared: a caller that passes an undeclared one fails
# validation, and a declaration nobody reads is a secret a caller is told to
# provide for nothing.
SECRET_REF = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)")

# A reusable workflow may not be granted more than the caller gives. Adding a
# permission to the called workflow is therefore a breaking change for every
# caller: GitHub ends the run in `startup_failure` before a job exists. The
# published example is the file every adopter pastes, so it has to carry every
# scope the called workflow asks for.
REUSABLE_SELF = re.compile(
    r"^agents-market/github-workflows/\.github/workflows/(?P<name>[^@]+)@"
)


def permission_map(value: object) -> dict[str, str]:
    """`permissions:` as scope -> read|write; `read-all`/`write-all` as `*`."""
    if isinstance(value, str):
        if value == "read-all":
            return {"*": "read"}
        if value == "write-all":
            return {"*": "write"}
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(key): str(level).lower()
        for key, level in value.items()
        if str(level).lower() != "none"
    }


def check(path: pathlib.Path, spec: dict) -> list[str]:
    problems: list[str] = []

    # 1. a top-level `env:` must be a mapping, not null and not a scalar
    env = spec.get("env")
    if "env" in spec and not isinstance(env, dict):
        problems.append(
            f"top-level `env:` is {type(env).__name__}, not a mapping — deleting the "
            f"last key leaves the key behind and Actions rejects the whole file"
        )
    for key, value in (env if isinstance(env, dict) else {}).items():
        text = str(value)
        if "${{" in text and any(c in text for c in FORBIDDEN_IN_STATIC_ENV):
            problems.append(
                f"top-level `env.{key}` uses the `runner` context, which is only "
                f"available in steps — GitHub rejects the whole workflow file"
            )

    # 6. PyYAML loads the trigger key `on` as the boolean True, so `spec["on"]`
    #    finds nothing and the secrets block has to be looked up both ways.
    triggers = spec.get("on") if "on" in spec else spec.get(True)
    call = triggers.get("workflow_call") if isinstance(triggers, dict) else None
    declared = (call.get("secrets") or {}) if isinstance(call, dict) else None
    referenced: dict[str, str] = {}

    for job_id, job in (spec.get("jobs") or {}).items():
        job_env = job.get("env")
        if job_env is not None and not isinstance(job_env, dict):
            problems.append(
                f"{job_id}: job-level `env:` is {type(job_env).__name__}, not a mapping"
            )
        for key, value in (job_env if isinstance(job_env, dict) else {}).items():
            text = str(value)
            if "${{" in text and any(c in text for c in FORBIDDEN_IN_STATIC_ENV):
                problems.append(
                    f"{job_id}: job-level `env.{key}` uses the `runner` context, "
                    f"which is only available in steps — GitHub rejects the whole workflow file"
                )
        for index, step in enumerate(job.get("steps") or [], start=1):
            where = f"{job_id} / step {index} ({step.get('name') or step.get('uses') or 'unnamed'})"

            # 3. the ref in `uses:` must be a ref
            uses = step.get("uses")
            if isinstance(uses, str) and "@" in uses and not uses.startswith(KNOWN_LOCAL_PREFIXES):
                ref = uses.split("@", 1)[1]
                if not ref:
                    problems.append(f"{where}: `uses:` has no ref — `{uses}`")
                elif any(c.isspace() for c in ref):
                    problems.append(
                        f"{where}: `uses:` ref is `{ref!r}` — something is welded onto "
                        f"the ref (a comment?). GitHub cannot resolve it and every "
                        f"job in the file fails."
                    )

            # 2. `env` context inside a `uses:` step's `with:`
            if uses and isinstance(step.get("with"), dict):
                for key, value in step["with"].items():
                    text = str(value)
                    if "${{" not in text:
                        continue
                    for context in FORBIDDEN_IN_WITH:
                        if context in text:
                            problems.append(
                                f"{where}: `with: {key}` uses the `{context}` context, "
                                f"which is not available in a `uses:` step — pass it as "
                                f"a step output instead"
                            )

            # an id is required before another step can reference its outputs
            if step.get("id") and not isinstance(step["id"], str):
                problems.append(f"{where}: `id:` must be a string")

            # 6b. the review's provider and model fall back to the caller's
            #     repository variables, so switching a repository to OpenCode
            #     does not require editing this reusable workflow.
            if path.name == "ai-review.yml" and step.get("name") == "Collect diff":
                env = step.get("env") or {}
                provider = str(env.get("PROVIDER") or "")
                model = str(env.get("MODEL") or "")
                if "vars.AI_REVIEW_PROVIDER" not in provider:
                    problems.append(
                        f"{where}: PROVIDER is `{provider}` — it does not fall back to "
                        "vars.AI_REVIEW_PROVIDER, so a repository cannot switch provider"
                    )
                if "vars.AI_REVIEW_MODEL" not in model:
                    problems.append(
                        f"{where}: MODEL is `{model}` — it does not fall back to "
                        "vars.AI_REVIEW_MODEL, so a repository cannot switch model"
                    )

            # 4. the `run:` block has to be a shell script the runner can
            #    start. A syntax error in it is not caught by anything else
            #    here, and it fails the job it is in — for a scheduled job,
            #    once a day, quietly.
            run = step.get("run")
            if isinstance(run, str):
                problem = shell_problem(EXPRESSION.sub("EXPR", run))
                if problem:
                    problems.append(f"{where}: the `run:` block is not valid bash — {problem}")

            # 6. the secret references this step makes, for the declaration
            #    check below. The step is kept as the place in the message.
            for name in SECRET_REF.findall(yaml.safe_dump(step)):
                referenced.setdefault(name, where)

        # 5. a `gh` call needs a repository, and a job that never checks the
        #    repository out has none to work in.
        steps = job.get("steps") or []

        # A caller has to grant every scope the called reusable workflow
        # declares. Only this repository's workflows can be read here; an
        # external `uses:` is skipped. A reusable workflow is called at the
        # job level, so the job's own `uses:` is checked with the steps'.
        uses_list = [job.get("uses")] + [step.get("uses") for step in steps]
        for uses in uses_list:
            if not isinstance(uses, str):
                continue
            match = REUSABLE_SELF.match(uses)
            if not match:
                continue
            called_path = pathlib.Path(".github/workflows") / match.group("name")
            if not called_path.is_file():
                continue
            called = yaml.safe_load(called_path.read_text()) or {}
            required = permission_map(called.get("permissions"))
            granted = permission_map(job.get("permissions", spec.get("permissions")))
            missing = [
                f"`{scope}: {level}`"
                for scope, level in required.items()
                if scope not in granted and "*" not in granted
            ]
            if missing:
                problems.append(
                    f"{job_id}: `{uses}` asks for {', '.join(missing)}, and the caller "
                    f"does not grant it — GitHub ends the run in `startup_failure` "
                    f"with zero jobs"
                )

        checked_out = any(
            str(step.get("uses", "")).startswith("actions/checkout") for step in steps
        )
        if not checked_out:
            for index, step in enumerate(steps, start=1):
                run = step.get("run")
                if not isinstance(run, str):
                    continue
                where = f"{job_id} / step {index} ({step.get('name') or 'unnamed'})"
                for line in logical_lines(run):
                    found = GH_NEEDS_REPO.search(line)
                    if found and not REPO_FLAG.search(line):
                        problems.append(
                            f"{where}: `gh {found.group(1)}` without --repo, in a job that "
                            f"never checks the repository out — gh has no repository to work in"
                        )

        # 6. the job's own keys: a reusable workflow called with `secrets:`
        #    reaches them here, one level above any step.
        own_keys = {key: value for key, value in job.items() if key != "steps"}
        for name in SECRET_REF.findall(yaml.safe_dump(own_keys)):
            referenced.setdefault(name, f"{job_id} (job level)")

    # 6. what a reusable workflow declares is exactly what it may read, both
    #    ways: an undeclared read is a secret the caller cannot pass, and a
    #    declaration nobody reads is a secret the caller is told to provide for
    #    nothing.
    if declared is not None:
        for name, where in referenced.items():
            if name not in declared:
                problems.append(
                    f"{where}: `secrets.{name}` is not declared under "
                    f"`on.workflow_call.secrets`, so a caller cannot pass it"
                )
        for name in declared:
            if name not in referenced:
                problems.append(
                    f"`on.workflow_call.secrets` declares {name}, and no job or step reads it"
                )

    return problems


def logical_lines(script: str) -> list[str]:
    """The script's commands, with the line continuations joined."""
    joined: list[str] = []
    current = ""
    for line in script.splitlines():
        current = f"{current} {line.strip()}".strip() if current else line.strip()
        if current.endswith("\\"):
            current = current[:-1].rstrip()
            continue
        joined.append(current)
        current = ""
    if current:
        joined.append(current)
    return joined


def shell_problem(script: str) -> str:
    """The shell's own complaint about a script, or an empty string."""
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
        handle.write(script)
        path = handle.name
    try:
        # LC_ALL=C: the shell's complaints are part of the output, and a
        # message in the runner's language is a message nobody can search for.
        done = subprocess.run(
            ["bash", "-n", path], capture_output=True, text=True, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}
        )
        if done.returncode == 0:
            return ""
        message = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "syntax error"
        return message.replace(path, "the script").replace("line ", "line ")
    finally:
        pathlib.Path(path).unlink(missing_ok=True)


def main() -> int:
    args = list(sys.argv[1:])
    # A reference workflow has to stay short enough to read. The rule lives in
    # CONTRIBUTING.md, and a rule nobody checks is a rule that stops being
    # true: this file was 408 lines before anything measured it.
    #
    # There is no exemption. A workflow that grew past the limit is moved
    # into a script it fetches, not given a bigger budget: `ai-issue-fix.yml`
    # and `lazy-review-daily.yml` were the last two, and the scripts that
    # carry their logic now live in `scripts/loop-fix.py` and
    # `scripts/loop-review.py`.
    max_lines = None
    if "--max-lines" in args:
        index = args.index("--max-lines")
        max_lines = int(args[index + 1])
        del args[index : index + 2]
    root = pathlib.Path(args[0] if args else ".github/workflows")
    files = sorted(root.glob("*.yml")) + sorted(root.glob("*.yaml"))
    if not files:
        print(f"no workflow files found in {root}", file=sys.stderr)
        return 1

    failures = 0
    for path in files:
        text = path.read_text()
        if max_lines is not None:
            count = len(text.splitlines())
            if count > max_lines:
                failures += 1
                print(f"FAIL {path}")
                print(f"  - {count} lines; a reference workflow must be {max_lines} or fewer")
                continue
        try:
            spec = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            print(f"FAIL {path}: not valid YAML — {exc}")
            failures += 1
            continue
        if not isinstance(spec, dict):
            print(f"FAIL {path}: top level is {type(spec).__name__}, not a mapping")
            failures += 1
            continue
        problems = check(path, spec)
        if problems:
            failures += 1
            print(f"FAIL {path}")
            for p in problems:
                print(f"  - {p}")
        else:
            print(f"ok   {path}")

    print(f"\n{len(files)} files, {failures} with problems")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())