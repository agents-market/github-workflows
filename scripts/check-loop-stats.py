#!/usr/bin/env python3
"""What `scripts/loop-stats.py` counts, checked on receipts built here.

    python3 scripts/check-loop-stats.py

The stats script turns a directory of `loop-receipt.json` files into the
loop's yield. The arithmetic fails quietly in the ways a review does not
catch: a percentage of nothing, refusals listed in file order instead of by
count, a cost invented when the receipt has none. The four cases below are
the ones that have to hold:

  * an empty directory is zeros, not a crash or a division by zero;
  * pass and fail receipts are counted apart, and a patch by its hash;
  * refusal reasons are ordered by count, ties by name;
  * cost is `unknown` unless a receipt carries a real usage field.

Nothing here needs the network, a token or the gate: the receipts are dicts
written in this file, shaped like the ones `scripts/loop-gate.py` writes.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

STATS = Path(__file__).with_name('loop-stats.py')
_spec = importlib.util.spec_from_file_location('loop_stats', STATS)
loop_stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_stats)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def receipt(result: str, sha: str | None = None, reason: str | None = None,
            red_class: str | None = None) -> dict:
    """The receipt fields the stats read, in the shape the gate writes them."""
    return {
        'schema': 1,
        'finding': {'id': 'f' * 12, 'path': 'calc.py',
                    'severity': 'must_fix', 'title': 'a finding'},
        'patch': {'files': [], 'sha256': sha, 'bytes': 0},
        'test': {'path': None, 'command': 'true'},
        'gate': {'result': result, 'reason': reason,
                 'red': {'exit': 1 if red_class else None, 'class': red_class},
                 'green': {'exit': 1 if result == 'fail' else 0}},
        'policy': {'min_confidence': 0.5, 'test_failure': 'assertion'},
        'run': {'repository': 'example/repo', 'run_id': '1', 'sha': '0' * 40},
    }


def main() -> int:
    cases = []

    def case(name):
        def register(fn):
            cases.append((name, fn))
            return fn
        return register

    @case('an empty directory is zeros, not a crash')
    def _() -> None:
        summary = loop_stats.summarize([])
        check('an empty directory is zeros, not a crash',
              summary['receipts'] == 0 and summary['findings'] == 0
              and summary['patches'] == 0)
        check('  no gate result is invented',
              summary['gate'] == {'pass': 0, 'fail': 0})
        check('  no red class or refusal is invented',
              summary['red'] == {} and summary['refusals'] == [])
        check('  no cost is invented',
              summary['cost'] == {'total': None, 'per_merged': None,
                                  'receipts_with_cost': 0})

    @case('pass and fail receipts are counted apart')
    def _() -> None:
        summary = loop_stats.summarize([
            receipt('pass', sha='a' * 64, red_class='assertion'),
            receipt('pass', sha='b' * 64, red_class='assertion'),
            receipt('fail', reason='the tests fail on the patch', red_class='build'),
            receipt('fail', reason='the test cannot import', red_class='unknown'),
        ])
        check('pass and fail receipts are counted apart',
              summary['findings'] == 4 and summary['patches'] == 2
              and summary['gate'] == {'pass': 2, 'fail': 2},
              str(summary['gate']))
        check('  a patch without a hash is not a patch',
              'patches' in summary and summary['patches'] == 2)
        check('  the red classes are shared over the classified runs',
              summary['red']['assertion'] == {'count': 2, 'share': 0.5}
              and summary['red']['build'] == {'count': 1, 'share': 0.25},
              str(summary['red']))

    @case('refusals are ordered by count, ties by name')
    def _() -> None:
        summary = loop_stats.summarize([
            receipt('fail', reason=reason)
            for reason in ('b', 'a', 'c', 'b', 'a')
        ])
        check('refusals are ordered by count, ties by name',
              [(item['reason'], item['count']) for item in summary['refusals']]
              == [('a', 2), ('b', 2), ('c', 1)],
              str(summary['refusals']))

    @case('cost is unknown unless a receipt carries it')
    def _() -> None:
        unknown = loop_stats.summarize([receipt('fail', reason='x')])
        check('cost is unknown unless a receipt carries it',
              unknown['cost'] == {'total': None, 'per_merged': None,
                                  'receipts_with_cost': 0},
              str(unknown['cost']))
        known = loop_stats.summarize([
            {**receipt('pass', sha='a' * 64), 'usage': {'cost_usd': 0.5},
             'merged': True},
            {**receipt('pass', sha='b' * 64), 'cost': 1.5, 'merged': True},
        ])
        check('  a real cost field is summed, and divided by the merged count',
              known['cost'] == {'total': 2.0, 'per_merged': 1.0,
                                'receipts_with_cost': 2}
              and known['merged'] == 2,
              f'{known["cost"]} merged={known["merged"]}')

    @case('--merged supplies the count the receipts do not carry')
    def _() -> None:
        summary = loop_stats.summarize([
            {**receipt('pass', sha='a' * 64), 'cost': 0.5},
            {**receipt('pass', sha='b' * 64), 'cost': 1.5},
        ], merged=2)
        check('--merged supplies the count the receipts do not carry',
              summary['merged'] == 2, str(summary['merged']))
        check('  cost per merged PR uses it',
              summary['cost']['per_merged'] == 1.0,
              str(summary['cost']))

    for name, fn in cases:
        try:
            fn()
        except Exception as error:  # a broken fixture is a failure, not a crash
            check(name, False, f'{type(error).__name__}: {error}')

    print(f'\n{len(cases)} cases, {failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
