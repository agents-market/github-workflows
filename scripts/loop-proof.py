#!/usr/bin/env python3
"""The proof gate: do the tests a pull request changed prove the change?

    python3 scripts/loop-proof.py run --repo-dir . --base <sha> --head <sha> \
      --report proof.md --out proof.json

For every changed unit test file in a pull request:

  * run it on the pull request head; it must pass, or the row is not proof;
  * run it on the base (merge-base) tree after restoring only the changed test
    files from the head — the gate's revert rule, every other file is old;
  * ask `scripts/loop-gate.py`'s `classify_red` why it failed.

Only a failure at an assertion (`assertion`) proves the change. A test that
passed on the old code too (`green`), could not run (`build`), stopped at an
old-code crash (`runtime`) or failed for a reason the classifier cannot read
(`unknown`) does not. No model, no key, no network: GitHub only supplies the
diff and the runner.

The report is a comment on the pull request, updated in place by its marker,
and a step summary. Blocking is opt-in (`--block`): the job still reports the
verdict when the pull request has no proof.

shortcut: Node only for runner detection (Jest and Vitest JSON output). A
repository on another stack passes `--test-command` with `{tests}` and `{out}`;
a real plugin system waits for a second stack to ask for it.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MARKER = '<!-- agentsmarket-proof -->'
DEFAULT_GLOB = r'\.(test|spec)\.tsx?$'
EMPTY_COUNTS = {'tests': 0, 'assertion': 0, 'green': 0, 'build': 0,
                'runtime': 0, 'unknown': 0}
PROBE_HELPER = Path(__file__).with_name('loop-probe-ast.mjs')
PROBE_EXTENSIONS = {'.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'}
MUTANT_CAP = 30
MUTANT_TIMEOUT = 120
SIBLING_ROW_CAP = 20
MATRIX_SCENARIO_CAP = 20
MATRIX_CELL_TIMEOUT = 120
PROBE_BUDGET = 900
MATRIX_SPEC = '.agentsmarket/probes/matrix.json'

YIELD_FILE = Path(__file__).with_name('loop-yield.py')


def load_yield():
    """loop-yield.py: one copy of test selection and suite classification."""
    spec = importlib.util.spec_from_file_location('loop_yield', YIELD_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_name_status(text: str) -> list[tuple[str, str]]:
    """`git diff --name-status` lines as (status, path), renames split."""
    changed: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split('\t')
        code = parts[0][0]
        if code == 'R' and len(parts) >= 3:
            changed.append(('removed', parts[1]))
            changed.append(('added', parts[2]))
        elif code == 'C' and len(parts) >= 3:
            changed.append(('added', parts[2]))
        elif code == 'D' and len(parts) >= 2:
            changed.append(('removed', parts[1]))
        elif code == 'A' and len(parts) >= 2:
            changed.append(('added', parts[1]))
        elif len(parts) >= 2:
            changed.append(('modified', parts[1]))
    return changed


def select_tests(changed, test_re=None, only_prefix=None):
    """Changed unit test files, using loop-yield.py's selection."""
    return load_yield().select_test_files(
        changed, test_re=test_re or DEFAULT_GLOB, only_prefix=only_prefix)


def read_policy_tests(repo_dir: Path) -> dict[str, str]:
    """The `tests:` block of `.agentsmarket/loop.yaml`, read without PyYAML."""
    try:
        text = (repo_dir / '.agentsmarket' / 'loop.yaml').read_text()
    except OSError:
        return {}
    values: dict[str, str] = {}
    inside = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not line[0].isspace():
            inside = line.split(':', 1)[0].strip() == 'tests'
            continue
        if not inside or ':' not in line:
            continue
        key, _, value = line.strip().partition(':')
        key = key.strip()
        if key not in ('command', 'setup', 'working_directory', 'glob'):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
            value = value[1:-1]
        values[key] = value
    return values


def package_json(repo_dir: Path) -> dict:
    try:
        data = json.loads((repo_dir / 'package.json').read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def detect_runner(repo_dir: Path) -> tuple[str | None, str]:
    """A Jest or Vitest command template that writes `{out}`, or why not."""
    pkg = package_json(repo_dir)
    deps = {}
    for field in ('dependencies', 'devDependencies'):
        value = pkg.get(field)
        if isinstance(value, dict):
            deps.update(value)
    files = [path.name for path in repo_dir.glob('*') if path.is_file()]
    vitest = 'vitest' in deps or any(name.startswith('vitest.config.') for name in files)
    jest = 'jest' in deps or any(name.startswith('jest.config.') for name in files)
    if not vitest and not jest:
        return None, ('neither Jest nor Vitest was found in package.json; '
                      'set LAZY_PROOF_TEST_COMMAND with {tests} and {out}')
    pnpm = (repo_dir / 'pnpm-lock.yaml').is_file()
    prefix = 'pnpm exec' if pnpm else 'npx --no-install'
    if vitest:
        return (f'{prefix} vitest run --reporter=json --outputFile={{out}} {{tests}}',
                'vitest')
    return (f'{prefix} jest --ci --json --outputFile={{out}} '
            '--runTestsByPath {tests}', 'jest')


def run_command(command: str, cwd: Path, timeout: int, shell: bool = True,
                env: dict | None = None):
    try:
        proc = subprocess.run(command, cwd=cwd, shell=shell, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, env=env)
        return proc.returncode, proc.stdout or ''
    except subprocess.TimeoutExpired as error:
        partial = error.output or ''
        if isinstance(partial, bytes):
            partial = partial.decode(errors='replace')
        return 124, f'{partial}\ntimed out after {timeout}s'


def git(repo_dir: Path, *args: str) -> str:
    done = subprocess.run(['git', '-C', str(repo_dir), *args],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f'git {" ".join(args)} failed: {done.stderr.strip()[-300:]}')
    return done.stdout


def temp_root() -> str | None:
    """Probe worktrees live under the runner temp directory when there is one."""
    root = os.environ.get('RUNNER_TEMP') or os.environ.get('TMPDIR')
    return root if root and Path(root).is_dir() else None


def add_worktree(repo_dir: Path, sha: str):
    """A detached worktree for one tree, in its own temp directory."""
    parent = Path(tempfile.mkdtemp(prefix='loop-proof-', dir=temp_root()))
    tree = parent / 'tree'
    git(repo_dir, 'worktree', 'add', '--detach', '-q', str(tree), sha)
    return parent, tree


def remove_worktree(repo_dir: Path, parent: Path, tree: Path) -> None:
    subprocess.run(['git', '-C', str(repo_dir), 'worktree', 'remove', '--force',
                    str(tree)], capture_output=True, text=True)
    shutil.rmtree(parent, ignore_errors=True)


def suite_statuses(payload: dict, tests: list[str]) -> list[dict]:
    """One passed/failed/missing row per test file from the runner's JSON."""
    by_path: dict[str, dict] = {}
    for result in payload.get('testResults', []) or []:
        name = str(result.get('name', '')).replace('\\', '/')
        by_path[name] = result
    loop_yield = load_yield()
    rows = []
    for test in tests:
        suffix = '/' + test
        name = next((key for key in by_path
                     if key == test or key.endswith(suffix)), None)
        if name is None:
            rows.append({'test': test, 'status': 'missing'})
        elif by_path[name].get('status') == 'passed':
            rows.append({'test': test, 'status': 'passed'})
        else:
            rows.append({'test': test, 'status': 'failed',
                         'detail': loop_yield.suite_message(by_path[name])[-400:]})
    return rows


def judge(head_rows: list[dict], old_rows: list[dict] | None) -> dict:
    """The verdict: only an assertion failing on the old code proves the change."""
    if not head_rows:
        return {'verdict': 'no-tests', 'proves': False,
                'counts': dict(EMPTY_COUNTS), 'head': [], 'old': []}
    if any(row.get('status') != 'passed' for row in head_rows):
        return {'verdict': 'head-failed', 'proves': False,
                'counts': dict(EMPTY_COUNTS), 'head': head_rows, 'old': []}
    counts = dict(EMPTY_COUNTS)
    counts['tests'] = len(old_rows or [])
    for row in old_rows or []:
        cls = row.get('class') or 'unknown'
        if cls in counts:
            counts[cls] += 1
    proves = counts['assertion'] > 0
    return {'verdict': 'proved' if proves else 'no-proof', 'proves': proves,
            'counts': counts, 'head': head_rows, 'old': old_rows or []}


def _probe_mutation_entry(status: str = 'skipped', reason: str = '') -> dict:
    return {'status': status, 'reason': reason, 'duration_ms': 0,
            'generated': 0, 'killed': 0, 'survived': 0, 'unstable': 0,
            'skipped': 0, 'rows': []}


def _probe_siblings_entry(status: str = 'skipped', reason: str = '') -> dict:
    return {'status': status, 'reason': reason, 'duration_ms': 0,
            'total': 0, 'rows': []}


def _probe_matrix_entry(status: str = 'skipped', reason: str = '') -> dict:
    return {'status': status, 'reason': reason, 'duration_ms': 0,
            'scenarios': 0, 'differences': []}


def skipped_probes(mutation: bool = False, siblings: bool = False,
                   matrix: bool = False, reason: str = '') -> dict:
    """Every requested probe, explicitly skipped with the reason."""
    probes = {}
    if mutation:
        probes['mutation'] = _probe_mutation_entry('skipped', reason)
    if siblings:
        probes['siblings'] = _probe_siblings_entry('skipped', reason)
    if matrix:
        probes['matrix'] = _probe_matrix_entry('skipped', reason)
    return probes


def select_source_files(changed, tests, test_re=None):
    """Changed TS/JS source files, and changed files of another stack."""
    test_re = test_re or DEFAULT_GLOB
    test_set = set(tests)
    supported: list[str] = []
    unsupported: list[str] = []
    for status, path in changed:
        if status == 'removed' or path in test_set:
            continue
        if path.endswith(('.d.ts', '.d.mts', '.d.cts')):
            continue
        try:
            if re.search(test_re, path):
                continue
        except re.error:
            pass
        if posixpath.splitext(path)[1].lower() in PROBE_EXTENSIONS:
            if path not in supported:
                supported.append(path)
        elif path not in unsupported:
            unsupported.append(path)
    return supported, unsupported


def run_probe_helper(repo_dir: Path, *args: str) -> dict:
    env = dict(os.environ)
    env.setdefault('PROBE_REPO_DIR', str(repo_dir))
    try:
        proc = subprocess.run(['node', str(PROBE_HELPER), *args],
                              capture_output=True, text=True, env=env,
                              timeout=120)
    except FileNotFoundError:
        raise RuntimeError('node is not installed; probes need a Node runtime')
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or '').strip()[-300:]
        raise RuntimeError(f'probe parser failed: {detail}')
    try:
        return json.loads(proc.stdout)
    except ValueError as error:
        raise RuntimeError(f'probe parser wrote invalid JSON: {error}')


def probe_env(extra: dict | None = None) -> dict:
    """The environment a probe command gets: no tokens or provider keys."""
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in ('GITHUB_TOKEN', 'GH_TOKEN'):
            continue
        if 'SECRET' in upper or upper.endswith('_TOKEN') or 'PASSWORD' in upper:
            continue
        if upper.startswith(('MINIMAX_', 'OPENROUTER_', 'OPENCODE_')):
            continue
        env[key] = value
    if extra:
        env.update({key: str(value) for key, value in extra.items()})
    return env


def _input_string(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)


def materialize_inputs(inputs, scenario_dir: Path):
    """Write the input shapes of one matrix scenario; return env and unsets."""
    values: dict[str, str] = {}
    unset: list[str] = []
    if inputs is None:
        return values, unset
    if not isinstance(inputs, dict):
        raise ValueError('scenario inputs must be an object')
    for raw_name, spec in inputs.items():
        name = str(raw_name)
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            raise ValueError(f'input name {name!r} is not an environment variable name')
        if spec is None:
            unset.append(name)
            continue
        if isinstance(spec, dict):
            shape = spec.get('shape')
            if shape == 'unset':
                unset.append(name)
                continue
            target = scenario_dir / 'inputs' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if shape in ('file', 'empty-file'):
                content = '' if shape == 'empty-file' else _input_string(spec.get('content', ''))
                target.write_text(content, encoding='utf-8')
                values[name] = str(target)
            elif shape == 'dir':
                target.mkdir(parents=True, exist_ok=True)
                files = spec.get('files') or {}
                if not isinstance(files, dict):
                    raise ValueError(f'input {name}: dir files must be an object')
                for rel, content in files.items():
                    file_path = target / str(rel)
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    file_path.write_text(_input_string(content), encoding='utf-8')
                values[name] = str(target)
            elif shape == 'empty-dir':
                target.mkdir(parents=True, exist_ok=True)
                values[name] = str(target)
            elif shape == 'symlink':
                os.symlink(str(spec.get('target', '')), target)
                values[name] = str(target)
            else:
                raise ValueError(f'input {name}: unknown shape {shape!r}')
        else:
            values[name] = _input_string(spec)
    return values, unset


def normalize_stdout(text: str, tree: Path, scenario_dir: Path) -> str:
    """Stdout with the tree and scenario paths replaced, for base/head compare."""
    normalized = text.replace('\r\n', '\n')
    normalized = normalized.replace(str(scenario_dir / 'out'), '<OUT>')
    normalized = normalized.replace(str(scenario_dir), '<SCENARIO>')
    normalized = normalized.replace(str(tree), '<TREE>')
    normalized = '\n'.join(line.rstrip() for line in normalized.split('\n'))
    normalized = normalized.strip('\n')
    if len(normalized) > 4000:
        return normalized[:4000] + '\n…[truncated]'
    return normalized


def hash_output_dir(path: Path) -> str:
    """A hash over the names and bytes a scenario wrote to PROBE_OUT_DIR."""
    digest = hashlib.sha256()
    if not path.exists():
        return digest.hexdigest()
    items = sorted(path.rglob('*'), key=lambda item: item.relative_to(path).as_posix())
    for item in items:
        rel = item.relative_to(path).as_posix()
        if item.is_symlink():
            digest.update(f'L {rel} {os.readlink(item)}\n'.encode())
        elif item.is_dir():
            digest.update(f'D {rel}\n'.encode())
        else:
            digest.update(f'F {rel} '.encode())
            digest.update(hashlib.sha256(item.read_bytes()).digest())
    return digest.hexdigest()


def test_status_map(payload, tests):
    if not payload:
        return None
    return {row['test']: row['status'] for row in suite_statuses(payload, tests)}


def first_changed_test(left: dict, right: dict) -> str:
    for key in sorted(set(left) | set(right)):
        if left.get(key) != right.get(key):
            return key
    return ''


def run_mutation_probe(repo_dir: Path, base_tree: Path, head_tree: Path,
                       source_files: list[str], tests: list[str], run_tests,
                       budget: int = PROBE_BUDGET,
                       mutant_timeout: int = MUTANT_TIMEOUT) -> dict:
    """Generate one-line mutants in changed functions and see which tests kill them."""
    started = time.monotonic()
    deadline = started + budget
    entry = _probe_mutation_entry('ran')
    outdir = Path(tempfile.mkdtemp(prefix='loop-probe-mut-', dir=temp_root()))
    try:
        candidates: list[dict] = []
        for index, rel in enumerate(source_files):
            head_file = head_tree / rel
            if not head_file.is_file():
                continue
            base_file = base_tree / rel
            data = run_probe_helper(
                repo_dir, 'mutants', str(outdir / f'f{index}'),
                str(base_file) if base_file.is_file() else '', str(head_file), rel)
            candidates.extend(data.get('candidates') or [])

        rows: list[dict] = []
        runnable: list[tuple[dict, dict]] = []
        for candidate in candidates:
            row = {
                'file': candidate.get('file', ''),
                'line': candidate.get('line', 0),
                'operator': candidate.get('operator', ''),
                'function': candidate.get('function', ''),
                'outcome': 'skipped',
                'killed_by': [],
                'reason': candidate.get('reason', ''),
            }
            rows.append(row)
            if not candidate.get('valid'):
                continue
            if len(runnable) >= MUTANT_CAP:
                row['reason'] = 'cap reached'
                continue
            runnable.append((row, candidate))
        entry['generated'] = len(rows)

        if runnable:
            def measure(tree: Path, limit: int):
                payload, _ = run_tests(tree, limit)
                return test_status_map(payload, tests)

            first = measure(head_tree, mutant_timeout)
            second = measure(head_tree, mutant_timeout)
            control_error = ''
            if first is None or second is None:
                control_error = 'flaky control: an unmutated run wrote no test result'
            else:
                failed = [name for name, status in sorted(first.items())
                          if status != 'passed']
                if failed:
                    control_error = f'flaky control: unmutated test failed: {failed[0]}'
                elif first != second:
                    changed = first_changed_test(first, second)
                    control_error = f'flaky control: {changed} changed between runs'
            if not control_error:
                for rel in list(dict.fromkeys(row['file'] for row, _ in runnable)):
                    target = head_tree / rel
                    original = target.read_bytes()
                    try:
                        target.write_bytes(original + b'\n// loop-proof null mutant\n')
                        statuses = measure(head_tree, mutant_timeout)
                    finally:
                        target.write_bytes(original)
                    if statuses is None:
                        control_error = f'flaky control: null mutant in {rel} wrote no result'
                        break
                    if statuses != first:
                        changed = first_changed_test(first, statuses)
                        control_error = (f'flaky control: null mutant in {rel} '
                                         f'changed {changed or "results"}')
                        break

            if control_error:
                entry['status'] = 'flaky'
                entry['reason'] = control_error
                for row, _ in runnable:
                    row['outcome'] = 'unstable'
                    row['reason'] = 'control failed'
            else:
                for row, candidate in runnable:
                    if time.monotonic() >= deadline:
                        row['outcome'] = 'skipped'
                        row['reason'] = 'time budget reached'
                        continue
                    target = head_tree / row['file']
                    original = target.read_bytes()
                    try:
                        mutated = Path(candidate['mutated_path']).read_text(encoding='utf-8')
                        target.write_text(mutated, encoding='utf-8')
                        limit = max(1, min(mutant_timeout, int(deadline - time.monotonic())))
                        first = measure(head_tree, limit)
                        if first is None:
                            row['outcome'] = 'unstable'
                            row['reason'] = 'test runner wrote no result'
                            continue
                        if all(status == 'passed' for status in first.values()):
                            row['outcome'] = 'survived'
                            continue
                        limit = max(1, min(mutant_timeout, int(deadline - time.monotonic())))
                        second = measure(head_tree, limit)
                        if second is None:
                            row['outcome'] = 'unstable'
                            row['reason'] = 'kill did not reproduce: no test result'
                            continue
                        if all(status == 'passed' for status in second.values()):
                            row['outcome'] = 'unstable'
                            row['reason'] = 'kill did not reproduce on rerun'
                            continue
                        failed_first = [name for name, status in sorted(first.items())
                                        if status != 'passed']
                        failed_second = [name for name, status in sorted(second.items())
                                         if status != 'passed']
                        row['outcome'] = 'killed'
                        row['killed_by'] = sorted(set(failed_first) | set(failed_second))
                    finally:
                        target.write_bytes(original)

        for row in rows:
            outcome = row.get('outcome')
            if outcome == 'killed':
                entry['killed'] += 1
            elif outcome == 'survived':
                entry['survived'] += 1
            elif outcome == 'unstable':
                entry['unstable'] += 1
            else:
                entry['skipped'] += 1
        entry['rows'] = rows
        return entry
    finally:
        shutil.rmtree(outdir, ignore_errors=True)
        entry['duration_ms'] = int((time.monotonic() - started) * 1000)


def run_siblings_probe(repo_dir: Path, base_tree: Path, head_tree: Path,
                       source_files: list[str]) -> dict:
    """Sibling functions in the same file missing a guard added elsewhere."""
    started = time.monotonic()
    entry = _probe_siblings_entry('ran')
    rows: list[dict] = []
    total = 0
    for rel in source_files:
        head_file = head_tree / rel
        if not head_file.is_file():
            continue
        base_file = base_tree / rel
        data = run_probe_helper(
            repo_dir, 'siblings',
            str(base_file) if base_file.is_file() else '', str(head_file), rel)
        file_rows = data.get('rows') or []
        total += len(file_rows)
        rows.extend(file_rows)
    entry['total'] = total
    entry['rows'] = rows[:SIBLING_ROW_CAP]
    entry['duration_ms'] = int((time.monotonic() - started) * 1000)
    return entry


def run_matrix_probe(repo_dir: Path, merge_base: str, head: str, setup: str,
                     working_directory: str, spec: str,
                     budget: int = PROBE_BUDGET) -> dict:
    """Run the repo's matrix scenarios on fresh base and head trees."""
    started = time.monotonic()
    deadline = started + budget
    entry = _probe_matrix_entry('ran')
    spec_path = repo_dir / spec
    if not spec_path.is_file():
        entry.update(status='skipped', reason=f'no matrix spec at {spec}',
                     duration_ms=int((time.monotonic() - started) * 1000))
        return entry
    try:
        doc = json.loads(spec_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        entry.update(status='error', reason=f'matrix spec is not valid JSON: {error}',
                     duration_ms=int((time.monotonic() - started) * 1000))
        return entry
    scenarios = doc.get('scenarios') if isinstance(doc, dict) else None
    if not isinstance(scenarios, list):
        entry.update(status='error', reason='matrix spec has no scenarios list',
                     duration_ms=int((time.monotonic() - started) * 1000))
        return entry
    working_directory = working_directory or '.'
    count = 0
    try:
        for index, scenario in enumerate(scenarios[:MATRIX_SCENARIO_CAP]):
            if time.monotonic() >= deadline:
                entry['reason'] = 'time budget reached'
                break
            if (not isinstance(scenario, dict)
                    or not isinstance(scenario.get('id'), str)
                    or not isinstance(scenario.get('cmd'), str)):
                entry.update(status='error',
                             reason=f'matrix scenario {index} needs string id and cmd')
                return entry
            sid = scenario['id']
            cmd = scenario['cmd']
            inputs = scenario.get('inputs') or {}
            count += 1
            base_parent = head_parent = None
            try:
                base_parent, base_tree = add_worktree(repo_dir, merge_base)
                head_parent, head_tree = add_worktree(repo_dir, head)
                if setup:
                    for label, tree in (('base', base_tree), ('head', head_tree)):
                        code, output = run_command(
                            setup, tree / working_directory,
                            max(1, int(deadline - time.monotonic())),
                            env=probe_env())
                        if code != 0:
                            raise RuntimeError(
                                f'setup failed on the {label} tree: {output[-300:]}')
                results = {}
                for label, tree in (('base', base_tree), ('head', head_tree)):
                    if time.monotonic() >= deadline:
                        raise RuntimeError('time budget reached')
                    scenario_dir = Path(tempfile.mkdtemp(
                        prefix=f'loop-probe-matrix-{label}-', dir=temp_root()))
                    try:
                        values, unset = materialize_inputs(inputs, scenario_dir)
                        out_dir = scenario_dir / 'out'
                        out_dir.mkdir(parents=True, exist_ok=True)
                        env = probe_env(values)
                        for name in unset:
                            env.pop(name, None)
                        env['PROBE_OUT_DIR'] = str(out_dir)
                        env['PROBE_SCENARIO_ID'] = sid
                        env['PROBE_MATRIX_INPUTS'] = json.dumps(inputs, sort_keys=True)
                        limit = max(1, min(MATRIX_CELL_TIMEOUT,
                                           int(deadline - time.monotonic())))
                        code, output = run_command(cmd, tree, limit, env=env)
                        results[label] = {
                            'exit': code,
                            'stdout': normalize_stdout(output, tree, scenario_dir),
                            'out_hash': hash_output_dir(out_dir),
                        }
                    finally:
                        shutil.rmtree(scenario_dir, ignore_errors=True)
                if results['base'] != results['head']:
                    entry['differences'].append({
                        'id': sid, 'cmd': cmd, 'inputs': inputs,
                        'base': results['base'], 'head': results['head'],
                    })
            finally:
                if base_parent is not None:
                    remove_worktree(repo_dir, base_parent, base_parent / 'tree')
                if head_parent is not None:
                    remove_worktree(repo_dir, head_parent, head_parent / 'tree')
        entry['scenarios'] = count
        return entry
    except Exception as error:
        entry.update(status='error', reason=str(error)[:500])
        return entry
    finally:
        entry['duration_ms'] = int((time.monotonic() - started) * 1000)


def render_probes(probes: dict) -> list[str]:
    if not probes:
        return []
    lines = ['', '## Probes', '',
             'Report-only: probes never change the verdict above and never block the pull request.',
             '']

    def seconds(entry: dict) -> str:
        return f"{entry.get('duration_ms', 0) / 1000:.1f}s"

    mutation = probes.get('mutation')
    if mutation:
        status = mutation.get('status')
        if status in ('skipped', 'error'):
            lines.append(f"Mutation: `{status}` — {mutation.get('reason', '')}")
        else:
            lines.append(
                f"Mutation ({status}): generated {mutation.get('generated', 0)}, "
                f"killed {mutation.get('killed', 0)}, survived {mutation.get('survived', 0)}, "
                f"unstable {mutation.get('unstable', 0)}, skipped {mutation.get('skipped', 0)} "
                f"({seconds(mutation)})")
            if mutation.get('reason'):
                lines.append(f'- {mutation["reason"]}')
            for row in mutation.get('rows', []):
                line = (f"- `{row.get('file')}:{row.get('line')}` "
                        f"`{row.get('operator')}` — {row.get('outcome')}")
                if row.get('killed_by'):
                    line += ' by ' + ', '.join(f'`{name}`' for name in row['killed_by'])
                if row.get('reason') and row.get('outcome') in ('skipped', 'unstable'):
                    line += f" ({row['reason']})"
                lines.append(line)
        lines.append('')

    siblings = probes.get('siblings')
    if siblings:
        status = siblings.get('status')
        if status in ('skipped', 'error'):
            lines.append(f"Siblings: `{status}` — {siblings.get('reason', '')}")
        else:
            lines.append(
                f"Siblings ({status}): {len(siblings.get('rows', []))} row(s) "
                f"of {siblings.get('total', len(siblings.get('rows', [])))} "
                f"candidate(s) ({seconds(siblings)})")
            if siblings.get('reason'):
                lines.append(f'- {siblings["reason"]}')
            for row in siblings.get('rows', []):
                lines.append(
                    f"- `{row.get('file')}:{row.get('line')}` `{row.get('sibling')}` "
                    f"sibling of `{row.get('changed')}` (line {row.get('changed_line')}): "
                    f"missing `{row.get('missing')}`")
        lines.append('')

    matrix = probes.get('matrix')
    if matrix:
        status = matrix.get('status')
        if status in ('skipped', 'error'):
            lines.append(f"Matrix: `{status}` — {matrix.get('reason', '')}")
        else:
            lines.append(
                f"Matrix ({status}): {matrix.get('scenarios', 0)} scenario(s), "
                f"{len(matrix.get('differences', []))} difference(s) ({seconds(matrix)})")
            if matrix.get('reason'):
                lines.append(f'- {matrix["reason"]}')
            for diff in matrix.get('differences', []):
                base = diff.get('base') or {}
                head = diff.get('head') or {}
                lines.append(
                    f"- `{diff.get('id')}`: base exit {base.get('exit')}, "
                    f"head exit {head.get('exit')}; cmd `{diff.get('cmd')}`; "
                    f"inputs `{json.dumps(diff.get('inputs') or {}, sort_keys=True)}`")
        lines.append('')
    return lines


def render_report(result: dict, run_url: str = '') -> str:
    """The pull request comment and step summary for one verdict."""
    verdict = result.get('verdict')
    head_by = {row['test']: row for row in result.get('head', [])}
    old_by = {row['test']: row for row in result.get('old', [])}
    lines = [MARKER, '## Proof gate', '']
    if verdict == 'no-tests':
        lines.append('**Verdict: `no-tests`** — No changed test files in this '
                     'pull request, so there is nothing to prove.')
    elif verdict == 'head-failed':
        failed = [row['test'] for row in result.get('head', [])
                  if row.get('status') != 'passed']
        lines.append('**Verdict: `head-failed`** — the changed tests do not pass '
                     'on this pull request, so no proof was measured.')
        lines.append('')
        lines.append('Failing on HEAD: ' + ', '.join(f'`{name}`' for name in failed))
    elif verdict == 'error':
        lines.append(f"**Verdict: `error`** — {result.get('error', 'the proof could not be measured')}")
    else:
        counts = result.get('counts') or EMPTY_COUNTS
        if verdict == 'proved':
            lines.append(
                f"**Verdict: `proved`** — {counts['assertion']} of {counts['tests']} "
                'changed test files fail on the old code at an assertion.')
        else:
            lines.append(
                '**Verdict: `no-proof`** — the changed tests could not prove this '
                'change: none failed on the old code at an assertion. '
                'A test that passes on the old code too, or fails before it '
                'asserts, guards nothing.')
        lines.append('')
        lines.append('| Test file | On HEAD | On old code |')
        lines.append('|---|---|---|')
        tests = [row['test'] for row in result.get('head', [])] or \
                [row['test'] for row in result.get('old', [])]
        for test in tests:
            head = head_by.get(test, {}).get('status', '—')
            cls = old_by.get(test, {}).get('class', '—')
            label = 'green-on-old' if cls == 'green' else cls
            lines.append(f'| `{test}` | {head} | `{label}` |')
        lines.append('')
        lines.append(
            '`assertion` fails an assertion — proves the change; '
            '`green-on-old` passed on the old code too; '
            '`build` did not run (import, syntax or collection); '
            '`runtime` the old code raised before the test asserted; '
            '`unknown` the failure could not be classified.')
    lines.extend(render_probes(result.get('probes') or {}))
    if run_url:
        lines.extend(['', f'[Run log]({run_url})'])
    return '\n'.join(lines) + '\n'


def run_proof(repo_dir, base: str, head: str, *,
              test_command: str | None = None, setup: str = '',
              working_directory: str = '.', test_re: str | None = None,
              only_prefix: str | None = None, workers: str = '4',
              timeout: int = 1800, project: str = '',
              mutation: bool = False, siblings: bool = False,
              matrix: bool = False, matrix_spec: str = MATRIX_SPEC,
              probe_budget: int = PROBE_BUDGET,
              mutant_timeout: int = MUTANT_TIMEOUT) -> dict:
    """Measure the changed tests on HEAD and on the base tree."""
    repo_dir = Path(repo_dir).resolve()
    merge_base = git(repo_dir, 'merge-base', base, head).strip()
    changed = parse_name_status(
        git(repo_dir, 'diff', '--name-status', '-M', merge_base, head))
    tests = select_tests(changed, test_re=test_re, only_prefix=only_prefix)
    result = {'schema': 1, 'base': base, 'head': head, 'tests': tests,
              'verdict': 'no-tests', 'proves': False,
              'counts': dict(EMPTY_COUNTS), 'head_rows': [], 'old_rows': [],
              'probes': {}}
    requested = mutation or siblings or matrix

    def skip_probes(reason: str) -> None:
        if requested:
            result['probes'] = skipped_probes(mutation, siblings, matrix, reason)

    if not tests:
        result['head'] = []
        result['old'] = []
        skip_probes('no changed test files')
        return result

    working_directory = working_directory or '.'
    loop_yield = load_yield()
    classify = loop_yield.load_classify()
    head_parent = base_parent = None
    try:
        head_parent, head_tree = add_worktree(repo_dir, head)
        command = test_command
        runner = 'configured'
        if not command:
            command, runner = detect_runner(head_tree)
        if not command:
            result.update(verdict='error', error=runner)
            skip_probes(f'proof not measured: {runner}')
            return result

        rel_tests = [posixpath.relpath(test, working_directory)
                     for test in tests]

        def execute_tests(tree: Path, label: str, limit: int):
            cwd = tree / working_directory
            out_file = Path(tempfile.mkstemp(
                prefix=f'loop-proof-{label}-', suffix='.json')[1])
            out_file.unlink(missing_ok=True)
            try:
                rendered = command.format(
                    tests=shlex.join(rel_tests), workers=workers,
                    out=str(out_file), project=project)
                code, output = run_command(rendered, cwd, limit)
                payload = {}
                if out_file.exists():
                    try:
                        payload = json.loads(out_file.read_text())
                    except ValueError:
                        payload = {}
                return payload, (code, output)
            finally:
                out_file.unlink(missing_ok=True)

        def measure(tree: Path, label: str):
            cwd = tree / working_directory
            if setup:
                code, output = run_command(setup, cwd, timeout)
                if code != 0:
                    return None, None, f'setup failed: {output[-500:]}'
            payload, run = execute_tests(tree, label, timeout)
            return payload, run, None

        payload, run, error = measure(head_tree, 'head')
        if error:
            result.update(verdict='error', error=error)
            skip_probes(f'proof not measured: {error}')
            return result
        if not payload:
            message = f'the test runner ({runner}) wrote no JSON output'
            result.update(verdict='error', error=message)
            skip_probes(f'proof not measured: {message}')
            return result
        head_rows = suite_statuses(payload, tests)
        result['head_rows'] = head_rows
        head_judged = judge(head_rows, None)
        result['head'] = head_rows
        if head_judged['verdict'] == 'head-failed':
            result.update(verdict='head-failed', proves=False)
            result['old'] = []
            skip_probes('head tests did not pass')
            return result

        base_parent, base_tree = add_worktree(repo_dir, merge_base)
        for test in tests:
            blob = subprocess.run(
                ['git', '-C', str(repo_dir), 'show', f'{head}:{test}'],
                capture_output=True)
            if blob.returncode != 0:
                message = f'cannot restore {test} on the base tree'
                result.update(verdict='error', error=message)
                skip_probes(f'proof not measured: {message}')
                return result
            target = base_tree / test
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob.stdout)

        payload, _, error = measure(base_tree, 'old')
        if error:
            result.update(verdict='error', error=error)
            skip_probes(f'proof not measured: {error}')
            return result
        if payload:
            old_rows = loop_yield.classify_suites(payload, tests, classify)
        else:
            old_rows = [{'test': test, 'red': True, 'class': 'unknown'}
                        for test in tests]
        result['old_rows'] = old_rows
        result['old'] = old_rows
        judged = judge(head_rows, old_rows)
        result.update(judged)

        if requested:
            source_files, unsupported = select_source_files(changed, tests, test_re)
            if not source_files:
                if unsupported:
                    reason = ('non-TS/JS source changed: '
                              + ', '.join(unsupported[:3]))
                else:
                    reason = 'no changed TS/JS source files'
                skip_probes(reason)
            else:
                probes = {}
                if mutation:
                    try:
                        probes['mutation'] = run_mutation_probe(
                            repo_dir, base_tree, head_tree, source_files, tests,
                            lambda tree, limit: execute_tests(tree, 'probe', limit),
                            budget=probe_budget, mutant_timeout=mutant_timeout)
                    except Exception as probe_error:
                        probes['mutation'] = _probe_mutation_entry(
                            'error', str(probe_error)[:500])
                if siblings:
                    try:
                        probes['siblings'] = run_siblings_probe(
                            repo_dir, base_tree, head_tree, source_files)
                    except Exception as probe_error:
                        probes['siblings'] = _probe_siblings_entry(
                            'error', str(probe_error)[:500])
                if matrix:
                    try:
                        probes['matrix'] = run_matrix_probe(
                            repo_dir, merge_base, head, setup,
                            working_directory, matrix_spec, budget=probe_budget)
                    except Exception as probe_error:
                        probes['matrix'] = _probe_matrix_entry(
                            'error', str(probe_error)[:500])
                result['probes'] = probes
        return result
    finally:
        if head_parent is not None:
            remove_worktree(repo_dir, head_parent, head_parent / 'tree')
        if base_parent is not None:
            remove_worktree(repo_dir, base_parent, base_parent / 'tree')


def gh(args: list[str], input_text: str | None = None):
    """Run one gh CLI call; input_text is sent as the JSON request body."""
    command = ['gh', *args]
    tmp = None
    if input_text is not None:
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        handle.write(input_text)
        handle.close()
        tmp = handle.name
        command.extend(['--input', tmp])
    try:
        proc = subprocess.run(command, capture_output=True, text=True)
        return proc.returncode, proc.stdout
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def post_comment(repo: str, pr: int, body: str, gh_run=gh) -> None:
    """Create the proof comment, or update the one carrying the marker."""
    code, out = gh_run(['api', '--paginate', '--slurp',
                        f'repos/{repo}/issues/{pr}/comments'])
    if code != 0:
        raise RuntimeError('cannot list pull request comments')
    pages = json.loads(out or '[]')
    comments = []
    for page in pages:
        if isinstance(page, list):
            comments.extend(page)
        elif isinstance(page, dict):
            comments.append(page)
    existing = next(
        (comment for comment in comments
         if MARKER in str(comment.get('body', ''))), None)
    payload = json.dumps({'body': body})
    if existing:
        args = ['api', '-X', 'PATCH',
                f"repos/{repo}/issues/comments/{existing.get('id')}"]
    else:
        args = ['api', '-X', 'POST', f'repos/{repo}/issues/{pr}/comments']
    code, _ = gh_run(args, input_text=payload)
    if code != 0:
        raise RuntimeError('cannot write the proof comment')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('--repo-dir', type=Path, default=Path('.'))
    run.add_argument('--base', required=True)
    run.add_argument('--head', required=True)
    run.add_argument('--report', type=Path)
    run.add_argument('--out', type=Path)
    run.add_argument('--test-command')
    run.add_argument('--setup')
    run.add_argument('--working-directory')
    run.add_argument('--glob')
    run.add_argument('--only-prefix')
    run.add_argument('--workers', default='4')
    run.add_argument('--timeout', type=int, default=1800)
    run.add_argument('--project', default='')
    run.add_argument('--block', action='store_true')
    run.add_argument('--mutation', action='store_true')
    run.add_argument('--siblings', action='store_true')
    run.add_argument('--matrix', action='store_true')
    run.add_argument('--matrix-spec', default=MATRIX_SPEC)
    run.add_argument('--probe-budget', type=int, default=PROBE_BUDGET)
    run.add_argument('--mutant-timeout', type=int, default=MUTANT_TIMEOUT)
    comment = sub.add_parser('comment')
    comment.add_argument('--repo', required=True)
    comment.add_argument('--pr', type=int, required=True)
    comment.add_argument('--body-file', type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == 'comment':
        try:
            post_comment(args.repo, args.pr, args.body_file.read_text())
        except Exception as error:
            print(f'::error::{error}')
            return 1
        return 0

    repo_dir = args.repo_dir.resolve()
    policy = read_policy_tests(repo_dir)
    test_command = (args.test_command or os.environ.get('PROOF_TEST_COMMAND')
                    or None)
    setup = args.setup if args.setup is not None else policy.get('setup', '')
    working_directory = (args.working_directory
                         if args.working_directory is not None
                         else policy.get('working_directory') or '.')
    test_re = (args.glob if args.glob is not None
               else policy.get('glob') or DEFAULT_GLOB)
    try:
        result = run_proof(
            repo_dir, args.base, args.head, test_command=test_command,
            setup=setup, working_directory=working_directory,
            test_re=test_re, only_prefix=args.only_prefix or None,
            workers=str(args.workers), timeout=args.timeout,
            project=args.project, mutation=args.mutation,
            siblings=args.siblings, matrix=args.matrix,
            matrix_spec=args.matrix_spec, probe_budget=args.probe_budget,
            mutant_timeout=args.mutant_timeout)
    except Exception as error:
        result = {'schema': 1, 'base': args.base, 'head': args.head,
                  'tests': [], 'verdict': 'error', 'proves': False,
                  'counts': dict(EMPTY_COUNTS), 'error': str(error)[:500],
                  'head': [], 'old': [], 'probes': {}}
        if args.mutation or args.siblings or args.matrix:
            result['probes'] = skipped_probes(
                args.mutation, args.siblings, args.matrix,
                f'proof error: {error}')

    server = os.environ.get('GITHUB_SERVER_URL', 'https://github.com')
    repo_name = os.environ.get('GITHUB_REPOSITORY', '')
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    run_url = (f'{server}/{repo_name}/actions/runs/{run_id}'
               if repo_name and run_id else '')
    report = render_report(result, run_url)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2) + '\n')
    print(f'::notice::proof gate: {result.get("verdict")} '
          f'({result.get("counts", {}).get("assertion", 0)} assertion)')
    if args.block and result.get('verdict') in ('no-proof', 'head-failed'):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
