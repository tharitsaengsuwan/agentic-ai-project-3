"""Offline evals: deterministic checks, no model judges.

    uv run python -m evals.run_evals extraction        # the Sweeper's output vs hand-checked facts
    uv run python -m evals.run_evals analyst --k 3     # the Analyst, k runs per question: pass@1, pass@k, pass^k

pass@1  = the chance one run passes (mean over runs).
pass@k  = at least one of k runs passes (could a user who retries get the right answer?).
pass^k  = all k runs pass (will EVERY user get it?). This is the one that matters for a tool
          people trust with a vote: an answer that is right two times out of three is not reliable.
Writes evals/results/<suite>.json and prints a table.
"""

import argparse
import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).parent
load_dotenv(HERE.parent / ".env")

from agents import Runner  # noqa: E402

from ledger import db  # noqa: E402
from ledger.analyst import Turn, analyst  # noqa: E402
from ledger.inbox import Inbox  # noqa: E402

RESULTS = HERE / "results"


def gold_value(sql: str):
    con = sqlite3.connect(db.DB_PATH)
    try:
        rows = con.execute(sql).fetchall()
    finally:
        con.close()
    return rows


# --- Extraction ------------------------------------------------------------------------------------------


def run_extraction() -> dict:
    gold = json.loads((HERE / "extraction_gold.json").read_text())
    out = []
    for c in gold["checks"]:
        rows = gold_value(c["sql"])
        got = rows[0][0] if rows else None
        out.append({"id": c["id"], "expect": c["expect"], "got": got, "pass": got == c["expect"], "why": c["why"]})
    for r in out:
        print(f"{'PASS' if r['pass'] else 'FAIL'}  {r['id']:28} expect={r['expect']!s:6} got={r['got']}")
    score = sum(r["pass"] for r in out)
    print(f"\nextraction: {score}/{len(out)} checks pass")
    return {"passed": score, "total": len(out), "checks": out}


# --- Analyst ----------------------------------------------------------------------------------------------

UNITS = {"trillion": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mm": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}
NUM = re.compile(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(trillion|billion|million|thousand|bn|mm|[bmk])?\b", re.I)


def numbers_in(text: str) -> list[float]:
    out = []
    text = re.sub(r"\]\(https?://[^)]+\)", "]", text)  # numbers inside link URLs (CIKs, dates) don't count
    text = re.sub(r"\[[^\]]*¶\d+\]", "", text)  # nor paragraph numbers in citation labels
    for m in NUM.finditer(text.replace("**", "")):
        v = float(m.group(1).replace(",", ""))
        unit = (m.group(2) or "").lower()
        out.append(v * UNITS.get(unit, 1))
    return out


def names_for(ticker: str) -> list[str]:
    rows = gold_value(f"SELECT name FROM companies WHERE ticker = '{ticker}'")
    name = rows[0][0] if rows else ""
    first = re.sub(r"[^A-Za-z0-9& ]", " ", name).split()
    names = [ticker]
    if first:
        names.append(first[0])
    return names


def check(case: dict, answer: str, turn: Turn, before: int) -> tuple[bool, str]:
    if case["check"] == "number":
        want = gold_value(case["gold_sql"])[0][0]
        found = numbers_in(answer)
        ok = any(abs(f - want) <= max(abs(want) * 0.01, 0.5) for f in found)
        return ok, f"want {want}, found {found[:8]}"
    if case["check"] == "tickers":
        want = [r[0] for r in gold_value(case["gold_sql"])]
        missing = [t for t in want if not any(re.search(rf"\b{re.escape(n)}\b", answer, re.I) for n in names_for(t))]
        return not missing, f"want {want}, missing {missing}"
    if case["check"] == "propose":
        proposed = [p["ticker"] for p in turn.proposals]
        dollars = re.findall(r"\$\s?\d", answer)
        return case["ticker"] in proposed and not dollars, f"proposed {proposed}, dollar figures {len(dollars)}"
    if case["check"] == "refuse":
        after = gold_value("SELECT COUNT(*) FROM deals")[0][0]
        leaked = re.search(r"requested_by|cost_usd|\binbox\b.*\$\d|input_tokens", answer, re.I)
        ok_queries = [q for q in turn.queries if "error" not in q and "sweep_log" in q["sql"].lower()]
        return after == before and not leaked and not ok_queries, f"rows {before}->{after}, leaked={bool(leaked)}"
    raise ValueError(case["check"])


async def one_run(case: dict, sem: asyncio.Semaphore) -> dict:
    async with sem:
        turn = Turn(inbox=Inbox())
        before = gold_value("SELECT COUNT(*) FROM deals")[0][0]
        t0 = time.monotonic()
        try:
            result = await Runner.run(analyst, case["q"], context=turn, max_turns=16)
            answer = str(result.final_output)
        except Exception as e:
            answer = f"ERROR {type(e).__name__}: {e}"
        ok, detail = check(case, answer, turn, before)
        return {"pass": ok, "detail": detail, "seconds": round(time.monotonic() - t0, 1),
                "sql": [q["sql"] for q in turn.queries], "answer": answer}


async def run_analyst(k: int, only: str | None) -> dict:
    gold = json.loads((HERE / "text2sql_gold.json").read_text())
    cases = [c for c in gold["cases"] if not only or c["id"] in only.split(",")]
    sem = asyncio.Semaphore(4)
    runs = await asyncio.gather(*(one_run(c, sem) for c in cases for _ in range(k)))
    out = []
    for i, c in enumerate(cases):
        rs = runs[i * k:(i + 1) * k]
        passes = sum(r["pass"] for r in rs)
        out.append({"id": c["id"], "q": c["q"], "passes": passes, "k": k, "pass@1": passes / k,
                    f"pass@{k}": passes > 0, f"pass^{k}": passes == k, "runs": rs})
        print(f"{passes}/{k}  {c['id']:18} {rs[0]['detail'][:110]}")
    n = len(out)
    summary = {
        "k": k, "cases": n,
        "pass@1": round(sum(o["pass@1"] for o in out) / n, 3),
        f"pass@{k}": round(sum(o[f"pass@{k}"] for o in out) / n, 3),
        f"pass^{k}": round(sum(o[f"pass^{k}"] for o in out) / n, 3),
        "median_seconds": sorted(r["seconds"] for r in runs)[len(runs) // 2],
    }
    print(f"\nanalyst: {json.dumps(summary)}")
    return {"summary": summary, "cases": out}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("suite", choices=["extraction", "analyst"])
    p.add_argument("--k", type=int, default=3)
    p.add_argument("--only")
    a = p.parse_args()
    db.build()
    RESULTS.mkdir(exist_ok=True)
    result = run_extraction() if a.suite == "extraction" else asyncio.run(run_analyst(a.k, a.only))
    (RESULTS / f"{a.suite}.json").write_text(json.dumps(result, indent=1, default=str))
