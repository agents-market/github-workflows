#!/usr/bin/env python3
"""What the canary revert does, checked without a network and without a token.

    python3 scripts/check-loop-revert.py

`scripts/loop-revert.py` reads a production signal, validates that the
target is a merged loop PR whose receipt says `canary`, and reverts it
through a pull request. The signal and the target are untrusted input; the
rules are checked here, one case each.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REVERT = Path(__file__).with_name('loop-revert.py')
_spec = importlib.util.spec_from_file_location('loop_revert', REVERT)
loop_revert = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_revert)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def receipt_body(rung: str = 'canary', blocks: int = 1,
                 valid_json: bool = True) -> str:
    doc = {'schema': 1, 'finding': {'path': 'src/format.ts'},
           'autonomy': {'rung': rung, 'rule': 'src/format.ts',
                        'paths_sha': 'a' * 64}}
    json_text = json.dumps(doc, indent=2) if valid_json else '{not json'
    one = '\n'.join(['<details><summary>loop receipt</summary>', '',
                     '```json', json_text, '```', '</details>'])
    body = ['Closes #7', '', '## Tests', '', 'passed']
    body.extend([one] * blocks)
    body.extend(['', '<!-- agentsmarket-fix-issue:7 -->'])
    return '\n'.join(body)


def write_event(tmp: Path, event_name: str, payload: dict) -> Path:
    if event_name == 'repository_dispatch':
        doc = {'client_payload': payload}
    else:
        doc = {'inputs': payload}
    path = tmp / f'{event_name}.json'
    path.write_text(json.dumps(doc))
    return path


def payload(**overrides) -> dict:
    base = {
        'schema': 1, 'pr': 123, 'reason': 'error rate > 5%',
        'source': 'cloudwatch:prod', 'signal_id': 'sig-1',
        'merged_sha': 'b' * 40, 'repo': 'o/r',
        'observed_at': '2026-12-15T03:17:00Z',
    }
    base.update(overrides)
    return base


def raises_refusal(fn) -> loop_revert.Refusal | None:
    try:
        fn()
    except loop_revert.Refusal as error:
        return error
    except Exception as error:  # wrong exception type is not a refusal
        return None
    return None


def pr_doc(body: str | None = None, **overrides) -> dict:
    base = {
        'number': 123,
        'title': 'fix: a title',
        'body': receipt_body() if body is None else body,
        'merged': True,
        'merged_at': '2026-12-15T03:00:00Z',
        'base': {'ref': 'main'},
        'merge_commit_sha': 'b' * 40,
    }
    base.update(overrides)
    return base


def target_with(pr: dict, raw: dict | None = None) -> tuple[dict, loop_revert.Refusal | None]:
    saved = loop_revert.gh_json
    loop_revert.gh_json = lambda *args: pr
    clean = loop_revert.normalize_payload(raw or payload(), 'o/r')
    try:
        return loop_revert.load_target('o/r', clean, 'main'), None
    except loop_revert.Refusal as error:
        return {}, error
    finally:
        loop_revert.gh_json = saved


def main() -> int:
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)

        # --- the event and its payload
        path = write_event(tmp, 'repository_dispatch', payload())
        out = loop_revert.read_event('repository_dispatch', 'o/r', path=path)
        check('a repository_dispatch payload is normalized',
              out == payload(), str(out))

        string_payload = {key: str(value) if key in ('schema', 'pr') else value
                          for key, value in payload().items()}
        path = write_event(tmp, 'workflow_dispatch', string_payload)
        out = loop_revert.read_event('workflow_dispatch', 'o/r', path=path)
        check('a workflow_dispatch payload is normalized from strings',
              out == payload(), str(out))

        bad_payloads = [
            ('schema is not 1', payload(schema=2)),
            ('missing reason', {k: v for k, v in payload().items() if k != 'reason'}),
            ('empty reason', payload(reason='  ')),
            ('empty source', payload(source='')),
            ('missing signal_id', {k: v for k, v in payload().items() if k != 'signal_id'}),
            ('bad pr', payload(pr='abc')),
            ('zero pr', payload(pr=0)),
            ('wrong repo', payload(repo='other/repo')),
            ('bad merged_sha', payload(merged_sha='abc')),
        ]
        for label, raw in bad_payloads:
            path = write_event(tmp, 'repository_dispatch', raw)
            error = raises_refusal(
                lambda: loop_revert.read_event('repository_dispatch', 'o/r', path=path))
            check(f'a payload with {label} is refused',
                  error is not None, str(error))

        path = write_event(tmp, 'issues', payload())
        error = raises_refusal(
            lambda: loop_revert.read_event('issues', 'o/r', path=path))
        check('an event that is not a signal is refused', error is not None)

        # --- the loop receipt block
        doc = loop_revert.loop_receipt(receipt_body())
        check('the gate receipt block is read',
              doc is not None and doc['autonomy']['rung'] == 'canary', str(doc))
        check('a missing receipt block is None',
              loop_revert.loop_receipt('no receipt here') is None)
        error = raises_refusal(lambda: loop_revert.loop_receipt(receipt_body(blocks=2)))
        check('two receipt blocks are refused', error is not None)
        error = raises_refusal(
            lambda: loop_revert.loop_receipt(receipt_body(valid_json=False)))
        check('an unparseable receipt block is refused', error is not None)

        # --- the target PR
        target, error = target_with(pr_doc())
        check('a merged loop canary PR is a target',
              target.get('rung') == 'canary' and target.get('issue') == 7
              and target.get('merge_sha') == 'b' * 40, f'{target} {error}')

        human = pr_doc(body='a human pull request')
        _, error = target_with(human)
        check('a human PR is refused without a comment',
              error is not None and error.comment is False, str(error))

        for label, pr, raw in [
            ('unmerged', pr_doc(merged=False), payload()),
            ('wrong base', pr_doc(base={'ref': 'develop'}), payload()),
            ('rung merge', pr_doc(body=receipt_body(rung='merge')), payload()),
            ('rung patch', pr_doc(body=receipt_body(rung='patch')), payload()),
            ('missing receipt', pr_doc(body='Closes #7\n\n<!-- agentsmarket-fix-issue:7 -->'), payload()),
            ('two receipts', pr_doc(body=receipt_body(blocks=2)), payload()),
            ('merged_sha mismatch', pr_doc(), payload(merged_sha='c' * 40)),
        ]:
            _, error = target_with(pr, raw)
            check(f'a loop PR with {label} is refused and commented',
                  error is not None and error.comment is True, str(error))

        saved = loop_revert.gh_json

        def missing(*args):
            raise RuntimeError('HTTP 404')

        loop_revert.gh_json = missing
        try:
            clean = loop_revert.normalize_payload(payload(), 'o/r')
            try:
                loop_revert.load_target('o/r', clean, 'main')
                error = None
            except loop_revert.Refusal as caught:
                error = caught
        finally:
            loop_revert.gh_json = saved
        check('a missing PR is refused without a comment',
              error is not None and error.comment is False, str(error))

        # --- the receipt on every early exit
        receipt = loop_revert.make_receipt(payload(), None, 'refused',
                                           reason='bad target')
        check('an early refusal still has the whole receipt shape',
              set(receipt) == {'schema', 'event', 'target', 'action',
                               'reason', 'revert', 'run'}
              and receipt['target'] is None and receipt['revert'] is None
              and receipt['action'] == 'refused'
              and receipt['reason'] == 'bad target', json.dumps(receipt))
        receipt_path = tmp / 'receipt.json'
        loop_revert.write_receipt(receipt_path, receipt)
        check('the receipt is written as JSON',
              json.loads(receipt_path.read_text()) == receipt)

    print(f'\n{failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
