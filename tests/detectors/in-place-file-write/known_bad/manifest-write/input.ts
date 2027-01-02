import { writeFileSync } from 'node:fs';

export function saveManifest(data: string) {
  writeFileSync('manifest.json', data);
}
