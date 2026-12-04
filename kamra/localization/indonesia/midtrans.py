"""Midtrans Snap payment pages, on the property's own Midtrans account.

One REST call out (POST /snap/v1/transactions), one HTTP notification in
(kamra.payments.midtrans_webhook). Each transaction names its own
notification URL (X-Override-Notification), so the hotel sets nothing up
in the Midtrans dashboard. Snap takes QRIS, GoPay, ShopeePay, virtual
accounts and cards - whatever the account has switched on.

Settings mapping: key_secret = the Midtrans server key. A server key that
starts with "SB-" is a sandbox key and goes to the sandbox API.

Notifications are verified with Midtrans' signature_key:
SHA512(order_id + status_code + gross_amount + server_key), compared in
constant time. Only a settled payment (or a captured card payment that
passed fraud screening) counts as paid.
"""

import hashlib
import hmac
import json
import re
import time

import frappe
from frappe.utils import get_url

from kamra.site_conf import site_conf

GATEWAY = "Midtrans"
LIVE_API = "https://app.midtrans.com/snap/v1/transactions"
SANDBOX_API = "https://app.sandbox.midtrans.com/snap/v1/transactions"
SIGNUP_URL = "https://dashboard.midtrans.com/register"
_SUFFIX = re.compile(r"-\d{9,}$")
# order_id: up to 50 of A-Z a-z 0-9 - _ . ~
_ORDER_ID_BAD = re.compile(r"[^A-Za-z0-9\-_.~]")
ORDER_ID_MAX = 50


def _webhook_url() -> str:
	return get_url("/api/method/kamra.payments.midtrans_webhook")


def api_for(server_key: str) -> str:
	return SANDBOX_API if (server_key or "").startswith("SB-") else LIVE_API


def order_id_for(reference: str) -> str:
	"""The folio name plus a timestamp. The notification finds its folio from
	this id alone (the only signed field), so a folio name Midtrans can't
	carry unchanged is refused rather than mangled."""
	suffix = f"-{int(time.time())}"
	if _ORDER_ID_BAD.search(reference) or len(reference) + len(suffix) > ORDER_ID_MAX:
		frappe.throw(f"Folio {reference} cannot be used as a Midtrans order id.")
	return reference + suffix


def folio_from_order_id(order_id: str | None) -> str | None:
	if not order_id or not _SUFFIX.search(order_id):
		return None
	return _SUFFIX.sub("", order_id)


def snap_body(*, amount: float, reference: str, description: str,
              customer: dict) -> dict:
	order_id = order_id_for(reference)
	body = {
		# Snap takes whole rupiah only
		"transaction_details": {"order_id": order_id,
		                        "gross_amount": round(float(amount))},
		"custom_field1": description[:255],
		"credit_card": {"secure": True},
	}
	cust = {k: v for k, v in {
		"first_name": customer.get("name"),
		"email": customer.get("email"),
		"phone": customer.get("contact"),
	}.items() if v}
	if cust:
		body["customer_details"] = cust
	return body


def create_link(settings, *, amount: float, currency: str, reference: str,
                description: str, customer: dict, notes: dict) -> tuple[str, str]:
	"""Returns (order id, Snap redirect url)."""
	import requests

	if currency != "IDR":
		frappe.throw("Midtrans payment links are charged in IDR only.")
	key = settings.get_password("key_secret", raise_exception=False)
	if not key:
		frappe.throw("The Midtrans server key is required for live payment links.")
	body = snap_body(amount=amount, reference=reference, description=description,
	                 customer=customer)
	resp = requests.post(api_for(key), json=body, auth=(key, ""), timeout=20,
	                     headers={"Accept": "application/json",
	                              "X-Override-Notification": _webhook_url()})
	if resp.status_code >= 400:
		try:
			msgs = resp.json().get("error_messages") or []
			reason = "; ".join(str(m) for m in msgs) or None
		except ValueError:
			reason = None
		frappe.throw(f"Midtrans refused the payment link: {reason or resp.status_code}")
	return body["transaction_details"]["order_id"], resp.json()["redirect_url"]


def test_link(link_id: str) -> str:
	return f"https://app.sandbox.midtrans.com/snap/v4/redirection/{link_id}"


def info() -> dict:
	return {
		"gateway": GATEWAY,
		"webhook_url": _webhook_url(),
		"signup_url": site_conf("midtrans_signup_url") or SIGNUP_URL,
		"needs_webhook": False,
		"webhook_hint": "Nothing to set up in Midtrans: every payment reports "
		                "back to the address below. Put the server key in Key "
		                "secret (an SB- key uses the sandbox).",
		"pitch": "and take QRIS, GoPay, virtual accounts and cards for "
		         "deposits and bills.",
	}


def signature(order_id: str, status_code: str, gross_amount: str, server_key: str) -> str:
	return hashlib.sha512(
		f"{order_id}{status_code}{gross_amount}{server_key}".encode()).hexdigest()


def _event(payload: bytes) -> dict:
	try:
		event = json.loads(payload or b"{}")
	except ValueError:
		return {}
	return event if isinstance(event, dict) else {}


def is_paid(event: dict) -> bool:
	status = event.get("transaction_status")
	if status == "settlement":
		return True
	return status == "capture" and event.get("fraud_status") in (None, "", "accept")


def webhook_folio(payload: bytes) -> str | None:
	event = _event(payload)
	if not is_paid(event):
		return None
	# only order_id is covered by the signature - custom fields are not, so
	# they must never decide which folio the money lands on
	return folio_from_order_id(event.get("order_id"))


def verify_webhook(settings, payload: bytes, headers: dict) -> dict | None:
	key = settings.get_password("key_secret", raise_exception=False)
	event = _event(payload)
	given = str(event.get("signature_key") or "")
	expected = signature(str(event.get("order_id") or ""),
	                     str(event.get("status_code") or ""),
	                     str(event.get("gross_amount") or ""), key or "")
	if not key or not hmac.compare_digest(given.encode(), expected.encode()):
		frappe.throw("Invalid webhook signature", frappe.PermissionError)
	if not is_paid(event):
		return None
	return {"link_id": event.get("order_id") or "",
	        "amount": float(event.get("gross_amount") or 0)}
