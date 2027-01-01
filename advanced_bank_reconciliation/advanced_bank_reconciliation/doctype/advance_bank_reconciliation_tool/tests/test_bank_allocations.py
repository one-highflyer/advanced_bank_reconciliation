"""Regression checks for signed bank allocations and the submitted-document hooks."""

import json

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from ..advance_bank_reconciliation_tool import (
    auto_reconcile_vouchers,
    reconcile_vouchers,
    start_auto_reconcile,
    validate_bank_transactions,
)
from .fixtures import (
    TEST_BANK_GL_ACCOUNT,
    TEST_COMPANY,
    TEST_COMPANY_2,
    create_test_bank_transaction,
    ensure_bank_account_for_company,
    setup_abr_test_data,
)


class TestBankAllocations(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bank = setup_abr_test_data()
        cls.expense = frappe.db.get_value(
            "Account", {"company": TEST_COMPANY, "root_type": "Expense", "is_group": 0}
        )

    def journal(self, *amounts, reference=None, balancing_account=None):
        bank_rows = [
            {
                "account": TEST_BANK_GL_ACCOUNT,
                "debit_in_account_currency": max(amount, 0),
                "credit_in_account_currency": max(-amount, 0),
            }
            for amount in amounts
        ]
        total = sum(amounts)
        bank_rows.append({
            "account": balancing_account or self.expense,
            "debit_in_account_currency": max(-total, 0),
            "credit_in_account_currency": max(total, 0),
        })
        return frappe.get_doc({
            "doctype": "Journal Entry",
            "company": TEST_COMPANY,
            "posting_date": nowdate(),
            "cheque_no": reference,
            "cheque_date": nowdate() if reference else None,
            "accounts": bank_rows,
        }).insert().submit()

    def match(self, statement, *matches):
        return reconcile_vouchers(statement.name, json.dumps([
            {"payment_doctype": doc.doctype, "payment_name": doc.name, "amount": amount}
            for doc, amount in matches
        ]))

    def test_partial_offset_and_direct_withdrawal_share_one_bank_amount(self):
        refund = self.journal(-40, -60)
        receipt = self.journal(100)
        deposit = create_test_bank_transaction(self.bank, deposit=60)
        self.match(deposit, (receipt, 100), (refund, -40))
        self.assertFalse(refund.reload().clearance_date)
        self.assertEqual(receipt.reload().clearance_date, getdate())

        withdrawal = create_test_bank_transaction(self.bank, withdrawal=60, date=add_days(nowdate(), -1))
        with self.assertRaises(frappe.ValidationError):
            self.match(withdrawal, (refund, 80))
        self.assertFalse(withdrawal.reload().payment_entries)
        self.match(withdrawal, (refund, 60))
        self.assertEqual(refund.reload().clearance_date, getdate())
        withdrawal.reload().cancel()
        self.assertFalse(refund.reload().clearance_date)
        self.assertEqual(deposit.reload().allocated_amount, 60)
        self.assertEqual(receipt.reload().clearance_date, getdate())

    def test_journal_ignores_a_bank_ledger_without_a_bank_account(self):
        ledger = frappe.get_doc({
            "doctype": "Account",
            "company": TEST_COMPANY,
            "account_name": "Journal Clearing",
            "account_type": "Bank",
            "parent_account": frappe.db.get_value("Account", TEST_BANK_GL_ACCOUNT, "parent_account"),
        }).insert()
        self.assertFalse(frappe.db.exists("Bank Account", {"account": ledger.name}))
        journal = self.journal(100, balancing_account=ledger.name)
        first = create_test_bank_transaction(self.bank, deposit=40)
        self.match(first, (journal, 40))
        self.assertFalse(journal.reload().clearance_date)
        last = create_test_bank_transaction(self.bank, deposit=60)
        self.match(last, (journal, 60))
        self.assertEqual(journal.reload().clearance_date, getdate())

        journal.db_set("clearance_date", None)
        validate_bank_transactions(nowdate(), nowdate(), TEST_COMPANY, self.bank)
        self.assertEqual(journal.reload().clearance_date, getdate())
        last.reload().cancel()
        self.assertFalse(journal.reload().clearance_date)

    def test_journal_requires_every_linked_bank_account(self):
        other = ensure_bank_account_for_company(TEST_COMPANY)
        ledger = frappe.db.get_value("Bank Account", other, "account")
        journal = self.journal(100, balancing_account=ledger)
        deposit = create_test_bank_transaction(self.bank, deposit=100)
        self.match(deposit, (journal, 100))
        self.assertFalse(journal.reload().clearance_date)
        withdrawal = create_test_bank_transaction(other, withdrawal=100, date=add_days(nowdate(), -1))
        self.match(withdrawal, (journal, 100))
        self.assertEqual(journal.reload().clearance_date, getdate())

    def test_wrong_sign_and_duplicate_selection_cannot_clear_a_journal(self):
        journal = self.journal(100)
        statement = create_test_bank_transaction(self.bank, deposit=100)
        with self.assertRaises(frappe.ValidationError):
            self.match(statement, (journal, -100))
        with self.assertRaises(frappe.ValidationError):
            self.match(statement, (journal, 50), (journal, 50))
        self.assertFalse(statement.reload().payment_entries)
        self.assertFalse(journal.reload().clearance_date)

    def test_opposite_journal_cannot_settle_a_deposit_alone_or_in_stages(self):
        statement = create_test_bank_transaction(self.bank, deposit=100)
        opposite = self.journal(-100)
        with self.assertRaises(frappe.ValidationError):
            self.match(statement, (opposite, -100))
        self.assertFalse(statement.reload().payment_entries)
        self.assertFalse(opposite.reload().clearance_date)
        self.match(statement, (self.journal(-20), -20))
        with self.assertRaises(frappe.ValidationError):
            self.match(statement, (opposite, -80))
        self.assertEqual(statement.reload().unallocated_amount, 80)
        self.assertFalse(opposite.reload().clearance_date)

    def test_auto_match_applies_statement_and_reference_dates_independently(self):
        today = nowdate()
        yesterday = add_days(today, -1)
        inside = create_test_bank_transaction(
            self.bank, deposit=50, date=yesterday, reference_number="Selected statement"
        )
        outside = create_test_bank_transaction(
            self.bank, deposit=50, date=today, reference_number="Other statement"
        )
        selected = self.journal(50, reference=inside.reference_number)
        other = self.journal(50, reference=outside.reference_number)

        auto_reconcile_vouchers(self.bank, yesterday, yesterday, 1, today, today, company=TEST_COMPANY)

        self.assertEqual(inside.reload().status, "Reconciled")
        self.assertEqual(inside.payment_entries[0].payment_entry, selected.name)
        self.assertFalse(outside.reload().payment_entries)
        self.assertFalse(other.reload().clearance_date)

    def test_auto_match_rejects_stale_company_and_unbounded_reference_filter(self):
        today = nowdate()
        yesterday = add_days(today, -1)
        statement = create_test_bank_transaction(self.bank, deposit=50, reference_number="Check filters")
        self.journal(50, reference=statement.reference_number)
        with self.assertRaises(frappe.PermissionError):
            auto_reconcile_vouchers(self.bank, today, today, company=TEST_COMPANY_2)
        for start, end, ref_start, ref_end in (
            ("", "", today, today),
            (today, "", today, today),
            (today, yesterday, today, today),
            (today, today, today, yesterday),
            ("0000-00-00", today, today, today),
            (today, today, "0000-00-00", today),
        ):
            with self.subTest(start=start, end=end, ref_start=ref_start, ref_end=ref_end):
                with self.assertRaises(frappe.ValidationError):
                    auto_reconcile_vouchers(self.bank, start, end, 1, ref_start, ref_end)
        self.assertFalse(statement.reload().payment_entries)

    def test_auto_match_skips_reversed_and_transfer_offsets_then_matches_a_valid_group(self):
        reverse, transfer, valid = [
            create_test_bank_transaction(self.bank, deposit=80, reference_number=reference)
            for reference in ("_ABR-AUTO-REVERSE", "_ABR-AUTO-TRANSFER", "_ABR-AUTO-VALID")
        ]
        self.journal(20, reference=reverse.reference_number)
        self.journal(-100, reference=reverse.reference_number)

        source = ensure_bank_account_for_company(TEST_COMPANY)
        payment = frappe.get_doc({
            "doctype": "Payment Entry",
            "payment_type": "Internal Transfer",
            "company": TEST_COMPANY,
            "posting_date": nowdate(),
            "paid_from": frappe.db.get_value("Bank Account", source, "account"),
            "paid_to": TEST_BANK_GL_ACCOUNT,
            "paid_amount": 100,
            "received_amount": 100,
            "source_exchange_rate": 1,
            "target_exchange_rate": 1,
            "reference_no": transfer.reference_number,
            "reference_date": nowdate(),
        }).insert().submit()
        self.journal(-20, reference=transfer.reference_number)
        receipt = self.journal(100, reference=valid.reference_number)
        refund = self.journal(-20, reference=valid.reference_number)

        start_auto_reconcile([reverse, transfer, valid], nowdate(), nowdate(), False, None, None)

        self.assertFalse(reverse.reload().payment_entries)
        self.assertFalse(transfer.reload().payment_entries)
        self.assertFalse(payment.reload().clearance_date)
        self.assertCountEqual([row.allocated_amount for row in valid.reload().payment_entries], [100, -20])
        self.assertEqual(receipt.reload().clearance_date, getdate())
        self.assertEqual(refund.reload().clearance_date, getdate())

    def test_full_offer_is_capped_and_explicit_partials_are_preserved(self):
        journal = self.journal(100)
        first = create_test_bank_transaction(self.bank, deposit=40)
        self.match(first, (journal, 100))
        self.assertEqual(first.reload().allocated_amount, 40)
        second = create_test_bank_transaction(self.bank, deposit=60)
        self.match(second, (journal, 20))
        self.assertEqual(second.reload().unallocated_amount, 40)
        self.assertFalse(journal.reload().clearance_date)
        third = create_test_bank_transaction(self.bank, deposit=40)
        self.match(third, (journal, 40))
        self.assertEqual(journal.reload().clearance_date, getdate())
        first.remove_payment_entries()
        self.assertFalse(journal.reload().clearance_date)

    def test_reciprocal_statements_consume_and_restore_each_balance_once(self):
        withdrawal = create_test_bank_transaction(self.bank, withdrawal=100)
        first = create_test_bank_transaction(self.bank, deposit=40)
        second = create_test_bank_transaction(self.bank, deposit=60)
        with self.assertRaises(frappe.ValidationError):
            self.match(first, (second, 40))
        self.match(first, (withdrawal, 100))
        self.assertEqual(withdrawal.reload().unallocated_amount, 60)
        self.match(second, (withdrawal, 60))
        self.assertEqual(withdrawal.reload().unallocated_amount, 0)
        first.reload().remove_payment_entries()
        self.assertEqual(withdrawal.reload().unallocated_amount, 40)
        self.assertEqual(second.reload().unallocated_amount, 0)
