#!/usr/bin/env python3
"""What the canary revert does, checked without a network and without a token.

    python3 scripts/check-loop-revert.py

`scripts/loop-revert.py` reads a production signal, validates that the
target is a merged loop PR whose receipt says `canary`, and reverts it
through a pull request. The signal and the target are untrusted input; the
rules are checked here, one case each.
"""
from __future__ import annotations

import base64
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


def git_run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(['git', *args], cwd=repo, check=True,
                          capture_output=True, text=True)


def make_git_repo(tmp: Path, conflict: bool = False) -> tuple[Path, str]:
    work = tmp / 'work'
    work.mkdir(parents=True)
    bare = tmp / 'remote.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
    git_run(work, 'init', '-q')
    git_run(work, 'checkout', '-q', '-b', 'main')
    git_run(work, 'config', 'user.name', 'Test')
    git_run(work, 'config', 'user.email', 'test@example.com')
    (work / 'a.txt').write_text('one\n')
    git_run(work, 'add', 'a.txt')
    git_run(work, 'commit', '-q', '-m', 'base')
    (work / 'a.txt').write_text('two\n')
    git_run(work, 'commit', '-q', '-am', 'change')
    change = git_run(work, 'rev-parse', 'HEAD').stdout.strip()
    if conflict:
        (work / 'a.txt').write_text('three\n')
        git_run(work, 'commit', '-q', '-am', 'later')
    git_run(work, 'remote', 'add', 'origin', str(bare))
    git_run(work, 'push', '-q', 'origin', 'main')
    git_run(work, 'fetch', '-q', 'origin')
    return work, change


def make_merge_repo(tmp: Path) -> tuple[Path, str]:
    work = tmp / 'merge-work'
    work.mkdir(parents=True)
    bare = tmp / 'merge-remote.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
    git_run(work, 'init', '-q')
    git_run(work, 'checkout', '-q', '-b', 'main')
    git_run(work, 'config', 'user.name', 'Test')
    git_run(work, 'config', 'user.email', 'test@example.com')
    (work / 'a.txt').write_text('base a\n')
    (work / 'b.txt').write_text('base b\n')
    git_run(work, 'add', 'a.txt', 'b.txt')
    git_run(work, 'commit', '-q', '-m', 'base')
    git_run(work, 'checkout', '-q', '-b', 'feature')
    (work / 'b.txt').write_text('feature b\n')
    git_run(work, 'commit', '-q', '-am', 'feature change')
    git_run(work, 'checkout', '-q', 'main')
    (work / 'a.txt').write_text('main a\n')
    git_run(work, 'commit', '-q', '-am', 'main change')
    git_run(work, 'merge', '-q', '--no-ff', 'feature', '-m', 'merge feature')
    merge_sha = git_run(work, 'rev-parse', 'HEAD').stdout.strip()
    git_run(work, 'remote', 'add', 'origin', str(bare))
    git_run(work, 'push', '-q', 'origin', 'main')
    git_run(work, 'fetch', '-q', 'origin')
    return work, merge_sha


class FakeGh:
    def __init__(self, target: dict, existing=None, comments=None,
                 allow: bool = True, pr_url: str = 'https://github.com/o/r/pull/124'):
        self.target = target
        self.existing = existing or []
        self.comments = comments or []
        self.allow = allow
        self.pr_url = pr_url
        self.calls: list[tuple[str, ...]] = []
        self.pushes: list[str] = []

    def gh_json(self, *args):
        if args == ('api', 'repos/o/r/pulls/123'):
            return self.target
        if args[:2] == ('pr', 'list'):
            return self.existing
        if args[:2] == ('pr', 'view'):
            return {'comments': self.comments}
        if args == ('api', 'repos/o/r', '--jq', '.allow_auto_merge'):
            return self.allow
        raise AssertionError(f'unexpected gh_json: {args}')

    def gh(self, *args, check: bool = True):
        self.calls.append(args)
        if args[:2] == ('pr', 'create'):
            return subprocess.CompletedProcess(['gh', *args], 0, self.pr_url, '')
        return subprocess.CompletedProcess(['gh', *args], 0, '', '')


def invoke_revert(work: Path, fake, raw: dict | None = None,
                  event_name: str = 'repository_dispatch'):
    tmp = work.parent
    event_path = write_event(tmp, event_name, raw or payload())
    receipt_path = tmp / 'receipt.json'
    if receipt_path.exists():
        receipt_path.unlink()
    saved_env, saved_cwd = dict(os.environ), os.getcwd()
    saved = (loop_revert.gh, loop_revert.gh_json, loop_revert.push_branch)
    try:
        os.environ.clear()
        os.environ.update({
            'PATH': saved_env.get('PATH', ''),
            'GH_TOKEN': 'gh-token',
            'REPO': 'o/r',
            'DEFAULT_BRANCH': 'main',
            'GITHUB_REPOSITORY': 'o/r',
            'GITHUB_RUN_ID': '9',
            'GITHUB_EVENT_NAME': event_name,
            'GITHUB_EVENT_PATH': str(event_path),
            'RECEIPT_FILE': str(receipt_path),
        })
        loop_revert.gh = fake.gh
        loop_revert.gh_json = fake.gh_json
        loop_revert.push_branch = lambda repo, branch: fake.pushes.append(branch)
        os.chdir(work)
        code = loop_revert.revert()
    finally:
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_env)
        loop_revert.gh, loop_revert.gh_json, loop_revert.push_branch = saved
    receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else None
    return code, receipt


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

        # --- the revert flow
        work, change = make_git_repo(tmp / 'happy')
        fake = FakeGh(pr_doc(merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        subject = git_run(work, 'log', '-1', '--format=%s').stdout.strip()
        body = git_run(work, 'log', '-1', '--format=%B').stdout
        calls = [' '.join(call) for call in fake.calls]
        check('a valid signal reverts the merge on a branch and opens a PR',
              code == 0 and fake.pushes == ['agentsmarket/revert-pr-123']
              and any('pr create' in call for call in calls), f'{code} {calls}')
        check('  the revert commit names the PR and carries the marker',
              subject == 'revert(loop): #123 fix: a title'
              and '<!-- agentsmarket-revert-pr:123 -->' in body,
              f'{subject}\n{body}')
        check('  the revert commit carries the signal block',
              'sig-1' in body and 'cloudwatch:prod' in body
              and 'error rate > 5%' in body, body)
        check('  the revert PR carries Reverts and the marker',
              any('Reverts #123' in call and '<!-- agentsmarket-revert-pr:123 -->' in call
                  for call in calls), str(calls))
        check('  the revert PR body carries the revert receipt for the ledger',
              any('Reverts #123' in call
                  and '<details><summary>loop revert receipt</summary>' in call
                  and '"action": "reverted"' in call
                  and '"merge_sha": "' + change + '"' in call
                  and '"signal_id": "sig-1"' in call
                  for call in calls), str(calls))
        check('  auto-merge is enabled and both threads are told',
              any('pr merge 124' in call and '--auto' in call for call in calls)
              and any('pr comment 123' in call
                      and '<!-- agentsmarket-revert:123:124 -->' in call
                      for call in calls)
              and any('issue comment 7' in call
                      and '<!-- agentsmarket-revert:123:124 -->' in call
                      for call in calls), str(calls))
        check('  the receipt records the revert',
              receipt is not None and receipt['action'] == 'reverted'
              and receipt['revert']['pr'] == 124
              and receipt['revert']['branch'] == 'agentsmarket/revert-pr-123'
              and receipt['target']['rung'] == 'canary', str(receipt))

        work, change = make_git_repo(tmp / 'no-auto')
        fake = FakeGh(pr_doc(merge_commit_sha=change), allow=False)
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        calls = [' '.join(call) for call in fake.calls]
        check('without allow_auto_merge the revert PR opens and names a human',
              code == 0 and any('pr create' in call for call in calls)
              and not any('pr merge' in call for call in calls)
              and any('pr comment 123' in call and 'human' in call.lower()
                      for call in calls)
              and receipt['action'] == 'reverted', f'{calls} {receipt}')

        work, change = make_git_repo(tmp / 'conflict', conflict=True)
        fake = FakeGh(pr_doc(merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        status = git_run(work, 'status', '--porcelain').stdout.strip()
        calls = [' '.join(call) for call in fake.calls]
        check('a conflicting revert stops cleanly and tells the PR',
              code == 1 and status == '' and fake.pushes == []
              and not any('pr create' in call for call in calls)
              and any('pr comment 123' in call for call in calls)
              and receipt['action'] == 'conflict', f'{code} {status} {calls} {receipt}')

        work, change = make_git_repo(tmp / 'duplicate')
        existing = [{'number': 124, 'state': 'OPEN',
                     'url': 'https://github.com/o/r/pull/124', 'mergedAt': None}]
        fake = FakeGh(pr_doc(merge_commit_sha=change), existing=existing)
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        calls = [' '.join(call) for call in fake.calls]
        check('a duplicate signal records already and does not revert again',
              code == 0 and receipt['action'] == 'already' and fake.pushes == []
              and not any('pr create' in call for call in calls)
              and any('pr comment 123' in call
                      and '<!-- agentsmarket-revert:123:124 -->' in call
                      for call in calls), f'{calls} {receipt}')

        fake = FakeGh(pr_doc(merge_commit_sha=change), existing=existing,
                      comments=[{'body': 'reverted <!-- agentsmarket-revert:123:124 -->'}])
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        check('  a second duplicate does not duplicate the comment',
              code == 0 and receipt['action'] == 'already'
              and not any('pr comment' in ' '.join(call) for call in fake.calls),
              str(fake.calls))

        merge_work, merge_sha = make_merge_repo(tmp / 'merge-commit')
        saved_cwd = os.getcwd()
        try:
            os.chdir(merge_work)
            sha, conflict = loop_revert.revert_commit(
                loop_revert.normalize_payload(payload(), 'o/r'),
                merge_sha, 9, 'merge title', 'main',
                'agentsmarket/revert-pr-9')
        finally:
            os.chdir(saved_cwd)
        check('a merge commit is reverted with -m 1',
              conflict is None and bool(sha)
              and (merge_work / 'b.txt').read_text() == 'base b\n'
              and (merge_work / 'a.txt').read_text() == 'main a\n',
              f'{sha} {conflict}')

        # refusal matrix wire-up: human PR gets no comment, a loop PR gets one
        work, change = make_git_repo(tmp / 'refuse-human')
        fake = FakeGh(pr_doc(body='a human pull request', merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        check('a human PR refusal leaves no comment',
              code == 1 and receipt['action'] == 'refused'
              and not any('comment' in ' '.join(call) for call in fake.calls),
              str(fake.calls))

        work, change = make_git_repo(tmp / 'refuse-loop')
        fake = FakeGh(pr_doc(merged=False, merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        calls = [' '.join(call) for call in fake.calls]
        check('a loop PR refusal is commented once',
              code == 1 and receipt['action'] == 'refused'
              and sum('pr comment 123' in call for call in calls) == 1,
              str(calls))

        work, change = make_git_repo(tmp / 'refuse-unknown')
        fake = FakeGh(pr_doc(merge_commit_sha=change))

        def missing(*args):
            raise RuntimeError('HTTP 404')

        fake.gh_json = missing
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        check('an unknown PR refusal leaves no comment and no target',
              code == 1 and receipt['action'] == 'refused'
              and receipt['target'] is None and fake.calls == [],
              f'{fake.calls} {receipt}')

        work, change = make_git_repo(tmp / 'refuse-payload')
        fake = FakeGh(pr_doc(merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(schema=2))
        check('a bad payload writes a refused receipt without calling GitHub',
              code == 1 and receipt['action'] == 'refused'
              and receipt['target'] is None and fake.calls == [],
              f'{fake.calls} {receipt}')

        # final-review fixes: private fetch auth, token redaction,
        # post-creation failures and closed-unmerged revert PRs
        saved_env = dict(os.environ)
        os.environ['GH_TOKEN'] = 'secret-token-123'
        try:
            env = loop_revert.git_env()
            encoded = env.get('GIT_CONFIG_VALUE_0', '').split('basic ')[-1]
            decoded = base64.b64decode(encoded).decode() if encoded else ''
            check('git calls carry an auth header for a private origin',
                  env.get('GIT_CONFIG_KEY_0') == 'http.https://github.com/.extraheader'
                  and decoded == 'x-access-token:secret-token-123', str(env))

            saved_run = loop_revert.subprocess.run
            captured: dict = {}

            def capture(cmd, **kwargs):
                captured.update(kwargs.get('env') or {})
                return subprocess.CompletedProcess(cmd, 0, '', '')

            loop_revert.subprocess.run = capture
            try:
                loop_revert.git('status')
            finally:
                loop_revert.subprocess.run = saved_run
            check('  the git subprocess receives that env',
                  captured.get('GIT_CONFIG_KEY_0') == 'http.https://github.com/.extraheader'
                  and captured.get('GIT_CONFIG_VALUE_0') == env.get('GIT_CONFIG_VALUE_0'),
                  str(captured))

            def fail_with_token(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd, 1, '',
                    "fatal: Authentication failed for "
                    "'https://x-access-token:secret-token-123@github.com/o/r.git'")

            loop_revert.subprocess.run = fail_with_token
            try:
                try:
                    loop_revert.git('fetch', 'origin')
                    message = ''
                except Exception as error:
                    message = str(error)
            finally:
                loop_revert.subprocess.run = saved_run
            check('a failing git call redacts the token from its error',
                  'secret-token-123' not in message and '***' in message,
                  message)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

        class FailingIssueCommentGh(FakeGh):
            def gh(self, *args, check=True):
                if args[:2] == ('issue', 'comment'):
                    raise RuntimeError('the issue is locked')
                return super().gh(*args, check=check)

        work, change = make_git_repo(tmp / 'comment-failure')
        fake = FailingIssueCommentGh(pr_doc(merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        check('a comment failure after the revert PR keeps the revert receipt',
              code == 0 and receipt['action'] == 'reverted'
              and receipt['revert']['pr'] == 124, f'{code} {receipt}')

        class FailingCreateGh(FakeGh):
            def gh(self, *args, check=True):
                if args[:2] == ('pr', 'create'):
                    raise RuntimeError('the pull request could not be created')
                return super().gh(*args, check=check)

        work, change = make_git_repo(tmp / 'create-failure')
        fake = FailingCreateGh(pr_doc(merge_commit_sha=change))
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        check('a failure after push still records the branch in the receipt',
              code == 1 and receipt['action'] == 'refused'
              and receipt['revert'] is not None
              and receipt['revert']['branch'] == 'agentsmarket/revert-pr-123'
              and bool(receipt['revert']['sha']), f'{code} {receipt}')

        work, change = make_git_repo(tmp / 'closed-unmerged')
        closed = [{'number': 124, 'state': 'CLOSED',
                   'url': 'https://github.com/o/r/pull/124', 'mergedAt': None}]
        fake = FakeGh(pr_doc(merge_commit_sha=change), existing=closed)
        code, receipt = invoke_revert(work, fake, payload(merged_sha=change))
        calls = [' '.join(call) for call in fake.calls]
        check('a closed unmerged revert PR is not treated as already reverted',
              code == 0 and receipt['action'] == 'reverted'
              and any('pr create' in call for call in calls),
              f'{code} {receipt} {calls}')

    print(f'\n{failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
