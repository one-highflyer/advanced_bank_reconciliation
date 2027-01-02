# Copyright (c) 2024, HighFlyer and contributors
# For license information, please see license.txt
import json
import math
from collections import defaultdict

import frappe
from advanced_bank_reconciliation.api.permission import (
	assert_bank_account_access,
	assert_bank_transaction_access,
	assert_voucher_access,
	assert_company_access,
	assert_party_access,
)
from advanced_bank_reconciliation.utils.bank_allocations import (
	allocation_limit,
	get_bank_amounts,
	get_consumed_allocations,
	get_voucher_clearance_dates,
)
from advanced_bank_reconciliation.utils.logger import get_logger
from erpnext import get_default_cost_center
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
	get_account_balance as get_erpnext_account_balance,
)
from erpnext.setup.utils import get_exchange_rate
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.custom import ConstantColumn
from frappe.utils import cint, create_batch, flt, getdate

logger = get_logger()

class AdvanceBankReconciliationTool(Document):
	pass


def _get_party_display_value(doctype, docname, display_cache=None, meta_cache=None):
	"""Resolve a human-readable display value for a linked party-like document."""
	if not doctype or not docname:
		return ""

	cache_key = (doctype, docname)
	if display_cache is not None and cache_key in display_cache:
		return display_cache[cache_key]

	title_field_map = {
		"Customer": "customer_name",
		"Supplier": "supplier_name",
		"Employee": "employee_name",
	}

	if frappe.session.user != "Administrator" and not frappe.has_permission(doctype, "read", docname):
		return ""

	fieldname = title_field_map.get(doctype)
	if not fieldname:
		try:
			meta = meta_cache.get(doctype) if meta_cache is not None else None
			if meta is None:
				meta = frappe.get_meta(doctype)
				if meta_cache is not None:
					meta_cache[doctype] = meta
			fieldname = meta.title_field or "name"
		except Exception:
			fieldname = "name"

	try:
		display_value = frappe.db.get_value(doctype, docname, fieldname)
	except Exception:
		display_value = None

	display_value = display_value or docname
	if display_cache is not None:
		display_cache[cache_key] = display_value

	return display_value


def _get_je_linked_party_reference(accounts, bank_account):
	"""Find the non-bank-side party source for a Journal Entry allocation."""
	for account in accounts:
		if account.get("account") == bank_account:
			continue
		if account.get("party_type") and account.get("party"):
			return account.get("party_type"), account.get("party")
		if account.get("reference_type") and account.get("reference_name"):
			return account.get("reference_type"), account.get("reference_name")

	return None, None


def _readable_names(doctype, names):
	if not names or frappe.session.user == "Administrator":
		return names
	if not frappe.has_permission(doctype, "read"):
		return set()
	return set(frappe.get_list(
		doctype, filters={"name": ["in", list(names)]}, pluck="name", limit_page_length=0,
	))


def _add_party_display_to_reconciled_transactions(transactions):
	"""Populate a generic Party display for reconciled rows based on linked ERPNext docs."""
	if not transactions:
		return

	payment_entry_names = {
		t.get("payment_entry")
		for t in transactions
		if t.get("payment_document") == "Payment Entry" and t.get("payment_entry")
	}
	journal_entry_names = {
		t.get("payment_entry")
		for t in transactions
		if t.get("payment_document") == "Journal Entry" and t.get("payment_entry")
	}
	sales_invoice_names = {
		t.get("payment_entry")
		for t in transactions
		if t.get("payment_document") == "Sales Invoice" and t.get("payment_entry")
	}
	purchase_invoice_names = {
		t.get("payment_entry")
		for t in transactions
		if t.get("payment_document") == "Purchase Invoice" and t.get("payment_entry")
	}

	payment_entries = {}
	payment_entry_names = _readable_names("Payment Entry", payment_entry_names)
	if payment_entry_names:
		for row in frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", list(payment_entry_names)]},
			fields=["name", "party_type", "party"],
		):
			payment_entries[row.name] = row

	journal_entry_accounts = {}
	journal_entry_names = _readable_names("Journal Entry", journal_entry_names)
	if journal_entry_names:
		for row in frappe.get_all(
			"Journal Entry Account",
			filters={"parent": ["in", list(journal_entry_names)]},
			fields=["parent", "account", "party_type", "party", "reference_type", "reference_name", "idx"],
			order_by="idx asc",
		):
			journal_entry_accounts.setdefault(row.parent, []).append(row)

	sales_invoices = {}
	sales_invoice_names = _readable_names("Sales Invoice", sales_invoice_names)
	if sales_invoice_names:
		for row in frappe.get_all(
			"Sales Invoice",
			filters={"name": ["in", list(sales_invoice_names)]},
			fields=["name", "customer"],
		):
			sales_invoices[row.name] = row

	purchase_invoices = {}
	purchase_invoice_names = _readable_names("Purchase Invoice", purchase_invoice_names)
	if purchase_invoice_names:
		for row in frappe.get_all(
			"Purchase Invoice",
			filters={"name": ["in", list(purchase_invoice_names)]},
			fields=["name", "supplier"],
		):
			purchase_invoices[row.name] = row

	display_cache = {}
	meta_cache = {}

	bank_gl_account_cache = {}

	for transaction in transactions:
		transaction["party_display"] = ""
		payment_document = transaction.get("payment_document")
		docname = transaction.get("payment_entry")

		party_type = None
		party = None

		if payment_document == "Payment Entry" and docname in payment_entries:
			party_type = payment_entries[docname].get("party_type")
			party = payment_entries[docname].get("party")
		elif payment_document == "Journal Entry" and docname in journal_entry_accounts:
			bank_account_name = transaction.get("bank_account")
			if bank_account_name not in bank_gl_account_cache:
				bank_gl_account_cache[bank_account_name] = frappe.get_cached_value(
					"Bank Account", bank_account_name, "account"
				) or ""
			party_type, party = _get_je_linked_party_reference(
				journal_entry_accounts.get(docname, []),
				bank_gl_account_cache[bank_account_name],
			)
		elif payment_document == "Sales Invoice" and docname in sales_invoices:
			party_type = "Customer"
			party = sales_invoices[docname].get("customer")
		elif payment_document == "Purchase Invoice" and docname in purchase_invoices:
			party_type = "Supplier"
			party = purchase_invoices[docname].get("supplier")

		transaction["party_display"] = _get_party_display_value(
			party_type,
			party,
			display_cache=display_cache,
			meta_cache=meta_cache,
		)


@frappe.whitelist()
def get_abr_default_settings():
	"""Return default action settings for the reconciliation dialog."""
	settings = frappe.get_single("Advance Bank Reconciliation Settings")
	return {
		"default_reconciliation_action": settings.default_reconciliation_action or "Match Against Voucher",
		"default_document_type": settings.default_document_type or "Payment Entry",
		"default_journal_entry_type": settings.default_journal_entry_type or "Bank Entry",
		"compact_matching_vouchers_table": bool(settings.compact_matching_vouchers_table),
		"navbar_logo": settings.get("navbar_logo") or "",
	}


@frappe.whitelist()
def get_accounting_dimensions_for_dialog():
	"""Return accounting dimension fields for use in the reconciliation dialog."""
	try:
		from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
			get_accounting_dimensions,
		)
		dimensions = get_accounting_dimensions(as_list=False)
	except ImportError:
		return []
	except Exception:
		logger.warning("Failed to fetch accounting dimensions for dialog", exc_info=True)
		return []

	result = []
	for dim in dimensions:
		has_company_field = bool(frappe.get_meta(dim.document_type).has_field("company"))
		result.append({
			"fieldname": dim.fieldname,
			"fieldtype": "Link",
			"label": dim.label,
			"options": dim.document_type,
			"has_company_field": has_company_field,
		})
	return result


@frappe.whitelist()
def get_bank_transactions(bank_account, from_date=None, to_date=None, company=None):
	bank = assert_bank_account_access(bank_account)
	if company and bank.company != company:
		frappe.throw(_("The bank account belongs to another company."), frappe.PermissionError)
	frappe.has_permission("Bank Transaction", "read", throw=True)
	filters = []
	filters.append(["bank_account", "=", bank_account])
	filters.append(["docstatus", "=", 1])
	filters.append(["unallocated_amount", ">", 0.0])
	if to_date:
		filters.append(["date", "<=", to_date])
	if from_date:
		filters.append(["date", ">=", from_date])
	transactions = frappe.get_list(
		"Bank Transaction",
		limit_page_length=0,
		fields=[
			"date",
			"deposit",
			"withdrawal",
			"currency",
			"description",
			"name",
			"bank_account",
			"company",
			"unallocated_amount",
			"allocated_amount",
			"reference_number",
			"party_type",
			"party",
			"custom_particulars",
			"custom_code",
			"bank_party_name",
		],
		filters=filters,
		order_by="date",
	)
	return transactions

@frappe.whitelist()
def get_reconciled_bank_transactions(bank_account, from_date=None, to_date=None):
	assert_bank_account_access(bank_account)
	frappe.has_permission("Bank Transaction", "read", throw=True)
	bank_transaction = frappe.qb.DocType("Bank Transaction")
	bt_payments = frappe.qb.DocType("Bank Transaction Payments")

	query = (
		frappe.qb.from_(bank_transaction)
		.select(
			bank_transaction.name,
			bank_transaction.date,
			bank_transaction.deposit,
			bank_transaction.withdrawal,
			bank_transaction.currency,
			bank_transaction.description,
			bank_transaction.bank_account,
			bank_transaction.company,
			bank_transaction.unallocated_amount,
			bank_transaction.reference_number,
			bank_transaction.party_type,
			bank_transaction.party,
			bt_payments.payment_document,
			bt_payments.payment_entry,
			bt_payments.allocated_amount,
			bank_transaction.custom_particulars,
			bank_transaction.custom_code,
			bank_transaction.bank_party_name,
		)
		.left_join(bt_payments).on(bank_transaction.name == bt_payments.parent)
		.where(bank_transaction.bank_account == bank_account)
		.where(bank_transaction.docstatus == 1)
		# Include reconciled transactions with a negative unallocated amount to avoid
		# missing reconciled transactions from both tables.
		.where(bank_transaction.unallocated_amount <= 0.0)
		.orderby(bank_transaction.date)
	)

	if to_date:
		query = query.where(bank_transaction.date <= to_date)
	if from_date:
		query = query.where(bank_transaction.date >= from_date)

	transactions = query.run(as_dict=True)
	allowed = _readable_names("Bank Transaction", {row.name for row in transactions})
	transactions = [row for row in transactions if row.name in allowed]
	_add_party_display_to_reconciled_transactions(transactions)
	return transactions

@frappe.whitelist()
def get_account_balance(bank_account: str, till_date):
	bank = assert_bank_account_access(bank_account)
	return get_erpnext_account_balance(bank.name, till_date, bank.company)


@frappe.whitelist()
def update_bank_transaction(bank_transaction_name, reference_number, party_type=None, party=None):
	# updates bank transaction based on the new parameters provided by the user from Vouchers
	bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
	company = bank_transaction.company or frappe.get_cached_value(
		"Bank Account",
		bank_transaction.bank_account,
		"company",
	)
	assert_company_access(company)
	assert_party_access(party_type, party, company=company)
	bank_transaction.reference_number = reference_number
	bank_transaction.party_type = party_type
	bank_transaction.party = party
	bank_transaction.save()
	return frappe.db.get_all(
		"Bank Transaction",
		filters={"name": bank_transaction_name},
		fields=[
			"date",
			"deposit",
			"withdrawal",
			"currency",
			"description",
			"name",
			"bank_account",
			"company",
			"unallocated_amount",
			"allocated_amount",
			"reference_number",
			"party_type",
			"party",
			"custom_particulars",
			"custom_code",
			"bank_party_name",
		],
	)[0]


def _sanitize_dimensions(dimensions):
	"""Filter dimensions dict to only include valid accounting dimension fieldnames."""
	if not dimensions:
		return None
	if isinstance(dimensions, str):
		try:
			dimensions = frappe.parse_json(dimensions)
		except (ValueError, json.JSONDecodeError):
			get_logger().warning(
				"Could not parse dimensions string as JSON: %s. Ignoring.",
				dimensions,
			)
			return None
	if not isinstance(dimensions, dict):
		get_logger().warning(
			"Expected dimensions to be a dict, got %s. Ignoring.",
			type(dimensions).__name__,
		)
		return None
	try:
		from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
			get_accounting_dimensions,
		)
		valid_dims = set(get_accounting_dimensions())
	except ImportError:
		get_logger().warning(
			"Could not import get_accounting_dimensions from ERPNext. "
			"Supplied dimensions %s will not be applied.",
			list(dimensions.keys()),
		)
		return None
	invalid_keys = set(dimensions.keys()) - valid_dims
	if invalid_keys:
		get_logger().warning(
			"Ignoring invalid accounting dimension keys: %s. Valid dimensions: %s",
			invalid_keys, valid_dims,
		)
	return {k: v for k, v in dimensions.items() if k in valid_dims}


@frappe.whitelist()
def create_journal_entry_bts(
	bank_transaction_name,
	reference_number=None,
	reference_date=None,
	posting_date=None,
	entry_type=None,
	second_account=None,
	mode_of_payment=None,
	party_type=None,
	party=None,
	allow_edit=None,
	cost_center=None,
	project=None,
	abr_bank_rule=None,
	dimensions=None,
):
	# Create a new journal entry based on the bank transaction
	bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
	company_account = frappe.get_value("Bank Account", bank_transaction.bank_account, "account")
	account_type = frappe.db.get_value("Account", second_account, "account_type")
	if account_type in ["Receivable", "Payable"]:
		if not (party_type and party):
			frappe.throw(
				_("Party Type and Party is required for Receivable / Payable account {0}").format(
					second_account
				)
			)

	company = bank_transaction.company or frappe.get_value("Account", company_account, "company")
	assert_company_access(company)
	assert_party_access(party_type, party, company=company)
	resolved_cost_center = cost_center or get_default_cost_center(company)
	company_default_currency = frappe.get_cached_value("Company", company, "default_currency")
	company_account_currency = frappe.get_cached_value("Account", company_account, "account_currency")
	second_account_currency = frappe.get_cached_value("Account", second_account, "account_currency")

	# determine if multi-currency Journal or not
	is_multi_currency = (
		True
		if company_default_currency != company_account_currency
		or company_default_currency != second_account_currency
		or company_default_currency != bank_transaction.currency
		else False
	)

	# Use unallocated_amount for the journal entry
	unallocated_amount = bank_transaction.unallocated_amount
	# Determine direction (deposit or withdrawal)
	if bank_transaction.deposit > 0.0:
		deposit = unallocated_amount
		withdrawal = 0.0
	else:
		deposit = 0.0
		withdrawal = unallocated_amount

	accounts = []
	second_account_dict = {
		"account": second_account,
		"account_currency": second_account_currency,
		"credit_in_account_currency": deposit,
		"debit_in_account_currency": withdrawal,
		"cost_center": resolved_cost_center,
	}

	if project:
		second_account_dict["project"] = project

	sanitized_dimensions = _sanitize_dimensions(dimensions)
	if sanitized_dimensions:
		second_account_dict.update(sanitized_dimensions)

	if party_type and party:
		if account_type in ["Receivable", "Payable"]:
			second_account_dict["party_type"] = party_type
			second_account_dict["party"] = party
		else:
			# Cannot use party_type/party on non-Receivable/Payable accounts because
			# GL Entry validation (validate_account_party_type) rejects it. Store as
			# reference instead (e.g., donation from a customer on an income account).
			second_account_dict["reference_type"] = party_type
			second_account_dict["reference_name"] = party

	company_account_dict = {
		"account": company_account,
		"account_currency": company_account_currency,
		"bank_account": bank_transaction.bank_account,
		"credit_in_account_currency": withdrawal,
		"debit_in_account_currency": deposit,
		"cost_center": resolved_cost_center,
	}

	if project:
		company_account_dict["project"] = project
	if sanitized_dimensions:
		company_account_dict.update(sanitized_dimensions)

	# convert transaction amount to company currency
	if is_multi_currency:
		exc_rate = get_exchange_rate(bank_transaction.currency, company_default_currency, posting_date)
		withdrawal_in_company_currency = flt(exc_rate * abs(withdrawal))
		deposit_in_company_currency = flt(exc_rate * abs(deposit))
	else:
		withdrawal_in_company_currency = withdrawal
		deposit_in_company_currency = deposit

	# if second account is of foreign currency, convert and set debit and credit fields.
	if second_account_currency != company_default_currency:
		exc_rate = get_exchange_rate(second_account_currency, company_default_currency, posting_date)
		second_account_dict.update(
			{
				"exchange_rate": exc_rate,
				"credit": deposit_in_company_currency,
				"debit": withdrawal_in_company_currency,
				"credit_in_account_currency": flt(deposit_in_company_currency / exc_rate) or 0,
				"debit_in_account_currency": flt(withdrawal_in_company_currency / exc_rate) or 0,
			}
		)
	else:
		second_account_dict.update(
			{
				"exchange_rate": 1,
				"credit": deposit_in_company_currency,
				"debit": withdrawal_in_company_currency,
				"credit_in_account_currency": deposit_in_company_currency,
				"debit_in_account_currency": withdrawal_in_company_currency,
			}
		)

	# if company account is of foreign currency, convert and set debit and credit fields.
	if company_account_currency != company_default_currency:
		exc_rate = get_exchange_rate(company_account_currency, company_default_currency, posting_date)
		company_account_dict.update(
			{
				"exchange_rate": exc_rate,
				"credit": withdrawal_in_company_currency,
				"debit": deposit_in_company_currency,
			}
		)
	else:
		company_account_dict.update(
			{
				"exchange_rate": 1,
				"credit": withdrawal_in_company_currency,
				"debit": deposit_in_company_currency,
				"credit_in_account_currency": withdrawal_in_company_currency,
				"debit_in_account_currency": deposit_in_company_currency,
			}
		)

	accounts.append(second_account_dict)
	accounts.append(company_account_dict)

	journal_entry_dict = {
		"voucher_type": entry_type,
		"company": company,
		"posting_date": posting_date,
		"cheque_date": reference_date,
		"cheque_no": reference_number,
		"mode_of_payment": mode_of_payment,
	}
	if is_multi_currency:
		journal_entry_dict.update({"multi_currency": True})

	journal_entry = frappe.new_doc("Journal Entry")
	journal_entry.update(journal_entry_dict)
	journal_entry.set("accounts", accounts)

	if abr_bank_rule:
		journal_entry.abr_bank_rule = abr_bank_rule

	if allow_edit:
		return journal_entry

	journal_entry.insert()
	journal_entry.submit()
	logger.info("Created journal entry %s for the unallocated amount %s of bank transaction %s", journal_entry.name, unallocated_amount, bank_transaction.name)

	paid_amount = unallocated_amount

	vouchers = json.dumps(
		[
			{
				"payment_doctype": "Journal Entry",
				"payment_name": journal_entry.name,
				"amount": paid_amount,
			}
		]
	)

	return reconcile_vouchers(bank_transaction_name, vouchers)


@frappe.whitelist()
def create_payment_entry_bts(
	bank_transaction_name,
	reference_number=None,
	reference_date=None,
	party_type=None,
	party=None,
	posting_date=None,
	mode_of_payment=None,
	project=None,
	cost_center=None,
	allow_edit=None,
	abr_bank_rule=None,
	dimensions=None,
):
	from erpnext.accounts.party import get_party_account

	# Create a new payment entry based on the bank transaction
	bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
	payment_type = "Receive" if bank_transaction.deposit > 0.0 else "Pay"

	bank_account = frappe.get_cached_value("Bank Account", bank_transaction.bank_account, "account")
	company = bank_transaction.company or frappe.get_cached_value("Account", bank_account, "company")
	assert_company_access(company)
	assert_party_access(party_type, party, company=company)
	party_account = get_party_account(party_type, party, company)

	bank_currency = bank_transaction.currency
	party_currency = frappe.get_cached_value("Account", party_account, "account_currency")

	exc_rate = get_exchange_rate(bank_currency, party_currency, posting_date)

	amt_in_bank_acc_currency = bank_transaction.unallocated_amount
	amount_in_party_currency = bank_transaction.unallocated_amount * exc_rate

	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = payment_type
	pe.company = company
	pe.reference_no = reference_number
	pe.reference_date = reference_date
	pe.party_type = party_type
	pe.party = party
	pe.posting_date = posting_date
	pe.paid_from = party_account if payment_type == "Receive" else bank_account
	pe.paid_to = party_account if payment_type == "Pay" else bank_account
	pe.bank_account = bank_transaction.bank_account
	pe.set_bank_account_data()
	pe.paid_from_account_currency = party_currency if payment_type == "Receive" else bank_currency
	pe.paid_to_account_currency = party_currency if payment_type == "Pay" else bank_currency
	pe.paid_amount = amount_in_party_currency if payment_type == "Receive" else amt_in_bank_acc_currency
	pe.received_amount = amount_in_party_currency if payment_type == "Pay" else amt_in_bank_acc_currency

	if mode_of_payment:
		pe.mode_of_payment = mode_of_payment
	if project:
		pe.project = project
	if cost_center:
		pe.cost_center = cost_center
	if abr_bank_rule:
		pe.abr_bank_rule = abr_bank_rule
	sanitized_dimensions = _sanitize_dimensions(dimensions)
	if sanitized_dimensions:
		for dim_field, dim_value in sanitized_dimensions.items():
			pe.set(dim_field, dim_value)

	if allow_edit:
		return pe

	pe.validate()

	pe.insert()
	pe.submit()

	vouchers = json.dumps(
		[
			{
				"payment_doctype": "Payment Entry",
				"payment_name": pe.name,
				"amount": amt_in_bank_acc_currency,
			}
		]
	)
	return reconcile_vouchers(bank_transaction_name, vouchers)


def _valid_date_range(start, end):
	start = getdate(start) if start else None
	end = getdate(end) if end else None
	return bool(start and end and start <= end)


@frappe.whitelist()
def auto_reconcile_vouchers(
	bank_account,
	from_date=None,
	to_date=None,
	filter_by_reference_date=None,
	from_reference_date=None,
	to_reference_date=None,
	company=None,
):
	frappe.has_permission("Bank Transaction", "write", throw=True)
	# Reference dates limit vouchers, not the bank transactions selected for matching.
	if (cint(filter_by_reference_date) or (from_date and to_date)) and not _valid_date_range(from_date, to_date):
		frappe.throw(_("Select a valid bank statement date range."))
	if cint(filter_by_reference_date) and not _valid_date_range(
		from_reference_date or from_date, to_reference_date or to_date
	):
		frappe.throw(_("Select a valid reference date range."))
	bank_transactions = get_bank_transactions(bank_account, from_date=from_date, to_date=to_date, company=company)

	if len(bank_transactions) > 10:
		for bank_transaction_batch in create_batch(bank_transactions, 1000):
			frappe.enqueue(
				method="advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.start_auto_reconcile",
				queue="long",
				bank_transactions=bank_transaction_batch,
				from_date=from_date,
				to_date=to_date,
				filter_by_reference_date=filter_by_reference_date,
				from_reference_date=from_reference_date,
				to_reference_date=to_reference_date,
			)
		frappe.msgprint(_("Auto Reconciliation has started in the background"))
	else:
		start_auto_reconcile(
			bank_transactions,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)


def start_auto_reconcile(
	bank_transactions, from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date
):
	previous = frappe.flags.auto_reconcile_vouchers
	frappe.flags.auto_reconcile_vouchers = True
	try:
		return _auto_match(bank_transactions, from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date)
	finally:
		frappe.flags.auto_reconcile_vouchers = previous


def _auto_match(bank_transactions, from_date, to_date, filter_by_reference_date, from_reference_date, to_reference_date):

	reconciled, partially_reconciled = set(), set()
	precision = frappe.get_precision("Bank Transaction", "unallocated_amount")
	for transaction in bank_transactions:
		if not transaction.reference_number:
			continue
		linked_payments = get_linked_payments(
			transaction.name,
			["payment_entry", "journal_entry"],
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)

		linked = frappe.get_all(
			"Bank Transaction Payments", filters={"parent": transaction.name},
			fields=["payment_document", "payment_entry", "allocated_amount"],
		)
		linked_keys = {(row.payment_document, row.payment_entry) for row in linked}
		linked_payments = [row for row in linked_payments if (row[1], row[2]) not in linked_keys]
		if not linked_payments or not any(row[3] > 0 for row in linked_payments):
			continue
		# Payment and journal offsets must net to the statement direction. The
		# magnitude comparison for paid invoice returns does not apply here.
		has_offset = any(row[3] < 0 for row in linked_payments)
		net = flt(sum(row[3] for row in linked_payments), precision)
		remaining = flt(allocation_limit(transaction, net), precision)
		if has_offset and (net <= 0 or net != remaining):
			continue
		# Leave transfer groups with offsets or competing partial matches for manual allocation.
		oversubscribed = len(linked_payments) > 1 and net > remaining
		if has_offset or oversubscribed or any(row.allocated_amount < 0 for row in linked):
			payments = [row[2] for row in linked_payments if row[1] == "Payment Entry"]
			if has_offset:
				payments.extend(name for doctype, name in linked_keys if doctype == "Payment Entry")
			if payments and frappe.db.exists(
				"Payment Entry", {"name": ["in", payments], "payment_type": "Internal Transfer"}
			):
				continue

		# Convert tuple format to dict format for processing
		# linked_payments returns tuples: (rank, doctype, name, paid_amount, ...)
		vouchers = list(
			map(
				lambda entry: {
					"payment_doctype": entry[1],  # doctype
					"payment_name": entry[2],      # name
					"amount": entry[3],            # paid_amount
				},
				linked_payments,
			)
		)

		updated_transaction = reconcile_vouchers(transaction.name, json.dumps(vouchers))

		if updated_transaction.status == "Reconciled":
			reconciled.add(updated_transaction.name)
		elif flt(transaction.unallocated_amount) != flt(updated_transaction.unallocated_amount):
			# Partially reconciled (status = Unreconciled & unallocated amount changed)
			partially_reconciled.add(updated_transaction.name)

	alert_message, indicator = get_auto_reconcile_message(partially_reconciled, reconciled)
	frappe.msgprint(title=_("Auto Reconciliation"), msg=alert_message, indicator=indicator)



def get_auto_reconcile_message(partially_reconciled, reconciled):
	"""Returns alert message and indicator for auto reconciliation depending on result state."""
	alert_message, indicator = "", "blue"
	if not partially_reconciled and not reconciled:
		alert_message = _("No matches occurred via auto reconciliation")
		return alert_message, indicator

	indicator = "green"
	if reconciled:
		alert_message += _("{0} Transaction(s) Reconciled").format(len(reconciled))
		alert_message += "<br>"

	if partially_reconciled:
		alert_message += _("{0} {1} Partially Reconciled").format(
			len(partially_reconciled),
			_("Transactions") if len(partially_reconciled) > 1 else _("Transaction"),
		)

	return alert_message, indicator


def _check_vouchers(transaction, vouchers):
	if not isinstance(vouchers, list) or not vouchers:
		frappe.throw(_("Select at least one voucher."))
	for row in vouchers:
		if not isinstance(row, dict):
			frappe.throw(_("Invalid voucher."))
		doctype, name = row.get("payment_doctype"), row.get("payment_name")
		if doctype in ("Loan Repayment", "Loan Disbursement", "Bank Transaction"):
			if not isinstance(name, str) or not name:
				frappe.throw(_("Voucher name is required."))
			doc = frappe.get_doc(doctype, name)
			doc.check_permission("read")
		else:
			doc = assert_voucher_access(doctype, name)
		if doc.docstatus != 1 or doc.company != transaction.company:
			frappe.throw(_("Select a submitted voucher for the bank transaction company."))
		amount = flt(row.get("amount"))
		if not math.isfinite(amount):
			frappe.throw(_("Enter a valid amount."))
		if doctype in ("Sales Invoice", "Purchase Invoice"):
			if amount < 0 and not doc.is_return:
				frappe.throw(_("A negative invoice allocation requires a return."))
			# Explicit regular invoices are supported alongside paid invoice matches.
			if doc.paid_amount:
				gl_account = frappe.get_cached_value("Bank Account", transaction.bank_account, "account")
				if doctype == "Sales Invoice":
					paid = sum(p.amount for p in doc.payments if p.account == gl_account)
				else:
					paid = doc.paid_amount if doc.cash_bank_account == gl_account else 0
				if not paid or (amount < 0) != (paid < 0):
					frappe.throw(_("Select a payment on this bank account in the correct direction."))


@frappe.whitelist()
def reconcile_vouchers(bank_transaction_name, vouchers):
	# The submitted document validates and allocates the rows during save.
	vouchers = frappe.parse_json(vouchers)
	transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
	_check_vouchers(transaction, vouchers)
	transaction.add_payment_entries(vouchers)
	transaction.save()

	return transaction


CANCELLABLE_DOCTYPES = frozenset({"Payment Entry", "Journal Entry"})


@frappe.whitelist()
def unreconcile_bank_transaction(bank_transaction_name, cancel_linked_documents=False):
	"""Remove all payment entries from a bank transaction and optionally cancel linked documents.

	Args:
		bank_transaction_name: Name of the Bank Transaction to unreconcile
		cancel_linked_documents: If True, cancel linked Payment Entries and Journal Entries
	"""
	_unreconcile_with_summary(bank_transaction_name, cancel_linked_documents)


def _unreconcile_with_summary(bank_transaction_name, cancel_linked_documents):
	cancel_linked_documents = cint(cancel_linked_documents)
	transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")

	if not transaction.payment_entries:
		frappe.throw(_("Bank Transaction {0} has no payment entries to unreconcile").format(bank_transaction_name))

	# Collect documents to cancel before removing payment entries (which deletes the rows)
	docs_to_cancel = []
	if cancel_linked_documents:
		for pe in transaction.payment_entries:
			if pe.payment_document in CANCELLABLE_DOCTYPES:
				docs_to_cancel.append((pe.payment_document, pe.payment_entry))

	# Remove payment entries first (clears clearance dates and unlinks)
	transaction.remove_payment_entries()

	# Then cancel documents that are no longer referenced by any other bank transaction
	summary = {"cancelled": 0, "shared": 0}
	for doctype, docname in dict.fromkeys(docs_to_cancel):
		if _is_allocated_in_other_bank_transactions(doctype, docname):
			summary["shared"] += 1
			logger.info(
				"Skipping cancellation of %s %s, still allocated to other bank transactions",
				doctype,
				docname,
			)
			continue
		doc = frappe.get_doc(doctype, docname)
		if doc.docstatus == 1:
			doc.cancel()
			summary["cancelled"] += 1
			logger.info(
				"Cancelled %s %s during unreconciliation of %s",
				doctype,
				docname,
				bank_transaction_name,
			)
	return summary


def _is_allocated_in_other_bank_transactions(doctype, docname):
	"""Check if a document is still referenced by any submitted bank transaction."""
	return frappe.db.exists(
		"Bank Transaction Payments",
		{
			"payment_document": doctype,
			"payment_entry": docname,
			"docstatus": 1,
		},
	)


@frappe.whitelist()
def get_linked_payments(
	bank_transaction_name,
	document_types=None,
	from_date=None,
	to_date=None,
	filter_by_reference_date=None,
	from_reference_date=None,
	to_reference_date=None,
):
	from_date = getdate(from_date)
	to_date = getdate(to_date)
	transaction = assert_bank_transaction_access(bank_transaction_name)
	bank_account = frappe.get_cached_doc("Bank Account", transaction.bank_account)
	gl_account, company = bank_account.account, bank_account.company
	if isinstance(document_types, str):
		document_types = frappe.parse_json(document_types)
	document_types = document_types or []
	matching = check_matching(
		gl_account,
		company,
		transaction,
		document_types,
		from_date,
		to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date,
	)
	return subtract_allocations(gl_account, _readable_candidates(matching), transaction, "exact_match" in document_types)


def _readable_candidates(rows):
	"""Apply the user's link and role restrictions to SQL matching results in batches."""
	if not rows or frappe.session.user == "Administrator":
		return rows
	names = defaultdict(set)
	for row in rows:
		names[row[1].removeprefix("Unpaid ")].add(row[2])
	allowed = set()
	for doctype, documents in names.items():
		allowed.update((doctype, name) for name in _readable_names(doctype, documents))
	return [row for row in rows if (row[1].removeprefix("Unpaid "), row[2]) in allowed]


def subtract_allocations(gl_account, vouchers, transaction, exact_match=False):
	"""Use the posted bank leg once per voucher, including taxes and split journal lines."""
	keys = {(row[1], row[2]) for row in vouchers if row[1] != "Bank Transaction" and not row[1].startswith("Unpaid ")}
	posted = get_bank_amounts([key for key in keys if key[0] in ("Payment Entry", "Journal Entry")])
	consumed = get_consumed_allocations(list(keys))
	precision = transaction.precision("unallocated_amount")
	target = flt(transaction.unallocated_amount, precision)
	direct_target = flt(allocation_limit(transaction, 1), precision)
	remaining = []
	seen = set()
	for row in vouchers:
		key = row[1], row[2]
		amount = row[3]
		if key[0] in ("Payment Entry", "Journal Entry"):
			if key in seen:
				continue
			seen.add(key)
			amount = posted.get(key, {}).get(gl_account)
			if not amount:
				continue
			if not transaction.deposit:
				amount = -amount
			if exact_match and amount < 0:
				continue
		# The Bank Transaction and unpaid invoice queries already return the remaining balance.
		used = consumed.get(key, {}).get(gl_account, {}).get("total", 0)
		balance = flt(abs(amount) - used, precision)
		expected = direct_target if amount > 0 else target
		if balance <= 0 or (exact_match and balance != expected):
			continue
		remaining.append((*row[:3], -balance if amount < 0 else balance, *row[4:]))
	return remaining


def check_matching(
	bank_account,
	company,
	transaction,
	document_types,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
):
	exact_match = True if "exact_match" in document_types else False
	# combine all types of vouchers
	subquery = get_queries(
		bank_account,
		company,
		transaction,
		document_types,
		from_date,
		to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date,
		exact_match,
	)
	filters = {
		"amount": transaction.unallocated_amount,
		"transaction_name": transaction.name,
		"statement_account": transaction.bank_account,
		"from_reference_date": getdate(from_reference_date) if from_reference_date else from_date,
		"to_reference_date": getdate(to_reference_date) if to_reference_date else to_date,
		# "payment_type": ["Receive", "Pay"],
		"reference_no": transaction.reference_number,
		"party_type": transaction.party_type,
		"party": transaction.party,
		"bank_account": bank_account,
		"company": company,
		"currency": transaction.currency,
		"from_date": from_date,
		"to_date": to_date,
	}

	matching_vouchers = []

	matching_vouchers.extend(
		get_loan_vouchers(bank_account, transaction, document_types, filters, exact_match)
	)

	for query in subquery:
		matching_vouchers.extend(
			frappe.db.sql(
				query,
				filters,
			)
		)
	return sorted(matching_vouchers, key=lambda x: x[0], reverse=True) if matching_vouchers else []


def get_queries(
	bank_account,
	company,
	transaction,
	document_types,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
	exact_match,
):
	# get queries to get matching vouchers
	account_from_to = "paid_to" if transaction.deposit > 0.0 else "paid_from"
	queries = []

	# get matching queries from all the apps
	for method_name in frappe.get_hooks("get_matching_queries", app_name="advanced_bank_reconciliation"):
		queries.extend(
			frappe.get_attr(method_name)(
				bank_account,
				company,
				transaction,
				document_types,
				exact_match,
				account_from_to,
				from_date,
				to_date,
				filter_by_reference_date,
				from_reference_date,
				to_reference_date,
			)
			or []
		)

	return queries


@frappe.whitelist()
def get_additional_filters():
	filters = frappe.get_hooks("bank_rec_additional_filters")
	return filters


def get_matching_queries(
	bank_account,
	company,
	transaction,
	document_types,
	exact_match,
	account_from_to,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
	common_filters=None,
):
	# ERPNext also calls this hook from its standard Bank Reconciliation Tool.
	# Core already supplies its Payment Entry, Journal Entry, invoice, and Bank
	# Transaction queries there. Returning this tool's SQL strings would both
	# duplicate those candidates and break the core query-builder execution path.
	# The advanced tool calls this method without common_filters and still gets
	# its full matcher.
	if common_filters is not None:
		return []

	queries = []
	if "payment_entry" in document_types:
		query = get_pe_matching_query(
			exact_match,
			account_from_to,
			transaction,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)
		queries.append(query)

	if "journal_entry" in document_types:
		query = get_je_matching_query(
			exact_match,
			transaction,
			from_date,
			to_date,
			filter_by_reference_date,
			from_reference_date,
			to_reference_date,
		)
		queries.append(query)

	if transaction.deposit > 0.0 and "sales_invoice" in document_types:
		query = get_si_matching_query(exact_match)
		queries.append(query)

	# For deposits, show ALL unpaid sales invoices (both normal and returns)
	# This allows matching both customer payments (positive) and refunds (negative)
	if transaction.deposit > 0.0 and "unpaid_sales_invoice" in document_types:
		query = get_unpaid_si_matching_query(exact_match, company, for_withdrawal=False, from_date=from_date, to_date=to_date)
		queries.append(query)

	# Also check for negative unpaid purchase invoices (returns) for deposits
	if transaction.deposit > 0.0 and "unpaid_purchase_invoice" in document_types:
		query = get_unpaid_pi_matching_query(exact_match, company, for_deposit=True, from_date=from_date, to_date=to_date)
		queries.append(query)

	# Match paid refund purchase invoices (is_paid=1, paid_amount<0) against deposit transactions
	if transaction.deposit > 0.0 and "purchase_invoice" in document_types:
		query = get_pi_matching_query(exact_match, for_deposit=True)
		queries.append(query)

	if transaction.withdrawal > 0.0:
		if "purchase_invoice" in document_types:
			query = get_pi_matching_query(exact_match)
			queries.append(query)

		if "unpaid_purchase_invoice" in document_types:
			query = get_unpaid_pi_matching_query(exact_match, company, for_deposit=False, from_date=from_date, to_date=to_date)
			queries.append(query)

		# For withdrawals, show ALL unpaid sales invoices (both normal and returns)
		# This allows matching both customer refunds (negative) and returned payments (positive)
		if "unpaid_sales_invoice" in document_types:
			query = get_unpaid_si_matching_query(exact_match, company, for_withdrawal=False, from_date=from_date, to_date=to_date)
			queries.append(query)

		# Match paid refund sales invoices (is_paid=1, sip.amount<0) against withdrawal transactions
		if "sales_invoice" in document_types:
			query = get_si_matching_query(exact_match, for_withdrawal=True)
			queries.append(query)

	if "bank_transaction" in document_types:
		query = get_bt_matching_query(exact_match, transaction)
		queries.append(query)

	return queries


def get_loan_vouchers(bank_account, transaction, document_types, filters, exact_match):
	vouchers = []

	if transaction.withdrawal > 0.0 and "loan_disbursement" in document_types:
		vouchers.extend(get_ld_matching_query(bank_account, exact_match, filters))

	if transaction.deposit > 0.0 and "loan_repayment" in document_types:
		vouchers.extend(get_lr_matching_query(bank_account, exact_match, filters))

	return vouchers


def get_bt_matching_query(exact_match, transaction):
	# get matching bank transaction query
	# find bank transactions in the same bank account with opposite sign
	# same bank account must have same company and currency
	field = "deposit" if transaction.withdrawal > 0.0 else "withdrawal"

	return f"""

		SELECT
			(CASE WHEN reference_number = %(reference_no)s THEN 1 ELSE 0 END
			+ CASE WHEN {field} = %(amount)s THEN 1 ELSE 0 END
			+ CASE WHEN ( party_type = %(party_type)s AND party = %(party)s ) THEN 1 ELSE 0 END
			+ CASE WHEN unallocated_amount = %(amount)s THEN 1 ELSE 0 END
			+ 1) AS rank,
			'Bank Transaction' AS doctype,
			name,
			unallocated_amount AS paid_amount,
			reference_number AS reference_no,
			date AS reference_date,
			party,
			party_type,
			date AS posting_date,
			currency,
			CASE
				WHEN party_type = 'Customer' THEN (SELECT customer_name FROM `tabCustomer` WHERE name = party LIMIT 1)
				WHEN party_type = 'Supplier' THEN (SELECT supplier_name FROM `tabSupplier` WHERE name = party LIMIT 1)
				ELSE party
			END AS party_name
		FROM
			`tabBank Transaction`
		WHERE
			status != 'Reconciled'
			AND docstatus = 1
			AND name != %(transaction_name)s
			AND bank_account = %(statement_account)s
			AND {field} > 0.0
			AND unallocated_amount {'= %(amount)s' if exact_match else '> 0.0'}
	"""


def get_ld_matching_query(bank_account, exact_match, filters):
	loan_disbursement = frappe.qb.DocType("Loan Disbursement")
	customer = frappe.qb.DocType("Customer")
	supplier = frappe.qb.DocType("Supplier")
	
	matching_reference = loan_disbursement.reference_number == filters.get("reference_number")
	matching_party = loan_disbursement.applicant_type == filters.get(
		"party_type"
	) and loan_disbursement.applicant == filters.get("party")

	rank = frappe.qb.terms.Case().when(matching_reference, 1).else_(0)
	rank1 = frappe.qb.terms.Case().when(matching_party, 1).else_(0)

	# Build party_name subquery
	party_name_case = (
		frappe.qb.terms.Case()
		.when(
			loan_disbursement.applicant_type == "Customer",
			frappe.qb.from_(customer)
			.select(customer.customer_name)
			.where(customer.name == loan_disbursement.applicant)
			.limit(1)
		)
		.when(
			loan_disbursement.applicant_type == "Supplier",
			frappe.qb.from_(supplier)
			.select(supplier.supplier_name)
			.where(supplier.name == loan_disbursement.applicant)
			.limit(1)
		)
		.else_(loan_disbursement.applicant)
	)

	query = (
		frappe.qb.from_(loan_disbursement)
		.select(
			rank + rank1 + 1,
			ConstantColumn("Loan Disbursement").as_("doctype"),
			loan_disbursement.name,
			loan_disbursement.disbursed_amount,
			loan_disbursement.reference_number,
			loan_disbursement.reference_date,
			loan_disbursement.applicant,
			loan_disbursement.applicant_type,
			loan_disbursement.disbursement_date,
			loan_disbursement.currency,
			party_name_case.as_("party_name")
		)
		.where(loan_disbursement.docstatus == 1)
		.where(loan_disbursement.clearance_date.isnull())
		.where(loan_disbursement.disbursement_account == bank_account)
	)

	if exact_match:
		query = query.where(loan_disbursement.disbursed_amount == filters.get("amount"))
	else:
		query = query.where(loan_disbursement.disbursed_amount > 0.0)

	vouchers = query.run(as_list=True)

	return vouchers


def get_lr_matching_query(bank_account, exact_match, filters):
	loan_repayment = frappe.qb.DocType("Loan Repayment")
	customer = frappe.qb.DocType("Customer")
	supplier = frappe.qb.DocType("Supplier")
	
	matching_reference = loan_repayment.reference_number == filters.get("reference_number")
	matching_party = loan_repayment.applicant_type == filters.get(
		"party_type"
	) and loan_repayment.applicant == filters.get("party")

	rank = frappe.qb.terms.Case().when(matching_reference, 1).else_(0)
	rank1 = frappe.qb.terms.Case().when(matching_party, 1).else_(0)

	# Build party_name subquery
	party_name_case = (
		frappe.qb.terms.Case()
		.when(
			loan_repayment.applicant_type == "Customer",
			frappe.qb.from_(customer)
			.select(customer.customer_name)
			.where(customer.name == loan_repayment.applicant)
			.limit(1)
		)
		.when(
			loan_repayment.applicant_type == "Supplier",
			frappe.qb.from_(supplier)
			.select(supplier.supplier_name)
			.where(supplier.name == loan_repayment.applicant)
			.limit(1)
		)
		.else_(loan_repayment.applicant)
	)

	query = (
		frappe.qb.from_(loan_repayment)
		.select(
			rank + rank1 + 1,
			ConstantColumn("Loan Repayment").as_("doctype"),
			loan_repayment.name,
			loan_repayment.amount_paid,
			loan_repayment.reference_number,
			loan_repayment.reference_date,
			loan_repayment.applicant,
			loan_repayment.applicant_type,
			loan_repayment.posting_date,
			loan_repayment.currency,
			party_name_case.as_("party_name")
		)
		.where(loan_repayment.docstatus == 1)
		.where(loan_repayment.clearance_date.isnull())
		.where(loan_repayment.payment_account == bank_account)
	)

	if frappe.db.has_column("Loan Repayment", "repay_from_salary"):
		query = query.where(loan_repayment.repay_from_salary == 0)

	if exact_match:
		query = query.where(loan_repayment.amount_paid == filters.get("amount"))
	else:
		query = query.where(loan_repayment.amount_paid > 0.0)

	vouchers = query.run()

	return vouchers


def get_pe_matching_query(
	exact_match,
	account_from_to,
	transaction,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
):
	# get matching payment entries query
	# Handle multi-currency scenarios by calculating amounts in bank account currency
	
	# Simplified logic: 
	# - For Receive payments: use received_amount (already in bank account currency)
	# - For Pay payments: use paid_amount (already in bank account currency)
	# Select currency based on which account the bank account actually is
	currency_field = "IF(paid_to = %(bank_account)s, paid_to_account_currency, paid_from_account_currency) as currency"
	
	if transaction.deposit > 0.0:
		# For deposits (bank transaction deposits), we want Receive payments where bank is paid_to
		amount_field = (
			"CASE "
			"WHEN payment_type = 'Receive' AND paid_to = %(bank_account)s THEN received_amount "
			"WHEN payment_type = 'Internal Transfer' AND paid_to = %(bank_account)s THEN received_amount "
			"WHEN payment_type = 'Pay' AND paid_from = %(bank_account)s THEN -paid_amount "
			"ELSE 0 END"
		)
		amount_comparison = amount_field
	else:
		# For withdrawals (bank transaction withdrawals), we want Pay payments where bank is paid_from
		amount_field = (
			"CASE "
			"WHEN payment_type = 'Pay' AND paid_from = %(bank_account)s THEN paid_amount "
			"WHEN payment_type = 'Internal Transfer' AND paid_from = %(bank_account)s THEN paid_amount "
			"WHEN payment_type = 'Receive' AND paid_to = %(bank_account)s THEN -received_amount "
			"ELSE 0 END"
		)
		amount_comparison = amount_field

	# Exact matching follows the account-specific allocation and GL calculation.
	amount_condition = f"({amount_comparison}) != 0.0"
	filter_by_date = "AND posting_date between %(from_date)s and %(to_date)s"
	order_by = " posting_date"
	filter_by_reference_no = ""
	if cint(filter_by_reference_date):
		filter_by_date = "AND reference_date between %(from_reference_date)s and %(to_reference_date)s"
		order_by = " reference_date"
	if frappe.flags.auto_reconcile_vouchers is True:
		filter_by_reference_no = "AND reference_no = %(reference_no)s"
	return f"""
		SELECT
			(CASE WHEN reference_no=%(reference_no)s THEN 1 ELSE 0 END
			+ CASE WHEN (party_type = %(party_type)s AND party = %(party)s ) THEN 1 ELSE 0 END
			+ CASE WHEN ABS(({amount_comparison}) - %(amount)s) < 0.01 THEN 1 ELSE 0 END
			+ 1 ) AS rank,
			'Payment Entry' as doctype,
			name,
			({amount_field}) AS paid_amount,
			reference_no,
			reference_date,
			party,
			party_type,
			posting_date,
			{currency_field},
			CASE
				WHEN party_type = 'Customer' THEN (SELECT customer_name FROM `tabCustomer` WHERE name = party LIMIT 1)
				WHEN party_type = 'Supplier' THEN (SELECT supplier_name FROM `tabSupplier` WHERE name = party LIMIT 1)
				ELSE party
			END AS party_name,
			(payment_type = 'Internal Transfer') AS is_internal_transfer
		FROM
			`tabPayment Entry`
		WHERE
			docstatus = 1
			AND payment_type IN ('Pay', 'Receive', 'Internal Transfer')
			AND ifnull(clearance_date, '') = ""
			AND (paid_from = %(bank_account)s OR paid_to = %(bank_account)s) 
			AND {amount_condition}
			{filter_by_date}
			{filter_by_reference_no}
		order by{order_by}
	"""


def get_je_matching_query(
	exact_match,
	transaction,
	from_date,
	to_date,
	filter_by_reference_date,
	from_reference_date,
	to_reference_date,
):
	# get matching journal entry query
	# We have mapping at the bank level
	# So one bank could have both types of bank accounts like asset and liability
	# So cr_or_dr should be judged only on basis of withdrawal and deposit and not account type
	filter_by_date = "AND je.posting_date between %(from_date)s and %(to_date)s"
	order_by = " je.posting_date"
	filter_by_reference_no = ""
	if cint(filter_by_reference_date):
		filter_by_date = "AND je.cheque_date between %(from_reference_date)s and %(to_reference_date)s"
		order_by = " je.cheque_date"
	if frappe.flags.auto_reconcile_vouchers is True:
		filter_by_reference_no = "AND je.cheque_no = %(reference_no)s"
	return f"""
		SELECT
			(CASE WHEN je.cheque_no=%(reference_no)s THEN 1 ELSE 0 END
			+ CASE WHEN jea.debit_in_account_currency = %(amount)s THEN 1 ELSE 0 END
			+ CASE WHEN jea.credit_in_account_currency = %(amount)s THEN 1 ELSE 0 END
			+ 1) AS rank ,
			'Journal Entry' AS doctype,
			je.name,
			IF(jea.debit_in_account_currency > 0,
				IF({transaction.deposit} > 0, jea.debit_in_account_currency, -jea.debit_in_account_currency),
				IF({transaction.deposit} > 0, -jea.credit_in_account_currency, jea.credit_in_account_currency)
			) AS paid_amount,
			je.cheque_no AS reference_no,
			je.cheque_date AS reference_date,
			je.pay_to_recd_from AS party,
			jea.party_type,
			je.posting_date,
			jea.account_currency AS currency,
			je.pay_to_recd_from AS party_name
		FROM
			`tabJournal Entry Account` AS jea
		JOIN
			`tabJournal Entry` AS je
		ON
			jea.parent = je.name
		WHERE
			je.docstatus = 1
			AND je.voucher_type NOT IN ('Opening Entry')
			AND (je.clearance_date IS NULL OR je.clearance_date='0000-00-00')
			AND jea.account = %(bank_account)s
			AND (jea.debit_in_account_currency > 0 OR jea.credit_in_account_currency > 0)
			{filter_by_date}
			{filter_by_reference_no}
			order by {order_by}
	"""


def get_si_matching_query(exact_match, for_withdrawal=False):
	# get matching sales invoice query
	# for_withdrawal=True matches refund sales invoices (negative sip.amount) against withdrawal transactions
	if for_withdrawal:
		# Gate exact-match on negative sign too: ABS-only would let normal positive
		# paid SIs with the same magnitude surface in the refund branch.
		amount_condition = (
			"sip.amount < 0.0 AND ABS(sip.amount) = ABS(%(amount)s)"
			if exact_match
			else "sip.amount < 0.0"
		)
		amount_rank_term = "CASE WHEN ABS(sip.amount) = ABS(%(amount)s) THEN 1 ELSE 0 END"
	else:
		amount_condition = "sip.amount = %(amount)s" if exact_match else "sip.amount > 0.0"
		amount_rank_term = "CASE WHEN sip.amount = %(amount)s THEN 1 ELSE 0 END"

	return f"""
		SELECT
			( CASE WHEN si.customer = %(party)s  THEN 1 ELSE 0 END
			+ {amount_rank_term}
			+ 1 ) AS rank,
			'Sales Invoice' as doctype,
			si.name,
			sip.amount as paid_amount,
			'' as reference_no,
			'' as reference_date,
			si.customer as party,
			'Customer' as party_type,
			si.posting_date,
			si.currency,
			si.customer_name as party_name

		FROM
			`tabSales Invoice Payment` as sip
		JOIN
			`tabSales Invoice` as si
		ON
			sip.parent = si.name
		WHERE
			si.docstatus = 1
			AND (sip.clearance_date is null or sip.clearance_date='0000-00-00')
			AND sip.account = %(bank_account)s
			AND {amount_condition}
	"""


def get_pi_matching_query(exact_match, for_deposit=False):
	# get matching purchase invoice query when they are also used as payment entries (is_paid)
	# for_deposit=True matches refund purchase invoices (negative paid_amount) against deposit transactions
	if for_deposit:
		# Gate exact-match on negative sign too: ABS-only would let normal positive
		# paid PIs with the same magnitude surface in the refund branch.
		amount_condition = (
			"paid_amount < 0.0 AND ABS(paid_amount) = ABS(%(amount)s)"
			if exact_match
			else "paid_amount < 0.0"
		)
		amount_rank_term = "CASE WHEN ABS(paid_amount) = ABS(%(amount)s) THEN 1 ELSE 0 END"
	else:
		amount_condition = "paid_amount = %(amount)s" if exact_match else "paid_amount > 0.0"
		amount_rank_term = "CASE WHEN paid_amount = %(amount)s THEN 1 ELSE 0 END"

	return f"""
		SELECT
			( CASE WHEN supplier = %(party)s THEN 1 ELSE 0 END
			+ {amount_rank_term}
			+ 1 ) AS rank,
			'Purchase Invoice' as doctype,
			name,
			paid_amount,
			'' as reference_no,
			'' as reference_date,
			supplier as party,
			'Supplier' as party_type,
			posting_date,
			currency,
			supplier_name as party_name
		FROM
			`tabPurchase Invoice`
		WHERE
			docstatus = 1
			AND is_paid = 1
			AND ifnull(clearance_date, '') = ""
			AND cash_bank_account = %(bank_account)s
			AND {amount_condition}
	"""


def get_unpaid_si_matching_query(exact_match, company=None, for_withdrawal=False, from_date=None, to_date=None):
	# get matching unpaid sales invoice query
	# Show both normal invoices (positive outstanding) and returns (negative outstanding)
	# This allows matching both customer payments and refunds in the same view
	if exact_match:
		# For exact match, compare absolute values to handle both positive and negative amounts
		amount_condition = "ABS(outstanding_amount) = ABS(%(amount)s)"
		amount_comparison = "ABS(outstanding_amount) = ABS(%(amount)s)"
	else:
		# For non-exact match, include all invoices with non-zero outstanding amounts
		# This includes both positive (normal invoices) and negative (returns/credit notes)
		amount_condition = "outstanding_amount != 0.0"
		amount_comparison = "outstanding_amount = %(amount)s"

	# When strict FIFO is enabled in settings, neutralise the amount-match rank
	# term so all candidate invoices share the same rank and the inner ORDER BY
	# (posting_date ASC, name ASC) is the only thing that decides position.
	strict_fifo = bool(
		frappe.db.get_single_value(
			"Advance Bank Reconciliation Settings",
			"sort_unpaid_invoices_by_posting_date",
		)
	)
	amount_rank_term = "0" if strict_fifo else f"CASE WHEN {amount_comparison} THEN 1 ELSE 0 END"

	# Add date filters if provided
	date_filter = ""
	if from_date and to_date:
		date_filter = "AND posting_date BETWEEN %(from_date)s AND %(to_date)s"
	elif from_date:
		date_filter = "AND posting_date >= %(from_date)s"
	elif to_date:
		date_filter = "AND posting_date <= %(to_date)s"

	return f"""
		SELECT
			( CASE WHEN customer = %(party)s THEN 1 ELSE 0 END
			+ {amount_rank_term}
			+ CASE WHEN currency = %(currency)s THEN 1 ELSE 0 END
			+ 1 ) AS rank,
			'Unpaid Sales Invoice' as doctype,
			name,
			outstanding_amount as paid_amount,
			'' as reference_no,
			posting_date as reference_date,
			customer as party,
			'Customer' as party_type,
			posting_date,
			currency,
			customer_name as party_name
		FROM
			`tabSales Invoice`
		WHERE
			docstatus = 1
			{'AND company = %(company)s' if company else ''}
			AND status NOT IN ('Paid', 'Cancelled', 'Credit Note Issued')
			AND {amount_condition}
			{date_filter}
		-- FIFO: same-rank matches cascade to the oldest invoice first, which is
		-- the standard AR convention and what users expect for partial allocation.
		ORDER BY posting_date ASC, name ASC
	"""


def get_unpaid_pi_matching_query(exact_match, company=None, for_deposit=False, from_date=None, to_date=None):
	# get matching unpaid purchase invoice query
	# for_deposit=True is used to match negative invoices (returns) with deposit transactions
	if for_deposit:
		# For deposits, match negative outstanding amounts (returns/debit notes)
		amount_condition = "ABS(outstanding_amount) = ABS(%(amount)s)" if exact_match else "outstanding_amount < 0.0"
		amount_comparison = "ABS(outstanding_amount) = ABS(%(amount)s)"
	else:
		# For withdrawals, match positive outstanding amounts (normal invoices)
		# For exact match, use ABS to handle both positive and negative amounts consistently
		amount_condition = "ABS(outstanding_amount) = ABS(%(amount)s)" if exact_match else "outstanding_amount > 0.0"
		amount_comparison = "ABS(outstanding_amount) = ABS(%(amount)s)" if exact_match else "outstanding_amount = %(amount)s"

	# When strict FIFO is enabled in settings, neutralise the amount-match rank
	# term so all candidate invoices share the same rank and the inner ORDER BY
	# (posting_date ASC, name ASC) is the only thing that decides position.
	strict_fifo = bool(
		frappe.db.get_single_value(
			"Advance Bank Reconciliation Settings",
			"sort_unpaid_invoices_by_posting_date",
		)
	)
	amount_rank_term = "0" if strict_fifo else f"CASE WHEN {amount_comparison} THEN 1 ELSE 0 END"

	# Add date filters if provided
	date_filter = ""
	if from_date and to_date:
		date_filter = "AND posting_date BETWEEN %(from_date)s AND %(to_date)s"
	elif from_date:
		date_filter = "AND posting_date >= %(from_date)s"
	elif to_date:
		date_filter = "AND posting_date <= %(to_date)s"

	return f"""
		SELECT
			( CASE WHEN supplier = %(party)s THEN 1 ELSE 0 END
			+ {amount_rank_term}
			+ CASE WHEN currency = %(currency)s THEN 1 ELSE 0 END
			+ 1 ) AS rank,
			'Unpaid Purchase Invoice' as doctype,
			name,
			outstanding_amount as paid_amount,
			'' as reference_no,
			posting_date as reference_date,
			supplier as party,
			'Supplier' as party_type,
			posting_date,
			currency,
			supplier_name as party_name
		FROM
			`tabPurchase Invoice`
		WHERE
			docstatus = 1
			{'AND company = %(company)s' if company else ''}
			AND status NOT IN ('Paid', 'Cancelled', 'Debit Note Issued')
			AND {amount_condition}
			{date_filter}
		-- FIFO: same-rank matches cascade to the oldest invoice first, which is
		-- the standard AP convention and what users expect for partial allocation.
		ORDER BY posting_date ASC, name ASC
	"""


def _invoice_for_payment(transaction, doctype, name):
	if doctype not in ("Sales Invoice", "Purchase Invoice"):
		frappe.throw(_("Select a Sales Invoice or Purchase Invoice."))
	doc = assert_voucher_access(doctype, name)
	if doc.company != transaction.company or doc.docstatus != 1:
		frappe.throw(_("Select a submitted invoice for the bank transaction company."))
	return doc


def _payment_type(doctype, amount):
	receiving = (doctype == "Sales Invoice") == (amount > 0)
	return "Receive" if receiving else "Pay"


def _payment_allocation(transaction, payment_type, amount):
	"""The posted payment direction determines whether a payment offsets the statement."""
	direct = (payment_type == "Receive") == bool(transaction.deposit)
	return abs(amount) if direct else -abs(amount)


@frappe.whitelist()
def create_payment_entries_for_invoices(bank_transaction_name, invoices, auto_reconcile=True):
	"""Create payment entries for unpaid invoices and optionally reconcile them with the bank transaction."""
	import json

	if isinstance(invoices, str):
		invoices = json.loads(invoices)

	if isinstance(auto_reconcile, str):
		auto_reconcile = auto_reconcile.lower() in ["true", "1", "yes"]

	bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")

	if not invoices:
		frappe.throw(_("No invoices selected for payment entry creation"))

	logger.info("Creating payment entries for %s invoices", len(invoices))

	vouchers = []
	created_payment_entries = []

	for invoice_data in invoices:
		invoice_name = invoice_data.get("name")
		invoice_type = invoice_data.get("doctype")
		allocated_amount = flt(invoice_data.get("allocated_amount", 0))

		if not invoice_name or not invoice_type or allocated_amount == 0:
			continue

		# Determine the actual doctype (remove 'Unpaid ' prefix)
		actual_doctype = invoice_type.replace("Unpaid ", "")

		# Get the invoice document
		invoice_doc = _invoice_for_payment(bank_transaction, actual_doctype, invoice_name)

		payment_type = _payment_type(actual_doctype, allocated_amount)
		if actual_doctype == "Sales Invoice":
			party_type = "Customer"
			party = invoice_doc.customer
		else:  # Purchase Invoice
			party_type = "Supplier"
			party = invoice_doc.supplier

		logger.info(
			"Creating payment entry for invoice: %s, bank_transaction: %s, allocated_amount: %s, payment_type: %s, party_type: %s, party: %s",
			invoice_doc.name,
			bank_transaction.name,
			allocated_amount,
			payment_type,
			party_type,
			party,
		)
		# Create payment entry
		payment_entry = create_payment_entry_for_invoice(
			invoice_doc,
			bank_transaction,
			allocated_amount,
			payment_type,
			party_type,
			party,
		)

		created_payment_entries.append(payment_entry.name)

		vouchers.append(
			{
				"payment_doctype": "Payment Entry",
				"payment_name": payment_entry.name,
				"amount": _payment_allocation(bank_transaction, payment_type, allocated_amount),
			}
		)

	if not vouchers:
		frappe.throw(_("No valid payment entries created"))

	# Optionally reconcile the vouchers with the bank transaction
	if auto_reconcile:
		return reconcile_vouchers(bank_transaction_name, json.dumps(vouchers))
	else:
		# Return the created payment entries for further processing
		return {"payment_entries": created_payment_entries, "vouchers": vouchers}


@frappe.whitelist()
def create_payment_entries_bulk(bank_transaction_name, invoices, regular_vouchers=None):
	"""
	Unified enqueue for reconciliation via background job (small or large).
	Performs synchronous pre-validation, then queues the job and returns job_id.

	Args:
		bank_transaction_name: Bank Transaction to reconcile against
		invoices: list of dicts {doctype, name, allocated_amount}
		regular_vouchers: optional list of dicts {payment_doctype, payment_name, amount}
	"""
	import json

	# Parse inputs
	if isinstance(invoices, str):
		invoices = json.loads(invoices)
	if isinstance(regular_vouchers, str):
		regular_vouchers = json.loads(regular_vouchers)
	elif regular_vouchers is None:
		regular_vouchers = []

	if not invoices and not regular_vouchers:
		frappe.throw(_("No vouchers selected for reconciliation"))

	# Basic fetch and state validation for the Bank Transaction
	bt = assert_bank_transaction_access(bank_transaction_name, ptype="write")
	if bt.docstatus != 1:
		frappe.throw(_("Bank Transaction must be submitted"))
	if flt(bt.unallocated_amount) <= 0:
		frappe.throw(_("Nothing to allocate. Bank Transaction is fully reconciled or has no unallocated amount."))
	_validate_bulk_transfer_selection(bt, invoices, regular_vouchers)

	validate_selection_against_unallocated_amount = frappe.get_single_value("Advance Bank Reconciliation Settings", "validate_selection_against_unallocated_amount")
	reconcile_unpaid_invoices_in_background = frappe.get_single_value("Advance Bank Reconciliation Settings", "reconcile_unpaid_invoices_in_background")

	# Synchronous pre-validation
	# 1) Validate invoices, ensure allocated_amount is sensible vs outstanding
	total_invoices_amount = 0.0
	for inv in (invoices or []):
		inv_name = (inv or {}).get("name")
		inv_dt = (inv or {}).get("doctype")
		allocated = flt((inv or {}).get("allocated_amount", 0))
		if not inv_name or not inv_dt or allocated == 0:
			continue
		actual_dt = inv_dt.replace("Unpaid ", "")
		inv_doc = _invoice_for_payment(bt, actual_dt, inv_name)
		# Require submitted and positive outstanding (returns may be negative outstanding)
		if inv_doc.docstatus != 1:
			frappe.throw(_("Invoice {0} is not submitted").format(inv_name))
		if inv_doc.outstanding_amount == 0:
			frappe.throw(_("Invoice {0} has no outstanding amount").format(inv_name))
		if validate_selection_against_unallocated_amount and abs(allocated) > abs(inv_doc.outstanding_amount):
			frappe.throw(_("Allocated amount {0} exceeds outstanding {1} for invoice {2}").format(
				frappe.utils.fmt_money(allocated, 2),
				frappe.utils.fmt_money(inv_doc.outstanding_amount, 2),
				inv_name,
			))
		total_invoices_amount += _payment_allocation(bt, _payment_type(actual_dt, allocated), allocated)

	# Preserve offsets when summing the signed amounts on this bank leg.
	total_regular_amount = 0.0
	for v in (regular_vouchers or []):
		amt = flt((v or {}).get("amount", 0))
		if amt:
			total_regular_amount += amt

	# 3) Combined total must equal BT unallocated amount (within small tolerance)
	# when the site has opted into strict validation.
	combined_total = total_invoices_amount + total_regular_amount
	limit = allocation_limit(bt, combined_total)
	if abs(combined_total) > limit + 0.01:
		frappe.throw(_("Selected amount exceeds the unallocated bank transaction amount."))
	if validate_selection_against_unallocated_amount and _selection_exceeds_unallocated(combined_total, limit):
		frappe.throw(_(
			"Selected allocations total {0} but this Bank Transaction has {1} unallocated. "
			"Please add or remove vouchers so the totals match, split the Bank Transaction, "
			"or disable \"Validate Selection Against Unallocated Amount\" in "
			"Advance Bank Reconciliation Settings."
		).format(
			frappe.utils.fmt_money(combined_total, 2),
			frappe.utils.fmt_money(limit, 2),
		))

	# Deduplicate accidental duplicate invoice entries by (doctype, name, allocated)
	# (keeps original list order but filters exact duplicates)
	seen = set()
	deduped_invoices = []
	for inv in (invoices or []):
		key = (inv.get("doctype"), inv.get("name"), flt(inv.get("allocated_amount", 0)))
		if key in seen:
			continue
		seen.add(key)
		deduped_invoices.append(inv)

	# Apply a short-lived lock to avoid duplicate enqueues for the same BT
	lock_key = f"abr:recon:lock:{bank_transaction_name}"
	cache = frappe.cache()
	if cache.get_value(lock_key):
		frappe.throw(_("Another reconciliation is already in progress for this Bank Transaction. Please wait."))
	cache.set_value(lock_key, "1", expires_in_sec=60)  # short enqueue lock; job will release

	# Generate a unique job ID for tracking progress
	job_id = frappe.generate_hash(length=10)

	try:
		result = frappe.enqueue(
			method=process_bulk_reconciliation,
			queue="long",
			timeout=3600,  # 1 hour timeout
			# If reconcile_unpaid_invoices_in_background is True, then the job will be executed immediately
			now=not reconcile_unpaid_invoices_in_background,
			job_name=f"bulk_reconciliation_{bank_transaction_name}_{job_id}",
			bank_transaction_name=bank_transaction_name,
			invoices=deduped_invoices,
			regular_vouchers=regular_vouchers or [],
			job_id=job_id,
			_job_id=job_id,
			user=frappe.session.user
		)

		immediate = result if isinstance(result, dict) else {}
		return {
			"status": "completed" if not reconcile_unpaid_invoices_in_background else "queued",
			"processed": immediate.get("processed", 0),
			"failed": immediate.get("failed", 0),
			"job_id": job_id,
			"total_invoices": len(deduped_invoices),
			"message": immediate.get("message", _("Reconciliation completed successfully.")) if not reconcile_unpaid_invoices_in_background
					   else _("Reconciliation started in background. You will be notified when complete."),
			"bank_transaction": bank_transaction_name
		}
	except Exception as e:
		# Release lock if enqueue fails
		cache.delete_value(lock_key)
		logger.error("Failed to enqueue bulk reconciliation for %s: %s", bank_transaction_name, str(e), exc_info=True)
		frappe.throw(_("Failed to start bulk reconciliation: {0}").format(str(e)))


def _validate_bulk_transfer_selection(transaction, invoices, regular_vouchers):
	from advanced_bank_reconciliation.advanced_bank_reconciliation.overrides.bank_transaction import (
		validate_internal_transfer_selection,
	)

	if regular_vouchers:
		_check_vouchers(transaction, regular_vouchers)
	vouchers = list(regular_vouchers or [])
	for row in (invoices or []):
		if (
			not isinstance(row, dict)
			or row.get("doctype") not in (
				"Sales Invoice", "Purchase Invoice", "Unpaid Sales Invoice", "Unpaid Purchase Invoice"
			)
			or not isinstance(row.get("name"), str)
			or not row["name"].strip()
		):
			frappe.throw(_("Each invoice must have a valid doctype and name."))
		vouchers.append({
			"payment_doctype": row["doctype"].replace("Unpaid ", ""),
			"payment_name": row["name"],
			"amount": row.get("allocated_amount", 0),
		})
	transfer_amounts = validate_internal_transfer_selection(transaction, vouchers)
	for row in (regular_vouchers or []):
		if row["payment_doctype"] == "Payment Entry" and row["payment_name"] in transfer_amounts:
			row["amount"] = transfer_amounts[row["payment_name"]]


def process_bulk_reconciliation(bank_transaction_name, invoices, regular_vouchers, _job_id, user):
	"""
	Process bulk reconciliation in background with batching and progress updates.
	This function handles large numbers of invoices without timing out.
	"""
	frappe.set_user(user)
	logger = get_logger()

	total_invoices = len(invoices)
	batch_size = 100
	processed = 0
	failed = 0
	all_vouchers = []
	# Keep the first per-invoice failure so we can surface it on the
	# completion event. The background logger already has the full trace;
	# the UI toast previously only said "No payment entries were created",
	# which hides the actual validation reason.
	first_error = None

	try:
		validate_selection_against_unallocated_amount = frappe.get_single_value("Advance Bank Reconciliation Settings", "validate_selection_against_unallocated_amount")
		# Send initial progress update
		publish_progress(_job_id, 0, total_invoices, "Starting bulk reconciliation...")

		bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
		_validate_bulk_transfer_selection(bank_transaction, invoices, regular_vouchers)

		# Re-validate available unallocated amount at job start
		if flt(bank_transaction.unallocated_amount) <= 0:
			raise Exception("Bank Transaction has no unallocated amount to reconcile")
		
		# Process invoices in batches
		for batch_start in range(0, total_invoices, batch_size):
			batch_end = min(batch_start + batch_size, total_invoices)
			batch = invoices[batch_start:batch_end]
			
			for invoice_data in batch:
				frappe.db.savepoint("invoice_payment")
				try:
					created = create_payment_entries_for_invoices(
						bank_transaction.name, [invoice_data], auto_reconcile=False
					)
					all_vouchers.extend(created["vouchers"])
					processed += 1
				except Exception as e:
					frappe.db.rollback(save_point="invoice_payment")
					logger.exception("Error processing invoice %s", invoice_data.get("name"))
					failed += 1
					if first_error is None:
						first_error = {"invoice": invoice_data.get("name"), "message": str(e)}

			# Send progress update
			publish_progress(
				_job_id, 
				batch_end, 
				total_invoices, 
				f"Processed {batch_end} of {total_invoices} invoices..."
			)
			
		# Commit new payments only when the final match has also succeeded.
		all_vouchers.extend(regular_vouchers or [])
		if not all_vouchers:
			if first_error:
				frappe.throw(_("No payments created. First failure on {0}: {1}").format(
					first_error["invoice"], first_error["message"]
				))
			frappe.throw(_("No payment entries were created."))

		publish_progress(_job_id, total_invoices, total_invoices, _("Reconciling selected vouchers..."))
		bank_transaction.reload()
		total = sum(flt(row["amount"]) for row in all_vouchers)
		unallocated = allocation_limit(bank_transaction, total)
		if abs(total) > unallocated + 0.01 or (
			validate_selection_against_unallocated_amount and _selection_exceeds_unallocated(total, unallocated)
		):
			frappe.throw(_("Check the selected amounts against the remaining bank transaction balance."))
		updated_transaction = reconcile_vouchers(bank_transaction.name, all_vouchers)
		frappe.db.commit()
		message = _("Reconciled the selected vouchers.")
		if failed:
			message = _("Created {0} payments. {1} invoices failed. Review the remaining balance.").format(processed, failed)
		publish_completion(
			_job_id, success=True, message=message, processed=processed,
			failed=failed, bank_transaction=updated_transaction.name,
		)
		return {"processed": processed, "failed": failed, "message": message}

	except Exception as e:
		frappe.db.rollback()
		logger.error("Bulk reconciliation failed: %s", str(e), exc_info=True)
		# Send failure notification
		publish_completion(
			_job_id,
			success=False,
			message=f"Bulk reconciliation failed: {str(e)}",
			processed=0,
			failed=failed
		)
		raise
	finally:
		# Always release the enqueue lock (if any)
		try:
			lock_key = f"abr:recon:lock:{bank_transaction_name}"
			frappe.cache().delete_value(lock_key)
		except Exception:
			pass


def publish_progress(job_id, current, total, message):
	"""Publish progress update via realtime"""
	frappe.publish_realtime(
		event="bulk_reconciliation_progress",
		message={
			"job_id": job_id,
			"current": current,
			"total": total,
			"percentage": int((current / total) * 100) if total > 0 else 0,
			"message": message
		},
		user=frappe.session.user
	)


def publish_completion(job_id, success, message, processed=0, failed=0, bank_transaction=None):
	"""Publish completion notification"""
	frappe.publish_realtime(
		event="bulk_reconciliation_complete",
		message={
			"job_id": job_id,
			"success": success,
			"message": message,
			"processed": processed,
			"failed": failed,
			"bank_transaction": bank_transaction
		},
		user=frappe.session.user
	)


def _selection_exceeds_unallocated(
	signed_alloc_total: float,
	bt_unallocated: float,
	tolerance: float = 0.01,
) -> bool:
	"""Return True iff the magnitude of the selected allocation total deviates
	from the Bank Transaction's unallocated magnitude by more than `tolerance`.

	ABR stores signed allocations in Bank Transaction Payments: positive for
	deposits-against-positive-invoice, negative for refund (deposit-against-
	paid-refund-PI, or withdrawal-against-paid-refund-SI). `bt.unallocated_amount`
	is always a positive magnitude (since the 1.7.7 update_allocated_amount fix
	uses abs(W-D) - abs(signed_sum)). This comparison must therefore use
	magnitudes on both sides; comparing raw signed against positive magnitude
	rejects every valid refund reconciliation.
	"""
	return abs(abs(flt(signed_alloc_total)) - abs(flt(bt_unallocated))) > tolerance


def _signed_cap(allocated_amount, outstanding_amount):
	"""Cap allocated_amount at outstanding_amount while preserving sign.

	For credit notes / returns, both values are negative, so we must use
	max() to keep the allocation within the (negative) outstanding. For
	normal invoices both values are positive and we use min().
	"""
	if allocated_amount < 0:
		return max(allocated_amount, flt(outstanding_amount))
	return min(allocated_amount, flt(outstanding_amount))


def cumulative_allocated_for_invoice(invoice_doctype, invoice_name, bank_gl_account):
	"""Sum signed allocated_amount across submitted Bank Transactions that
	allocate against this (doctype, name) on the given bank GL account.

	For a refund PI with three deposits allocated to -31.22, -0.01, -0.04
	the result is -31.27. The bank_gl_account filter scopes the sum to BTs
	in the relevant bank account.
	"""
	result = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(btp.allocated_amount), 0) AS total
		FROM `tabBank Transaction Payments` btp
		INNER JOIN `tabBank Transaction` bt ON bt.name = btp.parent
		INNER JOIN `tabBank Account` ba ON ba.name = bt.bank_account
		WHERE btp.payment_document = %(dt)s
		  AND btp.payment_entry = %(dn)s
		  AND bt.docstatus = 1
		  AND ba.account = %(gl)s
		""",
		{"dt": invoice_doctype, "dn": invoice_name, "gl": bank_gl_account},
	)
	return flt(result[0][0]) if result else 0.0


def should_clear_invoice(invoice_doctype, invoice_name, target_paid_amount,
						   bank_gl_account, precision=2):
	"""Return True iff cumulative signed allocations cover target_paid_amount
	(by magnitude, rounded to currency precision).

	This is a coverage check, not an equality check: an invoice is considered
	cleared once cumulative |allocation| meets or exceeds |paid_amount|.
	Over-allocation past the target still counts as covered (some users net
	multiple deposits against a single refund PI and may end up slightly over;
	the bank-side clearance event is still valid).

	Both sides are rounded to currency precision (default 2 decimals) before
	comparison. This absorbs floating-point artefacts (e.g. a sum of 31.22 +
	0.04 = 31.259999999... rounds to 31.26) without swallowing legitimate
	one-cent remainders. A user with three BTs of 31.22, 0.04, and 0.01
	against a -31.27 refund PI will not have the invoice cleared after only
	the first two matches, so the third BT remains available to match.
	"""
	cumulative = cumulative_allocated_for_invoice(
		invoice_doctype, invoice_name, bank_gl_account
	)
	return flt(abs(flt(cumulative)), precision) >= flt(abs(flt(target_paid_amount)), precision)


def _normalise_pe_to_target_invoice(pe, invoice_doc, allocated_amount):
	"""Restrict PE references to the target invoice, cascade the
	allocation across payment term rows if present, clear any
	auto-added deductions, and lock paid/received to the caller's
	allocation. Mutates pe in place.

	Behaviour covered:
	- Non-PTT invoice: single reference row kept, allocated_amount capped
	  at the invoice outstanding via a signed cap that preserves sign for
	  credit notes.
	- Payment Terms Template (allocate_payment_based_on_payment_terms=1):
	  one reference row per payment term. Cascade the allocation across term rows in
	  order, capping each at its payment_term_outstanding, until the full
	  allocation is placed. Terms with zero outstanding are skipped (so a
	  fully-paid term never swallows allocation). Rows that end up with a
	  zero share are dropped. This keeps ERPNext's PTT validator happy for
	  allocations that exceed the first term's outstanding but stay within
	  the invoice total.
	- Over-allocation guard: if the cascade cannot place the full caller
	  amount (e.g. allocation exceeds the sum of target-invoice
	  outstanding), raise a validation error rather than silently let the
	  PE submit with paid_amount > sum(references.allocated_amount).
	- Any reference rows not pointing at the target invoice are removed
	  defensively.
	- Deductions (e.g. early-payment discount) added by get_payment_entry
	  are cleared so the PE reflects exactly the caller's allocation.
	"""
	target_dt = invoice_doc.doctype
	target_dn = invoice_doc.name

	target_refs = [
		ref for ref in (pe.references or [])
		if ref.reference_doctype == target_dt and ref.reference_name == target_dn
	]

	if not target_refs:
		frappe.throw(
			_("Unable to build payment reference for {0} {1}").format(target_dt, target_dn)
		)

	kept = []
	remaining = flt(allocated_amount)
	for ref in target_refs:
		if abs(remaining) < 0.005:
			break
		if getattr(ref, "payment_term", None):
			row_cap = flt(getattr(ref, "payment_term_outstanding", 0))
		else:
			row_cap = flt(ref.outstanding_amount)
		if row_cap == 0:
			continue
		share = _signed_cap(remaining, row_cap)
		if share == 0:
			continue
		ref.allocated_amount = share
		kept.append(ref)
		remaining = flt(remaining) - flt(share)

	placed = sum(flt(ref.allocated_amount) for ref in kept)

	if abs(remaining) >= 0.005:
		frappe.throw(
			_(
				"Cannot allocate {0} against {1} {2}: only {3} is available across its open references."
			).format(flt(allocated_amount), invoice_doc.doctype, invoice_doc.name, placed)
		)

	pe.references = kept
	pe.deductions = []

	# Derive paid/received from what was actually placed in the references.
	# Equivalent to abs(allocated_amount) today because the over-allocation
	# guard above bails when placed != allocated, but sourcing from kept
	# keeps the PE consistent with its own references without relying on
	# that invariant.
	abs_placed = abs(placed)
	pe.paid_amount = abs_placed
	pe.received_amount = abs_placed


def create_payment_entry_for_invoice(invoice_doc, bank_transaction, allocated_amount, payment_type, party_type, party):
	"""Create a payment entry for an unpaid invoice."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	# Get the bank account from bank transaction
	bank_account_doc = frappe.get_doc("Bank Account", bank_transaction.bank_account)
	bank_gl_account = bank_account_doc.account

	# Pass party_amount so ERPNext sizes the PE references to the partial
	# allocation from the start rather than requiring post-hoc surgery on
	# the references table. Sign is preserved so credit-note/return paths
	# keep negative references.
	signed_allocated_amount = flt(allocated_amount)
	payment_entry = get_payment_entry(
		invoice_doc.doctype,
		invoice_doc.name,
		party_amount=signed_allocated_amount,
		bank_account=bank_gl_account,
	)

	# Set the correct bank account based on payment type
	if payment_type == "Receive":
		payment_entry.paid_to = bank_gl_account
	else:  # Pay
		payment_entry.paid_from = bank_gl_account
	payment_entry.bank_account = bank_account_doc.name
	payment_entry.set_bank_account_data()

	# Collapse Payment Terms rows, strip deductions, and lock paid amounts
	# to the caller's allocation. See helper for the full rationale.
	_normalise_pe_to_target_invoice(payment_entry, invoice_doc, allocated_amount)

	# Set reference details from bank transaction. Fall back to the Bank
	# Transaction name when both reference_number and description are empty,
	# because ERPNext's Payment Entry validation rejects a Bank-type PE with
	# no reference_no and we'd otherwise fail the whole bulk run.
	payment_entry.reference_no = (
		bank_transaction.reference_number
		or bank_transaction.description
		or bank_transaction.name
	)
	payment_entry.reference_date = bank_transaction.date
	payment_entry.posting_date = bank_transaction.date

	# Validate the payment entry
	payment_entry.validate()

	# Save and submit the payment entry
	payment_entry.insert()
	payment_entry.submit()

	return payment_entry


@frappe.whitelist()
def get_cleared_balance(bank_account, from_date, till_date):
	frappe.has_permission("Bank Transaction", "read", throw=True)
	# The core closing balance already includes the opening balance and cleared bank legs.
	return get_account_balance(bank_account, till_date)


@frappe.whitelist()
def validate_bank_transactions(from_date, to_date, company, bank_account):
	"""Repair clearance for fully covered vouchers, including earlier statement dates."""
	bank = assert_bank_account_access(bank_account)
	frappe.has_permission("Bank Transaction", "write", throw=True)
	if bank.company != company:
		frappe.throw(_("The bank account belongs to another company."), frappe.PermissionError)

	transactions = frappe.get_list(
		"Bank Transaction",
		filters={"bank_account": bank.name, "company": company, "docstatus": 1,
			"date": ["between", [from_date, to_date]]},
		pluck="name", limit_page_length=0,
	)
	if not transactions:
		return {"success": True}

	sources = defaultdict(set)
	for row in frappe.get_all(
		"Bank Transaction Payments",
		filters={"parent": ["in", transactions], "parenttype": "Bank Transaction",
			"payment_document": ["in", ["Payment Entry", "Journal Entry"]]},
		fields=["parent", "payment_document", "payment_entry"],
	):
		sources[(row.payment_document, row.payment_entry)].add(row.parent)

	for key, date in get_voucher_clearance_dates(list(sources)).items():
		if not date:
			continue
		doctype, name = key
		if frappe.db.get_value(doctype, name, "clearance_date") == date:
			continue
		for source in sources[key]:
			frappe.has_permission("Bank Transaction", "write", source, throw=True)
		doc = assert_voucher_access(doctype, name, ptype="write")
		if doc.docstatus == 1 and doc.company == company:
			doc.db_set("clearance_date", date)
	return {"success": True}


@frappe.whitelist()
def validate_bank_transaction_async(bank_transaction_name):
	"""
	Validate a single bank transaction asynchronously using frappe.enqueue
	"""
	assert_bank_transaction_access(bank_transaction_name, ptype="write")
	try:
		frappe.enqueue(
			"advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.validate_single_bank_transaction",
			bank_transaction_name=bank_transaction_name,
			queue='long',
			timeout=300,
			job_name="validate_bank_transaction_%s" % bank_transaction_name
		)
		logger.info("Enqueued validation job for bank transaction %s", bank_transaction_name)
		return {"success": True, "message": "Validation queued for bank transaction %s" % bank_transaction_name}
	except Exception as e:
		logger.error("Failed to enqueue validation for bank transaction %s: %s", bank_transaction_name, str(e), exc_info=True)
		return {"success": False, "error": str(e)}


@frappe.whitelist()
def batch_validate_unvalidated_transactions(bank_account, from_date=None, to_date=None, limit=50):
	"""
	Find and validate bank transactions that might have missed automatic validation
	This is useful for maintenance and catching up on transactions that weren't validated
	"""
	assert_bank_account_access(bank_account)
	frappe.has_permission("Bank Transaction", "write", throw=True)
	try:
		try:
			limit = int(limit)
		except (ValueError, TypeError):
			limit = 50
		logger.info("Starting batch validation for bank account %s", bank_account)
		
		# Get company for the bank account
		company = frappe.db.get_value("Bank Account", bank_account, "company")
		bank_gl_account = frappe.db.get_value("Bank Account", bank_account, "account")
		
		if not company or not bank_gl_account:
			return {"success": False, "error": "Invalid bank account %s" % bank_account}
		
		# Set default date range if not provided
		if not from_date:
			from_date = frappe.utils.add_days(frappe.utils.today(), -30)  # Last 30 days
		if not to_date:
			to_date = frappe.utils.today()
		
		# Find bank transactions with payment entries that don't have clearance dates set
		unvalidated_transactions = frappe.db.sql(
			f"""
			SELECT DISTINCT bt.name
			FROM `tabBank Transaction` bt
			INNER JOIN `tabBank Transaction Payments` btp ON bt.name = btp.parent
			INNER JOIN `tabPayment Entry` pe ON btp.payment_entry = pe.name
			WHERE 
				bt.bank_account = %(bank_account)s
				AND bt.company = %(company)s
				AND bt.docstatus = 1
				AND bt.unallocated_amount = 0.0
				AND bt.date >= %(from_date)s
				AND bt.date <= %(to_date)s
				AND btp.payment_document = 'Payment Entry'
				AND (pe.clearance_date IS NULL OR pe.clearance_date != bt.date)
				AND ((bt.deposit > 0 AND pe.payment_type = 'Receive' AND pe.paid_to = %(bank_gl_account)s)
					OR (bt.withdrawal > 0 AND pe.payment_type = 'Pay' AND pe.paid_from = %(bank_gl_account)s))
			LIMIT {limit}
			""",
			{
				"bank_account": bank_account,
				"company": company,
				"bank_gl_account": bank_gl_account,
				"from_date": from_date,
				"to_date": to_date,
			},
			as_dict=True
		)
		
		# Also find journal entry transactions that might need validation
		unvalidated_je_transactions = frappe.db.sql(
			f"""
			SELECT DISTINCT bt.name
			FROM `tabBank Transaction` bt
			INNER JOIN `tabBank Transaction Payments` btp ON bt.name = btp.parent
			INNER JOIN `tabJournal Entry` je ON btp.payment_entry = je.name
			WHERE 
				bt.bank_account = %(bank_account)s
				AND bt.company = %(company)s
				AND bt.docstatus = 1
				AND bt.unallocated_amount = 0.0
				AND bt.date >= %(from_date)s
				AND bt.date <= %(to_date)s
				AND btp.payment_document = 'Journal Entry'
				AND (je.clearance_date IS NULL OR je.clearance_date != bt.date)
			LIMIT {limit}
			""",
			{
				"bank_account": bank_account,
				"company": company,
				"from_date": from_date,
				"to_date": to_date,
			},
			as_dict=True
		)
		
		# Find invoice transactions that might need validation
		unvalidated_invoice_transactions = frappe.db.sql(
			f"""
			SELECT DISTINCT bt.name
			FROM `tabBank Transaction` bt
			INNER JOIN `tabBank Transaction Payments` btp ON bt.name = btp.parent
			WHERE 
				bt.bank_account = %(bank_account)s
				AND bt.company = %(company)s
				AND bt.docstatus = 1
				AND bt.unallocated_amount = 0.0
				AND bt.date >= %(from_date)s
				AND bt.date <= %(to_date)s
				AND btp.payment_document IN ('Sales Invoice', 'Purchase Invoice')
			LIMIT {limit}
			""",
			{
				"bank_account": bank_account,
				"company": company,
				"from_date": from_date,
				"to_date": to_date,
			},
			as_dict=True
		)
		
		# Combine all lists and remove duplicates
		all_transactions = list({t['name']: t for t in (unvalidated_transactions + unvalidated_je_transactions + unvalidated_invoice_transactions)}.values())
		
		logger.info("Found %s unvalidated transactions for batch processing", len(all_transactions))
		
		if not all_transactions:
			return {"success": True, "message": "No unvalidated transactions found", "processed_count": 0}
		
		# Process transactions in batches using frappe.enqueue
		processed_count = 0
		for transaction in all_transactions:
			try:
				result = validate_bank_transaction_async(transaction['name'])
				if result.get("success"):
					processed_count += 1
				else:
					logger.error("Failed to queue validation for transaction %s", transaction['name'])
			except Exception as e:
				logger.error("Error processing transaction %s: %s", transaction['name'], str(e), exc_info=True)
				continue
		
		return {
			"success": True, 
			"message": "Queued validation for %s transactions" % processed_count, 
			"processed_count": processed_count,
			"total_found": len(all_transactions)
		}
		
	except Exception as e:
		logger.error("Error in batch validation: %s", str(e), exc_info=True)
		return {"success": False, "error": str(e)}



def validate_single_bank_transaction(bank_transaction_name):
	"""
	Validate and set clearance dates for a single bank transaction
	This function is designed to be called asynchronously via frappe.enqueue
	"""
	try:
		logger.info("Starting validation for bank transaction: %s", bank_transaction_name)
		
		# Load the bank transaction document
		bank_transaction = assert_bank_transaction_access(bank_transaction_name, ptype="write")
		
		if bank_transaction.docstatus != 1:
			logger.info("Bank transaction %s is not submitted, skipping validation", bank_transaction_name)
			return
			
		# Get bank account's GL account for Sales Invoice validation
		bank_gl_account = frappe.db.get_value("Bank Account", bank_transaction.bank_account, "account")
		
		clearance_date_set = False
		
		dates = get_voucher_clearance_dates([
			(row.payment_document, row.payment_entry) for row in bank_transaction.payment_entries
			if row.payment_document in ("Payment Entry", "Journal Entry")
		])
		# Iterate through all payment entries in the bank transaction
		for payment_entry in bank_transaction.payment_entries:
			try:
				logger.info("Processing %s: %s", payment_entry.payment_document, payment_entry.payment_entry)
				
				# Load the actual payment document
				if payment_entry.payment_document not in ("Payment Entry", "Journal Entry", "Sales Invoice", "Purchase Invoice"):
					continue
				payment_doc = assert_voucher_access(payment_entry.payment_document, payment_entry.payment_entry, ptype="write")
				if payment_doc.docstatus != 1 or payment_doc.company != bank_transaction.company:
					continue
				
				if payment_entry.payment_document in ("Payment Entry", "Journal Entry"):
					key = payment_entry.payment_document, payment_entry.payment_entry
					date = dates.get(key)
					if date and payment_doc.clearance_date != date:
						payment_doc.db_set("clearance_date", date)
						clearance_date_set = True

				elif payment_entry.payment_document == "Sales Invoice":
					# Handle Sales Invoice - set clearance date on Sales Invoice Payment child table
					for sales_payment in payment_doc.payments:
						if sales_payment.account == bank_gl_account:
							if should_clear_invoice(
								"Sales Invoice",
								payment_doc.name,
								sales_payment.amount,
								bank_gl_account,
							):
								if not sales_payment.clearance_date or getdate(sales_payment.clearance_date) != getdate(bank_transaction.date):
									frappe.db.set_value("Sales Invoice Payment", sales_payment.name, "clearance_date", bank_transaction.date)
									logger.info("Set clearance date for Sales Invoice Payment %s to %s", sales_payment.name, bank_transaction.date)
									clearance_date_set = True
							else:
								logger.info(
									"Deferring clearance_date for Sales Invoice Payment %s: cumulative allocation has not reached amount %s",
									sales_payment.name, sales_payment.amount,
								)

				elif payment_entry.payment_document == "Purchase Invoice":
					# Handle Purchase Invoice - set clearance date directly on the document
					if hasattr(payment_doc, 'clearance_date'):
						if should_clear_invoice(
							"Purchase Invoice",
							payment_doc.name,
							payment_doc.paid_amount,
							bank_gl_account,
						):
							if not payment_doc.clearance_date or getdate(payment_doc.clearance_date) != getdate(bank_transaction.date):
								payment_doc.db_set("clearance_date", bank_transaction.date)
								logger.info("Set clearance date for Purchase Invoice %s to %s", payment_doc.name, bank_transaction.date)
								clearance_date_set = True
						else:
							logger.info(
								"Deferring clearance_date for Purchase Invoice %s: cumulative allocation has not reached paid_amount %s",
								payment_doc.name, payment_doc.paid_amount,
							)
			
			except Exception as e:
				logger.error("Error processing %s %s: %s", payment_entry.payment_document, payment_entry.payment_entry, str(e), exc_info=True)
				continue
		
		if clearance_date_set:
			logger.info("Successfully validated bank transaction %s", bank_transaction_name)
		else:
			logger.info("No clearance dates needed to be set for bank transaction %s", bank_transaction_name)
			
		# Commit the changes
		frappe.db.commit()
		
	except Exception as e:
		logger.error("Error validating bank transaction %s: %s", bank_transaction_name, str(e), exc_info=True)
		frappe.db.rollback()
		raise
