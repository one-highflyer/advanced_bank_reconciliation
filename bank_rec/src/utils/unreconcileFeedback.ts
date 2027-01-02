import type { UnreconcileResponse } from "@/types/bankRec";

export function unreconcileConfirmation(cancelLinked: boolean) {
  return cancelLinked
    ? "Unreconcile this transaction and cancel linked Payment Entries and Journal Entries? Entries shared with another bank transaction will stay submitted."
    : "Unreconcile this transaction and keep linked documents submitted?";
}

export function unreconcileResult(summary?: UnreconcileResponse["cancellation"]) {
  const message = "Transaction unreconciled.";
  if (!summary) return message;

  const { cancelled, shared } = summary;
  if (!cancelled && !shared) return message + " No linked entries were cancelled.";

  const details = [message];
  if (cancelled) {
    details.push(`${cancelled} ${cancelled === 1 ? "entry" : "entries"} cancelled.`);
  }
  if (shared) {
    details.push(
      shared === 1
        ? "1 entry remains submitted because another bank transaction uses it."
        : `${shared} entries remain submitted because other bank transactions use them.`
    );
  }
  return details.join(" ");
}
