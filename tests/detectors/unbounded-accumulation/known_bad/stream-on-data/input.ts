export function collect(stream: NodeJS.ReadableStream) {
  const parts: Buffer[] = [];
  stream.on('data', (chunk: Buffer) => {
    parts.push(chunk);
  });
  return parts;
}
