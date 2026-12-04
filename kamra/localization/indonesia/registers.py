"""Indonesian statutory registers built from data the PMS already holds.

APOA (Aplikasi Pelaporan Orang Asing): UU 6/2011 on Immigration, art. 72(2),
obliges a lodging operator to report every foreign guest to Imigrasi
within 1x24 hours of their arrival. APOA itself has no public API, so we
produce the register the desk keys in (or uploads) and show which guests
are still missing a detail APOA asks for.

PB1 / PBJT recap: the regional hotel tax is self-assessed monthly (SPTPD)
to the city or regency Bapenda. Each Bapenda has its own form or portal,
so this is the day-by-day worksheet behind that return: revenue by kind,
the part that carried PB1, and the PB1 itself, straight from posted folio
lines. Walk-in restaurant bills settled outside a folio are not on it.
"""

from datetime import datetime, timedelta

import frappe
from frappe.utils import get_datetime, getdate

HOME_NATIONALITIES = {"indonesian", "indonesia", "wni"}
# documents a foreigner can be registered on
FOREIGN_ID_TYPES = {"Passport", "KITAS"}
REPORT_WITHIN = timedelta(hours=24)

ROOM_TYPES = ("Room", "Early Check-in", "Late Checkout")
FNB_TYPES = ("Food & Beverage", "Meal Plan", "Minibar")


def is_foreign(nationality: str | None) -> bool:
	"""A guest is foreign when a nationality is on file and it isn't
	Indonesian. A blank nationality is not guessed either way."""
	nat = (nationality or "").strip().casefold()
	return bool(nat) and nat not in HOME_NATIONALITIES


def missing_apoa_fields(guest: dict) -> list[str]:
	"""What APOA asks for that this guest record still lacks."""
	missing = []
	if (guest.get("id_type") or "") not in FOREIGN_ID_TYPES:
		missing.append("passport/KITAS")
	if not (guest.get("id_number") or "").strip():
		missing.append("document number")
	if not guest.get("date_of_birth"):
		missing.append("date of birth")
	if not guest.get("gender"):
		missing.append("gender")
	return missing


def apoa_row(stay: dict, now: datetime | None = None) -> dict:
	"""One register line. `stay` joins the reservation and its guest."""
	arrived = get_datetime(stay.get("actual_check_in") or stay.get("check_in_date"))
	due = arrived + REPORT_WITHIN
	now = now or get_datetime()
	missing = missing_apoa_fields(stay)
	return {
		"reservation": stay.get("reservation"),
		"guest": stay.get("guest"),
		"full_name": stay.get("full_name") or "",
		"gender": stay.get("gender") or "",
		"date_of_birth": str(stay["date_of_birth"]) if stay.get("date_of_birth") else "",
		"nationality": stay.get("nationality") or "",
		"id_type": stay.get("id_type") or "",
		"id_number": stay.get("id_number") or "",
		"room": (stay.get("room") or "").split("-")[-1],
		"arrival": arrived.strftime("%Y-%m-%d %H:%M"),
		"departure": str(stay.get("check_out_date") or ""),
		"report_due": due.strftime("%Y-%m-%d %H:%M"),
		"overdue": now > due,
		"missing": ", ".join(missing),
	}


def apoa_rows(property: str, from_date: str, to_date: str) -> list[dict]:
	"""Foreign guests who checked in between the two dates (inclusive)."""
	stays = frappe.db.sql(
		"""
		SELECT r.name AS reservation, r.guest, r.room, r.check_in_date,
		       r.check_out_date, r.actual_check_in,
		       g.full_name, g.gender, g.date_of_birth, g.nationality,
		       g.id_type, g.id_number
		FROM `tabReservation` r
		JOIN `tabGuest` g ON g.name = r.guest
		WHERE r.property = %(p)s
		  AND r.status IN ('Checked In', 'Checked Out')
		  AND DATE(COALESCE(r.actual_check_in, r.check_in_date))
		      BETWEEN %(f)s AND %(t)s
		ORDER BY COALESCE(r.actual_check_in, r.check_in_date), r.name
		""",
		{"p": property, "f": str(getdate(from_date)), "t": str(getdate(to_date))},
		as_dict=True)
	now = get_datetime()
	return [apoa_row(s, now) for s in stays if is_foreign(s.nationality)]


def pb1_bucket(charge_type: str | None) -> str:
	if charge_type in ROOM_TYPES:
		return "room_revenue"
	if charge_type in FNB_TYPES:
		return "fnb_revenue"
	return "other_revenue"


def pb1_summarise(lines: list[dict]) -> list[dict]:
	"""Fold posted folio lines into one row per day. Discounts and
	allowances stay in (they reduce what was sold); `taxable` is only the
	part that carried PB1."""
	days: dict[str, dict] = {}
	for ln in lines:
		day = str(ln["posting_date"])
		row = days.setdefault(day, {
			"date": day, "room_revenue": 0.0, "fnb_revenue": 0.0,
			"other_revenue": 0.0, "taxable": 0.0, "pb1": 0.0})
		amount = float(ln.get("amount") or 0)
		row[pb1_bucket(ln.get("charge_type"))] += amount
		if float(ln.get("gst_rate") or 0) > 0:
			row["taxable"] += amount
			row["pb1"] += float(ln.get("gst_amount") or 0)
	out = []
	for day in sorted(days):
		row = days[day]
		row["total_revenue"] = row["room_revenue"] + row["fnb_revenue"] + row["other_revenue"]
		out.append({k: (round(v, 2) if isinstance(v, float) else v) for k, v in row.items()})
	return out


def pb1_rows(properties: str | list[str], from_date: str, to_date: str) -> list[dict]:
	if isinstance(properties, str):
		properties = [properties]
	if not properties:
		return []
	lines = frappe.db.sql(
		"""
		SELECT fc.posting_date, fc.charge_type, fc.amount, fc.gst_rate,
		       fc.gst_amount
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name AND fc.parenttype = 'Folio'
		WHERE f.property IN %(p)s
		  AND fc.posting_date BETWEEN %(f)s AND %(t)s
		""",
		{"p": tuple(properties), "f": str(getdate(from_date)),
		 "t": str(getdate(to_date))},
		as_dict=True)
	return pb1_summarise(lines)
