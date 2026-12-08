"""Paper Trail Ledger: insider deals across hundreds of companies, as a database you can ask questions of.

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
from agents import RunHooks, Runner
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv(Path(__file__).parent / ".env")

from ledger import db, tracing  # noqa: E402
from ledger.analyst import Turn, analyst  # noqa: E402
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


app = FastAPI(title="Paper Trail Ledger", lifespan=lifespan)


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


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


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
        except Exception as e:
            response = f"Sorry, the Analyst failed: {type(e).__name__}: {str(e)[:300]}"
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
