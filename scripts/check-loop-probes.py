#!/usr/bin/env python3
"""What the proof gate's report-only probes measure, checked hermetically.

    python3 scripts/check-loop-probes.py

The probes are opt-in and never change the assertion-only verdict. Each fixture
below is a throwaway git repository with a tiny node runner (or a passing fake
runner when the probe is the thing under test):

  * mutation generates mutants only in functions changed vs base, reports a
    survived boundary mutant with file:line, names the test that kills one,
    and treats failing/disagreeing controls as flaky with no kills;
  * siblings reports a sibling handler missing an added guard, and stays
    quiet when both have the guard or the function is another family;
  * matrix reports base/head differences with cmd and input shape, detects an
    output-directory difference, and ignores a scenario that fails on both;
  * missing tests/spec, non-TS sources and a bad spec are skipped/error, never
    proof and never a block.
"""
from __future__ import annotations

import importlib.util
import json
import os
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


def init_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'user.name', 'test')
    git(repo, 'config', 'user.email', 'test@example.com')
    return repo


RUNNER = r"""#!/usr/bin/env node
const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');
const out = process.argv[2];
const tests = process.argv.slice(3);
const results = [];
for (const test of tests) {
  const run = spawnSync(process.execPath, [path.resolve(test)], { encoding: 'utf8' });
  results.push({
    name: test,
    status: run.status === 0 ? 'passed' : 'failed',
    message: ((run.stderr || '') + (run.stdout || '')).slice(0, 1200),
  });
}
fs.writeFileSync(out, JSON.stringify({ testResults: results }));
process.exit(results.every((row) => row.status === 'passed') ? 0 : 1);
"""

PASS_RUNNER = r"""#!/usr/bin/env node
const fs = require('fs');
const out = process.argv[2];
const tests = process.argv.slice(3);
const results = tests.map((test) => ({ name: test, status: 'passed' }));
fs.writeFileSync(out, JSON.stringify({ testResults: results }));
"""

VALUE_BASE = """function check(x) {
  return x < 0;
}

function untouched(x) {
  return x > 0;
}

module.exports = { check, untouched };
"""

VALUE_HEAD = VALUE_BASE.replace('return x < 0;', 'return x > 0;')

TEST_CHECK_ONE = """const { check } = require('../src/value.js');
if (check(1) !== true) {
  const error = new Error('expected check(1) to be true');
  error.name = 'AssertionError';
  throw error;
}
"""

TEST_CHECK_BOUNDARY = TEST_CHECK_ONE + """if (check(0) !== false) {
  const error = new Error('expected check(0) to be false');
  error.name = 'AssertionError';
  throw error;
}
"""

HANDLERS_BASE = """function handleUser(session) {
  return session.user;
}

function handleAdmin(session) {
  return session.admin;
}

function unrelated(other) {
  return other.flag;
}

module.exports = { handleUser, handleAdmin, unrelated };
"""


def test_mutation(root: Path, runner: Path) -> None:
    command = f'node {runner} {{out}} {{tests}}'
    repo = init_repo(root, 'mutation')
    base = commit(repo, {
        'src/value.js': VALUE_BASE,
        'test/value.test.js': '// old test\n',
    }, 'base')
    head = commit(repo, {
        'src/value.js': VALUE_HEAD,
        'test/value.test.js': TEST_CHECK_ONE,
    }, 'head')
    result = loop_proof.run_proof(
        repo, base, head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, mutation=True)
    check('mutation: the proof verdict stays proved with a survived mutant',
          result['verdict'] == 'proved',
          repr({key: result.get(key) for key in ('verdict', 'counts')}))
    mutation = (result.get('probes') or {}).get('mutation') or {}
    check('mutation: status ran and one mutant generated',
          mutation.get('status') == 'ran' and mutation.get('generated') == 1,
          repr(mutation))
    rows = mutation.get('rows') or []
    check('mutation: boundary > -> >= survived with file:line',
          mutation.get('survived') == 1 and mutation.get('killed') == 0
          and any(row.get('file') == 'src/value.js' and row.get('line') == 2
                  and row.get('operator') == '> -> >='
                  and row.get('outcome') == 'survived' for row in rows),
          repr(rows))
    check('mutation: unchanged function produced no mutants',
          all(row.get('function') == 'check' and row.get('line') != 6
              for row in rows), repr(rows))
    report = loop_proof.render_report(result)
    check('mutation: rows appear in the report Probes section',
          '## Probes' in report and 'src/value.js:2' in report
          and 'survived' in report, report)

    # A test asserting the boundary kills the same mutant; the failing test is
    # named, and a kill that does not reproduce is not counted.
    kill_repo = init_repo(root, 'mutation-kill')
    kill_base = commit(kill_repo, {
        'src/value.js': VALUE_BASE,
        'test/value.test.js': '// old test\n',
    }, 'base')
    kill_head = commit(kill_repo, {
        'src/value.js': VALUE_HEAD,
        'test/value.test.js': TEST_CHECK_BOUNDARY,
    }, 'head')
    killed = loop_proof.run_proof(
        kill_repo, kill_base, kill_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, mutation=True)
    killed_probe = (killed.get('probes') or {}).get('mutation') or {}
    killed_rows = killed_probe.get('rows') or []
    check('mutation: a test asserting the boundary kills the mutant',
          killed_probe.get('killed') == 1 and killed_probe.get('survived') == 0
          and killed_rows[0].get('outcome') == 'killed', repr(killed_probe))
    check('mutation: killed_by names the test that killed it',
          killed_rows[0].get('killed_by') == ['test/value.test.js'],
          repr(killed_rows))

    # A control that disagrees between its two unmutated runs is flaky: the
    # flaky test is named and no mutant is counted as killed.
    flaky_repo = init_repo(root, 'mutation-flaky')
    flaky_base = commit(flaky_repo, {
        'src/value.js': VALUE_BASE,
        'test/value.test.js': '// old test\n',
    }, 'base')
    flaky_head = commit(flaky_repo, {
        'src/value.js': VALUE_HEAD,
        'test/value.test.js': TEST_CHECK_ONE,
    }, 'head')
    state = root / 'flaky-state.txt'
    flaky_runner = root / 'flaky-runner.js'
    flaky_runner.write_text(RUNNER.replace(
        "fs.writeFileSync(out, JSON.stringify({ testResults: results }));\n"
        "process.exit(results.every((row) => row.status === 'passed') ? 0 : 1);",
        f"""const state = {json.dumps(str(state))};
let count = 0;
try {{ count = Number(fs.readFileSync(state, 'utf8')) || 0; }} catch {{}}
count += 1;
fs.writeFileSync(state, String(count));
if (count === 4 && results.length > 0) {{
  results[0].status = 'failed';
  results[0].message = 'AssertionError: flaky control';
}}
fs.writeFileSync(out, JSON.stringify({{ testResults: results }}));
process.exit(results.every((row) => row.status === 'passed') ? 0 : 1);"""))
    flaky = loop_proof.run_proof(
        flaky_repo, flaky_base, flaky_head,
        test_command=f'node {flaky_runner} {{out}} {{tests}}', setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, mutation=True)
    flaky_probe = (flaky.get('probes') or {}).get('mutation') or {}
    check('mutation: disagreeing controls are flaky and name the test',
          flaky_probe.get('status') == 'flaky'
          and 'test/value.test.js' in str(flaky_probe.get('reason', '')),
          repr(flaky_probe))
    check('mutation: flaky controls count no kills',
          flaky_probe.get('killed') == 0 and flaky_probe.get('survived') == 0
          and flaky_probe.get('unstable') == 1,
          repr(flaky_probe))

    # CLI: --block governs the assertion verdict only; a survived mutant with
    # a proved verdict exits 0 and writes probes into --out JSON and report.
    out_path = root / 'cli-proof.json'
    report_path = root / 'cli-proof.md'
    cli = subprocess.run([
        sys.executable, str(HERE / 'loop-proof.py'), 'run',
        '--repo-dir', str(repo), '--base', base, '--head', head,
        '--test-command', command, '--glob', r'\.test\.js$',
        '--mutation', '--block', '--out', str(out_path),
        '--report', str(report_path),
    ], capture_output=True, text=True)
    written = json.loads(out_path.read_text()) if out_path.exists() else {}
    check('cli: a survived mutant never fails --block when the verdict is proved',
          cli.returncode == 0
          and (written.get('probes') or {}).get('mutation', {}).get('survived') == 1,
          cli.stdout + cli.stderr + repr(written.get('probes')))
    check('cli: the out JSON and report carry the probes',
          written.get('probes', {}).get('mutation', {}).get('status') == 'ran'
          and '## Probes' in report_path.read_text()
          if report_path.exists() else False,
          str(report_path))


def test_mutation_skips(root: Path, pass_runner: Path) -> None:
    repo = init_repo(root, 'no-tests')
    base = commit(repo, {'src/value.js': VALUE_BASE}, 'base')
    head = commit(repo, {'src/value.js': VALUE_HEAD}, 'head')
    result = loop_proof.run_proof(
        repo, base, head, test_command=f'node {pass_runner} {{out}} {{tests}}',
        setup='', working_directory='.', test_re=r'\.test\.js$',
        only_prefix=None, workers='1', timeout=60, mutation=True)
    mutation = (result.get('probes') or {}).get('mutation') or {}
    check('mutation: no changed tests is skipped with a reason',
          result['verdict'] == 'no-tests'
          and mutation.get('status') == 'skipped'
          and 'no changed test files' in str(mutation.get('reason', '')),
          repr(mutation))

    other = init_repo(root, 'non-ts')
    other_base = commit(other, {
        'src/app.py': 'def check(x):\n    return x < 0\n',
        'test/app.test.js': '// old\n',
    }, 'base')
    other_head = commit(other, {
        'src/app.py': 'def check(x):\n    return x > 0\n',
        'test/app.test.js': '// new\n',
    }, 'head')
    non_ts = loop_proof.run_proof(
        other, other_base, other_head,
        test_command=f'node {pass_runner} {{out}} {{tests}}', setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, mutation=True, siblings=True)
    non_ts_mutation = (non_ts.get('probes') or {}).get('mutation') or {}
    check('mutation: a non-TS/JS source stack is skipped with the reason',
          non_ts_mutation.get('status') == 'skipped'
          and 'non-TS/JS' in str(non_ts_mutation.get('reason', ''))
          and 'src/app.py' in str(non_ts_mutation.get('reason', '')),
          repr(non_ts.get('probes')))


def test_siblings(root: Path, pass_runner: Path) -> None:
    command = f'node {pass_runner} {{out}} {{tests}}'
    repo = init_repo(root, 'siblings')
    base = commit(repo, {
        'src/handlers.js': HANDLERS_BASE,
        'test/handlers.test.js': '// old\n',
    }, 'base')
    head_src = HANDLERS_BASE.replace(
        'function handleUser(session) {\n  return session.user;',
        'function handleUser(session) {\n  if (!session.valid) return false;\n  return session.user;')
    head = commit(repo, {
        'src/handlers.js': head_src,
        'test/handlers.test.js': '// new\n',
    }, 'head')
    result = loop_proof.run_proof(
        repo, base, head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, siblings=True)
    siblings = (result.get('probes') or {}).get('siblings') or {}
    rows = siblings.get('rows') or []
    check('siblings: one row for the sibling handler missing the guard',
          siblings.get('status') == 'ran' and len(rows) == 1
          and rows[0].get('file') == 'src/handlers.js'
          and rows[0].get('sibling') == 'handleAdmin'
          and rows[0].get('changed') == 'handleUser'
          and rows[0].get('missing') == '!session.valid',
          repr(siblings))
    check('siblings: unrelated family gets no row',
          all(row.get('sibling') != 'unrelated' for row in rows),
          repr(rows))
    report = loop_proof.render_report(result)
    check('siblings: report shows the sibling and missing guard',
          'sibling of' in report and 'handleAdmin' in report
          and '!session.valid' in report, report)

    both_repo = init_repo(root, 'siblings-both')
    both_base = commit(both_repo, {
        'src/handlers.js': HANDLERS_BASE,
        'test/handlers.test.js': '// old\n',
    }, 'base')
    both_src = HANDLERS_BASE.replace(
        'function handleUser(session) {\n  return session.user;',
        'function handleUser(session) {\n  if (!session.valid) return false;\n  return session.user;'
    ).replace(
        'function handleAdmin(session) {\n  return session.admin;',
        'function handleAdmin(session) {\n  if (!session.valid) return false;\n  return session.admin;')
    both_head = commit(both_repo, {
        'src/handlers.js': both_src,
        'test/handlers.test.js': '// new\n',
    }, 'head')
    both = loop_proof.run_proof(
        both_repo, both_base, both_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, siblings=True)
    both_probe = (both.get('probes') or {}).get('siblings') or {}
    check('siblings: guard added to both handlers produces no rows',
          both_probe.get('status') == 'ran' and both_probe.get('rows') == [],
          repr(both_probe))

    other_repo = init_repo(root, 'siblings-unrelated')
    other_base = commit(other_repo, {
        'src/family.js': ('function handleA(lock) {\n  return lock.id;\n}\n\n'
                          'function handleB(other) {\n  return other.id;\n}\n'),
        'test/family.test.js': '// old\n',
    }, 'base')
    other_src = ('function handleA(lock) {\n  if (!lock.ok) return false;\n  return lock.id;\n}\n\n'
                 'function handleB(other) {\n  return other.id;\n}\n')
    other_head = commit(other_repo, {
        'src/family.js': other_src,
        'test/family.test.js': '// new\n',
    }, 'head')
    other = loop_proof.run_proof(
        other_repo, other_base, other_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, siblings=True)
    other_probe = (other.get('probes') or {}).get('siblings') or {}
    check('siblings: a family that does not share the object has no rows',
          other_probe.get('status') == 'ran' and other_probe.get('rows') == [],
          repr(other_probe))


CHECK_JS = """const { accepts } = require('./src/mode.js');
const fs = require('fs');
const target = process.env.TARGET;
if (!target || !fs.existsSync(target)) process.exit(2);
process.stdout.write(`accepts=${accepts()}\\n`);
process.exit(accepts() ? 0 : 1);
"""

WRITE_JS = """const { accepts } = require('./src/mode.js');
const fs = require('fs');
const path = require('path');
fs.writeFileSync(path.join(process.env.PROBE_OUT_DIR, 'out.txt'), accepts() ? 'yes' : 'no');
process.stdout.write('done\\n');
"""

MODE_TRUE = "module.exports = { accepts: () => true };\n"
MODE_FALSE = "module.exports = { accepts: () => false };\n"


def matrix_repo(root: Path, name: str, base_mode: str, head_mode: str,
                spec: str | None) -> tuple[Path, str, str]:
    repo = init_repo(root, name)
    base = commit(repo, {
        'src/mode.js': base_mode,
        'check.js': CHECK_JS,
        'write.js': WRITE_JS,
        'test/mode.test.js': '// old\n',
    }, 'base')
    files = {
        'src/mode.js': head_mode,
        'test/mode.test.js': '// new\n',
    }
    if spec is not None:
        files['.agentsmarket/probes/matrix.json'] = spec
    head = commit(repo, files, 'head')
    return repo, base, head


def test_matrix(root: Path, pass_runner: Path) -> None:
    command = f'node {pass_runner} {{out}} {{tests}}'
    spec = json.dumps({'scenarios': [
        {'id': 'strict-file', 'cmd': 'node check.js',
         'inputs': {'TARGET': {'shape': 'file', 'content': 'x'}}},
        {'id': 'write-out', 'cmd': 'node write.js', 'inputs': {}},
    ]})
    repo, base, head = matrix_repo(root, 'matrix-diff', MODE_TRUE, MODE_FALSE, spec)
    result = loop_proof.run_proof(
        repo, base, head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, matrix=True)
    check('matrix: the proof verdict is unchanged by matrix differences',
          result['verdict'] == 'no-proof', repr(result.get('verdict')))
    matrix = (result.get('probes') or {}).get('matrix') or {}
    diffs = matrix.get('differences') or []
    check('matrix: status ran with two scenarios and two differences',
          matrix.get('status') == 'ran' and matrix.get('scenarios') == 2
          and len(diffs) == 2, repr(matrix))
    strict = next((diff for diff in diffs if diff.get('id') == 'strict-file'), {})
    check('matrix: a base/head difference carries cmd and input shape',
          strict.get('cmd') == 'node check.js'
          and strict.get('inputs') == {'TARGET': {'shape': 'file', 'content': 'x'}}
          and strict.get('base', {}).get('exit') == 0
          and strict.get('head', {}).get('exit') == 1
          and strict.get('base', {}).get('stdout') == 'accepts=true'
          and strict.get('head', {}).get('stdout') == 'accepts=false',
          repr(strict))
    write = next((diff for diff in diffs if diff.get('id') == 'write-out'), {})
    check('matrix: an output-directory hash difference is reported',
          write.get('base', {}).get('exit') == 0
          and write.get('head', {}).get('exit') == 0
          and write.get('base', {}).get('stdout') == 'done'
          and write.get('head', {}).get('stdout') == 'done'
          and write.get('base', {}).get('out_hash') != write.get('head', {}).get('out_hash'),
          repr(write))
    report = loop_proof.render_report(result)
    check('matrix: report prints id, cmd and input shape of a difference',
          'strict-file' in report and 'node check.js' in report
          and 'shape' in report and 'file' in report, report)

    same_spec = json.dumps({'scenarios': [
        {'id': 'strict-file', 'cmd': 'node check.js',
         'inputs': {'TARGET': {'shape': 'file', 'content': 'x'}}},
    ]})
    same_repo, same_base, same_head = matrix_repo(
        root, 'matrix-same', MODE_TRUE, 'module.exports = { accepts: () => Boolean(1) };\n',
        same_spec)
    same = loop_proof.run_proof(
        same_repo, same_base, same_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, matrix=True)
    same_probe = (same.get('probes') or {}).get('matrix') or {}
    check('matrix: identical behavior is clean',
          same_probe.get('status') == 'ran' and same_probe.get('scenarios') == 1
          and same_probe.get('differences') == [], repr(same_probe))

    fail_repo, fail_base, fail_head = matrix_repo(
        root, 'matrix-both-fail', MODE_FALSE,
        'module.exports = { accepts: () => !true };\n', same_spec)
    both_fail = loop_proof.run_proof(
        fail_repo, fail_base, fail_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, matrix=True)
    fail_probe = (both_fail.get('probes') or {}).get('matrix') or {}
    check('matrix: a scenario failing on both builds is not a difference',
          fail_probe.get('status') == 'ran' and fail_probe.get('scenarios') == 1
          and fail_probe.get('differences') == [], repr(fail_probe))

    no_spec_repo, no_spec_base, no_spec_head = matrix_repo(
        root, 'matrix-no-spec', MODE_TRUE, MODE_FALSE, None)
    no_spec = loop_proof.run_proof(
        no_spec_repo, no_spec_base, no_spec_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, matrix=True)
    no_spec_probe = (no_spec.get('probes') or {}).get('matrix') or {}
    check('matrix: no spec is skipped with a reason',
          no_spec_probe.get('status') == 'skipped'
          and 'no matrix spec' in str(no_spec_probe.get('reason', '')),
          repr(no_spec_probe))

    bad_repo, bad_base, bad_head = matrix_repo(
        root, 'matrix-bad-spec', MODE_TRUE, MODE_FALSE, '{ not json')
    bad = loop_proof.run_proof(
        bad_repo, bad_base, bad_head, test_command=command, setup='',
        working_directory='.', test_re=r'\.test\.js$', only_prefix=None,
        workers='1', timeout=60, matrix=True)
    bad_probe = (bad.get('probes') or {}).get('matrix') or {}
    check('matrix: a bad spec is an error probe, not proof or a crash',
          bad_probe.get('status') == 'error'
          and 'not valid JSON' in str(bad_probe.get('reason', ''))
          and bad.get('verdict') == 'no-proof',
          repr(bad_probe))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        runner = root / 'runner.js'
        runner.write_text(RUNNER)
        pass_runner = root / 'pass-runner.js'
        pass_runner.write_text(PASS_RUNNER)
        test_mutation(root, runner)
        test_mutation_skips(root, pass_runner)
        test_siblings(root, pass_runner)
        test_matrix(root, pass_runner)

    if failures:
        print(f'{failures} check(s) failed')
        return 1
    print('ok: proof-gate probes report mutation, siblings and matrix without changing the verdict')
    return 0


if __name__ == '__main__':
    sys.exit(main())
