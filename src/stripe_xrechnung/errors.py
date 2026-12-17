"""Errors raised by stripe-xrechnung.

Every error says what is missing or inconsistent and how to fix it. The package never writes an e-invoice it cannot
prove to match the Stripe document.
"""

from __future__ import annotations

from typing import Optional


class XRechnungError(Exception):
    """Base class of all errors of this package."""


class StripeApiError(XRechnungError):
    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class MissingDataError(XRechnungError):
    """Data that an XRechnung requires is missing in Stripe or in the seller configuration."""


class AmbiguousTaxError(XRechnungError):
    """The VAT category of a line can not be derived from Stripe's data. Say it explicitly (see the message)."""


class UnsupportedDocumentError(XRechnungError):
    """The Stripe document can not be expressed as an EN 16931 invoice, e.g. a draft or a non-VAT sales tax."""


class AmountMismatchError(XRechnungError):
    """The amounts of the generated e-invoice do not add up to Stripe's amounts. This is a bug: please report it."""
