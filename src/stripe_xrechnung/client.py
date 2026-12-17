"""Minimal Stripe REST client.

The package talks to the Stripe API directly with a pinned ``Stripe-Version`` header. This keeps the shape of the
data independent of the Stripe SDK version (and its default API version) that the calling application uses.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator, Mapping, Optional

from .errors import StripeApiError

STRIPE_API_VERSION = "2026-11-18.endive"
"""The Stripe API version this package reads. Every request sends it, whatever the account's default version is."""

_API_BASE = "https://api.stripe.com"


def _encode(params: Mapping[str, Any], prefix: Optional[str] = None) -> list[tuple[str, str]]:
    """Encodes nested params the way Stripe expects them (``a[b][0]=c``)."""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if value is None:
            continue
        if isinstance(value, Mapping):
            pairs.extend(_encode(value, name))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                if isinstance(item, Mapping):
                    pairs.extend(_encode(item, f"{name}[{index}]"))
                else:
                    pairs.append((f"{name}[{index}]", _scalar(item)))
        else:
            pairs.append((name, _scalar(value)))
    return pairs


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class StripeClient:
    """A small, dependency free Stripe client that only does what this package needs."""

    def __init__(self, api_key: str, *, api_base: str = _API_BASE, timeout: float = 30, max_retries: int = 3):
        if not api_key:
            raise ValueError("api_key is required")
        self._api_key = api_key
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

    def request(self, method: str, path: str, params: Optional[Mapping[str, Any]] = None,
                *, idempotency_key: Optional[str] = None) -> dict[str, Any]:
        query = urllib.parse.urlencode(_encode(params or {}))
        url = self._api_base + path
        data = None
        if method == "GET" and query:
            url += "?" + query
        elif method != "GET":
            data = query.encode()
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Stripe-Version": STRIPE_API_VERSION,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        for attempt in range(self._max_retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self._timeout) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                retryable = e.code == 429 or e.code >= 500
                if retryable and attempt < self._max_retries:
                    time.sleep(0.5 * 2**attempt)
                    continue
                try:
                    message = json.loads(body).get("error", {}).get("message", body)
                except ValueError:
                    message = body
                raise StripeApiError(f"{method} {path} failed with {e.code}: {message}", status=e.code) from None
            except urllib.error.URLError as e:
                if attempt < self._max_retries:
                    time.sleep(0.5 * 2**attempt)
                    continue
                raise StripeApiError(f"{method} {path} failed: {e.reason}") from None
        raise AssertionError("unreachable")

    def get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        return self.request("GET", path, params)

    def post(self, path: str, params: Optional[Mapping[str, Any]] = None,
             *, idempotency_key: Optional[str] = None) -> dict[str, Any]:
        return self.request("POST", path, params, idempotency_key=idempotency_key)

    def delete(self, path: str) -> dict[str, Any]:
        return self.request("DELETE", path)

    def list_all(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Iterator[dict[str, Any]]:
        """Iterates over every item of a Stripe list endpoint, following pagination."""
        query = dict(params or {})
        query.setdefault("limit", 100)
        while True:
            page = self.get(path, query)
            items = page.get("data", [])
            yield from items
            if not page.get("has_more") or not items:
                return
            query["starting_after"] = items[-1]["id"]

    def download(self, url: str) -> bytes:
        """Downloads a file Stripe links to, e.g. ``invoice_pdf``.

        These URLs carry their own access token; Stripe rejects them with an API key, so none is sent.
        """
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (host == "stripe.com" or host.endswith(".stripe.com")):
            raise StripeApiError(f"refusing to download from a non-Stripe URL: {url}")
        for attempt in range(self._max_retries + 1):
            req = urllib.request.Request(url)
            try:
                with urllib.request.urlopen(req, timeout=self._timeout) as response:
                    return response.read()
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                status = getattr(e, "code", None)
                if (status is None or status == 429 or status >= 500) and attempt < self._max_retries:
                    time.sleep(0.5 * 2**attempt)
                    continue
                raise StripeApiError(f"download of {url} failed: {e}", status=status) from None
        raise AssertionError("unreachable")
