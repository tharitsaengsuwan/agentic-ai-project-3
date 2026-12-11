"""The Analyst: answers questions across every swept company by writing SQL against the ledger.

Tools:
  find_entities   named entity matching: 'Google', 'Musk', 'Broadcom' -> the exact tickers and the
                  values in the ledger to filter on, before any SQL is written.
  run_sql         one SELECT, on a read-only connection that can see the public tables only.
  draw_chart      runs a SELECT and turns its rows into a Vega-Lite chart the page draws.
  propose_sweep   for a company not in the ledger: asks the USER to approve a background sweep
                  (it costs money and takes about a minute). The Analyst can't start one itself.

Its instructions are built per turn (dynamic instructions): the schema, the live row counts, the
companies swept so far and the background queue, so it knows what it can and can't answer.
"""

import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from agents import Agent, ModelSettings, RunContextWrapper, function_tool
from agents.extensions.models.litellm_model import LitellmModel

from ledger import db
from radar import edgar

MODEL = LitellmModel(model="vertex_ai/gemini-3.5-flash", api_key="unused")
# The GCP project Vertex bills to: VERTEXAI_PROJECT if set, else the credentials' default project.
SETTINGS = ModelSettings(extra_args={"vertex_location": "global", **({"vertex_project": os.environ["VERTEXAI_PROJECT"]} if os.environ.get("VERTEXAI_PROJECT") else {}), "timeout": 60, "num_retries": 2})
ROWS_TO_MODEL = 40  # the model sees this many rows; the page shows up to db.MAX_ROWS


@dataclass
class Turn:
    """One question's state. The page renders queries, charts and proposals from it."""

    inbox: object  # ledger.inbox.Inbox
    queries: list[dict] = field(default_factory=list)  # {sql, columns, rows, truncated} or {sql, error}
    charts: list[dict] = field(default_factory=list)  # Vega-Lite specs
    proposals: list[dict] = field(default_factory=list)  # {ticker, name, reason}
    entities: list[dict] = field(default_factory=list)


# --- Named entity matching ----------------------------------------------------------------------------

# Brand names that aren't the legal name. Only certain ones.
ALIASES = {"google": "GOOGL", "alphabet": "GOOGL", "facebook": "META", "instagram": "META", "berkshire": "BRK-B",
           "j&j": "JNJ", "jnj": "JNJ", "coke": "KO", "p&g": "PG", "jpmorgan": "JPM", "chase": "JPM", "exxon": "XOM",
           "walmart": "WMT", "disney": "DIS", "amazon": "AMZN", "microsoft": "MSFT", "nvidia": "NVDA"}

STOP = {"inc", "corp", "co", "company", "the", "of", "and", "llc", "ltd", "plc", "director", "officer", "chief",
        "executive", "president", "member", "family", "immediate", "our", "former", "ceo", "cfo", "a", "an", "s"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9&]+", (text or "").lower()) if w not in STOP and len(w) > 1}


def _score(query: str, candidate: str) -> float:
    q, c = _words(query), _words(candidate)
    if not q or not c:
        return 0.0
    # A word matches exactly, or as a prefix of at least 5 letters ('wilmerhale' ~ 'wilmer')
    hits = sum(1 if w in c else 0.8 if any(len(min(w, x, key=len)) >= 5 and (w.startswith(x) or x.startswith(w)) for x in c) else 0
               for w in q)
    overlap = hits / len(q)
    fuzzy = max((SequenceMatcher(None, a, b).ratio() for a in q for b in c), default=0)
    return max(overlap, fuzzy if fuzzy > 0.85 else 0)


def match_entities(text: str) -> list[dict]:
    """Companies, people and counterparties in the ledger that a name in the question could mean."""
    con = sqlite3.connect(db.DB_PATH)
    try:
        companies = con.execute("SELECT ticker, name, exchange FROM companies").fetchall()
        people = [r[0] for r in con.execute("SELECT DISTINCT related_person FROM deals WHERE related_person IS NOT NULL")]
        parties = [r[0] for r in con.execute("SELECT DISTINCT counterparty FROM deals WHERE counterparty IS NOT NULL")]
    finally:
        con.close()
    out = []
    swept = {t for t, *_ in companies}
    q = text.strip()
    # Companies: exact ticker, alias, then name
    alias = ALIASES.get(q.lower())
    for ticker, name, exchange in companies:
        s = 1.0 if q.upper() == ticker or alias == ticker else _score(q, name)
        if s >= 0.6:
            out.append({"type": "company", "ticker": ticker, "name": name, "exchange": exchange, "score": round(s, 2),
                        "filter": f"ticker = '{ticker}'"})
    # A listed company that hasn't been swept yet: say so, so the Analyst can offer a sweep
    if not any(e["type"] == "company" for e in out):
        listed = [edgar.find_company(alias)[0]] if alias and edgar.find_company(alias) else edgar.find_company(q, limit=2)
        for c in listed:
            if c["ticker"] not in swept and (_score(q, c["name"]) >= 0.5 or c["ticker"] in (q.upper(), alias)):
                out.append({"type": "company_not_swept", "ticker": c["ticker"], "name": c["name"], "exchange": c["exchange"],
                            "note": "Listed, but not in the ledger yet: offer propose_sweep."})
    for kind, values, column in (("person", people, "related_person"), ("counterparty", parties, "counterparty")):
        scored = sorted(((_score(q, v), v) for v in values), reverse=True)
        for s, v in scored[:6]:
            if s >= 0.6:
                word = max(_words(q) & _words(v), key=len, default=None) or q
                out.append({"type": kind, "value": v, "score": round(s, 2), "filter": f"{column} LIKE '%{word}%'"})
    return out


@function_tool
def find_entities(ctx: RunContextWrapper[Turn], names: list[str]) -> str:
    """Match names from the question (companies, brands, people, counterparties) to what the ledger
    actually stores. Call it before writing SQL that filters on a name: the ledger writes 'Alphabet
    Inc.' and 'Hock E. Tan, President and Chief Executive Officer of Broadcom Inc.', not 'Google' or 'Tan'.

    Args:
        names: Each name as the user wrote it, e.g. ['Google', 'Musk'].
    """
    result = {n: match_entities(n) or [{"type": "no_match", "note": "Nothing in the ledger or the SEC company list matches."}]
              for n in names}
    ctx.context.entities.append(result)
    return json.dumps(result)


# --- SQL and charts ---------------------------------------------------------------------------------------

_ONLY_SELECT = re.compile(r"^\s*(with|select)\b", re.I)


def _run(sql: str) -> dict:
    sql = sql.strip().rstrip(";")
    if ";" in sql:
        return {"error": "One statement at a time."}
    if not _ONLY_SELECT.match(sql):
        return {"error": "Only SELECT (or WITH ... SELECT) queries are allowed."}
    return db.query(sql)


@function_tool
def run_sql(ctx: RunContextWrapper[Turn], sql: str) -> str:
    """Run one read-only SQLite SELECT against the ledger and get the rows back.

    Args:
        sql: A single SELECT statement. Use LIKE with % for names, and LIMIT for long lists.
    """
    result = _run(sql)
    ctx.context.queries.append({"sql": sql, **result})
    if "error" in result:
        return json.dumps({"error": result["error"]})
    rows = result["rows"]
    return json.dumps({"columns": result["columns"], "row_count": len(rows) if not result["truncated"] else f"over {db.MAX_ROWS}",
                       "rows": rows[:ROWS_TO_MODEL],
                       "note": f"showing the first {ROWS_TO_MODEL}; the user sees up to {db.MAX_ROWS}" if len(rows) > ROWS_TO_MODEL else None},
                      default=str)


_GENERIC = {"x", "y", "value", "label", "color", "category"}


def _title(col: str, fallback: str) -> str:
    """Axis title from a column name: 'amount_usd' -> 'Amount (USD)'. Generic aliases get the fallback."""
    if col.lower() in _GENERIC:
        return fallback
    t = col.replace("_", " ").strip()
    t = re.sub(r"\busd\b", "(USD)", t, flags=re.I)
    return t[:1].upper() + t[1:]


def _is_money(col: str, log_scale: bool) -> bool:
    return log_scale or bool(re.search(r"amount|usd|revenue|paid|total|\$", col, re.I))


def build_spec(values: list[dict], cols: list[str], mark: str, x: str, y: str, title: str,
               color: str | None = None, log_scale: bool = False) -> dict:
    """The Vega-Lite spec for a chart. Pure, so it can be tested without a model."""
    # Vega-Lite reads "." and "[]" in a field name as a path into nested data ("d.amount_usd" finds
    # nothing and draws an empty chart), so give every column a plain field name; titles keep the original.
    safe = {c: re.sub(r"[.\[\]\\'\"]", "_", c) for c in cols}
    if len(set(safe.values())) == len(safe) and any(k != v for k, v in safe.items()):
        values = [{safe[k]: v for k, v in row.items()} for row in values]
        titles = {safe[c]: c for c in cols}
        cols, x, y = [safe[c] for c in cols], safe[x], safe[y]
        color = safe[color] if color else None
    else:
        titles = {c: c for c in cols}
    title_of = lambda c, fallback: _title(titles.get(c, c), fallback)
    numeric =lambda c: all(isinstance(v[c], (int, float)) or v[c] is None for v in values)
    enc_type = lambda c: "quantitative" if numeric(c) else "nominal"
    if log_scale:
        # A log axis can't show zero or a missing value: one such row blanks the whole chart
        values = [v for v in values if isinstance(v[y], (int, float)) and v[y] > 0]
    spec = {"$schema": "https://vega.github.io/schema/vega-lite/v5.json", "title": title,
            "data": {"values": values}, "width": "container", "height": 280}
    money = _is_money(titles.get(y, y), log_scale) and enc_type(y) == "quantitative"
    tooltip = [{"field": c, "type": enc_type(c), **({"format": "$,.0f"} if c == y and money else {})} for c in cols[:6]]
    if mark == "arc":
        spec["mark"] = {"type": "arc", "tooltip": True}
        spec["encoding"] = {"theta": {"field": y, "type": "quantitative"},
                            "color": {"field": x, "type": "nominal", "title": title_of(x, "")}, "tooltip": tooltip}
        return spec
    spec["mark"] = {"type": "bar" if mark == "bar" else "point", "tooltip": True, **({"filled": True, "size": 80} if mark != "bar" else {})}
    y_enc = {"field": y, "type": enc_type(y), "title": title_of(y, "Amount (USD)" if money else "Value")}
    if money:
        # Short labels a log axis can show: $2.3B, $500M (d3 writes billions as "G")
        y_enc["axis"] = {"labelExpr": "replace(format(datum.value, '$~s'), 'G', 'B')"}
    floor = None
    if log_scale:
        y_enc["scale"] = {"type": "log"}
        if money:  # label only the powers of ten ($100k, $1M, $1B), not every minor tick
            y_enc["axis"] = {"labelExpr": "test(/^[$]10*[a-zA-Z]?$/, format(datum.value, '$~s')) ? "
                                          "replace(format(datum.value, '$~s'), 'G', 'B') : ''"}
        if mark == "bar" and values:
            # A bar grows from 0, which a log scale can't place: every bar gets zero height and the chart
            # is blank. Start the bars a full power of ten below the smallest value instead.
            floor = 10 ** (math.floor(math.log10(min(v[y] for v in values))) - 1)
            y_enc["scale"]["domainMin"] = floor
    if color:
        y_enc["stack"] = None  # colored bars stack by default, and a stack can't sit on a log scale
    x_enc = {"field": x, "type": enc_type(x), "title": title_of(x, "")}
    if mark == "bar" and enc_type(x) == "nominal":
        x_enc["sort"] = "-y"
    spec["encoding"] = {"x": x_enc, "y": y_enc, "tooltip": tooltip}
    if floor:
        spec["encoding"]["y2"] = {"datum": floor}
    if color:
        spec["encoding"]["color"] = {"field": color, "type": enc_type(color), "title": title_of(color, "")}
    return spec


@function_tool
def draw_chart(ctx: RunContextWrapper[Turn], sql: str, mark: str, x: str, y: str, title: str,
               color: str | None = None, log_scale: bool = False) -> str:
    """Draw a chart from a SELECT's rows. The page shows it under the answer.

    Args:
        sql: The SELECT that produces the chart's data. Give columns readable aliases: they become the
            axis titles (AS company, AS amount_usd, AS result). Never alias them x or y.
        mark: 'bar' (counts or totals by category), 'point' (one dot per deal, e.g. amount against
            percent of revenue) or 'arc' (a pie: shares of a whole, at most 8 slices).
        x: The column for the x axis (the category for 'bar', the slice label for 'arc').
        y: The column for the y axis (the value for 'arc').
        title: A short title that says what the chart shows.
        color: Optional column to color by (e.g. independence_result).
        log_scale: Put y on a log scale: use it for dollar amounts, which span $100K to $1B.
    """
    result = _run(sql)
    ctx.context.queries.append({"sql": sql, **result})
    if "error" in result:
        return json.dumps({"error": result["error"]})
    cols = result["columns"]
    missing = [c for c in (x, y, color) if c and c not in cols]
    if missing:
        return json.dumps({"error": f"Columns {missing} are not in the query's result {cols}. Alias them in the SELECT."})
    values = [dict(zip(cols, r)) for r in result["rows"]]
    if not values:
        return json.dumps({"error": "The query returned no rows, so there is nothing to draw."})
    if mark != "arc" and not any(isinstance(v[y], (int, float)) for v in values) and all(v[y] is None for v in values):
        return json.dumps({"error": f"Every value of {y} is empty, so the chart would be blank. Chart a column that has numbers, or skip the chart."})
    spec = build_spec(values, cols, mark, x, y, title, color, log_scale)
    ctx.context.charts.append(spec)
    return json.dumps({"chart": len(ctx.context.charts), "points": len(values), "note": "The page shows the chart. Don't describe it pixel by pixel."})


@function_tool
def propose_sweep(ctx: RunContextWrapper[Turn], ticker: str, reason: str) -> str:
    """Ask the user to approve researching a company that is not in the ledger yet. A background
    agent team would read its latest proxy and 10-K (about a minute, about $0.15 of model calls).
    This only shows the user an Approve button: nothing runs until they click it.

    Args:
        ticker: The company's ticker, from find_entities (type company_not_swept).
        reason: One sentence for the user on why this would answer their question.
    """
    company = (edgar.find_company(ticker) or [None])[0]
    if not company or company["ticker"].upper() != ticker.upper():
        return json.dumps({"error": f"{ticker} is not a listed SEC filer."})
    status = ctx.context.inbox.status_of(company["ticker"])
    if status:
        return json.dumps({"already": status, "note": "Tell the user it is already in the background queue."})
    ctx.context.proposals.append({"ticker": company["ticker"], "name": company["name"], "reason": reason})
    return json.dumps({"proposed": company["ticker"], "note": "The user sees an Approve button. Tell them to click it and ask again in a minute or two."})


# --- The agent -----------------------------------------------------------------------------------------------


def instructions(ctx: RunContextWrapper[Turn], agent: Agent) -> str:
    """Rebuilt every turn: the ledger grows while the app runs, as background sweeps finish."""
    s = db.stats()
    con = sqlite3.connect(db.DB_PATH)
    try:
        tickers = [r[0] for r in con.execute("SELECT ticker FROM companies ORDER BY ticker")]
    finally:
        con.close()
    queue = ctx.context.inbox.summary()
    return f"""\
You are the Analyst for Insider Detective, a database of insider deals (related-party transactions)
disclosed by large US public companies, extracted from their latest proxy statements (DEF 14A) and
10-Ks by a team of research agents, and tested by a calculator against SEC Item 404 and the ISS /
NYSE / Nasdaq director-independence lines. Users are governance analysts, journalists and voters
who want answers ACROSS companies.

The ledger now holds {s['companies']} companies and {s['deals']} deals, from proxies filed
{s['proxies_from']} to {s['proxies_to']}. Companies swept: {', '.join(tickers)}.
Background queue: {queue}

SQLite schema (comments say what each value means):
{db.schema_text()}

How to answer:
1. If the question names a company, person, brand or counterparty, call find_entities first and
   filter with what it returns. If a company is 'company_not_swept', say it isn't in the ledger
   and call propose_sweep so the user can approve researching it. Never answer about a company
   from your own memory.
2. Write SQL with run_sql. Check the rows before you answer; fix and re-run a query that errors.
   Results by company should name the company (join companies). Money: amount_usd. A deal
   "crosses" an independence line when independence_result = 'crosses'. "Would cross on the other
   exchange" is other_exchange_result = 'crosses'. Own pay (relationship = 'executive_compensation')
   is not a related-party deal: leave it out unless asked.
3. When the answer is a comparison, a distribution or a ranking of more than 3 things, also call
   draw_chart. Use log_scale for dollar amounts.
4. Answer in short markdown: lead with the direct answer and the numbers, then at most a few
   bullets. Every dollar figure and count you state must come from a query result in this turn.
   When you name specific deals (at most 10), link each to its filing: [source_label](source_url).
   If amount_is_lower_bound = 1, write "more than $X". Say what the ledger can't tell (deals of
   $120,000 or less never have to be disclosed; private counterparties' revenue isn't public).
5. Budget: answer as soon as the rows answer the question, usually after 1-3 queries; never more
   than 6. Draw a chart only when step 3 calls for one or the user asks. Answer exactly what was
   asked: a "how many" question gets that count first.
6. Don't show the SQL in your answer: the page shows it. Don't mention tables or column names
   unless the user asks how the data is organized. Plain words for codes: 'needs private data',
   not needs_private_data."""


analyst = Agent[Turn](
    name="Analyst",
    instructions=instructions,
    model=MODEL,
    model_settings=SETTINGS,
    tools=[find_entities, run_sql, draw_chart, propose_sweep],
)


def link_sources(text: str) -> str:
    """Turn any source label the model left as plain text (e.g. 'TSLA 10-K 2026 ¶517') into a
    link to its filing. Labels and URLs come from the ledger, never from the model."""
    if "¶" not in text:
        return text
    con = db.read_only()
    try:
        rows = con.execute("SELECT source_label, MIN(source_url) FROM deals WHERE source_url <> '' GROUP BY source_label").fetchall()
    finally:
        con.close()
    urls = {label: url for label, url in rows if label}
    found = [l for l in urls if l in text]
    if not found:
        return text
    found.sort(key=len, reverse=True)  # longer labels first, so '¶51' never eats part of '¶517'
    pattern = re.compile(r"(?<!\[)(" + "|".join(map(re.escape, found)) + r")(?!\d)(?!\]\()")
    return pattern.sub(lambda m: f"[{m.group(1)}]({urls[m.group(1)]})", text)
