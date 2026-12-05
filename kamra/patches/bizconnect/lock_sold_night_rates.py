"""Lock the nights of live bookings priced as a whole at the price they were
sold at, before upstream's v40.lock_confirmed_night_rates runs.

Until this release this fork's folio billed a booking with a price of its own
(auto_price off: an OTA's total, an imported or a negotiated amount) at that
price spread over its nights (V7). Upstream now bills only the nights locked
on the booking (Reservation Night Rate), and its backfill locks such a
booking at what upstream's own folio charged before the lock: the season and
occupancy rate of the day, not the price sold. On a site coming from this
fork that would change the bill of every live OTA booking at the upgrade.

So these bookings are locked first, the way upstream locks a new OTA booking
(channel_manager.lock_channel_rates: the total split evenly over the nights,
the room tax, and the levy where the rates hold it, backed out of each).
Upstream's backfill then leaves them alone (it skips a booking that already
has night rates) and locks every other live booking as it always would.

Live = Confirmed, Checked In, Held or Pending Payment, departing today or
later. Amounts on the booking are not touched. Idempotent.
"""

import frappe
from frappe.utils import flt, nowdate

LIVE = ("Confirmed", "Checked In", "Held", "Pending Payment")


def execute():
	if not frappe.db.table_exists("Reservation Night Rate"):
		return
	from kamra.channel_manager import lock_channel_rates

	names = frappe.db.sql(
		"""SELECT r.name FROM `tabReservation` r
		   WHERE r.status IN %(live)s
		     AND r.check_out_date >= %(today)s
		     AND IFNULL(r.auto_price, 0) = 0
		     AND IFNULL(r.amount_after_tax, 0) > 0
		     AND NOT EXISTS (
		       SELECT 1 FROM `tabReservation Night Rate` n
		       WHERE n.parent = r.name AND n.parenttype = 'Reservation')""",
		{"live": LIVE, "today": nowdate()}, pluck=True)
	for name in names:
		try:
			doc = frappe.get_doc("Reservation", name)
			lock_channel_rates(doc, flt(doc.amount_after_tax))
			for i, row in enumerate(doc.get("night_rates") or [], start=1):
				row.parent, row.parenttype, row.parentfield = doc.name, "Reservation", "night_rates"
				row.idx = i
				row.db_insert()
		except Exception:
			frappe.log_error(title=f"Sold-price night-rate lock failed: {name}")
