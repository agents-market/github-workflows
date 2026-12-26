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

import base64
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


def redact(text: str) -> str:
    """Keep a token out of a log line or a receipt reason."""
    token = os.environ.get('GH_TOKEN')
    if token:
        text = text.replace(token, '***')
    return re.sub(r'//x-access-token:[^@\s]+@', '//x-access-token:***@', text)


def git_env() -> dict:
    """The environment for git, with an auth header for a private origin.

    `persist-credentials: false` leaves the checkout without a token in its
    remote URL; the header lets fetch and push authenticate without putting
    the token in argv or in the remote URL.
    """
    env = dict(os.environ)
    token = os.environ.get('GH_TOKEN')
    if token:
        basic = base64.b64encode(
            f'x-access-token:{token}'.encode()).decode()
        env.update({
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
            'GIT_CONFIG_VALUE_0': f'AUTHORIZATION: basic {basic}',
        })
    return env


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one GitHub CLI call."""
    done = subprocess.run(['gh', *args], capture_output=True, text=True)
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        raise RuntimeError(f'gh {" ".join(args)} failed: {redact(detail)}')
    return done


def gh_json(*args: str):
    """Run one GitHub CLI call and parse its stdout as JSON."""
    return json.loads(gh(*args).stdout or 'null')


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one git call."""
    done = subprocess.run(['git', *args], capture_output=True, text=True,
                          env=git_env())
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout or '').strip()
        raise RuntimeError(f'git {" ".join(args)} failed: {redact(detail)}')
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


def comment_marker(pr: int, revert_pr: int) -> str:
    """The hidden marker that makes one revert comment idempotent."""
    return f'<!-- agentsmarket-revert:{pr}:{revert_pr} -->'


def existing_revert(repo: str, branch: str) -> dict | None:
    """The open or merged revert pull request on this branch, if any.

    A closed, unmerged revert PR was cancelled by a human; it is not proof
    that the canary merge was reverted and must not block a later signal.
    """
    found = gh_json('pr', 'list', '--repo', repo, '--head', branch,
                    '--state', 'all', '--json', 'number,state,url,mergedAt')
    for item in found or []:
        if item.get('state') == 'OPEN' or item.get('mergedAt'):
            return item
    return None


def already_commented(repo: str, pr: int, marker: str) -> bool:
    """Whether a comment on the PR already carries the marker."""
    doc = gh_json('pr', 'view', str(pr), '--repo', repo,
                  '--json', 'comments')
    return any(marker in (comment.get('body') or '')
               for comment in (doc or {}).get('comments') or [])


def revert_commit(payload: dict, merge_sha: str, pr: int, title: str,
                  default_branch: str, branch: str) -> tuple[str | None, str | None]:
    """Revert the merge commit on a branch from the default branch.

    Returns `(sha, None)` on success and `(None, reason)` on a conflict.
    """
    git('fetch', '-q', 'origin',
        f'+refs/heads/{default_branch}:refs/remotes/origin/{default_branch}')
    git('checkout', '-B', branch, f'origin/{default_branch}')
    parents = git('rev-list', '--parents', '-n', '1',
                  merge_sha).stdout.split()[1:]
    args = ['revert', '--no-commit']
    if len(parents) > 1:
        args.extend(['-m', '1'])
    args.append(merge_sha)
    done = git(*args, check=False)
    if done.returncode != 0:
        git('revert', '--abort', check=False)
        git('reset', '--hard', f'origin/{default_branch}', check=False)
        detail = (done.stderr or done.stdout or '').strip()
        return None, detail or 'the revert does not apply cleanly'
    git('config', 'user.name', 'github-actions[bot]')
    git('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    subject = f'revert(loop): #{pr} {title}'.strip()
    body = '\n'.join([
        f'Reverts #{pr}.',
        '',
        f'Signal `{payload["signal_id"]}` from `{payload["source"]}`:',
        payload['reason'],
        '',
        f'<!-- agentsmarket-revert-pr:{pr} -->',
    ])
    git('commit', '-q', '-m', subject, '-m', body)
    return git('rev-parse', 'HEAD').stdout.strip(), None


def push_branch(repo: str, branch: str) -> None:
    """Push the revert branch; git_env carries the origin auth header."""
    git('fetch', '-q', 'origin',
        f'+refs/heads/{branch}:refs/remotes/origin/{branch}', check=False)
    git('push', '--force-with-lease', 'origin', f'HEAD:{branch}')


def revert_pr_body(target: dict, payload: dict, marker: str) -> str:
    """The revert PR body, carrying the revert receipt for the ledger.

    The receipt stays next to the revert PR because the Actions artifact is
    temporary; the autonomy ledger reads the target and the signal from here.
    """
    receipt = make_receipt(payload, target, 'reverted')
    return '\n'.join([
        f'Reverts #{target["pr"]}.',
        '',
        f'Signal `{payload["signal_id"]}` from `{payload["source"]}`:',
        payload['reason'],
        '',
        '<details><summary>loop revert receipt</summary>',
        '',
        '```json',
        json.dumps(receipt, indent=2),
        '```',
        '</details>',
        '',
        marker,
    ])


def open_revert_pr(repo: str, branch: str, default_branch: str,
                   target: dict, payload: dict) -> tuple[int, str]:
    """Open the revert pull request and return its number and URL."""
    title = f'revert(loop): #{target["pr"]} {target["title"]}'.strip()
    marker = f'<!-- agentsmarket-revert-pr:{target["pr"]} -->'
    body = revert_pr_body(target, payload, marker)
    done = gh('pr', 'create', '--repo', repo, '--head', branch,
              '--base', default_branch, '--title', title, '--body', body)
    url = done.stdout.strip()
    match = re.search(r'/pull/(\d+)\b', url)
    if not match:
        raise RuntimeError(f'the revert pull request URL has no number: {url!r}')
    return int(match.group(1)), url


def enable_auto_merge(repo: str, revert_pr: int, revert_url: str) -> str:
    """Enable auto-merge on the revert PR, or say a human must merge it."""
    try:
        allow = gh_json('api', f'repos/{repo}', '--jq', '.allow_auto_merge')
    except Exception as error:
        return (f'auto-merge could not be checked ({error}); '
                f'merge {revert_url} for a human')
    if allow not in (True, 'true'):
        return (f'auto-merge is not allowed for this repository; '
                f'merge {revert_url} for a human')
    try:
        gh('pr', 'merge', str(revert_pr), '--repo', repo, '--squash', '--auto')
    except Exception as error:
        return (f'auto-merge could not be enabled ({error}); '
                f'merge {revert_url} for a human')
    return f'auto-merge is enabled for {revert_url}'


def comment_pr(repo: str, pr: int, body: str) -> None:
    gh('pr', 'comment', str(pr), '--repo', repo, '--body', body)


def comment_original(repo: str, target: dict, payload: dict, note: str,
                     marker: str | None = None) -> None:
    """Tell the original PR and its closing issue what happened."""
    lines = [
        note,
        '',
        f'Signal `{payload["signal_id"]}` from `{payload["source"]}`: '
        f'{payload["reason"]}',
    ]
    if marker:
        lines.extend(['', marker])
    body = '\n'.join(lines)
    comment_pr(repo, target['pr'], body)
    if target.get('issue'):
        gh('issue', 'comment', str(target['issue']), '--repo', repo,
           '--body', body)


def revert() -> int:
    """Read the signal, revert the canary merge, and write the receipt."""
    repo = os.environ['REPO']
    default_branch = os.environ.get('DEFAULT_BRANCH') or 'main'
    event_name = os.environ.get('GITHUB_EVENT_NAME', '')
    receipt_path = Path(os.environ.get('RECEIPT_FILE')
                        or '/tmp/loop-revert-receipt.json')
    payload: dict | None = None
    target: dict | None = None

    def finish(doc: dict, code: int) -> int:
        write_receipt(receipt_path, doc)
        if doc['action'] in ('refused', 'conflict'):
            print(f'::error::{redact(doc["reason"] or "")}')
        return code

    try:
        payload = read_event(event_name, repo)
        target = load_target(repo, payload, default_branch)
    except Refusal as error:
        if error.comment and payload:
            try:
                comment_pr(repo, payload['pr'],
                           f'Canary revert refused: {error.reason}')
            except Exception:
                pass
        partial = {'pr': payload['pr']} if error.comment and payload else None
        return finish(make_receipt(payload, partial, 'refused',
                                   reason=redact(error.reason)), 1)
    except Exception as error:
        return finish(make_receipt(payload, None, 'refused',
                                   reason=redact(str(error))), 1)

    branch = f'agentsmarket/revert-pr-{target["pr"]}'
    revert_state: dict | None = None
    try:
        existing = existing_revert(repo, branch)
        if existing:
            number = existing['number']
            url = existing.get('url') or branch
            revert_state = {'pr': number, 'branch': branch, 'sha': None}
            try:
                marker = comment_marker(target['pr'], number)
                if not already_commented(repo, target['pr'], marker):
                    comment_original(repo, target, payload,
                                     f'The canary merge was already reverted: {url}',
                                     marker)
            except Exception as error:
                print('::warning::the revert PR exists but the comment failed: '
                      f'{redact(str(error))}')
            return finish(make_receipt(
                payload, target, 'already', revert=revert_state), 0)

        sha, conflict = revert_commit(
            payload, target['merge_sha'], target['pr'], target['title'],
            default_branch, branch)
        if conflict is not None:
            try:
                comment_original(
                    repo, target, payload,
                    'The canary revert needs a human: the revert conflicts with '
                    f'the default branch ({conflict})')
            except Exception as error:
                print('::warning::the conflict comment failed: '
                      f'{redact(str(error))}')
            return finish(make_receipt(payload, target, 'conflict',
                                       reason=redact(conflict)), 1)

        revert_state = {'pr': None, 'branch': branch, 'sha': sha}
        push_branch(repo, branch)
        revert_pr, revert_url = open_revert_pr(
            repo, branch, default_branch, target, payload)
        revert_state['pr'] = revert_pr
        note = enable_auto_merge(repo, revert_pr, revert_url)
        marker = comment_marker(target['pr'], revert_pr)
        try:
            comment_original(repo, target, payload, note, marker)
        except Exception as error:
            print('::warning::the revert PR is open but the comment failed: '
                  f'{redact(str(error))}')
        return finish(make_receipt(
            payload, target, 'reverted', revert=revert_state), 0)
    except Exception as error:
        return finish(make_receipt(payload, target, 'refused',
                                   reason=redact(str(error)),
                                   revert=revert_state), 1)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] != 'revert':
        print('usage: loop-revert.py revert', file=sys.stderr)
        return 2
    return revert()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
