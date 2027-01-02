#!/usr/bin/env python3
"""What the review half does, checked without a network and without a token.

    python3 scripts/check-loop-review.py

`scripts/loop-review.py` is the part of `lazy-review-daily.yml` that
configures the model, runs the review, reads the answer back out of the
pipeline's output and dispatches the fix for the issues it filed. The workflow
moved that code into the script; moving code is exactly the kind of change
that can quietly lose a rule, so the rules are checked here, one case each:

  * the last JSON object in the output is the answer, not the first one —
    the pipeline prints its progress and then its answer, and a run that
    reads the first object reads the progress;
  * only the issues the review filed or updated are dispatched;
  * the headroom under the ceiling is the arithmetic that decides how many
    fixes may start, and the findings that lost the race fill the room on a
    later run — a draft that is open or a refusal the loop already answered is
    left alone;
  * the summary counts what the answer says and invents nothing.

Nothing here calls a model or GitHub: the functions are imported and called
with the arguments they would get, and `dispatch` runs with a stub `gh` on
PATH.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REVIEW = Path(__file__).with_name('loop-review.py')
_spec = importlib.util.spec_from_file_location('loop_review', REVIEW)
loop_review = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_review)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def main() -> int:
    cases = []

    def case(name):
        def register(fn):
            cases.append((name, fn))
            return fn
        return register

    # ---------------------------------------------------------- the answer

    @case('the last JSON block wins over an earlier one')
    def _() -> None:
        output = (
            'progress line\n'
            '{"actions": [{"action": "create", "issue": "https://x/issues/1"}],'
            ' "counts": {"should_fix": 1}}\n'
            'more progress\n'
            '{"actions": [{"action": "create", "issue": "https://x/issues/2"}],'
            ' "counts": {"should_fix": 2}}\n'
        )
        answer = loop_review.last_answer(output)
        check('the last JSON block wins over an earlier one',
              answer is not None
              and answer['actions'][0]['issue'] == 'https://x/issues/2',
              str(answer))
        check('  the counts come from the same block',
              answer['counts'] == {'should_fix': 2}, str(answer.get('counts')))

    @case('an output with no answer is no answer')
    def _() -> None:
        check('an output with no answer is no answer',
              loop_review.last_answer('nothing but prose\n') is None)
        check('  a JSON object without actions is not the answer',
              loop_review.last_answer('{"other": 1}\n') is None)

    @case('the colour codes do not hide the answer')
    def _() -> None:
        output = '\x1b[32m{"actions": [{"action": "create", "issue": "https://x/issues/9"}]}\x1b[0m\n'
        answer = loop_review.last_answer(output)
        check('the colour codes do not hide the answer',
              answer is not None and answer['actions'][0]['action'] == 'create',
              str(answer))

    @case('the Go gateway becomes a config provider, key included')
    def _() -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'opencode.json'
            config = loop_review.model_config(
                'opencode-go/deepseek-v4.1-flash',
                {'OPENCODE_API_KEY': 'go-key'},
                path,
            )
            mode = stat.S_IMODE(path.stat().st_mode)
        provider = config['provider']['opencode-go']
        check('the Go gateway becomes a config provider, key included',
              provider['npm'] == '@ai-sdk/openai-compatible'
              and provider['options']['baseURL'].startswith('https://opencode.ai/inference/go/')
              and provider['options']['apiKey'] == 'go-key'
              and 'deepseek-v4.1-flash' in provider['models'],
              json.dumps(provider))
        check('  the config file carrying the key is readable only by its owner',
              mode == 0o600, oct(mode))

    # --------------------------------------------------------- candidates

    @case('the candidates are the issues the review filed')
    def _() -> None:
        answer = {'actions': [
            {'action': 'create', 'issue': 'https://github.com/o/r/issues/11'},
            {'action': 'update', 'issue': 'https://github.com/o/r/issues/12'},
            {'action': 'skip', 'issue': 'https://github.com/o/r/issues/13'},
            {'action': 'create', 'issue': 'not a url'},
            {'action': 'create'},
        ]}
        check('the candidates are the issues the review filed',
              loop_review.candidates_from(answer) == ['11', '12'],
              str(loop_review.candidates_from(answer)))
        check('  no answer means no candidates',
              loop_review.candidates_from(None) == [])

    # ----------------------------------------------------------- headroom

    @case('the headroom under the ceiling is the arithmetic')
    def _() -> None:
        check('the headroom under the ceiling is the arithmetic',
              loop_review.headroom(3, 0) == 3
              and loop_review.headroom(3, 1) == 2
              and loop_review.headroom(3, 3) == 0
              and loop_review.headroom(3, 9) == 0,
              str([loop_review.headroom(3, n) for n in (0, 1, 3, 9)]))
        check('  a ceiling of zero means no ceiling',
              loop_review.headroom(0, 0) == 0)

    @case('the policy file sets the finding and PR ceilings')
    def _() -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'loop.yaml'
            path.write_text(
                'version: 2\n'
                'limits:\n'
                '  max_open_prs: 2\n'
                '  max_issues_per_run: 1\n'
            )
            old = loop_review.POLICY_FILE
            loop_review.POLICY_FILE = path
            try:
                limits = loop_review.review_limits()
            finally:
                loop_review.POLICY_FILE = old
        check('the policy file sets the finding and PR ceilings',
              limits == {'max_open_prs': 2, 'max_issues_per_run': 1}, str(limits))
        env = {
            'SCOPE': '', 'DEFAULT_SCOPE': 'HEAD .', 'ADAPTER': 'auto',
            'MODEL': '', 'MIN_SEVERITY': '', 'DEFAULT_MIN_SEVERITY': 'should_fix',
            'DRY_RUN': 'true', 'GITHUB_REPOSITORY': 'o/r',
            'GITHUB_SERVER_URL': 'https://github.com', 'GITHUB_RUN_ID': '1',
        }
        check('  one finding becomes one issue',
              loop_review.build_inputs(env, 1)['max_findings'] == 1,
              str(loop_review.build_inputs(env, 1)))
        check('  zero means the schema maximum',
              loop_review.build_inputs(env, 0)['max_findings'] == 50)
        check('  refutation is off by default',
              loop_review.build_inputs(env, 1)['refute'] is False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'loop.yaml'
            path.write_text(
                'version: 1\n'
                'review:\n'
                '  refute: true\n'
            )
            old = loop_review.POLICY_FILE
            loop_review.POLICY_FILE = path
            try:
                enabled = loop_review.review_refute()
            finally:
                loop_review.POLICY_FILE = old
        check('  the policy can enable refutation for a repository',
              enabled is True and loop_review.build_inputs(env, 1, True)['refute'] is True)

    # ----------------------------------------------------------- dispatch

    @case('the waiting findings fill the room, a draft or an answered refusal does not')
    def _() -> None:
        tmp = Path(tempfile.mkdtemp())
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        log = tmp / 'gh.log'
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'argv = sys.argv[1:]\n'
            'with open(os.environ["GH_LOG"], "a") as f:\n'
            '    f.write(" ".join(argv) + "\\n")\n'
            'if argv[:2] == ["pr", "list"]:\n'
            '    for issue in json.loads(os.environ["PR_ISSUES"]):\n'
            '        print(f"<!-- agentsmarket-fix-issue:{issue} -->")\n'
            'elif argv[:2] == ["issue", "list"]:\n'
            '    print(os.environ["ISSUES_JSON"])\n'
            'elif argv[:2] == ["issue", "view"]:\n'
            '    body = os.environ.get("COMMENTS_" + argv[2], "")\n'
            '    author = os.environ.get("AUTHOR_" + argv[2], "github-actions")\n'
            '    print(json.dumps({"comments": [{"author": {"login": author}, '
            '"body": body}]}))\n')
        (bin_dir / 'gh').chmod(0o755)
        review = tmp / 'review.out'
        review.write_text(json.dumps({'actions': [
            {'action': 'create', 'issue': 'https://github.com/o/r/issues/101'},
            {'action': 'create', 'issue': 'https://github.com/o/r/issues/102'},
        ]}))
        # What `gh issue list` returns: newest first, and one issue that is
        # not a finding.
        issues = [
            {'number': 105, 'createdAt': '2026-12-10T05:00:00Z',
             'labels': [{'name': 'agentsmarket-audit:eeee'}]},
            {'number': 104, 'createdAt': '2026-12-10T04:00:00Z',
             'labels': [{'name': 'agentsmarket-audit:dddd'}]},
            {'number': 103, 'createdAt': '2026-12-10T03:00:00Z',
             'labels': [{'name': 'agentsmarket-audit:cccc'}]},
            {'number': 102, 'createdAt': '2026-12-10T02:00:00Z',
             'labels': [{'name': 'agentsmarket-audit:bbbb'}]},
            {'number': 99, 'createdAt': '2026-12-10T01:00:00Z',
             'labels': [{'name': 'agentsmarket-live'}]},
        ]
        env = {name: value for name, value in os.environ.items()
               if name not in ('GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY')}
        env.update({
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'GH_LOG': str(log),
            'REPO': 'o/r',
            'MAX_OPEN_PRS': '3',
            'RUNNER_TEMP': str(tmp),
            'REVIEW_FILE': str(review),
            'PR_ISSUES': '["102"]',
            'ISSUES_JSON': json.dumps(issues),
            # 103 was refused twice: the loop had its say.
            'COMMENTS_103': (
                '<!-- agentsmarket-refusal: the finding is not real in the current checkout -->\n'
                '<!-- agentsmarket-refusal: the tests fail on the patch: tests/a.test.ts > x -->'),
            # 104 was refused once for a broken suite, and the second attempt
            # was never asked for: the request failed.
            'COMMENTS_104': (
                '<!-- agentsmarket-refusal: the tests fail on the patch: '
                'tests/a.test.ts > x -->'),
        })
        done = subprocess.run([sys.executable, str(REVIEW), 'dispatch'], env=env,
                              capture_output=True, text=True, cwd=tmp)
        called = log.read_text() if log.is_file() else ''
        check('the waiting findings fill the room, a draft or an answered refusal does not',
              done.returncode == 0
              and called.count('workflow run') == 2
              and 'issue_number=101' in called
              and 'issue_number=104' in called
              and 'issue_number=102' not in called
              and 'issue_number=105' not in called,
              done.stdout + done.stderr + called)

    @case('a refusal from a stranger is not a refusal')
    def _() -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            bin_dir = tmp / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'gh').write_text(
                '#!/usr/bin/env python3\n'
                'import json, os, sys\n'
                'assert sys.argv[1:4] == ["issue", "view", "9"], sys.argv\n'
                'print(json.dumps({"comments": [\n'
                '    {"author": {"login": os.environ["AUTHOR"]},\n'
                '     "body": "<!-- agentsmarket-refusal: the tests fail on the patch -->"}\n'
                ']}))\n')
            (bin_dir / 'gh').chmod(0o755)
            saved = os.environ.copy()
            try:
                os.environ['PATH'] = f'{bin_dir}:{os.environ["PATH"]}'
                os.environ['AUTHOR'] = 'stranger'
                untrusted = loop_review.issue_refusals('o/r', '9')
                os.environ['AUTHOR'] = 'github-actions'
                trusted = loop_review.issue_refusals('o/r', '9')
                os.environ['AUTHOR'] = 'github-actions[bot]'
                api_style = loop_review.issue_refusals('o/r', '9')
            finally:
                os.environ.clear()
                os.environ.update(saved)
        check('a refusal from a stranger is not a refusal',
              untrusted == [] and trusted and api_style,
              f'{untrusted} {trusted} {api_style}')

    # ----------------------------------------------------------- summary

    @case('the summary counts what the answer says')
    def _() -> None:
        answer = {
            'dry_run': True,
            'counts': {'must_fix': 1, 'should_fix': 2},
            'actions': [
                {'action': 'create', 'title': 'a title', 'issue': 'https://x/issues/1'},
                {'action': 'update', 'issue': 'https://x/issues/2'},
            ],
            'skipped': [{'reason': 'a reason'}],
        }
        lines = loop_review.summary_lines(answer)
        text = '\n'.join(lines)
        check('the summary counts what the answer says',
              '- dry run: **True**' in text
              and "- issues: {'must_fix': 1, 'should_fix': 2}" in text,
              text)
        check('  the actions are listed with their title or their issue',
              '  - create: a title' in text
              and '  - update: https://x/issues/2' in text, text)
        check('  the skipped are listed with their reason',
              '  - skipped: a reason' in text, text)
        check('  no answer says so',
              loop_review.summary_lines(None) == ['No stage output to summarize.'])

    @case('the summary does not invent counts')
    def _() -> None:
        lines = loop_review.summary_lines({'dry_run': False})
        text = '\n'.join(lines)
        check('the summary does not invent counts',
              '- issues: {}' in text and '### Lazy review' in text, text)

    @case('a failed review names the cause')
    def _() -> None:
        cut = '\n'.join(loop_review.failure_lines(
            "adapter 'opencode@1.1.0' printed an answer that stops in the middle: ..."))
        check('a failed review names the cause',
              'stopped in the middle' in cut
              and '200' in cut
              and 'LAZY_REVIEW_SCOPE' in cut
              and 'LAZY_REVIEW_MODEL' in cut, cut)
        dead = '\n'.join(loop_review.failure_lines(
            "adapter 'opencode@1.1.0' failed: exit code 1"))
        check('  a dead agent is not a cut answer',
              'agent CLI died' in dead and '200' not in dead, dead)

    for name, fn in cases:
        with tempfile.TemporaryDirectory() as directory:
            try:
                fn()
            except Exception as error:  # a broken fixture is a failure, not a crash
                check(name, False, f'{type(error).__name__}: {error}')

    print(f'\n{len(cases)} cases, {failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
