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

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

FIX = Path(__file__).with_name('loop-fix.py')
_spec = importlib.util.spec_from_file_location('loop_fix', FIX)
loop_fix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_fix)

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

    @case('a finding without the required keys is refused')
    def _(tmp: Path) -> None:
        body = ('<!-- agentsmarket-finding -->\n~~~~json\n'
                '{"id": "abc", "path": "a.ts"}\n~~~~\n')
        found, reason = loop_fix.read_finding(body, ['agentsmarket-audit:x'])
        check('a finding without the required keys is refused',
              found is None and 'severity' in reason, reason)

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
              and inputs['max_files'] == 3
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
        check('the pull request text survives the round trip',
              'title<<AGENTSMARKET_EOF\nfix: a title\nAGENTSMARKET_EOF\n' in text
              and 'branch<<AGENTSMARKET_EOF\nagentsmarket/fix-abcdef012345\nAGENTSMARKET_EOF\n'
              in text
              and 'body<<AGENTSMARKET_EOF\nCloses #7\n\n## The fix\n\nAGENTSMARKET_EOF\n'
              in text, text)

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

    @case('the fixer is asked twice and never more')
    def _(tmp: Path) -> None:
        # A stand-in for the pipeline and for the gate: the pipeline answers,
        # the gate refuses, so both attempts are spent and the reason the gate
        # refused is what the step reports.
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'agentsmarket').write_text(
            '#!/usr/bin/env python3\n'
            'import os, pathlib, sys\n'
            'n = pathlib.Path(os.environ["COUNT_FILE"])\n'
            'n.write_text(str(int(n.read_text() or 0) + 1))\n'
            'print(\'{"analysis": {"is_real": true}, "fix": {}}\')\n')
        (bin_dir / 'agentsmarket').chmod(0o755)
        gate = tmp / 'gate.py'
        gate.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os\n'
            'from pathlib import Path\n'
            'Path(os.environ["FAILURE_FILE"]).write_text('
            'json.dumps({"reason": "the tests fail on the patch", "detail": ""}))\n'
            'raise SystemExit(1)\n')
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
            'GATE_FILE': str(gate),
            'FAILURE_FILE': str(tmp / 'failure.json'),
            'FINDING_FILE': str(tmp / 'finding.json'),
            'INPUTS_FILE': str(tmp / 'inputs.json'),
            'CHANGED_FILE': str(tmp / 'changed.txt'),
        }
        (tmp / 'inputs.json').write_text('{"a": 1}')
        done = subprocess.run([sys.executable, str(FIX), 'fix'], env=env,
                              capture_output=True, text=True)
        check('the fixer is asked twice and never more',
              count.read_text() == '2', count.read_text())
        check('  the reason the gate refused is what the step reports',
              'reason=the tests fail on the patch' in output.read_text(),
              output.read_text())
        check('  the step does not fail the run',
              done.returncode == 0, done.stdout + done.stderr)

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
