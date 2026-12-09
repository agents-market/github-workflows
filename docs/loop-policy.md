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
| `publish` | a token that writes | the review gate's decision, `git push`, the draft pull request, the merge rung |

The patch travels between the jobs as an **artifact**, not as a job output:
`loop-patch-<run-id>-<attempt>` from `fix`, `loop-verified-<run-id>-<attempt>`
from `verify`. The verified artifact carries `result.json`, `changed.txt`,
`fix.diff` and `loop-receipt.json`.

The review takes the diff the same way: it downloads `loop-verified-…` and
reads `fix.diff` from it, so the diff never rides a job output, which GitHub
caps at 1 MB. The `code_diff` input remains for a caller that already has a
diff and no artifact.

The gate's own environment is built by name — no `GH_TOKEN`, no `GITHUB_TOKEN`,
no provider key reaches it — so a test that reads `/proc/$PPID/environ` finds
nothing. The gate also scrubs a list of names before it runs the test; the
split does not rely on that list, because a name the list does not know
(`OPENCODE_API_KEY` was one) would reach the test.

The verification job has no network egress control: a test may still reach
the internet from the runner. What it does not have is a credential to reach
the repository with.

The verify job brings its own package manager — `pnpm test` needs one — and
nothing else: no CLI, no marketplace identity, no key. The setup it needs is
`corepack enable`, and that is all it gets.

### The autonomy ladder — one rung per step, not a pile of booleans

| Rung | What it means |
|---|---|
| `plan` | `lazy-review` decides what is wrong and files one issue per finding. Nothing changes code. |
| `issue` | the issue is the unit of work; a human may edit or close it. |
| `patch` | the workflow opens a draft pull request whose new test fails before the fix and passes after it. |
| `merge` | `auto_merge` is on AND the repository allows auto-merge: the draft is marked ready and merges when the checks pass. If the repository does not allow it, the run says so in the issue and leaves the pull request for a human; it does not fail. |
| `release` | a separate workflow; the fix half never tags or publishes. |

The review is called explicitly: a pull request opened by `GITHUB_TOKEN` does
not trigger the `pull_request` event, so a review that guards every other pull
request would never run on that one.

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
| `LAZY_FIX_AUTO_MERGE` | unset | `true` lets an issue-triggered run enable auto-merge; a manual dispatch's `auto_merge` input wins when it is true, and `autonomy: merge` in loop.yaml does the same |
| `LAZY_FIX_REPO_CONTEXT` | empty | what the project is and the conventions to follow |
| `LAZY_FIX_PROVIDER` | `minimax` | `minimax`, `openrouter` or `opencode`; `opencode` is the Go gateway (`/inference/go`) |
| `LAZY_FIX_MODEL` | `MiniMax-M3` | a model the provider serves; with openrouter any id it routes, e.g. `anthropic/claude-3.5-sonnet` |
| `AGENTSMARKET_CLI_VERSION` | `0.34.0` | pin the CLI; the default is the version the review half pins, so the two halves run one CLI |

One repository setting has to be on, or the pull request is refused by
GitHub: Settings → Actions → General → Workflow permissions → "Allow GitHub
Actions to create and approve pull requests".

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

# The review gate: what the AI review found in the diff, and what the
# repository says about it.
review:
  # false → the review never blocks a patch, it only reports. Default true.
  on_diff: true
  # The severities that stop the patch. A list is a floor, the way `fail_on`
  # is: `high` blocks on a high finding and on a critical one. Empty (the
  # default) blocks nothing — the first version of this gate is advisory.
  block_on: []
  # The severities that are reported without blocking. The default is the
  # lowest one, because a review whose result nobody reads is a review that
  # did not happen.
  advisory_on: [low]

# What a fix must follow. Written for a model that will edit this code:
# concrete rules, not adjectives.
conventions: |
  TypeScript monorepo (pnpm workspaces); vitest. A fix follows the file it
  edits: same imports, same assertion style, no new dependency.
```

## Two gates, not one

The loop checks a patch twice, and the two checks answer different questions.

**The test gate** asks *does this patch prove anything?* A patch is accepted
only when its new test is red on the old code and green on the patch. It sees
one dimension: behaviour. It cannot see data loss, an auth mistake, an SSRF, a
secret in a log — that is what the review is for.

**The review gate** asks *did the review find something that must not ship?*
The review runs on the diff and reports what it found; the policy says which of
those stop the patch and which are only reported.

| verdict | what it means | what happens |
|---|---|---|
| `blocked` | a finding at or above `review.block_on` | no pull request is opened |
| `advisory` | findings that do not block | the patch opens; the findings are written on the issue |
| `clean` | the review found nothing the policy names | the patch opens |
| `missing` | the review produced no verdict at all | no pull request is opened; the issue says the review did not complete |

`missing` is not `clean`. A review that did not complete is a review nobody
read, and the two must not look the same — not in the receipt, and not in what
the patch is allowed to do.

The severities the review reports are `critical`, `high`, `medium`, `low`. The
loop's own findings use `must_fix`, `should_fix`, `nice_to_have`. They are one
scale: a policy may name either, and `must_fix` means what `critical` means.

Nothing blocks until a repository says what should. The first version of this
gate is advisory on purpose: a gate that blocks on a finding nobody has judged
yet is a gate that blocks on noise. Measure the first twenty drafts, and harden
it only when the false-positive rate is known.

The decision is `scripts/loop-verdict.py`, fetched at the same commit as the
gate. It is the one part of the loop a model cannot talk its way past: the
policy is a file a human wrote, and the counts are counted by code from the
array the review produced. The decision is made in the `publish` job, before
anything is pushed: a refused patch leaves no branch behind.

## The receipt

One JSON file per run, uploaded as an artifact. It is the only record of what
the loop produced, so it answers two questions: what did the loop do, and who
decided.

```json
{
  "schema": 1,
  "gate":     { "result": "pass", "reason": null,
                "red": { "exit": 1, "class": "assertion" },
                "green": { "exit": 0 },
                "ref": "latest", "ref_sha": "…" },
  "review":   { "status": "clean", "finding_counts": { "critical": 0 },
                "max_severity": null, "ref": "…",
                "block_on": [], "advisory_on": ["low"], "pipelines": [] }
}
```

Two of these fields are the point of the whole thing:

- **`gate.ref_sha`** is the commit the scripts were fetched from. A tag that
  moves is not a version: a receipt that names a tag says which name the gate
  had, not which gate ran. `LOOP_GATE_REF` may name a tag; the commit behind
  it is resolved before the gate is fetched, and that commit is what the
  receipt names.
- **`review`** is what the review said about the same patch: the counts by
  severity, the commit it ran against, the policy that was applied, and the
  verdict. `review.status` is `missing` when the review produced no verdict at
  all — which is not the same as `clean`.

The gate writes what it judged; the review's half writes what the review said.
One file, so one record answers both.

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
- **The scripts' ref.** `LOOP_GATE_REF` stays in the workflow, next to the run
  that fetches it: the scripts are code, and the commit they came from is what
  the receipt names.

## Precedence

| Source | Wins over |
|---|---|
| `auto_merge` dispatch input | everything, for that run |
| `.agentsmarket/loop.yaml` | repository variables |
| repository variables (`LAZY_FIX_*`) | workflow defaults |
| workflow defaults | — |

The `review:` block has no variable counterpart: what blocks a patch is the
repository's own decision, and a decision that lives in a settings page nobody
can diff is a decision nobody reviews.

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
