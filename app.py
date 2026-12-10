"""Insider Detective: insider deals across hundreds of companies, as a database you can ask questions of.

  Sweeper  (radar/research.py)  Project 2's research team, run unattended over many companies.
  Ledger   (ledger/db.py)       its findings as SQL tables, read-only to the Analyst.
  Analyst  (ledger/analyst.py)  Text2SQL agent: entity matching, SQL, charts, and sweep proposals.
  Inbox    (ledger/inbox.py)    background worker that sweeps companies a user approved.
"""

import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from agents import MaxTurnsExceeded, RunHooks, Runner
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv(Path(__file__).parent / ".env")

from ledger import db, graph, tracing  # noqa: E402
from ledger.analyst import Turn, analyst, link_sources  # noqa: E402
from ledger.inbox import RUNTIME_DIR, Inbox, restore  # noqa: E402

STATIC = Path(__file__).parent / "static"
HISTORY_TURNS = 6  # context trimming: the Analyst sees the last 6 question/answer pairs, not the tool traffic
inbox = Inbox()


@asynccontextmanager
async def lifespan(app: FastAPI):
    restored = restore()
    n = db.build([RUNTIME_DIR])
    print(f"ledger: {n} companies ({restored} added at runtime, from Cloud Storage)", flush=True)
    tracing.setup()
    inbox.start()
    yield


app = FastAPI(title="Insider Detective", lifespan=lifespan)


class Recorder(RunHooks):
    def __init__(self):
        self.calls: list[dict] = []

    async def on_tool_end(self, context, agent, tool, result):
        import json

        try:
            args = json.loads(getattr(context, "tool_arguments", "") or "{}")
        except ValueError:
            args = {}
        self.calls.append({"agent": agent.name, "name": tool.name, "args": args, "result": str(result)[:3000]})


sessions: dict[str, list[dict]] = {}  # session_id -> [{role, content}], trimmed


def partial_answer(turn: Turn, rows: int = 15) -> str:
    """When the Analyst runs out of turns: the last query that worked, as a table, with a plain note."""
    ok = [q for q in turn.queries if "error" not in q and q.get("rows")]
    note = ("_The Analyst ran out of steps before writing an answer. These are the rows from the last query "
            "that worked; **Show the work** has every query. Try asking a narrower question._")
    if not ok:
        return "The Analyst ran out of steps before finding an answer. Try asking a narrower question, e.g. about one company or one kind of deal."
    q = ok[-1]

    def cell(v):
        if isinstance(v, float):
            v = f"{v:,.0f}" if abs(v) >= 1000 else f"{v:.4g}"
        return str(v if v is not None else "").replace("|", "/").replace("\n", " ")[:80]

    lines = ["| " + " | ".join(q["columns"]) + " |", "|" + "---|" * len(q["columns"])]
    lines += ["| " + " | ".join(cell(v) for v in r) + " |" for r in q["rows"][:rows]]
    more = f"\n\n_…and {len(q['rows']) - rows} more rows._" if len(q["rows"]) > rows else ""
    return f"{note}\n\n" + "\n".join(lines) + more


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/guide")
def guide_page():
    return FileResponse(STATIC / "guide.html", headers={"Cache-Control": "no-cache"})


@app.get("/counts")
def counts():
    """How many deals and companies carry each label, for the guide page."""
    con = db.read_only()
    try:
        deals = dict(con.execute("SELECT independence_result, COUNT(*) FROM deals GROUP BY 1").fetchall())
        verdicts = dict(con.execute("SELECT verdict, COUNT(*) FROM companies GROUP BY 1").fetchall())
    finally:
        con.close()
    stats = db.stats()
    return {**stats, "deals_total": stats["deals"], "deals": deals, "verdicts": verdicts}


@app.get("/network")
def network_page():
    return FileResponse(STATIC / "network.html", headers={"Cache-Control": "no-cache"})


@app.get("/graph")
def graph_data():
    """Companies, insiders and outside organizations linked by their deals. Plain SQL, no model calls."""
    return graph.build()


@app.post("/chat")
async def chat(request: ChatRequest):
    """Project 1's shape (response, session_id, tool_calls), plus what the page draws."""
    session_id = request.session_id or str(uuid.uuid4())
    history = sessions.setdefault(session_id, [])
    turn = Turn(inbox=inbox)
    hooks = Recorder()
    t0 = time.monotonic()
    messages = history[-2 * HISTORY_TURNS:] + [{"role": "user", "content": request.message}]
    with tracing.span("analyst_turn", session_id=session_id, question=request.message):
        try:
            result = await Runner.run(analyst, messages, context=turn, hooks=hooks, max_turns=16)
            response = str(result.final_output)
        except MaxTurnsExceeded:
            # Out of turns: show what the queries found rather than an error
            response = partial_answer(turn)
        except Exception as e:
            response = f"Sorry, the Analyst failed: {type(e).__name__}: {str(e)[:300]}"
    response = link_sources(response)
    history += [{"role": "user", "content": request.message}, {"role": "assistant", "content": response}]
    del history[:-2 * HISTORY_TURNS]
    return {
        "response": response,
        "session_id": session_id,
        "tool_calls": hooks.calls,
        "queries": turn.queries,
        "charts": turn.charts,
        "proposals": turn.proposals,
        "seconds": round(time.monotonic() - t0, 1),
    }


class SweepRequest(BaseModel):
    ticker: str


@app.post("/inbox")
async def approve(request: SweepRequest):
    """The user's Approve click: the only way a company enters the background queue."""
    return await inbox.request(request.ticker.strip().upper())


@app.get("/inbox")
def jobs():
    return {"jobs": inbox.list()}


@app.get("/stats")
def stats():
    return db.stats()


# Well-known US proxy filers left out of the seed sweep, for the "not yet swept" starter button
DEMO_UNSWEPT = [("CMG", "Chipotle"), ("NKE", "Nike"), ("LULU", "Lululemon"), ("ULTA", "Ulta Beauty"),
("DRI", "Darden Restaurants"), ("RL", "Ralph Lauren")]


@app.get("/demo")
def demo():
    """The first demo company that is neither in the ledger nor in the background queue."""
    con = db.read_only()
    try:
        swept = {r[0] for r in con.execute("SELECT ticker FROM companies")}
    finally:
        con.close()
    for ticker, name in DEMO_UNSWEPT:
        if ticker not in swept and not inbox.status_of(ticker):
            return {"ticker": ticker, "name": name}
    return {}


@app.post("/clear")
def clear(session_id: str | None = None):
    sessions.pop(session_id, None)
    return {"status": "ok"}


@app.get("/health")
def health():
    return {"ok": True, **db.stats()}


if __name__ == "__main__":
    import os

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", 8000)))
