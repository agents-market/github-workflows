#!/usr/bin/env node
// TypeScript AST work for the proof gate's probes (loop#57).
//
//   node loop-probe-ast.mjs mutants <outdir> <base-file-or-empty> <head-file> <relpath>
//   node loop-probe-ast.mjs siblings <base-file-or-empty> <head-file> <relpath>
//
// The parser is not a consumer dependency: it comes from the repository under
// test when it has one, from PROBE_TYPESCRIPT_DIR when the workflow installed
// a pinned copy in the runner temp, or from this checkout's node_modules.
import { createRequire } from 'node:module';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

function loadTypescript(repoDir) {
  const localRequire = createRequire(import.meta.url);
  const candidates = [];
  const envDir = process.env.PROBE_TYPESCRIPT_DIR;
  if (envDir) {
    const resolved = resolve(envDir);
    candidates.push(() => localRequire(join(resolved, 'typescript')));
    candidates.push(() => createRequire(join(resolved, 'x.js'))('typescript'));
    candidates.push(() => createRequire(join(resolved, '..', 'x.js'))('typescript'));
  }
  for (const dir of [repoDir, process.cwd(), dirname(fileURLToPath(import.meta.url))]) {
    if (!dir) continue;
    candidates.push(() => createRequire(join(resolve(dir), 'x.js'))('typescript'));
  }
  for (const load of candidates) {
    try {
      return load();
    } catch {
      // Try the next place a compiler may live.
    }
  }
  return null;
}

function scriptKindFor(ts, fileName) {
  const ext = extname(fileName).toLowerCase();
  if (ext === '.tsx') return ts.ScriptKind.TSX;
  if (ext === '.jsx') return ts.ScriptKind.JSX;
  if (ext === '.js' || ext === '.mjs' || ext === '.cjs') return ts.ScriptKind.JS;
  return ts.ScriptKind.TS;
}

function parse(ts, fileName, text) {
  return ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true,
    scriptKindFor(ts, fileName));
}

function lineOf(sf, node) {
  return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
}

function textOf(sf, node) {
  return node.getText(sf).replace(/\r\n/g, '\n');
}

function compact(text) {
  return text.replace(/\s+/g, ' ').trim();
}

// Functions a changed-file comparison can name: declarations, class methods and
// const-assigned arrow/function expressions. The whole changed function is the
// unit; nested functions are inside it, not separate keys.
function collectFunctions(ts, sf) {
  const out = [];
  const add = (key, name, node) => {
    out.push({ key, name, node, line: lineOf(sf, node), text: textOf(sf, node) });
  };
  for (const stmt of sf.statements) {
    if (ts.isFunctionDeclaration(stmt) && stmt.name) {
      add(stmt.name.text, stmt.name.text, stmt);
    } else if (ts.isClassDeclaration(stmt)) {
      const className = stmt.name ? stmt.name.text : '<class>';
      for (const member of stmt.members) {
        if (ts.isMethodDeclaration(member) && member.name) {
          const method = member.name.getText(sf);
          add(`${className}.${method}`, `${className}.${method}`, member);
        }
      }
    } else if (ts.isVariableStatement(stmt)) {
      for (const decl of stmt.declarationList.declarations) {
        if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
        if (ts.isArrowFunction(decl.initializer) || ts.isFunctionExpression(decl.initializer)) {
          add(decl.name.text, decl.name.text, decl.initializer);
        }
      }
    }
  }
  return out;
}

function functionByKey(functions) {
  const map = new Map();
  for (const fn of functions) map.set(fn.key, fn);
  return map;
}

const COMPARISON_SWAPS = new Map([
  ['<', '<='], ['<=', '<'], ['>', '>='], ['>=', '>'],
  ['==', '!='], ['!=', '=='], ['===', '!=='], ['!==', '==='],
]);
const CLEANUP_NAMES = new Set(['close', 'release', 'unlock', 'clear', 'dispose']);
const APPEND_NAMES = new Set(['push', 'unshift', 'append']);
const ASSIGNMENT_KINDS = new Set([
  'EqualsToken', 'PlusEqualsToken', 'MinusEqualsToken', 'AsteriskAsteriskEqualsToken',
  'AsteriskEqualsToken', 'SlashEqualsToken', 'PercentEqualsToken',
  'LessThanLessThanEqualsToken', 'GreaterThanGreaterThanEqualsToken',
  'GreaterThanGreaterThanGreaterThanEqualsToken', 'AmpersandEqualsToken',
  'BarEqualsToken', 'CaretEqualsToken', 'BarBarEqualsToken', 'AmpersandAmpersandEqualsToken',
  'QuestionQuestionEqualsToken',
]);

function calleeName(ts, node) {
  if (ts.isIdentifier(node)) return node.text;
  if (ts.isPropertyAccessExpression(node) && ts.isIdentifier(node.name)) return node.name.text;
  return null;
}

// Every single-operator mutation inside one changed function. Invalid mutants
// are still returned (valid: false) so the report can count why they skipped.
function candidateMutations(ts, sf, fn, relFile) {
  const out = [];
  const add = (node, start, end, replacement, operator) => {
    const pos = sf.getLineAndCharacterOfPosition(start);
    out.push({
      file: relFile,
      line: pos.line + 1,
      column: pos.character + 1,
      start,
      end,
      replacement,
      operator,
      function: fn.name,
    });
  };
  const visit = (node) => {
    if (ts.isBinaryExpression(node)) {
      const op = node.operatorToken.getText(sf);
      const swapped = COMPARISON_SWAPS.get(op);
      if (swapped) {
        add(node.operatorToken, node.operatorToken.getStart(sf), node.operatorToken.getEnd(),
          swapped, `${op} -> ${swapped}`);
      } else if (op === '&&' || op === '||') {
        const other = op === '&&' ? '||' : '&&';
        add(node.operatorToken, node.operatorToken.getStart(sf), node.operatorToken.getEnd(),
          other, `${op} -> ${other}`);
      }
    }
    if (ts.isPrefixUnaryExpression(node) && node.operator === ts.SyntaxKind.ExclamationToken) {
      const start = node.getStart(sf);
      add(node, start, start + 1, '', 'drop !');
    }
    if (ts.isIfStatement(node)) {
      const cond = node.expression;
      const condText = cond.getText(sf).trim();
      if (condText !== 'true' && condText !== 'false') {
        add(node.expression, cond.getStart(sf), cond.getEnd(), 'true', 'if guard -> true');
        add(node.expression, cond.getStart(sf), cond.getEnd(), 'false', 'if guard -> false');
      }
    }
    if (ts.isAwaitExpression(node)) {
      const start = node.getStart(sf);
      const exprStart = node.expression.getStart(sf);
      if (sf.text.slice(start, exprStart).trim() === 'await') {
        add(node, start, exprStart, '', 'drop await');
      }
    }
    if (ts.isReturnStatement(node)) {
      const parent = node.parent;
      let early = false;
      if (parent) {
        if (ts.isIfStatement(parent) || ts.isIterationStatement(parent, false)) {
          early = true;
        } else if (ts.isBlock(parent)) {
          const index = parent.statements.indexOf(node);
          early = index >= 0 && index < parent.statements.length - 1;
        }
      }
      if (early) {
        add(node, node.getStart(sf), node.getEnd(), ';', 'drop early return');
      }
    }
    if (ts.isExpressionStatement(node)) {
      const expr = node.expression;
      if (ts.isCallExpression(expr)) {
        const name = calleeName(ts, expr.expression);
        if (name && CLEANUP_NAMES.has(name)) {
          add(node, node.getStart(sf), node.getEnd(), ';', `drop cleanup ${name}`);
        } else if (name && APPEND_NAMES.has(name)) {
          add(node, node.getStart(sf), node.getEnd(), ';', `drop append ${name}`);
        }
      } else if (ts.isBinaryExpression(expr)
        && ASSIGNMENT_KINDS.has(ts.SyntaxKind[expr.operatorToken.kind])) {
        const left = expr.left.getText(sf);
        if (!left.startsWith('module.exports') && !left.startsWith('exports.')) {
          add(node, node.getStart(sf), node.getEnd(), ';', 'drop assignment');
        }
      }
    }
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(fn.node, visit);
  return out;
}

function parses(ts, fileName, text) {
  const sf = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true,
    scriptKindFor(ts, fileName));
  if (Array.isArray(sf.parseDiagnostics) && sf.parseDiagnostics.length > 0) return false;
  const result = ts.transpileModule(text, {
    fileName,
    reportDiagnostics: true,
    compilerOptions: {
      allowJs: true,
      checkJs: false,
      jsx: ts.JsxEmit.Preserve,
      target: ts.ScriptTarget.Latest,
      module: ts.ModuleKind.CommonJS,
    },
  });
  return !(result.diagnostics || []).some((d) => d.category === ts.DiagnosticCategory.Error);
}

function commandMutants(ts, args) {
  const [outdir, baseFile, headFile, relFile] = args;
  if (!outdir || !headFile || !relFile) {
    throw new Error('usage: mutants <outdir> <base-file-or-empty> <head-file> <relpath>');
  }
  const headText = readFileSync(headFile, 'utf8');
  const baseText = baseFile && baseFile !== '-' && existsSync(baseFile)
    ? readFileSync(baseFile, 'utf8') : null;
  const headSf = parse(ts, headFile, headText);
  const baseSf = baseText === null ? null : parse(ts, baseFile, baseText);
  const headFunctions = collectFunctions(ts, headSf);
  const baseByKey = functionByKey(baseSf ? collectFunctions(ts, baseSf) : []);
  const changed = headFunctions.filter((fn) => {
    const old = baseByKey.get(fn.key);
    return !old || old.text !== fn.text;
  });

  mkdirSync(outdir, { recursive: true });
  const raw = [];
  for (const fn of changed) {
    raw.push(...candidateMutations(ts, headSf, fn, relFile));
  }
  raw.sort((a, b) => a.line - b.line || a.start - b.start || a.operator.localeCompare(b.operator));

  const candidates = [];
  const ext = extname(headFile);
  raw.forEach((mutation, index) => {
    const mutated = headText.slice(0, mutation.start)
      + mutation.replacement + headText.slice(mutation.end);
    const valid = mutated !== headText && parses(ts, headFile, mutated);
    const candidate = {
      index,
      file: mutation.file,
      line: mutation.line,
      column: mutation.column,
      operator: mutation.operator,
      function: mutation.function,
      valid,
      reason: valid ? '' : 'did not parse',
      mutated_path: '',
    };
    if (valid) {
      const target = join(outdir, `m${index}${ext}`);
      writeFileSync(target, mutated);
      candidate.mutated_path = target;
    }
    candidates.push(candidate);
  });

  return {
    functions: headFunctions.length,
    changed_functions: changed.map((fn) => ({ name: fn.name, line: fn.line })),
    candidates,
  };
}

function refNamesFromExpression(ts, node) {
  const names = new Set();
  const addRoot = (n) => {
    let cur = n;
    while (ts.isPropertyAccessExpression(cur)) cur = cur.expression;
    if (ts.isIdentifier(cur)) names.add(cur.text);
  };
  const walk = (n) => {
    if (ts.isPropertyAccessExpression(n)) {
      addRoot(n);
      return;
    }
    if (ts.isCallExpression(n)) {
      if (n.arguments.length === 0) {
        if (ts.isPropertyAccessExpression(n.expression)) addRoot(n.expression);
      }
      for (const arg of n.arguments) walk(arg);
      return;
    }
    if (ts.isIdentifier(n)) {
      names.add(n.text);
      return;
    }
    ts.forEachChild(n, walk);
  };
  if (node) walk(node);
  return [...names].sort();
}

function collectSignals(ts, sf, fn) {
  const signals = [];
  const visit = (node) => {
    if (ts.isCallExpression(node) && !ts.isAwaitExpression(node.parent)) {
      const callee = compact(node.expression.getText(sf));
      signals.push({
        kind: 'call',
        text: callee,
        display: callee,
        family: refNamesFromExpression(ts, node),
      });
    }
    if (ts.isAwaitExpression(node)) {
      const expression = compact(node.expression.getText(sf));
      signals.push({
        kind: 'await',
        text: `await ${expression}`,
        display: `await ${expression}`,
        family: refNamesFromExpression(ts, node.expression),
      });
    }
    if (ts.isIfStatement(node)) {
      const condition = compact(node.expression.getText(sf));
      signals.push({
        kind: 'condition',
        text: condition,
        display: condition,
        family: refNamesFromExpression(ts, node.expression),
      });
    }
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(fn.node, visit);
  return signals;
}

function signalKey(signal) {
  return `${signal.kind}|${signal.text}`;
}

function referenceNames(ts, fn) {
  const names = new Set();
  const visit = (node) => {
    if (ts.isPropertyAccessExpression(node)) {
      visit(node.expression);
      return;
    }
    if (ts.isIdentifier(node)) {
      names.add(node.text);
      return;
    }
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(fn.node, visit);
  return names;
}

function commandSiblings(ts, args) {
  const [baseFile, headFile, relFile] = args;
  if (!headFile || !relFile) {
    throw new Error('usage: siblings <base-file-or-empty> <head-file> <relpath>');
  }
  const headText = readFileSync(headFile, 'utf8');
  const baseText = baseFile && baseFile !== '-' && existsSync(baseFile)
    ? readFileSync(baseFile, 'utf8') : null;
  const headSf = parse(ts, headFile, headText);
  const baseSf = baseText === null ? null : parse(ts, baseFile, baseText);
  const headFns = collectFunctions(ts, headSf);
  const baseByKey = functionByKey(baseSf ? collectFunctions(ts, baseSf) : []);

  const enriched = headFns.map((fn) => {
    const signals = collectSignals(ts, headSf, fn);
    return {
      ...fn,
      signals,
      signalKeys: new Set(signals.map(signalKey)),
      refs: referenceNames(ts, fn),
    };
  });
  const baseSignals = new Map();
  for (const [key, fn] of baseByKey) {
    const pseudo = { ...fn };
    baseSignals.set(key, new Set(collectSignals(ts, baseSf, pseudo).map(signalKey)));
  }

  const rows = [];
  const seen = new Set();
  for (const changed of enriched) {
    const oldSignals = baseSignals.get(changed.key) || new Set();
    const added = changed.signals.filter((signal) => !oldSignals.has(signalKey(signal)));
    for (const signal of added) {
      if (signal.family.length === 0) continue;
      for (const sibling of enriched) {
        if (sibling.key === changed.key) continue;
        if (!signal.family.some((name) => sibling.refs.has(name))) continue;
        if (sibling.signalKeys.has(signalKey(signal))) continue;
        const dedupe = `${sibling.key}|${signal.kind}|${signal.text}`;
        if (seen.has(dedupe)) continue;
        seen.add(dedupe);
        rows.push({
          file: relFile,
          line: sibling.line,
          sibling: sibling.name,
          changed: changed.name,
          changed_line: changed.line,
          missing: signal.display,
          kind: signal.kind,
        });
      }
    }
  }
  rows.sort((a, b) => a.line - b.line || a.changed_line - b.changed_line
    || a.missing.localeCompare(b.missing));
  return {
    changed_functions: enriched.filter((fn) => {
      const old = baseByKey.get(fn.key);
      return !old || old.text !== fn.text;
    }).map((fn) => ({ name: fn.name, line: fn.line })),
    total: rows.length,
    rows,
  };
}

function main() {
  const [command, ...args] = process.argv.slice(2);
  const repoHint = process.env.PROBE_REPO_DIR || process.cwd();
  const ts = loadTypescript(repoHint);
  if (!ts) {
    process.stderr.write('typescript is not installed; set PROBE_TYPESCRIPT_DIR or install it in the repository\n');
    process.exit(2);
  }
  let result;
  if (command === 'mutants') result = commandMutants(ts, args);
  else if (command === 'siblings') result = commandSiblings(ts, args);
  else {
    process.stderr.write('usage: loop-probe-ast.mjs mutants|siblings ...\n');
    process.exit(2);
  }
  process.stdout.write(JSON.stringify(result) + '\n');
}

try {
  main();
} catch (error) {
  process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
  process.exit(1);
}
