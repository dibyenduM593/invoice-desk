"""Draw the sample invoices. Every company, number and account in them is made up."""
import io
import json
import random
import sys
from pathlib import Path

import pypdfium2
from PIL import Image, ImageFilter
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.refdata import COMPANY, VENDORS  # noqa: E402

OUT = ROOT / "samples"
W, H = A4


def money(x):
    whole, part = f"{x:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(groups + [tail]) + "." + part


def draw(style, vendor_id, number, date, po, lines, gst, bank=None, inclusive=False, title="TAX INVOICE"):
    v = VENDORS[vendor_id]
    account, ifsc = bank or (v["bank_account"], v["ifsc"])
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, invariant=1)
    font, bold, colour, no_label, date_label, po_label = {
        "modern": ("Helvetica", "Helvetica-Bold", "#1c5d3a", "Invoice No:", "Invoice Date:", "PO Number:"),
        "classic": ("Times-Roman", "Times-Bold", "#222222", "Bill No.", "Dated", "Your Order:"),
        "ledger": ("Courier", "Courier-Bold", "#333333", "DOCUMENT NO:", "DATE:", "P.O. REF:"),
        "bold": ("Helvetica", "Helvetica-Bold", "#7a2e12", "Invoice #", "Date:", "Purchase Order"),
    }[style]

    def text(x, y, s, size=9.5, f=None, right=False, col="#1b1b1b"):
        c.setFont(f or font, size)
        c.setFillColor(HexColor(col))
        (c.drawRightString if right else c.drawString)(x, y, s)

    if style == "bold":
        c.setFillColor(HexColor(colour))
        c.rect(0, H - 14, W, 14, fill=1, stroke=0)
    text(50, H - 62, v["name"], 19, bold, col=colour)
    text(50, H - 80, f"GSTIN {v['gstin']}")
    text(W - 50, H - 62, title, 12, bold, right=True)
    text(50, H - 126, "Billed to", 8.5, col="#666666")
    text(50, H - 140, COMPANY["name"], 10.5, bold)
    text(50, H - 154, f"GSTIN {COMPANY['gstin']}")
    y = H - 190
    for label, value in ((no_label, number), (date_label, date), (po_label, po)):
        if value:
            text(50, y, label, f=bold)
            text(150, y, value)
            y -= 16

    y -= 18
    c.setStrokeColor(HexColor(colour))
    c.line(50, y + 14, W - 50, y + 14)
    text(50, y, "Description", 9, bold)
    if not inclusive:
        text(360, y, "Qty", 9, bold, right=True)
        text(440, y, "Rate", 9, bold, right=True)
    text(W - 50, y, "Amount", 9, bold, right=True)
    c.line(50, y - 7, W - 50, y - 7)
    y -= 24
    subtotal = 0
    for desc, qty, rate in lines:
        amount = qty * rate if qty else rate
        subtotal += amount
        text(50, y, desc)
        if qty:
            text(360, y, f"{qty:,}", right=True)
            text(440, y, money(rate), right=True)
        text(W - 50, y, money(amount), right=True)
        y -= 19
    c.line(50, y + 6, W - 50, y + 6)
    y -= 14
    if inclusive:
        text(330, y, f"Total (incl. {gst}% GST)", 11, bold)
        text(W - 50, y, money(subtotal), 11, bold, right=True)
    else:
        tax = subtotal * gst / 100
        same_state = v["gstin"][:2] == COMPANY["gstin"][:2]
        taxes = [(f"CGST {gst / 2:g}%", tax / 2), (f"SGST {gst / 2:g}%", tax / 2)] if same_state else [(f"IGST {gst}%", tax)]
        for label, amount in [("Taxable value" if style in ("classic", "ledger") else "Subtotal", subtotal), *taxes]:
            text(330, y, label)
            text(W - 50, y, money(amount), right=True)
            y -= 17
        text(330, y - 4, "Total payable" if style == "ledger" else "Grand total", 11, bold)
        text(W - 50, y - 4, money(subtotal + tax), 11, bold, right=True)
    text(50, 120, "Payment details", 9, bold)
    text(50, 105, f"Account No: {account}")
    text(50, 91, f"IFSC: {ifsc}")
    text(50, 60, "Sample invoice for a software demonstration. All companies are fictional.", 7.5, col="#777777")
    c.save()
    return buf.getvalue()


def scan(pdf):
    """Turn a clean PDF into a slightly crooked, noisy grey scan with no text layer."""
    rng = random.Random(7)
    img = pypdfium2.PdfDocument(pdf)[0].render(scale=2.6).to_pil().convert("L")
    img = img.rotate(0.6, fillcolor=250, resample=Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.7))
    speck = Image.new("L", img.size, 0)
    for _ in range(900):
        speck.putpixel((rng.randrange(img.width), rng.randrange(img.height)), rng.randrange(60, 160))
    img = Image.composite(Image.new("L", img.size, 120), img.point(lambda p: int(p * 0.94)), speck)
    out = io.BytesIO()
    img.save(out, "PDF", resolution=187, quality=70)
    return out.getvalue()


SAMPLES = [
    ("clean", "Straightforward order", "One invoice, one PO, everything agrees.", "kaveri-KP-2207.pdf",
     draw("modern", "V001", "KP-2207", "16-12-2026", "PO-4471",
          [("Corrugated box 5-ply 18x12x10", 2000, 42.0), ("BOPP packing tape 72mm", 300, 38.0)], 18)),
    ("split", "Third part of a split order", "Looks small next to the PO, until the first two parts are counted.", "coromandel-CSO-840.pdf",
     draw("classic", "V005", "CSO-840", "18 Dec 2026", "PO-4480", [("Refined sunflower oil 15 L tin", 110, 1850.0)], 5)),
    ("duplicate", "Same bill, new number format", "The PO still has room for it, so the PO check alone would pay it twice.", "shree-SLS-2026-0118.pdf",
     draw("ledger", "V002", "SLS-2026-0118", "15/12/2026", "4466", [("Refrigerated freight Bengaluru-Chennai", 6, 14500.0)], 18)),
    ("bank", "New bank account", "Vendor, PO and price are all right. Only the account has changed.", "nilgiri-NCS-0977.pdf",
     draw("bold", "V003", "NCS-0977", "17-12-2026", "PO-4475", [("Cold storage rent, pallets December", 42, 950.0)], 18,
          bank=("50100993318204", "HDFC0009981"))),
    ("scan", "Scan with no PO number", "A crooked scan, tax folded into the total, and no PO.", "brightware-BW-318-scan.pdf",
     scan(draw("modern", "V004", "BW-318", "14-12-2026", None, [("Kitchen deep cleaning, 2 visits", None, 22420.0)], 18,
               inclusive=True, title="INVOICE"))),
]

if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for *_, name, data in SAMPLES:
        (OUT / name).write_bytes(data)
    listing = [{"key": k, "title": t, "hint": h, "file": n} for k, t, h, n, _ in SAMPLES]
    (OUT / "samples.json").write_text(json.dumps(listing, indent=2), encoding="utf-8")
