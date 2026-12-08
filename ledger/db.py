"""The ledger: every insider deal the Sweeper has found, as SQL tables the Analyst can query.

The source of truth is one JSON file per company sweep (data/sweeps/TICKER.json, plus any the
background worker added at runtime). build() turns them into a SQLite file. Rows are derived by
code from the calculator's output, never typed by a model, so a SQL answer is only as wrong as
the extraction it rests on.

Two connections, two permission levels:
  writer()     the build step and the background worker. Full access.
  read_only()  the Analyst. Opened with mode=ro, and an authorizer that allows SELECT on the
               public tables only: no writes, no PRAGMA, no ATTACH, and no reading `sweep_log`
               (who requested what, raw costs) or sqlite_master.
"""

import json
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
SWEEPS = ROOT / "data" / "sweeps"
DB_PATH = Path("/tmp/ledger.db")  # rebuilt at startup; Cloud Run's /tmp is in memory

# Gemini on Vertex, per 1M tokens (litellm's price table, checked 2026-12-08)
PRICES = {"vertex_ai/gemini-3.5-flash": (1.50, 9.00), "vertex_ai/gemini-3.5-flash-lite": (0.30, 2.50)}

SCHEMA = """
CREATE TABLE companies (
    ticker TEXT PRIMARY KEY,
    name TEXT,
    exchange TEXT,            -- 'NYSE' or 'Nasdaq': decides which independence test applies
    proxy_filed TEXT,         -- date of the DEF 14A the deals come from, YYYY-MM-DD
    proxy_url TEXT,
    tenk_url TEXT,
    verdict TEXT,             -- 'material' | 'public_not_material' | 'not_material' | 'none' (no deals disclosed) | 'incomplete' (research failed: unknown)
    deals_found INTEGER,
    swept_at TEXT
);
CREATE TABLE deals (
    deal_id INTEGER PRIMARY KEY,
    ticker TEXT REFERENCES companies(ticker),
    related_person TEXT,      -- as the filing describes them, e.g. 'son-in-law of director Jack Hartung'
    insider_role TEXT,        -- 'outside_director' | 'executive' | 'holder' | 'former'
    description TEXT,         -- short label, e.g. 'Purchases of networking chips from Broadcom'
    relationship TEXT,        -- 'transactional' | 'professional_services' | 'charitable_grant' | 'family_employment' | 'executive_compensation' | 'other'
    direction TEXT,           -- 'company_pays' | 'company_receives'
    amount_usd REAL,          -- NULL when the filing gives no dollar figure
    amount_is_lower_bound INTEGER, -- 1 when the filing only says 'in excess of $X' (amount_usd is then X)
    amount_note TEXT,         -- the filing's own words when it gives no figure or only a bound
    counterparty TEXT,        -- who receives the money when the company pays (as named in the filing)
    recipient_revenue_usd REAL,     -- annual revenue of whoever receives the money, when it is public
    pct_of_recipient_revenue REAL,  -- amount / recipient revenue, as a fraction (0.036 = 3.6%)
    sec_disclosure TEXT,      -- SEC Item 404(a): 'required' | 'not_required' | 'own_pay_excluded' | 'amount_not_disclosed'
    independence_test TEXT,   -- 'nyse_nasdaq_payments' | 'iss_professional_services' | 'family_employment' | 'own_pay' | 'former_insider' | 'none'
    independence_result TEXT, -- 'crosses' | 'under_line' | 'needs_private_data' | 'no_dollar_test'
    independence_line_usd REAL,     -- the line the amount was compared with
    other_exchange_result TEXT,     -- the same deal under the OTHER exchange's payment test: 'crosses' | 'under_line' | NULL
    why TEXT,                 -- the calculator's arithmetic, in words
    source_label TEXT,        -- e.g. 'META DEF 14A 2026 ¶203'
    source_url TEXT           -- link that opens the filing at the sentence
);
CREATE TABLE sweep_log (      -- internal: the Analyst may not read this table
    ticker TEXT,
    requested_by TEXT,
    seconds REAL,
    researchers INTEGER,
    tool_calls INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    error TEXT
);
"""

PUBLIC_TABLES = {"companies", "deals"}

RESULT_WORDS = {"crossed": "crosses", "not_crossed": "under_line", "cannot_determine": "needs_private_data",
                "not_applicable_to_amount": "no_dollar_test"}
SEC_WORDS = {"crossed": "required", "not_crossed": "not_required", "excluded": "own_pay_excluded",
             "cannot_determine": "amount_not_disclosed"}
TEST_NAMES = {"iss_transactional": "nyse_nasdaq_payments", "iss_professional_services": "iss_professional_services",
              "iss_family_of_officer": "family_employment", "iss_executive": "own_pay", "iss_current_only": "former_insider"}


def cost_usd(usage: dict) -> float:
    total = 0.0
    for model, u in usage.items():
        p_in, p_out = PRICES.get(model, (1.5, 9.0))
        total += u["input_tokens"] * p_in / 1e6 + u["output_tokens"] * p_out / 1e6
    return round(total, 4)


def _other_exchange(amount: float | None, revenue: float | None, exchange: str, test: str) -> str | None:
    """Would the same payment cross the other exchange's line? Only for the NYSE/Nasdaq payment test."""
    if test != "nyse_nasdaq_payments" or amount is None or not revenue:
        return None
    floor, pct = (200_000.0, 0.05) if exchange.upper() == "NYSE" else (1_000_000.0, 0.02)
    return "crosses" if amount > max(floor, pct * revenue) else "under_line"


def deal_row(a: dict, exchange: str) -> dict:
    sec = next((r for r in a["results"] if r["standard"] == "sec_item_404a"), {})
    ind = next((r for r in a["results"] if r["standard"] != "sec_item_404a"), None)
    test = TEST_NAMES.get(ind["standard"], ind["standard"]) if ind else "none"
    amount = a.get("amount_usd")
    lower_bound = amount is not None and amount > 1000 and (amount - 1) % 1000 == 0  # the 120001 convention
    if lower_bound:
        amount -= 1
    revenue = a.get("recipient_revenue_usd")
    return {
        "ticker": a["ticker"],
        "related_person": a.get("related_person"),
        "insider_role": a.get("insider_role"),
        "description": a.get("transaction"),
        "relationship": a.get("relationship"),
        "direction": a.get("direction"),
        "amount_usd": amount,
        "amount_is_lower_bound": int(lower_bound),
        "amount_note": a.get("amount_note"),
        "counterparty": a.get("recipient_label") if a.get("direction") == "company_pays" else None,
        "recipient_revenue_usd": revenue,
        "pct_of_recipient_revenue": round(amount / revenue, 6) if amount is not None and revenue else None,
        "sec_disclosure": SEC_WORDS.get(sec.get("status"), sec.get("status")),
        "independence_test": test,
        "independence_result": RESULT_WORDS.get(ind["status"], ind["status"]) if ind else "no_dollar_test",
        "independence_line_usd": ind.get("threshold_usd") if ind else None,
        "other_exchange_result": _other_exchange(amount, revenue, exchange, test),
        "why": (ind or sec).get("why"),
        "source_label": a.get("source_label"),
        "source_url": a.get("source_url"),
    }


def insert_sweep(con: sqlite3.Connection, sweep: dict, requested_by: str = "seed") -> None:
    """Replace one company's rows with a new sweep."""
    company = sweep.get("company") or {}
    ticker = sweep["ticker"]
    exchange = company.get("exchange", "Nasdaq")
    con.execute("DELETE FROM deals WHERE ticker = ?", (ticker,))
    con.execute("DELETE FROM companies WHERE ticker = ?", (ticker,))
    proxy, tenk = sweep["filings"].get("DEF 14A", {}), sweep["filings"].get("10-K", {})
    rows = [deal_row(a, exchange) for a in sweep["assessments"]]
    con.execute(
        "INSERT INTO companies VALUES (?,?,?,?,?,?,?,?,?)",
        (ticker, company.get("name"), exchange, proxy.get("filed"), proxy.get("url"), tenk.get("url"),
         sweep["verdict"], len(rows), sweep["swept_at"]))
    for r in rows:
        con.execute(f"INSERT INTO deals ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
    usage = sweep.get("usage", {})
    con.execute("INSERT INTO sweep_log VALUES (?,?,?,?,?,?,?,?,?)", (
        ticker, requested_by, sweep.get("seconds"), sweep.get("researchers"), sweep.get("tool_calls"),
        sum(u["input_tokens"] for u in usage.values()), sum(u["output_tokens"] for u in usage.values()),
        cost_usd(usage), sweep.get("error")))
    con.commit()


def build(extra_dirs: list[Path] = ()) -> int:
    """(Re)build the SQLite file from every sweep JSON. Returns the number of companies."""
    DB_PATH.unlink(missing_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    n = 0
    files = {}
    for d in (SWEEPS, *extra_dirs):  # later directories win: a runtime re-sweep replaces the seed
        for f in sorted(Path(d).glob("*.json")):
            files[f.stem] = f
    for f in files.values():
        sweep = json.loads(f.read_text())
        insert_sweep(con, sweep, sweep.get("requested_by", "seed"))
        n += 1
    con.close()
    return n


def writer() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH)


# --- The Analyst's connection: read-only, public tables only -----------------------------------------

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def _authorizer(action, arg1, arg2, db_name, trigger):
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_READ and arg1 not in PUBLIC_TABLES:
        return sqlite3.SQLITE_DENY  # sweep_log, sqlite_master: not the Analyst's to read
    if action == sqlite3.SQLITE_FUNCTION and arg2 in ("load_extension", "readfile", "writefile"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def read_only(timeout_s: float = 5.0) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    con.set_authorizer(_authorizer)
    deadline = time.monotonic() + timeout_s
    con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)  # abort runaway queries
    return con


MAX_ROWS = 200


def query(sql: str, timeout_s: float = 5.0) -> dict:
    """Run one SELECT for the Analyst. Returns {columns, rows, truncated} or {error}."""
    con = read_only(timeout_s)
    try:
        cur = con.execute(sql)
        columns = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(MAX_ROWS + 1)
        return {"columns": columns, "rows": [list(r) for r in rows[:MAX_ROWS]], "truncated": len(rows) > MAX_ROWS}
    except sqlite3.DatabaseError as e:
        msg = str(e)
        if "not authorized" in msg or "prohibited" in msg:
            msg += " (the Analyst may only SELECT from the companies and deals tables)"
        if "interrupted" in msg:
            msg = f"query took longer than {timeout_s:.0f} s and was stopped"
        return {"error": msg}
    finally:
        con.close()


def schema_text() -> str:
    """The public part of SCHEMA, with its comments, for the Analyst's instructions."""
    return SCHEMA.split("CREATE TABLE sweep_log")[0].strip()


def stats() -> dict:
    con = sqlite3.connect(DB_PATH)
    try:
        companies = con.execute("SELECT COUNT(*), MIN(proxy_filed), MAX(proxy_filed) FROM companies").fetchone()
        deals = con.execute("SELECT COUNT(*) FROM deals").fetchone()[0]
        return {"companies": companies[0], "deals": deals, "proxies_from": companies[1], "proxies_to": companies[2]}
    finally:
        con.close()
