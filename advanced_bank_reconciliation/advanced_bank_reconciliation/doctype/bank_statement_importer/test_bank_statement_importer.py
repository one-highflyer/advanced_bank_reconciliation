# Copyright (c) 2024, High Flyer and Contributors
# See license.txt

from datetime import date

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import nowdate

from advanced_bank_reconciliation.api import statement_import
from advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.tests.fixtures import (
    TEST_COMPANY,
    TEST_COMPANY_2,
    create_test_bank_transaction,
    setup_abr_test_data,
)

from advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.bank_statement_importer.bank_statement_importer import (
    build_table,
    form_start_import,
    get_last_transaction,
    get_selected_bank_mapping,
    is_truthy,
    normalize_mapping_for_headers,
    parse_date,
    parse_json_if_required,
    publish_records,
)


class TestBankStatementImporter(FrappeTestCase):
    def test_date_parser(self):
        expected_date = date(2024, 5, 9)

        # d/m/Y
        self.assertEqual(self.convert_date("9/05/2024", "d/m/Y"), expected_date)
        # m/d/Y
        self.assertEqual(self.convert_date("5/09/2024", "m/d/Y"), expected_date)
        # Y/m/d
        self.assertEqual(self.convert_date("2024/05/09", "Y/m/d"), expected_date)
        # Y/d/m
        self.assertEqual(self.convert_date("2024/09/05", "Y/d/m"), expected_date)

    def test_get_selected_bank_mapping_with_same_amount_and_code(self):
        importer_data = {
            "date_select": "Txn Date",
            "same_amount_field": 1,
            "amount_select": "Amount",
            "description_select": "Description",
            "reference_number_select": "Reference",
            "particulars_select": "Particulars",
            "code_select": "Code",
            "other_party_select": "Counterparty",
        }
        self.assertEqual(
            get_selected_bank_mapping(importer_data),
            {
                "date": "Txn Date",
                "deposit": "Amount",
                "withdrawal": "Amount",
                "description": "Description",
                "reference_number": "Reference",
                "custom_particulars": "Particulars",
                "custom_code": "Code",
                "bank_party_name": "Counterparty",
            },
        )

    def test_get_selected_bank_mapping_with_separate_amount_fields(self):
        importer_data = {
            "date_select": "Date",
            "same_amount_field": 0,
            "deposit_select": "Credit",
            "withdrawal_select": "Debit",
        }
        self.assertEqual(
            get_selected_bank_mapping(importer_data),
            {"date": "Date", "deposit": "Credit", "withdrawal": "Debit"},
        )

    def test_parse_json_if_required_and_is_truthy(self):
        self.assertEqual(parse_json_if_required('{"save_mapping_for_future_use": 1}'), {"save_mapping_for_future_use": 1})
        self.assertEqual(parse_json_if_required({"bank_account": "BA-001"}), {"bank_account": "BA-001"})
        self.assertEqual(parse_json_if_required(""), {})
        self.assertEqual(parse_json_if_required("{"), {})
        self.assertEqual(parse_json_if_required("not json"), {})
        self.assertTrue(is_truthy("1"))
        self.assertTrue(is_truthy("true"))
        self.assertFalse(is_truthy("false"))

    def test_normalize_mapping_for_headers_skips_stale_optional_selections(self):
        mapping = {
            "date_select": "Date",
            "same_amount_field": 1,
            "amount_select": "Amount",
            "description_select": "Description",
            "reference_number_select": "Reference Number",
            "particulars_select": "Old Particulars",
            "code_select": "Old Code",
            "other_party_select": "Old Other Party",
        }
        normalized = normalize_mapping_for_headers(
            mapping,
            ["Date", "Amount", "Description", "Reference Number"],
        )
        self.assertEqual(normalized["particulars_select"], "")
        self.assertEqual(normalized["code_select"], "")
        self.assertEqual(normalized["other_party_select"], "")

    def test_normalize_mapping_for_headers_requires_core_columns(self):
        mapping = {
            "date_select": "Old Date",
            "same_amount_field": 1,
            "amount_select": "Amount",
            "description_select": "Description",
            "reference_number_select": "Reference Number",
        }
        with self.assertRaises(frappe.ValidationError):
            normalize_mapping_for_headers(
                mapping,
                ["Date", "Amount", "Description", "Reference Number"],
            )

    def convert_date(self, date_str, date_format):
        return parse_date(date_str, date_format)

class TestDeskStatementImport(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account = setup_abr_test_data()
        cls.bank = frappe.db.get_value("Bank Account", cls.account, "bank")
        cls.mapping = {
            "bank_account": cls.account, "date_select": "Date", "date_format": "Y-m-d",
            "same_amount_field": 1, "amount_select": "Amount", "positive_field": "Deposit",
            "description_select": "Details", "reference_number_select": "Reference",
        }
        cls.headers = ["Date", "Amount", "Details", "Reference"]
        cls.users = {}
        for role in ("Accounts User", "Accounts Manager", "Purchase Manager", "Sales User"):
            user = frappe.get_doc({
                "doctype": "User", "email": "statement-" + role.lower().replace(" ", "-") + "@example.invalid",
                "first_name": "Statement", "send_welcome_email": 0, "roles": [{"role": role}],
            }).insert()
            cls.users[role] = user.name

    def setUp(self):
        frappe.db.savepoint("import_test")
        self.addCleanup(frappe.db.rollback, save_point="import_test")

    def table(self, *rows):
        return build_table(self.mapping, self.headers, list(rows))

    def test_publish_records_converts_numeric_reference_to_text(self):
        table = self.table([nowdate(), 100, "Numeric reference", 123])
        self.assertTrue(publish_records(frappe.as_json(table)))
        self.assertEqual(
            frappe.db.get_value("Bank Transaction", {
                "bank_account": self.account, "description": "Numeric reference",
            }, "reference_number"),
            "123",
        )

    def test_duplicate_checks_continue_after_new_rows_and_require_confirmation(self):
        new = [nowdate(), 25, "Card receipt", "Card"]
        fee = [nowdate(), -5, "Statement fee", "Fee"]
        create_test_bank_transaction(self.account, withdrawal=5, description=fee[2], reference_number=fee[3])
        table = self.table(new, fee, new)
        self.assertEqual([row[7] for row in table[1:]], [0, 1, 1])
        table[2][7] = 0  # The server must check the actual statement again.
        count = frappe.db.count("Bank Transaction", {"bank_account": self.account})
        with self.assertRaises(frappe.ValidationError):
            publish_records(frappe.as_json(table), confirmed_duplicate_rows=[2])
        self.assertEqual(frappe.db.count("Bank Transaction", {"bank_account": self.account}), count)
        self.assertTrue(publish_records(frappe.as_json(table), confirmed_duplicate_rows=[1, 2]))

    def test_credit_card_duplicate_matches_posted_direction(self):
        frappe.db.set_value("Bank Account", self.account, "is_credit_card", 1)
        row = [nowdate(), 40, "Card charge", "Charge"]
        table = self.table(row)
        self.assertTrue(publish_records(frappe.as_json(table)))
        self.assertEqual(self.table(row)[1][7], 1)

    def test_bank_account_switch_cannot_reuse_another_preview(self):
        table = self.table([nowdate(), 50, "Bank deposit", "Deposit"])
        with self.assertRaises(frappe.ValidationError):
            publish_records(frappe.as_json(table), {"bank_account": "Changed account"})

    def test_company_switch_cannot_preview_or_publish_the_previous_bank(self):
        row = [nowdate(), 50, "Company switch", "Deposit"]
        table = self.table(row)
        mapping = dict(self.mapping, company=TEST_COMPANY_2)
        with self.assertRaises(frappe.ValidationError):
            build_table(mapping, self.headers, [row])
        with self.assertRaises(frappe.ValidationError):
            publish_records(frappe.as_json(table), mapping)
        self.assertFalse(frappe.db.exists("Bank Transaction", {
            "bank_account": self.account, "description": "Company switch",
        }))
        mapping["company"] = TEST_COMPANY
        self.assertTrue(publish_records(frappe.as_json(table), mapping))

    def test_users_without_bank_transaction_access_cannot_read_or_import(self):
        row = [nowdate(), 50, "Deposit", "Sale"]
        table = self.table(row)
        for role in ("Purchase Manager", "Sales User"):
            with self.subTest(role=role), self.set_user(self.users[role]):
                with self.assertRaises(frappe.PermissionError):
                    get_last_transaction(self.account)
                with self.assertRaises(frappe.PermissionError):
                    self.table(row)
                with self.assertRaises(frappe.PermissionError):
                    publish_records(frappe.as_json(table))

    def test_accounting_roles_can_import_without_reading_or_saving_bank_settings(self):
        frappe.db.set_value("Bank", self.bank, "bank_statement_date_format", "d/m/Y")
        for role in ("Accounts User", "Accounts Manager"):
            reference = "Deposit " + role
            with self.subTest(role=role), self.set_user(self.users[role]):
                context = statement_import.get_import_context(self.account)
                self.assertFalse(context["can_save_mapping"])
                self.assertEqual(context["bank_mapping"], {"date_format": "Auto"})
                mapping = dict(self.mapping, save_mapping_for_future_use=True)
                table = self.table([nowdate(), 10, "Deposit", reference])
                self.assertTrue(publish_records(frappe.as_json(table), mapping))
                latest = get_last_transaction(self.account)
                self.assertEqual(latest.currency, context["currency"])
        self.assertEqual(frappe.db.get_value("Bank", self.bank, "bank_statement_date_format"), "d/m/Y")

    def test_private_file_access_checked_before_parsing_statement(self):
        uploaded = frappe.get_doc({
            "doctype": "File", "file_name": "Statement.csv", "is_private": 1,
            "content": f"Date,Amount,Details,Reference\n{nowdate()},20,Transfer,Sale\n".encode(),
        }).insert()
        with self.set_user(self.users["Accounts User"]), self.assertRaises(frappe.PermissionError):
            form_start_import(uploaded.file_url, self.account)
        mapped = form_start_import(uploaded.file_url, self.account)
        self.assertEqual(mapped["header"], self.headers)

    def test_bank_rec_import_uses_owned_file_without_bank_permissions(self):
        with self.set_user(self.users["Accounts User"]):
            self.assertFalse(frappe.has_permission("Bank", "read"))
            uploaded = frappe.get_doc({
                "doctype": "File", "file_name": "Deposits.csv", "is_private": 1,
                "content": f"Date,Amount,Details,Reference\n{nowdate()},50,Receipt,Sale\n".encode(),
            }).insert()
            prepared = statement_import.prepare_statement(self.account, uploaded.name)
            self.assertEqual(prepared["headers"], self.headers)
            mapping = dict(self.mapping, save_mapping_for_future_use=True)
            preview = statement_import.preview_statement(self.account, uploaded.name, mapping)
            self.assertEqual(preview["summary"]["ready"], 1)
            result = statement_import.import_statement(
                self.account, uploaded.name, mapping, [0], preview["file_hash"], preview["account_revision"]
            )
            self.assertEqual(result["imported_count"], 1)
            self.assertFalse(result["mapping_saved"])
            self.assertTrue(result["warnings"])
            self.assertFalse(frappe.has_permission("Bank", "read"))
