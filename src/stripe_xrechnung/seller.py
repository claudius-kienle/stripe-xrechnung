"""Builds the ``Seller`` from what the Stripe account already knows about you."""

from __future__ import annotations

from typing import Any

from .client import StripeClient
from .config import Seller
from .errors import MissingDataError

_REQUIRED_HINTS = {
    "name": "business name",
    "address_line1": "support address",
    "postal_code": "support address",
    "city": "support address",
    "country": "support address",
    "contact_name": "business name",
    "contact_phone": "support phone",
    "contact_email": "support email",
    "electronic_address": "support email",
}


def seller_from_account(account: dict[str, Any], tax_ids: list[dict[str, Any]], **overrides: Any) -> Seller:
    """Maps a Stripe Account object and the account's own tax IDs to a ``Seller``.

    From the public details (Dashboard: Settings, Business, Public details): name, support address, phone and
    email. The email is also the address for electronic replies (BT-34). From the tax IDs: ``eu_vat`` becomes the
    USt-IdNr., ``de_stn`` the Steuernummer. Every ``Seller`` field can be given in ``overrides``; those win.
    """
    profile = account.get("business_profile") or {}
    address = profile.get("support_address") or {}
    name = (profile.get("name") or ((account.get("settings") or {}).get("dashboard") or {}).get("display_name")
            or (account.get("company") or {}).get("name"))
    values: dict[str, Any] = {
        "name": name,
        "address_line1": address.get("line1"),
        "address_line2": address.get("line2") or None,
        "postal_code": address.get("postal_code"),
        "city": address.get("city"),
        "country": address.get("country") or account.get("country"),
        "contact_name": name,
        "contact_phone": profile.get("support_phone"),
        "contact_email": profile.get("support_email"),
        "electronic_address": profile.get("support_email"),
        "vat_id": _first(tax_ids, "eu_vat"),
        "tax_number": _first(tax_ids, "de_stn"),
    }
    values.update(overrides)
    for field, source in _REQUIRED_HINTS.items():
        if not str(values.get(field) or "").strip():
            raise MissingDataError(
                f"Seller.{field} is missing: set the {source} in the Stripe Dashboard "
                f"(Settings, Business, Public details) or pass {field}=..."
            )
    if not (values.get("vat_id") or values.get("tax_number")):
        raise MissingDataError(
            "the seller needs a VAT ID or a Steuernummer (BR-DE-16): add it in the Stripe Dashboard as tax ID "
            "'eu_vat' or 'de_stn' (Settings, Tax IDs) or pass vat_id=... or tax_number=..."
        )
    return Seller(**values)


def seller_from_stripe(client: StripeClient | str, **overrides: Any) -> Seller:
    """Reads the seller from the Stripe account of ``client``. See ``seller_from_account``.

    The tax IDs are the defaults for invoices (Settings, Invoices), the ones Stripe prints on its PDFs. Without
    defaults, all of the account's own tax IDs are used. A restricted key needs read access to Account and Tax IDs.
    """
    client = client if isinstance(client, StripeClient) else StripeClient(client)
    account = client.get("/v1/account")
    default_ids = ((account.get("settings") or {}).get("invoices") or {}).get("default_account_tax_ids") or []
    if default_ids:
        tax_ids = [client.get(f"/v1/tax_ids/{tax_id}") for tax_id in default_ids]
    else:
        tax_ids = list(client.list_all("/v1/tax_ids", {"owner": {"type": "self"}}))
    return seller_from_account(account, tax_ids, **overrides)


def _first(tax_ids: list[dict[str, Any]], tax_type: str) -> str | None:
    for tax_id in tax_ids:
        if tax_id.get("type") == tax_type and tax_id.get("value"):
            return str(tax_id["value"]).strip()
    return None
