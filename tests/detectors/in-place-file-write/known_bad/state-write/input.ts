import { writeFileSync } from 'node:fs';

export function saveState(state: unknown) {
  writeFileSync('state.json', JSON.stringify(state));
}
