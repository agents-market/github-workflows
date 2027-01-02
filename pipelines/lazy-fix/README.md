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

1. **`analyze_finding`** — is the finding real in the supplied code? The
   quoted lines are the evidence: a missing quote or a claim they do not
   support makes `is_real` false. It also returns `claim_check` (the citation
   and claimed consequence verified independently, with a note) and
   `fix_shape` (local fix, sibling sweep, caller impact or human decision).
   A wrong citation does not make a real defect unreal.
2. **`propose_fix`** — the patch: one to `max_files` edits, each an exact
   `old_snippet` and `new_snippet`, plus an explanation and a test when one is
   asked for. It checks siblings and callers for parity and reliance, states
   the touched function's contract in `contract_check`, and records what it
   compared in `impact` (`siblings`, `callers`, `contract`; `not_supplied`
   when the file was not given). A test asserts the rule across every
   branch/pool/mode, not only the reported symptom. When the finding is not
   mechanically fixable it writes no patch and returns the **proposal**
   instead: problem, two options, cost, risk, acceptance criteria, and what
   would prove it wrong. With `mode: propose` it writes that proposal and no
   patch, whatever the first pass said.

The model gets no tools or repository search: cross-file context travels
only when the caller pre-supplies it.

## When to use

- A `lazy-review` finding is a bug, risk or cleanup one edit answers
- A review loop that turns findings into draft pull requests for a human
- Not for architectural changes or code missing from the checkout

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
    "root_cause": "The SARIF formatter hardcodes tool version '0.4.0'.",
    "file": "src/formatters/sarif.ts",
    "line": 176,
    "explanation": "The constant sets the default for tool.driver.version.",
    "fixable": true,
    "confidence": 0.99,
    "claim_check": {
      "citation": "verified",
      "consequence": "reproduced",
      "note": "src/formatters/sarif.ts:176 emits 0.4.0."
    },
    "fix_shape": {
      "shape": "local",
      "where": "The default belongs in format()."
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
    "contract_check": "format() returns a SARIF log with tool.driver.version from the package; no errors or side effects.",
    "impact": {
      "siblings": "No sibling formatter assembles a different version.",
      "callers": "not_supplied — caller files were not supplied.",
      "contract": "All lines of format() match the contract after the edit."
    },
    "confidence": 0.85
  }
}
```

When the finding is not real or not fixable, `edits` is empty, `confidence`
is 0.0 and the caller stops. When it is real but not mechanically fixable,
`fix` carries a proposal instead of a patch:
`{"adr":{"problem":"…","options":["…","…"],"cost":"…","risk":"…","acceptance_criteria":["…"],"what_kills_it":"…"}}`.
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

The provider key (`MINIMAX_API_KEY` by default) is read from the environment.
`provider` defaults to `minimax` with model `MiniMax-M3`; `opencode` uses the
Go gateway (`OPENCODE_API_KEY`, models such as `deepseek-v4.1-flash` and
`minimax-m3`); `openrouter` takes one key for both halves of the loop.

## Usage in GitHub Actions

`workflows/ai-issue-fix.yml` in `agents-market/github-workflows` is the
reference wiring: it reads a `lazy-review` issue, runs
`agentsmarket pipeline install lazy-fix@<version>` through `pipeline-action`,
applies the edits, runs the tests and opens a draft pull request. Pass the
finding and `source_files` via `inputs_json`, and the provider key in `env`.

## Test findings

A `test` finding asks for a missing assertion. A patch that only adds or
edits tests changes no behaviour and is refused by the caller: the test must
fail on the old code, so the patch carries the fix it exposes. When the code
already behaves correctly, the analysis says `fixable: false`.

## What it will not do

- **It does not invent a file.** Missing code makes `fixable: false`.
- **It does not write a diff.** The caller applies the exact snippets.
- **It does not open anything.** No token, no branch, no pull request.
- **It does not exceed `max_files`.** Larger changes are out of scope.
- **It does not open a test-only pull request.** A test that passes on the
  old code guards nothing, so coverage-only findings get `fixable: false`.

## Pricing

Free to download. A run costs the tokens of two model calls on the chosen
provider; the default `MiniMax-M3` run is a few cents.

## License

MIT — see `LICENSE` in the repository root.
