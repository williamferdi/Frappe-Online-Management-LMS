"""Where the payment gateway returns the payer after checkout.

URL: /fee-paid?invoice=FEE-2026-00001  (or ?application=APP-2026-00001)

Two kinds of payer land here:
* an applicant paying the application fee -- a guest, shown their
  application's state;
* a signed-in student paying one of their invoices -- shown that invoice.

The redirect itself proves nothing: Jodo's carries no signature at all, and
anyone can type this address. So for a Jodo invoice the page asks Jodo about
the order with our own key and records the payment only if Jodo says it is
paid (`jodo.sync_invoice`). For Razorpay the webhook records it, and this page
only reports. Either way the page says "confirming" rather than claiming a
success it has not seen.

When checkout does not complete, Jodo still sends the payer here, adding
`status=error&message=...` (an expired page gives "...ORDER_EXPIRED"). Those
words are as unsigned as the rest of the address, so they only choose which
explanation to show, never what is recorded, and the message itself is never
echoed back onto the page.

Frappe maps `-` to `_` when resolving a page controller, so fee-paid.html is
served by fee_paid.py -- see www/test_www_pages.py.
"""

import frappe
from frappe.utils import flt

no_cache = 1

SETTLED = ("Paid", "Waived", "Cancelled")

# What the gateway puts in ?status= when checkout did not complete.
FAILED = ("error", "failed", "failure", "cancelled", "canceled")

# Codes we can explain. Anything else gets the general wording.
REASONS = {
	"ORDER_EXPIRED": "the payment page had expired",
}


def get_context(context):
	context.no_cache = 1

	application = frappe.form_dict.get("application")
	invoice = frappe.form_dict.get("invoice")

	if invoice and frappe.db.exists("Fee Invoice", invoice):
		_confirm_with_gateway(invoice)
		if not application:
			application = frappe.db.get_value("Fee Invoice", invoice, "admission_application")

	_attempt(context)

	context.application = application
	context.found = bool(application and frappe.db.exists("Admission Application", application))

	if not context.found:
		_student_invoice(context, invoice)
		return context

	from sibbcs.admissions.public_form import payment_status

	context.update(payment_status(application))
	return context


def _attempt(context):
	"""Did the gateway send the payer back from a checkout that failed?"""
	status = (frappe.form_dict.get("status") or "").strip().lower()
	context.attempt_failed = status in FAILED
	context.failure_reason = None
	if context.attempt_failed:
		message = (frappe.form_dict.get("message") or "").upper()
		for code, words in REASONS.items():
			if code in message:
				context.failure_reason = words
				break


def _confirm_with_gateway(invoice):
	"""Ask Jodo whether this invoice's order is paid, and record it if so."""
	from sibbcs.finance import jodo

	result = jodo.sync_invoice(invoice)
	if result.get("status") == "recorded":
		# Frappe rolls back whatever a GET request wrote unless told otherwise.
		# This page is the entry point here, so it is the one to say so.
		frappe.local.flags.commit = True


def _student_invoice(context, invoice):
	"""A student's own invoice, shown only to that student.

	Invoice numbers run in sequence, so anybody else -- a guest, another
	student -- gets the same neutral page whether or not the invoice exists.
	"""
	context.invoice = None
	if not invoice or frappe.session.user == "Guest":
		return

	row = frappe.db.get_value(
		"Fee Invoice",
		invoice,
		["name", "student", "fee_type", "status", "outstanding_amount", "net_amount"],
		as_dict=True,
	)
	if not row or not row.student:
		return
	if frappe.db.get_value("Student", row.student, "user") != frappe.session.user:
		return

	context.invoice = row.name
	context.fee_type = row.fee_type
	context.invoice_status = row.status
	context.invoice_paid = row.status in SETTLED or flt(row.outstanding_amount) <= 0
	context.outstanding = flt(row.outstanding_amount, 2)
