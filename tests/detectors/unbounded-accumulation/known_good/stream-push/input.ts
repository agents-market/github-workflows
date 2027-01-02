export async function collect(stream: AsyncIterable<Uint8Array>) {
  const chunks: Uint8Array[] = [];
  for await (const chunk of stream) {
    if (chunks.length >= 1000) throw new Error('too many chunks');
    chunks.push(chunk);
  }
  return chunks;
}
