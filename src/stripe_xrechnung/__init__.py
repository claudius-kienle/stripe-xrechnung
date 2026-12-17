"""Builds XRechnung e-invoices (EN 16931, CII or UBL) from Stripe invoices and credit notes."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from .client import STRIPE_API_VERSION, StripeClient
from .config import Options, Seller
from .convert import convert_cancellation, convert_credit_note, convert_invoice
from .errors import (
    AmbiguousTaxError,
    AmountMismatchError,
    MissingDataError,
    StripeApiError,
    UnsupportedDocumentError,
    XRechnungError,
)
from .fetch import fetch_credit_note_bundle, fetch_invoice_bundle
from .seller import seller_from_account, seller_from_stripe
from .xml import render_xml

__all__ = [
    "STRIPE_API_VERSION",
    "AmbiguousTaxError",
    "AmountMismatchError",
    "EInvoice",
    "MissingDataError",
    "Options",
    "Seller",
    "StripeApiError",
    "StripeClient",
    "UnsupportedDocumentError",
    "XRechnungError",
    "build_cancellation",
    "build_credit_note",
    "build_invoice",
    "convert_cancellation",
    "convert_credit_note",
    "convert_invoice",
    "fetch_credit_note_bundle",
    "fetch_invoice_bundle",
    "render_xml",
    "seller_from_account",
    "seller_from_stripe",
]


@dataclass(frozen=True)
class EInvoice:
    """A rendered XRechnung document."""

    number: str
    syntax: Literal["cii", "ubl"]
    xml: bytes
    data: dict[str, Any]

    @property
    def filename(self) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", self.number) + ".xml"


def _client(client: StripeClient | str) -> StripeClient:
    return client if isinstance(client, StripeClient) else StripeClient(client)


def _render(data: dict[str, Any], options: Options) -> EInvoice:
    return EInvoice(number=data["BT-1"], syntax=options.syntax, xml=render_xml(data, options.syntax), data=data)


def build_invoice(client: StripeClient | str, invoice_id: str, seller: Seller, options: Options | None = None, *,
                  exchange_rate: Decimal | str | None = None, buyer_reference: str | None = None) -> EInvoice:
    """Fetches a finalized Stripe invoice and returns it as XRechnung."""
    options = options or Options()
    bundle = fetch_invoice_bundle(_client(client), invoice_id, include_pdf=options.embed_pdf)
    data = convert_invoice(bundle, seller, options, exchange_rate=exchange_rate, buyer_reference=buyer_reference)
    return _render(data, options)


def build_credit_note(client: StripeClient | str, credit_note_id: str, seller: Seller, options: Options | None = None,
                      *, exchange_rate: Decimal | str | None = None, buyer_reference: str | None = None) -> EInvoice:
    """Fetches a Stripe credit note and returns it as XRechnung credit note (type 381)."""
    options = options or Options()
    bundle = fetch_credit_note_bundle(_client(client), credit_note_id, include_pdf=options.embed_pdf)
    data = convert_credit_note(bundle, seller, options, exchange_rate=exchange_rate, buyer_reference=buyer_reference)
    return _render(data, options)


def build_cancellation(client: StripeClient | str, invoice_id: str, seller: Seller, options: Options | None = None, *,
                       number: str, issue_date: dt.date | None = None, exchange_rate: Decimal | str | None = None,
                       buyer_reference: str | None = None) -> EInvoice:
    """Returns a cancellation (type 381) for a voided Stripe invoice. ``number`` must be a new document number."""
    options = options or Options()
    bundle = fetch_invoice_bundle(_client(client), invoice_id, include_pdf=False, include_payment=False)
    data = convert_cancellation(bundle, seller, options, number=number, issue_date=issue_date,
                                exchange_rate=exchange_rate, buyer_reference=buyer_reference)
    return _render(data, options)
