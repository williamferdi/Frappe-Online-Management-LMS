"""Jodo Pay checkout orders, return-page check, reconcile sweep and webhook.

One Jodo *order* per Fee Invoice: the student presses Pay, we ask Jodo for an
order for exactly what is outstanding, and send the browser to the
`redirect_url` Jodo gives back. API reference: https://docs.jodo.in/pay/

Credentials and the environment live in site config, never in the repo:

    bench --site online.sibbc.org set-config jodo_environment uat     # or production
    bench --site online.sibbc.org set-config jodo_api_key     xxx
    bench --site online.sibbc.org set-config jodo_api_secret  xxx
    bench --site online.sibbc.org set-config jodo_webhook_secret xxx  # optional
    bench --site online.sibbc.org set-config payment_provider jodo

`jodo_environment` has no default on purpose. Defaulting to production would
send a site that was only half set up to the live gateway; defaulting to UAT
would leave a live site quietly taking test payments.

How a payment is confirmed -- and why nothing Jodo *sends* us is believed:
* Jodo's redirect back to `/fee-paid` carries no signature, so it proves
  nothing. The return page asks Jodo for the order with our own key
  (`GET /pay/orders/<id>`) and records the payment only if Jodo says `paid`.
* The webhook is a nudge, not a source of truth. Its HMAC is checked when a
  secret is configured, but even a correctly signed body is only used for its
  `order_id`; the order itself is fetched from Jodo again before anything is
  written. A forged or replayed webhook can therefore do no more than make us
  look up an order.
* A sweep (`reconcile_open_orders`, every 15 minutes) does the same lookup for
  every invoice with an open Jodo order, so a student who closes the tab before
  the redirect, or a webhook that never arrives, still ends up recorded.

Recording is idempotent on Jodo's transaction id and serialised on the invoice
row, because the return page, the webhook and the sweep can all see the same
payment within the same second.

Amounts: Jodo's documents never state the unit. Every example is a plain
rupee figure (1000, 10000.0) and the student-fee API says "amount in INR", so
amounts go out and come back in rupees -- unlike Razorpay's paise. Confirm on
the first UAT payment that a ₹350 order shows ₹350 on Jodo's page.
"""

import hashlib
import hmac
import json

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from sibbcs.finance.gateway import public_url as gateway_public_url

PROVIDER_NAME = "Jodo"
TIMEOUT = 30

BASE_URLS = {
	"uat": "https://ext.devtest1.jodopay.com",
	"production": "https://ext.jodo.in",
}

ORDERS_PATH = "/api/v1/integrations/pay/orders"
WEBHOOKS_PATH = "/api/v1/integrations/erp/webhooks"

# What the order's single line is called. Jodo may want one of the institute's
# configured fee components here (GET /erp/fee-components); until it says so,
# the generic name from its own example is used. Overridable per site.
DEFAULT_COMPONENT = "Payable Amount"

# The only two order states Jodo documents.
PAID = "paid"

# Webhooks we act on. Each only triggers a fresh lookup of the order.
HANDLED_EVENTS = ("order.payment.debited", "order.payment.settled")

# An invoice in one of these has nothing left to collect.
SETTLED = ("Paid", "Waived", "Cancelled")

# How long a checkout link we made is handed out again. Jodo expires its
# payment pages but its order API does not say when: an expired order still
# reads "unpaid", with no creation or expiry time. On 22 Dec 2026 a 20-hour-old
# order was reused and the payer landed on ORDER_EXPIRED. So the link is reused
# only while we know it is young -- long enough to absorb a double click or a
# trip back to the Fees page -- and otherwise a fresh order is made. Overridable
# per site with jodo_order_reuse_minutes.
REUSE_MINUTES = 10


class JodoError(Exception):
	"""Jodo refused or could not be reached. The message is safe to show staff."""


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


def _conf():
	env = (frappe.conf.get("jodo_environment") or "").strip().lower()
	return {
		"environment": env,
		"base_url": BASE_URLS.get(env),
		"key": frappe.conf.get("jodo_api_key"),
		"secret": frappe.conf.get("jodo_api_secret"),
	}


def is_configured():
	conf = _conf()
	return bool(conf["base_url"] and conf["key"] and conf["secret"])


def environment():
	"""'uat', 'production', or '' -- for the Desk status report."""
	return _conf()["environment"] if is_configured() else ""


def _require():
	conf = _conf()
	if not (conf["base_url"] and conf["key"] and conf["secret"]):
		frappe.throw(
			_(
				"Jodo is not configured. Set jodo_environment (uat or production), "
				"jodo_api_key and jodo_api_secret in site config."
			),
			title=_("Jodo Not Configured"),
		)
	return conf


def _request(method, path, body=None):
	"""One call to Jodo. Returns the `data` member, or raises JodoError."""
	import requests

	conf = _require()
	try:
		response = requests.request(
			method,
			conf["base_url"] + path,
			json=body,
			auth=(conf["key"], conf["secret"]),
			headers={"Accept": "application/json"},
			timeout=TIMEOUT,
		)
	except requests.RequestException as e:
		raise JodoError(_("Jodo could not be reached: {0}").format(e)) from e

	try:
		payload = response.json()
	except ValueError:
		payload = {}

	if response.status_code >= 400 or payload.get("status") != "success":
		message = payload.get("message") or response.text[:300]
		errors = payload.get("errors")
		if errors:
			message += " " + "; ".join(
				f"{e.get('key')}: {e.get('message')}" for e in errors if isinstance(e, dict)
			)
		raise JodoError(
			_("Jodo answered {0}: {1} (request {2})").format(
				response.status_code, message, payload.get("request_id") or "-"
			)
		)

	return payload.get("data") or {}


# ---------------------------------------------------------------------------
# orders
# ---------------------------------------------------------------------------


def _phone(raw):
	"""Ten digits, as an Indian mobile is written; '' if there is no usable number."""
	digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
	if len(digits) == 12 and digits.startswith("91"):
		digits = digits[2:]
	elif len(digits) == 11 and digits.startswith("0"):
		digits = digits[1:]
	return digits if len(digits) == 10 else ""


def _payer(invoice):
	"""Name, phone and email for the order -- the student's, or the applicant's.

	An application fee is owed before a Student exists, so its payer is read
	from the Admission Application instead.
	"""
	if invoice.student:
		row = frappe.db.get_value(
			"Student", invoice.student, ["full_name", "email", "mobile"], as_dict=True
		)
	elif invoice.get("admission_application"):
		row = frappe.db.get_value(
			"Admission Application",
			invoice.admission_application,
			["full_name", "email", "mobile"],
			as_dict=True,
		)
	else:
		row = None

	row = row or frappe._dict()
	payer = {
		"name": (row.full_name or "").strip(),
		"email": (row.email or "").strip(),
		"phone": _phone(row.mobile),
	}

	# Jodo refuses an order without all three. Say which is missing, in words
	# the office can act on, rather than passing Jodo's validation error along.
	missing = [label for key, label in
	           (("name", _("name")), ("email", _("email")), ("phone", _("10-digit mobile number")))
	           if not payer[key]]
	if missing:
		frappe.throw(
			_("Online payment needs the payer's {0} on record for {1}. Please ask the "
			  "office to add it.").format(", ".join(missing), invoice.name),
			title=_("Details Missing"),
		)
	return payer


def _notes(order):
	"""Jodo's notes list ([{key, value}]) as a dict."""
	out = {}
	for note in order.get("notes") or []:
		if isinstance(note, dict) and note.get("key"):
			out[note["key"]] = note.get("value")
	return out


def _order_amount(order):
	return flt(sum(flt(line.get("amount")) for line in order.get("details") or []), 2)


def fetch_order(order_id):
	return _request("GET", f"{ORDERS_PATH}/{order_id}")


def _reuse_minutes():
	return cint(frappe.conf.get("jodo_order_reuse_minutes")) or REUSE_MINUTES


def _young_key(order_id):
	# Unprefixed: RedisWrapper.exists() adds the site prefix itself, while the
	# plain redis set() below needs it added by hand with make_key().
	return f"sibbcs:jodo-order-young:{order_id}"


def _mark_young(order_id):
	"""Note that this order was made just now. The key expires on its own.

	Redis SET/EXISTS, not cache.set_value/get_value: those go through
	frappe.local.cache, where an earlier miss is remembered as None for the
	rest of the request (see public_form._rate_limit).
	"""
	try:
		cache = frappe.cache()
		cache.set(cache.make_key(_young_key(order_id)), "1", ex=_reuse_minutes() * 60)
	except Exception:
		# Without the note the next Pay makes a new order -- the safe side.
		frappe.log_error(title="Jodo: could not note a new order in the cache")


def _is_young(order_id):
	if not order_id:
		return False
	try:
		return bool(frappe.cache().exists(_young_key(order_id)))
	except Exception:
		return False


def fresh_link(invoice):
	"""The stored Jodo checkout link if it is still young enough to work, else None.

	For pages that show a Pay button without asking Jodo first.
	"""
	if invoice.get("payment_provider") != PROVIDER_NAME:
		return invoice.get("payment_link")
	if invoice.get("payment_link") and _is_young(invoice.get("payment_reference")):
		return invoice.get("payment_link")
	return None


def create_payment_link(fee_invoice):
	"""A Jodo checkout URL for what is outstanding on this invoice.

	An open order is reused for a few minutes (REUSE_MINUTES) while it still
	asks for exactly what is owed, so a double click does not leave two live
	orders for one invoice. After that, or once the outstanding figure moves (a
	part-payment at the office, a scholarship), a fresh order is made: Jodo
	expires its pages without saying when, and an order's amount is fixed.
	"""
	invoice = frappe.get_doc("Fee Invoice", fee_invoice)

	if invoice.status in SETTLED:
		frappe.throw(
			_("{0} is {1}; no payment is needed.").format(invoice.name, invoice.status)
		)

	if (
		invoice.payment_provider == PROVIDER_NAME
		and invoice.payment_reference
		and invoice.payment_link
	):
		try:
			order = fetch_order(invoice.payment_reference)
		except JodoError:
			order = None

		if order and order.get("status") == PAID:
			# Paid, and we had not heard. Record it now rather than ask for
			# the same money twice.
			record_order(order)
			invoice.reload()
			if invoice.status in SETTLED or flt(invoice.outstanding_amount) <= 0:
				frappe.throw(
					_("{0} has already been paid. Thank you.").format(invoice.name),
					title=_("Already Paid"),
				)
		elif (
			order
			and _is_young(invoice.payment_reference)
			and _order_amount(order) == flt(invoice.outstanding_amount, 2)
		):
			return invoice.payment_link

	outstanding = flt(invoice.outstanding_amount, 2)
	if outstanding <= 0:
		frappe.throw(_("{0} has nothing outstanding.").format(invoice.name))

	payer = _payer(invoice)
	component = frappe.conf.get("jodo_component_type") or DEFAULT_COMPONENT

	body = {
		"name": payer["name"],
		"phone": payer["phone"],
		"email": payer["email"],
		"details": [{"component_type": component, "amount": outstanding}],
		# gateway.public_url, not get_url: the latter can carry the dev port
		# and would send the student somewhere unreachable after paying.
		"callback_url": gateway_public_url(f"/fee-paid?invoice={invoice.name}"),
		# Read back from Jodo when the payment is recorded: this is how an
		# order finds its invoice, whichever of the three paths sees it first.
		"notes": [
			{"key": "erp_reference_id", "value": invoice.name},
			{"key": "fee_invoice", "value": invoice.name},
			{"key": "fee_type", "value": invoice.fee_type or ""},
		],
		"identifier": invoice.student or invoice.get("admission_application") or invoice.name,
		"student_name": payer["name"],
		"new_admission": not invoice.student,
	}

	try:
		data = _request("POST", ORDERS_PATH, body)
	except JodoError as e:
		frappe.log_error(message=str(e), title=f"Jodo order failed for {invoice.name}")
		frappe.throw(str(e), title=_("Payment Link Failed"))

	if not (data.get("order_id") and data.get("redirect_url")):
		frappe.log_error(message=json.dumps(data)[:2000], title=f"Jodo order for {invoice.name} came back incomplete")
		frappe.throw(_("Jodo did not return a payment page. Please try again."), title=_("Payment Link Failed"))

	invoice.db_set(
		{
			"payment_link": data["redirect_url"],
			"payment_reference": data["order_id"],
			"payment_provider": PROVIDER_NAME,
		},
		update_modified=False,
	)
	_mark_young(data["order_id"])
	return data["redirect_url"]


# ---------------------------------------------------------------------------
# recording a payment
# ---------------------------------------------------------------------------


def record_order(order):
	"""Record a paid Jodo order against its Fee Invoice. Idempotent.

	`order` must have come from Jodo's own API (`fetch_order`), never from a
	request body: it is believed.
	"""
	order_id = order.get("id") or order.get("order_id")
	if order.get("status") != PAID:
		return {"status": "unpaid", "order": order_id}

	payment_id = order.get("transaction_id") or order_id
	if not payment_id:
		return {"status": "ignored", "reason": "no order or transaction id"}

	notes = _notes(order)
	invoice_name = notes.get("fee_invoice") or notes.get("erp_reference_id")
	if not invoice_name or not frappe.db.exists("Fee Invoice", invoice_name):
		frappe.log_error(
			message=json.dumps(order, default=str)[:2000],
			title=f"Jodo order {order_id} has no matching Fee Invoice",
		)
		return {"status": "unmatched", "order": order_id}

	# The return page, the webhook and the sweep can arrive together. Take the
	# invoice row before looking for an earlier record, so the second one to
	# arrive waits and then finds the first one's entry.
	frappe.db.sql("select name from `tabFee Invoice` where name = %s for update", invoice_name)

	existing = frappe.db.exists("Payment Entry", {"gateway_payment_id": payment_id})
	if existing:
		return {"status": "duplicate", "payment_entry": existing}

	invoice = frappe.get_doc("Fee Invoice", invoice_name)
	amount = _order_amount(order)
	if amount <= 0:
		return {"status": "ignored", "reason": "zero amount", "order": order_id}

	received_on = nowdate()
	if order.get("paid_at"):
		try:
			received_on = getdate(order["paid_at"])
		except Exception:
			pass

	if not invoice.student and invoice.get("admission_application"):
		return _record_application_payment(invoice, amount, payment_id, order_id)

	entry = frappe.get_doc(
		{
			"doctype": "Payment Entry",
			"student": invoice.student,
			"amount": amount,
			"mode": "Online",
			"gateway_payment_id": payment_id,
			"payment_provider": PROVIDER_NAME,
			"received_on": received_on,
			"reference_no": order_id,
			"remarks": _("Jodo order {0}").format(order_id),
		}
	)

	allocate = min(amount, flt(invoice.outstanding_amount))
	if allocate > 0:
		entry.append("allocations", {"fee_invoice": invoice.name, "allocated_amount": allocate})

	entry.flags.ignore_permissions = True
	entry.insert(ignore_permissions=True)

	# More than this invoice owed -- an old order paid after a part-payment --
	# settles the student's other dues rather than sitting unallocated.
	if flt(entry.unallocated_amount) > 0:
		entry.auto_allocate()
		entry.save(ignore_permissions=True)

	return {
		"status": "recorded",
		"payment_entry": entry.name,
		"invoice": invoice.name,
		"allocated": flt(entry.allocated_amount),
	}


def _record_application_payment(invoice, amount, payment_id, order_id):
	"""Settle an application-fee invoice and place the application.

	Mirrors razorpay._record_application_payment: there is no Student yet, so
	no Payment Entry can be written, and `direct_paid_amount` is the record.
	The transaction id goes into the remarks, which is also the duplicate check.
	"""
	from sibbcs.finance.fees import mark_application_fee_paid

	marker = f"Jodo {payment_id}"
	if marker in (invoice.remarks or ""):
		return {"status": "duplicate", "invoice": invoice.name}

	paid = min(flt(invoice.direct_paid_amount) + amount, flt(invoice.net_amount))
	invoice.db_set(
		{
			"direct_paid_amount": paid,
			"paid_amount": paid,
			"outstanding_amount": flt(flt(invoice.net_amount) - paid, 2),
			"status": "Paid" if paid >= flt(invoice.net_amount) else "Partly Paid",
			"payment_reference": invoice.payment_reference or order_id,
			"payment_provider": PROVIDER_NAME,
			"remarks": ((invoice.remarks or "") + " · " + marker).lstrip(" ·"),
		},
		update_modified=False,
	)

	state = None
	if invoice.status == "Paid":
		state = mark_application_fee_paid(invoice.admission_application)

	return {
		"status": "recorded",
		"invoice": invoice.name,
		"application": invoice.admission_application,
		"workflow_state": state,
		"paid": paid,
	}


def sync_invoice(fee_invoice):
	"""Ask Jodo about this invoice's open order and record it if paid.

	Safe to call from anywhere and as often as you like: it never raises, and
	does nothing for an invoice that is settled or not Jodo's.
	"""
	row = frappe.db.get_value(
		"Fee Invoice",
		fee_invoice,
		["status", "payment_provider", "payment_reference"],
		as_dict=True,
	)
	if not row or row.status in SETTLED or row.payment_provider != PROVIDER_NAME:
		return {"status": "skipped"}
	if not (row.payment_reference and is_configured()):
		return {"status": "skipped"}

	try:
		return record_order(fetch_order(row.payment_reference))
	except Exception:
		frappe.log_error(title=f"Jodo status check failed for {fee_invoice}")
		return {"status": "error"}


def reconcile_open_orders():
	"""Scheduler: settle every open Jodo order Jodo says is paid.

	Catches the student who closed the tab before the redirect, and any
	webhook that never arrived. The set is small -- invoices with an order
	that has not been paid -- so each is simply asked about.
	"""
	if not is_configured():
		return

	open_invoices = frappe.get_all(
		"Fee Invoice",
		filters={
			"payment_provider": PROVIDER_NAME,
			"payment_reference": ("is", "set"),
			"status": ("not in", SETTLED),
		},
		pluck="name",
		order_by="modified desc",
		limit=500,
	)
	for name in open_invoices:
		sync_invoice(name)


# ---------------------------------------------------------------------------
# webhook
# ---------------------------------------------------------------------------


def verify_signature(raw_body, signature, secret):
	"""Jodo's X-Jodo-Signature: hex HMAC-SHA256 of the raw body, constant-time compare."""
	if not (raw_body and signature and secret):
		return False
	if isinstance(raw_body, str):
		raw_body = raw_body.encode("utf-8")
	expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected, signature.strip().lower())


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook():
	"""Jodo webhook endpoint.

	Refuses a body whose signature does not check out. Even a good one is used
	only for its order id: the order is fetched from Jodo before anything is
	written. Events we do not act on get a 200, so Jodo does not retry them and
	eventually disable the subscription.
	"""
	secret = frappe.conf.get("jodo_webhook_secret")
	if not secret:
		frappe.log_error(title="Jodo webhook received but jodo_webhook_secret is not set")
		raise frappe.PermissionError("Webhook not configured")

	raw_body = frappe.request.get_data()
	if not verify_signature(raw_body, frappe.get_request_header("X-Jodo-Signature"), secret):
		frappe.log_error(title="Jodo webhook signature rejected")
		raise frappe.PermissionError("Invalid signature")

	try:
		event = json.loads(raw_body)
	except ValueError:
		raise frappe.ValidationError("Malformed payload")

	name = event.get("event")
	if name not in HANDLED_EVENTS:
		return {"status": "ignored", "event": name}

	order_id = (event.get("payload") or {}).get("order_id")
	if not order_id:
		return {"status": "ignored", "reason": "no order id"}

	try:
		order = fetch_order(order_id)
	except JodoError:
		# Non-2xx makes Jodo retry later, which is what we want if Jodo's own
		# API was briefly unavailable to us.
		frappe.log_error(title=f"Jodo webhook: order {order_id} could not be fetched")
		raise

	return record_order(order)


def register_webhooks(failure_email):
	"""Subscribe this site's webhook URL for the order events. Run once per environment:

	    bench --site online.sibbc.org execute sibbcs.finance.jodo.register_webhooks \\
	        --kwargs "{'failure_email': 'accounts@example.org'}"

	Re-running updates the subscription (Jodo keys it on the event code).
	"""
	from sibbcs.finance.gateway import webhook_url

	secret = frappe.conf.get("jodo_webhook_secret")
	if not secret:
		frappe.throw(_("Set jodo_webhook_secret in site config first."))

	out = []
	for code in HANDLED_EVENTS:
		data = _request(
			"POST",
			WEBHOOKS_PATH,
			{
				"event_code": code,
				"url": webhook_url("jodo"),
				"failure_notification_email": failure_email,
				"secret_key": secret,
			},
		)
		out.append({"event": code, "id": data.get("id"), "url": data.get("url")})
	return out
