export function parseNonce(header: string) {
  if (!/^[0-9a-f]+$/i.test(header)) throw new Error('bad nonce');
  return parseInt(header, 16);
}
