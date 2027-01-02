# Deterministic detector policy

Report-only in v1. Findings never block a status check and never fail a pull
request.

## Summary-only by default

Every detector starts with `"inline": false` in
`scripts/detectors/manifest.json`. Rows from a summary-only detector appear in
the sticky summary comment grouped by detector with counts, and in the step
summary; they are never posted as inline review comments.

## Inline admission rule

A detector may set `"inline": true` only when both are true:

1. It has fixture coverage: at least one `known_bad/<case>` and a paired
   `known_good/<case>` (the fixed variant of the same case), enforced by
   `scripts/detector_fixtures.py` and `scripts/check-detectors.py`.
2. It has a recorded precision measurement on real pull requests in
   `tests/detectors/precision.json`:
   - at least 10 reviewed rows;
   - 100% confirmed defects (or an owner-approved threshold recorded with
     `owner_approved_threshold` and `owner_approval`);
   - the repository/PR range and the date of the measurement.

The allowlist is code plus a test: `scripts/check-detectors.py` validates every
manifest entry, and a rule flipped to `inline` without fixtures or a qualifying
precision record fails the check.

## Current measurements

All five rules in the first pack are summary-only. None has a recorded TS/JS
measurement yet; the V-language precision observation from review-tools is not
a measurement on these repositories. The pilot runs summary-only for roughly
four weeks / at least 100 pull requests and records rows, reviewed rows,
confirmed defects, false positives and runtime per rule before any rule is
promoted. `doc-comment-mismatch` is the first inline candidate once measured;
security-adjacent rules stay summary-only until measured.

## Scope

These detectors do not replace ESLint, TypeScript, Semgrep or CodeQL. Each of
the five rules targets a concrete runtime defect class with fixtures; none
claims precision on TS/JS repositories before the pilot measures it.
