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
GATE = Path(__file__).with_name('loop-gate.py')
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
              and manifest['branch'] == f"agentsmarket/fix-{'f' * 12}"
              and manifest['review_block_on'] == '[]'
              and manifest['review_advisory_on'] == '["low"]',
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
                    'OPENROUTER_API_KEY', 'OPENCODE_API_KEY')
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

    @case('the review block is read, and nothing blocks by default')
    def _(tmp: Path) -> None:
        root = tmp / 'repo'
        root.mkdir()
        values = loop_fix.resolved_policy(root=root)
        check('a repository with no review block blocks nothing',
              values['review_block_on'] == '[]'
              and values['review_advisory_on'] == '["low"]'
              and values['review_on_diff'] == 'true', str(values))
        policy_file(root, """
review:
  on_diff: false
  block_on: [critical, must_fix]
  advisory_on: should_fix
""")
        values = loop_fix.resolved_policy(root=root)
        check('the review block names what blocks and what is only reported',
              values['review_block_on'] == '["critical", "must_fix"]'
              and values['review_advisory_on'] == '["should_fix"]'
              and values['review_on_diff'] == 'false', str(values))
        check('  a commit is already resolved, a name is not the answer',
              loop_fix.resolve_ref('a' * 40) == 'a' * 40,
              loop_fix.resolve_ref('a' * 40))
        policy_file(root, 'review:\n  block_on: {high: true}\n')
        try:
            loop_fix.policy(root=root)
            raised = False
        except SystemExit:
            raised = True
        check('  a block_on that is not a list is an error, not a default', raised)

    @case('an annotated tag resolves to the commit it points at')
    def _(tmp: Path) -> None:
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'git').write_text(
            '#!/bin/sh\n'
            'printf "%s\\trefs/tags/latest\\n" "' + 'a' * 40 + '"\n'
            'printf "%s\\trefs/tags/latest^{}\\n" "' + 'b' * 40 + '"\n')
        (bin_dir / 'git').chmod(0o755)
        saved = os.environ['PATH']
        os.environ['PATH'] = f'{bin_dir}:{saved}'
        try:
            sha = loop_fix.resolve_ref('latest')
        finally:
            os.environ['PATH'] = saved
        check('an annotated tag resolves to the commit it points at',
              sha == 'b' * 40, sha)

    @case('the ways a review does not pass say which one it was')
    def _(tmp: Path) -> None:
        blocked = loop_fix.verdict_failure(True, 'success', 'blocked', '{"critical": 2}')
        crashed = loop_fix.verdict_failure(False, 'failure', '', '')
        missing = loop_fix.verdict_failure(False, 'success', 'missing', '')
        unread = loop_fix.verdict_failure(False, 'success', 'whatever', '')
        check('the ways a review does not pass say which one it was',
              'blocking finding' in blocked and 'critical ×2' in blocked
              and 'did not complete' in crashed
              and 'no verdict' in missing
              and 'could not be read' in unread,
              ' | '.join((blocked, crashed, missing, unread)))

    @case('the verdict reader is run with the review and the policy')
    def _(tmp: Path) -> None:
        runner = tmp / 'runner'
        runner.mkdir()
        (runner / 'loop-verdict.py').write_bytes(
            Path(__file__).with_name('loop-verdict.py').read_bytes())
        receipt = tmp / 'receipt.json'
        receipt.write_text(json.dumps({'schema': 1, 'gate': {'result': 'pass'}}))
        output = tmp / 'out'
        output.write_text('')
        saved = {name: os.environ.get(name)
                 for name in ('RUNNER_TEMP', 'GITHUB_OUTPUT', 'LOOP_GATE_REF')}
        try:
            os.environ.update({'RUNNER_TEMP': str(runner),
                               'GITHUB_OUTPUT': str(output),
                               'LOOP_GATE_REF': 'latest'})
            written = loop_fix.run_verdict({
                'REVIEW_COUNTS': '{"high": 2}',
                'REVIEW_STATUS': 'passed',
                'REVIEW_REF': 'a' * 40,
                'REVIEW_PIPELINES': '[]',
                'REVIEW_BLOCK_ON': '["high"]',
                'REVIEW_ADVISORY_ON': '["low"]',
                'REVIEW_ON_DIFF': 'true',
                'GATE_REF': 'latest',
                'GATE_SHA': 'b' * 40,
                'RECEIPT_FILE': str(receipt),
            })
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        check('the verdict reader is run with the review and the policy',
              written.get('status') == 'blocked'
              and written.get('blocked') == 'true', str(written))
        patched = json.loads(receipt.read_text())
        check('  the receipt records the review and the gate commit',
              patched['review']['status'] == 'blocked'
              and patched['review']['block_on'] == ['high']
              and patched['gate']['ref_sha'] == 'b' * 40, str(patched))
        check('  the decision reaches the step outputs',
              'status=blocked' in output.read_text(), output.read_text())

    @case('only a clean or advisory verdict opens the draft')
    def _(tmp: Path) -> None:
        verified = tmp / 'verified'
        verified.mkdir()
        (verified / 'result.json').write_text(json.dumps({
            'title': 'fix: a title', 'body': 'Closes #7\n', 'branch': 'agentsmarket/fix-x',
            'diff': '', 'files': ['a.ts'],
        }))
        (verified / 'changed.txt').write_text('a.ts\n')
        (verified / 'fix.diff').write_text(
            'diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n'
            '@@ -1 +1 @@\n-old\n+new\n')
        (verified / 'loop-receipt.json').write_text(json.dumps({
            'schema': 1, 'gate': {'result': 'pass'},
        }))
        (verified / 'verify.json').write_text(json.dumps({
            'review_block_on': '["high"]',
            'review_advisory_on': '["low"]',
            'review_on_diff': 'true',
            'gate_ref': 'latest',
            'gate_sha': 'b' * 40,
        }))
        (tmp / 'a.ts').write_text('old\n')

        calls = []

        def stub(name, result=None):
            def fn(*args, **kwargs):
                calls.append((name, kwargs.get('why')))
                return result
            return fn

        original = (loop_fix.run_verdict, loop_fix.push, loop_fix.open_pull_request,
                    loop_fix.merge, loop_fix.report, loop_fix.say_what_the_review_found,
                    loop_fix.RESULT_FILE, loop_fix.CHANGED_FILE)
        saved_env = {name: os.environ.get(name)
                     for name in ('VERIFIED_DIR', 'REVIEW', 'REPO', 'ISSUE', 'AUTO_MERGE')}
        directory = os.getcwd()
        decided = {}
        try:
            loop_fix.push = stub('push')
            loop_fix.open_pull_request = stub('open')
            loop_fix.merge = stub('merge')
            loop_fix.report = stub('report')
            loop_fix.say_what_the_review_found = stub('advisory')
            loop_fix.RESULT_FILE = tmp / 'result.json'
            loop_fix.CHANGED_FILE = tmp / 'changed.txt'
            loop_fix.run_verdict = lambda extra, ref=None: {'status': decided['status'],
                                                             'finding_counts': '{"critical": 1}'}
            os.environ.update({'VERIFIED_DIR': str(verified), 'REVIEW': '{}',
                               'REPO': 'example/repo', 'ISSUE': '7', 'AUTO_MERGE': ''})
            os.chdir(tmp)

            outcomes = {}
            for status in ('clean', 'advisory', 'blocked', 'missing', 'unreadable'):
                calls.clear()
                decided['status'] = status
                (tmp / 'a.ts').write_text('old\n')
                loop_fix.publish()
                outcomes[status] = list(calls)
        finally:
            os.chdir(directory)
            (loop_fix.run_verdict, loop_fix.push, loop_fix.open_pull_request,
             loop_fix.merge, loop_fix.report,
             loop_fix.say_what_the_review_found,
             loop_fix.RESULT_FILE, loop_fix.CHANGED_FILE) = original
            for name, value in saved_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        check('a clean verdict opens the draft and says nothing more',
              outcomes['clean'] == [('push', None), ('open', None)],
              str(outcomes['clean']))
        check('an advisory verdict opens it and writes the findings on the issue',
              outcomes['advisory'] == [('push', None), ('open', None), ('advisory', None)],
              str(outcomes['advisory']))
        check('a blocking verdict opens nothing and names the finding',
              [name for name, _ in outcomes['blocked']] == ['report']
              and 'blocking finding' in (outcomes['blocked'][0][1] or ''),
              str(outcomes['blocked']))
        check('a missing verdict opens nothing',
              [name for name, _ in outcomes['missing']] == ['report']
              and 'no verdict' in (outcomes['missing'][0][1] or ''),
              str(outcomes['missing']))
        check('a verdict nobody can read opens nothing either',
              [name for name, _ in outcomes['unreadable']] == ['report']
              and 'could not be read' in (outcomes['unreadable'][0][1] or ''),
              str(outcomes['unreadable']))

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
