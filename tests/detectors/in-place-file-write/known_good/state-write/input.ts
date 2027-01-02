import { renameSync, writeFileSync } from 'node:fs';

export function saveState(state: unknown) {
  const tmp = 'state.json.tmp';
  writeFileSync(tmp, JSON.stringify(state));
  renameSync(tmp, 'state.json');
}
