import assert from "node:assert/strict";
import test from "node:test";

import { importUtility } from "./import_utility.mjs";

const { unreconcileConfirmation, unreconcileResult } = await importUtility("unreconcileFeedback");

test("only the cancel action warns about shared entries", () => {
  assert.match(unreconcileConfirmation(true), /shared with another bank transaction.*stay submitted/i);
  assert.match(unreconcileConfirmation(false), /keep linked documents submitted/i);
  assert.doesNotMatch(unreconcileConfirmation(false), /cancel/i);
});

test("cancellation feedback distinguishes shared entries from those cancelled", () => {
  assert.equal(
    unreconcileResult({ cancelled: 0, shared: 1 }),
    "Transaction unreconciled. 1 entry remains submitted because another bank transaction uses it."
  );
  assert.equal(
    unreconcileResult({ cancelled: 1, shared: 2 }),
    "Transaction unreconciled. 1 entry cancelled. 2 entries remain submitted because other bank transactions use them."
  );
  assert.equal(unreconcileResult({ cancelled: 2, shared: 0 }), "Transaction unreconciled. 2 entries cancelled.");
});

test("an empty or missing summary never implies cancellation", () => {
  assert.equal(
    unreconcileResult({ cancelled: 0, shared: 0 }),
    "Transaction unreconciled. No linked entries were cancelled."
  );
  assert.equal(unreconcileResult(), "Transaction unreconciled.");
});
