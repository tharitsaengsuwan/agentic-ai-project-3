"""The inbox: companies a user approved for research, swept one at a time by a background agent team.

The Analyst can only *propose* a sweep (ledger/analyst.py: propose_sweep). The page shows an Approve
button, and only POST /inbox, from that click, puts a company in the queue. A worker task takes
companies off the queue, runs the Sweeper (radar/research.py), and writes the result:
  - into the live SQLite ledger, so the next question can use it;
  - as JSON to a Cloud Storage bucket (LEDGER_BUCKET), so it survives a restart or a redeploy.

Spend is capped: at most QUEUE_LIMIT companies waiting, and DAILY_LIMIT sweeps a day.
"""

import asyncio
import datetime as dt
import json
import os
import time
from pathlib import Path

from ledger import db
from radar import edgar
from radar.research import latest_filings, sweep

RUNTIME_DIR = Path("/tmp/sweeps")
QUEUE_LIMIT = 5
DAILY_LIMIT = 40


def _bucket():
    name = os.environ.get("LEDGER_BUCKET")
    if not name:
        return None
    from google.cloud import storage

    return storage.Client().bucket(name)


def restore() -> int:
    """At startup: fetch sweeps added at runtime by earlier instances. Returns how many."""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    bucket = _bucket()
    if not bucket:
        return 0
    n = 0
    for blob in bucket.list_blobs(prefix="sweeps/"):
        if blob.name.endswith(".json"):
            blob.download_to_filename(RUNTIME_DIR / Path(blob.name).name)
            n += 1
    return n


class Inbox:
    def __init__(self):
        self.jobs: dict[str, dict] = {}  # ticker -> job, newest last
        self.queue: asyncio.Queue = asyncio.Queue()
        self.worker: asyncio.Task | None = None
        self.today = (dt.date.today(), 0)

    def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self._work())

    def status_of(self, ticker: str) -> str | None:
        job = self.jobs.get(ticker.upper())
        return job["status"] if job and job["status"] in ("queued", "running") else None

    def summary(self) -> str:
        active = [f"{j['ticker']} ({j['status']})" for j in self.jobs.values() if j["status"] in ("queued", "running")]
        done = [j["ticker"] for j in self.jobs.values() if j["status"] == "done"]
        return (", ".join(active) or "empty") + (f"; added this session: {', '.join(done)}" if done else "")

    def list(self) -> list[dict]:
        return list(reversed(self.jobs.values()))

    async def request(self, ticker: str) -> dict:
        """Called only from the user's Approve click."""
        matches = edgar.find_company(ticker)
        if not matches or matches[0]["ticker"].upper() != ticker.upper():
            return {"error": f"{ticker} is not a listed SEC filer."}
        company = matches[0]
        if self.status_of(company["ticker"]):
            return {"error": f"{company['ticker']} is already in the queue."}
        if sum(j["status"] == "queued" for j in self.jobs.values()) >= QUEUE_LIMIT:
            return {"error": f"The queue is full ({QUEUE_LIMIT} waiting). Try again in a few minutes."}
        day, count = self.today
        if day != dt.date.today():
            day, count = dt.date.today(), 0
        if count >= DAILY_LIMIT:
            return {"error": f"Today's limit of {DAILY_LIMIT} new companies is used up."}
        try:  # same request latest_filings makes (cached), but here a failure is reported, not read as "no proxy"
            await edgar.list_filings(int(company["cik"]), ["DEF 14A"], limit=1)
        except Exception as e:
            print(f"inbox: EDGAR lookup for {company['ticker']} failed: {e!r}", flush=True)
            return {"error": f"Couldn't reach SEC EDGAR to check {company['name']}'s filings ({e}). Nothing was swept."}
        filings = await latest_filings(company["ticker"])
        if "DEF 14A" not in filings:
            return {"error": f"{company['name']} files no proxy statement (DEF 14A), so there is nothing to sweep. "
                             "Foreign companies file a 20-F instead."}
        self.today = (day, count + 1)
        job = {"ticker": company["ticker"], "name": company["name"], "status": "queued",
               "requested_at": time.strftime("%H:%M:%S"), "proxy_filed": filings["DEF 14A"]["filed"]}
        self.jobs.pop(company["ticker"], None)
        self.jobs[company["ticker"]] = job
        self.queue.put_nowait(company["ticker"])
        return job

    async def _work(self):
        while True:
            ticker = await self.queue.get()
            job = self.jobs[ticker]
            job["status"], job["started"] = "running", time.monotonic()
            try:
                result = await sweep(ticker)
                result["requested_by"] = "inbox"
                text = json.dumps(result, default=str)
                (RUNTIME_DIR / f"{ticker}.json").write_text(text)
                con = db.writer()
                try:
                    db.insert_sweep(con, result, "inbox")
                finally:
                    con.close()
                bucket = _bucket()
                if bucket:
                    await asyncio.to_thread(bucket.blob(f"sweeps/{ticker}.json").upload_from_string, text, "application/json")
                for f in result["filings"].values():
                    edgar._doc_cache.pop(f["url"], None)
                job.update(status="done", verdict=result["verdict"], deals=len(result["assessments"]),
                           seconds=result["seconds"], cost_usd=db.cost_usd(result["usage"]))
            except Exception as e:
                job.update(status="failed", error=f"{type(e).__name__}: {str(e)[:200]}")
            job.pop("started", None)
