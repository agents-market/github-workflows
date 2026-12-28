export function readPort(env: Record<string, string | undefined>) {
  return Number(env.PORT);
}
