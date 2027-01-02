// The TypeScript compiler API is a tool of the detector runner, not a
// dependency of the repository under review. The workflow installs a pinned
// copy into RUNNER_TEMP and names it with DETECTOR_TYPESCRIPT_DIR; a local
// checkout can also resolve the repo's own node_modules.
import { createRequire } from 'node:module';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export function loadTypescript() {
  const localRequire = createRequire(import.meta.url);
  const candidates = [];
  const envDir = process.env.DETECTOR_TYPESCRIPT_DIR;
  if (envDir) {
    const resolved = resolve(envDir);
    candidates.push(() => localRequire(join(resolved, 'typescript')));
    candidates.push(() => createRequire(join(resolved, 'x.js'))('typescript'));
    candidates.push(() => createRequire(join(resolved, '..', 'x.js'))('typescript'));
  }
  const scriptDir = dirname(fileURLToPath(import.meta.url));
  const roots = [
    process.env.DETECTOR_REPO_DIR,
    resolve(scriptDir, '..'),
    resolve(scriptDir, '..', '..'),
    process.cwd(),
    resolve(process.cwd(), '..'),
  ].filter(Boolean);
  for (const root of roots) {
    candidates.push(() => createRequire(join(root, 'x.js'))('typescript'));
  }
  for (const load of candidates) {
    try {
      return load();
    } catch {
      // Try the next place a compiler may live.
    }
  }
  throw new Error('typescript is not installed; set DETECTOR_TYPESCRIPT_DIR');
}

export function scriptKindFor(ts, fileName) {
  const lower = String(fileName || '').toLowerCase();
  if (lower.endsWith('.tsx')) return ts.ScriptKind.TSX;
  if (lower.endsWith('.jsx')) return ts.ScriptKind.JSX;
  if (lower.endsWith('.js') || lower.endsWith('.mjs') || lower.endsWith('.cjs')) {
    return ts.ScriptKind.JS;
  }
  return ts.ScriptKind.TS;
}

export function parseSource(ts, fileName, text) {
  return ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true,
    scriptKindFor(ts, fileName));
}

export function lineOf(sf, node) {
  return sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
}
