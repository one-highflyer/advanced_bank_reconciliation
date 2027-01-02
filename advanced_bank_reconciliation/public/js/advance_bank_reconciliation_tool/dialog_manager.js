frappe.provide("nexwave.accounts.bank_reconciliation");

nexwave.accounts.bank_reconciliation.DialogManager = class DialogManager {
	constructor(
		company,
		bank_account,
		bank_statement_from_date,
		bank_statement_to_date,
		filter_by_reference_date,
		from_reference_date,
		to_reference_date
	) {
		this.bank_account = bank_account;
		this.company = company;
		// Strict-match mode: when the site opts in, the selected allocations
		// must equal the bank transaction's unallocated amount. We cache the
		// value so match() can pre-validate before hitting the backend.
		this.validate_selection = false;
		frappe.db
			.get_single_value("Advance Bank Reconciliation Settings", "validate_selection_against_unallocated_amount")
			.then((value) => {
				this.validate_selection = !!cint(value);
			});
		this.make_dialog();
		this.bank_statement_from_date = bank_statement_from_date;
		this.bank_statement_to_date = bank_statement_to_date;
		console.log("bank statement date", bank_statement_from_date, bank_statement_to_date);
		this.from_date = bank_statement_from_date;
		this.to_date = bank_statement_to_date;
		this.filter_by_reference_date = filter_by_reference_date;
		this.from_reference_date = from_reference_date;
		this.to_reference_date = to_reference_date;
	}
	show_dialog(bank_transaction_name, update_dt_cards) {
		if (!this.dialog) {
			frappe.msgprint(__("The reconciliation dialog failed to initialize. Please reload the page."));
			return;
		}
		this.bank_transaction_name = bank_transaction_name;
		this.reset_datatable();
		this.update_dt_cards = update_dt_cards;
		frappe.call({
			// Include existing payment rows when checking the final allocation direction.
			method: "frappe.client.get",
			args: {
				doctype: "Bank Transaction",
				name: this.bank_transaction_name,
			},
			callback: (r) => {
				if (r.message && bank_transaction_name === this.bank_transaction_name) {
					this.bank_transaction = r.message;
					r.message.payment_entry = 1;
					r.message.journal_entry = 1;
					r.message.bt_reference_number = r.message.reference_number || "";
					this.dialog.set_values(r.message);
					this.copy_data_to_voucher();
					this.dialog.show();
				}
			},
		});
	}

	copy_data_to_voucher() {
		let copied = {
			reference_number: this.bank_transaction.reference_number || this.bank_transaction.description,
			posting_date: this.bank_transaction.date,
			reference_date: this.bank_transaction.date,
			mode_of_payment: this.bank_transaction.transaction_type,
		};
		this.dialog.set_values(copied);
	}

	async get_linked_vouchers(document_types) {
		if (!this.bank_transaction_name) {
			console.log("Bank Transaction Name not found. Skip getting linked vouchers.");
			return;
		}

		this.reset_datatable();
		const request = this._voucherRequest;
		const result = await frappe.call({
			method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.get_linked_payments",
			// method: "erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.get_linked_payments",
			args: {
				bank_transaction_name: this.bank_transaction_name,
				document_types: document_types,
				from_date: this.from_date,
				to_date: this.to_date,
				filter_by_reference_date: this.filter_by_reference_date,
				from_reference_date: this.from_reference_date,
				to_reference_date: this.to_reference_date,
			},
		});
		if (request !== this._voucherRequest) return;
		const rows = result?.message || [];
		const data = rows.length ? await this.apply_customer_group_filter(rows) : [];
		if (request !== this._voucherRequest) return;
		this.vouchers = data;
		this.display_filtered_data(data);
	}

	async apply_customer_group_filter(data) {
		const customer_group_filter = this.dialog.get_value('customer_group');

		// Get all unique customers from the data where party_type is 'Customer'
		const customers = [];
		data.forEach((row) => {
			// row[7] is party_type, row[6] is party
			if (row[7] === 'Customer' && row[6] && !customers.includes(row[6])) {
				customers.push(row[6]);
			}
		});

		if (customers.length === 0) {
			// No customer entries, show all data
			return data;
		}

		const additional_customer_fields = {};
		if (this.additional_filters) {
			this.additional_filters
				.filter(fil => fil.dt == "Customer")
				.forEach(fil => {
					const value = this.dialog.get_value(fil.fieldname);
					console.log("Custom filter value", fil.fieldname, value);
					if (value) {
						additional_customer_fields[fil.fieldname] = value;
					}
				});
		}

		// Fetch customer groups for all customers using POST to avoid query parameter limits
		try {
			const r = await frappe.call({
				method: 'frappe.client.get_list',
				args: {
					doctype: 'Customer',
					filters: [['name', 'in', customers]],
					fields: ['name', 'customer_group', ...Object.keys(additional_customer_fields)],
					limit_page_length: 9999
				}
			});
			const response = r.message;
			if (!response || response.length == 0) {
				return data;
			}
			const customers_map = {};
			response.forEach((customer) => {
				customers_map[customer.name] = customer;
			});

			let filtered_data = data;
			if (customer_group_filter) {
				// Filter data based on customer group
				filtered_data = filtered_data.filter((row) => {
					return row[7] == "Customer" && customers_map[row[6]] && customers_map[row[6]].customer_group == customer_group_filter;
				});
				console.log("Applied customer group filter: ", customer_group_filter, filtered_data.length);
			}
			
			console.log("Applying additional customer fields filters", additional_customer_fields);
			for (let additional_filter of Object.keys(additional_customer_fields)) {
				const value = additional_customer_fields[additional_filter];
				filtered_data = filtered_data.filter((row) => {
					return row[7] == "Customer" && customers_map[row[6]] && customers_map[row[6]][additional_filter] == value;
				})
				console.log("Applied additional filter: ", additional_filter, "length: ", filtered_data.length)
			}

			return filtered_data;
		} catch (err) {
			// If there's an error fetching customer groups, show all data
			return data
		}
	}

	display_filtered_data(data) {
		const proposals_wrapper = this.dialog.fields_dict.payment_proposals.$wrapper;
		
		if (data && data.length > 0) {
			proposals_wrapper.show();
			this.dialog.fields_dict.no_matching_vouchers.$wrapper.hide();
			this.data = [];
			data.forEach((row) => {
				const reference_date = row[5] ? row[5] : row[8];
				// Format party display: show party_name (party_code) only when they differ, otherwise show whichever is present
				let party_display;
				if (row[10] && row[6] && row[10] !== row[6]) {
					party_display = `${row[10]} (${row[6]})`;
				} else {
					party_display = row[10] || row[6] || '';
				}
				this.data.push([
					row[1],
					row[2],
					reference_date,
					format_currency(row[3], row[9]),
					row[4],
					party_display,
				]);
			});
			this.get_dt_columns();
			this.get_datatable(proposals_wrapper);
		} else {
			proposals_wrapper.hide();
			this.dialog.fields_dict.no_matching_vouchers.$wrapper.show();
		}
	}

	is_internal_transfer(row) {
		if (!row || row[1] !== "Payment Entry") return false;
		const marker = row[11];
		return marker === true || marker === 1 || marker === "1";
	}

	bank_allocation(row) {
		// Unpaid invoices use the direction of the payment that will be created.
		const reverse = (row[1] === "Unpaid Sales Invoice" && this.bank_transaction.withdrawal > 0)
			|| (row[1] === "Unpaid Purchase Invoice" && this.bank_transaction.deposit > 0);
		return reverse ? -flt(row[3]) : flt(row[3]);
	}

	allocation_limit(selected) {
		const previous = flt(this.bank_transaction.allocated_amount);
		const remaining = flt(this.bank_transaction.unallocated_amount);
		return selected > 0 ? remaining + Math.abs(previous) - previous : remaining;
	}

	compute_effective_allocations(rows) {
		// A receipt and its refund share one bank amount. Cap only the net
		// excess so the order of the selected rows cannot drop the refund.
		const selected_rows = rows || [];
		const bt_unallocated = Math.abs(flt(this.bank_transaction.unallocated_amount || 0));
		const has_internal_transfer = selected_rows.some((row) => this.is_internal_transfer(row));

		let positive_remaining = this.allocation_limit(1);
		let negative_remaining = bt_unallocated;
		let total = 0;
		const effective = selected_rows.map(() => 0);
		const ordinary_indexes = [];
		const transfer_indexes = [];
		selected_rows.forEach((row, index) => {
			if (this.is_internal_transfer(row)) {
				transfer_indexes.push(index);
			} else {
				ordinary_indexes.push(index);
				if (!has_internal_transfer && bt_unallocated) {
					const raw = this.bank_allocation(row);
					if (raw < 0) positive_remaining -= raw;
					else negative_remaining += raw;
				}
			}
		});

		// Preserve the original order within each group and reserve ordinary
		// selections first. Without transfers this is the original row order.
		for (const index of [...ordinary_indexes, ...transfer_indexes]) {
			const raw = this.bank_allocation(selected_rows[index]);
			const allocation = raw < 0
				? -Math.min(-raw, negative_remaining)
				: Math.min(raw, positive_remaining);
			if (allocation < 0) negative_remaining += allocation;
			else positive_remaining -= allocation;
			// The payment creation API takes the invoice's signed outstanding amount.
			effective[index] = flt(selected_rows[index][3]) < 0 ? -Math.abs(allocation) : Math.abs(allocation);
			total += allocation;
		}
		const zero_effective_rows = has_internal_transfer ? selected_rows.filter(
			(row, index) => flt(row[3]) && !effective[index]
		) : [];

		const previous = flt(this.bank_transaction.allocated_amount);
		const allocated = previous + total;
		const opposite = allocated < 0 && Math.abs(bt_unallocated + Math.abs(previous) - Math.abs(allocated)) < 1e-9;
		const offset = opposite && (selected_rows.some((row, index) =>
			effective[index] && this.bank_allocation(row) < 0 &&
			["Payment Entry", "Journal Entry", "Unpaid Sales Invoice", "Unpaid Purchase Invoice"].includes(row[1])
		) || this.bank_transaction.payment_entries?.some((row) =>
			row.allocated_amount < 0 && ["Payment Entry", "Journal Entry"].includes(row.payment_document)
		));

		return {
			effective,
			total,
			offset_error: offset ? __("A payment or journal offset cannot settle a bank transaction in the opposite direction.") : "",
			has_internal_transfer,
			has_negative_ordinary: has_internal_transfer && ordinary_indexes.some(
				(index) => flt(selected_rows[index][3]) < 0 || this.bank_allocation(selected_rows[index]) < 0,
			),
			zero_effective_rows,
		};
	}

	selection_exceeds_unallocated(signed_alloc_total, bt_unallocated, tolerance = 0.01) {
		// Mirror of the backend _selection_exceeds_unallocated helper.
		// ABR stores signed allocations (negative for refund deposit-against-
		// paid-refund-PI and withdrawal-against-paid-refund-SI), but
		// bt.unallocated_amount is always a positive magnitude since the
		// 1.7.7 update_allocated_amount fix. Compare magnitudes so signed
		// refund allocations are accepted when magnitudes match.
		return Math.abs(Math.abs(flt(signed_alloc_total)) - Math.abs(flt(bt_unallocated))) > tolerance;
	}

	show_selected_transactions(transactions) {
		if (!this.bank_transaction) return;

		const transactions_wrapper = this.dialog.fields_dict.selected_transactions.$wrapper;
		if (!transactions.length) {
			transactions_wrapper.hide();
		} else {
			transactions_wrapper.show();
		}

		// "Total (N selected)" reflects the raw sum of what the user ticked
		// so they can see what they have selected. The Allocated / Unallocated
		// fields below use the effective (capped) allocations so they stay in
		// sync with what will actually be submitted to the backend.
		let raw_total = 0;
		let currency = "";
		for (const x of transactions) {
			raw_total += this.bank_allocation(x);
			currency = x[9];
		}
		const allocation_result = this.compute_effective_allocations(transactions);
		const { total: effective_total } = allocation_result;

		const previous = flt(this.bank_transaction.allocated_amount);
		const allocated = previous + effective_total;
		this.dialog.set_value("allocated_amount", allocated);
		this.dialog.set_value(
			"unallocated_amount",
			flt(this.bank_transaction.unallocated_amount) + Math.abs(previous) - Math.abs(allocated),
		);

		const cap_note = Math.abs(raw_total - effective_total) > 0.005
			? ` <small class="text-muted">(allocating ${format_currency(effective_total, currency)} after bank remaining cap)</small>`
			: "";
		const bt_unallocated = this.allocation_limit(effective_total);
		const strict_warning = this.validate_selection
			&& this.selection_exceeds_unallocated(effective_total, bt_unallocated)
			? `<div class="text-center pb-2 text-danger"><small>Strict matching is enabled: allocations must equal ${format_currency(bt_unallocated, currency)}. Add or remove vouchers to match.</small></div>`
			: "";
		const offset_warning = allocation_result.offset_error
			? `<div role="alert" class="text-center pb-2 text-danger"><small>${allocation_result.offset_error}</small></div>`
			: "";
		const transfer_warning = allocation_result.has_negative_ordinary
			? `<div class="text-center pb-2 text-danger"><small>${__("Reconcile negative allocations separately from internal transfers.")}</small></div>`
			: "";
		const omitted_warning = allocation_result.zero_effective_rows.length
			? `<div class="text-center pb-2 text-danger"><small>${__("One or more selected vouchers have no amount left to allocate. Remove a selection before reconciling.")}</small></div>`
			: "";
		transactions_wrapper.html(`
			<div class="text-center pb-2">
				<h5 class="font-bold">Total (${transactions.length} selected): ${format_currency(raw_total, currency)}${cap_note}</h5>
			</div>
			${offset_warning}
			${transfer_warning}
			${omitted_warning}
			${strict_warning}
		`);
	}

	get_dt_columns() {
		this.columns = [
			{
				name: __("Document Type"),
				editable: false,
				width: 125,
			},
			{
				name: __("Document Name"),
				editable: false,
				width: 150,
				format: (value, row) => {
					return frappe.form.formatters.Link(value, { options: row[2].content });
				},
			},
			{
				name: __("Reference Date"),
				editable: false,
				width: 120,
			},
			{
				name: __("Remaining"),
				editable: false,
				width: 100,
			},
			{
				name: __("Reference Number"),
				editable: false,
				width: 200,
			},
			{
				name: __("Party"),
				editable: false,
				width: 200,
			},
		];
	}

	get_datatable(proposals_wrapper) {
		if (!this.datatable) {
			console.log("Creating data table");
			const datatable_options = {
				columns: this.columns,
				data: this.data,
				dynamicRowHeight: true,
				checkboxColumn: true,
				inlineFilters: true,
				events: {
					onCheckRow: (row) => {
						// Clear any pending timeout
						if (this._checkRowTimeout) {
							clearTimeout(this._checkRowTimeout);
						}

						// Debounce: wait for checkRow events to stop firing
						this._checkRowTimeout = setTimeout(() => {
							let selected_map = this.datatable.rowmanager.checkMap;
							let rows = [];
							selected_map.forEach((val, index) => {
								if (val == 1) {
									const filteredRowData = this.datatable.datamanager.data[index];
									const voucher = this.vouchers.find(v =>
										v[1] === filteredRowData[0] && v[2] === filteredRowData[1]
									);
									if (voucher) {
										rows.push(voucher);
									}
								}
							});
							this.show_selected_transactions(rows);
						}, 100); // Wait 100ms after last checkRow event
					}
				}
			};
			this.datatable = new frappe.DataTable(proposals_wrapper.get(0), datatable_options);
			// Optionally cap the matching-vouchers table at 300px so the
			// Transaction Details section below stays close to the action.
			// Gated by the "Compact matching vouchers table" setting so sites
			// that prefer scanning long lists at a glance keep the default
			// behaviour. Fixed value (vs the viewport calc used by the outer
			// table in data_table_manager.js) is intentional for modal context.
			if (this.default_settings && this.default_settings.compact_matching_vouchers_table) {
				$(`.${this.datatable.style.scopeClass} .dt-scrollable`).css({
					"max-height": "300px",
					"height": "auto",
				});
			}
		} else {
			console.log("Refreshing data table");
			this.datatable.refresh(this.data, this.columns);
			this.datatable.rowmanager.checkMap = [];
		}
	}

	reset_datatable() {
		this._voucherRequest = (this._voucherRequest || 0) + 1;
		this.vouchers = [];
		if (this._checkRowTimeout) clearTimeout(this._checkRowTimeout);
		this.dialog.fields_dict.payment_proposals.$wrapper.hide();
		this.dialog.fields_dict.no_matching_vouchers.$wrapper.hide();
		this.dialog.fields_dict.selected_transactions.$wrapper.hide();
		if (this.datatable) {
			this.datatable.rowmanager.checkMap = [];
		}
	}

	async make_dialog() {
		const me = this;
		me.selected_payment = null;

		try {
			const settings_res = await frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.get_abr_default_settings"
			});
			this.default_settings = (settings_res && settings_res.message) || {};
		} catch (e) {
			console.error("Failed to load ABR default settings", e);
			this.default_settings = {};
		}

		try {
			const dims_res = await frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.get_accounting_dimensions_for_dialog"
			});
			this.accounting_dimensions = (dims_res && dims_res.message) || [];
		} catch (e) {
			console.error("Failed to load accounting dimensions", e);
			this.accounting_dimensions = [];
		}

		const fields = [
			{
				label: __("Action"),
				fieldname: "action",
				fieldtype: "Select",
				options: `Match Against Voucher\nCreate Voucher\nUpdate Bank Transaction`,
				default: this.default_settings.default_reconciliation_action || "Match Against Voucher",
			},
			{
				fieldname: "column_break_4",
				fieldtype: "Column Break",
			},
			{
				label: __("Document Type"),
				fieldname: "document_type",
				fieldtype: "Select",
				options: `Payment Entry\nJournal Entry`,
				default: this.default_settings.default_document_type || "Payment Entry",
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				fieldtype: "Section Break",
				fieldname: "section_break_1",
				label: __("Filters"),
				depends_on: "eval:doc.action=='Match Against Voucher'",
			},
		];

		try {
			const r = await frappe.call({
				method: "erpnext.accounts.doctype.bank_transaction.bank_transaction.get_doctypes_for_bank_reconciliation"
			});
			$.each((r && r.message) || [], (_i, entry) => {
				if (fields.length % 4 == 0) {
					fields.push({
						fieldtype: "Column Break",
					});
				}
				fields.push({
					fieldtype: "Check",
					label: entry,
					fieldname: frappe.scrub(entry),
					onchange: () => this.update_options(),
				});
			});
		} catch (e) {
			console.error("Failed to load reconciliation doctypes", e);
		}

		try {
			const filters_res = await frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.get_additional_filters"
			});
			this.additional_filters = (filters_res && filters_res.message) || [];
			$.each(this.additional_filters, (_i, entry) => {
				fields.push({
					fieldtype: entry.fieldtype,
					label: entry.label || entry.fieldname,
					fieldname: entry.fieldname,
					onchange: () => this.update_options()
				})
			});
		} catch (e) {
			console.error("Failed to load additional filters", e);
			this.additional_filters = [];
		}

		fields.push(...this.get_voucher_fields());

		me.dialog = new frappe.ui.Dialog({
			title: __("Reconcile the Bank Transaction"),
			fields: fields,
			size: "extra-large",
			primary_action: (values) => this.reconciliation_dialog_primary_action(values),
		});
		// The DataTable stylesheet is only available after the modal is mounted.
		me.dialog.on_page_show = () => {
			this._dialogReady = true;
			this.update_options();
		};
		me.dialog.onhide = () => {
			this._dialogReady = false;
			this.reset_datatable();
		};
	}

	update_date_filter(fieldname) {
		// Frappe also calls onchange without a DOM event when applying defaults.
		if (!this.dialog) return;
		const date = this.dialog.get_value(fieldname);
		if (date === this[fieldname]) return;
		this[fieldname] = date;
		if (this.bank_transaction_name) this.update_options();
	}

	get_voucher_fields() {
		const voucher_fields = [
			{
				fieldtype: "Check",
				label: "Show Only Exact Amount",
				fieldname: "exact_match",
				onchange: () => this.update_options(),
			},
			{
				fieldtype: "Check",
				label: "Bank Transaction",
				fieldname: "bank_transaction",
				onchange: () => this.update_options(),
			},
			{
				fieldname: "column_break_5",
				fieldtype: "Column Break",
			},
			{
				fieldtype: "Link",
				label: "Customer Group",
				fieldname: "customer_group",
				options: "Customer Group",
				depends_on: "eval:doc.payment_entry || doc.journal_entry || doc.sales_invoice || doc.unpaid_sales_invoice",
				onchange: () => this.update_options(),
			},
			{
				fieldtype: "Date",
				label: "From Date",
				fieldname: "from_date",
				default: this.from_date,
				onchange: () => this.update_date_filter("from_date"),
			},
			{
				fieldtype: "Date",
				label: "To Date",
				fieldname: "to_date",
				default: this.to_date,
				onchange: () => this.update_date_filter("to_date"),
			},
			{
				fieldtype: "Section Break",
				fieldname: "section_break_vouchers",
				label: __("Select Vouchers to Match"),
				depends_on: "eval:doc.action=='Match Against Voucher'",
			},
			{
				fieldtype: "HTML",
				fieldname: "selected_transactions",
			},
			{
				fieldtype: "HTML",
				fieldname: "payment_proposals",
			},
			{
				fieldtype: "HTML",
				fieldname: "no_matching_vouchers",
				options: __('<div class="text-muted text-center">{0}</div>', [
					__("No Matching Vouchers Found"),
				]),
			},
			{
				fieldtype: "Section Break",
				fieldname: "details",
				label: "Details",
				depends_on: "eval:doc.action!='Match Against Voucher'",
			},
			{
				fieldname: "reference_number",
				fieldtype: "Data",
				label: "Reference Number",
				mandatory_depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				default: "Today",
				fieldname: "posting_date",
				fieldtype: "Date",
				label: "Posting Date",
				reqd: 1,
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				fieldname: "reference_date",
				fieldtype: "Date",
				label: "Cheque/Reference Date",
				mandatory_depends_on: "eval:doc.action=='Create Voucher'",
				depends_on: "eval:doc.action=='Create Voucher'",
				reqd: 1,
			},
			{
				fieldname: "mode_of_payment",
				fieldtype: "Link",
				label: "Mode of Payment",
				options: "Mode of Payment",
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				fieldname: "edit_in_full_page",
				fieldtype: "Button",
				label: "Edit in Full Page",
				click: () => {
					this.edit_in_full_page();
				},
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				fieldname: "column_break_7",
				fieldtype: "Column Break",
			},
			{
				default: this.default_settings.default_journal_entry_type || "Bank Entry",
				fieldname: "journal_entry_type",
				fieldtype: "Select",
				label: "Journal Entry Type",
				options:
					"Journal Entry\nInter Company Journal Entry\nBank Entry\nCash Entry\nCredit Card Entry\nDebit Note\nCredit Note\nContra Entry\nExcise Entry\nWrite Off Entry\nOpening Entry\nDepreciation Entry\nExchange Rate Revaluation\nDeferred Revenue\nDeferred Expense",
				depends_on: "eval:doc.action=='Create Voucher' && doc.document_type=='Journal Entry'",
				mandatory_depends_on:
					"eval:doc.action=='Create Voucher' && doc.document_type=='Journal Entry'",
			},
			{
				fieldname: "second_account",
				fieldtype: "Link",
				label: "Account",
				options: "Account",
				depends_on: "eval:doc.action=='Create Voucher' && doc.document_type=='Journal Entry'",
				mandatory_depends_on:
					"eval:doc.action=='Create Voucher' && doc.document_type=='Journal Entry'",
				get_query: () => {
					return {
						filters: {
							is_group: 0,
							company: this.company,
						},
					};
				},
			},
			{
				fieldname: "party_type",
				fieldtype: "Link",
				label: "Party Type",
				options: "DocType",
				depends_on: "eval:doc.action=='Create Voucher'",
				mandatory_depends_on:
					"eval:doc.action=='Create Voucher' && doc.document_type=='Payment Entry'",
				get_query: function () {
					return {
						filters: {
							name: ["in", ["Customer", "Supplier", "Employee"]],
						},
					};
				},
				onchange: () => {
					this.dialog.set_value("party", "");
				},
			},
			{
				fieldname: "party",
				fieldtype: "Dynamic Link",
				label: "Party",
				options: "party_type",
				depends_on: "eval:doc.action=='Create Voucher'",
				mandatory_depends_on:
					"eval:doc.action=='Create Voucher' && doc.document_type=='Payment Entry'",
				get_query: () => ({
					query: "advanced_bank_reconciliation.api.party_company.search_parties",
					filters: {
						party_type: this.dialog.get_value("party_type"),
						company: this.company,
					},
				}),
			},
			{
				fieldname: "project",
				fieldtype: "Link",
				label: "Project",
				options: "Project",
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				fieldname: "cost_center",
				fieldtype: "Link",
				label: "Cost Center",
				options: "Cost Center",
				depends_on: "eval:doc.action=='Create Voucher'",
				get_query: () => {
					return {
						filters: {
							is_group: 0,
							company: this.company,
						},
					};
				},
			},
		];

		if (this.accounting_dimensions && this.accounting_dimensions.length) {
			for (const dim of this.accounting_dimensions) {
				const field_def = {
					fieldname: dim.fieldname,
					fieldtype: dim.fieldtype,
					label: dim.label,
					options: dim.options,
					depends_on: "eval:doc.action=='Create Voucher'",
				};
				if (dim.has_company_field) {
					field_def.get_query = () => {
						return {
							filters: {
								company: this.company,
							},
						};
					};
				}
				voucher_fields.push(field_def);
			}
		}

		voucher_fields.push(
			{
				fieldtype: "Section Break",
				fieldname: "save_rule_section",
				depends_on: "eval:doc.action=='Create Voucher'",
			},
			{
				label: __("Save as Bank Rule"),
				fieldname: "save_as_bank_rule",
				fieldtype: "Check",
				default: 0,
				depends_on: "eval:doc.action=='Create Voucher'",
				description: __("Save this allocation as a bank rule for future auto-matching"),
			},
			{
				fieldtype: "Section Break",
				fieldname: "details_section",
				label: "Transaction Details",
			},
			{
				fieldname: "date",
				fieldtype: "Date",
				label: "Date",
				read_only: 1,
			},
			{
				fieldname: "deposit",
				fieldtype: "Currency",
				label: "Deposit",
				options: "account_currency",
				read_only: 1,
			},
			{
				fieldname: "withdrawal",
				fieldtype: "Currency",
				label: "Withdrawal",
				options: "account_currency",
				read_only: 1,
			},
			{
				fieldname: "column_break_17",
				fieldtype: "Column Break",
			},
			{
				fieldname: "bank_party_name",
				fieldtype: "Data",
				label: "Bank Party",
				read_only: 1,
			},
			{
				fieldname: "bt_reference_number",
				fieldtype: "Data",
				label: "Reference Number",
				read_only: 1,
			},
			{
				fieldname: "description",
				fieldtype: "Small Text",
				label: "Description",
				read_only: 1,
			},
			{
				fieldtype: "Section Break",
				fieldname: "details_section_2",
			},
			{
				fieldname: "custom_particulars",
				fieldtype: "Data",
				label: "Particulars",
				read_only: 1,
			},
			{
				fieldname: "custom_code",
				fieldtype: "Data",
				label: "Code",
				read_only: 1,
			},
			{
				fieldname: "column_break_18",
				fieldtype: "Column Break",
			},
			{
				fieldname: "allocated_amount",
				fieldtype: "Currency",
				label: "Allocated Amount",
				options: "account_currency",
				read_only: 1,
			},
			{
				fieldname: "unallocated_amount",
				fieldtype: "Currency",
				label: "Unallocated Amount",
				options: "account_currency",
				read_only: 1,
			},
			{
				fieldname: "account_currency",
				fieldtype: "Link",
				label: "Currency",
				options: "Currency",
				read_only: 1,
				hidden: 1,
			},
		);

		return voucher_fields;
	}

	get_selected_attributes() {
		let selected_attributes = [];
		this.dialog.$wrapper.find(".checkbox input").each((i, col) => {
			if ($(col).is(":checked")) {
				selected_attributes.push($(col).attr("data-fieldname"));
			}
		});

		return selected_attributes;
	}

	update_options() {
		if (!this._dialogReady) return;
		let selected_attributes = this.get_selected_attributes();
		this.get_linked_vouchers(selected_attributes);
		this.show_selected_transactions([]);
	}

	reconciliation_dialog_primary_action(values) {
		if (values.action == "Match Against Voucher") {
			this.match(values);
		} else if (values.action == "Create Voucher" && values.document_type == "Payment Entry") {
			this.add_payment_entry(values);
		} else if (values.action == "Create Voucher" && values.document_type == "Journal Entry") {
			this.add_journal_entry(values);
		} else if (values.action == "Update Bank Transaction") {
			this.update_transaction(values);
		}
	}

	match() {
		if (!this.datatable || !this.vouchers?.length) {
			frappe.msgprint(__("Please select at least one voucher to match"));
			return;
		}
		var selected_map = this.datatable.rowmanager.checkMap;
		let selectedRows = [];
		selected_map.forEach((val, index) => {
			if (val == 1) {
				const filteredRowData = this.datatable.datamanager.data[index];
				const voucher = this.vouchers.find(v =>
					v[1] === filteredRowData[0] && v[2] === filteredRowData[1]
				);
				if (voucher) {
					selectedRows.push(voucher);
				}
			}
		});

		if (selectedRows.length === 0) {
			frappe.msgprint(__("Please select at least one voucher to match"));
			return;
		}
		
		// Cap each row's allocation by the bank transaction's remaining
		// unallocated amount so we never send more than the deposit /
		// withdrawal. The preview totals in show_selected_transactions
		// use the same helper so what the user sees matches what is sent.
		let unpaidInvoices = [];
		let regularVouchers = [];

		const allocation_result = this.compute_effective_allocations(selectedRows);
		const { effective, total: effective_total } = allocation_result;

		if (allocation_result.offset_error) {
			frappe.msgprint(allocation_result.offset_error);
			return;
		}

		if (allocation_result.has_negative_ordinary) {
			frappe.msgprint(
				__("Reconcile negative allocations separately from internal transfers.")
			);
			return;
		}

		if (allocation_result.zero_effective_rows.length) {
			frappe.msgprint(
				__(
					"One or more selected vouchers have no amount left to allocate. Remove a selection before reconciling."
				)
			);
			return;
		}

		if (Math.abs(effective_total) < 1e-9) {
			frappe.msgprint(__("The selected amounts cancel each other out."));
			return;
		}

		// Strict match: mirror the backend pre-check so the user sees a
		// clear in-dialog message instead of a server-side throw mid-submit.
		const bt_unallocated = this.allocation_limit(effective_total);
		if (this.validate_selection && this.selection_exceeds_unallocated(effective_total, bt_unallocated)) {
			frappe.msgprint({
				title: __("Allocation does not match Bank Transaction"),
				indicator: "red",
				message: __(
					"Selected allocations total {0} but this Bank Transaction has {1} unallocated. Please add or remove vouchers so the totals match.",
					[format_currency(effective_total, this.bank_transaction.currency), format_currency(bt_unallocated, this.bank_transaction.currency)]
				),
			});
			return;
		}

		selectedRows.forEach((x, idx) => {
			const allocation = effective[idx];
			if (!allocation) return;

			if (x[1] === "Unpaid Sales Invoice" || x[1] === "Unpaid Purchase Invoice") {
				unpaidInvoices.push({
					doctype: x[1],
					name: x[2],
					allocated_amount: allocation,
				});
			} else {
				regularVouchers.push({
					payment_doctype: x[1],
					payment_name: x[2],
					amount: allocation,
				});
			}
		});

		if (unpaidInvoices.length === 0 && regularVouchers.length === 0) {
			frappe.msgprint(__("Bank transaction has no unallocated amount available."));
			return;
		}
		
		this.processUnpaidInvoices(unpaidInvoices, regularVouchers);
	}

	processUnpaidInvoices(unpaidInvoices, regularVouchers) {
		const name = this.bank_transaction.name;
		const refresh = this.update_dt_cards;
		const startJob = () => {
			this.pendingMatches ??= new Set();
			if (this.pendingMatches.has(name)) {
				frappe.msgprint(__("This bank transaction is being reconciled. Refresh the entries to check its status."));
				return;
			}
			this.pendingMatches.add(name);

			// A fast worker can finish before the HTTP response supplies its job ID.
			let jobId, progressDialog, timeout;
			const early = new Map();
			const cleanup = () => {
				clearTimeout(timeout);
				this.pendingMatches.delete(name);
				frappe.realtime.off("disconnect", unconfirmed);
				frappe.realtime.off("bulk_reconciliation_complete", onComplete);
			};
			const finish = (data) => {
				cleanup();
				this.hideBulkProgressDialog(progressDialog);
				if (!data) {
					frappe.msgprint({
						title: __("Reconciliation status unknown"),
						message: __("The job may still be running. Refresh the entries before trying again."),
						indicator: "orange"
					});
					return;
				}
				if (data.success === false) {
					frappe.msgprint({
						title: __("Bulk Reconciliation Failed"),
						message: frappe.utils.escape_html(data.message || __("Reconciliation failed.")),
						indicator: "red"
					});
					return;
				}
				frappe.show_alert({
					message: data.message || __("Reconciliation completed successfully"),
					indicator: data.failed ? "orange" : "green"
				}, 10);
				if (refresh) {
					frappe.call({
						method: "frappe.client.get",
						args: { doctype: "Bank Transaction", name },
						callback: (r) => {
							if (r.message) refresh(r.message);
						}
					});
				}
			};
			const unconfirmed = () => finish();
			const onComplete = (data) => {
				if (!jobId) early.set(data.job_id, data);
				else if (data.job_id === jobId) finish(data);
			};
			frappe.realtime.on("bulk_reconciliation_complete", onComplete);
			frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.create_payment_entries_bulk",
				args: { bank_transaction_name: name, invoices: unpaidInvoices, regular_vouchers: regularVouchers },
				btn: this.dialog.get_primary_btn(),
				callback: ({ message }) => {
					const current = this.bank_transaction_name === name;
					if (message?.status === "completed") {
						if (current) this.dialog.hide();
						finish(message);
					} else if (message?.status === "queued" && message.job_id) {
						if (current) this.dialog.hide();
						jobId = message.job_id;
						if (early.has(jobId)) return finish(early.get(jobId));
						early.clear();
						const socket = frappe.realtime.socket;
						if (!socket?.connected && !socket?.active) return unconfirmed();
						frappe.realtime.on("disconnect", unconfirmed);
						// Allow the full worker timeout for invoice batches.
						timeout = setTimeout(unconfirmed, message.total_invoices ? 3600000 : 60000);
						if (current) progressDialog = this.showBulkProgressDialog(jobId, message.total_invoices);
					}
				},
				// Frappe handles some request errors without calling the error callback.
				always: (response) => {
					if (jobId || !this.pendingMatches.has(name)) return;
					// Frappe already displays a server rejection. Only warn on an unknown outcome.
					if (response?.exc_type && response._server_messages) return cleanup();
					finish();
				},
			});
		};

		// Ask for confirmation only when processing invoices
		if ((unpaidInvoices || []).length > 0) {
			frappe.confirm(
				__("You are about to reconcile {0} unpaid invoices. Continue?", [unpaidInvoices.length]),
				() => startJob()
			);
		} else {
			startJob();
		}
	}
	
	hideBulkProgressDialog(dialog) {
		if (!dialog?.is_visible) return;
		// Bootstrap ignores hide() during the opening transition.
		if (dialog.display) dialog.hide();
		else dialog.$wrapper.one("shown.bs.modal", () => dialog.hide());
	}

	showBulkProgressDialog(jobId, totalInvoices) {
		const progressDialog = new frappe.ui.Dialog({
			title: __("Bulk Reconciliation in Progress"),
			indicator: "blue",
			size: "small",
			static: true,
			primary_action_label: __("Run in Background"),
			primary_action: () => {
				this.hideBulkProgressDialog(progressDialog);
				frappe.show_alert({
					message: __("Reconciliation is running in the background."),
					indicator: "blue"
				});
			}
		});

		if (!totalInvoices) {
			progressDialog.$body.text(__("Reconciling the selected vouchers..."));
			progressDialog.show();
			return progressDialog;
		}

		progressDialog.$body.html(`
			<div class="bulk-reconciliation-progress">
				<p class="text-muted mb-3">
					<span class="progress-message">Starting bulk reconciliation...</span>
				</p>
				<div class="progress" style="height: 25px;">
					<div class="progress-bar progress-bar-striped progress-bar-animated"
						role="progressbar"
						style="width: 0%"
						aria-valuenow="0"
						aria-valuemin="0"
						aria-valuemax="100">
						<span class="progress-text">0%</span>
					</div>
				</div>
				<p class="text-muted mt-2 text-center">
					<small>
						<span class="current-count">0</span> of <span class="total-count">${totalInvoices}</span> invoices processed
					</small>
				</p>
			</div>
		`);

		const onProgress = (data) => {
			if (data.job_id === jobId) {
				// Update progress bar
				const progressBar = progressDialog.$body.find(".progress-bar");
				const progressText = progressDialog.$body.find(".progress-text");
				const currentCount = progressDialog.$body.find(".current-count");
				const progressMessage = progressDialog.$body.find(".progress-message");

				progressBar.css("width", data.percentage + "%");
				progressBar.attr("aria-valuenow", data.percentage);
				progressText.text(data.percentage + "%");
				currentCount.text(data.current);
				progressMessage.text(data.message);
			}
		};
		frappe.realtime.on("bulk_reconciliation_progress", onProgress);
		progressDialog.$wrapper.on("hidden.bs.modal", () => {
			frappe.realtime.off("bulk_reconciliation_progress", onProgress);
		});
		progressDialog.show();
		return progressDialog;
	}

	// reconcileAllVouchers removed (handled by background job)
	
	// processRegularVouchers removed (handled by background job)

	add_payment_entry(values) {
		frappe.call({
			method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.create_payment_entry_bts",
			args: {
				bank_transaction_name: this.bank_transaction.name,
				reference_number: values.reference_number,
				reference_date: values.reference_date,
				party_type: values.party_type,
				party: values.party,
				posting_date: values.posting_date,
				mode_of_payment: values.mode_of_payment,
				project: values.project,
				cost_center: values.cost_center,
				dimensions: this._get_dimensions_from_dialog(values),
			},
			callback: (response) => {
				if (!response || !response.message) return;
				const alert_string = __("Bank Transaction {0} added as Payment Entry", [
					this.bank_transaction.name,
				]);
				frappe.show_alert(alert_string);
				this.update_dt_cards(response.message);
				if (values.save_as_bank_rule) {
					this._show_save_bank_rule_dialog("Payment Entry", values);
				} else {
					this.dialog.hide();
				}
			},
		});
	}

	_get_dimensions_from_dialog(values) {
		if (!this.accounting_dimensions || !this.accounting_dimensions.length) return null;
		const dims = {};
		for (const dim of this.accounting_dimensions) {
			if (values[dim.fieldname]) {
				dims[dim.fieldname] = values[dim.fieldname];
			}
		}
		return Object.keys(dims).length ? JSON.stringify(dims) : null;
	}

	_show_save_bank_rule_dialog(entry_type, dialog_values) {
		// Build condition rows from bank transaction fields
		const bt = this.bank_transaction;
		const text_operator_options = "Equals\nContains\nNot Equals\nNot Contains";
		const numeric_operator_options = "Greater than\nGreater than or Equals\nEquals\nNot Equals\nLess Than\nLess Than or Equals";

		const condition_fields = [
			{ key: "reference_number", label: "Reference Number", field_name: "Reference Number", default_op: "Equals", default_checked: true, operators: text_operator_options },
			{ key: "custom_particulars", label: "Particulars", field_name: "Particulars", default_op: "Equals", default_checked: true, operators: text_operator_options },
			{ key: "custom_code", label: "Code", field_name: "Code", default_op: "Equals", default_checked: true, operators: text_operator_options },
			{ key: "description", label: "Description", field_name: "Description", default_op: "Contains", default_checked: false, operators: text_operator_options },
			{ key: "bank_party_name", label: "Other Party", field_name: "Other Party", default_op: "Equals", default_checked: true, operators: text_operator_options },
		];

		// Add deposit or withdrawal condition based on the transaction direction
		if (bt.deposit > 0) {
			condition_fields.push({ key: "deposit", label: "Deposit > 0", field_name: "Deposit", default_op: "Greater than", default_checked: false, operators: numeric_operator_options, fixed_value: "0" });
		} else if (bt.withdrawal > 0) {
			condition_fields.push({ key: "withdrawal", label: "Withdrawal > 0", field_name: "Withdrawal", default_op: "Greater than", default_checked: false, operators: numeric_operator_options, fixed_value: "0" });
		}

		// Only include fields that have non-empty values (deposit/withdrawal use fixed_value so always pass)
		const available_conditions = condition_fields.filter(f => f.fixed_value !== undefined || bt[f.key]);

		// If no condition fields are available, skip the prompt and hide the main dialog
		if (available_conditions.length === 0) {
			this.dialog.hide();
			return;
		}

		// Pre-fill title from first non-empty of: particulars, other party, description
		const default_title = (bt.custom_particulars || bt.bank_party_name || bt.description || "").substring(0, 140);

		// Build dialog fields
		const fields = [
			{
				label: __("Rule Title"),
				fieldname: "rule_title",
				fieldtype: "Data",
				reqd: 1,
				default: default_title,
			},
			{ fieldtype: "Section Break", label: __("Match Conditions") },
			{
				label: __("Match Any Condition"),
				fieldname: "match_any_condition",
				fieldtype: "Check",
				default: 0,
				description: __("If checked, the rule matches when ANY condition is met (OR logic). If unchecked, ALL conditions must match (AND logic)."),
			},
			{ fieldtype: "Section Break" },
		];

		// One row per available condition field
		available_conditions.forEach((cf, idx) => {
			const val = cf.fixed_value !== undefined ? cf.fixed_value : (bt[cf.key] || "").toString().substring(0, 140);
			fields.push(
				{
					label: __(cf.label),
					fieldname: `match_${cf.key}`,
					fieldtype: "Check",
					default: cf.default_checked ? 1 : 0,
					description: cf.fixed_value !== undefined ? "" : frappe.utils.escape_html(val),
				},
				{ fieldtype: "Column Break" },
				{
					label: __("Operator"),
					fieldname: `op_${cf.key}`,
					fieldtype: "Select",
					options: cf.operators,
					default: cf.default_op,
					depends_on: `eval:doc.match_${cf.key}`,
				},
				{ fieldtype: "Column Break" },
				{
					label: __("Value"),
					fieldname: `val_${cf.key}`,
					fieldtype: "Data",
					default: val,
					read_only: 1,
					depends_on: `eval:doc.match_${cf.key}`,
				}
			);
			// Add section break between condition rows (not after the last one)
			if (idx < available_conditions.length - 1) {
				fields.push({ fieldtype: "Section Break" });
			}
		});

		// Action section (all read-only, pre-filled from what was just created)
		fields.push({ fieldtype: "Section Break", label: __("Action") });
		fields.push({
			label: __("Entry Type"),
			fieldname: "action_entry_type",
			fieldtype: "Data",
			default: entry_type,
			read_only: 1,
		});

		if (entry_type === "Journal Entry" && dialog_values.second_account) {
			fields.push({ fieldtype: "Column Break" });
			fields.push({
				label: __("Account"),
				fieldname: "action_account",
				fieldtype: "Link",
				options: "Account",
				default: dialog_values.second_account,
				read_only: 1,
			});
		}

		if (dialog_values.party_type) {
			fields.push({ fieldtype: "Column Break" });
			fields.push({
				label: __("Party Type"),
				fieldname: "action_party_type",
				fieldtype: "Data",
				default: dialog_values.party_type,
				read_only: 1,
			});
		}

		if (dialog_values.party) {
			fields.push({ fieldtype: "Column Break" });
			fields.push({
				label: __("Party"),
				fieldname: "action_party",
				fieldtype: "Data",
				default: dialog_values.party,
				read_only: 1,
			});
		}

		if (dialog_values.cost_center) {
			fields.push({ fieldtype: "Column Break" });
			fields.push({
				label: __("Cost Center"),
				fieldname: "action_cost_center",
				fieldtype: "Link",
				options: "Cost Center",
				default: dialog_values.cost_center,
				read_only: 1,
			});
		}

		if (dialog_values.project) {
			fields.push({ fieldtype: "Column Break" });
			fields.push({
				label: __("Project"),
				fieldname: "action_project",
				fieldtype: "Link",
				options: "Project",
				default: dialog_values.project,
				read_only: 1,
			});
		}

		// Accounting dimensions
		if (this.accounting_dimensions && this.accounting_dimensions.length) {
			this.accounting_dimensions.forEach(dim => {
				const dim_val = dialog_values[dim.fieldname];
				if (dim_val) {
					fields.push({ fieldtype: "Column Break" });
					fields.push({
						label: dim.label,
						fieldname: `action_dim_${dim.fieldname}`,
						fieldtype: "Link",
						options: dim.options,
						default: dim_val,
						read_only: 1,
					});
				}
			});
		}

		const me = this;
		const rule_dialog = new frappe.ui.Dialog({
			title: __("Save as Bank Rule"),
			size: "large",
			fields: fields,
			primary_action_label: __("Save Rule"),
			primary_action(values) {
				// Validate at least one condition is checked
				const conditions = [];
				available_conditions.forEach(cf => {
					if (values[`match_${cf.key}`]) {
						conditions.push({
							field_name: cf.field_name,
							condition: values[`op_${cf.key}`],
							value: values[`val_${cf.key}`],
						});
					}
				});

				if (conditions.length === 0) {
					frappe.msgprint(__("Please select at least one match condition."));
					return;
				}

				// Build dimensions dict
				const dimensions = {};
				if (me.accounting_dimensions && me.accounting_dimensions.length) {
					me.accounting_dimensions.forEach(dim => {
						const dim_val = dialog_values[dim.fieldname];
						if (dim_val) {
							dimensions[dim.fieldname] = dim_val;
						}
					});
				}

				frappe.call({
					method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.abr_bank_rule.abr_bank_rule.create_bank_rule_from_voucher",
					args: {
						bank_transaction_name: me.bank_transaction.name,
						title: values.rule_title,
						entry_type: entry_type,
						match_any_condition: values.match_any_condition ? 1 : 0,
						conditions: JSON.stringify(conditions),
						second_account: (entry_type === "Journal Entry") ? dialog_values.second_account : null,
						party_type: dialog_values.party_type || null,
						party: dialog_values.party || null,
						cost_center: dialog_values.cost_center || null,
						project: dialog_values.project || null,
						dimensions: JSON.stringify(dimensions),
					},
					freeze: true,
					freeze_message: __("Saving bank rule..."),
					callback(r) {
						if (r.message) {
							const title = frappe.utils.escape_html(r.message.title);
							frappe.show_alert({
								message: __("Bank Rule {0} created", [`<a href="/app/abr-bank-rule/${r.message.name}">${title}</a>`]),
								indicator: "green",
							});
						}
						rule_dialog.hide();
						me.dialog.hide();
					},
					error() {
						rule_dialog.get_primary_btn().prop("disabled", false);
					},
				});
			},
			secondary_action_label: __("Skip"),
			secondary_action() {
				rule_dialog.hide();
				me.dialog.hide();
			},
		});

		rule_dialog.onhide = () => {
			me.dialog.hide();
		};

		rule_dialog.show();
	}

	add_journal_entry(values) {
		frappe.call({
			method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.create_journal_entry_bts",
			args: {
				bank_transaction_name: this.bank_transaction.name,
				reference_number: values.reference_number,
				reference_date: values.reference_date,
				party_type: values.party_type,
				party: values.party,
				posting_date: values.posting_date,
				mode_of_payment: values.mode_of_payment,
				entry_type: values.journal_entry_type,
				second_account: values.second_account,
				cost_center: values.cost_center,
				project: values.project,
				dimensions: this._get_dimensions_from_dialog(values),
			},
			callback: (response) => {
				if (!response || !response.message) return;
				const alert_string = __("Bank Transaction {0} added as Journal Entry", [
					this.bank_transaction.name,
				]);
				frappe.show_alert(alert_string);
				this.update_dt_cards(response.message);
				if (values.save_as_bank_rule) {
					this._show_save_bank_rule_dialog("Journal Entry", values);
				} else {
					this.dialog.hide();
				}
			},
		});
	}

	update_transaction(values) {
		frappe.call({
			method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.update_bank_transaction",
			args: {
				bank_transaction_name: this.bank_transaction.name,
				reference_number: values.reference_number,
				party_type: values.party_type,
				party: values.party,
			},
			callback: (response) => {
				const alert_string = __("Bank Transaction {0} updated", [this.bank_transaction.name]);
				frappe.show_alert(alert_string);
				this.update_dt_cards(response.message);
				this.dialog.hide();
			},
		});
	}

	edit_in_full_page() {
		const values = this.dialog.get_values(true);
		if (values.document_type == "Payment Entry") {
			frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.create_payment_entry_bts",
				args: {
					bank_transaction_name: this.bank_transaction.name,
					reference_number: values.reference_number,
					reference_date: values.reference_date,
					party_type: values.party_type,
					party: values.party,
					posting_date: values.posting_date,
					mode_of_payment: values.mode_of_payment,
					project: values.project,
					cost_center: values.cost_center,
					dimensions: this._get_dimensions_from_dialog(values),
					allow_edit: true,
				},
				callback: (r) => {
					const doc = frappe.model.sync(r.message);
					frappe.set_route("Form", doc[0].doctype, doc[0].name);
				},
			});
		} else {
			frappe.call({
				method: "advanced_bank_reconciliation.advanced_bank_reconciliation.doctype.advance_bank_reconciliation_tool.advance_bank_reconciliation_tool.create_journal_entry_bts",
				args: {
					bank_transaction_name: this.bank_transaction.name,
					reference_number: values.reference_number,
					reference_date: values.reference_date,
					party_type: values.party_type,
					party: values.party,
					posting_date: values.posting_date,
					mode_of_payment: values.mode_of_payment,
					entry_type: values.journal_entry_type,
					second_account: values.second_account,
					cost_center: values.cost_center,
					project: values.project,
					dimensions: this._get_dimensions_from_dialog(values),
					allow_edit: true,
				},
				callback: (r) => {
					var doc = frappe.model.sync(r.message);
					frappe.set_route("Form", doc[0].doctype, doc[0].name);
				},
			});
		}
	}
};
