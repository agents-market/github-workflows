#!/usr/bin/env python3
"""Hermetic checks for the deterministic detectors, runner and fixture gate.

    python3 scripts/check-detectors.py

Covers the loop#58 acceptance without network, GitHub or a token:

  * the fixture gate fails a no-op detector, missing fixtures/known_bad,
    unpaired known_good, crash exit 2 and a hang timeout; the base-copy decoy
    is not scanned as a target; needs_git runs in a fresh repository;
  * the real detector fixtures pass and every rule has paired known_bad and
    known_good fixed-variant cases;
  * an inline rule requires fixture coverage and a recorded precision result
    meeting the policy; the real manifest starts summary-only;
  * the runner passes the base copy (real detector: old violation suppressed,
    new one reported), reports exit 2/timeout as error rows not clean, caps
    rows and runtime, posts inline comments only for inline rules on changed
    lines, caps at 25, dedupes by hidden mark, skips closed/moved PRs, and
    strips pings/raw links;
  * the workflow is pull_request/workflow_call only, zero-key, Node 22 and
    fetches every manifest detector.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

_fixtures_spec = importlib.util.spec_from_file_location(
    'detector_fixtures', HERE / 'detector_fixtures.py')
fixtures = importlib.util.module_from_spec(_fixtures_spec)
_fixtures_spec.loader.exec_module(fixtures)

_runner_spec = importlib.util.spec_from_file_location(
    'detector_runner', HERE / 'detector-runner.py')
runner = importlib.util.module_from_spec(_runner_spec)
_runner_spec.loader.exec_module(runner)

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


def init_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'user.name', 'test')
    git(repo, 'config', 'user.email', 'test@example.com')
    return repo


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD').strip()


def write_detector(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{name}.mjs'
    path.write_text(body)
    return path


FLAG_BAD = """import { readFileSync } from 'node:fs';
const text = readFileSync(process.argv[2], 'utf8');
const lines = text.split('\\n');
const index = lines.findIndex((line) => line.includes('BAD'));
if (index < 0) process.exit(0);
console.log(`line ${index + 1}: bad`);
process.exit(1);
"""

FLAG_BAD_GIT = """import { readFileSync, existsSync } from 'node:fs';
if (!existsSync('.git')) process.exit(2);
const text = readFileSync(process.argv[2], 'utf8');
const lines = text.split('\\n');
const index = lines.findIndex((line) => line.includes('BAD'));
if (index < 0) process.exit(0);
console.log(`line ${index + 1}: bad`);
process.exit(1);
"""


def fixture_case(root: Path, detector: str, kind: str, name: str,
                 files: dict[str, str]) -> None:
    case = root / detector / kind / name
    case.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = case / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_fixture_gate(root: Path) -> None:
    detectors = root / 'fixture-detectors'
    fixtures_dir = root / 'fixture-cases'
    manifest = [
        {'id': 'flag-bad', 'globs': ['**/*.ts'], 'inline': False},
    ]
    write_detector(detectors, 'flag-bad', FLAG_BAD)
    fixture_case(fixtures_dir, 'flag-bad', 'known_bad', 'case',
                 {'input.txt': 'BAD\n'})
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'case',
                 {'input.txt': 'GOOD\n'})
    results = fixtures.run_suite(detectors, fixtures_dir, manifest, timeout=5)
    check('fixture gate: a known_bad/known_good fixed pair passes',
          results['failed'] == [] and len(results['passed']) == 2,
          repr(results))

    # known_good is the fixed variant of the same case: the case names pair,
    # and a known_good without a known_bad counterpart fails.
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'orphan',
                 {'input.txt': 'GOOD\n'})
    results = fixtures.run_suite(detectors, fixtures_dir, manifest, timeout=5)
    check('fixture gate: unpaired known_good fails the suite',
          any('without a known_bad counterpart' in detail
              for _, detail in results['failed']), repr(results))
    shutil.rmtree(fixtures_dir / 'flag-bad' / 'known_good' / 'orphan')

    # Base-copy decoy: `base` contains BAD, target is the fixed variant. The
    # detector only reads its first argument, so the case passes only if the
    # base copy is passed as the base and not scanned as a target.
    fixture_case(fixtures_dir, 'flag-bad', 'known_bad', 'decoy',
                 {'input.txt': 'BAD\n'})
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'decoy',
                 {'input.txt': 'GOOD\n', 'base': 'BAD\n'})
    results = fixtures.run_suite(detectors, fixtures_dir, manifest, timeout=5)
    check('fixture gate: base copy is passed as base, never scanned as target',
          results['failed'] == [] and len(results['passed']) == 4,
          repr(results))

    # needs_git runs the case in a fresh git repository.
    write_detector(detectors, 'flag-bad-git', FLAG_BAD_GIT)
    fixture_case(fixtures_dir, 'flag-bad-git', 'known_bad', 'gitcase',
                 {'input.txt': 'BAD\n', 'needs_git': 'true\n'})
    fixture_case(fixtures_dir, 'flag-bad-git', 'known_good', 'gitcase',
                 {'input.txt': 'GOOD\n', 'needs_git': 'true\n'})
    results = fixtures.run_suite(
        detectors, fixtures_dir,
        [{'id': 'flag-bad-git', 'globs': ['**/*.ts'], 'inline': False}],
        timeout=5)
    check('fixture gate: needs_git runs in a git repository',
          results['failed'] == [] and len(results['passed']) == 2,
          repr(results))

    # expect_out must match, else the case fails.
    fixture_case(fixtures_dir, 'flag-bad', 'known_bad', 'expect-out',
                 {'input.txt': 'BAD\n', 'expect_out': 'line 99: missing\n'})
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'expect-out',
                 {'input.txt': 'GOOD\n'})
    results = fixtures.run_suite(detectors, fixtures_dir, manifest, timeout=5)
    check('fixture gate: expect_out mismatch fails',
          any('expect-out' in label for label, _ in results['failed']),
          repr(results))
    shutil.rmtree(fixtures_dir / 'flag-bad' / 'known_bad' / 'expect-out')
    shutil.rmtree(fixtures_dir / 'flag-bad' / 'known_good' / 'expect-out')

    # args overrides the default target order, and expect_rc overrides the
    # default expected code.
    fixture_case(fixtures_dir, 'flag-bad', 'known_bad', 'args-case',
                 {'a.txt': 'GOOD\n', 'z.txt': 'BAD\n', 'args': 'z.txt \n'})
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'args-case',
                 {'a.txt': 'GOOD\n', 'z.txt': 'GOOD\n', 'args': 'z.txt \n'})
    write_detector(detectors, 'rc-three',
                   "import { readFileSync } from 'node:fs';\n"
                   "const text = readFileSync(process.argv[2], 'utf8');\n"
                   "process.exit(text.includes('BAD') ? 3 : 0);\n")
    fixture_case(fixtures_dir, 'rc-three', 'known_bad', 'rc',
                 {'input.txt': 'BAD\n', 'expect_rc': '3\n'})
    fixture_case(fixtures_dir, 'rc-three', 'known_good', 'rc',
                 {'input.txt': 'GOOD\n'})
    results = fixtures.run_suite(
        detectors, fixtures_dir,
        manifest + [{'id': 'rc-three', 'globs': ['**/*.ts'], 'inline': False}],
        timeout=5)
    check('fixture gate: args and expect_rc controls are honored',
          results['failed'] == [], repr(results))

    # known_good must keep the same target file name as its known_bad pair.
    fixture_case(fixtures_dir, 'flag-bad', 'known_bad', 'renamed', {'input.ts': 'BAD\n'})
    fixture_case(fixtures_dir, 'flag-bad', 'known_good', 'renamed', {'other.ts': 'GOOD\n'})
    results = fixtures.run_suite(detectors, fixtures_dir, manifest, timeout=5)
    check('fixture gate: known_good with a different target file fails',
          any('does not use the same file' in detail
              for _, detail in results['failed']), repr(results))

    # No-op detector fails its known_bad case; crash exit 2 fails; hang fails.
    for name, body, detail_part in [
        ('noop', 'process.exit(0);\n', 'exit 0, expected 1'),
        ('crash', 'process.exit(2);\n', 'exit 2, expected 1'),
        ('hang', 'setInterval(() => {}, 1000);\n', 'timed out'),
    ]:
        case_root = root / f'{name}-cases'
        fixture_case(case_root, name, 'known_bad', 'case',
                     {'input.txt': 'BAD\n'})
        fixture_case(case_root, name, 'known_good', 'case',
                     {'input.txt': 'GOOD\n'})
        write_detector(detectors, name, body)
        results = fixtures.run_suite(
            detectors, case_root, [{'id': name, 'globs': ['**/*.js'], 'inline': False}],
            timeout=0.5)
        check(f'fixture gate: {name} detector fails as expected',
              any(detail_part in detail for _, detail in results['failed']),
              repr(results))

    # Missing fixture dir and missing known_bad fail before running cases.
    empty = root / 'empty-cases'
    results = fixtures.run_suite(
        detectors, empty, [{'id': 'flag-bad', 'globs': ['**/*.ts'], 'inline': False}])
    check('fixture gate: missing fixture directory fails',
          any('no fixture directory' in detail for _, detail in results['failed']),
          repr(results))
    only_good = root / 'only-good'
    fixture_case(only_good, 'flag-bad', 'known_good', 'case', {'input.txt': 'GOOD\n'})
    results = fixtures.run_suite(
        detectors, only_good, [{'id': 'flag-bad', 'globs': ['**/*.ts'], 'inline': False}])
    check('fixture gate: missing known_bad fails',
          any('no known_bad' in detail for _, detail in results['failed']),
          repr(results))


def test_real_fixtures() -> list[dict]:
    manifest = fixtures.load_manifest(HERE / 'detectors' / 'manifest.json')
    check('manifest: first pack has the five TS/JS rules',
          [item['id'] for item in manifest] == [
              'doc-comment-mismatch', 'lenient-number-parse',
              'float-base-units', 'unbounded-accumulation',
              'in-place-file-write'], repr([item['id'] for item in manifest]))
    check('manifest: all first-pack rules start summary-only',
          all(item['inline'] is False for item in manifest))
    results = fixtures.run_suite(
        HERE / 'detectors', ROOT / 'tests' / 'detectors', manifest, timeout=10)
    check('fixtures: every real detector known_bad/known_good case passes',
          results['failed'] == [] and len(results['passed']) >= 28,
          repr(results['failed'][:5]))
    return manifest


def test_policy(manifest: list[dict]) -> None:
    precision = json.loads((ROOT / 'tests' / 'detectors' / 'precision.json').read_text())
    fixtures_dir = ROOT / 'tests' / 'detectors'
    check('policy: real manifest has no inline rule and validates clean',
          fixtures.validate_policy(manifest, precision, fixtures_dir) == [])

    inline_manifest = json.loads(json.dumps(manifest))
    inline_manifest[0]['inline'] = True
    problems = fixtures.validate_policy(inline_manifest, precision, fixtures_dir)
    check('policy: flipping a rule inline without a measurement fails',
          any('reviewed rows' in problem for problem in problems), repr(problems))

    measured = json.loads(json.dumps(precision))
    record = measured['rules']['doc-comment-mismatch']
    record.update({
        'reviewed_rows': 10,
        'confirmed_defects': 10,
        'repo_pr_range': 'agents-market/example#1-#10',
        'date': '2026-12-29',
    })
    check('policy: fixtures + 10/10 recorded precision admits inline',
          fixtures.validate_policy(inline_manifest, measured, fixtures_dir) == [],
          repr(fixtures.validate_policy(inline_manifest, measured, fixtures_dir)))

    short = json.loads(json.dumps(measured))
    short['rules']['doc-comment-mismatch']['reviewed_rows'] = 9
    short['rules']['doc-comment-mismatch']['confirmed_defects'] = 9
    problems = fixtures.validate_policy(inline_manifest, short, fixtures_dir)
    check('policy: fewer than 10 reviewed rows is refused',
          any('needs at least 10' in problem for problem in problems), repr(problems))

    lower = json.loads(json.dumps(measured))
    lower['rules']['doc-comment-mismatch'].update({
        'reviewed_rows': 10, 'confirmed_defects': 8,
        'owner_approved_threshold': 0.8,
    })
    problems = fixtures.validate_policy(inline_manifest, lower, fixtures_dir)
    check('policy: below 100% needs a recorded owner approval',
          any('owner_approval' in problem for problem in problems), repr(problems))
    lower['rules']['doc-comment-mismatch']['owner_approval'] = 'owner'
    check('policy: owner-approved threshold admits 8/10',
          fixtures.validate_policy(inline_manifest, lower, fixtures_dir) == [])

    empty_fixtures = HERE.parent / 'tests' / '__no_fixtures__'
    problems = fixtures.validate_policy(inline_manifest, measured, empty_fixtures)
    check('policy: inline without fixture coverage fails',
          any('fixture' in problem for problem in problems), repr(problems))


def test_runner(root: Path) -> None:
    base_text = 'line1\nline2\nline3\nline4\nreturn 1;\n'
    head_text = 'line1\nline2\nline3\nline4\nreturn 2;\n'
    repo = init_repo(root, 'runner-repo')
    base = commit(repo, {'src/a.ts': base_text}, 'base')
    head = commit(repo, {'src/a.ts': head_text}, 'head')

    detectors = root / 'runner-detectors'
    write_detector(detectors, 'fake-inline',
                   "console.log('line 1: unchanged finding');\n"
                   "console.log('line 5: inline finding');\nprocess.exit(1);\n")
    write_detector(detectors, 'fake-summary',
                   "console.log('line 5: summary finding');\nprocess.exit(1);\n")
    manifest = [
        {'id': 'fake-inline', 'globs': ['**/*.ts'], 'inline': True},
        {'id': 'fake-summary', 'globs': ['**/*.ts'], 'inline': False},
    ]
    result = runner.run_detectors(repo, base, head, manifest, detectors,
                                  timeout=5, budget=30)
    rows = result['rows']
    check('runner: both detectors run on the changed TS file',
          len(rows) == 3 and result['errors'] == [], repr(result))
    inline_rows = [row for row in rows if row['detector'] == 'fake-inline']
    line_one = next(row for row in inline_rows if row['line'] == 1)
    line_five = next(row for row in inline_rows if row['line'] == 5)
    summary_row = next(row for row in rows if row['detector'] == 'fake-summary')
    check('runner: only added/changed lines are inline-eligible',
          line_one['changed_line'] is False and line_five['changed_line'] is True
          and summary_row['inline'] is False and summary_row['changed_line'] is True,
          repr(rows))

    # Real detector + base copy: the old violation on line 2 is in the base and
    # suppressed; the new one on line 5 is reported.
    real_manifest = fixtures.load_manifest(HERE / 'detectors' / 'manifest.json')
    real_repo = init_repo(root, 'base-copy-repo')
    old_fn = ("export function oldParse(headers: Headers) {\n"
              "  return parseInt(headers.get('x') as string);\n"
              "}\n")
    new_fn = ("export function newParse(headers: Headers) {\n"
              "  return Number(headers.get('y'));\n"
              "}\n")
    real_base = commit(real_repo, {'src/parse.ts': old_fn}, 'base')
    real_head = commit(real_repo, {'src/parse.ts': old_fn + '\n' + new_fn}, 'head')
    real_result = runner.run_detectors(real_repo, real_base, real_head,
                                       real_manifest, HERE / 'detectors',
                                       timeout=10, budget=60)
    real_rows = [row for row in real_result['rows']
                 if row['detector'] == 'lenient-number-parse']
    check('runner: base copy suppresses pre-existing violations, reports new',
          len(real_rows) == 1 and real_rows[0]['line'] == 6
          and real_rows[0]['changed_line'] is True and real_result['errors'] == [],
          repr(real_result))

    # Error rows are not clean: crash exit 2, exit 0 with output, malformed row,
    # timeout and no-output exit 1 each become an error.
    error_detectors = root / 'error-detectors'
    write_detector(error_detectors, 'crash', "process.exit(2);\n")
    write_detector(error_detectors, 'noisy-zero',
                   "console.log('line 5: sneaky');\nprocess.exit(0);\n")
    write_detector(error_detectors, 'malformed',
                   "console.log('garbage');\nprocess.exit(1);\n")
    write_detector(error_detectors, 'silent-one', "process.exit(1);\n")
    write_detector(error_detectors, 'hang', 'setInterval(() => {}, 1000);\n')
    error_manifest = [
        {'id': name, 'globs': ['**/*.ts'], 'inline': False}
        for name in ('crash', 'noisy-zero', 'malformed', 'silent-one', 'hang')
    ]
    errors = runner.run_detectors(repo, base, head, error_manifest,
                                  error_detectors, timeout=0.3, budget=10)
    messages = {error['detector']: error['message'] for error in errors['errors']}
    check('runner: crash exit 2 is an error row, not clean',
          'error exit 2' in messages.get('crash', ''), repr(errors['errors']))
    check('runner: exit 0 with output is an error row',
          'exited 0 but wrote output' in messages.get('noisy-zero', ''),
          repr(errors['errors']))
    check('runner: malformed output is an error row',
          'malformed detector output' in messages.get('malformed', ''),
          repr(errors['errors']))
    check('runner: exit 1 without a line row is an error row',
          'without a line row' in messages.get('silent-one', ''),
          repr(errors['errors']))
    check('runner: timeout is an error row',
          'timed out' in messages.get('hang', ''), repr(errors['errors']))
    check('runner: errors produce no rows', errors['rows'] == [],
          repr(errors['rows']))

    # Row cap and budget.
    many = root / 'many-detectors'
    write_detector(many, 'many',
                   "for (let i = 1; i <= 5; i += 1) console.log(`line ${i}: row ${i}`);\n"
                   "process.exit(1);\n")
    capped = runner.run_detectors(
        repo, base, head,
        [{'id': 'many', 'globs': ['**/*.ts'], 'inline': False}],
        many, timeout=5, budget=10, max_rows=2, max_rows_per_detector=2)
    check('runner: rows are capped and truncation is flagged',
          len(capped['rows']) == 2 and capped['truncated'] is True,
          repr(capped))

    _test_posting(root, repo, head, result, manifest, detectors)


class FakeGh:
    def __init__(self, repo: str, pr: int, head: str, state: str = 'open',
                 head_sha: str | None = None):
        self.repo = repo
        self.pr = pr
        self.head = head_sha or head
        self.state = state
        self.review_comments: list[dict] = []
        self.issue_comments: list[dict] = []
        self.inline_posts: list[dict] = []
        self.writes: list[list[str]] = []
        self.calls: list[list[str]] = []
        self.next_id = 100

    def __call__(self, args, input_text=None):
        args = list(args)
        self.calls.append(args)
        pr_url = f'repos/{self.repo}/pulls/{self.pr}'
        if args == ['api', pr_url]:
            return 0, json.dumps({'state': self.state,
                                  'head': {'sha': self.head}})
        if args[:3] == ['api', '--paginate', '--slurp']:
            url = args[-1]
            if f'/pulls/{self.pr}/comments' in url:
                return 0, json.dumps([self.review_comments])
            if f'/issues/{self.pr}/comments' in url:
                return 0, json.dumps([self.issue_comments])
            return 0, '[]'
        if args[:1] == ['api'] and '-X' in args:
            self.writes.append(args)
            method = args[args.index('-X') + 1]
            url = args[-1]
            payload = json.loads(input_text) if input_text else {}
            if method == 'POST' and url == f'repos/{self.repo}/pulls/{self.pr}/comments':
                self.inline_posts.append(payload)
                self.review_comments.append({'id': self.next_id, 'body': payload['body']})
                self.next_id += 1
                return 0, '{}'
            if method == 'POST' and url == f'repos/{self.repo}/issues/{self.pr}/comments':
                self.issue_comments.append({'id': self.next_id, 'body': payload['body']})
                self.next_id += 1
                return 0, '{}'
            if method == 'PATCH' and '/issues/comments/' in url:
                comment_id = int(url.rsplit('/', 1)[1])
                for comment in self.issue_comments:
                    if comment['id'] == comment_id:
                        comment['body'] = payload['body']
                return 0, '{}'
        return 1, ''


def _test_posting(root: Path, repo: Path, head: str, result: dict,
                  manifest: list[dict], detectors: Path) -> None:
    repo_name, pr = 'o/r', 7
    fake = FakeGh(repo_name, pr, head)
    stats = runner.post_review(repo_name, pr, head, result, gh_run=fake)
    check('posting: an inline rule posts an inline review comment on a changed line',
          len(fake.inline_posts) == 1
          and fake.inline_posts[0]['path'] == 'src/a.ts'
          and fake.inline_posts[0]['line'] == 5
          and fake.inline_posts[0]['commit_id'] == head
          and fake.inline_posts[0]['side'] == 'RIGHT'
          and 'inline finding' in fake.inline_posts[0]['body']
          and 'agentsmarket-detector:fake-inline:src/a.ts:' in fake.inline_posts[0]['body'],
          repr(fake.inline_posts))
    check('posting: a non-inline rule stays summary-only',
          all('summary finding' not in post['body'] for post in fake.inline_posts))
    check('posting: no inline comment on an unchanged line',
          all('unchanged finding' not in post['body'] for post in fake.inline_posts))
    summary = fake.issue_comments[0]['body']
    check('posting: sticky summary groups rows by detector with counts',
          '### fake-inline (2)' in summary and '### fake-summary (1)' in summary
          and 'inline finding' in summary and 'summary finding' in summary
          and '| `fake-summary` | summary-only | 1 | 1 | 0 |' in summary,
          summary)
    check('posting: returns stats', stats['inline_posted'] == 1
          and stats['summary_action'] == 'created', repr(stats))

    # Duplicate run on the same head posts nothing at all.
    writes_before = list(fake.writes)
    again = runner.post_review(repo_name, pr, head, result, gh_run=fake)
    check('posting: duplicate run on the same head posts nothing',
          fake.writes == writes_before and again['inline_posted'] == 0
          and again['summary_action'] == 'unchanged', repr(again))

    # Closed PR and moved head post nothing at all.
    closed = FakeGh(repo_name, pr, head, state='closed')
    skipped = runner.post_review(repo_name, pr, head, result, gh_run=closed)
    check('posting: closed PR posts nothing',
          skipped.get('skipped') == 'closed' and closed.writes == []
          and len(closed.calls) == 1, repr(skipped))
    moved = FakeGh(repo_name, pr, head, head_sha='0' * 40)
    skipped = runner.post_review(repo_name, pr, head, result, gh_run=moved)
    check('posting: moved head posts nothing',
          skipped.get('skipped') == 'moved' and moved.writes == []
          and len(moved.calls) == 1, repr(skipped))

    # Inline cap 25; rest remain counted in the summary.
    cap_rows = []
    for number in range(1, 31):
        cap_rows.append({
            'detector': 'fake-inline', 'file': 'src/cap.ts', 'line': number,
            'message': f'row {number}', 'inline': True, 'changed_line': True,
            'line_hash': f'{number:016x}',
        })
    cap_result = {
        'schema': 1, 'head': head, 'base': 'base',
        'detectors': [{'id': 'fake-inline', 'inline': True,
                       'files': 1, 'rows': 30, 'errors': 0}],
        'rows': cap_rows, 'errors': [], 'truncated': False,
    }
    cap_fake = FakeGh(repo_name, pr, head)
    cap_stats = runner.post_review(repo_name, pr, head, cap_result,
                                   gh_run=cap_fake, inline_cap=25)
    check('posting: inline comments cap at 25 and the rest stay in the summary',
          len(cap_fake.inline_posts) == 25 and cap_stats['inline_posted'] == 25
          and '### fake-inline (30)' in cap_fake.issue_comments[0]['body']
          and '| `fake-inline` | inline | 1 | 30 | 0 |' in cap_fake.issue_comments[0]['body'],
          repr(cap_stats))

    # Text has no pings or raw links.
    ping_result = {
        'schema': 1, 'head': head,
        'detectors': [{'id': 'fake-inline', 'inline': True,
                       'files': 1, 'rows': 1, 'errors': 0}],
        'rows': [{'detector': 'fake-inline', 'file': 'src/a.ts', 'line': 5,
                  'message': 'ping @alice see https://evil.example/x',
                  'inline': True, 'changed_line': True, 'line_hash': 'a' * 16}],
        'errors': [], 'truncated': False,
    }
    ping_fake = FakeGh(repo_name, pr, head)
    runner.post_review(repo_name, pr, head, ping_result, gh_run=ping_fake)
    bodies = ([ping_fake.inline_posts[0]['body']]
              + [comment['body'] for comment in ping_fake.issue_comments])
    check('posting: text has no pings or raw links',
          all('https://' not in body and '@alice' not in body for body in bodies)
          and '[link removed]' in bodies[0], repr(bodies))

    # Fixture + policy admission: an inline manifest without a qualifying
    # precision record fails validation; the real manifest starts summary-only.
    inline_manifest = json.loads(json.dumps(manifest))
    filter_manifest = [item for item in inline_manifest if item['id'] == 'fake-inline']
    fake_fixtures = root / 'fake-inline-fixtures'
    fixture_case(fake_fixtures, 'fake-inline', 'known_bad', 'case',
                 {'input.ts': 'BAD\n'})
    fixture_case(fake_fixtures, 'fake-inline', 'known_good', 'case',
                 {'input.ts': 'GOOD\n'})
    precision = {
        'min_reviewed_rows': 10,
        'min_precision': 1.0,
        'rules': {'fake-inline': {
            'reviewed_rows': 0, 'confirmed_defects': 0,
            'repo_pr_range': '', 'date': '',
        }},
    }
    problems = fixtures.validate_policy(filter_manifest, precision, fake_fixtures)
    check('policy: runner fixture rule cannot be inline without measurement',
          len(problems) > 0, repr(problems))
    precision['rules']['fake-inline'].update({
        'reviewed_rows': 10, 'confirmed_defects': 10,
        'repo_pr_range': 'o/r#1-#10', 'date': '2026-12-29',
    })
    check('policy: fixture rule passes policy with fixtures and measurement',
          fixtures.validate_policy(filter_manifest, precision, fake_fixtures) == [])


def test_workflow(manifest: list[dict]) -> None:
    for relative in ('workflows/deterministic-review.yml',
                     '.github/workflows/deterministic-review.yml'):
        path = ROOT / relative
        text = path.read_text() if path.is_file() else ''
        check(f'workflow: {relative} exists', path.is_file())
        check(f'workflow: {relative} triggers on pull_request and workflow_call, '
              'never pull_request_target',
              'pull_request:' in text and 'workflow_call:' in text
              and 'pull_request_target' not in text, text[:300])
        check(f'workflow: {relative} is zero-key and uses Node 22',
              'secrets.' not in text and "node-version: '22'" in text,
              text[:300])
        missing = [item['id'] for item in manifest
                   if f"{item['id']}.mjs" not in text]
        check(f'workflow: {relative} fetches every manifest detector',
              not missing, repr(missing))
    smoke = (ROOT / '.github' / 'workflows' / 'smoke.yml').read_text()
    check('workflow: smoke runs check-detectors.py with typescript installed',
          'check-detectors.py' in smoke
          and 'typescript' in smoke, 'smoke.yml is missing the detector check')


def main() -> int:
    manifest = test_real_fixtures()
    test_policy(manifest)
    test_workflow(manifest)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        test_fixture_gate(root)
        test_runner(root)
    if failures:
        print(f'{failures} check(s) failed')
        return 1
    print('ok: deterministic detectors, fixture gate, inline policy and runner behave')
    return 0


if __name__ == '__main__':
    sys.exit(main())
