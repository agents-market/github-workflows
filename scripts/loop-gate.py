#!/usr/bin/env python3
"""The gate: does this patch prove anything?

The fix half of the loop asks a model for the smallest patch and a test.
This file decides whether the patch may become a draft pull request. It is
the part of `ai-issue-fix.yml` that is allowed to say no, and it is the only
part a model cannot talk its way past:

  * every edit is in a file the model was shown;
  * every `old_snippet` occurs exactly once;
  * the patch changes behaviour, not only tests, imports or comments;
  * the test runs on the patched tree and passes;
  * the test fails on the old tree — and fails because an assertion ran,
    not because the test could not be imported or the old code crashed.

The last rule is the one that is easy to fake. A test that does
`from module import new_function` fails on the old tree with
`ModuleNotFoundError`; the old code never ran, so the failure proves nothing
about behaviour. A test that fixes a crash fails with the crash's own
`ValueError`: the test stopped there and never checked the fixed result.
`classify_red` tells these apart (`build`, `runtime`) and refuses both unless
the repository explicitly opts out with `tests.failure: exit`.

Nothing here calls a model or the network. The caller passes the pipeline's
answer, the finding, the files the model saw, and the test command; the gate
writes `pr_ready` or a reason. `scripts/check-loop-gate.py` runs this file
against throwaway repositories, one rule per case.

Source of truth: this file. `ai-issue-fix.yml` is meant to fetch it at
`LOOP_GATE_REF` rather than carry a copy; until that switch lands, the
workflow still carries its own copy and this file is what that copy is
checked against.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ['GITHUB_WORKSPACE']).resolve()
WORK = (ROOT / (os.environ.get('WORKING_DIR') or '.')).resolve()
FINDING_FILE = Path(os.environ.get('FINDING_FILE') or '/tmp/finding.json')
INPUTS_FILE = Path(os.environ.get('INPUTS_FILE') or '/tmp/lazy-fix-inputs.json')
FAILURE_FILE = Path(os.environ.get('FAILURE_FILE') or '/tmp/last-failure.json')
RECEIPT_FILE = Path(os.environ.get('RECEIPT_FILE') or '/tmp/loop-receipt.json')
RESULT_FILE = Path(os.environ['RESULT_FILE'])
GATE_OUTPUT_DIR = Path(os.environ.get('GATE_OUTPUT_DIR')
                       or (Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-gate'))
TEST_COMMAND = os.environ.get('TEST_COMMAND') or ''
SETUP_COMMAND = (os.environ.get('SETUP_COMMAND') or '').strip()
TEST_GLOB = os.environ.get('TEST_GLOB') or r'(^|/)tests?/|(^|/)__tests__/'
REQUIRE_TEST = (os.environ.get('REQUIRE_TEST') or 'true') == 'true'
MIN_CONFIDENCE = float(os.environ.get('MIN_CONFIDENCE') or 0.5)
# `assertion` refuses a red run that is only an import or a compile error.
# `exit` trusts the exit code, for a test command that prints nothing.
TEST_FAILURE = (os.environ.get('TEST_FAILURE') or 'assertion').strip().lower()

# A patch may not edit the files that decide what the gate is, or the
# workflows that run it: a fixer that can rewrite its own gate can pass.
DENIED_PREFIXES = ('.git/', '.github/', '.agentsmarket/')

# A test is code the model wrote. It gets no token, no provider key and no
# file the next step reads: the env it inherits is the one it needs, not the
# one this workflow happens to have. The artifact paths are removed too: the
# test must not be able to find or write the files the gate publishes.
LEAKED = (
    'GH_TOKEN', 'GITHUB_TOKEN', 'ACTIONS_RUNTIME_TOKEN',
    'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_URL',
    'GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH', 'GITHUB_STATE',
    'GITHUB_STEP_SUMMARY', 'GATE_OUTPUT_DIR', 'RESULT_FILE',
    'FINDING_FILE', 'INPUTS_FILE', 'FAILURE_FILE', 'RECEIPT_FILE',
    'PATCH_DIR', 'VERIFIED_DIR', 'PREVIOUS_FILE',
    'MINIMAX_API_KEY', 'OPENROUTER_API_KEY', 'OPENCODE_API_KEY',
    'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'REPLICATE_API_TOKEN',
)

# Checked first: an import or a compile error is not a behaviour failure,
# even when the runner also prints the word "expected".
BUILD_MARKERS = (
    'SyntaxError', 'ModuleNotFoundError', 'ImportError', 'IndentationError',
    'Cannot find module', 'MODULE_NOT_FOUND', 'ERR_MODULE_NOT_FOUND',
    'Failed to resolve import', 'Test suite failed to run', 'No test suite found', 'Failed to load',
    'error TS', 'Unexpected token', 'Unexpected end of input',
    'ERROR collecting', 'errors during collection', 'cannot import name',
    'build failed', '[build failed]', 'could not compile',
)

# A crash is not an assertion: the test ran, the old code raised, and the
# result the fix is about was never checked. Line-anchored so an exception
# name quoted inside an assertion message does not count, and `AssertionError`
# is excluded because that one is the assertion. Build markers are checked
# first, so a `ModuleNotFoundError` or a `SyntaxError` stays `build`.
# A false refusal costs a retry; a false acceptance opens a pull request that
# proves nothing, so the match is deliberately broad.
RUNTIME_MARKER = re.compile(
    r'(?m)^\s*(?:E\s+)?[\w.]*(?<!Assertion)(?:Error|Exception):'
)
ASSERTION_MARKERS = (
    'AssertionError', 'Assertion failed', 'assert.', 'assert(',
    'expect(', 'toBe', 'toEqual', 'toStrictEqual', 'FAILED', 'FAIL:',
    '--- FAIL:', '✕', '×', 'not equal', 'deep equal',
)
JEST_SUMMARY = 'Summary of all failing tests'

APPLIED: list[str] = []
CREATED: list[str] = []

receipt = {
    'schema': 1,
    'finding': {},
    'analysis': {'claim_check': None, 'fix_shape': None},
    'patch': {'files': [], 'sha256': None, 'bytes': 0,
              'contract_check': None, 'impact': None},
    'test': {'path': None, 'command': TEST_COMMAND, 'glob': TEST_GLOB,
             'require_test': REQUIRE_TEST},
    'gate': {'result': 'fail', 'reason': None,
             'red': {'exit': None, 'class': None}, 'green': {'exit': None}},
    'policy': {'min_confidence': MIN_CONFIDENCE, 'test_failure': TEST_FAILURE},
    # Which rung the finding's path was under, and the rule that chose it.
    # The gate does not act on it; the receipt is how a run is read, and the
    # reader is entitled to know why it merged — or did not.
    'autonomy': {
        'rung': os.environ.get('AUTONOMY') or 'patch',
        'rule': os.environ.get('PATH_RULE') or '',
        'paths_sha': os.environ.get('PATH_POLICY_SHA') or '',
    },
    'run': {
        'repository': os.environ.get('GITHUB_REPOSITORY'),
        'run_id': os.environ.get('GITHUB_RUN_ID'),
        'sha': os.environ.get('GITHUB_SHA'),
    },
}


def write_private(path: Path, text: str) -> None:
    """Write a file only this user can read, creating its directory 0700."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def write_receipt():
    write_private(RECEIPT_FILE, json.dumps(receipt, indent=2) + '\n')


def run_command(command: str, *, cwd: Path, env: dict, timeout: int = 1800):
    """Run a shell command in its own process group, and leave no stragglers.

    The test is model-written code under the same user as the gate. A child
    it spawns into the background normally stays in this process group and
    is killed when the command ends or times out. That is best-effort
    cleanup, not a security boundary: same-UID code can still read
    RUNNER_TEMP, and a child that calls setsid() leaves the process group.
    What contains a test is that this job holds no token and no provider
    key, and that publish re-checks what it is handed.
    """
    proc = subprocess.Popen(
        command, shell=True, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, cwd=cwd, env=env,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return subprocess.CompletedProcess(command, 124, out, err)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def emit(name, value):
    delimiter = f'AGENTSMARKET_{secrets.token_hex(16)}'
    while delimiter in str(value):
        delimiter = f'AGENTSMARKET_{secrets.token_hex(16)}'
    with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
        f.write(f'{name}<<{delimiter}\n{value}\n{delimiter}\n')


def is_test(rel: str) -> bool:
    return bool(re.search(TEST_GLOB, rel))


def denied(rel: str) -> bool:
    return rel == '.git' or rel.startswith(DENIED_PREFIXES)


def clean_rel(value) -> str:
    rel = str(value or '').replace('\\', '/').strip()
    while rel.startswith('./'):
        rel = rel[2:]
    return rel.lstrip('/')


def classify_red(output: str) -> str:
    """Why did the test fail on the old tree?

    `build` is an import, syntax, collection or compile failure: the test
    never ran, so the failure says nothing about behaviour. `runtime` is the
    old code raising inside the test: it ran, but the test stopped at the
    crash and never asserted the fix. `assertion` is a test that ran and
    failed on what it asserted. `unknown` is a failure this gate cannot read,
    and it is refused rather than trusted.
    """
    if any(marker in output for marker in BUILD_MARKERS):
        return 'build'
    # Jest prints console output from every suite, passing ones included,
    # before "Summary of all failing tests". A passing test that exercises
    # an error path logs `Error: ...`, which is not the new test crashing.
    # Read the failure class from the summary when the runner has one.
    summary_at = output.find(JEST_SUMMARY)
    failed = output[summary_at:] if summary_at != -1 else output
    if RUNTIME_MARKER.search(failed):
        return 'runtime'
    if any(marker in failed for marker in ASSERTION_MARKERS):
        return 'assertion'
    return 'unknown'


# The failed tests, in the runner's own words. The runners write them in
# three shapes: vitest writes " FAIL  file > suite > test", unittest writes
# "FAIL: test_name (module.Class)" and pytest writes "FAILED file.py::test".
# Vitest colours its output even when it is not a terminal, so the escape
# codes come off before the lines are read.
ANSI = re.compile(r'\x1b\[[0-9;]*m')
FAILED_VITEST = re.compile(r'^\s*FAIL\s+(?P<name>\S.*?)\s*$')
FAILED_UNITTEST = re.compile(r'^\s*(?:FAIL|ERROR):\s+(?P<name>\S+)\s+\((?P<cls>[^)]+)\)')
FAILED_PYTEST = re.compile(r'^\s*FAILED\s+(?P<name>\S+::\S+)')


def failing_tests(detail: str, limit: int = 3) -> list[str]:
    """The names of the tests that failed, as the runner printed them.

    A refusal that says only "the tests fail on the patch" sends the reader
    to the run log. These names are what the reader needs to decide what to
    do about it, so they travel with the reason.

    A runner whose output names nothing leaves the reason alone: a name that
    was guessed is worse than no name.
    """
    names: list[str] = []
    for line in ANSI.sub('', detail).splitlines():
        match = FAILED_VITEST.match(line)
        if match:
            name = match.group('name')
        else:
            match = FAILED_UNITTEST.match(line)
            if match:
                name = f"{match.group('cls')}.{match.group('name')}"
            else:
                match = FAILED_PYTEST.match(line)
                name = match.group('name') if match else ''
        if not name or name in names:
            continue
        names.append(name[:160])
        if len(names) >= limit:
            break
    return names


def last_answer(raw: str):
    clean = re.sub(r'\x1b\[[0-9;]*m', '', raw)
    clean = re.sub(r'(?m)^\s*│ ?', '', clean)
    decoder, found, i = json.JSONDecoder(), None, 0
    while True:
        j = clean.find('{', i)
        if j < 0:
            return found
        try:
            obj, i = decoder.raw_decode(clean, j)
        except Exception:
            i = j + 1
            continue
        if isinstance(obj, dict) and 'analysis' in obj and 'fix' in obj:
            found = obj


def main() -> int:
    if not TEST_COMMAND:
        fail('TEST_COMMAND is empty — a patch with no gate is not opened')
    try:
        re.compile(TEST_GLOB)
    except re.error as error:
        fail(f'TEST_GLOB is not a regular expression: {error}')

    finding = json.loads(FINDING_FILE.read_text())
    receipt['finding'] = {
        key: finding.get(key) for key in ('id', 'path', 'severity', 'title')
    }
    finding_path = clean_rel(finding.get('path'))
    if denied(finding_path):
        fail(f'the finding points at a file the loop may not edit: {finding_path}')

    text = RESULT_FILE.read_text(errors='replace')
    answer = last_answer(text)
    if not answer:
        fail('the pipeline returned no patch')
    analysis, fix = answer.get('analysis') or {}, answer.get('fix') or {}
    # Record what the model says it verified and could not verify before any
    # refusal, so a refusal receipt says which claim check failed or was
    # unverifiable, not just that the gate said no.
    receipt['analysis'] = {
        'claim_check': analysis.get('claim_check'),
        'fix_shape': analysis.get('fix_shape'),
    }
    receipt['patch']['contract_check'] = fix.get('contract_check')
    receipt['patch']['impact'] = fix.get('impact')
    if (os.environ.get('AUTONOMY') or '') == 'propose':
        # The policy marked this path as one where a human decides: the rung
        # is checked before the model's verdict, because a proposal is the
        # answer even when the first pass calls the finding not real — closing
        # it is one of the options. The proposal travels to the report job,
        # which files it as an issue — a proposal that lives in a log is a
        # proposal nobody reads. No pull request opens, whatever the model wrote.
        adr = fix.get('adr')
        if not isinstance(adr, dict) or not adr:
            fail('the path is proposed, and the model wrote no proposal')
        emit('proposal', json.dumps({'adr': adr, 'finding': finding},
                                    separators=(',', ':')))
        fail('the path is proposed, not patched',
             'the policy marked this path as one where a human decides')
    if not analysis.get('is_real'):
        fail('the finding is not real in the current checkout',
             analysis.get('explanation', ''))
    if not analysis.get('fixable'):
        fail('the finding is not mechanically fixable',
             analysis.get('explanation', ''))
    confidence = float(fix.get('confidence') or 0)
    if confidence < MIN_CONFIDENCE:
        fail(f'the fix confidence {confidence} is below {MIN_CONFIDENCE}')
    edits = fix.get('edits') or []
    if not edits:
        fail('the patch has no edits')

    # Which file a fix belongs in is a judgement call, and every rule that
    # named one file rejected a correct patch: #419 is quoted from inputs.ts,
    # its analysis says inputs.ts, and its fix is to drop two defaults in
    # action.yml. What the applier can honestly require is smaller: every
    # edited file must be one the model was shown, and at least one edit must
    # be outside a test.
    try:
        sent = set(json.loads(INPUTS_FILE.read_text())['source_files'])
    except (OSError, ValueError, KeyError):
        sent = set()

    original = {}
    spans, changed_lines, by_file = [], [], {}
    for edit in edits:
        rel = clean_rel(edit.get('file'))
        if not rel or '..' in Path(rel).parts:
            fail(f'edit path escapes the repository: {rel}')
        if denied(rel):
            fail(f'edit path is the policy or a workflow: {rel}')
        if sent and rel not in sent:
            fail(f'edit file was not shown to the model: {rel}')
        by_file.setdefault(rel, []).append(edit)

    for rel, file_edits in by_file.items():
        path = (ROOT / rel).resolve()
        if ROOT not in path.parents or not path.is_file():
            fail(f'edit file is not in the checkout: {rel}')
        content = path.read_text()
        original[rel] = content
        planned = []
        for edit in file_edits:
            old = edit.get('old_snippet') or ''
            new = edit.get('new_snippet') or ''
            if not old.strip():
                fail(f'{rel}: empty old_snippet')
            count = content.count(old)
            if count != 1:
                fail(f'{rel}: old_snippet occurs {count} times, not once')
            index = content.index(old)
            # Line numbers are computed against the original file: an edit
            # above the analyzed line shifts it.
            start = content[:index].count('\n') + 1
            end = start + old.count('\n')
            planned.append((index, index + len(old), old, new, start, end))
            for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm=''):
                if line.startswith(('+++', '---')):
                    continue
                if line.startswith(('+', '-')):
                    changed_lines.append(line[1:])
        planned.sort()
        for first, second in zip(planned, planned[1:]):
            if first[1] > second[0]:
                fail(f'{rel}: two edits overlap')
        updated = content
        for index, end_index, old, new, _, _ in reversed(planned):
            updated = updated[:index] + new + updated[end_index:]
        path.write_text(updated)
        APPLIED.append(rel)
        spans.extend((rel, start, end) for _, _, _, _, start, end in planned)

    if not any(not is_test(rel) for rel, _, _ in spans):
        fail('every edit is in a test file — the patch changes no behaviour')
    meaningful = [line.strip() for line in changed_lines if line.strip()]
    if meaningful and all(
        line.startswith(('import ', 'from ', 'use ', '#include', '//', '/*', '*', '*/', '#'))
        for line in meaningful
    ):
        fail('the patch changes only imports, comments or blank lines')

    test_rel = clean_rel(fix.get('test_path'))
    test_body = fix.get('test_content') or ''
    test_edited = any(is_test(rel) for rel, _, _ in spans)
    if test_rel and test_body and not (ROOT / test_rel).exists():
        if not is_test(test_rel):
            fail(f'the new test {test_rel} is outside the test glob and would never run')
        test_target = (ROOT / test_rel).resolve()
        if ('..' in Path(test_rel).parts or denied(test_rel)
                or ROOT not in test_target.parents):
            fail(f'the new test path escapes the repository: {test_rel}')
        path = test_target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(test_body if test_body.endswith('\n') else test_body + '\n')
        CREATED.append(test_rel)
        test_edited = True
    if REQUIRE_TEST and not test_edited:
        if test_rel and test_body and (ROOT / test_rel).exists():
            fail(
                f'the test_path {test_rel} already exists — add the test inside it with an edit, or write a new file',
                json.dumps({
                    'files': sorted(by_file),
                    'test_path': test_rel,
                    'test_content_chars': len(test_body),
                    'require_test': REQUIRE_TEST,
                }),
            )
        fail(
            'the fix has no test',
            json.dumps({
                'files': sorted(by_file),
                'test_path': test_rel,
                'test_content_chars': len(test_body),
                'require_test': REQUIRE_TEST,
            }),
        )
    # Names the test on a refusal too: the receipt is how the comment on the
    # issue names which test the gate refused, not only why.
    receipt['test']['path'] = test_rel or next(
        (rel for rel, _, _ in spans if is_test(rel)), None)

    test_tmp = Path(tempfile.mkdtemp(
        prefix='loop-test-', dir=os.environ.get('RUNNER_TEMP') or None))
    test_tmp.chmod(0o700)
    run_env = dict(os.environ)
    # A self-hosted /tmp is often a small tmpfs: a pnpm install fills it and
    # dies with ENOSPC while the workspace volume has room. The test gets a
    # directory of its own, not the one the gate's artifacts live in.
    run_env['TMPDIR'] = str(test_tmp)
    for leaked in LEAKED:
        run_env.pop(leaked, None)
    options = dict(cwd=WORK, env=run_env)

    if SETUP_COMMAND:
        done = run_command(SETUP_COMMAND, **options)
        if done.returncode != 0:
            fail('the setup command failed', (done.stdout + done.stderr)[-4000:])
    tests = run_command(TEST_COMMAND, **options)
    receipt['gate']['green']['exit'] = tests.returncode
    if tests.returncode != 0:
        detail = (tests.stdout + tests.stderr)[-4000:]
        names = failing_tests(detail)
        reason = 'the tests fail on the patch'
        if names:
            reason += ': ' + '; '.join(names)
        fail(reason, detail)

    # The pipeline is told to write a test that fails before the fix and
    # passes after. Only the caller can check the first half: run the suite
    # again with the non-test edits undone and the test edits kept.
    if test_edited:
        reverted = {}
        for rel in APPLIED:
            if is_test(rel):
                continue
            path = (ROOT / rel).resolve()
            reverted[rel] = path.read_text()
            path.write_text(original[rel])
        try:
            if SETUP_COMMAND:
                done = run_command(SETUP_COMMAND, **options)
                if done.returncode != 0:
                    fail('the setup command fails on the old code',
                         (done.stdout + done.stderr)[-4000:])
            before = run_command(TEST_COMMAND, **options)
        finally:
            for rel, text in reverted.items():
                (ROOT / rel).write_text(text)
        output = before.stdout + before.stderr
        receipt['gate']['red'] = {
            'exit': before.returncode,
            'class': classify_red(output) if before.returncode != 0 else None,
        }
        if before.returncode == 0:
            fail('the test passes on the old code too — it guards nothing',
                 output[-4000:])
        red_class = receipt['gate']['red']['class']
        if TEST_FAILURE == 'assertion' and red_class != 'assertion':
            # "the old code never ran" is only true of a build failure: a
            # `runtime` red ran the old code and stopped on its exception.
            if red_class == 'build':
                why = 'the old code never ran'
            elif red_class == 'runtime':
                why = 'the test stopped at the error instead of asserting the fix'
            else:
                why = 'the gate could not read the failure'
            article = 'an' if red_class == 'unknown' else 'a'
            fail(
                f'the test fails on the old code with {article} {red_class} error, not an assertion — '
                f'{why}, so the failure proves nothing',
                output[-4000:],
            )

    for rel in CREATED:
        subprocess.run(['git', '-C', str(ROOT), 'add', '-N', '--', rel], check=False)
    diff = subprocess.run(['git', '-C', str(ROOT), 'diff', '--no-color'],
                          capture_output=True, text=True).stdout
    GATE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(GATE_OUTPUT_DIR / 'changed.txt',
                  '\n'.join(dict.fromkeys(APPLIED + CREATED)) + '\n')
    write_private(GATE_OUTPUT_DIR / 'fix.diff', diff)

    patch_hash = hashlib.sha256(diff.encode()).hexdigest()
    receipt['patch'] = {
        'files': sorted(set(APPLIED + CREATED)),
        'sha256': patch_hash,
        'bytes': len(diff.encode()),
        'contract_check': fix.get('contract_check'),
        'impact': fix.get('impact'),
    }
    receipt['gate']['result'] = 'pass'

    title = f"fix: {finding.get('title', 'a review finding')}"[:72]
    body = '\n'.join([
        f"Closes #{os.environ['ISSUE_NUMBER']}",
        '',
        '## What the review found',
        f"{finding.get('what', '')}",
        f"{finding.get('problem', '')}".strip(),
        '',
        '## The fix',
        fix.get('explanation', ''),
        '',
        '## Tests',
        f"`{TEST_COMMAND}` passed on the patch, and the new test failed on the old code.",
        '',
        '<details><summary>loop receipt</summary>',
        '',
        '```json',
        json.dumps(receipt, indent=2),
        '```',
        '</details>',
        '',
        f"<!-- agentsmarket-fix-issue:{os.environ['ISSUE_NUMBER']} -->",
    ])
    write_private(GATE_OUTPUT_DIR / 'result.json', json.dumps({
        'title': title,
        'body': body,
        'branch': f"agentsmarket/fix-{finding['id'][:12]}",
        'diff': diff,
        'files': sorted(set(APPLIED + CREATED)),
    }))
    write_receipt()
    emit('pr_ready', 'true')
    emit('diff', diff)
    print(f"::notice::the patch applies and the tests pass: {', '.join(sorted(set(APPLIED + CREATED)))}")
    return 0


def revert():
    for rel in APPLIED:
        subprocess.run(['git', '-C', str(ROOT), 'checkout', '--', rel], check=False)
    for rel in CREATED:
        (ROOT / rel).unlink(missing_ok=True)


def fail(reason: str, detail: str = ''):
    """Write the reason, leave the tree as it was, and exit non-zero.

    The reason is what the issue comment and the receipt carry, and the
    comment is the only thing a human reads: it has to name what failed.
    """
    revert()
    write_private(FAILURE_FILE, json.dumps({
        'reason': reason,
        'detail': detail[:4000],
        # The failing tests, in the runner's own words. The comment on the
        # issue names them beside the class so the reader knows which test
        # to change without opening the run log.
        'tests': failing_tests(detail),
    }))
    receipt['gate']['result'] = 'fail'
    receipt['gate']['reason'] = reason
    write_receipt()
    print(f'::warning::{reason}')
    if detail:
        print(detail[-4000:])
    sys.exit(1)


if __name__ == '__main__':
    raise SystemExit(main())
