# Detector notes

False negatives and false positives found while writing the first TS/JS pack,
and the shape each rule deliberately keeps out of scope.

## doc-comment-mismatch

- Only a doc comment immediately adjacent to the function counts. A comment
  separated by another statement belongs to whatever it is attached to, and is
  not reported.
- The rule looks for an explicit identifier in the comment (backticked, or
  camelCase/snake_case with an internal capital or underscore), not English
  prose. `Formats a price` is prose; `formatPrice` is an identifier.
- Parameter names are ignored so `@param input` does not flag a function whose
  comment mentions its own parameter.

## lenient-number-parse

- The argument heuristic targets wire names (`raw`, `header`, `query`,
  `input`, `env`, `body`, `payload`, ...) and request/header/env accessors.
  Numeric domain values (`count`, `offset`) are not reported by this rule.
- `parseInt(x, 10)` is still lenient (`parseInt('12abc', 10) === 12`); an
  explicit radix is not treated as a full-string guard. A regex/digit guard is.
- A full-string guard before the call suppresses the row. `!isNaN(Number(x))`
  is not considered a guard because `Number('')` is `0`, not `NaN`.
- Comments and string literals are not inspected: parse the AST, never grep
  every text occurrence.

## float-base-units

- Identifier words are split on camelCase and underscores so `amountWei` and
  `maxFeePerGasGwei` match while `weight` does not.
- BigInt and decimal-string helpers are the safe shape and are not reported.

## unbounded-accumulation

- A fixed numeric loop bound (`i < 10`) is not unbounded; `for await`, loops
  over stream/line/data/row-like names and `.on('data'|'line'|'message')`
  handlers are checked.
- A length/size cap anywhere in the loop or stream handler body suppresses the
  row. Cap checks must be in the same body as the accumulation.
- Number-of-items counters (`total += line.length` to a numeric-named variable)
  are not string accumulation.

## in-place-file-write

- Only writers over state/config-looking paths are reported. Log paths,
  append flags (`flags: 'a'`) and temp-file targets are excluded.
- Any `rename`/`renameSync` in the same function marks the write as the
  temp+rename shape.
- `appendFile`/`appendFileSync` are not in the writer set at all: append-only
  logs are not in scope.

## Relation to existing lint

These rules target runtime defect shapes, not formatting or type errors.
ESLint and tsc do not report parseInt/Number leniency on request values,
precision loss on token base units, unbounded stream accumulation, or
non-atomic state-file writes without project-specific rules. Semgrep/CodeQL
could express some of these checks, but no comparison measurement has been
recorded on the watched repositories yet; that comparison belongs to the
summary-only pilot before any rule is promoted to inline. The fixtures here
prove the detector behaviour, not precision on real TS/JS repositories.

## Policy

See `tests/detectors/POLICY.md`. No rule has a TS/JS measurement yet; all are
summary-only until the pilot records one.
