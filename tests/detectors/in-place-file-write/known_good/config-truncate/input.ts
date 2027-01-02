import { renameSync, writeFileSync } from 'node:fs';

export function resetConfig() {
  const tmp = 'config.json.tmp';
  writeFileSync(tmp, '{}');
  renameSync(tmp, 'config.json');
}
