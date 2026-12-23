"""HTTP layer. The browser asks for one stage at a time, so what the screen shows is the real progress."""
import io
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import engine, store
from .reader import UnreadableFile, page_image, parse_date, to_pdf
from .refdata import COMPANY, ORDERS, POLICY, VENDORS, paise

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 5 * 1024 * 1024
MAX_RUNS = 100
SAMPLES = json.loads((ROOT / "samples" / "samples.json").read_text(encoding="utf-8"))


@asynccontextmanager
async def lifespan(_):
    store.init()
    yield


app = FastAPI(title="Invoice Desk", lifespan=lifespan)


def workspace(x_workspace: str = Header()):
    if not re.fullmatch(r"[A-Za-z0-9]{16,40}", x_workspace):
        raise HTTPException(400, "Bad workspace id")
    store.ensure_workspace(x_workspace)
    return x_workspace


def load(run_id, ws):
    with store.db() as con:
        row = con.execute("SELECT * FROM runs WHERE id=? AND ws=?", (run_id, ws)).fetchone()
    if not row:
        raise HTTPException(404, "That run does not exist. The demo data may have been reset.")
    run = dict(row)
    run["ctx"] = json.loads(run["ctx"])
    return run


def save(run, **columns):
    ctx = run["ctx"]
    columns |= {"ctx": json.dumps(ctx), "decision": ctx.get("decision")}
    sets = ", ".join(f"{c}=?" for c in columns)
    with store.db() as con:
        con.execute(f"UPDATE runs SET {sets} WHERE id=?", (*columns.values(), run["id"]))


def view(run):
    ctx = run["ctx"]
    return {
        "id": run["id"], "seq": run["seq"], "created": run["created"], "file_name": run["file_name"],
        "stage": run["stage"], "stages": [name for name, _ in engine.STAGES], "trace": ctx["trace"],
        "decision": ctx.get("decision"), "reason": ctx.get("reason"), "flags": ctx["flags"],
        "fields": ctx.get("fields"), "boxes": ctx.get("boxes", {}), "payment": ctx.get("payment"),
        "vendor": VENDORS[ctx["vendor_id"]]["name"] if ctx.get("vendor_id") else None,
        "po_no": ctx.get("po_no"), "po_suggested": ctx.get("po_suggested"), "people": ctx["people"],
        "can_approve": ctx.get("decision") == "hold" and engine.can_approve(ctx),
    }


def create(ws, name, data):
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "The file is larger than 5 MB.")
    try:
        pdf = to_pdf(data)
    except UnreadableFile as e:
        raise HTTPException(422, str(e))
    run_id = secrets.token_urlsafe(12)
    with store.db() as con:
        seq = con.execute("SELECT COALESCE(MAX(seq),0)+1 FROM runs WHERE ws=?", (ws,)).fetchone()[0]
        if seq > MAX_RUNS:
            raise HTTPException(429, "This demo is limited to 100 runs. Reset the demo data to start again.")
        con.execute("INSERT INTO runs (id, ws, seq, created, file_name, pdf, ctx) VALUES (?,?,?,?,?,?,?)",
                    (run_id, ws, seq, time.time(), name[:120], pdf, json.dumps(engine.new_context(ws))))
    return view(load(run_id, ws))


@app.post("/api/runs")
def upload(file: UploadFile, ws: str = Depends(workspace)):
    return create(ws, file.filename or "invoice", file.file.read(MAX_BYTES + 1))


@app.post("/api/samples/{key}")
def run_sample(key: str, ws: str = Depends(workspace)):
    sample = next((s for s in SAMPLES if s["key"] == key), None)
    if not sample:
        raise HTTPException(404, "No such sample")
    return create(ws, sample["file"], (ROOT / "samples" / sample["file"]).read_bytes())


@app.post("/api/runs/{run_id}/next")
def next_stage(run_id: str, ws: str = Depends(workspace)):
    with store.db() as con:  # claim the run, so a double click cannot run a stage twice
        claimed = con.execute("UPDATE runs SET busy=1 WHERE id=? AND ws=? AND busy=0", (run_id, ws)).rowcount
    if not claimed:
        load(run_id, ws)
        raise HTTPException(409, "This run is already working on a stage.")
    try:
        run = load(run_id, ws)
        ctx, stage = run["ctx"], run["stage"]
        if stage < len(engine.STAGES):
            started = time.perf_counter()
            name, work = engine.STAGES[stage]
            outcome = work(ctx, run)
            ctx["trace"].append({"stage": stage, "name": name, "ms": round((time.perf_counter() - started) * 1000), **outcome})
            # A certain duplicate ends the checks early: the remaining answers cannot change the outcome.
            run["stage"] = len(engine.STAGES) - 1 if outcome["status"] == "stop" and stage < len(engine.STAGES) - 1 else stage + 1
            save(run, stage=run["stage"])
        return view(run)
    finally:
        with store.db() as con:
            con.execute("UPDATE runs SET busy=0 WHERE id=?", (run_id,))


class PersonAction(BaseModel):
    action: str = Field(pattern="^(approve|reject|recheck)$")
    who: str = Field(min_length=2, max_length=60)
    note: str = Field(default="", max_length=400)
    fields: dict[str, str] = {}


@app.post("/api/runs/{run_id}/person")
def person(run_id: str, body: PersonAction, ws: str = Depends(workspace)):
    with store.DECIDE_LOCK:
        run = load(run_id, ws)
        ctx = run["ctx"]
        if ctx.get("decision") != "hold":
            raise HTTPException(409, "Only an invoice on hold can be changed.")
        if body.action != "recheck" and len(body.note.strip()) < 5:
            raise HTTPException(422, "Write a short reason. It is kept with the invoice.")
        entry = {"action": body.action, "who": body.who.strip(), "note": body.note.strip(), "at": time.time(),
                 "about": [x["title"] for x in ctx["flags"]]}
        if body.action == "approve":
            if not engine.can_approve(ctx):
                raise HTTPException(422, "Vendor, invoice number, date and amounts must be known before anyone can approve this.")
            if not engine.approve_by_person(ctx, run):
                raise HTTPException(409, "The same invoice has been approved since this one was put on hold.")
            ctx["reason"] = f"Approved by {entry['who']}: {entry['note']}"
        elif body.action == "reject":
            ctx["decision"], ctx["reason"] = "reject", f"Rejected by {entry['who']}: {entry['note']}"
        else:
            entry["changed"] = apply_corrections(ctx, body.fields)
            ctx["trace"] = ctx["trace"][:engine.RECHECK_FROM]
            ctx["flags"] = []
            for key in ("decision", "reason", "vendor_id", "po_no", "po_suggested"):
                ctx.pop(key, None)
            run["stage"] = engine.RECHECK_FROM
        ctx["people"].append(entry)
        save(run, stage=run["stage"])
        return view(run)


def apply_corrections(ctx, changes):
    fields, changed = ctx["fields"], []
    for key, text in changes.items():
        text = text.strip()
        if key in ("taxable", "tax", "total"):
            value = paise(text)
        elif key == "invoice_date":
            value = parse_date(text)
        elif key in ("invoice_no", "po_ref"):
            value = text[:40]
        else:
            raise HTTPException(422, f"{key} cannot be changed here.")
        if text and value is None:
            raise HTTPException(422, f"\"{text}\" could not be understood. Use a date like 2026-12-18, or an amount like 38000.00.")
        if not text or value == fields[key]:
            continue
        changed.append({"field": key, "from": fields[key], "to": value})
        fields[key] = value
        ctx["unconfirmed"] = [k for k in ctx["unconfirmed"] if k != key]
        if key == "po_ref":
            ctx["po_confirmed"] = True
        if key in ("taxable", "tax"):
            fields["tax_included"] = False
    if not changed:
        raise HTTPException(422, "Change at least one value first.")
    return changed


@app.get("/api/runs")
def history(ws: str = Depends(workspace)):
    with store.db() as con:
        rows = con.execute("SELECT id, ws, seq, created, file_name, stage, ctx FROM runs WHERE ws=? ORDER BY seq DESC", (ws,)).fetchall()
    out = []
    for row in rows:
        ctx = json.loads(row["ctx"])
        f = ctx.get("fields") or {}
        out.append({"id": row["id"], "seq": row["seq"], "created": row["created"], "file_name": row["file_name"],
                    "decision": ctx.get("decision"), "reason": ctx.get("reason"),
                    "vendor": VENDORS[ctx["vendor_id"]]["name"] if ctx.get("vendor_id") else f.get("vendor_name"),
                    "invoice_no": f.get("invoice_no"), "total": f.get("total"), "po_no": ctx.get("po_no"),
                    "titles": [x["title"] for x in ctx["flags"]], "owners": sorted({x["owner"] for x in ctx["flags"]}),
                    "by_person": bool(ctx["people"]), "ms": sum(t["ms"] for t in ctx["trace"])})
    return out


@app.get("/api/runs/{run_id}")
def one_run(run_id: str, ws: str = Depends(workspace)):
    return view(load(run_id, ws))


@app.get("/api/runs/{run_id}/page/{number}")
def page(run_id: str, number: int):
    """Images cannot send a header. The run id is long and random, so it works as the key here."""
    with store.db() as con:
        row = con.execute("SELECT pdf FROM runs WHERE id=?", (run_id,)).fetchone()
    img = page_image(row["pdf"], number) if row else None
    if img is None:
        raise HTTPException(404)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return Response(out.getvalue(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/reset")
def reset(ws: str = Depends(workspace)):
    store.reset_workspace(ws)
    return {"ok": True}


@app.get("/api/reference")
def reference(ws: str = Depends(workspace)):
    orders = []
    for po in ORDERS.values():
        used = sum(p["taxable"] for p in store.ledger(ws, po_no=po["po_no"]))
        orders.append({**po, "vendor": VENDORS[po["vendor_id"]]["name"], "used": used, "left": po["amount"] - used})
    vendors = [{k: v[k] for k in ("vendor_id", "name", "gstin", "terms_days", "status", "phone")}
               | {"account": v["bank_account"][-4:]} for v in VENDORS.values()]
    ledger = [{**p, "vendor": VENDORS[p["vendor_id"]]["name"]} for p in store.ledger(ws)]
    return {"company": COMPANY["name"], "policy": POLICY, "orders": orders, "vendors": vendors, "ledger": ledger,
            "samples": SAMPLES, "today": date.today().isoformat(),
            "reader": "AI reader" if os.environ.get("GEMINI_API_KEY") else "Built-in reader"}


@app.get("/api/samples/{key}/file")
def sample_file(key: str):
    sample = next((s for s in SAMPLES if s["key"] == key), None)
    if not sample:
        raise HTTPException(404)
    return FileResponse(ROOT / "samples" / sample["file"], filename=sample["file"])


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
