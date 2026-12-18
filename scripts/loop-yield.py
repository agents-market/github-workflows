#!/usr/bin/env python3
"""Measure the gate's claim on merged pull requests the loop did not write.

    python3 scripts/loop-yield.py --repo-dir ~/.cache/sam-tmp/cornerstone \\
      --repo steilerDev/cornerstone --pr 2398 --pr 2406 --only-prefix client/ \\
      --setup 'npm run build -w shared' --project client --workers 4 \\
      --test-command 'node --experimental-vm-modules node_modules/.bin/jest \\
        --selectProjects={project} --runTestsByPath {tests} \\
        --maxWorkers={workers} --ci --silent --json --outputFile={out}' \\
      --out docs/yield.json

For each merged pull request:

  * check out the PR head and run the unit test files it changed; they must
    pass, or the row is not counted;
  * check out the PR base and restore only the changed test files from the
    head — the gate's revert rule: every non-test file is the old code;
  * run the same tests and ask `scripts/loop-gate.py`'s `classify_red` why
    each failed.

All changed test files run in one Jest invocation per tree: Jest isolates
suites, so a failed import in one does not hide another's assertion, and
`--json` gives each suite's own status and message. The clone passed as
`--repo-dir` is disposable: the harness checks out commits in it and runs
`git clean -fd`, and never writes to GitHub.

shortcut: the runner is a command template around Jest's JSON output, not a
plugin system; a repository whose tests cannot print that shape needs another
runner, not another flag.
"""
from __future__ import annotations

import argparse
import collections
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

# Paths that hold no unit tests the gate would run, or tests that need a
# browser and a running application.
EXCLUDED_PREFIXES = ('e2e/', '.claude/', 'wiki/', 'docs/', 'plan/')
TEST_GLOB = r'\.(test|spec)\.tsx?$'


def select_test_files(changed, test_re=TEST_GLOB, only_prefix=None):
    """Changed unit test files from [(status, path)], minus non-unit tests."""
    pattern = re.compile(test_re)
    tests = []
    for status, path in changed:
        if status == 'removed':
            continue
        if any(path.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
            continue
        if only_prefix and not path.startswith(only_prefix):
            continue
        if pattern.search(path):
            tests.append(path)
    return sorted(set(tests))


def suite_message(result):
    """The suite's failure text; Vitest leaves `message` empty and puts it on assertions."""
    message = result.get('message') or ''
    if message:
        return message
    messages = []
    for assertion in result.get('assertionResults') or []:
        messages.extend(assertion.get('failureMessages') or [])
    return '\n'.join(messages)


def classify_suites(payload, tests, classify):
    """One result row per changed test file, from Jest's --json payload.

    A suite that is missing from the payload is `unknown`, not green: the
    runner did not say it passed.
    """
    by_path = {}
    for result in payload.get('testResults', []):
        name = str(result.get('name', '')).replace('\\', '/')
        by_path[name] = result
    rows = []
    for test in tests:
        suffix = '/' + test
        result = next((value for name, value in by_path.items()
                       if name == test or name.endswith(suffix)), None)
        if result is None:
            rows.append({'test': test, 'red': True, 'class': 'unknown'})
        elif result.get('status') == 'passed':
            rows.append({'test': test, 'red': False, 'class': 'green'})
        else:
            rows.append({
                'test': test,
                'red': True,
                'class': classify(suite_message(result)),
            })
    return rows


def summarize(rows):
    """The numbers a table can be built from; only rows with a green head."""
    valid = [row for row in rows
             if row.get('green_on_head') and row.get('results')]
    classes = collections.Counter()
    for row in valid:
        for result in row['results']:
            classes[result['class']] += 1
    tests = sum(len(row['results']) for row in valid)
    return {
        'prs': len(valid),
        'tests': tests,
        'red': tests - classes['green'],
        'assertion': classes['assertion'],
        'runtime': classes['runtime'],
        'build': classes['build'],
        'unknown': classes['unknown'],
        'green': classes['green'],
        'prs_with_assertion': sum(
            1 for row in valid
            if any(result['class'] == 'assertion' for result in row['results'])),
        'skipped': sum(1 for row in rows if row.get('skipped')),
        'not_counted': sum(
            1 for row in rows
            if not row.get('skipped')
            and not (row.get('green_on_head') and row.get('results'))),
    }


def load_classify():
    """classify_red from loop-gate.py, the gate's single copy of the rule."""
    os.environ.setdefault('GITHUB_WORKSPACE', '/')
    os.environ.setdefault('RESULT_FILE', '/dev/null')
    gate = Path(__file__).with_name('loop-gate.py')
    spec = importlib.util.spec_from_file_location('loop_gate', gate)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.classify_red


def run(command, cwd, timeout, shell=False):
    proc = subprocess.run(
        command, cwd=cwd, shell=shell, timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc.returncode, proc.stdout


def git(repo_dir, *args):
    code, out = run(['git', '-C', str(repo_dir), *args], cwd=repo_dir, timeout=180)
    if code != 0:
        raise RuntimeError(f'git {" ".join(args)} failed: {out[-300:]}')
    return out


def gh(*args):
    code, out = run(['gh', *args], cwd=Path.cwd(), timeout=120)
    if code != 0:
        raise RuntimeError(f'gh {" ".join(args)} failed: {out[-300:]}')
    return out


def pull_request(repo, pr):
    meta = json.loads(gh('api', f'repos/{repo}/pulls/{pr}'))
    files = gh('api', f'repos/{repo}/pulls/{pr}/files?per_page=100',
               '--paginate', '--jq', '.[] | [.status, .filename] | @tsv')
    changed = [tuple(line.split('\t', 1)) for line in files.splitlines() if line.strip()]
    return meta, changed


def run_tree(repo_dir, tests, args, label):
    """Run the command template on the current tree; return (ok, failures, payload, out)."""
    out_file = Path(tempfile.mkstemp(prefix=f'loop-yield-{label}-', suffix='.json')[1])
    out_file.unlink(missing_ok=True)
    command = args.test_command.format(
        tests=shlex.join(tests), workers=args.workers, out=str(out_file),
        project=args.project or '')
    code, output = run(command, cwd=repo_dir, timeout=args.timeout, shell=True)
    payload = {}
    if out_file.exists():
        try:
            payload = json.loads(out_file.read_text())
        except json.JSONDecodeError:
            payload = {}
        out_file.unlink(missing_ok=True)
    failed = [str(item.get('name', '')).replace('\\', '/')
              for item in payload.get('testResults', [])
              if item.get('status') != 'passed']
    return code == 0, failed, payload, output


def measure_pr(args, pr, classify):
    meta, changed = pull_request(args.repo, pr)
    base, head = meta['base']['sha'], meta['head']['sha']
    title = meta.get('title', '')
    row = {'repo': args.repo, 'pr': pr, 'title': title,
           'merged_at': (meta.get('merged_at') or '')[:10],
           'base': base, 'head': head}
    tests = select_test_files(changed, only_prefix=args.only_prefix)
    if not tests:
        return {**row, 'skipped': 'no unit test files changed'}
    if len(tests) > args.max_tests:
        return {**row, 'skipped': f'more than {args.max_tests} test files; sample it by hand'}

    git(args.repo_dir, 'fetch', '-q', 'origin', base, head)
    git(args.repo_dir, 'checkout', '-q', '-f', head)
    git(args.repo_dir, 'clean', '-fdq')
    if args.setup:
        code, output = run(args.setup, cwd=args.repo_dir, timeout=args.timeout, shell=True)
        if code != 0:
            raise RuntimeError(f'head setup failed: {output[-300:]}')

    green, failed, _, output = run_tree(args.repo_dir, tests, args, f'{pr}-head')
    if not green:
        return {**row, 'green_on_head': False, 'tests': len(tests),
                'head_failed': [name.split('/' + args.only_prefix)[-1]
                                if args.only_prefix and '/' + args.only_prefix in name
                                else name for name in failed] or ['unknown'],
                'head_output': output[-500:]}

    reverted = True
    try:
        git(args.repo_dir, 'checkout', '-q', '-f', base)
        git(args.repo_dir, 'checkout', '-q', head, '--', *tests)
        git(args.repo_dir, 'clean', '-fdq')
        if args.setup:
            code, output = run(args.setup, cwd=args.repo_dir, timeout=args.timeout, shell=True)
            if code != 0:
                raise RuntimeError(f'base setup failed: {output[-300:]}')
    except Exception:
        reverted = False

    if not reverted:
        return {**row, 'reverted': False, 'green_on_head': True}

    _, _, payload, output = run_tree(args.repo_dir, tests, args, f'{pr}-old')
    if not payload:
        raise RuntimeError(f'old tree produced no Jest JSON: {output[-300:]}')
    results = classify_suites(payload, tests, classify)
    git(args.repo_dir, 'checkout', '-q', '-f', head)
    return {**row, 'reverted': True, 'green_on_head': True, 'results': results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--repo-dir', type=Path, required=True,
                        help='disposable clone of the measured repository')
    parser.add_argument('--repo', required=True, help='OWNER/REPO')
    parser.add_argument('--pr', type=int, action='append', required=True)
    parser.add_argument('--only-prefix', default=None,
                        help='measure only tests under this path prefix, e.g. client/')
    parser.add_argument('--max-tests', type=int, default=24)
    parser.add_argument('--setup', default='',
                        help='command run on each tree before the tests')
    parser.add_argument('--test-command', required=True,
                        help='template with {tests}, {workers}, {out}, optional {project}')
    parser.add_argument('--project', default=None)
    parser.add_argument('--workers', default='4')
    parser.add_argument('--timeout', type=int, default=1800,
                        help='seconds one command may run')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)

    classify = load_classify()
    rows = []
    if args.out.exists():
        try:
            rows = json.loads(args.out.read_text())
        except json.JSONDecodeError:
            rows = []
    done = {(row.get('repo'), row.get('pr')) for row in rows}
    for pr in args.pr:
        if (args.repo, pr) in done:
            print(f'skip {args.repo}#{pr}: already measured', file=sys.stderr)
            continue
        print(f'measure {args.repo}#{pr} ...', file=sys.stderr, flush=True)
        try:
            row = measure_pr(args, pr, classify)
        except Exception as exc:  # one bad PR must not lose the rest
            row = {'repo': args.repo, 'pr': pr, 'error': str(exc)[:500]}
        rows.append(row)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(rows, indent=1) + '\n')
        print(f'  -> {row.get("skipped") or row.get("error") or row.get("green_on_head")}',
              file=sys.stderr, flush=True)

    summary = summarize(rows)
    print(json.dumps(summary, indent=1), file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
