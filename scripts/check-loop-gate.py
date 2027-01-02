#!/usr/bin/env python3
"""What the gate does, checked against throwaway repositories.

    python3 scripts/check-loop-gate.py

`scripts/loop-gate.py` is the half of the loop that decides whether a model's
patch may become a draft pull request. It is the one place a model cannot
argue with, so every rule it claims to enforce is checked here, including the
cases where it must say no:

  * a test that passes on the old code;
  * a patch that only touches tests, imports or comments;
  * an `old_snippet` that occurs twice, or a path outside the repository;
  * a file the model was not shown;
  * a patch that edits the policy or a workflow;
  * a test that fails on the old code because it cannot import or because the
    old code crashed, not because an assertion ran.

The last one is the reason this file exists. A `ModuleNotFoundError` is a red
run, and the old gate accepted it; the test never executed, so the failure
proved nothing about behaviour. A crash is refused for the same reason: the
test stopped at the exception and never asserted the fix.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

GATE = Path(__file__).with_name('loop-gate.py')
TEST_COMMAND = "python3 -m unittest discover -s tests -p 'test_*.py'"

BASE_CALC = """\
def add(a, b):
    return a + b


def discount(price):
    return price
"""

BASE_TEST = """\
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""

NEW_TEST = """\
import unittest

from calc import discount


class DiscountTest(unittest.TestCase):
    def test_discount(self):
        self.assertEqual(discount(100), 90)
"""

# The old code does not return a wrong price, it raises: the red run is the
# crash, not an assertion the test made about the fix.
BASE_CRASH = """\
def add(a, b):
    return a + b


def discount(price):
    raise ValueError('discount is not implemented yet')
"""

FINDING = {
    'id': 'f' * 12,
    'path': 'calc.py',
    'severity': 'must_fix',
    'title': 'discount does not apply the discount',
    'what': 'discount returns the price unchanged',
    'problem': 'a 10% discount is not applied',
}

failures = 0


def check(name: str, ok: bool, detail: str = '') -> None:
    global failures
    if ok:
        print(f'ok   {name}')
    else:
        failures += 1
        print(f'FAIL {name}{f" — {detail}" if detail else ""}')


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.email=check@example.com', '-c', 'user.name=check', *args],
        cwd=repo, check=True, capture_output=True, text=True,
    )


def make_repo(tmp: Path, calc: str = BASE_CALC, extra: dict[str, str] | None = None) -> Path:
    repo = tmp / 'repo'
    (repo / 'tests').mkdir(parents=True)
    (repo / 'calc.py').write_text(calc)
    (repo / 'tests' / 'test_calc.py').write_text(BASE_TEST)
    for rel, text in (extra or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, 'init', '-q')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'base')
    return repo


CLAIM_CHECK = {
    'citation': 'verified',
    'consequence': 'reproduced',
    'note': 'calc.py:6 returns price unchanged; the finding quote matches.',
}
FIX_SHAPE = {'shape': 'local', 'where': 'keep the discount rule in discount()'}
CONTRACT_CHECK = 'discount(price) returns the discounted price; no errors or side effects.'
IMPACT = {'siblings': 'not_supplied', 'callers': 'not_supplied',
          'contract': 'checked every line of discount()'}

ADR = {
    'problem': 'The discount rule is spread over three call sites.',
    'options': ['One function that owns the rule.',
                'A table the call sites read.'],
    'cost': 'One change and a test; the table touches every caller.',
    'risk': 'The table makes the rule configurable, and nobody reads it.',
    'acceptance_criteria': ['one place decides the discount'],
    'what_kills_it': 'A caller that needs a different rule.',
}


def result(edits, test_path=None, test_content=None, confidence=0.9,
           is_real=True, fixable=True, adr=None, claim_check=None,
           fix_shape=None):
    fix = {
        'confidence': confidence,
        'explanation': 'the smallest patch',
        'edits': edits,
        'test_path': test_path,
        'test_content': test_content,
        'contract_check': CONTRACT_CHECK,
        'impact': IMPACT,
    }
    if adr is not None:
        fix['adr'] = adr
    return {
        'analysis': {
            'is_real': is_real,
            'fixable': fixable,
            'explanation': 'checked by the fixture',
            'claim_check': claim_check or CLAIM_CHECK,
            'fix_shape': fix_shape or FIX_SHAPE,
        },
        'fix': fix,
    }


def run_gate(repo: Path, payload: dict, *, finding=None, inputs=None,
             test_command=TEST_COMMAND, test_failure='assertion',
             min_confidence='0.5', require_test='true', autonomy=''):
    tmp = repo.parent
    result_file = tmp / 'result.json'
    finding_file = tmp / 'finding.json'
    inputs_file = tmp / 'inputs.json'
    failure_file = tmp / 'failure.json'
    receipt_file = tmp / 'receipt.json'
    output_file = tmp / 'gh_output'
    result_file.write_text(json.dumps(payload))
    finding_file.write_text(json.dumps(finding or FINDING))
    inputs_file.write_text(json.dumps(inputs or {
        'source_files': {'calc.py': BASE_CALC, 'tests/test_calc.py': BASE_TEST},
    }))
    env = dict(os.environ)
    env.update({
        'GITHUB_WORKSPACE': str(repo),
        'GITHUB_OUTPUT': str(output_file),
        'RESULT_FILE': str(result_file),
        'FINDING_FILE': str(finding_file),
        'INPUTS_FILE': str(inputs_file),
        'FAILURE_FILE': str(failure_file),
        'RECEIPT_FILE': str(receipt_file),
        'TEST_COMMAND': test_command,
        'SETUP_COMMAND': '',
        'TEST_GLOB': r'(^|/)tests?/',
        'WORKING_DIR': '.',
        'REQUIRE_TEST': require_test,
        'MIN_CONFIDENCE': min_confidence,
        'TEST_FAILURE': test_failure,
        'ISSUE_NUMBER': '1',
        'GITHUB_REPOSITORY': 'example/repo',
        'GITHUB_RUN_ID': '1',
        'GITHUB_SHA': '0' * 40,
        'GATE_OUTPUT_DIR': str(tmp / 'gate-out'),
        'RUNNER_TEMP': str(tmp),
    })
    if autonomy:
        env['AUTONOMY'] = autonomy
    done = subprocess.run([sys.executable, str(GATE)], cwd=repo, env=env,
                          capture_output=True, text=True)
    return done, failure_file, receipt_file, output_file


def reason(failure_file: Path) -> str:
    try:
        return json.loads(failure_file.read_text())['reason']
    except (OSError, ValueError, KeyError):
        return ''


def outputs(path: Path) -> dict[str, str]:
    """The step outputs the gate wrote, whatever delimiter it chose."""
    if not path.is_file():
        return {}
    lines = path.read_text().splitlines()
    found: dict[str, str] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        if '<<' in line:
            name, _, delimiter = line.partition('<<')
            body: list[str] = []
            index += 1
            while index < len(lines) and lines[index] != delimiter:
                body.append(lines[index])
                index += 1
            found[name] = '\n'.join(body)
        elif '=' in line:
            name, _, value = line.partition('=')
            found[name] = value
        index += 1
    return found


def main() -> int:
    cases = []

    def case(name):
        def register(fn):
            cases.append((name, fn))
            return fn
        return register

    @case('accepts a patch whose test fails on the old code')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, _, receipt, output = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        check('accepts a patch whose test fails on the old code',
              done.returncode == 0, done.stdout + done.stderr)
        check('  the workflow is told to open the draft',
              outputs(output).get('pr_ready') == 'true',
              output.read_text() if output.is_file() else '')
        data = json.loads(receipt.read_text())
        check('  the receipt says pass', data['gate']['result'] == 'pass')
        check('  the receipt names the red class',
              data['gate']['red'] == {'exit': 1, 'class': 'assertion'},
              json.dumps(data['gate']['red']))
        check('  the receipt carries a patch hash', bool(data['patch']['sha256']))

    @case('refuses a test that passes on the old code')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        payload = result(
            [{'file': 'calc.py',
              'old_snippet': 'def discount(price):\n    return price',
              'new_snippet': 'def discount(amount):\n    return amount'}],
            test_path='tests/test_discount.py',
            test_content=NEW_TEST.replace('90', '100'),
        )
        done, failure, receipt, _ = run_gate(repo, payload)
        check('refuses a test that passes on the old code',
              done.returncode != 0 and 'guards nothing' in reason(failure),
              reason(failure))
        check('  the receipt says fail',
              json.loads(receipt.read_text())['gate']['result'] == 'fail')

    @case('a red run names the failing test')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return a + b',
              'new_snippet': 'return a + b + 1'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        text = reason(failure)
        check('a red run names the failing test',
              done.returncode != 0 and 'the tests fail on the patch' in text
              and 'test_add' in text, text)

    @case('a red run the runner does not name keeps the plain reason')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(
            repo, result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_command='echo "the suite exploded"; exit 1')
        text = reason(failure)
        check('a red run the runner does not name keeps the plain reason',
              done.returncode != 0 and text == 'the tests fail on the patch', text)

    @case('a coloured failure is still read')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        # Vitest colours its output even when it is not a terminal.
        (repo / 'red.txt').write_text(
            '\x1b[1m\x1b[31m FAIL \x1b[39m\x1b[22m'
            ' tests/x.test.ts > suite > test\n')
        done, failure, _, _ = run_gate(
            repo, result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_command='cat red.txt; exit 1')
        text = reason(failure)
        check('a coloured failure is still read',
              done.returncode != 0 and 'tests/x.test.ts > suite > test' in text, text)

    @case('refuses a patch that only edits tests')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'tests/test_calc.py',
              'old_snippet': 'class CalcTest(unittest.TestCase):',
              'new_snippet': 'class CalcTest(unittest.TestCase):\n    def test_extra(self):\n        self.assertTrue(True)'}],
        ))
        check('refuses a patch that only edits tests',
              done.returncode != 0 and 'every edit is in a test file' in reason(failure),
              reason(failure))

    @case('refuses a patch that only adds imports')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'def add(a, b):',
              'new_snippet': 'import os\n\n\ndef add(a, b):'}],
            test_path='tests/test_discount.py',
            test_content=NEW_TEST.replace('90', '100'),
        ))
        check('refuses a patch that only adds imports',
              done.returncode != 0 and 'only imports' in reason(failure),
              reason(failure))

    @case('refuses an old_snippet that occurs twice')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, calc=BASE_CALC + '\n\ndef tax(price):\n    return price\n')
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        check('refuses an old_snippet that occurs twice',
              done.returncode != 0 and 'occurs 2 times' in reason(failure),
              reason(failure))

    @case('refuses a path outside the repository')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': '../outside.py', 'old_snippet': 'x',
              'new_snippet': 'y'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        check('refuses a path outside the repository',
              done.returncode != 0 and 'escapes the repository' in reason(failure),
              reason(failure))

    @case('refuses a file the model was not shown')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={'other.py': 'value = 1\n'})
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'other.py', 'old_snippet': 'value = 1',
              'new_snippet': 'value = 2'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        check('refuses a file the model was not shown',
              done.returncode != 0 and 'was not shown' in reason(failure),
              reason(failure))

    @case('refuses a patch that edits the policy')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={
            '.agentsmarket/loop.yaml': 'tests:\n  command: true\n',
        })
        done, failure, _, _ = run_gate(repo, result(
            [{'file': '.agentsmarket/loop.yaml', 'old_snippet': 'command: true',
              'new_snippet': 'command: false'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        check('refuses a patch that edits the policy',
              done.returncode != 0 and 'policy or a workflow' in reason(failure),
              reason(failure))

    @case('refuses a test that cannot import on the old code')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        payload = result(
            [{'file': 'calc.py', 'old_snippet': 'def add(a, b):',
              'new_snippet': 'def discount_v2(price):\n    return price * 0.9\n\n\ndef add(a, b):'}],
            test_path='tests/test_discount.py',
            test_content=NEW_TEST.replace('from calc import discount',
                                          'from calc import discount_v2 as discount'),
        )
        done, failure, receipt, _ = run_gate(repo, payload)
        text = reason(failure)
        check('refuses a test that cannot import on the old code',
              done.returncode != 0 and 'not an assertion' in text,
              text)
        check('  the receipt names the build class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'build')
        data = json.loads(receipt.read_text())
        check('  the receipt names the test even on a refusal',
              (data.get('test') or {}).get('path') == 'tests/test_discount.py',
              json.dumps(data.get('test')))

    @case('classifies a Vite Failed to resolve import on the old code as build')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        # The test passes on the patch and fails on the old tree with Vite's
        # unresolved-import message, which is how Vitest reports a module
        # that the patch added. It is a build failure: the test never ran.
        command = ('sh -c \'grep -q "0.9" calc.py && exit 0; '
                   'echo "Failed to resolve import ../src/discount from '
                   'tests/discount.test.ts"; exit 1\'')
        done, failure, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_command=command,
        )
        data = json.loads(failure.read_text())
        check('classifies a Vite Failed to resolve import on the old code as build',
              done.returncode != 0 and 'with a build error' in data['reason']
              and 'not an assertion' in data['reason'], json.dumps(data))
        check('  the receipt names the build class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'build')

    @case('refuses a crash on the old code — a crash is not an assertion')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, calc=BASE_CRASH)
        payload = result(
            [{'file': 'calc.py',
              'old_snippet': "raise ValueError('discount is not implemented yet')",
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        )
        done, failure, receipt, _ = run_gate(repo, payload)
        text = reason(failure)
        check('refuses a crash on the old code — a crash is not an assertion',
              done.returncode != 0 and 'not an assertion' in text, text)
        check('  the receipt names the runtime class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'runtime')

    @case('reads the Jest failure summary, not errors logged by passing tests')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={'check.sh': """\
if grep -q "price \\* 0.9" calc.py; then exit 0; fi
cat <<'EOF'
PASS tests/other.test.ts
  console.error
    Error: DynamoDB down
      at handler (src/other.ts:10:5)

Summary of all failing tests
FAIL tests/discount.test.ts
  ● discount applies

    expect(received).toBe(expected)
    Expected: 90
    Received: 100

Tests: 1 failed
EOF
exit 1
"""})
        done, failure, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_command='sh check.sh',
        )
        check('accepts an assertion failure after a passing suite logged an error',
              done.returncode == 0, done.stdout + done.stderr)
        check('  the receipt names the assertion class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'assertion')

    @case('still refuses a crash named in the Jest failure summary')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={'check.sh': """\
if grep -q "price \\* 0.9" calc.py; then exit 0; fi
cat <<'EOF'
PASS tests/other.test.ts
  console.error
    Error: harmless

Summary of all failing tests
FAIL tests/discount.test.ts
  ● discount applies

    TypeError: Cannot read properties of undefined
      at tests/discount.test.ts:8:20

Tests: 1 failed
EOF
exit 1
"""})
        done, failure, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_command='sh check.sh',
        )
        check('refuses a crash named in the Jest failure summary',
              done.returncode != 0 and 'not an assertion' in reason(failure),
              reason(failure))
        check('  the receipt names the runtime class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'runtime')

    @case('accepts a crash when the repository opts out with failure: exit')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, calc=BASE_CRASH)
        done, _, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py',
                  'old_snippet': "raise ValueError('discount is not implemented yet')",
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ),
            test_failure='exit',
        )
        check('accepts a crash when the repository opts out with failure: exit',
              done.returncode == 0, done.stdout + done.stderr)
        check('  the receipt still names the runtime class',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'runtime')

    @case('refuses a red run it cannot classify')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={'check.sh': 'grep -q "price \\* 0.9" calc.py\n'})
        done, failure, _, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content='# no runner here\n',
            ),
            test_command='sh check.sh',
        )
        check('refuses a red run it cannot classify',
              done.returncode != 0 and 'not an assertion' in reason(failure),
              reason(failure))

    @case('accepts a red run when the repository opts out')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp, extra={'check.sh': 'grep -q "price \\* 0.9" calc.py\n'})
        done, _, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content='# no runner here\n',
            ),
            test_command='sh check.sh', test_failure='exit',
        )
        check('accepts a red run when the repository opts out',
              done.returncode == 0, done.stdout + done.stderr)
        check('  the receipt still names the class it could not read',
              json.loads(receipt.read_text())['gate']['red']['class'] == 'unknown')

    @case('refuses a low-confidence fix')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
            confidence=0.4,
        ))
        check('refuses a low-confidence fix',
              done.returncode != 0 and 'below' in reason(failure),
              reason(failure))

    @case('refuses a finding the model says is not real')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
            is_real=False,
        ))
        check('refuses a finding the model says is not real',
              done.returncode != 0 and 'not real' in reason(failure),
              reason(failure))

    @case('refuses a fix with no test')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
        ))
        check('refuses a fix with no test',
              done.returncode != 0 and 'has no test' in reason(failure),
              reason(failure))

    @case('a finding that needs a decision travels on as a proposal')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, output = run_gate(
            repo, result([], confidence=0.0, fixable=False, adr=ADR),
            autonomy='propose')
        text = output.read_text() if output.is_file() else ''
        proposal = outputs(output).get('proposal', '')
        check('a finding that needs a decision travels on as a proposal',
              done.returncode != 0
              and 'proposed, not patched' in reason(failure)
              and 'proposal' in outputs(output)
              and ADR['problem'] in proposal, reason(failure))

    @case('a proposed path still proposes when the model says not real')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, output = run_gate(
            repo, result([], confidence=0.0, is_real=False, fixable=False,
                         adr=ADR),
            autonomy='propose')
        text = output.read_text() if output.is_file() else ''
        check('a proposed path still proposes when the model says not real',
              done.returncode != 0
              and 'proposed, not patched' in reason(failure)
              and ADR['problem'] in text, reason(failure))

    @case('a proposed path never patches, whatever the model wrote')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, output = run_gate(
            repo, result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
                adr=ADR),
            autonomy='propose')
        proposal = outputs(output).get('proposal', '')
        check('a proposed path never patches, whatever the model wrote',
              done.returncode != 0
              and 'proposed, not patched' in reason(failure)
              and 'proposal' in outputs(output)
              and ADR['problem'] in proposal, reason(failure))

    @case('a proposed path without a proposal says so')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, output = run_gate(
            repo, result([], confidence=0.0, fixable=False),
            autonomy='propose')
        text = output.read_text() if output.is_file() else ''
        check('a proposed path without a proposal says so',
              done.returncode != 0
              and 'wrote no proposal' in reason(failure)
              and 'proposal' not in text, reason(failure))

    @case('a path that is not proposed offers no proposal')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        done, failure, _, output = run_gate(
            repo, result([], confidence=0.0, fixable=False, adr=ADR),
            autonomy='patch')
        text = output.read_text() if output.is_file() else ''
        check('a path that is not proposed offers no proposal',
              done.returncode != 0
              and 'not mechanically fixable' in reason(failure)
              and 'proposal' not in text, reason(failure))

    @case('the receipt names the rung and the path rule that chose it')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        os.environ['AUTONOMY'] = 'manual'
        os.environ['PATH_RULE'] = '**/payments*'
        os.environ['PATH_POLICY_SHA'] = 'a' * 64
        try:
            _, _, receipt, _ = run_gate(repo, result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
            ))
        finally:
            for name in ('AUTONOMY', 'PATH_RULE', 'PATH_POLICY_SHA'):
                os.environ.pop(name, None)
        data = json.loads(receipt.read_text())
        check('the receipt names the rung and the path rule that chose it',
              data['autonomy'] == {'rung': 'manual', 'rule': '**/payments*',
                                   'paths_sha': 'a' * 64}, json.dumps(data['autonomy']))

    @case('the receipt records what the model checked and could not see')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        _, _, receipt, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_discount.py', test_content=NEW_TEST,
        ))
        data = json.loads(receipt.read_text())
        check('the receipt records what the model checked and could not see',
              data.get('analysis') == {'claim_check': CLAIM_CHECK,
                                       'fix_shape': FIX_SHAPE}
              and data['patch'].get('contract_check') == CONTRACT_CHECK
              and data['patch'].get('impact') == IMPACT,
              json.dumps({'analysis': data.get('analysis'), 'patch': data.get('patch')}))

        refused_tmp = tmp / 'refused'
        refused_tmp.mkdir()
        refused_repo = make_repo(refused_tmp)
        _, _, refused_receipt, _ = run_gate(
            refused_repo, result([], confidence=0.0, is_real=False, fixable=False))
        refused = json.loads(refused_receipt.read_text())
        check('  a refusal still records the claim check and fix shape',
              refused['gate']['result'] == 'fail'
              and refused.get('analysis') == {'claim_check': CLAIM_CHECK,
                                              'fix_shape': FIX_SHAPE},
              json.dumps(refused.get('analysis')))

    @case('a real defect with a wrong citation is still fixed')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        mismatch = {
            'citation': 'wrong',
            'consequence': 'not_reproducible',
            'note': 'the cited section is not in this file; the defect itself is.',
        }
        done, failure, receipt, _ = run_gate(
            repo,
            result(
                [{'file': 'calc.py', 'old_snippet': 'return price',
                  'new_snippet': 'return price * 0.9'}],
                test_path='tests/test_discount.py', test_content=NEW_TEST,
                claim_check=mismatch,
            ))
        data = json.loads(receipt.read_text())
        check('a real defect with a wrong citation is still fixed',
              done.returncode == 0
              and data['gate']['result'] == 'pass'
              and data.get('analysis', {}).get('claim_check') == mismatch,
              done.stdout + done.stderr + json.dumps(data.get('analysis')))

        refused_tmp = tmp / 'claimed-false'
        refused_tmp.mkdir()
        refused_repo = make_repo(refused_tmp)
        _, _, refused_receipt, _ = run_gate(
            refused_repo,
            result([], confidence=0.0, is_real=False, fixable=False,
                   claim_check=mismatch))
        refused = json.loads(refused_receipt.read_text())
        check('  a false claim writes no patch and records the evidence',
              refused['gate']['result'] == 'fail'
              and refused.get('patch', {}).get('files') == []
              and refused.get('analysis', {}).get('claim_check') == mismatch,
              json.dumps({'patch': refused.get('patch'),
                          'analysis': refused.get('analysis')}))

    @case('a new test path cannot escape the repository or enter a denied directory')
    def _(tmp: Path) -> None:
        for test_path in ('tests/../../escape.py', '.github/tests/test_escape.py'):
            repo = tmp / test_path.replace('/', '_')
            repo.mkdir()
            sub_repo = make_repo(repo)
            done, failure, _, _ = run_gate(
                sub_repo,
                result([{'file': 'calc.py', 'old_snippet': 'return price',
                         'new_snippet': 'return price * 0.9'}],
                       test_path=test_path, test_content=NEW_TEST),
            )
            check(f'refuses a new test path {test_path!r}',
                  done.returncode != 0 and 'escapes the repository' in reason(failure),
                  reason(failure))
            check(f'  and writes no test file for {test_path!r}',
                  not (sub_repo / test_path).exists()
                  and not (repo / 'escape.py').exists())
        repo = make_repo(tmp / 'symlink')
        outside = tmp / 'outside'
        outside.mkdir()
        (repo / 'tests' / 'link').symlink_to(outside, target_is_directory=True)
        done, failure, _, _ = run_gate(
            repo,
            result([{'file': 'calc.py', 'old_snippet': 'return price',
                     'new_snippet': 'return price * 0.9'}],
                   test_path='tests/link/test_escape.py', test_content=NEW_TEST),
        )
        check('refuses a new test path through a symlink out of the repository',
              done.returncode != 0 and 'escapes the repository' in reason(failure),
              reason(failure))
        check('  and writes no test file through the symlink',
              not (outside / 'test_escape.py').exists())

    @case('the test gets its own tmp and no artifact paths')
    def _(tmp: Path) -> None:
        repo = make_repo(tmp)
        gate_out = tmp / 'gate-out'
        names = ['GATE_OUTPUT_DIR', 'RESULT_FILE', 'FINDING_FILE', 'INPUTS_FILE',
                 'FAILURE_FILE', 'RECEIPT_FILE', 'GITHUB_OUTPUT']
        body = (
            'import os\n'
            'import unittest\n'
            '\n'
            'from calc import discount\n'
            '\n'
            '\n'
            'class IsolatedTest(unittest.TestCase):\n'
            '    def test_env(self):\n'
            '        for name in ' + repr(names) + ':\n'
            '            self.assertNotIn(name, os.environ)\n'
            '        self.assertTrue(os.environ.get("TMPDIR"))\n'
            '        self.assertNotIn("loop-gate", os.environ["TMPDIR"])\n'
            '        self.assertNotEqual(os.environ["TMPDIR"], ' + repr(str(gate_out)) + ')\n'
            '        self.assertEqual(discount(100), 90)\n'
        )
        done, failure, _, _ = run_gate(repo, result(
            [{'file': 'calc.py', 'old_snippet': 'return price',
              'new_snippet': 'return price * 0.9'}],
            test_path='tests/test_isolated.py', test_content=body,
        ))
        check('the test gets its own tmp and no artifact paths',
              done.returncode == 0, done.stdout + done.stderr + reason(failure))
        check('  the gate outputs land in the private output directory',
              (gate_out / 'result.json').is_file()
              and (gate_out / 'changed.txt').is_file()
              and (gate_out / 'fix.diff').is_file(),
              sorted(p.name for p in gate_out.glob('*')) if gate_out.is_dir() else 'no dir')
        mode = stat.S_IMODE((gate_out / 'result.json').stat().st_mode) \
            if (gate_out / 'result.json').is_file() else 0
        check('  the private output is readable only by its owner', mode == 0o600, oct(mode))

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
