#!/usr/bin/env node
// A changed function whose adjacent doc comment explicitly names a different
// identifier (for example a function inserted between a doc comment and its
// target, or a comment copied with its old name). Summary-only until measured.
import { runDetector } from './_common.mjs';
import { lineOf, loadTypescript, parseSource } from './_ts.mjs';

const STOP_WORDS = new Set([
  'TypeScript', 'JavaScript', 'GitHub', 'GitLab', 'BigInt', 'WebSocket',
  'ArrayBuffer', 'Uint8Array', 'Int32Array', 'Float64Array', 'DataView',
  'DateTime', 'MiniMax', 'OpenAI', 'OpenCode', 'OpenRouter',
]);

function commentBody(text, range) {
  const raw = text.slice(range.pos, range.end);
  return raw
    .replace(/^\/\*+/, '')
    .replace(/\*+\/$/, '')
    .split(/\r?\n/)
    .map((line) => line.replace(/^\s*\*\s?/, '').trim())
    .join(' ')
    .trim();
}

function leadingDocComment(ts, text, node) {
  const ranges = ts.getLeadingCommentRanges(text, node.getFullStart()) || [];
  const last = ranges[ranges.length - 1];
  if (!last) return null;
  const raw = text.slice(last.pos, last.end);
  if (!raw.startsWith('/**')) return null;
  const between = text.slice(last.end, node.getStart());
  if (between.trim() !== '') return null;
  return last;
}

function identifierCandidates(body) {
  const candidates = [];
  const push = (value) => {
    if (value && !STOP_WORDS.has(value) && !candidates.includes(value)) {
      candidates.push(value);
    }
  };
  // A backticked value (`unverified`) is not a function name; only a
  // code-shaped identifier or an explicit call shape counts.
  for (const match of body.matchAll(/`([A-Za-z_$][\w$]*)(\(\))?`/g)) {
    const name = match[1];
    const shaped = /[a-z][a-z0-9]*[A-Z]|[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[A-Z][a-z0-9]+[A-Z]/.test(name);
    if (match[2] || shaped) push(name);
  }
  for (const match of body.matchAll(
    /\b([a-z][a-zA-Z0-9]*[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b/g)) {
    push(match[1]);
  }
  return candidates;
}

function detect(text, { file }) {
  const ts = loadTypescript();
  const sf = parseSource(ts, file, text);
  const rows = [];

  const checkFunction = (node, nameNode, parameters) => {
    if (!nameNode) return;
    const name = nameNode.text || nameNode.getText(sf);
    if (!name) return;
    const range = leadingDocComment(ts, text, node);
    if (!range) return;
    const body = commentBody(text, range);
    if (!body) return;
    const params = new Set((parameters || []).map((param) => {
      if (ts.isIdentifier(param.name)) return param.name.text;
      return param.name.getText(sf);
    }));
    const candidates = identifierCandidates(body);
    const other = candidates.find((candidate) =>
      candidate !== name && !params.has(candidate));
    if (!other) return;
    rows.push({
      line: lineOf(sf, node),
      message: `doc comment names \`${other}\`, not \`${name}\``,
    });
  };

  const visit = (node) => {
    if (ts.isFunctionDeclaration(node) && node.name) {
      checkFunction(node, node.name, node.parameters);
    } else if (ts.isMethodDeclaration(node) && node.name) {
      checkFunction(node, node.name, node.parameters);
    } else if (ts.isVariableStatement(node)) {
      for (const decl of node.declarationList.declarations) {
        if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
        if (!ts.isArrowFunction(decl.initializer)
          && !ts.isFunctionExpression(decl.initializer)) continue;
        // The doc comment sits before the `const`, not before the arrow.
        checkFunction(node, decl.name, decl.initializer.parameters);
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return rows;
}

runDetector(detect);
