# Install the loop

Two workflows and one policy file. The review files issues; the fix turns one
issue into one **draft** pull request whose test fails before the patch and
passes after it. A human merges.

The ladder, one rung per step:

| Rung | What happens | Who decides |
|---|---|---|
| `plan` | `lazy-review` decides what is wrong and files one issue per finding | the model |
| `issue` | the issue is the unit of work | a human may edit or close it |
| `patch` | a draft pull request whose new test is red before the fix, green after | this workflow |
| `merge` | `autonomy: merge` marks it ready and enables auto-merge — only if the repository allows it | the repository's branch protection |
| `release` | a separate workflow; the loop never tags or publishes | you |

## Before you start

- **A Node repository with a lockfile.** Node 22 + pnpm is what has been run
  end to end. The setup steps are `actions/setup-node` and `corepack`, so a
  Python or Go repository is a change to those steps, not a setting — start
  from a Node one.
- A test command that the fix can run: `pnpm test`, `pytest -q`, `go test ./...`.
  The gate depends on it, so it has to be the command you already trust.
- A provider key. MiniMax (`MINIMAX_API_KEY`) is the reference and the one we run
  end to end. OpenRouter (`OPENROUTER_API_KEY`) is wired for both halves: set
  `LAZY_REVIEW_MODEL=openrouter/<model>`, `LAZY_FIX_PROVIDER=openrouter` and
  `LAZY_FIX_MODEL=<model>`; the same loop then runs on any model it routes.
- Tests that are fast enough to run twice. The gate runs the suite on the patch
  and again on the old code; a 20-minute suite is a 40-minute fix.
- The CLI, for the policy step: `npm i -g @agentsmarket/cli@0.33.0`, then
  `agentsmarket init` once. `init` mints an identity and a key on the machine;
  it holds no money and is only what the CLI uses to install a pipeline.
  The workflows mint their own throwaway identity — you do not copy yours into
  a secret.

## 1. Copy the two workflows

From this repository, verbatim:

```
.github/workflows/lazy-review-daily.yml   ← the audit half
.github/workflows/ai-issue-fix.yml        ← the fix half
.github/workflows/lazy-proof.yml          ← optional: proof check on every PR (no key)
.github/workflows/loop-canary-revert.yml  ← optional: way back for autonomy: canary
```

They pin the CLI and the pipeline versions at the top. Leave the pins; bump
them on purpose.

## 2. Add the key

Settings → Secrets and variables → Actions → New repository secret:
`MINIMAX_API_KEY`.

## 3. Write the policy

`.agentsmarket/loop.yaml` in the repository root. `lazy-init` writes it:

```bash
# Ask: 0–8 questions the files cannot answer. Usually one or two.
agentsmarket pipeline call lazy-init --local --inputs /tmp/loop-interview.json

# Answer, then: the policy and the rationale for each non-obvious value.
agentsmarket pipeline call lazy-init --local --inputs /tmp/loop-apply.json
```

`/tmp/loop-interview.json` is `{mode: "interview", goal: "..."}` — the agent
reads the repository itself, so there is no snapshot to assemble. It runs on
your own agent CLI (the one you already pay for); the marketplace's servers
cannot run it.

Or copy the example in [`loop-policy.md`](loop-policy.md). The file wins over a
repository variable; without the file the same settings come from
`LAZY_FIX_*` variables, exactly as before.

## 4. Run it once by hand

Actions → **Lazy Review (daily)** → Run workflow:

- `dry_run`: `false`
- `scope`: leave empty to review what `LAZY_REVIEW_SCOPE` names (the scheduled
  scope); type `HEAD .` for the whole tree, or `HEAD packages/api`
- `min_severity`: `should_fix`

One issue per finding appears, labelled `agentsmarket-audit`. Then Actions →
**AI Issue Fix** → Run workflow → `issue_number`: one of them.

A draft pull request appears with `Closes #N`. If the patch cannot pass the
gate, the run comments on the issue with the reason and pushes nothing.

## 5. Turn on the schedule

The review is already scheduled at 03:17 UTC. Nothing else to switch on: the
schedule runs with `dry_run: false`, files issues, and each new issue
dispatches the fix by name (a run started by `GITHUB_TOKEN` does not start
another workflow, so the dispatch is explicit).

## What it costs

| Step | Model calls |
|---|---|
| one review | 2 (security audit, style review) |
| one fix attempt | 2 (analyze, propose) — at most 2 attempts |
| one fix review | 2 |

The fix is dispatched for the review's findings first and for the ones that
never got an attempt after them, oldest first. The ceiling
(`limits.max_open_prs`, default 3) stops the queue from growing faster than a
human can read it; a finding whose draft is open is not dispatched again.

## What it will not do

- **Merge without being asked.** `autonomy: patch` is the default; `merge`
  needs the repository to allow auto-merge, and branch protection still decides.
- **Push to a branch a human owns.** The branch is `agentsmarket/fix-<finding>`.
- **Open a pull request when its own review fails to run, or finds what the
  policy blocks.** A crashed review is treated as no review. The review's
  findings are written to the run summary, and by default they do not veto the
  patch — the **test gate** is what proves it. They veto it when
  `review.block_on` in `.agentsmarket/loop.yaml` names a severity, for example
  `block_on: [must_fix]`; the block, the defaults and the receipt fields are in
  `docs/loop-policy.md`.
- **Fix a finding with no test**, unless `tests.require_test: false`.
- **Know why the test passes.** If the new test is green on the old code too,
  the gate refuses with `the test passes on the old code too — it guards
  nothing`. That is the loop working, not a bug: write the assertion the patch
  actually changes.

## When something looks wrong

Read the first line of the fix job:

```
policy: .agentsmarket/loop.yaml — autonomy patch; gate from loop.yaml
```

- `gate from repository variables` — the file was found but has no
  `tests.command`, so a variable decided.
- `policy:` missing — no file at that path; check the checkout's working
  directory.
- A YAML error fails the job with the line that broke. The loop does not run on
  defaults nobody reviewed.
