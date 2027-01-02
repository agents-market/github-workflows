export function parseNonce(header: string) {
  return parseInt(header, 16);
}
