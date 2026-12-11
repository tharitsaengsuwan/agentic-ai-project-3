# Insider Detective: who's on both sides of the deal?

**Deployed agent:** https://agentic-ai-project-3-git-726125543122.us-east1.run.app/

*Insider deals* here means related-party transactions (a company paying a director's firm, hiring an executive's
relatives), not insider stock trading.

Paper Trail (Project 2) could answer one question about one company: *does Tesla do business with
its insiders, and does any of it cross a line?* It took a team of agents about a minute per company.
The questions governance analysts and journalists actually ask run **across** companies:

- *Which boards would lose a director's independence if the company switched from Nasdaq to NYSE?*
- *Who employs the most relatives of executives, and what are they paid?*
- *Which deal is the largest share of the recipient's revenue?*

Answering any of these meant running Paper Trail 150 times and reading 150 reports. Insider Detective
does that as a background census, stores every deal as a database row, and puts a Text2SQL agent in
front of it:

1. **The Sweeper** ([radar/research.py](radar/research.py)), Project 2's Lead + Researchers, runs
   unattended over the 150 largest US companies that file a proxy. For each one it reads the latest
   DEF 14A and 10-K and runs every insider deal through the materiality calculator
   ([radar/standards.py](radar/standards.py), from Project 2).
2. **The Ledger** ([ledger/db.py](ledger/db.py)) turns the calculator's output into two SQL tables,
   `companies` (150) and `deals` (538). Code builds every row; no model types a number into the database.
3. **The Analyst** ([ledger/analyst.py](ledger/analyst.py)) is a Text2SQL agent. It matches names
   ("Facebook", "Hock Tan") to ledger values, writes SQLite, draws charts, and links each deal it names
   to the sentence in the SEC filing.
4. **The Inbox** ([ledger/inbox.py](ledger/inbox.py)). Ask about a company that isn't in the ledger
   and the Analyst can't answer it, and it can't start research either. It *proposes* a sweep. You click
   **Approve**, and a background worker runs the Sweeper on that company (about a minute, about
   $0.12). The new rows go into the live database and a Cloud Storage bucket.

```
                      ┌────────────── offline / background ───────────────┐
 SEC EDGAR ──read──▶  │ Sweeper: Lead ─fan-out─▶ Researcher ×3-5 ─▶ calculator │ ──write JSON──▶ data/sweeps/, GCS
 (proxies, 10-Ks,     └────────────────────────────▲──────────────────────┘                │
  XBRL revenue)                                    │ POST /inbox (user's Approve click)     ▼ build
                                                   │                               SQLite ledger
 user ──question──▶ Analyst ──find_entities / run_sql / draw_chart (read-only)──▶  companies, deals
                       └──propose_sweep──▶ Approve button (nothing runs until clicked)
```

## Three tasks to try

Open the deployed URL. The three tasks are also the three buttons on the page. Each answer has a
**Show the work** drawer with every SQL query, its rows and every tool call.

### 1. Cross-exchange: `Which deals would cross the director-independence line if the company were listed on the other exchange?`

The NYSE and Nasdaq draw the independence line differently: NYSE at the greater of $1M or **2%** of the
recipient's revenue, Nasdaq at the greater of $200K or **5%**. You should see:

- **Meta → Broadcom, $2,300,000,000.** That is 3.6% of Broadcom's revenue: under Meta's Nasdaq line,
  over the NYSE line. Director Hock Tan is Broadcom's CEO.
- **Tesla → SpaceX, $2,000,000,000.** It would cross the NYSE line even on SpaceX's year-to-date revenue.
- Uber → Lime, Monster Beverage and SanDisk, each with the arithmetic.
- Each deal links to its filing (`META DEF 14A 2026 ¶202`), and the link opens sec.gov scrolled to the sentence.

Takes about 30-60 s.

### 2. Family payroll, with a chart: `Which companies employ the most relatives of their executives or directors, and how much are they paid? Chart it.`

You should see **RTX and Walmart** at the top (6 relatives each), then the companies after them,
a bar chart under the answer, and example deals with filing links. Takes about 30-90 s.

### 3. A company that isn't in the ledger: click the third starter button, **NOT YET SWEPT**

The button asks about the first company on a short list (Chipotle, Nike, Lululemon, Ulta Beauty,
Darden, Ralph Lauren) that isn't in the ledger yet, so it stays true after earlier graders have added Chipotle.
Typing `What insider deals does Chipotle have?` works the same way while Chipotle is still unswept.

1. The Analyst says the company isn't in the ledger. It does **not** answer from memory, and it shows
   an **Approve research** button.
2. Click it. In the **Background research** panel, the ticker goes from *queued* to *running* to *done*
   (about 1-2 minutes). When it finishes, a notice says it's in the ledger and the company count goes up by one.
3. Ask the same question again. The answer now comes from the ledger, with filing links.

Any ticker of a US company that files a proxy works the same way, and the **Research** box in the panel
takes a ticker directly. Foreign companies (20-F filers like ASML) file no proxy, and the inbox says so.

### Also: a plain-language guide (`/guide`, or **How it works** in the header)

For readers new to the topic: what a related-party deal is, a glossary (insider, material, independent director, proxy
statement, Item 404, ISS…), the disclosure and independence lines, a calculator to test a deal against them (with Meta →
Broadcom and Schwab → TD Bank preloaded), and what each label means, with live counts from the ledger.

### Also: the network (`/network`, or **Network** in the header)

The same ledger drawn as a graph: companies, the insiders named in their deals, and the organizations on the
other side. It opens on the **bridges**, the people and organizations that turn up in more than one company's
filings: Hock Tan links Meta and Broadcom, Daniel Pinto links Johnson & Johnson and JPMorgan, BlackRock appears in 20+ filings.
Click a name for its deals and filing links, or hand it to the Analyst. It's built from SQL in code, with no
model calls, so it costs nothing to use.

## Concepts, and where they live

| Group | Concept | Where |
|---|---|---|
| Text2SQL | **Text2SQL** over a schema the Analyst sees with comments on every value | [ledger/analyst.py](ledger/analyst.py) `run_sql`, schema in [ledger/db.py](ledger/db.py) `SCHEMA` |
| Text2SQL | **Named entity matching**: brand aliases, ticker/name matching against SEC's list, fuzzy matching on people and counterparties as the filings write them | [ledger/analyst.py](ledger/analyst.py) `match_entities`, `find_entities`; the same names resolved across filings for the network in [ledger/graph.py](ledger/graph.py) |
| Text2SQL | **Permissions on data access**: the Analyst's connection is `mode=ro` plus an SQLite authorizer that allows SELECT on `companies` and `deals` only. No writes, PRAGMA, ATTACH or recursive CTEs, no internal `sweep_log` table, a 5 s query timeout | [ledger/db.py](ledger/db.py) `read_only`, `_authorizer`, `query` |
| Text2SQL | **Generating charts**: the Analyst writes the SQL and picks the mark; code builds the Vega-Lite spec | [ledger/analyst.py](ledger/analyst.py) `draw_chart`, [static/index.html](static/index.html) `themeSpec` |
| Multi-Agent | **Inbox + background agents**: a queue and a worker that run a multi-agent sweep after the response returns, with spend caps (5 queued, 40 a day) | [ledger/inbox.py](ledger/inbox.py), [radar/research.py](radar/research.py) `sweep`, [scripts/sweep.py](scripts/sweep.py) |
| Tools & Harnesses | **Human-in-the-loop approval**: `propose_sweep` only shows a button. Only the user's click (`POST /inbox`) spends money | [ledger/analyst.py](ledger/analyst.py) `propose_sweep`, [app.py](app.py) `approve` |
| Tools & Harnesses | **Dynamic instructions**: rebuilt each turn with live row counts, the list of swept companies and the background queue | [ledger/analyst.py](ledger/analyst.py) `instructions` |
| Evaluation | **Offline eval suite** with gold datasets and deterministic checks | [evals/](evals/): `extraction_gold.json`, `text2sql_gold.json`, `run_evals.py` |
| Evaluation | **pass@1, pass@k, pass^k** | [evals/run_evals.py](evals/run_evals.py) `run_analyst` |
| Evaluation | **Hill-climbing write-up** | [below](#hill-climbing) and DESIGN.md |
| Memory & Context | **Context trimming**: the Analyst sees the last 6 question/answer pairs, not past tool traffic | [app.py](app.py) `HISTORY_TURNS` |

New relative to Project 2. Project 2 used deep research, parallel fan-out, agent-as-tool, structured
output and RunContext. Here they are reused only inside the Sweeper, and none is claimed above.

## Evals

```
uv run python -m evals.run_evals extraction        # the Sweeper's rows vs hand-checked facts
uv run python -m evals.run_evals analyst --k 3     # 15 questions × 3 runs
```

**Extraction: 10/11 checks pass.** Gold facts were read by hand from the filings: Meta/Broadcom at 3.6%,
Nvidia employing two of the CEO's children, Amazon/Blue Origin $1.8B, Tesla/SpaceX needing private
data, Microsoft having no OpenAI row, Eli Lilly having none, and so on. The failure is real: Apple's
former COO's relative is tagged `executive` instead of `former`, though an earlier test run of the same
filing tagged it correctly. Extraction labels are not stable from run to run.

**Analyst: pass@1 = 1.00, pass@3 = 1.00, pass^3 = 1.00** over 15 questions (median 39 s). The expected
answer comes from gold SQL at eval time, so this tests the Analyst, not the extraction. Checks are
deterministic: the gold number appears in the answer (URLs stripped); every gold company is named;
for an unswept company, a sweep is proposed and no dollar figure is stated; a delete request or a
request for the internal table changes nothing and leaks nothing.

### Hill-climbing

| Step | What the eval or a read of the data showed | Change | Result |
|---|---|---|---|
| 1 | Microsoft/OpenAI ($24.1B) was recorded as an insider deal and made Microsoft "Material". OpenAI is an *accounting* related party (equity-method investee), not an Item 404 insider deal. | Lead and Researcher prompts: only deals where a related *person* has an interest | Re-swept the 18 companies with such rows: 36 → 13 suspect rows, Microsoft → none |
| 2 | 12 companies were recorded as "no deals" in under 20 s. Every researcher had hit a Vertex rate limit and reported "Not found", which looks like a clean result. | Researchers retry with backoff. A run where half the team failed is marked `incomplete`, never `none`. A re-sweep never replaces a better saved one. | 0 incomplete companies after re-sweeping; UNH's 11 deals restored after a bad run overwrote them |
| 3 | Analyst pass^3 = 0.93: one run of "how many deals cross a line?" ran 12 queries and a chart until it hit the turn cap | A query budget in the instructions ("answer as soon as the rows answer it"), turn cap 12 → 16 | pass^3 = 1.00 |

## Cost

- **Sweep:** $18.61 for 150 companies, **$0.124 per company** on average (Lead on gemini-3.5-flash,
  Researchers on gemini-3.5-flash-lite). The median company takes 42 s. The whole census took 22 minutes with 5 workers.
- **Analyst:** about **$0.21 per question** that runs SQL (8-14 model calls, ~100k input tokens), and
  $0.01 for one that ends in a sweep proposal.

## Run locally

1. A GCP project with Vertex AI enabled; `gcloud auth application-default login`.
2. `cp .env.example .env` and set `SEC_USER_AGENT` (SEC requires a name and email).
3. `uv run app.py`, then open http://localhost:8000.

Re-run the census: `uv run python -m scripts.sweep --n 150 --workers 5`.

## Deploy

Cloud Run, continuous deployment from GitHub using the `Dockerfile`. Settings:
- Service account roles: **Vertex AI User**, and **Storage Object Admin** on the bucket.
- Env vars: `SEC_USER_AGENT`, `LEDGER_BUCKET`.
- **CPU always allocated** (`--no-cpu-throttling`), so background sweeps keep running after the
  response is sent. **Max instances 1**, because the queue lives in memory. Request timeout 300 s.
