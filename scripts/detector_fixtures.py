#!/usr/bin/env python3
"""The fixture gate for deterministic detectors.

    python3 scripts/detector_fixtures.py [--detectors-dir DIR] [--fixtures-dir DIR]

Every detector in the manifest must have a fixture directory
`<fixtures>/<detector>/` with at least one `known_bad/<case>` (the detector
must exit 1) and a paired `known_good/<case>` (the fixed variant, must exit 0).
A case may carry control files:

    args         shlex-split argv instead of the default <target> <base-or-empty>
    base         base copy of the same file, passed as the second argument
    expect_rc    expected exit code (default 1 for known_bad, 0 for known_good)
    expect_out   lines that must appear in stdout (empty file: no output)
    needs_git    when true, run inside a fresh git repository

The fixture is copied to a temp directory before running the detector, so a
case never writes into the repository and a `needs_git` case never sees the
repository's history. A no-op detector fails its known_bad case, a detector
without fixtures or without known_bad fails the suite, and exit 2 or a timeout
fails the case — an error is never clean.

The manifest also carries the precision-first inline allowlist. `validate_policy`
refuses an `inline: true` rule unless fixtures exist and a recorded precision
measurement meets the policy in tests/detectors/precision.json.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CONTROL_FILES = {'args', 'base', 'expect_rc', 'expect_out', 'needs_git', 'note'}
IDENTIFIER = re.compile(r'^[a-z0-9][a-z0-9-]*$')
DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def load_manifest(path: Path) -> list[dict]:
    doc = json.loads(path.read_text(encoding='utf-8'))
    detectors = doc.get('detectors')
    if not isinstance(detectors, list):
        raise ValueError('manifest has no detectors list')
    seen = set()
    for item in detectors:
        if not isinstance(item, dict):
            raise ValueError('manifest detector entry must be an object')
        name = item.get('id')
        if not isinstance(name, str) or not IDENTIFIER.match(name):
            raise ValueError(f'bad detector id: {name!r}')
        if name in seen:
            raise ValueError(f'duplicate detector id: {name}')
        seen.add(name)
        globs = item.get('globs')
        if not isinstance(globs, list) or not all(isinstance(g, str) and g for g in globs):
            raise ValueError(f'{name}: globs must be a list of non-empty strings')
        if not isinstance(item.get('inline'), bool):
            raise ValueError(f'{name}: inline must be a boolean')
    return detectors


def case_names(path: Path) -> list[str]:
    if not path.is_dir():
        return []
    return sorted(item.name for item in path.iterdir()
                  if item.is_dir() and not item.name.startswith('.'))


def fixture_problems(detector_id: str, fixtures_dir: Path) -> list[str]:
    problems = []
    base = fixtures_dir / detector_id
    if not base.is_dir():
        return [f'{detector_id}: no fixture directory at {base}']
    bad = case_names(base / 'known_bad')
    good = case_names(base / 'known_good')
    if not bad:
        problems.append(f'{detector_id}: no known_bad cases')
    if not good:
        problems.append(f'{detector_id}: no known_good cases')
    missing_good = [name for name in bad if name not in good]
    missing_bad = [name for name in good if name not in bad]
    if missing_good:
        problems.append(f'{detector_id}: known_bad case(s) without a paired fixed known_good: '
                        + ', '.join(missing_good))
    if missing_bad:
        problems.append(f'{detector_id}: known_good case(s) without a known_bad counterpart: '
                        + ', '.join(missing_bad))
    for name in sorted(set(bad) & set(good)):
        bad_files = {item.name for item in (base / 'known_bad' / name).iterdir()
                     if item.is_file() and item.name not in CONTROL_FILES}
        good_files = {item.name for item in (base / 'known_good' / name).iterdir()
                      if item.is_file() and item.name not in CONTROL_FILES}
        if bad_files != good_files:
            problems.append(f'{detector_id}/{name}: known_good does not use the same file(s) '
                            f'as known_bad ({sorted(bad_files)} vs {sorted(good_files)})')
    return problems


def target_defaults(case_dir: Path) -> tuple[list[str], str]:
    files = sorted(item.name for item in case_dir.iterdir()
                   if item.is_file() and item.name not in CONTROL_FILES)
    if not files:
        return [], ''
    base = 'base' if (case_dir / 'base').is_file() else ''
    return [files[0], base], files[0]


def run_case(detector_path: Path, detector_id: str, case_dir: Path,
             kind: str, timeout: int = 10) -> tuple[bool, str]:
    """Run one fixture case in a throwaway copy; return (ok, detail)."""
    with tempfile.TemporaryDirectory(prefix='detector-fixture-') as tmp:
        work = Path(tmp) / 'case'
        shutil.copytree(case_dir, work)
        args_file = work / 'args'
        if args_file.is_file():
            args = shlex.split(args_file.read_text(encoding='utf-8'))
        else:
            args, _ = target_defaults(work)
            if not args:
                return False, 'no target file or args control'
        if (work / 'needs_git').is_file():
            flag = (work / 'needs_git').read_text(encoding='utf-8').strip().lower()
            if flag in ('1', 'true', 'yes'):
                init = subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=work,
                                      capture_output=True, text=True)
                if init.returncode != 0:
                    return False, f'needs_git: git init failed: {init.stderr.strip()}'
                subprocess.run(['git', 'config', 'user.name', 'fixture'], cwd=work,
                               capture_output=True, text=True)
                subprocess.run(['git', 'config', 'user.email', 'fixture@example.com'],
                               cwd=work, capture_output=True, text=True)
                subprocess.run(['git', 'add', '-A'], cwd=work,
                               capture_output=True, text=True)
                subprocess.run(['git', 'commit', '-q', '-m', 'fixture'], cwd=work,
                               capture_output=True, text=True)
        expected_rc = 1 if kind == 'known_bad' else 0
        rc_file = work / 'expect_rc'
        if rc_file.is_file():
            raw = rc_file.read_text(encoding='utf-8').strip()
            try:
                expected_rc = int(raw)
            except ValueError:
                return False, f'expect_rc is not an integer: {raw!r}'
        try:
            proc = subprocess.run(
                ['node', str(detector_path), *args], cwd=work,
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f'timed out after {timeout}s'
        except OSError as error:
            return False, f'could not start detector: {error}'
        if proc.returncode != expected_rc:
            detail = (proc.stderr or proc.stdout or '').strip().replace('\n', ' ')[:200]
            return False, f'exit {proc.returncode}, expected {expected_rc}: {detail}'
        out_file = work / 'expect_out'
        if out_file.is_file():
            expected = out_file.read_text(encoding='utf-8')
            lines = [line.strip() for line in expected.splitlines() if line.strip()]
            if not lines:
                if proc.stdout.strip():
                    return False, f'expected no output, got {proc.stdout.strip()[:200]!r}'
            else:
                for line in lines:
                    if line not in proc.stdout:
                        return False, (f'expected output line not found: {line!r}; '
                                       f'got {proc.stdout.strip()[:200]!r}')
        return True, ''


def run_suite(detectors_dir: Path, fixtures_dir: Path, manifest: list[dict],
              only: list[str] | None = None, timeout: int = 10) -> dict:
    results = {'passed': [], 'failed': []}
    for detector in manifest:
        detector_id = detector['id']
        if only and detector_id not in only:
            continue
        detector_path = detectors_dir / f'{detector_id}.mjs'
        if not detector_path.is_file():
            results['failed'].append((detector_id, 'detector file missing'))
            continue
        problems = fixture_problems(detector_id, fixtures_dir)
        if problems:
            for problem in problems:
                results['failed'].append((detector_id, problem))
            continue
        for kind in ('known_bad', 'known_good'):
            folder = fixtures_dir / detector_id / kind
            for name in case_names(folder):
                ok, detail = run_case(detector_path, detector_id, folder / name,
                                      kind, timeout)
                label = f'{detector_id}/{kind}/{name}'
                if ok:
                    results['passed'].append(label)
                else:
                    results['failed'].append((label, detail))
    return results


def precision_problems(detector_id: str, inline: bool, manifest: dict,
                       precision: dict, fixtures_dir: Path) -> list[str]:
    problems = []
    if inline:
        fixture_issues = fixture_problems(detector_id, fixtures_dir)
        problems.extend(f'cannot be inline: {issue}' for issue in fixture_issues)
        rules = precision.get('rules') if isinstance(precision, dict) else None
        record = (rules or {}).get(detector_id) if isinstance(rules, dict) else None
        if not isinstance(record, dict):
            problems.append('inline rule has no recorded precision result in precision.json')
            return problems
        try:
            reviewed = int(record.get('reviewed_rows', 0))
            confirmed = int(record.get('confirmed_defects', 0))
        except (TypeError, ValueError):
            problems.append('precision record counts must be integers')
            return problems
        min_rows = int(precision.get('min_reviewed_rows', 10))
        if reviewed < min_rows:
            problems.append(f'precision measurement has {reviewed} reviewed rows, needs at least {min_rows}')
        if confirmed > reviewed:
            problems.append('confirmed_defects exceeds reviewed_rows')
        threshold = record.get('owner_approved_threshold',
                               precision.get('min_precision', 1.0))
        try:
            threshold = float(threshold)
        except (TypeError, ValueError):
            threshold = 1.0
        if threshold < 1.0 and not str(record.get('owner_approval') or '').strip():
            problems.append('threshold below 1.0 needs a recorded owner_approval')
        if reviewed > 0 and (confirmed / reviewed) < threshold:
            problems.append(f'precision {confirmed}/{reviewed} is below threshold {threshold}')
        if not str(record.get('repo_pr_range') or '').strip():
            problems.append('precision record is missing repo_pr_range')
        date = str(record.get('date') or '').strip()
        if not DATE.match(date):
            problems.append('precision record is missing an ISO date (YYYY-MM-DD)')
    return problems


def validate_policy(manifest: list[dict], precision: dict, fixtures_dir: Path) -> list[str]:
    problems = []
    for item in manifest:
        problems.extend(precision_problems(
            item['id'], bool(item.get('inline')), item, precision, fixtures_dir))
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    here = Path(__file__).resolve().parent
    parser.add_argument('--detectors-dir', type=Path, default=here / 'detectors')
    parser.add_argument('--fixtures-dir', type=Path,
                        default=here.parent / 'tests' / 'detectors')
    parser.add_argument('--manifest', type=Path, default=None)
    parser.add_argument('--only', action='append')
    parser.add_argument('--timeout', type=int, default=10)
    args = parser.parse_args(argv)
    manifest_path = args.manifest or (args.detectors_dir / 'manifest.json')
    try:
        manifest = load_manifest(manifest_path)
    except (OSError, ValueError) as error:
        print(f'FAIL manifest: {error}')
        return 1
    results = run_suite(args.detectors_dir, args.fixtures_dir, manifest,
                        only=args.only, timeout=args.timeout)
    for label in results['passed']:
        print(f'ok   {label}')
    for label, detail in results['failed']:
        print(f'FAIL {label} — {detail}')
    if results['failed']:
        print(f'{len(results["failed"])} fixture check(s) failed')
        return 1
    print(f'ok: {len(results["passed"])} detector fixture case(s) pass')
    return 0


if __name__ == '__main__':
    sys.exit(main())
