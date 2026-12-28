export function collect(stream: NodeJS.ReadableStream) {
  const parts: Buffer[] = [];
  stream.on('data', (chunk: Buffer) => {
    if (parts.length >= 1000) return;
    parts.push(chunk);
  });
  return parts;
}
