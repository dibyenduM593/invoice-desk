"""The process: nine stages, run one at a time.

Each stage takes the run's context, does its own work, and returns what it found.
Problems are recorded as flags. The last stage turns the flags into one decision:

    any "reject" flag -> reject     any "hold" flag -> hold     no flags -> approve

No AI model is involved in anything in this file.
"""
import re
from datetime import date, timedelta
from difflib import SequenceMatcher

from . import reader, store
from .refdata import ORDERS, POLICY, VENDORS, gstin_is_valid, rupees

AP = "Accounts payable"


def flag(ctx, code, title, why, owner, ask, severity="hold", to=None, message=None, needs=None):
    ctx["flags"].append({"code": code, "severity": severity, "title": title, "why": why, "owner": owner,
                         "ask": ask, "to": to, "message": message, "needs": needs or []})


def result(status, headline, facts=(), shows=()):
    """`facts` are (label, value) pairs. `shows` names the fields to highlight on the invoice."""
    return {"status": status, "headline": headline, "facts": [list(f) for f in facts], "shows": list(shows)}


def rule_amount(key):
    return round(POLICY[key] * 100)


# 1 -------------------------------------------------------------------------------------------
def receive(ctx, run):
    return result("pass", "File opened", [("File", run["file_name"]), ("Size", f"{len(run['pdf']) / 1024:.0f} KB")])


# 2 -------------------------------------------------------------------------------------------
def read(ctx, run):
    ctx.update(reader.read_invoice(run["pdf"]))
    f = ctx["fields"]
    facts = [("File type", "Scan or photo, read with OCR" if ctx["is_scan"] else "Digital PDF"),
             ("Read by", "AI reader (Gemini)" if ctx["reader"] == "AI" else "Built-in reader"),
             ("Vendor", f["vendor_name"] or "not found"), ("Invoice number", f["invoice_no"] or "not found"),
             ("Invoice date", f["invoice_date"] or "not found"), ("PO number", f["po_ref"] or "not on the invoice"),
             ("Total", rupees(f["total"]))]
    if ctx["note"]:
        facts.append(("Note", ctx["note"]))
    return result("note" if ctx["note"] else "pass", f"{len(f['lines'])} line item{'s' * (len(f['lines']) != 1)} read",
                  facts, ("vendor_name", "invoice_no", "invoice_date", "po_ref", "total"))


# 3 -------------------------------------------------------------------------------------------
def check_reading(ctx, run):
    f, slack = ctx["fields"], rule_amount("rounding_rupees")
    if ctx["other_document"] or ctx["foreign_currency"]:
        why = (f"The page says \"{ctx['other_document']}\"." if ctx["other_document"]
               else f"It shows \"{ctx['foreign_currency']}\", and this process only handles rupees.")
        flag(ctx, "not_payable", "This may not be a rupee invoice", why, AP, "Look at the document and handle it outside this process.")
        return result("flag", "This may not be a rupee invoice", [("Found", ctx["other_document"] or ctx["foreign_currency"])])
    names = {"invoice_no": "invoice number", "invoice_date": "invoice date", "total": "total", "taxable": "amount before tax"}
    missing = [k for k in names if f[k] is None]
    if missing:
        what = " and ".join(names[k] for k in missing)
        flag(ctx, "missing", f"The {what} could not be found",
             "An invoice cannot be booked or checked for duplicates without these details.", AP,
             "Type in the missing details if you can see them on the invoice. If they are not there, ask the vendor for a corrected copy.",
             to="vendor", needs=missing,
             message=f"We received an invoice from you, but we could not find the {what}. Please send a corrected copy so that we can process it.")
        return result("flag", f"Missing: {what}")

    facts, bad = [], []
    if f["tax_included"]:
        facts.append(("Tax", f"Total includes {f['tax_rate_stated']}% GST. Amount before tax works out to {rupees(f['taxable'])}"))
    else:
        tax = f["tax"] or 0
        ok = abs(f["taxable"] + tax - f["total"]) <= slack
        facts.append(("Before tax + tax", f"{rupees(f['taxable'])} + {rupees(tax)} = {rupees(f['taxable'] + tax)}"))
        facts.append(("Printed total", rupees(f["total"])))
        if not ok:
            bad.append("the amount before tax plus the tax does not equal the total")
    amounts = [l["amount"] for l in f["lines"] if l["amount"] is not None]
    if amounts:
        target = f["total"] if f["tax_included"] else f["taxable"]
        facts.append(("Line items add up to", rupees(sum(amounts))))
        if abs(sum(amounts) - target) > slack * max(1, len(amounts)):
            bad.append("the line items do not add up")
    for l in f["lines"]:
        if l["qty"] and l["unit_price"] and l["amount"] and abs(l["qty"] * l["unit_price"] - l["amount"]) > slack:
            bad.append(f"quantity times price is wrong for \"{l['description']}\"")
    if f["total"] <= 0:
        bad.append("the total is zero")
    if date.fromisoformat(f["invoice_date"]) > date.today() + timedelta(days=1):
        bad.append("the invoice date is in the future")
    if ctx["unconfirmed"]:
        labels = {"invoice_no": "invoice number", "total": "total", "bank_account": "bank account"}
        bad.append("the AI reader's " + " and ".join(labels[k] for k in ctx["unconfirmed"]) + " could not be found in the page text")
    if bad:
        flag(ctx, "figures", "The figures on this invoice do not hold together",
             "Found that " + "; ".join(bad) + ". It is either a misread or a mistake by the vendor.", AP,
             "Compare the figures with the invoice and correct them here. If the invoice itself is wrong, ask the vendor for a new one.",
             to="vendor", needs=["invoice_no", "invoice_date", "taxable", "tax", "total"],
             message=f"We could not process invoice {f['invoice_no']} because {'; '.join(bad)}. Please check it and send a corrected copy.")
        return result("flag", "The figures do not hold together", facts, ("taxable", "tax", "total"))
    return result("pass", "Nothing is missing and the arithmetic is right", facts, ("taxable", "tax", "total"))


# 4 -------------------------------------------------------------------------------------------
def _name(text):
    text = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|co)\b\.?", " ", (text or "").lower().replace("&", "and"))
    return " ".join(re.findall(r"[a-z0-9]+", text))


def find_vendor(ctx, run):
    f = ctx["fields"]
    by_gstin = next((v for v in VENDORS.values() if v["gstin"] == f["gstin"]), None)
    scored = sorted(((SequenceMatcher(None, _name(f["vendor_name"]), _name(v["name"])).ratio(), v["vendor_id"])
                     for v in VENDORS.values()), reverse=True)
    score, best = scored[0]
    by_name = VENDORS[best] if score >= POLICY["vendor_name_match"] else None
    vendor = by_gstin or by_name
    facts = [("Name on invoice", f["vendor_name"] or "not found"), ("GSTIN on invoice", f["gstin"] or "not found")]

    if not vendor:
        flag(ctx, "vendor_unknown", f"{f['vendor_name'] or 'This vendor'} is not an approved vendor",
             "Neither the name nor the GSTIN matches the approved vendor list.", "Procurement",
             "Onboard the vendor, or tell accounts payable to reject the invoice.", to="procurement",
             message=f"We received invoice {f['invoice_no']} for {rupees(f['total'])} from {f['vendor_name']}. They are not on the approved vendor list. Did someone order from them?")
        return result("flag", "Not on the approved vendor list", facts, ("vendor_name", "gstin"))

    ctx["vendor_id"] = vendor["vendor_id"]
    facts.append(("Matched to", f"{vendor['name']} ({vendor['vendor_id']}), by {'GSTIN' if by_gstin else 'name'}"))
    problem = None
    if vendor["status"] != "active":
        problem = f"{vendor['name']} is marked inactive on the approved vendor list."
    elif f["gstin"] and not by_gstin:
        kind = "belongs to someone else" if gstin_is_valid(f["gstin"]) else "is not a valid number (its check digit is wrong)"
        problem = f"The name matches {vendor['name']}, but the GSTIN on the invoice {kind}."
    elif by_gstin and f["vendor_name"] and SequenceMatcher(
            None, _name(f["vendor_name"]), _name(vendor["name"])).ratio() < 0.6:
        problem = f"The GSTIN belongs to {vendor['name']}, but the invoice names {f['vendor_name']}."
    if problem:
        flag(ctx, "vendor_mismatch", "The vendor's identity needs checking", problem, "Procurement",
             "Confirm who sent this invoice before anything is paid.", to="procurement",
             message=f"Invoice {f['invoice_no']} needs an identity check. {problem} Can you confirm who sent it?")
        return result("flag", "Vendor details do not agree", facts, ("vendor_name", "gstin"))
    return result("pass", vendor["name"], facts, ("vendor_name", "gstin"))


# 5 -------------------------------------------------------------------------------------------
def find_duplicates(ctx, run):
    f = ctx["fields"]
    if not ctx.get("vendor_id") or not f["invoice_no"]:
        return result("skip", "Not possible without a known vendor and invoice number")
    key = store.number_key(f["invoice_no"])
    earlier = [{"invoice_no": p["invoice_no"], "key": p["number_key"], "date": p["invoice_date"],
                "taxable": p["taxable"], "total": p["total"], "state": "approved"}
               for p in store.ledger(run["ws"], ctx["vendor_id"])]
    earlier += [{"invoice_no": o["fields"]["invoice_no"], "key": store.number_key(o["fields"]["invoice_no"]),
                 "date": o["fields"]["invoice_date"], "taxable": o["fields"]["taxable"], "total": o["fields"]["total"],
                 "state": f"on hold as run {o['seq']}"}
                for o in store.open_runs(run["ws"], run["id"]) if o.get("vendor_id") == ctx["vendor_id"]]
    facts = [("Compared with", f"{len(earlier)} earlier invoice{'s' * (len(earlier) != 1)} from this vendor")]

    same = next((e for e in earlier if e["key"] == key), None)
    if same:
        facts += [("This invoice", f"{f['invoice_no']}, {rupees(f['total'])}"),
                  ("Earlier invoice", f"{same['invoice_no']}, {rupees(same['total'])}, dated {same['date']}, {same['state']}")]
        if same["total"] == f["total"]:
            flag(ctx, "duplicate", f"Duplicate of {same['invoice_no']}",
                 f"{same['invoice_no']} is already {same['state']}. Once punctuation and leading zeros are ignored, both numbers are the same, and so is the total.",
                 AP, "Nothing to pay. Tell the vendor.", severity="reject", to="vendor",
                 message=f"Invoice {f['invoice_no']} for {rupees(f['total'])} looks like a repeat of {same['invoice_no']}, which we already have. We will not process it again. If it covers different work, please send it with a new number.")
            return result("stop", f"Same invoice as {same['invoice_no']}", facts, ("invoice_no", "total"))
        flag(ctx, "number_reused", f"Same number as {same['invoice_no']}, but a different total",
             "It may be a corrected version of an invoice we already have. Paying both would be wrong.", AP,
             "Ask the vendor whether this replaces the earlier invoice.", to="vendor",
             message=f"We have two invoices numbered {f['invoice_no']}: one for {rupees(same['total'])} and one for {rupees(f['total'])}. Does the new one replace the old one?")
        return result("flag", "Invoice number used before with another amount", facts, ("invoice_no", "total"))

    near = next((e for e in earlier if f["taxable"] is not None and e["taxable"] == f["taxable"] and e["date"] and f["invoice_date"]
                 and abs((date.fromisoformat(e["date"]) - date.fromisoformat(f["invoice_date"])).days) <= POLICY["possible_duplicate_days"]
                 and not _same_agreed_instalment(ctx, e)), None)
    if near:
        facts.append(("Similar invoice", f"{near['invoice_no']}, {rupees(near['total'])}, dated {near['date']}"))
        flag(ctx, "possible_duplicate", f"Possibly the same bill as {near['invoice_no']}",
             f"The number is different, but the vendor and amount are the same and the dates are within {POLICY['possible_duplicate_days']} days.",
             AP, "Check whether this covers new work.", to="vendor",
             message=f"Does invoice {f['invoice_no']} cover different work from {near['invoice_no']}? The amounts are the same.")
        return result("flag", "Same amount as a recent invoice", facts, ("invoice_no", "total"))
    return result("pass", "Not seen before", facts, ("invoice_no",))


def _same_agreed_instalment(ctx, earlier):
    """Equal amounts are normal when the invoice bills the next instalment of a PO that has room for it."""
    po = ORDERS.get(_po_number(ctx["fields"]["po_ref"]) or "")
    return bool(po and po["vendor_id"] == ctx["vendor_id"] and ctx["fields"]["taxable"] <= _balance(ctx["ws"], po)[0])


# 6 -------------------------------------------------------------------------------------------
def _po_number(text):
    digits = re.search(r"\d{3,}", text or "")
    return f"PO-{digits.group()}" if digits else None


def _words(text):
    skip = {"of", "per", "to", "the", "for", "and", "visit", "month", "quarter", "trip", "no"}
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower())} - skip


def _likeness(a, b):
    a, b = _words(a), _words(b)
    return len(a & b) / min(len(a), len(b)) if a and b else 0


def _balance(ws, po):
    earlier = [p for p in store.ledger(ws, po_no=po["po_no"])]
    return po["amount"] - sum(p["taxable"] for p in earlier), earlier


def find_po(ctx, run):
    f = ctx["fields"]
    vendor_id = ctx.get("vendor_id")
    number = _po_number(f["po_ref"])
    po = ORDERS.get(number or "")
    facts = [("PO on invoice", f["po_ref"] or "none")]
    if po and vendor_id and po["vendor_id"] != vendor_id:
        flag(ctx, "po_other_vendor", f"{number} was issued to a different vendor",
             f"{number} belongs to {VENDORS[po['vendor_id']]['name']}.", "Procurement", "Find the right PO, or reject the invoice.",
             to="vendor", needs=["po_ref"], message=f"Invoice {f['invoice_no']} quotes {number}, which was not issued to you. Please send the correct PO number.")
        return result("flag", "The PO belongs to another vendor", facts, ("po_ref",))
    if po:
        ctx["po_no"] = number
        facts += [("Matched to", number), ("Buyer", po["buyer"]), ("PO value before tax", rupees(po["amount"]))]
        if po["status"] != "open":
            flag(ctx, "po_closed", f"{number} is closed", "No more invoices are expected on a closed PO.", po["buyer"],
                 "Reopen the PO or reject the invoice.", to="buyer",
                 message=f"{VENDORS[po['vendor_id']]['name']} has billed {rupees(f['total'])} on {number}, which is closed. Should it be reopened?")
            return result("flag", f"{number} is closed", facts, ("po_ref",))
        return result("pass", f"{number}, confirmed by a person" if ctx.get("po_confirmed") else number, facts, ("po_ref",))
    if not vendor_id:
        flag(ctx, "po_missing", "No PO can be matched", "The vendor is unknown, so there are no POs to compare with.",
             "Procurement", "Settle who the vendor is first.")
        return result("flag", "No PO can be matched", facts)

    # The number is missing or wrong: compare what was billed with this vendor's open POs.
    billed = " ".join(l["description"] for l in f["lines"])
    scored = []
    for candidate in ORDERS.values():
        if candidate["vendor_id"] == vendor_id and candidate["status"] == "open":
            score = max(_likeness(billed, l["item"]) for l in candidate["lines"])
            fits = f["taxable"] is not None and f["taxable"] <= _balance(run["ws"], candidate)[0] + _tolerance(candidate)
            scored.append((score if fits else 0, candidate["po_no"]))
    scored.sort(reverse=True)
    for score, po_no in scored:
        facts.append((po_no, f"{score:.0%} match with \"{ORDERS[po_no]['lines'][0]['item']}\""))
    top = scored[0] if scored else (0, None)
    runner_up = scored[1][0] if len(scored) > 1 else 0
    reason = f"{number} does not exist." if number else "The invoice does not give a PO number."
    if top[0] >= POLICY["po_guess_min_score"] and top[0] - runner_up >= POLICY["po_guess_min_lead"]:
        ctx["po_no"], ctx["po_suggested"] = top[1], top[1]
        buyer = ORDERS[top[1]]["buyer"]
        flag(ctx, "po_suggested", f"PO missing. {top[1]} looks right, but a person must confirm it",
             f"{reason} The work billed matches {top[1]} and fits what is left on it.", buyer,
             f"Confirm that this invoice is for {top[1]}.", to="buyer", needs=["po_ref"],
             message=f"{VENDORS[vendor_id]['name']} sent invoice {f['invoice_no']} for {rupees(f['total'])} without a valid PO number. It looks like {top[1]}. Can you confirm?")
        return result("flag", f"Probably {top[1]}", facts)
    flag(ctx, "po_missing", "No PO can be matched", f"{reason} None of this vendor's open POs is a clear match.",
         "Procurement", "Find the PO, or ask the vendor for it.", to="vendor", needs=["po_ref"],
         message=f"Invoice {f['invoice_no']} does not carry a PO number that we recognise. Please send it again with the PO number.")
    return result("flag", "No clear match", facts)


# 7 -------------------------------------------------------------------------------------------
def _tolerance(po):
    return min(po["amount"] * POLICY["po_tolerance_percent"] // 100, rule_amount("po_tolerance_max_rupees"))


def check_amounts(ctx, run):
    f, po = ctx["fields"], ORDERS.get(ctx.get("po_no") or "")
    if not po or f["taxable"] is None:
        return result("skip", "Not possible without a PO and an amount")
    balance, earlier = _balance(run["ws"], po)
    over, tolerance = f["taxable"] - balance, _tolerance(po)
    facts = [("PO value", rupees(po["amount"])),
             ("Already approved on it", f"{rupees(po['amount'] - balance)} across {len(earlier)} invoice{'s' * (len(earlier) != 1)}"),
             ("Left on the PO", rupees(balance)), ("This invoice, before tax", rupees(f["taxable"]))]
    problems = []
    if over > tolerance:
        problems.append((f"{rupees(over)} more than what is left on {po['po_no']}",
                         f"{rupees(balance)} is left and this invoice asks for {rupees(f['taxable'])}. The tolerance is {rupees(tolerance)}."))
    elif over > 0:
        facts.append(("Over by", f"{rupees(over)}, within the {rupees(tolerance)} tolerance"))

    compared = 0
    for l in f["lines"]:
        match = max(po["lines"], key=lambda p: _likeness(l["description"], p["item"]))
        if l["unit_price"] and not f["tax_included"] and _likeness(l["description"], match["item"]) >= 0.5:
            compared += 1
            if l["unit_price"] > match["unit_price"] * (1 + POLICY["unit_price_tolerance_percent"] / 100):
                problems.append((f"Price for \"{match['item']}\" is above the agreed price",
                                 f"Billed at {rupees(l['unit_price'])}. The PO says {rupees(match['unit_price'])}."))
    facts.append(("Unit prices", f"{compared} compared with the PO" if compared else "not itemised, so only the total was compared"))

    expected_tax = round(f["taxable"] * po["gst_rate"] / 100)
    if (f["tax"] or 0) - expected_tax > rule_amount("rounding_rupees"):
        problems.append((f"More GST than the {po['gst_rate']}% on the PO",
                         f"Expected {rupees(expected_tax)} and the invoice charges {rupees(f['tax'])}."))
    for title, why in problems:
        flag(ctx, "amount", title, why, po["buyer"], "Accept the difference and raise the PO, or ask the vendor for a corrected invoice.",
             to="buyer", message=f"{VENDORS[po['vendor_id']]['name']} sent invoice {f['invoice_no']} on {po['po_no']}. {title}. {why} Did you agree to this?")
    if problems:
        return result("flag", problems[0][0], facts, ("taxable", "tax"))
    return result("pass", f"Fits, with {rupees(max(balance - f['taxable'], 0))} left afterwards", facts, ("taxable", "tax"))


# 8 -------------------------------------------------------------------------------------------
def check_bank(ctx, run):
    f, vendor = ctx["fields"], VENDORS.get(ctx.get("vendor_id") or "")
    if not vendor:
        return result("skip", "Not possible without a known vendor")
    ours = f"{vendor['ifsc']}, account ending {vendor['bank_account'][-4:]}"
    if not f["bank_account"]:
        return result("pass", "No account on the invoice, so the one on file is used", [("On file", ours)])
    facts = [("On the invoice", f"{f['ifsc'] or 'no IFSC'}, account ending {f['bank_account'][-4:]}"), ("On file", ours)]
    if f["bank_account"] != vendor["bank_account"] or (f["ifsc"] and f["ifsc"] != vendor["ifsc"]):
        flag(ctx, "bank_changed", "The bank account is not the one we have on file",
             "Changed bank details are a common sign of payment fraud, even when everything else on the invoice is right.",
             "Vendor master team",
             f"Phone {vendor['name']} on {vendor['phone']}, the number on file. Do not use a phone number or email address from this invoice.",
             to="vendor master team",
             message=f"Invoice {f['invoice_no']} from {vendor['name']} asks for payment to an account ending {f['bank_account'][-4:]}. We have {vendor['bank_account'][-4:]} on file. Please call them on {vendor['phone']} and confirm before anything is paid.")
        return result("flag", "Different from the account on file", facts, ("bank_account", "ifsc"))
    return result("pass", "Same account as on file", facts, ("bank_account", "ifsc"))


# 9 -------------------------------------------------------------------------------------------
def decide(ctx, run):
    with store.DECIDE_LOCK:
        if not ctx["flags"]:
            # Another invoice may have been approved while this one was being checked, so look again.
            find_duplicates(ctx, run)
            check_amounts(ctx, run)
        severities = {x["severity"] for x in ctx["flags"]}
        ctx["decision"] = "reject" if "reject" in severities else "hold" if severities else "approve"
        if ctx["decision"] == "approve":
            _approve(ctx, run)
    if ctx["decision"] == "reject":
        ctx["flags"] = [x for x in ctx["flags"] if x["severity"] == "reject"]
        ctx["reason"] = ctx["flags"][0]["why"]
        return result("stop", "Reject", [("Because", ctx["flags"][0]["title"])])
    if ctx["decision"] == "hold":
        ctx["reason"] = " ".join(x["why"] for x in ctx["flags"])
        return result("flag", "Hold for a person", [(x["owner"], x["ask"]) for x in ctx["flags"]])
    confirmed = f" (confirmed by {ctx['people'][-1]['who']})" if ctx.get("po_confirmed") and ctx["people"] else ""
    ctx["reason"] = (f"The vendor is approved, the invoice is new, the amount fits {ctx['po_no']}{confirmed}, "
                     "and the bank account is the one on file.")
    return result("pass", "Approve", [("Pay", rupees(ctx["payment"]["amount"])), ("Due", ctx["payment"]["due"])])


def _approve(ctx, run):
    f, vendor = ctx["fields"], VENDORS[ctx["vendor_id"]]
    due = date.fromisoformat(f["invoice_date"]) + timedelta(days=vendor["terms_days"])
    ctx["payment"] = {"amount": f["total"], "due": due.isoformat(), "payee": vendor["name"], "ifsc": vendor["ifsc"],
                      "account_ending": vendor["bank_account"][-4:], "terms_days": vendor["terms_days"]}
    store.add_to_ledger(run["ws"], run["id"], ctx["vendor_id"], f, ctx.get("po_no"))


STAGES = [
    ("Open the file", receive),
    ("Read the invoice", read),
    ("Check the reading", check_reading),
    ("Find the vendor", find_vendor),
    ("Look for duplicates", find_duplicates),
    ("Find the purchase order", find_po),
    ("Check price and amount", check_amounts),
    ("Check the bank account", check_bank),
    ("Decide", decide),
]
RECHECK_FROM = 2  # a correction by a person restarts here: the file does not need reading again


def new_context(ws):
    return {"ws": ws, "flags": [], "trace": [], "people": []}


def can_approve(ctx):
    """A person may accept a judgement call. They may not approve an invoice nobody can identify or book."""
    f = ctx["fields"]
    return bool(ctx.get("vendor_id") and all(f[k] is not None for k in ("invoice_no", "invoice_date", "total", "taxable")))


def approve_by_person(ctx, run):
    with store.DECIDE_LOCK:
        key = store.number_key(ctx["fields"]["invoice_no"])
        if any(p["number_key"] == key and p["total"] == ctx["fields"]["total"]
               for p in store.ledger(run["ws"], ctx["vendor_id"])):
            return False
        _approve(ctx, run)
    ctx["decision"] = "approve"
    return True
