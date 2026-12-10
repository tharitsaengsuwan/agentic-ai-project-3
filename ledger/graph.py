"""The ledger as a network: companies, the insiders named in their deals, and the outside organizations
on the other side. Plain code over the deals table, no model calls.

The filings write the same party many ways ("BlackRock, Inc. (5% holder)", "BlackRock (5% beneficial
owner)"), so names are normalized: a ticker in parentheses wins, then known institutions, then a
cleaned name. People are keyed on first + last name, so "Hock E. Tan" and "Hock Tan" meet.
"""

import re
import sqlite3
from collections import defaultdict

from ledger import db

INSTITUTIONS = {
    "blackrock": "BlackRock", "vanguard": "The Vanguard Group", "state street": "State Street",
    "fmr": "Fidelity (FMR)", "j.p. morgan": "JPMorgan Chase", "fidelity": "Fidelity (FMR)", "capital research": "Capital Research",
    "capital world": "Capital Research", "t. rowe": "T. Rowe Price", "jpmorgan": "JPMorgan Chase",
    "wellington": "Wellington Management", "geode": "Geode Capital", "morgan stanley": "Morgan Stanley",
}
INSTITUTION_TICKERS = {"BLK": "blackrock", "STT": "state street", "JPM": "jpmorgan", "MS": "morgan stanley"}
TICKER_OF = {v: k for k, v in INSTITUTION_TICKERS.items()}
NICE = {"JPM": "JPMorgan Chase", "MRK": "Merck", "KO": "Coca-Cola", "PEP": "PepsiCo", "USB": "U.S. Bancorp",
        "PG": "Procter & Gamble", "JNJ": "Johnson & Johnson", "ATT": "AT&T", "T": "AT&T", "SPGI": "S&P Global"}
ORG_WORDS = re.compile(r"\b(inc|corp|corporation|company|co|llc|l\.l\.c|ltd|lp|l\.p|plc|group|holdings?|"
                       r"partners|fund|foundation|trust|capital|management|bank|associates|entities|"
                       r"university|institute|hospital|enterprises|ventures|investments?|technologies|"
                       r"systems|services|airlines?|energy|aerospace)\b\.?", re.I)
SUFFIXES = re.compile(r"[,\s]+(inc|corp|corporation|co|company|llc|l\.l\.c|ltd|lp|l\.p|plc|n\.a|s\.a)\.?\s*$", re.I)
TITLE_WORDS = {
    "chief", "officer", "president", "executive", "director", "directors", "board", "financial", "operating",
    "vice", "senior", "chair", "chairman", "chairwoman", "founder", "co-founder", "general", "counsel",
    "secretary", "treasurer", "former", "independent", "lead", "member", "members", "the", "and", "of",
    "mr.", "mrs.", "ms.", "dr.", "mr", "mrs", "ms", "dr", "ceo", "cfo", "coo", "cto", "evp", "svp",
    "technology", "accounting", "legal", "human", "resources", "people", "global", "group", "company",
    "segment", "division", "north", "america", "international", "u.s.", "us", "worldwide", "emeritus",
    "managing", "partner", "principal", "trustee", "sister", "brother", "son", "daughter", "spouse", "wife",
    "husband", "father", "mother", "child", "children", "in-law", "nephew", "niece", "cousin", "controller",
    "owners", "pre-ipo", "real", "estate", "fundacion", "grupo",
}
TOKEN = re.compile(r"[A-Z][\w'’\-]*\.?|[A-Z]\.(?:[A-Z]\.)*")
GENERIC_PARTY = re.compile(r"^(an?|the|certain|various|its|their|his|her|current|other)\b|\b(child|son|daughter|spouse|"
                           r"sister|brother|relative|vendor|organizations|customers?|suppliers?|related part|"
                           r"directors|officers|firm|owners|company [a-z]\b|real estate)", re.I)
KIND_ORDER = {"company": 0, "org": 1, "person": 2}


def _strip_parens(text: str) -> str:
    return re.sub(r"\([^)]*\)", " ", text or "")


def _ticker_in(text: str) -> str | None:
    m = re.search(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)", text or "")
    return m.group(1) if m else None


def _institution(text: str) -> str | None:
    low = (text or "").lower()
    return next((k for k in INSTITUTIONS if k in low), None)


def _clean_org(text: str) -> str:
    name = _strip_parens(text)
    name = re.sub(r"^\s*(an?\s+)?(affiliates?|subsidiar(y|ies))\s+of\s+", "", name, flags=re.I)
    name = re.split(r",(?!\s*(?:inc|llc|ltd|l\.?p|corp|co|plc|n\.a)\b)|\s+-\s+", name, flags=re.I)[0]
    name = re.sub(r"\s+", " ", name).strip(" ,.;")
    while SUFFIXES.search(name):
        name = SUFFIXES.sub("", name).strip(" ,.;")
    return name


def pretty(name: str) -> str:
    """SEC's 'BOEING CO' -> 'Boeing'; already mixed-case names keep their case."""
    name = _clean_org(re.sub(r"\s*/\s*[A-Z]{0,3}/?\s*$|\s+DE$", "", name.strip()))
    if name.isupper():
        name = " ".join(w if len(w) <= 3 and w not in {"AND", "THE", "OF"} or "&" in w else w.title() for w in name.split())
        name = name.replace(" And ", " and ").replace(" Of ", " of ")
    return name.rstrip(" &")


def _org_key(name: str) -> str:
    return "org:" + re.sub(r"[^a-z0-9]+", " ", re.sub(r"^the\s+", "", name.lower())).strip()


def _name_runs(text: str) -> list[list[str]]:
    """Runs of capitalized tokens that aren't title words: candidate person names."""
    runs, cur = [], []
    for tok in re.findall(r"[\w'’.\-]+|[,;:/&]", text):
        word = tok.lower().rstrip(".")
        if TOKEN.fullmatch(tok) and word not in TITLE_WORDS and tok.lower() not in TITLE_WORDS:
            cur.append(tok)
        else:
            if cur:
                runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return runs


def _person(text: str, ticker: str, family: bool) -> tuple[str, str] | None:
    """(key, display name) of the insider named in related_person, or None."""
    body = _strip_parens(text)
    if family and re.search(r"\bof\b", body):
        body = re.split(r"\bof\b", body)[-1]
    runs = [r for r in _name_runs(body) if not ORG_WORDS.search(" ".join(r))]
    runs = [[t for t in r if t.rstrip(".").lower() not in {"jr", "sr", "ii", "iii", "iv"}] for r in runs]
    full = [r for r in runs if len(r) >= 2]
    if family and full:
        run = full[-1]
    elif full:
        run = full[0]
    elif runs and re.search(r"\b(Mr|Mrs|Ms|Dr)\.?\s", text):
        surname = runs[0][-1]
        return f"person:{ticker}:{surname.lower()}", re.search(r"\b(Mr|Mrs|Ms|Dr)\.?\s", text).group(0) + surname
    else:
        return None
    first, last = run[0], run[-1]
    if len(first.rstrip(".")) == 1:  # "J. Smith": keep the initial
        first = run[0]
    return f"person:{first.lower().rstrip('.')}:{last.lower().rstrip('.')}", " ".join(run)


class Graph:
    def __init__(self, names: dict[str, str]):
        self.names = {t: NICE.get(t) or pretty(n) for t, n in names.items()}  # ledger ticker -> company name
        self.by_name = {_org_key(n): t for t, n in self.names.items()}
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple[str, str], dict] = {}
        self.touch: dict[str, set] = defaultdict(set)

    def node(self, key: str, kind: str, label: str, **extra) -> str:
        n = self.nodes.setdefault(key, {"id": key, "kind": kind, "label": label, "deals": 0, **extra})
        if KIND_ORDER[kind] < KIND_ORDER[n["kind"]]:
            n.update(kind=kind, label=label, **extra)
        return key

    def company(self, ticker: str, fallback: str = "") -> str:
        if ticker in self.names:
            return self.node(f"co:{ticker}", "company", self.names[ticker], ticker=ticker)
        return self.node(f"co:{ticker}", "org", pretty(fallback) if fallback else ticker, ticker=ticker)

    def party(self, text: str, ticker_here: str) -> str | None:
        """The organization on the other side of a deal, or a holder that is an organization."""
        if not text or GENERIC_PARTY.search(text.strip()) and not _ticker_in(text):
            return None
        ticker = _ticker_in(text)
        inst = _institution(text) or INSTITUTION_TICKERS.get(ticker or "")
        if inst:
            if TICKER_OF.get(inst) in self.names:
                return self.company(TICKER_OF[inst])
            if _org_key(INSTITUTIONS[inst]) in self.by_name:
                return self.company(self.by_name[_org_key(INSTITUTIONS[inst])])
            return self.node(_org_key(INSTITUTIONS[inst]), "org", INSTITUTIONS[inst])
        name = _clean_org(text)
        key = _org_key(name)
        if key in self.by_name:  # a ledger company by name beats a made-up ticker like "(TCCC)"
            return self.company(self.by_name[key])
        if ticker:
            return self.company(ticker, name)
        if len(name) < 3:
            return None
        if " " not in key[4:]:  # 'Aircraft LLC', 'Hotel LLC': a different one at each company
            key = f"{key}:{ticker_here}"
        return self.node(key, "org", name)

    def link(self, a: str, b: str, deal: dict):
        if a == b:
            return
        key = tuple(sorted((a, b)))
        e = self.edges.setdefault(key, {"source": key[0], "target": key[1], "deals": [], "amount": 0.0, "crosses": False})
        if deal["deal_id"] not in e["deals"]:
            e["deals"].append(deal["deal_id"])
            e["amount"] += deal["amount_usd"] or 0
            e["crosses"] |= deal["independence_result"] == "crosses"


def build() -> dict:
    con = sqlite3.connect(db.DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        names = {r["ticker"]: r["name"] for r in con.execute("SELECT ticker, name FROM companies")}
        deals = [dict(r) for r in con.execute(
            "SELECT deal_id, ticker, related_person, insider_role, description, relationship, amount_usd, "
            "amount_is_lower_bound, counterparty, independence_result, source_label, source_url FROM deals "
            "WHERE relationship <> 'executive_compensation'")]
    finally:
        con.close()

    g = Graph(names)
    for d in deals:
        c = g.company(d["ticker"])
        family = d["relationship"] == "family_employment"
        rp = d["related_person"] or ""
        holder_org = d["insider_role"] == "holder" and (_institution(rp) or ORG_WORDS.search(_strip_parens(rp)) or _ticker_in(rp))
        insider = g.party(rp, d["ticker"]) if holder_org else None
        if not insider:
            person = _person(rp, d["ticker"], family)
            if person:
                insider = g.node(person[0], "person", person[1])
        other = None if family else g.party(d["counterparty"] or "", d["ticker"])
        if insider and other == insider:
            other = None
        if insider:
            g.link(c, insider, d)
            if other:
                g.link(insider, other, d)
        elif other:
            g.link(c, other, d)
        touched = {d["ticker"]} | ({g.nodes[other]["ticker"]} if other and g.nodes[other]["kind"] == "company" else set())
        for n in (c, insider, other):
            if n:
                g.nodes[n]["deals"] += 1
                g.touch[n] |= touched

    for key, n in g.nodes.items():
        n["companies"] = sorted(g.touch[key])
        n["bridge"] = n["kind"] != "company" and len(g.touch[key]) >= 2 or (
            n["kind"] == "company" and any(key != f"co:{t}" for t in g.touch[key]))
    deal_rows = {d["deal_id"]: d for d in deals}
    return {"nodes": list(g.nodes.values()), "edges": list(g.edges.values()), "deals": deal_rows}
