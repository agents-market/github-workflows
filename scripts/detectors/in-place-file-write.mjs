#!/usr/bin/env node
// writeFile/writeFileSync/truncate/createWriteStream over a config or state
// file in place. A crash or full disk mid-write leaves a truncated file; the
// safe shape is write a temp file in the same directory then rename it.
// Append-only logs and temp-file writes are excluded.
import { runDetector } from './_common.mjs';
import { lineOf, loadTypescript, parseSource } from './_ts.mjs';

const WRITERS = new Set([
  'writeFile', 'writeFileSync', 'truncate', 'truncateSync', 'createWriteStream',
]);
const STATE_WORDS = /(config|settings?|state|manifest|ledger|store|registry|credentials?|package\.json|database|\.env)/i;
const TEMP_PATH = /(?:\.tmp\b|\.temp\b|\.partial\b|\.new\b|\.swp\b|\btemp(?:Path|File)?\b|\btmp(?:Path|File)?\b)/i;
const LOG_PATH = /(?:\.log\b|\/logs?\/|^logs?\/)/i;

function isAppend(ts, node) {
  for (const arg of node.arguments) {
    if (!ts.isObjectLiteralExpression(arg)) continue;
    for (const prop of arg.properties) {
      if (!ts.isPropertyAssignment(prop) || !ts.isIdentifier(prop.name)) continue;
      if (prop.name.text !== 'flags') continue;
      if (ts.isStringLiteral(prop.initializer)
        && /^a/i.test(prop.initializer.text)) {
        return true;
      }
    }
  }
  return false;
}

function looksLikeStatePath(text) {
  if (!STATE_WORDS.test(text)) return false;
  if (LOG_PATH.test(text)) return false;
  if (TEMP_PATH.test(text)) return false;
  return true;
}

function containingFunction(ts, node) {
  let current = node.parent;
  while (current) {
    if (ts.isFunctionDeclaration(current) || ts.isFunctionExpression(current)
      || ts.isArrowFunction(current) || ts.isMethodDeclaration(current)) {
      return current;
    }
    current = current.parent;
  }
  return null;
}

function hasRenameNearby(ts, sf, text, node) {
  const fn = containingFunction(ts, node);
  const scope = fn ? fn.getText(sf) : text;
  return /\brename(?:Sync)?\s*\(/.test(scope);
}

function detect(text, { file }) {
  const ts = loadTypescript();
  const sf = parseSource(ts, file, text);
  const rows = [];

  const visit = (node) => {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      let name = null;
      if (ts.isIdentifier(callee)) {
        name = callee.text;
      } else if (ts.isPropertyAccessExpression(callee)) {
        name = callee.name.text;
      }
      if (name && WRITERS.has(name) && node.arguments.length > 0) {
        const target = node.arguments[0].getText(sf);
        if (!isAppend(ts, node)
          && looksLikeStatePath(target)
          && !TEMP_PATH.test(target)
          && !hasRenameNearby(ts, sf, text, node)) {
          rows.push({
            line: lineOf(sf, node),
            message: `${name} writes a state/config file in place; write a temp file and rename`,
          });
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return rows;
}

runDetector(detect);
