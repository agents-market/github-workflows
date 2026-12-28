#!/usr/bin/env python3
"""The fix half of the loop, as a script instead of a workflow.

    python3 scripts/loop-fix.py <subcommand>

`workflows/ai-issue-fix.yml` is the reference the adopters paste, and it has to
stay short enough to read: the rule in CONTRIBUTING.md is 250 lines. The logic
that does not fit — reading the policy, reading the finding, counting the open
pull requests, collecting the source files, running the fixer, writing the pull
request text — lives here, and the workflow calls one subcommand per step.

The code moved; it did not change. Every subcommand takes the same environment
variables the workflow step it replaces took, writes the same files
(`finding.json`, `lazy-fix-inputs.json`, `result.json`, `changed.txt`) under
the job's `RUNNER_TEMP`, prints the same notices and errors, and writes the
same `GITHUB_OUTPUT` keys. `scripts/check-loop-fix.py` checks that, without a
network and without a token.

The gate is not here: `scripts/loop-gate.py` decides whether a patch may become
a pull request, and it is fetched separately, at the same ref, so that a
change to the gate is a deliberate change and not a side effect of moving the
caller.

The loop runs in three jobs, because the test the model writes is code the
model wrote:

    fix     the model answers. The provider key is here and nowhere else.
    verify  the gate runs the model's test. No key, no token, no write.
    publish the patch is pushed and the draft pull request is opened.

`fix` and `verify` hand the patch to each other as an artifact, so the
answer never crosses a job boundary as a job output and never sits in a job
that also holds a credential.

Source of truth: this file. The workflow fetches it at `LOOP_GATE_REF` rather
than carry a copy.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

# Per-run files live under RUNNER_TEMP, not /tmp: two jobs on one self-hosted
# machine share /tmp and read each other's finding or result. The paths are
# read from the environment so a check can point them at a temporary
# directory; the defaults are what the workflow gets.
def run_file(name: str) -> Path:
    return Path(os.environ.get('RUNNER_TEMP') or '/tmp') / name


FINDING_FILE = Path(os.environ.get('FINDING_FILE') or run_file('finding.json'))
INPUTS_FILE = Path(os.environ.get('INPUTS_FILE') or run_file('lazy-fix-inputs.json'))

# Linux caps one argv string at 128 KB. Above that `--inputs <json>` dies with
# `OSError: [Errno 7] Argument list too long`, which names neither the flag nor
# the payload. `--inputs-file` is the way out; it is newer than the oldest CLI
# a consumer may have pinned, so a small payload keeps the old spelling and an
# old consumer keeps working.
ARG_LIMIT = 120_000


def inputs_argv(payload: str) -> list[str]:
    """How to hand the payload to `agentsmarket pipeline call`."""
    if len(payload.encode('utf-8')) > ARG_LIMIT:
        return ['--inputs-file', str(INPUTS_FILE)]
    return ['--inputs', payload]
RESULT_FILE = Path(os.environ.get('RESULT_FILE') or run_file('result.json'))
CHANGED_FILE = Path(os.environ.get('CHANGED_FILE') or run_file('changed.txt'))
FAILURE_FILE = Path(os.environ.get('FAILURE_FILE') or run_file('last-failure.json'))

# The refusal the last attempt left on the issue. The finding step reads it
# and the fix step tells the model, so a second attempt knows what the first
# one broke.
PREVIOUS_FILE = Path(os.environ.get('PREVIOUS_FILE') or run_file('previous-refusal.txt'))

# The refusal the loop writes on the issue, in a form the next run can read.
REFUSAL_MARKER = re.compile(r'<!-- agentsmarket-refusal: (.*?) -->', re.S)
# The one line of the runner's output a second attempt can act on: an
# exception a test raised, by its class. Vitest prints `ReferenceError: …`,
# pytest prints `E   AssertionError: …`; both end in `Error:` or `Exception:`.
ERROR_LINE = re.compile(
    r'^\s*(?:E\s+)?[A-Za-z_$][\w$]*(?:Error|Exception):\s*\S.*$', re.M)

# The paths the gate reads and writes. The gate has its own defaults; these
# are here so the two scripts agree when a check moves them.
GATE_FILE = Path(os.environ.get('GATE_FILE')
                 or (Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-gate.py'))

# The second gate: the review's verdict with this repository's policy applied
# to it. Fetched at the same ref as the gate, for the same reason.
VERDICT_FILE = Path(os.environ.get('VERDICT_FILE')
                    or (Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-verdict.py'))

# The gate writes the diff, the changed files and the pull request text into
# its output directory; it does not take them from the environment. The verify
# job creates a private directory for the run and copies the files out of
# there into the artifact it uploads, after the gate has passed.
GATE_DIR = Path(os.environ.get('GATE_OUTPUT_DIR')
                or (Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-gate'))


def gate_outputs(directory: Path | None = None) -> dict[str, Path]:
    base = Path(directory) if directory else GATE_DIR
    return {name: base / name for name in ('result.json', 'changed.txt', 'fix.diff')}


GATE_OUTPUTS = gate_outputs()

# The receipt the gate writes: one JSON per run, and it survives the log.
RECEIPT_FILE = Path(os.environ.get('RECEIPT_FILE') or run_file('loop-receipt.json'))

# The repository the run is in. The workflow exports GITHUB_WORKSPACE.
WORKSPACE = Path(os.environ.get('GITHUB_WORKSPACE') or '.').resolve()

# The pull request the publish job opened, for the merge rung that follows.
OPENED_URL = ''

# The two directories the jobs hand to each other through. `fix` writes the
# patch here and uploads it; `verify` downloads it, runs the gate and writes
# what the gate produced into the other one; `publish` downloads that.
#
# They are read from the environment when they are used, not when this file is
# imported, so a check can point them at a temporary directory.
PATCH_DIR = 'PATCH_DIR'
VERIFIED_DIR = 'VERIFIED_DIR'


def patch_dir() -> Path:
    """Where the model's answer waits to be uploaded."""
    default = Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-patch'
    return Path(os.environ.get(PATCH_DIR) or default)


def verified_dir() -> Path:
    """Where the gate's verdict waits to be uploaded."""
    default = Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-verified'
    return Path(os.environ.get(VERIFIED_DIR) or default)


# A test file the fixer is shown is capped: a 120 000 character file is not
# something a model reads.
TEST_CAP = 120_000
SOURCE_CAP = 200_000
# Five files: the finding's file, the other files it locates, its imports,
# and the test that proves the fix. Caller/sibling files are optional and
# come after tests, displacing related candidates first; tests are never cut
# for optional context.
MAX_SOURCE_FILES = 5
# What TypeScript writes for a module, and what it leaves out of an import.
MODULE_SUFFIXES = ('.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs')
TEST_FILE = re.compile(r'\.(test|spec)\.[cm]?[jt]sx?$')
# A file the fixer never sends, even when a source imports it by name.
SECRET_PATH = re.compile(r'(^|/)\.env|(^|/)[^/]*\.(pem|key|p12)$')

# The names the gate's own scrub list does not cover, plus the ones it does.
# The gate removes these from the environment it hands to the test, but the
# gate's list is a list of names and a name it does not know reaches the
# test. So the environment the gate is started in is built without them: the
# test inherits what the gate scrubs, and the gate's own parent holds
# nothing either.
#
# `OPENCODE_API_KEY` is here because the gate does not scrub it, and the
# third provider is the one a repository using `opencode` would have set.
SECRET_NAMES = (
    'GH_TOKEN', 'GITHUB_TOKEN',
    'MINIMAX_API_KEY', 'OPENROUTER_API_KEY', 'OPENCODE_API_KEY',
    'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'REPLICATE_API_TOKEN',
    'ACTIONS_RUNTIME_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN',
    'ACTIONS_ID_TOKEN_REQUEST_URL',
    'GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH', 'GITHUB_STATE',
    'GITHUB_STEP_SUMMARY',
)

# The comments the loop itself writes. `gh issue view` normalises the app's
# login to `github-actions`; the API and some clients keep the `[bot]` form.
BOT_AUTHORS = ('github-actions[bot]', 'github-actions', 'app/github-actions')

# The environment the gate runs in, and therefore the environment the model's
# test runs in. It is built by name rather than inherited: a job that holds a
# credential must not be able to leak it into a test, and an inherited
# environment is only as safe as the list of names somebody remembered.
def clean_env(extra: dict | None = None) -> dict:
    """The environment the gate and the test run in: no token, no key."""
    env = {name: value for name, value in os.environ.items()
           if name not in SECRET_NAMES and not name.endswith('_API_KEY')
           and not name.endswith('_API_TOKEN')}
    env.update(extra or {})
    return env


# ---------------------------------------------------------------- outputs


# A heredoc delimiter carries 128 random bits, so a value cannot close its
# own heredoc by guessing it.
DELIMITER_BYTES = 16
# ai-review.yml slices the diff at this size and marks the verdict truncated.
REVIEW_DIFF_KB = 48


def emit(name: str, value: str) -> None:
    """Write one step output, the way the runner's heredoc did."""
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    delimiter = f'AGENTSMARKET_{secrets.token_hex(DELIMITER_BYTES)}'
    while delimiter in value:
        delimiter = f'AGENTSMARKET_{secrets.token_hex(DELIMITER_BYTES)}'
    with open(path, 'a') as f:
        f.write(f'{name}<<{delimiter}\n{value}\n{delimiter}\n')


def emit_plain(name: str, value: str) -> None:
    """Write one step output as a single line, the way `echo` did.

    A newline in a plain `name=value` line starts another output; the
    values written this way are validated, and a value that reaches here
    with a newline is refused rather than allowed to inject a step output.
    """
    if '\n' in value or '\r' in value:
        raise ValueError(f'the step output {name} must be a single line')
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    with open(path, 'a') as f:
        f.write(f'{name}={value}\n')


def read_step_outputs(path: Path) -> dict[str, str]:
    """The outputs a child process wrote to its own GITHUB_OUTPUT file."""
    try:
        lines = path.read_text(errors='replace').splitlines()
    except OSError:
        return {}
    outputs: dict[str, str] = {}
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
            outputs[name] = '\n'.join(body)
        elif '=' in line:
            name, _, value = line.partition('=')
            outputs[name] = value
        index += 1
    return outputs


def say(text: str) -> None:
    """One line of the log, flushed: a child process writes to the same
    stream, and two buffers make the two arrive out of order."""
    print(text)
    sys.stdout.flush()


def notice(text: str) -> None:
    say(f'::notice::{text}')


def error(text: str) -> None:
    print(f'::error::{text}')


def git(*args: str, check: bool = True, env: dict | None = None) -> int:
    """One git command, with git's own exit code when it fails."""
    done = subprocess.run(['git', *args], capture_output=True, text=True, env=env)
    if done.stdout:
        print(done.stdout, end='')
    if done.stderr:
        print(done.stderr, end='', file=sys.stderr)
    if check and done.returncode != 0:
        raise SystemExit(done.returncode)
    return done.returncode


# ----------------------------------------------------------------- policy


def text_of(value) -> str:
    """A policy value as a string; a boolean as `true`/`false`."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value).strip()


def load_yaml(path: Path) -> dict:
    """The policy file, or an empty mapping when there is none."""
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError:
        # The runner image normally carries PyYAML; a self-hosted one may
        # not, and a policy file that cannot be read is not a reason to run
        # with the defaults nobody reviewed.
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', 'pyyaml'],
                       check=True)
        import yaml
    doc = yaml.safe_load(path.read_text()) or {}
    if not isinstance(doc, dict):
        raise SystemExit(f'::error::{path} is not a mapping')
    return doc


def severity_list(value, default: list[str]) -> str:
    """A policy list of severities as the JSON string the verdict script reads.

    A single name is a list of one: `block_on: must_fix` is what a human
    writes, and a policy that only parses when written the way the code does
    is a policy nobody writes.
    """
    if value is None:
        value = default
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise SystemExit(f'::error::review severities are not a list: {value!r}')
    return json.dumps([str(item).strip().lower() for item in value if str(item).strip()])


# The rungs the policy file may name today. An unknown rung is refused;
# one that parsed as `patch` would be a policy that silently did less than
# it says.
AUTONOMY_RUNGS = ('plan', 'issue', 'propose', 'patch', 'manual', 'merge', 'canary', 'release')
CANARY_DENIED_PREFIXES = ('.git/', '.github/', '.agentsmarket/')


def autonomy_value(value) -> str:
    """One rung, validated. Empty means unset, which reads as `patch`."""
    rung = text_of(value).lower()
    if rung and rung not in AUTONOMY_RUNGS:
        raise SystemExit(f'::error::autonomy {rung!r} is not one of '
                         f'{", ".join(AUTONOMY_RUNGS)}')
    return rung


def path_matches(when: str, path: str) -> bool:
    """One `when:` line against one repository-relative path.

    `when` is a `|`-separated list of shell globs, matched with `fnmatch`,
    so `*` crosses directories and `**` needs no special case.
    """
    return any(fnmatch.fnmatchcase(path, pattern.strip())
               for pattern in when.split('|') if pattern.strip())


def path_rules(doc: dict) -> list[dict]:
    """The `paths:` block, validated, in the order it was written.

    Version 1 has no `paths:` and behaves exactly as before. A file that
    carries the block without declaring version 2 would look like a policy
    that did nothing, so it is an error, not a default.
    """
    version = text_of(doc.get('version')) or '1'
    if version not in ('1', '2'):
        raise SystemExit(f'::error::loop.yaml version {version!r} is not 1 or 2')
    raw = doc.get('paths')
    if raw is None:
        return []
    if version != '2':
        raise SystemExit('::error::`paths:` needs `version: 2` in .agentsmarket/loop.yaml')
    if not isinstance(raw, list):
        raise SystemExit('::error::`paths:` is not a list of rules')
    rules = []
    for index, rule in enumerate(raw, start=1):
        if not isinstance(rule, dict):
            raise SystemExit(f'::error::path rule {index} is not a mapping')
        when = text_of(rule.get('when'))
        if not when:
            raise SystemExit(f'::error::path rule {index} has no `when`')
        rung = autonomy_value(rule.get('autonomy'))
        if not rung:
            raise SystemExit(f'::error::path rule {index} has no `autonomy`')
        rules.append({'when': when, 'autonomy': rung})
    return rules


def path_policy_sha(rules: list[dict]) -> str:
    """The receipt's hash: the rules themselves, not the file's whitespace."""
    if not rules:
        return ''
    canonical = json.dumps(rules, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode()).hexdigest()


# Sources that carry their own rung: the test gate cannot prove a version
# bump or the rotation of a leaked key, so these never reach the fixer with
# a patch, whatever `paths:` says. `plan` and `issue` are already below
# `propose` and stay as the policy chose them.
SOURCE_FLOORS = {'secrets': 'propose', 'osv': 'propose'}


def source_of(finding: dict) -> str:
    """The finding's source; a finding from before the field is a review."""
    return str(finding.get('source') or 'review').strip().lower() or 'review'


def finding_source() -> str:
    """The source of the finding the finding step wrote, when it is known."""
    try:
        return source_of(json.loads(FINDING_FILE.read_text()))
    except (OSError, ValueError, AttributeError):
        return 'review'


def effective_autonomy(values: dict, path: str,
                       source: str = 'review') -> tuple[str, str]:
    """The rung this finding's path is under, and the rule that chose it.

    Rules are read top to bottom and the last match wins: the file is
    written from the general to the specific, and the later rule is the
    more specific one. An unknown path inherits `autonomy:`. A source floor
    (see `SOURCE_FLOORS`) wins over any rung that would patch or merge.
    """
    rung = values.get('autonomy') or 'patch'
    rule = ''
    for item in json.loads(values.get('path_rules') or '[]'):
        if path and path_matches(item.get('when', ''), path):
            rung, rule = item.get('autonomy') or 'patch', item.get('when', '')
    # A finding about a test cannot be proven by the test gate: the test the
    # fix adds passes on the old code too. The loop proposes; a human decides.
    # An explicit `paths:` rule still wins — it is the repository speaking.
    if not rule and path and TEST_FILE.search(path):
        return 'propose', ''
    name = str(source or 'review').strip().lower() or 'review'
    floor = SOURCE_FLOORS.get(name)
    if floor and rung not in ('plan', 'issue', 'propose'):
        return floor, f'source:{name}'
    return rung, rule


def policy_values(doc: dict) -> dict:
    """The policy file as the flat set of values the workflow used."""
    tests = doc.get('tests') or {}
    limits = doc.get('limits') or {}
    review = doc.get('review') or {}
    rules = path_rules(doc)
    return {
        'test_command': text_of(tests.get('command')),
        'setup_command': text_of(tests.get('setup')),
        'working_directory': text_of(tests.get('working_directory')),
        'test_glob': text_of(tests.get('glob')),
        'require_test': text_of(tests.get('require_test', True)),
        'test_failure': text_of(tests.get('failure')),
        'max_open_prs': text_of(limits.get('max_open_prs')),
        'repo_context': text_of(doc.get('conventions')),
        'autonomy': autonomy_value(doc.get('autonomy')),
        'path_rules': json.dumps(rules, sort_keys=True, separators=(',', ':')),
        'path_policy_sha': path_policy_sha(rules),
        'review_on_diff': text_of(review.get('on_diff', True)),
        'review_block_on': severity_list(review.get('block_on'), []),
        'review_advisory_on': severity_list(review.get('advisory_on'), ['low']),
    }


def auto_merge(dispatch: str, variable: str, autonomy: str) -> str:
    """The merge rung: a dispatch input wins, then the policy, then the
    variable that predates the file.

    `manual` is not decided here. The floor belongs to the rule that set
    it, and only the publish step knows which rule that was: it reads the
    receipt. So a request to merge travels on, and the refusal is said
    where the rule can be named.
    """
    asked = (dispatch or '').lower() == 'true' or (variable or '').lower() == 'true'
    return 'true' if asked or autonomy in ('merge', 'canary', 'release') else ''


def policy(root: Path | None = None, path: Path | None = None) -> dict:
    """Read the policy file and the merge rung; write the step outputs.

    The finding's path, when the caller has one, chooses the rung: the
    global `autonomy:` is the default, and the last matching `paths:` rule
    overrides it.
    """
    root = Path(root or WORKSPACE)
    path = path or (root / '.agentsmarket' / 'loop.yaml')
    out: dict[str, str] = {}
    rung = 'patch'
    rule = ''
    if path.is_file():
        doc = load_yaml(path)
        out = policy_values(doc)
        finding_path = os.environ.get('FINDING_PATH', '')
        rung, rule = effective_autonomy(out, finding_path, finding_source())
        if rung == 'canary' and finding_path:
            denied = next((prefix for prefix in CANARY_DENIED_PREFIXES
                           if finding_path == prefix.rstrip('/')
                           or finding_path.startswith(prefix)), '')
            if denied:
                message = (f'autonomy canary is refused for {finding_path!r}: '
                           f'{denied!r} is a path the gate will not patch')
                emit_plain('reason', message)
                raise SystemExit(f'::error::{message}')
        out['autonomy'] = rung
        out['path_rule'] = rule
        print(f"policy: {path.relative_to(root)} — autonomy {rung}"
              f"{f' by {rule!r}' if rule else ''}; "
              f"gate from {'loop.yaml' if out['test_command'] else 'repository variables'}")
    out['auto_merge'] = auto_merge(
        os.environ.get('DISPATCH_AUTO_MERGE', ''),
        os.environ.get('VAR_AUTO_MERGE', ''),
        rung,
    )
    for key, value in out.items():
        emit(key, value)
    return out


# The policy file and the repository variables, joined the way the workflow
# joined them: the file wins, the variable is the fallback, and the default
# is the last of all. The workflow used to write the join out at every call
# site — `steps.policy.outputs.test_command || env.TEST_COMMAND` — and a call
# site that forgot the join tested something else than the policy said.
POLICY_DEFAULTS = {
    'test_command': '',
    'setup_command': '',
    'working_directory': '.',
    'test_glob': r'(^|/)tests?/|(^|/)__tests__/',
    'require_test': 'true',
    'test_failure': 'assertion',
    'max_open_prs': '',
    'repo_context': '',
    # The rung of the ladder. `patch` is the default and the only one that
    # is a patch; `manual`, `merge` and `release` change what happens after
    # the draft opens, and `paths:` may pick a different one per finding.
    'autonomy': '',
    'path_rules': '[]',
    'path_policy_sha': '',
    # The review: on by default, blocking nothing. A repository that has not
    # said what must not ship keeps the behaviour it had — the review reports,
    # the test gate proves.
    'review_on_diff': 'true',
    'review_block_on': '[]',
    'review_advisory_on': '["low"]',
}


def resolved_policy(root: Path | None = None) -> dict:
    """The policy of this run: the file first, the variable second.

    The variables arrive as environment variables, because that is how the
    runner hands them over; the file is read from the checkout.
    """
    root = Path(root or WORKSPACE)
    path = root / '.agentsmarket' / 'loop.yaml'
    values = dict(POLICY_DEFAULTS)
    variables = {
        'test_command': 'TEST_COMMAND',
        'setup_command': 'SETUP_COMMAND',
        'working_directory': 'WORKING_DIR',
        'test_glob': 'TEST_GLOB',
        'require_test': 'REQUIRE_TEST',
        'test_failure': 'TEST_FAILURE',
        'max_open_prs': 'MAX_OPEN_PRS',
        'repo_context': 'REPO_CONTEXT',
    }
    for key, name in variables.items():
        values[key] = os.environ.get(name, '') or values[key]
    if path.is_file():
        for key, value in policy_values(load_yaml(path)).items():
            if key in values and value:
                values[key] = value
    return values


# ---------------------------------------------------------------- finding

FINDING_BLOCK = re.compile(r'<!-- agentsmarket-finding -->\s*~~~~json\n(.*?)\n~~~~', re.S)
# The skip every old audit issue hits: the body predates the block, and the
# owner has no way to tell a silent skip from a fix that ran and found nothing.
NO_FINDING_BLOCK = 'the issue has no machine-readable finding block'
SKIP_MARKER = '<!-- agentsmarket-skip: no-finding-block -->'


def is_trusted(association: str, author: str) -> bool:
    """Who may open an issue the loop fixes."""
    return (association in ('OWNER', 'MEMBER', 'COLLABORATOR')
            or author in ('github-actions[bot]', 'app/github-actions'))


def finding_block(body: str) -> str:
    """The JSON of the machine-readable finding block, or an empty string."""
    match = FINDING_BLOCK.search(body or '')
    return match.group(1) if match else ''


def read_finding(body: str, labels: list[str]) -> tuple[dict | None, str]:
    """The finding and the audit label, or the reason there is none.

    A finding is only one this loop filed: the label comes from the review
    tool, the block comes from the body writer, and a stranger's issue has
    neither.
    """
    audit = [l for l in labels if l.startswith('agentsmarket-audit:')]
    if not audit:
        return None, 'not an agentsmarket-audit issue'
    raw = finding_block(body)
    if not raw:
        return None, NO_FINDING_BLOCK
    # A block that is not JSON is a broken body writer, and the run says so
    # by failing on it rather than by skipping the issue: the writer is the
    # thing that has to be fixed, and a silent skip hides it.
    finding = json.loads(raw)
    if not isinstance(finding, dict):
        # A list or a string where the block should be is the writer's bug,
        # not a finding to skip: fail the run the same way invalid JSON does.
        raise ValueError('the finding block is not a mapping')
    for key in ('id', 'path', 'severity', 'title'):
        if not finding.get(key):
            return None, f'the finding block has no {key}'
    finding_id = str(finding['id'])
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', finding_id) \
            or '..' in finding_id:
        # The id is part of the branch name and the `gh api` URL that deletes
        # it. A body writer that emits anything else is broken, not a finding
        # to skip: fail the run the way invalid JSON does.
        raise ValueError(f'the finding id is not a plain name: {finding_id!r}')
    return finding, audit[0]


def trusted_comment(comment: dict) -> bool:
    """Whether the loop itself wrote this comment, not a stranger."""
    author = comment.get('author')
    login = author.get('login') if isinstance(author, dict) else ''
    return login in BOT_AUTHORS


def skip_comment(label: str, comments: list[dict]) -> str:
    """The comment an old issue gets, or '' when it needs none.

    A skip is otherwise a green run with nothing on the issue: the owner
    cannot tell it from a fix that ran and found nothing. One comment, once:
    the marker is what keeps a second dispatch quiet.
    """
    if label != NO_FINDING_BLOCK:
        return ''
    if any(trusted_comment(comment) and SKIP_MARKER in (comment.get('body') or '')
           for comment in comments):
        return ''
    return ('This issue was filed by an older audit and has no machine-readable '
            'finding block, so the loop did not start a fix. Refile the finding '
            'with the current audit, or add the block to the body, then dispatch '
            f'the fix again.\n\n{SKIP_MARKER}')


def last_refusal(comments: list[dict]) -> str:
    """The reason the last refusal left on the issue, or ''.

    A refusal is a comment the loop wrote; the marker is how the next run
    finds it among the comments a human wrote too. Only comments authored by
    the GitHub Actions bot count: a stranger can copy the marker into a
    comment, and a public repository must not let that steer the next prompt
    or silence a retry.
    """
    reason = ''
    for comment in comments:
        if not trusted_comment(comment):
            continue
        for match in REFUSAL_MARKER.finditer(comment.get('body') or ''):
            reason = match.group(1).strip()
    return reason


def previous_refusal() -> str:
    """What the last attempt was refused for, if it was refused."""
    try:
        return PREVIOUS_FILE.read_text(errors='replace').strip()
    except OSError:
        return ''


# The refusals a second attempt can answer. The patch broke the suite: the
# second attempt is told which test broke and can answer it. The test guarded
# nothing: the second attempt can write a test that fails before the fix.
RETRYABLE_REFUSALS = (
    'the tests fail on the patch',
    'the test passes on the old code too',
)


def retryable(reason: str) -> bool:
    """Is this refusal one a second attempt can answer?

    The patch broke the suite: the second attempt is told which test broke
    and can answer it. The test guarded nothing: the second attempt is told
    the test was green on the old code and can write one that is red. A
    refusal that needs a decision — a stale finding, a path a human decides —
    is not retried: the second attempt would repeat it and cost a call for
    nothing.
    """
    return reason.startswith(RETRYABLE_REFUSALS)


def finding() -> int:
    """Read the finding out of the issue."""
    if os.environ.get('EVENT') != 'workflow_dispatch':
        association = os.environ.get('ASSOCIATION', '')
        author = os.environ.get('AUTHOR', '')
        if not is_trusted(association, author):
            notice('the issue was not opened by the repository owner or a collaborator')
            emit_plain('skip', 'true')
            return 0
    raw = subprocess.check_output([
        'gh', 'issue', 'view', os.environ['ISSUE'], '--repo', os.environ['REPO'],
        '--json', 'number,title,body,labels,comments',
    ], text=True)
    issue = json.loads(raw)
    labels = [l['name'] for l in issue['labels']]
    # The refusal the last attempt left, if there was one: the fix step tells
    # the model, and a second attempt that knows what the first one broke is
    # worth more than a second attempt that repeats it.
    PREVIOUS_FILE.write_text(last_refusal(issue.get('comments') or []))
    found, label = read_finding(issue['body'] or '', labels)
    if found is None:
        notice(label)
        body = skip_comment(label, issue.get('comments') or [])
        if body:
            comment_issue(body)
        emit_plain('skip', 'true')
        return 0
    # The policy step chooses the rung from this path and the fixer looks the
    # file up by it: keep the model's aside out of it.
    found['path'] = finding_path(found.get('path'))
    FINDING_FILE.write_text(json.dumps(found))
    emit_plain('skip', 'false')
    emit_plain('label', label)
    # The policy step runs after this one and chooses the rung from this path.
    emit_plain('path', found.get('path', ''))
    print(f"finding {found['id'][:12]} — {found['severity']} — {found['path']}:{found.get('start_line')}")
    return 0


# ---------------------------------------------------------------- ceiling


def open_prs(repo: str) -> list[dict]:
    """Every open pull request, with the body the two counters read.

    The REST list is paginated to the end: a fixed page cap undercounts the
    ceiling on a repository with more open pull requests. An unreadable
    answer is an error, not zero pull requests — a ceiling that fails open
    is not a ceiling.
    """
    out = subprocess.check_output([
        'gh', 'api', '--paginate', '--slurp',
        f'repos/{repo}/pulls?state=open&per_page=100',
    ], text=True)
    try:
        pages = json.loads(out or '[]')
    except ValueError as error:
        raise RuntimeError(f'gh api returned unreadable JSON: {error}') from error
    if not isinstance(pages, list):
        raise RuntimeError('gh api did not return a list of pull request pages')
    rows: list[dict] = []
    for page in pages:
        if not isinstance(page, list):
            raise RuntimeError('gh api returned a pull request page that is not a list')
        rows.extend(row for row in page if isinstance(row, dict))
    return rows


def open_fix_prs(repo: str) -> int:
    """How many open pull requests this workflow opened.

    A fix pull request is one this workflow opened, and its body says so:
    `gh label create` needs a permission the loop does not have.
    """
    return sum(1 for row in open_prs(repo)
               if '<!-- agentsmarket-fix-issue:' in str(row.get('body') or ''))


def duplicate_fix_prs(repo: str, issue: str) -> int:
    """How many open pull requests already close this issue."""
    if not re.fullmatch(r'\d+', str(issue)):
        return 0
    closing = re.compile(rf'Closes #{issue}(?![0-9])')
    return sum(1 for row in open_prs(repo)
               if closing.search(str(row.get('body') or '')))


def ceiling_state(open_prs: int, max_open_prs: int, duplicate: int,
                  event: str) -> str:
    """Why the run stops, or an empty string when it goes on.

    A manual dispatch is the operator asking for a replacement: the branch is
    force-pushed and the publish step edits the open pull request. Only a
    second automatic run is a duplicate.
    """
    if duplicate > 0 and event != 'workflow_dispatch':
        return 'A fix for this issue is already open.'
    if max_open_prs > 0 and open_prs >= max_open_prs:
        return (f'{open_prs} fix pull requests are open; the ceiling is '
                f'{max_open_prs}. Merge one and re-run this workflow.')
    return ''


def ceiling() -> int:
    """Count the open fix pull requests and decide whether to go on."""
    values = resolved_policy()
    test_command = values['test_command']
    if not test_command:
        error('Set the repository variable LAZY_FIX_TEST_COMMAND — a fix with '
              'no test gate is not opened.')
        return 1
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    max_open = int(os.environ.get('MAX') or values['max_open_prs'] or 0)
    open_prs = open_fix_prs(repo)
    duplicate = duplicate_fix_prs(repo, issue)
    print(f'open fix PRs: {open_prs} (ceiling {max_open}); '
          f'existing fix for #{issue}: {duplicate}')
    reason = ceiling_state(open_prs, max_open, duplicate, os.environ.get('EVENT', ''))
    if reason:
        notice(reason)
        emit_plain('skip', 'true')
    return 0


# ---------------------------------------------------------------- sources


def clean_rel(value) -> str:
    rel = str(value or '').replace('\\', '/').strip()
    while rel.startswith('./'):
        rel = rel[2:]
    return rel.lstrip('/')


def finding_path(value) -> str:
    """The file a finding points at, without the line or the aside.

    The review's answer is a model's: `path` sometimes arrives as
    "src/a.ts:2 (exported through src/b.ts:1)". The file it starts with is
    the file the finding is about; the rest is the finding's prose.
    """
    rel = clean_rel(value)
    rel = re.split(r':\d+', rel, maxsplit=1)[0]
    return rel.split(' (', 1)[0].strip()


def package_root(path: Path, root: Path) -> Path:
    for parent in [path.parent, *path.parent.parents]:
        if (parent / 'package.json').exists():
            return parent
        if parent == root:
            break
    return root


def score_test(path: Path, stem: str, text: str, source_package: Path,
               root: Path) -> int:
    """How much a test file looks like the test of this source file."""
    score = 0
    if stem in path.stem:
        score += 3
    if package_root(path, root) == source_package:
        score += 2
    if re.search(rf"[/'\"]({re.escape(stem)})(\.js|\.ts|\.mjs|\.cjs|\.jsx|\.tsx)?['\"]", text):
        score += 5
    return score


def collect_tests(root: Path, source: Path) -> list[tuple[int, Path]]:
    """The test files that could belong to this source file, best first."""
    stem = source.stem
    source_package = package_root(source, root)
    tests: list[tuple[int, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # A nested checkout or worktree (`release-wt`) carries the same files
        # under a second path; walking it sends the same test twice and
        # spends the cap on the copy.
        dirnames[:] = [d for d in dirnames
                       if d not in {
                           '.git', 'node_modules', 'dist', 'build', 'coverage', '.next', '.agentsmarket',
                       }
                       and not (Path(dirpath) / d / '.git').exists()]
        for name in filenames:
            path = Path(dirpath) / name
            if not re.search(r'\.(test|spec)\.[cm]?[jt]sx?$', name):
                continue
            try:
                text = path.read_text(errors='replace')
            except OSError:
                continue
            if len(text) > TEST_CAP:
                continue
            score = score_test(path, stem, text, source_package, root)
            if score:
                tests.append((score, path))
    tests.sort(key=lambda item: (-item[0], len(item[1].name)))
    return tests


def referenced_candidates(text: str, source: Path, root: Path,
                          limit: int | None = None) -> list[str]:
    """The files a piece of finding text names that are in the checkout."""
    def resolve_candidate(candidate: str) -> Path | None:
        # A bare `action.yml` is written from the package it belongs to,
        # not from the repository root.
        paths = [root / candidate]
        if '/' not in candidate:
            for parent in [source.parent, *source.parent.parents]:
                paths.append(parent / candidate)
                if parent == root:
                    break
        for path in paths:
            resolved = path.resolve()
            if root in resolved.parents and resolved.is_file():
                return resolved
        return None

    related: list[str] = []
    for match in re.finditer(r'[A-Za-z0-9_./-]+\.(?:[cm]?[jt]sx?|json|ya?ml|md|toml|ini)', text):
        candidate = match.group(0).strip('.,;:()')
        if candidate.startswith('/') or '..' in Path(candidate).parts:
            continue
        if SECRET_PATH.search(candidate):
            continue
        path = resolve_candidate(candidate)
        if path is None:
            continue
        candidate_rel = path.relative_to(root).as_posix()
        if candidate_rel in related:
            continue
        if path.stat().st_size > TEST_CAP:
            continue
        related.append(candidate_rel)
        if limit is not None and len(related) == limit:
            break
    return related


def related_candidates(text: str, source: Path, root: Path) -> list[str]:
    """The files the finding names that are in the checkout.

    The evidence is sometimes in a file the finding only names. A finding
    about a default in action.yml cannot be judged from inputs.ts alone, and
    a fixer that says "not real" because it was not shown the file is worse
    than one that asks for it.
    """
    return referenced_candidates(text, source, root, limit=3)


def located_candidates(finding: dict, source: Path, root: Path) -> list[str]:
    """The files the finding's path and location name, in the order given.

    A finding can be about one pattern repeated in several files: `path`
    and `location` then list all of them, joined by commas or prose. The
    first one is the primary source; the rest still have to travel with the
    fixer, ahead of imports and tests, because the cap keeps the head and a
    fixer that never sees the second handler patches only the first.
    """
    text = ' '.join(str(finding.get(key) or '') for key in ('path', 'location'))
    return referenced_candidates(text, source, root, limit=MAX_SOURCE_FILES)


def module_candidates(target: Path) -> list[Path]:
    """The files an import specifier can name, best guess first.

    TypeScript writes `./x.js` for `./x.ts` (NodeNext) and `./x` for the
    same module. Both have to reach the source file, or a fix that needs the
    neighbour is refused as "not fixable" while the neighbour exists.
    """
    if target.suffix in MODULE_SUFFIXES:
        if target.suffix == '.js':
            # `./x.js` is how NodeNext names a TypeScript module.
            return [target.with_suffix(ext) for ext in ('.ts', '.tsx', '.mts', '.cts')] + [target]
        return [target]
    return ([target]
            + [Path(f'{target}{ext}') for ext in MODULE_SUFFIXES]
            + [target / f'index{ext}' for ext in MODULE_SUFFIXES])


# The bundler aliases and the roots they name, in the order they are tried:
# `~/` is the repository root (and, in a monorepo, the package root); `@/` is
# `src/` then the root (Vite, Nuxt, Astro); `#/` is the root then `src/`.
ALIAS_PREFIXES = {'~/': ('',), '@/': ('src', ''), '#/': ('', 'src')}


def resolve_import(spec: str, base: Path, root: Path) -> Path | None:
    """The file an import names, when it is a relative or aliased path in the tree.

    `~/x` is the repository's alias for its root (and, in a monorepo, for the
    package root); `@/x` and `#/x` are the bundler aliases for `src/` and the
    root. Every root from the file up to the repository is tried. A bare
    package name is not a file in this checkout and is left to the model's
    knowledge of its API.
    """
    if spec.startswith('.'):
        targets = [base / spec]
    else:
        alias = next((a for a in ALIAS_PREFIXES if spec.startswith(a)), None)
        if alias is None:
            return None
        rest = spec[len(alias):]
        targets = []
        for parent in [base, *base.parents]:
            for prefix in ALIAS_PREFIXES[alias]:
                targets.append(parent / prefix / rest)
            if parent == root:
                break
    for target in targets:
        for candidate in module_candidates(target):
            resolved = candidate.resolve()
            if SECRET_PATH.search(resolved.as_posix()):
                continue
            if root in resolved.parents and resolved.is_file():
                return resolved
    return None


def imports_of(text: str) -> list[str]:
    """The module specifiers an ESM file imports, in source order."""
    # shortcut: ESM `from '...'` only, no `require`; upgrade when a CommonJS
    # consumer asks for it.
    return re.findall(r"""from\s+['"]([^'"]+)['"]""", text)


# Generic name words that do not make two handlers siblings on their own.
SIBLING_STOPWORDS = {
    'the', 'and', 'for', 'from', 'with', 'src', 'test', 'tests', 'index',
    'default', 'async', 'function', 'const', 'export', 'return', 'handle',
    'get', 'set', 'run', 'make', 'build', 'create', 'update', 'process',
    'call', 'main', 'data', 'value', 'item', 'items', 'list', 'result',
}
TS_KEYWORDS = {
    'if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'else',
    'try', 'do', 'with', 'constructor', 'class', 'new',
}
TS_FUNCTION_PATTERNS = (
    re.compile(r'^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\('),
    re.compile(r'^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)'),
    re.compile(r'^\s*(?:export\s+)?(?:default\s+)?(?:public\s+|private\s+|protected\s+)?(?:static\s+)?(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^{]+)?\{'),
)
CALLER_LIMIT = 5
SIBLING_LIMIT = 3


def walk_ts_sources(root: Path):
    """TS/JS files under the repo, without secrets, oversize files or copies."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in {
                           '.git', 'node_modules', 'dist', 'build', 'coverage', '.next', '.agentsmarket',
                       }
                       and not (Path(dirpath) / d / '.git').exists()]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix not in MODULE_SUFFIXES:
                continue
            rel = path.relative_to(root).as_posix()
            if SECRET_PATH.search(rel):
                continue
            try:
                if path.stat().st_size > TEST_CAP:
                    continue
            except OSError:
                continue
            yield path, rel


def brace_end(lines: list[str], start_index: int) -> int:
    """The 1-based last line of a brace body that starts at start_index."""
    depth = 0
    seen = False
    for index in range(start_index, len(lines)):
        line = re.sub(r'//.*', '', lines[index])
        for ch in line:
            if ch == '{':
                depth += 1
                seen = True
            elif ch == '}':
                depth -= 1
        if seen and depth <= 0:
            return index + 1
        if not seen and ';' in line:
            return index + 1
    return len(lines)


def ts_function_names(text: str) -> list[tuple[str, int, int]]:
    """Declared TS/JS functions, arrows and methods with their line spans."""
    lines = text.splitlines()
    found = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith('//') or stripped.startswith('*'):
            continue
        for pattern in TS_FUNCTION_PATTERNS:
            match = pattern.search(line)
            if not match:
                continue
            name = match.group(1)
            if name in TS_KEYWORDS:
                continue
            found.append((name, index + 1, brace_end(lines, index)))
            break
    return found


def finding_line(finding: dict, source_text: str) -> int:
    """The 1-based line a finding points at, or its snippet's line."""
    try:
        return int(finding.get('start_line'))
    except (TypeError, ValueError):
        pass
    location = str(finding.get('location') or '')
    match = re.search(r':(\d+)', location)
    if match:
        return int(match.group(1))
    snippet = str(finding.get('snippet') or '').strip().splitlines()
    if snippet:
        needle = snippet[0].strip()
        for index, line in enumerate(source_text.splitlines()):
            if needle and (line.strip() == needle or needle in line):
                return index + 1
    return 1


def target_call_names(finding: dict, source_text: str) -> list[str]:
    """The enclosing function or method name a caller would reference."""
    line = finding_line(finding, source_text)
    functions = ts_function_names(source_text)
    containing = [fn for fn in functions if fn[1] <= line <= fn[2]]
    if containing:
        containing.sort(key=lambda fn: (-fn[1], fn[2] - fn[1]))
        return [containing[0][0]]
    preceding = [fn for fn in functions if fn[1] <= line]
    if preceding:
        preceding.sort(key=lambda fn: -fn[1])
        return [preceding[0][0]]
    snippet = str(finding.get('snippet') or '')
    names = [name for name in re.findall(r'\b([A-Za-z_$][\w$]*)\s*\(', snippet)
             if name not in TS_KEYWORDS]
    return names[:1]


def name_tokens(name: str) -> set[str]:
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', name).replace('_', ' ')
    return {part.lower() for part in spaced.split()
            if len(part) > 2 and part.lower() not in SIBLING_STOPWORDS}


def dependency_candidates(root: Path, source: Path, finding: dict,
                          source_text: str) -> tuple[list[str], list[str]]:
    """Caller files and cross-file sibling handlers for the finding's function.

    Callers are files that reference the enclosing function. Siblings are files
    that declare a function sharing a meaningful name token with it; same-file
    siblings are already in the primary file. Both are optional context and
    never include secrets or oversized files.
    """
    if source.suffix not in MODULE_SUFFIXES:
        return [], []
    names = target_call_names(finding, source_text)
    if not names:
        return [], []
    tokens: set[str] = set()
    for name in names:
        tokens |= name_tokens(name)
    callers = []
    siblings = []
    source_resolved = source.resolve()
    # shortcut: TS/JS caller/sibling matching is regex and brace based, not a
    # parser; upgrade to a real parser if false spans reach the receipt.
    for path, rel in walk_ts_sources(root):
        if path.resolve() == source_resolved or path.is_dir():
            continue
        try:
            text = path.read_text(errors='replace')
        except OSError:
            continue
        if not TEST_FILE.search(path.name):
            calls = 0
            refs = 0
            for name in names:
                calls += len(re.findall(rf'\b{re.escape(name)}\s*\(', text))
                refs += len(re.findall(rf'\b{re.escape(name)}\b', text))
            if refs:
                callers.append((-(calls * 2 + refs), len(rel), rel))
            shared = 0
            for fn, _, _ in ts_function_names(text):
                if fn in names:
                    continue
                shared += len(tokens & name_tokens(fn))
            if shared:
                siblings.append((-shared, len(rel), rel))
    callers.sort()
    siblings.sort()
    return ([rel for _, _, rel in callers[:CALLER_LIMIT]],
            [rel for _, _, rel in siblings[:SIBLING_LIMIT]])


def build_inputs(root: Path, finding: dict, env: dict) -> dict:
    """The `lazy-fix` inputs: the source file, its tests, and the context."""
    rel = clean_rel(finding['path'])
    source = (root / rel).resolve()
    if root not in source.parents:
        raise SystemExit(f'finding path escapes the repository: {rel}')
    if not source.is_file():
        raise SystemExit(f'the finding points at a file that is not in the checkout: {rel}')

    def read(path: Path, cap: int) -> str:
        body = path.read_text(errors='replace')
        if len(body) > cap:
            raise SystemExit(f'{path.relative_to(root)} is larger than {cap} bytes; '
                             f'the fixer does not send it')
        return body

    files = {rel: read(source, SOURCE_CAP)}
    roles = {rel: 'finding'}
    # The finding's other named files come before imports and tests: a
    # multi-file finding names the sibling handlers and the contract it
    # talks about, and the cap keeps the head.
    for candidate_rel in located_candidates(finding, source, root):
        if candidate_rel not in files:
            files[candidate_rel] = read(root / candidate_rel, TEST_CAP)
            roles[candidate_rel] = 'located'
    # The finding's file first, then the modules it imports. A finding can
    # point at a test ("this behaviour is not asserted"): the file that has
    # to change is then the module the test imports, and a fixer shown only
    # the test cannot see the fault — it answers "not fixable" and the
    # attempt is spent. The same is true of a source file that needs its
    # neighbour. Imports go before the tests because the cap keeps the head.
    for spec in imports_of(files[rel]):
        imported = resolve_import(spec, source.parent, root)
        if imported is None:
            continue
        imported_rel = imported.relative_to(root).as_posix()
        if imported_rel not in files and imported.stat().st_size <= SOURCE_CAP:
            files[imported_rel] = read(imported, SOURCE_CAP)
            roles[imported_rel] = 'import'

    previous = previous_refusal()
    if previous:
        # The refusal names the tests that broke. A second attempt that knows
        # what the first one broke is worth more than one that repeats it —
        # and it can only answer a test it can see, which is why those files
        # travel with the second attempt ahead of the scored tests even when
        # they scored below the cut: the cap keeps the head.
        for match in re.finditer(r'[A-Za-z0-9_./-]+\.(?:test|spec)\.[cm]?[jt]sx?',
                                 previous):
            candidate = (root / match.group(0)).resolve()
            if root not in candidate.parents or not candidate.is_file():
                continue
            broke_rel = candidate.relative_to(root).as_posix()
            if broke_rel not in files and candidate.stat().st_size <= TEST_CAP:
                files[broke_rel] = read(candidate, TEST_CAP)
                roles[broke_rel] = 'refusal-test'

    for _, path in collect_tests(root, source)[:3]:
        test_rel = path.relative_to(root).as_posix()
        if test_rel not in files:
            files[test_rel] = read(path, TEST_CAP)
            roles[test_rel] = 'test'

    # Optional dependencies come after source, imports and tests, and before
    # related candidates, so a cap never displaces the test or the fix file.
    callers, siblings = dependency_candidates(root, source, finding, files[rel])
    for candidate_rel in callers:
        if candidate_rel not in files and (root / candidate_rel).stat().st_size <= TEST_CAP:
            files[candidate_rel] = read(root / candidate_rel, TEST_CAP)
            roles[candidate_rel] = 'caller'
    for candidate_rel in siblings:
        if candidate_rel not in files and (root / candidate_rel).stat().st_size <= TEST_CAP:
            files[candidate_rel] = read(root / candidate_rel, TEST_CAP)
            roles[candidate_rel] = 'sibling'

    text = ' '.join(str(finding.get(key) or '') for key in
                    ('title', 'what', 'problem', 'fix', 'if_skipped'))
    for candidate_rel in related_candidates(text, source, root):
        if candidate_rel not in files:
            files[candidate_rel] = read(root / candidate_rel, TEST_CAP)
            roles[candidate_rel] = 'related'

    selected = dict(list(files.items())[:MAX_SOURCE_FILES])
    omitted = [file_rel for file_rel in files if file_rel not in selected]
    cap_note = ''
    if omitted:
        named = ', '.join(f'{file_rel} ({roles.get(file_rel, "file")})'
                          for file_rel in omitted[:12])
        cap_note = (f'Optional context omitted by the {MAX_SOURCE_FILES}-file cap: {named}. '
                    'Those files were not supplied; report not_supplied for omitted '
                    'callers or siblings in impact instead of claiming parity or caller safety.')

    context = (env.get('REPO_CONTEXT') or '').strip()
    base_context = (
        'Tests live under tests/ or match *.test.* / *.spec.*; a test placed anywhere else '
        f'never runs. The caller runs: {env["TEST_COMMAND"]}. '
        'The new test must FAIL on the code as it is now and pass on the fixed code: '
        'a test the old code already passes guards nothing, and the caller throws the '
        'patch away.'
    )
    if cap_note:
        base_context = f'{base_context}\n{cap_note}'
    context = (context + '\n' if context else '') + base_context
    if previous:
        # A second attempt that knows what the first one broke is worth more
        # than a second attempt that repeats it.
        answer = ('Answer that: change the behaviour the finding is about and '
                  'keep the suite green.\n'
                  # The broken tests now travel with the attempt. A model that
                  # reads them as intent calls the finding unreal and the
                  # attempt is spent; the finding is the review's.
                  'A test the refusal names may have asserted the old '
                  'behaviour: update it with the fix. A test that asserts the '
                  'behaviour the finding changes is that old behaviour, not '
                  'evidence that it is intended. If the refusal names a compile '
                  'or reference error instead, the patch was at fault: fix the '
                  'test without weakening what it checks.\n')
        if previous.startswith('the test passes on the old code too'):
            # The gate refused the patch because its test was green on the old
            # code: the test proved nothing. "Keep the suite green" here would
            # repeat the mistake — the second attempt has to write a test that
            # fails before the fix.
            answer = ('Answer that: write a test that FAILS on the code as it is '
                      'now and passes on the fixed code. A test the old code already '
                      'passes guards nothing, and the patch is thrown away.\n')
        context = (f'The previous attempt was refused: {previous[:600]}\n'
                   + answer + context)
    return {
        'provider': env['PROVIDER'],
        'model': env['MODEL'],
        'finding': finding,
        # The order is the priority: the pipeline keeps the first `max_files`.
        'source_files': selected,
        'repo_context': context[:4000],
        'require_test': (env.get('REQUIRE_TEST') or 'true') == 'true',
        'max_files': MAX_SOURCE_FILES,
        # What the policy wants for this path: a patch, or the proposal a
        # human decides on. The rung is the policy's answer, not the model's.
        'mode': env.get('MODE') or 'patch',
    }


def sources() -> int:
    """Collect the source files the fixer is shown."""
    root = WORKSPACE
    finding = json.loads(FINDING_FILE.read_text())
    values = resolved_policy(root)
    rung, _ = effective_autonomy(values, finding.get('path', ''), source_of(finding))
    env = {
        'PROVIDER': os.environ['PROVIDER'],
        'MODEL': os.environ['MODEL'],
        'TEST_COMMAND': values['test_command'],
        'REQUIRE_TEST': values['require_test'],
        'REPO_CONTEXT': values['repo_context'],
        'MODE': 'propose' if rung == 'propose' else 'patch',
    }
    inputs = build_inputs(root, finding, env)
    INPUTS_FILE.write_text(json.dumps(inputs))
    print('source files sent:', ', '.join(inputs['source_files']))
    return 0


# -------------------------------------------------------------------- fix
#
# The model answers here and nowhere else. The gate does not run in this job:
# the gate runs the model's test, and the model's test is code the model
# wrote. It runs in the `verify` job, which holds no key and no token.


def run_attempt(attempt: int, pipeline_path: str, runner_temp: Path) -> Path | None:
    """One attempt: ask the model for a patch. The answer file, or None.

    The gate used to run right here, and the attempt was spent when the gate
    refused. Now the gate is in another job, so this asks the model and
    writes its answer down; the gate reads the answer there.

    An attempt is still spent when the pipeline fails or answers with
    nothing: that is a provider that fell over, not a patch the gate
    refused, and the second attempt is worth its money. A patch the gate
    refuses is not retried here — the gate is in the `verify` job and there
    is no key there to ask again.
    """
    say(f'::group::Attempt {attempt}')
    out = runner_temp / f'fix-{attempt}.out'
    err = runner_temp / f'fix-{attempt}.err'
    done = subprocess.run([
        'agentsmarket', 'pipeline', 'call', 'lazy-fix', '--local',
        '--file', pipeline_path,
        '--no-color',
        *inputs_argv(INPUTS_FILE.read_text()),
    ], capture_output=True, text=True)
    out.write_text(done.stdout)
    err.write_text(done.stderr)
    if done.returncode != 0:
        tail = '\n'.join(err.read_text(errors='replace').splitlines()[-2:])
        say(f'::warning::the fix pipeline failed: {tail}')
        say('::endgroup::')
        return None
    if not has_answer(done.stdout):
        say('::warning::the fix pipeline returned no patch')
        say('::endgroup::')
        return None
    say('::endgroup::')
    return out


def has_answer(text: str) -> bool:
    """Does the output carry a patch?

    The gate reads the answer the same way and refuses an answer with no
    patch in it. This asks the same question one step earlier, so a provider
    that answered with prose costs one attempt and not two.
    """
    decoder, index = json.JSONDecoder(), 0
    clean = re.sub(r'\x1b\[[0-9;]*m', '', text)
    # The agent CLI boxes its output; the gate strips the same prefix before
    # it reads the answer, and an answer the gate can read must not be
    # retried here as if the model had said nothing.
    clean = re.sub(r'(?m)^\s*│ ?', '', clean)
    while True:
        found = clean.find('{', index)
        if found < 0:
            return False
        try:
            obj, index = decoder.raw_decode(clean, found)
        except ValueError:
            index = found + 1
            continue
        if isinstance(obj, dict) and 'analysis' in obj and 'fix' in obj:
            return True


# What would prove the fix, by the gate's own red class. The class is in the
# receipt, not in the gate's reason: the reason is the same string on every
# refusal so the stats can count it, and the class differs per test.
PROOF_NEEDED = {
    'build': 'the test has to run on the old code and fail on an assertion '
             'about the fixed behaviour, not on an import or compile error',
    'runtime': 'the test has to check the fixed result and fail on that '
               'assertion, not on the error the old code raised',
    'unknown': 'the test has to fail on an assertion that names the fixed '
               'behaviour; the gate could not read the red run as one',
    'green': 'the test has to fail on the old code and pass on the patch',
}

# The refusals a red run on the old code produces. What a patch proved or did
# not is about the old tree; the other refusals are about the patch itself.
OLD_CODE_REFUSALS = (
    'the test fails on the old code with ',
    'the test passes on the old code too',
)


def refusal_advice(reason: str, failure: dict,
                   receipt_path: Path | None = None) -> str:
    """Which test and class the gate refused, and what would prove the fix.

    The gate's reason is one stable sentence per rule so the stats can count
    refusals; the reader of the issue needs beside it which test the gate
    ran, which class of red run it saw, and what a test that proves the fix
    would have done instead.
    """
    if not reason.startswith(OLD_CODE_REFUSALS):
        return ''
    try:
        receipt = json.loads((receipt_path or RECEIPT_FILE).read_text())
        red = receipt['gate']['red']
    except (OSError, ValueError, KeyError, TypeError):
        return ''
    klass = str(red.get('class') or '')
    if not klass and red.get('exit') == 0:
        klass = 'green'
    needed = PROOF_NEEDED.get(klass)
    if not needed:
        return ''
    parts = [f'Class: {klass}.']
    test = (receipt.get('test') or {}).get('path')
    if test:
        parts.append(f'Test: {test}.')
    names = failure.get('tests')
    if isinstance(names, list) and names:
        parts.append('Failing: ' + '; '.join(str(name) for name in names[:3]) + '.')
    parts.append(f'What would prove the fix: {needed}.')
    return ' '.join(parts)


def failure_reason(failure_path: Path | None = None,
                   receipt_path: Path | None = None) -> str:
    """Why the gate said no, or the fallback the workflow used.

    The refusal travels to the next attempt as text in the issue comment, so
    it carries the one line of test output that says what broke, and for a
    red run on the old code, the class and the test the gate refused and
    what would prove the fix. A reason that names only the test sends the
    second attempt back to the same mistake: the first one failed on
    `ReferenceError: logger is not defined`, and the next one did not know it.
    """
    try:
        failure = json.loads((failure_path or FAILURE_FILE).read_text())
        reason = str(failure['reason'])
        detail = str(failure.get('detail') or '')
    except (OSError, ValueError, KeyError, TypeError):
        return 'no usable patch after two attempts'
    match = ERROR_LINE.search(detail)
    if match:
        line = ' '.join(match.group(0).split())
        reason = f'{reason} — {line[:240]}'
    elif (reason == 'the finding is not real in the current checkout'
          and detail.strip()):
        # The analysis explanation names the evidence (already fixed, wrong
        # claim, missing code); carry it to the reader of the refusal.
        reason = f'{reason} — {" ".join(detail.split())[:240]}'
    advice = refusal_advice(reason, failure, receipt_path)
    return f'{reason}\n\n{advice}' if advice else reason


def patch_manifest(finding: dict, root: Path | None = None) -> dict:
    """What the verify job needs to know, besides the answer itself.

    The test command, the setup command and the rest are the policy of the
    run; they are read here, where the policy was read, and carried to the
    verify job in the artifact. A verify job that re-read them would read
    the repository variables again, and a variable that changed between the
    two jobs would test something else than what was fixed.
    """
    values = resolved_policy(root=root)
    rung, rule = effective_autonomy(values, finding.get('path', ''), source_of(finding))
    return {
        'test_command': values['test_command'],
        'setup_command': values['setup_command'],
        'working_directory': values['working_directory'],
        'test_glob': values['test_glob'],
        'require_test': values['require_test'],
        'test_failure': values['test_failure'],
        'issue_number': os.environ.get('ISSUE_NUMBER', ''),
        'branch': branch_for(finding),
        # Which rung this finding's path is under, and the rule that chose
        # it. The gate writes them into the receipt, so a run says why it
        # merged — or did not — as well as what it tested.
        'autonomy': rung,
        'path_rule': rule,
        'path_policy_sha': values.get('path_policy_sha', ''),
    }


def branch_for(finding: dict) -> str:
    """The branch the patch lives on. The gate names it the same way."""
    return f"agentsmarket/fix-{finding['id'][:12]}"


def stage_patch(answer: Path, finding: dict) -> None:
    """Write the patch artifact: the answer and what the gate needs."""
    stage = patch_dir()
    stage.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(answer, stage / 'result.json')
    shutil.copyfile(FINDING_FILE, stage / 'finding.json')
    shutil.copyfile(INPUTS_FILE, stage / 'lazy-fix-inputs.json')
    (stage / 'verify.json').write_text(
        json.dumps(patch_manifest(finding), indent=2) + '\n')


def fix() -> int:
    """Ask the fixer for a patch and stage it. The gate runs elsewhere.

    The answer is written to the patch directory and uploaded as an artifact;
    the verify job downloads it, runs the gate on it, and is the only job
    that ever runs the model's test.
    """
    runner_temp = Path(os.environ.get('RUNNER_TEMP') or '/tmp')
    pipeline_path = os.environ.get('PIPELINE_PATH', '')
    answer = None
    for attempt in (1, 2):
        answer = run_attempt(attempt, pipeline_path, runner_temp)
        if answer:
            break
    if not answer:
        reason = failure_reason()
        emit_plain('pr_ready', 'false')
        emit('reason', reason)
        notice(reason)
        return 0
    finding = json.loads(FINDING_FILE.read_text())
    stage_patch(answer, finding)
    emit_plain('pr_ready', 'true')
    emit_plain('branch', branch_for(finding))
    notice(f"the patch is staged in {patch_dir()}")
    return 0


def patch() -> int:
    """Collect the source files and ask the model for a patch.

    The two were two steps in the workflow and one step here: the second
    needs the first's file, and a step that reads a file the step before it
    wrote is a step that only works in that order.
    """
    try:
        if sources():
            return 1
    except SystemExit as stop:
        # A finding the fixer cannot be shown is a refusal, not a crash: the
        # issue has to say why, and without this the comment is empty.
        reason = (str(stop.code) if isinstance(stop.code, str)
                  else 'the finding cannot be fixed')
        emit_plain('pr_ready', 'false')
        emit('reason', reason)
        notice(reason)
        return 0
    return fix()


# --------------------------------------------------------------- install


def fetch_gate() -> str:
    """Fetch the gate at the commit `LOOP_GATE_REF` names.

    The gate is a separate file at a separate path so that a change to it is
    a deliberate change and not a side effect of moving the caller. Fetching
    it here keeps the ref in one place: the workflow fetches this script,
    and this script fetches the gate.

    The commit comes back with the file: that is what the receipt names, and
    a commit looked up after the run may be a different one.
    """
    ref = os.environ.get('LOOP_GATE_REF', 'latest')
    url, sha = gate_url(ref, 'loop-gate.py')
    target = GATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url) as response:  # noqa: S310 - the URL is a commit of this repository
        body = response.read()
    target.write_bytes(body)
    # A script that does not compile is a broken gate, and a broken gate that
    # runs is worse than one that does not.
    compile(body, str(target), 'exec')
    print(f'gate fetched: {url} -> {target}')
    return sha


GATE_REPO = 'https://github.com/agents-market/github-workflows'


def gate_sha(ref: str) -> str | None:
    """The commit `ref` names in this repository, or None.

    The receipt names a commit, not a ref: `latest` is a tag that moves, and a
    receipt that says `latest` says nothing about what ran. A lookup that fails
    is recorded as null — an offline runner is not a gate refusal.
    """
    if re.fullmatch(r'[0-9a-f]{40}', ref):
        return ref
    for candidate in (f'refs/tags/{ref}^{{}}', f'refs/tags/{ref}', f'refs/heads/{ref}'):
        done = subprocess.run(['git', 'ls-remote', GATE_REPO, candidate],
                              capture_output=True, text=True)
        for line in done.stdout.splitlines():
            sha = line.split('\t', 1)[0].strip()
            if re.fullmatch(r'[0-9a-f]{40}', sha):
                return sha
    return None


def gate_url(ref: str, script: str) -> tuple[str, str]:
    """The URL of a script at a commit, and the commit it names.

    The download is by commit: `latest` moves, and a script fetched by a ref
    that moved between the resolution and the download is not the script the
    receipt names. So the resolution comes first, and the receipt and the
    file agree.
    """
    sha = gate_sha(ref)
    return (f'https://raw.githubusercontent.com/agents-market/github-workflows/'
            f'{sha or ref}/scripts/{script}', sha or '')


def gate_identity(verified: Path) -> dict:
    """The ref and the commit the gate ran at, as the verify job recorded them."""
    ref = os.environ.get('LOOP_GATE_REF') or 'latest'
    try:
        recorded = json.loads((verified / 'gate.json').read_text())
    except (OSError, ValueError):
        recorded = {}
    if not isinstance(recorded, dict):
        recorded = {}
    return {'ref': str(recorded.get('ref') or ref), 'sha': str(recorded.get('sha') or '')}


def uses_pnpm(root: Path) -> bool:
    """Whether this repository needs pnpm on PATH.

    corepack reads `packageManager` from package.json and, when it is unset,
    downloads whatever pnpm is current: a transitive download in a job that
    holds a write token. A repository that uses npm (a package-lock.json and
    no pnpm marker) needs no package manager put on PATH, so it is not asked
    to fetch one.
    """
    if (root / 'pnpm-lock.yaml').is_file():
        return True
    package = root / 'package.json'
    if package.is_file():
        try:
            data = json.loads(package.read_text())
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict) and str(data.get('packageManager') or '').startswith('pnpm'):
            return True
    commands = ' '.join(os.environ.get(name, '') for name in
                        ('TEST_COMMAND', 'SETUP_COMMAND'))
    return bool(re.search(r'\bpnpm\b', commands))


def package_manager(root: Path | None = None) -> int:
    """Put a package manager on PATH, the way the runner's own node does.

    The job's PATH is not the host's PATH: one of this runner's instances
    was started without nvm, so `pnpm` existed on the machine and was
    'command not found' inside the job. corepack ships with Node and reads
    `packageManager` from package.json, so the job brings its own package
    manager instead of borrowing the runner's.

    The verify job needs this too: the test it runs is the model's test, and
    a test command like `pnpm test` needs the package manager. It needs
    nothing else — no CLI, no identity, and no key.
    """
    workspace = Path(root) if root is not None else WORKSPACE
    if not uses_pnpm(workspace):
        notice('no pnpm in this repository; corepack is not needed')
        return 0
    runner_temp = Path(os.environ.get('RUNNER_TEMP') or '/tmp')
    binaries = runner_temp / 'bin'
    binaries.mkdir(parents=True, exist_ok=True)
    subprocess.run(['corepack', 'enable', '--install-directory', str(binaries)], check=True)
    path = os.environ.get('GITHUB_PATH')
    if path:
        with open(path, 'a') as f:
            f.write(f'{binaries}\n')
    # The shell, so a missing pnpm fails the way it failed before.
    subprocess.run(f'COREPACK_ENABLE_DOWNLOAD_PROMPT=0 "{binaries}/pnpm" --version',
                   shell=True, check=True)
    return 0


CLI_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?')


def setup() -> int:
    """The runner's own tools: the package manager and the CLI."""
    package_manager()
    version = os.environ.get('AGENTSMARKET_CLI_VERSION', '')
    if not CLI_VERSION.fullmatch(version):
        error('AGENTSMARKET_CLI_VERSION must be a pinned semver release, '
              f'got {version!r}')
        return 1
    subprocess.run(['npm', 'install', '-g', f'@agentsmarket/cli@{version}'], check=True)
    identity()
    return 0


def identity() -> int:
    """The throwaway identity the marketplace needs to download from.

    `init` mints a key that holds no money, and a runner that already has
    one (a self-hosted machine) keeps it. The identity lives under
    `XDG_CONFIG_HOME`, not in the operator's HOME.
    """
    config_home = Path(os.environ.get('XDG_CONFIG_HOME')
                       or Path.home() / '.config')
    agents = config_home / 'agentsmarket'
    agents.mkdir(parents=True, exist_ok=True)
    agents.chmod(0o700)
    if not (agents / 'config.json').exists():
        subprocess.run(['agentsmarket', 'init'], check=True)
    key = agents / 'agent.key'
    if key.exists():
        key.chmod(0o600)
    return 0


def install() -> int:
    """Install the fix pipeline and say where it landed."""
    version = os.environ.get('LAZY_FIX_VERSION', '')
    slug = f'lazy-fix@{version}' if version else 'lazy-fix'
    subprocess.run(['agentsmarket', 'pipeline', 'install', slug], check=True)
    lock = json.loads(Path('.agentsmarket/pipelines/pipeline.lock.yaml').read_text())
    resolved = next(p['version'] for p in lock['pipelines'] if p['slug'] == 'lazy-fix')
    emit_plain('path', f'.agentsmarket/pipelines/lazy-fix@{resolved}/pipeline.yaml')
    info = subprocess.run(['agentsmarket', 'pipeline', 'info', f'lazy-fix@{resolved}'],
                          capture_output=True, text=True)
    print('\n'.join(info.stdout.splitlines()[:8]))
    return 0


# ------------------------------------------------------------------- meta


def meta() -> int:
    """Write the pull request text to the step outputs."""
    result = json.loads(RESULT_FILE.read_text())
    for name in ('title', 'body', 'branch'):
        emit(name, result[name])
    return 0


# ------------------------------------------------------------------- push


def push() -> int:
    """Commit the patch and push the branch."""
    repo = os.environ['REPO']
    branch = os.environ['BRANCH']
    git('config', 'user.name', 'github-actions[bot]')
    git('config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    git('checkout', '-B', branch)
    changed = [line.strip() for line in
               CHANGED_FILE.read_text().splitlines() if line.strip()]
    pathspec = (Path(os.environ.get('RUNNER_TEMP') or '/tmp')
                / f'loop-add-{secrets.token_hex(8)}.nul')
    pathspec.write_bytes(b'\0'.join(path.encode() for path in changed) + b'\0')
    try:
        git('add', '--pathspec-from-file', str(pathspec), '--pathspec-file-nul')
    finally:
        pathspec.unlink(missing_ok=True)
    title = json.loads(RESULT_FILE.read_text())['title']
    git('commit', '-q', '-m', title)
    # The branch is ours — named after the finding — so a re-run replaces it.
    # The fetch gives the lease the remote state to compare against; without
    # it the lease is satisfied by a branch that moved.
    #
    # The token reaches git through a private 0700 askpass helper and a 0600
    # file, not argv or .git/config: same-UID code in another job on a shared
    # runner can read /proc/<pid>/cmdline for the life of the git process.
    auth_dir = Path(tempfile.mkdtemp(
        prefix='loop-auth-', dir=os.environ.get('RUNNER_TEMP') or None))
    auth_dir.chmod(0o700)
    try:
        token_file = auth_dir / 'token'
        token_file.write_text(os.environ['GH_TOKEN'])
        token_file.chmod(0o600)
        askpass = auth_dir / 'askpass.sh'
        askpass.write_text(
            '#!/bin/sh\n'
            'case "$1" in\n'
            '  Username*) printf "%s\\n" x-access-token ;;\n'
            '  *) cat "$LOOP_TOKEN_FILE" ;;\n'
            'esac\n')
        askpass.chmod(0o700)
        env = {**os.environ, 'GIT_ASKPASS': str(askpass),
               'GIT_TERMINAL_PROMPT': '0',
               'LOOP_TOKEN_FILE': str(token_file)}
        git('fetch', '-q', 'origin',
            f'+refs/heads/{branch}:refs/remotes/origin/{branch}',
            check=False, env=env)
        git('push', '--force-with-lease', 'origin', f'HEAD:{branch}', env=env)
    finally:
        shutil.rmtree(auth_dir, ignore_errors=True)
    return 0


# ----------------------------------------------------------------- verify
#
# The gate runs here, in a job that holds no key and no token. The model's
# test runs here too, and the environment it inherits is built by name in
# `clean_env`: a test that reads /proc/$PPID/environ finds nothing.


def verify() -> int:
    """Run the gate on the staged patch. Fail closed.

    The gate applies the model's snippets, runs the tests and writes the
    diff, the changed files and the receipt. Those are what the publish job
    needs, and they are written into the verified directory for it to
    download.

    The gate runs in a private directory of its own, not the shared /tmp,
    and the test gets a TMPDIR of its own with no token or provider key in
    its environment. The test still runs under the same UID as the gate, so
    those directories are not an OS sandbox: same-UID code can read
    RUNNER_TEMP and a setsid() child can leave the process group. The
    boundary that matters is the job itself holding no token and no key,
    and publish re-checking the artifact against the receipt before it
    pushes.

    Its output step file is a file this job gives it, so the real
    `GITHUB_OUTPUT` never reaches the gate or the test.

    A refusal is not an exception: the reason is the step output, and the
    job fails so that nothing downstream runs.
    """
    stage = patch_dir()
    manifest = json.loads((stage / 'verify.json').read_text())
    fetched = ''
    if not GATE_FILE.is_file():
        # The gate is fetched at the commit the ref names, and the commit
        # comes back with it: one ref, one place, and the receipt names the
        # code that ran.
        fetched = fetch_gate()
    runner_temp = Path(os.environ.get('RUNNER_TEMP') or '/tmp')
    runner_temp.mkdir(parents=True, exist_ok=True)
    runtime = Path(tempfile.mkdtemp(prefix='loop-gate-', dir=str(runner_temp)))
    runtime.chmod(0o700)
    gate_out = runtime / 'out'
    gate_out.mkdir(mode=0o700)
    gate_receipt = runtime / 'loop-receipt.json'
    gate_failure = runtime / 'last-failure.json'
    gate_output = runtime / 'github-output'
    gate_output.write_text('')
    gate_output.chmod(0o600)
    gate_env = clean_env({
        'RESULT_FILE': str(stage / 'result.json'),
        'FINDING_FILE': str(stage / 'finding.json'),
        'INPUTS_FILE': str(stage / 'lazy-fix-inputs.json'),
        'FAILURE_FILE': str(gate_failure),
        'RECEIPT_FILE': str(gate_receipt),
        'GATE_OUTPUT_DIR': str(gate_out),
        'GITHUB_OUTPUT': str(gate_output),
        'TEST_COMMAND': manifest['test_command'],
        'SETUP_COMMAND': manifest['setup_command'],
        'WORKING_DIR': manifest['working_directory'],
        'TEST_GLOB': manifest['test_glob'],
        'REQUIRE_TEST': manifest['require_test'],
        'TEST_FAILURE': manifest['test_failure'],
        'ISSUE_NUMBER': manifest['issue_number'],
        # The rung the finding's path is under. The gate does not act on it;
        # it writes it into the receipt, which is what a run is read from.
        'AUTONOMY': manifest.get('autonomy', ''),
        'PATH_RULE': manifest.get('path_rule', ''),
        'PATH_POLICY_SHA': manifest.get('path_policy_sha', ''),
        'MIN_CONFIDENCE': os.environ.get('MIN_CONFIDENCE', '0.5'),
    })
    # The gate's own words reach the log: they are the reason the run
    # stopped, and the receipt beside them.
    passed = subprocess.run([sys.executable, str(GATE_FILE)], env=gate_env).returncode == 0
    verified = verified_dir()
    verified.mkdir(parents=True, exist_ok=True)
    # The receipt is written whether the gate passed or refused, and it is
    # the only record of what the gate saw: it is copied out either way.
    if gate_receipt.is_file():
        shutil.copyfile(gate_receipt, verified / 'loop-receipt.json')
    # Which commit the gate was fetched at. The fetch is what says: a
    # lookup made after the run can name a commit that did not run, and
    # `latest` is a tag that moves.
    gate_ref = os.environ.get('LOOP_GATE_REF') or 'latest'
    sha = fetched
    if not sha:
        say(f'::warning::the commit the gate ran at is not known; '
            f'the receipt records null for the ref {gate_ref}')
    (verified / 'gate.json').write_text(
        json.dumps({'ref': gate_ref, 'sha': sha or None}) + '\n')
    outputs = read_step_outputs(gate_output)
    if outputs.get('proposal'):
        emit('proposal', outputs['proposal'])
    if not passed:
        reason = failure_reason(gate_failure, gate_receipt)
        emit_plain('pr_ready', 'false')
        emit('reason', reason)
        notice(reason)
        return 1
    paths = gate_outputs(gate_out)
    for name in ('result.json', 'changed.txt', 'fix.diff'):
        shutil.copyfile(paths[name], verified / name)
    result = json.loads((verified / 'result.json').read_text())
    # The gate wrote `pr_ready` and `diff` to the step outputs itself; the
    # branch is the one thing it does not, and the publish job needs it.
    emit_plain('branch', result['branch'])
    notice(f"the patch is verified: {', '.join(result['files'])}")
    return 0


# ---------------------------------------------------------------- publish
#
# The branch is pushed here, with the token, in a job that runs no model
# code. The patch it pushes is the diff the gate wrote and the gate tested.


def fetch_verdict() -> str:
    """Fetch the verdict script at the commit `LOOP_GATE_REF` names.

    The same commit the gate ran at: the verdict patches the receipt the
    gate wrote, and a receipt read next to a verdict from another commit
    says nothing about the run.
    """
    ref = os.environ.get('LOOP_GATE_REF', 'latest')
    url, sha = gate_url(ref, 'loop-verdict.py')
    target = VERDICT_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url) as response:  # noqa: S310 - the URL is a commit of this repository
        body = response.read()
    target.write_bytes(body)
    compile(body, str(target), 'exec')
    print(f'verdict fetched: {url} -> {target}')
    return sha


VERDICT_STATUSES = ('blocked', 'advisory', 'clean', 'missing')


def review_verdict(verified: Path) -> tuple[str, dict]:
    """What the review found, and what this repository's policy says of it.

    The verdict script owns the decision and the receipt: it patches
    `loop-receipt.json` and writes the answer to a step output, and this reads
    it. A script that fails, or an answer outside the four, is `missing` — a
    verdict nobody can read is not a clean review, and the run stops.
    """
    if not VERDICT_FILE.is_file():
        # Fetched at the ref the caller trusts, the way the gate is: one ref,
        # one place, and a change to the policy of the review is deliberate.
        fetch_verdict()
    values = resolved_policy()
    try:
        review = json.loads(os.environ.get('REVIEW') or '{}')
    except ValueError:
        review = {}
    if not isinstance(review, dict):
        review = {}
    gate = gate_identity(verified)
    output = Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-verdict-output'
    output.write_text('')
    env = clean_env({
        'GITHUB_OUTPUT': str(output),
        'RECEIPT_FILE': str(verified / 'loop-receipt.json'),
        # The review job's outputs are strings, and two of them are JSON.
        'REVIEW_STATUS': text_of(review.get('review_status')),
        'REVIEW_COUNTS': text_of(review.get('review_finding_counts')),
        'REVIEW_MAX_SEVERITY': text_of(review.get('review_max_severity')),
        'REVIEW_REF': text_of(review.get('review_ref')),
        'REVIEW_PIPELINES': text_of(review.get('review_pipelines')),
        'REVIEW_TRUNCATED': text_of(review.get('review_truncated')),
        'REVIEW_BLOCK_ON': values['review_block_on'],
        'REVIEW_ADVISORY_ON': values['review_advisory_on'],
        'REVIEW_ON_DIFF': values['review_on_diff'],
        'GATE_REF': gate['ref'],
        'GATE_SHA': gate['sha'],
    })
    done = subprocess.run([sys.executable, str(VERDICT_FILE)], env=env,
                          capture_output=True, text=True)
    print(done.stdout, end='')
    written = {}
    for line in output.read_text().splitlines():
        if '=' in line:
            name, _, value = line.partition('=')
            written[name] = value
    status = written.get('status', '')
    if done.returncode != 0 or status not in VERDICT_STATUSES:
        # Fail closed, with the script's own words in the log.
        print(done.stderr, end='', file=sys.stderr)
        error('the review verdict could not be read; no pull request is opened')
        return 'missing', {}
    try:
        counts = json.loads(written.get('finding_counts') or '{}')
    except ValueError:
        counts = {}
    return status, counts if isinstance(counts, dict) else {}


def found_text(counts: dict) -> str:
    """The counts as one phrase a person reads."""
    return ', '.join(f'{name} ×{number}' for name, number in sorted(counts.items())
                     if number) or 'no findings'


def verdict_text(status: str, counts: dict, truncated: bool = False) -> str:
    """What the issue is told when the review stops the patch."""
    if status == 'missing':
        head = ('The patch passed its tests, but the review produced no verdict, '
                'and a review that did not run is not a clean review.')
    elif truncated:
        head = (f'The patch passed its tests, but the diff was truncated at '
                f'{REVIEW_DIFF_KB} KB, so the review only saw part of it and '
                'cannot clear the patch.')
    else:
        head = (f'The patch passed its tests, but the review found {found_text(counts)} '
                'at a severity `review.block_on` says must not ship '
                '(`.agentsmarket/loop.yaml`).')
    return (f'{head}\n\nNo pull request was opened. The receipt is kept with the run: '
            f'{run_url()}')


def advisory_text(counts: dict) -> str:
    """What the issue is told when the review found something that does not block."""
    return (f'The review found {found_text(counts)}; this repository treats those as '
            'advisory (`review.advisory_on`), so they do not hold the draft pull '
            f'request back. The run is at {run_url()}.')


def comment_issue(body: str) -> None:
    """One comment on the issue this run is about."""
    subprocess.run(['gh', 'issue', 'comment', os.environ['ISSUE'],
                    '--repo', os.environ['REPO'], '--body', body], check=True)


# The proposal: the fields `loop#6` names, and the rule for calling it one.
# The label is the proposal's half of the `agentsmarket-audit:` contract.
PROPOSAL_LABEL = 'agentsmarket-proposal'
PROPOSAL_FIELDS = ('problem', 'options', 'cost', 'risk',
                   'acceptance_criteria', 'what_kills_it')


def proposal_ok(adr: dict) -> bool:
    """The proposal carries what a decision needs, and two ways to decide.

    A proposal with one option is not a proposal: it is a patch with extra
    steps, and the human it asks to decide has nothing to decide between.
    """
    if not isinstance(adr, dict):
        return False
    if not all(str(adr.get(field) or '').strip() for field in PROPOSAL_FIELDS):
        return False
    options = adr.get('options')
    criteria = adr.get('acceptance_criteria')
    return (isinstance(options, list) and len(options) >= 2
            and isinstance(criteria, list) and criteria)


def proposal_body(adr: dict, finding: dict) -> str:
    """The issue body: the proposal, and the finding it answers."""
    options = '\n'.join(f'{index}. {option}'
                         for index, option in enumerate(adr['options'], start=1))
    criteria = '\n'.join(f'- {line}' for line in adr['acceptance_criteria'])
    return f"""## Problem

{adr['problem']}

## Options

{options}

## Cost

{adr['cost']}

## Risk

{adr['risk']}

## Acceptance criteria

{criteria}

## What kills it

{adr['what_kills_it']}

---
<!-- agentsmarket-proposal -->
~~~~json
{json.dumps(adr, indent=2, ensure_ascii=False)}
~~~~
<!-- agentsmarket-finding -->
~~~~json
{json.dumps(finding, indent=2, ensure_ascii=False)}
~~~~
"""


def file_proposal(repo: str, adr: dict, finding: dict) -> str:
    """File the proposal as an issue, and return its URL.

    The label is how a proposal is found next to the findings, which carry
    `agentsmarket-audit:*`: a title prefix is not a filter. `--force` makes
    the label ours to create on a fresh repository, so the first proposal
    does not fail on a label that does not exist yet.
    """
    title = f"propose: {finding.get('title') or 'a change'}"
    body = proposal_body(adr, finding)
    subprocess.run(['gh', 'label', 'create', PROPOSAL_LABEL, '--repo', repo,
                    '--force'], check=True, capture_output=True)
    out = subprocess.check_output(['gh', 'issue', 'create', '--repo', repo,
                                   '--title', title, '--body', body,
                                   '--label', PROPOSAL_LABEL], text=True)
    return out.strip()


def proposal_text(reason: str, url: str) -> str:
    """What the issue is told when the loop could not patch and proposed."""
    return ('The loop could not answer this finding mechanically:\n\n'
            f'> {reason}\n\n'
            f'It filed the decision as a proposal instead: {url}\n\n'
            'No pull request was opened. A human approves the proposal; only '
            f'then can a patch rung run. The run is at {run_url()}.')


PUBLISH_DENIED_PREFIXES = ('.git/', '.github/', '.agentsmarket/', 'scripts/')
# Build, test and package configuration decides what code runs: a loop patch
# may edit source and tests, not the build. The names match at any depth, so
# workspace manifests (`packages/*/package.json`) are covered too.
PUBLISH_DENIED_NAMES = frozenset({
    'package.json', 'package-lock.json', 'npm-shrinkwrap.json',
    'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'yarn.lock', 'bun.lockb',
    'bun.lock', 'knip.json', '.npmrc', '.pnpmfile.cjs', '.yarnrc.yml',
    'nx.json', 'turbo.json', 'Makefile', 'Dockerfile',
})
PUBLISH_DENIED_NAME_GLOBS = (
    'tsconfig*.json', 'vitest.config.*', 'jest.config.*', 'vite.config.*',
    'babel.config.*', '.babelrc*', 'rollup.config.*', 'eslint.config.*',
    'knip.config.*', 'webpack.config.*', 'playwright.config.*',
)
BRANCH_NAME = re.compile(r'^agentsmarket/fix-[A-Za-z0-9][A-Za-z0-9._-]*$')


def clean_publish_path(value) -> str:
    rel = str(value or '').replace('\\', '/').strip()
    while rel.startswith('./'):
        rel = rel[2:]
    if (not rel or rel.startswith('/') or rel.startswith(':')
            or '..' in Path(rel).parts
            or any(ch in rel for ch in ('\n', '\r', '\0'))):
        return ''
    return rel


def publish_path_allowed(value) -> bool:
    rel = clean_publish_path(value)
    if not rel:
        return False
    if any(rel == prefix.rstrip('/') or rel.startswith(prefix)
           for prefix in PUBLISH_DENIED_PREFIXES):
        return False
    name = Path(rel).name
    if name in PUBLISH_DENIED_NAMES:
        return False
    if any(fnmatch.fnmatch(name, pattern) for pattern in PUBLISH_DENIED_NAME_GLOBS):
        return False
    return True


def publish_branch_ok(value) -> bool:
    return (isinstance(value, str) and bool(BRANCH_NAME.fullmatch(value))
            and '..' not in value and not value.endswith('.lock'))


def diff_paths(diff: str) -> tuple[list[str], str]:
    """Every path the verified diff touches, or why git cannot read it."""
    if not diff.strip():
        return [], ''
    if re.search(
        r'^(?:(?:new file|deleted file|old|new) mode 120000'
        r'|index [0-9a-f]+\.\.[0-9a-f]+ 120000)$',
        diff, re.M,
    ):
        return [], 'the verified patch creates or changes a symlink'
    done = subprocess.run(['git', 'apply', '--numstat', '-z', '-'],
                          input=diff, text=True, capture_output=True)
    if done.returncode != 0:
        return [], ('the verified patch is not a diff git can read: '
                    f'{done.stderr.strip()[:200]}')
    paths: list[str] = []
    for record in done.stdout.split('\0'):
        if not record:
            continue
        parts = record.split('\t', 2)
        if len(parts) == 3 and parts[2]:
            paths.append(parts[2])
    # A rename's old path is not in --numstat; it has to travel with the
    # change, or moving a denied path out of `scripts/` would slip through.
    # A C-quoted name carries escapes a plain comparison cannot read; refuse
    # it rather than decode a path two ways.
    for match in re.finditer(r'^(?:rename|copy) (?:from|to) (.+)$', diff, re.M):
        value = match.group(1).strip()
        if value.startswith('"'):
            return [], 'the verified patch quotes a rename or copy path'
        paths.append(value)
    return paths, ''


def publish_paths_problem(result: dict, changed_text: str, diff: str) -> str:
    """Why the verified artifact may not be applied and pushed, or ''."""
    branch = result.get('branch')
    if not publish_branch_ok(branch):
        return f"the patch's branch is not one the loop may push: {branch!r}"
    files = result.get('files')
    if not isinstance(files, list):
        return 'the patch carries no list of changed files'
    changed = [line.strip() for line in changed_text.splitlines() if line.strip()]
    touched, diff_error = diff_paths(diff)
    if diff_error:
        return diff_error
    denied = sorted({str(value) for value in [*files, *changed, *touched]
                     if not publish_path_allowed(value)})
    if denied:
        return ('the patch touches paths the loop may not publish: '
                + ', '.join(denied))
    unreadable = [value for value in [*files, *changed, *touched]
                  if not isinstance(value, str) or not clean_publish_path(value)]
    if unreadable:
        return ('the patch names a path the loop cannot read: '
                + ', '.join(repr(value) for value in unreadable))
    if not (set(files) == set(changed) == set(touched)):
        return ('the patch file lists disagree: '
                f'result.json {sorted(set(files))}, changed.txt {sorted(set(changed))}, '
                f'diff {sorted(set(touched))}')
    return ''


def publish() -> int:
    """Apply the verified diff, push the branch and open the draft.

    The diff is applied to a clean checkout: the tree this job starts from
    is the base commit, and the gate's diff was made against it. The files
    the gate changed are the files that are committed — the list is the
    gate's, not a guess.

    The receipt is read first. A receipt that says the gate failed is a
    refusal to publish, not a patch to publish: the artifact is what the
    verify job uploaded, and a job that uploaded it after a failure would
    otherwise push a patch no test ever accepted.

    The review comes next, for the same reason and before anything is
    applied: a patch the repository's policy says must not ship is not a
    patch to push. The test gate stays first and stays mandatory — a review
    is not a substitute for a test that failed on the old code.
    """
    verified = verified_dir()
    receipt = json.loads((verified / 'loop-receipt.json').read_text())
    if receipt.get('gate', {}).get('result') != 'pass':
        error(f"the gate did not pass this patch: "
              f"{receipt.get('gate', {}).get('reason') or 'the receipt says no'}")
        return 1
    verdict, counts = review_verdict(verified)
    if verdict in ('blocked', 'missing'):
        error(f'the review {verdict}: no pull request is opened')
        # The verdict script patched the receipt; a blocked verdict caused by
        # a 48 KB truncated diff is told separately from a finding.
        try:
            reviewed = json.loads((verified / 'loop-receipt.json').read_text())
        except (OSError, ValueError):
            reviewed = {}
        truncated = bool((reviewed.get('review') or {}).get('diff_truncated'))
        comment_issue(verdict_text(verdict, counts, truncated=truncated))
        return 1
    if verdict == 'advisory':
        notice(f'the review is advisory: {found_text(counts)}')
        comment_issue(advisory_text(counts))
    result = json.loads((verified / 'result.json').read_text())
    changed_text = (verified / 'changed.txt').read_text()
    diff = (verified / 'fix.diff').read_text()
    # The artifact crossed a job boundary and was written by the gate in a
    # job that ran the model's test. Validate what it names before git apply
    # or push: the branch is ours, and no changed path may be a workflow,
    # the policy, the package manifests or a script.
    problem = publish_paths_problem(result, changed_text, diff)
    if problem:
        error(problem)
        return 1
    # The gate's diff is recorded twice: in result.json and by its sha256 in
    # the receipt. A fix.diff that disagrees with either is not the patch the
    # gate tested.
    if result.get('diff') != diff:
        error('fix.diff does not match the diff recorded in result.json')
        return 1
    patch = receipt.get('patch') or {}
    encoded = diff.encode()
    if (patch.get('sha256') != hashlib.sha256(encoded).hexdigest()
            or patch.get('bytes') != len(encoded)
            or set(patch.get('files') or []) != set(result.get('files') or [])):
        error('fix.diff does not match the patch recorded in loop-receipt.json')
        return 1
    # The gate wrote the diff against the base commit; this job starts from
    # it, so the patch applies cleanly or not at all.
    applied = subprocess.run(['git', 'apply', '--whitespace=nowarn', '-'],
                              input=diff, text=True, capture_output=True)
    if applied.returncode != 0:
        error(f'the verified patch does not apply to this checkout: {applied.stderr.strip()}')
        return 1
    # The gate's own list of changed files is what is committed.
    CHANGED_FILE.write_text(
        changed_text if changed_text.endswith('\n') else changed_text + '\n')
    RESULT_FILE.write_text(json.dumps(result))
    os.environ['BRANCH'] = result['branch']
    push()
    # The pull request text is the gate's, not this job's: the gate read the
    # finding and the receipt, and this job has neither.
    os.environ['TITLE'] = result['title']
    os.environ['BODY'] = result['body']
    open_pull_request()
    # The `merge` rung of the ladder: a repository that does not allow
    # auto-merge is a configuration, not a failure.
    if os.environ.get('AUTO_MERGE') == 'true' and OPENED_URL:
        # The rung and the rule that chose it are in the receipt, which the
        # gate wrote before the review ran. They are not read from the
        # policy file here: this job does not have it, and a file read
        # twice is two answers to one question.
        autonomy = receipt.get('autonomy') or {}
        rung = autonomy.get('rung') or ''
        if rung in ('manual', 'propose'):
            # The floor: a rung below `merge` outranks even an explicit
            # `auto_merge: true` on the dispatch. Say which rule, because
            # the reader asked for a merge and did not get one.
            rule = autonomy.get('rule') or ''
            marked = f'`{rule}`' if rule else 'the policy'
            error(f'auto_merge is on, but {marked} marks this path {rung}: no merge')
            comment_issue(
                'The patch is ready and `auto_merge` is on, but it was not merged: '
                f'{marked} in `.agentsmarket/loop.yaml` marks this path `{rung}`. '
                f'The draft waits for a human: {OPENED_URL}')
        else:
            os.environ['PR'] = OPENED_URL
            merge()
    return 0


# ---------------------------------------------------------------- explain


def existing_fix_url(repo: str, issue: str) -> str:
    """The open pull request that already closes this issue, if there is one."""
    return subprocess.check_output([
        'gh', 'pr', 'list', '--repo', repo, '--state', 'open',
        '--search', f'Closes #{issue} in:body', '--json', 'url',
        '-q', '.[0].url // empty',
    ], text=True).strip()


def issue_comments(repo: str, issue: str) -> list[dict]:
    """The comments on the issue."""
    raw = subprocess.check_output([
        'gh', 'issue', 'view', issue, '--repo', repo, '--json', 'comments',
    ], text=True)
    try:
        return json.loads(raw).get('comments') or []
    except ValueError:
        return []


def quote_block(text: str) -> str:
    """Markdown blockquote of a reason that may span a paragraph."""
    return '\n'.join(f'> {line}' if line else '>' for line in text.splitlines())


def explain_text(reason: str, existing: str, run_url: str) -> str:
    """The comment on the issue when no pull request was opened."""
    # The marker is how the next attempt finds this refusal among the
    # comments a human wrote too.
    marker = f'\n\n<!-- agentsmarket-refusal: {reason} -->'
    if existing:
        return (
            'The loop tried to fix this finding and stopped:\n\n'
            f'{quote_block(reason)}\n\n'
            'No new patch was pushed. The earlier draft for this finding is still '
            f'open and unchanged: {existing}\n\n'
            f'The run is at {run_url}.' + marker
        )
    return (
        'The loop tried to fix this finding and stopped:\n\n'
        f'{quote_block(reason)}\n\n'
        f'Nothing was pushed. The run is at {run_url}.' + marker
    )


def ask_again(repo: str, issue: str) -> None:
    """Ask for one more attempt at this finding.

    The gate runs in another job and holds no key to ask the model with, so
    the second attempt is a new run of this workflow. It waits for this one:
    the concurrency group is the issue.

    A dispatch that fails is a notice, not a failed run: the comment on the
    issue is already written, and a human can re-run the workflow.
    """
    done = subprocess.run(['gh', 'workflow', 'run', 'ai-issue-fix.yml',
                           '--repo', repo, '-f', f'issue_number={issue}'],
                          capture_output=True, text=True)
    if done.returncode != 0:
        notice(f'the second attempt was not asked for: '
               f'{(done.stderr or done.stdout).strip()[:200]}')
        return
    notice(f'the second attempt for #{issue} was asked for')


def run_url() -> str:
    return (f"{os.environ.get('GITHUB_SERVER_URL', '')}/"
            f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/"
            f"{os.environ.get('GITHUB_RUN_ID', '')}")


def explain() -> int:
    """Tell the issue why no pull request was opened.

    When the policy asked for a proposal, the finding also becomes an issue:
    a decision a model cannot make is a thing a human reads, and a proposal
    that lives in a run log is a proposal nobody sees.
    """
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    reason = os.environ.get('REASON', '')
    proposal = os.environ.get('PROPOSAL', '')
    # A refusal that is already on the issue: this run is the second attempt,
    # and there is no third. The check reads the issue before the comment
    # below is written, because that comment is a refusal too.
    previous = last_refusal(issue_comments(repo, issue))
    body = explain_text(reason, existing_fix_url(repo, issue), run_url())
    if proposal:
        try:
            data = json.loads(proposal)
        except ValueError:
            data = {}
        adr = data.get('adr') if isinstance(data, dict) else {}
        finding = data.get('finding') if isinstance(data, dict) else {}
        if proposal_ok(adr):
            body = proposal_text(reason, file_proposal(repo, adr, finding or {}))
        else:
            notice('the proposal is not a proposal: it does not carry the '
                   'fields a decision needs, so no issue was filed')
    subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body', body], check=True)
    if not previous and retryable(reason):
        # The patch broke the suite. A second attempt that is told which test
        # broke is worth the call.
        ask_again(repo, issue)
    return 0


# ------------------------------------------------------------------- open


def open_pr(repo: str, branch: str) -> str:
    """The open pull request for this branch, if there is one."""
    return subprocess.check_output([
        'gh', 'pr', 'list', '--repo', repo, '--head', branch, '--state', 'open',
        '--json', 'url', '-q', '.[0].url // empty',
    ], text=True).strip()


def open_pull_request() -> int:
    """Open the draft pull request, or update the one that is already open."""
    global OPENED_URL
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    branch = os.environ['BRANCH']
    title = os.environ['TITLE']
    body = os.environ['BODY']
    base = os.environ['BASE']
    existing = open_pr(repo, branch)
    if existing:
        # The fix job force-pushes the branch, so a re-run replaces the patch;
        # the pull request that reviews it stays. Creating a second one fails
        # on "a pull request already exists for <branch>".
        subprocess.run(['gh', 'pr', 'edit', existing, '--repo', repo,
                        '--title', title, '--body', body], check=True)
        summary(f'Draft fix updated: {existing}')
        emit_plain('url', existing)
        OPENED_URL = existing
    else:
        url = subprocess.check_output([
            'gh', 'pr', 'create', '--repo', repo, '--head', branch, '--base', base,
            '--title', title, '--body', body, '--draft',
        ], text=True).strip()
        summary(f'Draft fix: {url}')
        emit_plain('url', url)
        OPENED_URL = url
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo,
                        '--body', f'A draft fix is open for review: {url}'], check=True)
    return 0


def summary(text: str) -> None:
    """One line in the step summary, the way `echo >>` did."""
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        print(text)
        return
    with open(path, 'a') as f:
        f.write(text + '\n')


# ------------------------------------------------------------------ merge


def merge() -> int:
    """The `merge` rung of the ladder."""
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    pr = os.environ['PR']
    allow = subprocess.check_output(
        ['gh', 'api', f'repos/{repo}', '--jq', '.allow_auto_merge'], text=True).strip()
    if allow != 'true':
        # A repository that does not allow auto-merge is a configuration, not a
        # failure: say so and leave the pull request a human can merge.
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'auto_merge is on, but this repository does not allow auto-merge '
                        f'(Settings → General → Allow auto-merge). The draft pull request '
                        f'stays for a human: {pr}'], check=True)
        return 0
    draft = subprocess.check_output(
        ['gh', 'pr', 'view', pr, '--repo', repo, '--json', 'isDraft', '-q', '.isDraft'],
        text=True).strip()
    if draft == 'true':
        ready = subprocess.run(['gh', 'pr', 'ready', pr, '--repo', repo])
        if ready.returncode != 0:
            subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                            'auto_merge is on, but the draft could not be marked ready. '
                            f'The pull request stays for a human: {pr}'], check=True)
            return 0
    merged = subprocess.run(['gh', 'pr', 'merge', pr, '--repo', repo, '--squash', '--auto'])
    if merged.returncode == 0:
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        f'Auto-merge is enabled; {pr} merges when the checks pass.'],
                       check=True)
    else:
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'auto_merge is on, but auto-merge could not be enabled (branch '
                        f'protection or a required check). The pull request is ready for '
                        f'a human: {pr}'], check=True)
    return 0


# ----------------------------------------------------------------- report


def report() -> int:
    """Tell the issue that the review did not pass."""
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    branch = os.environ['BRANCH']
    existing = open_pr(repo, branch)
    if existing:
        # The branch was force-pushed before the review ran, so the open pull
        # request now shows this patch without a passing review. Say so; do
        # not delete the branch under it.
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'The latest patch applied and its tests passed, but the AI review '
                        f'did not. The open draft pull request now carries that patch: {existing}'],
                       check=True)
    else:
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'The patch applied and the tests passed, but the AI review did not. '
                        'No pull request was opened. The run is at '
                        f'{run_url()}.'], check=True)
        # The branch is not attached to a pull request; remove it so a later
        # run does not trip over a stale one. `gh api` authenticates with
        # GH_TOKEN, so the job keeps persisted checkout credentials off. The
        # branch comes from the fix job through an artifact, so it is checked
        # against the loop's own prefix before it becomes a REST URL.
        if publish_branch_ok(branch):
            subprocess.run(['gh', 'api', '-X', 'DELETE',
                            f'repos/{repo}/git/refs/heads/{branch}'], check=False)
        else:
            notice(f'the branch is not one the loop may delete: {branch!r}')
    return 0


# ------------------------------------------------------------------- main

COMMANDS = {
    'policy': policy,
    'finding': finding,
    'ceiling': ceiling,
    'sources': sources,
    'fix': fix,
    'patch': patch,
    'setup': setup,
    'package-manager': package_manager,
    'identity': identity,
    'install': install,
    'meta': meta,
    'push': push,
    'verify': verify,
    'publish': publish,
    'explain': explain,
    'open': open_pull_request,
    'merge': merge,
    'report': report,
}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(f'usage: {Path(argv[0]).name} <{" | ".join(COMMANDS)}>', file=sys.stderr)
        return 2
    result = COMMANDS[argv[1]]()
    # `policy` returns its values for the callers that import it; a
    # subcommand's exit code is an int, and anything else is success.
    return result if isinstance(result, int) else 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
