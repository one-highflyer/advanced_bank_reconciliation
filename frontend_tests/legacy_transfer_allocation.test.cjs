const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const sourcePath = path.resolve(
  __dirname,
  "../advanced_bank_reconciliation/public/js/advance_bank_reconciliation_tool/dialog_manager.js"
);
const context = {
  console,
  flt: (value) => Number(value) || 0,
  __: (text) => text,
  format_currency: String,
  frappe: { provide() {} },
  nexwave: { accounts: { bank_reconciliation: {} } },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(sourcePath, "utf8"), context);

const prototype = context.nexwave.accounts.bank_reconciliation.DialogManager.prototype;

function allocate(rows) {
  const manager = Object.create(prototype);
  manager.bank_transaction = { unallocated_amount: 100 };
  return manager.compute_effective_allocations(rows);
}

const ordinary = [1, "Journal Entry", "JE-ORDINARY", 20];
const transfer = [3, "Payment Entry", "PE-TRANSFER", 100, null, null, null, null, null, null, null, 1];

test("ordinary allocations are reserved before a transfer in either display order", () => {
  assert.deepEqual([...allocate([ordinary, transfer]).effective], [20, 80]);
  assert.deepEqual([...allocate([transfer, ordinary]).effective], [80, 20]);
});

test("signed allocation behavior is unchanged without a transfer", () => {
  const result = allocate([
    [1, "Journal Entry", "JE-POSITIVE", 50],
    [1, "Purchase Invoice", "PI-RETURN", -20],
  ]);

  assert.deepEqual([...result.effective], [50, -20]);
  assert.equal(result.total, 30);
  assert.equal(result.has_negative_ordinary, false);
});

test("ordinary-only selections retain their original order and cap", () => {
  const result = allocate([
    [1, "Journal Entry", "JE-FIRST", 80],
    [1, "Journal Entry", "JE-SECOND", 40],
    ordinary,
  ]);
  assert.deepEqual([...result.effective], [80, 20, 0]);
  assert.equal(result.total, 100);
  assert.equal(result.zero_effective_rows.length, 0);
});

test("a selected row with no effective transfer allocation is reported", () => {
  const result = allocate([
    [1, "Journal Entry", "JE-FULL", 100],
    transfer,
  ]);

  assert.equal(result.zero_effective_rows.length, 1);
  assert.equal(result.zero_effective_rows[0][2], "PE-TRANSFER");
});

test("negative ordinary allocations are flagged only when mixed with a transfer", () => {
  const result = allocate([
    [1, "Purchase Invoice", "PI-RETURN", -20],
    transfer,
  ]);

  assert.equal(result.has_negative_ordinary, true);
});

test("mixed batches cap only the net amount in either display order", () => {
  const receipt = [1, "Payment Entry", "Receipt", 120];
  const refund = [1, "Payment Entry", "Refund", -20];
  assert.deepEqual([...allocate([receipt, refund]).effective], [120, -20]);
  assert.deepEqual([...allocate([refund, receipt]).effective], [-20, 120]);
  assert.deepEqual([...allocate([receipt, ordinary, refund]).effective], [120, 0, -20]);
});

test("invoice creation keeps the credit sign while the preview follows the bank direction", () => {
  const manager = Object.create(prototype);
  const purchaseReturn = [1, "Unpaid Purchase Invoice", "Credit", -20];
  const salesReturn = [1, "Unpaid Sales Invoice", "Credit", -20];
  manager.bank_transaction = { deposit: 100, unallocated_amount: 100 };
  const direct = manager.compute_effective_allocations([purchaseReturn, ordinary]);
  assert.deepEqual([...direct.effective], [-20, 20]);
  assert.equal(direct.total, 40);
  assert.equal(manager.compute_effective_allocations([salesReturn]).total, -20);
  manager.bank_transaction = { withdrawal: 100, unallocated_amount: 100 };
  assert.equal(manager.compute_effective_allocations([salesReturn]).total, 20);
});

test("an opposite payment or journal can be staged but cannot clear the statement", () => {
  const manager = Object.create(prototype);
  for (const type of ["Payment Entry", "Journal Entry"]) {
    const row = [1, type, "Offset", -100];
    assert.equal(allocate([[1, type, "Offset", -20]]).offset_error, "");
    assert.match(allocate([row]).offset_error, /opposite direction/);
    manager.bank_transaction = {
      unallocated_amount: 80, allocated_amount: -20,
      payment_entries: [{ payment_document: type, allocated_amount: -20 }],
    };
    for (const invoice of ["Sales Invoice", "Purchase Invoice"]) {
      const paid = [1, invoice, "Return", -100];
      assert.equal(allocate([paid]).offset_error, "");
      assert.match(manager.compute_effective_allocations([paid]).offset_error, /opposite direction/);
    }
  }
});

test("the dialog warns about an opposite offset and stops submission", () => {
  const manager = Object.create(prototype);
  manager.bank_transaction = { unallocated_amount: 100 };
  manager.vouchers = [[1, "Journal Entry", "Offset", -100]];
  manager.datatable = { rowmanager: { checkMap: [1] }, datamanager: { data: [["Journal Entry", "Offset"]] } };
  let warning = "";
  let message = "";
  manager.dialog = {
    fields_dict: { selected_transactions: { $wrapper: { show() {}, html(value) { warning = value; } } } },
    set_value() {},
  };
  context.frappe.msgprint = (value) => { message = value; };
  manager.show_selected_transactions(manager.vouchers);
  manager.match();
  assert.match(warning, /opposite direction/);
  assert.match(message, /opposite direction/);
});

test("a standalone refund reduces the unallocated balance in the preview", () => {
  const manager = Object.create(prototype);
  manager.bank_transaction = { unallocated_amount: 100, allocated_amount: 0 };
  const values = {};
  manager.dialog = {
    fields_dict: { selected_transactions: { $wrapper: { show() {}, html() {} } } },
    set_value(field, value) { values[field] = value; },
  };
  manager.show_selected_transactions([[1, "Purchase Invoice", "Refund", -60]]);
  assert.deepEqual(values, { allocated_amount: -60, unallocated_amount: 40 });
});

test("date filters tolerate initialisation without an event and read the parsed dates", () => {
  const manager = Object.create(prototype);
  manager.default_settings = {};
  const fields = manager.get_voucher_fields().filter((field) =>
    ["from_date", "to_date"].includes(field.fieldname)
  );
  assert.equal(fields.length, 2);
  for (const field of fields) field.onchange(null);
  const dates = { from_date: "2026-01-01", to_date: "2026-01-31" };
  manager.dialog = { get_value: (field) => dates[field] };
  manager.bank_transaction_name = "Statement";
  let calls = 0;
  manager.update_options = () => calls++;
  for (const field of fields) {
    field.onchange(null);
    assert.equal(manager[field.fieldname], dates[field.fieldname]);
    field.onchange();
  }
  assert.equal(calls, 2);
});

test("a slow earlier lookup cannot restore stale voucher choices after an empty result", async () => {
  const manager = Object.create(prototype);
  const field = { $wrapper: { hide() {} } };
  manager.dialog = { fields_dict: {
    selected_transactions: field, payment_proposals: field, no_matching_vouchers: field,
  } };
  manager.bank_transaction_name = "Statement";
  manager.datatable = { rowmanager: { checkMap: [1] } };
  manager.vouchers = [ordinary];
  const pending = [];
  const displays = [];
  manager.display_filtered_data = (rows) => displays.push([...rows]);
  manager.apply_customer_group_filter = (rows) => rows;
  context.frappe.call = () => new Promise((resolve) => pending.push(resolve));
  const first = manager.get_linked_vouchers(["journal_entry"]);
  assert.equal(manager.datatable.rowmanager.checkMap.length, 0);
  assert.equal(manager.vouchers.length, 0);
  const second = manager.get_linked_vouchers(["payment_entry"]);
  pending[1]({ message: [] });
  await second;
  pending[0]({ message: [ordinary] });
  await first;
  assert.deepEqual(displays, [[]]);
  assert.equal(manager.vouchers.length, 0);
});

test("an earlier refund increases the receipt required to settle a deposit", () => {
  const manager = Object.create(prototype);
  manager.bank_transaction = { deposit: 80, allocated_amount: -20, unallocated_amount: 60 };
  const result = manager.compute_effective_allocations([[1, "Payment Entry", "Receipt", 100]]);
  assert.equal(result.total, 100);
  assert.equal(manager.allocation_limit(result.total), 100);
  assert.equal(manager.allocation_limit(-20), 60);
});

test("Desk waits for the dialog before starting the voucher lookup", () => {
  const manager = Object.create(prototype);
  let requests = 0;
  manager.get_selected_attributes = () => ["payment_entry"];
  manager.get_linked_vouchers = () => requests++;
  manager.show_selected_transactions = () => {};
  manager.update_options();
  assert.equal(requests, 0);
  manager._dialogReady = true;
  manager.update_options();
  assert.equal(requests, 1);
});
