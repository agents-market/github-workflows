#!/usr/bin/env python3
"""Deterministic, report-only PR detectors.

    python3 scripts/detector-runner.py run --repo-dir . --base <sha> --head <sha> \
      --out result.json --report report.md
    python3 scripts/detector-runner.py comment --repo owner/name --pr 12 \
      --head <sha> --result-file result.json

No model, no network call, no secret. The runner computes changed files vs the
merge-base, gives each matching detector the head file and the base copy of the
same file (so pre-existing violations are suppressed by the detector), caps
per-detector time, total runtime and rows, and treats any non-zero/error exit
or timeout as an error row — never as clean.

Findings never block: `run` exits 0 even when rows or errors are found. The
sticky summary comment lists all rows grouped by detector with counts. Inline
review comments are posted only for detectors whose manifest entry has
`inline: true`, only on added/changed lines, capped at 25 per run, never
reposted (hidden mark `<detector>:<file>:<line-hash>`), and skipped entirely
when the PR is closed or its head moved. Comments contain no pings or raw
links.
"""
from __future__ import annotations

import argparse
import hashlib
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from detector_fixtures import load_manifest, validate_policy, fixture_problems

MARKER = '<!-- agentsmarket-detectors -->'
DEFAULT_TIMEOUT = 15
DEFAULT_BUDGET = 120
DEFAULT_MAX_ROWS = 200
DEFAULT_MAX_ROWS_PER_DETECTOR = 100
DEFAULT_INLINE_CAP = 25
LINE_ROW = re.compile(r'^line (\d+): (.+)$')
HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')

SECRET_KEY = re.compile(r'(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY)', re.I)
PROVIDER_PREFIX = ('MINIMAX_', 'OPENROUTER_', 'OPENCODE_', 'OPENAI_', 'ANTHROPIC_')


def parse_name_status(text: str) -> list[tuple[str, str]]:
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


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(['git', '-C', str(repo), *args],
                          capture_output=True, text=True)
    if check and done.returncode != 0:
        raise RuntimeError(f'git {" ".join(args)}: {done.stderr.strip()}')
    return done


def git_bytes(repo: Path, *args: str) -> bytes | None:
    done = subprocess.run(['git', '-C', str(repo), *args],
                          capture_output=True)
    return done.stdout if done.returncode == 0 else None


def expand_braces(pattern: str) -> list[str]:
    match = re.search(r'\{([^{}]*)\}', pattern)
    if not match:
        return [pattern]
    out = []
    for choice in match.group(1).split(','):
        out.extend(expand_braces(pattern[:match.start()] + choice + pattern[match.end():]))
    return out


def glob_to_regex(pattern: str) -> re.Pattern:
    escaped = []
    i = 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            escaped.append('(?:.*/)?')
            i += 3
        elif pattern.startswith('**', i):
            escaped.append('.*')
            i += 2
        elif pattern[i] == '*':
            escaped.append('[^/]*')
            i += 1
        elif pattern[i] == '?':
            escaped.append('[^/]')
            i += 1
        else:
            escaped.append(re.escape(pattern[i]))
            i += 1
    return re.compile('^' + ''.join(escaped) + '$')


def glob_match(path: str, pattern: str) -> bool:
    return any(glob_to_regex(p).match(path) for p in expand_braces(pattern))


def changed_line_set(repo: Path, merge_base: str, head: str, path: str,
                     status: str, head_text: str) -> set[int]:
    total = max(1, len(head_text.splitlines()))
    if status == 'added':
        return set(range(1, total + 1))
    patch = git(repo, 'diff', '-U0', '--no-color', merge_base, head, '--', path,
                check=False).stdout
    lines: set[int] = set()
    for row in patch.splitlines():
        match = HUNK.match(row)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        for number in range(start, start + count):
            if number >= 1:
                lines.add(number)
    return lines


def clean_env() -> dict[str, str]:
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if SECRET_KEY.search(upper) or upper in ('GITHUB_TOKEN', 'GH_TOKEN'):
            continue
        if upper.startswith(PROVIDER_PREFIX):
            continue
        env[key] = value
    return env


def line_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode('utf-8')).hexdigest()[:16]


def hidden_mark(detector: str, file: str, digest: str) -> str:
    return f'<!-- agentsmarket-detector:{detector}:{file}:{digest} -->'


def sanitize(text: str) -> str:
    """Remove pings and raw links from comment text."""
    cleaned = re.sub(r'https?://\S+', '[link removed]', str(text))
    cleaned = re.sub(r'@([A-Za-z0-9_][A-Za-z0-9_-]*)', '@\u200b\\1', cleaned)
    cleaned = cleaned.replace('\r', ' ').replace('\n', ' ').strip()
    return cleaned


def run_detector(detector_path: Path, detector_id: str, file_path: Path,
                 base_path: Path | None, repo: Path, timeout: float) -> tuple[int | None, str, str, bool]:
    env = clean_env()
    env['DETECTOR_REPO_DIR'] = str(repo)
    cmd = ['node', str(detector_path), str(file_path),
           str(base_path) if base_path else '']
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              timeout=max(0.1, timeout))
    except subprocess.TimeoutExpired:
        return None, '', f'timed out after {timeout:.1f}s', True
    except OSError as error:
        return None, '', f'could not start detector: {error}', False
    return proc.returncode, proc.stdout, proc.stderr, False


def run_detectors(repo_dir: Path, base: str, head: str,
                  manifest: list[dict], detectors_dir: Path,
                  timeout: int = DEFAULT_TIMEOUT, budget: int = DEFAULT_BUDGET,
                  max_rows: int = DEFAULT_MAX_ROWS,
                  max_rows_per_detector: int = DEFAULT_MAX_ROWS_PER_DETECTOR) -> dict:
    repo_dir = Path(repo_dir).resolve()
    merge_base = git(repo_dir, 'merge-base', base, head).stdout.strip()
    changed = parse_name_status(
        git(repo_dir, 'diff', '--name-status', '-M', merge_base, head).stdout)
    existing = [(status, path) for status, path in changed if status != 'removed']

    result = {
        'schema': 1,
        'base': base,
        'head': head,
        'merge_base': merge_base,
        'changed_files': [{'status': status, 'path': path} for status, path in changed],
        'detectors': [
            {'id': item['id'], 'inline': bool(item.get('inline')),
             'files': 0, 'rows': 0, 'errors': 0, 'duration_ms': 0}
            for item in manifest
        ],
        'rows': [],
        'errors': [],
        'truncated': False,
        'inline_cap': DEFAULT_INLINE_CAP,
    }
    stats = {entry['id']: entry for entry in result['detectors']}
    started = time.monotonic()
    deadline = started + max(1, budget)
    total_rows = 0
    temp_dir = Path(tempfile.mkdtemp(prefix='detector-run-'))

    try:
        contents: dict[str, tuple[str, Path, Path | None]] = {}
        for status, path in existing:
            head_bytes = git_bytes(repo_dir, 'show', f'{head}:{path}')
            if head_bytes is None:
                continue
            head_file = temp_dir / 'head' / path
            head_file.parent.mkdir(parents=True, exist_ok=True)
            head_file.write_bytes(head_bytes)
            base_file = None
            if status != 'added':
                base_bytes = git_bytes(repo_dir, 'show', f'{merge_base}:{path}')
                if base_bytes is not None:
                    base_file = temp_dir / 'base' / path
                    base_file.parent.mkdir(parents=True, exist_ok=True)
                    base_file.write_bytes(base_bytes)
            head_text = head_bytes.decode('utf-8', errors='replace')
            lines = head_text.splitlines()
            changed_lines = changed_line_set(repo_dir, merge_base, head, path,
                                             status, head_text)
            contents[path] = (head_text, head_file, base_file, lines, changed_lines)

        for item in manifest:
            detector_id = item['id']
            detector_path = detectors_dir / f'{detector_id}.mjs'
            stat = stats[detector_id]
            matched = [
                (status, path) for status, path in existing
                if path in contents
                and any(glob_match(path, pattern) for pattern in item['globs'])
            ]
            for status, path in matched:
                if time.monotonic() >= deadline:
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': 'time budget reached; detector not run',
                    })
                    stat['errors'] += 1
                    break
                spec = contents[path]
                head_text, head_file, base_file, lines, changed_lines = spec
                stat['files'] += 1
                if not detector_path.is_file():
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': 'detector file is missing',
                    })
                    stat['errors'] += 1
                    continue
                limit = max(0.2, min(timeout, deadline - time.monotonic()))
                tick = time.monotonic()
                rc, stdout, stderr, timed_out = run_detector(
                    detector_path, detector_id, head_file, base_file,
                    repo_dir, limit)
                stat['duration_ms'] += int((time.monotonic() - tick) * 1000)
                if timed_out:
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': stderr or 'timed out',
                    })
                    stat['errors'] += 1
                    continue
                if rc == 0:
                    if stdout.strip():
                        result['errors'].append({
                            'detector': detector_id, 'file': path,
                            'message': 'detector exited 0 but wrote output',
                        })
                        stat['errors'] += 1
                    continue
                if rc != 1:
                    detail = (stderr or stdout or '').strip().splitlines()
                    message = detail[-1][:300] if detail else f'exit code {rc}'
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': f'error exit {rc}: {message}',
                    })
                    stat['errors'] += 1
                    continue
                parsed = []
                malformed = []
                for raw in stdout.splitlines():
                    if not raw.strip():
                        continue
                    match = LINE_ROW.match(raw)
                    if not match:
                        malformed.append(raw.strip()[:120])
                        continue
                    number = int(match.group(1))
                    message = match.group(2).strip()
                    if number < 1 or number > len(lines) or not message:
                        malformed.append(raw.strip()[:120])
                        continue
                    parsed.append((number, message))
                if malformed:
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': 'malformed detector output: ' + malformed[0],
                    })
                    stat['errors'] += 1
                    continue
                if not parsed:
                    result['errors'].append({
                        'detector': detector_id, 'file': path,
                        'message': 'detector exited 1 without a line row',
                    })
                    stat['errors'] += 1
                    continue
                detector_rows = 0
                for number, message in parsed:
                    if (detector_rows >= max_rows_per_detector
                            or total_rows >= max_rows):
                        result['truncated'] = True
                        continue
                    line_text = lines[number - 1] if number - 1 < len(lines) else ''
                    row = {
                        'detector': detector_id,
                        'file': path,
                        'line': number,
                        'message': message,
                        'inline': bool(item.get('inline')),
                        'changed_line': number in changed_lines,
                        'line_hash': line_hash(line_text),
                    }
                    result['rows'].append(row)
                    detector_rows += 1
                    total_rows += 1
                    stat['rows'] += 1
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return result


def mode_label(inline: bool) -> str:
    return 'inline' if inline else 'summary-only'


def inline_candidates(result: dict, inline_cap: int = DEFAULT_INLINE_CAP) -> list[dict]:
    rows = [row for row in result.get('rows', [])
            if row.get('inline') and row.get('changed_line')]
    rows.sort(key=lambda row: (row.get('detector', ''), row.get('file', ''),
                               int(row.get('line', 0)), row.get('message', '')))
    return rows[:inline_cap]


def render_report(result: dict) -> str:
    lines = [
        MARKER,
        '## Deterministic review',
        '',
        'Report-only: deterministic detectors never block a pull request. '
        'Stats are informational; only a reported error row is not a clean result.',
        '',
        '| Detector | Mode | Files | Rows | Errors |',
        '|---|---|---|---|---|',
    ]
    for item in result.get('detectors', []):
        lines.append(
            f"| `{item.get('id')}` | {mode_label(bool(item.get('inline')))} "
            f"| {item.get('files', 0)} | {item.get('rows', 0)} "
            f"| {item.get('errors', 0)} |")
    lines.append('')

    rows_by_detector: dict[str, list[dict]] = {}
    for row in result.get('rows', []):
        rows_by_detector.setdefault(row.get('detector', ''), []).append(row)
    for item in result.get('detectors', []):
        rows = rows_by_detector.get(item.get('id'), [])
        if not rows:
            continue
        lines.append(f"### {item.get('id')} ({len(rows)})")
        for row in rows:
            message = sanitize(row.get('message', ''))
            lines.append(f"- `{row.get('file')}:{row.get('line')}` — {message}")
        lines.append('')

    errors = result.get('errors', [])
    if errors:
        lines.append(f'### Detector errors ({len(errors)})')
        for error in errors:
            lines.append(
                f"- `{error.get('detector')}` `{error.get('file')}` — "
                f"{sanitize(error.get('message', ''))}")
        lines.append('')
    if result.get('truncated'):
        lines.append('Rows were capped; some findings are omitted from this report.')
        lines.append('')

    cap = result.get('inline_cap', DEFAULT_INLINE_CAP)
    lines.append(
        f"Inline policy: at most {cap} new inline comments per run, only for "
        "inline rules on added/changed lines; all rows are counted above.")
    return '\n'.join(lines) + '\n'


def gh(args: list[str], input_text: str | None = None):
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


def paginated_json(out: str) -> list[dict]:
    if not out.strip():
        return []
    try:
        pages = json.loads(out)
    except ValueError:
        return []
    items: list[dict] = []
    if isinstance(pages, list) and (not pages or isinstance(pages[0], dict)):
        return pages
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, list):
                items.extend(page)
            elif isinstance(page, dict):
                items.append(page)
    elif isinstance(pages, dict):
        items.append(pages)
    return items


def post_review(repo: str, pr: int, head: str, result: dict,
                gh_run=gh, inline_cap: int = DEFAULT_INLINE_CAP) -> dict:
    """Post inline rows for inline rules and upsert the sticky summary."""
    code, out = gh_run(['api', f'repos/{repo}/pulls/{pr}'])
    if code != 0:
        raise RuntimeError('cannot read the pull request')
    try:
        pull = json.loads(out or '{}')
    except ValueError:
        pull = {}
    if pull.get('state') != 'open':
        return {'posted': False, 'skipped': 'closed', 'inline_posted': 0,
                'summary_action': 'skipped'}
    if str((pull.get('head') or {}).get('sha', '')) != head:
        return {'posted': False, 'skipped': 'moved', 'inline_posted': 0,
                'summary_action': 'skipped'}
    if result.get('head') and result.get('head') != head:
        return {'posted': False, 'skipped': 'moved', 'inline_posted': 0,
                'summary_action': 'skipped'}

    code, out = gh_run(['api', '--paginate', '--slurp',
                        f'repos/{repo}/pulls/{pr}/comments?per_page=100'])
    if code != 0:
        raise RuntimeError('cannot list inline review comments')
    existing_review = paginated_json(out)
    existing_bodies = [str(comment.get('body', '')) for comment in existing_review]

    candidates = []
    for row in result.get('rows', []):
        if not row.get('inline') or not row.get('changed_line'):
            continue
        mark = hidden_mark(row['detector'], row['file'],
                           row.get('line_hash') or line_hash(''))
        candidates.append((row, mark))
    candidates.sort(key=lambda item: (item[0].get('detector', ''),
                                      item[0].get('file', ''),
                                      int(item[0].get('line', 0))))
    to_post = []
    seen_marks = set()
    for row, mark in candidates:
        if mark in seen_marks:
            continue
        seen_marks.add(mark)
        if any(mark in body for body in existing_bodies):
            continue
        to_post.append((row, mark))
    posted = 0
    for row, mark in to_post[:inline_cap]:
        message = sanitize(row.get('message', ''))
        body = f"{mark}\n**{row['detector']}**: {message}"
        payload = json.dumps({
            'body': body,
            'commit_id': head,
            'path': row['file'],
            'line': int(row['line']),
            'side': 'RIGHT',
        })
        code, _ = gh_run(['api', '-X', 'POST',
                          f'repos/{repo}/pulls/{pr}/comments'],
                         input_text=payload)
        if code != 0:
            raise RuntimeError('cannot post inline review comment')
        posted += 1

    stats = {
        'posted': True,
        'inline_posted': posted,
        'inline_candidates': len(candidates),
        'inline_cap': inline_cap,
        'summary_action': '',
    }
    # The summary body depends only on the measured result, never on the time
    # or on how many inline comments this run posted, so a duplicate run on the
    # same head sees an identical comment and posts nothing.
    body = render_report(result)

    code, out = gh_run(['api', '--paginate', '--slurp',
                        f'repos/{repo}/issues/{pr}/comments?per_page=100'])
    if code != 0:
        raise RuntimeError('cannot list pull request comments')
    issue_comments = paginated_json(out)
    existing = next((comment for comment in issue_comments
                     if MARKER in str(comment.get('body', ''))), None)
    if existing and str(existing.get('body', '')).strip() == body.strip():
        stats['summary_action'] = 'unchanged'
        return stats
    payload = json.dumps({'body': body})
    if existing:
        code, _ = gh_run(['api', '-X', 'PATCH',
                          f"repos/{repo}/issues/comments/{existing.get('id')}"],
                         input_text=payload)
        stats['summary_action'] = 'updated'
    else:
        code, _ = gh_run(['api', '-X', 'POST',
                          f'repos/{repo}/issues/{pr}/comments'],
                         input_text=payload)
        stats['summary_action'] = 'created'
    if code != 0:
        raise RuntimeError('cannot write the summary comment')
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('--repo-dir', type=Path, default=Path('.'))
    run.add_argument('--base', required=True)
    run.add_argument('--head', required=True)
    run.add_argument('--out', type=Path)
    run.add_argument('--report', type=Path)
    run.add_argument('--manifest', type=Path)
    run.add_argument('--detectors-dir', type=Path)
    run.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    run.add_argument('--budget', type=int, default=DEFAULT_BUDGET)
    run.add_argument('--max-rows', type=int, default=DEFAULT_MAX_ROWS)
    run.add_argument('--max-rows-per-detector', type=int,
                     default=DEFAULT_MAX_ROWS_PER_DETECTOR)
    comment = sub.add_parser('comment')
    comment.add_argument('--repo', required=True)
    comment.add_argument('--pr', type=int, required=True)
    comment.add_argument('--head', required=True)
    comment.add_argument('--result-file', type=Path, required=True)
    comment.add_argument('--inline-cap', type=int, default=DEFAULT_INLINE_CAP)
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    detectors_dir = getattr(args, 'detectors_dir', None) or (here / 'detectors')

    if args.command == 'comment':
        try:
            result = json.loads(args.result_file.read_text(encoding='utf-8'))
            stats = post_review(args.repo, args.pr, args.head, result,
                                inline_cap=args.inline_cap)
            print(f"::notice::deterministic review: {stats.get('summary_action')}, "
                  f"{stats.get('inline_posted', 0)} inline comment(s)")
        except Exception as error:
            print(f'::error::{error}')
            return 1
        return 0

    manifest_path = args.manifest or (detectors_dir / 'manifest.json')
    try:
        manifest = load_manifest(manifest_path)
        result = run_detectors(
            args.repo_dir, args.base, args.head, manifest, detectors_dir,
            timeout=args.timeout, budget=args.budget, max_rows=args.max_rows,
            max_rows_per_detector=args.max_rows_per_detector)
    except Exception as error:
        result = {
            'schema': 1, 'base': args.base, 'head': args.head,
            'changed_files': [], 'detectors': [], 'rows': [],
            'errors': [{'detector': 'runner', 'file': '',
                        'message': str(error)[:500]}],
            'truncated': False, 'inline_cap': DEFAULT_INLINE_CAP,
        }
    report = render_report(result)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report, encoding='utf-8')
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(f'::notice::deterministic review: {len(result.get("rows", []))} row(s), '
          f'{len(result.get("errors", []))} error(s) (report-only)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
