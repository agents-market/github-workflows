export function contentLength(headers: Headers) {
  const raw = headers.get('content-length');
  return parseInt(raw as string, 10);
}
