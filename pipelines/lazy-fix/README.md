---
name: lazy-fix
version: 0.2.0
description: 'Turns one review finding into one mechanical patch and, when asked, a test — the exact old snippet and its replacement, for the caller to apply. When it cannot be patched — or the caller asks for a proposal — it returns the proposal a human decides on. Knows nothing about GitHub.'
license: MIT
author: agentsmarket-team
price_usdc: 0
call_price_usdc: 0
tags: [autofix, code-review, devtool, lazy-review]
public_preview: A review finding → the smallest patch that answers it, as snippets the caller applies.
---

# lazy-fix

One finding from [`lazy-review`](../lazy-review) arrives with the code it
points at. This pipeline decides whether the finding is real and returns the
smallest patch that answers it.

It is ignorant of GitHub on purpose. It does not open a branch, write a
commit or file a pull request; it returns the texts to replace and the texts
that replace them, and the caller applies them.

## The two stages

1. **`analyze_finding`** — is the finding real in the code it was given? The
   quoted lines are the evidence: when they are not in the file, or do not
   support the claim, `is_real` is false and there is nothing to fix. It also
   records `claim_check` (the reviewer's citation and claimed consequence
   verified independently, with a note) and `fix_shape` (where the invariant
   belongs: local fix, sibling sweep, caller impact or a human decision). A
   wrong citation or unreachable consequence does not make a real defect
   unreal.
2. **`propose_fix`** — the patch: one to `max_files` edits, each an exact
   `old_snippet` and its `new_snippet`, plus an explanation and a test when
   one is asked for. Before editing it checks sibling functions and callers
   for parity and reliance, and after editing it states the touched
   function's full contract in `contract_check` and records what it compared
   in `impact` (`siblings`, `callers`, `contract`) — or `not_supplied` when
   the file was not given. A general invariant test asserts the rule across
   every branch/pool/mode, not only the reported symptom. When the finding
   is not mechanically fixable it writes no patch and returns the
   **proposal** instead: the problem, two options, the cost, the risk, the
   acceptance criteria, and what would prove it wrong. With `mode: propose`
   it writes that proposal and no patch, whatever the first pass said.

The first stage takes the second one's decision as given: one finding, one
fix, no second problem. The model stays a plain call over the supplied files:
it gets no tools and no repository search; callers and cross-file siblings
only travel when the caller pre-supplies them, and the model reports
`not_supplied` for what it could not see.

## When to use

- A `lazy-review` finding is a bug, a risk or a cleanup that one edit answers
- A review loop that turns findings into pull requests for a human to merge
- A nightly "fix what the review found" job on a repository you own

Not for a finding that needs an architectural change, and not for one whose
quoted code is no longer in the checkout: the pipeline says so instead of
inventing a patch — for the first, it returns the proposal.

## Configuration

| Input | Type | Default | Description |
|-------|------|---------|-------------|
| `finding` | object | **required** | One finding from `lazy-review`: `{id, severity, category, title, location, path, start_line, end_line, snippet, snippet_hash, what, problem, fix, if_skipped}` |
| `source_files` | object | **required** | `{path: contents}` — the files the finding points at, including the tests that cover them |
| `repo_context` | string (0..4000 chars) | `""` | What the project is, the conventions, how tests are run |
| `require_test` | boolean | `true` | Whether a fix without a test may become a pull request |
| `max_files` | integer | `2` | How many files one fix may touch |
| `mode` | enum | `patch` | `propose` asks for the decision a human has to make, not for a patch |
| `provider` | enum | `minimax` | `minimax` / `openrouter` / `opencode` / `openai` / `anthropic` / `replicate` |
| `model` | string | `MiniMax-M3` | The model for this run — must be one the chosen provider carries |

`max_files` is 2 for a reason: a behaviour change that an existing test
asserts needs the source **and** that test. The caller passes the covering
tests in `source_files`.

## Output envelope

```json
{
  "analysis": {
    "is_real": true,
    "root_cause": "The SARIF formatter hardcodes the tool version as '0.4.0' instead of the action version.",
    "file": "src/formatters/sarif.ts",
    "line": 176,
    "explanation": "The quoted constant is used as the default for tool.driver.version.",
    "fixable": true,
    "confidence": 0.99,
    "claim_check": {
      "citation": "verified",
      "consequence": "reproduced",
      "note": "src/formatters/sarif.ts:176 emits the literal 0.4.0 while the package is newer."
    },
    "fix_shape": {
      "shape": "local",
      "where": "The default belongs in format() where the tool version is assembled."
    }
  },
  "fix": {
    "edits": [
      {
        "file": "src/formatters/sarif.ts",
        "old_snippet": "const TOOL_VERSION_DEFAULT = '0.4.0';",
        "new_snippet": "const TOOL_VERSION_DEFAULT = ACTION_VERSION;"
      }
    ],
    "explanation": "The default version now comes from the built package.",
    "test_path": "",
    "test_content": "",
    "contract_check": "format() takes no inputs and returns a SARIF log whose tool.driver.version is the built package version; no errors, no side effects. Checked the default constant and every use of TOOL_VERSION_DEFAULT.",
    "impact": {
      "siblings": "No sibling formatter in the supplied file assembles a different version.",
      "callers": "not_supplied — caller files were not supplied.",
      "contract": "All lines of format() match the stated contract after the edit."
    },
    "confidence": 0.85
  }
}
```

When the analysis says the finding is not real or not fixable, `edits` is
empty and `confidence` is 0.0. The caller stops.

When the finding is real but not mechanically fixable, `fix` carries the
proposal instead of a patch:

```json
"adr": {"problem": "…", "options": ["…", "…"], "cost": "…", "risk": "…",
        "acceptance_criteria": ["…"], "what_kills_it": "…"}
```

The proposal is for the caller to read, not to apply.

## The rule the caller enforces

- Every `old_snippet` must occur in its file **exactly once**. The caller
  replaces that text and refuses the edit when it is not there byte for byte.
- The edit that answers the finding must change the line the analysis named.
  An edit that only adds an import, a comment or a helper is refused.
- `test_path` is only for a test that does not exist yet. When the covering
  test exists, it is edited through `edits[]`, not duplicated.
- A new test outside the repository's test glob never runs. The caller
  refuses it instead of counting a green run that tested nothing.

The test gate is the point of the loop: a false fix with high confidence is
dropped by a failing test, not by a second model opinion.

## Installation

```bash
agentsmarket pipeline install lazy-fix
# → .agentsmarket/pipelines/lazy-fix@<version>/{pipeline.yaml, README.md, metadata.json}
```

`MINIMAX_API_KEY` (or the key of the chosen provider) is read from the
environment. The provider is the `provider` input and the model is the
`model` input — `minimax` and `MiniMax-M3` by default.

`opencode` is the Go gateway (`OPENCODE_API_KEY`, models such as
`deepseek-v4.1-flash` and `minimax-m3`); `openrouter` takes one key for both
halves of the loop.

## Usage in GitHub Actions

```yaml
- name: Install the fixer
  run: agentsmarket pipeline install lazy-fix@<version>

- name: Run the fixer
  uses: agents-market/pipeline-action@<sha> # v0.6.0
  env:
    MINIMAX_API_KEY: ${{ secrets.MINIMAX_API_KEY }}
  with:
    provider: minimax
    model: MiniMax-M3
    pipeline_file: .agentsmarket/pipelines/lazy-fix@<version>/pipeline.yaml
    inputs_json: '{"finding":{...},"source_files":{"src/x.ts":"..."}}'
```

The reference wiring is `workflows/ai-issue-fix.yml` in
`agents-market/github-workflows`: it reads a `lazy-review` issue, runs this
pipeline, applies the edits, runs the tests, and opens a draft pull request.

## Test findings

A finding whose `category` is `test` says a behaviour is not asserted. The
patch is green before it is offered, so the test has to fail on the code as it
is now — which means the same patch carries the fix the missing test exposes.
A patch that only adds or edits tests changes no behaviour and is refused by
the caller. When the code already behaves correctly, a test would be green on
the old code; the analysis says `fixable: false` instead of spending an
attempt.

## What it will not do

- **It does not invent a file.** If the finding points at code that was not
  given, `fixable` is false and the explanation says what is missing.
- **It does not write a diff.** A model-written diff does not apply; the
  caller applies the snippets and owns the patch.
- **It does not open anything.** No token, no branch, no pull request.
- **It does not raise its own ceiling.** `max_files` bounds the diff; a fix
  that needs more files is out of scope for this version.
- **It does not open a test-only pull request.** A test that passes on the old
  code guards nothing, so a finding that only asks for coverage is answered
  with `fixable: false`, not with a patch.

## Pricing

Free to download. A run costs the tokens of two model calls on the chosen
provider; the default `MiniMax-M3` run is a few cents.

## License

MIT — see `LICENSE` in the repository root.
