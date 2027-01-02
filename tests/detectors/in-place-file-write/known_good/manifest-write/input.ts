import { rename, writeFile } from 'node:fs';

export async function saveManifest(manifestPath: string, data: string) {
  const tmpPath = `${manifestPath}.tmp`;
  await new Promise((resolve, reject) => {
    writeFile(tmpPath, data, (err) => (err ? reject(err) : resolve(null)));
  });
  await new Promise((resolve, reject) => {
    rename(tmpPath, manifestPath, (err) => (err ? reject(err) : resolve(null)));
  });
}
