#!/usr/bin/env python3
"""What the review verdict says, checked without a model.

    python3 scripts/check-loop-verdict.py

The loop has a second gate: the review of the diff. It reads what the review
found — how many findings of which severity, against which commit — and two
pieces of code turn that into an answer:

  * `.github/workflows/ai-review.yml` writes one verdict per pipeline and
    merges them into one. The code lives in a workflow file, so this file
    takes the python out of it and runs it against fixtures: nothing else
    would run it until GitHub does, and a real review costs a model call.
  * `scripts/loop-verdict.py` applies the repository's policy to the merged
    counts and patches the receipt.

The check also holds the contract between the two files: a caller that reads
an output the reusable workflow does not declare gets an empty string, and
an empty string reads as "the review found nothing".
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
VERDICT = ROOT / 'scripts' / 'loop-verdict.py'

# The commit the fixtures pretend to review. The workflow uses the commit it
# runs on; a check cannot know it, so it makes one up and requires the
# verdicts to agree with it.
REF = 'c' * 40

# The run attempt the fixtures pretend to belong to.
ATTEMPT = '2'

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


def load(path: Path):
    """The workflow file, parsed.

    A workflow file is a few hundred lines. One that is much larger is not a
    workflow file, and parsing it is a way to spend the runner's memory.
    """
    if path.stat().st_size > 200_000:
        raise SystemExit(f'{path} is too large to be a workflow file')
    return yaml.safe_load(path.read_text())


def step_spec(path: Path, name: str) -> dict:
    """The workflow step with this name."""
    spec = load(path)
    for job in (spec.get('jobs') or {}).values():
        for step in job.get('steps') or []:
            if step.get('name') == name:
                return step
    raise SystemExit(f'no step named {name!r} in {path}')


def step_script(path: Path, name: str) -> str:
    """The python a workflow step runs, taken out of the workflow file."""
    step = step_spec(path, name)
    match = re.search(r"<<'PY'\n(.*?)\nPY\n", step.get('run') or '', re.S)
    if not match:
        raise SystemExit(f'step {name!r} in {path.name} has no python heredoc')
    return textwrap.dedent(match.group(1))


def run(script, env: dict[str, str]) -> tuple[int, str, dict[str, str]]:
    """Run a script and read what it wrote to GITHUB_OUTPUT.

    `script` is a path or the source of a script: the python that lives in a
    workflow file is run from here, exactly as the runner runs it.
    """
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / 'output'
        output.touch()
        # An allowlist, not the machine's environment: a check that runs code
        # hands it what it needs and nothing else.
        environment = {'PATH': os.environ.get('PATH', '')}
        environment.update(env)
        environment['GITHUB_OUTPUT'] = str(output)
        if isinstance(script, Path):
            command, source = [sys.executable, str(script)], None
        else:
            command, source = [sys.executable, '-'], script
        done = subprocess.run(
            command, input=source, env=environment, capture_output=True, text=True,
            # A script that hangs must not hang the check.
            timeout=60,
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

    spec = load(AI_REVIEW)
    merge = step_script(AI_REVIEW, 'Merge the verdicts')
    merge_env = step_spec(AI_REVIEW, 'Merge the verdicts').get('env') or {}
    expected = json.loads(merge_env['EXPECTED_PIPELINES'])

    # The list of pipelines the aggregation expects is written by hand in the
    # workflow; the matrix above it is the truth. Two copies that drift mean
    # the aggregation rejects a review that did run.
    matrix = spec['jobs']['review']['strategy']['matrix']['pipeline']
    check('the aggregation expects exactly the pipelines the matrix runs',
          sorted(expected) == sorted(entry['slug'] for entry in matrix),
          f"{expected} vs {[entry['slug'] for entry in matrix]}")
    check('every pipeline is named after a plain name',
          all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', slug) for slug in expected),
          ', '.join(expected))

    def verdicts(**files) -> tuple[int, str, dict[str, str]]:
        """Run the aggregation over the given verdicts.

        The file name is the name the pipeline wrote it under: the
        aggregation checks that the two agree.
        """
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'verdicts'
            folder.mkdir()
            for name, body in files.items():
                (folder / f'{name}.json').write_text(json.dumps(body))
            return run(merge, {
                'VERDICT_DIR': str(folder),
                'EXPECTED_PIPELINES': merge_env['EXPECTED_PIPELINES'],
                'EXPECTED_REF': REF,
                'EXPECTED_ATTEMPT': ATTEMPT,
                'EXPECTED_COUNT': str(len(expected)),
            })

    def verdict(slug: str, **overrides) -> dict:
        body = {
            'pipeline': slug,
            'status': 'passed',
            'max_severity': None,
            'failed_count': 0,
            'finding_counts': {'critical': 0, 'high': 0, 'medium': 0, 'low': 0},
            'ref': REF,
            'attempt': ATTEMPT,
            'truncated': False,
            'refuted': 0,
            'refuter_model': 'MiniMax-M3',
            'refuter_ref': REF,
        }
        body.update(overrides)
        return body

    audit, style = expected[0], expected[1]

    # Two pipelines, one of them critical. The counts are merged — a caller
    # that reads only one pipeline's counts reads half the review.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, status='failed', max_severity='critical',
                                    failed_count=1,
                                    finding_counts={'critical': 1, 'high': 0, 'medium': 2, 'low': 0}),
        f'verdict-{style}': verdict(style, max_severity='medium',
                                    finding_counts={'critical': 0, 'high': 0, 'medium': 1, 'low': 3}),
    })
    check('merges the verdicts of every pipeline', code == 0, out)
    check('  the status is the worst of the pipelines', written.get('status') == 'failed',
          written.get('status', ''))
    check('  the counts are merged, not replaced',
          json.loads(written.get('finding_counts') or '{}') ==
          {'critical': 1, 'high': 0, 'medium': 3, 'low': 3},
          written.get('finding_counts', ''))
    check('  the worst severity is named', written.get('max_severity') == 'critical',
          written.get('max_severity', ''))
    check('  the reviewed commit is carried through', written.get('ref') == REF,
          written.get('ref', ''))
    check('  every pipeline is listed', len(json.loads(written.get('pipelines') or '[]')) == 2,
          written.get('pipelines', ''))
    check('  a review of the whole diff is not truncated', written.get('truncated') == 'false',
          written.get('truncated', ''))

    # A diff sliced at 48 KB did not get a full review. Either pipeline
    # seeing a truncated diff marks the merged review truncated, and the
    # verdict workflow exposes it so the loop's second gate can fail closed.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, truncated=True),
        f'verdict-{style}': verdict(style),
    })
    check('a pipeline that saw a truncated diff marks the review truncated',
          code == 0 and written.get('truncated') == 'true',
          f'{code} {written.get("truncated", "")} {out}')
    check('  and the pipeline entry carries it',
          json.loads(written.get('pipelines') or '[]')[0].get('truncated') is True,
          written.get('pipelines', ''))

    # Refuted and verified are different claims. The counts are survivors
    # only; the refuted count and the refuter model/commit travel beside them
    # so precision can be measured, never added to the finding counts.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, refuted=3, refuter_model='MiniMax-M3'),
        f'verdict-{style}': verdict(style, refuted=1, refuter_model='MiniMax-M3'),
    })
    check('refuted counts are carried without becoming findings', code == 0, out)
    pipeline_entries = json.loads(written.get('pipelines') or '[]')
    check('  every pipeline entry carries its refuted count',
          [entry.get('refuted') for entry in pipeline_entries] == [3, 1],
          written.get('pipelines', ''))
    check('  and the refuter model and commit',
          all(entry.get('refuter') == {'model': 'MiniMax-M3', 'ref': REF}
              for entry in pipeline_entries),
          written.get('pipelines', ''))
    check('  while the finding counts stay empty',
          json.loads(written.get('finding_counts') or '{}') ==
          {'critical': 0, 'high': 0, 'medium': 0, 'low': 0} and
          written.get('status') == 'passed',
          written.get('finding_counts', ''))

    for bad_name, bad in [
        ('a negative refuted count', {'refuted': -1}),
        ('a refuted count that is not a number', {'refuted': 'many'}),
        ('an empty refuter model', {'refuter_model': ''}),
        ('a refuter that judged another commit', {'refuter_ref': 'd' * 40}),
    ]:
        code, out, written = verdicts(**{
            f'verdict-{audit}': verdict(audit, **bad),
            f'verdict-{style}': verdict(style),
        })
        check(f'{bad_name} fails the run', code != 0, out)

    # A finding below the action's own threshold is still a finding: the
    # action's `fail_on` decides whether the *job* is red, not whether the
    # caller may block a patch on it.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, max_severity='medium',
                                    finding_counts={'critical': 0, 'high': 0, 'medium': 1, 'low': 0}),
        f'verdict-{style}': verdict(style),
    })
    check('a finding below the action threshold is still counted',
          json.loads(written.get('finding_counts') or '{}').get('medium') == 1,
          written.get('finding_counts', ''))
    check("  and the job status is the action's own verdict",
          written.get('status') == 'passed', written.get('status', ''))

    # No verdict at all. "The review did not run" is not "the review found
    # nothing", and a caller that cannot tell them apart gates on noise.
    code, out, written = verdicts()
    check('a review that produced no verdict fails the run', code != 0, out)
    check('  and says missing', written.get('status') == 'missing',
          written.get('status', ''))

    # One pipeline did not report. The review did not complete, and nobody
    # knows what the missing half would have said.
    code, out, written = verdicts(**{f'verdict-{style}': verdict(style)})
    check('a pipeline that did not report fails the run', code != 0, out)
    check('  and says missing', written.get('status') == 'missing',
          written.get('status', ''))

    # A verdict from a pipeline this run did not ask for is not a verdict
    # about this diff.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style),
        'verdict-some-other-pipeline': verdict('some-other-pipeline'),
    })
    check('a verdict from a pipeline that was not asked for fails the run',
          code != 0, out)

    # A verdict in a file named for another pipeline: the name says who wrote
    # it, and the two have to agree.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style),
        f'verdict-{audit}-copy': verdict(style),
    })
    check('a verdict in a file named for another pipeline fails the run',
          code != 0, out)

    # A file nobody asked for is not part of this review, and it is not
    # ignored either.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style),
        'notes.txt': 'not a verdict',
    })
    check('a file this run did not ask for fails the run', code != 0, out)

    # A verdict about another commit is not a verdict about this one.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style, ref='d' * 40),
    })
    check('a verdict about another commit fails the run', code != 0, out)

    # A status nobody can read is not a pass. Treating it as one is how a
    # broken review turns into a green gate.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style, status='unknown'),
    })
    check('a status that is not passed or failed fails the run', code != 0, out)

    # A count that is not a count.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style, finding_counts={'critical': -1}),
    })
    check('a count that is not a count fails the run', code != 0, out)

    # A severity the review does not report.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit),
        f'verdict-{style}': verdict(style, finding_counts={'catastrophic': 1}),
    })
    check('a severity the review does not report fails the run', code != 0, out)

    # A verdict that contradicts itself: it says "passed" and counts a
    # critical finding. A caller that reads the status would take it at face
    # value.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, finding_counts={'critical': 1}),
        f'verdict-{style}': verdict(style),
    })
    check('a verdict that contradicts its counts fails the run', code != 0, out)

    # A field nobody knows about is a place to hide something.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, note='hello'),
        f'verdict-{style}': verdict(style),
    })
    check('a verdict with a field nobody knows fails the run', code != 0, out)

    # A field that is missing is a verdict with a hole in it.
    broken = verdict(audit)
    del broken['ref']
    code, out, written = verdicts(**{
        'verdict-code-review-security-audit': broken,
        f'verdict-{style}': verdict(style),
    })
    check('a verdict with a field missing fails the run', code != 0, out)

    # A severity that does not match the counts.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, max_severity='high',
                                    finding_counts={'critical': 0, 'high': 0, 'medium': 1, 'low': 0}),
        f'verdict-{style}': verdict(style),
    })
    check('a severity that does not match the counts fails the run', code != 0, out)

    # A verdict from a previous attempt of this run. The re-run writes its own
    # artifacts into the same run, so the old ones are still there.
    code, out, written = verdicts(**{
        f'verdict-{audit}': verdict(audit, attempt='1'),
        f'verdict-{style}': verdict(style),
    })
    check("a verdict from another attempt is not this attempt's answer",
          code != 0 and written.get('status') == 'missing',
          f'{code} {written.get("status", "")}')

    # The step that writes a verdict writes nothing that cannot be read.
    write = step_script(AI_REVIEW, 'Write the verdict')

    def write_verdict(env: dict[str, str]) -> tuple[int, str, dict | None]:
        """Run the step that writes a verdict; return what it wrote."""
        with tempfile.TemporaryDirectory() as directory:
            environment = {'PATH': os.environ.get('PATH', ''),
                           'TRUNCATED': 'false',
                           'REFUTED': '0',
                           'REFUTER_MODEL': 'MiniMax-M3'}
            environment.update(env)
            environment['RUNNER_TEMP'] = directory
            done = subprocess.run(
                [sys.executable, '-'], input=write, env=environment,
                capture_output=True, text=True, cwd=directory, timeout=60,
            )
            path = Path(directory) / f"verdict-{env.get('SLUG', '')}.json"
            body = json.loads(path.read_text()) if path.is_file() else None
            return done.returncode, done.stdout + done.stderr, body

    slug = 'check-loop-verdict-probe'
    code, out, body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': 'medium',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({'critical': 0, 'high': 0, 'medium': 1, 'low': 0}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a verdict the review can write is written', code == 0, out)
    check('  the verdict is written', body is not None, out)
    if body:
        check('  the counts are in the verdict',
              body.get('finding_counts', {}).get('medium') == 1,
              json.dumps(body.get('finding_counts')))
        check('  the verdict names the attempt it belongs to',
              str(body.get('attempt')) == ATTEMPT, str(body.get('attempt')))
        check('  and says the diff was not truncated',
              body.get('truncated') is False, str(body.get('truncated')))

    code, out, body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
        'REFUTED': '2',
        'REFUTER_MODEL': 'MiniMax-M3',
    })
    check('a verdict carries the refuted count and refuter model/commit',
          code == 0 and body is not None and body.get('refuted') == 2
          and body.get('refuter_model') == 'MiniMax-M3'
          and body.get('refuter_ref') == REF,
          out + json.dumps(body or {}))

    for bad_name, bad in [
        ('a negative refuted count', {'REFUTED': '-1'}),
        ('a refuted count that is not a number', {'REFUTED': 'many'}),
        ('a missing refuter model', {'REFUTER_MODEL': ''}),
    ]:
        code, out, _body = write_verdict({
            'SLUG': slug,
            'STATUS': 'passed',
            'MAX_SEVERITY': '',
            'FAILED_COUNT': '0',
            'COUNTS': json.dumps({}),
            'REF': REF,
            'ATTEMPT': ATTEMPT,
            **bad,
        })
        check(f'{bad_name} is refused', code != 0, out)

    code, out, body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
        'TRUNCATED': 'true',
    })
    check('a truncated diff is recorded in the verdict',
          code == 0 and body is not None and body.get('truncated') is True,
          out + json.dumps(body or {}))

    code, out, body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
        'TRUNCATED': '',
    })
    check('a missing truncated flag fails closed instead of passing as false',
          code != 0 and body is None, out + json.dumps(body or {}))

    code, out, _body = write_verdict({
        'SLUG': '../escape',
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a slug that is not a plain name is refused', code != 0, out)

    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': '',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a review that reported no status is refused', code != 0, out)

    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({'critical': 'many'}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a count that is not a count is refused', code != 0, out)

    # A verdict that contradicts itself is not written.
    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': 'critical',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({'critical': 1, 'high': 0, 'medium': 0, 'low': 0}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a verdict that contradicts its counts is refused', code != 0, out)

    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': 'failed',
        'MAX_SEVERITY': 'critical',
        'FAILED_COUNT': '1',
        'COUNTS': json.dumps({'critical': 1, 'high': 0, 'medium': 0, 'low': 0}),
        'REF': REF,
        'ATTEMPT': ATTEMPT,
    })
    check('a verdict that agrees with its counts is written', code == 0, out)

    # The commit and the attempt bind a verdict to this run; a verdict that
    # names neither is not a verdict about anything.
    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': 'main',
        'ATTEMPT': ATTEMPT,
    })
    check('a commit that is not a commit is refused', code != 0, out)

    code, out, _body = write_verdict({
        'SLUG': slug,
        'STATUS': 'passed',
        'MAX_SEVERITY': '',
        'FAILED_COUNT': '0',
        'COUNTS': json.dumps({}),
        'REF': REF,
        'ATTEMPT': 'first',
    })
    check('an attempt that is not an attempt is refused', code != 0, out)

    # The download of the verdicts is not exempt: a download that fails is a
    # review that did not happen, and it must not read as one that found
    # nothing.
    download = step_spec(AI_REVIEW, 'Download the verdicts')
    check('a download that fails fails the run',
          not download.get('continue-on-error'),
          str(download.get('continue-on-error')))

    # The action's own threshold is written down, because the verdict's
    # numbers are recomputed against it.
    action_calls = [
        step for job in (spec.get('jobs') or {}).values()
        for step in job.get('steps') or []
        if str(step.get('uses') or '').startswith('agents-market/pipeline-action@')
    ]
    check('the review says which threshold fails it',
          bool(action_calls) and all(
              (step.get('with') or {}).get('fail_on') == 'critical' for step in action_calls),
          ', '.join(str((step.get('with') or {}).get('fail_on')) for step in action_calls))

    # The contract between the two files: an output the reusable workflow does
    # not declare reads as an empty string, and an empty string reads as "the
    # review found nothing".
    declared = set((spec.get(True) or {}).get('workflow_call', {}).get('outputs') or {})
    check('the reusable workflow declares the verdict outputs',
          {'review_status', 'review_finding_counts', 'review_max_severity',
           'review_ref', 'review_pipelines', 'review_truncated'} <= declared,
          ', '.join(sorted(declared)))

    if AI_ISSUE_FIX.is_file():
        caller = AI_ISSUE_FIX.read_text()
        used = set(re.findall(r'needs\.review\.outputs\.([A-Za-z_][A-Za-z0-9_]*)', caller))
        unknown = sorted(used - declared)
        check('the caller reads only outputs the review declares',
              not unknown, ', '.join(unknown))

    # The policy: what the merged counts mean for this patch.
    def policy(env: dict[str, str]) -> tuple[int, str, dict[str, str]]:
        return run(VERDICT, env)

    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1, 'high': 0, 'medium': 0, 'low': 0}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
        'REVIEW_ADVISORY_ON': json.dumps(['low']),
    })
    check('a finding the policy blocks stops the patch', written.get('status') == 'blocked',
          written.get('status', ''))
    check('  and the workflow is told', written.get('blocked') == 'true',
          written.get('blocked', ''))

    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 0, 'high': 1, 'medium': 0, 'low': 0}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
        'REVIEW_ADVISORY_ON': json.dumps(['low']),
    })
    check('a finding below the blocking floor does not stop the patch',
          written.get('status') == 'advisory', written.get('status', ''))

    # A floor, not a list of exact severities: `block_on: [high]` blocks on a
    # high finding and on a critical one.
    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1}),
        'REVIEW_BLOCK_ON': json.dumps(['high']),
    })
    check('a blocking floor covers everything above it',
          written.get('status') == 'blocked', written.get('status', ''))

    # The first version of the gate blocks nothing: a repository that has not
    # said what should block keeps the behaviour it had.
    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1}),
        'REVIEW_BLOCK_ON': json.dumps([]),
        'REVIEW_ADVISORY_ON': json.dumps(['low']),
    })
    check('with nothing to block on, a finding is only reported',
          written.get('status') == 'advisory' and written.get('blocked') == '',
          written.get('status', ''))

    # The two vocabularies are one scale: a repository may write either.
    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1}),
        'REVIEW_BLOCK_ON': json.dumps(['must_fix']),
    })
    check("the loop's own severity names mean the same thing",
          written.get('status') == 'blocked', written.get('status', ''))

    code, out, written = policy({
        'REVIEW_STATUS': 'missing',
        'REVIEW_COUNTS': json.dumps({}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
    })
    check('a review that produced no verdict is not a clean review',
          written.get('status') == 'missing', written.get('status', ''))

    code, out, written = policy({
        'REVIEW_STATUS': 'who knows',
        'REVIEW_COUNTS': json.dumps({}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
    })
    check('a status nobody can read is not a clean review either',
          written.get('status') == 'missing', written.get('status', ''))

    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
        'REVIEW_ON_DIFF': 'false',
    })
    check('a repository that turns the review off is obeyed',
          written.get('status') == 'advisory', written.get('status', ''))

    # A review that only saw the first 48 KB of the diff did not review the
    # patch: fail closed even when it found nothing to block on.
    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({}),
        'REVIEW_BLOCK_ON': json.dumps([]),
        'REVIEW_TRUNCATED': 'true',
    })
    check('a truncated review blocks the patch even with nothing to block on',
          written.get('status') == 'blocked' and written.get('blocked') == 'true',
          f'{written.get("status", "")} {written.get("blocked", "")}')
    check('  and the verdict says it was truncated',
          written.get('truncated') == 'true', written.get('truncated', ''))

    # A policy nobody can read is not a policy. Treating it as "nothing
    # blocks" would open exactly the pull requests the repository said to
    # stop.
    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({'critical': 1}),
        'REVIEW_BLOCK_ON': 'critical',
    })
    check('a policy that does not parse fails the run', code != 0, out)

    # The receipt: one file that says what the gate judged, what the review
    # found, and which commits ran.
    with tempfile.TemporaryDirectory() as directory:
        receipt = Path(directory) / 'loop-receipt.json'
        receipt.write_text(json.dumps({
            'schema': 1,
            'gate': {'result': 'pass'},
        }))
        code, out, written = policy({
            'REVIEW_STATUS': 'passed',
            'REVIEW_COUNTS': json.dumps({'medium': 2}),
            'REVIEW_MAX_SEVERITY': 'medium',
            'REVIEW_REF': REF,
            'REVIEW_BLOCK_ON': json.dumps(['critical']),
            'REVIEW_ADVISORY_ON': json.dumps(['low']),
            'GATE_REF': 'd' * 40,
            'GATE_SHA': 'd' * 40,
            'RECEIPT_FILE': str(receipt),
        })
        data = json.loads(receipt.read_text())
    check('the receipt keeps what the gate judged', data['gate']['result'] == 'pass')
    check('  the receipt names the gate commit', data['gate']['ref_sha'] == 'd' * 40,
          str(data['gate'].get('ref_sha')))
    check('  the receipt carries the review counts',
          data['review']['finding_counts'] == {'medium': 2},
          json.dumps(data.get('review', {}).get('finding_counts')))
    check('  the receipt names the reviewed commit', data['review']['ref'] == REF,
          str(data['review'].get('ref')))
    check('  the receipt says the verdict', data['review']['status'] == 'advisory',
          str(data['review'].get('status')))
    check('  the receipt says the diff was not truncated',
          data['review'].get('diff_truncated') is False,
          str(data['review'].get('diff_truncated')))

    with tempfile.TemporaryDirectory() as directory:
        receipt = Path(directory) / 'loop-receipt.json'
        receipt.write_text(json.dumps({
            'schema': 1,
            'gate': {'result': 'pass'},
        }))
        code, out, written = policy({
            'REVIEW_STATUS': 'passed',
            'REVIEW_COUNTS': json.dumps({}),
            'REVIEW_MAX_SEVERITY': '',
            'REVIEW_REF': REF,
            'REVIEW_BLOCK_ON': json.dumps(['critical']),
            'REVIEW_ADVISORY_ON': json.dumps(['low']),
            'REVIEW_TRUNCATED': 'true',
            'RECEIPT_FILE': str(receipt),
        })
        data = json.loads(receipt.read_text())
    check('  a truncated review is recorded in the receipt',
          data['review'].get('diff_truncated') is True
          and data['review']['status'] == 'blocked',
          json.dumps(data.get('review', {})))

    # The diff review's refute stage: a fresh pass between the finders and
    # aggregate whose only job is disproof. Aggregate counts verified only;
    # rejected claims stay in the report and out of the counts.
    pipeline_path = ROOT / 'pipelines' / 'code-review-security-audit' / 'pipeline.yaml'
    pipeline = yaml.safe_load(pipeline_path.read_text())
    stages = pipeline.get('stages') or []
    ids = [stage.get('id') for stage in stages]
    check('the diff review has a refute stage after gap_review and before aggregate',
          'refute' in ids and 'gap_review' in ids and 'aggregate' in ids
          and ids.index('gap_review') < ids.index('refute') < ids.index('aggregate'),
          ' -> '.join(str(i) for i in ids))
    refute = next((stage for stage in stages if stage.get('id') == 'refute'), {})
    aggregate_stage = next((stage for stage in stages if stage.get('id') == 'aggregate'), {})
    schema = refute.get('output_schema') or {}
    check('the refuter answers verified and rejected',
          schema.get('type') == 'object'
          and sorted(schema.get('required') or []) == ['rejected', 'verified'],
          json.dumps(schema))
    refute_prompt = (refute.get('prompt') or '') + '\n' + (refute.get('system') or '')
    check('the refuter defaults to rejected without a concrete failure',
          'Default to rejected' in refute_prompt
          and 'concrete input or state' in refute_prompt
          and 'do not invent' in refute_prompt.lower(),
          refute_prompt[:200])
    check('aggregate depends on the refuter and counts only verified',
          list(aggregate_stage.get('depends_on') or []) == ['refute']
          and '$stages.refute.output' in (aggregate_stage.get('prompt') or '')
          and 'ONLY `verified`' in (aggregate_stage.get('prompt') or ''),
          json.dumps(aggregate_stage.get('depends_on')))
    check('aggregate keeps rejected claims visible outside the counts',
          'Rejected claims' in (aggregate_stage.get('prompt') or '')
          and 'never count them' in (aggregate_stage.get('prompt') or ''),
          'aggregate prompt')
    test_spec = yaml.safe_load((ROOT / 'pipelines' / 'code-review-security-audit'
                                / 'test.yaml').read_text())
    asserted = {item.get('path') for item in test_spec.get('assertions') or []}
    check('the pipeline test names the refuter outputs',
          {'refute.verified', 'refute.rejected'} <= asserted,
          ', '.join(sorted(str(path) for path in asserted)))

    # Refuted claims are not survivors: they never block, and the receipt
    # keeps their count and the refuter's model/commit for measurement.
    with tempfile.TemporaryDirectory() as directory:
        receipt = Path(directory) / 'loop-receipt.json'
        receipt.write_text(json.dumps({'schema': 1, 'gate': {'result': 'pass'}}))
        pipelines = [
            {'pipeline': audit, 'status': 'passed', 'max_severity': None,
             'finding_counts': {'critical': 0, 'high': 0, 'medium': 0, 'low': 0},
             'refuted': 2,
             'refuter': {'model': 'MiniMax-M3', 'ref': REF},
             'truncated': False},
            {'pipeline': style, 'status': 'passed', 'max_severity': None,
             'finding_counts': {'critical': 0, 'high': 0, 'medium': 0, 'low': 0},
             'refuted': 1,
             'refuter': {'model': 'MiniMax-M3', 'ref': REF},
             'truncated': False},
        ]
        code, out, written = policy({
            'REVIEW_STATUS': 'passed',
            'REVIEW_COUNTS': json.dumps({}),
            'REVIEW_MAX_SEVERITY': '',
            'REVIEW_REF': REF,
            'REVIEW_PIPELINES': json.dumps(pipelines),
            'REVIEW_BLOCK_ON': json.dumps(['critical']),
            'REVIEW_ADVISORY_ON': json.dumps(['low']),
            'RECEIPT_FILE': str(receipt),
        })
        data = json.loads(receipt.read_text())
    check('refuted claims alone do not block a patch',
          code == 0 and written.get('status') == 'clean' and written.get('blocked') == '',
          f'{written.get("status", "")} {out}')
    check('  the receipt carries the refuted count', data['review'].get('refuted') == 3,
          json.dumps(data.get('review', {})))
    check('  and the refuter model/commit per pipeline',
          all(entry.get('refuted') in (2, 1)
              and entry.get('refuter', {}).get('model') == 'MiniMax-M3'
              and entry.get('refuter', {}).get('ref') == REF
              for entry in data['review'].get('pipelines', [])),
          json.dumps(data.get('review', {}).get('pipelines')))

    code, out, written = policy({
        'REVIEW_STATUS': 'passed',
        'REVIEW_COUNTS': json.dumps({}),
        'REVIEW_BLOCK_ON': json.dumps(['critical']),
        'REVIEW_PIPELINES': json.dumps([{'pipeline': audit, 'refuted': -1}]),
    })
    check('a pipeline entry with a bad refuted count fails the run', code != 0, out)

    print(f'\n{checks} checks, {failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
