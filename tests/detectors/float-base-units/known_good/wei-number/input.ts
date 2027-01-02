export function wholeTokens(transfer: { amountWei: string }) {
  return BigInt(transfer.amountWei) / 10n ** 18n;
}
