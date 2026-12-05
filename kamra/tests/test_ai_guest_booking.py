"""AI guest booking (#228) keeps BizConnect.id Hotel's email check (V6).

On a pay-at-hotel property a website booking is Held until the guest gives
the code the booking engine emailed them. A `guest.booking` key books
through the same engine (kamra.guest_booking, the guest_* MCP tools), so its
confirm takes that code through the website's own check
(public_api.confirm_booking) and attempt limit, and never confirms on the
model's say-so. A booking with an advance due is confirmed by the payment,
as upstream."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from kamra import guest_booking as gb
from kamra import service_accounts as sa
from kamra.public_api import VERIFY_MAX_TRIES, _code_key

CODE = "424242"


class AIGuestBookingCodeTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"
		self.addCleanup(frappe.set_user, "Administrator")
		self.property = frappe.get_doc({"doctype": "Property",
			"property_name": "TEST AI BOOK " + frappe.generate_hash(length=8),
			"booking_engine_enabled": 1}).insert(ignore_permissions=True).name
		self.room_type = frappe.get_doc({"doctype": "Room Type", "property": self.property,
			"room_type_code": "STD", "room_type_name": "Standard", "base_price": 1000,
			"adults_capacity": 2}).insert(ignore_permissions=True).name
		frappe.get_doc({"doctype": "Room", "property": self.property,
			"room_type": self.room_type, "room_number": "101"}).insert(ignore_permissions=True)
		self.key = sa.create_service_account("UT guest assistant", ["guest.booking"],
		                                     [self.property])
		frappe.local.cache.pop("kamra_service_accounts", None)
		# book() commits and caps the rooms one address takes per hour; the
		# counter lives in the cache and would carry across tests
		ip = getattr(frappe.local, "request_ip", None) or "127.0.0.1"
		frappe.cache.delete_value(f"kamra:rate_limit:book_rooms:{ip}")

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		sa.revoke_service_account(self.key["name"])
		frappe.local.cache.pop("kamra_service_accounts", None)

	def hold(self):
		"""The key holds a stay for its own guest; the emailed code is CODE."""
		tag = frappe.generate_hash(length=8)
		frappe.set_user(self.key["user"])  # nosemgrep: frappe-setuser -- acting as the key under test
		with patch("frappe.sendmail"), \
				patch("kamra.public_api.secrets.randbelow", return_value=int(CODE)):
			return gb.hold(self.property, self.room_type, add_days(nowdate(), 5),
			               add_days(nowdate(), 6), "UT AI Guest",
			               f"+55119{int(tag, 16) % 10**8:08d}",
			               email=f"ai.{tag}@example.com", adults=1)

	def status(self, reservation):
		return frappe.db.get_value("Reservation", reservation, "status")

	def test_a_pay_at_hotel_hold_waits_for_the_guests_code(self):
		held = self.hold()
		self.assertEqual(held["status"], "Held")
		self.assertTrue(held["awaiting_guest_code"])
		self.assertFalse(held["confirmed"])
		self.assertEqual(held["still_due_now"], 0)

	def test_confirm_without_the_code_is_refused(self):
		held = self.hold()
		with self.assertRaisesRegex(frappe.ValidationError, "code sent to their email"):
			gb.confirm(held["reservation"])
		frappe.clear_messages()
		self.assertEqual(self.status(held["reservation"]), "Held")

	def test_a_wrong_code_is_refused_and_counts_against_the_attempt_limit(self):
		held = self.hold()
		res = held["reservation"]
		with self.assertRaisesRegex(frappe.ValidationError, "isn't right"):
			gb.confirm(res, "000000")
		self.assertEqual(frappe.cache.get_value(_code_key(res))["tries"], 1)
		self.assertEqual(self.status(res), "Held")
		for _ in range(VERIFY_MAX_TRIES - 1):
			with self.assertRaises(frappe.ValidationError):
				gb.confirm(res, "000000")
		# the limit is spent: not even the right code confirms it now
		with self.assertRaisesRegex(frappe.ValidationError, "Too many wrong codes"):
			gb.confirm(res, CODE)
		frappe.clear_messages()
		self.assertEqual(self.status(res), "Held")

	def test_the_code_the_guest_reads_out_confirms_it(self):
		held = self.hold()
		done = gb.confirm(held["reservation"], f" {CODE} ")
		self.assertEqual(done["status"], "Confirmed")
		self.assertTrue(done["confirmed"])
		self.assertFalse(done["awaiting_guest_code"])
		self.assertEqual(self.status(held["reservation"]), "Confirmed")
		self.assertIsNone(frappe.cache.get_value(_code_key(held["reservation"])))

	def test_a_paid_advance_confirms_without_a_code(self):
		frappe.db.set_value("Property", self.property, {
			"booking_payment_mode": "Advance percent", "advance_percent": 25})
		frappe.clear_document_cache("Property", self.property)
		held = self.hold()
		res = held["reservation"]
		self.assertEqual(held["status"], "Pending Payment")
		self.assertFalse(held["awaiting_guest_code"])
		with self.assertRaisesRegex(frappe.ValidationError, "advance isn't paid"):
			gb.confirm(res)
		frappe.clear_messages()
		frappe.db.set_value("Reservation", res, "advance_paid",
		                    frappe.db.get_value("Reservation", res, "advance_due"))
		self.assertEqual(gb.confirm(res)["status"], "Confirmed")
