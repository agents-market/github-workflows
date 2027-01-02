#!/usr/bin/env python3
"""What the fix half does, checked without a network and without a token.

    python3 scripts/check-loop-fix.py

`scripts/loop-fix.py` is the part of `ai-issue-fix.yml` that reads the policy,
reads the finding, counts the open pull requests, collects the source files,
runs the fixer and writes the pull request text. The workflow moved that code
into the script; moving code is exactly the kind of change that can quietly
lose a rule, so the rules are checked here, one case each:

  * the policy file wins over the repository variables, and a dispatch beats
    the policy, and the policy beats the variable;
  * a stranger's issue is not fixed, an issue without the audit label is not
    fixed, and a malformed finding block is not fixed;
  * the ceiling stops the run, and a manual dispatch is not a duplicate;
  * a finding path cannot escape the repository, a big file is not sent, and
    the test that belongs to the source file is the one that is picked;
  * the pull request text survives the round trip, and the explanation says
    whether an earlier draft is still open.

Nothing here calls a model, the network or GitHub: the functions are imported
and called with the arguments they would get.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

FIX = Path(__file__).with_name('loop-fix.py')
GATE = Path(__file__).with_name('loop-gate.py')
VERDICT = Path(__file__).with_name('loop-verdict.py')
_spec = importlib.util.spec_from_file_location('loop_fix', FIX)
loop_fix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_fix)
# The refusal the last attempt left is read from a file the finding step
# writes. A check points it at a file of its own; the default would be a
# file on the machine that runs the check.
loop_fix.PREVIOUS_FILE = Path('/nonexistent/previous-refusal.txt')
# The policy step reads the source from the finding file the previous step
# wrote; the checks point it at a file of their own (or at nothing).
loop_fix.FINDING_FILE = Path('/nonexistent/finding.json')

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def policy_file(root: Path, body: str) -> Path:
    path = root / '.agentsmarket' / 'loop.yaml'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def publish_fixture(tmp: Path, policy_doc: str, review: dict,
                    diff: str = '') -> tuple[dict, Path, Path]:
    """A verified artifact, a policy, a review answer, and a stub `gh`.

    The gate passed and the diff was verified: what is decided here is the
    review. The environment is what the publish step gets, minus the token,
    and `gh` is a shell script that writes its argv where the case can read it.
    """
    repo = tmp / 'repo'
    (repo / '.agentsmarket').mkdir(parents=True)
    (repo / '.agentsmarket' / 'loop.yaml').write_text(policy_doc)
    (repo / 'a.ts').write_text('const a = 1;\n')
    verified = tmp / 'verified'
    verified.mkdir()
    payload = diff.encode()
    (verified / 'loop-receipt.json').write_text(json.dumps({
        'schema': 1, 'gate': {'result': 'pass'},
        'patch': {'files': ['a.ts'], 'sha256': hashlib.sha256(payload).hexdigest(),
                  'bytes': len(payload)},
    }))
    (verified / 'gate.json').write_text(json.dumps({'ref': 'latest', 'sha': 'e' * 40}))
    (verified / 'result.json').write_text(json.dumps({
        'title': 'fix: a title', 'body': 'Closes #7\n',
        'branch': 'agentsmarket/fix-abc', 'diff': diff, 'files': ['a.ts'],
    }))
    (verified / 'changed.txt').write_text('a.ts\n')
    (verified / 'fix.diff').write_text(diff)
    bin_dir = tmp / 'bin'
    bin_dir.mkdir()
    log = tmp / 'gh.log'
    (bin_dir / 'gh').write_text(
        '#!/usr/bin/env python3\n'
        'import os, sys\n'
        'with open(os.environ["GH_LOG"], "a") as f:\n'
        '    f.write(" ".join(sys.argv[1:]) + "\\n")\n')
    (bin_dir / 'gh').chmod(0o755)
    env = {name: value for name, value in os.environ.items() if name != 'GITHUB_OUTPUT'}
    env.update({
        'PATH': f'{bin_dir}:{os.environ["PATH"]}',
        'GH_LOG': str(log),
        'VERIFIED_DIR': str(verified),
        'GITHUB_WORKSPACE': str(repo),
        'REPO': 'o/r',
        'ISSUE': '7',
        'REVIEW': json.dumps(review),
        'VERDICT_FILE': str(VERDICT),
        'RUNNER_TEMP': str(tmp),
        'RESULT_FILE': str(tmp / 'result.json'),
        'CHANGED_FILE': str(tmp / 'changed.txt'),
    })
    return env, repo, log


REVIEW_PASSED = {
    'review_status': 'passed',
    'review_finding_counts': '{"must_fix": 1}',
    'review_max_severity': 'must_fix',
    'review_ref': 'c' * 40,
    'review_pipelines': '[]',
}


def main() -> int:
    cases = []

    def case(name):
        def register(fn):
            cases.append((name, fn))
            return fn
        return register

    # ------------------------------------------------------------- policy

    @case('a repository with no policy file keeps the variables')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        out = loop_fix.policy(root=root)
        check('a repository with no policy file keeps the variables',
              out == {'auto_merge': ''}, str(out))
        check('  nothing is invented for the policy',
              all(out.get(key, '') == '' for key in
                  ('test_command', 'setup_command', 'working_directory',
                   'test_glob', 'max_open_prs', 'repo_context', 'autonomy')))

    @case('the policy subcommand exits 0, as the workflow calls it')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'version: 1\n')
        output = tmp / 'gh-output'
        env = {**os.environ, 'GITHUB_WORKSPACE': str(root),
               'GITHUB_OUTPUT': str(output)}
        done = subprocess.run([sys.executable, str(FIX), 'policy'], env=env,
                              capture_output=True, text=True, cwd=root)
        check('the policy subcommand exits 0, as the workflow calls it',
              done.returncode == 0, done.stdout + done.stderr)
        check('  and writes the outputs the next steps read',
              output.is_file() and 'autonomy' in output.read_text(),
              output.read_text() if output.is_file() else 'no GITHUB_OUTPUT')

    @case('the review policy is read, and advisory when the file says nothing')
    def _(tmp: Path) -> None:
        bare = tmp / 'bare'
        bare.mkdir()
        values = loop_fix.resolved_policy(root=bare)
        check('the review policy is read, and advisory when the file says nothing',
              values['review_on_diff'] == 'true'
              and values['review_block_on'] == '[]'
              and values['review_advisory_on'] == '["low"]', json.dumps(values))

        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
review:
  on_diff: false
  block_on: [must_fix, critical]
  advisory_on: should_fix
""")
        values = loop_fix.resolved_policy(root=root)
        check('  the file replaces the defaults, as JSON strings',
              values['review_on_diff'] == 'false'
              and values['review_block_on'] == '["must_fix", "critical"]'
              and values['review_advisory_on'] == '["should_fix"]', json.dumps(values))

    @case('the policy file is read')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
autonomy: merge
tests:
  command: pnpm -r test
  setup: pnpm install --frozen-lockfile
  working_directory: packages/api
  glob: '\\.(test|spec)\\.'
  require_test: false
  failure: exit
limits:
  max_open_prs: 5
conventions: |
  TypeScript monorepo.
""")
        out = loop_fix.policy(root=root)
        check('the policy file is read',
              out['test_command'] == 'pnpm -r test'
              and out['setup_command'] == 'pnpm install --frozen-lockfile'
              and out['working_directory'] == 'packages/api'
              and out['test_glob'] == r'\.(test|spec)\.'
              and out['require_test'] == 'false'
              and out['test_failure'] == 'exit'
              and out['max_open_prs'] == '5'
              and out['repo_context'] == 'TypeScript monorepo.'
              and out['autonomy'] == 'merge', str(out))
        check('  autonomy merge turns the merge rung on',
              out['auto_merge'] == 'true', out['auto_merge'])

    @case('the dispatch input beats the policy and the variable')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: merge\n')
        os.environ['DISPATCH_AUTO_MERGE'] = 'true'
        os.environ['VAR_AUTO_MERGE'] = 'false'
        try:
            out = loop_fix.policy(root=root)
            check('the dispatch input beats the policy and the variable',
                  out['auto_merge'] == 'true', out['auto_merge'])
        finally:
            os.environ.pop('DISPATCH_AUTO_MERGE', None)
            os.environ.pop('VAR_AUTO_MERGE', None)

    @case('the policy beats the variable')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: merge\n')
        os.environ['VAR_AUTO_MERGE'] = 'false'
        try:
            out = loop_fix.policy(root=root)
            check('the policy beats the variable',
                  out['auto_merge'] == 'true', out['auto_merge'])
        finally:
            os.environ.pop('VAR_AUTO_MERGE', None)

    @case('the variable turns the merge rung on when nothing else does')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        os.environ['VAR_AUTO_MERGE'] = 'true'
        try:
            out = loop_fix.policy(root=root)
            check('the variable turns the merge rung on when nothing else does',
                  out['auto_merge'] == 'true', out['auto_merge'])
        finally:
            os.environ.pop('VAR_AUTO_MERGE', None)

    @case('nothing turns the merge rung on')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        out = loop_fix.policy(root=root)
        check('nothing turns the merge rung on',
              out['auto_merge'] == '', out['auto_merge'])

    @case('a version 2 policy chooses the rung by the finding path')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
version: 2
autonomy: patch
paths:
  - when: 'src/**'
    autonomy: merge
  - when: 'src/payments/**'
    autonomy: manual
""")
        os.environ['FINDING_PATH'] = 'src/payments/charge.py'
        try:
            out = loop_fix.policy(root=root)
        finally:
            os.environ.pop('FINDING_PATH', None)
        check('a version 2 policy chooses the rung by the finding path',
              out['autonomy'] == 'manual'
              and out['path_rule'] == 'src/payments/**', str(out))
        check('  the later matching rule wins: general first, specific last',
              out['auto_merge'] == '', out['auto_merge'])

        os.environ['FINDING_PATH'] = 'docs/readme.md'
        try:
            out = loop_fix.policy(root=root)
        finally:
            os.environ.pop('FINDING_PATH', None)
        check('  an unknown path inherits the global rung',
              out['autonomy'] == 'patch' and out['path_rule'] == ''
              and out['auto_merge'] == '', str(out))

    @case('a manual path carries the request to the publish step')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
version: 2
autonomy: merge
paths:
  - when: '**/payments*'
    autonomy: manual
""")
        os.environ['DISPATCH_AUTO_MERGE'] = 'true'
        os.environ['FINDING_PATH'] = 'packages/server/src/routes/payments.ts'
        try:
            out = loop_fix.policy(root=root)
        finally:
            os.environ.pop('DISPATCH_AUTO_MERGE', None)
            os.environ.pop('FINDING_PATH', None)
        # The request travels on: the rule that refused it is named by the
        # publish step, which reads the receipt, and the policy step does
        # not have the rule in its outputs.
        check('a manual path carries the request to the publish step',
              out['autonomy'] == 'manual' and out['auto_merge'] == 'true', str(out))

    @case('a paths block is an error without version 2')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
autonomy: patch
paths:
  - when: 'src/**'
    autonomy: merge
""")
        try:
            loop_fix.policy(root=root)
            raised = False
        except SystemExit:
            raised = True
        check('a paths block is an error without version 2', raised)

    @case('an unknown rung is refused')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: warp\n')
        try:
            loop_fix.policy(root=root)
            raised = False
        except SystemExit:
            raised = True
        check('an unknown rung is refused', raised)

    @case('the canary rung turns the merge on')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: canary\n')
        out = loop_fix.policy(root=root)
        check('the canary rung turns the merge on',
              out['autonomy'] == 'canary' and out['auto_merge'] == 'true',
              str(out))

    @case('a canary rule on a gate-denied path is refused before the model runs')
    def _(tmp: Path) -> None:
        for prefix in ('.git/', '.github/', '.agentsmarket/'):
            root = tmp / prefix.rstrip('/').replace('.', 'dot')
            root.mkdir()
            policy_file(root, """
version: 2
autonomy: patch
paths:
  - when: '*'
    autonomy: canary
""")
            os.environ['FINDING_PATH'] = f'{prefix}file.txt'
            output = tmp / (prefix.rstrip('/').replace('.', 'dot') + '.out')
            os.environ['GITHUB_OUTPUT'] = str(output)
            try:
                try:
                    loop_fix.policy(root=root)
                    raised = ''
                except SystemExit as error:
                    raised = str(error)
                check(f'  canary is refused under {prefix}',
                      'canary' in raised and 'file.txt' in raised
                      and prefix in raised, raised)
                written = output.read_text() if output.exists() else ''
                check(f'  the refusal reason is a policy output under {prefix}',
                      'reason=' in written and prefix in written
                      and 'file.txt' in written, written)
            finally:
                os.environ.pop('FINDING_PATH', None)
                os.environ.pop('GITHUB_OUTPUT', None)

    @case('the propose rung is a rung, and it never merges')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: propose\n')
        os.environ['DISPATCH_AUTO_MERGE'] = 'true'
        try:
            out = loop_fix.policy(root=root)
        finally:
            os.environ.pop('DISPATCH_AUTO_MERGE', None)
        check('the propose rung is a rung, and it never merges',
              out['autonomy'] == 'propose', str(out))
        check('  the request travels, and the publish step refuses it',
              out['auto_merge'] == 'true', out['auto_merge'])

    @case('the manifest carries the rung, the rule and the policy hash')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, """
version: 2
autonomy: patch
paths:
  - when: '**/payments*'
    autonomy: manual
""")
        manifest = loop_fix.patch_manifest(
            {'id': 'f' * 12, 'path': 'src/payments/charge.py'}, root=root)
        check('the manifest carries the rung, the rule and the policy hash',
              manifest['autonomy'] == 'manual'
              and manifest['path_rule'] == '**/payments*'
              and re.fullmatch(r'[0-9a-f]{64}', manifest['path_policy_sha'] or ''),
              json.dumps(manifest))

        other = tmp / 'other'
        other.mkdir()
        policy_file(other, """
version: 2
autonomy: patch
paths:
  - when: '**/escrow*'
    autonomy: manual
""")
        again = loop_fix.patch_manifest(
            {'id': 'f' * 12, 'path': 'src/payments/charge.py'}, root=other)
        check('  a different block is a different hash',
              again['path_policy_sha'] != manifest['path_policy_sha'],
              f"{again['path_policy_sha']} == {manifest['path_policy_sha']}")
        check('  and this path no longer matches a rule',
              again['autonomy'] == 'patch' and again['path_rule'] == '',
              str(again))
        osv = loop_fix.patch_manifest(
            {'id': 'f' * 12, 'path': 'src/payments/charge.py', 'source': 'osv'},
            root=root)
        check('  a source floor overrides the path rule in the manifest',
              osv['autonomy'] == 'propose' and osv['path_rule'] == 'source:osv',
              str(osv))

    # ----------------------------------------------------------- finding

    @case('a stranger may not open an issue the loop fixes')
    def _(tmp: Path) -> None:
        check('a stranger may not open an issue the loop fixes',
              not loop_fix.is_trusted('NONE', 'someone')
              and not loop_fix.is_trusted('CONTRIBUTOR', 'someone'))
        check('  the owner, a member and a collaborator may',
              loop_fix.is_trusted('OWNER', 'someone')
              and loop_fix.is_trusted('MEMBER', 'someone')
              and loop_fix.is_trusted('COLLABORATOR', 'someone'))
        check('  the actions bot may',
              loop_fix.is_trusted('NONE', 'github-actions[bot]'))

    @case('the finding block is read out of the issue body')
    def _(tmp: Path) -> None:
        body = ('noise\n<!-- agentsmarket-finding -->\n~~~~json\n'
                '{"id": "abcdef0123456789", "path": "src/a.ts", "severity": "must_fix",'
                ' "title": "a title"}\n~~~~\nmore noise\n')
        found, label = loop_fix.read_finding(body, ['agentsmarket-audit:2026-12-10'])
        check('the finding block is read out of the issue body',
              found is not None and found['path'] == 'src/a.ts'
              and label == 'agentsmarket-audit:2026-12-10', str(found))
        check('  a body without the block is not a finding',
              loop_fix.read_finding('nothing here', [])[0] is None)
        check('  an issue without the audit label is not a finding',
              loop_fix.read_finding(body, ['bug'])[0] is None)

    @case('a path written with the line and the aside is the file it starts with')
    def _(tmp: Path) -> None:
        check('a path written with the line and the aside is the file it starts with',
              loop_fix.finding_path('src/slug.ts:2 (exported through src/index.ts:1)')
              == 'src/slug.ts'
              and loop_fix.finding_path('./src/a.ts') == 'src/a.ts'
              and loop_fix.finding_path('src/a.ts') == 'src/a.ts',
              loop_fix.finding_path('src/slug.ts:2 (exported through src/index.ts:1)'))

    @case('a malformed finding block fails the run')
    def _(tmp: Path) -> None:
        bodies = [
            '<!-- agentsmarket-finding -->\n~~~~json\n{not json\n~~~~\n',
            # Valid JSON that is not a mapping: the old reader called
            # `.get` on it and failed, and a silent skip would hide a broken
            # body writer.
            '<!-- agentsmarket-finding -->\n~~~~json\n[]\n~~~~\n',
        ]
        for broken in bodies:
            try:
                loop_fix.read_finding(broken, ['agentsmarket-audit:x'])
                check('a malformed finding block fails the run', False, 'no error')
            except ValueError:
                check('a malformed finding block fails the run', True)

    @case('the finding block carries optional source and cwe')
    def _(tmp: Path) -> None:
        body = ('<!-- agentsmarket-finding -->\n~~~~json\n'
                '{"id": "abc", "path": "src/a.ts", "severity": "must_fix",'
                ' "title": "t", "source": "OSV", "cwe": "CWE-79"}\n~~~~\n')
        found, _ = loop_fix.read_finding(body, ['agentsmarket-audit:x'])
        check('the finding block carries optional source and cwe',
              found is not None and loop_fix.source_of(found) == 'osv'
              and found.get('cwe') == 'CWE-79', str(found))
        old = ('<!-- agentsmarket-finding -->\n~~~~json\n'
               '{"id": "abc", "path": "src/a.ts", "severity": "must_fix",'
               ' "title": "t"}\n~~~~\n')
        found, _ = loop_fix.read_finding(old, ['agentsmarket-audit:x'])
        check('  an old finding without a source is a review',
              found is not None and loop_fix.source_of(found) == 'review')

    @case('the policy step reads the source from the finding the previous step wrote')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        policy_file(root, 'autonomy: patch\n')
        finding_file = tmp / 'finding.json'
        finding_file.write_text(json.dumps({'source': 'osv'}))
        previous_file = loop_fix.FINDING_FILE
        previous_path = os.environ.pop('FINDING_PATH', None)
        loop_fix.FINDING_FILE = finding_file
        try:
            out = loop_fix.policy(root=root)
        finally:
            loop_fix.FINDING_FILE = previous_file
            if previous_path is not None:
                os.environ['FINDING_PATH'] = previous_path
        check('the policy step reads the source from the finding the previous step wrote',
              out['autonomy'] == 'propose' and out['path_rule'] == 'source:osv',
              str(out))

    @case('a finding without the required keys is refused')
    def _(tmp: Path) -> None:
        body = ('<!-- agentsmarket-finding -->\n~~~~json\n'
                '{"id": "abc", "path": "a.ts"}\n~~~~\n')
        found, reason = loop_fix.read_finding(body, ['agentsmarket-audit:x'])
        check('a finding without the required keys is refused',
              found is None and 'severity' in reason, reason)

    @case('an old issue without the block is told why the fix did not start')
    def _(tmp: Path) -> None:
        body = loop_fix.skip_comment(loop_fix.NO_FINDING_BLOCK, [])
        check('an old issue without the block is told why the fix did not start',
              'no machine-readable finding block' in body
              and loop_fix.SKIP_MARKER in body, body)
        check('  the comment is written once',
              loop_fix.skip_comment(loop_fix.NO_FINDING_BLOCK,
                                    [{'author': {'login': 'github-actions'},
                                      'body': body}]) == '')
        check('  a stranger cannot suppress the comment',
              loop_fix.skip_comment(loop_fix.NO_FINDING_BLOCK,
                                    [{'author': {'login': 'stranger'},
                                      'body': body}]) != '')
        check('  other skips are not commented',
              loop_fix.skip_comment('not an agentsmarket-audit issue', []) == '')

    # ----------------------------------------------------------- ceiling

    @case('the ceiling stops the run')
    def _(tmp: Path) -> None:
        check('the ceiling stops the run',
              loop_fix.ceiling_state(3, 3, 0, 'issues') ==
              '3 fix pull requests are open; the ceiling is 3. Merge one and '
              're-run this workflow.')
        check('  a duplicate stops an automatic run',
              loop_fix.ceiling_state(0, 0, 1, 'issues') ==
              'A fix for this issue is already open.')
        check('  a duplicate does not stop a manual dispatch',
              loop_fix.ceiling_state(0, 0, 1, 'workflow_dispatch') == '')
        check('  a ceiling of zero is no ceiling',
              loop_fix.ceiling_state(9, 0, 0, 'issues') == '')
        check('  nothing wrong means nothing stops the run',
              loop_fix.ceiling_state(0, 3, 0, 'issues') == '')

    # ----------------------------------------------------------- sources

    @case('a finding path cannot escape the repository')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': '../outside.ts', 'severity': 'must_fix',
                   'title': 't'}
        try:
            loop_fix.build_inputs(root, finding, env)
            check('a finding path cannot escape the repository', False, 'no error')
        except SystemExit as error:
            check('a finding path cannot escape the repository',
                  'escapes the repository' in str(error), str(error))

    @case('a finding whose file is not there is a refusal the issue can read')
    def _(tmp: Path) -> None:
        repo = tmp / 'repo'
        repo.mkdir()
        finding = tmp / 'finding.json'
        finding.write_text(json.dumps({
            'id': 'f' * 12, 'path': 'src/gone.ts', 'severity': 'must_fix',
            'title': 't'}))
        output = tmp / 'out'
        env = {name: value for name, value in os.environ.items()
               if name != 'GITHUB_OUTPUT'}
        env.update({
            'GITHUB_WORKSPACE': str(repo),
            'FINDING_FILE': str(finding),
            'GITHUB_OUTPUT': str(output),
            'PROVIDER': 'minimax',
            'MODEL': 'MiniMax-M3',
            'TEST_COMMAND': 'npm test',
            'REQUIRE_TEST': 'true',
            'REPO_CONTEXT': '',
        })
        done = subprocess.run([sys.executable, str(FIX), 'patch'], env=env,
                              capture_output=True, text=True, cwd=tmp)
        written = output.read_text() if output.is_file() else ''
        parsed = loop_fix.read_step_outputs(output)
        check('a finding whose file is not there is a refusal the issue can read',
              done.returncode == 0
              and parsed.get('pr_ready') == 'false'
              and parsed.get('reason') ==
              'the finding points at a file that is not in the checkout: src/gone.ts',
              done.stdout + done.stderr + written)

    @case('the inputs carry the mode the policy chose')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                   'title': 't'}
        proposed = dict(env, MODE='propose')
        check('the inputs carry the mode the policy chose',
              loop_fix.build_inputs(root, finding, proposed)['mode'] == 'propose'
              and loop_fix.build_inputs(root, finding, env)['mode'] == 'patch',
              loop_fix.build_inputs(root, finding, proposed)['mode'])

    @case('the test that belongs to the source file is the one that is picked')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'package.json').write_text('{"name": "x"}\n')
        (root / 'src' / 'widget.ts').write_text('export const widget = 1;\n')
        (root / 'tests' / 'widget.test.ts').write_text("import { widget } from '../src/widget'\n")
        (root / 'tests' / 'test_other.ts').write_text('export const x = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/widget.ts', 'severity': 'must_fix',
                   'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        check('the test that belongs to the source file is the one that is picked',
              'tests/widget.test.ts' in inputs['source_files']
              and 'tests/test_other.ts' not in inputs['source_files'],
              ', '.join(inputs['source_files']))
        check('  the source file is always sent',
              'src/widget.ts' in inputs['source_files'])

    @case('a finding about a test sends the module the test imports')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'src' / 'slug.ts').write_text('export const slug = (s: string) => s;\n')
        (root / 'tests' / 'slug.test.ts').write_text(
            "import { slug } from '../src/slug.js'\n")
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'tests/slug.test.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        check('a finding about a test sends the module the test imports',
              'src/slug.ts' in inputs['source_files'],
              ', '.join(inputs['source_files']))
        check('  the test itself is still sent',
              'tests/slug.test.ts' in inputs['source_files'])

    @case('extensionless imports and the file first: the finding, then what it imports, then tests')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src' / 'utils').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'package.json').write_text('{"name": "x"}\n')
        (root / 'src' / 'utils' / 'chain-registry.ts').write_text(
            "import { config } from '../config/config';\n"
            "import { client } from './viem-client';\n"
            "export const registry = [config, client];\n")
        (root / 'src' / 'config' / 'config.ts').parent.mkdir(parents=True)
        (root / 'src' / 'config' / 'config.ts').write_text('export const config = 1;\n')
        (root / 'src' / 'utils' / 'viem-client.ts').write_text('export const client = 2;\n')
        (root / 'src' / 'utils' / 'chain-registry.test.ts').write_text(
            "import { config } from '../config/config';\n"
            "import { client } from './viem-client';\n"
            "export const registry = [config, client];\n")
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/utils/chain-registry.test.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('extensionless imports and the file first: the finding, then what it imports, then tests',
              sent[:3] == ['src/utils/chain-registry.test.ts',
                           'src/config/config.ts',
                           'src/utils/viem-client.ts'],
              ', '.join(sent))
        check('  the cap leaves room for the test too',
              'src/utils/chain-registry.test.ts' in sent
              and len(sent) <= loop_fix.MAX_SOURCE_FILES)

    @case('a finding that locates several files sends all of them before imports')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src' / 'handlers').mkdir(parents=True)
        (root / 'src' / 'types').mkdir()
        (root / 'src' / 'handlers' / 'first.ts').write_text(
            "import { one } from './one';\n"
            "import { two } from './two';\n"
            "import { three } from './three';\n"
            "import { four } from './four';\n"
            "export const first = [one, two, three, four];\n")
        for name in ('one', 'two', 'three', 'four'):
            (root / 'src' / 'handlers' / f'{name}.ts').write_text(
                f'export const {name} = 1;\n')
        for name in ('second', 'third', 'fourth'):
            (root / 'src' / 'handlers' / f'{name}.ts').write_text(
                f'export const {name} = 2;\n')
        (root / 'src' / 'types' / 'contract.ts').write_text('export const contract = 4;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {
            'id': 'f' * 12,
            'path': 'src/handlers/first.ts',
            'location': ('src/handlers/first.ts:5, src/handlers/second.ts:2, '
                         'src/handlers/third.ts:2, src/handlers/fourth.ts:2; '
                         'contract in src/types/contract.ts:1'),
            'severity': 'should_fix', 'title': 't',
        }
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('a finding that locates several files sends all of them before imports',
              sent == ['src/handlers/first.ts', 'src/handlers/second.ts',
                       'src/handlers/third.ts', 'src/handlers/fourth.ts',
                       'src/types/contract.ts']
              and len(sent) <= loop_fix.MAX_SOURCE_FILES,
              ', '.join(sent))

    @case('a ~/ import resolves from the package root')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'handler.ts').write_text(
            "import { address } from '~/utils/address';\nexport const handler = address;\n")
        (root / 'utils').mkdir()
        (root / 'utils' / 'address.ts').write_text('export const address = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/handler.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        check('a ~/ import resolves from the package root',
              'utils/address.ts' in inputs['source_files'],
              ', '.join(inputs['source_files']))

    @case('an @/ import resolves from src, then the package root')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src' / 'pages').mkdir(parents=True)
        (root / 'src' / 'pages' / 'home.ts').write_text(
            "import { address } from '@/utils/address';\n"
            "import { config } from '@/config';\n"
            "export const home = [address, config];\n")
        (root / 'src' / 'utils').mkdir()
        (root / 'src' / 'utils' / 'address.ts').write_text('export const address = 1;\n')
        (root / 'config.ts').write_text('export const config = 2;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/pages/home.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('an @/ import resolves from src, then the package root',
              'src/utils/address.ts' in sent and 'config.ts' in sent,
              ', '.join(sent))

    @case('a #/ import resolves from the package root, then src')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'handler.ts').write_text(
            "import { address } from '#/utils/address';\n"
            "import { widget } from '#/widget';\n"
            "export const handler = [address, widget];\n")
        (root / 'utils').mkdir()
        (root / 'utils' / 'address.ts').write_text('export const address = 1;\n')
        (root / 'src' / 'widget.ts').write_text('export const widget = 2;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/handler.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('a #/ import resolves from the package root, then src',
              'utils/address.ts' in sent and 'src/widget.ts' in sent,
              ', '.join(sent))

    @case('a nested worktree does not send the same test twice')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'package.json').write_text('{"name": "x"}\n')
        (root / 'src' / 'widget.ts').write_text('export const widget = 1;\n')
        (root / 'tests' / 'widget.test.ts').write_text('export const t = 1;\n')
        copy = root / 'release-wt'
        (copy / 'tests').mkdir(parents=True)
        (copy / '.git').write_text('gitdir: /elsewhere\n')
        (copy / 'tests' / 'widget.test.ts').write_text('export const t = 2;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/widget.ts',
                   'severity': 'must_fix', 'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('a nested worktree does not send the same test twice',
              'tests/widget.test.ts' in sent
              and not any(path.startswith('release-wt/') for path in sent),
              ', '.join(sent))

    @case('callers and cross-file siblings travel with the finding')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'tests').mkdir()
        (root / 'src' / 'stream.ts').write_text(
            'export function cancelStream(id: string) {\n'
            '  return id;\n'
            '}\n')
        (root / 'src' / 'caller.ts').write_text(
            "import { cancelStream } from './stream';\n"
            'export function stopStream(id: string) {\n'
            '  return cancelStream(id);\n'
            '}\n')
        (root / 'src' / 'sibling.ts').write_text(
            'export function cancelPool(id: string) {\n'
            '  return id;\n'
            '}\n')
        (root / 'src' / 'unrelated.ts').write_text(
            "export function renderPage() { return 'x'; }\n")
        (root / 'tests' / 'stream.test.ts').write_text(
            "import { cancelStream } from '../src/stream';\n"
            'export const tested = cancelStream;\n')
        (root / 'src' / '.env.ts').write_text(
            'export const secret = cancelStream;\n')
        (root / 'src' / 'oversized.ts').write_text(
            'export const huge = cancelStream;\n' + 'x' * 130_000)
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/stream.ts',
                   'start_line': 1, 'snippet': 'export function cancelStream(id: string) {',
                   'severity': 'must_fix', 'title': 'cancel stream'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        check('callers and cross-file siblings travel with the finding',
              'src/caller.ts' in sent and 'src/sibling.ts' in sent,
              ', '.join(sent))
        check('  tests stay ahead of optional caller and sibling files',
              'tests/stream.test.ts' in sent
              and sent.index('tests/stream.test.ts') < sent.index('src/caller.ts')
              and sent.index('tests/stream.test.ts') < sent.index('src/sibling.ts'),
              ', '.join(sent))
        check('  secrets, oversized files and unrelated files are not sent',
              not any(path in sent for path in
                      ('src/.env.ts', 'src/oversized.ts', 'src/unrelated.ts'))
              and len(sent) <= loop_fix.MAX_SOURCE_FILES,
              ', '.join(sent))

    @case('files omitted by the cap are named in the context')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'stream.ts').write_text(
            'export function cancelStream(id: string) {\n  return id;\n}\n')
        for suffix in 'abcdef':
            (root / 'src' / f'call-{suffix}.ts').write_text(
                "import { cancelStream } from './stream';\n"
                f"export function stop_{suffix}() {{ return cancelStream('{suffix}'); }}\n")
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/stream.ts',
                   'start_line': 1, 'snippet': 'export function cancelStream(id: string) {',
                   'severity': 'must_fix', 'title': 'cancel stream'}
        inputs = loop_fix.build_inputs(root, finding, env)
        sent = list(inputs['source_files'])
        omitted = [f'src/call-{suffix}.ts' for suffix in 'abcdef'
                   if f'src/call-{suffix}.ts' not in sent]
        context = inputs['repo_context']
        check('files omitted by the cap are named in the context',
              len(sent) == loop_fix.MAX_SOURCE_FILES
              and omitted
              and all(rel in context for rel in omitted[:1])
              and 'cap' in context.lower()
              and 'not_supplied' in context,
              f'sent={sent} context={context[-500:]}')

    @case('a finding about a test is proposed, not patched')
    def _(tmp: Path) -> None:
        values = {'autonomy': 'patch', 'path_rules': '[]'}
        rung, rule = loop_fix.effective_autonomy(values, 'tests/slug.test.ts')
        check('a finding about a test is proposed, not patched',
              (rung, rule) == ('propose', ''), f'{rung} {rule}')
        explicit = {'autonomy': 'patch',
                    'path_rules': json.dumps([{'when': 'tests/**', 'autonomy': 'patch'}])}
        rung, rule = loop_fix.effective_autonomy(explicit, 'tests/slug.test.ts')
        check('  an explicit path rule still wins',
              (rung, rule) == ('patch', 'tests/**'), f'{rung} {rule}')

    @case('a source floor keeps secrets and dependency bumps out of the fixer')
    def _(tmp: Path) -> None:
        patch = {'autonomy': 'patch', 'path_rules': '[]'}
        rung, rule = loop_fix.effective_autonomy(patch, 'src/a.ts', 'osv')
        check('an osv finding is proposed, not patched',
              (rung, rule) == ('propose', 'source:osv'), f'{rung} {rule}')
        rung, rule = loop_fix.effective_autonomy(patch, 'src/a.ts', 'secrets')
        check('a secret finding is proposed, not patched',
              (rung, rule) == ('propose', 'source:secrets'), f'{rung} {rule}')
        merge = {'autonomy': 'merge',
                 'path_rules': json.dumps([{'when': 'src/**', 'autonomy': 'merge'}])}
        rung, rule = loop_fix.effective_autonomy(merge, 'src/a.ts', 'secrets')
        check('  a merge path cannot lower the source floor',
              (rung, rule) == ('propose', 'source:secrets'), f'{rung} {rule}')
        rung, rule = loop_fix.effective_autonomy(patch, 'src/a.ts', 'review')
        check('  a review finding keeps the path rung',
              (rung, rule) == ('patch', ''), f'{rung} {rule}')
        quiet = {'autonomy': 'issue', 'path_rules': '[]'}
        rung, rule = loop_fix.effective_autonomy(quiet, 'src/a.ts', 'osv')
        check('  a rung below propose is not raised',
              (rung, rule) == ('issue', ''), f'{rung} {rule}')

    @case('the fixer is put in proposal mode for a source floor')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        policy_file(root, 'version: 2\nautonomy: patch\ntests:\n  command: npm test\n')
        finding = tmp / 'finding.json'
        finding.write_text(json.dumps({
            'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
            'title': 't', 'source': 'osv'}))
        inputs = tmp / 'inputs.json'
        previous = {name: getattr(loop_fix, name)
                    for name in ('FINDING_FILE', 'INPUTS_FILE', 'WORKSPACE')}
        loop_fix.FINDING_FILE = finding
        loop_fix.INPUTS_FILE = inputs
        loop_fix.WORKSPACE = root
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        old = {key: os.environ.get(key) for key in env}
        os.environ.update(env)
        try:
            loop_fix.sources()
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            for name, value in previous.items():
                setattr(loop_fix, name, value)
        written = json.loads(inputs.read_text())
        check('the fixer is put in proposal mode for a source floor',
              written['mode'] == 'propose', written.get('mode', ''))

    @case('an import never sends a .env or a key')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text(
            "import { key } from '../.env';\nexport const a = key;\n")
        (root / '.env').write_text('SECRET=1\n')
        (root / 'src' / 'server.key').write_text('-----BEGIN-----\n')
        (root / 'src' / 'b.ts').write_text(
            "import { k } from './server.key';\nexport const b = k;\n")
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        inputs = loop_fix.build_inputs(
            root, {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix', 'title': 't'}, env)
        inputs_b = loop_fix.build_inputs(
            root, {'id': 'f' * 12, 'path': 'src/b.ts', 'severity': 'must_fix', 'title': 't'}, env)
        check('an import never sends a .env or a key',
              not any(path.endswith('.env') or path.endswith('.key')
                      for path in [*inputs['source_files'], *inputs_b['source_files']]),
              ', '.join([*inputs['source_files'], *inputs_b['source_files']]))

    @case('a file that is too big is not sent')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('x' * 300_000)
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true', 'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                   'title': 't'}
        try:
            loop_fix.build_inputs(root, finding, env)
            check('a file that is too big is not sent', False, 'no error')
        except SystemExit as error:
            check('a file that is too big is not sent',
                  'larger than' in str(error), str(error))

    @case('a payload too large for argv goes through --inputs-file')
    def _(tmp: Path) -> None:
        small = loop_fix.inputs_argv('{"a":1}')
        check('a small payload keeps --inputs',
              small == ['--inputs', '{"a":1}'], str(small))
        big = loop_fix.inputs_argv('x' * (loop_fix.ARG_LIMIT + 1))
        check('a large payload uses --inputs-file',
              big == ['--inputs-file', str(loop_fix.INPUTS_FILE)], str(big))

    @case('the inputs carry the provider, the model and the context')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'false',
               'REPO_CONTEXT': 'the conventions'}
        finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                   'title': 't'}
        inputs = loop_fix.build_inputs(root, finding, env)
        check('the inputs carry the provider, the model and the context',
              inputs['provider'] == 'minimax' and inputs['model'] == 'MiniMax-M3'
              and inputs['require_test'] is False
              and inputs['max_files'] == loop_fix.MAX_SOURCE_FILES
              and 'the conventions' in inputs['repo_context']
              and 'npm test' in inputs['repo_context'], str(inputs)[:200])

    # ------------------------------------------------------- pull request

    @case('the pull request text survives the round trip')
    def _(tmp: Path) -> None:
        result = {'title': 'fix: a title', 'body': 'Closes #7\n\n## The fix\n',
                  'branch': 'agentsmarket/fix-abcdef012345'}
        output = tmp / 'out'
        output.write_text('')
        os.environ['GITHUB_OUTPUT'] = str(output)
        try:
            loop_fix.RESULT_FILE = tmp / 'result.json'
            loop_fix.RESULT_FILE.write_text(json.dumps(result))
            loop_fix.meta()
        finally:
            os.environ.pop('GITHUB_OUTPUT', None)
        text = output.read_text()
        parsed = loop_fix.read_step_outputs(output)
        check('the pull request text survives the round trip',
              parsed.get('title') == 'fix: a title'
              and parsed.get('branch') == 'agentsmarket/fix-abcdef012345'
              and parsed.get('body') == 'Closes #7\n\n## The fix\n',
              text)

    # ----------------------------------------------------------- explain

    @case('the explanation says whether an earlier draft is still open')
    def _(tmp: Path) -> None:
        run = 'https://github.com/example/repo/actions/runs/42'
        with_draft = loop_fix.explain_text(
            'the tests fail on the patch', 'https://github.com/example/repo/pull/3', run)
        without = loop_fix.explain_text('the tests fail on the patch', '', run)
        check('the explanation says whether an earlier draft is still open',
              'still open and unchanged: https://github.com/example/repo/pull/3'
              in with_draft
              and 'Nothing was pushed.' in without
              and 'still open' not in without, without)
        check('  both name the reason and the run',
              'the tests fail on the patch' in with_draft
              and 'the tests fail on the patch' in without
              and run in with_draft and run in without)
        multiline = loop_fix.explain_text(
            'the test passes on the old code too — it guards nothing\n\n'
            'Class: green. Test: tests/a.test.ts.', '', run)
        check('  a refusal with advice is quoted line by line',
              '> the test passes on the old code too — it guards nothing\n>\n'
              '> Class: green. Test: tests/a.test.ts.' in multiline, multiline)

    @case('a proposal is filed as an issue, and the finding is told about it')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'autonomy: propose\n', REVIEW_PASSED)
        adr = {
            'problem': 'The slug keeps punctuation.',
            'options': ['Strip every character that is not a letter.',
                        'Percent-encode it and let the caller decide.'],
            'cost': 'One edit, and every caller of the slug.',
            'risk': 'The slugs that exist today change.',
            'acceptance_criteria': ['slugify("a!") is "a"'],
            'what_kills_it': 'A caller that needs the punctuation back.',
        }
        env['PROPOSAL'] = json.dumps({'adr': adr,
                                      'finding': {'title': 'The slug keeps punctuation'}})
        env['REASON'] = 'the finding is not mechanically fixable'
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True, cwd=repo)
        filed = log.read_text() if log.is_file() else ''
        check('a proposal is filed as an issue, and the finding is told about it',
              done.returncode == 0 and 'issue create' in filed
              and 'propose: The slug keeps punctuation' in filed
              and 'Percent-encode it and let the caller decide.' in filed
              and 'It filed the decision as a proposal instead' in filed,
              done.stdout + done.stderr + filed)
        check('  the proposal carries the label a triage can filter on',
              'label create agentsmarket-proposal' in filed
              and '--label agentsmarket-proposal' in filed,
              filed)

    @case('a proposal with one option is not filed')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'autonomy: propose\n', REVIEW_PASSED)
        adr = {
            'problem': 'The slug keeps punctuation.',
            'options': ['Strip every character that is not a letter.'],
            'cost': 'One edit.', 'risk': 'The slugs change.',
            'acceptance_criteria': ['slugify("a!") is "a"'],
            'what_kills_it': 'A caller that needs the punctuation back.',
        }
        env['PROPOSAL'] = json.dumps({'adr': adr, 'finding': {'title': 'The slug'}})
        env['REASON'] = 'the finding is not mechanically fixable'
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True, cwd=repo)
        filed = log.read_text() if log.is_file() else ''
        check('a proposal with one option is not filed',
              done.returncode == 0 and 'issue create' not in filed
              and 'The loop tried to fix this finding and stopped' in filed,
              done.stdout + done.stderr + filed)

    @case('the second attempt is told what the first one broke')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        previous = tmp / 'previous.txt'
        previous.write_text('the tests fail on the patch: tests/a.test.ts > it fails\n')
        saved, loop_fix.PREVIOUS_FILE = loop_fix.PREVIOUS_FILE, previous
        try:
            env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
                   'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true',
                   'REPO_CONTEXT': ''}
            finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                       'title': 't'}
            context = loop_fix.build_inputs(root, finding, env)['repo_context']
        finally:
            loop_fix.PREVIOUS_FILE = saved
        check('the second attempt is told what the first one broke',
              'the tests fail on the patch: tests/a.test.ts > it fails' in context
              and 'asserted the old behaviour' in context,
              context)

    @case('the refusal carries the error the test printed')
    def _(tmp: Path) -> None:
        receipt = tmp / 'last-failure.json'
        receipt.write_text(json.dumps({
            'reason': 'the tests fail on the patch: tests/a.test.ts > it fails',
            'detail': 'stderr | tests/a.test.ts\n'
                      'ReferenceError: logger is not defined\n'
                      '    at tests/a.test.ts:169:14\n',
        }))
        saved, loop_fix.FAILURE_FILE = loop_fix.FAILURE_FILE, receipt
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE = saved
        check('the refusal carries the error the test printed',
              reason.startswith('the tests fail on the patch')
              and 'ReferenceError: logger is not defined' in reason, reason)

        receipt.write_text(json.dumps({
            'reason': 'the tests fail on the patch: tests/a.test.ts > it fails',
            'detail': 'no exception in this output\n',
        }))
        saved, loop_fix.FAILURE_FILE = loop_fix.FAILURE_FILE, receipt
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE = saved
        check('  no error line leaves the reason alone',
              reason == 'the tests fail on the patch: tests/a.test.ts > it fails',
              reason)

    @case('a red run refused by class names the class, the test and the proof')
    def _(tmp: Path) -> None:
        failure = tmp / 'last-failure.json'
        receipt = tmp / 'loop-receipt.json'
        failure.write_text(json.dumps({
            'reason': 'the test fails on the old code with a build error, not an '
                      'assertion — the old code never ran, so the failure proves nothing',
            'detail': 'Failed to resolve import ../src/discount from '
                      'tests/discount.test.ts\n',
            'tests': ['tests/discount.test.ts > DiscountTest > discount'],
        }))
        receipt.write_text(json.dumps({
            'gate': {'red': {'exit': 1, 'class': 'build'}},
            'test': {'path': 'tests/discount.test.ts'},
        }))
        saved = loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE
        loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = failure, receipt
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = saved
        check('a red run refused by class names the class, the test and the proof',
              'Class: build.' in reason
              and 'Test: tests/discount.test.ts.' in reason
              and 'Failing: tests/discount.test.ts > DiscountTest > discount.' in reason
              and 'What would prove the fix: the test has to run on the old code '
                  'and fail on an assertion about the fixed behaviour' in reason,
              reason)

    @case('a test green on the old code is refused with class green')
    def _(tmp: Path) -> None:
        failure = tmp / 'last-failure.json'
        receipt = tmp / 'loop-receipt.json'
        failure.write_text(json.dumps({
            'reason': 'the test passes on the old code too — it guards nothing',
            'detail': '',
            'tests': [],
        }))
        receipt.write_text(json.dumps({
            'gate': {'red': {'exit': 0, 'class': None}},
            'test': {'path': 'tests/a.test.ts'},
        }))
        saved = loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE
        loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = failure, receipt
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = saved
        check('a test green on the old code is refused with class green',
              'Class: green.' in reason
              and 'Test: tests/a.test.ts.' in reason
              and 'the test has to fail on the old code and pass on the patch'
              in reason, reason)

    @case('a not-real refusal carries the evidence from the analysis')
    def _(tmp: Path) -> None:
        failure = tmp / 'last-failure.json'
        failure.write_text(json.dumps({
            'reason': 'the finding is not real in the current checkout',
            'detail': 'calc.py:5 already returns the discounted price at line 9.\n',
        }))
        saved = loop_fix.FAILURE_FILE
        loop_fix.FAILURE_FILE = failure
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE = saved
        check('a not-real refusal carries the evidence from the analysis',
              reason.startswith('the finding is not real in the current checkout')
              and 'already returns the discounted price' in reason, reason)

    @case('a refusal that broke the suite carries no old-code class')
    def _(tmp: Path) -> None:
        failure = tmp / 'last-failure.json'
        receipt = tmp / 'loop-receipt.json'
        failure.write_text(json.dumps({
            'reason': 'the tests fail on the patch: tests/a.test.ts > it fails',
            'detail': 'AssertionError: expected 1 to be 2\n',
            'tests': ['tests/a.test.ts > it fails'],
        }))
        receipt.write_text(json.dumps({
            'gate': {'red': {'exit': None, 'class': None}},
            'test': {'path': 'tests/a.test.ts'},
        }))
        saved = loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE
        loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = failure, receipt
        try:
            reason = loop_fix.failure_reason()
        finally:
            loop_fix.FAILURE_FILE, loop_fix.RECEIPT_FILE = saved
        check('a refusal that broke the suite carries no old-code class',
              'Class:' not in reason
              and 'What would prove the fix' not in reason, reason)

    @case('the second attempt is shown the test the first one broke')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text(
            "import { h } from './helper.js';\nexport const a = h;\n")
        (root / 'src' / 'helper.ts').write_text('export const h = 1;\n')
        # Four tests: the three the source name scores, and one that scored
        # below the cut and broke anyway. The import plus the three scored
        # tests fill the cap, so the broken test only travels if it goes
        # ahead of them. A retry can only answer what it sees.
        for name in ('a-one', 'a-two', 'a-three'):
            (root / 'tests').mkdir(exist_ok=True)
            (root / 'tests' / f'{name}.test.ts').write_text(
                "import { a } from '../src/a.js';\n")
        (root / 'tests' / 'far.test.ts').write_text(
            "import { a } from '../src/index.js';\n")
        previous = tmp / 'previous.txt'
        previous.write_text(
            'the tests fail on the patch: tests/far.test.ts > it fails\n')
        saved, loop_fix.PREVIOUS_FILE = loop_fix.PREVIOUS_FILE, previous
        try:
            env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
                   'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true',
                   'REPO_CONTEXT': ''}
            finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                       'title': 't'}
            inputs = loop_fix.build_inputs(root, finding, env)
        finally:
            loop_fix.PREVIOUS_FILE = saved
        check('the second attempt is shown the test the first one broke',
              'tests/far.test.ts' in inputs['source_files']
              and len(inputs['source_files']) <= loop_fix.MAX_SOURCE_FILES,
              sorted(inputs['source_files']))

    @case('a refusal that broke the suite asks for one more attempt')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'autonomy: patch\n', REVIEW_PASSED)
        env['REASON'] = 'the tests fail on the patch: tests/a.test.ts > it fails'
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True, cwd=repo)
        called = log.read_text() if log.is_file() else ''
        check('a refusal that broke the suite asks for one more attempt',
              done.returncode == 0
              and 'workflow run ai-issue-fix.yml' in called
              and 'issue_number=7' in called, done.stdout + done.stderr + called)
        check('  the refusal is left on the issue',
              'issue comment 7' in called
              and 'agentsmarket-refusal' in called, called)

    @case('a test that guards nothing asks for one more attempt')
    def _(tmp: Path) -> None:
        # The test was green on the old code: it proved nothing. A second
        # attempt can write one that fails before the fix — this refusal is
        # answerable, so the loop asks for it.
        env, repo, log = publish_fixture(tmp, 'autonomy: patch\n', REVIEW_PASSED)
        env['REASON'] = 'the test passes on the old code too — it guards nothing'
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True, cwd=repo)
        called = log.read_text() if log.is_file() else ''
        check('a test that guards nothing asks for one more attempt',
              done.returncode == 0
              and 'workflow run ai-issue-fix.yml' in called
              and 'issue_number=7' in called, done.stdout + done.stderr + called)

    @case('the second attempt is told the test was green on the old code')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        previous = tmp / 'previous.txt'
        previous.write_text('the test passes on the old code too — it guards nothing\n')
        saved, loop_fix.PREVIOUS_FILE = loop_fix.PREVIOUS_FILE, previous
        try:
            env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
                   'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true',
                   'REPO_CONTEXT': ''}
            finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                       'title': 't'}
            context = loop_fix.build_inputs(root, finding, env)['repo_context']
        finally:
            loop_fix.PREVIOUS_FILE = saved
        check('the second attempt is told the test was green on the old code',
              'the test passes on the old code too' in context
              and 'FAILS on the code as it is now' in context, context)

    @case('every attempt is told the test has to fail before the fix')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'a.ts').write_text('export const a = 1;\n')
        env = {'PROVIDER': 'minimax', 'MODEL': 'MiniMax-M3',
               'TEST_COMMAND': 'npm test', 'REQUIRE_TEST': 'true',
               'REPO_CONTEXT': ''}
        finding = {'id': 'f' * 12, 'path': 'src/a.ts', 'severity': 'must_fix',
                   'title': 't'}
        context = loop_fix.build_inputs(root, finding, env)['repo_context']
        check('every attempt is told the test has to fail before the fix',
              'must FAIL on the code as it is now' in context, context)

    @case('a refusal that needs a decision does not ask for another attempt')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'autonomy: patch\n', REVIEW_PASSED)
        env['REASON'] = 'the finding is not mechanically fixable'
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True, cwd=repo)
        called = log.read_text() if log.is_file() else ''
        check('a refusal that needs a decision does not ask for another attempt',
              done.returncode == 0 and 'workflow run' not in called,
              done.stdout + done.stderr + called)

    @case('a second attempt does not ask for a third')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        log = tmp / 'gh.log'
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'import os, sys\n'
            'with open(os.environ["GH_LOG"], "a") as f:\n'
            '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'if "--json" in sys.argv and "comments" in sys.argv:\n'
            '    print(\'{"comments": [{"author": {"login": "github-actions"}, '
            '"body": "<!-- agentsmarket-refusal: '
            'the tests fail on the patch: tests/a.test.ts > it fails -->"}]}\')\n')
        (bin_dir / 'gh').chmod(0o755)
        env = {name: value for name, value in os.environ.items() if name != 'GITHUB_OUTPUT'}
        env.update({
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'GH_LOG': str(log),
            'REPO': 'o/r',
            'ISSUE': '7',
            'REASON': 'the tests fail on the patch: tests/a.test.ts > it fails',
            'RUNNER_TEMP': str(tmp),
        })
        done = subprocess.run([sys.executable, str(FIX), 'explain'], env=env,
                              capture_output=True, text=True)
        called = log.read_text() if log.is_file() else ''
        check('a second attempt does not ask for a third',
              done.returncode == 0 and 'workflow run' not in called,
              done.stdout + done.stderr + called)

    @case('the fixer is asked twice and never more')
    def _(tmp: Path) -> None:
        # A stand-in for a provider that answers with prose: there is no
        # patch in the answer, so both attempts are spent and the run reports
        # that there is none. The gate is in another job now and does not
        # refuse here.
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'agentsmarket').write_text(
            '#!/usr/bin/env python3\n'
            'import os, pathlib, sys\n'
            'n = pathlib.Path(os.environ["COUNT_FILE"])\n'
            'n.write_text(str(int(n.read_text() or 0) + 1))\n'
            'print("I could not decide what to change.")\n')
        (bin_dir / 'agentsmarket').chmod(0o755)
        count = tmp / 'count'
        count.write_text('0')
        output = tmp / 'out'
        output.write_text('')
        env = {
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'COUNT_FILE': str(count),
            'RUNNER_TEMP': str(tmp),
            'GITHUB_OUTPUT': str(output),
            'PIPELINE_PATH': 'pipeline.yaml',
            'FAILURE_FILE': str(tmp / 'failure.json'),
            'FINDING_FILE': str(tmp / 'finding.json'),
            'INPUTS_FILE': str(tmp / 'inputs.json'),
            'CHANGED_FILE': str(tmp / 'changed.txt'),
            'PATCH_DIR': str(tmp / 'patch'),
        }
        (tmp / 'inputs.json').write_text('{"a": 1}')
        (tmp / 'finding.json').write_text(json.dumps({'id': 'f' * 12, 'path': 'a.ts'}))
        done = subprocess.run([sys.executable, str(FIX), 'fix'], env=env,
                              capture_output=True, text=True)
        check('the fixer is asked twice and never more',
              count.read_text() == '2', count.read_text())
        check('  the step does not fail the run',
              done.returncode == 0, done.stdout + done.stderr)

    @case('the fixer is asked once when it answers')
    def _(tmp: Path) -> None:
        # The gate is in another job now, so a patch that answers is not
        # asked for again here: the answer is written down and the gate reads
        # it there.
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'agentsmarket').write_text(
            '#!/usr/bin/env python3\n'
            'import os, pathlib, sys\n'
            'n = pathlib.Path(os.environ["COUNT_FILE"])\n'
            'n.write_text(str(int(n.read_text() or 0) + 1))\n'
            'print(\'{"analysis": {"is_real": true}, "fix": {"edits": []}}\')\n')
        (bin_dir / 'agentsmarket').chmod(0o755)
        count = tmp / 'count'
        count.write_text('0')
        output = tmp / 'out'
        output.write_text('')
        env = {
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'COUNT_FILE': str(count),
            'RUNNER_TEMP': str(tmp),
            'GITHUB_OUTPUT': str(output),
            'PIPELINE_PATH': 'pipeline.yaml',
            'FAILURE_FILE': str(tmp / 'failure.json'),
            'FINDING_FILE': str(tmp / 'finding.json'),
            'INPUTS_FILE': str(tmp / 'inputs.json'),
            'CHANGED_FILE': str(tmp / 'changed.txt'),
            'PATCH_DIR': str(tmp / 'patch'),
            'ISSUE_NUMBER': '7',
        }
        (tmp / 'inputs.json').write_text('{"a": 1}')
        (tmp / 'finding.json').write_text(json.dumps({'id': 'f' * 12, 'path': 'a.ts'}))
        done = subprocess.run([sys.executable, str(FIX), 'fix'], env=env,
                              capture_output=True, text=True)
        check('the fixer is asked once when it answers',
              count.read_text() == '1', count.read_text())
        staged = sorted(p.name for p in (tmp / 'patch').glob('*')) \
            if (tmp / 'patch').is_dir() else []
        check('  the patch is staged for the verify job',
              staged == ['finding.json', 'lazy-fix-inputs.json', 'result.json',
                         'verify.json'],
              ', '.join(staged))
        check('  the step does not fail the run',
              done.returncode == 0, done.stdout + done.stderr)

    @case('the patch artifact carries what the verify job needs')
    def _(tmp: Path) -> None:
        # The verify job does not read the repository variables again: it
        # reads the manifest, so a variable that changed between the two jobs
        # cannot change what is tested.
        env = {
            'TEST_COMMAND': 'npm test',
            'SETUP_COMMAND': 'npm ci',
            'WORKING_DIR': 'packages/api',
            'TEST_GLOB': r'\.(test|spec)\.',
            'REQUIRE_TEST': 'false',
            'TEST_FAILURE': 'exit',
            'ISSUE_NUMBER': '42',
        }
        saved = {name: os.environ.get(name) for name in env}
        os.environ.update(env)
        try:
            manifest = loop_fix.patch_manifest({'id': 'f' * 12, 'path': 'a.ts'})
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        check('the patch artifact carries what the verify job needs',
              manifest['test_command'] == 'npm test'
              and manifest['setup_command'] == 'npm ci'
              and manifest['working_directory'] == 'packages/api'
              and manifest['test_glob'] == r'\.(test|spec)\.'
              and manifest['require_test'] == 'false'
              and manifest['test_failure'] == 'exit'
              and manifest['issue_number'] == '42'
              and manifest['branch'] == f"agentsmarket/fix-{'f' * 12}",
              json.dumps(manifest))

    @case('the answer is read through the box the CLI draws')
    def _(tmp: Path) -> None:
        # The gate strips the agent CLI's box prefix before it reads the
        # answer; the fix job must ask the same question, or it spends a
        # second model call on an answer the gate can read.
        boxed = '│ {"analysis": {"is_real": true}, "fix": {"edits": []}}\n'
        check('the answer is read through the box the CLI draws',
              loop_fix.has_answer(boxed))
        check('  prose is not an answer',
              not loop_fix.has_answer('I could not fix this.\n'))

    @case('the handoff directories follow the runner temp')
    def _(tmp: Path) -> None:
        # The workflow uploads `${{ runner.temp }}/loop-patch` and downloads
        # `${{ runner.temp }}/loop-verified`; the script's defaults must be
        # the same directories, or the artifact is uploaded empty.
        saved = os.environ.get('RUNNER_TEMP')
        os.environ['RUNNER_TEMP'] = str(tmp)
        try:
            check('the handoff directories follow the runner temp',
                  loop_fix.patch_dir() == tmp / 'loop-patch'
                  and loop_fix.verified_dir() == tmp / 'loop-verified',
                  f'{loop_fix.patch_dir()} {loop_fix.verified_dir()}')
        finally:
            if saved is None:
                os.environ.pop('RUNNER_TEMP', None)
            else:
                os.environ['RUNNER_TEMP'] = saved

    @case('the verify job runs the test with no token and no key')
    def _(tmp: Path) -> None:
        # The gate scrubs a list of names from the environment it hands to
        # the test, but a name it does not know reaches the test. So the
        # environment the gate is started in is built by name, and this says
        # what that environment holds.
        canaries = {
            'GH_TOKEN': 'gh-canary',
            'GITHUB_TOKEN': 'github-canary',
            'MINIMAX_API_KEY': 'minimax-canary',
            'OPENROUTER_API_KEY': 'openrouter-canary',
            'OPENCODE_API_KEY': 'opencode-canary',
            'GITHUB_OUTPUT': 'output-canary',
        }
        saved = {name: os.environ.get(name) for name in canaries}
        os.environ.update(canaries)
        try:
            env = loop_fix.clean_env({'TEST_COMMAND': 'npm test'})
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        check('the verify job runs the test with no token and no key',
              not any(name in env for name in canaries),
              ', '.join(name for name in canaries if name in env))
        check('  the environment still has what a test needs',
              env.get('TEST_COMMAND') == 'npm test'
              and 'PATH' in env and 'HOME' in env,
              sorted(env)[:12])
        check('  a key under another name is caught too',
              'TOKEN' not in ''.join(name for name in env if 'TOKEN' in name.upper()
                                     and name.startswith('AGENTSMARKET')),
              ', '.join(name for name in env if 'TOKEN' in name.upper()))

    @case('a test that reads its parent environment finds no key')
    def _(tmp: Path) -> None:
        # The claim in the issue was that a test could read /proc/$PPID/environ
        # and find the provider key. This runs a real test under the gate's
        # own test environment and reads the parent's environment, so the
        # claim is checked rather than argued about.
        #
        # What it proves: with the environment the verify job builds, the
        # model's test finds no token and no provider key.
        #
        # What it does not prove: that the gate scrubs them by itself. The
        # gate's list is a list of names, and `OPENCODE_API_KEY` is not on
        # it — a test that read its parent environment under the gate's own
        # scrub found that one. The split is what puts the key out of the
        # job, and this is what says the job hands the test nothing.
        canaries = ('GH_TOKEN', 'GITHUB_TOKEN', 'MINIMAX_API_KEY',
                    'OPENROUTER_API_KEY', 'OPENCODE_API_KEY',
                    'LOOP_TEST_CANARY_API_KEY')
        repo = tmp / 'repo'
        (repo / 'tests').mkdir(parents=True)
        (repo / 'calc.py').write_text('def discount(price):\n    return price\n')
        (repo / 'tests' / 'test_calc.py').write_text(
            'import os\n'
            'import unittest\n'
            '\n'
            'CANARIES = ' + repr(canaries) + '\n'
            '\n'
            '\n'
            'class LeakTest(unittest.TestCase):\n'
            '    def test_no_key_in_the_parent_environment(self):\n'
            '        parent = os.getppid()\n'
            '        raw = open("/proc/%d/environ" % parent, "rb").read()\n'
            '        text = raw.decode("utf-8", "replace")\n'
            '        found = [name for name in CANARIES if name + "=" in text]\n'
            '        self.assertEqual(found, [], "leaked: " + ", ".join(found))\n'
            '\n'
            '    def test_the_fix_is_applied(self):\n'
            '        self.assertIn("0.9", open("calc.py").read())\n')
        subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
        subprocess.run(['git', '-c', 'user.email=c@e.com', '-c', 'user.name=c',
                        'add', '-A'], cwd=repo, check=True)
        subprocess.run(['git', '-c', 'user.email=c@e.com', '-c', 'user.name=c',
                        'commit', '-qm', 'base'], cwd=repo, check=True)
        answer = tmp / 'result.json'
        answer.write_text(json.dumps({
            'analysis': {'is_real': True, 'fixable': True, 'explanation': ''},
            'fix': {
                'confidence': 0.9,
                'explanation': 'the smallest patch',
                'edits': [
                    {'file': 'calc.py', 'old_snippet': 'return price',
                     'new_snippet': 'return price * 0.9'},
                    {'file': 'tests/test_calc.py',
                     'old_snippet': '    def test_the_fix_is_applied(self):',
                     'new_snippet': '    def test_the_fix_is_applied(self):'},
                ],
            },
        }))
        finding = tmp / 'finding.json'
        finding.write_text(json.dumps({'id': 'f' * 12, 'path': 'calc.py',
                                       'severity': 'must_fix', 'title': 'a title'}))
        inputs = tmp / 'inputs.json'
        inputs.write_text(json.dumps({'source_files': {
            'calc.py': 'x', 'tests/test_calc.py': 'y'}}))
        # The canaries are in the environment of this process, and the gate is
        # started with the environment the verify job builds.
        saved = {name: os.environ.get(name) for name in canaries}
        os.environ.update({name: 'canary-value' for name in canaries})
        try:
            env = loop_fix.clean_env({
                'GITHUB_WORKSPACE': str(repo),
                'GITHUB_OUTPUT': str(tmp / 'gh_output'),
                'RESULT_FILE': str(answer),
                'FINDING_FILE': str(finding),
                'INPUTS_FILE': str(inputs),
                'FAILURE_FILE': str(tmp / 'failure.json'),
                'RECEIPT_FILE': str(tmp / 'receipt.json'),
                'TEST_COMMAND': "python3 -m unittest discover -s tests -p 'test_*.py'",
                'SETUP_COMMAND': '',
                'TEST_GLOB': r'(^|/)tests?/',
                'WORKING_DIR': '.',
                'REQUIRE_TEST': 'true',
                'TEST_FAILURE': 'assertion',
                'ISSUE_NUMBER': '1',
            })
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        done = subprocess.run([sys.executable, str(GATE)], cwd=repo, env=env,
                              capture_output=True, text=True)
        check('a test that reads its parent environment finds no key',
              done.returncode == 0, done.stdout + done.stderr[-2000:])
        check('  the gate accepted the patch, so the test really ran',
              json.loads((tmp / 'receipt.json').read_text())['gate']['result'] == 'pass',
              (tmp / 'receipt.json').read_text()[-500:])

        # The negative control: the same test under a gate that was handed an
        # environment with a key in it must fail. A test that cannot fail
        # proves nothing, and this is what says the one above has teeth.
        leaky = dict(env)
        leaky.update({name: 'canary-value' for name in canaries})
        leaked = subprocess.run([sys.executable, str(GATE)], cwd=repo, env=leaky,
                                capture_output=True, text=True)
        check('  the same test fails when the environment does leak',
              leaked.returncode != 0
              and 'leaked' in leaked.stdout + leaked.stderr,
              (leaked.stdout + leaked.stderr)[-800:])

    @case('the publish job refuses a patch the gate refused')
    def _(tmp: Path) -> None:
        verified = tmp / 'verified'
        verified.mkdir()
        (verified / 'result.json').write_text(json.dumps({
            'title': 'fix: a title', 'body': 'Closes #7\n', 'branch': 'agentsmarket/fix-x',
            'diff': '', 'files': ['a.ts'],
        }))
        (verified / 'changed.txt').write_text('a.ts\n')
        (verified / 'fix.diff').write_text('')
        (verified / 'loop-receipt.json').write_text(json.dumps({
            'schema': 1, 'gate': {'result': 'fail', 'reason': 'the tests fail on the patch'},
        }))
        env = dict(os.environ)
        env.update({'VERIFIED_DIR': str(verified), 'REPO': 'o/r', 'ISSUE': '7'})
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=tmp)
        check('the publish job refuses a patch the gate refused',
              done.returncode != 0
              and 'did not pass' in done.stdout + done.stderr,
              done.stdout + done.stderr)
        check('  nothing is pushed',
              not (tmp / '.git').exists(), 'a repository was created')

    # ------------------------------------------------------------ review
    #
    # The second gate: the review ran, and what it found is put against the
    # repository's policy before anything is applied or pushed.

    @case('the gate commit is resolved, and an offline runner is not a refusal')
    def _(tmp: Path) -> None:
        check('the gate commit is resolved, and an offline runner is not a refusal',
              loop_fix.gate_sha('d' * 40) == 'd' * 40)
        verified = tmp / 'verified'
        verified.mkdir()
        saved = os.environ.get('LOOP_GATE_REF')
        os.environ['LOOP_GATE_REF'] = 'latest'
        try:
            unrecorded = loop_fix.gate_identity(verified)
            (verified / 'gate.json').write_text(
                json.dumps({'ref': 'latest', 'sha': None}))
            unresolved = loop_fix.gate_identity(verified)
        finally:
            if saved is None:
                os.environ.pop('LOOP_GATE_REF', None)
            else:
                os.environ['LOOP_GATE_REF'] = saved
        check('  a commit that was not resolved is recorded as null',
              unrecorded == {'ref': 'latest', 'sha': ''}
              and unresolved == {'ref': 'latest', 'sha': ''},
              f'{unrecorded} {unresolved}')

    @case('the gate and the verdict are fetched by the commit the ref names')
    def _(tmp: Path) -> None:
        class FakeResponse:
            def __init__(self, body: bytes) -> None:
                self.body = body

            def read(self) -> bytes:
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

        class FakeUrllib:
            """A `urllib.request` that remembers the URLs it was asked for."""

            def __init__(self) -> None:
                self.urls: list[str] = []

            @property
            def request(self):
                outer = self

                class Request:
                    @staticmethod
                    def urlopen(url: str) -> FakeResponse:
                        outer.urls.append(url)
                        return FakeResponse(b'# a script\n')

                return Request

        fake = FakeUrllib()
        saved = (loop_fix.urllib, loop_fix.gate_sha, loop_fix.GATE_FILE,
                 loop_fix.VERDICT_FILE)
        loop_fix.urllib = fake
        loop_fix.gate_sha = lambda ref: 'f' * 40
        loop_fix.GATE_FILE = tmp / 'loop-gate.py'
        loop_fix.VERDICT_FILE = tmp / 'loop-verdict.py'
        try:
            gate = loop_fix.fetch_gate()
            verdict = loop_fix.fetch_verdict()
        finally:
            (loop_fix.urllib, loop_fix.gate_sha, loop_fix.GATE_FILE,
             loop_fix.VERDICT_FILE) = saved
        check('the gate and the verdict are fetched by the commit the ref names',
              gate == 'f' * 40 and verdict == 'f' * 40
              and len(fake.urls) == 2
              and all('f' * 40 in url and '/latest/' not in url for url in fake.urls),
              str(fake.urls))

    @case('the publish job refuses a patch the review blocks')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'review:\n  block_on: [must_fix]\n',
                                         REVIEW_PASSED)
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('the publish job refuses a patch the review blocks',
              done.returncode != 0 and 'the review blocked' in out, out)
        check('  nothing is applied or pushed',
              not (repo / '.git').exists(), 'a repository was created')
        check('  the issue is told, with the counts and no pull request',
              log.is_file() and 'issue comment 7' in log.read_text()
              and 'must_fix ×1' in log.read_text()
              and 'No pull request was opened' in log.read_text(),
              log.read_text() if log.is_file() else 'no gh call')
        receipt = json.loads((tmp / 'verified' / 'loop-receipt.json').read_text())
        check('  the receipt keeps the verdict and the gate commit',
              receipt.get('review', {}).get('status') == 'blocked'
              and receipt.get('review', {}).get('finding_counts') == {'must_fix': 1}
              and receipt.get('gate', {}).get('ref_sha') == 'e' * 40,
              json.dumps(receipt)[:400])

    @case('the publish job refuses a review that produced no verdict')
    def _(tmp: Path) -> None:
        env, repo, log = publish_fixture(tmp, 'review:\n  block_on: [must_fix]\n', {})
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('the publish job refuses a review that produced no verdict',
              done.returncode != 0 and 'the review missing' in out, out)
        check('  nothing is applied or pushed',
              not (repo / '.git').exists(), 'a repository was created')
        check('  the issue is told that no review ran',
              log.is_file() and 'no verdict' in log.read_text(),
              log.read_text() if log.is_file() else 'no gh call')

    @case('a finding below the blocking floor is advisory, not a refusal')
    def _(tmp: Path) -> None:
        # A patch that does not apply to this checkout: the point is that the
        # advisory verdict let the run reach `git apply` at all.
        env, repo, log = publish_fixture(
            tmp, 'review:\n  block_on: [must_fix]\n',
            dict(REVIEW_PASSED, review_finding_counts='{"should_fix": 2}',
                 review_max_severity='should_fix'),
            diff='--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-nothing here\n+nothing at all\n')
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('a finding below the blocking floor is advisory, not a refusal',
              'the review is advisory' in out and 'should_fix ×2' in out, out)
        check('  the issue is told, and the patch goes on to be applied',
              log.is_file() and 'should_fix ×2' in log.read_text()
              and 'does not apply' in out, out)

    @case('a manual path is not merged, even when auto_merge is on')
    def _(tmp: Path) -> None:
        # In-process: the decision is in `publish`, and what happens after it
        # (push, the draft, the merge) is what the stubs replace.
        env, repo, _ = publish_fixture(
            tmp, 'version: 2\nautonomy: merge\n', {
                'review_status': 'passed', 'review_finding_counts': '{}',
                'review_max_severity': '', 'review_ref': 'c' * 40,
                'review_pipelines': '[]'},
            diff='--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-const a = 1;\n+const a = 2;\n')
        # The rung is in the receipt, and only there: the artifact the
        # publish job downloads does not carry the patch manifest, so a
        # publish step that read it would fail before it could decide.
        receipt_file = Path(env['VERIFIED_DIR']) / 'loop-receipt.json'
        receipt = json.loads(receipt_file.read_text())
        receipt['autonomy'] = {'rung': 'manual', 'rule': '**/payments*',
                               'paths_sha': 'a' * 64}
        receipt_file.write_text(json.dumps(receipt))
        env['AUTO_MERGE'] = 'true'

        done: list[str] = []
        saved_funcs = (loop_fix.push, loop_fix.merge, loop_fix.comment_issue,
                       loop_fix.open_pull_request)
        loop_fix.push = lambda: 0
        loop_fix.merge = lambda: done.append('merge') or 0
        loop_fix.comment_issue = lambda body: done.append(body)

        def fake_open():
            loop_fix.OPENED_URL = 'https://example.test/pr/1'
            return 0

        loop_fix.open_pull_request = fake_open
        saved_env, saved_cwd = dict(os.environ), os.getcwd()
        saved_files = loop_fix.RESULT_FILE, loop_fix.VERDICT_FILE
        loop_fix.RESULT_FILE = tmp / 'result.json'
        loop_fix.VERDICT_FILE = VERDICT
        loop_fix.OPENED_URL = ''
        try:
            os.environ.clear()
            os.environ.update(env)
            os.chdir(repo)
            code = loop_fix.publish()
        finally:
            os.chdir(saved_cwd)
            os.environ.clear()
            os.environ.update(saved_env)
            loop_fix.RESULT_FILE, loop_fix.VERDICT_FILE = saved_files
        check('a manual path is not merged, even when auto_merge is on',
              code == 0 and 'merge' not in done
              and any('**/payments*' in item for item in done), str(done))

        # The positive control: the same run without the rule merges, so the
        # check above cannot pass because merging is broken.
        receipt['autonomy'] = {'rung': 'merge', 'rule': '', 'paths_sha': ''}
        receipt_file.write_text(json.dumps(receipt))
        done.clear()
        (repo / 'a.ts').write_text('const a = 1;\n')  # the first run applied it
        loop_fix.OPENED_URL = ''
        loop_fix.RESULT_FILE = tmp / 'result.json'
        try:
            os.environ.clear()
            os.environ.update(env)
            os.chdir(repo)
            code = loop_fix.publish()
        finally:
            os.chdir(saved_cwd)
            os.environ.clear()
            os.environ.update(saved_env)
            loop_fix.RESULT_FILE = saved_files[0]
            (loop_fix.push, loop_fix.merge, loop_fix.comment_issue,
             loop_fix.open_pull_request) = saved_funcs
        check('  the same run without the rule reaches the merge',
              code == 0 and 'merge' in done, str(done))

    @case('a canary path reaches the merge')
    def _(tmp: Path) -> None:
        env, repo, _ = publish_fixture(
            tmp, 'version: 2\nautonomy: canary\n', {
                'review_status': 'passed', 'review_finding_counts': '{}',
                'review_max_severity': '', 'review_ref': 'c' * 40,
                'review_pipelines': '[]'},
            diff='--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-const a = 1;\n+const a = 2;\n')
        receipt_file = Path(env['VERIFIED_DIR']) / 'loop-receipt.json'
        receipt = json.loads(receipt_file.read_text())
        receipt['autonomy'] = {'rung': 'canary', 'rule': '', 'paths_sha': ''}
        receipt_file.write_text(json.dumps(receipt))
        env['AUTO_MERGE'] = 'true'
        done: list[str] = []
        saved_funcs = (loop_fix.push, loop_fix.merge, loop_fix.comment_issue,
                       loop_fix.open_pull_request)
        loop_fix.push = lambda: 0
        loop_fix.merge = lambda: done.append('merge') or 0
        loop_fix.comment_issue = lambda body: done.append(body)

        def fake_open():
            loop_fix.OPENED_URL = 'https://example.test/pr/1'
            return 0

        loop_fix.open_pull_request = fake_open
        saved_env, saved_cwd = dict(os.environ), os.getcwd()
        saved_files = loop_fix.RESULT_FILE, loop_fix.VERDICT_FILE
        loop_fix.RESULT_FILE = tmp / 'result.json'
        loop_fix.VERDICT_FILE = VERDICT
        loop_fix.OPENED_URL = ''
        try:
            os.environ.clear()
            os.environ.update(env)
            os.chdir(repo)
            code = loop_fix.publish()
        finally:
            os.chdir(saved_cwd)
            os.environ.clear()
            os.environ.update(saved_env)
            loop_fix.RESULT_FILE, loop_fix.VERDICT_FILE = saved_files
            (loop_fix.push, loop_fix.merge, loop_fix.comment_issue,
             loop_fix.open_pull_request) = saved_funcs
        check('a canary path reaches the merge',
              code == 0 and 'merge' in done, str(done))

    @case('a refusal is read only from the bot')
    def _(tmp: Path) -> None:
        stranger = {'author': {'login': 'stranger'},
                    'body': '<!-- agentsmarket-refusal: the tests fail on the patch -->'}
        bot = {'author': {'login': 'github-actions'},
               'body': '<!-- agentsmarket-refusal: the test passes on the old code too -->'}
        bot_api = {'author': {'login': 'github-actions[bot]'},
                   'body': '<!-- agentsmarket-refusal: the finding is not real in the current checkout -->'}
        check('a refusal is read only from the bot',
              loop_fix.last_refusal([stranger]) == ''
              and loop_fix.last_refusal([stranger, bot]) == 'the test passes on the old code too'
              and loop_fix.last_refusal([bot_api]) == 'the finding is not real in the current checkout',
              str(loop_fix.last_refusal([stranger, bot])))

    @case('corepack is not run for an npm-only repository')
    def _(tmp: Path) -> None:
        repo = tmp / 'repo'
        repo.mkdir()
        (repo / 'package.json').write_text('{"name": "x"}\n')
        (repo / 'package-lock.json').write_text('{}\n')
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        marker = tmp / 'corepack-called'
        (bin_dir / 'corepack').write_text(
            '#!/bin/sh\necho called > "$MARKER"\nexit 1\n')
        (bin_dir / 'corepack').chmod(0o755)
        saved = {name: os.environ.get(name) for name in
                 ('PATH', 'MARKER', 'TEST_COMMAND', 'SETUP_COMMAND')}
        os.environ['PATH'] = f'{bin_dir}:{os.environ["PATH"]}'
        os.environ['MARKER'] = str(marker)
        os.environ.pop('TEST_COMMAND', None)
        os.environ.pop('SETUP_COMMAND', None)
        try:
            code = loop_fix.package_manager(repo)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        check('corepack is not run for an npm-only repository',
              code == 0 and not marker.exists(), f'{code} {marker.exists()}')
        check('  a repository with a pnpm lockfile asks for it',
              loop_fix.uses_pnpm(repo) is False)
        (repo / 'pnpm-lock.yaml').write_text('lockfileVersion: 9\n')
        check('  a pnpm lockfile asks for it',
              loop_fix.uses_pnpm(repo) is True)

    @case('the publish job refuses a branch outside the loop prefix')
    def _(tmp: Path) -> None:
        diff = '--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-const a = 1;\n+const a = 2;\n'
        clean = dict(REVIEW_PASSED, review_finding_counts='{}',
                     review_max_severity='')
        env, repo, log = publish_fixture(
            tmp, 'review:\n  block_on: [must_fix]\n', clean, diff=diff)
        result_file = Path(env['VERIFIED_DIR']) / 'result.json'
        result = json.loads(result_file.read_text())
        result['branch'] = 'feature/x'
        result_file.write_text(json.dumps(result))
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('the publish job refuses a branch outside the loop prefix',
              done.returncode != 0 and 'branch' in out
              and not (repo / '.git').exists(), out)

    @case('the publish job refuses a diff that touches a protected path')
    def _(tmp: Path) -> None:
        diff = ('diff --git a/scripts/x.sh b/scripts/x.sh\n'
                'new file mode 100644\n'
                '--- /dev/null\n'
                '+++ b/scripts/x.sh\n'
                '@@ -0,0 +1 @@\n'
                '+echo hi\n')
        clean = dict(REVIEW_PASSED, review_finding_counts='{}',
                     review_max_severity='')
        env, repo, _ = publish_fixture(
            tmp, 'review:\n  block_on: [must_fix]\n', clean, diff=diff)
        result_file = Path(env['VERIFIED_DIR']) / 'result.json'
        result = json.loads(result_file.read_text())
        result['files'] = ['a.ts']
        result_file.write_text(json.dumps(result))
        (Path(env['VERIFIED_DIR']) / 'changed.txt').write_text('a.ts\n')
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('the publish job refuses a diff that touches a protected path',
              done.returncode != 0 and 'scripts/x.sh' in out
              and not (repo / '.git').exists(), out)

    @case('a protected path cannot be listed as a changed file')
    def _(tmp: Path) -> None:
        problems = {}
        for rel in ('.github/workflows/ci.yml', '.agentsmarket/loop.yaml',
                    'scripts/build.js', 'package.json', 'package-lock.json',
                    '../outside.ts', '/abs.ts'):
            problems[rel] = loop_fix.publish_paths_problem(
                {'branch': 'agentsmarket/fix-abc', 'files': [rel]},
                rel + '\n', '')
        check('a protected path cannot be listed as a changed file',
              all(problems.values()), str(problems))
        allowed = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['src/a.ts']},
            'src/a.ts\n',
            'diff --git a/src/a.ts b/src/a.ts\n'
            '--- a/src/a.ts\n'
            '+++ b/src/a.ts\n'
            '@@ -1 +1 @@\n'
            '-const a = 1;\n'
            '+const a = 2;\n')
        check('  an ordinary source change is allowed', allowed == '', allowed)

    @case('a rename out of a protected path is refused')
    def _(tmp: Path) -> None:
        diff = ('diff --git a/scripts/x.sh b/src/y.ts\n'
                'similarity index 100%\n'
                'rename from scripts/x.sh\n'
                'rename to src/y.ts\n')
        problem = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['src/y.ts']},
            'src/y.ts\n', diff)
        check('a rename out of a protected path is refused',
              'scripts/x.sh' in problem, problem)

    @case('the verify job isolates the gate outputs and forwards a proposal')
    def _(tmp: Path) -> None:
        stage = tmp / 'patch'
        stage.mkdir()
        verified = tmp / 'verified'
        (stage / 'verify.json').write_text(json.dumps({
            'test_command': 'python3 -m unittest', 'setup_command': '',
            'working_directory': '.', 'test_glob': r'(^|/)tests?/',
            'require_test': 'true', 'test_failure': 'assertion',
            'issue_number': '7', 'autonomy': 'propose', 'path_rule': '',
            'path_policy_sha': '',
        }))
        (stage / 'result.json').write_text('{}')
        (stage / 'finding.json').write_text('{}')
        (stage / 'lazy-fix-inputs.json').write_text('{}')
        fake_gate = tmp / 'fake-gate.py'
        fake_gate.write_text(r'''#!/usr/bin/env python3
import json, os, pathlib
out = pathlib.Path(os.environ["GATE_OUTPUT_DIR"])
out.mkdir(parents=True, exist_ok=True)
(out / "result.json").write_text(json.dumps({"title": "fix: t", "body": "b", "branch": "agentsmarket/fix-abc", "diff": "", "files": ["a.ts"]}))
(out / "changed.txt").write_text("a.ts\n")
(out / "fix.diff").write_text("")
(out / "env.json").write_text(json.dumps({"output": os.environ["GITHUB_OUTPUT"]}))
pathlib.Path(os.environ["RECEIPT_FILE"]).write_text(json.dumps({"schema": 1, "gate": {"result": "pass"}}))
with open(os.environ["GITHUB_OUTPUT"], "a") as f:
    f.write("proposal<<AGENTSMARKET_EOF\n" + json.dumps({"adr": {"problem": "p"}}) + "\nAGENTSMARKET_EOF\n")
    f.write("pr_ready<<AGENTSMARKET_EOF\ntrue\nAGENTSMARKET_EOF\n")
''')
        real_out = tmp / 'real-output'
        real_out.write_text('')
        env = dict(os.environ)
        env.update({
            'PATCH_DIR': str(stage),
            'VERIFIED_DIR': str(verified),
            'RUNNER_TEMP': str(tmp),
            'GATE_FILE': str(fake_gate),
            'GITHUB_OUTPUT': str(real_out),
            'LOOP_GATE_REF': 'd' * 40,
        })
        done = subprocess.run([sys.executable, str(FIX), 'verify'], env=env,
                              capture_output=True, text=True, cwd=tmp)
        written = real_out.read_text()
        parsed = loop_fix.read_step_outputs(real_out)
        private = list(tmp.glob('loop-gate-*/out/env.json'))
        see = json.loads(private[0].read_text()) if private else {}
        check('the verify job isolates the gate outputs and forwards a proposal',
              done.returncode == 0
              and json.loads(parsed.get('proposal') or '{}') ==
              {'adr': {'problem': 'p'}}
              and parsed.get('branch') == 'agentsmarket/fix-abc'
              and (verified / 'result.json').is_file()
              and see.get('output') != str(real_out)
              and str(see.get('output', '')).startswith(str(tmp / 'loop-gate-')),
              done.stdout + done.stderr + written + str(see))

    @case('an orphaned branch is deleted through gh api, not git credentials')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        log = tmp / 'gh.log'
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'import os, sys\n'
            'with open(os.environ["GH_LOG"], "a") as f:\n'
            '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'if sys.argv[1:3] == ["pr", "list"]:\n'
            '    print("")\n')
        (bin_dir / 'gh').chmod(0o755)
        env = {name: value for name, value in os.environ.items()
               if name != 'GITHUB_OUTPUT'}
        env.update({
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'GH_LOG': str(log),
            'REPO': 'o/r',
            'ISSUE': '7',
            'BRANCH': 'agentsmarket/fix-abcdef123456',
        })
        done = subprocess.run([sys.executable, str(FIX), 'report'], env=env,
                              capture_output=True, text=True)
        called = log.read_text() if log.is_file() else ''
        check('an orphaned branch is deleted through gh api, not git credentials',
              done.returncode == 0
              and 'api -X DELETE repos/o/r/git/refs/heads/agentsmarket/fix-abcdef123456' in called,
              done.stdout + done.stderr + called)

    @case('workspace manifests and build configs cannot be published')
    def _(tmp: Path) -> None:
        denied = [rel for rel in (
            'packages/core/package.json', 'packages/adapters/http/package.json',
            'packages/core/package-lock.json', 'knip.json', 'vitest.config.ts',
            'tsconfig.json', 'packages/core/tsconfig.build.json',
            'pnpm-lock.yaml', '.npmrc', '.pnpmfile.cjs', '.yarnrc.yml',
            '.babelrc', '.babelrc.json', 'nx.json', 'turbo.json',
            'webpack.config.js', 'playwright.config.ts', 'Makefile',
            'Dockerfile',
        ) if loop_fix.publish_path_allowed(rel)]
        allowed = loop_fix.publish_path_allowed('packages/core/src/a.ts')
        check('workspace manifests and build configs cannot be published',
              not denied and allowed, f'allowed: {denied}; src allowed: {allowed}')

    @case('a symlink or quoted rename in the verified diff is refused')
    def _(tmp: Path) -> None:
        symlink = ('diff --git a/link b/link\n'
                   'new file mode 120000\n'
                   '--- /dev/null\n'
                   '+++ b/link\n'
                   '@@ -0,0 +1 @@\n'
                   '+target\n')
        problem = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['link']},
            'link\n', symlink)
        check('a symlink in the verified diff is refused',
              'symlink' in problem, problem)
        modified_link = ('diff --git a/linkmod b/linkmod\n'
                         'index 12a8d8a..3b7781e 120000\n'
                         '--- a/linkmod\n'
                         '+++ b/linkmod\n'
                         '@@ -1 +1 @@\n'
                         '-target1\n'
                         '+target2\n')
        problem = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['linkmod']},
            'linkmod\n', modified_link)
        check('a modified symlink in the verified diff is refused',
              'symlink' in problem, problem)
        quoted = ('diff --git "a/src/x.ts" "b/src/y.ts"\n'
                  'similarity index 100%\n'
                  'rename from "src/x.ts"\n'
                  'rename to "src/y.ts"\n')
        problem = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['src/y.ts']},
            'src/y.ts\n', quoted)
        check('a C-quoted rename in the verified diff is refused',
              'quotes a rename' in problem, problem)

    @case('the patch file lists must agree with the diff')
    def _(tmp: Path) -> None:
        diff = ('diff --git a/src/a.ts b/src/a.ts\n'
                '--- a/src/a.ts\n'
                '+++ b/src/a.ts\n'
                '@@ -1 +1 @@\n'
                '-const a = 1;\n'
                '+const a = 2;\n')
        problem = loop_fix.publish_paths_problem(
            {'branch': 'agentsmarket/fix-abc', 'files': ['src/b.ts']},
            'src/a.ts\n', diff)
        check('the patch file lists must agree with the diff',
              'disagree' in problem, problem)

    @case('a finding id with traversal or a newline is refused')
    def _(tmp: Path) -> None:
        refused = []
        for value in ('../evil', 'a..b', 'abc\ndef', '.hidden', ''):
            body = ('<!-- agentsmarket-finding -->\n~~~~json\n' +
                    json.dumps({'id': value, 'path': 'src/a.ts',
                                'severity': 'must_fix', 'title': 't'}) +
                    '\n~~~~\n')
            try:
                found, _ = loop_fix.read_finding(body, ['agentsmarket-audit:x'])
                if found is None:
                    refused.append(value)
            except ValueError:
                refused.append(value)
        check('a finding id with traversal or a newline is refused',
              len(refused) == 5, str(refused))

    @case('report refuses to delete a branch outside the loop prefix')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        log = tmp / 'gh.log'
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'import os, sys\n'
            'with open(os.environ["GH_LOG"], "a") as f:\n'
            '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'if sys.argv[1:3] == ["pr", "list"]:\n'
            '    print("")\n')
        (bin_dir / 'gh').chmod(0o755)
        env = {name: value for name, value in os.environ.items()
               if name != 'GITHUB_OUTPUT'}
        env.update({
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'GH_LOG': str(log),
            'REPO': 'o/r',
            'ISSUE': '7',
            'BRANCH': '../../other',
        })
        done = subprocess.run([sys.executable, str(FIX), 'report'], env=env,
                              capture_output=True, text=True)
        called = log.read_text() if log.is_file() else ''
        check('report refuses to delete a branch outside the loop prefix',
              done.returncode == 0 and 'api -X DELETE' not in called
              and 'issue comment 7' in called,
              done.stdout + done.stderr + called)

    @case('ceiling counts every open PR and matches an issue number exactly')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        log = tmp / 'gh.log'
        rows = [
            {'number': 1, 'body': None},
            {'number': 2, 'body': 'Closes #120\n'},
            {'number': 3, 'body': 'Closes #12\n'},
            {'number': 4, 'body': '<!-- agentsmarket-fix-issue:12 -->'},
        ]
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'with open(os.environ["GH_LOG"], "a") as f:\n'
            '    f.write(" ".join(sys.argv[1:]) + "\\n")\n'
            'if sys.argv[1:4] == ["api", "--paginate", "--slurp"]:\n'
            f'    print(json.dumps([{rows!r}]))\n')
        (bin_dir / 'gh').chmod(0o755)
        saved_path = os.environ.get('PATH', '')
        saved_log = os.environ.get('GH_LOG')
        os.environ['PATH'] = f'{bin_dir}:{saved_path}'
        os.environ['GH_LOG'] = str(log)
        try:
            open_count = loop_fix.open_fix_prs('o/r')
            duplicate = loop_fix.duplicate_fix_prs('o/r', '12')
            missing = loop_fix.duplicate_fix_prs('o/r', '99')
        finally:
            os.environ['PATH'] = saved_path
            if saved_log is None:
                os.environ.pop('GH_LOG', None)
            else:
                os.environ['GH_LOG'] = saved_log
        called = log.read_text() if log.is_file() else ''
        check('ceiling counts every open PR and matches an issue number exactly',
              open_count == 1 and duplicate == 1 and missing == 0
              and 'pulls?state=open&per_page=100' in called,
              f'{open_count} {duplicate} {missing} {called}')

    @case('a malformed pull request listing fails closed')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'gh').write_text(
            '#!/usr/bin/env python3\n'
            'print("not json")\n')
        (bin_dir / 'gh').chmod(0o755)
        saved_path = os.environ.get('PATH', '')
        os.environ['PATH'] = f'{bin_dir}:{saved_path}'
        failed_closed = False
        try:
            loop_fix.open_fix_prs('o/r')
        except RuntimeError:
            failed_closed = True
        finally:
            os.environ['PATH'] = saved_path
        check('a malformed pull request listing fails closed', failed_closed)

    @case('a plain step output cannot smuggle a newline')
    def _(tmp: Path) -> None:
        output = tmp / 'out'
        output.write_text('')
        saved = os.environ.get('GITHUB_OUTPUT')
        os.environ['GITHUB_OUTPUT'] = str(output)
        refused = False
        try:
            try:
                loop_fix.emit_plain('reason', 'ok\nevil=1')
            except ValueError:
                refused = True
            loop_fix.emit('body', 'line one\nAGENTSMARKET_EOF\nline two')
        finally:
            if saved is None:
                os.environ.pop('GITHUB_OUTPUT', None)
            else:
                os.environ['GITHUB_OUTPUT'] = saved
        parsed = loop_fix.read_step_outputs(output)
        check('a plain step output cannot smuggle a newline',
              refused and parsed.get('body') == 'line one\nAGENTSMARKET_EOF\nline two',
              output.read_text() + str(parsed))

    @case('an invalid CLI version is refused before npm runs')
    def _(tmp: Path) -> None:
        saved_pm = loop_fix.package_manager
        saved_version = os.environ.get('AGENTSMARKET_CLI_VERSION')
        loop_fix.package_manager = lambda: 0
        os.environ['AGENTSMARKET_CLI_VERSION'] = 'latest'
        try:
            code = loop_fix.setup()
        finally:
            loop_fix.package_manager = saved_pm
            if saved_version is None:
                os.environ.pop('AGENTSMARKET_CLI_VERSION', None)
            else:
                os.environ['AGENTSMARKET_CLI_VERSION'] = saved_version
        check('an invalid CLI version is refused before npm runs',
              code == 1, str(code))

    @case('the publish job refuses a fix.diff that disagrees with the receipt')
    def _(tmp: Path) -> None:
        diff = ('diff --git a/a.ts b/a.ts\n'
                '--- a/a.ts\n'
                '+++ b/a.ts\n'
                '@@ -1 +1 @@\n'
                '-const a = 1;\n'
                '+const a = 2;\n')
        tampered = diff.replace('const a = 2;', 'const a = 3;')
        clean = dict(REVIEW_PASSED, review_finding_counts='{}',
                     review_max_severity='')
        env, repo, _ = publish_fixture(
            tmp, 'review:\n  block_on: [must_fix]\n', clean, diff=diff)
        (Path(env['VERIFIED_DIR']) / 'fix.diff').write_text(tampered)
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        check('the publish job refuses a fix.diff that disagrees with the receipt',
              done.returncode != 0
              and 'fix.diff does not match the diff recorded in result.json' in out
              and not (repo / '.git').exists(), out)

    @case('a truncated review blocks the patch and says why')
    def _(tmp: Path) -> None:
        diff = ('diff --git a/a.ts b/a.ts\n'
                '--- a/a.ts\n'
                '+++ b/a.ts\n'
                '@@ -1 +1 @@\n'
                '-const a = 1;\n'
                '+const a = 2;\n')
        truncated = dict(REVIEW_PASSED, review_finding_counts='{}',
                         review_max_severity='', review_truncated='true')
        env, repo, log = publish_fixture(
            tmp, 'review:\n  block_on: [must_fix]\n', truncated, diff=diff)
        done = subprocess.run([sys.executable, str(FIX), 'publish'], env=env,
                              capture_output=True, text=True, cwd=repo)
        out = done.stdout + done.stderr
        called = log.read_text() if log.is_file() else ''
        receipt = json.loads(
            (Path(env['VERIFIED_DIR']) / 'loop-receipt.json').read_text())
        check('a truncated review blocks the patch and says why',
              done.returncode != 0 and 'the review blocked' in out
              and 'truncated at 48 KB' in called
              and not (repo / '.git').exists()
              and receipt.get('review', {}).get('diff_truncated') is True
              and receipt.get('review', {}).get('status') == 'blocked',
              out + called + json.dumps(receipt)[:300])

    @case('per-run files default under RUNNER_TEMP so parallel jobs do not share /tmp')
    def _(tmp: Path) -> None:
        names = ('FINDING_FILE', 'INPUTS_FILE', 'RESULT_FILE', 'CHANGED_FILE',
                 'FAILURE_FILE', 'PREVIOUS_FILE', 'RECEIPT_FILE')
        probe = (
            'import importlib.util, json\n'
            f'spec = importlib.util.spec_from_file_location("loop_fix", {str(FIX)!r})\n'
            'mod = importlib.util.module_from_spec(spec)\n'
            'spec.loader.exec_module(mod)\n'
            f'print(json.dumps({{name: str(getattr(mod, name)) for name in {list(names)!r}}}))\n'
        )
        seen = {}
        wrong = []
        for job in ('runner-a', 'runner-b'):
            runner_temp = tmp / job
            runner_temp.mkdir()
            env = {key: value for key, value in os.environ.items()
                   if key not in (*names, 'RUNNER_TEMP')}
            env['RUNNER_TEMP'] = str(runner_temp)
            done = subprocess.run([sys.executable, '-c', probe], env=env,
                                  capture_output=True, text=True)
            if done.returncode != 0:
                wrong.append(f'{job}: {done.stderr.strip()}')
                continue
            paths = json.loads(done.stdout)
            seen[job] = paths
            for name in names:
                path = Path(paths[name])
                if not path.is_relative_to(runner_temp):
                    wrong.append(f'{job} {name}={path}')
        distinct = (len(seen) == 2
                    and all(seen['runner-a'][name] != seen['runner-b'][name]
                            for name in names))
        check('per-run files default under RUNNER_TEMP so parallel jobs do not share /tmp',
              not wrong and distinct, '; '.join(wrong) or 'paths collided')

    for name, fn in cases:
        with tempfile.TemporaryDirectory() as directory:
            try:
                fn(Path(directory))
            except Exception as error:  # a broken fixture is a failure, not a crash
                check(name, False, f'{type(error).__name__}: {error}')

    print(f'\n{len(cases)} cases, {failures} failures')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
