#!/usr/bin/env python3
"""What the loop produced, counted from the gate receipts.

    python3 scripts/loop-stats.py --repo owner/repo --receipts receipts/

`scripts/loop-gate.py` writes one `loop-receipt.json` per run — the finding,
the patch hash, the test, the red exit and class, the green exit, the policy —
and `ai-issue-fix.yml` uploads it as the `loop-receipt-<run-id>-<attempt>`
artifact for 90 days. This file reads a directory of those JSON files and
answers the only question a loop has to answer: of the findings it tried, how
many became patches, how many passed the gate, how many were merged, why the
rest were refused, and what the red class was.

It does not ask the provider what a run cost. A receipt written by the gate
carries no usage, so cost is `unknown` unless a receipt also has a real `cost`
or `usage.cost_usd` number. Only then is it summed, and the count of receipts
that carried one is printed next to it — a partial sum must not pass for a
total.

There is deliberately no `gh` call here. The numbers are only as good as the
directory the script is pointed at, and the refresh is one documented command:

    gh run download <run-id> -R owner/repo \
        -n loop-receipt-<run-id>-<run-attempt> -D receipts/<run-id>
    python3 scripts/loop-stats.py --repo owner/repo --receipts receipts/

That also keeps the checked path offline: `scripts/check-loop-stats.py` runs
`summarize` on receipts written in the check, with no network and no token.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path


def cost_of(receipt: dict):
    """The receipt's own cost, or None. Two field names, no guessing."""
    for value in (receipt.get('cost'), (receipt.get('usage') or {}).get('cost_usd')):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def summarize(receipts: list[dict], merged: int | None = None) -> dict:
    """Count a list of receipt dicts. Pure: no files, no network.

    One receipt is one gate run and one finding attempt: a finding tried
    twice counts twice, and `patches` counts the receipts that carry a patch
    sha256 — the gate only writes one when the patch passed, so it is also
    the pass count. That is the data there is; the funnel below does not
    pretend to a number the receipts do not hold.

    Refusals are grouped by their exact text. The gate writes the confidence
    and the snippet count into the reason, so two different values are two
    reasons; nothing here merges them into a category the receipt did not
    name.
    """
    refusals: Counter[str] = Counter()
    red: Counter[str] = Counter()
    costs: list[float] = []
    merged_count = merged if merged is not None else 0
    merged_known = merged is not None or bool(receipts)

    for receipt in receipts:
        gate = receipt.get('gate') or {}
        if gate.get('result') == 'fail' and gate.get('reason'):
            refusals[str(gate['reason'])] += 1
        red_class = (gate.get('red') or {}).get('class')
        if red_class:
            red[str(red_class)] += 1
        # A receipt from the gate does not carry the merge: the gate runs
        # before a human sees the PR. `--merged` is how the caller adds the
        # one fact the receipts cannot know.
        if merged is None:
            if 'merged' in receipt:
                merged_count += 1 if receipt['merged'] else 0
            else:
                merged_known = False
        cost = cost_of(receipt)
        if cost is not None:
            costs.append(cost)

    passed = sum(1 for r in receipts if (r.get('gate') or {}).get('result') == 'pass')
    failed = sum(1 for r in receipts if (r.get('gate') or {}).get('result') == 'fail')
    classified = sum(red.values())
    total_cost = sum(costs) if costs else None

    return {
        'receipts': len(receipts),
        'findings': len(receipts),
        'patches': sum(1 for r in receipts if (r.get('patch') or {}).get('sha256')),
        'gate': {'pass': passed, 'fail': failed},
        'merged': merged_count if merged_known else None,
        'refusals': [
            {'reason': reason, 'count': count}
            for reason, count in sorted(refusals.items(), key=lambda item: (-item[1], item[0]))
        ],
        'red': {
            name: {'count': count, 'share': count / classified}
            for name, count in sorted(red.items(), key=lambda item: (-item[1], item[0]))
        },
        'cost': {
            'total': total_cost,
            'per_merged': (
                total_cost / merged_count
                if total_cost is not None and merged_known and merged_count
                else None
            ),
            'receipts_with_cost': len(costs),
        },
    }


def load(directory: Path) -> list[dict]:
    """Every `*.json` under the directory, recursively.

    Recursive because `gh run download -D` puts each artifact in its own
    subdirectory. A file that is not a JSON object is named on stderr and
    skipped; the summary then says how many receipts it actually read.
    """
    receipts = []
    for path in sorted(directory.rglob('*.json')):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            print(f'warning: {path}: {error}', file=sys.stderr)
            continue
        if isinstance(data, dict):
            receipts.append(data)
        else:
            print(f'warning: {path}: not a JSON object', file=sys.stderr)
    return receipts


def percent(part: int, whole: int) -> str:
    return f'{100 * part / whole:.0f}%'


def number(value: float) -> str:
    return f'{value:.6g}'


def render(summary: dict, repo: str, directory: Path) -> str:
    total = summary['receipts']
    patches = summary['patches']
    passed = summary['gate']['pass']
    merged = summary['merged'] if summary['merged'] is not None else 'unknown'
    classified = sum(item['count'] for item in summary['red'].values())

    lines = [
        f'{repo} — {directory} — {total} receipt{"" if total == 1 else "s"}',
        '',
        f'  findings   {summary["findings"]}',
        f'  patches    {patches}' + (f'  ({percent(patches, total)} of findings)' if total else ''),
        f'  gate pass  {passed}' + (f'  ({percent(passed, patches)} of patches)' if patches else ''),
        f'  gate fail  {summary["gate"]["fail"]}',
        f'  merged     {merged}',
        '',
    ]

    if summary['refusals']:
        lines.append('  top refusals')
        for refusal in summary['refusals'][:5]:
            lines.append(f'    {refusal["count"]:>3}  {refusal["reason"]}')
    else:
        lines.append('  top refusals  none')
    lines.append('')

    if summary['red']:
        lines.append(f'  red classes ({classified} classified)')
        for name, item in summary['red'].items():
            lines.append(f'    {name:<10} {percent(item["count"], classified):>4}  {item["count"]}')
    else:
        lines.append('  red classes  none recorded')
    lines.append('')

    cost = summary['cost']
    if cost['total'] is None:
        lines.append('  cost per merged PR  unknown (no receipt carries cost or usage)')
    elif cost['per_merged'] is None:
        lines.append(
            f'  cost {number(cost["total"])} total from '
            f'{cost["receipts_with_cost"]} of {total} receipts; '
            'per merged PR unknown (no merged count)'
        )
    else:
        lines.append(
            f'  cost per merged PR  {number(cost["per_merged"])} '
            f'(total {number(cost["total"])} from '
            f'{cost["receipts_with_cost"]} of {total} receipts)'
        )
    return '\n'.join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Count the yield of the loop from its gate receipts.')
    parser.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY'),
                        help='OWNER/REPO, printed in the header (default: $GITHUB_REPOSITORY)')
    parser.add_argument('--receipts', type=Path, required=True,
                        help='directory of loop-receipt JSON files, searched recursively')
    parser.add_argument('--merged', type=int, default=None,
                        help='merged PRs, for the funnel; the gate receipt runs before the merge')
    parser.add_argument('--json', action='store_true',
                        help='print the summary as one JSON object')
    args = parser.parse_args(argv)

    if not args.receipts.is_dir():
        print(f'error: not a directory: {args.receipts}', file=sys.stderr)
        return 2

    summary = summarize(load(args.receipts), merged=args.merged)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(render(summary, args.repo or '(repository not given)', args.receipts))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
