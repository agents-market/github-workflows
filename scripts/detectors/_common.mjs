// Shared contract of one deterministic detector.
//
//   node <detector>.mjs <file> <base_copy_or_empty>
//
// A detector reads the head file and the base copy of the same file, prints
// `line <n>: <message>` for every violation that is new compared to the base
// copy, exits 0 when clean, 1 when it reported a row and 2 on an input or
// internal error. Exit 2 is always an error, never clean.
import { readFileSync } from 'node:fs';

export function linesOf(text) {
  return String(text || '').split(/\r?\n/);
}

function defaultKey(item, lines) {
  const source = (lines[item.line - 1] || '').trim();
  return `${item.message}\u0000${source}`;
}

export function runDetector(detect) {
  try {
    const file = process.argv[2];
    const basePath = process.argv[3] || '';
    if (!file) {
      process.stderr.write('usage: <file> <base_copy_or_empty>\n');
      process.exit(2);
    }
    let text;
    let base = '';
    try {
      text = readFileSync(file, 'utf8');
    } catch (error) {
      throw new Error(`cannot read ${file}: ${error.message}`);
    }
    if (basePath) {
      try {
        base = readFileSync(basePath, 'utf8');
      } catch (error) {
        throw new Error(`cannot read base copy ${basePath}: ${error.message}`);
      }
    }
    const headLines = linesOf(text);
    const baseLines = linesOf(base);
    const head = detect(text, { file }) || [];
    const baseFindings = base ? (detect(base, { file }) || []) : [];
    const swallowed = new Map();
    for (const item of baseFindings) {
      const key = item.key || defaultKey(item, baseLines);
      swallowed.set(key, (swallowed.get(key) || 0) + 1);
    }
    const rows = [];
    const seen = new Set();
    for (const item of head) {
      const line = Number(item.line);
      if (!Number.isInteger(line) || line < 1) continue;
      const key = item.key || defaultKey({ ...item, line }, headLines);
      if ((swallowed.get(key) || 0) > 0) {
        swallowed.set(key, swallowed.get(key) - 1);
        continue;
      }
      const message = String(item.message || '').trim();
      if (!message) continue;
      const dedupe = `${line}|${message}`;
      if (seen.has(dedupe)) continue;
      seen.add(dedupe);
      rows.push({ line, message });
    }
    rows.sort((a, b) => a.line - b.line || a.message.localeCompare(b.message));
    if (rows.length === 0) process.exit(0);
    for (const row of rows) process.stdout.write(`line ${row.line}: ${row.message}\n`);
    process.exit(1);
  } catch (error) {
    process.stderr.write(`error: ${error instanceof Error ? error.message : String(error)}\n`);
    process.exit(2);
  }
}

export function lineNumberAt(text, index) {
  return text.slice(0, index).split(/\r?\n/).length;
}
