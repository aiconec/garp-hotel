"""Indonesia pack integrations: Xendit / Midtrans payment-link adapters and
the APOA / PB1 registers. Pure-function tests - no site, no network.

The consequence layer (a webhook posting to a folio exactly once) is
covered end to end by eval check t44b; here we pin the wire rules: who is
trusted, which events count as paid, and how a folio is found again."""

import hashlib
import json
import unittest
from datetime import datetime

import frappe

from kamra.localization.indonesia import midtrans, registers, xendit


class _Settings:
	"""Stands in for Payment Gateway Settings: only get_password is read."""

	def __init__(self, **secrets):
		self._secrets = secrets

	def get_password(self, field, raise_exception=True):
		return self._secrets.get(field)


class TestXendit(unittest.TestCase):
	SETTINGS = _Settings(webhook_secret="tok-123", key_secret="xnd_dev")

	def _cb(self, **kw):
		event = {"id": "inv_1", "external_id": "FOL-00042-1764800000",
		         "status": "PAID", "amount": 500000, "paid_amount": 500000}
		event.update(kw)
		return json.dumps(event).encode()

	def test_folio_is_recovered_from_external_id(self):
		self.assertEqual(xendit.webhook_folio(self._cb()), "FOL-00042")

	def test_unpaid_or_malformed_callbacks_name_no_folio(self):
		self.assertIsNone(xendit.webhook_folio(self._cb(status="EXPIRED")))
		self.assertIsNone(xendit.webhook_folio(b"not json"))
		self.assertIsNone(xendit.webhook_folio(b"[1, 2]"))
		self.assertIsNone(xendit.webhook_folio(self._cb(external_id="no-suffix")))

	def test_matching_token_returns_the_paid_amount(self):
		paid = xendit.verify_webhook(self.SETTINGS, self._cb(),
		                             {"x-callback-token": "tok-123"})
		self.assertEqual(paid, {"link_id": "inv_1", "amount": 500000.0})

	def test_wrong_or_missing_token_is_refused(self):
		for headers in ({"x-callback-token": "nope"}, {}):
			with self.assertRaises(frappe.PermissionError):
				xendit.verify_webhook(self.SETTINGS, self._cb(), headers)

	def test_property_without_a_token_trusts_nothing(self):
		with self.assertRaises(frappe.PermissionError):
			xendit.verify_webhook(_Settings(), self._cb(), {"x-callback-token": ""})

	def test_idr_invoice_is_whole_rupiah(self):
		body = xendit.invoice_body(amount=150000.6, currency="IDR",
		                           reference="FOL-00042", description="Stay",
		                           customer={"name": "Ana", "email": "a@x.id"})
		self.assertEqual(body["amount"], 150001)
		self.assertEqual(body["payer_email"], "a@x.id")
		self.assertEqual(xendit.folio_from_external_id(body["external_id"]), "FOL-00042")


class TestMidtrans(unittest.TestCase):
	KEY = "SB-Mid-server-abc"
	SETTINGS = _Settings(key_secret=KEY)

	def _note(self, **kw):
		note = {"order_id": "FOL-00042-1764800000", "status_code": "200",
		        "gross_amount": "500000.00", "transaction_status": "settlement",
		        "fraud_status": "accept"}
		note.update(kw)
		if "signature_key" not in kw:
			note["signature_key"] = hashlib.sha512(
				(note["order_id"] + note["status_code"] + note["gross_amount"]
				 + self.KEY).encode()).hexdigest()
		return json.dumps(note).encode()

	def test_signed_settlement_is_paid(self):
		paid = midtrans.verify_webhook(self.SETTINGS, self._note(), {})
		self.assertEqual(paid, {"link_id": "FOL-00042-1764800000", "amount": 500000.0})
		self.assertEqual(midtrans.webhook_folio(self._note()), "FOL-00042")

	def test_forged_signature_is_refused(self):
		with self.assertRaises(frappe.PermissionError):
			midtrans.verify_webhook(self.SETTINGS, self._note(signature_key="0" * 128), {})

	def test_tampered_amount_breaks_the_signature(self):
		good = json.loads(self._note())
		good["gross_amount"] = "5000000.00"
		with self.assertRaises(frappe.PermissionError):
			midtrans.verify_webhook(self.SETTINGS, json.dumps(good).encode(), {})

	def test_unsigned_custom_field_cannot_redirect_the_money(self):
		note = self._note(custom_field1="FOL-99999")
		self.assertEqual(midtrans.webhook_folio(note), "FOL-00042")

	def test_only_settled_or_accepted_capture_counts(self):
		self.assertTrue(midtrans.is_paid({"transaction_status": "capture",
		                                  "fraud_status": "accept"}))
		for ev in ({"transaction_status": "pending"},
		           {"transaction_status": "capture", "fraud_status": "challenge"},
		           {"transaction_status": "deny"},
		           {"transaction_status": "expire"}):
			self.assertFalse(midtrans.is_paid(ev), ev)
		self.assertIsNone(midtrans.webhook_folio(self._note(transaction_status="pending")))

	def test_sandbox_key_goes_to_sandbox(self):
		self.assertEqual(midtrans.api_for("SB-Mid-server-x"), midtrans.SANDBOX_API)
		self.assertEqual(midtrans.api_for("Mid-server-x"), midtrans.LIVE_API)

	def test_snap_body_is_whole_rupiah_and_round_trips_the_folio(self):
		body = midtrans.snap_body(amount=99999.5, reference="FOL-00042",
		                          description="Deposit", customer={"name": "Ana"})
		order = body["transaction_details"]["order_id"]
		self.assertEqual(body["transaction_details"]["gross_amount"], 100000)
		self.assertEqual(midtrans.folio_from_order_id(order), "FOL-00042")

	def test_folio_name_midtrans_cannot_carry_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			midtrans.order_id_for("FOL/0042")
		with self.assertRaises(frappe.ValidationError):
			midtrans.order_id_for("F" * 45)


class TestApoaRegister(unittest.TestCase):
	def _stay(self, **kw):
		stay = {"reservation": "RES-1", "guest": "G-1", "full_name": "Ana Smith",
		        "gender": "Female", "date_of_birth": "1990-02-01",
		        "nationality": "Australian", "id_type": "Passport",
		        "id_number": "PA123", "room": "Bali Hotel-101",
		        "actual_check_in": "2026-12-01 15:30:00",
		        "check_in_date": "2026-12-01", "check_out_date": "2026-12-04"}
		stay.update(kw)
		return stay

	def test_foreign_means_a_known_non_indonesian_nationality(self):
		self.assertTrue(registers.is_foreign("Australian"))
		for nat in ("Indonesian", " indonesia ", "WNI", "", None):
			self.assertFalse(registers.is_foreign(nat), nat)

	def test_complete_row_is_due_24_hours_after_arrival(self):
		row = registers.apoa_row(self._stay(), now=datetime(2026, 12, 2, 10, 0))
		self.assertEqual(row["report_due"], "2026-12-02 15:30")
		self.assertEqual(row["room"], "101")
		self.assertFalse(row["overdue"])
		self.assertEqual(row["missing"], "")

	def test_late_and_incomplete_rows_are_flagged(self):
		row = registers.apoa_row(
			self._stay(id_type="Driving License", id_number="", date_of_birth=None,
			           gender=""),
			now=datetime(2026, 12, 3, 9, 0))
		self.assertTrue(row["overdue"])
		self.assertEqual(row["missing"],
		                 "passport/KITAS, document number, date of birth, gender")


class TestPb1Recap(unittest.TestCase):
	def test_lines_fold_into_one_row_per_day(self):
		lines = [
			{"posting_date": "2026-11-02", "charge_type": "Room", "amount": 1000000,
			 "gst_rate": 10, "gst_amount": 100000},
			{"posting_date": "2026-11-01", "charge_type": "Food & Beverage",
			 "amount": 200000, "gst_rate": 10, "gst_amount": 20000},
			{"posting_date": "2026-11-01", "charge_type": "Laundry", "amount": 50000,
			 "gst_rate": 0, "gst_amount": 0},
			{"posting_date": "2026-11-02", "charge_type": "Discount",
			 "amount": -100000, "gst_rate": 10, "gst_amount": -10000},
		]
		rows = registers.pb1_summarise(lines)
		self.assertEqual([r["date"] for r in rows], ["2026-11-01", "2026-11-02"])
		nov1, nov2 = rows
		self.assertEqual((nov1["fnb_revenue"], nov1["other_revenue"]), (200000, 50000))
		self.assertEqual((nov1["taxable"], nov1["pb1"]), (200000, 20000))
		self.assertEqual(nov2["room_revenue"], 1000000)
		self.assertEqual(nov2["total_revenue"], 900000)
		self.assertEqual((nov2["taxable"], nov2["pb1"]), (900000, 90000))
