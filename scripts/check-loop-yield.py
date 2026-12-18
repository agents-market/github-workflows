#!/usr/bin/env python3
"""What `scripts/loop-yield.py` counts, checked without a repository or Jest.

    python3 scripts/check-loop-yield.py

The yield harness turns Jest's per-suite JSON into one row per test file and
rows into the numbers a table is built from. The quiet failures are selection
and arithmetic:

  * a removed test, an e2e test or a server test under `--only-prefix client/`
    is not selected;
  * a suite Jest did not report is `unknown`, not green;
  * a PR whose head was not green, and a skipped PR, are not counted;
  * the red classes come from loop-gate.py's `classify_red`, not a copy.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location('loop_yield', HERE / 'loop-yield.py')
loop_yield = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_yield)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def main() -> int:
    changed = [
        ('modified', 'client/src/a.test.tsx'),
        ('added', 'client/src/b.test.ts'),
        ('added', 'client/src/b.spec.ts'),
        ('added', 'server/src/c.test.ts'),
        ('added', 'e2e/tests/d.test.ts'),
        ('modified', 'client/src/fixture.ts'),
        ('removed', 'client/src/old.test.ts'),
        ('added', 'client/src/ADDED.TEST.ts'),
    ]
    tests = loop_yield.select_test_files(changed, only_prefix='client/')
    check('selects changed client unit tests, deduplicated and sorted',
          tests == ['client/src/a.test.tsx', 'client/src/b.spec.ts',
                    'client/src/b.test.ts'])
    check('e2e, removed, non-test and other-project files are not selected',
          all(not t.startswith(('e2e/', 'server/')) and 'fixture' not in t
              and 'old' not in t for t in tests))

    classify = loop_yield.load_classify()
    check('classify is the gate rule',
          classify('  ● Test suite failed to run\n\n    Cannot find module x') == 'build'
          and classify('  ● t › \n\n    expect(received).toBe(1)') == 'assertion'
          and classify('  ● t › \n\n    TypeError: boom') == 'runtime')

    payload = {
        'testResults': [
            {'name': '/tmp/repo/client/src/a.test.tsx', 'status': 'passed'},
            {'name': '/tmp/repo/client/src/b.test.ts',
             'status': 'failed', 'message': '  ● b › x\n\n    expect(1).toBe(2)'},
            {'name': '/tmp/repo/client/src/c.test.ts',
             'status': 'failed', 'message': '  ● Test suite failed to run\n\n    Cannot find module'},
        ],
    }
    rows = loop_yield.classify_suites(
        payload, ['client/src/a.test.tsx', 'client/src/b.test.ts',
                  'client/src/c.test.ts', 'client/src/missing.test.ts'], classify)
    by = {row['test']: (row['red'], row['class']) for row in rows}
    check('passed suite is green, failed ones take the gate class',
          by['client/src/a.test.tsx'] == (False, 'green')
          and by['client/src/b.test.ts'] == (True, 'assertion')
          and by['client/src/c.test.ts'] == (True, 'build'))
    check('a suite missing from Jest output is unknown, not green',
          by['client/src/missing.test.ts'] == (True, 'unknown'))

    vitest_payload = {
        'testResults': [{
            'name': '/tmp/repo/client/src/v.spec.ts',
            'status': 'failed',
            'message': '',
            'assertionResults': [{
                'status': 'failed',
                'failureMessages': ['AssertionError: expected 1 to equal 2'],
            }],
        }],
    }
    vitest_rows = loop_yield.classify_suites(
        vitest_payload, ['client/src/v.spec.ts'], classify)
    check('Vitest empty suite message falls back to assertion failures',
          vitest_rows == [{'test': 'client/src/v.spec.ts', 'red': True,
                           'class': 'assertion'}])

    summary = loop_yield.summarize([
        {'repo': 'x/y', 'pr': 1, 'green_on_head': True, 'results': rows},
        {'repo': 'x/y', 'pr': 2, 'green_on_head': False, 'results': rows},
        {'repo': 'x/y', 'pr': 3, 'skipped': 'no unit test files changed'},
        {'repo': 'x/y', 'pr': 4, 'error': 'boom'},
    ])
    check('a PR with a red head or a skip is not counted',
          summary['prs'] == 1 and summary['tests'] == 4)
    check('classes and red count add up',
          summary['assertion'] == 1 and summary['build'] == 1
          and summary['unknown'] == 1 and summary['green'] == 1
          and summary['red'] == 3 and summary['prs_with_assertion'] == 1)
    check('skipped and uncounted rows are reported apart',
          summary['skipped'] == 1 and summary['not_counted'] == 2)

    print(f'\n{failures} failed' if failures else '\nall passed')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
