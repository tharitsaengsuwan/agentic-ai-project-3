"""Bulk census: run the Sweeper over the largest US-listed companies that file a proxy (DEF 14A).

    uv run python -m scripts.sweep --n 150 --workers 5          # writes data/sweeps/TICKER.json
    uv run python -m scripts.sweep --tickers META,TSLA --force  # re-sweep specific companies

Skips companies already swept unless --force. Foreign private issuers (20-F filers like ASML,
Toyota) file no proxy and are skipped, as is any company whose latest proxy is over 18 months old.
"""

import argparse
import asyncio
import datetime as dt
import json
import time

from dotenv import load_dotenv

from radar import edgar
from radar.research import latest_filings, sweep
from ledger.db import SWEEPS, cost_usd

load_dotenv(edgar.ROOT / ".env")


async def eligible(ticker: str) -> bool:
    filings = await latest_filings(ticker)
    proxy = filings.get("DEF 14A")
    if not proxy:
        return False
    return dt.date.fromisoformat(proxy["filed"]) > dt.date.today() - dt.timedelta(days=548)


async def main(n: int, workers: int, tickers: list[str] | None, force: bool):
    SWEEPS.mkdir(parents=True, exist_ok=True)
    if tickers:
        todo = tickers
    else:
        todo, seen_cik = [], set()
        for row in edgar.universe():
            if len(todo) >= n:
                break
            if row["cik"] in seen_cik:  # GOOGL / GOOG, BRK-A / BRK-B: one company
                continue
            seen_cik.add(row["cik"])
            if await eligible(row["ticker"]):
                todo.append(row["ticker"])
            else:
                print(f"skip {row['ticker']}: no recent DEF 14A")
    todo = [t for t in todo if force or not (SWEEPS / f"{t}.json").exists()]
    print(f"{len(todo)} companies to sweep with {workers} workers")

    queue: asyncio.Queue = asyncio.Queue()
    for t in todo:
        queue.put_nowait(t)
    spent = [0.0]
    t0 = time.monotonic()

    async def worker():
        while not queue.empty():
            ticker = queue.get_nowait()
            try:
                result = await sweep(ticker)
            except Exception as e:
                print(f"FAIL {ticker}: {type(e).__name__}: {e}")
                continue
            old = SWEEPS / f"{ticker}.json"
            if old.exists() and result["error"] and len(json.loads(old.read_text())["assessments"]) > len(result["assessments"]):
                print(f"keep  {ticker}: the new run ({result['error']}) found less than the saved one")
                continue
            old.write_text(json.dumps(result, indent=1, default=str))
            for f in result["filings"].values():  # free the parsed filing: 150 proxies don't fit in memory
                edgar._doc_cache.pop(f["url"], None)
            c = cost_usd(result["usage"])
            spent[0] += c
            print(f"{ticker:6} {result['verdict']:20} deals={len(result['assessments']):2} {result['seconds']:5.0f}s "
                  f"${c:.3f}  total ${spent[0]:.2f}  {time.monotonic() - t0:5.0f}s  {result['error'] or ''}", flush=True)

    await asyncio.gather(*(worker() for _ in range(workers)))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=150)
    p.add_argument("--workers", type=int, default=5)
    p.add_argument("--tickers")
    p.add_argument("--force", action="store_true")
    a = p.parse_args()
    asyncio.run(main(a.n, a.workers, a.tickers.split(",") if a.tickers else None, a.force))
