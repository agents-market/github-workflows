import { truncateSync } from 'node:fs';

export function resetConfig() {
  truncateSync('config.json', 0);
}
