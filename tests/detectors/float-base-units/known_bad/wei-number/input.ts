export function wholeTokens(transfer: { amountWei: string }) {
  return Number(transfer.amountWei) / 1e18;
}
