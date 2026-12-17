"""Maps a Stripe bundle (see ``fetch.py``) to an EN 16931 data dict for factur-x.

Principle: every amount on the e-invoice comes from Stripe, and the totals are checked against Stripe's totals. If a
document cannot be expressed exactly, a clear error is raised instead of writing an e-invoice that differs from the
Stripe invoice.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from iso4217 import Currency

from .config import Options, Seller
from .errors import AmbiguousTaxError, AmountMismatchError, MissingDataError, UnsupportedDocumentError

XRECHNUNG_BT_24 = "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"
FACTURX_EN16931_BT_24 = "urn:cen.eu:en16931:2017"
PEPPOL_BT_23 = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"

# Stripe sends amounts in the smallest unit; these currencies differ from the usual 2 decimals.
# https://docs.stripe.com/currencies#zero-decimal
_STRIPE_ZERO_DECIMAL = {"bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "ugx", "vnd", "vuv",
                        "xaf", "xof", "xpf"}
_STRIPE_THREE_DECIMAL = {"bhd", "jod", "kwd", "omr", "tnd"}

EU_COUNTRIES = {"AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "HR", "HU", "IE", "IT", "LT",
                "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK"}

VAT_CATEGORIES = {"S", "Z", "E", "AE", "K", "G", "O", "L", "M"}

# taxability_reason values of Stripe (Stripe Tax and tax rates) mapped to EN 16931 VAT categories.
_REASON_TO_CATEGORY = {
    "reverse_charge": "AE",
    "customer_exempt": "E",
    "product_exempt": "E",
    "product_exempt_holiday": "E",
    "vat_exempt": "E",
    "zero_rated": "Z",
    "not_subject_to_tax": "O",
    "not_collecting": "O",
    "excluded_territory": "O",
    "jurisdiction_unsupported": "O",
    "not_supported": "O",
}

_TEXTS = {
    "de": {
        "AE": "Steuerschuldnerschaft des Leistungsempfängers (Reverse Charge)",
        "O": "Nicht im Inland steuerbare Leistung",
        "K": "Steuerfreie innergemeinschaftliche Lieferung",
        "G": "Steuerfreie Ausfuhrlieferung",
        "discount": "Rabatt",
        "credit": "Guthaben",
        "shipping": "Versand",
        "line": "Position",
        "due": "Zahlbar ohne Abzug bis {date}.",
        "charged": "Der Betrag wird automatisch per {means} eingezogen.",
        "paid": "Der Rechnungsbetrag ist bereits beglichen.",
        "pay_online": "Online bezahlen: {url}",
        "credit_to_balance": "Der Betrag wird Ihrem Kundenkonto gutgeschrieben und mit künftigen Rechnungen verrechnet.",
        "balance_applied": "Verrechnetes Guthaben: {amount} {currency}.",
        "previous_balance": "Zusätzlich offen aus früheren Rechnungen: {amount} {currency}. Gesamt zu zahlen: "
                            "{total} {currency}.",
        "card": "Kartenzahlung",
        "sepa": "SEPA-Lastschrift",
        "sepa_mandate": "SEPA-Lastschrift, Mandatsreferenz {ref}",
        "transfer": "Überweisung",
        "online": "Online-Zahlung",
        "other": "Sonstige Zahlung",
        "pdf": "Rechnung als PDF",
        "pdf_credit": "Gutschrift als PDF",
        "cancel_note": "Storno der Rechnung {number} vom {date}.",
        "credit_note_for": "Gutschrift zur Rechnung {number} vom {date}.",
        "settled_offset": "Der Betrag wird mit der Rechnung {number} verrechnet.",
        "settled_refund": "Der Betrag wird auf das ursprüngliche Zahlungsmittel erstattet.",
        "settled_balance": "Der Betrag wird Ihrem Kundenkonto gutgeschrieben.",
        "settled_out_of_band": "Der Betrag wurde außerhalb von Stripe erstattet.",
        "settled_cancel": "Die Rechnung {number} ist storniert. Es ist nichts zu zahlen.",
        "reason": "Grund: {reason}",
        "credit_reasons": {
            "duplicate": "Doppelte Belastung",
            "fraudulent": "Betrügerische Belastung",
            "order_change": "Änderung der Bestellung",
            "product_unsatisfactory": "Leistung nicht zufriedenstellend",
        },
    },
    "en": {
        "AE": "Reverse charge",
        "O": "Not subject to VAT",
        "K": "Intra-community supply",
        "G": "Export outside the EU",
        "discount": "Discount",
        "credit": "Credit",
        "shipping": "Shipping",
        "line": "Item",
        "due": "Payable without deduction by {date}.",
        "charged": "The amount will be charged automatically to {means}.",
        "paid": "This invoice has been paid.",
        "pay_online": "Pay online: {url}",
        "credit_to_balance": "The amount is credited to your customer balance and applied to future invoices.",
        "balance_applied": "Applied credit balance: {amount} {currency}.",
        "previous_balance": "Also due from previous invoices: {amount} {currency}. Total to pay: {total} {currency}.",
        "card": "card payment",
        "sepa": "SEPA direct debit",
        "sepa_mandate": "SEPA direct debit, mandate reference {ref}",
        "transfer": "Bank transfer",
        "online": "Online payment",
        "other": "Other payment",
        "pdf": "Invoice as PDF",
        "pdf_credit": "Credit note as PDF",
        "cancel_note": "Cancellation of invoice {number} dated {date}.",
        "credit_note_for": "Credit note for invoice {number} dated {date}.",
        "settled_offset": "The amount is offset against invoice {number}.",
        "settled_refund": "The amount is refunded to the original payment method.",
        "settled_balance": "The amount is credited to your customer balance.",
        "settled_out_of_band": "The amount was refunded outside of Stripe.",
        "settled_cancel": "Invoice {number} is cancelled. Nothing is due.",
        "reason": "Reason: {reason}",
        "credit_reasons": {
            "duplicate": "Duplicate charge",
            "fraudulent": "Fraudulent charge",
            "order_change": "Order change",
            "product_unsatisfactory": "Product unsatisfactory",
        },
    },
}

_VATEX = {"AE": "VATEX-EU-AE", "O": "VATEX-EU-O", "K": "VATEX-EU-IC", "G": "VATEX-EU-G"}


# --------------------------------------------------------------------------------------------------------------------
# Small helpers


class _Money:
    """Converts Stripe's integer amounts into Decimals of the currency's unit."""

    def __init__(self, currency: str):
        self.currency = currency.lower()
        try:
            self.iso_exponent = Currency(self.currency.upper()).exponent or 0
        except Exception as e:  # pragma: no cover - depends on the iso4217 list
            raise UnsupportedDocumentError(f"currency {currency} is not an ISO 4217 currency") from e
        if self.currency in _STRIPE_ZERO_DECIMAL:
            self.stripe_exponent = 0
        elif self.currency in _STRIPE_THREE_DECIMAL:
            self.stripe_exponent = 3
        else:
            self.stripe_exponent = 2
        self.quantum = Decimal(1).scaleb(-self.iso_exponent)

    def __call__(self, minor: Any) -> Decimal:
        if minor is None:
            return Decimal(0)
        return (Decimal(str(minor)).scaleb(-self.stripe_exponent)).quantize(self.quantum, ROUND_HALF_UP)

    def decimal(self, minor_decimal: Any) -> Decimal:
        """For ``*_decimal`` fields (fractions of the smallest unit)."""
        return Decimal(str(minor_decimal)).scaleb(-self.stripe_exponent)

    def round(self, value: Decimal) -> Decimal:
        return value.quantize(self.quantum, ROUND_HALF_UP)

    def fmt(self, value: Decimal) -> str:
        return str(self.round(value))


def _fmt_decimal(value: Decimal, places: int = 4) -> str:
    """A price or quantity with at most ``places`` decimals, without trailing zeros."""
    q = value.quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    text = format(q.normalize(), "f")
    return text if text not in ("-0", "") else "0"


def _fmt_percent(value: Decimal) -> str:
    return _fmt_decimal(value, 2)


def _date(ts: int | None, tz: ZoneInfo) -> dt.date | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(int(ts), tz).date()


def _id(value: Any) -> str | None:
    if isinstance(value, dict):
        return value.get("id")
    return value


def _format_date(day: dt.date, language: str) -> str:
    return day.strftime("%d.%m.%Y") if language == "de" else day.isoformat()


def _format_amount(value: Decimal, language: str) -> str:
    text = f"{value:,.{max(-value.as_tuple().exponent, 0)}f}"  # type: ignore[operator]
    if language == "de":
        text = text.replace(",", "_").replace(".", ",").replace("_", ".")
    return text


# --------------------------------------------------------------------------------------------------------------------
# VAT categories


@dataclass(frozen=True)
class VatCategory:
    code: str
    rate: Decimal
    reason: str | None = None
    reason_code: str | None = None

    @property
    def key(self) -> tuple[str, Decimal]:
        return self.code, self.rate


@dataclass
class _Context:
    bundle: dict[str, Any]
    seller: Seller
    options: Options
    money: _Money
    tz: ZoneInfo
    texts: dict[str, Any]
    buyer_country: str
    buyer_vat_id: str | None

    @property
    def customer(self) -> dict[str, Any]:
        return self.bundle.get("customer") or {}

    @property
    def customer_metadata(self) -> dict[str, Any]:
        return self.customer.get("metadata") or {}


def _category(code: str, rate: Decimal, ctx: _Context, *, reason: str | None = None,
              reason_code: str | None = None, where: str) -> VatCategory:
    code = code.strip().upper()
    if code not in VAT_CATEGORIES:
        raise AmbiguousTaxError(f"{where}: unknown VAT category '{code}' (allowed: {', '.join(sorted(VAT_CATEGORIES))})")
    if code == "S":
        if rate <= 0:
            raise AmbiguousTaxError(f"{where}: category S needs a rate above 0 %")
        return VatCategory("S", rate)
    if rate != 0 and code not in ("L", "M"):
        raise AmbiguousTaxError(f"{where}: category {code} needs a rate of 0 %, Stripe has {rate} %")
    if code in ("Z", "L", "M"):
        return VatCategory(code, rate)
    if code == "E" and not (reason or reason_code):
        raise AmbiguousTaxError(
            f"{where}: tax exempt (category E) needs a reason. Set metadata "
            f"'{ctx.options.vat_exemption_reason_metadata_key}' on the tax rate or the customer, "
            f"for example 'Steuerfrei nach § 4 Nr. 21 UStG'."
        )
    if code in ("AE", "K") and not ctx.buyer_vat_id:
        raise MissingDataError(
            f"{where}: {'reverse charge' if code == 'AE' else 'intra-community supply'} needs the buyer's VAT ID. "
            f"Add it to the Stripe customer (tax ID of type eu_vat)."
        )
    if code != "E":
        reason = reason or ctx.texts.get(code)
        reason_code = reason_code or _VATEX.get(code)
    return VatCategory(code, Decimal(0), reason, reason_code)


def _infer_untaxed(ctx: _Context, where: str) -> VatCategory:
    """Category for a line or tax rate of 0 % that does not say why it is untaxed."""
    meta = ctx.customer_metadata
    key = ctx.options.vat_category_metadata_key
    if meta.get(key):
        return _category(meta[key], Decimal(0), ctx, reason=meta.get(ctx.options.vat_exemption_reason_metadata_key),
                         reason_code=meta.get(ctx.options.vat_exemption_code_metadata_key),
                         where=f"{where} (customer metadata '{key}')")
    if ctx.seller.small_business:
        reason = ctx.seller.small_business_reason
        return VatCategory("E", Decimal(0), reason, None)
    tax_exempt = ctx.customer.get("tax_exempt") or ctx.bundle["invoice"].get("customer_tax_exempt")
    if tax_exempt == "reverse":
        return _category("AE", Decimal(0), ctx, where=where)
    if tax_exempt == "exempt":
        return _category("E", Decimal(0), ctx, reason=meta.get(ctx.options.vat_exemption_reason_metadata_key),
                         reason_code=meta.get(ctx.options.vat_exemption_code_metadata_key), where=where)
    seller_country = ctx.seller.country.upper()
    if ctx.buyer_country and ctx.buyer_country != seller_country:
        if ctx.buyer_country in EU_COUNTRIES and seller_country in EU_COUNTRIES:
            if ctx.buyer_vat_id:
                return _category("AE", Decimal(0), ctx, where=where)
        else:
            return _category("O", Decimal(0), ctx, where=where)
    raise AmbiguousTaxError(
        f"{where}: no VAT is charged and the reason is unknown. Charge tax in Stripe, set Seller.small_business, "
        f"or set the VAT category in metadata '{key}' of the tax rate or the customer (S, Z, E, AE, K, G, O)."
    )


def _category_for_tax(tax: dict[str, Any], ctx: _Context, where: str) -> VatCategory:
    if tax.get("type") not in (None, "tax_rate_details"):
        raise UnsupportedDocumentError(f"{where}: tax of type {tax.get('type')} is not supported")
    tax_rate_id = _id((tax.get("tax_rate_details") or {}).get("tax_rate"))
    tax_rate = ctx.bundle.get("tax_rates", {}).get(tax_rate_id)
    if tax_rate is None:
        raise MissingDataError(f"{where}: tax rate {tax_rate_id} is missing from the bundle")
    return _category_for_tax_rate(tax_rate, tax.get("taxability_reason"), Decimal(str(tax.get("amount") or 0)), ctx,
                                  where)


def _category_for_tax_rate(tax_rate: dict[str, Any], taxability_reason: str | None, tax_amount: Decimal,
                           ctx: _Context, where: str) -> VatCategory:
    if tax_rate.get("rate_type") == "flat_amount" or tax_rate.get("flat_amount"):
        raise UnsupportedDocumentError(f"{where}: flat amount taxes are not VAT and are not supported")
    category = _REASON_TO_CATEGORY.get(taxability_reason or "")
    if tax_rate.get("tax_type") not in (None, "vat") and not (tax_amount == 0 and category):
        # A foreign sales tax that is not charged (e.g. Stripe Tax "not_collecting" for a US buyer) is no tax here.
        raise UnsupportedDocumentError(
            f"{where}: tax rate {tax_rate.get('id')} has tax_type '{tax_rate.get('tax_type')}'; "
            f"XRechnung only covers VAT"
        )
    pct = tax_rate.get("effective_percentage")
    if pct is None:
        pct = tax_rate.get("percentage")
    rate = Decimal(str(pct or 0)).normalize()
    if rate == rate.to_integral():
        rate = rate.quantize(Decimal(1))
    meta = tax_rate.get("metadata") or {}
    opts = ctx.options
    reason_text = meta.get(opts.vat_exemption_reason_metadata_key)
    reason_code = meta.get(opts.vat_exemption_code_metadata_key)
    if meta.get(opts.vat_category_metadata_key):
        return _category(meta[opts.vat_category_metadata_key], rate, ctx, reason=reason_text, reason_code=reason_code,
                         where=f"{where} (tax rate metadata)")
    if category:
        if category == "E" and not (reason_text or reason_code):
            customer_meta = ctx.customer_metadata
            reason_text = customer_meta.get(opts.vat_exemption_reason_metadata_key)
            reason_code = customer_meta.get(opts.vat_exemption_code_metadata_key)
        return _category(category, Decimal(0) if category != "S" else rate, ctx, reason=reason_text,
                         reason_code=reason_code, where=where)
    if rate > 0:
        if tax_amount == 0 and taxability_reason not in (None, "not_available", "standard_rated", "reduced_rated"):
            raise AmbiguousTaxError(f"{where}: rate {rate} % but no tax charged ({taxability_reason})")
        return VatCategory("S", rate)
    return _infer_untaxed(ctx, where)


# --------------------------------------------------------------------------------------------------------------------
# Lines


@dataclass
class _Adjustment:
    amount: Decimal
    reason: str
    reason_code: str | None


@dataclass
class _Line:
    number: str
    name: str
    description: str | None
    quantity: Decimal
    price: Decimal
    base_quantity: Decimal | None
    net: Decimal
    category: VatCategory
    tax: Decimal
    allowances: list[_Adjustment] = field(default_factory=list)
    charges: list[_Adjustment] = field(default_factory=list)
    period: tuple[dt.date, dt.date] | None = None
    point_date: dt.date | None = None


def _credit_reason(credit: dict[str, Any], ctx: _Context) -> str:
    texts = ctx.texts
    if credit.get("type") not in (None, "discount"):
        return texts["credit"]
    summary = (ctx.bundle.get("discounts") or {}).get(_id(credit.get("discount")) or "")
    if not summary:
        return texts["discount"]
    coupon = summary.get("coupon") or {}
    name = coupon.get("name") or summary.get("promotion_code")
    if name:
        return f"{texts['discount']}: {name}"
    if coupon.get("percent_off"):
        return f"{texts['discount']} {_fmt_percent(Decimal(str(coupon['percent_off'])))} %"
    return texts["discount"]


def _split(total: Decimal, weights: list[Decimal], money: _Money) -> list[Decimal]:
    """Splits ``total`` in proportion to ``weights``; the last part takes the rounding remainder."""
    weight_sum = sum(weights, Decimal(0))
    if not weights:
        return []
    if weight_sum == 0:
        return [total] + [Decimal(0)] * (len(weights) - 1)
    parts = [money.round(total * w / weight_sum) for w in weights[:-1]]
    parts.append(total - sum(parts, Decimal(0)))
    return parts


def _price_and_quantity(gross_net: Decimal, quantity: Decimal) -> tuple[Decimal, Decimal, Decimal | None]:
    """Returns (quantity, unit price, base quantity) so that quantity * price / base == gross_net exactly.

    EN 16931 forbids negative prices (BR-27), so a negative amount gets a negative quantity.
    """
    if quantity == 0:
        quantity = Decimal(1) if gross_net != 0 else Decimal(0)
    if (gross_net < 0) != (quantity < 0) and gross_net != 0:
        quantity = -quantity
    if quantity == 0:
        return Decimal(0), Decimal(0), None
    price = abs(gross_net) / abs(quantity)
    if price == price.quantize(Decimal("0.0001")) and quantity == quantity.quantize(Decimal("0.0001")):
        return quantity, price, None
    # Not exact with 4 decimals: state the price for the whole quantity (price base quantity, BT-149).
    if quantity != quantity.quantize(Decimal("0.0001")):
        raise UnsupportedDocumentError(f"quantity {quantity} has more than 4 decimals")
    return quantity, abs(gross_net), abs(quantity)


def _line_quantity(line: dict[str, Any]) -> Decimal:
    for key in ("quantity_decimal", "quantity"):
        value = line.get(key)
        if value is not None:
            return Decimal(str(value))
    return Decimal(1)


def _build_line(number: str, line: dict[str, Any], ctx: _Context, *, name: str, description: str | None,
                period: tuple[int, int] | None) -> _Line:
    money = ctx.money
    where = f"line {number} ({line.get('id')})"
    amount = money(line.get("amount"))
    credits = list(line.get("pretax_credit_amounts") or [])
    if not credits:
        credits = [{"type": "discount", **c} for c in line.get("discount_amounts") or []]
    credits = [c for c in credits if c.get("amount")]
    credit_total = sum((money(c["amount"]) for c in credits), Decimal(0))

    taxes = list(line.get("taxes") or [])
    if len(taxes) > 1:
        raise UnsupportedDocumentError(f"{where}: more than one tax on a line is not possible in EN 16931")
    if taxes:
        tax = taxes[0]
        category = _category_for_tax(tax, ctx, where)
        tax_amount = money(tax.get("amount"))
        net = money(tax.get("taxable_amount"))
        if tax_amount == 0 and net == 0:
            net = amount - credit_total  # Stripe Tax reports taxable_amount 0 when nothing is taxed
        if tax.get("tax_behavior") == "inclusive":
            gross_after_credits = amount - credit_total
            if gross_after_credits != net + tax_amount:
                raise AmountMismatchError(f"{where}: inclusive amount {gross_after_credits} != {net} + {tax_amount}")
            net_before = net if not credits else money.round(amount * 100 / (100 + category.rate))
        else:
            if amount - credit_total != net:
                raise AmountMismatchError(f"{where}: amount {amount} - credits {credit_total} != taxable {net}")
            net_before = amount
    else:
        category = _infer_untaxed(ctx, where)
        tax_amount = Decimal(0)
        net = amount - credit_total
        net_before = amount

    quantity, price, base = _price_and_quantity(net_before, _line_quantity(line))
    result = _Line(number=number, name=name, description=description, quantity=quantity, price=price,
                   base_quantity=base, net=net, category=category, tax=tax_amount)

    adjustment = net_before - net  # > 0: allowance, < 0: charge (a discount on a negative line)
    if adjustment != 0:
        weights = [money(c["amount"]) for c in credits] or [Decimal(1)]
        reasons = [_credit_reason(c, ctx) for c in credits] or [ctx.texts["discount"]]
        for part, reason in zip(_split(adjustment, weights, money), reasons):
            if part > 0:
                result.allowances.append(_Adjustment(part, reason, "95"))
            elif part < 0:
                result.charges.append(_Adjustment(-part, reason, None))

    if period:
        start, end = period
        if end > start:
            result.period = (_date(start, ctx.tz), _date(end - 1, ctx.tz))  # Stripe's end is exclusive
        else:
            result.point_date = _date(start, ctx.tz)
    return result


def _product_name(line: dict[str, Any], ctx: _Context) -> tuple[str | None, dict[str, Any] | None]:
    details = (line.get("pricing") or {}).get("price_details") or {}
    product = (ctx.bundle.get("products") or {}).get(_id(details.get("product")) or "")
    return (product.get("name") if product else None), product


def _invoice_lines(ctx: _Context, lines: list[dict[str, Any]]) -> list[_Line]:
    result = []
    currency = ctx.money.currency
    for index, line in enumerate(lines, start=1):
        if (line.get("currency") or currency) != currency:
            raise UnsupportedDocumentError(f"line {line.get('id')} has a different currency")
        product_name, _ = _product_name(line, ctx)
        description = (line.get("description") or "").strip() or None
        name = product_name or description or f"{ctx.texts['line']} {index}"
        if description == name:
            description = None
        period = line.get("period") or {}
        result.append(_build_line(str(index), line, ctx, name=name, description=description,
                                  period=(period["start"], period["end"]) if period.get("start") else None))
    return result


def _credit_note_lines(ctx: _Context) -> list[_Line]:
    invoice_lines = {line["id"]: line for line in ctx.bundle.get("lines") or []}
    # A custom line (not tied to an invoice line) relates to the supply of the whole invoice.
    spans = [(p["start"], p["end"]) for p in (line.get("period") or {} for line in invoice_lines.values())
             if p.get("start")]
    invoice_period = (min(a for a, _ in spans), max(b for _, b in spans)) if spans else None
    result = []
    for index, line in enumerate(ctx.bundle.get("credit_note_lines") or [], start=1):
        original = invoice_lines.get(_id(line.get("invoice_line_item")) or "")
        product_name = None
        period = invoice_period
        if original is not None:
            product_name, _ = _product_name(original, ctx)
            original_period = original.get("period") or {}
            if original_period.get("start"):
                period = (original_period["start"], original_period["end"])
        description = (line.get("description") or "").strip() or None
        name = product_name or description or f"{ctx.texts['line']} {index}"
        if description == name:
            description = None
        cn_line = dict(line)
        if cn_line.get("quantity") is None and cn_line.get("type") == "custom_line_item":
            cn_line["quantity"] = 1
        result.append(_build_line(str(index), cn_line, ctx, name=name, description=description, period=period))
    return result


def _shipping_charge(document: dict[str, Any], ctx: _Context) -> tuple[_Adjustment, VatCategory, Decimal] | None:
    shipping = document.get("shipping_cost")
    if not shipping or not shipping.get("amount_total"):
        return None
    money = ctx.money
    taxes = shipping.get("taxes") or []
    if shipping.get("amount_tax") and not taxes:
        raise MissingDataError("shipping cost: tax is charged but its details are missing; fetch the invoice with "
                               "include[]=shipping_cost.taxes")
    if len(taxes) > 1:
        raise UnsupportedDocumentError("shipping cost with more than one tax")
    if taxes:
        tax = taxes[0]
        rate_obj = tax.get("rate")
        if not isinstance(rate_obj, dict):
            rate_obj = (ctx.bundle.get("tax_rates") or {}).get(_id(rate_obj) or "")
        if rate_obj is None:
            raise MissingDataError("tax rate of the shipping cost is missing")
        category = _category_for_tax_rate(rate_obj, tax.get("taxability_reason"), Decimal(str(tax.get("amount") or 0)),
                                          ctx, "shipping cost")
        net = money(tax.get("taxable_amount"))
        tax_amount = money(tax.get("amount"))
        if tax_amount == 0 and net == 0:
            net = money(shipping.get("amount_subtotal"))
    else:
        category = _infer_untaxed(ctx, "shipping cost")
        net = money(shipping.get("amount_subtotal"))
        tax_amount = Decimal(0)
    if net + tax_amount != money(shipping.get("amount_total")):
        raise AmountMismatchError("shipping cost: net + tax != amount_total")
    return _Adjustment(net, ctx.texts["shipping"], None), category, tax_amount


# --------------------------------------------------------------------------------------------------------------------
# Parties


def _buyer_vat_id(document: dict[str, Any]) -> str | None:
    for tax_id in document.get("customer_tax_ids") or []:
        if str(tax_id.get("type", "")).endswith("_vat") and tax_id.get("value"):
            return tax_id["value"]
    return None


def _seller_party(seller: Seller, *, include_vat_id: bool) -> dict[str, Any]:
    party: dict[str, Any] = {
        "name": seller.name,
        "country_code": seller.country.upper(),
        "city": seller.city,
        "postcode": seller.postal_code,
        "addr_l1": seller.address_line1,
        "contacts": [{"name": seller.contact_name, "phone": seller.contact_phone, "email": seller.contact_email}],
        "einvoicing_addr": seller.electronic_address,
        "einvoicing_addr_schemeid": seller.electronic_address_scheme,
    }
    optional = {
        "addr_l2": seller.address_line2,
        "country_subdivision": seller.country_subdivision,
        "biz_name": seller.trading_name,
        "legal_identifier": seller.legal_registration_id,
        "legal_info": seller.legal_info,
        "tax_identifier": seller.tax_number,
        "vat_identifier": seller.vat_id if include_vat_id else None,
    }
    party.update({k: v for k, v in optional.items() if v})
    if seller.seller_id:
        party["identifiers"] = {"": seller.seller_id}
    if not (seller.seller_id or seller.legal_registration_id or party.get("vat_identifier")):
        raise MissingDataError(
            "the buyer cannot identify the seller (BR-CO-26). Set Seller.vat_id (USt-IdNr.), "
            "Seller.legal_registration_id or Seller.seller_id."
        )
    if not include_vat_id and not seller.tax_number:
        raise MissingDataError(
            "the invoice has lines not subject to VAT (category O), which must not show a VAT ID (BR-O-2). "
            "Set Seller.tax_number."
        )
    return party


_ADDRESS_SCHEME = re.compile(r"^(?P<scheme>\d{4}|EM):(?P<value>.+)$")


def _buyer_party(document: dict[str, Any], ctx: _Context, *, include_vat_id: bool) -> dict[str, Any]:
    customer = ctx.customer
    name = document.get("customer_name") or customer.get("name")
    if not name:
        raise MissingDataError("the customer has no name (BT-44)")
    address = document.get("customer_address") or customer.get("address") or {}
    missing = [k for k in ("country", "city", "postal_code") if not address.get(k)]
    if missing:
        raise MissingDataError(f"the customer's address lacks {', '.join(missing)} (BR-DE-7/8/9)")
    party: dict[str, Any] = {
        "name": name,
        "country_code": address["country"].upper(),
        "city": address["city"],
        "postcode": address["postal_code"],
    }
    if address.get("line1"):
        party["addr_l1"] = address["line1"]
    if address.get("line2"):
        party["addr_l2"] = address["line2"]
    if address.get("state"):
        party["country_subdivision"] = address["state"]

    meta = ctx.customer_metadata
    electronic = (meta.get(ctx.options.buyer_electronic_address_metadata_key) or "").strip()
    scheme = "EM"
    if electronic:
        match = _ADDRESS_SCHEME.match(electronic)
        if match:
            scheme, electronic = match.group("scheme"), match.group("value")
    else:
        electronic = document.get("customer_email") or customer.get("email") or ""
    if not electronic:
        raise MissingDataError(
            "the buyer needs an electronic address (BT-49): set the customer's email or metadata "
            f"'{ctx.options.buyer_electronic_address_metadata_key}'"
        )
    party["einvoicing_addr"] = electronic
    party["einvoicing_addr_schemeid"] = scheme
    if include_vat_id and ctx.buyer_vat_id:
        party["vat_identifier"] = ctx.buyer_vat_id
    return party


def _delivery(document: dict[str, Any], ctx: _Context) -> dict[str, Any] | None:
    shipping = document.get("customer_shipping") or ctx.customer.get("shipping")
    if not shipping or not shipping.get("address"):
        return None
    address = shipping["address"]
    if not address.get("country"):
        return None
    party: dict[str, Any] = {"country_code": address["country"].upper()}
    if shipping.get("name"):
        party["name"] = shipping["name"]
    for key, target in (("city", "city"), ("postal_code", "postcode"), ("line1", "addr_l1"), ("line2", "addr_l2"),
                        ("state", "country_subdivision")):
        if address.get(key):
            party[target] = address[key]
    return party


# --------------------------------------------------------------------------------------------------------------------
# Payment


def _payment_means(ctx: _Context, *, invoice: dict[str, Any], due: Decimal) -> tuple[dict[str, Any], str | None]:
    """Returns the BG-16 fields and, for automatic payment, a text naming the payment method."""
    texts = ctx.texts
    seller = ctx.seller
    payment = ctx.bundle.get("payment") or {}
    pm = payment.get("payment_method") or {}
    fields: dict[str, Any] = {}
    charged_with = None
    if pm.get("type") == "card":
        card = pm.get("card") or {}
        fields["BT-81"] = {"credit": "54", "debit": "55"}.get(card.get("funding") or "", "48")
        brand = (card.get("brand") or "").replace("_", " ").title()
        fields["BT-82"] = f"{brand} {texts['card']}".strip() if ctx.options.language == "en" else \
            f"{texts['card']} {brand}".strip()
        fields["BT-87"] = card.get("last4") or "0000"
        fields["BT-87-1"] = brand or texts["card"]  # UBL NetworkID, required there
        charged_with = f"{brand or texts['card']} •••• {card.get('last4')}"
    elif pm.get("type") == "sepa_debit":
        # Stripe collects the debit. Codes 49/59 need the mandate plus Stripe's creditor ID and the full debited IBAN
        # (PEPPOL-EN16931-R061, BR-DE-30, BR-DE-31), which the API does not reveal: 68 (online payment service).
        fields["BT-81"] = "68"
        reference = payment.get("mandate_reference")
        fields["BT-82"] = texts["sepa_mandate"].format(ref=reference) if reference else texts["sepa"]
        charged_with = f"{texts['sepa']} (•••• {(pm.get('sepa_debit') or {}).get('last4')})"
    elif pm.get("type"):
        fields["BT-81"] = "68"
        fields["BT-82"] = f"{texts['online']} ({pm['type'].replace('_', ' ')})"
        charged_with = pm["type"].replace("_", " ")
    elif (payment.get("bank_transfer") or {}).get("type") == "iban":
        transfer = payment["bank_transfer"]
        fields.update({"BT-81": "58", "BT-82": texts["transfer"], "BT-84": transfer["iban"].replace(" ", "")})
        if transfer.get("account_holder_name"):
            fields["BT-85"] = transfer["account_holder_name"]
        if transfer.get("bic"):
            fields["BT-86"] = transfer["bic"]
    elif payment.get("bank_transfer"):
        transfer = payment["bank_transfer"]
        fields.update({"BT-81": "30", "BT-82": texts["transfer"], "BT-84": transfer["account_number"]})
        if transfer.get("account_holder_name"):
            fields["BT-85"] = transfer["account_holder_name"]
        if transfer.get("bank_code"):
            fields["BT-86"] = transfer["bank_code"]
    elif seller.iban:
        fields.update({"BT-81": "58", "BT-82": texts["transfer"], "BT-84": seller.iban.replace(" ", "")})
        if seller.account_name:
            fields["BT-85"] = seller.account_name
        if seller.bic:
            fields["BT-86"] = seller.bic
    else:
        fields.update({"BT-81": "68", "BT-82": texts["online"]})
    if fields["BT-81"] in ("58", "30") and invoice.get("number"):
        fields["BT-83"] = invoice["number"]
    return fields, charged_with


# --------------------------------------------------------------------------------------------------------------------
# Assembly


def _context(bundle: dict[str, Any], seller: Seller, options: Options, document: dict[str, Any]) -> _Context:
    address = document.get("customer_address") or (bundle.get("customer") or {}).get("address") or {}
    return _Context(
        bundle=bundle,
        seller=seller,
        options=options,
        money=_Money(document["currency"]),
        tz=ZoneInfo(options.timezone),
        texts=_TEXTS[options.language],
        buyer_country=(address.get("country") or "").upper(),
        buyer_vat_id=_buyer_vat_id(document),
    )


def _vat_breakdown(lines: list[_Line], shipping: tuple[_Adjustment, VatCategory, Decimal] | None,
                   ctx: _Context) -> dict[tuple[str, Decimal], dict[str, Any]]:
    groups: dict[tuple[str, Decimal], dict[str, Any]] = {}

    def add(category: VatCategory, basis: Decimal, tax: Decimal) -> None:
        group = groups.setdefault(category.key, {"category": category, "basis": Decimal(0), "tax": Decimal(0)})
        group["basis"] += basis
        group["tax"] += tax

    for line in lines:
        add(line.category, line.net, line.tax)
    if shipping:
        add(shipping[1], shipping[0].amount, shipping[2])
    if "O" in {code for code, _ in groups} and len(groups) > 1:
        raise UnsupportedDocumentError(
            "the invoice mixes lines not subject to VAT (O) with other VAT categories, which EN 16931 forbids "
            "(BR-O-11). Issue separate invoices."
        )
    return groups


def _line_dict(line: _Line, ctx: _Context) -> dict[str, Any]:
    money = ctx.money
    data: dict[str, Any] = {
        "BT-126": line.number,
        "BT-129": _fmt_decimal(line.quantity),
        "BT-130": ctx.options.unit_code,
        "BT-131": money.fmt(line.net),
        "BT-146": _fmt_decimal(line.price),
        "BT-151": line.category.code,
        "BT-153": line.name,
    }
    if line.category.code != "O":
        data["BT-152"] = _fmt_percent(line.category.rate)
    if line.base_quantity is not None:
        data["BT-149"] = _fmt_decimal(line.base_quantity)
    if line.description:
        data["BT-154"] = line.description
    if line.period:
        data["BT-134"], data["BT-135"] = line.period
    if line.allowances:
        data["BG-27"] = [{"amount": money.fmt(a.amount), "reason": a.reason, "reason_code": a.reason_code}
                         for a in line.allowances]
    if line.charges:
        data["BG-28"] = [{"amount": money.fmt(c.amount), "reason": c.reason} for c in line.charges]
    return data


def _assemble(*, ctx: _Context, document: dict[str, Any], number: str, type_code: str, issue_date: dt.date,
              lines: list[_Line], shipping: tuple[_Adjustment, VatCategory, Decimal] | None,
              expected_total: Decimal, expected_net: Decimal, prepaid: Decimal, notes: list[str],
              payment_fields: dict[str, Any], payment_terms: str | None, due_date: dt.date | None,
              preceding: tuple[str, dt.date] | None, buyer_reference: str | None, exchange_rate: Decimal | None,
              pdf_description: str) -> dict[str, Any]:
    money = ctx.money
    groups = _vat_breakdown(lines, shipping, ctx)
    has_o = any(code == "O" for code, _ in groups)

    line_total = sum((line.net for line in lines), Decimal(0))
    charges_total = shipping[0].amount if shipping else Decimal(0)
    net_total = line_total + charges_total
    tax_total = sum((g["tax"] for g in groups.values()), Decimal(0))
    gross_total = net_total + tax_total
    if net_total != expected_net:
        raise AmountMismatchError(f"net total {net_total} != Stripe's total excluding tax {expected_net}")
    if gross_total != expected_total:
        raise AmountMismatchError(f"total {gross_total} != Stripe's total {expected_total}")
    for group in groups.values():
        category: VatCategory = group["category"]
        computed = money.round(group["basis"] * category.rate / 100)
        if abs(computed - group["tax"]) > money.quantum * max(len(lines), 1):
            raise AmountMismatchError(
                f"VAT {category.code} {category.rate} %: Stripe charged {group['tax']} on {group['basis']}, "
                f"expected about {computed}"
            )

    data: dict[str, Any] = {
        "BT-1": number,
        "BT-2": issue_date,
        "BT-3": type_code,
        "BT-5": money.currency.upper(),
        "BT-10": buyer_reference,
        "BT-23": PEPPOL_BT_23,
        "BT-24": FACTURX_EN16931_BT_24,
        "BG-4": _seller_party(ctx.seller, include_vat_id=not has_o),
        "BG-7": _buyer_party(document, ctx, include_vat_id=not has_o),
        "BG-25": [_line_dict(line, ctx) for line in lines],
        "BT-106": money.fmt(line_total),
        "BT-109": money.fmt(net_total),
        "BT-110": money.fmt(tax_total),
        "BT-112": money.fmt(gross_total),
        "BT-115": money.fmt(gross_total - prepaid),
    }
    if prepaid:
        data["BT-113"] = money.fmt(prepaid)
    data.update(payment_fields)
    if payment_terms:
        data["BT-20"] = payment_terms
    if due_date and gross_total - prepaid > 0:
        data["BT-9"] = due_date

    if shipping:
        adjustment, category, _ = shipping
        charge = {"amount": money.fmt(adjustment.amount), "reason": adjustment.reason,
                  "vat_category_code": category.code}
        if category.code != "O":
            charge["vat_rate"] = _fmt_percent(category.rate)
        data["BG-21"] = [charge]
        data["BT-108"] = money.fmt(charges_total)

    breakdown = []
    for (code, rate), group in groups.items():
        category = group["category"]
        entry: dict[str, Any] = {"BT-116": money.fmt(group["basis"]), "BT-117": money.fmt(group["tax"]),
                                 "BT-118": code}
        # EN 16931 has no rate for O, XRechnung requires one in the breakdown (BR-DE-14): 0 is accepted.
        entry["BT-119"] = _fmt_percent(rate)
        if category.reason:
            entry["BT-120"] = category.reason
        if category.reason_code:
            entry["BT-121"] = category.reason_code
        breakdown.append(entry)
    data["BG-23"] = breakdown

    accounting = ctx.options.accounting_currency.upper()
    if money.currency.upper() != accounting and tax_total != 0:
        if exchange_rate is None:
            raise MissingDataError(
                f"the invoice is in {money.currency.upper()} and charges VAT: pass exchange_rate "
                f"(1 {money.currency.upper()} = x {accounting}) to state the VAT in {accounting} (BT-111)"
            )
        data["BT-6"] = accounting
        acc_exponent = Currency(accounting).exponent or 0
        data["BT-111"] = str((tax_total * Decimal(str(exchange_rate))).quantize(Decimal(1).scaleb(-acc_exponent),
                                                                                 ROUND_HALF_UP))

    periods = [line.period for line in lines if line.period]
    points = [line.point_date for line in lines if line.point_date]
    if periods:
        data["BT-73"] = min(p[0] for p in periods)
        data["BT-74"] = max(p[1] for p in periods)
    elif points:
        data["BT-72"] = max(points)

    po = _purchase_order(document, ctx)
    if po:
        data["BT-13"] = po
    if preceding:
        data["BG-3"] = [{"BT-25": preceding[0], "BT-26": preceding[1]}]

    all_notes = [n for n in notes if n] + list(ctx.options.extra_notes)
    if all_notes:
        data["BG-1"] = [{"BT-22": note} for note in all_notes]

    pdf = ctx.bundle.get("pdf")
    if ctx.options.embed_pdf and pdf:
        filename = re.sub(r"[^A-Za-z0-9._-]+", "_", number) + ".pdf"
        data["BG-24"] = [{"BT-122": number, "BT-123": pdf_description, "BT-125": pdf,
                          "BT-125-1": "application/pdf", "BT-125-2": filename}]

    delivery = _delivery(document, ctx)
    if delivery:
        data["BG-13"] = delivery
    return {k: v for k, v in data.items() if v is not None}


def _purchase_order(document: dict[str, Any], ctx: _Context) -> str | None:
    opts = ctx.options
    if opts.purchase_order_custom_field:
        for custom in document.get("custom_fields") or []:
            if custom.get("name") == opts.purchase_order_custom_field and custom.get("value"):
                return custom["value"]
    return ((document.get("metadata") or {}).get(opts.purchase_order_metadata_key)
            or ctx.customer_metadata.get(opts.purchase_order_metadata_key))


def _document_notes(document: dict[str, Any], ctx: _Context) -> list[str]:
    notes = []
    if document.get("description"):
        notes.append(document["description"])
    for custom in document.get("custom_fields") or []:
        if custom.get("name") == ctx.options.purchase_order_custom_field:
            continue
        notes.append(f"{custom.get('name')}: {custom.get('value')}")
    if document.get("footer"):
        notes.append(document["footer"])
    return notes


def _buyer_reference(ctx: _Context, buyer_reference: str | None) -> str:
    if buyer_reference:
        return buyer_reference
    meta_value = ctx.customer_metadata.get(ctx.options.buyer_reference_metadata_key)
    if meta_value:
        return str(meta_value).strip()
    return ctx.bundle["invoice"]["customer"] if isinstance(ctx.bundle["invoice"]["customer"], str) else \
        ctx.bundle["invoice"]["customer"]["id"]


def _expected_totals(document: dict[str, Any], money: _Money) -> tuple[Decimal, Decimal]:
    total = money(document["total"])
    if document.get("total_excluding_tax") is not None:
        net = money(document["total_excluding_tax"])
    else:
        net = total - sum((money(t.get("amount")) for t in document.get("total_taxes") or []
                           if t.get("tax_behavior") != "inclusive"), Decimal(0))
    return total, net


def _issue_date(document: dict[str, Any], ctx: _Context) -> dt.date:
    ts = document.get("effective_at") or (document.get("status_transitions") or {}).get("finalized_at") \
        or document.get("created")
    issue = _date(ts, ctx.tz)
    assert issue is not None
    return issue


def convert_invoice(bundle: dict[str, Any], seller: Seller, options: Options | None = None, *,
                    exchange_rate: Decimal | str | None = None, buyer_reference: str | None = None) -> dict[str, Any]:
    """Builds the EN 16931 data dict of a finalized Stripe invoice."""
    options = options or Options()
    invoice = bundle["invoice"]
    if invoice.get("status") in (None, "draft") or not invoice.get("number"):
        raise UnsupportedDocumentError("only finalized invoices with a number can be converted")
    if invoice.get("status") == "void":
        raise UnsupportedDocumentError("the invoice is void; use convert_cancellation for a cancellation document")
    ctx = _context(bundle, seller, options, invoice)
    money = ctx.money
    lines = _invoice_lines(ctx, bundle["lines"])
    shipping = _shipping_charge(invoice, ctx)
    total, net = _expected_totals(invoice, money)
    texts = ctx.texts
    notes = _document_notes(invoice, ctx)

    amount_due = money(invoice.get("amount_due"))
    amount_paid = money(invoice.get("amount_paid"))
    if total < 0:
        prepaid = total  # nothing to pay: BT-115 = 0
        notes.append(texts["credit_to_balance"])
    elif amount_due > total:
        prepaid = amount_paid
        notes.append(texts["previous_balance"].format(
            amount=_format_amount(amount_due - total, options.language), currency=money.currency.upper(),
            total=_format_amount(amount_due - amount_paid, options.language)))
    else:
        applied = total - amount_due
        prepaid = applied + amount_paid
        if applied:
            notes.append(texts["balance_applied"].format(amount=_format_amount(applied, options.language),
                                                         currency=money.currency.upper()))
    due = total - prepaid

    payment_fields, charged_with = _payment_means(ctx, invoice=invoice, due=due)
    due_date = _date(invoice.get("due_date"), ctx.tz)
    if due <= 0:
        terms = texts["paid"] if total > 0 else None
    elif invoice.get("collection_method") == "charge_automatically" and charged_with:
        terms = texts["charged"].format(means=charged_with)
    elif due_date:
        terms = texts["due"].format(date=_format_date(due_date, options.language))
    else:
        terms = None
    if due > 0 and payment_fields.get("BT-81") == "68" and invoice.get("hosted_invoice_url"):
        online = texts["pay_online"].format(url=invoice["hosted_invoice_url"])
        terms = f"{terms} {online}" if terms else online

    return _assemble(
        ctx=ctx, document=invoice, number=invoice["number"], type_code="380", issue_date=_issue_date(invoice, ctx),
        lines=lines, shipping=shipping, expected_total=total, expected_net=net, prepaid=prepaid, notes=notes,
        payment_fields=payment_fields, payment_terms=terms, due_date=due_date, preceding=None,
        buyer_reference=_buyer_reference(ctx, buyer_reference),
        exchange_rate=Decimal(str(exchange_rate)) if exchange_rate is not None else None,
        pdf_description=texts["pdf"],
    )


def convert_credit_note(bundle: dict[str, Any], seller: Seller, options: Options | None = None, *,
                        exchange_rate: Decimal | str | None = None, buyer_reference: str | None = None
                        ) -> dict[str, Any]:
    """Builds the EN 16931 data dict (type 381) of a Stripe credit note."""
    options = options or Options()
    credit_note = bundle["credit_note"]
    invoice = bundle["invoice"]
    document = dict(credit_note)
    for key in ("customer_name", "customer_address", "customer_email", "customer_tax_ids", "customer_shipping",
                "custom_fields", "footer"):
        document.setdefault(key, invoice.get(key))
    if not document.get("customer_name"):
        document["customer_name"] = invoice.get("customer_name")
    if not document.get("customer_address"):
        document["customer_address"] = invoice.get("customer_address")
    if not document.get("customer_tax_ids"):
        document["customer_tax_ids"] = invoice.get("customer_tax_ids")
    document["description"] = credit_note.get("memo")
    document["custom_fields"] = None
    document["footer"] = None

    ctx = _context(bundle, seller, options, document)
    money = ctx.money
    texts = ctx.texts
    lines = _credit_note_lines(ctx)
    shipping = _shipping_charge(credit_note, ctx)
    total, net = _expected_totals(credit_note, money)
    invoice_date = _issue_date(invoice, ctx)

    notes = [texts["credit_note_for"].format(number=invoice["number"],
                                             date=_format_date(invoice_date, options.language))]
    reason = credit_note.get("reason")
    if reason:
        notes.append(texts["reason"].format(reason=texts["credit_reasons"].get(reason, reason)))
    notes.extend(_document_notes(document, ctx))

    settled = []
    if money(credit_note.get("pre_payment_amount")) or credit_note.get("type") == "pre_payment":
        settled.append(texts["settled_offset"].format(number=invoice["number"]))
    if credit_note.get("refunds") or credit_note.get("refund"):
        settled.append(texts["settled_refund"])
    if credit_note.get("customer_balance_transaction"):
        settled.append(texts["settled_balance"])
    if credit_note.get("out_of_band_amount"):
        settled.append(texts["settled_out_of_band"])
    payment_fields = {"BT-81": "97" if not credit_note.get("refunds") else "1",
                      "BT-82": " ".join(settled) or texts["other"]}
    return _assemble(
        ctx=ctx, document=document, number=credit_note["number"], type_code="381",
        issue_date=_issue_date(credit_note, ctx), lines=lines, shipping=shipping, expected_total=total,
        expected_net=net, prepaid=total, notes=notes + settled, payment_fields=payment_fields, payment_terms=None,
        due_date=None, preceding=(invoice["number"], invoice_date),
        buyer_reference=_buyer_reference(ctx, buyer_reference),
        exchange_rate=Decimal(str(exchange_rate)) if exchange_rate is not None else None,
        pdf_description=texts["pdf_credit"],
    )


def convert_cancellation(bundle: dict[str, Any], seller: Seller, options: Options | None = None, *,
                         number: str, issue_date: dt.date | None = None, exchange_rate: Decimal | str | None = None,
                         buyer_reference: str | None = None) -> dict[str, Any]:
    """Builds a cancellation document (type 381) for a voided Stripe invoice.

    Stripe does not create a document when an invoice is voided. If the voided invoice was already sent, German law
    expects a cancellation. ``number`` must be a new, unique document number.
    """
    options = options or Options()
    invoice = bundle["invoice"]
    if invoice.get("status") != "void":
        raise UnsupportedDocumentError("only void invoices can be cancelled")
    ctx = _context(bundle, seller, options, invoice)
    money = ctx.money
    texts = ctx.texts
    lines = _invoice_lines(ctx, bundle["lines"])
    shipping = _shipping_charge(invoice, ctx)
    total, net = _expected_totals(invoice, money)
    invoice_date = _issue_date(invoice, ctx)
    issue = issue_date or _date(
        (invoice.get("status_transitions") or {}).get("voided_at") or invoice.get("created"), ctx.tz)
    assert issue is not None
    notes = [texts["cancel_note"].format(number=invoice["number"], date=_format_date(invoice_date, options.language))]
    settled = texts["settled_cancel"].format(number=invoice["number"])
    bundle_without_pdf = dict(bundle, pdf=None)
    ctx.bundle = bundle_without_pdf  # Stripe's PDF is the cancelled invoice, not this document
    return _assemble(
        ctx=ctx, document=invoice, number=number, type_code="381", issue_date=issue, lines=lines, shipping=shipping,
        expected_total=total, expected_net=net, prepaid=total, notes=notes + [settled],
        payment_fields={"BT-81": "97", "BT-82": settled}, payment_terms=None, due_date=None,
        preceding=(invoice["number"], invoice_date), buyer_reference=_buyer_reference(ctx, buyer_reference),
        exchange_rate=Decimal(str(exchange_rate)) if exchange_rate is not None else None,
        pdf_description=texts["pdf"],
    )

