#!/usr/bin/env node
// parseInt/parseFloat/Number/unary + over an untrusted wire/request/env
// string without a full-string guard. parseInt('12abc') is 12 and Number('')
// is 0; only a guard that rejects the whole string closes that. Summary-only
// until measured on real pull requests.
import { runDetector } from './_common.mjs';
import { lineOf, loadTypescript, parseSource } from './_ts.mjs';

const UNTRUSTED_SOURCE = new RegExp([
  'process\\.env\\b', 'import\\.meta\\.env\\b', 'Deno\\.env\\b',
  '\\benv\\.[A-Za-z_$][\\w$]*', '\\benv\\[',
  'headers?\\.get\\s*\\(', '\\.headers?\\s*\\[', '\\.headers?\\.',
  'req\\.(?:headers|query|params|body)\\b',
  'request\\.(?:headers|query|params|body)\\b',
  'url\\.searchParams\\b', 'searchParams\\.get\\s*\\(',
  'params\\.get\\s*\\(', 'ctx\\.(?:query|params|headers)\\b',
].join('|'), 'i');

const UNTRUSTED_NAME = /(raw|text|input|string|str|header|query|param|body|wire|cookie|token|payload|search|form)/i;

function identifiersIn(text) {
  const found = [];
  for (const match of text.matchAll(/\b[A-Za-z_$][\w$]*\b/g)) {
    if (!found.includes(match[0])) found.push(match[0]);
  }
  return found;
}

function isUntrusted(argText) {
  if (UNTRUSTED_SOURCE.test(argText)) return true;
  return identifiersIn(argText).some((name) => UNTRUSTED_NAME.test(name));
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

function hasFullStringGuard(beforeText, argText) {
  const ids = identifiersIn(argText);
  if (ids.length === 0) return false;
  const lines = beforeText.split(/\r?\n/).slice(-20);
  const recent = lines.join('\n');
  for (const id of ids) {
    const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    if (new RegExp(`\\.(?:test|match)\\s*\\([^\\n]*\\b${escaped}\\b`).test(recent)) {
      const window = recent.split(/\r?\n/).filter((line) => new RegExp(`\\b${escaped}\\b`).test(line));
      if (window.some((line) => line.includes('^') || line.includes('\\d') || line.includes('[0-9]'))) {
        return true;
      }
    }
    const regexGuard = new RegExp(
      `/\\^[^/\\n]*(?:\\\\d|\\[0-9)[^/\\n]*\\$/i?\\.test\\s*\\(\\s*(?:String\\s*\\()?\\s*${escaped}\\b`);
    if (regexGuard.test(recent)) return true;
    if (new RegExp(`\\b(?:isDigits|isNumeric|isIntegerString)\\s*\\(\\s*${escaped}\\b`).test(recent)) {
      return true;
    }
  }
  return false;
}

function detect(text, { file }) {
  const ts = loadTypescript();
  const sf = parseSource(ts, file, text);
  const rows = [];

  const consider = (node, name, argText, argNode) => {
    if (!argText || !isUntrusted(argText)) return;
    // A literal is not a wire value; and a literal rejection is not this rule.
    if (ts.isStringLiteral(argNode) || ts.isNumericLiteral(argNode)) return;
    const fn = containingFunction(ts, node);
    const start = fn ? fn.getStart(sf) : 0;
    const before = text.slice(start, node.getStart(sf));
    if (hasFullStringGuard(before, argText)) return;
    rows.push({
      line: lineOf(sf, node),
      message: `${name} on an untrusted string; validate the full string before parsing`,
    });
  };

  const visit = (node) => {
    if (ts.isCallExpression(node)) {
      let name = null;
      const callee = node.expression;
      if (ts.isIdentifier(callee)
        && ['Number', 'parseInt', 'parseFloat'].includes(callee.text)) {
        name = callee.text;
      } else if (ts.isPropertyAccessExpression(callee)
        && ts.isIdentifier(callee.expression)
        && callee.expression.text === 'Number'
        && ['parseInt', 'parseFloat'].includes(callee.name.text)) {
        name = `Number.${callee.name.text}`;
      }
      if (name && node.arguments.length > 0) {
        const arg = node.arguments[0];
        consider(node, name, arg.getText(sf), arg);
      }
    } else if (ts.isPrefixUnaryExpression(node)
      && node.operator === ts.SyntaxKind.PlusToken) {
      consider(node, 'unary +', node.operand.getText(sf), node.operand);
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return rows;
}

runDetector(detect);
