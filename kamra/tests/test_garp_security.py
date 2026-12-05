"""BizConnect.id Hotel's security fixes F15-F23 (bug bounty 2026-11-12), each
on the path it closes. They had no test of their own; these keep them shut
through upstream merges.

The 2026-11-13 fixes are checked in the eval harness (kamra.scripts.
eval_harness): V1 "ID document: only the roles that check IDs open a scan",
V3 "party: no negative children or adult-less stays", V6 "public booking:
email-confirmed pay-at-hotel bookings are rationed", V7 "folio: each night
bills the price the booking was sold at" and t91b, V9 "channel manager:
endpoints stay on the provider's hosts", V10 "cashier PIN: wrong tries lock
it on every path", V12 "WhatsApp: an unpaid website booking is greeted as
Guest", and the assistant approvals in t97, t103 and t315.
"""

import base64
import contextvars
import io
import unittest
from concurrent.futures import ThreadPoolExecutor
from inspect import unwrap
from unittest.mock import Mock, patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, authz, public_api

PROPERTY = "TEST GARP Security Hotel"
ATTENDANT = "garp.sec.attendant@test.local"
SUPERVISOR = "garp.sec.supervisor@test.local"
CASHIER = "garp.sec.finance@test.local"
USERS = {ATTENDANT: ["Housekeeping"], SUPERVISOR: ["Housekeeping Supervisor"],
         CASHIER: ["Finance"]}


def outside_kamra(fn, *args, **kwargs):
	"""Run fn the way Frappe's own writers do (REST, the Desk form, bulk edit,
	data import, a background job): on a call stack with no kamra module on
	it. The worker thread shares this test's context (user, flags, database
	connection and transaction) and runs while the test waits."""
	ctx = contextvars.copy_context()
	with ThreadPoolExecutor(max_workers=1) as pool:
		return pool.submit(ctx.run, fn, *args, **kwargs).result()


def ensure_fixtures() -> dict:
	"""Get-or-create: a property with one room type and room, and one user per
	role the tests act as. Each test is rolled back."""
	for role in ("Housekeeping", "Housekeeping Supervisor", "Finance"):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role}).insert(ignore_permissions=True)
	for email, roles in USERS.items():
		if not frappe.db.exists("User", email):
			frappe.get_doc({
				"doctype": "User", "email": email, "first_name": email.split("@")[0],
				"enabled": 1, "user_type": "System User", "send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}).insert(ignore_permissions=True)
	if not frappe.db.exists("Property", PROPERTY):
		frappe.get_doc({"doctype": "Property", "property_name": PROPERTY,
		                "timezone": "Asia/Makassar"}).insert(ignore_permissions=True)
	rt = frappe.db.get_value("Room Type", {"property": PROPERTY, "room_type_code": "SEC"})
	if not rt:
		rt = frappe.get_doc({
			"doctype": "Room Type", "property": PROPERTY, "room_type_code": "SEC",
			"room_type_name": "Security Test Room", "base_price": 500000,
		}).insert(ignore_permissions=True).name
	room = frappe.db.get_value("Room", {"property": PROPERTY, "room_number": "S101"})
	if not room:
		room = frappe.get_doc({
			"doctype": "Room", "property": PROPERTY, "room_number": "S101", "room_type": rt,
		}).insert(ignore_permissions=True).name
	return {"room_type": rt, "room": room}


class SecurityTestCase(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test setup
		# app code that commits must not end this test's transaction
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		self.f = ensure_fixtures()

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test teardown
		frappe.db.rollback()
		frappe.clear_messages()

	def as_user(self, user):
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- acting as the role under test
		self.addCleanup(frappe.set_user, "Administrator")


class TestF15MoneyWrites(SecurityTestCase):
	"""F15: bill, payment and cash-drawer records are written only by Hotel's
	own code, on every path (web request, background job, bulk edit, import)."""

	doc = frappe._dict(doctype="Folio", name="TEST-F15")

	def guard(self, call):
		in_test = frappe.flags.in_test
		frappe.flags.in_test = False  # the guard stands aside for test fixtures
		try:
			return call()
		finally:
			frappe.flags.in_test = in_test

	def test_a_save_hotel_did_not_issue_is_refused(self):
		self.as_user(CASHIER)
		with self.assertRaisesRegex(frappe.PermissionError, "own screens"):
			self.guard(lambda: outside_kamra(authz.guard_money_write, self.doc, "validate"))

	def test_a_save_hotel_code_issues_goes_through(self):
		self.as_user(CASHIER)
		# a Hotel caller above Frappe's save machinery, as in an endpoint
		self.assertIsNone(self.guard(lambda: frappe.call(
			authz.guard_money_write, doc=self.doc, method="validate")))

	def test_the_generic_rest_and_desk_writers_are_refused_whoever_calls(self):
		self.as_user(CASHIER)
		with patch.object(authz, "_generic_write_request", return_value=True), \
				self.assertRaises(frappe.PermissionError):
			self.guard(lambda: frappe.call(authz.guard_money_write, doc=self.doc,
			                               method="validate"))

	def test_a_system_manager_may_correct_a_record(self):
		self.assertIsNone(self.guard(lambda: outside_kamra(
			authz.guard_money_write, self.doc, "validate")))

	def test_every_money_doctype_runs_the_guard_first(self):
		from kamra import hooks
		events = frappe.get_hooks("doc_events")
		for dt in hooks._MONEY_DOCTYPES:
			for event in ("validate", "on_trash"):
				with self.subTest(doctype=dt, event=event):
					self.assertEqual(hooks.doc_events[dt][event][0],
					                 "kamra.authz.guard_money_write")
					self.assertIn("kamra.authz.guard_money_write", events[dt][event])


class TestF17VoucherCheck(unittest.TestCase):
	"""F17: the booking page's promo-code check answers every refusal the
	same way, so it can't be used to find a hotel's codes."""

	def check(self, validate=None, live=True, code="SECRET10"):
		prop = frappe._dict(disabled=0, booking_engine_enabled=1 if live else 0)
		frappe.clear_messages()
		with patch("kamra.pricing.validate_voucher", **(validate or {})) as v, \
				patch.object(frappe.db, "get_value", return_value=prop):
			out = unwrap(public_api.check_voucher)("P", code, 2)
		self.assertEqual(frappe.local.message_log, [], "a reason leaked to the guest")
		return out, v

	def test_every_refusal_reads_the_same(self):
		for reason in ("Voucher 'SECRET10' does not exist.",
		               "Voucher SECRET10 expired on 2026-01-01.",
		               "Voucher SECRET10 has been fully redeemed.",
		               "Voucher SECRET10 needs a stay of at least 3 nights."):
			with self.subTest(reason=reason):
				out, _v = self.check({"side_effect": frappe.ValidationError(reason)})
				self.assertEqual(out, {"ok": False, "message": public_api.VOUCHER_REFUSED})

	def test_a_desk_only_code_is_refused_like_an_unknown_one(self):
		desk = frappe._dict(voucher_code="STAFF", bookable_online=0, value=50,
		                    discount_type="Percent")
		out, _v = self.check({"return_value": desk}, code="STAFF")
		self.assertEqual(out["message"], public_api.VOUCHER_REFUSED)

	def test_codes_are_not_checked_where_online_booking_is_off(self):
		good = frappe._dict(voucher_code="SECRET10", bookable_online=1, value=10,
		                    discount_type="Percent")
		out, v = self.check({"return_value": good}, live=False)
		self.assertEqual(out["message"], public_api.VOUCHER_REFUSED)
		v.assert_not_called()

	def test_a_good_code_applies(self):
		good = frappe._dict(voucher_code="SECRET10", bookable_online=1, value=10,
		                    discount_type="Percent")
		out, _v = self.check({"return_value": good})
		self.assertTrue(out["ok"], out)
		self.assertIn("10% off", out["message"])


def _jpeg_with_exif_and_payload() -> tuple[str, bytes]:
	from PIL import Image
	img = Image.new("RGB", (48, 32), (200, 120, 40))
	exif = Image.Exif()
	exif[0x010E] = "GPS-HOME-OF-THE-GUEST"  # ImageDescription
	exif[0x010F] = "PhoneMaker"  # Make
	buf = io.BytesIO()
	img.save(buf, "JPEG", exif=exif.tobytes())
	payload = b"<?php system($_GET['c']); ?>"
	raw = buf.getvalue() + payload
	return "data:image/jpeg;base64," + base64.b64encode(raw).decode(), payload


class TestF18GuestDocuments(unittest.TestCase):
	"""F18: self check-in re-encodes guest documents and refuses ended stays."""

	def test_a_link_from_an_ended_stay_changes_nothing(self):
		for status in ("Checked Out", "Cancelled", "No Show"):
			res = frappe._dict(name="RES-F18", status=status, guest="G-F18")
			with self.subTest(status=status), \
					patch.object(public_api, "_res_by_token", return_value=res), \
					patch.object(frappe, "get_doc") as get_doc:
				with self.assertRaisesRegex(frappe.ValidationError, "no longer active"):
					unwrap(public_api.precheckin_submit)("t" * 24, "KTP", "9900000000000001")
				with self.assertRaisesRegex(frappe.ValidationError, "no longer active"):
					unwrap(public_api.precheckin_info)("t" * 24)
				get_doc.assert_not_called()
			frappe.clear_messages()

	def test_a_stored_document_is_re_encoded_without_exif_or_appended_bytes(self):
		from PIL import Image
		data_url, payload = _jpeg_with_exif_and_payload()
		saved = {}

		def file_doc(d):
			saved.update(d)
			return Mock(**{"insert.return_value": Mock(file_url="/private/files/id.jpg")})

		with patch.object(frappe, "get_all", return_value=[]), \
				patch.object(frappe, "get_doc", side_effect=file_doc):
			url = public_api._save_id_image("G-F18", data_url, "address_proof_file")
		self.assertEqual(url, "/private/files/id.jpg")
		content = saved["content"]
		self.assertTrue(content.startswith(b"\xff\xd8"), "not a JPEG")
		self.assertNotIn(payload, content)
		self.assertNotIn(b"GPS-HOME-OF-THE-GUEST", content)
		self.assertEqual(dict(Image.open(io.BytesIO(content)).getexif()), {})
		self.assertEqual(saved["is_private"], 1)


class TestF19BookingQuota(unittest.TestCase):
	"""F19: unguaranteed website bookings are capped per address, per contact
	and per property."""

	def quota(self, recent=(), ip_unconfirmed=0, property_unconfirmed=0,
	          rooms=10, open_rows=()):
		def count(doctype, filters=None, *args, **kwargs):
			if doctype == "Room":
				return rooms
			if "name" in (filters or {}):
				return ip_unconfirmed
			return property_unconfirmed

		with patch.object(public_api, "site_conf", return_value=None), \
				patch.object(public_api, "_recent_ip_bookings", return_value=list(recent)), \
				patch.object(public_api, "_busiest_unguaranteed_night", return_value=0), \
				patch.object(frappe.db, "count", side_effect=count), \
				patch.object(frappe.db, "sql", return_value=list(open_rows)):
			ci = add_days(nowdate(), 10)
			public_api._assert_booking_quota("P", "+62 812-3456-7890", "ana@mail.com",
			                                 ci, add_days(ci, 2))
		frappe.clear_messages()

	def test_a_normal_guest_books(self):
		self.quota()

	def test_one_address_is_capped_per_day(self):
		day = [["2026-12-05 10:00:00", f"RES-{i}"] for i in range(public_api.PUBLIC_MAX_BOOKINGS_PER_IP_DAY)]
		with self.assertRaisesRegex(frappe.ValidationError, "from one connection in a day"):
			self.quota(recent=day)

	def test_one_address_must_settle_its_unpaid_holds_first(self):
		with self.assertRaisesRegex(frappe.ValidationError, "confirm or pay"):
			self.quota(recent=[["2026-12-05 10:00:00", "RES-1"]],
			           ip_unconfirmed=public_api.PUBLIC_MAX_UNCONFIRMED_PER_IP)

	def test_unpaid_holds_take_at_most_half_a_property(self):
		with self.assertRaisesRegex(frappe.ValidationError, "busy right now"):
			self.quota(rooms=10, property_unconfirmed=5)
		self.quota(rooms=10, property_unconfirmed=4)

	def test_one_contact_is_capped_whatever_way_it_is_written(self):
		ci = add_days(nowdate(), 3)
		rows = [frappe._dict(phone=p, email=e, check_in_date=ci, check_out_date=add_days(ci, 1),
		                     creation="2026-01-01 00:00:00")
		        for p, e in (("081234567890", ""), ("", "Ana+promo@Mail.com"),
		                     ("+62 812 3456 7890", "other@mail.com"))]
		with self.assertRaisesRegex(frappe.ValidationError, "already have bookings open"):
			self.quota(open_rows=rows)

	def test_contact_keys_match_two_spellings_of_one_contact(self):
		a = public_api._contact_keys("+62 812-3456-7890", "Ana+promo@Mail.com")
		b = public_api._contact_keys("081234567890", "ana@mail.com")
		self.assertEqual(a, b)


class TestF20PropertyTimeZone(SecurityTestCase):
	"""F20: a property's time zone is the hotel's own setting; saving it never
	changes the workspace clock (System Settings), even on a site with one
	property, where it used to."""

	def test_saving_a_time_zone_leaves_the_workspace_clock(self):
		clock = frappe.db.get_single_value("System Settings", "time_zone")
		prop = frappe.get_doc("Property", PROPERTY)
		prop.timezone = "Asia/Jayapura" if clock != "Asia/Jayapura" else "Asia/Jakarta"
		real_count = frappe.db.count
		with patch.object(frappe.db, "count", side_effect=lambda dt, *a, **k:
		                  1 if dt == "Property" else real_count(dt, *a, **k)):
			prop.save(ignore_permissions=True)
		self.assertEqual(frappe.db.get_single_value("System Settings", "time_zone"), clock)


class TestF21F22PostOnlyAndConnectorKeys(SecurityTestCase):
	def test_payment_requests_to_guests_go_by_post_only(self):
		"""F21: a link (GET) can't make Hotel message a guest for money."""
		from kamra import whatsapp
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func[whatsapp.send_payment_request],
			["POST"])

	def test_no_personal_api_key_while_the_connector_is_off(self):
		"""F22: with the MCP connector off (the BizConnect.id default) nobody
		mints a site-wide REST key from the settings screen."""
		from kamra.mcp_http import mcp_disabled
		before = frappe.db.get_value("User", "Administrator", "api_key")
		frappe.db.commit.reset_mock()
		with patch.dict(frappe.local.conf, {"hotel_mcp_enabled": 0, "kamra_mcp_enabled": 0}):
			self.assertTrue(mcp_disabled())
			with self.assertRaisesRegex(frappe.PermissionError, "turned off"):
				unwrap(api.my_connector_credentials)(PROPERTY)
		self.assertEqual(frappe.db.get_value("User", "Administrator", "api_key"), before)
		frappe.db.commit.assert_not_called()


class TestF23FrontDeskRules(SecurityTestCase):
	"""F23: check-out and room-status rules hold on every save path."""

	def room(self):
		return frappe.get_doc("Room", self.f["room"])

	def test_an_attendant_marks_clean_or_dirty_only(self):
		frappe.db.set_value("Room", self.f["room"], "housekeeping_status", "Clean")
		self.as_user(ATTENDANT)
		room = self.room()
		room.housekeeping_status = "Dirty"
		room.save(ignore_permissions=True)
		for status in ("Inspected", "Out of Order"):
			with self.subTest(status=status):
				room = self.room()
				room.housekeeping_status = status
				with self.assertRaisesRegex(frappe.PermissionError, "supervisor"):
					outside_kamra(room.save, ignore_permissions=True)
				frappe.clear_messages()

	def test_a_supervisor_passes_a_room(self):
		frappe.db.set_value("Room", self.f["room"], "housekeeping_status", "Clean")
		self.as_user(SUPERVISOR)
		room = self.room()
		room.housekeeping_status = "Inspected"
		outside_kamra(room.save, ignore_permissions=True)
		self.assertEqual(frappe.db.get_value("Room", self.f["room"], "housekeeping_status"),
		                 "Inspected")

	def test_check_out_is_never_a_status_edit(self):
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "F23",
		                        "last_name": "Guest"}).insert(ignore_permissions=True).name
		res = frappe.get_doc({
			"doctype": "Reservation", "property": PROPERTY, "guest": guest,
			"room_type": self.f["room_type"], "check_in_date": add_days(nowdate(), 1),
			"check_out_date": add_days(nowdate(), 2), "adults": 1, "auto_price": 1,
		}).insert(ignore_permissions=True).name
		frappe.db.set_value("Reservation", res, {"status": "Checked In", "room": self.f["room"]})
		for path in ("Desk form / REST", "Hotel code"):
			with self.subTest(path=path):
				doc = frappe.get_doc("Reservation", res)
				doc.status = "Checked Out"
				save = (lambda d=doc: outside_kamra(d.save, ignore_permissions=True)) \
					if path == "Desk form / REST" else (lambda d=doc: d.save(ignore_permissions=True))
				with self.assertRaisesRegex(frappe.ValidationError, "Use Check out"):
					save()
				frappe.clear_messages()
		self.assertEqual(frappe.db.get_value("Reservation", res, "status"), "Checked In")
