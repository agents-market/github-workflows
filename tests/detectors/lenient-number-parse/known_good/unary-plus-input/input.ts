export function parseLimit(input: string) {
  if (!/^\d+$/.test(input)) throw new Error('bad limit');
  return +input;
}
