#!/usr/bin/env python3
"""What `scripts/loop-ledger.py` counts, checked without a network or a token.

    python3 scripts/check-loop-ledger.py

The ledger turns merged loop pull requests into per-rule evidence: receipts
choose the rule and the rung, revert pull requests take a clean merge back,
and only a merge that survived its observation window after a successful
production deploy counts as clean. The arithmetic fails quietly in the ways a
review does not catch: a revert that never reaches the record, a clean merge
that never needed a production deploy, a promotion that repeats at every
event. Each case below pins one of those.
"""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

LEDGER = Path(__file__).with_name('loop-ledger.py')
_spec = importlib.util.spec_from_file_location('loop_ledger', LEDGER)
ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ledger)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def receipt(rung: str = 'patch', rule: str = 'src/**',
            path: str = 'src/a.ts', gate_result: str = 'pass',
            gate_ref: str | None = 'abc123',
            review_status: str | None = 'clean') -> dict:
    doc = {
        'schema': 1,
        'finding': {'path': path, 'severity': 'must_fix', 'title': 'a finding'},
        'patch': {'files': [path, 'src/a.test.ts'], 'sha256': 'f' * 64},
        'gate': {'result': gate_result, 'ref': gate_ref, 'ref_sha': gate_ref},
        'autonomy': {'rung': rung, 'rule': rule, 'paths_sha': 'a' * 64},
        'run': {'repository': 'o/r', 'run_id': '1', 'sha': '0' * 40},
    }
    if review_status is not None:
        doc['review'] = {'status': review_status}
    return doc


def body(doc: dict | None = None, blocks: int = 1) -> str:
    text = json.dumps(doc or receipt(), indent=2)
    one = '\n'.join([
        '<details><summary>loop receipt</summary>', '',
        '```json', text, '```', '</details>',
    ])
    return '\n\n'.join(['Closes #7', *([one] * blocks),
                        '<!-- agentsmarket-fix-issue:7 -->'])


def pr(number: int, merged_at: str, *, rung: str = 'patch',
       rule: str = 'src/**', repo: str = 'o/r', gate_result: str = 'pass',
       merged: bool = True) -> dict:
    sha = f'{number:040x}'
    return {
        'number': number,
        'title': f'fix: #{number}',
        'state': 'MERGED' if merged else 'OPEN',
        'body': body(receipt(rung=rung, rule=rule, gate_result=gate_result)),
        'mergedAt': merged_at if merged else None,
        'mergeCommit': {'oid': sha} if merged else None,
        'url': f'https://github.com/{repo}/pull/{number}',
    }


def record(number: int, merged_at: str, *, rung: str = 'patch',
           rule: str = 'src/**', repo: str = 'o/r') -> dict:
    rec = ledger.record_from_pr(pr(number, merged_at, rung=rung, rule=rule,
                                  repo=repo), repo)
    assert rec is not None
    return rec


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def t(text: str) -> datetime:
    return ledger.parse_time(text)


def deploy(repo: str = 'o/r', state: str = 'success', at: str = '',
           sha: str | None = None) -> dict:
    return {'repo': repo, 'state': state, 'at': at, 'sha': sha}


def main() -> int:
    # --- the receipt block
    rec = ledger.record_from_pr(pr(310, '2026-12-23T08:49:38Z'), 'web3eco/auth')
    check('a merged loop PR becomes a record from its receipt',
          rec is not None and rec['repo'] == 'web3eco/auth' and rec['pr'] == 310
          and rec['rung'] == 'patch' and rec['rule'] == 'src/**'
          and rec['path'] == 'src/a.ts' and rec['gate_result'] == 'pass'
          and rec['merged_at'] == '2026-12-23T08:49:38Z', str(rec))
    check('the receipt parse takes the gate ref and the review status',
          rec is not None and rec['gate_ref'] == 'abc123'
          and rec['review_status'] == 'clean', str(rec))
    check('a PR without a loop receipt is not a record',
          ledger.record_from_pr({'number': 1, 'mergedAt': '2026-12-23T00:00:00Z',
                                 'mergeCommit': {'oid': 'a' * 40},
                                 'body': 'a human PR'}, 'o/r') is None)
    check('two receipt blocks are ambiguous and refused',
          ledger.record_from_pr({'number': 1, 'mergedAt': '2026-12-23T00:00:00Z',
                                 'mergeCommit': {'oid': 'a' * 40},
                                 'body': body(blocks=2)}, 'o/r') is None)
    check('an unparseable receipt is refused',
          ledger.record_from_pr({'number': 1, 'mergedAt': '2026-12-23T00:00:00Z',
                                 'mergeCommit': {'oid': 'a' * 40},
                                 'body': body().replace('"schema": 1', '"schema":')},
                                'o/r') is None)
    check('a receipt without autonomy is refused',
          ledger.record_from_pr({'number': 1, 'mergedAt': '2026-12-23T00:00:00Z',
                                 'mergeCommit': {'oid': 'a' * 40},
                                 'body': body({'schema': 1, 'gate': {'result': 'pass'}})},
                                'o/r') is None)
    check('an unmerged PR is not a record',
          ledger.record_from_pr(pr(1, '', merged=False), 'o/r') is None)

    # --- revert links
    check('a revert PR names its target by Reverts, marker, title or receipt',
          ledger.revert_target({'body': 'Reverts #310.\n\n<!-- agentsmarket-revert-pr:310 -->'}) == 310
          and ledger.revert_target({'body': '<!-- agentsmarket-revert-pr:42 -->'}) == 42
          and ledger.revert_target({'title': 'revert(loop): #77 fix a thing'}) == 77
          and ledger.revert_target({'body': 'Reverts o/r#88'}) == 88
          and ledger.revert_target({'body': 'just a normal PR'}) is None,
          str([ledger.revert_target({'body': 'Reverts #310.'}),
               ledger.revert_target({'title': 'revert(loop): #77 x'})]))

    records = [record(10, '2026-12-01T00:00:00Z'),
               record(11, '2026-12-02T00:00:00Z')]
    revert = {'number': 12, 'title': 'revert(loop): #10 fix',
              'body': 'Reverts #10.\n\n<!-- agentsmarket-revert-pr:10 -->',
              'mergedAt': '2026-12-05T00:00:00Z', 'state': 'MERGED'}
    ledger.apply_reverts(records, [revert])
    first = records[0]['outcome']
    check('a merged revert PR marks its target reverted with the number and time',
          first['reverted'] is True and first['revert_pr'] == 12
          and first['reverted_at'] == '2026-12-05T00:00:00Z', str(first))
    closed = {'number': 13, 'title': 'revert(loop): #11 fix', 'body': 'Reverts #11.',
              'mergedAt': None, 'state': 'CLOSED'}
    ledger.apply_reverts(records, [closed])
    check('a closed, unmerged revert PR is not proof of a revert',
          records[1]['outcome']['reverted'] is False, str(records[1]['outcome']))
    unknown = {'number': 14, 'title': 'revert(loop): #999 x',
               'body': 'Reverts #999.', 'mergedAt': '2026-12-05T00:00:00Z'}
    ledger.apply_reverts(records, [unknown])
    check('a revert of a PR outside the ledger changes nothing',
          records[0]['outcome']['revert_pr'] == 12
          and records[1]['outcome']['reverted'] is False)

    # --- outcomes: observation window and production deploy
    lone = [record(20, '2026-12-01T00:00:00Z')]
    check('a merge with no production deploy stays pending forever',
          ledger.outcome_at(lone[0], '2027-06-01T00:00:00Z')['state'] == 'pending'
          and ledger.outcome_at(lone[0], '2027-06-01T00:00:00Z')['production_deploy'] == 'pending')
    ledger.attach_events(lone, [deploy(at='2026-12-10T00:00:00Z')])
    out16 = ledger.outcome_at(lone[0], '2026-12-16T00:00:00Z')
    out17 = ledger.outcome_at(lone[0], '2026-12-17T00:00:00Z')
    check('a clean merge needs both 14 days and 7 days after the deploy',
          out16['state'] == 'pending' and out17['state'] == 'clean'
          and out17['production_deploy'] == 'success',
          f"{out16['state']} {out17['state']}")
    check('before the deploy the production deploy is still pending',
          ledger.outcome_at(lone[0], '2026-12-09T00:00:00Z')['production_deploy'] == 'pending')

    failed = [record(21, '2026-12-01T00:00:00Z')]
    ledger.attach_events(failed, [deploy(state='failed', at='2026-12-05T00:00:00Z',
                                        sha='0' * 38 + '15')])
    out = ledger.outcome_at(failed[0], '2026-12-06T00:00:00Z')
    check('a failed deploy on the merge SHA is an incident',
          out['state'] == 'incident' and out['production_deploy'] == 'failed'
          and out['incident_at'] == '2026-12-05T00:00:00Z', str(out))

    alarmed = [record(22, '2026-12-01T00:00:00Z')]
    ledger.attach_events(alarmed, [], [
        {'repo': 'o/r', 'pr': 22, 'at': '2026-12-06T00:00:00Z', 'reason': '5xx'},
        {'repo': 'o/r', 'pr': 999, 'at': '2026-12-06T00:00:00Z', 'reason': 'other'},
    ])
    out = ledger.outcome_at(alarmed[0], '2026-12-07T00:00:00Z')
    check('a production alarm on the PR is an incident; another PR is not',
          out['state'] == 'incident' and out['alarms'] == [{'at': '2026-12-06T00:00:00Z', 'reason': '5xx'}],
          str(out))

    reverted = [record(23, '2026-12-01T00:00:00Z')]
    ledger.attach_events(reverted, [deploy(at='2026-12-10T00:00:00Z')])
    ledger.apply_reverts(reverted, [{'number': 24, 'title': 'revert(loop): #23 x',
                                     'body': 'Reverts #23.',
                                     'mergedAt': '2026-12-08T00:00:00Z'}])
    check('a revert beats a clean observation',
          ledger.outcome_at(reverted[0], '2026-12-08T00:00:00Z')['state'] == 'reverted'
          and ledger.outcome_at(reverted[0], '2026-12-30T00:00:00Z')['state'] == 'reverted')

    # --- aggregation
    mixed = [
        record(30, '2026-11-01T00:00:00Z'),
        record(31, '2026-11-02T00:00:00Z'),
        record(32, '2026-11-03T00:00:00Z'),
        record(33, '2026-11-04T00:00:00Z', rule='docs/**'),
    ]
    ledger.attach_events(mixed, [deploy(at='2026-11-20T00:00:00Z')])
    ledger.apply_reverts(mixed, [{'number': 40, 'title': 'revert(loop): #32 x',
                                  'body': 'Reverts #32.',
                                  'mergedAt': '2026-12-01T00:00:00Z'}])
    rows = {row['rule']: row for row in ledger.aggregate(mixed, '2026-12-10T00:00:00Z')}
    src = rows['src/**']
    docs = rows['docs/**']
    check('aggregates count merged, clean, reverted and pending per rule',
          src['merged'] == 3 and src['clean_merged'] == 2 and src['reverted'] == 1
          and src['incidents'] == 0 and src['pending'] == 0
          and docs['merged'] == 1 and docs['clean_merged'] == 1, str(rows))
    check('success_rate is clean over merged, not over finished',
          abs(src['success_rate'] - 2 / 3) < 1e-9, str(src['success_rate']))
    check('streak stops at the newest non-clean record',
          src['streak'] == 0 and docs['streak'] == 1, f"{src['streak']} {docs['streak']}")
    check('last_event is the newest event on the group',
          src['last_event']['type'] == 'revert' and src['last_event']['pr'] == 32,
          str(src['last_event']))

    rows = ledger.aggregate(mixed, '2026-11-21T00:00:00Z')
    by_rule = {row['rule']: row for row in rows}
    check('before the observation window closes records are pending',
          by_rule['docs/**']['clean_merged'] == 0 and by_rule['docs/**']['pending'] == 1,
          str(by_rule['docs/**']))

    # --- promotion rules
    def clean_batch(count: int, *, start: datetime = datetime(2026, 11, 1, tzinfo=timezone.utc),
                    rung: str = 'patch', rule: str = 'src/**',
                    gate_result: str = 'pass') -> list[dict]:
        items = []
        for index in range(count):
            merged = start + timedelta(days=index)
            rec = record(100 + index, iso(merged), rung=rung, rule=rule)
            # gate_result lives in the receipt; patch the record directly for the
            # one case that needs a failed gate.
            rec['gate_result'] = gate_result
            items.append(rec)
        ledger.attach_events(items, [deploy(at=iso(start + timedelta(days=19)))])
        return items

    now = '2026-12-26T00:00:00Z'
    ten = clean_batch(10)
    action = ledger.promotion_action(ten, now, ledger.DEFAULT_POLICY, 'patch')
    check('ten clean merges promote patch to merge',
          action is not None and action['action'] == 'promote'
          and action['from'] == 'patch' and action['to'] == 'merge',
          str(action))
    nine = clean_batch(9)
    check('nine clean merges are not enough',
          ledger.promotion_action(nine, now, ledger.DEFAULT_POLICY, 'patch') is None)
    failed_gate = clean_batch(10)
    failed_gate[0]['gate_result'] = 'fail'
    check('a failed gate in the window blocks promotion',
          ledger.promotion_action(failed_gate, now, ledger.DEFAULT_POLICY, 'patch') is None)

    many = clean_batch(20)
    recent_revert = [record(500, '2026-11-01T00:00:00Z')]
    ledger.attach_events(recent_revert, [deploy(at='2026-11-20T00:00:00Z')])
    ledger.apply_reverts(recent_revert, [{'number': 501, 'title': 'revert(loop): #500 x',
                                          'body': 'Reverts #500.',
                                          'mergedAt': '2026-12-16T00:00:00Z'}])
    check('a revert inside 30 days blocks promotion even above 95%',
          ledger.promotion_action(many + recent_revert, now,
                                  ledger.DEFAULT_POLICY, 'patch') is None)
    old_revert = [record(502, '2026-10-25T00:00:00Z')]
    ledger.attach_events(old_revert, [deploy(at='2026-11-20T00:00:00Z')])
    ledger.apply_reverts(old_revert, [{'number': 503, 'title': 'revert(loop): #502 x',
                                       'body': 'Reverts #502.',
                                       'mergedAt': '2026-11-16T00:00:00Z'}])
    action = ledger.promotion_action(many + old_revert, now,
                                     ledger.DEFAULT_POLICY, 'patch')
    check('a revert older than 30 days no longer blocks an otherwise clean rule',
          action is not None, str(action))

    merges = clean_batch(10, start=datetime(2026, 11, 1, tzinfo=timezone.utc), rung='merge')
    check('merge to canary needs canary_allowed and a revert signal',
          ledger.promotion_action(merges, now, ledger.DEFAULT_POLICY, 'merge') is None)
    half = ledger.effective_policy({'canary_allowed': True})
    check('canary_allowed alone is not enough',
          ledger.promotion_action(merges, now, half, 'merge') is None)
    both = ledger.effective_policy({'canary_allowed': True, 'canary_revert_signal': True})
    action = ledger.promotion_action(merges, now, both, 'merge')
    check('with both canary guards ten clean merges promote merge to canary',
          action is not None and action['to'] == 'canary', str(action))
    reverted_canary = list(merges)
    ledger.apply_reverts(reverted_canary, [{'number': 601, 'title': 'revert(loop): #100 x',
                                            'body': 'Reverts #100.',
                                            'mergedAt': '2026-12-01T00:00:00Z'}])
    check('a revert blocks merge to canary even with the guards',
          ledger.promotion_action(reverted_canary, now, both, 'merge') is None)
    check('a frozen rule is not promoted',
          ledger.promotion_action(ten, now, ledger.DEFAULT_POLICY, 'patch', frozen=True) is None)

    # --- demotion rules
    event = {'kind': 'revert', 'at': '2026-12-10T00:00:00Z', 'pr': 7,
             'revert_pr': 8, 'repo': 'o/r', 'rule': 'src/**'}
    check('a revert demotes canary to merge and merge to patch',
          ledger.demotion_for_event(event, 'canary')['to'] == 'merge'
          and ledger.demotion_for_event(event, 'merge')['to'] == 'patch')
    check('a revert on a patch rule does not invent a rung below patch',
          ledger.demotion_for_event(event, 'patch') is None)
    incident = {'kind': 'incident', 'at': '2026-12-10T00:00:00Z', 'pr': 7,
                'reason': '5xx alarm', 'repo': 'o/r', 'rule': 'src/**'}
    down = ledger.demotion_for_event(incident, 'canary')
    check('a production incident on a canary merge drops to manual and freezes 30 days',
          down is not None and down['to'] == 'manual'
          and down['freeze_days'] == 30, str(down))
    check('an incident on a patch rule has no rung to drop to',
          ledger.demotion_for_event(incident, 'patch') is None)

    low = clean_batch(6)
    for item in low[:2]:
        item['outcome']['reverted_at'] = '2026-12-01T00:00:00Z'
        item['outcome']['reverted'] = True
    low_action = ledger.rate_demotion_action(low, now, ledger.DEFAULT_POLICY, 'merge')
    check('a success rate under 85% with at least 5 attempts demotes one step',
          low_action is not None and low_action['to'] == 'patch', str(low_action))
    four = clean_batch(4)
    four[0]['outcome']['reverted_at'] = '2026-12-01T00:00:00Z'
    check('four attempts are too few to demote on rate',
          ledger.rate_demotion_action(four, now, ledger.DEFAULT_POLICY, 'merge') is None)
    check('rate demotion never invents a rung below patch',
          ledger.rate_demotion_action(low, now, ledger.DEFAULT_POLICY, 'patch') is None)

    # --- policy validation
    policy = ledger.effective_policy({'observe_days': 7, 'canary_allowed': True})
    check('ledger policy overrides the defaults', policy['observe_days'] == 7
          and policy['canary_allowed'] is True)
    for label, raw in [('unknown key', {'nope': 1}),
                       ('wrong type', {'observe_days': 'many'}),
                       ('bool as number', {'observe_days': True}),
                       ('bool key as number', {'canary_allowed': 1})]:
        try:
            ledger.effective_policy(raw)
            error = None
        except ValueError as caught:
            error = caught
        check(f'ledger policy refuses an {label}', error is not None, str(error))

    # --- simulation: replay over time, one action per transition
    sim_records = []
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    for index in range(10):
        rec = record(300 + index, iso(start + timedelta(days=index)))
        sim_records.append(rec)
    ledger.attach_events(sim_records, [deploy(at='2026-10-15T00:00:00Z')])
    now_dt = datetime(2026, 10, 31, tzinfo=timezone.utc)
    summary = ledger.simulate(sim_records, ledger.DEFAULT_POLICY, now_dt)
    check('a clean batch promotes once when the tenth record becomes clean',
          summary['promotions'] == 1 and summary['timeline'][0]['from'] == 'patch'
          and summary['timeline'][0]['to'] == 'merge'
          and summary['timeline'][0]['at'] == '2026-10-24T00:00:00Z',
          str(summary['timeline']))
    check('the promotion is not repeated at later event times',
          len([a for a in summary['timeline'] if a['action'] == 'promote']) == 1,
          str(summary['timeline']))

    # A revert after the promotion demotes it back and marks the promotion false.
    revert_records = [dict(r, outcome=dict(r['outcome'])) for r in sim_records]
    ledger.apply_reverts(revert_records, [{'number': 399, 'title': 'revert(loop): #300 x',
                                           'body': 'Reverts #300.',
                                           'mergedAt': '2026-11-02T00:00:00Z'}])
    summary = ledger.simulate(revert_records, ledger.DEFAULT_POLICY,
                              datetime(2026, 11, 5, tzinfo=timezone.utc))
    check('a revert after promotion demotes and is counted as a false promotion',
          summary['promotions'] == 1 and summary['demotions'] == 1
          and summary['false_promotions'] == 1
          and summary['timeline'][-1]['to'] == 'patch',
          str(summary['timeline']))
    check('the reverted record is reverted in the final ledger',
          any(r['outcome']['state'] == 'reverted' and r['pr'] == 300
              for r in summary['records']), str(summary['records'][0]))

    # No production deploy: every record stays pending and blocks promotion.
    no_deploy = [record(400 + index, iso(start + timedelta(days=index)))
                 for index in range(10)]
    summary = ledger.simulate(no_deploy, ledger.DEFAULT_POLICY,
                              datetime(2026, 12, 31, tzinfo=timezone.utc))
    check('without a successful production deploy nothing promotes and all pending is reported',
          summary['promotions'] == 0 and summary['pending'] == 10
          and summary['pending_no_deploy'] == 10, str(summary['pending']))

    # Incident on a promoted rule drops to manual and freezes promotion for 30 days.
    frozen_records = [dict(r, outcome=dict(r['outcome'])) for r in sim_records]
    ledger.attach_events(frozen_records, [deploy(at='2026-10-15T00:00:00Z')], [
        {'repo': 'o/r', 'pr': 300, 'at': '2026-10-30T00:00:00Z', 'reason': 'boom'},
    ])
    summary = ledger.simulate(frozen_records, ledger.DEFAULT_POLICY,
                              datetime(2026, 11, 10, tzinfo=timezone.utc))
    check('an incident after promotion drops the rule to manual',
          summary['demotions'] == 1 and summary['timeline'][-1]['to'] == 'manual'
          and summary['timeline'][-1]['action'] == 'demote', str(summary['timeline']))

    # Promotion fires only after the observation window, not at merge time.
    early = ledger.simulate(sim_records, ledger.DEFAULT_POLICY,
                            datetime(2026, 10, 16, tzinfo=timezone.utc))
    check('no promotion fires before the clean window closes',
          early['promotions'] == 0, str(early['timeline']))

    # --- text output includes the facts a person reads
    summary = ledger.simulate(sim_records, ledger.DEFAULT_POLICY, now_dt)
    text = ledger.format_summary(summary)
    check('the text report names the repo, the rule, the rate and the action',
          'o/r' in text and 'src/**' in text and 'promote' in text
          and 'patch -> merge' in text, text)

    print()
    if failures:
        print(f'{failures} check(s) failed')
        return 1
    print('all ledger checks passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
