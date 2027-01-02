#!/usr/bin/env node
// push/concat/string += inside a loop or stream over an unbounded input with
// no length cap. Memory and latency grow with input; a cap or fixed loop
// bound makes it bounded.
import { runDetector } from './_common.mjs';
import { lineOf, loadTypescript, parseSource } from './_ts.mjs';

const UNBOUNDED_NAME = /(stream|chunks?|lines?|data|records?|rows?|events?|input|body|source|results?|readable|stdin|socket|buffer|bytes|entries|messages?|payload|pages?)/i;
const STREAM_EVENTS = new Set(['data', 'line', 'message', 'chunk', 'readable']);
const CAP_GUARD = /\.(?:length|size|byteLength)\s*(?:>=|>|===?|<|<=)\s*[^;)\n]+/;

function untrustedLoop(ts, sf, node, text) {
  if (ts.isForOfStatement(node)) {
    if (node.awaitModifier) return true;
    return UNBOUNDED_NAME.test(node.expression.getText(sf));
  }
  if (ts.isForInStatement(node)) {
    return UNBOUNDED_NAME.test(node.expression.getText(sf));
  }
  if (ts.isForStatement(node)) {
    // Index loops are only unbounded when their bound reads an unbounded
    // collection; a loop over a selected/bounded list is not a stream.
    const test = node.condition ? node.condition.getText(sf) : '';
    if (!test) return true;
    if (/[<>]=?\s*\d+\b/.test(test)) return false;
    return UNBOUNDED_NAME.test(test);
  }
  if (ts.isWhileStatement(node) || ts.isDoStatement(node)) {
    const test = node.expression.getText(sf);
    return !/[<>]=?\s*\d+\b/.test(test);
  }
  return false;
}

function isAccumulation(ts, node) {
  if (ts.isCallExpression(node)) {
    const callee = node.expression;
    if (ts.isPropertyAccessExpression(callee)) {
      const name = callee.name.text;
      if (['push', 'unshift', 'concat', 'append'].includes(name)) return `\`${name}\``;
    }
    if (ts.isIdentifier(callee) && callee.text === 'Buffer') return null;
    return null;
  }
  if (ts.isBinaryExpression(node)
    && node.operatorToken.kind === ts.SyntaxKind.PlusEqualsToken) {
    const right = node.right;
    if (ts.isNumericLiteral(right)) return null;
    const rightText = right.getText();
    if (/\.length$/.test(rightText)
      && /(?:count|total|sum|length|size|bytes|offset|index)/i.test(node.left.getText())) {
      return null;
    }
    return '`+=`';
  }
  return null;
}

function isBufferConcat(ts, node) {
  if (!ts.isCallExpression(node)) return false;
  const callee = node.expression;
  if (ts.isPropertyAccessExpression(callee)
    && ts.isIdentifier(callee.expression)
    && callee.expression.text === 'Buffer'
    && callee.name.text === 'concat') {
    return true;
  }
  return false;
}

function scanBody(ts, sf, body, report, scopeText) {
  const guarded = CAP_GUARD.test(scopeText);
  const visit = (node) => {
    // A nested loop owns its own scan; not this accumulator.
    if (node !== body && (ts.isForStatement(node) || ts.isForOfStatement(node)
      || ts.isForInStatement(node) || ts.isWhileStatement(node)
      || ts.isDoStatement(node) || ts.isFunctionLike(node))) {
      return;
    }
    const op = isAccumulation(ts, node) || (isBufferConcat(ts, node) ? '`Buffer.concat`' : null);
    if (op && !guarded) {
      report(node, op);
      return;
    }
    ts.forEachChild(node, visit);
  };
  visit(body);
}

function detect(text, { file }) {
  const ts = loadTypescript();
  const sf = parseSource(ts, file, text);
  const rows = [];

  const report = (node, op) => {
    rows.push({
      line: lineOf(sf, node),
      message: `unbounded accumulation (${op}) in loop/stream without a length cap`,
    });
  };

  const visit = (node) => {
    if (ts.isForStatement(node) || ts.isForOfStatement(node)
      || ts.isForInStatement(node) || ts.isWhileStatement(node)
      || ts.isDoStatement(node)) {
      if (untrustedLoop(ts, sf, node, text)) {
        // The loop header can carry the cap (`i < rows.length && kept.length < cap`).
        const scopeText = ts.isForStatement(node)
          ? `${node.condition ? node.condition.getText(sf) : ''}\n${node.statement.getText(sf)}`
          : node.statement.getText(sf);
        scanBody(ts, sf, node.statement, report, scopeText);
      }
    } else if (ts.isCallExpression(node)) {
      const callee = node.expression;
      if (ts.isPropertyAccessExpression(callee)
        && ['on', 'addListener'].includes(callee.name.text)
        && node.arguments.length >= 2
        && ts.isStringLiteral(node.arguments[0])
        && STREAM_EVENTS.has(node.arguments[0].text)
        && ts.isFunctionLike(node.arguments[1])) {
        const handler = node.arguments[1];
        if (handler.body) scanBody(ts, sf, handler.body, report,
          handler.body.getText(sf));
      }
    }
    ts.forEachChild(node, visit);
  };
  visit(sf);
  return rows;
}

runDetector(detect);
