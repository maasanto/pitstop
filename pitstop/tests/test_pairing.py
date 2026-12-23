from datetime import date
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
	create_bulk_bank_entry_and_reconcile,
	create_bulk_payment_entry_and_reconcile,
)
from erpnext.accounts.doctype.bank_transaction.bank_transaction import PENDING_STATUS
from erpnext.accounts.page.bank_reconciliation.auto_bank_reconciliation import auto_bank_reconciliation
from erpnext.tests.utils import ERPNextTestSuite
from frappe.permissions import add_permission, update_permission_property
from frappe.utils import add_days, now

from pitstop.api import (
	accept_rule_offer,
	create_rule,
	decline_rule_offer,
	get_journal_entry_values,
	get_line,
	get_line_pairings,
	get_pairings,
	get_period_totals,
	get_reconciled_documents,
	reconcile_pairings,
	search,
	set_refused_proposals,
	undo_pairings,
)
from pitstop.auto_reconciliation import (
	SETTING,
	get_auto_reconciliation,
	scheduled_reconciliation,
	set_auto_reconciliation,
)
from pitstop.creation import build_invoice, create_document, preview_invoice
from pitstop.lookup import get_lines_for_document, reconcile_document

PAYMENT_DATE = date(2026, 9, 15)
COMPANY = "_Test Company"
ACCOUNTANT = "pitstop-accountant@example.com"


class TestPairings(ERPNextTestSuite):
	def setUp(self):
		super().setUp()
		self.bank_account = self.get_bank_account()
		self.customer = self.get_customer("Acme Rentals", contact=("John", "Doe"))
		if not frappe.db.exists("User", ACCOUNTANT):
			frappe.get_doc(
				{"doctype": "User", "email": ACCOUNTANT, "first_name": "Accountant"}
			).insert().add_roles("Accounts User", "Accounts Manager")

	def get_bank_account(self):
		if not frappe.db.exists("Bank", "_Test Bank"):
			frappe.get_doc({"doctype": "Bank", "bank_name": "_Test Bank"}).insert()
		return (
			frappe.db.get_value("Bank Account", {"account": "_Test Bank - _TC", "bank": "_Test Bank"})
			or frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": "_Test Bank Account",
					"account": "_Test Bank - _TC",
					"company": COMPANY,
					"bank": "_Test Bank",
					"is_company_account": 1,
				}
			)
			.insert()
			.name
		)

	def get_customer(self, customer_name, contact):
		customer = frappe.db.get_value("Customer", {"customer_name": customer_name})
		if customer:
			return customer
		customer = (
			frappe.get_doc(
				{
					"doctype": "Customer",
					"customer_name": customer_name,
					"customer_group": "_Test Customer Group",
					"territory": "_Test Territory",
				}
			)
			.insert()
			.name
		)
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": contact[0],
				"last_name": contact[1],
				"links": [{"link_doctype": "Customer", "link_name": customer}],
			}
		).insert()
		return customer

	def create_invoice(self, amount, customer=None, posting_date=PAYMENT_DATE):
		invoice = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": customer or self.customer,
				"company": COMPANY,
				"set_posting_time": 1,
				"posting_date": posting_date,
				"due_date": posting_date,
				"debit_to": "Debtors - _TC",
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": "_Test Price List",
				"disable_rounded_total": 1,
				"items": [{"item_code": "_Test Item", "qty": 1, "rate": amount}],
			}
		)
		invoice.insert()
		invoice.submit()
		return invoice

	def create_receipt(self, amount, reference, customer=None):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"company": COMPANY,
				"party_type": "Customer",
				"party": customer or self.customer,
				"posting_date": PAYMENT_DATE,
				"paid_to": "_Test Bank - _TC",
				"paid_amount": amount,
				"received_amount": amount,
				"reference_no": reference,
				"reference_date": PAYMENT_DATE,
			}
		)
		payment.setup_party_account_field()
		payment.set_missing_values()
		payment.insert()
		payment.submit()
		return payment

	def create_line(self, amount, description, iban=None, status=None, line_date=PAYMENT_DATE):
		"""A positive amount is money in."""
		return (
			frappe.get_doc(
				{
					"doctype": "Bank Transaction",
					"date": line_date,
					"bank_account": self.bank_account,
					"credit": max(amount, 0),
					"debit": max(-amount, 0),
					"currency": "INR",
					"description": description,
					"bank_party_iban": iban,
					"status": status,
				}
			)
			.insert()
			.submit()
		)

	def expense_accounts(self):
		return frappe.get_all(
			"Account",
			filters={"company": COMPANY, "root_type": "Expense", "is_group": 0, "account_type": ""},
			pluck="name",
			limit=2,
		)

	def create_bank_fees_rule(self):
		with self.set_user(ACCOUNTANT):
			return create_rule(
				self.create_line(-1, "FRAIS TENUE DE COMPTE AOUT").name,
				"Bank fees",
				"FRAIS TENUE",
				self.expense_accounts()[0],
			)

	def book_water_bills(self, account):
		"""Two water bills booked on the account from /banking, and the third one, still open."""
		for month in ("JUILLET", "AOUT"):
			line = self.create_line(-38.4, f"PRLV SEPA EAU FICTIVE CONTRAT 0042 {month}")
			with self.set_user(ACCOUNTANT):
				create_bulk_bank_entry_and_reconcile([line.name], account)
		return self.create_line(-41.75, "PRLV SEPA EAU FICTIVE CONTRAT 0042 SEPTEMBRE")

	def get_pairings(self):
		# Each call stands for a page load: the rules cached for the previous request are read again
		frappe.local.request_cache.clear()
		with self.set_user(ACCOUNTANT):
			return get_pairings(self.bank_account, str(PAYMENT_DATE), str(PAYMENT_DATE))

	def pairing_of(self, line):
		return next(pairing for pairing in self.get_pairings()["pairings"] if pairing["line"]["name"] == line.name)

	def rule_proposal_of(self, line):
		return next((p for p in self.pairing_of(line)["proposals"] if p.get("rule")), None)

	def rule_of(self, line):
		proposal = self.rule_proposal_of(line)
		return proposal and proposal["rule"]["name"]

	def run_hourly_job(self):
		# The job looks back from today; the fixtures are dated PAYMENT_DATE
		with patch("pitstop.auto_reconciliation.nowdate", return_value=str(PAYMENT_DATE)):
			scheduled_reconciliation()

	def by_document(self, line, field):
		"""Each single-document proposal of the line: document name -> the proposal's field."""
		proposals = self.pairing_of(line)["proposals"]
		return {p["documents"][0]["name"]: p[field] for p in proposals if len(p["documents"]) == 1}

	def test_an_invoice_paired_with_its_line_is_paid_on_validation(self):
		invoice = self.create_invoice(1234.56)
		line = self.create_line(1234.56, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")

		best = self.pairing_of(line)["proposals"][0]
		self.assertEqual(best["level"], "high")
		self.assertEqual(best["documents"][0]["name"], invoice.name)
		self.assertTrue(best["creates_payment"])

		with self.set_user(ACCOUNTANT):
			results = reconcile_pairings([{"bank_transaction": line.name, "documents": best["documents"]}])

		self.assertIsNone(results[0]["error"])
		self.assertFalse(results[0]["is_open"])
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

	def test_a_validation_rescores_the_lines_that_proposed_the_invoice_it_paid(self):
		invoice = self.create_invoice(789.12)
		paying = self.create_line(789.12, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")
		rival = self.create_line(789.12, "VIR SEPA RECU /DE JOHN DOE")
		self.assertIn(invoice.name, self.by_document(rival, "level"))

		with self.set_user(ACCOUNTANT):
			best = self.pairing_of(paying)["proposals"][0]
			reconcile_pairings([{"bank_transaction": paying.name, "documents": best["documents"]}])
			rescored = get_line_pairings(
				self.bank_account, str(PAYMENT_DATE), str(PAYMENT_DATE), [paying.name, rival.name]
			)

		self.assertEqual([pairing["line"]["name"] for pairing in rescored], [rival.name])
		documents = {d["name"] for proposal in rescored[0]["proposals"] for d in proposal["documents"]}
		self.assertNotIn(invoice.name, documents)

	def test_a_line_worth_more_than_its_invoice_stays_listed_for_the_rest(self):
		invoice = self.create_invoice(600)
		line = self.create_line(1000, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")

		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings(
				[{"bank_transaction": line.name, "documents": [{"doctype": "Sales Invoice", "name": invoice.name}]}]
			)
			rescored = get_line_pairings(self.bank_account, str(PAYMENT_DATE), str(PAYMENT_DATE), [line.name])

		self.assertIsNone(result["error"])
		self.assertTrue(result["is_open"], "the page must keep the line rather than drop it as reconciled")
		self.assertEqual([pairing["line"]["amount"] for pairing in rescored], [400])
		self.assertEqual([pairing["line"]["allocated_amount"] for pairing in rescored], [600])
		self.assertEqual([pairing["line"]["total_amount"] for pairing in rescored], [1000])

	def test_a_partly_reconciled_line_tells_which_documents_it_is_already_reconciled_with(self):
		receipt = self.create_receipt(250, "CHQ-0057")
		invoice = self.create_invoice(600)
		line = self.create_line(1000, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")
		other_line = self.create_line(75, "VIR SEPA RECU /DE UNKNOWN")

		with self.set_user(ACCOUNTANT):
			for document in (receipt, invoice):
				reconcile_pairings(
					[
						{
							"bank_transaction": line.name,
							"documents": [{"doctype": document.doctype, "name": document.name}],
						}
					]
				)
			documents = get_reconciled_documents(line.name)
			self.assertEqual(get_reconciled_documents(other_line.name), [])

		# The invoice is paid by a payment the reconciliation created; the receipt was there before
		self.assertEqual(
			[(d.allocated_amount, d.created_by_reconciliation) for d in documents], [(250, False), (600, True)]
		)
		self.assertEqual(documents[0].payment_entry, receipt.name)
		with self.set_user("Guest"), self.assertRaises(frappe.PermissionError):
			get_reconciled_documents(line.name)

	def create_year_of_lines(self, count, year_start):
		return {
			self.create_line(
				10 + index,
				f"VIR SEPA ACME FICTIVE {index:04}",
				line_date=add_days(year_start, index * 364 // (count - 1)),
			).name
			for index in range(count)
		}

	def list_every_page(self, from_date):
		"""What the page loads for the period, a page at a time: the lines listed and the last page."""
		listed, start = [], 0
		with self.set_user(ACCOUNTANT):
			while True:
				page = get_pairings(self.bank_account, str(from_date), str(PAYMENT_DATE), start)
				listed += [pairing["line"]["name"] for pairing in page["pairings"]]
				start += len(page["pairings"])
				if not page["pairings"] or start >= page["total"]:
					return listed, page

	# The cap is lowered so a few dozen lines stand for a busy year
	@patch("pitstop.api.MAX_LINES", 40)
	def test_a_year_under_the_cap_lists_every_line_and_above_it_says_so(self):
		year_start = add_days(PAYMENT_DATE, -364)
		created = self.create_year_of_lines(30, year_start)

		listed, page = self.list_every_page(year_start)
		self.assertEqual(created - set(listed), set())
		self.assertEqual(len(listed), len(set(listed)))
		self.assertFalse(page["truncated"])

		self.create_year_of_lines(15, year_start)
		listed, page = self.list_every_page(year_start)
		self.assertEqual(len(listed), 40)
		self.assertTrue(page["truncated"])

	def test_period_totals_split_money_in_and_out_with_what_is_reconciled(self):
		invoice = self.create_invoice(500)
		paid = self.create_line(500, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")
		smaller_invoice = self.create_invoice(150)
		partly_paid = self.create_line(200, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {smaller_invoice.name}")
		self.create_line(120, "VIR SEPA RECU /DE UNKNOWN")
		self.create_line(300, "VIR SEPA RECU /DE OUTSIDE THE PERIOD", line_date=add_days(PAYMENT_DATE, -400))
		self.create_line(-80, "CB FICTIVE SHOP")
		self.create_line(-60, "CB FICTIVE SHOP LAST YEAR", line_date=add_days(PAYMENT_DATE, -400))
		self.create_line(40, "VIR ANNONCE", status=PENDING_STATUS)
		negative_credit = self.create_line(30, "CB FICTIVE SHOP CORRECTION")
		frappe.db.set_value("Bank Transaction", negative_credit.name, "credit", -30)
		with self.set_user(ACCOUNTANT):
			reconcile_pairings(
				[
					{"bank_transaction": paid.name, "documents": [{"doctype": "Sales Invoice", "name": invoice.name}]},
					{
						"bank_transaction": partly_paid.name,
						"documents": [{"doctype": "Sales Invoice", "name": smaller_invoice.name}],
					},
				]
			)
			totals = get_period_totals(self.bank_account, str(PAYMENT_DATE), str(PAYMENT_DATE))

		self.assertEqual(totals["in"], {"total": 820, "reconciled": 650, "lines": 3, "reconciled_lines": 1})
		self.assertEqual(totals["out"], {"total": 110, "reconciled": 0, "lines": 2, "reconciled_lines": 0})

	def test_undo_reopens_the_invoice_and_cancels_the_payment_it_created(self):
		invoice = self.create_invoice(765.43)
		line = self.create_line(765.43, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")
		documents = [{"doctype": "Sales Invoice", "name": invoice.name}]

		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings([{"bank_transaction": line.name, "documents": documents}])
			[payment] = result["created"]
			self.assertEqual(payment["doctype"], "Payment Entry")
			undo_pairings([result])

		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 765.43)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 765.43)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment["name"], "docstatus"), 2)

	def test_a_rule_books_a_recurring_line_and_undo_cancels_the_entry(self):
		rule = self.create_bank_fees_rule()
		line = self.create_line(-12.5, "FRAIS TENUE DE COMPTE SEPTEMBRE")

		best = self.pairing_of(line)["proposals"][0]
		self.assertEqual(best["rule"]["name"], rule)
		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings([{"bank_transaction": line.name, "rule": rule}])

		[entry] = result["created"]
		self.assertEqual(entry["doctype"], "Journal Entry")
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 0)

		with self.set_user(ACCOUNTANT):
			undo_pairings([result])
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 12.5)
		self.assertEqual(frappe.db.get_value("Journal Entry", entry["name"], "docstatus"), 2)

	def test_a_journal_entry_started_from_a_line_balances_it_and_is_proposed_for_it(self):
		line = self.create_line(-86.4, "PRLV SEPA ASSURANCE FICTIVE CONTRAT 0042")
		with self.set_user(ACCOUNTANT):
			values = get_journal_entry_values(line.name)
		bank_row = values.pop("bank_row")
		# The user books the other side
		other_side = {"account": self.expense_accounts()[0], "debit_in_account_currency": 86.4}
		entry = frappe.get_doc({"doctype": "Journal Entry", **values, "accounts": [bank_row, other_side]})
		entry.insert()
		entry.submit()

		self.assertEqual(entry.posting_date, str(PAYMENT_DATE))
		self.assertEqual(entry.user_remark, line.description)
		self.assertIn(entry.name, self.by_document(line, "level"))

	def test_a_reconciled_line_starts_no_journal_entry(self):
		rule = self.create_bank_fees_rule()
		line = self.create_line(-12.5, "FRAIS TENUE DE COMPTE OCTOBRE")
		with self.set_user(ACCOUNTANT):
			reconcile_pairings([{"bank_transaction": line.name, "rule": rule}])
			# Its bank row would be 0, inviting the user to book the line a second time
			with self.assertRaises(frappe.ValidationError):
				get_journal_entry_values(line.name)

	def test_one_line_pays_several_invoices(self):
		invoices = [self.create_invoice(amount) for amount in (111.11, 222.22)]
		line = self.create_line(333.33, "VIR SEPA RECU /DE JOHN DOE")

		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings(
				[
					{
						"bank_transaction": line.name,
						"documents": [{"doctype": "Sales Invoice", "name": i.name} for i in invoices],
					}
				]
			)

		self.assertIsNone(result["error"])
		for invoice in invoices:
			self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

	def test_the_matcher_filters_open_documents_by_type_and_exact_amount(self):
		exact, other = self.create_invoice(333.33), self.create_invoice(100)
		line = self.create_line(333.33, "VIR SEPA RECU /DE JOHN DOE")

		with self.set_user(ACCOUNTANT):
			everything = search(line.name)
			exact_only = search(line.name, exact_amount=True)
			journals_only = search(line.name, doctypes=["Journal Entry"])

		def names(results):
			return {document["name"] for result in results for document in result["documents"]}

		self.assertTrue({exact.name, other.name} <= names(everything))
		self.assertIn(exact.name, names(exact_only))
		self.assertNotIn(other.name, names(exact_only))
		self.assertFalse({exact.name, other.name} & names(journals_only))

	def test_invoices_of_two_parties_get_a_payment_each_and_undo_cancels_both(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		invoices = [self.create_invoice(150.5), self.create_invoice(249.5, customer=globex)]
		line = self.create_line(400, "VIR SEPA RECU /DE HOLDING DOE")
		documents = [{"doctype": "Sales Invoice", "name": invoice.name} for invoice in invoices]

		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings([{"bank_transaction": line.name, "documents": documents}])

		self.assertIsNone(result["error"])
		payments = [voucher["name"] for voucher in result["created"]]
		self.assertEqual(
			{frappe.db.get_value("Payment Entry", payment, "party") for payment in payments},
			{self.customer, globex},
		)
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 0)

		with self.set_user(ACCOUNTANT):
			undo_pairings([result])
		for invoice in invoices:
			self.assertEqual(
				frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), invoice.grand_total
			)

	def test_an_invoice_finds_the_line_naming_it_first(self):
		invoice = self.create_invoice(543.21)
		unrelated = self.create_line(543.21, "VIR SEPA RECU /DE INCONNU")
		naming = self.create_line(543.21, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")

		with self.set_user(ACCOUNTANT):
			lines = get_lines_for_document("Sales Invoice", invoice.name)["lines"]

		self.assertEqual([match["line"]["name"] for match in lines[:2]], [naming.name, unrelated.name])
		self.assertEqual(lines[0]["proposal"]["level"], "high")

	def test_reconciling_from_the_invoice_pays_it(self):
		invoice = self.create_invoice(432.10)
		line = self.create_line(432.10, f"VIR JOHN DOE {invoice.name}")

		with self.set_user(ACCOUNTANT):
			reconcile_document("Sales Invoice", invoice.name, line.name)

		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 0)

	def test_the_runner_up_invoice_stays_available_once_the_best_is_refused(self):
		best = self.create_invoice(456.78)
		runner_up = self.create_invoice(456.79)
		line = self.create_line(456.78, "VIR SEPA RECU /DE JOHN DOE")

		invoices = [p["documents"][0]["name"] for p in self.pairing_of(line)["proposals"]]

		self.assertEqual(invoices[:2], [best.name, runner_up.name])

	def test_a_refused_lead_stays_refused_and_no_longer_blocks_its_rival(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		acme_invoice = self.create_invoice(612.40)
		globex_invoice = self.create_invoice(612.40, customer=globex)
		line = self.create_line(612.40, "VIR ACME RENTALS GLOBEX LEASING")

		self.assertEqual(self.by_document(line, "level")[globex_invoice.name], "medium", "two parties tie")
		with self.set_user(ACCOUNTANT):
			set_refused_proposals(line.name, [f"Sales Invoice:{acme_invoice.name}"])

		self.assertEqual(self.pairing_of(line)["refused"], [f"Sales Invoice:{acme_invoice.name}"])
		self.assertEqual(self.by_document(line, "level")[globex_invoice.name], "high")

	def test_a_line_whose_every_lead_is_refused_comes_back_without_proposal(self):
		self.create_invoice(734.15)
		self.create_invoice(734.16)
		line = self.create_line(734.15, "VIR SEPA RECU /DE JOHN DOE")
		leads = [proposal["key"] for proposal in self.pairing_of(line)["proposals"]]
		self.assertGreater(len(leads), 1)

		with self.set_user(ACCOUNTANT):
			set_refused_proposals(line.name, leads)

		pairing = self.pairing_of(line)
		self.assertCountEqual(pairing["refused"], leads)
		self.assertFalse(
			{proposal["key"] for proposal in pairing["proposals"]} - set(pairing["refused"]),
			"refusing the leads must not bring up new ones",
		)

	def test_an_invoice_posted_weeks_after_the_payment_no_longer_ties_with_one_posted_before(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		earlier_invoice = self.create_invoice(318.20, posting_date=add_days(PAYMENT_DATE, -7))
		later_invoice = self.create_invoice(318.20, customer=globex, posting_date=add_days(PAYMENT_DATE, 20))
		line = self.create_line(318.20, "VIR ACME RENTALS GLOBEX LEASING")

		self.assertEqual(self.by_document(line, "level")[earlier_invoice.name], "high")
		date_hints = {
			p["documents"][0]["name"]: [r for r in p["documents"][0]["reasons"] if r["signal"] == "date"]
			for p in self.pairing_of(line)["proposals"]
		}
		self.assertTrue(date_hints[later_invoice.name][0]["mismatch"], "a late document says why it lost")
		self.assertEqual(date_hints[earlier_invoice.name][0]["description"], "Posted near the payment")

	def test_a_correction_teaches_which_party_an_account_pays_for(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		acme_invoice = self.create_invoice(517.33)
		globex_invoice = self.create_invoice(517.33, customer=globex)
		first = self.create_line(
			517.33, "TRANSFER FROM ACCOUNT 4471", iban="FR76 3000 6000 0112 3456 7890 189"
		)
		documents = [{"doctype": "Sales Invoice", "name": globex_invoice.name}]
		with self.set_user(ACCOUNTANT):
			set_refused_proposals(first.name, [f"Sales Invoice:{acme_invoice.name}"])
			reconcile_pairings([{"bank_transaction": first.name, "documents": documents}])

		next_globex_invoice = self.create_invoice(517.33, customer=globex)
		# Not a word in common with the first label: only the account can tell who pays
		second = self.create_line(517.33, "INCOMING WIRE 9930", iban="FR7630006000011234567890189")

		scores = self.by_document(second, "score")
		self.assertGreater(scores[next_globex_invoice.name], 0.6, "the account's past payer gains")
		self.assertLess(scores[acme_invoice.name], 0.6, "the party corrected away loses")

		hints = {
			name: {reason["signal"]: reason["description"] for reason in documents[0]["reasons"]}
			for name, documents in self.by_document(second, "documents").items()
		}
		self.assertEqual(hints[next_globex_invoice.name]["history"], "Same account as past payments")
		self.assertIn("corrected", hints[acme_invoice.name], "a demoted lead says why")
		self.assertNotIn("corrected", hints[next_globex_invoice.name])

	def test_money_going_out_to_another_party_does_not_dilute_who_pays_in(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		label = "VIR SEPA RENTALS 0042"
		for amount, party in ((612.4, self.customer), (612.4, self.customer), (-90, globex), (-90, globex)):
			line = self.create_line(amount, label)
			with self.set_user(ACCOUNTANT):
				create_bulk_payment_entry_and_reconcile([line.name], "Customer", party, "Debtors - _TC")
		invoice = self.create_invoice(612.4)
		line = self.create_line(612.4, label)

		[proposal] = self.pairing_of(line)["proposals"]
		self.assertEqual(proposal["documents"][0]["name"], invoice.name)
		self.assertEqual(proposal["level"], "high", "Globex's refunds must not halve Acme's history")

	def test_a_card_batch_is_proposed_as_one_settlement_less_its_fee(self):
		receipts = [self.create_receipt(amount, f"TPE-{amount}") for amount in (130, 150, 120)]
		line = self.create_line(388, "REMISE CB 0000123")

		settlements = [p for p in self.pairing_of(line)["proposals"] if p.get("settlement")]

		self.assertEqual(len(settlements), 1)
		self.assertEqual(
			{d["name"] for d in settlements[0]["documents"]}, {receipt.name for receipt in receipts}
		)
		self.assertEqual(settlements[0]["settlement"]["fee"], 12)
		self.assertEqual(settlements[0]["level"], "low", "a fee-deducted batch is never confident")

	def test_a_transfer_naming_its_payer_is_no_settlement_of_other_payers(self):
		globex = self.get_customer("Globex Leasing", contact=("Jane", "Roe"))
		for amount in (60.5, 60.5, 968, 968):
			self.create_receipt(amount, f"GLX-{amount}", customer=globex)
		acme_invoice = self.create_invoice(308.55)
		line = self.create_line(2057, "VERSEMENT INSTANTANE DE ACME RENTALS")

		proposals = self.pairing_of(line)["proposals"]

		self.assertEqual([p for p in proposals if p.get("settlement")], [], "Globex's receipts only add up")
		self.assertEqual(proposals[0]["documents"][0]["name"], acme_invoice.name)

	def test_a_refused_pairing_leaves_the_others_reconciled(self):
		invoice = self.create_invoice(321.09)
		paid_line = self.create_line(321.09, f"VIR JOHN DOE {invoice.name}")
		late_line = self.create_line(321.09, f"VIR JOHN DOE {invoice.name} BIS")
		documents = [{"doctype": "Sales Invoice", "name": invoice.name}]

		with self.set_user(ACCOUNTANT):
			results = reconcile_pairings(
				[
					{"bank_transaction": paid_line.name, "documents": documents},
					{"bank_transaction": late_line.name, "documents": documents},
				]
			)

		self.assertIsNone(results[0]["error"])
		self.assertIn("no longer open", results[1]["error"])
		self.assertEqual(frappe.db.get_value("Bank Transaction", paid_line.name, "unallocated_amount"), 0)
		self.assertEqual(
			frappe.db.get_value("Bank Transaction", late_line.name, "unallocated_amount"), 321.09
		)

	def test_a_line_the_bank_only_announced_is_neither_listed_nor_reconciled(self):
		invoice = self.create_invoice(654.32)
		pending = self.create_line(654.32, f"VIR JOHN DOE {invoice.name}", status=PENDING_STATUS)
		documents = [{"doctype": "Sales Invoice", "name": invoice.name}]

		self.assertNotIn(pending.name, [p["line"]["name"] for p in self.get_pairings()["pairings"]])
		with self.set_user(ACCOUNTANT):
			found = get_lines_for_document("Sales Invoice", invoice.name)["lines"]
			[result] = reconcile_pairings([{"bank_transaction": pending.name, "documents": documents}])

		self.assertNotIn(pending.name, [match["line"]["name"] for match in found])
		self.assertIn("only announced", result["error"])
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 654.32)

	def test_the_hourly_job_reconciles_a_line_naming_its_invoice_once_enabled(self):
		invoice = self.create_invoice(432.1)
		line = self.create_line(432.1, f"VIR SEPA RECU /DE JOHN DOE /MOTIF {invoice.name}")

		self.run_hourly_job()
		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 432.1, "off by default")

		with self.set_user(ACCOUNTANT):
			self.assertTrue(get_auto_reconciliation()["can_change"])
			set_auto_reconciliation(True)
		self.run_hourly_job()

		self.assertEqual(frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount"), 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 0)

	def test_a_line_the_hourly_job_fails_on_is_logged_and_the_others_still_reconcile(self):
		failing, working = (self.create_invoice(amount) for amount in (111.11, 222.22))
		failing_line = self.create_line(111.11, f"VIR JOHN DOE {failing.name}")
		working_line = self.create_line(222.22, f"VIR JOHN DOE {working.name}")
		frappe.db.set_single_value("Accounts Settings", SETTING, 1)
		started = now()

		def crash_on_failing_line(rows):
			if frappe.parse_json(rows)[0]["name"] == failing_line.name:
				raise RuntimeError("Simulated crash")
			return auto_bank_reconciliation(rows)

		with patch("pitstop.auto_reconciliation.auto_bank_reconciliation", side_effect=crash_on_failing_line):
			self.run_hourly_job()

		self.assertEqual(frappe.db.get_value("Bank Transaction", failing_line.name, "unallocated_amount"), 111.11)
		self.assertEqual(frappe.db.get_value("Bank Transaction", working_line.name, "unallocated_amount"), 0)
		# Error Log may live outside the primary database, which frappe.db cannot see, and its rows outlive the
		# test's rollback while line names are reused, hence frappe.get_all and the creation filter
		self.assertTrue(
			frappe.get_all(
				"Error Log", filters={"reference_name": failing_line.name, "creation": (">=", started)}, limit=1
			)
		)

	def test_a_label_always_booked_on_one_account_is_offered_as_a_rule(self):
		account = self.expense_accounts()[0]
		line = self.book_water_bills(account)

		[offer] = self.get_pairings()["rule_offers"]
		self.assertEqual((offer["account"], offer["booked"], offer["lines"]), (account, 2, [line.name]))
		with self.set_user(ACCOUNTANT):
			rule = accept_rule_offer(self.bank_account, offer["key"], offer["transaction_type"])

		self.assertEqual(self.rule_of(line), rule)
		self.assertEqual(self.get_pairings()["rule_offers"], [], "an accepted offer is not made again")

	def test_a_label_always_paid_by_one_party_is_offered_as_a_payment_rule_that_yields_to_its_invoices(self):
		label = "VIR SEPA RECU /DE HOLDING FICTIVE /MOTIF ABONNEMENT {}"
		for month in ("JUILLET", "AOUT"):
			line = self.create_line(845.5, label.format(month))
			with self.set_user(ACCOUNTANT):
				create_bulk_payment_entry_and_reconcile([line.name], "Customer", self.customer, "Debtors - _TC")
		line = self.create_line(845.5, label.format("SEPTEMBRE"))

		[offer] = self.get_pairings()["rule_offers"]
		self.assertEqual(
			(offer["classify_as"], offer["party"], offer["account"]),
			("Payment Entry", self.customer, "Debtors - _TC"),
		)
		with self.set_user(ACCOUNTANT):
			rule = accept_rule_offer(self.bank_account, offer["key"], offer["transaction_type"])
		self.assertEqual(self.rule_proposal_of(line)["level"], "high")

		self.create_invoice(900)
		proposal = self.rule_proposal_of(line)
		self.assertEqual((proposal["rule"]["name"], proposal["level"]), (rule, "low"), "its party's invoice comes first")

	def test_a_label_that_paid_invoices_gets_no_payment_rule(self):
		label = "VIR SEPA RECU /DE HOLDING FICTIVE /MOTIF ABONNEMENT {}"
		for month in ("JUILLET", "AOUT"):
			documents = [{"doctype": "Sales Invoice", "name": self.create_invoice(845.5).name}]
			line = self.create_line(845.5, label.format(month))
			with self.set_user(ACCOUNTANT):
				reconcile_pairings([{"bank_transaction": line.name, "documents": documents}])
		self.create_line(845.5, label.format("SEPTEMBRE"))

		self.assertEqual(self.get_pairings()["rule_offers"], [], "the scorer finds its next invoice without a rule")

	def test_a_declined_rule_offer_books_nothing_and_never_comes_back(self):
		line = self.book_water_bills(self.expense_accounts()[0])

		[offer] = self.get_pairings()["rule_offers"]
		with self.set_user(ACCOUNTANT):
			decline_rule_offer(self.bank_account, offer["key"], offer["transaction_type"])

		self.assertEqual(self.get_pairings()["rule_offers"], [])
		self.assertIsNone(self.rule_of(line))

	def test_a_rule_the_forecast_only_proposed_books_nothing_until_accepted(self):
		booked_on, guessed = self.expense_accounts()
		line = self.book_water_bills(booked_on)
		proposed = frappe.get_doc(
			{
				"doctype": "Bank Transaction Rule",
				"rule_name": "Recurring: EAU FICTIVE CONTRAT",
				"company": COMPANY,
				"transaction_type": "Withdrawal",
				"classify_as": "Bank Entry",
				"bank_entry_type": "Single Account",
				"account": guessed,
				"description_rules": [{"check": "Contains", "value": "eau fictive"}],
				"proposal_status": "Proposed",
				"detected_from_description": "EAU FICTIVE CONTRAT",
			}
		).insert()

		self.assertIsNone(self.rule_of(line))
		[offer] = self.get_pairings()["rule_offers"]
		with self.set_user(ACCOUNTANT):
			rule = accept_rule_offer(self.bank_account, offer["key"], offer["transaction_type"])

		self.assertEqual(rule, proposed.name, "the forecast's proposal carries the answer")
		self.assertEqual(
			frappe.db.get_value("Bank Transaction Rule", rule, ["proposal_status", "account"]),
			("Accepted", booked_on),
		)
		self.assertEqual(self.rule_of(line), rule)

	def get_supplier(self, supplier_name):
		if not frappe.db.exists("Supplier", supplier_name):
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": supplier_name,
					"supplier_group": "_Test Supplier Group",
				}
			).insert()
		return frappe.db.get_value("Supplier", {"supplier_name": supplier_name})

	def create_vat_template(self, doctype):
		tax = {
			"charge_type": "On Net Total",
			"account_head": "_Test Account VAT - _TC",
			"cost_center": "_Test Cost Center - _TC",
			"description": "VAT 20%",
			"rate": 20,
		}
		return (
			frappe.get_doc(
				{"doctype": doctype, "title": "Fictive VAT 20%", "company": COMPANY, "taxes": [tax]}
			)
			.insert()
			.name
		)

	def invoice_values(self, party, rate, **values):
		return {
			"party": party,
			"items": [{"item_code": "_Test Non Stock Item", "qty": 1, "rate": rate}],
			**values,
		}

	def unallocated(self, line):
		return frappe.db.get_value("Bank Transaction", line.name, "unallocated_amount")

	def test_a_purchase_invoice_created_from_a_line_is_paid_to_the_cent_taxes_included(self):
		# 99.99 is the total of no rate without tax rounded to the cent: 83.32 gives 99.98, 83.33 gives 100.00
		line = self.create_line(-99.99, "CB FICTIVE STATIONERY")
		values = self.invoice_values(
			self.get_supplier("Fictive Stationery"),
			99.99,
			bill_no="FS-0042",
			taxes_and_charges=self.create_vat_template("Purchase Taxes and Charges Template"),
		)
		with self.set_user(ACCOUNTANT):
			preview = preview_invoice(line.name, "Purchase Invoice", values)
			result = create_document(line.name, "Purchase Invoice", values)

		invoice = frappe.get_doc("Purchase Invoice", result["document"]["name"])
		self.assertEqual((preview["grand_total"], invoice.grand_total), (99.99, 99.99))
		self.assertAlmostEqual(preview["taxes"][0]["amount"], 16.66, delta=0.01)
		self.assertEqual((invoice.docstatus, invoice.outstanding_amount, invoice.bill_no), (1, 0, "FS-0042"))
		self.assertEqual(invoice.posting_date, PAYMENT_DATE)
		self.assertEqual(self.unallocated(line), 0)
		self.assertFalse(result["is_open"])

		with self.set_user(ACCOUNTANT):
			[undone] = undo_pairings([result])
		self.assertIsNone(undone["error"])
		self.assertEqual(self.unallocated(line), 99.99)
		invoice.reload()
		self.assertEqual(
			(invoice.docstatus, invoice.outstanding_amount), (1, 99.99), "the invoice stays, open again"
		)

	def test_a_sales_invoice_worth_less_than_its_line_leaves_the_rest_to_book(self):
		line = self.create_line(1000, "VIR SEPA RECU /DE JOHN DOE")
		with self.set_user(ACCOUNTANT):
			result = create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 600))
			self.assertTrue(result["is_open"])
			self.assertEqual(self.unallocated(line), 400)

			payment = create_document(
				line.name, "Payment Entry", {"party_type": "Customer", "party": self.customer}
			)

		self.assertEqual(
			frappe.db.get_value("Sales Invoice", result["document"]["name"], "outstanding_amount"), 0
		)
		self.assertEqual(
			frappe.db.get_value("Payment Entry", payment["document"]["name"], "paid_amount"), 400
		)
		self.assertEqual(self.unallocated(line), 0)
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "already reconciled"):
			create_document(line.name, "Payment Entry", {"party_type": "Customer", "party": self.customer})

	def test_a_sales_invoice_worth_more_than_its_line_stays_open_for_the_difference(self):
		line = self.create_line(300, "VIR SEPA RECU /DE JOHN DOE ACOMPTE")
		with self.set_user(ACCOUNTANT):
			result = create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 500))

		self.assertEqual(self.unallocated(line), 0)
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", result["document"]["name"], "outstanding_amount"), 200
		)

	def test_an_invoice_created_without_tax_ignores_the_default_template(self):
		template = self.create_vat_template("Purchase Taxes and Charges Template")
		frappe.db.set_value("Purchase Taxes and Charges Template", template, "is_default", 1)
		line = self.create_line(-120, "CB FICTIVE INSURANCE")
		supplier = self.get_supplier("Fictive Insurance")
		with self.set_user(ACCOUNTANT):
			default = preview_invoice(line.name, "Purchase Invoice", self.invoice_values(supplier, 120))
			result = create_document(
				line.name, "Purchase Invoice", self.invoice_values(supplier, 120, taxes_and_charges="")
			)

		self.assertEqual((default["taxes_and_charges"], default["taxes"][0]["amount"]), (template, 20))
		invoice = frappe.get_doc("Purchase Invoice", result["document"]["name"])
		self.assertEqual((invoice.taxes, invoice.net_total, invoice.taxes_and_charges or ""), ([], 120, ""))

	def test_an_invoice_is_only_created_for_money_moving_its_way(self):
		line = self.create_line(-50, "VIR SEPA EMIS FICTIVE")
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "paid by money in"):
			create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 50))

	def test_a_payment_and_a_bank_entry_created_from_lines_are_cancelled_by_an_undo(self):
		supplier = self.get_supplier("Fictive Stationery")
		cases = [
			(-75.5, "Payment Entry", {"party_type": "Supplier", "party": supplier}),
			(-12.3, "Journal Entry", {"account": self.expense_accounts()[0]}),
			(45.6, "Journal Entry", {"account": self.expense_accounts()[0]}),
		]
		for amount, doctype, values in cases:
			with self.subTest(doctype=doctype, amount=amount):
				line = self.create_line(amount, f"FICTIVE LINE {amount}")
				with self.set_user(ACCOUNTANT):
					result = create_document(line.name, doctype, values)
				self.assertEqual(result["created"], [result["document"]])
				self.assertEqual(self.unallocated(line), 0)
				bank_side = frappe.get_all(
					"GL Entry",
					filters={"voucher_no": result["document"]["name"], "account": "_Test Bank - _TC"},
					fields=["debit", "credit", "posting_date"],
				)
				self.assertEqual(
					bank_side,
					[{"debit": max(amount, 0), "credit": max(-amount, 0), "posting_date": PAYMENT_DATE}],
				)

				with self.set_user(ACCOUNTANT):
					undo_pairings([result])
				self.assertEqual(self.unallocated(line), abs(amount))
				self.assertEqual(frappe.db.get_value(doctype, result["document"]["name"], "docstatus"), 2)

	def test_a_line_with_a_negative_amount_is_left_to_the_full_form(self):
		deposit, withdrawal = self.create_line(50, "FICTIVE REVERSAL"), self.create_line(-50, "FICTIVE REVERSAL")
		frappe.db.set_value("Bank Transaction", deposit.name, {"credit": -50, "deposit": -50})
		frappe.db.set_value("Bank Transaction", withdrawal.name, {"debit": -50, "withdrawal": -50})
		supplier = self.get_supplier("Fictive Stationery")
		cases = {
			"Purchase Invoice": self.invoice_values(supplier, 50),
			"Payment Entry": {"party_type": "Supplier", "party": supplier},
			"Journal Entry": {"account": self.expense_accounts()[0]},
		}
		for line in (deposit, withdrawal):
			for doctype, values in cases.items():
				with (
					self.subTest(doctype=doctype, withdrawal=line == withdrawal),
					self.set_user(ACCOUNTANT),
					self.assertRaisesRegex(frappe.ValidationError, "negative amount"),
				):
					create_document(line.name, doctype, values)

	def test_a_bank_entry_across_currencies_is_left_to_the_full_form(self):
		line = self.create_line(-20, "FICTIVE FEES IN DOLLARS")
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "exchange rate"):
			create_document(line.name, "Journal Entry", {"account": "_Test Bank USD - _TC"})

	def test_a_user_who_cannot_create_a_document_creates_none_from_a_line(self):
		line = self.create_line(80, "VIR SEPA RECU /DE JOHN DOE")
		reader = "pitstop-reader@example.com"
		if not frappe.db.exists("Role", "Pitstop Reader"):
			frappe.get_doc({"doctype": "Role", "role_name": "Pitstop Reader"}).insert()
		# Everything it takes but the right to create the documents
		for doctype, ptype in (("Bank Transaction", "write"), ("Customer", "read"), ("Account", "read")):
			add_permission(doctype, "Pitstop Reader")
			update_permission_property(doctype, "Pitstop Reader", 0, ptype, 1)
		if not frappe.db.exists("User", reader):
			frappe.get_doc({"doctype": "User", "email": reader, "first_name": "Reader"}).insert().add_roles(
				"Pitstop Reader"
			)
		cases = {
			"Sales Invoice": self.invoice_values(self.customer, 80),
			"Payment Entry": {"party_type": "Customer", "party": self.customer},
			"Journal Entry": {"account": self.expense_accounts()[0]},
		}
		for doctype, values in cases.items():
			with self.subTest(doctype=doctype), self.set_user(reader):
				self.assertTrue(frappe.has_permission("Bank Transaction", "write", doc=line.name))
				with self.assertRaises(frappe.PermissionError):
					create_document(line.name, doctype, values)
		self.assertEqual(self.unallocated(line), 80)

	def test_undoing_a_document_leaves_the_others_of_its_line_reconciled(self):
		for undone_first in ("invoice", "payment"):
			with self.subTest(undone_first=undone_first), self.set_user(ACCOUNTANT):
				line = self.create_line(1000, f"VIR SEPA RECU /DE JOHN DOE {undone_first}")
				results = {
					"invoice": create_document(
						line.name, "Sales Invoice", self.invoice_values(self.customer, 600)
					),
					"payment": create_document(
						line.name, "Payment Entry", {"party_type": "Customer", "party": self.customer}
					),
				}
				undo_pairings([results[undone_first]])

				self.assertEqual(self.unallocated(line), 600 if undone_first == "invoice" else 400)
				[kept] = [result for name, result in results.items() if name != undone_first]
				[voucher] = kept["created"]
				self.assertEqual(frappe.db.get_value(voucher["doctype"], voucher["name"], "docstatus"), 1)

	def test_undoing_a_document_leaves_no_open_amount_on_the_journal_entry_kept(self):
		line = self.create_line(1000, "VIR SEPA RECU /DE JOHN DOE")
		with self.set_user(ACCOUNTANT):
			undone = create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 600))
			kept = create_document(line.name, "Journal Entry", {"account": self.expense_accounts()[0]})
			bank_row = {"parent": kept["document"]["name"], "account": "_Test Bank - _TC"}
			before = frappe.db.get_value("Journal Entry Account", bank_row, "unreconciled_amount")
			self.assertIsNone(undo_pairings([undone])[0]["error"])

		self.assertEqual(self.unallocated(line), 600)
		self.assertEqual(before, 0)
		self.assertEqual(frappe.db.get_value("Journal Entry Account", bank_row, "unreconciled_amount"), 0)

	def test_undoing_a_validation_unlinks_only_the_documents_it_linked(self):
		line = self.create_line(1000, "VIR SEPA RECU /DE JOHN DOE")
		existing = self.create_line(400, "VIR SEPA RECU /DE JOHN DOE 400")
		values = {"party_type": "Customer", "party": self.customer}
		with self.set_user(ACCOUNTANT):
			kept = create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 600))
			paid = create_document(existing.name, "Payment Entry", values)
			payment = paid["document"]
			undo_pairings([{**paid, "created": []}])
			[result] = reconcile_pairings([{"bank_transaction": line.name, "documents": [payment]}])
			self.assertEqual((result["linked"], result["created"], self.unallocated(line)), ([payment], [], 0))

			[undone] = undo_pairings([result])
			self.assertIsNone(undone["error"])
			self.assertEqual(self.unallocated(line), 400)
			self.assertEqual(
				frappe.db.get_value("Payment Entry", payment["name"], ["docstatus", "clearance_date"]), (1, None)
			)

			[again] = undo_pairings([result])
			self.assertIn("nothing was undone", again["error"])
			self.assertIsNone(undo_pairings([kept])[0]["error"])
		self.assertEqual(self.unallocated(line), 1000)

	def test_undoing_a_paid_invoice_leaves_no_clearance_date_on_it(self):
		invoice = frappe.copy_doc(self.create_invoice(321))
		invoice.update({"is_pos": 1, "set_posting_time": 1, "posting_date": PAYMENT_DATE})
		invoice.append(
			"payments", {"mode_of_payment": "Wire Transfer", "account": "_Test Bank - _TC", "amount": 321}
		)
		invoice.insert()
		invoice.reload()
		invoice.submit()
		line = self.create_line(321, "CARD TERMINAL")
		documents = [{"doctype": "Sales Invoice", "name": invoice.name}]
		with self.set_user(ACCOUNTANT):
			[result] = reconcile_pairings([{"bank_transaction": line.name, "documents": documents}])
			self.assertEqual(result["linked"], documents)
			self.assertTrue(frappe.db.get_value("Sales Invoice", invoice.name, "clearance_date"))
			self.assertIsNone(undo_pairings([result])[0]["error"])

		self.assertIsNone(frappe.db.get_value("Sales Invoice", invoice.name, "clearance_date"))
		self.assertIsNone(
			frappe.db.get_value("Sales Invoice Payment", {"parent": invoice.name}, "clearance_date")
		)

	def test_an_error_after_the_payment_leaves_no_invoice_behind(self):
		line = self.create_line(150, "VIR SEPA RECU /DE JOHN DOE")
		invoices = frappe.db.count("Sales Invoice")

		def commit_then_fail(*args):
			# As erpnext does outside tests
			frappe.db.commit()
			frappe.throw("The line changed meanwhile")

		frappe.db.savepoint("before_creation")
		with patch("pitstop.creation.reconcile", commit_then_fail), self.assertRaises(frappe.ValidationError):
			create_document(line.name, "Sales Invoice", self.invoice_values(self.customer, 150))
		# Fails if a commit released the savepoint
		frappe.db.rollback(save_point="before_creation")
		self.assertEqual(frappe.db.count("Sales Invoice"), invoices)

	def test_an_invoice_on_an_account_of_another_currency_is_left_to_the_full_form(self):
		line = self.create_line(100, "FICTIVE TRANSFER IN DOLLARS")
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "exchange rate"):
			preview_invoice(line.name, "Sales Invoice", self.invoice_values("_Test Customer USD", 100))
		payment = {"party_type": "Customer", "party": "_Test Customer USD"}
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "exchange rate"):
			create_document(line.name, "Payment Entry", payment)

	def test_prices_with_taxes_included_stay_out_of_the_price_list(self):
		line = self.create_line(-30, "CB FICTIVE STATIONERY")
		supplier = self.get_supplier("Fictive Priced Stationery")
		currency = frappe.db.get_value("Bank Transaction", line.name, "currency")
		price_list = {"price_list_name": "Fictive Buying", "currency": currency, "enabled": 1, "buying": 1}
		frappe.get_doc({"doctype": "Price List", **price_list}).insert()
		frappe.db.set_default("buying_price_list", "Fictive Buying")
		self.addCleanup(frappe.clear_cache)
		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		values = self.invoice_values(supplier, 30)

		def get_prices():
			return frappe.get_all("Item Price", {"price_list": "Fictive Buying"}, pluck="price_list_rate")

		build_invoice(get_line(line.name, "read"), "Purchase Invoice", values)
		self.assertEqual(get_prices(), [30], "erpnext adds the price")
		frappe.db.delete("Item Price", {"price_list": "Fictive Buying"})
		preview_invoice(line.name, "Purchase Invoice", values)
		self.assertEqual(get_prices(), [])

		frappe.db.set_single_value("Stock Settings", "update_existing_price_list_rate", 1)
		frappe.clear_document_cache("Stock Settings", "Stock Settings")
		price = {"item_code": "_Test Non Stock Item", "price_list": "Fictive Buying", "price_list_rate": 25}
		frappe.get_doc({"doctype": "Item Price", **price}).insert()
		create_document(line.name, "Purchase Invoice", values)
		self.assertEqual(get_prices(), [25])

	def test_a_free_item_stays_free(self):
		line = self.create_line(-30, "CB FICTIVE STATIONERY")
		values = self.invoice_values(self.get_supplier("Fictive Stationery"), 30, taxes_and_charges="")
		values["items"].append({"item_code": "_Test Item", "qty": 1, "rate": 0})
		price = {"item_code": "_Test Item", "price_list": "Standard Buying", "price_list_rate": 50}
		frappe.get_doc({"doctype": "Item Price", "buying": 1, **price}).insert()
		with self.set_user(ACCOUNTANT):
			self.assertEqual(preview_invoice(line.name, "Purchase Invoice", values)["grand_total"], 30)
			result = create_document(line.name, "Purchase Invoice", values)
		self.assertEqual(
			frappe.db.get_value("Purchase Invoice", result["document"]["name"], "grand_total"), 30
		)

	def test_a_reverse_charge_adds_up_to_the_total(self):
		line = self.create_line(-100, "FICTIVE CLOUD")
		template = frappe.get_doc(
			"Purchase Taxes and Charges Template",
			self.create_vat_template("Purchase Taxes and Charges Template"),
		)
		deducted = template.append("taxes", frappe.copy_doc(template.taxes[0]).as_dict())
		deducted.update({"add_deduct_tax": "Deduct", "name": None})
		template.save()
		values = self.invoice_values(self.get_supplier("Fictive Cloud"), 100, taxes_and_charges=template.name)
		with self.set_user(ACCOUNTANT):
			preview = preview_invoice(line.name, "Purchase Invoice", values)
		self.assertEqual(sum(tax["amount"] for tax in preview["taxes"]), 0)
		self.assertEqual(preview["grand_total"], 100)

	def test_payment_terms_allocated_by_term_are_left_to_the_full_form(self):
		supplier = self.get_supplier("Fictive Instalments")
		term = {"due_date_based_on": "Day(s) after invoice date", "invoice_portion": 100, "credit_days": 30}
		terms = frappe.get_doc(
			{
				"doctype": "Payment Terms Template",
				"template_name": "Fictive by term",
				"allocate_payment_based_on_payment_terms": 1,
				"terms": [{**term, "payment_term": self.get_payment_term()}],
			}
		).insert()
		frappe.db.set_value("Supplier", supplier, "payment_terms", terms.name)
		frappe.clear_document_cache("Supplier", supplier)
		line = self.create_line(-100, "FICTIVE INSTALMENTS")
		with self.set_user(ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "by term"):
			preview_invoice(line.name, "Purchase Invoice", self.invoice_values(supplier, 100))

	def get_payment_term(self):
		return (
			frappe.get_doc({"doctype": "Payment Term", "payment_term_name": "Fictive 30 days"}).insert().name
		)
