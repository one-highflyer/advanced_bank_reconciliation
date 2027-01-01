# Copyright (c) 2024, High Flyer and contributors
# For license information, please see license.txt
import json
from datetime import datetime

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate
from frappe.utils.csvutils import read_csv_content
from frappe.utils.xlsxutils import (
    read_xls_file_from_attached_file,
    read_xlsx_file_from_attached_file,
)

from advanced_bank_reconciliation.utils.logger import get_logger


def flip_amount_for_credit_card(doc):
    """Swap deposit and withdrawal on a Bank Transaction document when the
    target Bank Account is flagged as a credit card.

    Credit-card statements typically put charges and payments under one
    "Amount" column; importers route positive amounts to deposit, but for
    credit-card accounts treated as Bank/Asset the sign is inverted (charges
    should be withdrawals, payments should be deposits).

    This helper is called explicitly from statement-import flows only. Manual
    Bank Transaction creation and direct API insertions are not flipped; the
    caller is expected to provide values in the correct orientation.
    """
    if not doc.bank_account:
        return

    if not frappe.db.has_column("Bank Account", "is_credit_card"):
        return

    is_credit_card = frappe.db.get_value(
        "Bank Account", doc.bank_account, "is_credit_card"
    )
    if not is_credit_card:
        return

    original_deposit = flt(doc.deposit)
    original_withdrawal = flt(doc.withdrawal)
    if original_deposit == 0 and original_withdrawal == 0:
        return

    doc.deposit = original_withdrawal
    doc.withdrawal = original_deposit


BANK_MAPPING_FIELD_ORDER = [
    "date",
    "deposit",
    "withdrawal",
    "description",
    "reference_number",
    "custom_particulars",
    "custom_code",
    "bank_party_name",
]


class BankStatementImporter(Document):
    pass


def read_content(content, extension):
    if extension not in ("csv", "xlsx", "xls"):
        frappe.throw(
            _("Import template should be of type .csv, .xlsx or .xls"),
            title="Template Error",
        )

    if extension == "csv":
        data = read_csv_content(content)
    elif extension == "xlsx":
        data = read_xlsx_file_from_attached_file(fcontent=content)
    elif extension == "xls":
        data = read_xls_file_from_attached_file(content)

    return data


def start_import(file_path, bank_account):
    from advanced_bank_reconciliation.api.statement_import import (
        _account_context,
        _bank_mapping,
        _read_statement,
    )

    account, _currency, _is_credit_card = _account_context(bank_account)
    if not isinstance(file_path, str) or not file_path:
        frappe.throw(_("Select an uploaded statement file."))
    file_id = frappe.db.get_value("File", {"file_url": file_path})
    # Desk has no encoding selector. Keep Frappe's CSV fallback order.
    headers, rows, _file_hash = _read_statement(
        file_id, fallback_encodings=("windows-1250", "windows-1252")
    )
    bank, mapping = _bank_mapping(account)
    return {
        "header": headers,
        "body": rows,
        "bank_mapping": mapping,
        "can_save_mapping": bool(bank and frappe.has_permission("Bank", "write", doc=bank)),
    }


def parse_amount(amount_str):
    """Parse amount string using frappe's flt() which handles comma separators"""
    if not amount_str or amount_str == "":
        return 0.0

    # Use frappe's built-in flt() which handles commas, whitespace, and formatting
    result = flt(amount_str)

    # Validate that non-zero strings don't parse to zero (indicates invalid format)
    if (
        result == 0.0
        and amount_str
        and str(amount_str).strip() not in ("0", "0.0", "0.00", "-", "")
    ):
        frappe.throw(
            _("Could not parse amount '{0}'. Please check your CSV format.").format(
                amount_str
            )
        )

    return result


def parse_json_if_required(data):
    if isinstance(data, str):
        value = data.strip()
        if not value:
            return {}
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}

    if isinstance(data, dict):
        return data

    return {}


def is_truthy(value):
    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return value == 1

    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def get_selected_bank_mapping(importer_data):
    selected_mapping = {}

    if importer_data.get("date_select"):
        selected_mapping["date"] = importer_data.get("date_select")

    if is_truthy(importer_data.get("same_amount_field")):
        amount_field = importer_data.get("amount_select")
        if amount_field:
            selected_mapping["deposit"] = amount_field
            selected_mapping["withdrawal"] = amount_field
    else:
        if importer_data.get("deposit_select"):
            selected_mapping["deposit"] = importer_data.get("deposit_select")
        if importer_data.get("withdrawal_select"):
            selected_mapping["withdrawal"] = importer_data.get("withdrawal_select")

    if importer_data.get("description_select"):
        selected_mapping["description"] = importer_data.get("description_select")

    if importer_data.get("reference_number_select"):
        selected_mapping["reference_number"] = importer_data.get("reference_number_select")

    if importer_data.get("particulars_select"):
        selected_mapping["custom_particulars"] = importer_data.get("particulars_select")

    if importer_data.get("code_select"):
        selected_mapping["custom_code"] = importer_data.get("code_select")

    if importer_data.get("other_party_select"):
        selected_mapping["bank_party_name"] = importer_data.get("other_party_select")

    return selected_mapping


def save_bank_mapping_for_future_use(bank_account, importer_data):
    from advanced_bank_reconciliation.api.statement_import import _mapping_save_state, _save_mapping

    mapping = dict(importer_data, same_amount_field=is_truthy(importer_data.get("same_amount_field")))
    bank, warnings = _mapping_save_state(bank_account, mapping)
    for warning in warnings:
        frappe.msgprint(warning, title=_("Warning"), indicator="orange")
    if bank:
        mapping["date_format"] = mapping.get("date_format") or bank.bank_statement_date_format or "Auto"
        _save_mapping(bank, mapping)


def normalize_mapping_for_headers(mapping, data_headers):
    mapping = dict(mapping)

    fields_to_validate = [
        ("date_select", _("Date"), True),
        ("description_select", _("Description"), True),
        ("reference_number_select", _("Reference Number"), True),
    ]
    if is_truthy(mapping.get("same_amount_field")):
        fields_to_validate.append(("amount_select", _("Amount"), True))
    else:
        fields_to_validate.append(("deposit_select", _("Deposit"), True))
        fields_to_validate.append(("withdrawal_select", _("Withdrawal"), True))

    for select_key, label in (
        ("particulars_select", _("Particulars")),
        ("code_select", _("Code")),
        ("other_party_select", _("Other Party")),
    ):
        fields_to_validate.append((select_key, label, False))

    missing_required = []
    missing = []
    skipped_optional = []
    for select_key, label, is_required in fields_to_validate:
        value = mapping.get(select_key)
        if not value:
            if is_required:
                missing_required.append(str(label))
        elif value not in data_headers:
            if is_required:
                missing.append(f"'{value}' (selected for {label})")
            else:
                skipped_optional.append(str(label))
                mapping[select_key] = ""

    if missing_required or missing:
        parts = []
        if missing_required:
            parts.append(
                _("Please select a column for: {0}.").format(", ".join(missing_required))
            )
        if missing:
            parts.append(
                _(
                    "The following selected columns are not present in the uploaded file: {0}."
                ).format(", ".join(missing))
            )
        parts.append(_("Re-pick the correct columns from the dropdowns above and click Map Fields again."))
        frappe.throw(
            " ".join(parts),
            title=_("Column Mapping Error"),
        )

    if skipped_optional:
        frappe.msgprint(
            _("Optional saved column mappings were skipped because they are not in this file: {0}.").format(
                ", ".join(skipped_optional)
            ),
            title=_("Saved Field Mapping"),
            indicator="orange",
        )

    return mapping


def _check_selected_company(mapping, bank_account):
    if mapping.get("company") and mapping["company"] != bank_account.company:
        frappe.throw(_("The bank account belongs to another company. Select the bank account again."))


def build_table(mapping, data_headers, data_body):
    from advanced_bank_reconciliation.api.statement_import import _account_context

    bank_account, currency, is_credit_card = _account_context(mapping.get("bank_account"))
    _check_selected_company(mapping, bank_account)
    tbl = []
    tbl_header = [
        "Date",
        "Deposit",
        "Withdrawal",
        "Description",
        "Reference Number",
        "Bank Account",
        "Currency",
        "Is Duplicated",
        "Particulars",
        "Code",
        "Other Party",
    ]
    tbl.append(tbl_header)

    mapping = normalize_mapping_for_headers(mapping, data_headers)

    for data_row in data_body:
        # Skip empty rows
        if not data_row or all(cell is None or cell == "" for cell in data_row):
            continue

        tbl_row = []
        # Date
        date = data_row[data_headers.index(mapping["date_select"])]
        date = parse_date(date, mapping["date_format"])
        tbl_row.append(date)
        # Deposit/Withdrawal
        if is_truthy(mapping.get("same_amount_field")):
            val = parse_amount(data_row[data_headers.index(mapping["amount_select"])])
            if val >= 0:
                tbl_row.append(
                    abs(val) if mapping["positive_field"] == "Deposit" else 0
                )
                tbl_row.append(
                    abs(val) if mapping["positive_field"] == "Withdrawal" else 0
                )
            else:
                tbl_row.append(
                    abs(val) if mapping["positive_field"] == "Withdrawal" else 0
                )
                tbl_row.append(
                    abs(val) if mapping["positive_field"] == "Deposit" else 0
                )
        else:
            tbl_row.append(
                parse_amount(data_row[data_headers.index(mapping["deposit_select"])])
            )
            tbl_row.append(
                parse_amount(data_row[data_headers.index(mapping["withdrawal_select"])])
            )
        # Description
        tbl_row.append(data_row[data_headers.index(mapping["description_select"])])
        # Reference Number
        tbl_row.append(data_row[data_headers.index(mapping["reference_number_select"])])
        tbl_row.append(bank_account.name)
        tbl_row.append(currency)
        tbl_row.append(0)  # Duplicate flags are set after reading the whole statement.

        # Particulars
        particulars_value = ""
        if (
            mapping.get("particulars_select")
            and mapping["particulars_select"] in data_headers
        ):
            particulars_value = (
                data_row[data_headers.index(mapping["particulars_select"])] or ""
            )
        tbl_row.append(particulars_value)

        # Code
        code_value = ""
        if mapping.get("code_select") and mapping["code_select"] in data_headers:
            code_value = data_row[data_headers.index(mapping["code_select"])] or ""
        tbl_row.append(code_value)

        # Other Party
        other_party_value = ""
        if (
            mapping.get("other_party_select")
            and mapping["other_party_select"] in data_headers
        ):
            other_party_value = (
                data_row[data_headers.index(mapping["other_party_select"])] or ""
            )
        tbl_row.append(other_party_value)

        tbl.append(tbl_row)

    for index in _duplicate_indices(tbl[1:], bank_account.name, is_credit_card):
        tbl[index + 1][7] = 1
    return tbl


def _duplicate_indices(rows, bank_account, is_credit_card):
    """Flag existing transactions and later copies of a row in the same statement."""
    from advanced_bank_reconciliation.api.statement_import import _fingerprint

    if not rows:
        return []
    existing = frappe.get_list(
        "Bank Transaction",
        filters={
            "bank_account": bank_account,
            "docstatus": ["!=", 2],
            "date": ["in", sorted({str(row[0]) for row in rows if row[0]})],
        },
        fields=["date", "deposit", "withdrawal", "description", "reference_number"],
        limit_page_length=0,
    )
    seen = {_fingerprint(row) for row in existing}
    duplicates = []
    for index, row in enumerate(rows):
        deposit, withdrawal = (row[2], row[1]) if is_credit_card else (row[1], row[2])
        key = _fingerprint({
            "date": row[0], "deposit": deposit, "withdrawal": withdrawal,
            "description": row[3], "reference_number": row[4],
        })
        if key in seen:
            duplicates.append(index)
        seen.add(key)
    return duplicates


def parse_date(date_str, format):
    if not date_str:
        return None
    if format == "Auto":
        return getdate(date_str)

    # Define format patterns mapping
    format_patterns = {
        # Slash-separated
        "Y/m/d": "%Y/%m/%d",
        "d/m/Y": "%d/%m/%Y",
        "dd/mm/YY": "%d/%m/%y",
        "m/d/Y": "%m/%d/%Y",
        "m/d/YY": "%m/%d/%y",
        "Y/d/m": "%Y/%d/%m",

        # Dash-separated
        "m-d-Y": "%m-%d-%Y",
        "m-d-YY": "%m-%d-%y",
        "d-m-Y": "%d-%m-%Y",
        "d-m-YY": "%d-%m-%y",
        "Y-m-d": "%Y-%m-%d",

        # Dot-separated
        "d.m.Y": "%d.%m.%Y",
        "d.m.YY": "%d.%m.%y",
        "Y.m.d": "%Y.%m.%d",
        "m.d.Y": "%m.%d.%Y",
        "m.d.YY": "%m.%d.%y",
    }

    # Try to parse with specified format
    pattern = format_patterns.get(format)
    if pattern:
        try:
            return datetime.strptime(str(date_str), pattern).date()
        except (ValueError, TypeError):
            pass

    # Fallback to auto detection
    try:
        return getdate(date_str)
    except (ValueError, TypeError):
        return None


@frappe.whitelist()
def form_start_import(data_import, bank_account):
    return start_import(data_import, bank_account)


@frappe.whitelist()
def map_fields(data, data_headers, data_body):
    from advanced_bank_reconciliation.api.statement_import import _json_value

    return build_table(
        _json_value(data, "Column mapping", dict),
        _json_value(data_headers, "Column headers", list),
        _json_value(data_body, "Statement rows", list),
    )


@frappe.whitelist()
def get_last_transaction(bank_account):
    from advanced_bank_reconciliation.api.statement_import import _account_context

    _account_context(bank_account)
    last_transaction = frappe.get_list(
        "Bank Transaction",
        filters={"bank_account": bank_account, "docstatus": 1},
        fields=["date", "deposit", "withdrawal", "currency"],
        order_by="date desc, creation desc",
        limit_page_length=1,
    )

    if last_transaction:
        return last_transaction[0]
    return None


@frappe.whitelist(methods=["POST"])
def publish_records(data_import, importer_data=None, confirmed_duplicate_rows=None):
    from advanced_bank_reconciliation.api.statement_import import _account_context, _indices, _json_value

    dataset = _json_value(data_import, "Bank statement", list)[1:]
    if not dataset or any(not isinstance(row, list) or len(row) < 7 for row in dataset):
        frappe.throw(_("Map the statement columns again before importing."))
    mapping = parse_json_if_required(importer_data)
    account, currency, is_credit_card = _account_context(dataset[0][5], for_update=True)
    _check_selected_company(mapping, account)
    if mapping.get("bank_account", account.name) != account.name or any(
        row[5] != account.name or row[6] != currency for row in dataset
    ):
        frappe.throw(_("The bank account or currency changed. Map the statement again."))

    for permission in ("create", "submit"):
        frappe.has_permission("Bank Transaction", permission, throw=True)

    confirmed = _indices(confirmed_duplicate_rows or [], "Confirmed duplicate rows", len(dataset))
    if confirmed != _duplicate_indices(dataset, account.name, is_credit_card):
        frappe.throw(_("Review and confirm the possible duplicates before importing."))

    import_success = False
    frappe.db.savepoint("bank_statement_rows")
    try:
        for item in dataset:
            bank_transaction_dict = {
                "date": item[0],
                "bank_account": item[5],
                "currency": item[6],
                "deposit": item[1],
                "withdrawal": item[2],
                "reference_number": str(item[4]) if item[4] is not None else None,
                "description": str(item[3]) if item[3] else None,
            }

            particulars = item[8] if len(item) > 8 else None
            code = None
            other_party = None

            # New dataset format has: [.., is_duplicated, particulars, code, other_party]
            if len(item) > 10:
                code = item[9]
                other_party = item[10]
            # Legacy dataset format has: [.., is_duplicated, particulars, other_party]
            elif len(item) > 9:
                other_party = item[9]

            if particulars:
                bank_transaction_dict["custom_particulars"] = str(particulars)

            if code:
                bank_transaction_dict["custom_code"] = str(code)

            if other_party:
                bank_transaction_dict["bank_party_name"] = str(other_party)

            bank_transaction = frappe.new_doc("Bank Transaction")
            bank_transaction.update(bank_transaction_dict)
            flip_amount_for_credit_card(bank_transaction)
            bank_transaction.insert()
            bank_transaction.submit()
        import_success = True
    except Exception:
        frappe.db.rollback(save_point="bank_statement_rows")
        get_logger().exception("Could not import statement rows")

    # Mapping saves are independent of statement imports and need normal Bank access.
    if is_truthy(mapping.get("save_mapping_for_future_use")):
        frappe.db.savepoint("bank_statement_mapping")
        try:
            save_bank_mapping_for_future_use(account, mapping)
        except Exception:
            frappe.db.rollback(save_point="bank_statement_mapping")
            get_logger().exception("Could not save bank statement mapping")
            frappe.msgprint(
                _("The field mapping could not be saved."),
                title=_("Warning"),
                indicator="orange",
            )

    return import_success
