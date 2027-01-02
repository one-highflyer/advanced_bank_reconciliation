const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname,
  "../advanced_bank_reconciliation/public/js/advance_bank_reconciliation_tool/dialog_manager.js"), "utf8");
const complete = "bulk_reconciliation_complete";
const progress = "bulk_reconciliation_progress";
const queued = { status: "queued", job_id: "match", total_invoices: 0 };
const success = { job_id: "match", success: true, bank_transaction: "Deposit", message: "Matched" };

function desk() {
  const realtime = new EventEmitter();
  realtime.socket = { connected: true };
  const timers = new Map();
  const dialogs = [], alerts = [], messages = [], updates = [], requests = [];
  class Dialog {
    constructor(options) {
      Object.assign(this, options);
      dialogs.push(this);
      this.$wrapper = new EventEmitter();
      this.$wrapper.one = this.$wrapper.once;
      this.$body = {
        html: value => { this.html = value; },
        text: value => { this.html = value; },
        find: selector => ({ css() {}, attr() {}, text: value => { this[selector] = value; } }),
      };
    }
    show() { this.is_visible = true; }
    shown() { this.display = true; this.$wrapper.emit("shown.bs.modal"); }
    hide() {
      // Bootstrap ignores hide requests while the modal is opening.
      if (!this.display) return;
      this.display = this.is_visible = false;
      this.$wrapper.emit("hidden.bs.modal");
    }
  }
  const frappe = {
    provide() {}, realtime, ui: { Dialog }, utils: { escape_html: value => value.replaceAll("<", "&lt;").replaceAll(">", "&gt;") },
    confirm: (_, yes) => yes(),
    show_alert: alert => alerts.push(alert),
    msgprint: message => messages.push(message),
    call(opts) {
      if (opts.method === "frappe.client.get") return opts.callback({ message: { name: opts.args.name } });
      requests.push({
        callback(response) { opts.callback(response); opts.always?.(); },
        fail(response) { opts.always(response); },
      });
    },
  };
  const controls = {};
  vm.runInNewContext(source, {
    frappe, nexwave: { accounts: { bank_reconciliation: controls } }, __: s => s,
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
  });
  const manager = Object.create(controls.DialogManager.prototype);
  manager.dialog = { hide() {}, get_primary_btn() {} };
  manager.bank_transaction_name = "Deposit";
  manager.bank_transaction = { name: manager.bank_transaction_name };
  manager.update_dt_cards = doc => updates.push(doc.name);
  const submit = (invoices = []) => manager.processUnpaidInvoices(invoices, [{ payment_doctype: "Payment Entry" }]);
  return { manager, submit, requests, dialogs, realtime, alerts, messages, updates, timers };
}

test("a queued payment match closes after a fast completion without an empty invoice counter", () => {
  const { submit, requests, realtime, dialogs, updates } = desk();
  submit();
  requests[0].callback({ message: queued });
  const [dialog] = dialogs;
  assert.doesNotMatch(dialog.html, /invoices processed|0%/);
  realtime.emit(complete, success);
  dialog.shown();
  assert.equal(dialog.is_visible, false);
  assert.deepEqual(updates, ["Deposit"]);
  assert.equal(realtime.listenerCount(complete), 0);
});

test("completion can arrive before the queued response and is correlated by job", () => {
  const { submit, requests, realtime, dialogs, updates, alerts } = desk();
  submit();
  realtime.emit(complete, success);
  realtime.emit(complete, { ...success, job_id: "other", bank_transaction: "Other" });
  requests[0].callback({ message: queued });
  assert.deepEqual(updates, ["Deposit"]);
  assert.equal(dialogs.length, 0);
  assert.equal(alerts[0].message, "Matched");
  assert.equal(realtime.listenerCount(complete), 0);
});

test("Run in Background retains job-specific failure feedback and other listeners", () => {
  const { submit, requests, realtime, dialogs, updates, messages } = desk();
  const other = () => {};
  realtime.on(progress, other);
  realtime.on(complete, other);
  submit([{ doctype: "Unpaid Sales Invoice" }]);
  requests[0].callback({ message: { ...queued, total_invoices: 1 } });
  const [dialog] = dialogs;
  assert.match(dialog.html, /invoices processed/);
  dialog.shown();
  realtime.emit(progress, { job_id: "match", current: 1, percentage: 100 });
  assert.equal(dialog[".progress-text"], "100%");
  dialog.primary_action();
  realtime.emit(complete, { ...success, job_id: "other" });
  realtime.emit(complete, { job_id: "match", success: false, message: "Check <amount>" });
  assert.equal(messages.at(-1).message, "Check &lt;amount&gt;");
  assert.deepEqual(updates, []);
  assert.deepEqual(realtime.listeners(progress), [other]);
  assert.deepEqual(realtime.listeners(complete), [other]);
});

test("a synchronous match is applied only once and does not leave a listener", () => {
  const { submit, requests, realtime, dialogs, updates } = desk();
  submit();
  realtime.emit(complete, success);
  requests[0].callback({ message: { ...success, status: "completed" } });
  assert.equal(dialogs.length, 0);
  assert.deepEqual(updates, ["Deposit"]);
  assert.equal(realtime.listenerCount(complete), 0);
});

test("duplicate submits are blocked until the job or the request ends", () => {
  const { submit, requests, realtime, dialogs } = desk();
  submit();
  submit();
  assert.equal(requests.length, 1);
  requests[0].fail();
  assert.equal(realtime.listenerCount(complete), 0);
  submit();
  requests[1].callback({ message: queued });
  dialogs[0].shown();
  dialogs[0].primary_action();
  submit();
  assert.equal(requests.length, 2);
  realtime.emit(complete, { job_id: "match", success: false, message: "Check <amount>" });
  submit();
  assert.equal(requests.length, 3);
});

test("server validation keeps its own error while an ambiguous response warns before retry", () => {
  const { submit, requests, realtime, messages } = desk();
  submit();
  requests[0].fail({ exc_type: "ValidationError", _server_messages: '["Already reconciled"]' });
  assert.equal(realtime.listenerCount(complete), 0);
  assert.equal(messages.length, 0);
  submit();
  requests[1].fail();
  assert.match(messages.at(-1).message, /may still be running/i);
});

test("a delayed response leaves the next transaction's dialog and callback alone", () => {
  const { manager, submit, requests, realtime, dialogs, updates } = desk();
  submit();
  manager.bank_transaction_name = "Transfer";
  manager.dialog.hide = () => assert.fail("closed a different transaction");
  manager.update_dt_cards = () => assert.fail("refreshed a different transaction");
  requests[0].callback({ message: queued });
  realtime.emit(complete, success);
  assert.equal(dialogs.length, 0);
  assert.deepEqual(updates, ["Deposit"]);
});

test("a missed payment completion clears the wait with a neutral status and no retry", () => {
  const { submit, requests, realtime, dialogs, updates, messages, timers } = desk();
  submit();
  requests[0].callback({ message: queued });
  dialogs[0].shown();
  const [[expire, delay]] = timers;
  assert.equal(delay, 60000);
  expire();
  realtime.emit(complete, success);
  assert.match(messages.at(-1).message, /may still be running/i);
  assert.equal(dialogs[0].is_visible, false);
  assert.equal(realtime.listenerCount(complete), 0);
  assert.equal(realtime.listenerCount("disconnect"), 0);
  assert.equal(requests.length, 1);
  assert.deepEqual(updates, []);
});

test("a disconnected socket cleans up invoice jobs including those running in the background", () => {
  const { submit, requests, realtime, dialogs, messages, timers } = desk();
  submit([{ doctype: "Unpaid Sales Invoice" }]);
  requests[0].callback({ message: { ...queued, total_invoices: 1 } });
  assert.ok([...timers.values()][0] > 60000);
  dialogs[0].shown();
  dialogs[0].primary_action();
  realtime.emit("disconnect");
  assert.equal(timers.size, 0);
  assert.equal(realtime.listenerCount(complete), 0);
  assert.match(messages.at(-1).message, /Refresh/i);
});

test("a site without realtime never opens a blocking progress window", () => {
  const { submit, requests, realtime, dialogs, messages, timers } = desk();
  delete realtime.socket;
  submit();
  requests[0].callback({ message: queued });
  assert.equal(dialogs.length, 0);
  assert.equal(timers.size, 0);
  assert.equal(realtime.listenerCount(complete), 0);
  assert.match(messages.at(-1).message, /Refresh/i);
});

test("a connecting socket can complete after Run in Background during the opening animation", () => {
  const { submit, requests, realtime, dialogs, updates, timers } = desk();
  realtime.socket = { connected: false, active: true };
  submit();
  requests[0].callback({ message: queued });
  const [dialog] = dialogs;
  dialog.primary_action();
  dialog.shown();
  assert.equal(dialog.is_visible, false);
  realtime.emit(complete, success);
  assert.deepEqual(updates, ["Deposit"]);
  assert.equal(timers.size, 0);
});
