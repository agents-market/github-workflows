#!/usr/bin/env node
// The lazy-fix contract: required review-respond fields and prompt rules.
//
//   node scripts/check-lazy-fix-contract.mjs [pipeline.yaml]
//
// The pipeline's output_schema is what makes the model's answer include a
// field: a prompt rule alone is forgotten on the next paraphrase. This reads
// the spec and refuses a stage that requires less than it promises, plus the
// mock fixture that must assert the new fields. Point it at an old pipeline
// and it fails — that is the negative control for this check.

import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
let YAML;
try {
  YAML = require('yaml');
} catch (e) {
  console.error('the yaml package is not installed — npm install --no-save yaml');
  console.error(String(e.message || e));
  process.exit(1);
}

const HERE = fileURLToPath(new URL('.', import.meta.url));
const REPO = join(HERE, '..');
const required = (list, name) => Array.isArray(list) && list.includes(name);
const sameSet = (actual, expected) =>
  Array.isArray(actual) && actual.length === expected.length &&
  expected.every((value) => actual.includes(value));

function validateSpec(spec) {
  const problems = [];
  const stages = Object.fromEntries((spec.stages || []).map((s) => [s.id, s]));
  const analyze = stages.analyze_finding;
  const propose = stages.propose_fix;
  if (!analyze) problems.push('missing stage analyze_finding');
  if (!propose) problems.push('missing stage propose_fix');
  if (!analyze || !propose) return problems;

  for (const [label, stage] of [['analyze_finding', analyze], ['propose_fix', propose]]) {
    const schema = stage.output_schema?.properties?.analysis;
    if (!schema) {
      problems.push(`${label}: analysis schema missing`);
      continue;
    }
    for (const field of ['claim_check', 'fix_shape']) {
      if (!required(schema.required, field)) {
        problems.push(`${label}: analysis schema must require ${field}`);
      }
    }
    const claim = schema.properties?.claim_check;
    if (!claim || claim.type !== 'object'
        || !sameSet(claim.required, ['citation', 'consequence', 'note'])) {
      problems.push(`${label}: claim_check must require citation, consequence, note`);
    } else {
      const props = claim.properties || {};
      if (!sameSet(props.citation?.enum, ['verified', 'wrong', 'not_applicable', 'unverifiable'])) {
        problems.push(`${label}: claim_check.citation enum is wrong`);
      }
      if (!sameSet(props.consequence?.enum, ['reproduced', 'not_reproducible', 'unverifiable'])) {
        problems.push(`${label}: claim_check.consequence enum is wrong`);
      }
      if (props.note?.type !== 'string' || !(props.note?.maxLength <= 300)) {
        problems.push(`${label}: claim_check.note must be a string of at most 300 chars`);
      }
    }
    const shape = schema.properties?.fix_shape;
    if (!shape || shape.type !== 'object'
        || !sameSet(shape.required, ['shape', 'where'])) {
      problems.push(`${label}: fix_shape must require shape and where`);
    } else {
      const props = shape.properties || {};
      if (!sameSet(props.shape?.enum,
                   ['local', 'sibling_sweep', 'caller_impact', 'needs_decision'])) {
        problems.push(`${label}: fix_shape.shape enum is wrong`);
      }
      if (props.where?.type !== 'string') {
        problems.push(`${label}: fix_shape.where must be a string`);
      }
    }
  }

  const fix = propose.output_schema?.properties?.fix;
  if (!fix) {
    problems.push('propose_fix: fix schema missing');
  } else {
    for (const field of ['contract_check', 'impact']) {
      if (!required(fix.required, field)) {
        problems.push(`propose_fix: fix schema must require ${field}`);
      }
    }
    if (fix.properties?.contract_check?.type !== 'string') {
      problems.push('propose_fix: fix.contract_check must be a string');
    }
    const impact = fix.properties?.impact;
    if (!impact || impact.type !== 'object'
        || !sameSet(impact.required, ['siblings', 'callers', 'contract'])) {
      problems.push('propose_fix: fix.impact must require siblings, callers, contract');
    } else {
      for (const field of ['siblings', 'callers', 'contract']) {
        if (impact.properties?.[field]?.type !== 'string') {
          problems.push(`propose_fix: fix.impact.${field} must be a string`);
        }
      }
    }
  }

  const analyzeText = `${analyze.system || ''}\n${analyze.prompt || ''}`.toLowerCase();
  const proposeText = `${propose.system || ''}\n${propose.prompt || ''}`.toLowerCase();
  const rules = [
    ['analyze: citation and consequence checked independently',
      /citation/.test(analyzeText) && /consequence/.test(analyzeText)
      && /independent|separate claim/.test(analyzeText)],
    ['analyze: wrong citation or consequence does not make a real defect unreal',
      /(wrong citation|unreachable consequence)/.test(analyzeText)
      && /does not make the defect unreal|still.*is_real|defect/.test(analyzeText)],
    ['analyze: unverifiable instead of asserting',
      /unverifiable/.test(analyzeText) && /do not assert/.test(analyzeText)],
    ['analyze: fix shape and higher-altitude invariant',
      /fix_shape|fix shape/.test(analyzeText)
      && /higher altitude|dispatch-level|dispatch gate/.test(analyzeText)
      && /not given|not supplied/.test(analyzeText)],
    ['analyze: already-fixed or false claim is is_real false with evidence',
      /already contains the fix|already fixed/.test(analyzeText)
      && /claim is false|refuted/.test(analyzeText)
      && /is_real/.test(analyzeText)],
    ['propose: sibling search and parity, or not_supplied',
      /sibling/.test(proposeText) && /parity/.test(proposeText)
      && /not_supplied/.test(proposeText)],
    ['propose: caller impact before narrowing behaviour, or not_supplied',
      /caller/.test(proposeText)
      && /narrows or removes existing behaviour|narrow.*behavio/.test(proposeText)
      && /not_supplied/.test(proposeText)],
    ['propose: one-paragraph contract check on every line',
      /contract_check/.test(proposeText) && /contract/.test(proposeText)
      && /every line/.test(proposeText)],
    ['propose: invariant test asserts the general rule, not only the symptom',
      /invariant/.test(proposeText)
      && /reported symptom/.test(proposeText)
      && /both or all|both pools|all pools|branches/.test(proposeText)],
    ['propose: output names contract_check and impact fields',
      /contract_check/.test(proposeText) && /impact/.test(proposeText)
      && /siblings/.test(proposeText) && /callers/.test(proposeText)],
  ];
  for (const [name, ok] of rules) {
    if (!ok) problems.push(`prompt rule missing: ${name}`);
  }
  return problems;
}

function validateFixture(fixturePath) {
  const problems = [];
  const fixture = YAML.parse(readFileSync(fixturePath, 'utf8'));
  const paths = new Set((fixture.assertions || []).map((a) => a.path));
  for (const path of [
    'analyze_finding.analysis.claim_check',
    'analyze_finding.analysis.fix_shape',
    'propose_fix.analysis.claim_check',
    'propose_fix.fix.contract_check',
    'propose_fix.fix.impact',
  ]) {
    if (!paths.has(path)) problems.push(`fixture is missing assertion ${path}`);
  }
  return problems;
}

const specPath = process.argv[2]
  ? process.argv[2]
  : join(REPO, 'pipelines', 'lazy-fix', 'pipeline.yaml');
let spec;
try {
  spec = YAML.parse(readFileSync(specPath, 'utf8'));
} catch (e) {
  console.error(`FAIL cannot read ${specPath}: ${e.message || e}`);
  process.exit(1);
}

const problems = validateSpec(spec);
if (!process.argv[2]) {
  problems.push(...validateFixture(join(REPO, 'pipelines', 'lazy-fix', 'test.yaml')));
  const readme = readFileSync(join(REPO, 'pipelines', 'lazy-fix', 'README.md'), 'utf8');
  const front = /^---\n[\s\S]*?^version:\s*([^\s]+)/m.exec(readme);
  if (!front || front[1] !== spec.version) {
    problems.push('README version does not match pipeline.yaml');
  }
}

if (problems.length) {
  for (const problem of problems) console.log(`FAIL ${problem}`);
  console.log(`\n${problems.length} lazy-fix contract problem(s).`);
  process.exit(1);
}
console.log(`ok   lazy-fix ${spec.version}: claim_check, fix_shape, contract_check, impact and rules are required`);
