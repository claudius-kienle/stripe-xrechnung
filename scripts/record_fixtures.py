#!/usr/bin/env python3
"""Creates real invoices in a Stripe *test mode* account and records them as test fixtures.

Every object it creates carries the metadata key ``stripe_xrechnung_fixture``. All names, addresses and VAT IDs are
synthetic. The key is read from the environment variable STRIPE_TEST_KEY (or from ``--env-file``) and must be a
test-mode key.

    STRIPE_TEST_KEY=sk_test_... python scripts/record_fixtures.py                # all scenarios
    STRIPE_TEST_KEY=sk_test_... python scripts/record_fixtures.py proration_upgrade trial_zero

Stripe Tax scenarios need Stripe Tax set up in the test account (head office and a German registration); pass
``--setup-stripe-tax`` once to configure that.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from stripe_xrechnung.client import StripeClient  # noqa: E402
from stripe_xrechnung.errors import StripeApiError, XRechnungError  # noqa: E402
from stripe_xrechnung.fetch import fetch_credit_note_bundle, fetch_invoice_bundle  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
TAG = "stripe_xrechnung_fixture"
KEEP_PDF: set[str] = set()  # Stripe PDFs show the account address: tests use a dummy PDF

ADDRESS_DE = {"line1": "Schulstraße 5", "postal_code": "54321", "city": "Beispielstadt", "country": "DE"}
ADDRESS_FR = {"line1": "12 rue de l'Exemple", "postal_code": "75001", "city": "Paris", "country": "FR"}
ADDRESS_US = {"line1": "100 Example Ave", "postal_code": "94105", "city": "San Francisco", "state": "CA",
              "country": "US"}
ADDRESS_JP = {"line1": "1-1 Example", "postal_code": "100-0001", "city": "Tokyo", "country": "JP"}


class Recorder:
    def __init__(self, client: StripeClient, run_id: str):
        self.c = client
        self.run_id = run_id
        self._tax_rates: dict[tuple, str] = {}
        self._products: dict[str, str] = {}

    # -- helpers ------------------------------------------------------------------------------------------------

    def meta(self, scenario: str, **extra: str) -> dict[str, str]:
        return {TAG: f"{self.run_id}:{scenario}", **extra}

    def tax_rate(self, percentage: float, *, inclusive: bool = False, display: str = "USt", **metadata: str) -> str:
        key = (percentage, inclusive, display, tuple(sorted(metadata.items())))
        if key not in self._tax_rates:
            rate = self.c.post("/v1/tax_rates", {
                "display_name": display, "percentage": percentage, "inclusive": inclusive, "country": "DE",
                "jurisdiction": "DE", "tax_type": "vat", "metadata": {TAG: self.run_id, **metadata},
            })
            self._tax_rates[key] = rate["id"]
        return self._tax_rates[key]

    def product(self, name: str, **params: Any) -> str:
        if name not in self._products:
            self._products[name] = self.c.post("/v1/products", {"name": name, "metadata": {TAG: self.run_id},
                                                               **params})["id"]
        return self._products[name]

    def price(self, product: str, amount: int | None = None, *, currency: str = "eur", interval: str | None = "month",
              **params: Any) -> str:
        data: dict[str, Any] = {"product": self.product(product), "currency": currency,
                                "metadata": {TAG: self.run_id}, **params}
        if amount is not None:
            data["unit_amount"] = amount
        if interval:
            data["recurring"] = {"interval": interval}
        return self.c.post("/v1/prices", data)["id"]

    def customer(self, scenario: str, name: str, *, address: dict | None = None, email: str | None = None,
                 tax_ids: list[dict] = (), clock: str | None = None, **params: Any) -> dict:
        customer = self.c.post("/v1/customers", {
            "name": name,
            "email": email or f"rechnung+{scenario}@example.org",
            "address": address or ADDRESS_DE,
            "metadata": self.meta(scenario, **params.pop("metadata", {})),
            "test_clock": clock,
            **params,
        })
        for tax_id in tax_ids:
            self.c.post(f"/v1/customers/{customer['id']}/tax_ids", tax_id)
        return customer

    def clock(self, scenario: str) -> str:
        return self.c.post("/v1/test_helpers/test_clocks", {"frozen_time": int(time.time()), "name": scenario})["id"]

    def advance(self, clock: str, to: int) -> None:
        self.c.post(f"/v1/test_helpers/test_clocks/{clock}/advance", {"frozen_time": to})
        for _ in range(120):
            status = self.c.get(f"/v1/test_helpers/test_clocks/{clock}")["status"]
            if status == "ready":
                return
            if status == "internal_failure":
                raise RuntimeError("test clock failed")
            time.sleep(2)
        raise TimeoutError("test clock did not advance")

    def invoice(self, scenario: str, customer: dict, items: list[dict], *, finalize: bool = True,
                **params: Any) -> dict:
        invoice = self.c.post("/v1/invoices", {
            "customer": customer["id"], "collection_method": "send_invoice", "days_until_due": 14,
            "pending_invoice_items_behavior": "exclude", "metadata": self.meta(scenario),
            "currency": params.pop("currency", "eur"), **params,
        })
        for item in items:
            self.c.post("/v1/invoiceitems", {"customer": customer["id"], "invoice": invoice["id"],
                                             "metadata": self.meta(scenario), **item})
        if finalize:
            invoice = self.c.post(f"/v1/invoices/{invoice['id']}/finalize", {"auto_advance": False})
        return invoice

    def attach_card(self, customer: dict, test_pm: str) -> str:
        pm = self.c.post(f"/v1/payment_methods/{test_pm}/attach", {"customer": customer["id"]})
        self.c.post(f"/v1/customers/{customer['id']}", {"invoice_settings": {"default_payment_method": pm["id"]}})
        return pm["id"]

    def attach_sepa(self, customer: dict) -> str:
        pm = self.c.post("/v1/payment_methods", {
            "type": "sepa_debit", "sepa_debit": {"iban": "DE89370400440532013000"},
            "billing_details": {"name": customer["name"], "email": customer["email"]},
        })["id"]
        self.c.post(f"/v1/payment_methods/{pm}/attach", {"customer": customer["id"]})
        self.c.post(f"/v1/customers/{customer['id']}", {"invoice_settings": {"default_payment_method": pm}})
        return pm

    def subscription(self, scenario: str, customer: dict, items: list[dict], **params: Any) -> dict:
        sub = self.c.post("/v1/subscriptions", {
            "customer": customer["id"], "items": items, "metadata": self.meta(scenario),
            "expand": ["latest_invoice"], **params,
        })
        sub["latest_invoice"] = self.finalized(sub["latest_invoice"])
        return sub

    def finalized(self, invoice: dict) -> dict:
        if invoice and invoice["status"] == "draft":
            return self.c.post(f"/v1/invoices/{invoice['id']}/finalize", {"auto_advance": False})
        return invoice

    # -- scenarios ----------------------------------------------------------------------------------------------
    # Each returns ("invoice" | "credit_note" | "void", id).

    def s_exclusive_19_discount(self, s: str):
        tr = self.tax_rate(19)
        coupon = self.c.post("/v1/coupons", {"percent_off": 10, "duration": "once", "name": "Schulrabatt",
                                              "metadata": self.meta(s)})
        cus = self.customer(s, "Gymnasium Beispielstadt")
        inv = self.invoice(s, cus, [
            {"amount": 10000, "currency": "eur", "description": "Jahreslizenz"},
            {"quantity": 3, "unit_amount_decimal": "333.3", "currency": "eur", "description": "Zusatzmodul"},
        ], default_tax_rates=[tr], discounts=[{"coupon": coupon["id"]}])
        return "invoice", inv["id"]

    def s_mixed_rates_amount_off(self, s: str):
        coupon = self.c.post("/v1/coupons", {"amount_off": 1234, "currency": "eur", "duration": "once",
                                              "name": "Gutschein 12,34 €", "metadata": self.meta(s)})
        cus = self.customer(s, "Realschule Musterdorf")
        inv = self.invoice(s, cus, [
            {"amount": 9999, "currency": "eur", "description": "Software (19 %)", "tax_rates": [self.tax_rate(19)]},
            {"quantity": 7, "unit_amount_decimal": "1499", "currency": "eur", "description": "Broschüren (7 %)",
             "tax_rates": [self.tax_rate(7, display="USt ermäßigt")]},
            {"amount": 1, "currency": "eur", "description": "Rundung", "tax_rates": [self.tax_rate(19)]},
        ], discounts=[{"coupon": coupon["id"]}])
        return "invoice", inv["id"]

    def s_inclusive_19(self, s: str):
        coupon = self.c.post("/v1/coupons", {"percent_off": 15, "duration": "once", "metadata": self.meta(s)})
        cus = self.customer(s, "Grundschule Am Bach")
        inv = self.invoice(s, cus, [
            {"amount": 11900, "currency": "eur", "description": "Lizenz brutto"},
            {"quantity": 3, "unit_amount_decimal": "333", "currency": "eur", "description": "Kleinteile brutto"},
        ], default_tax_rates=[self.tax_rate(19, inclusive=True, display="USt inkl.")],
            discounts=[{"coupon": coupon["id"]}])
        return "invoice", inv["id"]

    def s_card_credit_paid(self, s: str):
        cus = self.customer(s, "Gesamtschule Nord")
        self.attach_card(cus, "pm_card_visa")
        sub = self.subscription(s, cus, [{"price": self.price("Abo Monat", 2900)}],
                                default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_card_debit_paid(self, s: str):
        cus = self.customer(s, "Berufsschule Süd")
        self.attach_card(cus, "pm_card_visa_debit")
        sub = self.subscription(s, cus, [{"price": self.price("Abo Monat", 2900), "quantity": 2}],
                                default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_sepa_debit(self, s: str):
        cus = self.customer(s, "Förderverein Gymnasium")
        cus_pm = self.attach_sepa(cus)
        sub = self.subscription(s, cus, [{"price": self.price("Abo Jahr", 9900, interval="year")}],
                                default_tax_rates=[self.tax_rate(19)], payment_behavior="allow_incomplete")
        invoice = sub["latest_invoice"]["id"]
        # SEPA debit is not enabled for SetupIntents in the sandbox: confirm the first payment with a mandate.
        for entry in self.c.get("/v1/invoice_payments", {"invoice": invoice})["data"]:
            intent = (entry.get("payment") or {}).get("payment_intent")
            if intent:
                self.c.post(f"/v1/payment_intents/{intent}/confirm", {
                    "payment_method": cus_pm, "mandate_data": {"customer_acceptance": {"type": "offline"}}})
        return "invoice", invoice

    def s_bank_transfer_leitweg(self, s: str):
        cus = self.customer(
            s, "Stadt Beispielstadt", address={"line1": "Amt 14 - Beispiel-Gymnasium", "line2": "Marktplatz 1",
                                               "postal_code": "54321", "city": "Beispielstadt", "country": "DE"},
            email="rechnungen@example.org",
            shipping={"name": "Beispiel-Gymnasium", "address": {"line1": "Schulweg 11", "postal_code": "54321",
                                                                "city": "Beispielstadt", "country": "DE"}},
            metadata={"leitweg_id": "04011000-1234512345-06"},
        )
        sub = self.subscription(s, cus, [{"price": self.price("Abo Jahr", 9900, interval="year")}],
                                collection_method="send_invoice", days_until_due=28,
                                payment_settings={"payment_method_types": ["customer_balance"]},
                                default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_trial_zero(self, s: str):
        cus = self.customer(s, "Testschule Probe")
        sub = self.subscription(s, cus, [{"price": self.price("Abo Jahr", 9900, interval="year")}],
                                trial_period_days=30, collection_method="send_invoice", days_until_due=28,
                                default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_renewal_period(self, s: str):
        clock = self.clock(s)
        cus = self.customer(s, "Schule mit Verlängerung", clock=clock)
        sub = self.subscription(s, cus, [{"price": self.price("Abo Monat", 2900)}],
                                collection_method="send_invoice", days_until_due=28,
                                default_tax_rates=[self.tax_rate(19)])
        start = sub["items"]["data"][0]["current_period_end"]
        self.advance(clock, start + 7200)
        invoices = self.c.get("/v1/invoices", {"subscription": sub["id"], "limit": 1})["data"]
        inv = invoices[0]
        if inv["status"] == "draft":
            inv = self.c.post(f"/v1/invoices/{inv['id']}/finalize", {"auto_advance": False})
        return "invoice", inv["id"]

    def s_proration_upgrade(self, s: str):
        cus = self.customer(s, "Schule mit Upgrade")
        small = self.price("Paket S", 1000)
        large = self.price("Paket L", 2500)
        sub = self.subscription(s, cus, [{"price": small}], collection_method="send_invoice", days_until_due=28,
                                default_tax_rates=[self.tax_rate(19)])
        time.sleep(2)
        sub = self.c.post(f"/v1/subscriptions/{sub['id']}", {
            "items": [{"id": sub["items"]["data"][0]["id"], "price": large, "quantity": 3}],
            "proration_behavior": "always_invoice", "expand": ["latest_invoice"],
        })
        return "invoice", self.finalized(sub["latest_invoice"])["id"]

    def s_proration_downgrade_negative(self, s: str):
        clock = self.clock(s)
        cus = self.customer(s, "Schule mit Downgrade", clock=clock)
        large = self.price("Paket L", 2500)
        small = self.price("Paket S", 1000)
        sub = self.subscription(s, cus, [{"price": large, "quantity": 2}], collection_method="send_invoice",
                                days_until_due=28, default_tax_rates=[self.tax_rate(19)])
        self.advance(clock, int(time.time()) + 3 * 86400)
        sub = self.c.post(f"/v1/subscriptions/{sub['id']}", {
            "items": [{"id": sub["items"]["data"][0]["id"], "price": small, "quantity": 1}],
            "proration_behavior": "always_invoice", "expand": ["latest_invoice"],
        })
        return "invoice", self.finalized(sub["latest_invoice"])["id"]

    def s_reverse_charge_eu(self, s: str):
        cus = self.customer(s, "Exemple SARL", address=ADDRESS_FR, tax_ids=[{"type": "eu_vat",
                                                                               "value": "FR40303265045"}])
        inv = self.invoice(s, cus, [{"amount": 50000, "currency": "eur", "description": "Jahreslizenz"}])
        return "invoice", inv["id"]

    def s_reverse_charge_customer_flag(self, s: str):
        cus = self.customer(s, "Voorbeeld BV", address={"line1": "Voorbeeldstraat 1", "postal_code": "1011 AB",
                                                        "city": "Amsterdam", "country": "NL"},
                            tax_ids=[{"type": "eu_vat", "value": "NL004495445B01"}], tax_exempt="reverse")
        inv = self.invoice(s, cus, [{"amount": 25000, "currency": "eur", "description": "Lizenz"}],
                           default_tax_rates=[self.tax_rate(0, display="Reverse Charge", vat_category="AE")])
        return "invoice", inv["id"]

    def s_non_eu_customer(self, s: str):
        cus = self.customer(s, "Example Inc.", address=ADDRESS_US)
        inv = self.invoice(s, cus, [{"amount": 30000, "currency": "eur", "description": "Annual license"}])
        return "invoice", inv["id"]

    def s_exempt_metadata(self, s: str):
        tr = self.tax_rate(0, display="Steuerfrei", vat_category="E",
                           vat_exemption_reason="Steuerfrei nach § 4 Nr. 21 UStG")
        cus = self.customer(s, "Bildungsträger e. V.")
        inv = self.invoice(s, cus, [{"amount": 40000, "currency": "eur", "description": "Schulung"}],
                           default_tax_rates=[tr])
        return "invoice", inv["id"]

    def s_balance_credit_applied(self, s: str):
        cus = self.customer(s, "Schule mit Guthaben", balance=-2000)
        inv = self.invoice(s, cus, [{"amount": 5000, "currency": "eur", "description": "Lizenz"}],
                           default_tax_rates=[self.tax_rate(19)])
        return "invoice", inv["id"]

    def s_balance_debt_added(self, s: str):
        cus = self.customer(s, "Schule mit offenem Betrag", balance=1500)
        inv = self.invoice(s, cus, [{"amount": 5000, "currency": "eur", "description": "Lizenz"}],
                           default_tax_rates=[self.tax_rate(19)])
        return "invoice", inv["id"]

    def s_tiered_and_decimal(self, s: str):
        cus = self.customer(s, "Schule mit Staffelpreis")
        tiered = self.c.post("/v1/prices", {
            "product": self.product("Nutzer (Staffel)"), "currency": "eur", "recurring": {"interval": "month"},
            "billing_scheme": "tiered", "tiers_mode": "graduated", "metadata": {TAG: self.run_id},
            "tiers": [{"up_to": 10, "unit_amount": 300}, {"up_to": "inf", "unit_amount_decimal": "212.5",
                                                          "flat_amount": 99}],
        })["id"]
        decimal_price = self.price("SMS-Kontingent", None, unit_amount_decimal="12.345")
        sub = self.subscription(s, cus, [{"price": tiered, "quantity": 25}, {"price": decimal_price, "quantity": 7}],
                                collection_method="send_invoice", days_until_due=28,
                                default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_volume_tiers(self, s: str):
        cus = self.customer(s, "Schule mit Volumenpreis")
        volume = self.c.post("/v1/prices", {
            "product": self.product("Nutzer (Volumen)"), "currency": "eur", "recurring": {"interval": "month"},
            "billing_scheme": "tiered", "tiers_mode": "volume", "metadata": {TAG: self.run_id},
            "tiers": [{"up_to": 10, "unit_amount": 300}, {"up_to": "inf", "unit_amount": 250, "flat_amount": 500}],
        })["id"]
        sub = self.subscription(s, cus, [{"price": volume, "quantity": 13}], collection_method="send_invoice",
                                days_until_due=28, default_tax_rates=[self.tax_rate(19)])
        return "invoice", sub["latest_invoice"]["id"]

    def s_shipping_untaxed_manual_rates(self, s: str):
        """Stripe applies manual tax rates to items only, never to shipping: conversion must refuse this."""
        cus = self.customer(s, "Schule mit Versand",
                            shipping={"name": "Hausmeister", "address": ADDRESS_DE})
        inv = self.invoice(s, cus, [{"amount": 4500, "currency": "eur", "description": "QR-Plakate"}],
                           default_tax_rates=[self.tax_rate(19)],
                           shipping_cost={"shipping_rate_data": {
                               "display_name": "DHL Paket", "type": "fixed_amount", "tax_behavior": "exclusive",
                               "fixed_amount": {"amount": 590, "currency": "eur"}}})
        return "invoice", inv["id"]

    def s_custom_fields_memo(self, s: str):
        cus = self.customer(s, "Schule mit Bestellnummer")
        inv = self.invoice(s, cus, [{"amount": 9900, "currency": "eur", "description": "Jahreslizenz"}],
                           default_tax_rates=[self.tax_rate(19)], description="Vielen Dank für Ihren Auftrag.",
                           footer="Beispiel GmbH · Musterstraße 1 · 12345 Musterstadt",
                           custom_fields=[{"name": "Bestellnummer", "value": "PO-2027-0042"},
                                          {"name": "Kostenstelle", "value": "4711"}])
        return "invoice", inv["id"]

    def s_usd_invoice(self, s: str):
        cus = self.customer(s, "Example School LLC", address=ADDRESS_DE)
        inv = self.invoice(s, cus, [{"amount": 12345, "currency": "usd", "description": "License (USD)"}],
                           currency="usd", default_tax_rates=[self.tax_rate(19)])
        return "invoice", inv["id"]

    def s_jpy_invoice(self, s: str):
        cus = self.customer(s, "Example Gakuen", address=ADDRESS_DE)
        inv = self.invoice(s, cus, [{"quantity": 3, "unit_amount_decimal": "3333", "currency": "jpy",
                                     "description": "License (JPY)"}],
                           currency="jpy", default_tax_rates=[self.tax_rate(19)])
        return "invoice", inv["id"]

    def s_many_lines(self, s: str):
        cus = self.customer(s, "Schule mit vielen Positionen")
        inv = self.invoice(s, cus, [{"amount": 100 + i, "currency": "eur", "description": f"Position {i + 1}"}
                                    for i in range(105)], default_tax_rates=[self.tax_rate(19)])
        return "invoice", inv["id"]

    def s_small_business_untaxed(self, s: str):
        cus = self.customer(s, "Kleine Schule")
        inv = self.invoice(s, cus, [{"amount": 4900, "currency": "eur", "description": "Lizenz ohne USt"}])
        return "invoice", inv["id"]

    def s_voided(self, s: str):
        cus = self.customer(s, "Schule mit Storno")
        inv = self.invoice(s, cus, [{"amount": 9900, "currency": "eur", "description": "Jahreslizenz"}],
                           default_tax_rates=[self.tax_rate(19)])
        self.c.post(f"/v1/invoices/{inv['id']}/void")
        return "void", inv["id"]

    def _paid_card_invoice(self, s: str, amount: int = 9900) -> dict:
        cus = self.customer(s, "Schule mit Gutschrift")
        self.attach_card(cus, "pm_card_visa")
        inv = self.invoice(s, cus, [
            {"amount": amount, "currency": "eur", "description": "Jahreslizenz"},
            {"quantity": 2, "unit_amount_decimal": "1500", "currency": "eur", "description": "Zusatzmodul"},
        ], collection_method="charge_automatically", days_until_due=None, default_tax_rates=[self.tax_rate(19)])
        return self.c.post(f"/v1/invoices/{inv['id']}/pay", {})

    def s_credit_note_refund(self, s: str):
        inv = self._paid_card_invoice(s)
        line = next(l for l in self.c.get(f"/v1/invoices/{inv['id']}/lines")["data"] if l["quantity"] == 1)
        cn = self.c.post("/v1/credit_notes", {
            "invoice": inv["id"], "reason": "order_change", "memo": "Teilgutschrift",
            "lines": [{"type": "invoice_line_item", "invoice_line_item": line["id"], "quantity": 1}],
            "refund_amount": None, "metadata": self.meta(s),
        } | {"refund_amount": self._cn_total(inv["id"], line["id"])})
        return "credit_note", cn["id"]

    def _cn_total(self, invoice_id: str, line_id: str) -> int:
        preview = self.c.get("/v1/credit_notes/preview", {
            "invoice": invoice_id, "lines": [{"type": "invoice_line_item", "invoice_line_item": line_id,
                                              "quantity": 1}]})
        return preview["total"]

    def s_credit_note_balance_custom(self, s: str):
        inv = self._paid_card_invoice(s)
        cn = self.c.post("/v1/credit_notes", {
            "invoice": inv["id"], "reason": "product_unsatisfactory",
            "lines": [{"type": "custom_line_item", "description": "Kulanz", "quantity": 1, "unit_amount": 1000,
                       "tax_rates": [self.tax_rate(19)]}],
            "credit_amount": 1190, "metadata": self.meta(s),
        })
        return "credit_note", cn["id"]

    def s_credit_note_out_of_band(self, s: str):
        inv = self._paid_card_invoice(s)
        line = next(l for l in self.c.get(f"/v1/invoices/{inv['id']}/lines")["data"] if l["quantity"] == 2)
        total = self.c.get("/v1/credit_notes/preview", {
            "invoice": inv["id"], "lines": [{"type": "invoice_line_item", "invoice_line_item": line["id"],
                                             "quantity": 2}]})["total"]
        cn = self.c.post("/v1/credit_notes", {
            "invoice": inv["id"],
            "lines": [{"type": "invoice_line_item", "invoice_line_item": line["id"], "quantity": 2}],
            "out_of_band_amount": total, "metadata": self.meta(s),
        })
        return "credit_note", cn["id"]

    def s_credit_note_pre_payment(self, s: str):
        cus = self.customer(s, "Schule mit offener Rechnung")
        inv = self.invoice(s, cus, [{"amount": 9900, "currency": "eur", "description": "Jahreslizenz"}],
                           default_tax_rates=[self.tax_rate(19)])
        line = self.c.get(f"/v1/invoices/{inv['id']}/lines")["data"][0]
        cn = self.c.post("/v1/credit_notes", {
            "invoice": inv["id"], "reason": "duplicate",
            "lines": [{"type": "invoice_line_item", "invoice_line_item": line["id"], "amount": 2000}],
            "metadata": self.meta(s),
        })
        return "credit_note", cn["id"]

    # Stripe Tax (automatic tax). Needs --setup-stripe-tax once.

    def _stripe_tax_invoice(self, s: str, name: str, address: dict, tax_ids: list[dict] = (), **params: Any) -> str:
        cus = self.customer(s, name, address=address, tax_ids=tax_ids)
        price = self.price("Abo (Stripe Tax)", 9900, interval=None, tax_behavior="exclusive")
        inv = self.c.post("/v1/invoices", {
            "customer": cus["id"], "collection_method": "send_invoice", "days_until_due": 14,
            "automatic_tax": {"enabled": True}, "pending_invoice_items_behavior": "exclude",
            "metadata": self.meta(s), **params,
        })
        self.c.post("/v1/invoiceitems", {"customer": cus["id"], "invoice": inv["id"], "pricing": {"price": price},
                                         "metadata": self.meta(s)})
        return self.c.post(f"/v1/invoices/{inv['id']}/finalize", {"auto_advance": False})["id"]

    def s_stripe_tax_de(self, s: str):
        return "invoice", self._stripe_tax_invoice(s, "Schule (Stripe Tax)", ADDRESS_DE)

    def s_stripe_tax_reverse_charge(self, s: str):
        return "invoice", self._stripe_tax_invoice(s, "Exemple SAS (Stripe Tax)", ADDRESS_FR,
                                                   [{"type": "eu_vat", "value": "FR40303265045"}])

    def s_stripe_tax_shipping(self, s: str):
        return "invoice", self._stripe_tax_invoice(
            s, "Schule mit Versand (Stripe Tax)", ADDRESS_DE,
            shipping_details={"name": "Sekretariat", "address": ADDRESS_DE},
            shipping_cost={"shipping_rate_data": {
                "display_name": "DHL Paket", "type": "fixed_amount", "tax_behavior": "exclusive",
                "tax_code": "txcd_92010001", "fixed_amount": {"amount": 590, "currency": "eur"}}})

    def s_stripe_tax_non_eu(self, s: str):
        return "invoice", self._stripe_tax_invoice(s, "Example Corp (Stripe Tax)", ADDRESS_US)


def setup_stripe_tax(c: StripeClient) -> None:
    c.post("/v1/tax/settings", {"head_office": {"address": {"line1": "Musterstraße 1", "postal_code": "12345",
                                                             "city": "Musterstadt", "country": "DE"}},
                                 "defaults": {"tax_behavior": "exclusive", "tax_code": "txcd_10103001"}})
    registrations = c.get("/v1/tax/registrations", {"status": "active"})["data"]
    if not any(r["country"] == "DE" for r in registrations):
        c.post("/v1/tax/registrations", {"country": "DE", "active_from": "now",
                                          "country_options": {"de": {"type": "standard",
                                                                        "standard": {"place_of_supply_scheme": "standard"}}}})


_URL = re.compile(r"https://(invoice|pay)\.stripe\.com/[^\"\s]+")


def scrub(bundle: dict[str, Any], keep_pdf: bool) -> dict[str, Any]:
    """Removes access links and account details before a bundle is saved in the public repository."""
    text = json.dumps(bundle)
    text = _URL.sub(lambda m: f"https://{m.group(1)}.stripe.com/redacted", text)
    text = re.sub(r"acct_[A-Za-z0-9]+", "acct_redacted", text)
    data = json.loads(text)
    for document in (data.get("invoice"), data.get("credit_note")):
        if document:
            document["account_name"] = "Example Test Account"
    if not keep_pdf:
        data["pdf"] = None
    return data


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--env-file", help="file with a STRIPE_API_KEY=sk_test_... line")
    parser.add_argument("--setup-stripe-tax", action="store_true")
    args = parser.parse_args()

    key = os.environ.get("STRIPE_TEST_KEY")
    if not key and args.env_file:
        match = re.search(r'^STRIPE_API_KEY\s*=\s*"?([^"\s]+)', Path(args.env_file).read_text(), re.M)
        key = match.group(1) if match else None
    if not key or not key.startswith(("sk_test_", "rk_test_")):
        sys.exit("a Stripe test-mode key is required (STRIPE_TEST_KEY or --env-file)")
    client = StripeClient(key)
    if args.setup_stripe_tax:
        setup_stripe_tax(client)

    recorder = Recorder(client, run_id=time.strftime("%Y%m%d%H%M%S"))
    scenarios: dict[str, Callable[[str], tuple[str, str]]] = {
        name[2:]: getattr(recorder, name) for name in dir(recorder) if name.startswith("s_")
    }
    selected = args.scenarios or sorted(scenarios)
    unknown = set(selected) - set(scenarios)
    if unknown:
        sys.exit(f"unknown scenarios: {', '.join(sorted(unknown))}")
    FIXTURES.mkdir(parents=True, exist_ok=True)
    failed = []
    for name in selected:
        try:
            kind, object_id = scenarios[name](name)
            if kind == "credit_note":
                bundle = fetch_credit_note_bundle(client, object_id)
            else:
                bundle = fetch_invoice_bundle(client, object_id, include_payment=kind != "void")
            bundle = scrub(bundle, keep_pdf=name in KEEP_PDF)
            bundle["scenario"] = name
            (FIXTURES / f"{name}.json").write_text(json.dumps(bundle, indent=1, ensure_ascii=False) + "\n")
            print(f"recorded {name}: {object_id}")
        except (XRechnungError, RuntimeError, TimeoutError, KeyError) as e:
            failed.append(name)
            print(f"FAILED {name}: {e}", file=sys.stderr)
    if failed:
        sys.exit(f"failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
