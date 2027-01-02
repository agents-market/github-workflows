export function readLines(lines: string[]) {
  let text = '';
  for (const line of lines) {
    if (text.length >= 10000) break;
    text += line;
  }
  return text;
}
