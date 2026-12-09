#!/usr/bin/env python3
"""What the review verdict says, checked without a model.

    python3 scripts/check-loop-verdict.py

The loop has a second gate: the review of the diff. It reads what the review
found — how many findings of which severity, against which commit — and the
code that produces that answer lives in a workflow file, where nothing runs it
until GitHub does:

  * `.github/workflows/ai-review.yml` merges the per-pipeline verdicts;
  * `workflows/ai-issue-fix.yml` applies the repository's policy to them.

So this file takes the python out of the workflow, runs it against fixtures,
and says what it decided. A logic error in a heredoc is otherwise invisible
until a real review runs, and a real review costs a model call.

The check also holds the contract between the two files: a caller that reads
an output the reusable workflow does not declare gets an empty string, and an
empty string reads as "the review found nothing".
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
AI_REVIEW = ROOT / '.github' / 'workflows' / 'ai-review.yml'
AI_ISSUE_FIX = ROOT / 'workflows' / 'ai-issue-fix.yml'

failures = 0
checks = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures, checks
    checks += 1
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def step_script(path: Path, name: str) -> str:
    """The python a workflow step runs, taken out of the workflow file."""
    spec = yaml.safe_load(path.read_text())
    for job in (spec.get('jobs') or {}).values():
        for step in job.get('steps') or []:
            if step.get('name') != name:
                continue
            match = re.search(r"<<'PY'\n(.*?)\nPY\n", step.get('run') or '', re.S)
            if not match:
                raise SystemExit(f'step {name!r} in {path.name} has no python heredoc')
            return textwrap.dedent(match.group(1))
    raise SystemExit(f'no step named {name!r} in {path}')


def run(script: str, env: dict[str, str], args: list[str] | None = None) -> tuple[int, str, dict[str, str]]:
    """Run the extracted script and read what it wrote to GITHUB_OUTPUT."""
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / 'output'
        output.touch()
        environment = dict(os.environ)
        environment.update(env)
        environment['GITHUB_OUTPUT'] = str(output)
        done = subprocess.run(
            [sys.executable, '-', *(args or [])],
            input=script, env=environment, capture_output=True, text=True,
        )
        written = {}
        for line in output.read_text().splitlines():
            if '=' in line:
                name, _, value = line.partition('=')
                written[name] = value
        return done.returncode, done.stdout + done.stderr, written


def main() -> int:
    if not AI_REVIEW.is_file():
        print(f'no {AI_REVIEW}', file=sys.stderr)
        return 1

    merge = step_script(AI_REVIEW, 'Merge the verdicts')

    # Two pipelines, one of them critical. The counts are merged — a caller
    # that reads only one pipeline's counts reads half the review.
    with tempfile.TemporaryDirectory() as directory:
        verdicts = Path(directory) / 'verdicts'
        verdicts.mkdir()
        (verdicts / 'review-verdict-audit.json').write_text(json.dumps({
            'pipeline': 'code-review-security-audit',
            'status': 'failed',
            'max_severity': 'critical',
            'failed_count': 1,
            'finding_counts': {'critical': 1, 'high': 0, 'medium': 2, 'low': 0},
            'ref': 'a' * 40,
        }))
        (verdicts / 'review-verdict-style.json').write_text(json.dumps({
            'pipeline': 'style-review',
            'status': 'passed',
            'max_severity': 'medium',
            'failed_count': 0,
            'finding_counts': {'critical': 0, 'high': 0, 'medium': 1, 'low': 3},
            'ref': 'a' * 40,
        }))
        code, out, written = run(merge, {'VERDICT_DIR': str(verdicts)})
    check('merges the verdicts of every pipeline', code == 0, out)
    check('  the status is the worst of the pipelines', written.get('status') == 'failed',
          written.get('status', ''))
    check('  the counts are merged, not replaced',
          json.loads(written.get('finding_counts') or '{}') ==
          {'critical': 1, 'high': 0, 'medium': 3, 'low': 3},
          written.get('finding_counts', ''))
    check('  the worst severity is named', written.get('max_severity') == 'critical',
          written.get('max_severity', ''))
    check('  the reviewed commit is carried through', written.get('ref') == 'a' * 40,
          written.get('ref', ''))
    check('  every pipeline is listed', len(json.loads(written.get('pipelines') or '[]')) == 2,
          written.get('pipelines', ''))

    # A finding below the action's own threshold is still a finding: the
    # action's `fail_on` decides whether the *job* is red, not whether the
    # caller may block a patch on it.
    with tempfile.TemporaryDirectory() as directory:
        verdicts = Path(directory) / 'verdicts'
        verdicts.mkdir()
        (verdicts / 'review-verdict-audit.json').write_text(json.dumps({
            'pipeline': 'code-review-security-audit',
            'status': 'passed',
            'max_severity': 'medium',
            'failed_count': 0,
            'finding_counts': {'critical': 0, 'high': 0, 'medium': 1, 'low': 0},
            'ref': 'b' * 40,
        }))
        code, out, written = run(merge, {'VERDICT_DIR': str(verdicts)})
    check('a finding below the action threshold is still counted',
          json.loads(written.get('finding_counts') or '{}').get('medium') == 1,
          written.get('finding_counts', ''))
    check('  and the job status is the action\'s own verdict',
          written.get('status') == 'passed', written.get('status', ''))

    # No verdict at all. "The review did not run" is not "the review found
    # nothing", and a caller that cannot tell them apart gates on noise.
    with tempfile.TemporaryDirectory() as directory:
        verdicts = Path(directory) / 'verdicts'
        verdicts.mkdir()
        code, out, written = run(merge, {'VERDICT_DIR': str(verdicts)})
    check('a review that produced no verdict says missing',
          written.get('status') == 'missing', written.get('status', ''))
    check('  and reports no findings', written.get('finding_counts') == '{}',
          written.get('finding_counts', ''))

    # The contract between the two files: an output the reusable workflow does
    # not declare reads as an empty string, and an empty string reads as "the
    # review found nothing".
    spec = yaml.safe_load(AI_REVIEW.read_text())
    declared = set((spec.get(True) or {}).get('workflow_call', {}).get('outputs') or {})
    check('the reusable workflow declares the verdict outputs',
          {'review_status', 'review_finding_counts', 'review_max_severity',
           'review_ref', 'review_pipelines'} <= declared,
          ', '.join(sorted(declared)))

    if AI_ISSUE_FIX.is_file():
        caller = AI_ISSUE_FIX.read_text()
        used = set(re.findall(r'needs\.review\.outputs\.([A-Za-z_][A-Za-z0-9_]*)', caller))
        unknown = sorted(used - declared)
        check('the caller reads only outputs the review declares',
              not unknown, ', '.join(unknown))

    print(f'\n{checks} checks, {failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
