"""Company reference data: approved vendors, purchase orders, past invoices, policy.

Money is held as whole paise (integers) everywhere, so no amount is ever rounded by accident.
"""
import csv
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def paise(text):
    """'1,02,660.00' -> 10266000. Returns None when the text is not an amount."""
    cleaned = re.sub(r"[^\d.\-]", "", str(text or "")).strip(".")
    try:
        return int((Decimal(cleaned) * 100).to_integral_value())
    except InvalidOperation:
        return None


def rupees(value):
    """10266000 -> '₹1,02,660.00' (Indian digit grouping)."""
    if value is None:
        return "not stated"
    sign = "-" if value < 0 else ""
    whole, part = divmod(abs(value), 100)
    digits = str(whole)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"{sign}₹{','.join(groups + [tail])}.{part:02d}"


def gstin_check_char(body):
    """The 15th character of a GSTIN is a checksum of the first 14."""
    total = 0
    for i, ch in enumerate(body):
        product = _ALPHABET.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return _ALPHABET[(36 - total % 36) % 36]


def gstin_is_valid(gstin):
    return bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]", gstin)) and (
        gstin_check_char(gstin[:14]) == gstin[14]
    )


def _rows(name):
    with open(DATA / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _load():
    policy = json.loads((DATA / "policy.json").read_text(encoding="utf-8"))
    company = policy["company"]
    company["gstin"] = company["gstin_body"] + gstin_check_char(company["gstin_body"])

    vendors = {}
    for row in _rows("vendors.csv"):
        row["gstin"] = row["gstin_body"] + gstin_check_char(row["gstin_body"])
        row["terms_days"] = int(row["terms_days"])
        vendors[row["vendor_id"]] = row

    orders = {}
    for row in _rows("purchase_orders.csv"):
        po = orders.setdefault(row["po_no"], {
            "po_no": row["po_no"], "vendor_id": row["vendor_id"], "buyer": row["buyer"],
            "buyer_email": row["buyer_email"], "gst_rate": int(row["gst_rate"]),
            "status": row["status"], "lines": [], "amount": 0,
        })
        line = {"item": row["item"], "qty": int(row["qty"]), "unit_price": paise(row["unit_price"])}
        po["lines"].append(line)
        po["amount"] += line["qty"] * line["unit_price"]

    past = _rows("processed_invoices.csv")
    for row in past:
        row["taxable"], row["total"] = paise(row["taxable"]), paise(row["total"])
    return policy, vendors, orders, past


POLICY, VENDORS, ORDERS, PAST_INVOICES = _load()
COMPANY = POLICY["company"]
