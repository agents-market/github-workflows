#!/usr/bin/env node
// A JS number conversion or Math operation on a token base-unit amount
// (wei/gwei/lamports/satoshi). Above 2^53 an IEEE-754 double can no longer
// represent every unit; keep base units as bigint or decimal strings.
import { runDetector } from './_common.mjs';
import { lineOf, loadTypescript, parseSource } from './_ts.mjs';

const UNIT_WORDS = new Set([
  'wei', 'gwei', 'lamport', 'lamports', 'satoshi', 'satoshis',
]);

function wordsOf(identifier) {
  return identifier
    .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter(Boolean);
}

function hasBaseUnit(text) {
  if (/\b(?:base_?units?|atomic_?units?)\b/i.test(text)) return true;
  const ids = text.match(/[A-Za-z_$][\w$]*/g) || [];
  for (const id of ids) {
    if (wordsOf(id).some((word) => UNIT_WORDS.has(word))) return true;
  }
  return false;
}

function isNumericLiteral(ts, node) {
  return ts.isNumericLiteral(node);
}

function detect(text, { file }) {
  const ts = loadTypescript();
  const sf = parseSource(ts, file, text);
  const rows = [];

  const consider = (node, argNode, label) => {
    if (!argNode || isNumericLiteral(ts, argNode)) return;
    const argText = argNode.getText(sf);
    if (!hasBaseUnit(argText)) return;
    rows.push({
      line: lineOf(sf, node),
      message: `${label} on a base-unit amount loses precision above 2^53`,
    });
  };

  const visit = (node) => {
    if (ts.isCallExpression(node)) {
      const callee = node.expression;
      if (ts.isIdentifier(callee)
        && ['Number', 'parseFloat', 'parseInt'].includes(callee.text)) {
        consider(node, node.arguments[0], callee.text);
      } else if (ts.isPropertyAccessExpression(callee)) {
        const prop = callee.name.text;
        if (ts.isIdentifier(callee.expression) && callee.expression.text === 'Number'
          && ['parseFloat', 'parseInt'].includes(prop)) {
          consider(node, node.arguments[0], `Number.${prop}`);
        } else if (ts.isIdentifier(callee.expression)
          && callee.expression.text === 'Math'
          && ['floor', 'round', 'ceil', 'trunc', 'abs', 'max', 'min', 'pow', 'sqrt'].includes(prop)) {
          for (const arg of node.arguments) {
            consider(node, arg, `Math.${prop}`);
          }
        }
      }
    } else if (ts.isPrefixUnaryExpression(node)
      && node.operator === ts.SyntaxKind.PlusToken) {
      consider(node, node.operand, 'unary +');
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return rows;
}

runDetector(detect);
