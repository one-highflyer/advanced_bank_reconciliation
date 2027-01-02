const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "../advanced_bank_reconciliation");
const tool = path.join(root, "advanced_bank_reconciliation/doctype/advance_bank_reconciliation_tool/advance_bank_reconciliation_tool");
const manager = path.join(root, "public/js/advance_bank_reconciliation_tool/data_table_manager.js");

function openTool() {
  const calls = [], lookups = [], buttons = {}, messages = [];
  const fields = {};
  const frm = {
    doc: { company: "Company A", bank_account: "Bank A", filter_by_reference_date: 0 },
    disable_save() {}, change_custom_button_type() {}, refresh_field() {},
    add_custom_button(name, action) { buttons[name] = action; },
    get_field(name) {
      return fields[name] ??= { $wrapper: { empty() {}, hide() {}, show() {} } };
    },
    set_value(key, value) {
      if (this.doc[key] === value) return Promise.resolve();
      this.doc[key] = value;
      return this.trigger(key);
    },
    trigger(name) {
      return Promise.resolve(this.events[name]?.(this));
    },
  };
  const context = vm.createContext({
    frappe: {
      provide() {}, require() {}, show_alert() {}, msgprint(message) { messages.push(message); },
      ui: { form: { on(name, events) { frm.events = events; } } },
      datetime: { get_today: () => "2026-06-30", add_months: () => "2026-05-30", add_days: () => "2026-05-29" },
      utils: { scroll_to() {} },
      db: { get_value(...args) { lookups.push(args.at(-1)); } },
      call(options) { calls.push(options); return Promise.resolve(); },
    },
    document: { getElementById() { return true; } },
    __: (label) => label,
    format_currency: (value) => value,
    nexwave: { accounts: { bank_reconciliation: {
      DialogManager: class { constructor(company, bank, ...dates) { this.dates = dates; } },
      NumberCardManager: class {
        constructor({ bank_statement_closing_balance: closing, cleared_balance: cleared }) {
          this.$cards = [closing, cleared, closing - cleared].map((value) => ({
            value, set_value(next) { this.value = next; }, set_value_color() {},
          }));
        }
      },
    } } },
  });
  for (const source of [manager, tool + ".js"]) vm.runInContext(fs.readFileSync(source, "utf8"), context);
  const controls = context.nexwave.accounts.bank_reconciliation;
  // Exercise row loading while leaving DOM rendering to the browser tests.
  for (const method of ["get_dt_columns", "get_datatable", "set_listeners",
    "get_reconciled_dt_columns", "get_reconciled_datatable"]) {
    controls.DataTableManager.prototype[method] = () => {};
  }
  const stub = controls.DialogManager;
  vm.runInContext(fs.readFileSync(path.join(path.dirname(manager), "dialog_manager.js"), "utf8"), context);
  stub.prototype.show_dialog = controls.DialogManager.prototype.show_dialog;
  controls.DialogManager = stub;
  frm.events.onload(frm);
  frm.events.refresh(frm);
  const request = (name) => calls.find((call) => call.method.endsWith("." + name));
  const latest = (name) => calls.findLast((call) => call.method.endsWith("." + name));
  return { frm, doc: frm.doc, buttons, request, latest, lookups, messages };
}

test("undo and rematch update the visible balances after validation redraws the cards", async () => {
  const { frm, doc, buttons, latest } = openTool();
  const balances = () => frm.cards_manager.$cards.map((card) => card.value);
  doc.bank_statement_closing_balance = 200;
  await buttons["Get Unreconciled Entries"]();
  const table = frm.bank_reconciliation_data_table_manager;
  latest("validate_bank_transactions").callback({ message: { success: true } });
  latest("get_account_balance").callback({ message: 200 });
  await Promise.resolve();
  assert.deepEqual(balances(), [200, 200, 0]);

  for (const cancel of [false, true]) {
    const previous = latest("get_account_balance");
    table.do_unreconcile("Deposit", cancel);
    const undo = latest("unreconcile_bank_transaction");
    assert.equal(undo.args.cancel_linked_documents, Number(cancel));
    undo.callback();
    const afterUndo = latest("get_account_balance");
    assert.notEqual(afterUndo, previous);
    afterUndo.callback({ message: 150 });
    await Promise.resolve();
    assert.deepEqual(balances(), [200, 150, 50]);

    latest("get_bank_transactions").callback({ message: [{ name: "Deposit", unallocated_amount: 50 }] });
    table.datatable = { refresh() {} };
    table.update_dt_cards({ name: "Deposit", unallocated_amount: 0 });
    assert.notEqual(latest("get_account_balance"), afterUndo);
    latest("get_account_balance").callback({ message: 200 });
    await Promise.resolve();
    assert.deepEqual(balances(), [200, 200, 0]);
  }
});

test("late balance responses cannot replace a newer undo or a different statement date", async () => {
  const { frm, buttons, latest } = openTool();
  await buttons["Get Unreconciled Entries"]();
  latest("validate_bank_transactions").callback({ message: { success: true } });
  const validation = latest("get_account_balance");
  const table = frm.bank_reconciliation_data_table_manager;
  table.do_unreconcile("Deposit", false);
  latest("unreconcile_bank_transaction").callback();
  latest("get_account_balance").callback({ message: 150 });
  validation.callback({ message: 200 });
  await Promise.resolve();
  assert.equal(frm.cards_manager.$cards[1].value, 150);

  await frm.trigger("get_cleared_balance");
  const previous = latest("get_account_balance");
  await frm.set_value("bank_statement_to_date", "2026-07-01");
  previous.callback({ message: 200 });
  assert.equal(frm.cards_manager.$cards[1].value, 150);
});

test("a late or repeated match cannot remove another row after a refresh", async () => {
  const { frm, buttons, latest } = openTool();
  await buttons["Get Unreconciled Entries"]();
  const table = frm.bank_reconciliation_data_table_manager;
  let refreshes = 0;
  table.datatable = { refresh() { refreshes++; }, destroy() {} };
  latest("get_bank_transactions").callback({ message: [{ name: "Deposit" }, { name: "Fee" }] });
  table.update_dt_cards({ name: "Deposit", unallocated_amount: 0 });
  table.update_dt_cards({ name: "Deposit", unallocated_amount: 0 });
  table.update_dt_cards({ name: "Different deposit", unallocated_amount: 0 });
  assert.equal(table.transactions.length, 1);
  assert.equal(table.transactions[0][1], "Fee");
  await frm.set_value("bank_account", "Bank B");
  table.update_dt_cards({ name: "Fee", unallocated_amount: 0 });
  assert.equal(refreshes, 1);
});

test("reference dates preserve the visible statement period for both tables and automatic matching", async () => {
  const { frm, doc, buttons, request } = openTool();
  await frm.set_value("filter_by_reference_date", 1);
  assert.equal(doc.from_reference_date, "2026-05-30");
  assert.equal(doc.to_reference_date, "2026-06-30");
  for (const field of require(tool + ".json").fields.filter((f) => /^bank_statement_.*_date$/.test(f.fieldname))) {
    assert.ok(vm.runInNewContext(field.depends_on.slice(5), { doc }));
  }
  await frm.set_value("from_reference_date", "2026-06-01");
  await frm.set_value("to_reference_date", "2026-06-07");
  await frm.set_value("filter_by_reference_date", 0);
  await frm.set_value("filter_by_reference_date", 1);
  await buttons["Get Unreconciled Entries"]();
  buttons["Auto Reconcile"]();
  for (const method of ["get_bank_transactions", "get_reconciled_bank_transactions", "validate_bank_transactions", "auto_reconcile_vouchers"]) {
    const { args } = request(method);
    assert.equal(args.from_date, "2026-05-30");
    assert.equal(args.to_date, "2026-06-30");
    assert.equal(args.bank_account, "Bank A");
  }
  const { args } = request("auto_reconcile_vouchers");
  assert.equal(args.company, doc.company);
  assert.equal(args.from_reference_date, "2026-06-01");
  assert.equal(args.to_reference_date, "2026-06-07");
  const { dialog_manager } = frm.bank_reconciliation_data_table_manager;
  assert.deepEqual(dialog_manager.dates, ["2026-05-30", "2026-06-30", 1, "2026-06-01", "2026-06-07"]);
});

test("automatic reconciliation rejects missing and reversed ranges, ignoring hidden reference dates", () => {
  for (const invalid of [
    { bank_statement_from_date: "" }, { bank_statement_to_date: "" },
    { bank_statement_from_date: "2026-07-01" },
    { from_reference_date: "" }, { to_reference_date: "" }, { to_reference_date: "2026-05-01" },
  ]) {
    const { doc, buttons, request, messages } = openTool();
    Object.assign(doc, { filter_by_reference_date: 1, from_reference_date: "2026-06-01", to_reference_date: "2026-06-07" }, invalid);
    buttons["Auto Reconcile"]();
    assert.equal(request("auto_reconcile_vouchers"), undefined);
    buttons["Get Unreconciled Entries"]();
    assert.equal(request("validate_bank_transactions"), undefined);
    assert.equal(messages.length, 2);
  }
  const { buttons, request } = openTool();
  buttons["Auto Reconcile"]();
  assert.equal(request("auto_reconcile_vouchers").args.from_date, "2026-05-30");
});

test("switching company clears the bank and discards old table and balance responses", async () => {
  const { frm, doc, buttons, request, lookups } = openTool();
  await frm.trigger("company");
  assert.equal(doc.bank_account, "Bank A");
  await buttons["Get Unreconciled Entries"]();
  const old = frm.bank_reconciliation_data_table_manager;
  old.dialog_manager.dialog = { set_values() { assert.fail("opened a stale transaction"); } };
  old.dialog_manager.reset_datatable = () => {};
  old.dialog_manager.show_dialog("Earlier deposit");
  let removed = 0;
  old.datatable = old.reconciled_datatable = { destroy() { removed++; } };
  lookups[0]({ account: "Ledger A" });
  doc.bank_statement_closing_balance = 50;
  await frm.set_value("company", "Company B");
  assert.ok(!doc.bank_account);
  assert.ok(!doc.bank_statement_closing_balance);
  assert.equal(removed, 2);
  buttons["Auto Reconcile"]();
  assert.equal(request("auto_reconcile_vouchers"), undefined);
  await frm.set_value("bank_account", "Bank B");
  lookups[1]({ account_currency: "USD" });
  request("get_account_balance").callback({ message: 100 });
  assert.ok(!doc.account_currency && !doc.account_opening_balance);
  old.get_datatable = old.get_reconciled_datatable = () => assert.fail("rendered stale data");
  request("get_bank_transactions").callback({ message: [] });
  request("get_reconciled_bank_transactions").callback({ message: [] });
  request("get").callback({ message: { name: "Earlier deposit" } });
});

test("changing the bank drops pending balances and does not recreate the previous grid", async () => {
  const { frm, doc, request, buttons } = openTool();
  const opening = request("get_account_balance");
  let pending;
  frm.events.get_cleared_balance = (form) => new Promise((resolve) => { pending = resolve; });
  buttons["Get Unreconciled Entries"]();
  await frm.set_value("bank_account", "Bank B");
  pending();
  await Promise.resolve();
  opening.callback({ message: 100 });
  assert.ok(!doc.account_opening_balance);
  assert.equal(request("get_bank_transactions"), undefined);
  buttons["Auto Reconcile"]();
  assert.equal(request("auto_reconcile_vouchers").args.bank_account, "Bank B");
});

test("background completion refreshes the same statement without disrupting the next Actions dialog", async () => {
  const { frm, buttons, latest } = openTool();
  await buttons["Get Unreconciled Entries"]();
  const original = frm.bank_reconciliation_data_table_manager;
  await buttons["Get Unreconciled Entries"]();
  const current = frm.bank_reconciliation_data_table_manager;
  current.dialog_manager.bank_transaction_name = "Fee";
  const prior = latest("get_account_balance");
  const priorRows = latest("get_bank_transactions");
  original.update_dt_cards({ name: "Receipt", unallocated_amount: 0 });
  await Promise.resolve();
  const fresh = latest("get_account_balance");
  assert.notEqual(fresh, prior);
  assert.notEqual(latest("get_bank_transactions"), priorRows);
  assert.equal(current.dialog_manager.bank_transaction_name, "Fee");
  assert.equal(frm.bank_reconciliation_data_table_manager, current);
  await frm.set_value("bank_statement_to_date", "2026-07-01");
  original.update_dt_cards({ name: "Receipt", unallocated_amount: 0 });
  assert.equal(latest("get_account_balance"), fresh);
});

test("a slower statement load cannot undo the matched and unmatched lists after completion", async () => {
  const { frm, buttons, latest } = openTool();
  await buttons["Get Unreconciled Entries"]();
  const table = frm.bank_reconciliation_data_table_manager;
  const before = latest("get_bank_transactions");
  const matchedBefore = latest("get_reconciled_bank_transactions");
  const receipt = { name: "Receipt" };
  table.update_dt_cards({ name: "Receipt", unallocated_amount: 0 });
  latest("get_bank_transactions").callback({ message: [] });
  latest("get_reconciled_bank_transactions").callback({ message: [receipt] });
  before.callback({ message: [receipt] });
  matchedBefore.callback({ message: [] });
  assert.equal(table.transactions.length, 0);
  assert.equal(table.reconciled_transactions.length, 1);
});

test("the difference indicator uses the currency precision shown on the card", () => {
  const controls = {};
  const summary = { hide() { return this; }, appendTo() { return this; }, css() {}, show() {} };
  const context = vm.createContext({
    frappe: { provide() {}, meta: { get_field_precision: (df, doc) => doc.currency === "BHD" ? 3 : 2 } },
    $: () => summary, __: s => s, flt: (v, p) => Number(v.toFixed(p)),
    nexwave: { accounts: { bank_reconciliation: controls } },
  });
  vm.runInContext(fs.readFileSync(path.join(path.dirname(manager), "number_card.js"), "utf8"), context);
  context.nexwave.accounts.NumberCard = class {
    constructor({value}) { this.value = value; this.$card = summary; }
    set_value_color(color) { this.color = color; }
  };
  const difference = (currency, cleared) => new controls.NumberCardManager({
    $reconciliation_tool_cards: { empty() {} }, currency,
    bank_statement_closing_balance: 0.30, cleared_balance: cleared,
  }).$cards[2];
  assert.equal(difference("NZD", 0.1 + 0.2).color, "text-success");
  assert.equal(difference("BHD", 0.299).color, "text-danger");
});
