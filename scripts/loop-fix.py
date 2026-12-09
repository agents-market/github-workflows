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

Source of truth: this file. The workflow fetches it at `LOOP_GATE_REF` rather
than carry a copy.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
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

# The repository the run is in. The workflow exports GITHUB_WORKSPACE.
WORKSPACE = Path(os.environ.get('GITHUB_WORKSPACE') or '.').resolve()

# A test file the fixer is shown is capped: a 120 000 character file is not
# something a model reads.
TEST_CAP = 120_000
SOURCE_CAP = 200_000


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


def policy_values(doc: dict) -> dict:
    """The policy file as the flat set of values the workflow used."""
    tests = doc.get('tests') or {}
    limits = doc.get('limits') or {}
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
    test_command = os.environ.get('TEST_COMMAND', '')
    if not test_command:
        error('Set the repository variable LAZY_FIX_TEST_COMMAND — a fix with '
              'no test gate is not opened.')
        return 1
    repo = os.environ['REPO']
    issue = os.environ['ISSUE']
    max_open = int(os.environ.get('MAX') or 0)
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
    env = {
        'PROVIDER': os.environ['PROVIDER'],
        'MODEL': os.environ['MODEL'],
        'TEST_COMMAND': os.environ.get('TEST_COMMAND', ''),
        'REQUIRE_TEST': os.environ.get('REQUIRE_TEST', ''),
        'REPO_CONTEXT': os.environ.get('REPO_CONTEXT', ''),
    }
    inputs = build_inputs(root, finding, env)
    INPUTS_FILE.write_text(json.dumps(inputs))
    print('source files sent:', ', '.join(inputs['source_files']))
    return 0


# -------------------------------------------------------------------- fix


def run_attempt(attempt: int, pipeline_path: str, runner_temp: Path) -> bool:
    """One attempt: run the fixer, then the gate. True when the gate passes."""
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
    if done.returncode == 0:
        gate_env = dict(os.environ)
        # The gate reads the pipeline's answer, which is the file the attempt
        # wrote.
        gate_env['RESULT_FILE'] = str(out)
        gate_env['FINDING_FILE'] = str(FINDING_FILE)
        gate_env['INPUTS_FILE'] = str(INPUTS_FILE)
        gate_env['FAILURE_FILE'] = str(FAILURE_FILE)
        gate_env['CHANGED_FILE'] = str(CHANGED_FILE)
        # The gate's own words reach the log: they are the reason the run
        # stopped, and the receipt beside them.
        passed = subprocess.run([sys.executable, str(GATE_FILE)], env=gate_env).returncode == 0
        if passed:
            say('::endgroup::')
            return True
    else:
        tail = '\n'.join(err.read_text(errors='replace').splitlines()[-2:])
        say(f'::warning::the fix pipeline failed: {tail}')
    say('::endgroup::')
    return False


def failure_reason() -> str:
    """Why the gate said no, or the fallback the workflow used."""
    try:
        return json.loads(FAILURE_FILE.read_text())['reason']
    except (OSError, ValueError, KeyError):
        return 'no usable patch after two attempts'


def fix() -> int:
    """Ask the fixer for a patch, twice, and let the gate decide."""
    runner_temp = Path(os.environ.get('RUNNER_TEMP') or '/tmp')
    pipeline_path = os.environ.get('PIPELINE_PATH', '')
    for attempt in (1, 2):
        if run_attempt(attempt, pipeline_path, runner_temp):
            return 0
    reason = failure_reason()
    emit_plain('pr_ready', 'false')
    emit_plain('reason', reason)
    notice(reason)
    return 0


# --------------------------------------------------------------- install


def setup() -> int:
    """The runner's own tools: the package manager and the CLI.

    The job's PATH is not the host's PATH: one of this runner's instances
    was started without nvm, so `pnpm` existed on the machine and was
    'command not found' inside the job. corepack ships with Node and reads
    `packageManager` from package.json, so the job brings its own package
    manager instead of borrowing the runner's.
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
    else:
        url = subprocess.check_output([
            'gh', 'pr', 'create', '--repo', repo, '--head', branch, '--base', base,
            '--title', title, '--body', body, '--draft',
        ], text=True).strip()
        summary(f'Draft fix: {url}')
        emit_plain('url', url)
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
        # run does not trip over a stale one.
        subprocess.run(['git', 'push', 'origin', '--delete', branch], check=False)
    return 0


# ------------------------------------------------------------------- main

COMMANDS = {
    'policy': policy,
    'finding': finding,
    'ceiling': ceiling,
    'sources': sources,
    'fix': fix,
    'setup': setup,
    'identity': identity,
    'install': install,
    'meta': meta,
    'push': push,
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
