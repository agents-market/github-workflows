#!/usr/bin/env python3
"""The autonomy ledger: evidence for promoting or demoting a policy rule.

    python3 scripts/loop-ledger.py simulate --repo owner/repo [--since ISO]
        [--now ISO] [--policy .agentsmarket/loop.yaml] [--json]

Every merged loop pull request carries a `loop receipt` in its body: the
autonomy rung and the policy rule that chose it. A revert pull request names
the PR it reverts, and production deployments and alarms say whether what
shipped stayed healthy. This file turns that evidence into a per-rule history
and replays it over time:

  * a merge becomes clean only after the observation window (14 days) AND 7
    days after the next successful production deploy, whichever is later;
  * with no successful production deploy after the merge it stays pending and
    never counts toward a promotion;
  * a revert demotes a rule one step immediately; a production incident or a
    failed deploy on the merge drops it to `manual` and freezes promotion for
    30 days; a success rate below 85% over at least 5 attempts demotes one
    step;
  * promotions go only `patch -> merge -> canary` (10 clean in 90 days, 95%
    success rate, gate green, no recent incidents; `merge -> canary` also
    needs `canary_allowed: true` and `canary_revert_signal: true` in the
    policy's `ledger:` block).

`simulate` is read-only: it calls `gh` to read PRs and production deployments,
prints what would have happened on past pull requests, and changes nothing.
The pure functions take records in memory, so `scripts/check-loop-ledger.py`
checks them with no network and no token.

shortcut: a production deployment belongs to a merged PR by time (the next
successful production deploy at or after `merged_at`), not by git ancestry;
a failed deploy belongs to a PR only when its SHA is the merge SHA. Upgrade
to an ancestry check when deployments stop lining up with main.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECEIPT_RE = r'<details><summary>{kind}</summary>\s*```json\s*(.*?)\s*```\s*</details>'
REVERT_MARKER = r'<!--\s*agentsmarket-revert-pr:(\d+)\s*-->'
REVERTS_RE = r'\bReverts\s+(?:[\w.-]+/[\w.-]+)?#(\d+)\b'
REVERT_TITLE_RE = r'^revert(?:\(loop\))?:\s*#(\d+)\b'

PROMOTIONS = {'patch': 'merge', 'merge': 'canary'}
ONE_STEP_DOWN = {'canary': 'merge', 'merge': 'patch'}

DEFAULT_POLICY = {
    'observe_days': 14,
    'post_deploy_days': 7,
    'window_days': 90,
    'incident_window_days': 30,
    'min_clean_patch_to_merge': 10,
    'min_clean_merge_to_canary': 10,
    'min_success_rate': 0.95,
    'low_success_rate': 0.85,
    'low_rate_min_attempts': 5,
    'freeze_days': 30,
    'canary_allowed': False,
    'canary_revert_signal': False,
}


def parse_time(value) -> datetime | None:
    """An ISO timestamp (or datetime) as aware UTC, or None."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def receipt_blocks(body: str, kind: str = 'loop receipt') -> list[str]:
    return [match.group(1) for match in
            re.finditer(RECEIPT_RE.format(kind=re.escape(kind)), body or '', re.S)]


def parse_receipt(body: str, kind: str = 'loop receipt') -> dict | None:
    """The single receipt block of `kind` in a PR body, or None.

    Two blocks are ambiguous: the loop expects one, and reading the first
    would hide a duplicated or edited receipt.
    """
    blocks = receipt_blocks(body, kind)
    if len(blocks) != 1:
        return None
    try:
        doc = json.loads(blocks[0])
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def record_from_pr(pr: dict, repo: str) -> dict | None:
    """One merged loop PR as a ledger record, or None for any other PR."""
    receipt = parse_receipt(pr.get('body') or '')
    if receipt is None:
        return None
    autonomy = receipt.get('autonomy')
    if not isinstance(autonomy, dict):
        return None
    rung = str(autonomy.get('rung') or '').strip()
    merged_at = parse_time(pr.get('mergedAt'))
    merge = pr.get('mergeCommit')
    sha = merge.get('oid') if isinstance(merge, dict) else merge
    if not rung or merged_at is None or not isinstance(sha, str) or not sha:
        return None
    finding = receipt.get('finding') if isinstance(receipt.get('finding'), dict) else {}
    gate = receipt.get('gate') if isinstance(receipt.get('gate'), dict) else {}
    review = receipt.get('review') if isinstance(receipt.get('review'), dict) else {}
    run = receipt.get('run') if isinstance(receipt.get('run'), dict) else {}
    return {
        'repo': repo or run.get('repository') or '',
        'pr': pr.get('number'),
        'merged_at': iso(merged_at),
        'merge_sha': sha,
        'path': str(finding.get('path') or ''),
        'rule': str(autonomy.get('rule') or ''),
        'paths_sha': str(autonomy.get('paths_sha') or ''),
        'rung': rung,
        'gate_ref': gate.get('ref'),
        'gate_sha': gate.get('ref_sha'),
        'gate_result': gate.get('result'),
        'review_status': review.get('status'),
        'url': pr.get('url'),
        'outcome': {
            'reverted': False,
            'revert_pr': None,
            'reverted_at': None,
            'production_deploy': 'pending',
            'deployed_at': None,
            'deploy_failed_at': None,
            'alarms': [],
        },
    }


def revert_target(pr: dict) -> int | None:
    """The PR number a revert PR names, from its body, title or receipt."""
    body = pr.get('body') or ''
    for pattern in (REVERT_MARKER, REVERTS_RE):
        found = re.search(pattern, body)
        if found:
            return int(found.group(1))
    found = re.match(REVERT_TITLE_RE, str(pr.get('title') or '').strip(), re.I)
    if found:
        return int(found.group(1))
    doc = parse_receipt(body, 'loop revert receipt')
    if doc:
        target = doc.get('target')
        number = target.get('pr') if isinstance(target, dict) else None
        if isinstance(number, int) or (isinstance(number, str) and number.isdigit()):
            return int(number)
    return None


def apply_reverts(records: list[dict], revert_prs: list[dict]) -> list[dict]:
    """Mark a record reverted by the earliest merged revert PR that names it."""
    by_pr = {record['pr']: record for record in records}
    for pr in revert_prs:
        target = revert_target(pr)
        merged_at = parse_time(pr.get('mergedAt'))
        if target is None or target not in by_pr or merged_at is None:
            continue
        outcome = by_pr[target]['outcome']
        current = parse_time(outcome.get('reverted_at'))
        if current is not None and current <= merged_at:
            continue
        outcome.update({
            'reverted': True,
            'revert_pr': pr.get('number'),
            'reverted_at': iso(merged_at),
        })
    return records


def attach_events(records: list[dict], deployments: list[dict] | None = None,
                  alarms: list[dict] | None = None) -> list[dict]:
    """Attach deploy success/failure and alarms to the records they belong to.

    A successful production deployment belongs to every PR merged before it:
    the first one at or after `merged_at`. A failed deploy belongs only when
    its SHA is the merge SHA; an alarm belongs by `pr` or by `sha`.
    """
    deployments = deployments or []
    alarms = alarms or []
    successes: dict[str, list[datetime]] = {}
    failures: dict[str, list[dict]] = {}
    for event in deployments:
        at = parse_time(event.get('at') or event.get('created_at'))
        if at is None:
            continue
        repo = str(event.get('repo') or '')
        state = str(event.get('state') or '').lower()
        if state == 'success':
            successes.setdefault(repo, []).append(at)
        elif state in ('failed', 'failure', 'error'):
            failures.setdefault(repo, []).append({**event, '_at': at})

    for record in records:
        merged_at = parse_time(record['merged_at'])
        repo = str(record.get('repo') or '')
        outcome = record.setdefault('outcome', {})
        if merged_at is not None:
            after = sorted(t for t in successes.get(repo, []) if t >= merged_at)
            outcome['deployed_at'] = iso(after[0]) if after else None
            failed = [event['_at'] for event in failures.get(repo, [])
                      if str(event.get('sha') or '') == record.get('merge_sha')
                      and event['_at'] >= merged_at]
            outcome['deploy_failed_at'] = iso(min(failed)) if failed else None
        matched = []
        for alarm in alarms:
            at = parse_time(alarm.get('at'))
            if at is None or merged_at is None or at < merged_at:
                continue
            if alarm.get('repo') != repo:
                continue
            by_pr = alarm.get('pr') is not None and alarm.get('pr') == record.get('pr')
            by_sha = bool(alarm.get('sha')) and alarm.get('sha') == record.get('merge_sha')
            if by_pr or by_sha:
                matched.append({'at': iso(at),
                                'reason': str(alarm.get('reason') or 'production alarm')})
        outcome['alarms'] = sorted(matched, key=lambda item: item['at'])
    return records


def outcome_at(record: dict, at, policy: dict | None = None) -> dict:
    """The record's outcome as of `at`: state, deploy status and event times."""
    policy = effective_policy(policy)
    at_dt = parse_time(at)
    merged_at = parse_time(record.get('merged_at'))
    outcome = record.get('outcome') or {}
    reverted_at = parse_time(outcome.get('reverted_at'))
    deployed_at = parse_time(outcome.get('deployed_at'))
    failed_at = parse_time(outcome.get('deploy_failed_at'))
    alarms = outcome.get('alarms') or []
    alarm_views = []
    alarm_times = []
    for alarm in alarms:
        if isinstance(alarm, dict):
            when = parse_time(alarm.get('at'))
            reason = str(alarm.get('reason') or 'production alarm')
        else:
            when = parse_time(alarm)
            reason = 'production alarm'
        if when is not None:
            alarm_times.append(when)
            alarm_views.append({'at': iso(when), 'reason': reason})

    incident_times = []
    if failed_at is not None and merged_at is not None and failed_at >= merged_at:
        incident_times.append(failed_at)
    if merged_at is not None:
        incident_times.extend(t for t in alarm_times if t >= merged_at)
    incident_at = min(incident_times) if incident_times else None

    if at_dt is None:
        at_dt = datetime.now(timezone.utc)
    production_deploy = 'pending'
    if deployed_at is not None and deployed_at <= at_dt:
        production_deploy = 'success'
    elif failed_at is not None and failed_at <= at_dt:
        production_deploy = 'failed'

    clean_at = None
    if merged_at is not None and deployed_at is not None:
        clean_at = max(
            merged_at + timedelta(days=policy['observe_days']),
            deployed_at + timedelta(days=policy['post_deploy_days']),
        )
    if reverted_at is not None and reverted_at <= at_dt:
        state = 'reverted'
    elif incident_at is not None and incident_at <= at_dt:
        state = 'incident'
    elif clean_at is not None and at_dt >= clean_at:
        state = 'clean'
    else:
        state = 'pending'
    return {
        'state': state,
        'production_deploy': production_deploy,
        'reverted': reverted_at is not None and reverted_at <= at_dt,
        'revert_pr': outcome.get('revert_pr'),
        'reverted_at': iso(reverted_at) if reverted_at is not None and reverted_at <= at_dt else None,
        'incident_at': iso(incident_at) if incident_at is not None and incident_at <= at_dt else None,
        'deployed_at': iso(deployed_at) if deployed_at is not None else None,
        'clean_at': iso(clean_at) if clean_at is not None else None,
        'alarms': [item for item in alarm_views
                   if (parse_time(item['at']) or at_dt) <= at_dt],
    }


def aggregate(records: list[dict], at, policy: dict | None = None) -> list[dict]:
    """Counters per (repo, rule, recorded rung) as of `at`."""
    policy = effective_policy(policy)
    at_dt = parse_time(at) or datetime.now(timezone.utc)
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for record in records:
        key = (str(record.get('repo') or ''), str(record.get('rule') or ''),
               str(record.get('rung') or ''))
        groups.setdefault(key, []).append(record)

    rows = []
    for (repo, rule, rung), items in sorted(groups.items()):
        counts = {'clean': 0, 'reverted': 0, 'incident': 0, 'pending': 0}
        events = []
        for record in items:
            out = outcome_at(record, at_dt, policy)
            counts[out['state']] += 1
            merged_at = parse_time(record.get('merged_at'))
            if merged_at is not None:
                events.append((merged_at, 'merge', record.get('pr')))
            if out['reverted_at']:
                events.append((parse_time(out['reverted_at']), 'revert', record.get('pr')))
            if out['incident_at']:
                events.append((parse_time(out['incident_at']), 'incident', record.get('pr')))
        ordered = sorted(
            items,
            key=lambda r: (parse_time(r.get('merged_at')) or at_dt, r.get('pr') or 0),
            reverse=True,
        )
        streak = 0
        for record in ordered:
            if outcome_at(record, at_dt, policy)['state'] == 'clean':
                streak += 1
            else:
                break
        merged = len(items)
        clean = counts['clean']
        last = max(events, key=lambda item: item[0]) if events else None
        rows.append({
            'repo': repo,
            'rule': rule,
            'rung': rung,
            'merged': merged,
            'clean_merged': clean,
            'reverted': counts['reverted'],
            'incidents': counts['incident'],
            'pending': counts['pending'],
            'success_rate': (clean / merged) if merged else 0.0,
            'streak': streak,
            'last_event': ({'at': iso(last[0]), 'type': last[1], 'pr': last[2]}
                           if last else None),
        })
    return rows


def record_events(record: dict) -> list[dict]:
    """The revert and production-incident events attached to one record."""
    outcome = record.get('outcome') or {}
    base = {'repo': record.get('repo'), 'rule': record.get('rule'),
            'pr': record.get('pr')}
    events = []
    reverted_at = parse_time(outcome.get('reverted_at'))
    if reverted_at is not None:
        events.append({**base, 'kind': 'revert', 'at': iso(reverted_at),
                       'revert_pr': outcome.get('revert_pr')})
    failed_at = parse_time(outcome.get('deploy_failed_at'))
    if failed_at is not None:
        events.append({**base, 'kind': 'incident', 'at': iso(failed_at),
                       'reason': 'production deploy failed'})
    for alarm in outcome.get('alarms') or []:
        if isinstance(alarm, dict):
            at = parse_time(alarm.get('at'))
            reason = str(alarm.get('reason') or 'production alarm')
        else:
            at = parse_time(alarm)
            reason = 'production alarm'
        if at is not None:
            events.append({**base, 'kind': 'incident', 'at': iso(at),
                           'reason': reason})
    return sorted(events, key=lambda item: item['at'])


def bad_events_in(records: list[dict], at_dt: datetime,
                  days: float) -> list[dict]:
    cutoff = at_dt - timedelta(days=days)
    found = []
    for record in records:
        for event in record_events(record):
            when = parse_time(event['at'])
            if when is not None and cutoff <= when <= at_dt:
                found.append(event)
    return found


def window_stats(records: list[dict], at_dt: datetime, policy: dict) -> dict:
    """The merged loop PRs in the lookback window and how many are clean."""
    cutoff = at_dt - timedelta(days=policy['window_days'])
    window = []
    for record in records:
        merged_at = parse_time(record.get('merged_at'))
        if merged_at is None or merged_at < cutoff or merged_at > at_dt:
            continue
        window.append((record, outcome_at(record, at_dt, policy)))
    attempts = len(window)
    clean = sum(1 for _, out in window if out['state'] == 'clean')
    return {
        'attempts': attempts,
        'clean': clean,
        'success_rate': (clean / attempts) if attempts else 0.0,
        'gate_green': bool(window) and all(
            record.get('gate_result') == 'pass' for record, _ in window),
    }


def promotion_action(records: list[dict], at, policy: dict | None = None,
                     current_rung: str | None = None,
                     frozen: bool = False) -> dict | None:
    """The promotion the rule has earned as of `at`, or None."""
    policy = effective_policy(policy)
    at_dt = parse_time(at)
    if at_dt is None or frozen or current_rung not in PROMOTIONS or not records:
        return None
    stats = window_stats(records, at_dt, policy)
    if stats['attempts'] == 0 or not stats['gate_green']:
        return None
    if stats['success_rate'] < policy['min_success_rate']:
        return None
    if current_rung == 'patch':
        if stats['clean'] < policy['min_clean_patch_to_merge']:
            return None
        if bad_events_in(records, at_dt, policy['incident_window_days']):
            return None
        reason = (f"{stats['clean']} clean merged in {policy['window_days']}d, "
                  f"success {stats['success_rate']:.1%}, gate green, no revert/"
                  f"incident in {policy['incident_window_days']}d")
    else:
        if stats['clean'] < policy['min_clean_merge_to_canary']:
            return None
        if not (policy['canary_allowed'] and policy['canary_revert_signal']):
            return None
        if bad_events_in(records, at_dt, policy['window_days']):
            return None
        reason = (f"{stats['clean']} clean merged in {policy['window_days']}d, "
                  f"success {stats['success_rate']:.1%}, gate green, no revert/"
                  f"incident, canary guards configured")
    first = records[0]
    return {
        'action': 'promote',
        'at': iso(at_dt),
        'repo': str(first.get('repo') or ''),
        'rule': str(first.get('rule') or ''),
        'from': current_rung,
        'to': PROMOTIONS[current_rung],
        'reason': reason,
        'evidence': {
            'attempts': stats['attempts'],
            'clean': stats['clean'],
            'success_rate': round(stats['success_rate'], 4),
            'window_days': policy['window_days'],
        },
    }


def demotion_for_event(event: dict, current_rung: str | None,
                       policy: dict | None = None) -> dict | None:
    """The demotion one revert or incident event earns, or None."""
    policy = effective_policy(policy)
    kind = event.get('kind')
    if kind == 'revert':
        target = ONE_STEP_DOWN.get(current_rung or '')
        if target is None:
            return None
        revert_pr = event.get('revert_pr')
        reason = (f"revert PR #{revert_pr} reverted #{event.get('pr')}"
                  if revert_pr else f"#{event.get('pr')} was reverted")
        action = {'action': 'demote', 'from': current_rung, 'to': target,
                  'reason': reason}
    elif kind == 'incident':
        target = 'manual' if current_rung in ('merge', 'canary') else current_rung
        if target == current_rung:
            return None
        action = {'action': 'demote', 'from': current_rung, 'to': target,
                  'freeze_days': policy['freeze_days'],
                  'reason': f"production incident on #{event.get('pr')}: "
                            f"{event.get('reason') or 'alarm'}"}
    else:
        return None
    action.update({
        'at': event.get('at'),
        'repo': event.get('repo'),
        'rule': event.get('rule'),
        'evidence': {'event': kind, 'pr': event.get('pr'),
                     'revert_pr': event.get('revert_pr')},
    })
    return action


def rate_demotion_action(records: list[dict], at, policy: dict | None = None,
                         current_rung: str | None = None) -> dict | None:
    """One step down when the window has at least 5 attempts under 85%."""
    policy = effective_policy(policy)
    at_dt = parse_time(at)
    if at_dt is None or not records:
        return None
    target = ONE_STEP_DOWN.get(current_rung or '')
    if target is None:
        return None
    stats = window_stats(records, at_dt, policy)
    if stats['attempts'] < policy['low_rate_min_attempts']:
        return None
    if stats['success_rate'] >= policy['low_success_rate']:
        return None
    first = records[0]
    return {
        'action': 'demote',
        'at': iso(at_dt),
        'repo': str(first.get('repo') or ''),
        'rule': str(first.get('rule') or ''),
        'from': current_rung,
        'to': target,
        'reason': (f"success rate {stats['success_rate']:.1%} is below "
                   f"{policy['low_success_rate']:.0%} with {stats['attempts']} "
                   f"attempts in {policy['window_days']}d"),
        'evidence': {
            'attempts': stats['attempts'],
            'clean': stats['clean'],
            'success_rate': round(stats['success_rate'], 4),
        },
    }


def simulate(records: list[dict], policy: dict | None = None, now=None,
             initial_rungs: dict | None = None) -> dict:
    """Replay the rules over the records' event history up to `now`.

    Records must already carry their revert and deploy/alarm information
    (from `apply_reverts` and `attach_events`). The function does not mutate
    the caller's records.
    """
    policy = effective_policy(policy)
    now_dt = parse_time(now) or datetime.now(timezone.utc)
    records = copy.deepcopy(records)
    groups: dict[tuple[str, str], list[dict]] = {}
    for record in records:
        key = (str(record.get('repo') or ''), str(record.get('rule') or ''))
        groups.setdefault(key, []).append(record)

    rungs: dict[tuple[str, str], str] = {}
    for key, items in groups.items():
        if initial_rungs and key in initial_rungs:
            rungs[key] = initial_rungs[key]
        else:
            earliest = min(
                items,
                key=lambda r: (parse_time(r.get('merged_at')) or now_dt, r.get('pr') or 0),
            )
            rungs[key] = str(earliest.get('rung') or 'patch')

    times: set[datetime] = {now_dt}
    events_by_group: dict[tuple[str, str], list[dict]] = {}
    for key, items in groups.items():
        group_events = []
        for record in items:
            merged_at = parse_time(record.get('merged_at'))
            if merged_at is not None and merged_at <= now_dt:
                times.add(merged_at)
            for event in record_events(record):
                when = parse_time(event['at'])
                if when is not None and when <= now_dt:
                    group_events.append(event)
                    times.add(when)
            out = outcome_at(record, now_dt, policy)
            clean_at = parse_time(out.get('clean_at'))
            if clean_at is not None and clean_at <= now_dt:
                times.add(clean_at)
        events_by_group[key] = sorted(group_events, key=lambda item: item['at'])

    consumed: set[tuple] = set()
    rate_seen: set[tuple] = set()
    freeze_until: dict[tuple[str, str], datetime] = {}
    timeline: list[dict] = []

    def event_key(key: tuple[str, str], event: dict) -> tuple:
        return (key, event.get('kind'), event.get('pr'), event.get('at'),
                event.get('revert_pr'))

    for moment in sorted(times):
        for key in sorted(groups):
            items = groups[key]
            demoted_here = False
            # 1. Event-driven demotions: each revert/incident is consumed once.
            while True:
                pending_events = [
                    event for event in events_by_group[key]
                    if event_key(key, event) not in consumed
                    and (parse_time(event['at']) or now_dt) <= moment
                ]
                if not pending_events:
                    break
                event = min(pending_events, key=lambda item: item['at'])
                consumed.add(event_key(key, event))
                event_at = parse_time(event['at']) or moment
                if event['kind'] == 'incident':
                    freeze_until[key] = max(
                        freeze_until.get(key, event_at),
                        event_at + timedelta(days=policy['freeze_days']),
                    )
                action = demotion_for_event(event, rungs[key], policy)
                if action:
                    action['at'] = iso(event_at)
                    timeline.append(action)
                    rungs[key] = action['to']
                    demoted_here = True

            # 2. Rate-driven demotion: once per evidence snapshot.
            if not demoted_here:
                stats = window_stats(items, moment, policy)
                snapshot = (key, stats['attempts'], stats['clean'])
                if snapshot not in rate_seen:
                    action = rate_demotion_action(items, moment, policy, rungs[key])
                    if action:
                        rate_seen.add(snapshot)
                        timeline.append(action)
                        rungs[key] = action['to']
                        demoted_here = True

            # 3. Promotion, unless frozen or just demoted.
            if not demoted_here:
                frozen = (key in freeze_until and moment < freeze_until[key])
                action = promotion_action(items, moment, policy, rungs[key],
                                          frozen=frozen)
                if action:
                    timeline.append(action)
                    rungs[key] = action['to']

    timeline.sort(key=lambda item: item['at'])
    promotions = [a for a in timeline if a['action'] == 'promote']
    demotions = [a for a in timeline if a['action'] == 'demote']
    for promotion in promotions:
        promotion_at = parse_time(promotion['at'])
        promotion['false'] = any(
            demotion['repo'] == promotion['repo']
            and demotion['rule'] == promotion['rule']
            and (parse_time(demotion['at']) or now_dt) >= (promotion_at or now_dt)
            for demotion in demotions
        )

    views = []
    pending = 0
    pending_no_deploy = 0
    for record in records:
        out = outcome_at(record, now_dt, policy)
        if out['state'] == 'pending':
            pending += 1
            if out['production_deploy'] == 'pending':
                pending_no_deploy += 1
        views.append({
            'repo': record.get('repo'),
            'pr': record.get('pr'),
            'merged_at': record.get('merged_at'),
            'merge_sha': record.get('merge_sha'),
            'path': record.get('path'),
            'rule': record.get('rule'),
            'rung': record.get('rung'),
            'paths_sha': record.get('paths_sha'),
            'gate_ref': record.get('gate_ref'),
            'review_status': record.get('review_status'),
            'outcome': {
                'reverted': out['reverted'],
                'revert_pr': out['revert_pr'],
                'production_deploy': out['production_deploy'],
                'alarms': out['alarms'],
                'state': out['state'],
                'reverted_at': out['reverted_at'],
                'clean_at': out['clean_at'],
            },
        })

    return {
        'now': iso(now_dt),
        'policy': policy,
        'records': views,
        'aggregates': aggregate(records, now_dt, policy),
        'timeline': timeline,
        'promotions': len(promotions),
        'demotions': len(demotions),
        'false_promotions': sum(1 for item in promotions if item.get('false')),
        'pending': pending,
        'pending_no_deploy': pending_no_deploy,
    }


def effective_policy(overrides: dict | None = None) -> dict:
    """The default ledger thresholds with validated `ledger:` overrides."""
    policy = dict(DEFAULT_POLICY)
    if overrides is None:
        return policy
    if not isinstance(overrides, dict):
        raise ValueError('ledger policy must be a mapping')
    for key, value in overrides.items():
        if key not in DEFAULT_POLICY:
            raise ValueError(f'unknown ledger key {key!r}')
        default = DEFAULT_POLICY[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f'ledger.{key} must be true or false')
        else:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or value < 0):
                raise ValueError(f'ledger.{key} must be a non-negative number')
        policy[key] = value
    return policy


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(['gh', *args], capture_output=True, text=True)
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        raise RuntimeError(f'gh {" ".join(args)} failed: {detail}')
    return done


def gh_json(*args: str):
    return json.loads(gh(*args).stdout or 'null')


def gh_pages(endpoint: str) -> list:
    """All pages of a paginated `gh api` list endpoint."""
    text = gh('api', endpoint, '--paginate').stdout.strip()
    decoder = json.JSONDecoder()
    items: list = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            break
        doc, index = decoder.raw_decode(text, index)
        if isinstance(doc, list):
            items.extend(doc)
    return items


def fetch_deployments(repo: str, since: datetime) -> list[dict]:
    """Production deployment outcomes since `since`, newest status per deploy."""
    deployments = gh_pages(
        f'repos/{repo}/deployments?environment=production&per_page=100')
    events = []
    for deployment in deployments:
        created = parse_time(deployment.get('created_at'))
        if created is None or created < since:
            continue
        statuses = gh_json(
            'api',
            f'repos/{repo}/deployments/{deployment.get("id")}/statuses?per_page=1',
        )
        latest = statuses[0] if isinstance(statuses, list) and statuses else None
        if not isinstance(latest, dict):
            continue
        state = str(latest.get('state') or '').lower()
        if state == 'success':
            normalized = 'success'
        elif state in ('failure', 'error'):
            normalized = 'failed'
        else:
            continue
        at = parse_time(latest.get('created_at')) or created
        events.append({'repo': repo, 'state': normalized, 'at': iso(at),
                       'sha': str(deployment.get('sha') or '')})
    return events


def load_policy_file(path: str) -> dict:
    """The `ledger:` mapping from a `.agentsmarket/loop.yaml` file."""
    try:
        import yaml
    except ImportError:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', 'pyyaml'],
                       check=True)
        import yaml
    doc = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(doc, dict):
        raise ValueError(f'{path} is not a mapping')
    ledger = doc.get('ledger')
    if ledger is None:
        return {}
    if not isinstance(ledger, dict):
        raise ValueError(f'{path}: ledger must be a mapping')
    return ledger


def run_simulate(repos: list[str], *, since=None, now=None, limit: int = 500,
                 policy=None) -> dict:
    """Read PRs and production deployments with `gh`, then replay them."""
    now_dt = parse_time(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError(f'invalid --now timestamp: {now!r}')
    since_dt = parse_time(since) if since is not None else None
    if since is not None and since_dt is None:
        raise ValueError(f'invalid --since timestamp: {since!r}')
    effective = effective_policy(policy)
    records: list[dict] = []
    for repo in repos:
        prs = gh_json(
            'pr', 'list', '--repo', repo, '--state', 'all',
            '--limit', str(limit),
            '--json', 'number,title,body,state,mergedAt,mergeCommit,url',
        )
        if len(prs) >= limit:
            print(f'warning: {repo}: read only the {limit} newest pull requests; '
                  'older history was not replayed', file=sys.stderr)
        repo_records = []
        for pr in prs:
            if not pr.get('mergedAt'):
                continue
            record = record_from_pr(pr, repo)
            if record is not None:
                repo_records.append(record)
        targets = {record['pr'] for record in repo_records}
        revert_prs = [pr for pr in prs if revert_target(pr) in targets]
        apply_reverts(repo_records, revert_prs)
        if since_dt is not None:
            repo_records = [
                record for record in repo_records
                if (parse_time(record['merged_at']) or now_dt) >= since_dt
            ]
        deploy_since = since_dt or (now_dt - timedelta(days=180))
        deployments = fetch_deployments(repo, deploy_since) if repo_records else []
        attach_events(repo_records, deployments, [])
        records.extend(repo_records)
    summary = simulate(records, effective, now_dt)
    summary['repos'] = list(repos)
    return summary


def format_summary(summary: dict) -> str:
    """The human report: counts, per-rule rows and the simulated timeline."""
    lines = []
    repos = ', '.join(summary.get('repos') or []) or 'all repositories'
    lines.append(f"{repos}  now {summary['now']}")
    lines.append(
        f"records {len(summary['records'])}  pending {summary['pending']} "
        f"(no production deploy: {summary['pending_no_deploy']})  "
        f"promotions {summary['promotions']}  demotions {summary['demotions']}  "
        f"false promotions {summary['false_promotions']}"
    )
    lines.append('')
    lines.append(
        f"{'repo':<22} {'rule':<26} {'rung':<8} {'merged':>6} {'clean':>5} "
        f"{'revert':>6} {'incid':>5} {'pend':>5} {'rate':>6} {'streak':>6}"
    )
    for row in summary['aggregates']:
        lines.append(
            f"{row['repo']:<22} {(row['rule'] or '(default)'):<26} "
            f"{row['rung']:<8} {row['merged']:>6} {row['clean_merged']:>5} "
            f"{row['reverted']:>6} {row['incidents']:>5} {row['pending']:>5} "
            f"{row['success_rate']:>6.0%} {row['streak']:>6}"
        )
    if not summary['aggregates']:
        lines.append('(no loop pull requests with a receipt)')
    if summary['timeline']:
        lines.append('')
        lines.append('timeline:')
        for action in summary['timeline']:
            rule = action.get('rule') or '(default)'
            marker = ' [false promotion]' if action.get('false') else ''
            lines.append(
                f"  {action['at']} {action['action']} {action.get('repo', '')} "
                f"{rule}: {action['from']} -> {action['to']} — {action['reason']}{marker}"
            )
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='loop-ledger.py')
    commands = parser.add_subparsers(dest='command', required=True)
    sim = commands.add_parser(
        'simulate', help='read-only replay of past loop pull requests')
    sim.add_argument('--repo', action='append', required=True,
                     help='owner/name (repeatable)')
    sim.add_argument('--since', help='ISO time; only PRs merged at or after this')
    sim.add_argument('--now', help='ISO time to evaluate at (default: now)')
    sim.add_argument('--limit', type=int, default=500,
                     help='newest pull requests to read per repository (default 500)')
    sim.add_argument('--policy',
                     help='path to .agentsmarket/loop.yaml with a ledger: block')
    sim.add_argument('--json', action='store_true', help='print JSON')

    args = parser.parse_args(argv)
    if args.command != 'simulate':
        parser.error(f'unknown command {args.command!r}')
    try:
        overrides = load_policy_file(args.policy) if args.policy else {}
        summary = run_simulate(
            args.repo, since=args.since, now=args.now, limit=args.limit,
            policy=overrides,
        )
    except (OSError, RuntimeError, ValueError) as error:
        print(f'error: {error}', file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(format_summary(summary))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
