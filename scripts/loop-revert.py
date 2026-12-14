#!/usr/bin/env python3
"""Revert a merged canary pull request when a production signal fires.

    python3 scripts/loop-revert.py revert

The signal arrives as a `repository_dispatch` (`loop-canary-signal`) or a
manual `workflow_dispatch`; this script reads the event JSON from
`GITHUB_EVENT_PATH`. It validates the target, reverts the merge commit on a
branch and opens a pull request with auto-merge enabled. It never pushes to
the default branch directly.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = 1
FIX_MARKER = '<!-- agentsmarket-fix-issue:'
RECEIPT_BLOCK = re.compile(
    r'<details><summary>loop receipt</summary>\s*```json\s*(.*?)\s*```\s*</details>',
    re.S)
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
CLOSES_RE = re.compile(r'\bCloses #(\d+)\b', re.I)


class Refusal(Exception):
    """A signal or target that may not be reverted."""

    def __init__(self, reason: str, comment: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.comment = comment


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one GitHub CLI call."""
    done = subprocess.run(['gh', *args], capture_output=True, text=True)
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        raise RuntimeError(f'gh {" ".join(args)} failed: {detail}')
    return done


def gh_json(*args: str):
    """Run one GitHub CLI call and parse its stdout as JSON."""
    return json.loads(gh(*args).stdout or 'null')


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one git call."""
    done = subprocess.run(['git', *args], capture_output=True, text=True)
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        raise RuntimeError(f'git {" ".join(args)} failed: {detail}')
    return done


def _text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refusal(f'`{field}` must be a non-empty string')
    return value.strip()


def _int(value, field: str, minimum: int = 1) -> int:
    if isinstance(value, bool):
        raise Refusal(f'`{field}` must be an integer')
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise Refusal(f'`{field}` must be an integer')
    if number < minimum:
        raise Refusal(f'`{field}` must be at least {minimum}')
    return number


def normalize_payload(raw, repo: str) -> dict:
    """Validate the signal payload and return its canonical mapping."""
    if not isinstance(raw, dict):
        raise Refusal('the signal payload is not a mapping')
    schema = _int(raw.get('schema'), 'schema', minimum=0)
    if schema != SCHEMA:
        raise Refusal(f'unsupported signal schema {schema!r}')
    pr = _int(raw.get('pr'), 'pr')
    reason = _text(raw.get('reason'), 'reason')
    source = _text(raw.get('source'), 'source')
    signal_id = _text(raw.get('signal_id'), 'signal_id')
    given_repo = raw.get('repo')
    if given_repo not in (None, ''):
        if not isinstance(given_repo, str):
            raise Refusal('`repo` must be a string')
        if given_repo != repo:
            raise Refusal(f'the signal targets {given_repo!r}, not {repo!r}')
    merged_sha = raw.get('merged_sha')
    if merged_sha in (None, ''):
        merged_sha = None
    elif not isinstance(merged_sha, str) or not SHA_RE.match(merged_sha.lower()):
        raise Refusal('`merged_sha` must be a full 40-hex commit SHA')
    else:
        merged_sha = merged_sha.lower()
    observed_at = raw.get('observed_at')
    if observed_at not in (None, '') and not isinstance(observed_at, str):
        raise Refusal('`observed_at` must be a string')
    return {
        'schema': schema,
        'pr': pr,
        'reason': reason,
        'source': source,
        'signal_id': signal_id,
        'merged_sha': merged_sha,
        'repo': given_repo or repo,
        'observed_at': observed_at or None,
    }


def read_event(event_name: str, repo: str, path: Path | None = None) -> dict:
    """Read the event JSON and return the normalized signal payload."""
    if event_name not in ('repository_dispatch', 'workflow_dispatch'):
        raise Refusal(f'event {event_name!r} is not a canary signal')
    event_path = path or Path(os.environ['GITHUB_EVENT_PATH'])
    try:
        event = json.loads(event_path.read_text())
    except (OSError, ValueError) as error:
        raise Refusal(f'the event JSON cannot be read: {error}')
    key = 'client_payload' if event_name == 'repository_dispatch' else 'inputs'
    return normalize_payload(event.get(key), repo)


def loop_receipt(body: str) -> dict | None:
    """The gate's single loop receipt block from a pull request body."""
    blocks = RECEIPT_BLOCK.findall(body or '')
    if not blocks:
        return None
    if len(blocks) != 1:
        raise Refusal(f'expected one loop receipt block, found {len(blocks)}')
    try:
        doc = json.loads(blocks[0])
    except ValueError as error:
        raise Refusal(f'the loop receipt is not valid JSON: {error}')
    if not isinstance(doc, dict):
        raise Refusal('the loop receipt is not a mapping')
    return doc


def load_target(repo: str, payload: dict, default_branch: str) -> dict:
    """The merged loop PR this signal points at, validated for canary."""
    pr_number = payload['pr']
    try:
        pr = gh_json('api', f'repos/{repo}/pulls/{pr_number}')
    except Exception as error:
        raise Refusal(f'pull request #{pr_number} was not found: {error}')
    if not isinstance(pr, dict):
        raise Refusal(f'pull request #{pr_number} was not found')
    body = pr.get('body') or ''
    if FIX_MARKER not in body:
        raise Refusal(f'pull request #{pr_number} is not a loop fix pull request')

    def refuse(reason: str) -> None:
        raise Refusal(reason, comment=True)

    if pr.get('merged') is not True or not pr.get('merged_at'):
        refuse(f'pull request #{pr_number} is not merged')
    base = pr.get('base') or {}
    if base.get('ref') != default_branch:
        refuse(f'pull request #{pr_number} targets {base.get("ref")!r}, '
               f'not {default_branch!r}')
    merge_sha = pr.get('merge_commit_sha') or ''
    if not isinstance(merge_sha, str) or not SHA_RE.match(merge_sha.lower()):
        refuse(f'pull request #{pr_number} has no merge commit')
    merge_sha = merge_sha.lower()
    try:
        receipt = loop_receipt(body)
    except Refusal as error:
        refuse(error.reason)
    if receipt is None:
        refuse(f'pull request #{pr_number} has no loop receipt')
    autonomy = receipt.get('autonomy')
    rung = autonomy.get('rung') if isinstance(autonomy, dict) else None
    if rung != 'canary':
        refuse(f'pull request #{pr_number} was merged under rung {rung!r}, '
               'not canary')
    if payload.get('merged_sha') and payload['merged_sha'] != merge_sha:
        refuse(f'the signal names {payload["merged_sha"]}, '
               f'but pull request #{pr_number} merged as {merge_sha}')
    found = CLOSES_RE.search(body)
    issue = int(found.group(1)) if found else None
    return {
        'pr': pr.get('number', pr_number),
        'title': pr.get('title') or '',
        'body': body,
        'merge_sha': merge_sha,
        'rung': rung,
        'issue': issue,
    }


def make_receipt(payload: dict | None, target: dict | None, action: str,
                 reason: str | None = None,
                 revert: dict | None = None) -> dict:
    """One revert receipt, with every key present on every exit path."""
    p = payload or {}
    event = {
        'name': os.environ.get('GITHUB_EVENT_NAME'),
        'signal_id': p.get('signal_id'),
        'source': p.get('source'),
        'reason': p.get('reason'),
        'observed_at': p.get('observed_at'),
        'repo': p.get('repo'),
        'pr': p.get('pr'),
    }
    target_doc = None
    if target:
        target_doc = {
            'pr': target.get('pr'),
            'title': target.get('title'),
            'merge_sha': target.get('merge_sha'),
            'rung': target.get('rung'),
        }
    revert_doc = None
    if revert:
        revert_doc = {
            'pr': revert.get('pr'),
            'branch': revert.get('branch'),
            'sha': revert.get('sha'),
        }
    return {
        'schema': SCHEMA,
        'event': event,
        'target': target_doc,
        'action': action,
        'reason': reason,
        'revert': revert_doc,
        'run': {
            'repository': os.environ.get('GITHUB_REPOSITORY'),
            'run_id': os.environ.get('GITHUB_RUN_ID'),
        },
    }


def write_receipt(path: Path, doc: dict) -> None:
    """Write the receipt JSON, creating its directory when needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + '\n')
