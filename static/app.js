// Plain JavaScript, no framework. The server decides everything; this file only shows it.
const main = document.getElementById("main");
const LABELS = { approve: "Approved", hold: "On hold", reject: "Rejected" };
const FIELD_LABELS = {
  invoice_no: "Invoice number", invoice_date: "Invoice date", po_ref: "PO number",
  taxable: "Amount before tax", tax: "Tax", total: "Total",
};
let reference, stepMode = false, view = 0; // `view` changes on every navigation, so an old run stops drawing

let ws = localStorage.getItem("workspace");
if (!ws) {
  ws = [...crypto.getRandomValues(new Uint8Array(12))].map((b) => b.toString(16).padStart(2, "0")).join("");
  localStorage.setItem("workspace", ws);
}

async function api(path, body) {
  const options = { headers: { "X-Workspace": ws } };
  if (body !== undefined) {
    options.method = "POST";
    if (body instanceof FormData) options.body = body;
    else { options.body = JSON.stringify(body); options.headers["Content-Type"] = "application/json"; }
  }
  const reply = await fetch("api/" + path, options);
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Something went wrong. Try again.");
  return data;
}

// h("p", {class: "soft"}, "text") builds an element. Text is always inserted as text, never as HTML.
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, "");
    else if (value !== false && value != null) el.setAttribute(key, value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

const money = (paise) => paise == null ? "–" : "₹" + (paise / 100).toLocaleString("en-IN", { minimumFractionDigits: 2 });
const day = (iso) => new Date(iso + "T00:00").toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
const when = (seconds) => new Date(seconds * 1000).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });

function toast(text) {
  const el = document.getElementById("toast");
  el.textContent = text; el.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => { el.hidden = true; }, 5000);
}
const guard = (work) => async (event) => {
  const button = event?.currentTarget instanceof HTMLButtonElement ? event.currentTarget : null;
  if (button) button.disabled = true;
  try { await work(event); } catch (e) { toast(e.message); } finally { if (button) button.disabled = false; }
};

// Start ------------------------------------------------------------------------------------------
function startPage() {
  const input = h("input", { type: "file", accept: ".pdf,.jpg,.jpeg,.png", hidden: true, onchange: () => send(input.files[0]) });
  const send = guard(async (file) => {
    if (!file) return;
    const form = new FormData(); form.append("file", file);
    open(await api("runs", form));
  });
  const drop = h("div", {
    class: "card drop", role: "button", tabindex: 0,
    onclick: () => input.click(),
    onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } },
    ondragover: (e) => { e.preventDefault(); drop.classList.add("over"); },
    ondragleave: () => drop.classList.remove("over"),
    ondrop: (e) => { e.preventDefault(); drop.classList.remove("over"); send(e.dataTransfer.files[0]); },
  }, h("b", {}, "Drop an invoice here, or choose a file"), h("span", { class: "soft" }, "PDF, JPG or PNG, up to 5 MB and 5 pages"));
  const step = h("input", { type: "checkbox", checked: stepMode, onchange: () => { stepMode = step.checked; } });

  main.replaceChildren(
    h("h1", {}, "Should this invoice be paid?"),
    h("p", { class: "soft" }, `Reads a vendor invoice, checks it against ${reference.company}'s records, and approves it, rejects it, or tells the right person what to settle.`),
    h("div", { class: "start" },
      h("div", {}, drop, input,
        h("label", { class: "toggle" }, step, "Pause after every step"),
        h("p", { class: "soft small", style: "margin-top:12px" }, `Reading with: ${reference.reader}. The decision always comes from fixed rules. Please use made-up invoices, not real ones.`)),
      h("div", {}, h("h2", {}, "Or try a sample"),
        h("ul", { class: "card samples" }, reference.samples.map((s) => h("li", {},
          h("div", {}, h("b", {}, s.title), h("span", { class: "soft small" }, s.hint, " "),
            h("a", { class: "small", href: `api/samples/${s.key}/file`, download: s.file }, "Download")),
          h("button", { onclick: guard(async () => open(await api("samples/" + s.key, {}))) , "aria-label": "Check: " + s.title }, "Check")))))));
}

const open = (run) => { opened = run; location.hash = "#/run/" + run.id; };
let opened = null;

// One run ----------------------------------------------------------------------------------------
async function runPage(id) {
  const mine = view;
  let run = opened?.id === id ? opened : await api("runs/" + id);
  opened = null;
  const waitForClick = stepMode;

  const sheet = h("div", { class: "sheet" }, h("img", { src: `api/runs/${id}/page/0`, alt: "The invoice being checked" }));
  const side = h("div", {});
  main.replaceChildren(h("a", { href: "#/" }, "Check another invoice"),
    h("div", { class: "run" }, h("div", { class: "card paper" }, sheet), side));

  const highlight = (keys) => {
    sheet.querySelectorAll(".mark").forEach((m) => m.remove());
    for (const key of keys) {
      const box = run.boxes[key];
      if (!box || box[0] !== 0) continue;
      const [, x0, y0, x1, y1] = box.map((v) => v * 100);
      sheet.append(h("div", { class: "mark", style: `left:${x0 - .5}%;top:${y0 - .4}%;width:${x1 - x0 + 1}%;height:${y1 - y0 + .8}%` }));
    }
  };

  const draw = (busy) => {
    if (mine !== view) return;
    side.replaceChildren(verdict(run, busy, waitForClick && !busy ? advance : null), ...issues(run, update), stageList(run, busy, highlight), ...people(run));
    const cause = run.decision && run.trace.find((t) => ["flag", "stop"].includes(t.status));
    highlight((cause || run.trace.at(-1))?.shows ?? []);
  };
  const update = (next) => { run = next; view === mine && (done() ? (draw(false), badge()) : play()); };
  const done = () => run.stage >= run.stages.length;
  const advance = guard(async () => {
    draw(true);
    try { run = await api(`runs/${id}/next`, {}); } finally { draw(false); }
    if (done()) badge();
  });
  const play = async () => {
    if (waitForClick) return draw(false);
    while (!done() && mine === view) {
      draw(true);
      run = await api(`runs/${id}/next`, {});
    }
    draw(false); badge();
  };
  try { await play(); } catch (e) { draw(false); toast(e.message); }
}

function verdict(run, busy, advance) {
  if (!run.decision) {
    const next = run.stages[run.stage];
    return h("div", { class: "card verdict working" }, h("h1", {}, busy ? next + "…" : "Next: " + next),
      h("p", { class: "soft" }, `Step ${run.stage + 1} of ${run.stages.length}`),
      advance && h("div", { class: "actions" }, h("button", { class: "main", onclick: advance }, "Run this step")));
  }
  const p = run.payment;
  const title = { approve: "Approved for payment", hold: "On hold", reject: "Rejected" }[run.decision];
  return h("div", { class: "card verdict " + run.decision }, h("h1", {}, title),
    h("p", {}, run.decision === "hold"
      ? `${run.flags.length === 1 ? "One thing needs" : run.flags.length + " things need"} a person before this can be paid.` : run.reason),
    p && h("div", { class: "pay" },
      h("div", {}, h("span", {}, "Pay"), h("b", {}, money(p.amount))),
      h("div", {}, h("span", {}, "Due"), h("b", {}, day(p.due))),
      h("div", {}, h("span", {}, "To"), h("b", {}, `${p.payee}, account ending ${p.account_ending}`))));
}

function stageList(run, busy, highlight) {
  const seen = new Map(run.trace.map((t) => [t.stage, t]));
  return h("ol", { class: "card stages", "aria-label": "Steps" }, run.stages.map((name, i) => {
    const t = seen.get(i);
    if (!t) {
      const working = busy && i === run.stage;
      const skipped = run.decision && i < run.stage;
      return h("li", { class: "todo" }, h("span", { class: "icon" + (working ? " busy" : "") }, working ? "" : String(i + 1)),
        h("span", {}, name, skipped && h("span", { class: "head" }, "Not needed, the answer was already certain")));
    }
    const icon = { pass: "✓", note: "✓", flag: "!", stop: "✕", skip: "–" }[t.status];
    const isLast = t === run.trace.at(-1);
    return h("li", { class: { flag: "flagged", stop: "stopped" }[t.status] },
      h("details", { open: isLast && !run.decision || t.status === "flag" && i < run.stages.length - 1 || t.status === "stop" && i < run.stages.length - 1 },
        h("summary", { onclick: () => highlight(t.shows) },
          h("span", { class: "icon " + (t.status === "note" ? "pass" : t.status) }, icon),
          h("span", {}, h("b", {}, name), h("span", { class: "head" }, t.headline)),
          h("span", { class: "soft small" }, t.ms < 1 ? "under 1 ms" : t.ms < 1000 ? t.ms + " ms" : (t.ms / 1000).toFixed(1) + " s")),
        h("dl", { class: "facts" }, t.facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]))));
  }));
}

function issues(run, update) {
  if (run.decision !== "hold" && run.decision !== "reject" || !run.flags.length) return [];
  const cards = run.flags.map((f) => h("div", { class: "card issue" },
    h("h2", {}, f.title), h("p", {}, f.why),
    h("p", { class: "ask" }, h("b", {}, f.owner + ": "), f.ask),
    f.message && h("div", { class: "draft" },
      h("header", {}, h("b", {}, `Draft message to ${f.to}`), h("button", {
        onclick: guard(async () => { await navigator.clipboard.writeText(f.message); toast("Message copied. Nothing has been sent."); }),
      }, "Copy")), f.message)));
  if (run.decision !== "hold") return cards;

  const needs = [...new Set(run.flags.flatMap((f) => f.needs))];
  const who = h("input", { value: localStorage.getItem("who") ?? "", maxlength: 60, autocomplete: "name" });
  const note = h("input", { maxlength: 400 });
  const inputs = Object.fromEntries(needs.map((k) => {
    const now = k === "po_ref" ? run.po_suggested ?? run.fields.po_ref : run.fields[k];
    return [k, h("input", { value: now == null ? "" : typeof now === "number" ? (now / 100).toFixed(2) : now })];
  }));
  const act = (action) => guard(async () => {
    if (who.value.trim().length < 2) throw new Error("Enter your name first. It is kept with the decision.");
    localStorage.setItem("who", who.value.trim());
    const fields = action === "recheck" ? Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value])) : {};
    update(await api(`runs/${run.id}/person`, { action, who: who.value, note: note.value, fields }));
  });
  cards.push(h("div", { class: "card issue" }, h("h2", {}, "Settle it"),
    h("div", { class: "fields" }, h("label", {}, "Your name", who), h("label", {}, "Reason, for approving or rejecting", note),
      needs.map((k) => h("label", {}, FIELD_LABELS[k], inputs[k]))),
    h("div", { class: "actions" },
      needs.length > 0 && h("button", { class: "main", onclick: act("recheck") }, run.po_suggested ? `Confirm the PO and check again` : "Save and check again"),
      run.can_approve && h("button", { onclick: act("approve") }, "Approve anyway"),
      h("button", { class: "danger", onclick: act("reject") }, "Reject")),
    run.can_approve && h("p", { class: "soft small", style: "margin-top:10px" }, "Payment always goes to the account on file, never to one printed on an invoice.")));
  return cards;
}

function people(run) {
  if (!run.people.length) return [];
  const verb = { approve: "approved it", reject: "rejected it", recheck: "corrected it" };
  const text = (v) => typeof v === "number" ? money(v) : v ?? "blank";
  return [h("div", { class: "card issue", style: "margin-top:16px" }, h("h2", {}, "What people did"),
    run.people.map((p) => h("p", {}, h("b", {}, p.who), ` ${verb[p.action]}, ${when(p.at)}. `, p.note,
      (p.changed ?? []).map((c) => ` ${FIELD_LABELS[c.field]}: ${text(c.from)} changed to ${text(c.to)}.`))))];
}

// History ----------------------------------------------------------------------------------------
async function historyPage(filter = "all") {
  const mine = view, runs = await api("runs");
  if (mine !== view) return;
  const count = (d) => runs.filter((r) => r.decision === d).length;
  const finished = runs.filter((r) => r.decision);
  const alone = finished.filter((r) => !r.by_person && r.decision !== "hold").length;
  const paid = runs.filter((r) => r.decision === "approve").reduce((sum, r) => sum + r.total, 0);
  const shown = runs.filter((r) => filter === "all" || r.decision === filter);
  main.replaceChildren(h("h1", {}, "History"),
    h("div", { class: "card tiles" },
      h("div", {}, h("span", { class: "soft" }, "Invoices checked"), h("b", {}, String(finished.length))),
      h("div", {}, h("span", { class: "soft" }, "Settled without a person"), h("b", {}, finished.length ? `${alone} of ${finished.length}` : "–")),
      h("div", {}, h("span", { class: "soft" }, "Waiting for a person"), h("b", {}, String(count("hold")))),
      h("div", {}, h("span", { class: "soft" }, "Approved for payment"), h("b", {}, money(paid)))),
    h("div", { class: "filters" }, [["all", "All"], ["hold", "On hold"], ["approve", "Approved"], ["reject", "Rejected"]].map(([key, label]) =>
      h("button", { "aria-pressed": String(key === filter), onclick: () => historyPage(key) }, `${label} ${key === "all" ? runs.length : count(key)}`))),
    shown.length ? h("div", { class: "card scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Invoice", "Vendor", "Decision", "Why, and who it waits for"].map((t) => h("th", {}, t)), h("th", { class: "num" }, "Total"), h("th", { class: "num" }, "Checked"))),
      h("tbody", {}, shown.map((r) => h("tr", {},
        h("td", {}, h("a", { href: "#/run/" + r.id }, r.invoice_no ?? r.file_name), h("div", { class: "soft small" }, `Run ${r.seq}`)),
        h("td", {}, r.vendor ?? "–"),
        h("td", {}, h("span", { class: "tag " + (r.decision ?? "") }, LABELS[r.decision] ?? "Not finished")),
        h("td", {}, r.decision === "approve" || r.by_person && r.decision === "reject" ? r.reason : r.titles.join(". ") || "–",
          r.decision === "hold" && h("div", { class: "soft small" }, "Waiting for " + r.owners.join(" and "))),
        h("td", { class: "num" }, money(r.total)),
        h("td", { class: "num" }, when(r.created))))))) :
      h("div", { class: "card empty" }, h("p", { class: "soft" }, runs.length ? "Nothing here." : "No invoices checked yet."), h("p", {}, h("a", { href: "#/" }, "Check an invoice"))));
}

// Rules and records ------------------------------------------------------------------------------
async function rulesPage() {
  const mine = view; reference = await api("reference");
  if (mine !== view) return;
  const p = reference.policy;
  const table = (heads, rows) => h("div", { class: "card scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, heads.map((t) => h("th", { class: t[0] === "#" && "num" }, t.replace("#", ""))))),
    h("tbody", {}, rows.map((row) => h("tr", {}, row.map((c, i) => h("td", { class: heads[i][0] === "#" && "num" }, c)))))));
  main.replaceChildren(h("h1", {}, "Rules and records"),
    h("p", { class: "soft" }, "Everything an invoice is checked against. All companies and numbers are made up."),
    h("section", { class: "block" }, h("h2", {}, "How a decision is made"), h("ul", { class: "card ruleset" }, [
      "Approve only if every check passes.",
      "Reject only a certain duplicate: same vendor, same number once punctuation and leading zeros are ignored, and same total.",
      "Hold everything else, and say who has to settle it.",
      `An invoice may go over what is left on its PO by ${p.po_tolerance_percent}% or ₹${p.po_tolerance_max_rupees.toLocaleString("en-IN")}, whichever is lower.`,
      `A unit price may be up to ${p.unit_price_tolerance_percent}% above the PO.`,
      "A missing PO number can be suggested, but only a person can confirm it.",
      "Payment always goes to the bank account on file.",
    ].map((t) => h("li", {}, t)))),
    h("section", { class: "block" }, h("h2", {}, "Purchase orders, before tax"),
      table(["PO", "Vendor", "Items", "Buyer", "Status", "#Value", "#Left"], reference.orders.map((o) =>
        [o.po_no, o.vendor, o.lines.map((l) => `${l.qty.toLocaleString("en-IN")} × ${l.item} at ${money(l.unit_price)}`).join("; "), o.buyer, o.status, money(o.amount), money(o.left)]))),
    h("section", { class: "block" }, h("h2", {}, "Approved vendors"),
      table(["Vendor", "GSTIN", "Account ending", "Phone on file", "Payment terms", "Status"], reference.vendors.map((v) =>
        [v.name, v.gstin, v.account, v.phone, v.terms_days + " days", v.status]))),
    h("section", { class: "block" }, h("h2", {}, "Invoices already approved"),
      table(["Invoice", "Vendor", "Date", "PO", "#Before tax", "#Total"], reference.ledger.map((l) =>
        [l.invoice_no, l.vendor, day(l.invoice_date), l.po_no ?? "–", money(l.taxable), money(l.total)]))));
}

// Navigation -------------------------------------------------------------------------------------
async function badge() {
  const waiting = (await api("runs")).filter((r) => r.decision === "hold").length;
  const el = document.getElementById("waiting"); el.textContent = waiting; el.hidden = !waiting;
}

const route = guard(async () => {
  view += 1;
  const [, page, id] = location.hash.split("/");
  const tab = page === "history" ? "history" : page === "rules" ? "rules" : "run";
  document.querySelectorAll("[data-tab]").forEach((a) => a.dataset.tab === tab ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
  window.scrollTo(0, 0);
  if (page === "run" && id) await runPage(id);
  else if (tab === "history") await historyPage();
  else if (tab === "rules") await rulesPage();
  else startPage();
});

document.getElementById("reset").addEventListener("click", guard(async () => {
  await api("reset", {}); await badge();
  toast("Demo data is back to the start. Your runs were cleared.");
  location.hash === "#/" ? route() : location.hash = "#/";
}));
window.addEventListener("hashchange", route);
try { reference = await api("reference"); await badge(); route(); }
catch (e) { main.replaceChildren(h("div", { class: "card empty" }, "The server did not answer. Wait a minute and reload the page.")); }
