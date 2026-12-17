# stripe-xrechnung

Turns finalized Stripe invoices and credit notes into **XRechnung 3.0** e-invoices
(EN 16931 with the German CIUS), as **CII** or **UBL**, with the Stripe PDF embedded.

German public buyers (schools, municipalities, Länder) must receive e-invoices. Stripe does not
create them. This package reads what Stripe already has and writes a document that passes the
official KoSIT validator, or it raises a clear error. It never guesses.

> **No warranty.** This package was tested against real Stripe test-mode invoices and the
> official KoSIT validator (see *Tests*). You are still responsible for your invoices. Check
> the first documents with your tax adviser or your buyer.

## Install

```sh
pip install stripe-xrechnung
```

Python 3.11 or newer. Dependencies: `factur-x`, `lxml`, `iso4217`. The package talks to the
Stripe REST API itself, so the `stripe` SDK is not needed.

## Usage

```python
from stripe_xrechnung import Options, build_invoice, seller_from_stripe

key = "rk_live_..."
seller = seller_from_stripe(key)  # read once, reuse for every invoice

doc = build_invoice(key, "in_...", seller, Options(syntax="cii"))
open(doc.filename, "wb").write(doc.xml)
```

### The seller

`seller_from_stripe` reads you, the seller, from your Stripe account:

- name, address, phone and email from the public details (Dashboard: Settings → Business → Public details).
  The support email is also the address for replies (BT-34).
- USt-IdNr. (`eu_vat`) and Steuernummer (`de_stn`) from your tax IDs: the defaults for invoices, the ones
  Stripe prints on its PDFs, or else all of your own tax IDs.

Pass any `Seller` field to override or add one, e.g.
`seller_from_stripe(key, small_business=True, legal_registration_id="HRB 12345")`.
If something required is missing, a `MissingDataError` names the Dashboard setting.

The buyer must be able to identify you (BR-CO-26) by your USt-IdNr., a register number
(`legal_registration_id`) or a seller ID (`seller_id`, BT-29). A Steuernummer alone is not enough:
a small business (Kleinunternehmer) can apply for a USt-IdNr. free of charge at the BZSt.

Without Stripe, build it yourself:

```python
from stripe_xrechnung import Seller

seller = Seller(
    name="Beispiel GmbH",
    address_line1="Musterstraße 1",
    postal_code="12345",
    city="Musterstadt",
    country="DE",
    contact_name="Erika Mustermann",
    contact_phone="+49 30 123456",
    contact_email="rechnung@example.org",
    electronic_address="rechnung@example.org",
    vat_id="DE123456789",            # or tax_number=..., at least one is required
)
```

`Seller.iban` is only needed if invoices are paid by bank transfer without Stripe's
virtual IBAN (payment method `customer_balance`). With it, each customer's virtual IBAN is used.

### Other documents

- `build_credit_note(key, "cn_...", seller)` writes a credit note (type 381) that references the invoice (BG-3).
- `build_cancellation(key, "in_...", seller, number="STORNO-…")` writes a cancellation for a voided invoice.
  You choose the new document number.
- `fetch_invoice_bundle` plus `convert_invoice` split the work. The first fetches everything from
  Stripe into a JSON-safe dict. The second converts it offline, which is useful for storing and testing.

A restricted key needs read access to the account, tax IDs, invoices, credit notes, customers, products, tax rates,
subscriptions, payment intents, charges, payment methods, setup intents and mandates. It also needs
write access to customers' funding instructions. Stripe only returns the virtual IBAN of a
bank-transfer customer through that POST, and the POST changes nothing.

### Data that Stripe does not have

| What | Where it comes from |
|---|---|
| Leitweg-ID (BT-10) | `buyer_reference=` argument, or customer metadata `leitweg_id`. Without it the Stripe invoice number is used. |
| Buyer's e-invoice address (BT-49) | customer metadata `e_invoice_address`, else the customer's email |
| Order number (BT-13) | invoice or customer metadata `purchase_order`, or a custom field (`Options.purchase_order_custom_field`) |
| VAT category of a 0 % line | Stripe Tax's `taxability_reason`, the customer's `tax_exempt`, or metadata `vat_category` (plus `vat_exemption_reason`) on the tax rate or the customer |
| Exchange rate (non-EUR invoices with VAT) | `exchange_rate=` argument (EUR per 1 unit of the invoice currency) |

The metadata key names can be changed in `Options`.

## What is supported

Everything Stripe puts on an invoice is mapped, or the conversion refuses it:

- **Taxes:** manual tax rates and Stripe Tax, inclusive and exclusive, several rates on one invoice.
- **VAT categories:** reverse charge (EU), not subject (outside the EU), exempt, and Kleinunternehmer (§ 19 UStG, `Seller(small_business=True)`).
- **Lines:** discounts (amount and percent, invoice and line level) as allowances, prorations, negative lines, tiered and volume prices, decimal prices.
- **Other amounts:** shipping cost, customer balance (credit becomes a prepaid amount, debt becomes a line), custom fields, footer and memo as notes.
- **Currencies:** any ISO 4217 currency, including zero-decimal ones (JPY).
- **Payments:**
  - card (codes 54/55);
  - SEPA Direct Debit (code 68 with the mandate reference in the text, see below);
  - bank transfer to Stripe's virtual IBAN or your own IBAN (code 58);
  - paid invoices (amount due 0).
- **Documents:** trials (0 €), credit notes (refund, credit balance, out of band, before payment), cancellations of voided invoices.

### Known limits

- **SEPA Direct Debit is written as code 68, not 49.** Code 49 requires the creditor ID and the
  debtor's full IBAN (BR-DE-30/31). Stripe gives out neither. The mandate reference is put in the
  payment text.
- **Shipping cost with manual tax rates is refused.** Stripe never applies manual tax rates to
  shipping, so the shipping would be untaxed with no reason. Use Stripe Tax for shipping. Untaxed
  shipping with a manual rate is almost always a mistake.
- **More than one tax on a line** (e.g. VAT plus a sales tax) cannot be shown in EN 16931 and is refused.
  US sales tax and other non-VAT taxes are refused too.
- **Test mode:** Stripe's test virtual IBANs have bad check digits. The validator warns (BR-DE-19).
  Live IBANs are valid.
- ZUGFeRD / Factur-X PDFs are not created. XRechnung is the format German public buyers ask for.
  The Stripe PDF is embedded as an attachment.

## Errors

All errors derive from `XRechnungError`:

- `MissingDataError`: something required is missing (buyer address, exchange rate, …). Fix the data in Stripe.
- `AmbiguousTaxError`: the VAT category cannot be known (0 % with no reason, untaxed shipping).
- `UnsupportedDocumentError`: a draft, more than one tax per line, a non-VAT tax.
- `AmountMismatchError`: the computed totals differ from Stripe's by even one cent. This should never happen. Please report it.
- `StripeApiError`: Stripe returned an error.

## Tests

```sh
pip install -e '.[test]'
scripts/fetch_validator.sh      # downloads the KoSIT validator + XRechnung configuration (needs Java 17+)
pytest
```

`tests/fixtures/` holds 36 real Stripe test-mode invoices and credit notes. Each one was recorded
by `scripts/record_fixtures.py` from a sandbox account and contains synthetic data only. Every fixture
is converted to CII and UBL, then checked:

- against the KoSIT validator with the official XRechnung configuration;
- for totals equal to Stripe's;
- by scenario-specific assertions.

Without Java or the validator, the KoSIT tests are skipped.

To record the fixtures again (test-mode key only, the script refuses live keys):

```sh
STRIPE_TEST_KEY=sk_test_... python scripts/record_fixtures.py --setup-stripe-tax
python scripts/check_fixtures.py
```

## License

MIT
