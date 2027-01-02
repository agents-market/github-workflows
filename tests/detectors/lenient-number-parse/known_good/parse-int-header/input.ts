export function contentLength(headers: Headers) {
  const raw = headers.get('content-length');
  if (!raw || !/^\d+$/.test(raw)) return 0;
  return parseInt(raw, 10);
}
