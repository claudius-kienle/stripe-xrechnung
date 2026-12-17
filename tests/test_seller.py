"""The seller is read from the Stripe account's public details and own tax IDs."""

from __future__ import annotations

import copy

import pytest

import cases
from stripe_xrechnung import MissingDataError, convert_invoice, seller_from_account

# Shape of GET /v1/account, placeholder values
ACCOUNT = {
    "id": "acct_example",
    "country": "DE",
    "business_type": "individual",
    "business_profile": {
        "name": "Beispiel Software",
        "support_address": {"line1": "Musterstraße 1", "line2": None, "postal_code": "12345",
                            "city": "Musterstadt", "country": "DE", "state": None},
        "support_email": "support@example.org",
        "support_phone": "+49301234567",
    },
    "settings": {"dashboard": {"display_name": "Beispiel"}, "invoices": {"default_account_tax_ids": ["txi_1"]}},
}
STEUERNUMMER = {"id": "txi_1", "object": "tax_id", "type": "de_stn", "value": "12/345/67890"}
VAT_ID = {"id": "txi_2", "object": "tax_id", "type": "eu_vat", "value": "DE123456789"}


def test_maps_public_details_and_tax_ids():
    seller = seller_from_account(ACCOUNT, [STEUERNUMMER, VAT_ID])
    assert seller.name == "Beispiel Software"
    assert (seller.address_line1, seller.postal_code, seller.city, seller.country) == (
        "Musterstraße 1", "12345", "Musterstadt", "DE")
    assert seller.address_line2 is None
    assert seller.contact_name == "Beispiel Software"
    assert seller.contact_phone == "+49301234567"
    assert seller.contact_email == seller.electronic_address == "support@example.org"
    assert seller.tax_number == "12/345/67890"
    assert seller.vat_id == "DE123456789"
    assert not seller.small_business


def test_overrides_win():
    seller = seller_from_account(ACCOUNT, [STEUERNUMMER], small_business=True, contact_name="Erika Mustermann",
                                 iban="DE02120300000000202051")
    assert seller.small_business and seller.vat_id is None
    assert seller.contact_name == "Erika Mustermann"
    assert seller.iban == "DE02120300000000202051"


def test_small_business_seller_from_account_converts():
    seller = seller_from_account(ACCOUNT, [STEUERNUMMER, VAT_ID], small_business=True)
    data = convert_invoice(cases.load("small_business_untaxed"), seller)
    assert data["BG-4"]["tax_identifier"] == "12/345/67890"
    assert data["BG-4"]["vat_identifier"] == "DE123456789"
    assert data["BG-23"][0]["BT-118"] == "E"


def test_small_business_with_only_steuernummer_is_refused():
    seller = seller_from_account(ACCOUNT, [STEUERNUMMER], small_business=True)
    with pytest.raises(MissingDataError, match="BR-CO-26"):
        convert_invoice(cases.load("small_business_untaxed"), seller)


def test_missing_public_details_name_the_dashboard_setting():
    account = copy.deepcopy(ACCOUNT)
    account["business_profile"]["support_phone"] = None
    with pytest.raises(MissingDataError, match="support phone"):
        seller_from_account(account, [STEUERNUMMER])
    account["business_profile"]["support_address"] = None
    with pytest.raises(MissingDataError, match="support address"):
        seller_from_account(account, [STEUERNUMMER], contact_phone="+49301234567")


def test_missing_tax_id():
    with pytest.raises(MissingDataError, match="de_stn"):
        seller_from_account(ACCOUNT, [])
    assert seller_from_account(ACCOUNT, [], tax_number="12/345/67890").tax_number == "12/345/67890"
