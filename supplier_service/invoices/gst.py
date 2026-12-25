"""GST on an invoice, as India's GST law splits it.

- Each product has its own GST rate (products.gst_rate, a percentage; 18 unless the supplier sets another). An invoice
  line keeps the rate it was invoiced at (invoice_lines.gst_rate), or 0 when the invoice charges no GST.
- Where the goods go decides how the tax is charged (the place of supply). Within the supplier's own state (intra-state)
  it is CGST + SGST, each half the rate; to another state (inter-state) it is IGST at the whole rate.
- Cartage (delivery charged on the invoice) is part of the supply: it is taxed at the highest rate among the invoice's
  lines.
- The tax is worked out per rate: the lines at one rate (and the cartage, with the highest) are added up, and the tax
  on that sum rounded half up to the paisa: IGST once, or CGST and SGST each on half the rate (so they are equal).

An online order goes inter-state when the supplier's state (from its GSTIN, else its address) differs from the state
of the delivery address the retailer chose (the retailer's own state when the order has none). States are typed by
hand, so they are compared as GST state codes ("Maharashtra", "maharashtra", "MH" and "27" are all 27), falling back
to the text when either isn't a state the table knows. An offline retailer's address has no state: the supplier says
(Create Invoice's Interstate switch). Generate Invoice and Send Invoice can say otherwise for one invoice too.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

MONEY = Decimal("0.01")
DEFAULT_RATE = Decimal("18")  # a new product's GST rate, unless the supplier gives another
MAX_RATE = Decimal("100")
RATE_MESSAGE = "GST rate must be from 0 to 100%, with at most 2 decimal places."

# GST state codes (the first two digits of a GSTIN), each with the names and abbreviations a state is typed as.
_STATES: dict[str, tuple[str, ...]] = {
    "01": ("Jammu and Kashmir", "J&K", "JK"),
    "02": ("Himachal Pradesh", "HP"),
    "03": ("Punjab", "PB"),
    "04": ("Chandigarh", "CH"),
    "05": ("Uttarakhand", "Uttaranchal", "UK"),
    "06": ("Haryana", "HR"),
    "07": ("Delhi", "New Delhi", "NCT of Delhi", "DL"),
    "08": ("Rajasthan", "RJ"),
    "09": ("Uttar Pradesh", "UP"),
    "10": ("Bihar", "BR"),
    "11": ("Sikkim", "SK"),
    "12": ("Arunachal Pradesh", "AR"),
    "13": ("Nagaland", "NL"),
    "14": ("Manipur", "MN"),
    "15": ("Mizoram", "MZ"),
    "16": ("Tripura", "TR"),
    "17": ("Meghalaya", "ML"),
    "18": ("Assam", "AS"),
    "19": ("West Bengal", "WB"),
    "20": ("Jharkhand", "JH"),
    "21": ("Odisha", "Orissa", "OD", "OR"),
    "22": ("Chhattisgarh", "Chattisgarh", "CG"),
    "23": ("Madhya Pradesh", "MP"),
    "24": ("Gujarat", "GJ"),
    # 25 (Daman and Diu) merged into 26 in 2020.
    "26": ("Dadra and Nagar Haveli and Daman and Diu", "Dadra and Nagar Haveli", "Daman and Diu", "DNHDD", "DN", "DD", "25"),
    "27": ("Maharashtra", "MH"),
    "29": ("Karnataka", "KA"),
    "30": ("Goa", "GA"),
    "31": ("Lakshadweep", "LD"),
    "32": ("Kerala", "KL"),
    "33": ("Tamil Nadu", "TN"),
    "34": ("Puducherry", "Pondicherry", "PY"),
    "35": ("Andaman and Nicobar Islands", "Andaman and Nicobar", "AN"),
    "36": ("Telangana", "TS", "TG"),
    "37": ("Andhra Pradesh", "AP"),
    "38": ("Ladakh", "LA"),
}


def _normalized(text: str | None) -> str:
    """Lower case, "&" read as "and", punctuation as spaces, runs of spaces as one: "Jammu & Kashmir." is
    "jammu and kashmir"."""
    text = (text or "").casefold().replace("&", " and ")
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


_CODES: dict[str, str] = {
    _normalized(name): code for code, names in _STATES.items() for name in (code, *names)
}


def state_code(state: str | None) -> str | None:
    """The GST state code for a state as typed ("Maharashtra", "MH", "27"), or None when it isn't one."""
    return _CODES.get(_normalized(state))


def gstin_state_code(gstin: str | None) -> str | None:
    """The state code a GSTIN starts with, when it is a known one."""
    gstin = (gstin or "").strip()
    return gstin[:2] if len(gstin) == 15 and gstin[:2] in _STATES else None


def is_interstate(supplier_state: str | None, supplier_gstin: str | None, delivery_state: str | None) -> bool:
    """Whether goods going to delivery_state leave the supplier's state. The supplier's state is its GSTIN's when it has
    one. When either state isn't in the table, the text decides (ignoring case and spacing); when the delivery state
    isn't known at all, the supply is taken as within the state (the supplier can say otherwise on the invoice)."""
    if not (delivery_state or "").strip():
        return False
    ours = gstin_state_code(supplier_gstin) or state_code(supplier_state)
    theirs = state_code(delivery_state)
    if ours and theirs:
        return ours != theirs
    return bool(_normalized(supplier_state)) and _normalized(supplier_state) != _normalized(delivery_state)


def checked_rate(value: Decimal) -> Decimal:
    """A product's GST rate as given: 0 to 100, at most two decimal places. ValueError (RATE_MESSAGE) otherwise."""
    if not value.is_finite() or value < 0 or value > MAX_RATE or value != value.quantize(MONEY):
        raise ValueError(RATE_MESSAGE)
    return value.quantize(MONEY)


@dataclass(frozen=True)
class GstAmounts:
    """The tax on an invoice: CGST and SGST (within the state) or IGST (to another state); the others are 0."""

    cgst: Decimal
    sgst: Decimal
    igst: Decimal

    @property
    def total(self) -> Decimal:
        return self.cgst + self.sgst + self.igst


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_UP)


def taxable_by_rate(lines: Iterable[tuple[Decimal, Decimal]], cartage: Decimal) -> dict[Decimal, Decimal]:
    """What is taxed at each rate: lines are (taxable value, GST rate %). Lines worth nothing, or at 0%, aren't taxed;
    the cartage goes with the highest rate among the lines that are (and is untaxed when none is)."""
    taxed: dict[Decimal, Decimal] = {}
    for value, rate in lines:
        if value and rate:
            taxed[rate] = taxed.get(rate, Decimal("0")) + value
    if cartage and taxed:
        taxed[max(taxed)] += cartage
    return taxed


def gst_amounts(lines: Iterable[tuple[Decimal, Decimal]], cartage: Decimal, interstate: bool) -> GstAmounts:
    """The GST on lines of (taxable value, GST rate %) and the cartage: per rate, IGST at the rate, or CGST and SGST
    each at half of it, rounded half up to the paisa."""
    cgst = sgst = igst = Decimal("0")
    for rate, taxable in taxable_by_rate(lines, cartage).items():
        if interstate:
            igst += _money(taxable * rate / 100)
        else:
            half = _money(taxable * rate / 200)
            cgst += half
            sgst += half
    return GstAmounts(cgst, sgst, igst)
