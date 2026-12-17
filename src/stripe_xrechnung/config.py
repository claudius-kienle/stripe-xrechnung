"""Settings that the Stripe data does not contain: who the seller is and how to render."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .errors import MissingDataError


@dataclass(frozen=True)
class Seller:
    """The issuer of the invoices (you). XRechnung needs more about the seller than Stripe stores.

    Give ``vat_id`` (USt-IdNr.) or ``tax_number`` (Steuernummer), or both (BR-DE-16).
    The buyer must also be able to identify you (BR-CO-26): give ``vat_id``, ``legal_registration_id`` or
    ``seller_id``. A ``tax_number`` alone is not enough; a small business can get a USt-IdNr. too.
    ``tax_number`` is required when an invoice has a line that is not subject to German VAT
    (category O), because such an invoice must not carry a VAT identifier (BR-O-2).
    """

    name: str
    address_line1: str
    postal_code: str
    city: str
    country: str
    contact_name: str
    contact_phone: str
    contact_email: str
    electronic_address: str
    """BT-34, the seller's address for electronic replies. Usually an email address."""
    electronic_address_scheme: str = "EM"
    """Scheme of ``electronic_address``. ``EM`` is email; see the EAS code list for others."""
    address_line2: str | None = None
    country_subdivision: str | None = None
    vat_id: str | None = None
    tax_number: str | None = None
    trading_name: str | None = None
    seller_id: str | None = None
    """BT-29, an identifier the buyer knows you by, without a scheme (``ram:ID`` / ``cbc:ID``)."""
    legal_registration_id: str | None = None
    """BT-30, for example the Handelsregisternummer."""
    legal_info: str | None = None
    """BT-33, additional legal information such as the register court or the managing directors."""
    iban: str | None = None
    """Used for invoices that are paid by bank transfer when Stripe gives no virtual IBAN."""
    bic: str | None = None
    account_name: str | None = None
    small_business: bool = False
    """Kleinunternehmer (§ 19 UStG): untaxed lines get category E with the § 19 reason."""
    small_business_reason: str = "Kleinunternehmer gemäß § 19 UStG"

    def __post_init__(self) -> None:
        for name in (
            "name",
            "address_line1",
            "postal_code",
            "city",
            "country",
            "contact_name",
            "contact_phone",
            "contact_email",
            "electronic_address",
        ):
            if not str(getattr(self, name) or "").strip():
                raise MissingDataError(f"Seller.{name} is required for XRechnung")
        if not (self.vat_id or self.tax_number):
            raise MissingDataError("Seller needs vat_id or tax_number (BR-DE-16)")
        if len(self.country) != 2:
            raise MissingDataError("Seller.country must be an ISO 3166-1 alpha-2 code, e.g. 'DE'")


@dataclass(frozen=True)
class Options:
    """How Stripe data is mapped. The defaults fit a German seller."""

    syntax: Literal["cii", "ubl"] = "cii"
    language: Literal["de", "en"] = "de"
    """Language of the texts this package adds (payment terms, exemption reasons, notes)."""
    timezone: str = "Europe/Berlin"
    """Stripe timestamps are converted to dates in this time zone."""
    embed_pdf: bool = True
    """Embed Stripe's PDF of the document as an attachment (BG-24)."""
    unit_code: str = "C62"
    """UN/ECE Rec 20 unit for line quantities. C62 means 'one' (piece)."""
    accounting_currency: str = "EUR"
    """VAT accounting currency (BT-6), used when the invoice is in another currency."""
    buyer_reference_metadata_key: str = "leitweg_id"
    """Customer metadata key for BT-10, the Leitweg-ID of public buyers."""
    buyer_electronic_address_metadata_key: str = "e_invoice_address"
    """Customer metadata key for BT-49. Without it the customer's email is used."""
    purchase_order_metadata_key: str = "purchase_order"
    """Invoice or customer metadata key for BT-13."""
    purchase_order_custom_field: str | None = None
    """Name of a Stripe invoice custom field that holds the buyer's order number (BT-13)."""
    vat_category_metadata_key: str = "vat_category"
    """TaxRate or customer metadata key that sets the VAT category code (S, Z, E, AE, K, G, O, L, M)."""
    vat_exemption_reason_metadata_key: str = "vat_exemption_reason"
    vat_exemption_code_metadata_key: str = "vat_exemption_code"
    extra_notes: tuple[str, ...] = field(default_factory=tuple)
    """Notes (BG-1) added to every document."""

    def __post_init__(self) -> None:
        if self.syntax not in ("cii", "ubl"):
            raise ValueError("Options.syntax must be 'cii' or 'ubl'")
        if self.language not in ("de", "en"):
            raise ValueError("Options.language must be 'de' or 'en'")
