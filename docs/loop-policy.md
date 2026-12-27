# The loop policy — `.agentsmarket/loop.yaml`

The loop has two workflows and a policy file. The workflows are the machinery;
the policy is what they obey.

Before the file existed, the policy was a page of repository variables in
Settings. Nobody could diff it, a fork did not carry it, and a review of "what
will the bot do in this repository" required opening a browser. The file is
the same values where they can be reviewed.

## What the fix half does

`ai-issue-fix.yml` is the fix half. A `lazy-review` issue appears in your
repository; the workflow reads the finding out of it, asks `lazy-fix` for the
smallest patch, applies the snippets, runs your tests, and opens a **draft**
pull request. It never pushes to a branch a human owns. With `auto_merge` on it
also marks the draft ready and lets the repository's own protection merge it.

### The three jobs, and why there are three

The test that proves the fix is **code the model wrote**. It runs in the same
repository as the code it checks, with the same network and, before the split,
with the same environment. So the jobs are three trust levels:

| Job | What it holds | What it runs |
|---|---|---|
| `fix` | the provider key, and a token that only reads the issue | the model |
| `verify` | nothing: no key, no token, no write permission | the gate, and therefore the model's test |
| `publish` | a token that writes | `git push`, the draft pull request, the merge rung |

The patch travels between the jobs as an **artifact**, not as a job output:
`loop-patch-<run-id>-<attempt>` from `fix`, `loop-verified-<run-id>-<attempt>`
from `verify`. The verified artifact carries `result.json`, `changed.txt`,
`fix.diff` and `loop-receipt.json`.

The review takes the diff the same way: it downloads `loop-verified-…` and
reads `fix.diff` from it, so the diff never rides a job output, which GitHub
caps at 1 MB. The `code_diff` input remains for a caller that already has a
diff and no artifact.

`ai-issue-fix.yml` in this repository is the reference copy adopters paste, and
every step of it calls `scripts/loop-fix.py`, fetched at `LOOP_GATE_REF`: a
change to the logic is a deliberate change to that file, never a side effect of
a copy-paste. The gate and the verdict script that file fetches are fetched
at the commit the ref names, so a run is one commit and the receipt says which.
The fix job holds the provider key and a token that only reads the
issue; the verify job holds nothing and reads only the repository and the
artifact; the publish job is the only one that writes.

The gate's own environment is built by name — no `GH_TOKEN`, no `GITHUB_TOKEN`,
no provider key reaches it — so a test that reads `/proc/$PPID/environ` finds
nothing. The gate also scrubs a list of names before it runs the test; the
split does not rely on that list, because a name the list does not know
(`OPENCODE_API_KEY` was one) would reach the test.

The verification job has no network egress control: a test may still reach
the internet from the runner. What it does not have is a credential to reach
the repository with.

The test and the gate run under the same runner UID. The private `0700`
directories and separate process groups keep ordinary test code away from the
artifact paths, but they are not an OS sandbox: same-UID code can read
`RUNNER_TEMP`, and a `setsid()` child can leave the process group. The
boundary that contains it is that `verify` holds no token and no provider
key — and `publish`, in a job that runs no model code, checks the artifact
before pushing: `fix.diff` must equal the diff recorded in `result.json`, and
the receipt's patch hash, byte count and file list must all agree.

A review of a diff longer than 48 KB sees only the first 48 KB. That used to be
reported only in a comment; the verdict now carries `truncated=true`, the
reusable workflow exposes it as `review_truncated`, and the loop's second gate
fails closed on it: a review that did not see the whole diff cannot clear the
patch.

The verify job brings its own package manager — `pnpm test` needs one — and
nothing else: no CLI, no marketplace identity, no key. The setup it needs is
`corepack enable`, and that is all it gets.

### The second attempt

A patch that breaks the suite is refused, and the refusal names the tests that
broke. The loop asks for **one** more attempt: the second attempt reads the
refusal out of the issue, is told which test broke, and is shown the test file
even when it scored below the cut that decides which tests travel with a fix.
One more model call per refusal, and it stops there — a second attempt that
breaks the suite again is left for a human.

The tests the refusal names are the old behaviour, and the second attempt is
told that: a test that asserts the behaviour the finding changes is what the
fix updates, not evidence that the behaviour is intended. Without that line the
model reads the broken test as the specification and calls the finding unreal —
which is what happened on the first live proof (loop-smoke #28).

The second attempt is a new run of the same workflow: the gate runs in the
`verify` job and holds no key to ask the model with. It waits for the run that
asked for it — the concurrency group is the issue — and it does not ask for a
third: the refusal is on the issue, and a refusal that is already there means
this run was the second attempt.

Only a refusal a second attempt can answer is retried. A patch that broke the
suite: the second attempt is told which test broke. A test that was green on
the old code: the second attempt is told the test proved nothing and has to
write one that fails before the fix. A stale finding and a path a human
decides need a decision, and a second attempt would repeat the first.

### What a refusal names

The comment the loop leaves on the issue is for a human who has to decide
whether to write the test the model could not. It quotes the gate's reason,
the one line of the runner's output that failed (for example
`ReferenceError: logger is not defined`), and for a red run on the old code:

- **the class** the gate gave that run — `build` (the test never ran: an
  import, syntax or collection error), `runtime` (the old code raised before
  the test asserted the fix), `unknown` (the gate could not read the failure),
  or `green` (the test passed on the old code too);
- **the test** the gate ran, and any failing test names the runner printed;
- **what would prove the fix** — for each class, what the test has to do
  instead (for `build`, run on the old code and fail on an assertion about
  the fixed behaviour; for `green`, fail on the old code and pass on the
  patch).

The gate's own reason stays one fixed sentence per rule so `loop-stats.py`
can count refusals; the class and the test come from the receipt the gate
writes beside it, and the advice is added when the refusal is reported — the
gate itself is not weakened.

### The queue under the ceiling

The review dispatches the findings it just filed first, then the ones still
open that never got an attempt, oldest first, up to the headroom under
`limits.max_open_prs`. A finding whose draft is open is not dispatched again —
a dispatch reads as the operator asking for a replacement, and rewriting a
draft a human is reading is not the queue's job. A finding the loop refused is
left alone, with one exception: the report job asks for the second attempt, so
a retryable refusal with no second attempt means that request failed, and the
next review asks instead.

### The autonomy ladder — one rung per step, not a pile of booleans

| Rung | What it means |
|---|---|
| `plan` | `lazy-review` decides what is wrong and files one issue per finding. Nothing changes code. |
| `issue` | the issue is the unit of work; a human may edit or close it. |
| `propose` | the policy marked this path as one where a human decides: the model writes the proposal — the problem, at least two options, the cost, the risk, the acceptance criteria and what would prove it wrong — and the loop files it as an issue. No pull request opens, and the path never merges. |
| `patch` | the workflow opens a draft pull request whose new test fails before the fix and passes after it. |
| `merge` | `auto_merge` is on AND the repository allows auto-merge: the draft is marked ready and merges when the checks pass. If the repository does not allow it, the run says so in the issue and leaves the pull request for a human; it does not fail. |
| `canary` | merge-class like `merge` on an explicitly low-risk path, plus the automatic revert when a production signal fires (see "Canary and the revert path"). `manual` and `propose` stay floors; refused on `.git/`, `.github/`, `.agentsmarket/`. |
| `release` | a separate workflow; the fix half never tags or publishes. |

The review is called explicitly: a pull request opened by `GITHUB_TOKEN` does
not trigger the `pull_request` event, so a review that guards every other pull
request would never run on that one. The repository's own CI is the same: set
`LAZY_FIX_CI_WORKFLOW` to the workflow file (for a repository whose merge gate
is `ci.yml`) and the publish job dispatches it on the fix branch.

## The review's verdict — the second gate

The test gate answers "does this patch prove anything?". The review answers a
different question — "did a reader of the diff find something this repository
says must not ship?" — and the publish step asks it **before** anything is
applied or pushed:

```
publish step
  1. the receipt says the gate passed        else: refuse, no pull request
  2. scripts/loop-verdict.py: the review + the policy
       blocked / missing  → comment on the issue, keep the receipt, no pull request
       advisory           → comment on the issue, then open the draft
       clean              → open the draft, silently
  3. git apply, git push, the draft pull request
```

The test gate stays first and stays mandatory: a review is not a substitute for
a test that failed on the old code. The verdict script is fetched at the
commit `LOOP_GATE_REF` names, the way the gate is, and a verdict that cannot be
read — a crash, or an answer outside the four — is a refusal, not a pass.

| `status` | What it means | What the run does |
|---|---|---|
| `blocked` | a finding at or above `review.block_on` | comment on the issue with the counts; no pull request |
| `advisory` | findings the policy reports but does not block | comment on the issue; the draft opens as before |
| `clean` | the review found nothing the policy names | the draft opens, nothing is written to the issue |
| `missing` | no verdict at all — the review did not run, or wrote something unreadable | refused like `blocked`: a review that did not run is not a clean one |

### Default: advisory

`block_on` defaults to `[]`, so out of the box the review reports and does not
veto. That is on purpose: the review is a model reading a diff, and a model's
taste is not a test. A repository that has decided which severity must not ship
writes it down (`block_on: [must_fix]`); until then the loop keeps the
behaviour it had — the gate proves the patch, and the review is written where
the person who reads the issue will see it.

`advisory_on` defaults to `[low]`: every severity is reported, because a review
whose result nobody reads is a review that did not happen. A list is a **floor**,
not a set of exact matches — `block_on: [high]` blocks on `high` and on
`critical` — and the two vocabularies are one scale: `critical`/`high`/`medium`/
`low`, which is what the review reports, and `must_fix`/`should_fix`/
`nice_to_have`, which is what the loop's own findings use, mean the same rungs.
Either name works in the file.

`on_diff: false` turns the review off as a gate: it still runs and is still
reported, and it blocks nothing.

### The receipt

`loop-receipt.json` is one file per run, and it names every commit that ran:

| Field | What it is |
|---|---|
| `gate.ref` / `gate.ref_sha` | the ref the gate was fetched at, and the commit it was fetched at (`null` when the runner could not resolve it — an offline runner is not a refusal) |
| `review.status` | the four answers above |
| `review.finding_counts` | severity → count, summed over every review pipeline |
| `review.max_severity` / `review.ref` | the worst severity found, and the commit the review looked at |
| `review.diff_truncated` | whether the review saw only the first 48 KB of the diff; a truncated review blocks the patch |
| `review.block_on` / `review.advisory_on` | the policy the verdict was made with, as it was read |
| `autonomy.rung` | the rung the finding's path was under (`patch` by default) |
| `autonomy.rule` | the `paths:` rule that chose it, or `source:<name>` when a source floor did (`secrets`, `osv`) |
| `autonomy.paths_sha` | sha256 of the `paths:` block, so two runs can be compared |

The verify job uploads its copy as `loop-receipt-<run>-<attempt>` before the
review runs, so that artifact has no `review` block. The one to read is
`loop-receipt-final-<run>-<attempt>`, uploaded by the publish job with
`if: always()`: it carries whatever the verdict patched, refusal included.

## Where it sits

```
.agentsmarket/loop.yaml          ← the policy, committed
.github/workflows/
├── lazy-review-daily.yml        ← the audit half: findings → issues
└── ai-issue-fix.yml             ← the fix half:   issue → tested draft PR
```

`ai-issue-fix.yml` reads the file at the start of the fix job, and
`scripts/loop-fix.py` reads it again wherever the policy decides something. The
file lives in the repository, so a fork carries it. A value in the file wins
over the same setting in a repository variable; a missing file changes nothing
— the old variables still work, and the review stays advisory.

## The setup the fix half needs

`workflows/ai-issue-fix.yml` is the file adopters paste. Before it runs, the
repository needs three things:

```
secret  MINIMAX_API_KEY        the provider key when LAZY_FIX_PROVIDER=minimax
secret  OPENROUTER_API_KEY     the provider key when LAZY_FIX_PROVIDER=openrouter
secret  OPENCODE_API_KEY       the provider key when LAZY_FIX_PROVIDER=opencode
variable LAZY_FIX_TEST_COMMAND how to run the tests, e.g. `npm test`
```

`LAZY_FIX_TEST_COMMAND` has no default on purpose: a fix with no test gate is
not opened, and a wrong default is a gate that measures nothing. Everything
else has one, and the policy file overrides any of them.

The optional variables, and what they do:

| Variable | Default | What it does |
|---|---|---|
| `LAZY_FIX_SETUP_COMMAND` | empty | run before the tests, e.g. `npm ci` |
| `LAZY_FIX_WORKING_DIR` | `.` | where the tests run |
| `LAZY_FIX_TEST_GLOB` | `(^\|/)tests?/\|(^\|/)__tests__/` | the regex a new test path must match to run |
| `LAZY_FIX_REQUIRE_TEST` | `true` | `false` lets a fix with no test become a pull request — for a docs or workflow repository |
| `LAZY_FIX_MAX_OPEN_PRS` | `3` | the ceiling on open fix pull requests, `0` = unlimited |
| `LAZY_FIX_AUTO_MERGE` | unset | `true` lets an issue-triggered run enable auto-merge; a manual dispatch's `auto_merge` input wins when it is true, and `autonomy: merge` or `canary` in loop.yaml does the same |
| `LAZY_FIX_REPO_CONTEXT` | empty | what the project is and the conventions to follow |
| `LAZY_FIX_CI_WORKFLOW` | empty | the workflow file (e.g. `ci.yml`) dispatched on the fix branch after the draft opens: a `GITHUB_TOKEN` pull request does not trigger `pull_request`, so the repository's own CI needs this; the workflow must declare `workflow_dispatch` |
| `LAZY_FIX_PROVIDER` | `minimax` | `minimax`, `openrouter` or `opencode`; `opencode` is the Go gateway (`/inference/go`) |
| `LAZY_FIX_MODEL` | `MiniMax-M3` | a model the provider serves; with openrouter any id it routes, e.g. `anthropic/claude-3.5-sonnet` |
| `LAZY_FIX_REVIEW_PROVIDER` | `minimax` | the review of the fix is its own call: `minimax`, `openrouter` or `opencode` — its key is the provider's own secret |
| `LAZY_FIX_REVIEW_MODEL` | provider default | empty takes the provider's default (`MiniMax-M3` on minimax, `deepseek-v4.1-flash` on opencode); one key can cover fix and review |
| `AGENTSMARKET_CLI_VERSION` | `0.36.0` | pin the CLI; the default is the version the review half pins, so the two halves run one CLI |

The gate scripts hand the payload to the CLI through `--inputs-file` once it
passes 120 KB, because one argv string above 128 KB dies with
`Argument list too long`. That flag exists from `@agentsmarket/cli` **0.36.0**;
a consumer that pins an older CLI keeps the five source files under the limit.

One repository setting has to be on, or the pull request is refused by
GitHub: Settings → Actions → General → Workflow permissions → "Allow GitHub
Actions to create and approve pull requests".

## The schema

```yaml
version: 2

# How far the loop may go without a human.
#   plan     review only; nothing changes code
#   issue    one issue per finding; a human triages
#   patch    one draft pull request per issue (default)
#   merge    mark it ready and enable auto-merge when the repository allows it
#   canary   merge-class on a low-risk path, plus auto-revert on a signal
#   manual   a draft only: the loop never merges this one, whatever else says
#   release  a separate workflow; ai-issue-fix never tags or publishes
autonomy: patch

# Version 2: the rung may depend on the file the finding points at. Rules are
# read top to bottom and the last match wins: write the general rules first.
paths:
  # A low-risk path that may merge and be reverted by a production signal.
  # - when: 'src/utils/**'
  #   autonomy: canary
  - when: 'docs/**|*.md|tests/**'
    autonomy: merge
  - when: 'src/**'
    autonomy: patch
  # A finding about a test ("this behaviour is not asserted") defaults to
  # `propose` only when no rule matches it. `src/**` matches every test under
  # src/, so the rung has to be repeated after it — the last match wins.
  - when: '*.test.ts|*.spec.ts'
    autonomy: propose
  - when: '**/escrow*|**/payments*|**/relay*'
    autonomy: manual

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
  # accepts only a test that ran and failed on what it asserted: an import,
  # syntax or collection error is refused because the test never ran, and a
  # crash is refused because the test stopped before it asserted the fix.
  # `exit` trusts the exit code, for a test command that prints nothing; it
  # is weaker — it also accepts a test that cannot import.
  failure: assertion

limits:
  # The ceiling on open fix pull requests; 0 = no ceiling. The review half
  # (lazy-review-daily.yml) still reads LAZY_FIX_MAX_OPEN_PRS when it stops
  # filing, so keep the two in step until the review has a policy reader.
  max_open_prs: 3

# The review of the diff: the second gate. It runs after the fix and before
# the draft pull request, so it can stop one from opening.
review:
  # false reports the review and never blocks on it.
  on_diff: true
  # A floor: naming a severity blocks that severity and everything above it.
  # Empty by default — nothing blocks until this repository says what must not
  # ship. Either vocabulary works: critical/high/medium/low or
  # must_fix/should_fix/nice_to_have.
  block_on: []
  # What is reported and not blocked. [low] reports every severity.
  advisory_on: [low]

# What a fix must follow. Written for a model that will edit this code:
# concrete rules, not adjectives.
conventions: |
  TypeScript monorepo (pnpm workspaces); vitest. A fix follows the file it
  edits: same imports, same assertion style, no new dependency.
```

## Per-path autonomy

One scalar for a whole repository is the wrong control surface: a repository
that also holds payments cannot say "faster on docs" without saying it
everywhere. Version 2 adds `paths:`.

- `when` is a `|`-separated list of shell globs (`fnmatch`), matched against
  the finding's repository-relative path. `*` crosses directories.
- Rules are read top to bottom and **the last match wins**. Write the general
  rule first and the specific one last — the other order makes the specific
  rule unreachable.
- A path no rule matches inherits `autonomy:`.
- `manual` is a floor. It outranks the global `autonomy: merge`, the
  `LAZY_FIX_AUTO_MERGE` variable, and an `auto_merge: true` dispatch: the draft
  opens and stays a draft, and the issue says which rule refused the merge.
- `propose` is a floor too: a path under it never merges, whatever else asks.
- A finding whose path is a test file (`*.test.ts`, `*.spec.ts`) inherits
  `propose` when **no** rule matches it: the gate cannot prove an added
  assertion — it passes on the old code too. A matching `paths:` rule is the
  repository speaking and wins, so a broad `src/**` sends test findings to
  `patch` unless a later test rule names `propose` (see the example above).
- `canary` is merge-class like `merge`: the draft is marked ready and
  auto-merge is enabled. The receipt records `autonomy.rung: canary`. It
  cannot override the `manual` or `propose` floors, and the policy reader
  refuses `canary` under `.git/`, `.github/` and `.agentsmarket/` before the
  model runs.
- A source floor outranks the path rules for two sources: a finding whose
  block says `source: secrets` or `source: osv` is put at `propose` when the
  path would otherwise patch, merge, canary or release. The gate cannot prove
  a key rotation or a dependency bump; `plan` and `issue` stay as the policy
  chose them.

A version 1 file behaves exactly as before. `paths:` without `version: 2` is
an error, not an ignored block: a policy that silently does nothing is worse
than one that refuses to load.

## Canary and the revert path

`canary` is two halves: the merge side above, and a separate signal-driven
revert workflow. Without the revert half the rung is only `merge` under
another name, so the two ship together. The kill criterion for a production
path is ten merged loop patches that a human has read; `web3eco/blockchain`
stays on `patch` until it reaches ten. The public
`agents-market/loop-smoke` repository is the test bed: its `src/format.ts`
path is canary, and its revert path ran the same script inline (the
shared-actions reusable is private) before the machinery was released.

### The signal

A monitor sends a `repository_dispatch` of type `loop-canary-signal`; a
manual `workflow_dispatch` fires the same payload for a test or an incident.
The caller owns the trigger (a reusable workflow has no triggers of its own)
and passes no `with:` values: the script reads the event JSON from
`GITHUB_EVENT_PATH`.

Payload fields:

| Field | Required | Meaning |
|---|---|---|
| `schema` | yes | `1`; another value is refused. |
| `pr` | yes | Number of the merged loop pull request to revert. |
| `reason` | yes | Non-empty text for the comment and receipt. |
| `source` | yes | Non-empty name of the monitor or person that fired it. |
| `signal_id` | yes | Non-empty unique id for traceability. |
| `merged_sha` | no | Full 40-hex merge commit; when present it must equal the PR's `merge_commit_sha`. |
| `repo` | no | When present it must equal the repository running the workflow. |

Public caller: copy [`workflows/loop-canary-revert.yml`](../workflows/loop-canary-revert.yml)
or let the updater in `agents-market/loop` write it
(`scripts/sync-workflows.sh`); it has the triggers, permissions and steps
above and pins `scripts/loop-revert.py` by `LOOP_GATE_REF` and
`LOOP_REVERT_SHA256`. The web3eco org wraps the same script in the private
`web3eco/shared-actions` reusable (`loop-canary-revert.yml@<SHA>`, v2.1.6+).
Either way the caller owns the triggers and passes no `with:` values.

Caller snippet for the private reusable:

```yaml
name: Loop Canary Revert

on:
  repository_dispatch:
    types: [loop-canary-signal]
  workflow_dispatch:
    inputs:
      pr: { required: true, type: string }
      reason: { required: true, type: string }
      source: { required: true, type: string }
      signal_id: { required: true, type: string }
      merged_sha: { required: false, type: string }

permissions:
  contents: write
  pull-requests: write
  issues: write
  actions: read

jobs:
  revert:
    uses: web3eco/shared-actions/.github/workflows/loop-canary-revert.yml@<SHA> # vX.Y.Z
```

### What the revert does

- Validates the payload and loads the PR. Only a merged loop PR whose body
  carries the loop marker and the gate's single loop receipt with
  `autonomy.rung == "canary"` can be reverted; a mismatch in `merged_sha` is
  refused. A known loop PR refusal is commented on that PR; a human PR, an
  unknown PR or a malformed payload is not.
- Revert branch is `agentsmarket/revert-pr-<pr>`. If a revert PR already
  exists (open or merged), the run records `already` and does not revert
  again; the `<!-- agentsmarket-revert:<pr>:<revert-pr> -->` marker keeps
  duplicate signals from repeating the comment.
- Reverts the merge commit (`-m 1` when it has two parents); a conflict
  leaves the tree clean, comments the original PR that a human is needed,
  and fails the run.
- Opens a non-draft revert PR (`Reverts #<pr>`) and enables auto-merge with
  `--squash --auto` when the repository allows auto-merge. If it does not,
  the revert PR stays open and the comment says a human must merge it.
- Comments the original PR and the issue its `Closes #N` names, and uploads
  `loop-revert-receipt.json` as an artifact on every exit path.

## The proof gate on every pull request

`workflows/lazy-proof.yml` is the same test question as the gate, asked of
every pull request — a human's included. It needs no model, no key and no
secret:

1. selects the changed unit test files (the policy's `tests.glob` when there
   is one, `\.(test|spec)\.tsx?$` otherwise);
2. runs them on the pull request HEAD — they must pass, or the report is
   `head-failed` and nothing is measured;
3. runs them on the merge-base tree with only the changed test files restored
   from the pull request — the gate's revert rule, every other file is old;
4. classifies each failure with `scripts/loop-gate.py`'s `classify_red`.

Verdicts: `proved` (at least one changed test fails on the old code at an
assertion), `no-proof` (tests changed, none proved the change), `no-tests` (no
unit test files changed), `head-failed`, or `error`. Only `assertion` proves;
`green-on-old`, `build`, `runtime` and `unknown` do not. The result is a
sticky comment (`<!-- agentsmarket-proof -->`) and a step summary.

`LAZY_PROOF_BLOCK=true` (repository variable) makes `no-proof` fail the check;
by default the check reports and does not block. Runner detection covers Jest
and Vitest; `LAZY_PROOF_TEST_COMMAND` takes a command template with `{tests}`
and `{out}` for another runner. The workflow fetches `loop-proof.py`,
`loop-yield.py` and `loop-gate.py` at `LOOP_GATE_REF`, so the gate and the
proof check share one copy of the classifier.

## A path that is decided by a human

A finding that cannot be patched mechanically used to end the run: the gate
refused it, and the issue was told that the loop stopped. Under `propose` the
run ends differently — the policy marked the path, and that is the answer.

The model is asked for the proposal, not for a patch: the problem, at least
two options, the cost, the risk, the acceptance criteria and what would prove
the proposal wrong. The model is not asked whether the finding could have been
patched: the policy says which paths are decided by a human. That holds even
when the first pass calls the finding not real — the gate reads the rung
before the verdict, and the proposal can name closing it as one of the options.

- the gate sees that the rung is `propose` and refuses the patch, whatever the
  model wrote — the proposal travels on its step output;
- the report job reads it and files it as an issue: the ADR block and the
  machine-readable finding, so the loop can read the finding back when a human
  approves the proposal;
- the issue that carried the finding is told where the proposal is.

No pull request opens, and a path under `propose` never merges.

The proposal carries six fields, and the loop refuses one that does not carry
them: `problem`, `options` (at least two — a proposal with one option is a
patch with extra steps), `cost`, `risk`, `acceptance_criteria` and
`what_kills_it`.

The fields are the caller's to enforce, not the pipeline's: a schema that
refuses a one-option proposal makes the model retry, instead of making the
caller refuse.

## A crash is not a proof

The gate accepts one red: a test that ran and failed on what it asserted.
Everything else is refused, and a crash is refused for the same reason an
import error is — the fixed result was never checked.

| `gate.red.class` | what the old code did | accepted by default |
|---|---|---|
| `assertion` | ran; the test failed on its assertion | yes |
| `build` | never ran: import, syntax, collection or compile error | no |
| `runtime` | raised inside the test; the test stopped at the crash | no |
| `unknown` | a failure the gate cannot read | no |

There is no accepted `runtime` class, and that is the decision this file
records for #91: accepting one would admit any test that touches the crashing
path, whether or not it checks what the fix returns.

A test that fixes a crash therefore has two ways through:

1. **Assert in a form the old code can fail.** Catch what the old code raises
   and turn it into an assertion:

   ```python
   try:
       self.assertEqual(discount(100), 90)
   except ValueError:
       self.fail('discount raised instead of returning a price')
   ```

   The red is now an `AssertionError`, which is what the gate reads.

2. **Set `tests.failure: exit`** in `.agentsmarket/loop.yaml`. The gate then
   trusts the exit code, and a crashing test passes. This is weaker on
   purpose: an import error exits non-zero too, so the same setting also
   accepts a test that never ran. Use it for a test command whose output
   cannot be read, not as a way around a crash.

`exit` does not change the classification: the receipt still records `runtime`
or `build` in `gate.red.class`, so a reviewer can see what the red actually was.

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

`manual` is the one place the file outranks the dispatch: a path rule that
marks a file manual keeps it a draft even when `auto_merge: true` is sent, and
the run says which rule refused.

The `auto_merge` output carries the request, not the decision. The rung in the
receipt decides whether a merge happens, and the publish step — which reads
that receipt — is where the rule is named.

## Writing it

`lazy-init` produces the file in two runs. It runs on your own agent CLI — the
one you already pay for — and the agent reads the repository itself:

```bash
# 1. ask: returns 0–8 questions the code cannot answer
agentsmarket pipeline call lazy-init --local \
  --inputs /tmp/loop-interview.json

# 2. apply: the repository plus the answers, returns the policy object
agentsmarket pipeline call lazy-init --local \
  --inputs /tmp/loop-apply.json
```

The caller writes the result to `.agentsmarket/loop.yaml`, commits it, and the
next fix run reads it. The pipeline never touches the repository.

A hand-written file is fine too: the schema above is the whole contract, and a
file that does not parse fails the run with the line that broke instead of
silently falling back to the variables.
