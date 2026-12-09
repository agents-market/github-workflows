---
name: lazy-init
version: 0.1.0
description: 'Reads a repository and writes .agentsmarket/loop.yaml — the policy the fix loop obeys. Interview asks only what the files cannot answer; apply turns the answers into the file.'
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

## The two modes

One pipeline, two runs, because the caller is an agent and the agent can ask
the owner a question mid-install:

1. **`interview`** — reads the snapshot and returns 0–8 questions. A question
   whose answer is already in the files is not asked. The one setting with no
   safe default is `tests.command`: a wrong command turns the gate into a
   rubber stamp, so an interview that cannot see the tests asks for it.
2. **`apply`** — reads the same snapshot plus the answers and returns the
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

`repo_files` is a curated snapshot, not the repository: the manifests, the
lockfile, the CI workflows, the test config, the README and a few test files.
Ten to twenty small files are enough; a file that does not help answer
"what is the gate and what must a fix follow" is cost without evidence.

## When to use

- Installing the loop into a repository for the first time
- A repository whose settings have drifted from what CI actually runs
- A fork that wants to change the policy without changing the code

## Related

- [`lazy-fix`](../lazy-fix) — the fix stage this policy configures
- [`lazy-review`](https://agentsmarket.world/pipelines/lazy-review) — the audit stage that files the findings
