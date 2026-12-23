"""SQLite storage. Every browser gets its own workspace, so visitors never see each other's runs."""
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .refdata import PAST_INVOICES

DB_PATH = Path(os.environ.get("DATA_DIR", "/tmp/invoice-desk")) / "desk.db"
DECIDE_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (id TEXT PRIMARY KEY, created REAL);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, ws TEXT, seq INTEGER, created REAL, file_name TEXT, pdf BLOB,
  stage INTEGER DEFAULT 0, busy INTEGER DEFAULT 0, decision TEXT, ctx TEXT);
CREATE INDEX IF NOT EXISTS runs_ws ON runs(ws, seq);
CREATE TABLE IF NOT EXISTS ledger (
  ws TEXT, vendor_id TEXT, invoice_no TEXT, number_key TEXT, invoice_date TEXT,
  po_no TEXT, taxable INTEGER, total INTEGER, run_id TEXT);
CREATE INDEX IF NOT EXISTS ledger_ws ON ledger(ws, vendor_id);
"""


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.executescript(SCHEMA)
        con.execute("UPDATE runs SET busy=0")


def number_key(invoice_no):
    """'SLS/2026/118' and 'SLS-2026-0118' are the same invoice number typed two ways."""
    parts = re.findall(r"[A-Z]+|\d+", (invoice_no or "").upper())
    return "-".join(p.lstrip("0") or "0" if p.isdigit() else p for p in parts)


def ensure_workspace(ws):
    with db() as con:
        added = con.execute("INSERT OR IGNORE INTO workspaces VALUES (?,?)", (ws, time.time())).rowcount
        if added:
            for p in PAST_INVOICES:
                con.execute("INSERT INTO ledger VALUES (?,?,?,?,?,?,?,?,NULL)", (
                    ws, p["vendor_id"], p["invoice_no"], number_key(p["invoice_no"]),
                    p["invoice_date"], p["po_no"], p["taxable"], p["total"]))


def reset_workspace(ws):
    with db() as con:
        for table, col in (("runs", "ws"), ("ledger", "ws"), ("workspaces", "id")):
            con.execute(f"DELETE FROM {table} WHERE {col}=?", (ws,))
    ensure_workspace(ws)


def ledger(ws, vendor_id=None, po_no=None):
    sql, args = "SELECT * FROM ledger WHERE ws=?", [ws]
    if vendor_id:
        sql, args = sql + " AND vendor_id=?", args + [vendor_id]
    if po_no:
        sql, args = sql + " AND po_no=?", args + [po_no]
    with db() as con:
        return [dict(r) for r in con.execute(sql + " ORDER BY invoice_date", args)]


def open_runs(ws, exclude):
    """Runs waiting on a person. An invoice already on hold is still a duplicate if it arrives again."""
    with db() as con:
        rows = con.execute("SELECT id, seq, ctx FROM runs WHERE ws=? AND decision='hold' AND id<>?", (ws, exclude))
        return [{"id": r["id"], "seq": r["seq"], **json.loads(r["ctx"])} for r in rows]


def add_to_ledger(ws, run_id, vendor_id, f, po_no):
    with db() as con:
        con.execute("INSERT INTO ledger VALUES (?,?,?,?,?,?,?,?,?)", (
            ws, vendor_id, f["invoice_no"], number_key(f["invoice_no"]), f["invoice_date"],
            po_no, f["taxable"], f["total"], run_id))
