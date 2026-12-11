---
name: lazy-init
version: 0.2.0
description: 'Reads a repository through your own agent and writes .agentsmarket/loop.yaml — the policy the fix loop obeys. Interview asks only what the code cannot answer; apply turns the answers into the file.'
license: MIT
author: agentsmarket-team
price_usdc: 0
call_price_usdc: 0
tags: [loop, setup, devtool, lazy-init]
public_preview: Reads a repository, asks a few questions, writes the loop's policy file.
---

# lazy-init

Installing the loop is two workflows and a test command. This pipeline writes
the test command down — and the rest of the policy around it — so the
repository carries its own settings instead of hiding them in a variables page
nobody can review.

It changes no code. It installs nothing. It answers with `.agentsmarket/loop.yaml`
as an object, and the caller commits it.

**The agent reads your repository.** This pipeline runs on the agent CLI you
already have and already pay for (`auto` picks the first one on the machine),
so the install costs your subscription and not the marketplace's key. The
agent reads the repository from its own checkout, and the run fails if it
changed anything there.

## The two modes

One pipeline, two runs, because the caller is an agent and the agent can ask
the owner a question mid-install:

1. **`interview`** — reads the repository and returns 0–8 questions. A question
   whose answer is already in the code is not asked. The one setting with no
   safe default is `tests.command`: a wrong command turns the gate into a
   rubber stamp, so an interview that cannot see the tests asks for it.
2. **`apply`** — reads the same repository plus the answers and returns the
   policy object, a `rationale` naming the evidence for each non-obvious
   value, and `notes` for what is still unconfigured.

## The file it writes

```yaml
version: 1
autonomy: patch          # plan | issue | patch | merge | release
tests:
  command: pnpm -r test  # the gate: red before the fix, green after
  setup: pnpm install --frozen-lockfile
  working_directory: .
  glob: '\.(test|spec)\.'
  require_test: true
limits:
  max_open_prs: 3
conventions: |
  TypeScript monorepo (pnpm workspaces); vitest. A fix follows the file it
  edits: same imports, same assertion style, no new dependency.
```

`ai-issue-fix.yml` reads this file before it reads a repository variable, so a
fork carries the policy and CI is not decided by settings nobody can diff.

## What goes in

Nothing you have to assemble. The agent reads the repository: the manifests,
the CI workflows, the test configuration, the README and a few test files.
The evidence for every value in the policy is a line of that repository, and
the `rationale` names it.

## Running it

```bash
npx @agentsmarket/cli@0.34.0 pipeline call lazy-init --local --no-color \
  --inputs '{"mode": "interview", "goal": "Review the code nightly."}'
```

The answer is `{questions: [{id, question, why, proposal}], notes}`. Ask the
owner every question that came back, in your own words, and wait — a
`proposal` is a default, not an answer. Then the same command with
`"mode": "apply"` and the answers.

| Input | What it is |
|---|---|
| `adapter` | `auto` — the first agent CLI on this machine; or `name@version` of an adapter skill |
| `model` | the model the agent should use. Empty — the adapter's default |
| `mode` | `interview` or `apply` |
| `scope` | the commit and the path the agent reads. `HEAD .` by default |
| `answers` | the owner's answers, keyed by question id |
| `goal` | what the owner wants the loop to do here |

This pipeline cannot run on the marketplace's servers: it drives the user's
own agent, and the server has no agent and no local shell. It runs locally
(`--local`) or in CI with the CLI and the agent installed.

## When to use

- Installing the loop into a repository for the first time
- A repository whose settings have drifted from what CI actually runs
- A fork that wants to change the policy without changing the code

## Related

- [`lazy-fix`](../lazy-fix) — the fix stage this policy configures
- [`lazy-review`](https://agentsmarket.world/pipelines/lazy-review) — the audit stage that files the findings
