"""Guest-facing booking engine API - the only allow_guest surface.

Read: property showcase + live availability with real quotes.
Write: one endpoint, create a Website booking. Everything else stays
behind auth. Money still comes only from the pricing engine.
"""

import hashlib
import hmac
import math
import re
import secrets

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import (
	add_days, add_to_date, cint, date_diff, escape_html, flt, get_datetime,
	getdate, now_datetime, nowdate,
)

from kamra.authz import act_as
from kamra.booking_slugs import resolve_public_slug, slugify
from kamra.install import AGENT_EMAIL
from kamra.site_conf import site_conf

# Anonymous bookings: how long a stay may be and how far ahead it may start.
# A hotel can change either in site_config (hotel_public_max_nights,
# hotel_public_max_days_ahead).
PUBLIC_MAX_NIGHTS = 30
PUBLIC_MAX_DAYS_AHEAD = 400
# A website booking with nothing to pay online holds its room this long while
# the guest enters the code we email them; unconfirmed holds are released by
# reservation_state.expire_holds.
VERIFY_MINUTES = 30
VERIFY_MAX_TRIES = 5
# Nobody has paid or been verified when an anonymous booking takes its room,
# so those bookings are rationed. Each cap can be changed in site_config
# (hotel_public_max_open_per_contact, hotel_public_max_bookings_per_ip_day,
# hotel_public_max_unconfirmed_per_ip, hotel_public_max_unconfirmed,
# hotel_public_max_room_nights_per_contact, hotel_public_max_unguaranteed).
PUBLIC_MAX_OPEN_PER_CONTACT = 3      # open website bookings per phone or email
PUBLIC_MAX_ROOM_NIGHTS_PER_CONTACT = 30  # nights booked per phone or email, 24 h
PUBLIC_MAX_BOOKINGS_PER_IP_DAY = 10  # new website bookings per address, 24 h
PUBLIC_MAX_UNCONFIRMED_PER_IP = 3    # unverified / unpaid holds per address
PUBLIC_UNCONFIRMED_SHARE = 0.5       # of a property's rooms, at least 3
PUBLIC_UNGUARANTEED_SHARE = 0.5      # of its rooms on any one night, at least 3
UNCONFIRMED_STATUSES = ("Held", "Pending Payment")
# what an anonymous caller is told when a booking is refused for who they
# are (a blacklisted number): neither who, nor why, nor that they are listed
PUBLIC_REFUSAL = "We can't take this booking online. Please contact the hotel."
# mailboxes that ignore dots in the name (and googlemail.com is gmail.com)
DOTLESS_MAIL_DOMAINS = ("gmail.com", "googlemail.com")


def _assert_publicly_bookable(prop, check_in_date: str, check_out_date: str,
                              room_type: str | None = None):
	"""The booking page may only sell what the hotel has switched on, for a
	sane stay. Desk and OTA bookings never come through here."""
	if cint(prop.get("disabled")) or not cint(prop.get("booking_engine_enabled")):
		frappe.throw("Online booking isn't available for this property.")
	if room_type:
		rt = frappe.db.get_value("Room Type", room_type,
		                         ["property", "disabled"], as_dict=True)
		if not rt or rt.property != prop.name or cint(rt.disabled):
			frappe.throw("This room type can't be booked online.")
	nights = date_diff(check_out_date, check_in_date)
	max_nights = cint(site_conf("public_max_nights") or PUBLIC_MAX_NIGHTS)
	if nights < 1:
		frappe.throw("Check-out must be after check-in.")
	if nights > max_nights:
		frappe.throw(f"Stays longer than {max_nights} nights: please contact the hotel.")
	ahead = cint(site_conf("public_max_days_ahead") or PUBLIC_MAX_DAYS_AHEAD)
	if date_diff(check_in_date, nowdate()) > ahead:
		frappe.throw("Bookings that far ahead aren't open yet: please contact the hotel.")


def _contact_keys(phone: str | None, email: str | None) -> set[str]:
	"""A phone and an email in the form two spellings of the same contact
	share: the last 9 digits ("+62 812-3456-7890" and "081234567890"), and
	the mailbox without its "+tag" - and, for Gmail, without dots, since
	h.o.t.e.l@gmail.com and hotel@googlemail.com reach the same inbox."""
	keys = set()
	digits = re.sub(r"\D", "", phone or "")
	if len(digits) >= 7:
		keys.add("p:" + digits[-9:])
	local, _, domain = (email or "").strip().lower().partition("@")
	if local and domain:
		local = local.split("+", 1)[0]
		if domain in DOTLESS_MAIL_DOMAINS:
			local, domain = local.replace(".", ""), DOTLESS_MAIL_DOMAINS[0]
		keys.add(f"e:{local}@{domain}")
	return keys


def _ip_bookings_key() -> str | None:
	ip = getattr(frappe.local, "request_ip", None)
	return f"kamra:public_bookings:{ip}" if ip else None


def _recent_ip_bookings() -> list:
	"""[timestamp, reservation] for this address's website bookings of the
	last 24 hours."""
	key = _ip_bookings_key()
	if not key:
		return []
	since = add_to_date(now_datetime(), hours=-24)
	return [r for r in (frappe.cache.get_value(key) or [])
	        if get_datetime(r[0]) > since]


def _note_ip_booking(reservation: str) -> None:
	key = _ip_bookings_key()
	if key:
		frappe.cache.set_value(
			key, [*_recent_ip_bookings(), [str(now_datetime()), reservation]],
			expires_in_sec=24 * 3600)


def _busiest_unguaranteed_night(property: str, check_in_date: str,
                                check_out_date: str) -> int:
	"""The most rooms that website bookings nobody has paid for take on any
	night of this stay: holds waiting for their code or payment, and
	confirmed pay-at-hotel bookings that haven't arrived."""
	rows = frappe.db.sql(
		"""SELECT check_in_date, check_out_date FROM `tabReservation`
		   WHERE property = %(p)s AND source = 'Website'
		     AND (status IN ('Held', 'Pending Payment')
		          OR (status = 'Confirmed' AND COALESCE(advance_paid, 0) <= 0))
		     AND check_in_date < %(co)s AND check_out_date > %(ci)s""",
		{"p": property, "ci": check_in_date, "co": check_out_date}, as_dict=True)
	busiest = 0
	for i in range(max(date_diff(check_out_date, check_in_date), 1)):
		night = getdate(add_days(check_in_date, i))
		busiest = max(busiest, sum(
			1 for r in rows
			if getdate(r.check_in_date) <= night < getdate(r.check_out_date)))
	return busiest


def _assert_booking_quota(property: str, phone: str, email: str,
                          check_in_date: str, check_out_date: str,
                          booked_rooms: int = 1) -> None:
	"""An anonymous caller can take rooms off sale (and off the OTAs) with
	nothing but an email address, so how many unguaranteed website bookings
	one address, one contact and one property can have open is capped. Real
	guests stay far below every cap; larger parties book through the hotel.
	`booked_rooms` is how many rooms this booking asks for."""
	busy = "Online booking is busy right now. Please try again in a few minutes or contact the hotel."
	rooms = frappe.db.count("Room", {"property": property})

	# one address: bookings per day, and holds nobody has verified or paid yet
	recent = _recent_ip_bookings()
	if len(recent) >= cint(site_conf("public_max_bookings_per_ip_day")
	                       or PUBLIC_MAX_BOOKINGS_PER_IP_DAY):
		frappe.throw("That's the most bookings we can take online from one "
		             "connection in a day. Please contact the hotel.")
	if recent and frappe.db.count("Reservation", {
			"name": ("in", [r[1] for r in recent]),
			"status": ("in", UNCONFIRMED_STATUSES)}) >= cint(
				site_conf("public_max_unconfirmed_per_ip")
				or PUBLIC_MAX_UNCONFIRMED_PER_IP):
		frappe.throw("Please confirm or pay for the bookings you've just "
		             "made before making another.")

	# one property: holds that nobody has verified or paid yet
	cap = cint(site_conf("public_max_unconfirmed")) or max(3, math.ceil(
		rooms * PUBLIC_UNCONFIRMED_SHARE))
	if frappe.db.count("Reservation", {
			"property": property, "source": "Website",
			"status": ("in", UNCONFIRMED_STATUSES)}) >= cap:
		frappe.throw(busy)
	# ...and on each night, rooms taken by website bookings with nothing paid:
	# an emailed code confirms a pay-at-hotel booking, and from then on it
	# holds its room until the guest arrives (or the no-show audit)
	cap = cint(site_conf("public_max_unguaranteed")) or max(3, math.ceil(
		rooms * PUBLIC_UNGUARANTEED_SHARE))
	if _busiest_unguaranteed_night(property, check_in_date, check_out_date) + booked_rooms > cap:
		frappe.throw(_("Online booking for these dates is full. Please contact the hotel to book."))

	# one contact: open website bookings that haven't arrived yet, and the
	# room-nights it booked in the last day
	mine = _contact_keys(phone, email)
	open_rows = frappe.db.sql(
		"""SELECT g.phone, g.email, r.check_in_date, r.check_out_date, r.creation
		   FROM `tabReservation` r
		   JOIN `tabGuest` g ON g.name = r.guest
		   WHERE r.source = 'Website'
		     AND r.status IN ('Held', 'Pending Payment', 'Confirmed', 'Requested')
		     AND r.check_out_date >= %s
		   ORDER BY r.creation DESC LIMIT 2000""",
		(nowdate(),), as_dict=True)
	same = [row for row in open_rows
	        if mine & _contact_keys(row.phone, row.email)]
	if len(same) >= cint(site_conf("public_max_open_per_contact")
	                     or PUBLIC_MAX_OPEN_PER_CONTACT):
		frappe.throw("You already have bookings open with this phone or "
		             "email. Please contact the hotel to book more rooms.")
	since = add_to_date(now_datetime(), hours=-24)
	room_nights = date_diff(check_out_date, check_in_date) * booked_rooms + sum(
		date_diff(row.check_out_date, row.check_in_date)
		for row in same if get_datetime(row.creation) > since)
	if room_nights > cint(site_conf("public_max_room_nights_per_contact")
	                      or PUBLIC_MAX_ROOM_NIGHTS_PER_CONTACT):
		frappe.throw(_("That's more nights than we can hold online for one guest "
		               "in a day. Please contact the hotel to book."))


def _room_type_filters(property: str, listing_slug: str | None = None,
                       location_slug: str | None = None) -> dict:
	filters: dict = {"property": property, "disabled": 0}
	if listing_slug:
		filters["listing_slug"] = listing_slug
	if location_slug:
		filters["location_slug"] = location_slug
	return filters


def _room_type_payload(rt) -> dict:
	return {
		"name": rt.name,
		"room_type_name": rt.room_type_name,
		"listing_slug": rt.get("listing_slug"),
		"location_slug": rt.get("location_slug"),
		"description": rt.description,
		"base_price": float(rt.base_price),
		"base_occupancy": rt.base_occupancy,
		"adults_capacity": rt.adults_capacity,
		"children_capacity": rt.children_capacity,
		"max_total_occupants": int(rt.get("max_total_occupants") or 0),
		"bed_type": rt.bed_type,
		"room_view": rt.room_view,
		"room_category": rt.get("room_category"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", rt.amenities or "") if a.strip()],
		"media": [
			{"media_type": m.media_type, "url": m.url, "caption": m.caption}
			for m in (rt.get("media") or [])
		],
		"location_name": rt.get("location_name"),
		"location_address": rt.get("location_address"),
		"google_maps_url": rt.get("google_maps_url"),
		"latitude": rt.get("latitude"),
		"longitude": rt.get("longitude"),
	}


def _tracking_ids(prop) -> dict:
	"""Checked again on the way out: a value written past validate() is dropped."""
	from kamra.kamra.doctype.property.property import TRACKING_IDS

	return {field: value if pattern.fullmatch(value := prop.get(field) or "") else None
	        for field, pattern in TRACKING_IDS.items()}


def _property_payload(prop) -> dict:
	return {
		"name": prop.name,
		"property_name": prop.property_name,
		"property_slug": prop.get("page_slug") or slugify(prop.property_name),
		"description": prop.get("showcase_description"),
		"permit_id": prop.get("permit_id"),
		"logo_url": prop.get("logo_url"),
		"hero_image": prop.get("hero_image"),
		"brand_accent": prop.get("brand_accent") or "Emerald",
		"star_category": prop.get("star_category"),
		"address_line": prop.address_line,
		"city": prop.city, "state": prop.state,
		"pincode": prop.pincode,
		"country": prop.get("country") or "",
		# for the booking page's schema.org markup (prices and address)
		"currency": prop.get("currency") or "",
		"country_code": ((frappe.db.get_value("Country", prop.get("country"), "code")
		                  if prop.get("country") else "") or "").upper(),
		"phone": prop.phone, "email": prop.email,
		"website": prop.website,
		"google_reviews_url": prop.get("google_reviews_url"),
		"tripadvisor_url": prop.get("tripadvisor_url"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", prop.get("property_amenities") or "") if a.strip()],
		"checkin_time": str(prop.checkin_time or ""),
		"checkout_time": str(prop.checkout_time or ""),
		"privacy_contact": prop.get("privacy_contact") or prop.email or prop.phone,
		"guest_retention_months": prop.get("guest_retention_months") or 0,
		"driving_directions": prop.get("driving_directions"),
		"latitude": prop.get("latitude"),
		"longitude": prop.get("longitude"),
		"gallery": [
			{"url": m.url, "caption": m.caption}
			for m in (prop.get("gallery") or [])
		],
		"faqs": [
			{"question": f.question, "answer": f.answer}
			for f in (prop.get("faqs") or [])
		],
		"house_rules": prop.get("house_rules"),
		"pets_policy": prop.get("pets_policy"),
		"children_policy": prop.get("children_policy"),
		"extra_bed_policy": prop.get("extra_bed_policy"),
		"meta_title": prop.get("meta_title"),
		"meta_description": prop.get("meta_description"),
		"og_image": prop.get("og_image"),
		"page_slug": prop.get("page_slug"),
		**_tracking_ids(prop),
		"booking_engine_enabled": prop.get("booking_engine_enabled"),
		"payment_mode": prop.get("booking_payment_mode") or "Pay at hotel",
		"advance_percent": float(prop.get("advance_percent") or 0),
		"registration_fee": float(prop.get("registration_fee") or 0),
		"cleaning_fee": float(prop.get("cleaning_fee") or 0),
		"pets_allowed": int(prop.get("pets_allowed") or 0),
		"pet_charge": float(prop.get("pet_charge") or 0),
		"pet_charge_basis": prop.get("pet_charge_basis") or "Per stay",
		"security_deposit_amount": float(prop.get("security_deposit_amount") or 0),
		"minimum_nights": int(prop.get("minimum_nights") or 1),
		"free_cancel_days": int(prop.get("free_cancel_days") or 0),
		"cancellation_fee": prop.get("cancellation_fee") or "None",
		"has_cancellation_tiers": bool(prop.get("cancellation_tiers")),
		"booking_mode": prop.get("booking_mode") or "Instant",
		"property_kind": prop.get("property_kind") or "Hotel",
	}


def _build_locations(prop, room_types: list[dict]) -> list[dict]:
	"""Group room types into shareable site/property cards for the catalog."""
	locations = []
	seen = {}
	for rt in room_types:
		key = rt["location_slug"] or rt["location_name"] or "__property__"
		if key not in seen:
			cover = None
			for m in rt.get("media") or []:
				if m.get("url"):
					cover = m["url"]
					break
			seen[key] = {
				"name": rt["location_name"] or prop.property_name,
				"slug": rt["location_slug"] or None,
				"address": rt["location_address"] or prop.address_line,
				"google_maps_url": rt["google_maps_url"],
				"latitude": rt["latitude"] if rt["location_name"] else prop.get("latitude"),
				"longitude": rt["longitude"] if rt["location_name"] else prop.get("longitude"),
				"phone": prop.get("phone"),
				"cover_image": cover or prop.get("hero_image"),
				"city": prop.city,
				"state": prop.state,
				"room_types": [],
				"listing_count": 0,
				"from_rate": rt["base_price"],
			}
			locations.append(seen[key])
		seen[key]["room_types"].append(rt["name"])
		seen[key]["listing_count"] = len(seen[key]["room_types"])
		seen[key]["from_rate"] = min(seen[key]["from_rate"], rt["base_price"])
		if not seen[key].get("cover_image"):
			for m in rt.get("media") or []:
				if m.get("url"):
					seen[key]["cover_image"] = m["url"]
					break
		# Prefer a maps pin from any listing that has one.
		if not seen[key].get("google_maps_url") and rt.get("google_maps_url"):
			seen[key]["google_maps_url"] = rt["google_maps_url"]
		if seen[key].get("latitude") is None and rt.get("latitude") is not None:
			seen[key]["latitude"] = rt["latitude"]
			seen[key]["longitude"] = rt["longitude"]
	return locations


@frappe.whitelist(allow_guest=True)
def catalog_index(property_slug: str | None = None):
	"""Entry point for /book — how many properties, sites, or listings to show.

	Several properties live: mode "properties" lists them, and the guest
	picks one - /book?property=<slug> (or /stay/<slug>) calls back with
	that property's slug and gets its own sites / listings / catalog."""
	from kamra.booking_slugs import property_for_slug

	if property_slug:
		chosen = property_for_slug(property_slug)
		if not chosen:
			frappe.throw("Property not found.", frappe.DoesNotExistError)
		properties = [frappe._dict(name=chosen)]
	else:
		properties = frappe.get_all(
			"Property",
			filters={"booking_engine_enabled": 1, "disabled": 0},
			fields=["name", "property_name", "page_slug", "city", "state",
			        "hero_image", "logo_url", "property_kind",
			        "showcase_description"],
			order_by="property_name asc",
		)
	if len(properties) > 1:
		for p in properties:
			p["property_slug"] = p.get("page_slug") or slugify(p["property_name"])
			p["description"] = p.pop("showcase_description", None)
			# a card needs a "from" price and a photo even when the
			# property never set a hero image
			p["from_rate"] = float(frappe.db.sql(
				"""SELECT MIN(base_price) FROM `tabRoom Type`
				WHERE property = %s AND disabled = 0""", p.name)[0][0] or 0)
			if not p.get("hero_image"):
				cover = frappe.db.sql(
					"""SELECT m.url FROM `tabRoom Type Media` m
					JOIN `tabRoom Type` rt ON rt.name = m.parent
					WHERE m.parenttype = 'Room Type' AND rt.property = %s
					  AND rt.disabled = 0 AND IFNULL(m.url, '') != ''
					ORDER BY rt.base_price, m.idx LIMIT 1""", p.name)
				p["hero_image"] = cover[0][0] if cover else None
		return {"mode": "properties", "properties": properties,
		        "ui_locale": _public_locale(properties[0].name)}

	property_name = properties[0].name if properties else default_property()
	prop = frappe.get_doc("Property", property_name)
	room_types = []
	for rt_name in frappe.get_all(
		"Room Type", filters={"property": property_name, "disabled": 0},
		pluck="name", order_by="base_price asc",
	):
		room_types.append(_room_type_payload(frappe.get_doc("Room Type", rt_name)))
	locations = _build_locations(prop, room_types)
	sites = [loc for loc in locations if loc.get("slug")]

	if len(sites) > 1:
		return {
			"mode": "sites",
			"property": property_name,
			"sites": sites,
			"ui_locale": _public_locale(property_name),
		}
	if len(room_types) == 1 and room_types[0].get("listing_slug"):
		return {
			"mode": "single_listing",
			"property": property_name,
			"listing_slug": room_types[0]["listing_slug"],
		}
	return {
		"mode": "catalog",
		"property": property_name,
		"listing_count": len(room_types),
		"ui_locale": _public_locale(property_name),
	}


@frappe.whitelist(allow_guest=True)
def resolve_slug(slug: str):
	"""Resolve /stay/:slug to a listing or multi-listing site."""
	return resolve_public_slug(slug)


@frappe.whitelist(allow_guest=True)
def site_info():
	"""Public site metadata for the login/boot screen.

	demo_mode is true only on the seeded demo site (seed_demo sets the
	`kamra_demo_mode` default), so a real install never advertises the
	demo login accounts. The running version is public on purpose: it is
	what a bug report and the login screen quote.
	"""
	from kamra import __version__
	return {
		"demo_mode": frappe.db.get_default("kamra_demo_mode") == "1",
		"app": "kamra",
		"version": __version__,
		# `bench --site <site> set-config kamra_channel nightly` labels a
		# channel build so it isn't mistaken for the last stable release;
		# kamra_build (a short commit id) is optional.
		"channel": (frappe.conf.get("kamra_channel") or "")[:20] or None,
		"build": (frappe.conf.get("kamra_build") or "")[:12] or None,
		**_brand(),
	}


def _brand() -> dict:
	"""A hotel's or partner's own name and logo, shown next to Kamra's
	(co-branding, as ERPNext does). Read from Frappe's own Website and Navbar
	Settings; Frappe's stock app name "Frappe" counts as not set."""
	name = (frappe.get_website_settings("app_name") or "").strip()
	logo = (frappe.get_website_settings("app_logo")
	        or frappe.db.get_single_value("Navbar Settings", "app_logo"))
	# BizConnect.id Hotel: "BizConnect.id" is the platform's own stock app
	# name (its Frappe's default), not a hotel's brand - shown as one, every
	# page title and the sidebar repeat BizConnect.id twice
	return {"brand_name": None if name in ("", "Frappe", "BizConnect.id") else name,
	        "brand_logo": logo or None}


@frappe.whitelist(allow_guest=True)
def default_property():
	"""Which Property the public booking engine (``/book``) should show.

	Each Kamra deploy is single-tenant: one site = one hotel/villa. The
	frontend used to hardcode the demo property name, which only worked
	on the seeded demo site and broke the booking engine on every other
	tenant (``Property <name> not found`` / permission error for Guest).

	Picks the Property with booking_engine_enabled=1; if none are flagged
	(fresh install) or several are, falls back to the first Property so
	the page still renders instead of hanging on a guest permission error.
	"""
	enabled = frappe.get_all(
		"Property", filters={"booking_engine_enabled": 1}, pluck="name", limit=1,
	)
	if enabled:
		return enabled[0]
	any_property = frappe.get_all("Property", pluck="name", limit=1)
	if any_property:
		return any_property[0]
	frappe.throw("No property configured for this site.")
	raise  # frappe.throw always raises; CodeQL does not treat it as noreturn


def _public_locale(property: str) -> dict:
	from kamra.languages import enabled_codes, public_booking_language
	from kamra.localization import pack_for, privacy_terms
	prop = frappe.get_cached_doc("Property", property)
	pack = pack_for(property)
	loc = pack.locale(prop)
	# "" is a valid symbol (generic pack shows bare numbers)
	return {"currency_symbol": loc.get("currency_symbol") or "",
	        "locale": loc.get("locale") or "en",
	        "currency": loc.get("currency") or "",
	        "default_language": public_booking_language(prop.get("booking_language")),
	        "enabled_languages": enabled_codes(),
	        **privacy_terms(pack)}


def _public_property(prop):
	"""The property, if its public booking page is live (catalog_index's rule);
	every guest-facing read and write goes through this."""
	if not prop.get("booking_engine_enabled") or prop.get("disabled"):
		frappe.throw("Online booking is not enabled for this property.")
	return prop


@frappe.whitelist(allow_guest=True)
def showcase(property: str, listing_slug: str | None = None,
             location_slug: str | None = None):
	"""Everything the public booking page needs to render."""
	prop = _public_property(frappe.get_doc("Property", property))

	room_types = []
	for rt_name in frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	):
		room_types.append(_room_type_payload(frappe.get_doc("Room Type", rt_name)))

	locations = _build_locations(prop, room_types)

	from kamra.pricing import offered_extras
	experiences = offered_extras(property, frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0,
		         "show_on_booking_page": 1},
		fields=["name", "experience_name", "category", "price", "duration",
		        "description", "image_url", "gst_rate"],
		order_by="category asc",
	))

	meal_plans = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "code", "label", "price_per_adult"],
		order_by="price_per_adult asc",
	)

	return {
		"ui_locale": _public_locale(property),
		"property": _property_payload(prop),
		"room_types": room_types,
		"locations": locations,
		"meal_plans": meal_plans,
		"experiences": experiences,
		"scope": {
			"listing_slug": listing_slug,
			"location_slug": location_slug,
		},
	}


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=120, seconds=3600)
def search_stay(property: str, check_in_date: str, check_out_date: str,
                adults: int = 2, children: int = 0,
                listing_slug: str | None = None,
                location_slug: str | None = None, pets: int = 0,
                child_ages=None, voucher_code: str | None = None,
                rooms=None):
	"""Availability + real quoted price per room type for the stay.

	Each available row also carries `plans`: the stay quoted room only
	(first) and with each meal plan, so the page lists real totals per plan. A valid
	`voucher_code` discounts every quote, and each plan then keeps its
	undiscounted `list_amount` for the strike-through; an invalid one is
	ignored here (check_voucher tells the guest why).

	`child_ages` (e.g. [3, 8, 13]) lets each room type's age bands decide who
	is free, a child or an adult; without it `children` are all children.
	Each row says whether the room type can take the party: `available`, a
	`reason` when it cannot, and `needs_confirmation` when the party is above
	what it sleeps but within the extra guests it allows by arrangement.
	`rooms` ([{adults, children, child_ages}, ...]) evaluates multi-room availability."""
	# available_rooms is staff-only (@require_roles) since it's also an
	# MCP / Kamra Agent tool; guests need the same availability math without
	# role gate, so this calls the same underlying helpers directly.
	from kamra.api import _available_rooms_raw, _block_hold
	from kamra.pricing import capacity_overflow, quote, stay_restriction_error
	from kamra.siu.availability import cap_to_unsold, has_active_sius, sellable_count

	prop = _public_property(frappe.get_cached_doc("Property", property))
	_assert_publicly_bookable(prop, check_in_date, check_out_date)
	nights = date_diff(check_out_date, check_in_date)
	ages = _child_ages(child_ages)
	_party(None, adults, children, None)  # at least one adult, before any work

	voucher = _usable_voucher(property, voucher_code, nights)
	# the first plan is the room-only price: a free plan (EP) when the
	# property has one, else no meal plan at all
	mps = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "price_per_adult", "price_per_child"],
		order_by="price_per_adult asc")
	free = [m.name for m in mps if not (m.price_per_adult or m.price_per_child)]
	meal_plans = [free[0] if free else ""] + [m.name for m in mps if m.name not in free]

	parsed_rooms = None
	if rooms:
		if isinstance(rooms, str):
			try:
				parsed_rooms = frappe.parse_json(rooms)
			except Exception:
				frappe.throw(_("Invalid rooms format."))
		elif isinstance(rooms, list):
			parsed_rooms = rooms
		else:
			frappe.throw(_("Rooms must be a list of room configurations."))

		if not parsed_rooms:
			frappe.throw(_("At least 1 room is required."))
		if len(parsed_rooms) > 10:
			frappe.throw(_("Cannot search more than 10 rooms."))

		for idx, r in enumerate(parsed_rooms):
			if not isinstance(r, dict):
				_throw_for_room(idx, _("Each room must be an object."))
			r_a = cint(r.get("adults", 0))
			r_c = cint(r.get("children", 0))
			if r_a < 1:
				_throw_for_room(idx, _("Each room must have at least 1 adult."))
			if r_c < 0:
				_throw_for_room(idx, _("Children count cannot be negative."))

		if len(parsed_rooms) == 1:
			adults = cint(parsed_rooms[0].get("adults", 1))
			children = cint(parsed_rooms[0].get("children", 0))
			ages = _child_ages(parsed_rooms[0].get("child_ages"))
			parsed_rooms = None

	available_map = {}
	for rt in frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	):
		hold = _block_hold(property, rt, check_in_date, check_out_date)
		if has_active_sius(property, rt):
			left = max(0, sellable_count(
				property, rt, check_in_date, check_out_date) - (hold or 0))
		else:
			free = _available_rooms_raw(
				property, rt, check_in_date, check_out_date)
			if hold:
				free = free[:max(0, len(free) - hold)]
			left = len(free)
		# stays with no room number leave the physical rooms free
		left = cap_to_unsold(property, rt, check_in_date, check_out_date, left)
		available_map[rt] = left

	def _eval_party(p_adults, p_children, p_ages, p_pets=int(pets or 0),
	                p_voucher=voucher, p_cap=0):
		res = []
		for rt, left in available_map.items():
			rtd = frappe.get_cached_doc("Room Type", rt)
			a, c, infants = _party(rtd, p_adults, p_children, p_ages)
			above, beds = capacity_overflow(rtd, a, c)
			row = {"room_type": rt, "rooms_left": left, "quote": None,
			       "available": bool(left), "adults": a, "children": c,
			       "infants": infants}
			if above > beds:
				row.update(available=False, reason=TOO_MANY_GUESTS)
				res.append(row)
				continue
			if above:
				row.update(needs_confirmation=True,
				           confirmation_reason=_over_capacity_note(above))
			blocked = left and stay_restriction_error(
				property, rt, None, check_in_date, check_out_date)
			if blocked:
				row.update(available=False, reason=blocked)
			elif left:
				try:
					plans = []
					for mp in meal_plans:
						pq = quote(property, rt, check_in_date, check_out_date,
						           a, c, mp or None, voucher_code=p_voucher,
						           voucher_cap=p_cap, pets=p_pets)
						plan = {"meal_plan": mp, "amount_after_tax": pq["amount_after_tax"],
						        **_payment_split(prop, pq["amount_after_tax"],
						                         pq.get("stay_rules"))}
						if voucher:
							plan["list_amount"] = quote(
								property, rt, check_in_date, check_out_date, a, c,
								mp or None, pets=p_pets)["amount_after_tax"]
						if not plans:
							q = pq
						plans.append(plan)
					rules = q.get("stay_rules") or {}
					q.update(_payment_split(prop, q.get("amount_after_tax"), rules))
					row["quote"] = q
					row["plans"] = plans
					need = max(int(rules.get("minimum_nights") or 0),
					           int(prop.get("minimum_nights") or 1))
					if nights < need:
						row.update(available=False, reason=(
							f"These dates need a stay of at least {need} nights"
							+ (f" ({rules['season']})." if rules.get("season") else ".")))
				except Exception:
					pass  # still list the room type even if this date range cannot be quoted
			res.append(row)
		return res

	if parsed_rooms and len(parsed_rooms) > 1:
		n = len(parsed_rooms)
		flat = _flat_voucher_value(property, voucher)
		# the same even split book() makes: one flat voucher over all rooms
		shares = _split_flat_voucher(flat, [flat] * n) if flat else [0] * n
		return {
			"multi_room": True,
			"rooms": [
				_eval_party(
					cint(r.get("adults", 1)),
					cint(r.get("children", 0)),
					_child_ages(r.get("child_ages")),
					# book() puts the pets on the first room only
					int(pets or 0) if idx == 0 else 0,
					None if flat and not shares[idx] else voucher,
					shares[idx],
				)
				for idx, r in enumerate(parsed_rooms)
			],
			"inventory": available_map,
		}

	return _eval_party(adults, children, ages)


def _usable_voucher(property: str, code: str | None, nights: int) -> str | None:
	"""The code when a website guest may use it for this stay
	(_public_voucher), else None."""
	if not (code or "").strip():
		return None
	try:
		_public_voucher(property, code.strip(), nights)
	except frappe.ValidationError:
		frappe.clear_messages()
		return None
	return code.strip()


def _flat_voucher_value(property: str, code: str | None) -> float:
	"""The amount of a flat voucher; 0 for no voucher or a percentage one."""
	if not code:
		return 0.0
	v = frappe.db.get_value(
		"Discount Voucher",
		{"property": property, "voucher_code": code.strip().upper()},
		["discount_type", "value"], as_dict=True)
	return flt(v.value) if v and v.discount_type != "Percent" else 0.0


def _split_flat_voucher(value: float, caps: list[float]) -> list[float]:
	"""Spread one flat voucher over the rooms of a booking: evenly, and what a
	room cannot take (its `cap`, the most the voucher could take off it) goes
	to the others, so the shares add up to the voucher."""
	total = round(flt(value) * 100)
	limits = [round(flt(c) * 100) for c in caps]
	each = total // len(limits)
	shares = [each] * len(limits)
	shares[0] += total - each * len(limits)
	shares = [min(s, c) for s, c in zip(shares, limits, strict=True)]
	left = total - sum(shares)
	for i, cap in enumerate(limits):
		extra = min(left, cap - shares[i])
		shares[i] += extra
		left -= extra
	return [s / 100 for s in shares]


def _res_by_token(token: str):
	if not token or len(token) < 20:
		frappe.throw("Invalid link.")
	name = frappe.db.get_value("Reservation", {"precheckin_token": token})
	if not name:
		frappe.throw("This check-in link is not valid anymore.")
	return frappe.get_doc("Reservation", name)


@frappe.whitelist(allow_guest=True)
def precheckin_info(token: str):
	"""Stay summary for the pre-arrival check-in page."""
	res = _res_by_token(token)
	if res.status not in ("Confirmed", "Checked In"):
		frappe.throw("This booking is no longer active.")
	prop = frappe.get_doc("Property", res.property)
	guest = frappe.get_doc("Guest", res.guest)
	from kamra.localization import front_desk_vocabulary, pack_for
	vocab = front_desk_vocabulary(pack_for(res.property))
	return {
		"ui_locale": _public_locale(res.property),
		# which IDs this country accepts, and the likely nationality
		"id_types": vocab["id_types"],
		"id_type_hints": vocab["id_type_hints"],
		"default_nationality": vocab["default_nationality"],
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"city": prop.city,
			"checkin_time": str(prop.checkin_time or ""),
			"phone": prop.phone,
			"house_rules": prop.get("house_rules"),
			"pets_policy": prop.get("pets_policy"),
			"children_policy": prop.get("children_policy"),
			"extra_bed_policy": prop.get("extra_bed_policy"),
			# drives what the guest is promised about their ID photo; the
			# page must not claim "deleted at checkout" under Store mode
			"id_retention": prop.get("id_retention") or "Store",
			"privacy_contact": prop.get("privacy_contact") or prop.get("email") or prop.phone,
			"guest_retention_months": prop.get("guest_retention_months") or 0,
		},
		"stay": {
			"reservation": res.name,
			"room_type": res.room_type.split("-")[-1],
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights,
			"adults": res.adults,
			"children": res.children,
			"status": res.precheckin_status,
		},
		"guest": {
			"full_name": guest.full_name,
			"phone": guest.phone,
			"email": guest.email,
			"id_type": guest.id_type,
			"has_id_file": bool(guest.get("id_file")),
			"has_address_file": bool(guest.get("address_proof_file")),
			"nationality": guest.nationality,
			# a boolean, never a URL: Frappe refuses a Guest session any
			# private file, so the guest cannot see their own scan back and a
			# read-back endpoint would only be a brute-force oracle for the
			# token. "We have it" is all the page needs to say.
			"has_id_document": bool(res.get("id_document")),
			"id_document_on": str(res.get("id_document_on") or ""),
		},
		# the others staying, as named at booking: name and age only - their
		# ID details are never sent back to the link. A row the desk has
		# confirmed (an age or an ID) is locked: the guest cannot change it.
		"occupants": [{"row": o.name, "full_name": o.full_name,
		               "age": o.age or o.get("guest_stated_age") or None,
		               "has_id": bool(o.id_number or o.get("id_file")),
		               "locked": bool(o.age or o.id_number or o.get("id_file"))}
		              for o in res.get("occupants") or []],
	}


def _merge_precheckin_occupants(res, rows) -> None:
	"""The people staying with the guest, from the pre-check-in page. The
	list is the guest's own: a row left out is removed, and a row sent back
	is edited in place. Only rows the desk has not confirmed can change.

	An age from this page is only what the guest says: it goes in
	guest_stated_age, never in `age`, because `age` decides who stays free
	and the price must not move on an unverified word. The desk confirms it
	at check-in. A child's ID is not kept unless the register needs it."""
	from kamra.localization import is_minor, minor_id_kept, pack_for, validate_id_type
	if isinstance(rows, str):
		rows = frappe.parse_json(rows) if rows.strip() else []

	def locked(row) -> bool:
		return bool(row.age or row.id_number or row.get("id_file"))

	doc = frappe.get_doc("Reservation", res.name)
	pack = pack_for(doc.property)
	default_nat = getattr(pack, "DEFAULT_NATIONALITY", "")
	by_row = {o.name: o for o in doc.get("occupants") or []}
	by_name = {(o.full_name or "").strip().lower(): o for o in doc.get("occupants") or []}
	kept = set()
	for o in (rows or [])[:20]:
		name = str(o.get("full_name") or "").strip()[:140]
		if not name or name.lower() == (doc.guest_name or "").strip().lower():
			continue
		# a blank or 0 age is not given (a baby's age is entered as 1)
		age = cint(o.get("age")) or None
		if age is not None and not 0 < age <= 120:
			age = None
		id_type = str(o.get("id_type") or "").strip()[:60]
		id_number = str(o.get("id_number") or "").strip()[:40]
		if is_minor(pack, age) and not minor_id_kept(pack, default_nat):
			id_type = id_number = ""
		if id_type and id_number:
			validate_id_type(doc.property, id_type)
		else:
			id_type = id_number = ""
		row = by_row.get(o.get("row")) or by_name.get(name.lower())
		if row is None:
			row = doc.append("occupants", {"full_name": name, "nationality": default_nat,
			                               "from_precheckin": 1})
			by_name[name.lower()] = row
		elif not locked(row):
			row.full_name = name
		kept.add(id(row))
		if not row.age and age is not None:
			row.guest_stated_age = age
		if id_number and not row.id_number:
			row.id_type, row.id_number = id_type, id_number
	for row in list(doc.get("occupants") or []):
		if id(row) not in kept and not locked(row):
			doc.remove(row)
	doc.save(ignore_permissions=True)


def _save_id_image(guest: str, data_url: str,
                   field: str = "id_file") -> str | None:
	"""Store a guest document (address proof) as a PRIVATE file attached to
	their profile (upload or camera capture). Replaces any earlier copy in
	the same slot; deleted at checkout under Verify & Discard.

	The bytes written are never the bytes received: the photo is re-encoded
	(kamra.id_documents._sanitise), which drops EXIF - a phone photo carries
	the GPS position of the guest's home - and anything appended to it."""
	from kamra.id_documents import _decode, _sanitise
	content = _sanitise(_decode(data_url))
	# replace, never accumulate: one current ID document per guest
	for f in frappe.get_all("File", filters={
			"attached_to_doctype": "Guest", "attached_to_name": guest,
			"attached_to_field": field}, pluck="name"):
		frappe.delete_doc("File", f, force=True, ignore_permissions=True)
	fdoc = frappe.get_doc({
		"doctype": "File",
		"file_name": f"{'address' if field == 'address_proof_file' else 'id'}-{guest}.jpg",
		"attached_to_doctype": "Guest",
		"attached_to_name": guest,
		"attached_to_field": field,
		"is_private": 1,
		"content": content,
	}).insert(ignore_permissions=True)
	return fdoc.file_url


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def precheckin_submit(token: str, id_type: str, id_number: str,
                      email: str = "", nationality: str = "",
                      address_line: str = "", city: str = "",
                      eta: str = "", special_requests: str = "",
                      signature: str = "", consent: int = 0,
                      id_image: str = "", address_image: str = "",
                      occupants: str = ""):
	"""Guest completes pre-arrival check-in and signs the registration card
	(PRD FR-20 - details + declaration + e-signature; the signed card becomes
	the paperless GRC the desk views at arrival). The guest can attach a
	photo of their ID - camera capture or upload - stored privately."""
	if not id_type or not id_number.strip():
		frappe.throw("ID type and number are required.")
	from kamra.id_documents import ACTIVE_STATUSES
	res = _res_by_token(token)
	if res.status not in ACTIVE_STATUSES:
		frappe.throw("This booking is no longer active.")
	# the Guest profile is shared by all their stays: identity the desk
	# verified on any current stay stays locked, not only on this one
	if res.precheckin_status == "Verified" or frappe.db.exists("Reservation", {
			"guest": res.guest, "precheckin_status": "Verified",
			"status": ("in", ACTIVE_STATUSES)}):
		frappe.throw("Check-in details were already verified by the desk.")
	if id_type != frappe.db.get_value("Guest", res.guest, "id_type"):
		from kamra.localization import validate_id_type
		validate_id_type(res.property, id_type)

	# a signed card requires the declaration to be accepted
	signed = bool(signature and str(signature).startswith("data:image"))
	if signed and not int(consent or 0):
		frappe.throw("Please accept the registration declaration to sign.")

	if id_image:
		# the ID scan belongs to this stay, not to the shared guest profile:
		# same store as precheckin_upload_id (re-encoded, on the Reservation,
		# discarded with the stay)
		from kamra.id_documents import store_id_document
		with act_as(GUEST_AGENT):  # the same governed writer as precheckin_upload_id
			store_id_document(res, id_image, source="Guest")
	addr_file = (_save_id_image(res.guest, address_image,
	                            "address_proof_file")
	             if address_image else None)
	frappe.db.set_value("Guest", res.guest, {
		"id_type": id_type,
		"id_number": id_number.strip(),
		"email": email or None,
		"nationality": nationality or None,
		"address_line": address_line or None,
		"city": city or None,
		**({"address_proof_file": addr_file} if addr_file else {}),
	})
	frappe.db.set_value("Reservation", res.name, {
		"precheckin_status": "Submitted",
		"precheckin_on": frappe.utils.now_datetime(),
		"eta": eta or None,
		"special_requests": special_requests or res.special_requests,
		"precheckin_signature": signature if signed else None,
		"precheckin_consent": 1 if int(consent or 0) else 0,
	})
	if occupants:
		_merge_precheckin_occupants(res, occupants)

	from kamra.savings import log_action
	log_action(
		action_type="self_checkin",
		reference_doctype="Reservation",
		reference_name=res.name,
		property=res.property,
		minutes_saved=8,
		rationale="Guest completed pre-arrival check-in online",
		agent_name="Self Check-in",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "reservation": res.name}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def precheckin_upload_id(token: str, data: str):
	"""The guest photographs their ID during pre-arrival check-in.

	Deliberately NOT Frappe's upload_file. That endpoint would need the
	site-wide `allow_guests_to_upload_files` setting, which opens
	unauthenticated upload to the whole site; on its guest branch it sets
	ignore_permissions and never sees a token, so it cannot tell whether this
	guest owns this booking; and it takes is_private from the client - i.e.
	it trusts the browser to protect an Aadhaar scan. Here the token is the
	gate, the rate limit is real, and privacy is not negotiable.

	Optional by design: nothing downstream requires a document. A guest with
	a cracked camera or a bad lobby connection must still be able to
	pre-register, so the submit gate never mentions this.
	"""
	from kamra.id_documents import store_id_document

	res = _res_by_token(token)
	if res.precheckin_status == "Verified":
		frappe.throw("The desk has already verified your check-in details.")

	with act_as(GUEST_AGENT):
		# owning the File as the agent matters: File.has_permission short-
		# circuits True for doc.owner, so a human owner would hand that
		# person a way in that skips the booking's own permission check
		store_id_document(res, data, source="Guest")

	from kamra.savings import log_action
	log_action(
		action_type="id_document_upload",
		reference_doctype="Reservation",
		reference_name=res.name,
		property=res.property,
		minutes_saved=3,
		rationale="Guest uploaded their ID photo at self check-in",
		agent_name="Self Check-in",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


# The governed writer: guest-initiated actions are always written as this user
# so a guest can never post directly.
GUEST_AGENT = AGENT_EMAIL


@frappe.whitelist(allow_guest=True)
def laundry_info(token: str):
	"""Laundry price list + stay context for the in-stay guest page.
	Read-only — the guest sees what things cost, never a folio."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw("Laundry pickup is available once you're checked in.")
	guest = frappe.get_doc("Guest", res.guest)
	rates = frappe.get_all(
		"Laundry Rate",
		filters={"property": res.property, "disabled": 0},
		fields=["item_name", "service_type", "rate", "express_rate"],
		order_by="item_name asc, service_type asc",
	)
	from kamra.laundry import express_multiplier
	for r in rates:
		r["express_rate"] = r["express_rate"] or round(
			(r["rate"] or 0) * express_multiplier(res.property), 0)
	# is there already an open pickup for this room? (so the page can say so)
	pending = frappe.db.exists(
		"Laundry Order",
		{"room": res.room, "status": ["in", ["Requested", "Collected",
		                                     "In Process", "Ready"]]})
	return {
		"reservation": res.name,
		"room": res.room,
		"room_no": (res.room or "").split("-")[-1],
		"guest_name": guest.full_name,
		"property": res.property,
		"rates": rates,
		"has_open_order": bool(pending),
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def request_guest_laundry(token: str, notes: str = "", express: int = 0):
	"""In-house guest asks housekeeping to pick their laundry up. Written on
	the guest's behalf by the governed agent — the guest never touches pricing
	or the folio; staff count and price the bag at the door (status
	'Requested', exactly where a staff-logged pickup lands)."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw("Laundry pickup is available once you're checked in.")
	# don't stack duplicate open requests for the same room
	existing = frappe.db.exists(
		"Laundry Order", {"room": res.room, "status": "Requested"})
	if existing:
		return {"ok": True, "order": existing, "already": True}

	with act_as(GUEST_AGENT):
		doc = frappe.get_doc({
			"doctype": "Laundry Order",
			"property": res.property,
			"room": res.room,
			"reservation": res.name,
			"status": "Requested",
			"express": 1 if int(express or 0) else 0,
			"notes": (notes or "").strip()[:200] or None,
		})
		doc.insert()

	from kamra.savings import log_action
	log_action(
		action_type="guest_laundry_request",
		reference_doctype="Laundry Order",
		reference_name=doc.name,
		property=res.property,
		rationale=f"Guest requested laundry pickup for {res.room}",
		agent_name="Guest Self-Service",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "order": doc.name}


TOO_MANY_GUESTS = "The property cannot accommodate the number of people requested."


def _throw_for_room(room_index: int, msg: str):
	"""Refuse a multi-room request naming which room failed.

	`room_index` is 0-based (matches the `rooms[]` payload / frontend tabs).
	The human message is prefixed with a 1-based "Room N:" for text matchers;
	`room_index` is also attached on the last `_server_messages` entry so the
	client can mark the right room without scraping the string.
	"""
	labeled = _("Room {0}: {1}").format(room_index + 1, msg)
	try:
		frappe.throw(labeled)
	except Exception:
		_annotate_last_message(room_index=room_index)
		raise


def _annotate_last_message(room_index: int | None = None, **extra):
	"""Merge keys onto the most recent frappe message_log entry, if any.

	When `room_index` is set, also prefix the message with a 1-based
	"Room N:" so text-based UI matchers keep working.
	"""
	log = getattr(frappe.local, "message_log", None) or []
	if not log:
		return
	try:
		entry = log[-1]
		data = frappe.parse_json(entry) if isinstance(entry, str) else dict(entry)
		if room_index is not None:
			extra = {**extra, "room_index": room_index}
			msg = str(data.get("message") or "")
			prefix = _("Room {0}:").format(room_index + 1)
			if msg and prefix not in msg and f"Room {room_index + 1}:" not in msg:
				data["message"] = f"{prefix} {msg}"
		data.update(extra)
		log[-1] = frappe.as_json(data) if isinstance(entry, str) else data
	except Exception:
		# annotating is a nicety: the refusal being raised must reach the guest
		# as it is, so an odd message shape is left alone
		pass


def _child_ages(child_ages) -> list[int] | None:
	"""Ages from the request - a list, a JSON list or "3,8,13". None when the
	caller sent only a children count."""
	if child_ages in (None, "", []):
		return None
	if isinstance(child_ages, str):
		raw = child_ages.strip()
		child_ages = frappe.parse_json(raw) if raw.startswith("[") else raw.split(",")
	ages = []
	for a in child_ages:
		if str(a).strip() == "":
			continue
		age = cint(a)
		if age < 0 or age > 17:
			frappe.throw("Child ages must be between 0 and 17.")
		ages.append(age)
	return ages


def _party(rt_doc, adults, children, ages) -> tuple[int, int, int]:
	"""(adults, children, infants) for this room type: with ages, its own age
	bands decide; with only a count, every child is a child."""
	from kamra.pricing import party_by_age

	if cint(adults) < 1:
		frappe.throw("At least one adult is required.")
	if cint(children) < 0:
		frappe.throw("The number of children cannot be negative.")
	if ages is None:
		return cint(adults), cint(children), 0
	return party_by_age(rt_doc, cint(adults), ages)


def _over_capacity_note(above: int) -> str:
	return (f"{above} guest{'s' if above != 1 else ''} above what it sleeps: "
	        "possible only if the group is happy to share beds. The property "
	        "confirms the arrangement and the price for them.")


def _advance_terms(prop, total: float, rules: dict | None = None) -> tuple[float, str]:
	"""What the guest pays online now, and a human label - computed from the
	property's CURRENT booking-payment policy. Snapshotted onto the booking so
	a later policy change never re-bills an existing guest. A season marked
	full payment (holidays, December) takes the whole amount whatever the
	usual advance; a season with its own advance % (25, 50) asks that % for
	these dates. `rules` is the quote's stay_rules."""
	rules = rules or {}
	mode = prop.get("booking_payment_mode") or "Pay at hotel"
	total = float(total or 0)
	from kamra.localization import money_text
	money = lambda amount: money_text(prop.get("name"), amount, 0)  # noqa: E731
	season_pct = float(rules.get("advance_percent") or 0)
	if rules.get("full_payment") and mode != "Pay at hotel":
		return total, f"Full payment ({money(total)}) on booking for these dates"
	if mode == "Advance percent" or (season_pct and mode != "Pay at hotel"):
		pct = season_pct or float(prop.get("advance_percent") or 0)
		from kamra.pricing import advance_amount
		due = advance_amount(prop.get("name"), total, pct)
		return due, f"{pct:g}% advance ({money(due)}) now, rest at the hotel"
	if mode == "Registration fee":
		due = min(float(prop.get("registration_fee") or 0), total)
		return due, f"{money(due)} registration fee now, rest at the hotel"
	if mode == "Full online":
		return total, "Full amount paid online"
	return 0.0, "Pay at the hotel"


def _payment_split(prop, total: float, rules: dict | None = None) -> dict:
	"""Server-computed split the booking page shows: what is due now and
	what is left to pay at the hotel. The browser never derives these."""
	from kamra.pricing import advance_amount
	total = float(total or 0)
	due, policy = _advance_terms(prop, total, rules)
	return {
		"advance_due": due,
		"balance_at_hotel": advance_amount(prop.get("name"), max(0.0, total - due)),
		"payment_policy": policy,
	}


_TAG = re.compile(r"[^A-Za-z0-9_.\-]+")


def clean_source_tag(property: str, tag: str | None) -> str | None:
	"""A booking link's tag as stored: letters, digits, _ . - only, at most
	60 characters; None when booking links are off at the property."""
	from kamra.settings import get_setting
	tag = _TAG.sub("-", (tag or "").strip()).strip("-")[:60]
	if not tag or not cint(get_setting(property, "booking_links")):
		return None
	return tag


def _book_single_stay(property: str, room_type: str, check_in_date: str,
                      check_out_date: str, guest_name: str, phone: str,
                      email: str = "", adults: int = 2, children: int = 0,
                      meal_plan: str = "", special_requests: str = "",
                      safe_addons=None, voucher_code: str = "",
                      idempotency_key: str = "", pets: int = 0,
                      child_ages=None, marketing_consent: int = 0,
                      source_tag: str = "", prop=None, commit: bool = True,
                      voucher_cap: float = 0):
	from kamra.pricing import capacity_overflow
	if not prop:
		prop = _public_property(frappe.get_cached_doc("Property", property))
	_assert_publicly_bookable(prop, check_in_date, check_out_date, room_type)
	# only this hotel's own meal plans, at its own price
	if meal_plan and not frappe.db.exists(
			"Meal Plan", {"name": meal_plan, "property": property, "disabled": 0}):
		frappe.throw(_("This meal plan can't be booked online."))
	rtd = frappe.get_cached_doc("Room Type", room_type)
	adults, children, infants = _party(rtd, adults, children, _child_ages(child_ages))
	above, beds = capacity_overflow(rtd, adults, children)
	if above > beds:
		frappe.throw(TOO_MANY_GUESTS)

	from kamra.api import create_booking
	from kamra.pricing import advance_amount
	from kamra.pricing import quote as price_quote
	from kamra.reservation_state import resolve_instant_status

	mode = getattr(prop, "booking_mode", None) or "Instant"
	hold_minutes = cint(getattr(prop, "hold_minutes", None) or 120)
	key = (idempotency_key or "").strip() or None

	# Peek at payment terms before insert so Instant can choose status.
	q = price_quote(
		property, room_type, check_in_date, check_out_date,
		int(adults), int(children), meal_plan or None,
		voucher_code=voucher_code or None, voucher_cap=voucher_cap,
		pets=int(pets or 0),
	)
	stay_rules = q.get("stay_rules") or {}
	advance_due, policy = _advance_terms(
		prop, float(q["amount_after_tax"] or 0), stay_rules)

	status = None
	hold_expires_on = None
	assign_room = 1
	if mode == "Request to Book" or above:
		status = "Requested"
		assign_room = 0
	else:
		status, hold_expires_on = resolve_instant_status(
			advance_due=advance_due, hold_minutes=hold_minutes,
		)
		if advance_due <= 0:
			# nothing to pay online: held until the emailed code confirms it
			status = "Held"
			hold_expires_on = add_to_date(now_datetime(), minutes=VERIFY_MINUTES)

	with act_as(GUEST_AGENT):
		# the agent may see every guest profile, the anonymous caller may not:
		# a blacklisted number gets the hidden refusal (validate_blacklist)
		frappe.flags.kamra_public_booking = True
		started = frappe.utils.now_datetime()  # creation keeps microseconds
		frappe.flags.kamra_voucher_cap = voucher_cap
		try:
			result = create_booking(
				property=property,
				room_type=room_type,
				check_in_date=check_in_date,
				check_out_date=check_out_date,
				guest_name=guest_name,
				phone=phone,
				# never attach to (or rewrite) an existing profile from the
				# anonymous page; the desk merges the duplicates it flags
				new_guest=1,
				adults=adults,
				# infants are on the booking but free and take no bed
				children=children + infants,
				stay_details={"infants": infants} if infants else None,
				over_capacity_guests=above,
				over_capacity_reason=(
					f"Booked online for {above} above capacity - the property "
					"confirms the sleeping arrangement and price") if above else None,
				pets=int(pets or 0),
				meal_plan=meal_plan or None,
				voucher_code=voucher_code or None,
				source="Website",
				addons=safe_addons or None,
				assign_room=assign_room,
				status=status,
				idempotency_key=key,
				hold_expires_on=str(hold_expires_on) if hold_expires_on else None,
			)
		finally:
			frappe.flags.kamra_public_booking = False
			frappe.flags.kamra_voucher_cap = None
		# snapshot the advance owed from the policy in force RIGHT NOW, so a
		# later change to the property's payment config never re-bills this guest
		total = float(result["amount_after_tax"] or 0)
		# Recompute against the saved total (voucher / engine may differ).
		advance_due, policy = _advance_terms(prop, total, stay_rules)
		updates = {
			"advance_due": advance_due,
			"payment_policy": policy,
			"is_pay_at_hotel": 1 if advance_due < total else 0,
		}
		if special_requests:
			updates["special_requests"] = special_requests
		tag = clean_source_tag(property, source_tag)
		if tag:
			updates["source_tag"] = tag
		# Instant with nothing to pay online: the room is Held until the guest
		# proves the email is theirs; with an advance due, paying confirms.
		# The saved total (voucher, engine) decides, not the peek above.
		verify = (
			mode == "Instant"
			and not result.get("idempotent_replay")
			and result.get("status") in ("Held", "Pending Payment")
		)
		if verify and advance_due > 0:
			if result.get("status") == "Held":
				updates["status"] = "Pending Payment"
				updates["hold_expires_on"] = add_to_date(now_datetime(), minutes=hold_minutes)
			verify = False
		elif verify and result.get("status") == "Pending Payment":
			updates["status"] = "Held"
			updates["hold_expires_on"] = add_to_date(now_datetime(), minutes=VERIFY_MINUTES)
		frappe.db.set_value("Reservation", result["reservation"], updates)
		# a profile reused on phone + name is not proof of identity: never
		# replace its email or record consent on that person's behalf
		guest_email, created = frappe.db.get_value(
			"Guest", result["guest"], ["email", "creation"])
		new_guest = created >= started
		if email and (new_guest or not guest_email):
			frappe.db.set_value("Guest", result["guest"], "email", email)
		if cint(marketing_consent) and new_guest:
			# the guest ticked the (unticked by default) offers box
			from kamra.privacy import set_marketing_consent
			set_marketing_consent(result["guest"], 1, "Booking Page", property)
		if commit:
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional

	final_status = frappe.db.get_value(
		"Reservation", result["reservation"], "status")
	return {
		"reservation": result["reservation"],
		"amount_after_tax": result["amount_after_tax"],
		"advance_due": advance_due,
		"balance_at_hotel": advance_amount(
			property, max(0.0, float(result["amount_after_tax"] or 0) - advance_due)),
		"payment_policy": policy,
		"pay_at_hotel": advance_due <= 0,
		"status": final_status,
		"needs_confirmation": bool(above),
		"confirmation_reason": _over_capacity_note(above) if above else None,
		"is_holiday": bool(q.get("is_holiday")),
		# the caller emails the code (_send_booking_code) once it has committed
		"verify": bool(verify),
		"idempotent_replay": int(result.get("idempotent_replay") or 0),
		"cleaning_fee": float(
			frappe.db.get_value("Property", property, "cleaning_fee") or 0
		),
		"security_deposit_amount": float(
			frappe.db.get_value("Property", property, "security_deposit_amount") or 0
		),
	}


def _check_booking_room_rate_limit(num_rooms: int = 1):
	"""Abuse limit: count total rooms held per IP per hour, rejecting > 10."""
	ip = getattr(frappe.local, "request_ip", None) or "127.0.0.1"
	key = f"kamra:rate_limit:book_rooms:{ip}"
	cache = frappe.cache()
	counter = cache.make_key(key)
	# SET NX + INCRBY: parallel requests cannot all read the same old count
	cache.set(counter, 0, ex=3600, nx=True)
	if cache.incrby(counter, num_rooms) > 10:
		cache.decrby(counter, num_rooms)
		frappe.throw(
			_("Booking limit exceeded (maximum 10 rooms per hour). Please try again later."),
			frappe.TooManyRequestsError,
		)


def _public_replay(property, key, check_in_date, check_out_date, guest_name,
                   phone, rooms, room_type) -> dict | None:
	"""What book() answers when this key has already booked: the same stays,
	nothing new. None when the key is unused. A key used for another stay or
	guest, or another number of rooms, is refused."""
	from kamra.api import _assert_key_matches
	from kamra.booking_refs import resolve_room_type
	from kamra.pricing import advance_amount, stay_season_rules

	# the keys book() writes: the caller's own for one room, key-N for several
	keys = [f"{key}-{i}" for i in range(10)] if rooms else [key]
	found = frappe.get_all(
		"Reservation",
		filters={"property": property, "idempotency_key": ("in", keys)},
		fields=["name", "idempotency_key", "group_booking", "payment_policy",
		        "status", "amount_after_tax", "advance_due",
		        "over_capacity_guests", "room_type", "check_in_date",
		        "check_out_date"])
	if not found:
		return None
	found.sort(key=lambda r: keys.index(r.idempotency_key))
	if rooms and len(found) != len(rooms):
		frappe.throw(_("This booking was already made with a different number of rooms."))
	for r in found:
		wanted = (rooms[keys.index(r.idempotency_key)]["room_type"]
		          if rooms else resolve_room_type(property, room_type))
		_assert_key_matches(
			r.name, r.idempotency_key, wanted, check_in_date, check_out_date,
			guest=None, guest_name=guest_name, phone=phone)

	total = sum(flt(r.amount_after_tax) for r in found)
	due = sum(flt(r.advance_due) for r in found)
	above = [cint(r.over_capacity_guests) for r in found if cint(r.over_capacity_guests) > 0]
	out = {
		"reservation": found[0].name,
		"amount_after_tax": round(total, 2),
		"advance_due": round(due, 2),
		"balance_at_hotel": advance_amount(property, max(0.0, total - due)),
		"payment_policy": found[0].payment_policy,
		"pay_at_hotel": due <= 0,
		"status": next((r.status for r in found if r.status != "Confirmed"), "Confirmed"),
		"needs_confirmation": bool(above),
		"confirmation_reason": _over_capacity_note(above[0]) if above else None,
		"is_holiday": any(
			stay_season_rules(property, r.check_in_date, r.check_out_date,
			                  r.room_type).get("is_holiday") for r in found),
		"idempotent_replay": 1,
		"cleaning_fee": float(
			frappe.db.get_value("Property", property, "cleaning_fee") or 0
		),
		"security_deposit_amount": float(
			frappe.db.get_value("Property", property, "security_deposit_amount") or 0
		),
	}
	if rooms:
		out["reservations"] = [r.name for r in found]
		out["group_booking"] = found[0].group_booking
	return out


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def book(property: str, room_type: str = "", check_in_date: str = "",
         check_out_date: str = "", guest_name: str = "", phone: str = "",
         email: str = "", adults: int = 2, children: int = 0,
         meal_plan: str = "", special_requests: str = "", addons=None,
         voucher_code: str = "", idempotency_key: str = "", pets: int = 0,
         child_ages=None, marketing_consent: int = 0, source_tag: str = "",
         rooms=None):
	"""Create a Website booking. `source_tag` is the src / utm_source tag of
	the booking link the guest came in on, kept on the reservation when the
	property has booking links on (#560). An existing guest profile is reused when
	both the phone and the full name match; staff verify at check-in.
	The advance owed is computed from the property's
	current payment policy and snapshotted onto the booking.

	Instant mode (default): Confirmed when nothing is due now, else
	Pending Payment with a hold window. Request to Book: Requested (no
	inventory) until the host approves. A party above what the room sleeps,
	within the extra guests it allows, is also Requested: the host confirms
	the sleeping arrangement and agrees the price for them.

	`rooms` ([{room_type, adults, children, meal_plan, child_ages}, ...])
	supports booking multiple rooms in a single checkout transaction."""
	if not guest_name.strip() or not phone.strip():
		frappe.throw("Name and phone are required.")
	email = (email or "").strip()
	if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
		frappe.throw("A valid email is required - we send your booking code there.")

	prop = _public_property(frappe.get_cached_doc("Property", property))
	_assert_publicly_bookable(prop, check_in_date, check_out_date)
	# a blacklisted number is refused without saying who, why, or even that
	# the number is listed (Reservation.validate_blacklist's hidden refusal
	# would; and new_guest=1 below would book it under a fresh profile)
	from kamra import phone as phone_mod
	if frappe.db.exists("Guest", {"phone": phone_mod.matching(phone, property),
	                              "blacklisted": 1}):
		frappe.throw(PUBLIC_REFUSAL)
	voucher_code = (voucher_code or "").strip()
	if isinstance(addons, str):
		addons = frappe.parse_json(addons)
	public_ids = set(frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0, "show_on_booking_page": 1},
		pluck="name",
	))
	safe_addons = [
		{"experience": a["experience"], "qty": max(1, int(a.get("qty") or 1))}
		for a in (addons or [])
		if a.get("experience") in public_ids
	]

	from kamra.pricing import capacity_overflow
	parsed_rooms = None
	if rooms:
		if isinstance(rooms, str):
			try:
				parsed_rooms = frappe.parse_json(rooms)
			except Exception:
				frappe.throw(_("Invalid rooms format."))
		elif isinstance(rooms, list):
			parsed_rooms = rooms
		else:
			frappe.throw(_("Rooms must be a list of room configurations."))

		if not parsed_rooms:
			frappe.throw(_("At least 1 room is required."))
		if len(parsed_rooms) > 10:
			frappe.throw(_("Cannot book more than 10 rooms in a single transaction."))

		for idx, rm in enumerate(parsed_rooms):
			if not isinstance(rm, dict):
				_throw_for_room(idx, _("Each room must be an object."))
			rt = rm.get("room_type")
			if not rt:
				_throw_for_room(idx, _("Each room must specify a room_type."))
			try:
				_assert_publicly_bookable(prop, check_in_date, check_out_date, rt)
			except frappe.ValidationError:
				_annotate_last_message(room_index=idx)
				raise
			r_a = cint(rm.get("adults", 0))
			r_c = cint(rm.get("children", 0))
			if r_a < 1:
				_throw_for_room(idx, _("Each room must have at least 1 adult."))
			if r_c < 0:
				_throw_for_room(idx, _("Children count cannot be negative."))
			rtd = frappe.get_cached_doc("Room Type", rt)
			a, c, infants = _party(rtd, r_a, r_c, _child_ages(rm.get("child_ages")))
			above, beds = capacity_overflow(rtd, a, c)
			if above > beds:
				_throw_for_room(idx, TOO_MANY_GUESTS)

		if len(parsed_rooms) == 1:
			room_type = parsed_rooms[0]["room_type"]
			adults = cint(parsed_rooms[0].get("adults", 1))
			children = cint(parsed_rooms[0].get("children", 0))
			meal_plan = parsed_rooms[0].get("meal_plan") or meal_plan
			child_ages = parsed_rooms[0].get("child_ages")
			parsed_rooms = None

	idempotency_key = (idempotency_key or "").strip()[:130]
	if idempotency_key or parsed_rooms:
		# One booking decision at a time for this property, taken before any
		# read of what is already booked: a double submit waits here, then
		# sees the first request's rooms and replays them. The commit (nothing
		# is written yet) drops the older read snapshot.
		from kamra.kamra.doctype.reservation.reservation import (
			lock_property_for_inventory,
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- ends the read snapshot before the inventory lock; nothing has been written
		lock_property_for_inventory(property)
	if idempotency_key:
		replay = _public_replay(
			property, idempotency_key, check_in_date, check_out_date,
			guest_name, phone, parsed_rooms, room_type)
		if replay:
			return replay
	if voucher_code:
		# one answer for every reason a code can't be used (_public_voucher).
		# After the replay: a retry of a booking that used up a single-use
		# code gets that booking back, not a refusal
		_public_voucher(property, voucher_code, date_diff(check_out_date, check_in_date))
	# a retry is answered above from the booking it made, so only new
	# bookings count against what one address, contact and property may hold
	_assert_booking_quota(property, phone, email, check_in_date, check_out_date,
	                      booked_rooms=len(parsed_rooms) if parsed_rooms else 1)

	if parsed_rooms and len(parsed_rooms) > 1:
		_check_booking_room_rate_limit(len(parsed_rooms))

		from kamra.api import _available_rooms_raw, _block_hold
		from kamra.siu.availability import has_active_sius, sellable_count

		req_by_rt = {}
		for rm in parsed_rooms:
			rt = rm["room_type"]
			req_by_rt[rt] = req_by_rt.get(rt, 0) + 1

		for rt, count in req_by_rt.items():
			hold = _block_hold(property, rt, check_in_date, check_out_date)
			if has_active_sius(property, rt):
				left = max(0, sellable_count(property, rt, check_in_date, check_out_date) - (hold or 0))
			else:
				free = _available_rooms_raw(property, rt, check_in_date, check_out_date)
				if hold:
					free = free[:max(0, len(free) - hold)]
				left = len(free)
			if count > left:
				frappe.throw(_("Not enough rooms available for {0} (requested {1}, only {2} left).").format(rt, count, left))

		created_list = []
		total_advance_due = 0.0
		total_amount = 0.0
		overall_status = "Confirmed"
		policy = None
		any_needs_confirmation = False
		confirmation_reasons = []
		any_holiday = False

		# a flat voucher counts once: each room holds a share of it
		shares = None
		if voucher_code:
			from kamra.pricing import quote, validate_voucher
			v = validate_voucher(
				property, voucher_code,
				max(date_diff(check_out_date, check_in_date), 1))
			if v.discount_type != "Percent":
				caps = []
				for idx, rm in enumerate(parsed_rooms):
					a, c, _infants = _party(
						frappe.get_cached_doc("Room Type", rm["room_type"]),
						cint(rm.get("adults", 1)), cint(rm.get("children", 0)),
						_child_ages(rm.get("child_ages")))
					caps.append(quote(
						property, rm["room_type"], check_in_date, check_out_date,
						a, c, rm.get("meal_plan") or None,
						voucher_code=voucher_code,
						pets=int(pets or 0) if idx == 0 else 0)["discount"])
				shares = _split_flat_voucher(v.value, caps)

		frappe.flags.kamra_skip_voucher_consume = True
		try:
			for idx, rm in enumerate(parsed_rooms):
				rt = rm["room_type"]
				rm_adults = cint(rm.get("adults", 1))
				rm_children = cint(rm.get("children", 0))
				rm_meal_plan = rm.get("meal_plan") or ""
				rm_ages = rm.get("child_ages")
				rm_key = f"{idempotency_key}-{idx}" if idempotency_key else ""

				try:
					res = _book_single_stay(
						property=property, room_type=rt, check_in_date=check_in_date,
						check_out_date=check_out_date, guest_name=guest_name, phone=phone,
						email=email, adults=rm_adults, children=rm_children,
						meal_plan=rm_meal_plan, special_requests=special_requests if idx == 0 else "",
						safe_addons=safe_addons if idx == 0 else None,
						voucher_code="" if shares and not shares[idx] else voucher_code,
						voucher_cap=shares[idx] if shares else 0,
						idempotency_key=rm_key, pets=pets if idx == 0 else 0,
						child_ages=rm_ages, marketing_consent=marketing_consent if idx == 0 else 0,
						source_tag=source_tag, prop=prop, commit=False,
					)
				except frappe.ValidationError:
					_annotate_last_message(room_index=idx)
					raise
				created_list.append(res)
				total_advance_due += float(res.get("advance_due") or 0)
				total_amount += float(res.get("amount_after_tax") or 0)
				policy = res.get("payment_policy") or policy
				if res.get("status") != "Confirmed":
					overall_status = res.get("status")
				if res.get("needs_confirmation"):
					any_needs_confirmation = True
					if res.get("confirmation_reason"):
						confirmation_reasons.append(res["confirmation_reason"])
				if res.get("is_holiday"):
					any_holiday = True

			res_names = [r["reservation"] for r in created_list]
			gb_status = "Confirmed" if overall_status == "Confirmed" else "Open"
			gb = frappe.get_doc({
				"doctype": "Group Booking",
				"property": property,
				"group_name": f"{guest_name} ({len(res_names)} rooms)",
				"check_in_date": check_in_date,
				"check_out_date": check_out_date,
				"status": gb_status,
				"deposit_due": round(total_advance_due, 2),
				"master_reservation": res_names[0],
				"master_pays": "Room only",
				"notes": f"Website multi-room booking ({len(res_names)} rooms): {', '.join(res_names)}" + (f"\n{special_requests}" if special_requests else ""),
			}).insert(ignore_permissions=True)

			for r in res_names:
				frappe.db.set_value("Reservation", r, "group_booking", gb.name)

			# One booking, one use, counted under the lock below, as a
			# single-room booking counts it; cancelling a room gives none back.
			# Every discounted room keeps the voucher link (and its share of a
			# flat one) so amendments and night pricing still see it.

			if voucher_code:
				v_name = frappe.db.get_value(
					"Discount Voucher",
					{"voucher_code": voucher_code.strip().upper(),
					 "property": property})
				if v_name:
					from kamra.pricing import consume_voucher_use
					consume_voucher_use(v_name)

			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
			held = [r["reservation"] for r in created_list if r.get("verify")]
			code_sent = _after_public_booking(res_names, held, email, prop)

			return {
				"reservation": res_names[0],
				"reservations": res_names,
				"group_booking": gb.name,
				"amount_after_tax": round(total_amount, 2),
				"advance_due": round(total_advance_due, 2),
				"balance_at_hotel": round(max(0.0, total_amount - total_advance_due), 2),
				"payment_policy": policy,
				"pay_at_hotel": total_advance_due <= 0,
				"status": overall_status,
				"needs_confirmation": any_needs_confirmation,
				"confirmation_reason": confirmation_reasons[0] if confirmation_reasons else None,
				"is_holiday": any_holiday,
				# verify: show the code step; code_sent False means the email
				# failed and the hotel confirms instead
				"verify": bool(held),
				"verify_reservation": held[0] if held else None,
				"code_sent": code_sent,
				"verify_minutes": VERIFY_MINUTES,
				"idempotent_replay": 0,
				"cleaning_fee": float(
					frappe.db.get_value("Property", property, "cleaning_fee") or 0
				),
				"security_deposit_amount": float(
					frappe.db.get_value("Property", property, "security_deposit_amount") or 0
				),
			}
		except Exception:
			frappe.db.rollback()
			raise
		finally:
			frappe.flags.kamra_skip_voucher_consume = False

	_check_booking_room_rate_limit(1)

	out = _book_single_stay(
		property=property, room_type=room_type, check_in_date=check_in_date,
		check_out_date=check_out_date, guest_name=guest_name, phone=phone,
		email=email, adults=adults, children=children,
		meal_plan=meal_plan, special_requests=special_requests,
		safe_addons=safe_addons, voucher_code=voucher_code,
		idempotency_key=idempotency_key, pets=pets,
		child_ages=child_ages, marketing_consent=marketing_consent,
		source_tag=source_tag, prop=prop,
	)
	if out.get("idempotent_replay"):
		return out
	held = [out["reservation"]] if out.get("verify") else []
	out["code_sent"] = _after_public_booking([out["reservation"]], held, email, prop)
	out["verify_minutes"] = VERIFY_MINUTES
	out["verify_reservation"] = held[0] if held else None
	return out


def _after_public_booking(reservations: list[str], held: list[str], email: str,
                          prop) -> bool:
	"""Once a website booking has committed: count it against the caller's
	address, and email one code that confirms the rooms Held for it. When no
	code reaches the guest, the held rooms keep the hotel's own hold window
	so the desk can call and confirm them. True when a code was sent."""
	for name in reservations:
		_note_ip_booking(name)
	if not held:
		return False
	if _send_booking_code(held, email, prop):
		return True
	hold_minutes = cint(getattr(prop, "hold_minutes", None) or 120)
	for name in held:
		frappe.db.set_value("Reservation", name, "hold_expires_on",
		                    add_to_date(now_datetime(), minutes=hold_minutes))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- public caller; persist before returning
	return False


def _code_key(reservation: str) -> str:
	return f"kamra:booking_code:{reservation}"


def _hash_code(reservation: str, code: str) -> str:
	return hashlib.sha256(f"{reservation}:{code}".encode()).hexdigest()


def _send_booking_code(held: list[str], email: str, prop) -> bool:
	"""Email a 6-digit code that confirms the website booking's held rooms.
	The code is kept under the first of them (the booking's
	verify_reservation)."""
	reservation = held[0]
	code = f"{secrets.randbelow(1_000_000):06d}"
	frappe.cache.set_value(
		_code_key(reservation),
		{"hash": _hash_code(reservation, code), "tries": 0, "email": email,
		 "reservations": list(held)},
		expires_in_sec=VERIFY_MINUTES * 60,
	)
	name = escape_html(prop.property_name or "")
	what = (f"Your booking <b>{escape_html(reservation)}</b>" if len(held) == 1 else
	        f"Your booking of {len(held)} rooms (<b>{escape_html(', '.join(held))}</b>)")
	try:
		frappe.sendmail(
			recipients=[email],
			subject=f"{code} is your booking code for {prop.property_name}",
			message=(
				f"<p>{what} at {name} is held for {VERIFY_MINUTES} minutes.</p>"
				f"<p>Enter this code on the booking page to confirm it:</p>"
				f"<p style='font-size:24px;font-weight:600;letter-spacing:4px'>{code}</p>"
				"<p>If you didn't make this booking, ignore this email and the "
				"room is released automatically.</p>"
			),
			now=True,
		)
		return True
	except Exception:
		frappe.log_error(title=f"Booking code email failed for {reservation}")
		return False


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def confirm_booking(reservation: str, code: str):
	"""Confirm a held website booking - every room it holds - with the code
	emailed to the guest."""
	key = _code_key(reservation)
	entry = frappe.cache.get_value(key)
	status = frappe.db.get_value("Reservation", reservation, "status")
	if not entry or status != "Held":
		frappe.throw("This booking code has expired. Please book again.")
	if entry["tries"] >= VERIFY_MAX_TRIES:
		frappe.cache.delete_value(key)
		frappe.throw("Too many wrong codes. Please book again.")
	if not hmac.compare_digest(entry["hash"], _hash_code(reservation, (code or "").strip())):
		entry["tries"] += 1
		frappe.cache.set_value(key, entry, expires_in_sec=VERIFY_MINUTES * 60)
		frappe.throw("That code isn't right. Check the email and try again.")
	frappe.cache.delete_value(key)

	confirmed = []
	with act_as(GUEST_AGENT):  # the same governed writer as book(); the code proved the guest
		for name in entry.get("reservations") or [reservation]:
			res = frappe.get_doc("Reservation", name)
			if res.status != "Held":
				continue  # released meanwhile: the guest books it again
			frappe.flags.kamra_status_transition = True
			try:
				res.status = "Confirmed"
				res.hold_expires_on = None
				res.save(ignore_permissions=True)
			finally:
				frappe.flags.kamra_status_transition = False
			confirmed.append(name)
		_confirm_group_when_all_confirmed(reservation)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- public caller; persist before returning
	return {"reservation": reservation, "reservations": confirmed, "status": "Confirmed"}


def _confirm_group_when_all_confirmed(reservation: str) -> None:
	"""A multi-room website booking's group is Confirmed once every room in
	it is (book() opens it as Open while any room still waits)."""
	group = frappe.db.get_value("Reservation", reservation, "group_booking")
	if not group or frappe.db.get_value("Group Booking", group, "status") != "Open":
		return
	statuses = set(frappe.get_all("Reservation", filters={"group_booking": group},
	                              pluck="status"))
	if statuses == {"Confirmed"}:
		frappe.db.set_value("Group Booking", group, "status", "Confirmed")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=5, seconds=3600)
def resend_booking_code(reservation: str):
	"""Send a fresh code to the email the booking was made with."""
	entry = frappe.cache.get_value(_code_key(reservation))
	if not entry or frappe.db.get_value("Reservation", reservation, "status") != "Held":
		frappe.throw("This booking code has expired. Please book again.")
	prop = frappe.get_cached_doc(
		"Property", frappe.db.get_value("Reservation", reservation, "property"))
	held = entry.get("reservations") or [reservation]
	return {"code_sent": _send_booking_code(held, entry["email"], prop)}


@frappe.whitelist(allow_guest=True)
def access_info(token: str):
	"""Guest access instructions when gates pass (precheckin token)."""
	from kamra.access import guest_access_info
	return guest_access_info(token)


VOUCHER_REFUSED = "This code can't be used for this booking."


def _public_voucher(property: str, code: str, nights: int):
	"""The voucher a website guest may use. Every reason it can't be used -
	unknown, expired, used up, too few nights, kept for the desk - gets the
	same answer, so the booking page can't be used to find a hotel's codes."""
	from kamra.pricing import validate_voucher
	try:
		v = validate_voucher(property, code or "", cint(nights) or 1)
	except frappe.ValidationError:
		v = None
		frappe.clear_messages()  # the specific reason must not reach the guest
	# an unticked "bookable online" keeps a staff / corporate code at the desk
	if not v or v.get("bookable_online") == 0:
		frappe.throw(VOUCHER_REFUSED)
	return v


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=20, seconds=3600)
def check_voucher(property: str, code: str, nights: int = 1):
	"""Live promo-code feedback on the booking page. Never throws - returns
	{ok, message, discount_type, value} so the guest sees a friendly note."""
	code = (code or "").strip()
	if not code:
		return {"ok": False, "message": "Enter a code."}
	try:
		on = frappe.db.get_value(
			"Property", property, ["disabled", "booking_engine_enabled"], as_dict=True)
		if not on or cint(on.disabled) or not cint(on.booking_engine_enabled):
			frappe.throw(VOUCHER_REFUSED)
		v = _public_voucher(property, code, nights)
	except Exception:
		frappe.clear_messages()
		return {"ok": False, "message": VOUCHER_REFUSED}
	from kamra.localization import money_text
	label = (f"{v.value:g}% off" if v.discount_type == "Percent"
	         else f"{money_text(property, v.value, 0)} off")
	return {"ok": True, "message": f"'{v.voucher_code}' applied - {label}.",
	        "discount_type": v.discount_type, "value": float(v.value)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def hosting_enquiry(full_name: str, email: str, phone: str = "",
                    property_name: str = "", rooms: int = 0, city: str = "",
                    message: str = "", country: str = "",
                    interest: str = ""):
	"""Hosting / implementation enquiry from kamrapms.com. Stored first (a lead is
	never lost even without SMTP), then a best-effort email to the team.

	Leads are System Manager–only and purged after
	``hosting_enquiry_retention_months`` (default 24) unless status is Won.
	"""
	# GARP Hotel: this is the vendor's own sales form, mailed to kamrapms.com.
	# A tenant's hotel site has no business taking anonymous leads for Kamra.
	frappe.throw("Not available.", frappe.PermissionError)
	if not (full_name or "").strip() or not (email or "").strip():
		frappe.throw("Name and email are required.")
	doc = frappe.get_doc({
		"doctype": "Hosting Enquiry",
		"full_name": full_name.strip()[:140],
		"email": email.strip()[:140],
		"phone": (phone or "").strip()[:40] or None,
		"property_name": (property_name or "").strip()[:140] or None,
		"rooms": int(rooms or 0),
		"city": (city or "").strip()[:80] or None,
		"country": (country or "").strip()[:80] or None,
		"interest": (interest or "").strip()[:40]
		            if (interest or "").strip() in
		            ("Hosting", "Implementation", "Support AMC", "Partnership")
		            else None,
		"message": (message or "").strip()[:2000] or None,
		"status": "New",
	})
	doc.insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	try:
		frappe.sendmail(
			recipients=["hello@kamrapms.com"],
			subject=f"Kamra {doc.interest or 'Cloud'} enquiry: {doc.full_name}"
			        + (f" ({doc.property_name})" if doc.property_name else ""),
			message=(
				f"<p><b>{doc.full_name}</b> &lt;{doc.email}&gt;"
				+ (f" · {doc.phone}" if doc.phone else "") + "</p>"
				+ (f"<p>Property: {doc.property_name}"
				   + (f", {doc.rooms} rooms" if doc.rooms else "")
				   + (f", {doc.city}" if doc.city else "") + "</p>"
				   if doc.property_name else "")
				+ (f"<p>{doc.message}</p>" if doc.message else "")
				+ f"<p>Ref: {doc.name}</p>"
			),
		)
	except Exception:
		pass  # no SMTP yet - the enquiry is already saved
	booking_url = _demo_booking_url()
	_send_enquiry_receipt(doc, booking_url)
	return {"ok": True, "booking_url": booking_url,
	        "message": "Thanks - we'll get back to you within a day."}


def _demo_booking_url() -> str | None:
	"""The calendar link for demo calls: site_config `kamra_demo_booking_url`
	(https only), so the owner can change it without a release."""
	url = str(frappe.conf.get("kamra_demo_booking_url") or "").strip()
	return url if url.startswith("https://") else None


def _send_enquiry_receipt(doc, booking_url):
	"""Best-effort confirmation to the person who asked, with the demo booking
	link. Replies go to the team inbox."""
	from frappe.utils import escape_html
	book = (f'<p><a href="{escape_html(booking_url)}" style="display:inline-block;'
	        'padding:10px 18px;background:#0f766e;color:#fff;border-radius:6px;'
	        'text-decoration:none">Book a demo</a></p>'
	        "<p>Pick any time that suits you; it takes 30 minutes.</p>"
	        if booking_url else "")
	try:
		frappe.sendmail(
			recipients=[doc.email],
			reply_to="hello@kamrapms.com",
			subject="We've got your enquiry - Kamra PMS",
			message=(
				f"<p>Hi {escape_html(doc.full_name.split()[0])},</p>"
				"<p>Thanks for getting in touch. We've received your enquiry "
				f"(ref {escape_html(doc.name)}) and will reply within a day.</p>"
				+ ("<p>Want to see Kamra in action sooner? Book a demo with us:</p>"
				   if booking_url else "") + book
				+ "<p>Kamra PMS team<br>hello@kamrapms.com</p>"
			),
		)
	except Exception:
		pass  # no SMTP yet - the enquiry is already saved
