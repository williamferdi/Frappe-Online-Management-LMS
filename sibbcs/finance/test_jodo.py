# Copyright (c) 2026, South India Baptist Bible College & Seminary and contributors
# For license information, please see license.txt
"""Jodo Pay: the order, the three ways a payment is confirmed, and who may pay.

No test talks to Jodo. `jodo._request` is the module's only way out, so it is
replaced with a fake that answers from a dict of orders -- which also lets each
test say exactly what Jodo "knows", and check that nothing is written on the
strength of what a caller merely claims.
"""

import hashlib
import hmac
import json
from contextlib import contextmanager
from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from sibbcs.api import student_fees
from sibbcs.api.test_student_api import make_student
from sibbcs.finance import gateway, jodo
from sibbcs.finance.test_fees import make_invoice, make_payment
from sibbcs.finance.test_razorpay import CHILD_TABLES, NOT_FIELDS, _writes

TUITION = "Monthly Tuition"

CONF = {
	"jodo_environment": "uat",
	"jodo_api_key": "test-key",
	"jodo_api_secret": "test-secret",
	"jodo_webhook_secret": "whsec-test",
}


class FakeJodo:
	"""Answers `_request` the way Jodo's Pay API does, from memory."""

	def __init__(self):
		self.orders = {}
		self.created = []
		self.counter = 0

	def __call__(self, method, path, body=None):
		if method == "POST" and path == jodo.ORDERS_PATH:
			self.counter += 1
			order_id = f"order_test_{frappe.generate_hash(length=6)}_{self.counter}"
			self.created.append(body)
			self.orders[order_id] = {
				"id": order_id,
				"status": "unpaid",
				"transaction_id": None,
				"paid_at": None,
				"details": [dict(line) for line in body["details"]],
				"notes": list(body.get("notes") or []),
			}
			return {"order_id": order_id, "redirect_url": f"https://pay.example.invalid/p/{order_id}"}

		if method == "GET" and path.startswith(jodo.ORDERS_PATH + "/"):
			order_id = path.rsplit("/", 1)[1]
			if order_id not in self.orders:
				raise jodo.JodoError("Jodo answered 404: Payment Page Order Does Not Exists.")
			return dict(self.orders[order_id])

		raise AssertionError(f"unexpected call {method} {path}")

	def pay(self, order_id, transaction_id=None):
		order = self.orders[order_id]
		order["status"] = "paid"
		order["transaction_id"] = transaction_id or f"txn_{order_id}"
		order["paid_at"] = "2026-12-22T10:15:00+05:30"
		return dict(order)


@contextmanager
def jodo_live(fake=None, **conf):
	"""Jodo configured with test keys, talking to `fake` instead of the network."""
	fake = fake or FakeJodo()
	values = dict(CONF)
	values.update(conf)
	with mock.patch.dict(frappe.conf, values), mock.patch.object(jodo, "_request", fake):
		yield fake


class TestFieldsJodoWritesExist(FrappeTestCase):
	"""The same check test_razorpay makes, on this module's source."""

	def test_the_module_writes_something(self):
		self.assertGreaterEqual(len(_writes(jodo)), 10)

	def test_no_write_names_a_field_that_does_not_exist(self):
		missing = [
			f"{doctype}.{field} (jodo.py:{lineno})"
			for doctype, field, _value, lineno in _writes(jodo)
			if field not in NOT_FIELDS
			and field not in CHILD_TABLES
			and not frappe.get_meta(doctype).get_field(field)
		]
		self.assertFalse(missing, "jodo.py writes field(s) that do not exist: " + ", ".join(missing))

	def test_the_payment_mode_it_writes_is_offered(self):
		options = frappe.get_meta("Payment Entry").get_field("mode").options.split("\n")
		written = {v for d, f, v, _l in _writes(jodo) if d == "Payment Entry" and f == "mode" and v}
		self.assertTrue(written)
		self.assertTrue(written <= set(options), written)


class TestConfiguration(FrappeTestCase):
	def test_not_configured_without_keys(self):
		"""Nothing in the suite should start talking to a real gateway."""
		self.assertFalse(jodo.is_configured())

	def test_the_environment_must_be_named(self):
		"""Keys alone are not enough: no default between test and live money."""
		with mock.patch.dict(frappe.conf, {"jodo_api_key": "k", "jodo_api_secret": "s"}):
			frappe.conf.pop("jodo_environment", None)
			self.assertFalse(jodo.is_configured())
		with mock.patch.dict(frappe.conf, {"jodo_api_key": "k", "jodo_api_secret": "s", "jodo_environment": "staging"}):
			self.assertFalse(jodo.is_configured())

	def test_each_environment_has_its_own_host(self):
		self.assertIn("devtest1", jodo.BASE_URLS["uat"])
		self.assertEqual(jodo.BASE_URLS["production"], "https://ext.jodo.in")

	def test_the_gateway_knows_jodo(self):
		self.assertIn("jodo", gateway.PROVIDERS)
		provider = gateway.get_provider("jodo")
		for attribute in ("is_configured", "create_payment_link", "PROVIDER_NAME", "webhook"):
			self.assertTrue(hasattr(provider, attribute), attribute)

	def test_phone_numbers_come_out_as_ten_digits(self):
		self.assertEqual(jodo._phone("+91 90000 00000"), "9000000000")
		self.assertEqual(jodo._phone("09876543210"), "9876543210")
		self.assertEqual(jodo._phone("98765 43210"), "9876543210")
		self.assertEqual(jodo._phone("12345"), "")
		self.assertEqual(jodo._phone(None), "")


class TestTrialList(FrappeTestCase):
	"""A UAT gateway on the live site must not reach real students."""

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_without_a_list_everyone_may_pay(self):
		with jodo_live(payment_provider="jodo"):
			frappe.conf.pop("payment_test_users", None)
			frappe.set_user("Guest")
			self.assertTrue(gateway.is_configured())

	def test_with_a_list_only_the_named_users_may_pay(self):
		_s, _e, email = make_student()
		_s2, _e2, other = make_student()
		with jodo_live(payment_provider="jodo", payment_test_users=[email.upper()]):
			frappe.set_user(email)
			self.assertTrue(gateway.is_configured())
			frappe.set_user(other)
			self.assertFalse(gateway.is_configured())
			frappe.set_user("Guest")
			self.assertFalse(gateway.is_configured(), "the public application form is held back too")

	def test_a_comma_separated_list_is_read_too(self):
		with jodo_live(payment_provider="jodo", payment_test_users="a@x.invalid, b@x.invalid"):
			self.assertEqual(gateway.test_users(), {"a@x.invalid", "b@x.invalid"})


class TestCreatingAnOrder(FrappeTestCase):
	def setUp(self):
		self.student, _e, self.email = make_student()
		self.invoice = make_invoice(self.student.name, TUITION, gross_amount=3000)

	def test_it_asks_for_what_is_outstanding_in_rupees_and_stores_the_order(self):
		with jodo_live() as fake:
			url = jodo.create_payment_link(self.invoice.name)

		body = fake.created[-1]
		self.assertEqual(body["details"], [{"component_type": jodo.DEFAULT_COMPONENT, "amount": 3000.0}])
		self.assertEqual(body["phone"], "9000000000")
		self.assertEqual(body["email"], self.email)
		self.assertTrue(body["callback_url"].endswith(f"/fee-paid?invoice={self.invoice.name}"))
		self.assertNotIn(":8000", body["callback_url"])
		self.assertIn({"key": "fee_invoice", "value": self.invoice.name}, body["notes"])

		row = frappe.db.get_value(
			"Fee Invoice", self.invoice.name,
			["payment_link", "payment_reference", "payment_provider"], as_dict=True,
		)
		self.assertEqual(row.payment_link, url)
		self.assertTrue(row.payment_reference.startswith("order_test_"))
		self.assertEqual(row.payment_provider, "Jodo")

	def test_pressing_pay_twice_reuses_the_open_order(self):
		with jodo_live() as fake:
			first = jodo.create_payment_link(self.invoice.name)
			second = jodo.create_payment_link(self.invoice.name)

		self.assertEqual(first, second)
		self.assertEqual(len(fake.created), 1)

	def test_an_order_past_the_reuse_window_is_replaced(self):
		"""Jodo expires its pages without saying so: an old order still reads
		"unpaid". On 22 Dec 2026 a 20-hour-old one was handed out again and the
		payer met ORDER_EXPIRED."""
		with jodo_live() as fake:
			first = jodo.create_payment_link(self.invoice.name)
			old = frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference")
			frappe.cache().delete(frappe.cache().make_key(jodo._young_key(old)))
			second = jodo.create_payment_link(self.invoice.name)

		self.assertNotEqual(first, second)
		self.assertEqual(len(fake.created), 2)
		self.assertNotEqual(frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference"), old)

	def test_fresh_link_hands_out_only_a_young_jodo_link(self):
		with jodo_live():
			url = jodo.create_payment_link(self.invoice.name)
		invoice = frappe.get_doc("Fee Invoice", self.invoice.name)
		self.assertEqual(jodo.fresh_link(invoice), url)

		frappe.cache().delete(frappe.cache().make_key(jodo._young_key(invoice.payment_reference)))
		self.assertIsNone(jodo.fresh_link(invoice))

	def test_fresh_link_leaves_other_gateways_links_alone(self):
		row = frappe._dict(payment_provider="Razorpay", payment_link="https://rzp.example.invalid/x", payment_reference="plink_1")
		self.assertEqual(jodo.fresh_link(row), "https://rzp.example.invalid/x")

	def test_a_new_order_is_made_when_the_amount_owed_moves(self):
		with jodo_live() as fake:
			jodo.create_payment_link(self.invoice.name)
			make_payment(
				self.student.name, 1000, [{"fee_invoice": self.invoice.name, "allocated_amount": 1000}]
			)
			jodo.create_payment_link(self.invoice.name)

		self.assertEqual(len(fake.created), 2)
		self.assertEqual(fake.created[-1]["details"][0]["amount"], 2000.0)

	def test_an_order_paid_unnoticed_is_recorded_rather_than_asked_for_again(self):
		with jodo_live() as fake:
			jodo.create_payment_link(self.invoice.name)
			fake.pay(frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference"))
			with self.assertRaises(frappe.ValidationError):
				jodo.create_payment_link(self.invoice.name)

		self.assertEqual(len(fake.created), 1)
		self.assertEqual(frappe.db.get_value("Fee Invoice", self.invoice.name, "status"), "Paid")

	def test_a_settled_invoice_gets_no_order(self):
		frappe.db.set_value("Fee Invoice", self.invoice.name, "status", "Waived")
		with jodo_live() as fake, self.assertRaises(frappe.ValidationError):
			jodo.create_payment_link(self.invoice.name)
		self.assertEqual(fake.created, [])

	def test_a_payer_with_no_usable_mobile_is_told_what_is_missing(self):
		frappe.db.set_value("Student", self.student.name, "mobile", "")
		with jodo_live() as fake, self.assertRaises(frappe.ValidationError) as caught:
			jodo.create_payment_link(self.invoice.name)
		self.assertIn("mobile", str(caught.exception))
		self.assertEqual(fake.created, [])

	def test_a_refusal_from_jodo_is_shown_and_logged(self):
		def refuse(method, path, body=None):
			raise jodo.JodoError("Jodo answered 400: Product Configuration Issue (request r1)")

		with jodo_live(refuse), self.assertRaises(frappe.ValidationError) as caught:
			jodo.create_payment_link(self.invoice.name)
		self.assertIn("Product Configuration Issue", str(caught.exception))
		self.assertFalse(frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_link"))


class TestRecordingAPayment(FrappeTestCase):
	def setUp(self):
		self.student, _e, self.email = make_student()
		self.invoice = make_invoice(self.student.name, TUITION, gross_amount=3000)

	def _order(self, fake):
		jodo.create_payment_link(self.invoice.name)
		return frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference")

	def test_an_unpaid_order_writes_nothing(self):
		with jodo_live() as fake:
			order_id = self._order(fake)
			result = jodo.record_order(fake.orders[order_id])

		self.assertEqual(result["status"], "unpaid")
		self.assertFalse(frappe.db.exists("Payment Entry", {"reference_no": order_id}))

	def test_a_paid_order_becomes_an_allocated_online_payment(self):
		with jodo_live() as fake:
			order_id = self._order(fake)
			result = jodo.record_order(fake.pay(order_id, "txn_abc"))

		self.assertEqual(result["status"], "recorded")
		entry = frappe.get_doc("Payment Entry", result["payment_entry"])
		self.assertEqual(flt(entry.amount), 3000)
		self.assertEqual(entry.mode, "Online")
		self.assertEqual(entry.payment_provider, "Jodo")
		self.assertEqual(entry.gateway_payment_id, "txn_abc")
		self.assertEqual(entry.reference_no, order_id)
		self.assertEqual(str(entry.received_on), "2026-12-22")
		self.assertEqual(frappe.db.get_value("Fee Invoice", self.invoice.name, "status"), "Paid")

	def test_the_same_payment_seen_twice_is_recorded_once(self):
		"""The return page, the webhook and the sweep can all see it."""
		with jodo_live() as fake:
			order_id = self._order(fake)
			paid = fake.pay(order_id)
			first = jodo.record_order(paid)
			second = jodo.record_order(paid)

		self.assertEqual(first["status"], "recorded")
		self.assertEqual(second["status"], "duplicate")
		self.assertEqual(
			frappe.db.count("Payment Entry", {"gateway_payment_id": paid["transaction_id"]}), 1
		)

	def test_an_order_for_no_known_invoice_is_logged_not_guessed(self):
		order = {"id": "order_x", "status": "paid", "transaction_id": "txn_x",
		         "details": [{"amount": 100}], "notes": [{"key": "fee_invoice", "value": "FEE-NOPE"}]}
		self.assertEqual(jodo.record_order(order)["status"], "unmatched")
		self.assertFalse(frappe.db.exists("Payment Entry", {"gateway_payment_id": "txn_x"}))

	def test_sync_invoice_asks_jodo_and_records(self):
		with jodo_live() as fake:
			order_id = self._order(fake)
			self.assertEqual(jodo.sync_invoice(self.invoice.name)["status"], "unpaid")
			fake.pay(order_id)
			self.assertEqual(jodo.sync_invoice(self.invoice.name)["status"], "recorded")
			self.assertEqual(jodo.sync_invoice(self.invoice.name)["status"], "skipped")

	def test_the_sweep_settles_open_orders(self):
		with jodo_live() as fake:
			order_id = self._order(fake)
			fake.pay(order_id)
			jodo.reconcile_open_orders()

		self.assertEqual(frappe.db.get_value("Fee Invoice", self.invoice.name, "status"), "Paid")

	def test_the_sweep_does_nothing_unconfigured(self):
		with mock.patch.object(jodo, "_request", side_effect=AssertionError("called Jodo")):
			jodo.reconcile_open_orders()

	def test_an_application_fee_settles_the_invoice_and_places_the_application(self):
		from sibbcs.admissions.doctype.admission_application.test_admission_application import (
			make_application,
		)
		from sibbcs.finance import fees

		app = make_application(email=f"{frappe.generate_hash(length=10)}@example.invalid")
		invoice = fees.raise_application_fee(app.name)

		with jodo_live() as fake, mock.patch(
			"sibbcs.finance.fees.mark_application_fee_paid", return_value="In Review"
		) as placed:
			jodo.create_payment_link(invoice.name)
			order_id = frappe.db.get_value("Fee Invoice", invoice.name, "payment_reference")
			paid = fake.pay(order_id)
			first = jodo.record_order(paid)
			second = jodo.record_order(paid)

		self.assertEqual(fake.created[-1]["name"], "Test Applicant")
		self.assertEqual(first["status"], "recorded")
		self.assertEqual(second["status"], "duplicate")
		placed.assert_called_once_with(app.name)
		invoice.reload()
		self.assertEqual(invoice.status, "Paid")
		self.assertEqual(flt(invoice.direct_paid_amount), flt(invoice.net_amount))


class TestWebhook(FrappeTestCase):
	def setUp(self):
		self.student, _e, _m = make_student()
		self.invoice = make_invoice(self.student.name, TUITION, gross_amount=3000)

	def _post(self, body, secret="whsec-test", signature=None):
		from werkzeug.test import EnvironBuilder
		from werkzeug.wrappers import Request

		raw = json.dumps(body).encode()
		if signature is None:
			signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
		environ = EnvironBuilder(
			method="POST", data=raw, headers={"X-Jodo-Signature": signature},
			content_type="application/json",
		).get_environ()
		previous = getattr(frappe.local, "request", None)
		frappe.local.request = Request(environ)
		try:
			return jodo.webhook()
		finally:
			frappe.local.request = previous

	def _event(self, order_id, status="paid"):
		return {
			"event_id": frappe.generate_hash(length=10),
			"event": "order.payment.debited",
			"version": "1.0",
			"timestamp": 1766380000,
			"payload": {"order_id": order_id, "order": {"status": status, "notes": []}},
		}

	def test_signature_is_checked(self):
		self.assertTrue(jodo.verify_signature(b"{}", hmac.new(b"s", b"{}", hashlib.sha256).hexdigest(), "s"))
		self.assertFalse(jodo.verify_signature(b"{}", "0" * 64, "s"))
		self.assertFalse(jodo.verify_signature(b"{}", None, "s"))
		self.assertFalse(jodo.verify_signature(b"{}", "abc", ""))

	def test_a_badly_signed_webhook_is_refused(self):
		with jodo_live(), self.assertRaises(frappe.PermissionError):
			self._post(self._event("order_x"), signature="0" * 64)

	def test_no_secret_configured_refuses_everything(self):
		with jodo_live(jodo_webhook_secret=""), self.assertRaises(frappe.PermissionError):
			self._post(self._event("order_x"))

	def test_a_signed_webhook_is_believed_only_as_far_as_jodo_confirms(self):
		"""The body says paid; Jodo says unpaid. Nothing is recorded."""
		with jodo_live() as fake:
			jodo.create_payment_link(self.invoice.name)
			order_id = frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference")
			result = self._post(self._event(order_id, status="paid"))

		self.assertEqual(result["status"], "unpaid")
		self.assertFalse(frappe.db.exists("Payment Entry", {"reference_no": order_id}))

	def test_a_signed_webhook_for_a_paid_order_records_it(self):
		with jodo_live() as fake:
			jodo.create_payment_link(self.invoice.name)
			order_id = frappe.db.get_value("Fee Invoice", self.invoice.name, "payment_reference")
			fake.pay(order_id)
			result = self._post(self._event(order_id))

		self.assertEqual(result["status"], "recorded")

	def test_other_events_are_acknowledged_and_ignored(self):
		event = self._event("order_x")
		event["event"] = "payment_link.payment.expired"
		with jodo_live():
			self.assertEqual(self._post(event)["status"], "ignored")


class TestReturnAfterAFailedCheckout(FrappeTestCase):
	"""What /fee-paid makes of the status Jodo adds when checkout did not complete."""

	def _attempt(self, **query):
		from sibbcs.www import fee_paid

		context = frappe._dict()
		with mock.patch.object(frappe.local, "form_dict", frappe._dict(query)):
			fee_paid._attempt(context)
		return context

	def test_an_expired_page_is_explained(self):
		context = self._attempt(
			invoice="FEE-X", status="error",
			message="Get payment page failed with error : ORDER_EXPIRED",
		)
		self.assertTrue(context.attempt_failed)
		self.assertEqual(context.failure_reason, "the payment page had expired")

	def test_an_unknown_failure_gets_the_general_wording_not_the_raw_message(self):
		context = self._attempt(invoice="FEE-X", status="error", message="<script>x</script>")
		self.assertTrue(context.attempt_failed)
		self.assertIsNone(context.failure_reason)

	def test_a_normal_return_is_not_a_failure(self):
		self.assertFalse(self._attempt(invoice="FEE-X").attempt_failed)
		self.assertFalse(self._attempt(invoice="FEE-X", status="success").attempt_failed)


class TestStudentPay(FrappeTestCase):
	def setUp(self):
		self.student, _e, self.email = make_student()
		self.invoice = make_invoice(self.student.name, TUITION, gross_amount=3000)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_the_page_says_whether_online_payment_is_open(self):
		frappe.set_user(self.email)
		self.assertFalse(student_fees.fees()["online_payment"])
		with jodo_live(payment_provider="jodo"):
			frappe.conf.pop("payment_test_users", None)
			self.assertTrue(student_fees.fees()["online_payment"])
		with jodo_live(payment_provider="jodo", payment_test_users=["someone.else@example.invalid"]):
			self.assertFalse(student_fees.fees()["online_payment"])

	def test_a_student_gets_a_checkout_for_their_own_invoice(self):
		frappe.set_user(self.email)
		with jodo_live(payment_provider="jodo", payment_test_users=[self.email]):
			result = student_fees.pay(self.invoice.name)
		self.assertFalse(result["settled"])
		self.assertTrue(result["url"].startswith("https://pay.example.invalid/p/"))

	def test_somebody_elses_invoice_is_not_found(self):
		other, _e, _m = make_student()
		theirs = make_invoice(other.name, TUITION, gross_amount=500)
		frappe.set_user(self.email)
		with jodo_live(payment_provider="jodo") as fake, self.assertRaises(frappe.DoesNotExistError):
			student_fees.pay(theirs.name)
		self.assertEqual(fake.created, [])

	def test_without_online_payment_the_student_is_sent_to_the_office(self):
		frappe.set_user(self.email)
		with self.assertRaises(frappe.ValidationError):
			student_fees.pay(self.invoice.name)

	def test_a_paid_invoice_needs_no_checkout(self):
		make_payment(self.student.name, 3000, [{"fee_invoice": self.invoice.name, "allocated_amount": 3000}])
		frappe.set_user(self.email)
		with jodo_live(payment_provider="jodo"):
			self.assertEqual(student_fees.pay(self.invoice.name), {"settled": True, "url": None})
