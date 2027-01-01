const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.resolve(
  __dirname,
  "../advanced_bank_reconciliation/advanced_bank_reconciliation/doctype/bank_statement_importer/bank_statement_importer.js"
), "utf8");

function importer(bank = "Checking") {
  const calls = {};
  const cleared = new Set();
  const frm = {
    doc: { company: "North", bank_account: bank, bank: "Example Bank", import_file: "statement.csv",
      data_fetched: true, fields_mapped: true },
    page: {},
    disable_save() {},
    set_query() {},
    refresh_field() {},
    get_field(name) {
      return { $wrapper: { empty() { cleared.add(name); } } };
    },
    call(request) {
      calls[request.method] = request;
      return Promise.resolve({});
    },
    async set_value(field, value) {
      if (typeof field === "object") {
        for (const [name, val] of Object.entries(field)) await this.set_value(name, val);
      } else if (this.doc[field] !== value) {
        this.doc[field] = value;
        await this.trigger(field);
      }
    },
    async trigger(event) { return this.events[event]?.(this); },
  };
  const frappe = {
    ui: { form: { on(name, handlers) { frm.events = handlers; } } },
    model: { can_read: () => true },
    db: { get_value(type, account, field, callback) { calls.lookup = callback; } },
  };
  const context = { frappe, __: (text) => text };
  vm.runInNewContext(source, context);
  frm.events.refresh(frm);
  context.tbl = [[], ["2026-01-01", 50, 0, "Deposit", "", bank, "USD", 0]];
  return { frm, calls, cleared, context, frappe };
}

test("switching company discards the bank, file, mapped rows and late preview", async () => {
  const { frm, calls, cleared, context } = importer();
  await frm.trigger("map_fields");
  await frm.set_value("company", "South");
  assert.equal(frm.doc.bank_account, "");
  assert.equal(frm.doc.bank, "");
  assert.equal(frm.doc.import_file, "");
  calls.map_fields.callback({ message: [["Date"]] });
  assert.equal(frm.doc.data_fetched, false);
  assert.equal(frm.doc.fields_mapped, false);
  assert.equal(context.tbl.length, 0);
  assert.ok(cleared.has("last_transaction_html"));
  assert.ok(cleared.has("import_preview"));
});

test("a company change also resets the uploaded file before bank selection", async () => {
  const { frm } = importer("");
  await frm.set_value("company", "South");
  assert.equal(frm.doc.import_file, "");
  assert.equal(frm.doc.fields_mapped, false);
});

test("reselecting the same company keeps the preview and includes company on import", async () => {
  const { frm, calls } = importer();
  await frm.trigger("company");
  await frm.trigger("import_data");
  const { importer_data, data_import } = calls.publish_records.args;
  assert.equal(importer_data.company, "North");
  assert.equal(importer_data.bank_account, "Checking");
  assert.equal(data_import[1][5], "Checking");
});

test("navigation sets the routed bank after resetting the previous company", async () => {
  const { frm, calls, frappe } = importer();
  frappe.route_options = { bank_account: "Savings" };
  await frm.trigger("refresh");
  await calls.lookup({ company: "South" });
  assert.equal(frm.doc.company, "South");
  assert.equal(frm.doc.bank_account, "Savings");
  assert.equal(frm.doc.import_file, "");
  assert.equal(calls.get_last_transaction.args.bank_account, "Savings");
});

test("a delayed route lookup cannot overwrite a new company or bank selection", async () => {
  const { frm, calls, frappe } = importer();
  frappe.route_options = { bank_account: "Savings" };
  await frm.trigger("refresh");
  await frm.set_value("company", "West");
  await frm.set_value("bank_account", "Payroll");
  await calls.lookup({ company: "South" });
  assert.equal(frm.doc.company, "West");
  assert.equal(frm.doc.bank_account, "Payroll");
});

test("a previous duplicate confirmation cannot publish a different preview", async () => {
  const { frm, context, calls, frappe } = importer();
  frappe.confirm = (message, confirm) => { calls.confirm = confirm; };
  context.tbl[1][7] = 1;
  await frm.trigger("import_data");
  await frm.set_value("company", "West");
  await frm.set_value("bank_account", "Payroll");
  context.tbl = [[], ["2026-01-02", 50, 0, "Deposit", "", "Payroll", "USD", 1]];
  await calls.confirm();
  assert.equal(calls.publish_records, undefined);
});
