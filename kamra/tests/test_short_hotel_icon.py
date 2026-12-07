"""The hotel's desktop icon says "Hotel" and shows the hotel mark: the hooks
for a new site, patch bizconnect.short_hotel_icon for a site that has the old
icon."""

from __future__ import annotations

import json
import os

import frappe
from frappe.desk.doctype.desktop_icon.desktop_icon import clear_every_users_desktop_icons
from frappe.tests import IntegrationTestCase

from kamra import hooks
from kamra.install import HOTEL_MARK_URL
from kamra.patches.bizconnect.short_hotel_icon import NEW_LABEL, OLD_LABELS, OLD_MARK_URL, execute

OLD_LABEL = "BizConnect.id Hotel"
CHILD = "TEST Hotel Child Icon"
CUSTOM_LABEL = "TEST Front Office"
OWN_FAVICON = "/files/test-own-favicon.png"


def _app_icon(label=OLD_LABEL, logo_url=OLD_MARK_URL):
	return frappe.get_doc(
		{
			"doctype": "Desktop Icon",
			"label": label,
			"icon_type": "App",
			"app": "kamra",
			"link_type": "External",
			"link": "/hotel",
			"icon_source": "Image URL",
			"logo_url": logo_url,
		}
	).insert(ignore_permissions=True)


def _child_icon(parent):
	return frappe.get_doc(
		{
			"doctype": "Desktop Icon",
			"label": CHILD,
			"icon_type": "Link",
			"link_type": "External",
			"link": "/hotel/front-desk",
			"parent_icon": parent,
		}
	).insert(ignore_permissions=True)


class ShortHotelIconTestCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture setup
		# The site's own hotel icon, or any icon called Hotel, would decide what
		# the patch does. tearDown's rollback brings them back.
		frappe.db.delete("Desktop Icon", {"app": "kamra", "icon_type": "App"})
		frappe.db.delete("Desktop Icon", {"name": ("in", (*OLD_LABELS, NEW_LABEL, CHILD, CUSTOM_LABEL))})

	def tearDown(self):
		# Nothing in the test commits, so the rollback restores the icons, the
		# layout and Website Settings; the caches the patch cleared refill.
		frappe.db.rollback()
		clear_every_users_desktop_icons()
		super().tearDown()

	def test_app_icon_gets_short_label_and_new_mark(self):
		_app_icon()
		_child_icon(OLD_LABEL)

		execute()

		self.assertFalse(frappe.db.exists("Desktop Icon", OLD_LABEL))
		icon = frappe.db.get_value("Desktop Icon", NEW_LABEL, ["label", "app", "logo_url"], as_dict=True)
		self.assertEqual((icon.label, icon.app, icon.logo_url), (NEW_LABEL, "kamra", HOTEL_MARK_URL))
		self.assertEqual(frappe.db.get_value("Desktop Icon", CHILD, "parent_icon"), NEW_LABEL)

	def test_every_earlier_app_title_is_renamed(self):
		for label in OLD_LABELS:
			with self.subTest(label=label):
				frappe.db.delete("Desktop Icon", {"app": "kamra", "icon_type": "App"})
				_app_icon(label=label)

				execute()

				self.assertFalse(frappe.db.exists("Desktop Icon", label))
				self.assertEqual(frappe.db.get_value("Desktop Icon", NEW_LABEL, "app"), "kamra")

	def test_label_an_admin_chose_stays(self):
		_app_icon(label=CUSTOM_LABEL)

		execute()

		self.assertFalse(frappe.db.exists("Desktop Icon", NEW_LABEL))
		# the label stays, the image still moves off the removed file
		self.assertEqual(frappe.db.get_value("Desktop Icon", CUSTOM_LABEL, "logo_url"), HOTEL_MARK_URL)

	def test_running_twice_is_harmless(self):
		_app_icon()
		_child_icon(OLD_LABEL)

		execute()
		execute()

		self.assertEqual(
			frappe.get_all("Desktop Icon", filters={"app": "kamra", "icon_type": "App"}, pluck="name"),
			[NEW_LABEL],
		)
		self.assertEqual(frappe.db.get_value("Desktop Icon", NEW_LABEL, "logo_url"), HOTEL_MARK_URL)
		self.assertEqual(frappe.db.get_value("Desktop Icon", CHILD, "parent_icon"), NEW_LABEL)

	def test_icon_called_hotel_already_is_not_merged(self):
		frappe.get_doc({"doctype": "Desktop Icon", "label": NEW_LABEL, "icon_type": "Folder"}).insert(
			ignore_permissions=True
		)
		_app_icon()

		execute()

		# the hotel's icon keeps its label but shows the new mark
		self.assertEqual(frappe.db.get_value("Desktop Icon", OLD_LABEL, "logo_url"), HOTEL_MARK_URL)
		self.assertEqual(frappe.db.get_value("Desktop Icon", NEW_LABEL, "icon_type"), "Folder")

	def test_saved_layout_follows_the_rename(self):
		frappe.db.delete("Desktop Layout", {"user": "Administrator"})
		frappe.get_doc(
			{
				"doctype": "Desktop Layout",
				"user": "Administrator",
				"layout": json.dumps(
					[
						{
							"name": OLD_LABEL,
							"label": OLD_LABEL,
							"icon_type": "App",
							"app": "kamra",
							"logo_url": OLD_MARK_URL,
						},
						{"name": CHILD, "label": CHILD, "icon_type": "Link", "parent_icon": OLD_LABEL},
						{
							"name": "TEST Folder",
							"label": "TEST Folder",
							"icon_type": "Folder",
							"child_icons": [
								{"name": OLD_LABEL, "label": OLD_LABEL, "logo_url": OLD_MARK_URL},
							],
						},
					]
				),
			}
		).insert(ignore_permissions=True)
		_app_icon()
		_child_icon(OLD_LABEL)

		execute()

		app, child, folder = json.loads(frappe.db.get_value("Desktop Layout", "Administrator", "layout"))
		self.assertEqual((app["name"], app["label"], app["logo_url"]), (NEW_LABEL, NEW_LABEL, HOTEL_MARK_URL))
		self.assertEqual((child["name"], child["parent_icon"]), (CHILD, NEW_LABEL))
		# the copy that a parent entry keeps of its child follows too
		self.assertEqual(
			folder["child_icons"], [{"name": NEW_LABEL, "label": NEW_LABEL, "logo_url": HOTEL_MARK_URL}]
		)

	def test_favicon_moves_only_off_the_old_mark(self):
		# no hotel icon at all, as on a site on the Apps screen
		frappe.db.set_single_value("Website Settings", "favicon", OLD_MARK_URL)
		execute()
		self.assertEqual(frappe.db.get_single_value("Website Settings", "favicon"), HOTEL_MARK_URL)

		frappe.db.set_single_value("Website Settings", "favicon", OWN_FAVICON)
		execute()
		self.assertEqual(frappe.db.get_single_value("Website Settings", "favicon"), OWN_FAVICON)

	def test_hooks_point_at_the_hotel_mark(self):
		self.assertTrue(os.path.isfile(frappe.get_app_path("kamra", "public", "hotel-mark.svg")))
		self.assertEqual(hooks.app_title, NEW_LABEL)
		self.assertEqual(hooks.app_logo_url, HOTEL_MARK_URL)
		screen = hooks.add_to_apps_screen[0]
		self.assertEqual((screen["title"], screen["logo"]), (NEW_LABEL, HOTEL_MARK_URL))
