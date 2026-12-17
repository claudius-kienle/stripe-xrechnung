"""How each recorded fixture is converted. Shared by the tests and ``scripts/check_fixtures.py``."""

from __future__ import annotations

import base64
import dataclasses
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from stripe_xrechnung import Options, Seller, convert_cancellation, convert_credit_note, convert_invoice

FIXTURES = Path(__file__).parent / "fixtures"

SELLER = Seller(
    name="Beispiel GmbH", address_line1="Musterstraße 1", postal_code="12345", city="Musterstadt", country="DE",
    contact_name="Max Muster", contact_phone="+49 123 456789", contact_email="billing@example.com",
    electronic_address="billing@example.com", vat_id="DE123456789", tax_number="12/345/67890",
    iban="DE02120300000000202051", bic="BYLADEM1001", trading_name="Beispiel",
    legal_registration_id="HRB 12345",
)
# A small business with a USt-IdNr. but no register entry, the usual case.
SMALL_BUSINESS = dataclasses.replace(SELLER, legal_registration_id=None, small_business=True)
# Only a Steuernummer: identified to the buyer by a seller ID (BT-29) instead (BR-CO-26).
SMALL_BUSINESS_SELLER_ID = dataclasses.replace(SMALL_BUSINESS, vat_id=None, seller_id="12/345/67890")

# A minimal valid PDF, used where a fixture was recorded without its PDF.
DUMMY_PDF = base64.b64encode(
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj 2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
).decode()

SPECIAL: dict[str, dict[str, Any]] = {
    "small_business_untaxed": {"seller": SMALL_BUSINESS},
    "small_business_seller_id": {"seller": SMALL_BUSINESS_SELLER_ID},
    "usd_invoice": {"exchange_rate": Decimal("0.9234")},
    "jpy_invoice": {"exchange_rate": Decimal("0.0061")},
    "voided": {"cancellation": True},
}


def load(name: str) -> dict[str, Any]:
    bundle = json.loads((FIXTURES / f"{name}.json").read_text())
    if not bundle.get("pdf"):
        bundle["pdf"] = DUMMY_PDF
    return bundle


def names() -> list[str]:
    return sorted(p.stem for p in FIXTURES.glob("*.json"))


def convert(name: str, syntax: str = "cii", options: Options | None = None) -> dict[str, Any]:
    bundle = load(name)
    special = SPECIAL.get(name, {})
    seller = special.get("seller", SELLER)
    options = options or Options(syntax=syntax)  # type: ignore[arg-type]
    rate = special.get("exchange_rate")
    if special.get("cancellation"):
        return convert_cancellation(bundle, seller, options, number=f"STORNO-{bundle['invoice']['number']}",
                                    exchange_rate=rate)
    if bundle["kind"] == "credit_note":
        return convert_credit_note(bundle, seller, options, exchange_rate=rate)
    return convert_invoice(bundle, seller, options, exchange_rate=rate)
