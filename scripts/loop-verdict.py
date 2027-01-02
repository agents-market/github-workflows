#!/usr/bin/env python3
"""What the review found, and what the repository's policy says about it.

    python3 scripts/loop-verdict.py

The second gate of the loop. The test gate (`scripts/loop-gate.py`) asks
"does this patch prove anything?" — red on the old code, green on the patch.
This one asks a different question: "did the review of the diff find
something the repository says must not ship?"

It answers with the same kind of evidence. The verdict is one of

  blocked    a finding at or above `review.block_on`; the patch opens no
             pull request
  advisory   findings that do not block; they are written where the person
             who reads the issue will see them
  clean      the review found nothing the policy names
  missing    the review produced no verdict at all — which is not the same
             as a clean review, and is never treated as one

Nothing here calls a model. The policy is a file a human wrote; the counts
are counted by code from the array the review produced; the severities are
two vocabularies on one scale.

The receipt is patched here rather than in the gate, because the gate runs
before the review: the gate writes what it judged, and this writes what the
review said about the same patch. Both end up in one file, and the file
names the gate commit and the review commit that ran.

The interface is the environment, like the gate's:

  REVIEW_COUNTS       JSON object of severity → count
  REVIEW_MAX_SEVERITY the worst severity the review found
  REVIEW_STATUS       passed | failed | missing
  REVIEW_TRUNCATED    true → the diff was sliced at 48 KB and the review saw part of it
  REVIEW_REF          the commit the review ran against
  REVIEW_PIPELINES    JSON list, one entry per pipeline; each entry carries its
                      refuted count and the refuter's model and commit
  REVIEW_BLOCK_ON     JSON list of severities that block the patch
  REVIEW_ADVISORY_ON  JSON list of severities that are only reported
  REVIEW_ON_DIFF      false → the review never blocks, only reports
  GATE_REF            the ref the gate was fetched at
  GATE_SHA            the commit the gate was fetched at
  RECEIPT_FILE        the receipt to patch
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# One scale for the two vocabularies: the severities the review reports
# (critical, high, medium, low) and the ones the loop's own findings use
# (must_fix, should_fix, nice_to_have). A repository may write either name
# in its policy, and the two mean the same thing.
RANK = {
    'critical': 4, 'must_fix': 4,
    'high': 3, 'should_fix': 3,
    'medium': 2, 'nice_to_have': 2,
    'low': 1,
}

OUTPUT = Path(os.environ.get('GITHUB_OUTPUT') or '/dev/null')


def json_env(name: str, default):
    """A JSON value from the environment.

    An empty value is the default — a review that found nothing is an empty
    object, not a malformed one. A value that is there and does not parse is
    an error: a policy nobody can read is not a policy, and treating it as
    "nothing blocks" would open pull requests the repository said to stop.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError as error:
        sys.exit(f'::error::{name} is not valid JSON: {error}')


def names(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        sys.exit('::error::a list of severities is not a list')
    return [str(item).strip().lower() for item in value if str(item).strip()]


def floor(severities: list[str]):
    """The lowest severity a list names.

    `block_on: [critical]` blocks on a critical finding; `block_on: [high]`
    blocks on high and on critical. A list is a floor, the way `fail_on` is:
    naming one severity means everything at or above it.
    """
    ranks = [RANK[severity] for severity in severities if severity in RANK]
    return min(ranks) if ranks else None


def emit(name: str, value: str) -> None:
    with OUTPUT.open('a') as handle:
        handle.write(f'{name}={value}\n')


def main() -> int:
    counts = json_env('REVIEW_COUNTS', {})
    if not isinstance(counts, dict):
        sys.exit('::error::REVIEW_COUNTS is not an object of severity → count')
    counted = {}
    for severity, found in counts.items():
        try:
            counted[str(severity).strip().lower()] = int(found)
        except (TypeError, ValueError):
            sys.exit(f'::error::REVIEW_COUNTS has a count that is not a number: {severity!r}')

    block_on = names(json_env('REVIEW_BLOCK_ON', []))
    # Nothing blocks by default — the first version of this gate is advisory,
    # so a repository that has not said what should block keeps the behaviour
    # it had. Everything is reported by default, because a review whose
    # result nobody reads is a review that did not happen.
    advisory_on = names(json_env('REVIEW_ADVISORY_ON', ['low']))
    block = floor(block_on)
    advisory = floor(advisory_on)
    if (os.environ.get('REVIEW_ON_DIFF') or 'true').strip().lower() == 'false':
        block = None

    worst = max((RANK[s] for s, n in counted.items() if n and s in RANK), default=0)
    review_status = (os.environ.get('REVIEW_STATUS') or 'missing').strip()
    truncated = (os.environ.get('REVIEW_TRUNCATED') or '').strip().lower() == 'true'
    pipelines = json_env('REVIEW_PIPELINES', [])
    if not isinstance(pipelines, list):
        sys.exit('::error::REVIEW_PIPELINES is not a list')
    refuted_total = 0
    for entry in pipelines:
        if not isinstance(entry, dict):
            sys.exit('::error::REVIEW_PIPELINES has an entry that is not an object')
        value = entry.get('refuted', 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            sys.exit(f'::error::a pipeline reported a refuted count that is not a count: {value!r}')
        refuted_total += value

    # Only two statuses mean the review finished: the review passed, or the
    # review failed its own threshold. Anything else — including the empty
    # string a caller gets when the review never ran — is not a review, and
    # a review that did not happen is not a clean review. A review that saw
    # only the first 48 KB of the diff did not finish the review either:
    # fail closed rather than let the unseen half ship.
    if review_status not in ('passed', 'failed'):
        status = 'missing'
    elif truncated:
        status = 'blocked'
    elif block is not None and worst >= block:
        status = 'blocked'
    elif advisory is not None and worst >= advisory:
        status = 'advisory'
    else:
        status = 'clean'

    patched = False
    receipt_path = os.environ.get('RECEIPT_FILE') or ''
    if receipt_path and Path(receipt_path).is_file():
        try:
            receipt = json.loads(Path(receipt_path).read_text())
        except (OSError, ValueError) as error:
            sys.exit(f'::error::the receipt at {receipt_path} cannot be read: {error}')
        if not isinstance(receipt, dict):
            sys.exit(f'::error::the receipt at {receipt_path} is not an object')
        gate = receipt.setdefault('gate', {})
        gate['ref'] = os.environ.get('GATE_REF') or None
        gate['ref_sha'] = os.environ.get('GATE_SHA') or None
        receipt['review'] = {
            'status': status,
            'finding_counts': counted,
            'max_severity': os.environ.get('REVIEW_MAX_SEVERITY') or None,
            'ref': os.environ.get('REVIEW_REF') or None,
            'block_on': block_on,
            'advisory_on': advisory_on,
            'diff_truncated': truncated,
            'refuted': refuted_total,
            'pipelines': pipelines,
        }
        Path(receipt_path).write_text(json.dumps(receipt, indent=2) + '\n')
        patched = True

    emit('blocked', 'true' if status == 'blocked' else '')
    emit('advisory', 'true' if status == 'advisory' else '')
    emit('truncated', 'true' if truncated else '')
    emit('status', status)
    emit('finding_counts', json.dumps(counted, sort_keys=True))
    emit('patched', 'true' if patched else '')

    found = ', '.join(f'{name} ×{number}' for name, number in sorted(counted.items()) if number)
    print(f'review verdict: {status}' + (f' — {found}' if found else ''))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
