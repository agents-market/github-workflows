export function feeInGwei(fee: { maxFeePerGasGwei: string }) {
  return formatUnits(fee.maxFeePerGasGwei, 9);
}
