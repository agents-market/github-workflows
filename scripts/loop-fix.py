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
(`/tmp/finding.json`, `/tmp/lazy-fix-inputs.json`, `/tmp/result.json`,
`/tmp/changed.txt`), prints the same notices and errors, and writes the same
`GITHUB_OUTPUT` keys. `scripts/check-loop-fix.py` checks that, without a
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

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

# The same three files the workflow used, in the same places. The paths are
# read from the environment so a check can point them at a temporary
# directory; the defaults are what the workflow gets.
FINDING_FILE = Path(os.environ.get('FINDING_FILE') or '/tmp/finding.json')
INPUTS_FILE = Path(os.environ.get('INPUTS_FILE') or '/tmp/lazy-fix-inputs.json')
RESULT_FILE = Path(os.environ.get('RESULT_FILE') or '/tmp/result.json')
CHANGED_FILE = Path(os.environ.get('CHANGED_FILE') or '/tmp/changed.txt')
FAILURE_FILE = Path(os.environ.get('FAILURE_FILE') or '/tmp/last-failure.json')

# The paths the gate reads and writes. The gate has its own defaults; these
# are here so the two scripts agree when a check moves them.
GATE_FILE = Path(os.environ.get('GATE_FILE')
                 or (Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-gate.py'))

# The gate writes the diff, the changed files and the pull request text at
# fixed paths; it does not take them from the environment. The verify job
# copies them out of there into the artifact it uploads.
GATE_OUTPUTS = {
    'result.json': Path('/tmp/result.json'),
    'changed.txt': Path('/tmp/changed.txt'),
    'fix.diff': Path('/tmp/fix.diff'),
}

# The receipt the gate writes: one JSON per run, and it survives the log.
RECEIPT_FILE = Path(os.environ.get('RECEIPT_FILE') or '/tmp/loop-receipt.json')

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
    'GITHUB_ENV', 'GITHUB_PATH', 'GITHUB_STATE', 'GITHUB_STEP_SUMMARY',
)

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


def emit(name: str, value: str) -> None:
    """Write one step output, the way the runner's heredoc did."""
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    with open(path, 'a') as f:
        f.write(f'{name}<<AGENTSMARKET_EOF\n{value}\nAGENTSMARKET_EOF\n')


def emit_plain(name: str, value: str) -> None:
    """Write one step output as a single line, the way `echo` did."""
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    with open(path, 'a') as f:
        f.write(f'{name}={value}\n')


def say(text: str) -> None:
    """One line of the log, flushed: a child process writes to the same
    stream, and two buffers make the two arrive out of order."""
    print(text)
    sys.stdout.flush()


def notice(text: str) -> None:
    say(f'::notice::{text}')


def error(text: str) -> None:
    print(f'::error::{text}')


def git(*args: str, check: bool = True) -> int:
    """One git command, with git's own exit code when it fails."""
    done = subprocess.run(['git', *args], capture_output=True, text=True)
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


def severity_names(value) -> list[str]:
    """A severity list, in the form the verdict reader reads.

    A single name is a list of one — `block_on: critical` is what a human
    writes when there is one thing that blocks. Anything else is a policy
    nobody can read, and a policy nobody can read is an error: treating it as
    "nothing blocks" would open the pull requests it was meant to stop.
    """
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise SystemExit(f'::error::{value!r} is not a list of severities')
    return [str(item).strip().lower() for item in value if str(item).strip()]


def policy_values(doc: dict) -> dict:
    """The policy file as the flat set of values the workflow used."""
    tests = doc.get('tests') or {}
    limits = doc.get('limits') or {}
    review = doc.get('review') or {}
    # Nothing blocks by default: the first version of the review gate is
    # advisory, so a repository that has not said what should block keeps the
    # behaviour it had. Everything is reported, because a review whose result
    # nobody reads is a review that did not happen.
    block_on = severity_names(review.get('block_on'))
    advisory_on = (severity_names(review.get('advisory_on'))
                   if 'advisory_on' in review else ['low'])
    return {
        'test_command': text_of(tests.get('command')),
        'setup_command': text_of(tests.get('setup')),
        'working_directory': text_of(tests.get('working_directory')),
        'test_glob': text_of(tests.get('glob')),
        'require_test': text_of(tests.get('require_test', True)),
        'test_failure': text_of(tests.get('failure')),
        'max_open_prs': text_of(limits.get('max_open_prs')),
        'repo_context': text_of(doc.get('conventions')),
        'autonomy': text_of(doc.get('autonomy')),
        'review_block_on': json.dumps(block_on),
        'review_advisory_on': json.dumps(advisory_on),
        'review_on_diff': text_of(review.get('on_diff', True)).lower() or 'true',
    }


def auto_merge(dispatch: str, variable: str, autonomy: str) -> str:
    """The merge rung: a dispatch input wins, then the policy, then the
    variable that predates the file."""
    asked = (dispatch or '').lower() == 'true' or (variable or '').lower() == 'true'
    return 'true' if asked or autonomy in ('merge', 'release') else ''


def policy(root: Path | None = None, path: Path | None = None) -> dict:
    """Read the policy file and the merge rung; write the step outputs."""
    root = Path(root or WORKSPACE)
    path = path or (root / '.agentsmarket' / 'loop.yaml')
    out: dict[str, str] = {}
    if path.is_file():
        doc = load_yaml(path)
        out = policy_values(doc)
        autonomy = out['autonomy']
        print(f"policy: {path.relative_to(root)} — autonomy {autonomy or 'unset'}; "
              f"gate from {'loop.yaml' if out['test_command'] else 'repository variables'}")
    out['auto_merge'] = auto_merge(
        os.environ.get('DISPATCH_AUTO_MERGE', ''),
        os.environ.get('VAR_AUTO_MERGE', ''),
        out.get('autonomy', ''),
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
    # The review gate's own defaults, which are the verdict script's: nothing
    # blocks, the lowest severity is reported. No repository variable names
    # these — what blocks a patch is the repository's own decision, written
    # where it can be reviewed.
    'review_block_on': '[]',
    'review_advisory_on': '["low"]',
    'review_on_diff': 'true',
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
        return None, 'the issue has no machine-readable finding block'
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
    return finding, audit[0]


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
        '--json', 'number,title,body,labels',
    ], text=True)
    issue = json.loads(raw)
    labels = [l['name'] for l in issue['labels']]
    found, label = read_finding(issue['body'] or '', labels)
    if found is None:
        notice(label)
        emit_plain('skip', 'true')
        return 0
    FINDING_FILE.write_text(json.dumps(found))
    emit_plain('skip', 'false')
    emit_plain('label', label)
    print(f"finding {found['id'][:12]} — {found['severity']} — {found['path']}:{found.get('start_line')}")
    return 0


# ---------------------------------------------------------------- ceiling


def open_fix_prs(repo: str) -> int:
    """How many open pull requests this workflow opened.

    A fix pull request is one this workflow opened, and its body says so:
    `gh label create` needs a permission the loop does not have.
    """
    out = subprocess.check_output([
        'gh', 'pr', 'list', '--repo', repo, '--state', 'open', '--json', 'number,body',
        '--jq', '[.[] | select(.body | contains("<!-- agentsmarket-fix-issue:"))] | length',
    ], text=True).strip()
    return int(out or 0)


def duplicate_fix_prs(repo: str, issue: str) -> int:
    """How many open pull requests already close this issue."""
    out = subprocess.check_output([
        'gh', 'pr', 'list', '--repo', repo, '--state', 'open', '--json', 'number,body',
        '--jq', f'[.[] | select(.body | contains("Closes #{issue}"))] | length',
    ], text=True).strip()
    return int(out or 0)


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
        dirnames[:] = [d for d in dirnames if d not in {
            '.git', 'node_modules', 'dist', 'build', 'coverage', '.next', '.agentsmarket',
        }]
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


def related_candidates(text: str, source: Path, root: Path) -> list[str]:
    """The files the finding names that are in the checkout.

    The evidence is sometimes in a file the finding only names. A finding
    about a default in action.yml cannot be judged from inputs.ts alone, and
    a fixer that says "not real" because it was not shown the file is worse
    than one that asks for it.
    """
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
        if re.search(r'(^|/)\.env|(^|/)[^/]*\.(pem|key|p12)$', candidate):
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
        if len(related) == 3:
            break
    return related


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
    for _, path in collect_tests(root, source)[:3]:
        test_rel = path.relative_to(root).as_posix()
        if test_rel not in files:
            files[test_rel] = read(path, TEST_CAP)

    # A finding can point at a test: "this behaviour is not asserted". Then the
    # file that has to change is the module the test imports, and a fixer shown
    # only the test cannot see the fault — it answers "not fixable" and the
    # attempt is spent. Follow the relative imports one hop.
    # shortcut: ESM `from '...'` only, no `require`; upgrade when a CommonJS
    # consumer asks for it.
    for test_rel in list(files):
        if not re.search(r'\.(test|spec)\.[cm]?[jt]sx?$', test_rel):
            continue
        base = (root / test_rel).parent
        for spec in re.findall(r"from\s+['\"](\.[^'\"]+)['\"]", files[test_rel]):
            target = (base / spec).resolve()
            candidates = [target]
            if target.suffix == '.js':
                candidates = [target.with_suffix(ext)
                              for ext in ('.ts', '.tsx', '.mts', '.cts')] + candidates
            for path in candidates:
                if root not in path.parents or not path.is_file():
                    continue
                imported_rel = path.relative_to(root).as_posix()
                if imported_rel not in files and path.stat().st_size <= SOURCE_CAP:
                    files[imported_rel] = read(path, SOURCE_CAP)
                break

    text = ' '.join(str(finding.get(key) or '') for key in
                    ('title', 'what', 'problem', 'fix', 'if_skipped'))
    for candidate_rel in related_candidates(text, source, root):
        if candidate_rel not in files:
            files[candidate_rel] = read(root / candidate_rel, TEST_CAP)

    context = (env.get('REPO_CONTEXT') or '').strip()
    context = (context + '\n' if context else '') + (
        'Tests live under tests/ or match *.test.* / *.spec.*; a test placed anywhere else '
        f'never runs. The caller runs: {env["TEST_COMMAND"]}.'
    )
    return {
        'provider': env['PROVIDER'],
        'model': env['MODEL'],
        'finding': finding,
        'source_files': files,
        'repo_context': context[:4000],
        'require_test': (env.get('REQUIRE_TEST') or 'true') == 'true',
        'max_files': 3,
    }


def sources() -> int:
    """Collect the source files the fixer is shown."""
    root = WORKSPACE
    finding = json.loads(FINDING_FILE.read_text())
    values = resolved_policy(root)
    env = {
        'PROVIDER': os.environ['PROVIDER'],
        'MODEL': os.environ['MODEL'],
        'TEST_COMMAND': values['test_command'],
        'REQUIRE_TEST': values['require_test'],
        'REPO_CONTEXT': values['repo_context'],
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
        '--inputs', INPUTS_FILE.read_text(),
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


def failure_reason() -> str:
    """Why the gate said no, or the fallback the workflow used."""
    try:
        return json.loads(FAILURE_FILE.read_text())['reason']
    except (OSError, ValueError, KeyError):
        return 'no usable patch after two attempts'


def patch_manifest(finding: dict) -> dict:
    """What the verify job needs to know, besides the answer itself.

    The test command, the setup command and the rest are the policy of the
    run; they are read here, where the policy was read, and carried to the
    verify job in the artifact. A verify job that re-read them would read
    the repository variables again, and a variable that changed between the
    two jobs would test something else than what was fixed.
    """
    values = resolved_policy()
    return {
        'test_command': values['test_command'],
        'setup_command': values['setup_command'],
        'working_directory': values['working_directory'],
        'test_glob': values['test_glob'],
        'require_test': values['require_test'],
        'test_failure': values['test_failure'],
        'issue_number': os.environ.get('ISSUE_NUMBER', ''),
        'branch': branch_for(finding),
        # The review gate's policy travels with the patch too: the publish
        # job decides, and it reads the verdict, not the settings page.
        'review_block_on': values['review_block_on'],
        'review_advisory_on': values['review_advisory_on'],
        'review_on_diff': values['review_on_diff'],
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
        emit_plain('reason', reason)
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
    if sources():
        return 1
    return fix()


# --------------------------------------------------------------- install


def resolve_ref(ref: str) -> str:
    """The commit behind a ref, so the receipt can name a commit.

    A tag that moves is not a version: a receipt that names a tag says which
    name the gate had, not which gate ran. `latest` is a tag by design, so the
    commit is resolved here and the gate is fetched at that commit.
    """
    if re.fullmatch(r'[0-9a-f]{40}', ref):
        return ref
    repo = 'https://github.com/agents-market/github-workflows'
    for name in (f'refs/tags/{ref}', f'refs/heads/{ref}'):
        done = subprocess.run(['git', 'ls-remote', repo, name],
                              capture_output=True, text=True)
        found = {}
        for line in done.stdout.splitlines():
            sha, _, found_name = line.partition('\t')
            if found_name in (name, f'{name}^{{}}') and re.fullmatch(r'[0-9a-f]{40}', sha):
                found[found_name] = sha
        # An annotated tag lists itself and the commit it points at; the
        # commit is the one to fetch and to name.
        for key in (f'{name}^{{}}', name):
            if key in found:
                return found[key]
    raise SystemExit(f'::error::the gate ref {ref!r} does not name a commit')


def fetch_gate() -> str:
    """Fetch the gate at `LOOP_GATE_REF`, the ref the caller trusts.

    The gate is a separate file at a separate path so that a change to it is
    a deliberate change and not a side effect of moving the caller. Fetching
    it here keeps the ref in one place: the workflow fetches this script,
    and this script fetches the gate.

    The ref is resolved to a commit once and the gate is fetched at that
    commit: a tag that moves between the two calls would otherwise make the
    receipt name a gate that is not the one that ran.
    """
    ref = os.environ.get('LOOP_GATE_REF', 'latest')
    sha = resolve_ref(ref)
    url = (f'https://raw.githubusercontent.com/agents-market/github-workflows/'
           f'{sha}/scripts/loop-gate.py')
    target = GATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url) as response:  # noqa: S310 - the sha is resolved above
        body = response.read()
    target.write_bytes(body)
    # A script that does not compile is a broken gate, and a broken gate that
    # runs is worse than one that does not.
    compile(body, str(target), 'exec')
    print(f'gate fetched: {ref} ({sha}) -> {target}')
    return sha


def package_manager() -> int:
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


def setup() -> int:
    """The runner's own tools: the package manager and the CLI."""
    package_manager()
    version = os.environ.get('AGENTSMARKET_CLI_VERSION', '')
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
    git('add', '--pathspec-from-file', str(CHANGED_FILE))
    title = json.loads(RESULT_FILE.read_text())['title']
    git('commit', '-q', '-m', title)
    # The branch is ours — named after the finding — so a re-run replaces it.
    # The fetch gives the lease the remote state to compare against; without
    # it the lease is satisfied by a branch that moved.
    #
    # The token is set here, after the tests, because the test is code the
    # model wrote and .git/config is readable from it.
    token = os.environ['GH_TOKEN']
    git('remote', 'set-url', 'origin',
        f'https://x-access-token:{token}@github.com/{repo}.git')
    git('fetch', '-q', 'origin', f'+refs/heads/{branch}:refs/remotes/origin/{branch}',
        check=False)
    git('push', '--force-with-lease', 'origin', f'HEAD:{branch}')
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

    A refusal is not an exception: the reason is the step output, and the
    job fails so that nothing downstream runs.
    """
    stage = patch_dir()
    manifest = json.loads((stage / 'verify.json').read_text())
    if GATE_FILE.is_file():
        gate_sha = resolve_ref(os.environ.get('LOOP_GATE_REF', 'latest'))
    else:
        # The gate is fetched at the ref the caller trusts, and the caller
        # fetches this script at that ref too: one ref, one place.
        gate_sha = fetch_gate()
    gate_ref = os.environ.get('LOOP_GATE_REF', 'latest')
    gate_env = clean_env({
        'RESULT_FILE': str(stage / 'result.json'),
        'FINDING_FILE': str(stage / 'finding.json'),
        'INPUTS_FILE': str(stage / 'lazy-fix-inputs.json'),
        'FAILURE_FILE': str(FAILURE_FILE),
        'RECEIPT_FILE': str(RECEIPT_FILE),
        'TEST_COMMAND': manifest['test_command'],
        'SETUP_COMMAND': manifest['setup_command'],
        'WORKING_DIR': manifest['working_directory'],
        'TEST_GLOB': manifest['test_glob'],
        'REQUIRE_TEST': manifest['require_test'],
        'TEST_FAILURE': manifest['test_failure'],
        'ISSUE_NUMBER': manifest['issue_number'],
        'MIN_CONFIDENCE': os.environ.get('MIN_CONFIDENCE', '0.5'),
    })
    # The gate's own words reach the log: they are the reason the run
    # stopped, and the receipt beside them.
    passed = subprocess.run([sys.executable, str(GATE_FILE)], env=gate_env).returncode == 0
    verified = verified_dir()
    verified.mkdir(parents=True, exist_ok=True)
    # The receipt is written whether the gate passed or refused, and it is
    # the only record of what the gate saw: it is copied out either way.
    if RECEIPT_FILE.is_file():
        shutil.copyfile(RECEIPT_FILE, verified / 'loop-receipt.json')
        receipt = json.loads((verified / 'loop-receipt.json').read_text())
        gate = receipt.setdefault('gate', {})
        gate['ref'] = gate_ref
        gate['ref_sha'] = gate_sha
        (verified / 'loop-receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
    # What the gate was told, for the publish job: the policy of the run, and
    # the commit the gate came from.
    manifest['gate_ref'] = gate_ref
    manifest['gate_sha'] = gate_sha
    (verified / 'verify.json').write_text(json.dumps(manifest, indent=2) + '\n')
    if not passed:
        reason = failure_reason()
        emit_plain('pr_ready', 'false')
        emit_plain('reason', reason)
        notice(reason)
        return 1
    for name in ('result.json', 'changed.txt', 'fix.diff'):
        shutil.copyfile(GATE_OUTPUTS[name], verified / name)
    result = json.loads((verified / 'result.json').read_text())
    # The gate wrote `pr_ready` and `diff` to the step outputs itself; the
    # branch is the one thing it does not, and the publish job needs it.
    emit_plain('branch', result['branch'])
    notice(f"the patch is verified: {', '.join(result['files'])}")
    return 0


def findings_text(raw: str) -> str:
    """The counts as a sentence — `critical ×1, low ×3` — or `nothing`."""
    try:
        counts = json.loads(raw or '{}')
    except ValueError:
        counts = {}
    if not isinstance(counts, dict):
        counts = {}
    named = [f'{name} ×{number}' for name, number in sorted(counts.items()) if number]
    return ', '.join(named) or 'nothing'


def say_what_the_review_found(repo: str, issue: str, counts: str) -> None:
    """Put findings that do not block the patch on the issue.

    A draft pull request has no reviewer, so a finding that is not in the
    issue is a finding nobody reads. The counts go on the issue.
    """
    body = (
        'The patch passed both gates and the AI review did not stop it, but '
        'the review did find something:\n\n'
        f'> the AI review found things that do not block it: {findings_text(counts)}\n\n'
        'The findings are not in the pull request: a draft has no reviewer yet, and '
        'the review runs on the diff, not on the pull request. What blocks a patch '
        'is in `.agentsmarket/loop.yaml` (`review.block_on`).'
    )
    subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body', body],
                   check=True)


def verdict_failure(blocked: bool, review_result: str, verdict_status: str,
                    counts: str) -> str:
    """Why the review did not pass the patch, in the order the checks run."""
    if blocked:
        return (f'the AI review found a blocking finding in the patch: '
                f'{findings_text(counts)}')
    if review_result != 'success':
        return 'the AI review did not complete'
    if verdict_status == 'missing':
        return 'the AI review produced no verdict, so the patch was not reviewed'
    return ("the AI review's verdict could not be read, and a verdict that "
            'cannot be read is not a clean review')


def run_verdict(extra: dict, ref: str | None = None) -> dict:
    """Run the verdict script and read what it wrote to its step outputs.

    The decision is `scripts/loop-verdict.py` — fetched at the same commit as
    the gate — because it is the one part of the loop a model cannot talk its
    way past, and it has to be one file, not a copy per caller.
    """
    script = Path(os.environ.get('RUNNER_TEMP') or '/tmp') / 'loop-verdict.py'
    if not script.is_file():
        ref = ref or os.environ.get('LOOP_GATE_REF', 'latest')
        subprocess.run([
            'curl', '-fsSL',
            f'https://raw.githubusercontent.com/agents-market/github-workflows/{ref}/scripts/loop-verdict.py',
            '-o', str(script),
        ], check=True)
    output = script.with_suffix('.output')
    output.write_text('')
    environment = dict(os.environ)
    environment.update(extra)
    environment['GITHUB_OUTPUT'] = str(output)
    done = subprocess.run([sys.executable, str(script)], env=environment)
    if done.returncode != 0:
        raise SystemExit(done.returncode)
    written = {}
    for line in output.read_text().splitlines():
        if '=' in line:
            name, _, value = line.partition('=')
            written[name] = value
    for name, value in written.items():
        emit_plain(name, value)
    return written


# ---------------------------------------------------------------- publish
#
# The branch is pushed here, with the token, in a job that runs no model
# code. The patch it pushes is the diff the gate wrote and the gate tested.


def publish() -> int:
    """Apply the verified diff, push the branch and open the draft.

    The diff is applied to a clean checkout: the tree this job starts from
    is the base commit, and the gate's diff was made against it. The files
    the gate changed are the files that are committed — the list is the
    gate's, not a guess.

    The review gate decides first. `clean` and `advisory` are the two
    verdicts that let a patch through; everything else — a blocking finding,
    a review that produced no verdict, a verdict nobody can read — opens
    nothing and says which of the ways it was. The review job's exit code is
    not this: it says the review did not crash, not that the diff is clean.

    The receipt is read next. A receipt that says the gate failed is a
    refusal to publish, not a patch to publish: the artifact is what the
    verify job uploaded, and a job that uploaded it after a failure would
    otherwise push a patch no test ever accepted.
    """
    verified = verified_dir()
    receipt = json.loads((verified / 'loop-receipt.json').read_text())
    if receipt.get('gate', {}).get('result') != 'pass':
        error(f"the gate did not pass this patch: "
              f"{receipt.get('gate', {}).get('reason') or 'the receipt says no'}")
        return 1
    manifest = json.loads((verified / 'verify.json').read_text())
    result = json.loads((verified / 'result.json').read_text())
    # The report names the branch; it is the gate's, and the pull request
    # that already carries it is what the comment points at.
    os.environ['BRANCH'] = result['branch']

    review = json.loads(os.environ.get('REVIEW') or '{}')
    decided = run_verdict({
        'REVIEW_COUNTS': review.get('review_finding_counts', ''),
        'REVIEW_MAX_SEVERITY': review.get('review_max_severity', ''),
        'REVIEW_STATUS': review.get('review_status', 'missing'),
        'REVIEW_REF': review.get('review_ref', ''),
        'REVIEW_PIPELINES': review.get('review_pipelines', ''),
        'REVIEW_BLOCK_ON': manifest['review_block_on'],
        'REVIEW_ADVISORY_ON': manifest['review_advisory_on'],
        'REVIEW_ON_DIFF': manifest['review_on_diff'],
        'GATE_REF': manifest.get('gate_ref', ''),
        'GATE_SHA': manifest.get('gate_sha', ''),
        'RECEIPT_FILE': str(verified / 'loop-receipt.json'),
    }, ref=manifest.get('gate_sha'))
    status = decided.get('status', 'missing')
    if status not in ('clean', 'advisory'):
        return report(why=verdict_failure(
            status == 'blocked', 'success', status,
            decided.get('finding_counts', '')))

    changed_text = (verified / 'changed.txt').read_text()
    diff = (verified / 'fix.diff').read_text()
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
    push()
    # The pull request text is the gate's, not this job's: the gate read the
    # finding and the receipt, and this job has neither.
    os.environ['TITLE'] = result['title']
    os.environ['BODY'] = result['body']
    open_pull_request()
    # The findings that do not block the patch have no other reader: a draft
    # has no reviewer, and the review runs on the diff.
    if status == 'advisory':
        say_what_the_review_found(os.environ['REPO'], os.environ['ISSUE'],
                                  decided.get('finding_counts', ''))
    # The `merge` rung of the ladder: a repository that does not allow
    # auto-merge is a configuration, not a failure.
    if os.environ.get('AUTO_MERGE') == 'true' and OPENED_URL:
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


def explain_text(reason: str, existing: str, run_url: str) -> str:
    """The comment on the issue when no pull request was opened."""
    if existing:
        return (
            'The loop tried to fix this finding and stopped:\n\n'
            f'> {reason}\n\n'
            'No new patch was pushed. The earlier draft for this finding is still '
            f'open and unchanged: {existing}\n\n'
            f'The run is at {run_url}.'
        )
    return (
        'The loop tried to fix this finding and stopped:\n\n'
        f'> {reason}\n\n'
        f'Nothing was pushed. The run is at {run_url}.'
    )


def run_url() -> str:
    return (f"{os.environ.get('GITHUB_SERVER_URL', '')}/"
            f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/"
            f"{os.environ.get('GITHUB_RUN_ID', '')}")


def explain() -> int:
    """Tell the issue why no pull request was opened."""
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    reason = os.environ.get('REASON', '')
    existing = existing_fix_url(repo, issue)
    body = explain_text(reason, existing, run_url())
    subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body', body], check=True)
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


def report(why: str | None = None) -> int:
    """Tell the issue that the review did not pass.

    Three ways that happens on this path: the review did not complete, its
    verdict could not be read, or it read it and found something the policy
    blocks. All of them end the same way — no pull request — and all of them
    say which one it was.
    """
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    branch = os.environ['BRANCH']
    if why is None:
        why = verdict_failure(False, os.environ.get('REVIEW_RESULT', ''), '', '')
    existing = open_pr(repo, branch)
    if existing:
        # The branch was force-pushed before the review ran, so the open pull
        # request now shows this patch without a passing review. Say so; do
        # not delete the branch under it.
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'The latest patch applied and its tests passed, but '
                        f'{why}. The open draft pull request now carries that patch: '
                        f'{existing}'], check=True)
    else:
        subprocess.run(['gh', 'issue', 'comment', issue, '--repo', repo, '--body',
                        'The patch applied and the tests passed, but '
                        f'{why}. No pull request was opened. The run is at '
                        f'{run_url()}.'], check=True)
        # The branch is not attached to a pull request; remove it so a later
        # run does not trip over a stale one. The API, not git: this job does
        # not have the checkout's credentials.
        subprocess.run(['gh', 'api', '-X', 'DELETE',
                        f'repos/{repo}/git/refs/heads/{branch}'],
                       capture_output=True, check=False)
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
    return COMMANDS[argv[1]]() or 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
