export function readPort(env: Record<string, string | undefined>) {
  const raw = env.PORT ?? '';
  if (!/^\d+$/.test(raw)) throw new Error('bad port');
  return Number(raw);
}
