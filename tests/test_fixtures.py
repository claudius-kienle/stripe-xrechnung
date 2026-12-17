"""Converts every invoice and credit note recorded from Stripe test mode and checks the result.

The KoSIT validator (the official XRechnung validator) checks all documents in one run. Download it with
``scripts/fetch_validator.sh``; it needs Java 11+ (set KOSIT_JAVA if ``java`` on PATH is older).
"""

from __future__ import annotations

import base64
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree

import cases
from stripe_xrechnung import AmbiguousTaxError, kosit, render_xml

VALIDATOR = Path(__file__).parent.parent / ".validator"

# Fixtures that must not convert, with the error expected.
REFUSED = {"shipping_untaxed_manual_rates": AmbiguousTaxError}

# Warnings caused by Stripe test data, not by the conversion.
ALLOWED_WARNINGS = {
    # Stripe test mode hands out virtual IBANs with a wrong checksum.
    "bank_transfer_leitweg": ("BR-DE-19",),
}

CONVERTIBLE = [n for n in cases.names() if n not in REFUSED]
DOCUMENTS = [(n, s) for n in CONVERTIBLE for s in ("cii", "ubl")]


def _money(value: int, exponent: int) -> Decimal:
    return Decimal(value).scaleb(-exponent)


def _exponent(currency: str) -> int:
    return {"jpy": 0}.get(currency, 2)


@pytest.fixture(scope="session")
def rendered() -> dict[tuple[str, str], bytes]:
    return {(n, s): render_xml(cases.convert(n, s), s) for n, s in DOCUMENTS}


@pytest.fixture(scope="session")
def validation(rendered):
    if not (VALIDATOR / "validator.jar").exists():
        pytest.skip("KoSIT validator missing: run scripts/fetch_validator.sh")
    try:
        java = kosit.find_java()
    except RuntimeError as e:
        pytest.skip(str(e))
    results = kosit.validate({f"{n}-{s}.xml": xml for (n, s), xml in rendered.items()}, VALIDATOR, java=java)
    return {(n, s): results[f"{n}-{s}.xml"] for n, s in DOCUMENTS}


def test_all_fixtures_covered():
    assert len(CONVERTIBLE) >= 30


@pytest.mark.parametrize(("name", "syntax"), DOCUMENTS, ids=[f"{n}-{s}" for n, s in DOCUMENTS])
def test_kosit_accepts(validation, name, syntax):
    result = validation[(name, syntax)]
    assert result.acceptable, result.errors
    assert result.errors == []
    allowed = ALLOWED_WARNINGS.get(name, ())
    unexpected = [w for w in result.warnings if not any(f"[{rule}]" in w for rule in allowed)]
    assert unexpected == []


@pytest.mark.parametrize("name", CONVERTIBLE)
def test_totals_match_stripe(name):
    bundle = cases.load(name)
    data = cases.convert(name)
    special = cases.SPECIAL.get(name, {})
    document = bundle["credit_note"] if bundle["kind"] == "credit_note" else bundle["invoice"]
    exp = _exponent(document["currency"])
    assert Decimal(data["BT-112"]) == _money(document["total"], exp)
    assert Decimal(data["BT-109"]) == _money(document["total_excluding_tax"], exp)
    assert Decimal(data["BT-110"]) == Decimal(data["BT-112"]) - Decimal(data["BT-109"])
    assert Decimal(data["BT-115"]) == Decimal(data["BT-112"]) - Decimal(data.get("BT-113") or 0)
    lines = sum(Decimal(line["BT-131"]) for line in data["BG-25"])
    assert Decimal(data["BT-106"]) == lines
    if bundle["kind"] == "invoice" and not special.get("cancellation"):
        assert data["BT-3"] == "380"
        # Stripe's amount_remaining also contains an older unpaid balance; the e-invoice only asks for this invoice.
        remaining = min(_money(document["amount_remaining"], exp), _money(document["total"], exp))
        assert Decimal(data["BT-115"]) == max(remaining, Decimal(0))
        assert data["BT-1"] == document["number"]
    else:
        assert data["BT-3"] == "381"
        assert data["BT-115"] in ("0", "0.00")


@pytest.mark.parametrize("name", CONVERTIBLE)
def test_xrechnung_identifier(name, rendered):
    root = etree.fromstring(rendered[(name, "cii")])
    ids = root.xpath("//*[local-name()='GuidelineSpecifiedDocumentContextParameter']/*[local-name()='ID']/text()")
    assert ids == ["urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"]
    root = etree.fromstring(rendered[(name, "ubl")])
    assert root.xpath("//*[local-name()='CustomizationID']/text()") == [ids[0]]
    assert b"xsi:nil" not in rendered[(name, "cii")]


def _categories(data):
    return [(g["BT-118"], g["BT-119"]) for g in data["BG-23"]]


def test_discount_becomes_line_allowance():
    data = cases.convert("exclusive_19_discount")
    allowances = [a for line in data["BG-25"] for a in line.get("BG-27", [])]
    assert allowances and all(a["reason"] == "Rabatt: Schulrabatt" and a["reason_code"] == "95" for a in allowances)
    assert _categories(data) == [("S", "19")]


def test_mixed_rates():
    assert sorted(_categories(cases.convert("mixed_rates_amount_off"))) == [("S", "19"), ("S", "7")]


def test_inclusive_tax_is_shown_net():
    data = cases.convert("inclusive_19")
    assert Decimal(data["BT-112"]) == Decimal("109.64")
    assert all(Decimal(line["BT-146"]) < Decimal(line["BT-131"]) * 2 for line in data["BG-25"])


def test_reverse_charge():
    for name in ("reverse_charge_eu", "reverse_charge_customer_flag", "stripe_tax_reverse_charge"):
        data = cases.convert(name)
        assert _categories(data) == [("AE", "0")]
        assert data["BG-23"][0]["BT-121"] == "VATEX-EU-AE"
        assert data["BG-7"]["vat_identifier"]


def test_non_eu_customer_is_not_subject_to_vat():
    for name in ("non_eu_customer", "stripe_tax_non_eu"):
        data = cases.convert(name)
        assert _categories(data) == [("O", "0")]
        assert "vat_identifier" not in data["BG-4"]
        assert data["BG-4"]["tax_identifier"] == cases.SELLER.tax_number
        assert all("BT-152" not in line for line in data["BG-25"])


def test_exempt_from_tax_rate_metadata():
    data = cases.convert("exempt_metadata")
    assert _categories(data) == [("E", "0")]
    assert data["BG-23"][0]["BT-120"] == "Steuerfrei nach § 4 Nr. 21 UStG"


def test_small_business():
    data = cases.convert("small_business_untaxed")
    assert _categories(data) == [("E", "0")]
    assert "19 UStG" in data["BG-23"][0]["BT-120"]


def test_card_payment():
    data = cases.convert("card_credit_paid")
    assert data["BT-81"] == "54"
    assert data["BT-87"] == "4242"
    assert Decimal(data["BT-115"]) == 0
    assert cases.convert("card_debit_paid")["BT-81"] == "55"


def test_sepa_debit_mentions_mandate():
    data = cases.convert("sepa_debit")
    assert data["BT-81"] == "68"
    assert "Mandatsreferenz" in data["BT-82"]


def test_bank_transfer_to_virtual_iban_with_leitweg_id():
    bundle = cases.load("bank_transfer_leitweg")
    data = cases.convert("bank_transfer_leitweg")
    assert data["BT-10"] == "04011000-1234512345-06"
    assert data["BT-81"] == "58"
    assert data["BT-84"] == bundle["payment"]["bank_transfer"]["iban"]
    assert data["BT-83"] == bundle["invoice"]["number"]
    assert data["BG-13"]["addr_l1"] == "Schulweg 11"
    assert data["BG-24"][0]["BT-125"] == bundle["pdf"]


def test_seller_iban_when_no_payment_details():
    data = cases.convert("custom_fields_memo")
    assert data["BT-81"] == "58"
    assert data["BT-84"] == cases.SELLER.iban


def test_custom_fields_and_memo_become_notes():
    notes = " ".join(n["BT-22"] if isinstance(n, dict) else n for n in cases.convert("custom_fields_memo")["BG-1"])
    assert "PO-2027-0042" in notes and "Vielen Dank" in notes and "Kostenstelle" in notes


def test_purchase_order_from_custom_field():
    from stripe_xrechnung import Options

    data = cases.convert("custom_fields_memo", options=Options(purchase_order_custom_field="Bestellnummer"))
    assert data["BT-13"] == "PO-2027-0042"


def test_balance_credit_is_prepaid():
    data = cases.convert("balance_credit_applied")
    assert Decimal(data["BT-113"]) == Decimal("20.00")
    assert Decimal(data["BT-115"]) == Decimal("39.50")


def test_negative_proration_has_negative_quantity():
    for name in ("proration_upgrade", "proration_downgrade_negative"):
        lines = cases.convert(name)["BG-25"]
        negative = [line for line in lines if Decimal(line["BT-131"]) < 0]
        assert negative and all(Decimal(line["BT-129"]) < 0 and Decimal(line["BT-146"]) > 0 for line in negative)
        assert all("BT-134" in line and "BT-135" in line for line in lines)


def test_negative_invoice_has_nothing_due():
    data = cases.convert("proration_downgrade_negative")
    assert Decimal(data["BT-112"]) < 0
    assert Decimal(data["BT-115"]) == 0


def test_trial_zero_invoice():
    data = cases.convert("trial_zero")
    assert Decimal(data["BT-112"]) == 0


def test_subscription_period():
    data = cases.convert("renewal_period")
    line = data["BG-25"][0]
    assert line["BT-134"] < line["BT-135"]


def test_decimal_prices():
    lines = cases.convert("tiered_and_decimal")["BG-25"]
    for line in lines:
        base = Decimal(line.get("BT-149", "1"))
        assert abs(Decimal(line["BT-146"]) * Decimal(line["BT-129"]) / base - Decimal(line["BT-131"])) < Decimal("0.01")


def test_foreign_currency_has_vat_in_eur():
    data = cases.convert("usd_invoice")
    assert data["BT-5"] == "USD" and data["BT-6"] == "EUR"
    assert Decimal(data["BT-111"]) == (Decimal(data["BT-110"]) * Decimal("0.9234")).quantize(Decimal("0.01"))
    assert cases.convert("jpy_invoice")["BT-112"] == "11899"


def test_many_lines_are_all_fetched():
    assert len(cases.convert("many_lines")["BG-25"]) == 105


def test_shipping_charge():
    data = cases.convert("stripe_tax_shipping")
    assert data["BG-21"][0]["amount"] == "5.90"
    assert data["BG-21"][0]["vat_category_code"] == "S"


def test_credit_notes_reference_invoice():
    for name in ("credit_note_refund", "credit_note_balance_custom", "credit_note_out_of_band",
                 "credit_note_pre_payment"):
        bundle = cases.load(name)
        data = cases.convert(name)
        assert data["BT-1"] == bundle["credit_note"]["number"]
        assert data["BG-3"][0]["BT-25"] == bundle["invoice"]["number"]
        assert all(Decimal(line["BT-131"]) > 0 for line in data["BG-25"])


def test_cancellation():
    data = cases.convert("voided")
    assert data["BT-3"] == "381"
    assert data["BT-1"].startswith("STORNO-")
    assert "BG-24" not in data


def test_embedded_pdf_is_valid_base64():
    data = cases.convert("bank_transfer_leitweg")
    assert base64.b64decode(data["BG-24"][0]["BT-125"]).startswith(b"%PDF")
