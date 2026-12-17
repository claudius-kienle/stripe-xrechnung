"""Collects everything a conversion needs from Stripe into one plain JSON "bundle".

The conversion (``convert.py``) never calls Stripe. It reads only the bundle, so a bundle saved as JSON makes the
conversion reproducible offline. The tests use recorded bundles.
"""

from __future__ import annotations

import base64
from typing import Any

from .client import STRIPE_API_VERSION, StripeClient
from .errors import StripeApiError, UnsupportedDocumentError

BUNDLE_FORMAT = 1

# Countries for which Stripe offers EU bank transfer funding instructions (virtual IBANs).
_EU_BANK_TRANSFER_COUNTRIES = {"BE", "DE", "ES", "FR", "IE", "NL"}


def _id(value: Any) -> str | None:
    if isinstance(value, dict):
        return value.get("id")
    return value


def fetch_invoice_bundle(client: StripeClient, invoice_id: str, *, include_pdf: bool = True,
                         include_payment: bool = True) -> dict[str, Any]:
    """Loads a finalized invoice and everything needed to convert it.

    ``include_payment`` may create a funding address (virtual IBAN) for the customer when the invoice is paid by bank
    transfer through Stripe (customer balance). That is the same IBAN Stripe shows on its own invoice.
    """
    invoice = client.get(
        f"/v1/invoices/{invoice_id}",
        {"expand": ["total_discount_amounts.discount.source.coupon",
                    "total_discount_amounts.discount.promotion_code"],
         "include": ["shipping_cost.taxes"]},  # only returned when included
    )
    if invoice.get("status") == "draft":
        raise UnsupportedDocumentError(f"invoice {invoice_id} is a draft; only finalized invoices have a number")

    discounts: dict[str, Any] = {}
    for entry in invoice.get("total_discount_amounts") or []:
        discount = entry.get("discount")
        if isinstance(discount, dict):
            discounts[discount["id"]] = _discount_summary(discount)
            entry["discount"] = discount["id"]

    lines = list(client.list_all(f"/v1/invoices/{invoice_id}/lines"))
    invoice["lines"] = {"object": "list", "data": [], "has_more": True, "note": "see bundle['lines']"}

    customer = client.get(f"/v1/customers/{_id(invoice['customer'])}")
    tax_rate_ids = _tax_rate_ids(lines, invoice)
    shipping_cost = invoice.get("shipping_cost") or {}
    for tax in shipping_cost.get("taxes") or []:
        rate = tax.get("rate")
        if rate:
            tax_rate_ids.add(_id(rate))

    bundle: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "api_version": STRIPE_API_VERSION,
        "kind": "invoice",
        "invoice": invoice,
        "lines": lines,
        "customer": customer,
        "tax_rates": _load_tax_rates(client, tax_rate_ids),
        "discounts": discounts,
        "products": _load_products(client, lines),
        "payment": _load_payment(client, invoice, customer) if include_payment else None,
        "pdf": None,
    }
    if include_pdf and invoice.get("invoice_pdf"):
        bundle["pdf"] = base64.b64encode(client.download(invoice["invoice_pdf"])).decode()
    return bundle


def fetch_credit_note_bundle(client: StripeClient, credit_note_id: str, *, include_pdf: bool = True) -> dict[str, Any]:
    """Loads a credit note, its lines and the invoice it corrects."""
    credit_note = client.get(
        f"/v1/credit_notes/{credit_note_id}",
        {"expand": ["discount_amounts.discount.source.coupon", "discount_amounts.discount.promotion_code"],
         "include": ["shipping_cost.taxes"]},
    )
    if credit_note.get("status") == "void":
        raise UnsupportedDocumentError(f"credit note {credit_note_id} is void")
    discounts: dict[str, Any] = {}
    for entry in credit_note.get("discount_amounts") or []:
        discount = entry.get("discount")
        if isinstance(discount, dict):
            discounts[discount["id"]] = _discount_summary(discount)
            entry["discount"] = discount["id"]
    cn_lines = list(client.list_all(f"/v1/credit_notes/{credit_note_id}/lines"))
    credit_note["lines"] = {"object": "list", "data": [], "has_more": True, "note": "see bundle['credit_note_lines']"}

    invoice_bundle = fetch_invoice_bundle(client, _id(credit_note["invoice"]), include_pdf=False, include_payment=False)
    tax_rate_ids = _tax_rate_ids(cn_lines, credit_note)
    tax_rates = dict(invoice_bundle["tax_rates"])
    tax_rates.update(_load_tax_rates(client, tax_rate_ids - set(tax_rates)))
    invoice_bundle["discounts"].update(discounts)

    bundle = dict(invoice_bundle)
    bundle.update({
        "kind": "credit_note",
        "credit_note": credit_note,
        "credit_note_lines": cn_lines,
        "tax_rates": tax_rates,
        "pdf": None,
    })
    if include_pdf and credit_note.get("pdf"):
        bundle["pdf"] = base64.b64encode(client.download(credit_note["pdf"])).decode()
    return bundle


def _discount_summary(discount: dict[str, Any]) -> dict[str, Any]:
    """Keeps only what is needed to name a discount on the e-invoice."""
    source = discount.get("source") or {}
    coupon = source.get("coupon") if isinstance(source, dict) else None
    if coupon is None:
        coupon = discount.get("coupon")  # older shape
    promotion_code = discount.get("promotion_code")
    return {
        "id": discount["id"],
        "deleted": bool(discount.get("deleted")),
        "coupon": {
            "id": coupon.get("id"),
            "name": coupon.get("name"),
            "percent_off": coupon.get("percent_off"),
            "amount_off": coupon.get("amount_off"),
            "currency": coupon.get("currency"),
        } if isinstance(coupon, dict) else None,
        "promotion_code": promotion_code.get("code") if isinstance(promotion_code, dict) else None,
    }


def _tax_rate_ids(lines: list[dict[str, Any]], document: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for line in lines:
        for tax in line.get("taxes") or []:
            details = tax.get("tax_rate_details") or {}
            if details.get("tax_rate"):
                ids.add(_id(details["tax_rate"]))
    for tax in document.get("total_taxes") or []:
        details = tax.get("tax_rate_details") or {}
        if details.get("tax_rate"):
            ids.add(_id(details["tax_rate"]))
    return {i for i in ids if i}


def _load_tax_rates(client: StripeClient, ids: set[str]) -> dict[str, Any]:
    return {tax_rate_id: client.get(f"/v1/tax_rates/{tax_rate_id}") for tax_rate_id in sorted(ids)}


def _load_products(client: StripeClient, lines: list[dict[str, Any]]) -> dict[str, Any]:
    products: dict[str, Any] = {}
    for line in lines:
        details = (line.get("pricing") or {}).get("price_details") or {}
        product_id = _id(details.get("product"))
        if product_id and product_id not in products:
            try:
                product = client.get(f"/v1/products/{product_id}")
            except StripeApiError as e:
                if e.status != 404:
                    raise
                continue  # deleted product: the line description is used instead
            products[product_id] = {
                "id": product["id"],
                "name": product.get("name"),
                "description": product.get("description"),
                "unit_label": product.get("unit_label"),
                "metadata": product.get("metadata") or {},
            }
    return products


def _load_payment(client: StripeClient, invoice: dict[str, Any], customer: dict[str, Any]) -> dict[str, Any]:
    """Finds out how the invoice is (or will be) paid, for the payment instructions (BG-16)."""
    payment: dict[str, Any] = {"payment_method": None, "mandate_reference": None, "bank_transfer": None,
                               "paid_with": None}

    if invoice.get("status") == "paid":
        for entry in client.list_all("/v1/invoice_payments", {
            "invoice": invoice["id"],
            "expand": ["data.payment.payment_intent.payment_method", "data.payment.payment_intent.latest_charge"],
        }):
            if entry.get("status") != "paid":
                continue
            intent = (entry.get("payment") or {}).get("payment_intent")
            if not isinstance(intent, dict):
                payment["paid_with"] = (entry.get("payment") or {}).get("type")
                continue
            if isinstance(intent.get("payment_method"), dict):
                payment["payment_method"] = _payment_method_summary(intent["payment_method"])
            charge = intent.get("latest_charge")
            if isinstance(charge, dict):
                details = charge.get("payment_method_details") or {}
                payment["paid_with"] = details.get("type")
                mandate_id = (details.get("sepa_debit") or {}).get("mandate")
                if mandate_id:
                    payment["mandate_reference"] = _mandate_reference(client, mandate_id)
            break
        if payment["payment_method"] or payment["paid_with"]:
            return payment

    settings = invoice.get("payment_settings") or {}
    types = settings.get("payment_method_types") or []
    if invoice.get("collection_method") == "charge_automatically":
        pm_id = _id(invoice.get("default_payment_method"))
        subscription_id = _id(((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription"))
        if not pm_id and subscription_id:
            subscription = client.get(f"/v1/subscriptions/{subscription_id}")
            pm_id = _id(subscription.get("default_payment_method"))
        if not pm_id:
            pm_id = _id((customer.get("invoice_settings") or {}).get("default_payment_method"))
        if pm_id:
            payment["payment_method"] = _payment_method_summary(client.get(f"/v1/payment_methods/{pm_id}"))
            if payment["payment_method"]["type"] == "sepa_debit":
                payment["mandate_reference"] = _sepa_mandate_reference(client, invoice, pm_id)
        return payment

    if "customer_balance" in types and not customer.get("deleted"):
        payment["bank_transfer"] = _funding_address(client, invoice, customer)
    return payment


def _payment_method_summary(pm: dict[str, Any]) -> dict[str, Any]:
    """Keeps only non-sensitive payment method details (type, card brand and last digits)."""
    summary: dict[str, Any] = {"id": pm.get("id"), "type": pm.get("type")}
    if pm.get("type") == "card":
        card = pm.get("card") or {}
        summary["card"] = {"brand": card.get("brand"), "funding": card.get("funding"), "last4": card.get("last4")}
        summary["holder_name"] = (pm.get("billing_details") or {}).get("name")
    elif pm.get("type") == "sepa_debit":
        sepa = pm.get("sepa_debit") or {}
        summary["sepa_debit"] = {"country": sepa.get("country"), "last4": sepa.get("last4"),
                                 "bank_code": sepa.get("bank_code")}
    return summary


def _sepa_mandate_reference(client: StripeClient, invoice: dict[str, Any], pm_id: str) -> str | None:
    """The mandate of a SEPA debit that has not been paid yet: from a payment already started for this invoice,
    else from the SetupIntent that saved the payment method."""
    for entry in client.list_all("/v1/invoice_payments", {
        "invoice": invoice["id"], "expand": ["data.payment.payment_intent.latest_charge"],
    }):
        intent = (entry.get("payment") or {}).get("payment_intent")
        charge = intent.get("latest_charge") if isinstance(intent, dict) else None
        if isinstance(charge, dict):
            mandate_id = ((charge.get("payment_method_details") or {}).get("sepa_debit") or {}).get("mandate")
            if mandate_id:
                return _mandate_reference(client, mandate_id)
    for setup in client.list_all("/v1/setup_intents", {"payment_method": pm_id}):
        if setup.get("mandate"):
            return _mandate_reference(client, _id(setup["mandate"]) or "")
    return None


def _mandate_reference(client: StripeClient, mandate_id: str) -> str | None:
    try:
        mandate = client.get(f"/v1/mandates/{mandate_id}")
    except StripeApiError:
        return None
    return ((mandate.get("payment_method_details") or {}).get("sepa_debit") or {}).get("reference")


def _funding_address(client: StripeClient, invoice: dict[str, Any], customer: dict[str, Any]) -> dict[str, Any] | None:
    """The bank account the customer transfers to (Stripe's virtual IBAN for this customer)."""
    currency = invoice["currency"]
    options = ((invoice.get("payment_settings") or {}).get("payment_method_options") or {}).get("customer_balance") or {}
    bank_transfer = options.get("bank_transfer") or {}
    transfer_type = bank_transfer.get("type")
    params: dict[str, Any] = {"currency": currency, "funding_type": "bank_transfer"}
    if currency == "eur":
        country = ((bank_transfer.get("eu_bank_transfer") or {}).get("country")
                   or ((customer.get("address") or {}).get("country") or "").upper())
        if country not in _EU_BANK_TRANSFER_COUNTRIES:
            country = "DE"
        params["bank_transfer"] = {"type": "eu_bank_transfer", "eu_bank_transfer": {"country": country}}
    elif transfer_type:
        params["bank_transfer"] = {"type": transfer_type}
    else:
        params["bank_transfer"] = {"type": {"gbp": "gb_bank_transfer", "usd": "us_bank_transfer",
                                            "jpy": "jp_bank_transfer", "mxn": "mx_bank_transfer"}.get(currency, "")}
        if not params["bank_transfer"]["type"]:
            return None
    try:
        instructions = client.post(f"/v1/customers/{customer['id']}/funding_instructions", params)
    except StripeApiError:
        return None
    addresses = (instructions.get("bank_transfer") or {}).get("financial_addresses") or []
    for address in addresses:
        kind = address.get("type")
        data = address.get(kind) or {}
        if kind == "iban":
            return {"type": "iban", "iban": data.get("iban"), "bic": data.get("bic"),
                    "account_holder_name": data.get("account_holder_name")}
    for address in addresses:
        kind = address.get("type")
        data = address.get(kind) or {}
        return {"type": kind, "account_number": data.get("account_number"),
                "bank_code": data.get("sort_code") or data.get("routing_number") or data.get("swift_code")
                or data.get("bank_code"),
                "bic": data.get("swift_code"),
                "account_holder_name": data.get("account_holder_name")}
    return None
