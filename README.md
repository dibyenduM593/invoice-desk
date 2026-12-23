# Invoice Desk

Zamp AI Solutions Analyst case study, PS-1 (invoice processing), by Dibyendu Mohapatra.

Give it a vendor invoice. It reads the file, checks it against the company's records, and ends in one of three answers:

- **Approve:** how much to pay, to whom, and by when.
- **Hold:** what is wrong, who has to settle it, and a message ready to send them.
- **Reject:** only for a certain duplicate.

**Reading and deciding are separate.** Software (OCR, or an AI model) reads the invoice. Fixed rules decide. No model can approve a payment.

## The nine steps

1. Open the file (PDF, JPG or PNG)
2. Read the invoice
3. Check the reading: is anything missing, does the arithmetic work
4. Find the vendor, by GSTIN first and name second
5. Look for duplicates
6. Find the purchase order
7. Check price and amount against what is left on the PO
8. Check the bank account against the one on file
9. Decide

The browser asks the server for one step at a time, so the screen shows real progress. "Pause after every step" lets you walk through a run.

## Edge cases I designed

| Sample | Why it is hard | Result |
|---|---|---|
| Third part of a split order | ₹2.0 lakh looks fine against a ₹5.55 lakh PO. Two earlier parts used up most of it. | Hold, ₹18,500 over, ask the buyer |
| Same bill, new number format | `SLS-2026-0118` is `SLS/2026/118` again. The PO still has room, so a PO check alone would pay twice. | Reject |
| New bank account | Everything else is right. This is what payment fraud looks like. | Hold, phone the vendor on the number on file |
| Scan with no PO number | Crooked scan, tax inside the total, no PO. | Hold with a suggested PO. One confirmation finishes it |

## Assumptions

- Amounts are in rupees, and dates are day first.
- PO values exclude tax. An invoice may go over what is left by 2% or ₹1,000, whichever is lower.
- A person may approve a held invoice, with a name and a reason. The money still goes to the account on file.
- A suggested PO is never accepted without a person, however good the match.

## Limits

- There is no goods receipt check, so it cannot tell whether the goods arrived.
- If a vendor bills the same amount again under a new number, and the PO has room, it is treated as the next instalment. A goods receipt check would close this gap.
- The built-in reader knows common label wordings. An unusual layout ends in a hold, where a person can type in the missing details.
- Messages are drafted, not sent.
- Names typed into the demo are not verified. A real version needs logins and approval limits.

## Run it

```bash
docker build -t invoice-desk . && docker run -p 8000:8000 invoice-desk
```

Without Docker, install Tesseract, then:

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --port 8000
pytest
```

Set `GEMINI_API_KEY` to use the AI reader. Its invoice number, total and bank account must also appear in the text found on the page, or the invoice is held. If the AI call fails, the built-in reader takes over.

## Code

- `app/engine.py`: the nine steps and every rule
- `app/reader.py`: turning a file into fields
- `app/main.py`: the web API; `app/store.py`: storage; `app/refdata.py`: loads `data/`
- `data/`: vendors, purchase orders, past invoices and the policy numbers
- `scripts/make_samples.py`: draws the sample invoices

Built with AI coding tools. All companies, people and account numbers in it are made up.
