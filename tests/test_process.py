import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import engine, reader, store
from app.main import app
from app.refdata import COMPANY, VENDORS, gstin_is_valid, paise, rupees
from scripts.make_samples import draw, scan

WS = {"X-Workspace": "t" * 20}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "t.db")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(engine, "date", type("D", (date,), {"today": classmethod(lambda c: date(2026, 12, 23))}))
    with TestClient(app) as c:
        yield c


def finish(client, run):
    while run["stage"] < len(run["stages"]):
        r = client.post(f"/api/runs/{run['id']}/next", headers=WS)
        assert r.status_code == 200, r.text
        run = r.json()
    return run


def sample(client, key):
    return finish(client, client.post(f"/api/samples/{key}", headers=WS).json())


def invoice(client, *args, **kwargs):
    pdf = kwargs.pop("pdf", None) or draw(*args, **kwargs)
    return finish(client, client.post("/api/runs", headers=WS, files={"file": ("x.pdf", pdf)}).json())


def person(client, run, **body):
    return client.post(f"/api/runs/{run['id']}/person", headers=WS, json={"who": "Test Person", **body})


def codes(run):
    return [f["code"] for f in run["flags"]]


# The five samples ---------------------------------------------------------------------------
def test_clean_invoice_is_approved(client):
    run = sample(client, "clean")
    assert run["decision"] == "approve", run["flags"]
    assert run["payment"]["amount"] == paise("112572.00") and run["payment"]["due"] == "2027-01-15"


def test_third_instalment_over_the_po_is_held(client):
    run = sample(client, "split")
    assert run["decision"] == "hold" and codes(run) == ["amount"]
    assert "₹18,500.00 more" in run["flags"][0]["title"]


def test_duplicate_is_rejected_although_the_po_has_room(client):
    run = sample(client, "duplicate")
    assert run["decision"] == "reject" and codes(run) == ["duplicate"]
    assert [t["name"] for t in run["trace"]][-2:] == ["Look for duplicates", "Decide"]


def test_changed_bank_account_is_the_only_problem(client):
    run = sample(client, "bank")
    assert run["decision"] == "hold" and codes(run) == ["bank_changed"]
    assert VENDORS["V003"]["phone"] in run["flags"][0]["ask"]


def test_scan_suggests_a_po_and_finishes_once_a_person_confirms(client):
    run = sample(client, "scan")
    assert run["decision"] == "hold" and codes(run) == ["po_suggested"], run["flags"]
    assert run["po_suggested"] == "PO-4483" and run["fields"]["taxable"] == paise("19000.00")
    run = finish(client, person(client, run, action="recheck", fields={"po_ref": "PO-4483"}).json())
    assert run["decision"] == "approve" and run["people"][0]["changed"][0]["to"] == "PO-4483"


# Other ways it could go wrong ------------------------------------------------------------------
def test_same_file_twice(client):
    sample(client, "clean")
    assert sample(client, "clean")["decision"] == "reject"


def test_invoice_already_on_hold_counts_as_seen(client):
    sample(client, "bank")
    assert codes(sample(client, "bank")) == ["duplicate"]


def test_price_rise_hidden_in_a_part_delivery(client):
    run = invoice(client, "modern", "V001", "KP-9", "16-12-2026", "PO-4471", [("Corrugated box 5-ply 18x12x10", 500, 46.0)], 18)
    assert codes(run) == ["amount"] and "above the agreed price" in run["flags"][0]["title"]


def test_small_overrun_is_within_tolerance(client):
    run = invoice(client, "modern", "V001", "KP-9", "16-12-2026", "PO-4471",
                  [("Corrugated box 5-ply 18x12x10", 2000, 42.0), ("BOPP packing tape 72mm", 320, 38.0)], 18)
    assert run["decision"] == "approve"


def test_equal_instalments_with_room_on_the_po_are_not_duplicates(client):
    run = invoice(client, "ledger", "V002", "SLS/2026/131", "15/12/2026", "4466", [("Refrigerated freight Bengaluru-Chennai", 6, 14500.0)], 18)
    assert run["decision"] == "approve", run["flags"]


def test_too_much_tax(client):
    run = invoice(client, "classic", "V005", "CSO-900", "18 Dec 2026", "PO-4480", [("Refined sunflower oil 15 L tin", 50, 1850.0)], 18)
    assert codes(run) == ["amount"] and "GST" in run["flags"][0]["title"]


def test_closed_po_and_inactive_vendor(client):
    run = invoice(client, "bold", "V006", "AP-5", "17-12-2026", "PO-4490", [("Printed menu cards A5", 1000, 12.0)], 18)
    assert codes(run) == ["vendor_mismatch", "po_closed"]


def test_missing_number_cannot_be_approved_until_it_is_typed_in(client):
    run = invoice(client, "modern", "V001", None, "16-12-2026", "PO-4471", [("Corrugated box 5-ply 18x12x10", 100, 42.0)], 18)
    assert codes(run)[0] == "missing" and not run["can_approve"]
    assert person(client, run, action="approve", note="looks fine").status_code == 422
    run = finish(client, person(client, run, action="recheck", fields={"invoice_no": "KP-77"}).json())
    assert run["decision"] == "approve"


def test_a_file_that_is_not_an_invoice_never_gets_approved(client):
    r = client.post("/api/runs", headers=WS, files={"file": ("a.txt", b"hello")})
    assert r.status_code == 422
    from PIL import Image
    import io
    blank = io.BytesIO()
    Image.new("RGB", (600, 800), "white").save(blank, "PNG")
    assert invoice(client, pdf=blank.getvalue())["decision"] == "hold"


def test_scan_that_takes_too_long_ends_in_a_hold(client, monkeypatch):
    monkeypatch.setattr(reader, "OCR_SECONDS", 0.01)
    assert codes(sample(client, "scan"))[0] == "missing"


def test_credit_note_is_not_paid(client):
    run = invoice(client, "modern", "V001", "KP-9", "16-12-2026", "PO-4471", [("Corrugated box 5-ply 18x12x10", 100, 42.0)], 18, title="CREDIT NOTE")
    assert codes(run) == ["not_payable"]


def test_person_must_give_a_reason_and_payment_goes_to_the_account_on_file(client):
    run = sample(client, "bank")
    assert person(client, run, action="approve", note="").status_code == 422
    done = person(client, run, action="approve", note="Called them, account on file is right").json()
    assert done["decision"] == "approve" and done["payment"]["account_ending"] == VENDORS["V003"]["bank_account"][-4:]
    assert person(client, run, action="approve", note="second click").status_code == 409


def test_workspaces_are_separate(client):
    run = sample(client, "clean")
    other = {"X-Workspace": "u" * 20}
    assert client.get("/api/runs", headers=other).json() == []
    assert client.get(f"/api/runs/{run['id']}", headers=other).status_code == 404


def test_reset(client):
    sample(client, "clean")
    client.post("/api/reset", headers=WS)
    assert sample(client, "clean")["decision"] == "approve"


# The AI reader, with the network call replaced ---------------------------------------------------
def fake_ai(monkeypatch, **changes):
    answer = {"vendor_name": "Kaveri Packaging Pvt Ltd", "gstin": VENDORS["V001"]["gstin"], "invoice_no": "KP-2207",
              "invoice_date": "16-12-2026", "po_ref": "PO-4471", "subtotal": "95,400.00", "tax": "17,172.00", "total": "1,12,572.00",
              "tax_included_percent": None, "bank_account": "50200011234417", "ifsc": "HDFC0000123",
              "lines": [{"description": "Corrugated box 5-ply", "qty": "2,000", "unit_price": "42.00", "amount": "84,000.00"},
                        {"description": "BOPP packing tape", "qty": "300", "unit_price": "38.00", "amount": "11,400.00"}]} | changes

    class Reply:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(reader.httpx, "post", lambda *a, **k: Reply())


def test_ai_reader_result_goes_through_the_same_rules(client, monkeypatch):
    fake_ai(monkeypatch)
    assert sample(client, "clean")["decision"] == "approve"


def test_a_value_the_ai_made_up_is_caught(client, monkeypatch):
    fake_ai(monkeypatch, invoice_no="KP-9999")
    run = sample(client, "clean")
    assert run["decision"] == "hold" and "could not be found in the page text" in run["flags"][0]["why"]


def test_ai_failure_falls_back(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    def boom(*a, **k): raise reader.httpx.ConnectError("down")
    monkeypatch.setattr(reader.httpx, "post", boom)
    run = sample(client, "clean")
    assert run["decision"] == "approve" and run["trace"][1]["status"] == "note"


# Small pieces ---------------------------------------------------------------------------------
def test_helpers():
    assert rupees(paise("1,12,572.00")) == "₹1,12,572.00"
    assert store.number_key("SLS/2026/118") == store.number_key("SLS-2026-0118") != store.number_key("SLS-2026-119")
    assert gstin_is_valid(COMPANY["gstin"]) and not gstin_is_valid(COMPANY["gstin"][:-1] + "?")
    assert reader.parse_date("05/12/2026") == "2026-12-05" and reader.parse_date("31/02/2026") is None


def test_every_layout_survives_a_scan(client):
    for style, n in (("modern", 1), ("classic", 2), ("bold", 3)):
        run = invoice(client, pdf=scan(draw(style, "V001", f"KP-60{n}", "16-12-2026", "PO-4471", [("Corrugated box 5-ply 18x12x10", 100 + n, 42.0)], 18)))
        assert run["decision"] == "approve", (style, run["flags"], run["fields"])
