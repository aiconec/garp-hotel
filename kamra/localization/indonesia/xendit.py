"""Xendit Invoices (payment links), on the property's own Xendit account.

One REST call out (POST /v2/invoices), one callback in
(kamra.payments.xendit_webhook). A Xendit invoice page takes QRIS, virtual
accounts, e-wallets (OVO, DANA, ShopeePay, LinkAja) and cards - whatever
the account has switched on. The core decides what a link is for and
posts the money; this module only speaks Xendit.

Settings mapping: key_secret = the Xendit secret API key; webhook_secret =
the callback verification token (Settings -> Webhooks in the Xendit
dashboard). Xendit invoice callbacks carry no body signature - the token
in the x-callback-token header is the only proof of origin, so a call
without a matching token is refused.
"""

import hmac
import json
import re
import time

import frappe
from frappe.utils import get_url

from kamra.site_conf import site_conf

GATEWAY = "Xendit"
API = "https://api.xendit.co/v2/invoices"
SIGNUP_URL = "https://dashboard.xendit.co/register"
# the folio stays the prefix; the suffix makes each re-link unique
_SUFFIX = re.compile(r"-\d{9,}$")
INVOICE_DURATION_SECONDS = 3 * 24 * 3600


def _webhook_url() -> str:
	return get_url("/api/method/kamra.payments.xendit_webhook")


def external_id_for(reference: str) -> str:
	return f"{reference}-{int(time.time())}"


def folio_from_external_id(external_id: str | None) -> str | None:
	if not external_id or not _SUFFIX.search(external_id):
		return None
	return _SUFFIX.sub("", external_id)


def invoice_body(*, amount: float, currency: str, reference: str,
                 description: str, customer: dict) -> dict:
	body = {
		"external_id": external_id_for(reference),
		# IDR has no minor unit on Xendit: whole rupiah only
		"amount": round(float(amount)) if currency == "IDR" else round(float(amount), 2),
		"currency": currency,
		"description": description[:255],
		"invoice_duration": INVOICE_DURATION_SECONDS,
	}
	cust = {k: v for k, v in {
		"given_names": customer.get("name"),
		"email": customer.get("email"),
		"mobile_number": customer.get("contact"),
	}.items() if v}
	if cust:
		body["customer"] = cust
	if customer.get("email"):
		body["payer_email"] = customer["email"]
	return body


def create_link(settings, *, amount: float, currency: str, reference: str,
                description: str, customer: dict, notes: dict) -> tuple[str, str]:
	"""Returns (invoice id, invoice url)."""
	import requests

	secret = settings.get_password("key_secret", raise_exception=False)
	if not secret:
		frappe.throw("The Xendit secret API key is required for live payment links.")
	body = invoice_body(amount=amount, currency=currency, reference=reference,
	                    description=description, customer=customer)
	resp = requests.post(API, json=body, auth=(secret, ""), timeout=20,
	                     headers={"Idempotency-key": body["external_id"]})
	if resp.status_code >= 400:
		try:
			reason = resp.json().get("message")
		except ValueError:
			reason = None
		frappe.throw(f"Xendit refused the payment link: {reason or resp.status_code}")
	data = resp.json()
	return data["id"], data["invoice_url"]


def test_link(link_id: str) -> str:
	return f"https://checkout-staging.xendit.co/web/{link_id}"


def info() -> dict:
	return {
		"gateway": GATEWAY,
		"webhook_url": _webhook_url(),
		"signup_url": site_conf("xendit_signup_url") or SIGNUP_URL,
		"needs_webhook": True,
		"webhook_hint": "In Xendit, open Settings → Webhooks, set the "
		                "\"Invoices paid\" URL to the address below, and copy the "
		                "verification token into Webhook secret.",
		"pitch": "and take QRIS, virtual accounts, e-wallets and cards for "
		         "deposits and bills.",
	}


def _paid_invoice(payload: bytes) -> dict | None:
	try:
		event = json.loads(payload or b"{}")
	except ValueError:
		return None
	if not isinstance(event, dict) or event.get("status") not in ("PAID", "SETTLED"):
		return None
	return event


def webhook_folio(payload: bytes) -> str | None:
	return folio_from_external_id((_paid_invoice(payload) or {}).get("external_id"))


def verify_webhook(settings, payload: bytes, headers: dict) -> dict | None:
	"""The callback token must match the property's own token, compared in
	constant time. No token configured means nothing to trust: refused."""
	token = settings.get_password("webhook_secret", raise_exception=False)
	given = headers.get("x-callback-token") or ""
	if not token or not hmac.compare_digest(given.encode(), token.encode()):
		frappe.throw("Invalid webhook token", frappe.PermissionError)
	event = _paid_invoice(payload) or {}
	return {"link_id": event.get("id") or "",
	        "amount": float(event.get("paid_amount") or event.get("amount") or 0)}
