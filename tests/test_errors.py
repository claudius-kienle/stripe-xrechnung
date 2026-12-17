"""Documents that cannot be expressed as a correct XRechnung must raise a clear error, never produce one."""

from __future__ import annotations

import copy
import dataclasses

import pytest

import cases
from stripe_xrechnung import (
    AmbiguousTaxError,
    AmountMismatchError,
    MissingDataError,
    Options,
    Seller,
    UnsupportedDocumentError,
    convert_cancellation,
    convert_invoice,
)


def _bundle(name: str) -> dict:
    return copy.deepcopy(cases.load(name))


def test_untaxed_shipping_with_manual_rates():
    with pytest.raises(AmbiguousTaxError, match="shipping cost"):
        cases.convert("shipping_untaxed_manual_rates")


def test_untaxed_invoice_without_reason():
    bundle = _bundle("small_business_untaxed")  # no tax and nothing explains why
    with pytest.raises(AmbiguousTaxError):
        convert_invoice(bundle, cases.SELLER)


def test_category_from_customer_metadata():
    bundle = _bundle("small_business_untaxed")
    bundle["customer"]["metadata"]["vat_category"] = "E"
    bundle["customer"]["metadata"]["vat_exemption_reason"] = "Steuerfrei nach § 4 Nr. 21 UStG"
    data = convert_invoice(bundle, cases.SELLER)
    assert data["BG-23"][0]["BT-118"] == "E"


def test_exempt_needs_reason():
    bundle = _bundle("small_business_untaxed")
    bundle["customer"]["metadata"]["vat_category"] = "E"
    with pytest.raises(AmbiguousTaxError):
        convert_invoice(bundle, cases.SELLER)


def test_unknown_category():
    bundle = _bundle("small_business_untaxed")
    bundle["customer"]["metadata"]["vat_category"] = "X"
    with pytest.raises(AmbiguousTaxError, match="unknown VAT category"):
        convert_invoice(bundle, cases.SELLER)


def test_reverse_charge_needs_buyer_vat_id():
    bundle = _bundle("reverse_charge_customer_flag")
    bundle["invoice"]["customer_tax_ids"] = []
    with pytest.raises((AmbiguousTaxError, MissingDataError)):
        convert_invoice(bundle, cases.SELLER)


def test_not_subject_mixed_with_standard_rate():
    bundle = _bundle("mixed_rates_amount_off")
    rate_id = bundle["lines"][0]["taxes"][0]["tax_rate_details"]["tax_rate"]
    bundle["tax_rates"][rate_id] = {**bundle["tax_rates"][rate_id], "metadata": {"vat_category": "O"},
                                    "percentage": 0, "effective_percentage": 0}
    with pytest.raises((AmbiguousTaxError, UnsupportedDocumentError, AmountMismatchError)):
        convert_invoice(bundle, cases.SELLER)


def test_not_subject_needs_seller_tax_number():
    seller = dataclasses.replace(cases.SELLER, tax_number=None)
    with pytest.raises(MissingDataError):
        convert_invoice(_bundle("non_eu_customer"), seller)


def test_foreign_currency_needs_exchange_rate():
    with pytest.raises(MissingDataError, match="exchange"):
        convert_invoice(_bundle("usd_invoice"), cases.SELLER)


def test_foreign_currency_without_vat_needs_no_rate():
    bundle = _bundle("non_eu_customer")
    bundle["invoice"]["currency"] = "usd"
    for line in bundle["lines"]:
        line["currency"] = "usd"
    data = convert_invoice(bundle, cases.SELLER)
    assert data["BT-5"] == "USD"


def test_customer_without_address():
    bundle = _bundle("exclusive_19_discount")
    bundle["invoice"]["customer_address"] = None
    bundle["customer"]["address"] = None
    with pytest.raises(MissingDataError, match="address"):
        convert_invoice(bundle, cases.SELLER)


def test_customer_without_name():
    bundle = _bundle("exclusive_19_discount")
    bundle["invoice"]["customer_name"] = None
    bundle["customer"]["name"] = None
    with pytest.raises(MissingDataError, match="name"):
        convert_invoice(bundle, cases.SELLER)


def test_draft_and_void():
    bundle = _bundle("exclusive_19_discount")
    bundle["invoice"]["status"] = "draft"
    with pytest.raises(UnsupportedDocumentError):
        convert_invoice(bundle, cases.SELLER)
    with pytest.raises(UnsupportedDocumentError, match="convert_cancellation"):
        convert_invoice(_bundle("voided"), cases.SELLER)
    with pytest.raises(UnsupportedDocumentError):
        convert_cancellation(_bundle("exclusive_19_discount"), cases.SELLER, number="X-1")


def test_totals_that_do_not_add_up():
    bundle = _bundle("exclusive_19_discount")
    bundle["invoice"]["total"] += 1
    with pytest.raises(AmountMismatchError):
        convert_invoice(bundle, cases.SELLER)


def test_line_amounts_that_do_not_add_up():
    bundle = _bundle("exclusive_19_discount")
    bundle["lines"][0]["taxes"][0]["taxable_amount"] += 1
    with pytest.raises(AmountMismatchError):
        convert_invoice(bundle, cases.SELLER)


def test_sales_tax_is_refused():
    bundle = _bundle("stripe_tax_de")
    rate_id = bundle["lines"][0]["taxes"][0]["tax_rate_details"]["tax_rate"]
    bundle["tax_rates"][rate_id]["tax_type"] = "sales_tax"
    with pytest.raises(UnsupportedDocumentError, match="VAT"):
        convert_invoice(bundle, cases.SELLER)


def test_two_taxes_on_one_line():
    bundle = _bundle("exclusive_19_discount")
    bundle["lines"][0]["taxes"].append(bundle["lines"][0]["taxes"][0])
    with pytest.raises(UnsupportedDocumentError):
        convert_invoice(bundle, cases.SELLER)


def test_buyer_reference_from_argument():
    data = convert_invoice(_bundle("exclusive_19_discount"), cases.SELLER, buyer_reference="991-12345-67")
    assert data["BT-10"] == "991-12345-67"


def test_english_texts():
    data = convert_invoice(_bundle("reverse_charge_eu"), cases.SELLER, Options(language="en"))
    assert data["BG-23"][0]["BT-120"].startswith("Reverse charge")


def test_seller_must_be_identifiable():
    seller = dataclasses.replace(cases.SMALL_BUSINESS, vat_id=None)  # only a Steuernummer
    with pytest.raises(MissingDataError, match="BR-CO-26"):
        convert_invoice(_bundle("small_business_untaxed"), seller)


def test_seller_id_identifies_seller():
    data = convert_invoice(_bundle("small_business_untaxed"), cases.SMALL_BUSINESS_SELLER_ID)
    assert data["BG-4"]["identifiers"] == {"": "12/345/67890"}


def test_seller_validation():
    with pytest.raises(MissingDataError, match="BR-DE-16"):
        dataclasses.replace(cases.SELLER, vat_id=None, tax_number=None)
    with pytest.raises((ValueError, MissingDataError)):
        dataclasses.replace(cases.SELLER, country="Germany")
    with pytest.raises((MissingDataError, TypeError)):
        Seller(name="X")  # type: ignore[call-arg]
