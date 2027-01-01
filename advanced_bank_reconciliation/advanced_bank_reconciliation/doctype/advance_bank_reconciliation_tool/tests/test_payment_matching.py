"""Regression coverage for matching against submitted bank and payment documents."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import getdate, today

from advanced_bank_reconciliation.api.matching import get_match_candidates, submit_match

from .. import advance_bank_reconciliation_tool as tool
from .fixtures import (
	TEST_BANK_GL_ACCOUNT,
	TEST_COMPANY,
	TEST_CUSTOMER,
	create_test_bank_transaction,
	create_test_sales_invoice,
	setup_abr_test_data,
)


class TestPaymentMatching(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.bank = setup_abr_test_data()
		cls.receivable = frappe.get_cached_value("Company", TEST_COMPANY, "default_receivable_account")

	def payment(self, amount, *, refund=False, taxes=None):
		return frappe.get_doc({
			"doctype": "Payment Entry",
			"company": TEST_COMPANY,
			"payment_type": "Pay" if refund else "Receive",
			"party_type": "Customer",
			"party": TEST_CUSTOMER,
			"paid_from": TEST_BANK_GL_ACCOUNT if refund else self.receivable,
			"paid_to": self.receivable if refund else TEST_BANK_GL_ACCOUNT,
			"paid_amount": amount,
			"received_amount": amount,
			"taxes": taxes or [],
			"posting_date": today(),
			"reference_no": "Sample receipt",
			"reference_date": today(),
		}).insert().submit()

	def voucher(self, payment, amount):
		return {"payment_doctype": payment.doctype, "payment_name": payment.name, "amount": amount}

	def available(self, statement, payment, exact=False):
		data = get_match_candidates(statement.name, ["payment_entry"], today(), today(), exact_match=exact)
		return [row["amount"] for row in data["candidates"] if row["voucher_name"] == payment.name]

	def test_split_and_cancel_use_the_actual_bank_remainder(self):
		payment = self.payment(100)
		first = create_test_bank_transaction(self.bank, deposit=40)
		submit_match(first.name, [self.voucher(payment, 40)])
		self.assertIsNone(payment.reload().clearance_date)
		second = create_test_bank_transaction(self.bank, deposit=60)
		self.assertEqual(self.available(second, payment, exact=True), [60])
		submit_match(second.name, [self.voucher(payment, 60)])
		self.assertEqual(payment.reload().clearance_date, getdate())
		second.reload().cancel()
		self.assertIsNone(payment.reload().clearance_date)
		self.assertEqual(first.reload().allocated_amount, 40)

	def test_receipt_can_follow_a_previously_matched_offset(self):
		statement = create_test_bank_transaction(self.bank, deposit=80)
		refund = self.payment(20, refund=True)
		receipt = self.payment(100)
		submit_match(statement.name, [self.voucher(refund, -20)])
		self.assertEqual(statement.reload().allocated_amount, -20)
		self.assertEqual(self.available(statement, receipt, exact=True), [100])
		submit_match(statement.name, [self.voucher(receipt, 100)])
		self.assertEqual(statement.reload().allocated_amount, 80)
		self.assertEqual(statement.unallocated_amount, 0)
		self.assertEqual(receipt.reload().clearance_date, getdate())

	def test_offset_and_direct_payment_consume_the_same_refund(self):
		refund = self.payment(100, refund=True)
		deposit = create_test_bank_transaction(self.bank, deposit=60)
		submit_match(deposit.name, [self.voucher(self.payment(100), 100), self.voucher(refund, -40)])
		withdrawal = create_test_bank_transaction(self.bank, withdrawal=20)
		self.assertEqual(self.available(withdrawal, refund), [60])
		submit_match(withdrawal.name, [self.voucher(refund, 20)])
		next_deposit = create_test_bank_transaction(self.bank, deposit=60)
		self.assertEqual(self.available(next_deposit, refund), [-40])
		receipt = self.payment(100)
		with self.assertRaises(frappe.ValidationError):
			submit_match(next_deposit.name, [self.voucher(receipt, 100), self.voucher(refund, -80)])
		self.assertFalse(next_deposit.reload().payment_entries)
		submit_match(next_deposit.name, [self.voucher(receipt, 100), self.voucher(refund, -40)])
		self.assertEqual(refund.reload().clearance_date, getdate())

	def test_added_tax_matches_the_posted_bank_amount(self):
		tax = frappe.db.get_value("Account", {"company": TEST_COMPANY, "account_type": "Tax", "is_group": 0})
		payment = self.payment(100, taxes=[{
			"charge_type": "Actual", "account_head": tax, "description": "Tax",
			"tax_amount": 10, "add_deduct_tax": "Add", "included_in_paid_amount": 0,
		}])
		first = create_test_bank_transaction(self.bank, deposit=100)
		self.assertEqual(self.available(first, payment), [110])
		submit_match(first.name, [self.voucher(payment, 100)])
		tool.validate_bank_transactions(today(), today(), TEST_COMPANY, self.bank)
		self.assertIsNone(payment.reload().clearance_date)
		last = create_test_bank_transaction(self.bank, deposit=10)
		self.assertEqual(self.available(last, payment, exact=True), [10])
		submit_match(last.name, [self.voucher(payment, 10)])
		self.assertEqual(payment.reload().clearance_date, getdate())

	def test_sales_user_cannot_read_or_change_bank_matches(self):
		payment = self.payment(50)
		transaction = create_test_bank_transaction(self.bank, deposit=50)
		submit_match(transaction.name, [self.voucher(payment, 50)])
		user = frappe.get_doc({
			"doctype": "User", "email": "sales-viewer@example.invalid", "first_name": "Sales Viewer",
			"send_welcome_email": 0, "roles": [{"role": "Sales User"}],
		}).insert()
		with self.set_user(user.name):
			for method, args in (
				(tool.get_reconciled_bank_transactions, [self.bank]),
				(tool.get_bank_transactions, [self.bank]),
				(tool.get_linked_payments, [transaction.name, ["payment_entry"], today(), today()]),
				(tool.validate_bank_transaction_async, [transaction.name]),
				(tool.unreconcile_bank_transaction, [transaction.name]),
			):
				with self.subTest(method=method.__name__), self.assertRaises(frappe.PermissionError):
					method(*args)
		self.assertEqual(transaction.reload().status, "Reconciled")

	def test_reject_excess_before_creating_a_payment(self):
		invoice = create_test_sales_invoice(outstanding=100)
		transaction = create_test_bank_transaction(self.bank, deposit=40)
		with patch.object(tool, "create_payment_entry_for_invoice") as create:
			with self.assertRaises(frappe.ValidationError):
				submit_match(transaction.name, [{
					"voucher_type": "Unpaid Sales Invoice", "voucher_name": invoice.name, "amount": 100,
				}])
			create.assert_not_called()
		self.assertEqual(invoice.reload().outstanding_amount, 100)

	def test_failed_bulk_match_rolls_back_new_payments_and_keeps_existing_ones(self):
		existing = self.payment(40)
		invoice = create_test_sales_invoice(outstanding=60)
		transaction = create_test_bank_transaction(self.bank, deposit=100)
		count = frappe.db.count("Payment Entry")
		frappe.db.savepoint("worker_start")
		rollback = frappe.db.rollback
		with (
			patch.object(frappe.db, "rollback", side_effect=lambda **kw: rollback(save_point=kw.get("save_point", "worker_start"))),
			patch.object(frappe.db, "commit") as commit,
			patch.object(tool, "publish_completion"),
			patch.object(tool, "reconcile_vouchers", side_effect=frappe.ValidationError) as match,
			self.assertRaises(frappe.ValidationError),
		):
			tool.process_bulk_reconciliation(
				transaction.name,
				[{"doctype": invoice.doctype, "name": invoice.name, "allocated_amount": 60}],
				[self.voucher(existing, 40)], "test-job", frappe.session.user,
			)
		commit.assert_not_called()
		self.assertEqual(len(match.call_args.args[1]), 2)
		self.assertEqual(frappe.db.count("Payment Entry"), count)
		self.assertEqual(existing.reload().docstatus, 1)
		self.assertEqual(invoice.reload().outstanding_amount, 60)
		self.assertFalse(transaction.reload().payment_entries)
