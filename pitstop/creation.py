"""The missing document of a bank line, created from the page and reconciled with the line in one go.

Only the basics are asked for: anything else goes through the desk's own form.
"""

from contextlib import contextmanager

import erpnext
import frappe
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
	create_bulk_bank_entry_and_reconcile,
	create_bulk_payment_entry_and_reconcile,
)
from erpnext.accounts.party import get_party_account
from frappe import _
from frappe.utils import flt

from pitstop.api import as_documents, get_line, linked_vouchers
from pitstop.pairing import reconcile

try:
	from erpnext.accounts.services.taxes import TaxService
except ImportError:
	# Dokos v5 sets the taxes from the document itself
	TaxService = None

# (party field, whether the line that pays it is money in)
INVOICES = {"Sales Invoice": ("customer", True), "Purchase Invoice": ("supplier", False)}
PAYMENT_PARTY_TYPES = ("Customer", "Supplier")


@frappe.whitelist(methods=["POST"])
def preview_invoice(bank_transaction: str, doctype: str, values: dict) -> dict:
	"""The taxes and the total the invoice would be created with; nothing is saved."""
	line = get_open_line(bank_transaction, "read")
	with item_prices_kept(values):
		invoice = build_invoice(line, doctype, values)
	return {
		"taxes_and_charges": invoice.taxes_and_charges,
		"taxes": [
			{
				"description": tax.description,
				"amount": -tax.tax_amount if tax.get("add_deduct_tax") == "Deduct" else tax.tax_amount,
			}
			for tax in invoice.taxes
			if tax.get("category") != "Valuation"
		],
		"grand_total": invoice.grand_total,
	}


@frappe.whitelist(methods=["POST"])
def create_document(bank_transaction: str, doctype: str, values: dict) -> dict:
	"""Submit a document for the line and reconcile them. An error leaves neither.

	`linked` and `created` tell an undo what to unlink and cancel: for an invoice, its payment only.
	"""
	line = get_open_line(bank_transaction, "write")
	linked_before = linked_vouchers(line.name)
	if doctype in INVOICES:
		with item_prices_kept(values):
			document = create_invoice(line, doctype, values)
	elif doctype == "Payment Entry":
		document = create_payment(line, values)
	elif doctype == "Journal Entry":
		document = create_bank_entry(line, values)
	else:
		frappe.throw(_("{0} cannot be created from a bank line").format(_(doctype)))
	created = as_documents(linked_vouchers(line.name) - linked_before)
	return {
		"bank_transaction": line.name,
		"document": {"doctype": doctype, "name": document.name},
		"linked": created,
		"created": created,
		"is_open": bool(flt(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"))),
	}


def get_open_line(name: str, permission: str):
	line = get_line(name, permission)
	# To write, wait for any validation of the same line in progress and read what it left open
	is_open = frappe.db.get_value(
		"Bank Transaction", name, "unallocated_amount", for_update=permission == "write"
	)
	if not is_open:
		frappe.throw(_("Bank Transaction {0} is already reconciled: nothing is left to book").format(name))
	if flt(line.deposit) < 0 or flt(line.withdrawal) < 0:
		# erpnext would book the money the wrong way
		frappe.throw(_("This line has a negative amount: use the full form"))
	return line


def create_invoice(line, doctype: str, values: dict):
	invoice = build_invoice(line, doctype, values)
	shown_total = invoice.grand_total
	invoice.insert()
	if flt(invoice.grand_total - shown_total, invoice.precision("grand_total")):
		# A withholding tax, say, only computed on saving
		frappe.throw(
			_("Dokos adds taxes this form does not show, for a total of {0}: use the full form").format(
				invoice.get_formatted("grand_total")
			)
		)
	invoice.submit()
	with commits_held_back():
		reconcile(line, [{"doctype": doctype, "name": invoice.name}])
	return invoice


@contextmanager
def commits_held_back():
	"""erpnext commits a payment before linking it to the line: an error in between would leave the invoice and its
	payment booked, and the line open for the user to book them again."""
	frappe.db._disable_transaction_control += 1
	try:
		yield
	finally:
		frappe.db._disable_transaction_control -= 1


@contextmanager
def item_prices_kept(values: dict):
	"""With the matching Stock Settings, erpnext updates the item prices from the rates of an invoice, even unsaved:
	these include taxes, which the next invoice would add again."""
	items = [item["item_code"] for item in values.get("items") or []]

	def get_prices():
		prices = frappe.get_all(
			"Item Price", filters={"item_code": ("in", items)}, fields=["name", "price_list_rate"]
		)
		return {price.name: price.price_list_rate for price in prices}

	before = get_prices()
	yield
	for name, rate in get_prices().items():
		if name not in before:
			frappe.delete_doc("Item Price", name, ignore_permissions=True)
		elif rate != before[name]:
			frappe.db.set_value("Item Price", name, "price_list_rate", before[name])


def build_invoice(line, doctype: str, values: dict):
	"""The unsaved invoice, in the line's currency.

	Its rates include taxes, like the amount the bank moved: worked out from rates without tax, the total could
	miss the line by a cent and leave the invoice open for it.
	"""
	if doctype not in INVOICES:
		frappe.throw(_("{0} is not an invoice").format(_(doctype)))
	party_field, is_money_in = INVOICES[doctype]
	frappe.has_permission(doctype, "create", throw=True)
	if (line.amount > 0) != is_money_in:
		frappe.throw(
			_("A {0} is paid by money in").format(_(doctype))
			if is_money_in
			else _("A {0} is paid by money out").format(_(doctype))
		)
	if not values.get("party") or not values.get("items"):
		frappe.throw(_("Choose a party and at least one item"), frappe.MandatoryError)

	invoice = frappe.new_doc(doctype)
	invoice.update(
		{
			party_field: values["party"],
			"company": line.company,
			"currency": line.currency,
			"set_posting_time": 1,
			"posting_date": values.get("posting_date") or line.date,
			"taxes_and_charges": values.get("taxes_and_charges") or None,
			# The rates typed stand as they are, to the cent
			"ignore_pricing_rule": 1,
			"disable_rounded_total": 1,
		}
	)
	if doctype == "Purchase Invoice":
		invoice.bill_no = values.get("bill_no")
	for item in values["items"]:
		invoice.append(
			"items", {"item_code": item["item_code"], "qty": flt(item["qty"]), "rate": flt(item["rate"])}
		)
	# A free item stays free, instead of taking its list price as it does on Dokos v5 stable
	if hasattr(invoice, "flag_zero_rates_entered"):
		invoice.flag_zero_rates_entered()
	invoice.set_missing_values()
	refuse_what_a_single_payment_cannot_pay(invoice)
	set_included_taxes(invoice, has_taxes=values.get("taxes_and_charges") != "")
	invoice.calculate_taxes_and_totals()
	return invoice


def refuse_what_a_single_payment_cannot_pay(invoice) -> None:
	account = invoice.get("debit_to") or invoice.get("credit_to")
	if frappe.get_cached_value("Account", account, "account_currency") != invoice.currency:
		# erpnext compares what the line and the invoice leave open without converting them
		frappe.throw(_("This document needs an exchange rate: use the full form"))
	terms = invoice.get("payment_terms_template")
	if terms and frappe.db.get_value(
		"Payment Terms Template", terms, "allocate_payment_based_on_payment_terms"
	):
		frappe.throw(_("The payment terms {0} split payments by term: use the full form").format(terms))


def set_included_taxes(invoice, has_taxes: bool) -> None:
	"""The template chosen, or the default one; `has_taxes` is false when the user chose none."""
	if has_taxes:
		(TaxService(invoice) if TaxService else invoice).set_taxes()
	else:
		invoice.update({"taxes_and_charges": "", "taxes": []})
		invoice.flags.dont_auto_add_taxes = True
	for tax in invoice.taxes:
		tax.included_in_print_rate = int(tax.charge_type != "Actual" and tax.get("category") != "Valuation")


def create_payment(line, values: dict):
	"""A payment on the party's account, allocated to no invoice, as a payment rule books it."""
	require_reference(line)
	party_type, party = values.get("party_type"), values.get("party")
	if party_type not in PAYMENT_PARTY_TYPES or not party:
		frappe.throw(_("Choose the customer or the supplier of the payment"), frappe.MandatoryError)
	account = get_party_account(party_type, party, line.company)
	require_company_currency(line, account)
	[result] = create_bulk_payment_entry_and_reconcile(
		[line.name], party_type, party, account, values.get("mode_of_payment") or None
	)
	return result["payment_entry"]


def create_bank_entry(line, values: dict):
	require_reference(line)
	account = values.get("account")
	if not account:
		frappe.throw(_("Choose the account to book the line on"), frappe.MandatoryError)
	require_company_currency(line, account)
	[result] = create_bulk_bank_entry_and_reconcile([line.name], account)
	return result["journal_entry"]


def require_company_currency(line, account: str) -> None:
	"""erpnext books both sides of a bank entry at the same amount, and older ones a payment at a rate of 1."""
	currencies = {line.currency, frappe.get_cached_value("Account", account, "account_currency")}
	if currencies != {erpnext.get_company_currency(line.company)}:
		frappe.throw(_("This document needs an exchange rate: use the full form"))


def require_reference(line) -> None:
	"""erpnext takes the reference a bank document must have from the line's reference or label."""
	if not (line.reference_number or line.description):
		frappe.throw(_("This line has neither a reference nor a label: use the full form"))
