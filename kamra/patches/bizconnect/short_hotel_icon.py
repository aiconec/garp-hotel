"""Give the hotel's desktop icon the short label "Hotel" and the hotel mark.

The app title is the desktop icon's label, and it is now "Hotel" instead of
"BizConnect.id Hotel", which was too long for a tile. The mark moved from
/assets/kamra/kamra-mark.svg to /assets/kamra/hotel-mark.svg. Desk makes the
app's icon only once per site, so a site that already has one keeps the old
label and an image link that no longer resolves until this runs.

- The app's icon is renamed to "Hotel" when it still has a label that an
  app title gave it. A label that an admin chose stays. The label is the
  icon's name, so rename_doc also sets the label and moves the child icons'
  parent_icon.
  When another icon already holds "Hotel", the hotel's icon keeps its label
  and only its image changes; the two are not merged.
- A saved grid layout copies each icon and is matched to the live icons by
  name or label, so its copy of the hotel's icon is renamed too. Otherwise
  that user's grid would drop the icon.
- An icon, a layout entry or a site image that holds the old mark gets the
  new one. A value that someone else set stays.

A site on the Apps screen holds no Desktop Icon rows; there only the site
images can change. Idempotent.
"""

import json

import frappe
from frappe.website.utils import clear_cache

from kamra.install import HOTEL_MARK_URL

APP = "kamra"
NEW_LABEL = "Hotel"
# every app title this app has had; Desk named the icon after the one it found
OLD_LABELS = ("BizConnect.id Hotel", "GARP Hotel", "Kamra")
OLD_MARK_URL = "/assets/kamra/kamra-mark.svg"

# Site images that install, first boot or an admin could have set to the mark.
SITE_IMAGES = (
	("Website Settings", "favicon"),
	("Website Settings", "app_logo"),
	("Website Settings", "splash_image"),
	("Navbar Settings", "app_logo"),
)


def execute():
	# The icon grid is retiring (frappe/desk/RETIRING.md); once its doctypes
	# are gone there is nothing of it to fix.
	if frappe.db.exists("DocType", "Desktop Icon"):
		fix_desktop_icons()
	if point_site_images_at_new_mark():
		# the navbar logo also reaches Desk through each user's cached boot
		frappe.cache.delete_key("bootinfo")
		clear_cache()


def fix_desktop_icons():
	from frappe.desk.doctype.desktop_icon.desktop_icon import clear_every_users_desktop_icons

	renamed = rename_app_icons()
	icons_changed = point_icons_at_new_mark()
	layouts_changed = update_saved_layouts(renamed)
	if renamed or icons_changed or layouts_changed:
		clear_every_users_desktop_icons()


def rename_app_icons() -> dict[str, str]:
	"""Rename the app's icon to NEW_LABEL; return {old name: new name}."""
	renamed = {}
	app_icons = frappe.get_all(
		"Desktop Icon",
		filters={"app": APP, "icon_type": "App", "name": ("in", OLD_LABELS)},
		pluck="name",
	)
	for name in app_icons:
		# names compare without case in MariaDB, so "hotel" holds the label too
		if frappe.db.exists("Desktop Icon", NEW_LABEL):
			print(f"Desktop Icon {name!r} keeps its label: another icon is already called {NEW_LABEL!r}")
			continue
		# Desktop Icon has no global search fields, so there is nothing to rebuild
		frappe.rename_doc("Desktop Icon", name, NEW_LABEL, force=True, show_alert=False, rebuild_search=False)
		renamed[name] = NEW_LABEL
	return renamed


def point_icons_at_new_mark() -> bool:
	stale = frappe.get_all("Desktop Icon", filters={"logo_url": OLD_MARK_URL}, pluck="name")
	for name in stale:
		frappe.db.set_value("Desktop Icon", name, "logo_url", HOTEL_MARK_URL)
	return bool(stale)


def update_saved_layouts(renamed: dict[str, str]) -> bool:
	if not frappe.db.exists("DocType", "Desktop Layout"):
		return False

	changed = False
	for row in frappe.get_all("Desktop Layout", fields=["name", "layout"]):
		try:
			layout = json.loads(row.layout or "[]")
		except json.JSONDecodeError:
			# the grid cannot read this layout either; leave it to its user
			print(f"Desktop Layout {row.name!r} is not JSON and is left as it is")
			continue
		if isinstance(layout, list) and update_layout_entries(layout, renamed):
			frappe.db.set_value("Desktop Layout", row.name, "layout", json.dumps(layout))
			changed = True
	return changed


def update_layout_entries(layout: list, renamed: dict[str, str]) -> bool:
	"""Rename the icon in a saved layout as rename_doc does in the table."""
	changed = False
	for entry in layout:
		if not isinstance(entry, dict):
			continue
		for field in ("name", "label", "parent_icon"):
			if entry.get(field) in renamed:
				entry[field] = renamed[entry[field]]
				changed = True
		if entry.get("logo_url") == OLD_MARK_URL:
			entry["logo_url"] = HOTEL_MARK_URL
			changed = True
		# a parent entry also holds copies of its children
		children = entry.get("child_icons")
		if isinstance(children, list) and update_layout_entries(children, renamed):
			changed = True
	return changed


def point_site_images_at_new_mark() -> bool:
	changed = False
	for doctype, field in SITE_IMAGES:
		if not frappe.get_meta(doctype).has_field(field):
			continue
		if frappe.db.get_single_value(doctype, field) == OLD_MARK_URL:
			frappe.db.set_single_value(doctype, field, HOTEL_MARK_URL)
			changed = True
	return changed
