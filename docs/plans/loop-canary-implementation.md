# Canary Rung Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `autonomy: canary` (merge-class policy plus a signal-driven revert workflow) across `agents-market/github-workflows`, `web3eco/shared-actions` v2.1.0, and a live fire on `agents-market/loop-smoke`; keep `web3eco/blockchain` on `patch`.

**Architecture:** `loop-fix.py` gains the canary rung with floor/denied-path rules; a separate `loop-revert.py` reads a `repository_dispatch` / `workflow_dispatch` signal, validates that the target PR is a merged loop canary PR from its receipt, and reverts it through a PR with auto-merge. A reusable `loop-canary-revert.yml` in shared-actions wraps the script; the consumer owns the triggers.

**Tech Stack:** Python 3 stdlib scripts, GitHub Actions reusable workflows (`gh`, `git`), bash verification, vitest/Node for the loop-smoke fixture, GitHub CLI.

**Spec:** `docs/plans/loop-canary.md` (same repository)

## Global Constraints

- Every `uses:` is a full commit SHA; `LOOP_GATE_REF` is a full commit SHA, never `latest`.
- Reusable workflows are `workflow_call` only; triggers and dispatch form live in the caller and are read from the event, not from `with:`.
- No job-level `permissions:` on a `uses:` job; caller top-level permissions are the union of callee jobs.
- The revert job has no model and no non-GitHub secrets: only `github.token`.
- Revert never pushes to the default branch directly; it opens a PR and enables auto-merge.
- Only a merged loop PR whose receipt says `autonomy.rung == "canary"` can be reverted.
- `canary` cannot override `manual` or `propose`; `canary` is refused for paths under `.git/`, `.github/`, `.agentsmarket/`.
- Rollout order is strict: merged `github-workflows` SHA `G` → `shared-actions` v2.1.0 pinned to `G` → `loop-smoke` live fire. `blockchain` stays `patch` until 10 merged loop patches there (currently 4/10: #185, #195, #205, #211).
- Receipt block format is the gate's exact template: `<details><summary>loop receipt</summary>` + fenced `json` + `</details>`, exactly one block, parsed with `autonomy.rung`.

## Review Focus

- A merge commit with two parents: revert must pass `-m 1` (test in Task 3).
- Malformed or duplicated loop receipt blocks in a PR body: refuse and comment on a loop PR (Task 2 tests).
- Repository with `allow_auto_merge` false: revert PR still opens, original PR gets a human-needed comment, run exits 0 (Task 3 test).
- Duplicate signal after the first comment: no second revert and no duplicate comment because of the marker (Task 3 test).
- Git revert conflict: clean worktree, nothing pushed, original PR commented, non-zero exit and receipt `conflict` (Task 3 test).

---

## File Structure

- `agents-market/github-workflows` (branch `feat/loop-canary`):
  - modify `scripts/loop-fix.py` — canary rung, merge-class, denied-path refusal.
  - create `scripts/loop-revert.py` — signal validation, receipt, revert PR flow.
  - modify `scripts/check-loop-fix.py` — canary policy/publish cases.
  - create `scripts/check-loop-revert.py` — payload/validation/revert cases.
  - modify `.github/workflows/smoke.yml` — run `check-loop-revert.py`.
  - modify `docs/loop-policy.md` — canary rung, payload contract, caller snippet.
  - create `docs/plans/loop-canary-implementation.md` (this file).
- `web3eco/shared-actions` (branch `release/v2.1.0` from `origin/main`):
  - create `.github/workflows/loop-canary-revert.yml`.
  - modify `scripts/check_loop_workflows.py` — validate the third reusable.
  - modify `approved-shared-actions-versions.yml` — add `v2.1.0`.
- `agents-market/loop-smoke`:
  - modify `.agentsmarket/loop.yaml` — `src/format.ts` → `canary` for the live fire.
  - create `.github/workflows/loop-canary-revert.yml` — caller workflow pinned to v2.1.0.
  - repository setting: `allow_auto_merge = true`.

---

### Task 1: Canary policy rung and publish merge

**Files:**
- Modify: `scripts/loop-fix.py` (`AUTONOMY_RUNGS`, `RESERVED_RUNGS`, `autonomy_value`, `auto_merge`, `policy`)
- Modify: `scripts/check-loop-fix.py`
- Test: `python3 scripts/check-loop-fix.py`

**Interfaces:**
- Consumes: existing `policy(root, path) -> dict`, `effective_autonomy(values, path) -> tuple[str, str]`, `auto_merge(dispatch, variable, autonomy) -> str`.
- Produces: `policy` output `autonomy == 'canary'` and `auto_merge == 'true'` for canary paths; `RESERVED_RUNGS` no longer refuses canary; `SystemExit` naming the path and prefix when canary is chosen under a denied prefix.

- [ ] **Step 1: Add failing cases to `scripts/check-loop-fix.py`**

Replace the `a reserved rung is refused, not read as patch` case with an unknown-rung case (`autonomy: warp` raises), and add:

```python
@case('the canary rung turns the merge on')
def _(tmp: Path) -> None:
    root = tmp / 'repo'
    root.mkdir()
    policy_file(root, 'autonomy: canary\n')
    out = loop_fix.policy(root=root)
    check('the canary rung turns the merge on',
          out['autonomy'] == 'canary' and out['auto_merge'] == 'true', str(out))

@case('a canary rule on a gate-denied path is refused before the model runs')
def _(tmp: Path) -> None:
    for prefix in ('.git/', '.github/', '.agentsmarket/'):
        root = tmp / prefix.strip('/').replace('.', 'dot')
        root.mkdir()
        policy_file(root, """
version: 2
autonomy: patch
paths:
  - when: '*'
    autonomy: canary
""")
        os.environ['FINDING_PATH'] = f'{prefix}file.txt'
        try:
            try:
                loop_fix.policy(root=root)
                raised = ''
            except SystemExit as error:
                raised = str(error)
            check(f'  canary is refused under {prefix}',
                  'canary' in raised and 'file.txt' in raised and prefix in raised,
                  raised)
        finally:
            os.environ.pop('FINDING_PATH', None)
```

Add a publish case near `a manual path is not merged, even when auto_merge is on`: build `publish_fixture(tmp, 'version: 2\nautonomy: canary\n', ...)`, set receipt `autonomy = {'rung': 'canary', 'rule': '', 'paths_sha': ''}`, `env['AUTO_MERGE'] = 'true'`, monkeypatch `push`/`merge`/`comment_issue`/`open_pull_request` like the manual case, assert `code == 0 and 'merge' in done`.

- [ ] **Step 2: Run the check to see it fail**

Run: `python3 scripts/check-loop-fix.py`
Expected: FAIL on the new canary cases (canary is still refused as reserved / merge not reached).

- [ ] **Step 3: Implement the policy changes in `scripts/loop-fix.py`**

- Add `'canary'` to `AUTONOMY_RUNGS`.
- Delete `RESERVED_RUNGS` and the `if rung in RESERVED_RUNGS` branch in `autonomy_value`; unknown rungs still hit the `not in AUTONOMY_RUNGS` error.
- Add `CANARY_DENIED_PREFIXES = ('.git/', '.github/', '.agentsmarket/')`.
- In `policy()`, after `rung, rule = effective_autonomy(...)`, read `finding_path = os.environ.get('FINDING_PATH', '')`; if `rung == 'canary'` and the path equals a prefix without slash or starts with a prefix, raise:

```python
prefix = next(p for p in CANARY_DENIED_PREFIXES
              if finding_path == p.rstrip('/') or finding_path.startswith(p))
raise SystemExit(
    f'::error::autonomy canary is refused for {finding_path!r}: '
    f'{prefix!r} is a path the gate will not patch')
```

- In `auto_merge()`, treat `'canary'` as merge-class: `autonomy in ('merge', 'canary', 'release')`.

- [ ] **Step 4: Run checks**

Run: `python3 scripts/check-loop-fix.py && python3 scripts/check-loop-gate.py`
Expected: all cases pass, 0 failures.

- [ ] **Step 5: Commit**

```bash
git add scripts/loop-fix.py scripts/check-loop-fix.py
git commit -m "feat(loop): allow the canary rung and refuse it on gate-denied paths"
```

---

### Task 2: Revert script core — event, payload, receipt, target validation

**Files:**
- Create: `scripts/loop-revert.py`
- Create: `scripts/check-loop-revert.py`
- Modify: `.github/workflows/smoke.yml` (add the check step after `check-loop-fix.py`)
- Test: `python3 scripts/check-loop-revert.py`

**Interfaces:**
- Produces: `class Refusal(Exception)` with `.reason: str` and `.comment: bool`; `read_event(event_name: str, repo: str, path: Path | None = None) -> dict` returning normalized keys `schema`, `pr`, `reason`, `source`, `signal_id`, `merged_sha`, `repo`, `observed_at`; `loop_receipt(body: str) -> dict | None` (raises `Refusal` on malformed/multiple blocks); `load_target(repo: str, payload: dict, default_branch: str) -> dict` with keys `pr`, `title`, `body`, `merge_sha`, `rung`, `issue` (raises `Refusal`; `comment=True` only for a known loop PR); `make_receipt(payload, target, action, reason=None, revert=None) -> dict`; `write_receipt(path: Path, doc: dict) -> None`.

- [ ] **Step 1: Write the failing check script**

Create `scripts/check-loop-revert.py` in the same style as `check-loop-fix.py` (import `loop-revert.py` via `importlib.util.spec_from_file_location`, `check(name, ok, detail)` counter, temp dirs). Add the first cases:

- repository_dispatch with `client_payload` and workflow_dispatch with string `inputs` normalize to the same dict;
- missing/invalid `schema` (not 1), empty `reason`/`source`/`signal_id`, non-positive/non-numeric `pr`, wrong `repo`, bad `merged_sha` (not 40 hex), non-mapping payload each raise `Refusal`;
- a PR body with the gate template yields `{'autonomy': {'rung': 'canary', ...}}`; missing block returns `None`; two blocks or invalid JSON raise `Refusal`;
- `load_target` refuses a human PR (no `<!-- agentsmarket-fix-issue:` marker) with `comment=False`; refuses a loop PR that is unmerged / base wrong / rung `merge` / rung `patch` / missing receipt / `merged_sha` mismatch with `comment=True`; refuses a missing PR (`gh_json` raises/fails) with `comment=False`;
- `make_receipt` on early refusal still has keys `schema`, `event`, `target`, `action`, `reason`, `revert`, `run`, with `target is None` and `revert is None` when unresolved; `write_receipt` writes JSON.

Run: `python3 scripts/check-loop-revert.py`
Expected: FAIL because `loop-revert.py` does not exist. Save the output as red-on-old evidence for the PR body.

- [ ] **Step 2: Implement the validation core in `scripts/loop-revert.py`**

Implement:
- constants: `SCHEMA = 1`, `FIX_MARKER = '<!-- agentsmarket-fix-issue:'`, `RECEIPT_BLOCK = re.compile(r'<details><summary>loop receipt</summary>\s*```json\s*(.*?)\s*```\s*</details>', re.S)`; `README`-less module docstring and `main(argv)` dispatching `revert` to `revert()`;
- `read_event`: use `GITHUB_EVENT_NAME` for the event name and `path or Path(os.environ['GITHUB_EVENT_PATH'])`; accept only `repository_dispatch` (`client_payload`) or `workflow_dispatch` (`inputs`); validate fields exactly as in the spec;
- `loop_receipt`: `findall` on the template, require exactly one match, `json.loads`, require a mapping with `autonomy.rung` string; return the dict;
- `load_target`: `gh_json('api', f'repos/{repo}/pulls/{pr}')`; return target dict; use `base.ref == default_branch`, `merged is True`, `merged_at` non-empty, 40-hex `merge_commit_sha`; check the loop fix marker before setting `comment=True`; parse `loop_receipt(body)`, require `rung == 'canary'`; if payload `merged_sha` is set, require equality; extract `issue` from `Closes #(\d+)` in body;
- `Refusal`, `make_receipt`, `write_receipt`.

- [ ] **Step 3: Run the check to see it pass**

Run: `python3 scripts/check-loop-revert.py`
Expected: all Task 2 cases pass.

- [ ] **Step 4: Add the CI step in `.github/workflows/smoke.yml`**

After the `check-loop-fix.py` step add:

```yaml
      # The canary revert is a signal-driven write job: payload, receipt
      # and target validation are checked without a network or a token.
      - name: The canary revert keeps its rules
        run: python3 scripts/check-loop-revert.py
```

- [ ] **Step 5: Commit**

```bash
git add scripts/loop-revert.py scripts/check-loop-revert.py .github/workflows/smoke.yml
git commit -m "feat(loop): validate canary revert signals and targets"
```

---

### Task 3: Revert execution, PR, auto-merge, comments and idempotency

**Files:**
- Modify: `scripts/loop-revert.py`
- Modify: `scripts/check-loop-revert.py`
- Test: `python3 scripts/check-loop-revert.py`

**Interfaces:**
- Consumes: Task 2's `read_event`, `load_target`, `make_receipt`, `write_receipt`, `Refusal`.
- Produces: `revert() -> int` (reads env `GH_TOKEN`, `REPO`, `DEFAULT_BRANCH`, `RECEIPT_FILE`, event file; returns 0/1; always writes receipt); helpers `gh(*args, check=True)`, `gh_json(*args)`, `git(*args, check=True)`, `push_branch(repo, branch)`, `existing_revert(repo, branch) -> dict | None`, `marker(pr, revert_pr) -> str`.

- [ ] **Step 1: Add failing cases to `scripts/check-loop-revert.py`**

Use a temp git repository fixture (`git init`, base commit, one change commit; set env `GITHUB_EVENT_PATH`, `RECEIPT_FILE`, `REPO`, `DEFAULT_BRANCH`, `GITHUB_RUN_ID`, `GITHUB_EVENT_NAME`); monkeypatch `loop_revert.gh`, `loop_revert.gh_json`, `loop_revert.push_branch` with fakes that record calls; run `loop_revert.revert()`. Add cases:

1. Happy path: merged canary PR, `merge_sha` has one parent; revert branch `agentsmarket/revert-pr-123` created from default, commit subject `revert(loop): #123 <title>`, commit body contains `<!-- agentsmarket-revert-pr:123 -->`; revert PR body contains `Reverts #123` and the marker; auto-merge called with `--auto`; original PR comment and closing issue comment contain `<!-- agentsmarket-revert:123:124 -->`; receipt `action == 'reverted'`.
2. `allow_auto_merge` false: revert PR still opened, original PR comment says a human must merge, exit 0, receipt `reverted`.
3. Revert conflict: fake git repo where the revert conflicts (change same line on default); `revert()` returns 1, worktree clean (`git status --porcelain` empty), `push_branch` not called, original PR commented, receipt `action == 'conflict'`.
4. Duplicate signal: `existing_revert` returns an existing PR; no commit/push/create called; original PR commented with marker only when no existing comment has the marker; second invocation with the marker present adds no comment; receipt `action == 'already'`.
5. Merge commit with two parents: `revert_commit` handles it with `-m 1` (create a merge commit in the fixture and assert revert succeeds/reverts it).
6. Refusal matrix wire-up: human PR refusal makes no `gh` comment; unmerged loop PR refusal calls `gh pr comment ...` once; receipt always written for each exit path.

Run: `python3 scripts/check-loop-revert.py`
Expected: FAIL on the new cases (then implement).

- [ ] **Step 2: Implement `revert()` in `scripts/loop-revert.py`**

Implement the flow from the spec:
- `gh` wraps `subprocess.run(['gh', *args], capture_output=True, text=True, check=False)`, check returncode when `check=True`; `gh_json` parses stdout JSON; `git` wraps `subprocess.run(['git', *args], ...)`.
- `existing_revert(repo, branch)`: `gh_json('pr','list','--repo',repo,'--head',branch,'--state','all','--json','number,state,url,mergedAt')`, return first item or None.
- `already_commented(repo, pr, marker_text)`: `gh_json('pr','view',str(pr),'--repo',repo,'--json','comments')`; check any `comment['body']` contains the marker.
- `revert_commit(merge_sha, pr, title, default_branch, branch)`: `git fetch -q origin default_branch`, `git checkout -B branch origin/default_branch`, `git rev-list --parents -n 1 merge_sha` to detect >1 parent, `git revert --no-commit [-m 1] merge_sha`; on non-zero `git revert --abort` / `git reset --hard`, return conflict; on success config bot identity, `git commit -q -m 'revert(loop): #<pr> <title>' -m '<signal block + marker>'`, return `rev-parse HEAD`.
- `push_branch`: mirror `loop-fix.py` token/remote pattern (`https://x-access-token:$GH_TOKEN@github.com/$REPO.git`, `--force-with-lease` after fetch of the revert branch).
- Open PR: `gh pr create --repo $REPO --head $branch --base $default --title ... --body ...`, parse URL; auto-merge: check `gh api repos/$REPO --jq .allow_auto_merge`; if true `gh pr merge <revert-pr> --repo $REPO --squash --auto`; otherwise comment human-needed note; comment original PR and issue with marker; write receipt on every path in `finally`/try blocks; print `::error::` on refusal/conflict.

- [ ] **Step 3: Run all checks**

Run: `python3 scripts/check-loop-revert.py && python3 scripts/check-loop-fix.py && python3 scripts/check-loop-gate.py`
Expected: all pass, 0 failures.

- [ ] **Step 4: Commit**

```bash
git add scripts/loop-revert.py scripts/check-loop-revert.py
git commit -m "feat(loop): revert a canary merge through a PR on a signal"
```

---

### Task 4: Document the canary rung and signal contract

**Files:**
- Modify: `docs/loop-policy.md`
- Test: grep/inspection

- [ ] **Step 1: Update `docs/loop-policy.md`**

- In the autonomy ladder table add a `canary` row: merge-class like `merge`, plus automatic revert on a production signal; `manual` and `propose` stay floors; denied for `.git/`, `.github/`, `.agentsmarket/`.
- In the schema example replace the `` `canary` is reserved by #6`` comment and list `canary` in the rung comments; add a commented `autonomy: canary` path example.
- In "Per-path autonomy" replace the reserved bullet with the canary rules (merge-class, floors, denied prefixes, receipt records rung).
- Add section `## Canary and the revert path`: payload field table (`schema`, `pr`, `reason`, `source`, `signal_id`, optional `merged_sha`, optional `repo`), caller snippet with `repository_dispatch: types: [loop-canary-signal]`, `workflow_dispatch` inputs, top-level permissions `contents: write`, `pull-requests: write`, `issues: write`, `actions: read`, and `jobs.revert.uses: web3eco/shared-actions/.github/workflows/loop-canary-revert.yml@<SHA> # vX.Y.Z`; behavior (idempotent branch `agentsmarket/revert-pr-<pr>`, revert PR + `--auto`, conflict/auto-merge-blocked comments, receipt artifact); note that `blockchain` waits for 10 merged loop patches and loop-smoke is the test bed.

- [ ] **Step 2: Verify no stale reservation text**

Run: `grep -n "reserved by #6\|reserved until" docs/loop-policy.md || true`
Expected: no matches; `grep -n "loop-canary-signal" docs/loop-policy.md` shows the contract section.

- [ ] **Step 3: Commit**

```bash
git add docs/loop-policy.md
git commit -m "docs(loop): document the canary rung and revert signal"
```

---

### Task 5: Merge the github-workflows PR and record SHA `G`

**Files:**
- All Task 1–4 changes on `feat/loop-canary`

- [ ] **Step 1: Push the branch and open the PR**

```bash
git push -u origin feat/loop-canary
gh pr create --title "feat(loop): canary rung and signal-driven revert" --body "<summary + red-on-old command/output from Tasks 1-2 + verification commands>"
```

- [ ] **Step 2: Wait for checks and merge**

Run: `gh pr checks <pr> --watch` (or poll until no pending).
Expected: all required checks pass; then `gh pr merge <pr> --squash --delete-branch`.

- [ ] **Step 3: Record the merged SHA `G`**

```bash
git fetch origin --quiet
G=$(git rev-parse origin/main)
echo "$G"
```

Use this exact full SHA as `LOOP_GATE_REF` in Task 6.

---

### Task 6: shared-actions reusable workflow and v2.1.0 release

**Files:**
- Create: `.github/workflows/loop-canary-revert.yml`
- Modify: `scripts/check_loop_workflows.py`
- Modify: `approved-shared-actions-versions.yml`
- Repo: `web3eco/shared-actions`, branch from `origin/main`

**Interfaces:**
- Consumes: `G` from Task 5 (full SHA of github-workflows main); `scripts/loop-revert.py` at `G`.
- Produces: reusable `loop-canary-revert.yml` pinned to `G`; annotated tag `v2.1.0` on the merged release commit; `approved` list containing `v2.1.0`.

- [ ] **Step 1: Create branch and the reusable workflow**

From a clean checkout of `origin/main` create `release/v2.1.0`. Create `.github/workflows/loop-canary-revert.yml` with:
- `name: Reusable Loop Canary Revert`, header comment documenting caller triggers/permissions/no `with:`;
- `on: workflow_call:`;
- top-level permissions `contents: write`, `pull-requests: write`, `issues: write`, `actions: read`;
- `env: LOOP_GATE_REF: <G>`;
- `concurrency: group: loop-canary-revert-${{ github.event.client_payload.pr || github.event.inputs.pr }}`, `cancel-in-progress: false`;
- one `revert` job: `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1` with `fetch-depth: 0`, `persist-credentials: false`; fetch `scripts/loop-revert.py` from `https://raw.githubusercontent.com/agents-market/github-workflows/${LOOP_GATE_REF}/scripts/loop-revert.py` into `$RUNNER_TEMP` and `py_compile`; run `python3 "$RUNNER_TEMP/loop-revert.py" revert` with `GH_TOKEN: ${{ github.token }}`, `REPO: ${{ github.repository }}`, `DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}`, `RECEIPT_FILE: ${{ runner.temp }}/loop-revert-receipt.json`; upload artifact `loop-revert-${{ github.run_id }}-${{ github.run_attempt }}` with `if: always()` using `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9`, `if-no-files-found: ignore`.

- [ ] **Step 2: Extend `scripts/check_loop_workflows.py`**

Add `REVERT = WORKFLOWS / "loop-canary-revert.yml"`, `revert = load(REVERT)`, call `check_reusable(REVERT, revert)`; assert each of `revert`'s top-level permissions (`contents == 'write'`, `pull-requests == 'write'`, `issues == 'write'`, `actions == 'read'`); assert the workflow text contains `github.event.client_payload` and `github.event.inputs` (form read from the event, not `with:`); update the summary print.

- [ ] **Step 3: Update approved versions**

Add `- v2.1.0` to the top of `approved:` in `approved-shared-actions-versions.yml` in the same release PR.

- [ ] **Step 4: Run checks**

Run: `python3 scripts/check_loop_workflows.py && python3 -m pytest -q`
Expected: workflow check prints ok and exits 0; pytest passes.

- [ ] **Step 5: Commit, PR, merge, tag**

```bash
git add .github/workflows/loop-canary-revert.yml scripts/check_loop_workflows.py approved-shared-actions-versions.yml
git commit -m "feat(loop): add the canary revert reusable for v2.1.0"
git push -u origin release/v2.1.0
gh pr create --title "Релиз v2.1.0: canary revert reusable" --body "<summary + checks>"
# wait for checks; merge
gh pr merge <pr> --squash --delete-branch
git fetch origin --quiet
M=$(git rev-parse origin/main)
./scripts/tag-release.sh v2.1.0   # or git tag -a v2.1.0 "$M" -m "v2.1.0" && git push origin v2.1.0
```

Verify: `gh api repos/web3eco/shared-actions/git/ref/tags/v2.1.0 --jq '.object.sha + " " + .object.type'` shows an annotated tag resolving to the merged release commit, and `git ls-remote --tags origin v2.1.0` exists.

---

### Task 7: Live fire on loop-smoke

**Files:**
- Modify: `.agentsmarket/loop.yaml` (`src/format.ts` → `canary`)
- Create: `.github/workflows/loop-canary-revert.yml` (caller)
- Repo: `agents-market/loop-smoke`

- [ ] **Step 1: Update loop-smoke policy and caller workflow**

Create a branch from `origin/main` (e.g. `test/canary-live-fire`). In `.agentsmarket/loop.yaml` change the `src/format.ts` rule from `patch` to `canary` with a comment that this is the test bed. Add `.github/workflows/loop-canary-revert.yml`:

```yaml
name: Loop Canary Revert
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
permissions:
  contents: write
  pull-requests: write
  issues: write
  actions: read
jobs:
  revert:
    uses: web3eco/shared-actions/.github/workflows/loop-canary-revert.yml@<v2.1.0-sha> # v2.1.0
```

- [ ] **Step 2: Enable auto-merge and merge the loop-smoke change**

```bash
gh api -X PATCH repos/agents-market/loop-smoke -F allow_auto_merge=true
gh api repos/agents-market/loop-smoke --jq .allow_auto_merge   # true
```

Open PR from branch, run `npm test` (`npm ci && npm test`), wait for Test check, squash-merge.

- [ ] **Step 3: Confirm `latest` scripts include canary**

Verify `gh api repos/agents-market/github-workflows/commits/latest --jq .sha` resolves to a commit containing Task 1–4 (wait for the consumer smoke / tag-latest run if needed; `latest` is moved by `tag-latest.yml` after smoke). Do not fire the live test if `latest` is still before `G`.

- [ ] **Step 4: Fire a canary fix**

Dispatch the loop fix for an open loop finding on `src/format.ts` (currently issue **#61**, `[must_fix] formatBytes stops scaling at KB — src/format.ts`; if it is gone, pick another open loop issue whose finding path is `src/format.ts`):

```bash
gh workflow run ai-issue-fix.yml -R agents-market/loop-smoke -f issue_number=61
gh run list -R agents-market/loop-smoke -L 5 --json databaseId,name,status,conclusion
```

Expected: fix/verify/review/publish run; draft PR opens, canary rung records `auto_merge` and `gh pr merge --auto` merges it without a human; record fix PR number and merge commit SHA.

- [ ] **Step 5: Fire the production signal and verify auto-revert**

```bash
jq -n --argjson pr <fix_pr> --arg sha <merge_sha> \
  '{event_type:"loop-canary-signal",client_payload:{schema:1,repo:"agents-market/loop-smoke",pr:$pr,merged_sha:$sha,reason:"deliberate canary live fire",source:"manual-live-fire",signal_id:"canary-live-fire-2026-12-15"}}' \
  | gh api repos/agents-market/loop-smoke/dispatches --input - -X POST
gh run list -R agents-market/loop-smoke -L 5 --json databaseId,name,status,conclusion
```

Expected: `Loop Canary Revert` run succeeds; a revert PR `agentsmarket/revert-pr-<fix_pr>` is created and auto-merged; original PR and its closing issue have the revert comment with marker; artifact `loop-revert-<run>-<attempt>` has receipt `action: "reverted"`. If auto-merge is blocked by missing repo settings/checks, enable what is missing (e.g. branch protection requiring `Test`) and re-dispatch, recording the configuration in the task log.

- [ ] **Step 6: Record proof and commit local branch**

Pull `origin/main`; confirm `git log --oneline -3` shows fix merge + revert merge; record run ids, PR numbers, revert merge SHA for Task 8.

---

### Task 8: Record results in the vault and final verification

**Files:**
- Modify: `Работа/agentsmarket (маркетплейс pipelines)/agentsmarket — Loop: пилот на blockchain, находки и план (12.12.2026).md`
- Modify: `Работа/agentsmarket (маркетплейс pipelines)/_Index.md` (row 42 summary)

- [ ] **Step 1: Final verification commands**

Run in `agents-market/github-workflows`: `python3 scripts/check-loop-fix.py && python3 scripts/check-loop-revert.py && python3 scripts/check-loop-gate.py`.
Run in `web3eco/shared-actions`: `python3 scripts/check_loop_workflows.py && python3 -m pytest -q`.
Run in `agents-market/loop-smoke`: `npm ci && npm test`.
Verify `gh api repos/agents-market/loop-smoke --jq .allow_auto_merge` is true and the revert workflow run/receipt exist.

- [ ] **Step 2: Update the vault note (established workflow)**

Add a dated item after item 23 with: design and plan paths/commits; github-workflows PR/SHA `G`; shared-actions v2.1.0 tag/SHA; loop-smoke live fire fix PR/revert PR/run ids/receipt; updated kill criterion (blockchain still 4/10, machinery released and fired on loop-smoke); update P3 item 13 and the kill criterion table; add new PR/runs links; update `_Index.md` row 42 summary. Do not add/rename tags in the vault.

- [ ] **Step 3: Commit the plan/final docs if not already in the github-workflows PR**

Ensure `docs/plans/loop-canary-implementation.md` is committed on the github-workflows branch (or a follow-up docs PR if the implementation PR was already merged).
