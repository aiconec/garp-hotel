"""Every screen the menu offers a hotel role opens without a permission error.

The menu is frontend/src/lib/apps.ts: an app shows when the user holds its
Property permission (app_<id>), a menu item when they hold the item's own
permission, else one of its roles. These tests read that file, work out
what each hotel role is offered from the role's real permissions
(kamra.api.my_permissions, as whoami hands them to the SPA), and check each
endpoint the screen calls as it opens against that endpoint's own gate:
require_perm / require_roles, or read on a doctype the screen lists through
/api/resource. SCREEN_LOADS was recorded by opening every screen in a
browser as each role. Where a screen calls something only for some users,
the entry says how the screen decides (`Only`).

A role that should not have a screen's data loses the menu entry or the
panel, it is not granted the data: housekeeping attendants work from their
task list (the board shows in-house guests), the desk does not see
attendants' inspection pass rates, tax withheld or the PB1 return.
"""

from __future__ import annotations

import importlib
import os
import re
import unittest
from collections.abc import Callable
from typing import NamedTuple

import frappe

import kamra
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user, make_property

PROP = "UT Screen Access"
# the desk roles a hotel gives its staff, plus a unit owner's login
ROLES = ("Front Desk", "Housekeeping", "Housekeeping Supervisor", "Night Auditor",
         "Finance", "F&B Manager", "Revenue Manager", "Hotel Admin", "Owner")
ADMIN_ROLES = ("Hotel Admin", "System Manager", "Administrator")
# who kamra.notifications.bell answers (components/NotificationBell.tsx)
BELL_ROLES = ("Front Desk", "Night Auditor", "Housekeeping", "Housekeeping Supervisor",
              "Finance", "F&B Manager", "Revenue Manager", *ADMIN_ROLES)
# Receivables.tsx FINANCE; Compliance.tsx APOA_ROLES / PB1_ROLES
FINANCE_ROLES = ("Finance", *ADMIN_ROLES)
PB1_ROLES = ("Finance", *ADMIN_ROLES)
# the ledger doctypes v2.8.7 made read-only for every hotel role
LEDGER_DOCTYPES = ("Folio Ledger Entry", "City Ledger Entry", "Credit Note")


class Res(NamedTuple):
	"""A list the screen reads through /api/resource/<doctype>."""
	doctype: str


class Only(NamedTuple):
	"""Called only when `when(viewer)` holds - the screen checks first."""
	endpoint: str | Res
	when: Callable


def perm(doctype: str, ptype: str) -> Callable:
	"""The screen asks allowed(doctype, ptype) first."""
	return lambda v: v.has(doctype, ptype)


def roles(*names: str) -> Callable:
	"""The screen checks the user's roles against this list first."""
	return lambda v: bool(v.roles & set(names))


def board_says(flag: str) -> Callable:
	"""The Housekeeping Board shows the panel when room_board sets `flag`."""
	return lambda v: bool(v.board()[flag])


# on every page: the shell (AppShell, the bell, the PIN provider, the nags)
SHELL = (
	"kamra.api.whoami", "kamra.api.my_properties", "kamra.apps.my_apps",
	"kamra.assistant.assistant_status", "kamra.tours.tour_state",
	"kamra.languages.enabled_ui_languages", "kamra.public_api.site_info",
	Only("kamra.api.enabled_modules", perm("Property", "view_modules")),
	Only("kamra.api.property_locale", perm("Property", "view_locale")),
	Only("kamra.api.cashier_pin_status", perm("Cashier Session", "use_pin")),
	Only("kamra.notifications.bell", roles(*BELL_ROLES)),
	Only("kamra.health.update_nag", roles(*ADMIN_ROLES)),
	Only("kamra.onboarding.setup_checklist", roles(*ADMIN_ROLES)),
)

# What each screen calls as it opens (menu route -> endpoints). The phone
# app (/hk) is the Housekeeping app's link to /hotel/hk.
SCREEN_LOADS: dict[str, list] = {
	"/": ["kamra.api.front_desk_snapshot", "kamra.dashboards.property_dashboard",
	      "kamra.today_layout.get_today_layout",
	      Only("kamra.booking_requests.booking_requests", perm("Reservation", "handle_stays"))],
	"/accounting-export": ["kamra.accounting.export_invoices"],
	"/activity": ["kamra.agents_api.activity_feed"],
	"/allowances": ["kamra.api.allowance_requests"],
	"/assistant": ["kamra.assistant.list_conversations"],
	"/banquet": [Res("Venue Booking"), "kamra.banquet.banquet_pipeline", "kamra.banquet.banquet_reminders"],
	"/banquet-catalogue": ["kamra.banquet.banquet_catalogue", "kamra.banquet.dish_library"],
	"/banquet-diary": ["kamra.banquet.banquet_calendar"],
	"/banquet-month": ["kamra.banquet.month_availability"],
	"/banquet-registers": ["kamra.banquet.banquet_register"],
	"/billing": [Res("Folio"), "kamra.night_audit.night_audit_history", "kamra.receivables.guests_owing"],
	"/booking-settings/amenities": [Res("Property")],
	"/booking-settings/faq": [Res("Property")],
	"/booking-settings/links": [Res("Property"), "kamra.public_api.showcase",
	                            "kamra.reports.booking_link_sources"],
	"/booking-settings/payments": [Res("Property")],
	"/booking-settings/photos": [Res("Property")],
	"/booking-settings/policies": [Res("Property")],
	"/booking-settings/profile": [Res("Property")],
	"/booking-settings/seo": [Res("Property")],
	"/calendar": ["kamra.api.availability_calendar"],
	"/cash-forecast": ["kamra.books.cash_forecast"],
	"/cashier": ["kamra.cashier.current_session", "kamra.cashier.terminals"],
	"/cashier/board": ["kamra.cashier.terminals", "kamra.cashier.tills_board",
	                   Only("kamra.pos.outlets", perm("POS Order", "take_orders")),
	                   Only("kamra.printing.printers", perm("Kitchen Printer", "print_tickets"))],
	"/cashier/fx": ["kamra.ledger.exchange_history", "kamra.ledger.list_exchange_rates"],
	"/cashier/petty-cash": ["kamra.cashier.petty_cash_report"],
	"/cashier/sessions": ["kamra.cashier.list_sessions"],
	"/channel-manager": [Res("Channel Manager Connection")],
	"/channels": [Res("Channel Provider Connection")],
	"/companies": [Res("Corporate Account"), Res("Rate Plan")],
	"/compliance": ["kamra.api.foreign_guest_register",
	                Only("kamra.api.tax_return", roles(*PB1_ROLES))],
	"/crs": ["kamra.crs.list_itineraries"],
	"/dashboard": ["kamra.dashboards.property_dashboard"],
	"/end-of-day": ["kamra.night_audit.eod_overview", "kamra.night_audit.night_audit_history"],
	"/events": [Res("Corporate Account"), Res("Venue"), Res("Venue Booking")],
	"/experiences": [Res("Experience")],
	"/finish-setup": ["kamra.onboarding.setup_checklist"],
	"/floors": [Res("Floor")],
	"/folio-history": ["kamra.ledger.folio_history"],
	"/go-live": [],
	"/groups": [Res("Corporate Account"), Res("Group Booking")],
	"/guardrails": [Res("Rate Guardrail"), Res("Room Type")],
	"/guests": ["kamra.api.guests_with_stats"],
	"/health": ["kamra.health.system_health"],
	"/hk": ["kamra.api.hk_queue"],
	"/housekeeping": [Res("Housekeeping Task"), Res("Room")],
	"/housekeeping-board": ["kamra.api.room_board", "kamra.housekeeping.room_discrepancies",
	                        Only("kamra.api.hk_staff", board_says("can_supervise")),
	                        Only("kamra.housekeeping.hk_quality", board_says("can_review_quality"))],
	"/in-house": ["kamra.api.front_desk_snapshot"],
	"/ingredients": [Res("Ingredient")],
	"/inventory": ["kamra.pos.outlets"],
	"/kitchen": ["kamra.pos.kitchen_queue", "kamra.pos.outlets", "kamra.printing.printers",
	             "kamra.settings.menu_masters"],
	"/laundry": [Res("Room"), "kamra.laundry.laundry_board", "kamra.laundry.laundry_rates"],
	"/ledgers": ["kamra.ledger.journal_by_transaction_code", "kamra.ledger.ledger_balances"],
	"/long-stay": [Res("Long Stay Discount"), Res("Room Type")],
	# the Guest link (configs.ts lostFoundConfig) needs Guest: read
	"/lost-found": [Res("Lost And Found Item"), Res("Room"),
	                Only(Res("Guest"), perm("Guest", "read"))],
	"/marketplace": ["kamra.marketplace.registry"],
	"/meal-plans": [Res("Meal Plan")],
	"/menu-items": [Res("Menu Item"), Res("POS Outlet"), "kamra.settings.menu_masters"],
	"/ota-mappings": [Res("Channel Manager Connection"), Res("Channel Room Mapping"),
	                  Res("Rate Plan"), Res("Room Type")],
	"/outlets": [Res("POS Outlet")],
	"/owner": ["kamra.dashboards.owner_snapshot"],
	"/packages": [Res("Holiday Package"), Res("Room Type")],
	"/payables": ["kamra.payables.payables_aging", "kamra.payables.vendor_bills",
	              "kamra.payables.vendors"],
	"/pos": ["kamra.pos.in_house_rooms", "kamra.pos.outlets"],
	"/pos-dashboard": ["kamra.pos.outlets"],
	"/printers": ["kamra.pos.outlets", "kamra.printing.printers"],
	"/profit-and-loss": ["kamra.books.profit_and_loss"],
	"/rate-calendar": ["kamra.rates.rate_calendar"],
	"/rate-plans": [Res("Rate Plan")],
	"/rate-restrictions": [Res("Rate Plan"), Res("Rate Restriction"), Res("Room Type")],
	"/reason-codes": [Res("Reason Code")],
	"/receivables": ["kamra.receivables.ar_accounts",
	                 Only("kamra.receivables.withheld_tax", roles(*FINANCE_ROLES))],
	"/recreation": [Res("Reservation"), "kamra.recreation.desk"],
	"/reports": [],
	"/reservations": [Res("Reservation")],
	"/room-blocks": [Res("Room"), Res("Room Block")],
	"/room-board": ["kamra.rooms.rooms_board"],
	"/room-types": [Res("Room Type")],
	"/rooms": [Res("Floor"), Res("Room"), Res("Room Type")],
	"/seasons": [Res("Room Type"), Res("Season")],
	"/settings/booking-engine": ["kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/events": ["kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/finance": ["kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/fnb": ["kamra.api.localization_countries", "kamra.printing.printers",
	                  "kamra.settings.settings_schema"],
	"/settings/front-desk": ["kamra.api.localization_countries", "kamra.night_audit.night_audit_schedule",
	                         "kamra.settings.settings_schema", "kamra.sop.get_sop_template",
	                         "kamra.sop.list_sops"],
	"/settings/general": ["kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/housekeeping": ["kamra.api.localization_countries", "kamra.laundry.laundry_rates",
	                           "kamra.settings.settings_schema"],
	"/settings/operations": ["kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/revenue": [Res("Room Type"), "kamra.api.hurdle_rates",
	                      "kamra.api.localization_countries", "kamra.settings.settings_schema"],
	"/settings/staff": ["kamra.api.localization_countries", "kamra.settings.settings_schema",
	                    "kamra.staff.list_staff", "kamra.staff.staff_roles"],
	"/shifts": [Res("Shift Handover"), Res("User")],
	"/tape": ["kamra.api.tape_chart"],
	"/tickets": [Res("Room"), "kamra.tickets.ticket_assignees", "kamra.tickets.tickets_search"],
	"/transaction-codes": [Res("Property"), Res("Transaction Code")],
	"/travel-agents": [Res("Travel Agent")],
	# admins manage owners; an owner's own pages are the portal and overview
	"/unit-owners": [Only("kamra.owners.desk", roles(*ADMIN_ROLES)),
	                 Only("kamra.owners.my_overview", roles("Owner")),
	                 Only("kamra.owners.my_portal", roles("Owner"))],
	"/venues": [Res("Venue")],
	"/vouchers": [Res("Discount Voucher")],
	"/whatsapp": ["kamra.whatsapp.threads"],
}


# --- the menu, as frontend/src/lib/apps.ts declares it ----------------------------------

APPS_TS = os.path.join(os.path.dirname(kamra.__file__), "..", "frontend", "src", "lib", "apps.ts")


def _strings(text: str) -> list[str]:
	return re.findall(r'"([^"]+)"', text)


def read_menu() -> list[dict]:
	"""[{id, roles, items: [{to, perm, roles}]}] from apps.ts. An item is a
	flat object literal; a link to the phone app (/hotel/hk) counts as /hk."""
	with open(APPS_TS, encoding="utf-8") as f:  # nosemgrep: frappe-security-file-traversal -- the app's own source, fixed path
		src = f.read()
	body = src[src.index("export const APPS"):src.index("/** Which app owns a path")]
	apps = []
	for chunk in re.split(r"\n  \{\n    id: ", body)[1:]:
		head, items = chunk.split("items:", 1)
		app = {"id": re.match(r'"([^"]+)"', chunk).group(1),
		       "roles": _strings(re.search(r"roles:\s*\[([^\]]*)\]", head).group(1)),
		       "items": []}
		for m in re.finditer(r"\{([^{}]*)\}", items):
			item = m.group(1)
			to = re.search(r'\bto:\s*"([^"]+)"', item)
			href = re.search(r'\bhref:\s*"/hotel(/[^"]+)"', item)
			if not (to or href):
				continue
			gate = re.search(r'\bperm:\s*\[\s*"([^"]+)",\s*"([^"]+)"\s*\]', item)
			item_roles = re.search(r"\broles:\s*\[([^\]]*)\]", item)
			app["items"].append({
				"to": (to or href).group(1),
				"perm": gate.groups() if gate else None,
				"roles": _strings(item_roles.group(1)) if item_roles else None,
			})
		apps.append(app)
	return apps


def _endpoint(dotted: str):
	module, name = dotted.rsplit(".", 1)
	return getattr(importlib.import_module(module), name)


class Viewer:
	"""One signed-in role: what it holds, what the menu offers it, and whether
	an endpoint's gate lets it in."""

	def __init__(self, user: str, menu: list[dict]):
		from kamra.api import my_permissions

		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the role under test
		self.user = user
		self.roles = set(frappe.get_roles(user))
		self.can = my_permissions()
		self._board = None
		self.apps = [a for a in menu
		             if self.has("Property", "app_" + a["id"].replace("-", "_"))]
		self.offered = []
		for app in self.apps:
			for item in app["items"]:
				if self.sees(item) and item["to"] not in self.offered:
					self.offered.append(item["to"])

	def has(self, doctype: str, ptype: str) -> bool:
		return ptype in self.can.get(doctype, [])

	def sees(self, item: dict) -> bool:
		"""apps.ts itemVisible: the item's permission, else its role list."""
		if item["perm"]:
			return self.has(*item["perm"])
		return not item["roles"] or bool(self.roles & set(item["roles"]))

	def home(self, app: dict) -> str | None:
		"""apps.ts appHome: the first page of the app this user may see."""
		return next((i["to"] for i in app["items"] if self.sees(i)), None)

	def board(self) -> dict:
		if self._board is None:
			from kamra.api import room_board
			self._board = room_board(PROP)
		return self._board

	def admits(self, endpoint: str | Res) -> bool:
		"""Would the endpoint's own gate let this user in?"""
		if isinstance(endpoint, Res):
			# /api/resource lists need read, or select (Frappe's get_list)
			return any(frappe.has_permission(endpoint.doctype, p) for p in ("read", "select"))
		fn = _endpoint(endpoint)
		gate = getattr(fn, "_kamra_perm", None)
		if gate:
			return frappe.has_permission(*gate, ignore_share_permissions=True)
		allowed = getattr(fn, "_kamra_roles", None)
		# no role gate: any signed-in user, the function decides the rest
		return allowed is None or bool(self.roles & set(allowed))


def _entries(entries) -> list[tuple[str | Res, Callable | None]]:
	return [(e.endpoint, e.when) if isinstance(e, Only) else (e, None) for e in entries]


def _name(endpoint: str | Res) -> str:
	return f"/api/resource/{endpoint.doctype}" if isinstance(endpoint, Res) else endpoint


class RoleScreenAccessTestCase(AuditTestCase):
	properties = (PROP,)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not os.path.exists(APPS_TS):
			raise unittest.SkipTest("the frontend source is not in this checkout")
		cls.menu = read_menu()

	def setUp(self):
		super().setUp()
		make_property(PROP, country="Indonesia", currency="IDR")
		self.users = {r: ensure_user(f"ut-screens-{r.lower().replace(' ', '-').replace('&', 'and')}"
		                             "@kamra.local", [r]) for r in ROLES}

	def viewer(self, role: str) -> Viewer:
		return Viewer(self.users[role], self.menu)

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
		super().tearDown()

	# --- the menu was read ------------------------------------------------------------

	def test_the_menu_is_read_from_apps_ts(self):
		apps = {a["id"]: a for a in self.menu}
		self.assertGreaterEqual(len(apps), 9)
		self.assertIn("/", [i["to"] for i in apps["front-desk"]["items"]])
		board = next(i for i in apps["housekeeping"]["items"] if i["to"] == "/housekeeping-board")
		self.assertEqual(board["perm"], ("Room", "view_board"))
		self.assertIn("/hk", [i["to"] for i in apps["housekeeping"]["items"]])

	def test_every_offered_screen_is_listed_here(self):
		"""A new menu entry needs its load calls in SCREEN_LOADS."""
		offered = {route for role in ROLES for route in self.viewer(role).offered}
		self.assertEqual(sorted(offered - set(SCREEN_LOADS)), [])

	# --- what each role is offered loads ------------------------------------------------

	def test_every_screen_a_role_is_offered_loads_for_it(self):
		refused = []
		for role in ROLES:
			v = self.viewer(role)
			for route, entries in [("(every page)", SHELL)] + [(r, SCREEN_LOADS[r]) for r in v.offered]:
				for endpoint, when in _entries(entries):
					if when is not None and not when(v):
						continue
					if not v.admits(endpoint):
						refused.append(f"{role}: {route} calls {_name(endpoint)}")
		self.assertEqual(refused, [], "a screen offered to a role is refused to it")

	def test_each_app_opens_on_a_screen_the_role_is_offered(self):
		"""The switcher, the launcher and search open an app on appHome."""
		for role in ROLES:
			v = self.viewer(role)
			for app in v.apps:
				self.assertIn(v.home(app), v.offered, f"{role}: {app['id']}")
		hk = self.viewer("Housekeeping")
		housekeeping = next(a for a in hk.apps if a["id"] == "housekeeping")
		self.assertEqual(hk.home(housekeeping), "/housekeeping")
		self.assertNotIn("/housekeeping-board", hk.offered)

	# --- the screens that were refused --------------------------------------------------

	def test_housekeeping_logs_lost_property_without_the_guest_register(self):
		for role in ("Housekeeping", "Housekeeping Supervisor"):
			v = self.viewer(role)
			self.assertIn("/lost-found", v.offered)
			frappe.get_list("Lost And Found Item", filters={"property": PROP})
			frappe.get_doc({"doctype": "Lost And Found Item", "property": PROP,
			                "condition": "Found", "item_description": "UT umbrella",
			                "found_on": frappe.utils.nowdate()}).insert()
			self.assertFalse(v.has("Guest", "read"))
			with self.assertRaises(frappe.PermissionError):
				frappe.get_list("Guest")

	def test_the_board_shows_inspection_quality_only_to_whom_hk_quality_admits(self):
		from kamra.housekeeping import hk_quality

		desk = self.viewer("Front Desk")
		self.assertIn("/housekeeping-board", desk.offered)
		self.assertTrue(desk.board()["can_supervise"])
		self.assertFalse(desk.board()["can_review_quality"])
		with self.assertRaises(frappe.PermissionError):
			hk_quality(PROP)
		for role in ("Housekeeping Supervisor", "Hotel Admin"):
			self.assertTrue(self.viewer(role).board()["can_review_quality"], role)
			hk_quality(PROP)
		# the AI agent keeps both (it is not a menu user)
		frappe.set_user(ensure_user("ut-screens-agent@kamra.local", ["Hotel Agent"]))  # nosemgrep: frappe-setuser -- the agent
		from kamra.api import room_board
		self.assertTrue(room_board(PROP)["can_review_quality"])

	def test_the_desk_does_not_load_finance_only_panels(self):
		from kamra.api import foreign_guest_register, tax_return
		from kamra.receivables import withheld_tax

		desk = self.viewer("Front Desk")
		self.assertIn("/compliance", desk.offered)
		self.assertIn("/receivables", desk.offered)
		foreign_guest_register(PROP, "2031-03-01", "2031-03-02")
		for refused in (lambda: tax_return(PROP, "2031-03-01", "2031-03-02"),
		                lambda: withheld_tax(PROP)):
			with self.assertRaises(frappe.PermissionError):
				refused()

	def test_the_night_auditor_is_not_offered_recreation_or_compliance(self):
		from kamra.recreation import desk

		night = self.viewer("Night Auditor")
		self.assertNotIn("/recreation", night.offered)
		self.assertNotIn("/compliance", night.offered)
		self.assertIn("/end-of-day", night.offered)
		with self.assertRaises(frappe.PermissionError):
			desk(PROP)

	# --- nothing was widened ------------------------------------------------------------

	def test_housekeeping_still_cannot_take_money_or_change_settings(self):
		from kamra.api import add_folio_payment
		from kamra.settings import save_settings, settings_schema

		self.viewer("Housekeeping")
		with self.assertRaises(frappe.PermissionError):
			add_folio_payment(folio="UT-NO-FOLIO", mode="Cash", amount=1)
		with self.assertRaises(frappe.PermissionError):
			save_settings(PROP, "general", {})
		self.assertEqual(settings_schema(PROP)["modules"], [])

	def test_no_hotel_role_writes_ledger_records(self):
		for role in (*ROLES, "Hotel Agent"):
			frappe.set_user(ensure_user(  # nosemgrep: frappe-setuser -- the role under test
				f"ut-screens-ledger-{role.lower().replace(' ', '-').replace('&', 'and')}@kamra.local",
				[role]))
			for doctype in LEDGER_DOCTYPES:
				for ptype in ("write", "create", "delete"):
					self.assertFalse(frappe.has_permission(doctype, ptype), f"{role}: {ptype} {doctype}")
