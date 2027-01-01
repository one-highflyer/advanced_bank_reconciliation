import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import test from "node:test";
import { importUtility } from "./import_utility.mjs";

const { isFullyAllocated, planMatch } = await importUtility("matchAllocation");
const { reactive, watch } = createRequire(new URL("../bank_rec/package.json", import.meta.url))("vue");
const receipt = {
  voucher_name: "Receipt",
  voucher_type: "Payment Entry",
  source_type: "Payment Entry",
  key: "receipt",
  amount: 100,
};
const refund = { ...receipt, voucher_name: "Refund", key: "refund", amount: -20 };
const transfer = { ...receipt, key: "transfer", is_internal_transfer: true };

test("the full allocation indicator includes the signed previous match", () => {
  const deposit = { amount: 100, allocated_amount: 40 };
  const withdrawal = { amount: -100, allocated_amount: -40 };
  assert.equal(isFullyAllocated(deposit, 60), true);
  assert.equal(isFullyAllocated(deposit, -60), false);
  assert.equal(isFullyAllocated(withdrawal, -60), true);
  assert.equal(isFullyAllocated(withdrawal, 60), false);
  assert.equal(isFullyAllocated({ amount: 0.3, allocated_amount: 0.1 }, 0.2), true);
});

test("the amount offered for a split payment is capped and an explicit excess is rejected", () => {
  const split = planMatch([receipt], {}, 40);
  assert.equal(split.error, "");
  assert.equal(split.total, 40);
  assert.equal(split.vouchers[0].amount, 40);
  assert.equal(planMatch([receipt], { receipt: "25" }, 40).total, 25);
  assert.match(planMatch([receipt], { receipt: "41" }, 40).error, /unallocated/);
  assert.match(planMatch([receipt], { receipt: "101" }, 150).error, /voucher/);
  assert.ok(planMatch([receipt], {}, 0).error);
  for (const invalid of ["", "-10", "0", "NaN"]) {
    assert.ok(planMatch([receipt], { receipt: invalid }, 40).error);
  }
});

test("refunds keep positive input values and signed submissions in either order", () => {
  for (const rows of [[receipt, refund], [refund, receipt]]) {
    const result = planMatch(rows, {}, 80);
    assert.equal(result.error, "");
    assert.equal(result.amounts.refund, 20);
    assert.equal(result.total, 80);
    assert.deepEqual(result.vouchers.map((v) => v.amount), rows.map((row) => row.amount));
  }
  const adjusted = planMatch([receipt, refund], { refund: "10" }, 80);
  assert.deepEqual(adjusted.vouchers.map((v) => v.amount), [90, -10]);
  assert.match(planMatch([receipt, refund], { receipt: "20" }, 80).error, /cancel/);
  assert.match(planMatch([refund], {}, 10).error, /opposite direction/);
});

test("only paid returns can settle a negative balance without a payment or journal offset", () => {
  for (const type of ["Payment Entry", "Journal Entry"]) {
    const row = { ...refund, source_type: type, voucher_type: type };
    assert.equal(planMatch([row], {}, 40).error, "");
    assert.match(planMatch([row], {}, 20).error, /opposite direction/);
    assert.match(planMatch([row, { ...receipt, amount: 10 }], {}, 10).error, /opposite direction/);
    const previous = { allocated_amount: -10, linked_payments: [{ payment_document: type, allocated_amount: -10 }] };
    for (const invoice of ["Sales Invoice", "Purchase Invoice"]) {
      const paid = { ...refund, source_type: invoice, voucher_type: invoice };
      assert.equal(planMatch([paid], {}, 20).error, "");
      assert.match(planMatch([paid], {}, 20, previous).error, /opposite direction/);
    }
  }
});

test("paid credits keep their sign and unpaid credits follow the resulting payment direction", () => {
  const paid = { ...refund, voucher_type: "Purchase Invoice", source_type: "Purchase Invoice" };
  const unpaid = { ...paid, source_type: "Unpaid Purchase Invoice" };
  const deposit = { direction: "deposit" };
  assert.equal(planMatch([paid], {}, 20, deposit).vouchers[0].amount, -20);
  const result = planMatch([unpaid], {}, 20, deposit);
  assert.equal(result.total, 20);
  assert.equal(result.vouchers[0].amount, 20);
  const credit = { ...refund, voucher_type: "Sales Invoice", source_type: "Unpaid Sales Invoice" };
  assert.equal(planMatch([credit], {}, 20, { direction: "withdrawal" }).total, 20);
  assert.match(planMatch([credit], {}, 20, deposit).error, /opposite direction/);
  assert.equal(planMatch([receipt, credit], {}, 80, deposit).total, 80);
  assert.ok(planMatch([unpaid, transfer], {}, 100, deposit).error);
});

test("ordinary selections reserve their amount before automatic transfers", () => {
  const partial = planMatch([transfer, receipt], { receipt: "0.10" }, 0.3);
  assert.equal(partial.error, "");
  assert.equal(partial.total, 0.3);
  assert.equal(partial.amounts.transfer, 0.2);
  assert.ok(planMatch([receipt, transfer], {}, 100).error);
  assert.match(planMatch([refund, transfer], {}, 100).error, /separately/);
});

test("switching transactions clears the earlier choices before fetching new matches", () => {
  const page = readFileSync(new URL("../bank_rec/src/pages/ReconcilePage.vue", import.meta.url), "utf8");
  const reset = page.match(/watch\(\s*\(\) => store.selectedTransactionName,[\s\S]*?\n\);/);
  assert.ok(reset);
  const store = reactive({
    selectedTransactionName: "first",
    matchCandidates: [receipt],
    errors: { submitMatch: "Earlier error" },
  });
  const stop = new Function("watch", "store", `return ${reset[0]}`)(watch, store);
  store.selectedTransactionName = "next";
  assert.deepEqual(store.matchCandidates, []);
  assert.equal(store.errors.submitMatch, "");
  stop();
});

const component = readFileSync(new URL("../bank_rec/src/components/MatchPanel.vue", import.meta.url), "utf8");
const selection = component.match(/const selectedCandidates = computed\(([\s\S]*?)\n\);/);
assert.ok(selection, "MatchPanel must define its selected candidates");
const getSelectedCandidates = new Function(
  "props", "selectedKeys", "filteredCandidates", `return (${selection[1]})();`
);

test("allocation input keeps decimal text for ordinary candidates", () => {
  const binding = component.match(/<input\s+:value="([\s\S]*?)"\s+:readonly="candidate.is_internal_transfer"/);
  assert.ok(binding, "MatchPanel must bind the allocation input");
  const inputValue = new Function("candidate", "amounts", "allocationAmount", `return (${binding[1]});`);
  const candidate = { key: "ordinary", amount: 20 };
  for (const value of ["12.", "0.0", "12.50", ""]) {
    assert.equal(inputValue(candidate, { ordinary: value }, () => Number(value)), value);
  }
  assert.equal(inputValue(candidate, {}, () => 20), 20);
  assert.equal(inputValue({ ...candidate, is_internal_transfer: true }, {}, () => 80), 80);
});

test("search filtering does not remove checked candidates from the selection", () => {
  const candidates = [
    { key: "Journal Entry::ordinary", label: "Ordinary" },
    { key: "Payment Entry::transfer", label: "Transfer" },
  ];
  const visibleCandidates = candidates.filter((candidate) => candidate.label === "Transfer");

  assert.deepEqual(
    visibleCandidates.map((candidate) => candidate.key),
    ["Payment Entry::transfer"]
  );
  assert.deepEqual(
    getSelectedCandidates(
      { candidates },
      { value: candidates.map((candidate) => candidate.key) },
      { value: visibleCandidates },
    ).map(
      (candidate) => candidate.key
    ),
    ["Journal Entry::ordinary", "Payment Entry::transfer"]
  );
});

test("a receipt can finish a deposit started with a refund", () => {
  const statement = { amount: 80, allocated_amount: -20 };
  const result = planMatch([receipt], {}, 60, statement);
  assert.equal(result.error, "");
  assert.equal(result.total, 100);
  assert.ok(isFullyAllocated(statement, result.total));
});
