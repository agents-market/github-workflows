#!/usr/bin/env python3
"""What `scripts/loop-proof.py` reports, checked without GitHub or a token.

    python3 scripts/check-loop-proof.py

The proof gate answers one question on a pull request: do the changed tests
fail on the old code for the right reason? The quiet failures are selection,
classification and the comment:

  * a removed test, a non-test file or a file outside the policy glob is not a
    changed test;
  * tests from the pull request are the only files restored on the base tree;
  * only `assertion` proves the change; `green`, `build`, `runtime` and
    `unknown` do not;
  * a head that is not green is reported, not called proof;
  * a comment is updated in place by its marker, never posted twice.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location('loop_proof', HERE / 'loop-proof.py')
loop_proof = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loop_proof)

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(['git', '-C', str(repo), *args],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f'git {" ".join(args)}: {done.stderr}')
    return done.stdout


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD').strip()


def init_repo(root: Path) -> Path:
    repo = root / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'user.name', 'test')
    git(repo, 'config', 'user.email', 'test@example.com')
    return repo


FAKE_RUNNER = """#!/usr/bin/env python3
import json, pathlib, sys
out = sys.argv[1]
tests = sys.argv[2:]
value = pathlib.Path('src/value.ts').read_text()
expected = 'toBe(2)' in pathlib.Path(tests[0]).read_text()
passed = expected and 'return 2' in value
results = []
for test in tests:
    if passed:
        results.append({'name': test, 'status': 'passed'})
    else:
        results.append({
            'name': test,
            'status': 'failed',
            'message': 'expect(received).toBe(expected)\\n\\nAssertionError: expected 2',
        })
pathlib.Path(out).write_text(json.dumps({'testResults': results}))
sys.exit(0 if passed else 1)
"""


def main() -> int:
    changed = loop_proof.parse_name_status(
        'M\tclient/src/a.test.ts\n'
        'A\tclient/src/b.spec.ts\n'
        'D\tclient/src/old.test.ts\n'
        'R100\tclient/src/c.test.ts\tclient/src/d.test.ts\n'
        'M\tclient/src/fixture.ts\n'
    )
    check('parses modified, added, removed and renamed files',
          changed == [
              ('modified', 'client/src/a.test.ts'),
              ('added', 'client/src/b.spec.ts'),
              ('removed', 'client/src/old.test.ts'),
              ('removed', 'client/src/c.test.ts'),
              ('added', 'client/src/d.test.ts'),
              ('modified', 'client/src/fixture.ts'),
          ], repr(changed))

    tests = loop_proof.select_tests(changed, test_re=r'\.(test|spec)\.tsx?$')
    check('selects changed tests and ignores removed, renamed-old and source files',
          tests == ['client/src/a.test.ts', 'client/src/b.spec.ts',
                    'client/src/d.test.ts'], repr(tests))

    head_rows = [
        {'test': 'client/src/a.test.ts', 'status': 'passed'},
        {'test': 'client/src/b.spec.ts', 'status': 'failed'},
    ]
    check('a failing head is head-failed, even with passing tests in it',
          loop_proof.judge(head_rows, None)['verdict'] == 'head-failed')

    old_rows = [
        {'test': 'a.test.ts', 'red': False, 'class': 'green'},
        {'test': 'b.test.ts', 'red': True, 'class': 'build'},
        {'test': 'c.test.ts', 'red': True, 'class': 'runtime'},
    ]
    verdict = loop_proof.judge(head_rows[:0] + [
        {'test': 'a.test.ts', 'status': 'passed'},
        {'test': 'b.test.ts', 'status': 'passed'},
        {'test': 'c.test.ts', 'status': 'passed'},
    ], old_rows)
    check('green-on-old, build and runtime do not prove the change',
          verdict['verdict'] == 'no-proof' and verdict['proves'] is False
          and verdict['counts']['assertion'] == 0, repr(verdict))

    proved = loop_proof.judge(
        [{'test': 'a.test.ts', 'status': 'passed'}],
        [{'test': 'a.test.ts', 'red': True, 'class': 'assertion'}])
    check('one assertion failing on the old code proves the change',
          proved['verdict'] == 'proved' and proved['proves'] is True
          and proved['counts']['assertion'] == 1, repr(proved))

    no_tests = loop_proof.judge([], [])
    check('no changed tests is no-tests, not proof',
          no_tests['verdict'] == 'no-tests' and not no_tests['proves'])

    report = loop_proof.render_report(proved, 'https://example.test/run')
    check('the proved report carries the marker, the test and the class',
          '<!-- agentsmarket-proof -->' in report
          and 'a.test.ts' in report and 'assertion' in report)
    report = loop_proof.render_report(verdict, 'https://example.test/run')
    check('the no-proof report names what would prove the change',
          'green-on-old' in report and 'could not prove' in report.lower())
    report = loop_proof.render_report(no_tests, 'https://example.test/run')
    check('the no-tests report says there is nothing to prove',
          'No changed test files' in report)

    calls = []
    pages = {'value': [[{'id': 42, 'body': '<!-- agentsmarket-proof -->\nold'}]]}

    def fake_gh(args, input_text=None):
        calls.append((args, input_text))
        if '--paginate' in args:
            return 0, json.dumps(pages['value'])
        return 0, '{}'

    loop_proof.post_comment('o/r', 7, '<!-- agentsmarket-proof -->\nnew', fake_gh)
    patch = [c for c in calls if 'PATCH' in c[0]]
    check('an existing proof comment is updated in place',
          len(patch) == 1 and 'repos/o/r/issues/comments/42' in patch[0][0]
          and 'new' in (patch[0][1] or ''), repr(calls))

    calls.clear()
    pages['value'] = [[{'id': 9, 'body': 'someone else'}]]
    loop_proof.post_comment('o/r', 7, '<!-- agentsmarket-proof -->\nnew', fake_gh)
    post = [c for c in calls if 'POST' in c[0]]
    check('a pull request with no proof comment gets one',
          len(post) == 1 and 'repos/o/r/issues/7/comments' in post[0][0],
          repr(calls))

    # End to end in a throwaway repository with a fake test runner: only the
    # changed test travels to the base tree, and only there does it fail.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = init_repo(root)
        base = commit(repo, {
            'src/value.ts': 'export const value = () => {\n  return 1;\n};\n',
            'test/value.test.ts': '// old test passes on both trees\n',
        }, 'base')
        head = commit(repo, {
            'src/value.ts': 'export const value = () => {\n  return 2;\n};\n',
            'test/value.test.ts': 'expect(value()).toBe(2);\n',
        }, 'head')
        runner = root / 'runner.py'
        runner.write_text(FAKE_RUNNER)
        result = loop_proof.run_proof(
            repo, base, head,
            test_command=f'python3 {runner} {{out}} {{tests}}',
            setup='', working_directory='.',
            test_re=r'\.test\.ts$', only_prefix=None,
            workers='1', timeout=60,
        )
        check('a changed test failing on the base tree is assertion proof',
              result['verdict'] == 'proved'
              and result['counts']['assertion'] == 1
              and result['old'][0]['test'] == 'test/value.test.ts', repr(result))
        check('the repository stays untouched after measuring',
              git(repo, 'status', '--porcelain') == ''
              and git(repo, 'rev-parse', 'HEAD').strip() == head)

        # Same test green on both trees: the pull request changes nothing the
        # test can prove.
        base2 = head
        head2 = commit(repo, {
            'src/value.ts': 'export const value = () => {\n  return 2; // same\n};\n',
            'test/value.test.ts': 'expect(value()).toBe(2);\n// touched\n',
        }, 'no-op change')
        result = loop_proof.run_proof(
            repo, base2, head2,
            test_command=f'python3 {runner} {{out}} {{tests}}',
            setup='', working_directory='.',
            test_re=r'\.test\.ts$', only_prefix=None,
            workers='1', timeout=60,
        )
        check('a changed test that passed on base is no-proof',
              result['verdict'] == 'no-proof'
              and result['old'][0]['class'] == 'green', repr(result))

    if failures:
        print(f'{failures} check(s) failed')
        return 1
    print('ok: loop-proof selects, classifies and comments')
    return 0


if __name__ == '__main__':
    sys.exit(main())
