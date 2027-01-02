export function feeInGwei(fee: { maxFeePerGasGwei: string }) {
  return parseFloat(fee.maxFeePerGasGwei);
}
