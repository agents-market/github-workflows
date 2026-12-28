#!/usr/bin/env python3
"""The review half of the loop, as a script instead of a workflow.

    python3 scripts/loop-review.py <subcommand>

`workflows/lazy-review-daily.yml` is the reference the adopters paste, and it
has to stay short enough to read: the rule in CONTRIBUTING.md is 250 lines. The
logic that does not fit — configuring the model, running the review, reading
the answer back out of its output, dispatching the fix for the issues it filed
— lives here, and the workflow calls one subcommand per step.

The code moved; it did not change. Every subcommand takes the same environment
variables the workflow step it replaces took, writes the same files
(`$RUNNER_TEMP/review.out`, `$RUNNER_TEMP/new-issues.txt`), and prints the same
notices. `scripts/check-loop-review.py` checks that, without a network and
without a token.

The gate is not here: `scripts/loop-gate.py` decides whether a patch may become
a pull request, and it is the fix half that fetches it.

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

# The output of the review pipeline. The workflow's summarize and dispatch
# steps both read it.
REVIEW_FILE = Path(os.environ.get('REVIEW_FILE')
                   or (Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'review.out'))
NEW_ISSUES_FILE = Path(os.environ.get('NEW_ISSUES_FILE')
                       or (Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'new-issues.txt'))
# The policy file is the source of truth for the limits; the variables are
# the fallback for a repository that has not written one yet.
POLICY_FILE = Path(os.environ.get('POLICY_FILE') or '.agentsmarket/loop.yaml')

ANSI = re.compile(r'\x1b\[[0-9;]*m')
ISSUE_URL = re.compile(r'/issues/(\d+)$')
# The runtime's sentence for an answer that stops inside the JSON. It is not
# an HTTP error: the provider answers 200 and stops.
CUT_ANSWER = 'stops in the middle'


# --------------------------------------------------------------- the answer


def strip_ansi(text: str) -> str:
    return ANSI.sub('', text)


def last_answer(text: str, want: tuple[str, ...] = ('actions',)) -> dict | None:
    """The last JSON object in the pipeline's output that carries one of `want`.

    The pipeline prints its progress and then its answer, and the answer is
    the last JSON object in the stream — not the first, and not the last
    object of any shape.
    """
    clean = strip_ansi(text)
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
        if isinstance(obj, dict) and any(key in obj for key in want):
            found = obj


def candidates_from(answer: dict | None) -> list[str]:
    """The issue numbers the review filed or updated."""
    numbers: list[str] = []
    for action in (answer or {}).get('actions') or []:
        url = action.get('issue') or ''
        match = ISSUE_URL.search(url)
        if action.get('action') in ('create', 'update') and match:
            numbers.append(match.group(1))
    return numbers


def headroom(ceiling: int, open_prs: int) -> int:
    """How many more fixes may be dispatched under the ceiling."""
    if ceiling <= 0:
        return 0
    return max(0, ceiling - open_prs)


# ------------------------------------------------------------ model config


def model_config(model: str, keys: dict, path: Path) -> dict:
    """The OpenCode config that makes `--model provider/model` resolve.

    A runner has no OpenCode config, and the model this workflow asks for is
    not in OpenCode's catalog: this is what makes it resolve. It goes beside
    the worktree the audit runs in, not into the operator's HOME, and the agent
    finds it by walking up from its cwd.
    """
    if '/' not in model:
        error(f'LAZY_REVIEW_MODEL must be <provider>/<model>, got {model!r}')
        raise SystemExit(1)
    provider_name = model.split('/', 1)[0]
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = json.loads(path.read_text()) if path.exists() else {}
    config.setdefault('$schema', 'https://opencode.ai/config.json')
    providers = config.setdefault('provider', {})

    if provider_name == 'minimax':
        key = keys.get('MINIMAX_API_KEY', '')
        if not key:
            error('LAZY_REVIEW_MODEL asks for minimax; set the MINIMAX_API_KEY secret')
            raise SystemExit(1)
        provider = providers.setdefault('minimax', {})
        provider['npm'] = '@ai-sdk/anthropic'
        options = provider.setdefault('options', {})
        options['baseURL'] = 'https://api.minimax.io/anthropic/v1'
        options['apiKey'] = key
        provider.setdefault('models', {}).setdefault('MiniMax-M3', {
            'name': 'MiniMax-M3',
            'limit': {'context': 1_000_000, 'input': 276_000, 'output': 64_000},
        })
    elif provider_name == 'openrouter':
        key = keys.get('OPENROUTER_API_KEY', '')
        if not key:
            error('LAZY_REVIEW_MODEL asks for openrouter; set the OPENROUTER_API_KEY secret')
            raise SystemExit(1)
        provider = providers.setdefault('openrouter', {})
        provider['npm'] = '@openrouter/ai-sdk-provider'
        provider.setdefault('options', {})['apiKey'] = key
        # OpenCode refuses a model its catalog does not know. The whole id
        # after the provider is an OpenRouter model id, and the map below is
        # what makes it resolvable.
        model_name = model.split('/', 1)[1]
        provider.setdefault('models', {}).setdefault(model_name, {'name': model_name})
    elif provider_name == 'opencode-go':
        key = keys.get('OPENCODE_API_KEY', '')
        if not key:
            error('LAZY_REVIEW_MODEL asks for opencode-go; set the OPENCODE_API_KEY secret')
            raise SystemExit(1)
        # `opencode` is the CLI's own provider id and needs its sign-in, which
        # a runner does not have. This is a second id over the same Go
        # endpoint: the CLI reads the key from the config and never from the
        # process environment, which the runtime keeps empty.
        provider = providers.setdefault('opencode-go', {})
        provider['npm'] = '@ai-sdk/openai-compatible'
        provider['name'] = 'OpenCode Go'
        options = provider.setdefault('options', {})
        options['baseURL'] = 'https://opencode.ai/inference/go/openai/v1'
        options['apiKey'] = key
        model_name = model.split('/', 1)[1]
        provider.setdefault('models', {}).setdefault(model_name, {'name': model_name})
    else:
        error(f'LAZY_REVIEW_MODEL names provider {provider_name!r}; this workflow '
              'configures minimax, openrouter and opencode-go')
        raise SystemExit(1)

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(json.dumps(config, indent=2))
    path.chmod(0o600)
    print(f'model: {model} (provider {provider_name})')
    return config


def error(text: str) -> None:
    print(f'::error::{text}')


def model_config_step() -> int:
    """Write the OpenCode config the audit runs against."""
    path = Path(os.environ.get('TMPDIR', '/tmp')) / 'opencode.json'
    model_config(os.environ['MODEL'], dict(os.environ), path)
    return 0


# -------------------------------------------------------------------- run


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


def safe_int(value, name: str, default: int) -> int:
    """An integer from the policy or the environment, or the default."""
    if value in (None, ''):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise SystemExit(f'::error::`{name}` must be an integer, got {value!r}')
    if number < 0:
        raise SystemExit(f'::error::`{name}` must not be negative')
    return number


def review_limits() -> dict:
    """The review half's limits: the policy file first, the variables second.

    `max_issues_per_run` is the pipeline's `max_findings`: one finding becomes
    one issue, so the ceiling on findings is the ceiling on new issues. A
    value of zero means the schema's maximum (50), not "unlimited".
    """
    doc = load_yaml(POLICY_FILE)
    limits = doc.get('limits') or {}
    return {
        'max_open_prs': safe_int(
            text_of(limits.get('max_open_prs')),
            'limits.max_open_prs',
            safe_int(os.environ.get('MAX_OPEN_PRS'), 'MAX_OPEN_PRS', 0),
        ),
        'max_issues_per_run': safe_int(
            text_of(limits.get('max_issues_per_run')),
            'limits.max_issues_per_run',
            safe_int(os.environ.get('MAX_ISSUES_PER_RUN'), 'MAX_ISSUES_PER_RUN', 3),
        ),
    }


def review_refute() -> bool:
    """Whether this repository asks the review to refute its findings."""
    doc = load_yaml(POLICY_FILE)
    review = doc.get('review') or {}
    value = review.get('refute') if isinstance(review, dict) else None
    if value is None:
        raw = (os.environ.get('REFUTE') or '').strip().lower()
        return raw == 'true'
    if isinstance(value, bool):
        return value
    raw = str(value).strip().lower()
    if raw in ('true', 'false'):
        return raw == 'true'
    raise SystemExit(f'::error::`review.refute` must be a boolean, got {value!r}')


def build_inputs(env: dict, max_issues: int = 3, refute: bool = False) -> dict:
    """The `lazy-review` inputs."""
    return {
        'scope': env['SCOPE'] or env['DEFAULT_SCOPE'],
        'adapter': env['ADAPTER'],
        'model': env['MODEL'],
        'min_severity': env['MIN_SEVERITY'] or env['DEFAULT_MIN_SEVERITY'],
        # One finding becomes one issue; the policy's ceiling on new issues
        # is the pipeline's ceiling on findings. Zero means the schema's max.
        'max_findings': max_issues or 50,
        'refute': refute,
        'dry_run': env['DRY_RUN'] == 'true',
        'repo': env['GITHUB_REPOSITORY'],
        'run_url': (f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
                    f"/actions/runs/{env['GITHUB_RUN_ID']}"),
    }


def run() -> int:
    """Run the review pipeline, with one retry."""
    env = dict(os.environ)
    env.setdefault('DEFAULT_SCOPE', 'HEAD .')
    env.setdefault('DEFAULT_MIN_SEVERITY', 'should_fix')
    limits = review_limits()
    print(f"::notice::review limits: max_open_prs={limits['max_open_prs']}, "
          f"max_issues_per_run={limits['max_issues_per_run']}")
    inputs = json.dumps(build_inputs(env, limits['max_issues_per_run'], review_refute()))
    pipeline_path = os.environ.get('PIPELINE_PATH', '')
    for attempt in (1, 2):
        done = subprocess.run([
            'agentsmarket', 'pipeline', 'call', 'lazy-review', '--local',
            '--file', pipeline_path,
            '--no-color',
            '--inputs', inputs,
        ], capture_output=True, text=True)
        # The output goes to the log and to the file the steps below read.
        print(done.stdout, end='')
        if done.stderr:
            # The old step redirected only stdout through `tee`: the provider's
            # error stayed in the log, and it is the only thing that explains
            # a failed attempt.
            print(done.stderr, end='', file=sys.stderr)
        REVIEW_FILE.write_text(done.stdout)
        if done.returncode == 0:
            return 0
        detail = ('the provider stopped answering in the middle'
                  if CUT_ANSWER in strip_ansi(done.stdout) + strip_ansi(done.stderr or '')
                  else 'the provider or the agent CLI failed')
        print(f'::warning::the review failed on attempt {attempt} — {detail}, not the code')
        subprocess.run(['sleep', '30'], check=False)
    return 1


# --------------------------------------------------------------- summarize


def summary_lines(answer: dict | None) -> list[str]:
    """The step summary of one run."""
    if answer is None:
        return ['No stage output to summarize.']
    counts = answer.get('counts') or {}
    lines = ['### Lazy review', f"- dry run: **{answer.get('dry_run')}**",
             f"- issues: {counts}"]
    for action in (answer.get('actions') or [])[:20]:
        lines.append(f"  - {action.get('action')}: {action.get('title') or action.get('issue')}")
    for skipped in (answer.get('skipped') or [])[:10]:
        lines.append(f"  - skipped: {skipped.get('reason')}")
    return lines


def failure_lines(text: str) -> list[str]:
    """What a review that did not answer says — the cause, named.

    A cut answer is not an HTTP error: the provider answers 200 and stops, so
    there is no status to read and nothing in the log says why. A plan's
    limit arrives like that, and so does an agent that was asked to read more
    than it can answer; the two are told apart by the scope and the model,
    and both are the operator's to change.
    """
    if CUT_ANSWER in text:
        return [
            '### Lazy review: no answer',
            "The provider's answer stopped in the middle of the JSON — a cut answer.",
            'There is no HTTP error to read: the provider answers 200 and stops. '
            "A plan's limit arrives like this, and so does an agent that read "
            'more than it could answer.',
            'Give it less to read (LAZY_REVIEW_SCOPE), or ask another provider '
            '(LAZY_REVIEW_MODEL).',
        ]
    return [
        '### Lazy review: no answer',
        'The agent CLI died before it answered — the provider or the CLI, '
        'not the code.',
    ]


def summarize() -> int:
    """Write the step summary of the run."""
    if not REVIEW_FILE.exists():
        write_summary(failure_lines(''))
        return 0
    text = strip_ansi(REVIEW_FILE.read_text(errors='replace'))
    answer = last_answer(text, want=('actions', 'diff'))
    if answer is None:
        write_summary(failure_lines(text))
        return 0
    write_summary(summary_lines(answer))
    return 0


def write_summary(lines: list[str]) -> None:
    """The step summary goes to the summary file, the way the workflow's
    redirect did."""
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        for line in lines:
            print(line)
        return
    with open(path, 'a') as f:
        for line in lines:
            f.write(line + '\n')


# ---------------------------------------------------------------- dispatch


FIX_PR = re.compile(r'<!-- agentsmarket-fix-issue:(\d+) -->')
REFUSAL = re.compile(r'<!-- agentsmarket-refusal: (.*?) -->', re.S)
AUDIT_LABEL = 'agentsmarket-audit:'
BOT_AUTHORS = ('github-actions[bot]', 'github-actions', 'app/github-actions')


def trusted_comment(comment: dict) -> bool:
    """Only the loop's own comments may steer a refusal decision."""
    author = comment.get('author')
    login = author.get('login') if isinstance(author, dict) else ''
    return login in BOT_AUTHORS


def open_fix_issues(repo: str) -> list[str]:
    """The issues an open pull request of the fix half already closes."""
    out = subprocess.check_output([
        'gh', 'pr', 'list', '--repo', repo, '--state', 'open',
        '--json', 'body', '--jq', '.[].body',
    ], text=True)
    return [match.group(1) for match in FIX_PR.finditer(out)]


def finding_issues(rows: list[dict]) -> list[str]:
    """The finding numbers among the open issues, oldest first."""
    findings = [
        row for row in rows
        if any(str(label.get('name') or '').startswith(AUDIT_LABEL)
               for label in row.get('labels') or [])
    ]
    findings.sort(key=lambda row: row.get('createdAt') or '')
    return [str(row['number']) for row in findings]


def open_findings(repo: str) -> list[str]:
    """The findings still open in the repository, oldest first."""
    out = subprocess.check_output([
        'gh', 'issue', 'list', '--repo', repo, '--state', 'open',
        '--limit', '100', '--json', 'number,labels,createdAt',
    ], text=True)
    return finding_issues(json.loads(out or '[]'))


def refusal_reasons(text: str) -> list[str]:
    """The refusal reasons the loop left among the comments."""
    return [match.group(1).strip() for match in REFUSAL.finditer(text)]


def answerable(reasons: list[str]) -> bool:
    """Is there a fix attempt this finding has not had?

    No refusal: nobody tried. One refusal the second attempt can answer: the
    report job asks for the second attempt itself, so one refusal and no
    request means the request failed — the review asks instead. Anything
    else: the loop already had its say.
    """
    if not reasons:
        return True
    # The prefix is `retryable()` in loop-fix.py: the patch broke the suite.
    return len(reasons) == 1 and reasons[0].startswith('the tests fail on the patch')


def issue_refusals(repo: str, issue: str) -> list[str]:
    raw = subprocess.check_output([
        'gh', 'issue', 'view', issue, '--repo', repo,
        '--json', 'comments',
    ], text=True)
    try:
        comments = json.loads(raw or '{}').get('comments') or []
    except ValueError:
        return []
    text = '\n'.join(str(comment.get('body') or '') for comment in comments
                     if isinstance(comment, dict) and trusted_comment(comment))
    return refusal_reasons(text)


def dispatch() -> int:
    """Dispatch the fix half for the review's issues and the ones still waiting."""
    text = REVIEW_FILE.read_text(errors='replace') if REVIEW_FILE.exists() else ''
    answer = last_answer(strip_ansi(text))
    candidates = candidates_from(answer)
    repo = os.environ['REPO']
    ceiling = review_limits()['max_open_prs']
    if ceiling > 0:
        open_prs = set(open_fix_issues(repo))
        room = headroom(ceiling, len(open_prs))
        # A finding whose draft is open is not dispatched: the fix half reads
        # a workflow_dispatch as the operator asking for a replacement, so it
        # would spend a model call rewriting a draft a human is reading.
        candidates = [number for number in candidates if number not in open_prs]
        if len(candidates) > room:
            print(f'::notice::{len(candidates)} findings to fix, {room} under the '
                  f'ceiling of {ceiling}', file=sys.stderr)
        candidates = candidates[:room]
        # The findings that lost the race for the room are not dropped: the
        # next run with room dispatches them, oldest first.
        if len(candidates) < room:
            for number in open_findings(repo):
                if len(candidates) >= room:
                    break
                if number in candidates or number in open_prs:
                    continue
                if answerable(issue_refusals(repo, number)):
                    candidates.append(number)
    NEW_ISSUES_FILE.write_text(''.join(f'{number}\n' for number in candidates))
    for number in candidates:
        print(f'dispatching the fix for #{number}')
        subprocess.run(['gh', 'workflow', 'run', 'ai-issue-fix.yml',
                        '--repo', repo, '-f', f'issue_number={number}'], check=True)
    return 0


# ------------------------------------------------------------------- main

COMMANDS = {
    'model-config': model_config_step,
    'run': run,
    'summarize': summarize,
    'dispatch': dispatch,
}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(f'usage: {Path(argv[0]).name} <{" | ".join(COMMANDS)}>', file=sys.stderr)
        return 2
    return COMMANDS[argv[1]]() or 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
