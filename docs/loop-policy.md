# The loop policy — `.agentsmarket/loop.yaml`

The loop has two workflows and a policy file. The workflows are the machinery;
the policy is what they obey.

Before the file existed, the policy was a page of repository variables in
Settings. Nobody could diff it, a fork did not carry it, and a review of "what
will the bot do in this repository" required opening a browser. The file is
the same values where they can be reviewed.

## Where it sits

```
.agentsmarket/loop.yaml          ← the policy, committed
.github/workflows/
├── lazy-review-daily.yml        ← the audit half: findings → issues
└── ai-issue-fix.yml             ← the fix half:   issue → tested draft PR
```

`ai-issue-fix.yml` reads the file at the start of the fix job. A value in the
file wins over the same setting in a repository variable; a missing file
changes nothing — the old variables still work.

## The schema

```yaml
version: 1

# How far the loop may go without a human.
#   plan     review only; nothing changes code
#   issue    one issue per finding; a human triages
#   patch    one draft pull request per issue (default)
#   merge    mark it ready and enable auto-merge when the repository allows it
#   release  a separate workflow; ai-issue-fix never tags or publishes
autonomy: patch

tests:
  # The gate. A patch is accepted only when this command is red on the old
  # code and green on the patch. No safe default: required.
  command: pnpm -r test
  # Run once before the tests. Empty when nothing is needed.
  setup: pnpm install --frozen-lockfile
  # Where the command runs, relative to the repository root.
  working_directory: .
  # A new test file must match this regex to count as the test of the fix.
  glob: '\.(test|spec)\.'
  # false lets a documentation-only fix through without a test.
  require_test: true
  # How the gate reads a red run on the old code. `assertion` (default)
  # refuses a failure that is only an import, syntax or collection error:
  # the test never ran, so it proves nothing. `exit` trusts the exit code,
  # for a test command that prints nothing; it is weaker.
  failure: assertion

limits:
  # The ceiling on open fix pull requests; 0 = no ceiling. The review half
  # (lazy-review-daily.yml) still reads LAZY_FIX_MAX_OPEN_PRS when it stops
  # filing, so keep the two in step until the review has a policy reader.
  max_open_prs: 3

# What a fix must follow. Written for a model that will edit this code:
# concrete rules, not adjectives.
conventions: |
  TypeScript monorepo (pnpm workspaces); vitest. A fix follows the file it
  edits: same imports, same assertion style, no new dependency.
```

## What it does not hold

- **Secrets.** `MINIMAX_API_KEY` stays in Settings → Secrets. A committed file
  is not the place for a key.
- **Provider and model.** Those are per-install, not per-repository; they stay
  in `LAZY_FIX_PROVIDER` / `LAZY_FIX_MODEL`.
- **Pipeline pins.** `LAZY_FIX_VERSION` stays in the workflow, next to the run
  that uses it.

## Precedence

| Source | Wins over |
|---|---|
| `auto_merge` dispatch input | everything, for that run |
| `.agentsmarket/loop.yaml` | repository variables |
| repository variables (`LAZY_FIX_*`) | workflow defaults |
| workflow defaults | — |

## Writing it

`lazy-init` produces the file in two runs:

```bash
# 1. ask: returns 0–8 questions the snapshot cannot answer
agentsmarket pipeline call lazy-init --local \
  --inputs /tmp/loop-interview.json

# 2. apply: the snapshot plus the answers, returns the policy object
agentsmarket pipeline call lazy-init --local \
  --inputs /tmp/loop-apply.json
```

The caller writes the result to `.agentsmarket/loop.yaml`, commits it, and the
next fix run reads it. The pipeline never touches the repository.

A hand-written file is fine too: the schema above is the whole contract, and a
file that does not parse fails the run with the line that broke instead of
silently falling back to the variables.
