# The canary rung — design

**Status:** design, not built. **Written:** 2026-12-14.
**Issue:** `agents-market/loop#6` — Add propose and canary rungs; make autonomy per-path.

## Intent

`autonomy: canary` is a merge rung with an automatic way back. On an
explicitly low-risk path the loop may mark its draft ready and let the
repository's own protection merge it, and a production signal — an error
rate, an alarm, a RUM regression — starts an automatic revert of that merge.
The rollback path itself has to be proven before anyone relies on it.

A canary that merges but cannot revert is just `merge` under another name,
so the two halves ship together: the policy and merge side, and the
signal-to-revert side.

### Decisions from the owner (2026-12-14)

- **Kill criterion, strict on the target path.** Blockchain waits for ten
  merged loop patches on blockchain (currently four: #185, #195, #205, #211).
  The total of ten human-read patches across repositories, plus the
  deliberate revert of `loop-smoke` #58 in #59, is enough to enable the
  machinery on `loop-smoke`, which is the test bed.
- **Signal transport:** `repository_dispatch` of type `loop-canary-signal`,
  plus `workflow_dispatch` for a manual or test firing. The workflow does not
  depend on which monitor sends the dispatch.
- **Revert mechanics:** a revert pull request with auto-merge enabled. A
  conflict or a blocked auto-merge leaves the pull request for a human.
  No direct push to the default branch.
- **Policy rung:** `canary` leaves `RESERVED_RUNGS`, is merge-class like
  `merge`, and cannot override the `manual` or `propose` floors. A finding
  under `.github/**` or `.agentsmarket/**` is refused as `canary`.

## Goals and non-goals

Goals:

- A v2 `loop.yaml` may name `autonomy: canary` globally or on a path rule;
  the publish job merges it the way the `merge` rung does.
- A `loop-canary-revert.yml` reusable workflow and `scripts/loop-revert.py`
  validate a signal, revert the merged canary PR through a pull request, and
  record a receipt.
- The rollback path is tested, including red-on-old evidence and one live
  firing on `loop-smoke` with a deliberately sent signal.
- `docs/loop-policy.md` documents the rung, the payload contract and the
  caller snippet.

Non-goals:

- No monitor adapter, alert rule or credentials in this change. A monitor
  sends the dispatch; `loop-smoke` fires it by hand.
- No canary path in `web3eco/blockchain` yet: that waits for ten merged loop
  patches on blockchain and a real signal source.
- No direct push to `main`, no bypass of branch protection, no auto-revert of
  a PR that was not merged under `autonomy: canary`.
- No change to the `propose`, `patch`, `manual` or `release` rungs, and no
  automatic re-fix or retry after a revert.

## Scope of the implementation plan

The plan covers all three repositories in the rollout order below:
`agents-market/github-workflows` (policy, revert script, tests, docs),
`web3eco/shared-actions` (the reusable workflow and v2.1.0 release pinned to
the merged scripts SHA), and `agents-market/loop-smoke` (caller workflow,
canary path and the live firing). Each step names its own repo and the
verification command that runs there.

## Approaches considered

| Decision | Chosen | Alternatives and why not |
|---|---|---|
| Signal transport | `repository_dispatch: loop-canary-signal`, plus `workflow_dispatch` | `workflow_run` on a failed deploy only sees deploy failures, not runtime error-rate/RUM signals; a cron poller inside Actions needs monitoring credentials in repo secrets and adds polling lag. |
| Revert mechanics | Revert PR + `--auto` merge | Direct push to `main` is faster but bypasses branch protection and tests; chosen default keeps protection, a human can still merge the revert PR immediately. |
| Where revert logic lives | New `scripts/loop-revert.py` and a new reusable workflow | Putting it in `loop-fix.py` mixes two triggers and two trust levels: the fix half has a model in the loop, the revert half is a signal-driven write job with no model. Shared helpers stay small and duplicated only where harmless. |
| Canary target check | The merged PR body already carries the loop receipt; require its `autonomy.rung` to be `canary` | Adding another marker in the gate is possible but adds a gate change and a second source of truth; the receipt is written by the gate and is the record of the rung. |
| Where policy is enforced | Policy reader (`loop-fix.py policy`) refuses canary on denied paths, and publish's floor check stays the final refuser | Relying on the gate's `DENIED_PREFIXES` alone is weaker: the policy should fail before the model runs, not after a patch was paid for. |

## Design

### 1. Policy and publish (`scripts/loop-fix.py`)

- `AUTONOMY_RUNGS` gains `'canary'`; `RESERVED_RUNGS` no longer contains it
  (the reservation message goes away). An unknown rung is still refused.
- `auto_merge()` treats `canary` as merge-class: a finding under canary gets
  `auto_merge=true` exactly like `merge` (or the dispatch input/variable asks
  for it). `manual` and `propose` keep their floor: the publish job reads the
  rung from the receipt and refuses to merge, even when `auto_merge` is on.
- `policy()` refuses `canary` before the model runs when `FINDING_PATH`
  starts with one of the prefixes the gate will not patch:
  `.git/`, `.github/`, `.agentsmarket/`. The error names the path and the
  prefix. The gate's own `DENIED_PREFIXES` remains the second layer.
- The receipt already records `autonomy.rung`, `autonomy.rule` and
  `autonomy.paths_sha`; a canary run records `rung: "canary"` with no schema
  change.
- `publish()` and `merge()` do not change shape: the draft is marked ready
  and `gh pr merge --squash --auto` is enabled. If the repository does not
  allow auto-merge, the existing comment tells the issue and leaves the PR
  for a human (a configuration, not a failed run).

### 2. The signal contract

The caller owns the trigger:

```yaml
on:
  repository_dispatch:
    types: [loop-canary-signal]
  workflow_dispatch:
    inputs:
      pr: {required: true, type: string}
      reason: {required: true, type: string}
      source: {required: true, type: string}
      signal_id: {required: true, type: string}
      merged_sha: {required: false, type: string}
```

`repository_dispatch` carries the same names in `client_payload`; a manual
dispatch carries them under `inputs`. The script reads the event JSON from
`GITHUB_EVENT_PATH`, not from `with:` or a shell interpolation.

Payload fields:

| Field | Required | Meaning |
|---|---|---|
| `schema` | yes | `1`. A different value is refused. |
| `pr` | yes | Number of the merged loop PR to revert. Numeric string accepted from `workflow_dispatch`. |
| `reason` | yes | Non-empty text for the comment and receipt. |
| `source` | yes | Non-empty name of the monitor or person that fired it. |
| `signal_id` | yes | Non-empty unique id, recorded for traceability and duplicates. |
| `merged_sha` | no | Full 40-hex merge commit; when present it must equal the PR's `merge_commit_sha`. When absent the PR's value is used. |
| `repo` | no | When present it must equal `GITHUB_REPOSITORY`. |

### 3. The revert workflow (`web3eco/shared-actions`)

A new reusable workflow `.github/workflows/loop-canary-revert.yml`:

- `on: workflow_call` only; the caller owns the two triggers above, the same
  way `loop-fix.yml` and `loop-review.yml` split trigger from callee.
- Top-level permissions: `contents: write`, `pull-requests: write`,
  `issues: write`, `actions: read`. The consumer's caller workflow declares
  at least the union at top level (a job-level `permissions:` on a `uses:`
  job start-fails the caller).
- `LOOP_GATE_REF` is a full commit SHA of `agents-market/github-workflows`.
- One job, `revert`:
  1. checkout default branch with `fetch-depth: 0`, `persist-credentials: false`;
  2. fetch `scripts/loop-revert.py` at `LOOP_GATE_REF` and `py_compile` it;
  3. run `python3 "$RUNNER_TEMP/loop-revert.py" revert` with `GH_TOKEN:
     ${{ github.token }}`, `REPO`, `DEFAULT_BRANCH`, and a receipt path under
     `$RUNNER_TEMP`;
  4. upload `loop-revert-receipt.json` as an artifact with `if: always()`.

`scripts/check_loop_workflows.py` grows a check for the third reusable:
`workflow_call` only, full-SHA `LOOP_GATE_REF`, pinned `uses:`, no
`pull_request_target`, no `secrets: inherit`, and the permission block above.

### 4. The revert script (`scripts/loop-revert.py`)

One subcommand, `revert`, with importable helpers for tests.

**Validate.**

1. Read the event JSON. Accept `repository_dispatch` (`client_payload`) or
   `workflow_dispatch` (`inputs`); any other event is refused.
2. Check the payload fields above. Normalize `pr` and `schema` from strings.
3. Read the PR from the API (`repos/{repo}/pulls/{pr}`):
   - it is merged, its base is the default branch, and it has a
     `merge_commit_sha`;
   - the body contains the loop fix marker
     `<!-- agentsmarket-fix-issue:` and exactly one loop receipt block
     matching the gate's template:
     `<details><summary>loop receipt</summary>` → fenced `json` block →
     `</details>`. That JSON must parse to a mapping with
     `autonomy.rung == "canary"`;
   - when `merged_sha` was given, it equals `merge_commit_sha`.
4. Any failure exits non-zero with `::error::<reason>` and records a
   `refused` receipt. The comment matrix is fixed:

| Failure point | Comment on target PR? |
|---|---|
| Bad event, malformed payload, wrong `repo`, bad `pr` type | no |
| PR not found | no |
| PR exists but has no loop fix marker (a human PR) | no |
| PR is a loop PR: not merged, base wrong, receipt missing/unparseable, rung not canary, `merged_sha` mismatch | yes — refusal reason |

So a known loop PR gets a visible refusal; an arbitrary PR is never
commented on by a signal run.

**Idempotency.**

The revert branch is `agentsmarket/revert-pr-<pr>`. If a PR for that branch
already exists in any state (open or merged), the script records `already`
and exits 0, commenting the existing URL on the original PR only when no
comment on that PR carries the marker
`<!-- agentsmarket-revert:<pr>:<revert-pr-number> -->`. Every revert comment
written by the script carries that marker, so a redelivered signal does not
duplicate comments. The same signal delivered twice cannot create a second
revert.

**Revert.**

1. Fetch the default branch and create/reset the revert branch from
   `origin/<default>`.
2. `git revert --no-commit <merge_commit_sha>`; use `-m 1` when the commit
   has more than one parent (a squash merge has one; the guard keeps a
   merge-commit PR from breaking).
3. On a conflict: abort/reset, comment the original PR that the signal needs
   a human because the revert conflicts, record `conflict`, exit 1. Nothing
   is pushed.
4. On success: commit with
   `revert(loop): #<pr> <original title>` and a body carrying the signal
   block and the hidden marker `<!-- agentsmarket-revert-pr:<pr> -->`, then
   push the branch with the same token/lease pattern `loop-fix.py` uses.
5. Open a non-draft PR against the default branch with title
   `revert(loop): #<pr> <original title>` and body `Reverts #<pr>`, the
   signal metadata, and the marker.
6. Enable auto-merge: if the repository allows it, `gh pr merge <revert-pr>
   --squash --auto`; otherwise comment the original PR that the revert PR is
   open and needs a human (the same configuration rule as the merge rung).
7. Comment the original PR (and the issue its `Closes #N` names, when one is
   found) with source, reason, signal id, revert PR URL and auto-merge state,
   carrying the marker above.
8. Record `reverted` with the revert PR number/URL and commit SHA.

**Receipt** (`RECEIPT_FILE`, default `/tmp/loop-revert-receipt.json`,
schema 1). The script writes it on every exit path — reverted, already,
refused and conflict. Fields that could not be resolved yet are `null`;
never omit the key:

```json
{
  "schema": 1,
  "event": {"name": "repository_dispatch", "signal_id": "...", "source": "...",
            "reason": "...", "observed_at": "...", "repo": "...", "pr": 123},
  "target": {"pr": 123, "title": "...", "merge_sha": "...", "rung": "canary"},
  "action": "reverted",
  "reason": null,
  "revert": {"pr": 124, "branch": "agentsmarket/revert-pr-123", "sha": "..."},
  "run": {"repository": "...", "run_id": "..."}
}
```

`action` is one of `reverted`, `already`, `refused`, `conflict`. `reason` is
the refusal/conflict text for the last two and `null` otherwise; `target` is
`null` when the payload or PR lookup failed before a target was known;
`revert` is `null` unless a revert PR or branch exists.

### 5. Tests and proof

- `scripts/check-loop-fix.py`:
  - `canary` parses as a rung and turns `auto_merge` on;
  - `canary` is refused on `.github/`, `.agentsmarket/` and `.git/` paths
    with an error naming the path;
  - publish merges a receipt whose rung is `canary` when `auto_merge` is on;
  - `manual` and `propose` still refuse the merge with the same receipt
    shape (existing cases stay).
- New `scripts/check-loop-revert.py` (same stub-`gh` style as
  `check-loop-fix.py`, real temporary git repository where the revert is
  exercised):
  - valid dispatch payload and valid manual-dispatch payload;
  - invalid schema / missing fields / wrong repo / bad `pr`;
  - `merged_sha` mismatch on a loop PR — refused and commented;
  - unmerged loop PR and unknown PR — refused; the loop PR is commented,
    the unknown one is not;
  - a human PR without the loop marker is refused and not commented;
  - merged loop PR with rung `merge`/`patch`, missing receipt block, or two
    receipt blocks is refused and commented;
  - duplicate signal finds the existing revert branch and does nothing; a
    second run finds the comment marker and does not duplicate the comment;
  - error paths still write a receipt with `null` target/revert where the
    target was not resolved;
  - revert conflict aborts, comments, pushes nothing, exits non-zero;
  - happy path: branch from default, revert commit message and marker,
    revert PR opened, auto-merge enabled when allowed, original PR/issue
    comments with the marker, receipt `reverted`;
  - repository without `allow_auto_merge`: PR opening still succeeds,
    comment says a human must merge.
- Red-on-old evidence: before the implementation, the new check script
  exits non-zero (the module does not exist; the canary cases fail against
  the old `loop-fix.py`). Record the command and output in the PR body, the
  same way loop patches record their red run.
- Live fire on `loop-smoke`: after the release and the loop-smoke repin, a
  loop patch on a canary path merges by itself, then a deliberately
  dispatched `loop-canary-signal` creates and auto-merges its revert PR
  without a human. Record run/PR ids. This closes the "rollback fired once on
  purpose" part of the kill criterion for the machinery.

### 6. Rollout order

1. `agents-market/github-workflows`: scripts, tests, docs and this plan.
   Merge to get the scripts commit SHA `G`.
2. `web3eco/shared-actions`: add `loop-canary-revert.yml` pinned at `G`;
   update `approved-shared-actions-versions.yml` in the same release PR;
   release **v2.1.0** (new reusable workflow is a minor addition).
3. `agents-market/loop-smoke`: add the canary caller workflow pinned at
   v2.1.0, put one low-risk path on `canary`, make sure the repository allows
   auto-merge, and perform the live fire.
4. `web3eco/blockchain`: stay on `patch`. After ten merged loop patches on
   blockchain and with a real monitor able to dispatch the signal, decide
   separately which low-risk path may become canary.

## Constraints and invariants

- Every `uses:` is a full SHA; `LOOP_GATE_REF` is a full SHA, never `latest`.
- Reusable workflows are `workflow_call` only; triggers and the dispatch form
  belong to the caller's workflow and are read from the event, not `with:`.
- No job-level `permissions:` on a `uses:` job; caller top-level permissions
  are the union of callee jobs.
- The revert job has no model and no non-GitHub secrets: only `github.token`.
- Revert never pushes to the default branch directly; it opens a PR and lets
  branch protection and checks merge it.
- Only a merged loop PR with `autonomy.rung = canary` can be reverted.
- The canary rung cannot override `manual` or `propose`, and is refused on
  `.git/`, `.github/`, `.agentsmarket/`.

## Risks and open points

- A monitor for blockchain is not wired yet; the rung stays disabled there
  regardless of the code being released.
- Authenticity of a signal is the token that can call `repository_dispatch`;
  no extra HMAC is in scope. Anyone with write access can also open the
  revert PR by hand.
- The revert PR waits for required checks. If those checks fail or branch
  protection blocks auto-merge, the revert is a ready PR and a comment, not a
  forced rollback; the owner chose this trade-off over a direct push.
- `loop-smoke` must have auto-merge allowed for the live fire to complete
  unattended; if not, the revert PR stays open and the comment says so.
