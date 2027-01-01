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
      return fields[name] ??= { $wrapper: { empty() {}, hide() {} } };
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
      provide() {}, require() {}, msgprint(message) { messages.push(message); },
      ui: { form: { on(name, events) { frm.events = events; } } },
      datetime: { get_today: () => "2026-06-30", add_months: () => "2026-05-30", add_days: () => "2026-05-29" },
      utils: { scroll_to() {} },
      db: { get_value(...args) { lookups.push(args.at(-1)); } },
      call(options) { calls.push(options); return Promise.resolve(); },
    },
    document: { getElementById() { return true; } },
    __: (label) => label,
    nexwave: { accounts: { bank_reconciliation: {
      DialogManager: class { constructor(company, bank, ...dates) { this.dates = dates; } },
      NumberCardManager: class {},
    } } },
  });
  for (const source of [manager, tool + ".js"]) vm.runInContext(fs.readFileSync(source, "utf8"), context);
  const controls = context.nexwave.accounts.bank_reconciliation;
  const stub = controls.DialogManager;
  vm.runInContext(fs.readFileSync(path.join(path.dirname(manager), "dialog_manager.js"), "utf8"), context);
  stub.prototype.show_dialog = controls.DialogManager.prototype.show_dialog;
  controls.DialogManager = stub;
  frm.events.onload(frm);
  frm.events.refresh(frm);
  const request = (name) => calls.find((call) => call.method.endsWith("." + name));
  return { frm, doc: frm.doc, buttons, request, lookups, messages };
}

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
