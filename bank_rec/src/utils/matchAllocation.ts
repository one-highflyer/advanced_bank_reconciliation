import type { BankTransaction, MatchCandidate, MatchVoucherSelection, TransactionDirection } from "@/types/bankRec";

// Remove floating-point noise when an amount is split between several rows.
const round = (amount: number) => Number(amount.toFixed(9));

export function isFullyAllocated(transaction: BankTransaction, selected: number) {
  return round(Math.abs(transaction.allocated_amount + selected)) === Math.abs(transaction.amount);
}

export function isOffset(row: MatchCandidate, direction?: TransactionDirection) {
  // An unpaid invoice creates a payment. Its bank direction sets the allocation sign.
  const reverse =
    (row.source_type === "Unpaid Sales Invoice" && direction === "withdrawal") ||
    (row.source_type === "Unpaid Purchase Invoice" && direction === "deposit");
  return reverse ? row.amount > 0 : row.amount < 0;
}

export function planMatch(
  selected: MatchCandidate[],
  edited: Record<string, string>,
  available: number,
  transaction?: BankTransaction
) {
  const direction = transaction?.direction;
  const amounts: Record<string, number> = {};
  const ordinary = selected.filter((row) => !row.is_internal_transfer);
  const transfers = selected.filter((row) => row.is_internal_transfer);
  const previous = transaction?.allocated_amount ?? 0;
  // Unallocated is stored as the statement magnitude minus abs(previous).
  const directLimit = round(available + Math.abs(previous) - previous);
  let positive = directLimit;
  let negative = available;
  let total = 0;
  let error = "";

  // A refund increases the receipt that can be matched against a net deposit.
  // Reserve ordinary vouchers before assigning the rest to internal transfers.
  for (const row of ordinary) {
    const value = Number(edited[row.key] ?? Math.abs(row.amount));
    if (!Number.isFinite(value) || value <= 0) {
      error ||= "Enter a positive amount for each selected voucher.";
    } else if (value > Math.abs(row.amount)) {
      error ||= "An allocation exceeds the amount available on its voucher.";
    } else if (isOffset(row, direction)) {
      positive += value;
    } else {
      negative += value;
    }
    if (transfers.length && (row.amount < 0 || isOffset(row, direction))) {
      error = "Reconcile refunds and offsets separately from internal transfers.";
    }
  }

  for (const row of [...ordinary, ...transfers]) {
    const offset = isOffset(row, direction);
    const remaining = offset ? negative : positive;
    const suggested = Math.min(Math.abs(row.amount), Math.max(0, round(remaining)));
    const input = row.is_internal_transfer ? suggested : Number(edited[row.key] ?? suggested);
    const amount = Number.isFinite(input) && input > 0 ? input : 0;
    amounts[row.key] = amount;
    if (!amount) error ||= "Remove vouchers with no amount left to allocate.";
    if (offset) negative -= amount;
    else positive -= amount;
    total += offset ? -amount : amount;
  }

  total = round(total);
  if (selected.length && !total) error ||= "The selected amounts cancel each other out.";
  if (total > directLimit || total < -available) error ||= "The selected total exceeds the unallocated bank amount.";

  const allocated = round(previous + total);
  if (allocated < 0 && round(Math.abs(allocated) - Math.abs(previous)) === available) {
    // Unpaid invoices create payments. Paid returns keep their invoice type.
    const offset = selected.some((row) =>
      isOffset(row, direction) && (row.source_type === "Payment Entry" ||
        row.source_type === "Journal Entry" || row.source_type.startsWith("Unpaid "))
    );
    const priorOffset = transaction?.linked_payments?.some((row) =>
      row.allocated_amount < 0 && (row.payment_document === "Payment Entry" || row.payment_document === "Journal Entry")
    );
    if (offset || priorOffset) {
      error ||= "A payment or journal offset cannot settle a bank transaction in the opposite direction.";
    }
  }

  const vouchers: MatchVoucherSelection[] = selected.map((row) => ({
    voucher_type: row.voucher_type,
    source_type: row.source_type,
    voucher_name: row.voucher_name,
    // For unpaid invoices, the server determines the sign from the outstanding balance.
    amount: row.amount < 0 && !row.source_type.startsWith("Unpaid ")
      ? -amounts[row.key]
      : amounts[row.key],
  }));
  return { amounts, vouchers, total, error };
}
