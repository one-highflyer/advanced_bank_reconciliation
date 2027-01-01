"""Bank-side amounts for matching, allocation and clearance of payments and journals."""

import frappe
from frappe.utils import flt, getdate


def allocation_limit(transaction, selected):
    """A prior offset increases the receipt needed to reach the statement amount."""
    previous = flt(getattr(transaction, "allocated_amount", 0))
    remaining = flt(transaction.unallocated_amount)
    if selected > 0 and previous < 0:
        # Stored remaining is magnitude - abs(previous). We need magnitude - previous.
        return remaining + abs(previous) - previous
    return remaining


def get_bank_amounts(vouchers):
    """Return signed bank amounts. Journals only require ledgers linked to a Bank Account."""
    if not vouchers:
        return {}

    rows = frappe.db.sql(
        """
        SELECT gl.voucher_type, gl.voucher_no, gl.account,
            SUM(gl.debit_in_account_currency) AS debit,
            SUM(gl.credit_in_account_currency) AS credit
        FROM `tabGL Entry` gl
        JOIN `tabAccount` a ON a.name = gl.account
        WHERE gl.is_cancelled = 0 AND a.account_type = 'Bank'
            AND (gl.voucher_type, gl.voucher_no) IN %(vouchers)s
            AND (gl.voucher_type <> 'Journal Entry' OR EXISTS (
                SELECT 1 FROM `tabBank Account` ba
                WHERE ba.account = gl.account AND ba.company = gl.company
            ))
        GROUP BY gl.voucher_type, gl.voucher_no, gl.account
        """,
        {"vouchers": vouchers},
        as_dict=True,
    )
    amounts = {}
    for row in rows:
        # A voucher reference cannot distinguish opposing lines on the same account.
        value = None if row.debit and row.credit else row.debit - row.credit
        amounts.setdefault((row.voucher_type, row.voucher_no), {})[row.account] = value
    return amounts


def get_consumed_allocations(vouchers):
    """Both a refund offset and a direct match consume the remaining bank amount."""
    if not vouchers:
        return {}

    rows = frappe.db.sql(
        """
        SELECT p.payment_document, p.payment_entry, a.account,
            SUM(ABS(p.allocated_amount)) AS total, MAX(t.date) AS latest_date,
            SUM(CASE WHEN t.deposit > 0 THEN p.allocated_amount ELSE -p.allocated_amount END) AS net
        FROM `tabBank Transaction Payments` p
        JOIN `tabBank Transaction` t ON t.name = p.parent
        JOIN `tabBank Account` a ON a.name = t.bank_account
        WHERE t.docstatus = 1 AND (p.payment_document, p.payment_entry) IN %(vouchers)s
        GROUP BY p.payment_document, p.payment_entry, a.account
        """,
        {"vouchers": vouchers},
        as_dict=True,
    )
    allocations = {}
    for row in rows:
        row.latest_date = getdate(row.latest_date)
        allocations.setdefault((row.payment_document, row.payment_entry), {})[row.account] = row
    return allocations


def get_voucher_clearance_dates(keys):
    """Use the latest statement date only when all bank legs match in full."""
    if not keys:
        return {}
    precision = frappe.get_precision("Bank Transaction Payments", "allocated_amount")
    posted = get_bank_amounts(keys)
    consumed = get_consumed_allocations(keys)
    dates = {}
    for key in keys:
        amounts = posted.get(key, {})
        used = consumed.get(key, {})
        complete = amounts and amounts.keys() == used.keys() and all(
            amount
            and flt(used[account].total - abs(amount), precision) == 0
            and flt(used[account].net - amount, precision) == 0
            for account, amount in amounts.items()
        )
        dates[key] = max(row.latest_date for row in used.values()) if complete else None
    return dates
