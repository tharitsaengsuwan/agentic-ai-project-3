"""The Sweeper: Paper Trail's research team, run in the background over many companies.

Project 2 answered one user's question about one company. Here the same Lead + Researchers run
unattended, one company after another, and nothing is written for a person: the calculator's
assessments are the output, and they go into the ledger database (ledger/db.py) for the Analyst
to query. There is no Clarifier (the ticker comes from a queue, not a person) and no Writer.

Reused from Project 2: the EDGAR tools, the Researcher's prompt and the materiality calculator.
New: the sweep() entry point, per-run token accounting, and a Lead prompt for an unattended census.
"""

import json
import os
import re
import time
from dataclasses import dataclass, field

from agents import Agent, ModelSettings, RunContextWrapper, RunHooks, Runner, function_tool, set_tracing_disabled
from agents.extensions.models.litellm_model import LitellmModel

from radar import edgar
from radar.standards import RELATIONSHIPS, STANDARDS, assess

set_tracing_disabled(True)  # the Agents SDK's own traces upload to OpenAI; ours go to Langfuse (ledger/tracing.py)

MODEL = LitellmModel(model="vertex_ai/gemini-3.5-flash", api_key="unused")
RESEARCHER_MODEL = LitellmModel(model="vertex_ai/gemini-3.5-flash-lite", api_key="unused")
# The GCP project Vertex bills to: VERTEXAI_PROJECT if set, else the credentials' default project.
SETTINGS = ModelSettings(extra_args={"vertex_location": "global", **({"vertex_project": os.environ["VERTEXAI_PROJECT"]} if os.environ.get("VERTEXAI_PROJECT") else {}), "timeout": 60, "num_retries": 2})

MAX_RESEARCHERS = 5  # per company, across every round. The census has no user waiting, but it has a budget.


class SweepHooks(RunHooks):
    """Counts tokens per model and records every tool call, for the cost estimate and the audit trail."""

    def __init__(self):
        self.usage: dict[str, dict] = {}  # model -> {requests, input_tokens, output_tokens}
        self.calls: list[dict] = []

    async def on_llm_end(self, context, agent, response):
        name = getattr(agent.model, "model", str(agent.model))
        u = self.usage.setdefault(name, {"requests": 0, "input_tokens": 0, "output_tokens": 0})
        u["requests"] += 1
        u["input_tokens"] += response.usage.input_tokens or 0
        u["output_tokens"] += response.usage.output_tokens or 0

    async def on_tool_end(self, context, agent, tool, result):
        try:
            args = json.loads(getattr(context, "tool_arguments", "") or "{}")
        except ValueError:
            args = {}
        self.calls.append({"agent": agent.name, "name": tool.name, "args": args, "result": str(result)[:800]})


@dataclass
class Research:
    """One company's sweep state, shared by every agent and tool. The models never see it."""

    hooks: SweepHooks
    researchers: int = 0
    findings: list[dict] = field(default_factory=list)  # {researcher, task, text}
    assessments: list[dict] = field(default_factory=list)  # the calculator's results: these become ledger rows
    sources: dict[str, str] = field(default_factory=dict)
    filings: dict[str, dict] = field(default_factory=dict)  # "DEF 14A" / "10-K" -> {url, filed}
    cites: dict[str, dict] = field(default_factory=dict)  # "S12" -> {label, url}
    cite_ids: dict[tuple, str] = field(default_factory=dict)

    def cite(self, url: str, label: str, key=None) -> str:
        ident = (url, key)
        if ident not in self.cite_ids:
            cid = f"S{len(self.cites) + 1}"
            self.cite_ids[ident] = cid
            self.cites[cid] = {"label": label, "url": url, "para": key if isinstance(key, int) else None}
        return self.cite_ids[ident]


_filing_labels: dict[str, str] = {}


# --- Tools (from Project 2) ----------------------------------------------------------------------


def _company(ticker: str) -> dict | None:
    matches = edgar.find_company(ticker)
    return matches[0] if matches else None


@function_tool
def find_company(query: str) -> str:
    """Find a company by ticker or name. Returns ticker, CIK, name, listing exchange and whether it
    is in the Russell 1000 ('yes', 'no', or 'unknown').

    Args:
        query: A ticker ('TSLA') or a company name ('Tesla').
    """
    matches = edgar.find_company(query)
    if not matches:
        return json.dumps({"matches": [], "note": f"No listed SEC filer matches '{query}'."})
    return json.dumps({"matches": matches})


@function_tool
async def list_filings(ctx: RunContextWrapper[Research], ticker: str, form: str) -> str:
    """List a company's most recent filings of one form, newest first, with their URLs.

    Args:
        ticker: The company's ticker.
        form: 'DEF 14A' (proxy statement: related person transactions, director independence) or
            '10-K' (annual report: related party note in the financial statements, Item 13).
    """
    company = _company(ticker)
    if not company:
        return json.dumps({"error": f"Unknown ticker {ticker}"})
    forms = {"DEF 14A": ["DEF 14A"], "10-K": ["10-K", "10-K/A"]}.get(form.strip().upper().replace("PROXY", "DEF 14A"), [form])
    try:
        filings = await edgar.list_filings(int(company["cik"]), forms, limit=3)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
    for f in filings:
        _filing_labels[f["url"]] = f"{company['ticker']} {f['form']} {f['filed'][:4]}"
    return json.dumps({"company": company["name"], "filings": filings})


def _passage(state: Research, url: str, p: dict, chars: int = 1200) -> str:
    text = p["text"] if len(p["text"]) <= chars else p["text"][:chars] + " [...]"
    label = f"{_filing_labels.get(url, 'filing')} ¶{p['i']}"
    cid = state.cite(edgar.cite_url(url, p["text"]), label, key=p["i"])
    return f"[para {p['i']}] Section: {p['heading'] or '(none)'}\n{text}\nCitation id: [{cid}] (cite this, not the paragraph number)"


@function_tool
async def search_filing(ctx: RunContextWrapper[Research], url: str, query: str) -> str:
    """Search one filing for the passages that best match a query. Returns up to 6 passages, each
    with its paragraph number, section heading, text, and a citation id like [S12] to cite it by. Put exact phrases in double quotes.

    Args:
        url: The filing's URL, from list_filings.
        query: What to look for, e.g. '"related person transactions" son daughter employed compensation'.
    """
    try:
        paragraphs = await edgar.get_document(url)
    except Exception as e:
        return f"Could not read {url}: {type(e).__name__}: {e}"
    ctx.context.sources[url] = "filing"
    hits = edgar.search_paragraphs(paragraphs, query, k=6)
    if not hits:
        return f"No passages match '{query}' in this filing ({len(paragraphs)} paragraphs). Try other words."
    return f"{len(paragraphs)} paragraphs in the filing. Best matches:\n\n" + "\n\n".join(_passage(ctx.context, url, p) for p in hits)


@function_tool
async def read_section(ctx: RunContextWrapper[Research], url: str, heading: str) -> str:
    """Read every paragraph of one section of a filing, in order: everything under the heading that
    best matches. Use it for the related person transactions section and the director independence
    section, so no transaction in them is missed. Search hits alone can skip paragraphs.

    Args:
        url: The filing's URL.
        heading: The section's heading or words from it, e.g. 'Related Person Transactions',
            'Certain Relationships and Related Party Transactions', 'Director Independence'.
    """
    try:
        paragraphs = await edgar.get_document(url)
    except Exception as e:
        return f"Could not read {url}: {type(e).__name__}: {e}"
    ctx.context.sources[url] = "filing"
    want = set(re.findall(r"[a-z]+", heading.lower())) - {"and", "of", "the", "with"}
    if not want:
        return "Give the section heading to read."
    # Score each distinct heading by how many of the wanted words it contains; prefer shorter headings
    headings = {}
    for p in paragraphs:
        words = set(re.findall(r"[a-z]+", p["heading"].lower()))
        if p["heading"] and p["heading"] not in headings:
            headings[p["heading"]] = (len(want & words) / len(want), -len(p["heading"]))
    if not headings or max(headings.values())[0] < 0.5:
        return f"No section heading matches '{heading}'. Try search_filing instead."
    best = max(headings, key=headings.get)
    # Every run of paragraphs under that heading (a section can be split by page breaks)
    chunk = [p for p in paragraphs if p["heading"] == best][:30]
    text = "\n\n".join(_passage(ctx.context, url, p, chars=2500) for p in chunk)
    return f"Section '{best}': {len(chunk)} paragraphs.\n\n{text[:20000]}"


@function_tool
async def read_paragraphs(ctx: RunContextWrapper[Research], url: str, start: int, count: int = 6) -> str:
    """Read consecutive paragraphs of a filing, to see the rest of a section or table that a search hit is in.

    Args:
        url: The filing's URL.
        start: The first paragraph number to read (from a search result's [para N]).
        count: How many paragraphs, at most 10.
    """
    try:
        paragraphs = await edgar.get_document(url)
    except Exception as e:
        return f"Could not read {url}: {type(e).__name__}: {e}"
    ctx.context.sources[url] = "filing"
    chunk = paragraphs[max(0, start) : max(0, start) + min(max(count, 1), 10)]
    return "\n\n".join(_passage(ctx.context, url, p, chars=2500) for p in chunk) or "No paragraphs there."


@function_tool
async def get_financials(ctx: RunContextWrapper[Research], ticker: str) -> str:
    """Annual revenue and total assets for a public company's last few fiscal years, from the XBRL
    data in its 10-K filings. Use it for the company itself and for a public counterparty, since
    materiality tests compare an amount with the recipient's revenue.

    Args:
        ticker: The company's ticker.
    """
    company = _company(ticker)
    if not company:
        return json.dumps({"error": f"No listed SEC filer with ticker {ticker}: its revenue is not in SEC data."})
    try:
        fin = await edgar.get_financials(int(company["cik"]))
    except Exception as e:
        return json.dumps({"error": f"No XBRL financials for {ticker}: {type(e).__name__}: {e}"})
    cik = int(company["cik"])
    for kind in ("revenue", "total_assets"):
        for row in fin[kind]:
            url = edgar.INDEX_URL.format(cik=cik, acc=row["accession"].replace("-", ""))
            ctx.context.sources[url] = "financials"
            label = f"{company['ticker']} {row['form']} FY{row['fiscal_year_end'][:4]} {kind.replace('_', ' ')}"
            row["cite_as"] = f"[{ctx.context.cite(url, label, key=(kind, row['fiscal_year_end']))}]"
    return json.dumps(fin)


@function_tool
def get_materiality_standards() -> str:
    """The standards that decide where the line is: SEC Item 404(a) disclosure, and ISS's director
    independence tests (which restate the NYSE and Nasdaq payment tests), with quotes and URLs."""
    return json.dumps(STANDARDS)


ADVISORY = re.compile(
    r"legal|law firm|counsel|attorney|consult|advis|investment bank|banking|financ|invest|insur|account|audit|"
    r"marketing|property manag|real estate|realtor|brokerage|lobby|executive search|recruit", re.I)


async def _revenue(company: dict | None) -> tuple[float | None, str | None, bool]:
    """(revenue, label, is_floor) from XBRL. Code looks it up: the model never types a revenue figure.
    is_floor: only year-to-date revenue exists (a recent listing with no 10-K yet)."""
    if not company:
        return None, None, False
    try:
        fin = await edgar.get_financials(int(company["cik"]))
    except Exception:
        return None, None, False
    if fin["revenue"]:
        row = fin["revenue"][0]
        return float(row["usd"]), f"{company['name']} ({company['ticker']}, FY ending {row['fiscal_year_end']})", False
    if fin.get("revenue_ytd"):
        row = fin["revenue_ytd"]
        return float(row["usd"]), f"{company['name']} ({company['ticker']}, {row['start']} to {row['end']})", True
    return None, None, False


@function_tool
async def assess_materiality(
    ctx: RunContextWrapper[Research],
    ticker: str,
    transaction: str,
    related_person: str,
    relationship: str,
    direction: str,
    source: str,
    insider_role: str,
    amount_usd: float | None = None,
    amount_note: str | None = None,
    recipient_name: str | None = None,
) -> str:
    """Test one transaction against every standard that fits it. Never do this arithmetic yourself.
    The recipient's revenue is looked up for you: the company's own when it receives the money, or
    the counterparty's (if it is a listed company) from recipient_name.

    Args:
        ticker: The company whose filing disclosed the transaction.
        transaction: A short label, e.g. 'Hartung son-in-law employment'.
        related_person: Who the insider is and how they are related, e.g. 'son-in-law of director Jack Hartung'.
        amount_usd: The annual amount in US dollars, as a number, ONLY if the filing states one. For
            'in excess of $120,000' use 120001. For 'approximately $2.3 billion' use 2300000000.
            If the filing gives no dollar figure, leave it out: never estimate or invent one.
        amount_note: The filing's own words about the amount when it gives no figure or only a bound,
            e.g. 'less than 4% of WilmerHale's total revenue'.
        relationship: One of:
            professional_services: ONLY advisory services, per ISS: investment banking or financial
              advice, commercial banking beyond deposits, investment services, insurance, accounting
              or audit, consulting, marketing, legal, property management, realtor, lobbying,
              executive search, IT consulting.
            transactional: everything else bought or sold: products, components, vehicles, leases,
              loans, aircraft, security, construction, IT support, deposits, advertising purchases.
            charitable_grant, family_employment (the company employs an insider's RELATIVE),
            executive_compensation (an executive's or director's OWN pay: salary, bonus, equity,
              or notes/awards given as pay and shown in the compensation tables), other.
        direction: 'company_pays' (the company pays the other party) or 'company_receives'.
        source: The citation id of the passage that states the amount, e.g. 'S12'.
        insider_role: Who the related person is to the company: 'outside_director' (a non-employee
            director, or that director's family member), 'executive' (an executive officer, including
            a CEO who also sits on the board, or their family), 'holder' (a 5% holder), or 'former'
            (no longer a director, officer or 5% holder, e.g. 'former director', or someone who was
            an insider only of a predecessor such as a SPAC before a merger).
        recipient_name: When the company pays the other party: that party's name exactly as the
            filing writes it, e.g. 'Broadcom Inc.', 'SpaceX', 'Redwood Materials'. Never a ticker.
    """
    company = _company(ticker)
    exchange = company["exchange"] if company else "Nasdaq"
    # ISS's professional-services line is $10,000, so a mislabel turns any purchase "material".
    # Only advisory work qualifies (ISS footnote 7): anything else is tested as transactional.
    relationship_note = None
    if relationship == "professional_services" and insider_role != "outside_director":
        relationship, relationship_note = "transactional", (
            "ISS's $10,000 professional-services line protects outside directors' independence; this insider is "
            f"{'an executive (already non-independent under ISS)' if insider_role == 'executive' else 'a major holder'}, "
            "so the deal is judged on its size as a transactional relationship.")
    elif relationship == "professional_services" and direction == "company_receives":
        relationship, relationship_note = "transactional", ("The company provides the service here; ISS footnote 7 treats a company "
                                                            "serving a director's affiliate as a transactional relationship.")
    elif relationship == "professional_services" and not ADVISORY.search(f"{transaction} {related_person} {recipient_name or ''}"):
        relationship, relationship_note = "transactional", "Not advisory work under ISS footnote 7, so tested as a transactional relationship."
    revenue, revenue_source, is_floor, label = None, None, False, None
    if direction == "company_receives":
        revenue, revenue_source, is_floor = await _revenue(company)
        label = company["name"] if company else None
    elif recipient_name:
        counterparty = edgar.resolve_counterparty(recipient_name)
        revenue, revenue_source, is_floor = await _revenue(counterparty)
        label = counterparty["name"] + f" ({counterparty['ticker']})" if counterparty else recipient_name
    result = assess(amount_usd, relationship, exchange, direction, revenue, recipient_label=label, revenue_is_floor=is_floor)
    if insider_role == "former" and relationship != "executive_compensation":
        # ISS 2.12 / 2.13 test what a director "currently" provides or has: a former insider's deal is
        # still disclosed under Item 404, but it no longer bears on anyone's independence.
        result["results"] = [r for r in result["results"] if r["standard"] == "sec_item_404a"] + [{
            "standard": "iss_current_only", "threshold_usd": None, "status": "not_applicable_to_amount",
            "why": "The related person is no longer an insider. ISS's tests ask whether a director currently provides "
                   "services or currently has a material relationship, so the deal is disclosed but not tested for anyone's "
                   "independence (it can still be ongoing: only the insider is former)."}]
    source_id = source.strip("[] ")
    source_url = ctx.context.cites.get(source_id, {}).get("url", "")
    result.update(ticker=ticker, transaction=transaction, related_person=related_person, source=source_id, amount_note=amount_note, relationship_note=relationship_note, insider_role=insider_role,
                  source_url=source_url, recipient_revenue_source=revenue_source,
                  recipient_revenue_usd=revenue, recipient_label=label, revenue_is_floor=is_floor)
    # Two agents may assess the same deal under different labels: same source and amount is the same deal
    # The same deal assessed twice (two researchers, two labels): same label, or the same exact amount
    # in the same direction. Keep the version that knows the recipient's revenue.
    def same(a):
        if a["transaction"].lower() == transaction.lower() or (a["source"] == source_id and a["amount_usd"] == amount_usd):
            return True
        return amount_usd is not None and a["amount_usd"] == amount_usd and a["direction"] == direction and (amount_usd - 1) % 1000 != 0
    dupes = [a for a in ctx.context.assessments if same(a)]
    if any(a.get("recipient_revenue_source") for a in dupes) and not revenue_source:
        return json.dumps({**result, "note": "Already assessed with the recipient's revenue; kept that result."})
    ctx.context.assessments = [a for a in ctx.context.assessments if not same(a)]
    ctx.context.assessments.append(result)
    return json.dumps(result)


researcher = Agent(
    name="Researcher",
    instructions=f"""\
You research one task about one company's related-party (insider) transactions in its SEC filings.

1. Use the filing URLs you are given: the latest DEF 14A proxy, or the latest 10-K for the
   financial-statement note. Use the previous year's only if your task asks about last year.
2. If your task is a section of the proxy (related person transactions, or director independence),
   read the WHOLE section with read_section first: every paragraph in it can be a transaction, and
   search hits alone skip some. Then use search_filing for anything mentioned elsewhere. Useful words:
   "related person transactions", "certain relationships", "director independence", "immediate
   family", "son", "daughter", "brother", "spouse", "employed", "lease", "aircraft", "purchased",
   "ordinary course", "% of", "revenues", "charitable", "consulting". Read on with read_paragraphs.
   Never say a filing discloses nothing else unless you read the whole section.
3. For every specific transaction with a named or described related person, call assess_materiality
   once. Only deals in which a related PERSON has an interest count: a director, executive officer,
   5% holder, or one of their family members. An entity that is a related party only for accounting
   (an equity-method investee such as OpenAI for Microsoft, a joint venture, a subsidiary) with no
   insider behind it is NOT an insider deal: don't assess it. A general statement ("no director had a material interest in these relationships") is a
   finding to report, not a transaction: don't assess it. An insider's own pay (salary, bonus,
   equity, notes or awards given as compensation) is not a related-party transaction either: SEC
   Item 404 excludes it. Mention it only if your task asks, as executive_compensation. If the filing gives no dollar figure (only
   "less than 4% of the firm's revenue", say), leave amount_usd out and quote the words in amount_note. If the company pays a
   counterparty, pass its name as the filing writes it as recipient_name ('Broadcom Inc.',
   'SpaceX'). Code finds its revenue if it is listed. Never guess a ticker.
4. Reply with at most 10 bullets of facts that answer your task, and nothing else. Every bullet names
   the people, the relationship, the amount and the fiscal year where given, and ends with the
   citation id of the passage it came from, exactly as the tool gave it: [S12].
   Quote the filing's own words for amounts ("in excess of $120,000", "approximately $150,000").
   If the filings don't answer part of your task, say so in a last bullet that starts "Not found:".

Use at most 8 tool calls. Never write URLs and never invent a citation id: only ids a tool returned.
Name people only as the filing names them. If it says "a family member of our former Chief Operating
Officer", write exactly that: never add a name from your own memory.
Relationship types for assess_materiality: {", ".join(RELATIONSHIPS)}.""",
    model=RESEARCHER_MODEL,
    model_settings=SETTINGS,
    tools=[list_filings, read_section, search_filing, read_paragraphs, get_financials, find_company, assess_materiality],
)


def _amount(a: dict) -> str:
    v = a.get("amount_usd")
    if v is None:
        return "Not disclosed" + (f" ({a['amount_note']})" if a.get("amount_note") else "")
    if v > 1000 and (v - 1) % 1000 == 0:  # the "in excess of $120,000" convention: 120001
        return f"more than ${v - 1:,.0f}"
    return f"${v:,.0f}"


async def latest_filings(ticker: str) -> dict[str, dict]:
    """The latest DEF 14A and 10-K, chosen by code (Project 2 found the lite model sometimes read last year's)."""
    company = _company(ticker)
    out = {}
    if not company:
        return out
    for key, forms in (("DEF 14A", ["DEF 14A"]), ("10-K", ["10-K", "10-K/A"])):
        try:
            found = await edgar.list_filings(int(company["cik"]), forms, limit=1)
        except Exception:
            found = []
        for f in found:
            _filing_labels[f["url"]] = f"{company['ticker']} {f['form']} {f['filed'][:4]}"
        if found:
            out[key] = {"url": found[0]["url"], "filed": found[0]["filed"], "form": found[0]["form"]}
    return out


@function_tool
async def research(ctx: RunContextWrapper[Research], task: str, ticker: str) -> str:
    """Send a researcher, in a fresh context, to answer one task from a company's filings.
    Returns its findings, each with a citation id for the passage it came from.

    Args:
        task: One specific thing to find out, e.g. 'List every related person transaction disclosed
            in the latest proxy, with the people, relationship and amount'.
        ticker: The company's ticker.
    """
    if ctx.context.researchers >= MAX_RESEARCHERS:
        return "No researchers left. Reply DONE."
    ctx.context.researchers += 1
    agent = researcher.clone(name=f"Researcher {ctx.context.researchers}")
    company = _company(ticker) or {"ticker": ticker}
    if not ctx.context.filings:
        ctx.context.filings = await latest_filings(ticker)
    lines = [f"- Latest {f['form']} (filed {f['filed']}): {f['url']}" for f in ctx.context.filings.values()]
    prompt = f"Task: {task}\nCompany: {json.dumps(company)}\nFilings to use:\n" + ("\n".join(lines) or "(use list_filings)")
    import asyncio

    for attempt in range(3):
        try:
            result = await Runner.run(agent, prompt, context=ctx.context, hooks=ctx.context.hooks, max_turns=12)
            text = str(result.final_output)
            break
        except Exception as e:  # one researcher running out of turns shouldn't sink the others
            text = f"- Not found: this researcher stopped early ({type(e).__name__})."
            if "RateLimit" not in type(e).__name__ or attempt == 2:
                break
            await asyncio.sleep(20 * (attempt + 1))  # Vertex per-minute quota: wait it out, then start over
    ctx.context.findings.append({"researcher": agent.name, "task": task, "text": text})
    done = "; ".join(f"{a['transaction']} ({_amount(a)})" for a in ctx.context.assessments) or "none yet"
    return f"{text}\n\n[Calculator has assessed so far: {done}]"


lead = Agent(
    name="Lead",
    instructions="""\
You lead an unattended census of one public company's related-party transactions: deals between the
company and its directors, executive officers, 5% holders or their families. Nobody reads your reply:
what counts is that every disclosed transaction goes through assess_materiality exactly once, because
those results are stored in a database that analysts query across hundreds of companies.

1. Call find_company to confirm the company and its exchange.
2. In ONE turn, call research 3 times so the researchers work in parallel:
   a. Every related person transaction disclosed in the latest proxy (DEF 14A): who, relationship,
      what, amount, year. Read the whole section.
   b. The proxy's director independence discussion: relationships the board considered (payments to
      or from directors' other companies, charities, law firms) and the amounts or percentages given.
   c. The latest 10-K: the related party note in the financial statements and Item 13.
   Say "latest", never a year. Don't send a researcher for revenue: the calculator looks it up.
   Only insider deals count: a related PERSON (director, officer, 5% holder, family) must have an
   interest. Skip accounting-only related parties (equity-method investees, joint ventures).
3. Read the findings. Every specific transaction in them must go through assess_materiality: call
   it yourself for any the researchers stated but didn't assess (each researcher's reply ends with
   the list already assessed). Don't re-assess one on that list. Use the finding's citation id as
   source, and recipient_name for the counterparty. Send one more researcher only for a gap that
   changes a result (a counterparty that may be a listed company; a deal mentioned without amount).
4. Reply DONE and nothing else.""",
    model=MODEL,
    model_settings=SETTINGS,
    tools=[find_company, research, assess_materiality],
)


def independence(a: dict) -> dict | None:
    return next((r for r in a["results"] if r["standard"] != "sec_item_404a"), None)


def verdict(assessments: list[dict]) -> str:
    """Project 2's company-level verdict, as a code: material / public_not_material / not_material / none."""
    statuses = [(independence(a) or {"status": "n/a"})["status"] for a in assessments
                if a.get("relationship") != "executive_compensation"]
    if not statuses:
        return "none"
    if "crossed" in statuses:
        return "material"
    if "cannot_determine" in statuses:
        return "public_not_material"
    return "not_material"


async def sweep(ticker: str, budget_s: float = 240) -> dict:
    """Research one company end to end and return everything the ledger stores about it."""
    import asyncio

    hooks = SweepHooks()
    state = Research(hooks=hooks)
    t0 = time.monotonic()
    state.filings = await latest_filings(ticker)
    error = None
    try:
        await asyncio.wait_for(
            Runner.run(lead, f"Company: {ticker}", context=state, hooks=hooks, max_turns=16), budget_s)
    except Exception as e:  # a timeout keeps whatever was assessed before it
        error = f"{type(e).__name__}: {str(e)[:200]}"
    # A rate-limited researcher reports "Not found", which reads like a clean result. Don't let it.
    stopped = sum("stopped early" in f["text"] for f in state.findings)
    if stopped:
        error = (error + "; " if error else "") + f"{stopped} of {state.researchers} researchers stopped early"
    for a in state.assessments:
        a["source_label"] = state.cites.get(a.get("source", ""), {}).get("label")
    return {
        "ticker": ticker,
        "company": _company(ticker),
        "filings": state.filings,
        "assessments": state.assessments,
        "findings": state.findings,
        # Half or more of the team failed and nothing was found: the census has no answer for this company.
        "verdict": "incomplete" if stopped * 2 >= max(state.researchers, 1) and not state.assessments else verdict(state.assessments),
        "researchers": state.researchers,
        "tool_calls": len(hooks.calls),
        "usage": hooks.usage,
        "seconds": round(time.monotonic() - t0, 1),
        "error": error,
        "swept_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


if __name__ == "__main__":
    import asyncio
    import sys

    from dotenv import load_dotenv

    load_dotenv(edgar.ROOT / ".env")
    out = asyncio.run(sweep(sys.argv[1] if len(sys.argv) > 1 else "AAPL"))
    print(json.dumps({k: v for k, v in out.items() if k != "findings"}, indent=1, default=str)[:6000])
