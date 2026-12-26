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
import importlib.util
import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MARKER = '<!-- agentsmarket-proof -->'
DEFAULT_GLOB = r'\.(test|spec)\.tsx?$'
EMPTY_COUNTS = {'tests': 0, 'assertion': 0, 'green': 0, 'build': 0,
                'runtime': 0, 'unknown': 0}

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


def run_command(command: str, cwd: Path, timeout: int, shell: bool = True):
    try:
        proc = subprocess.run(command, cwd=cwd, shell=shell, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True)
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


def add_worktree(repo_dir: Path, sha: str):
    """A detached worktree for one tree, in its own temp directory."""
    parent = Path(tempfile.mkdtemp(prefix='loop-proof-'))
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
    if run_url:
        lines.extend(['', f'[Run log]({run_url})'])
    return '\n'.join(lines) + '\n'


def run_proof(repo_dir, base: str, head: str, *,
              test_command: str | None = None, setup: str = '',
              working_directory: str = '.', test_re: str | None = None,
              only_prefix: str | None = None, workers: str = '4',
              timeout: int = 1800, project: str = '') -> dict:
    """Measure the changed tests on HEAD and on the base tree."""
    repo_dir = Path(repo_dir).resolve()
    merge_base = git(repo_dir, 'merge-base', base, head).strip()
    changed = parse_name_status(
        git(repo_dir, 'diff', '--name-status', '-M', merge_base, head))
    tests = select_tests(changed, test_re=test_re, only_prefix=only_prefix)
    result = {'schema': 1, 'base': base, 'head': head, 'tests': tests,
              'verdict': 'no-tests', 'proves': False,
              'counts': dict(EMPTY_COUNTS), 'head_rows': [], 'old_rows': []}
    if not tests:
        result['head'] = []
        result['old'] = []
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
            return result

        rel_tests = [posixpath.relpath(test, working_directory)
                     for test in tests]

        def measure(tree: Path, label: str):
            cwd = tree / working_directory
            if setup:
                code, output = run_command(setup, cwd, timeout)
                if code != 0:
                    return None, None, f'setup failed: {output[-500:]}'
            out_file = Path(tempfile.mkstemp(
                prefix=f'loop-proof-{label}-', suffix='.json')[1])
            out_file.unlink(missing_ok=True)
            try:
                rendered = command.format(
                    tests=shlex.join(rel_tests), workers=workers,
                    out=str(out_file), project=project)
                code, output = run_command(rendered, cwd, timeout)
                payload = {}
                if out_file.exists():
                    try:
                        payload = json.loads(out_file.read_text())
                    except ValueError:
                        payload = {}
                return payload, (code, output), None
            finally:
                out_file.unlink(missing_ok=True)

        payload, run, error = measure(head_tree, 'head')
        if error:
            result.update(verdict='error', error=error)
            return result
        if not payload:
            result.update(verdict='error',
                          error=f'the test runner ({runner}) wrote no JSON output')
            return result
        head_rows = suite_statuses(payload, tests)
        result['head_rows'] = head_rows
        head_judged = judge(head_rows, None)
        result['head'] = head_rows
        if head_judged['verdict'] == 'head-failed':
            result.update(verdict='head-failed', proves=False)
            result['old'] = []
            return result

        base_parent, base_tree = add_worktree(repo_dir, merge_base)
        for test in tests:
            blob = subprocess.run(
                ['git', '-C', str(repo_dir), 'show', f'{head}:{test}'],
                capture_output=True)
            if blob.returncode != 0:
                result.update(verdict='error',
                              error=f'cannot restore {test} on the base tree')
                return result
            target = base_tree / test
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob.stdout)

        payload, _, error = measure(base_tree, 'old')
        if error:
            result.update(verdict='error', error=error)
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
            project=args.project)
    except Exception as error:
        result = {'schema': 1, 'base': args.base, 'head': args.head,
                  'tests': [], 'verdict': 'error', 'proves': False,
                  'counts': dict(EMPTY_COUNTS), 'error': str(error)[:500],
                  'head': [], 'old': []}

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
