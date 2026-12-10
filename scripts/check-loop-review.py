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
    fixes may start;
  * the summary counts what the answer says and invents nothing.

Nothing here calls a model, the network or GitHub: the functions are
imported and called with the arguments they would get.
"""
from __future__ import annotations

import importlib.util
import json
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
        provider = config['provider']['opencode-go']
        check('the Go gateway becomes a config provider, key included',
              provider['npm'] == '@ai-sdk/openai-compatible'
              and provider['options']['baseURL'].startswith('https://opencode.ai/inference/go/')
              and provider['options']['apiKey'] == 'go-key'
              and 'deepseek-v4.1-flash' in provider['models'],
              json.dumps(provider))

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
