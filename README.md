<p align="center">
  <img src="docs/banner.png" alt="Leadline: the latest safe day to order long-lead equipment" width="100%">
</p>

<p align="center">
  <a href="https://youtu.be/bxzKSafjegQ"><img src="https://img.shields.io/badge/▶_Demo_video-4_min-FF0000?style=for-the-badge&logo=youtube&logoColor=white" alt="Demo video"></a>
  <a href="docs/Leadline-pitch-deck.pdf"><img src="https://img.shields.io/badge/Pitch_deck-PDF-F2A33A?style=for-the-badge&logo=adobeacrobatreader&logoColor=white" alt="Pitch deck"></a>
  <a href="https://devpost.com/software/leadline-procurement-timing-intelligence-for-data-centers"><img src="https://img.shields.io/badge/Devpost-Kaya_AI_Grand_Challenge-003E54?style=for-the-badge&logo=devpost&logoColor=white" alt="Devpost"></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <a href="https://github.com/sameer-sde/leadline/actions/workflows/tests.yml"><img src="https://github.com/sameer-sde/leadline/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/wrong_values-0-2EA44F" alt="0 wrong values">
  <img src="https://img.shields.io/badge/MCP-3_tools-7C3AED" alt="MCP: 3 tools">
  <img src="https://img.shields.io/badge/Gemini-3.5_Flash--Lite-4285F4?logo=googlegemini&logoColor=white" alt="Gemini">
  <img src="https://img.shields.io/badge/license-MIT-lightgrey" alt="MIT license">
</p>

<h3 align="center">When is the latest you can safely order long-lead equipment, and what does waiting cost?</h3>

<p align="center">
Leadline reads the vendor quote and the manufacturer manuals, and answers with dates, not guesses.<br>
Every number it uses is tied to a sentence in the source PDF, and the sentence is checked before the number is used.
</p>

Built for data center construction, where switchgear, transformers and UPS systems are quoted at 30 to 60 weeks
and a site often waits months for utility power after the equipment arrives.

> 🏆 **Kaya AI Grand Challenge** · Track 03, Vertical Agents · Student division · a suite of specialists for Amber, served over MCP

[![Watch the Leadline demo video](docs/video-thumb.png)](https://youtu.be/bxzKSafjegQ)

## ✨ Highlights

- **0 wrong values** on real vendor quotes and manuals, where the model alone output 2 (precision 100% vs 95%).
- **105/105 corrupted claims stopped**: invented quotes, wrong numbers, real quotes that say something else.
- **Every value cited**: page number and the exact sentence, verified against the PDF before it is used.
- **Knows what starts the clock**: purchase order, order acceptance, approved drawings, release to manufacture or
  deposit, and adds the drawing review rounds a quote leaves out.
- **Prices the wait**: warranty burned in storage, battery refresh charges, storage limits, month-by-month delay table.
- **Says "I don't know"**: anything unsupported goes to a person with a drafted question for the vendor.
- **Cheap and fast**: about $0.0035 (₹0.30) and 4.4 s per document with gemini-3.5-flash-lite; cost and time printed on every run.
- **Runs where your data must stay**: Gemini or OpenAI in the cloud, or local open-weight models through Ollama or llama.cpp.
- **Plugs into Amber**: three MCP tools (`quote_clock`, `holdover`, `order_window`), plus a command-line tool.
- **99 tests**, including replays of real model mistakes, and an evaluation anyone can re-run without an API key.

## 🧩 The problem

Two questions decide when a purchase order goes out, and both are answered today by someone reading PDFs by hand:

1. **When does the lead-time clock actually start?** "34 weeks" can mean 34 weeks after the purchase order, after the
   vendor accepts the order, or after drawings are approved. The drawing review rounds the spec requires are often
   *not* in the quoted lead time. A wrong reading moves the order date by months.
2. **What happens if the equipment arrives before power does?** Warranties often start at shipment, batteries need
   refresh charges every few months in storage, and switchgear stored too long needs a manufacturer check-up.
   Ordering early is not free.

Leadline answers both, and combines them into an **order window**: the earliest date worth ordering and the latest safe one.

## ⚙️ What it does

| Command | Answers | Reads |
|---|---|---|
| `leadline quote` (Quote Clock) | Latest safe PO date, worst-case timeline, slack, what to ask the vendor | Vendor quote |
| `leadline holdover` (Holdover) | Warranty left at energization, refresh charges due, storage limits crossed, cost of each month of delay | Quote terms, battery and equipment manuals |
| `leadline window` | "Commit between X and Y", or why no safe window exists and what to negotiate | Both |

The same three tools are available to any AI assistant through an MCP server (`leadline-mcp`).

### 📄 Example: a real switchboard quote

IEM's quote to Palo Alto Unified (Sep 2024) says *34 weeks*. Leadline finds that the clock starts at an agreed
contract start date, not at the PO, and that customer drawing approval is not included:

```
Status:          LATE
Latest safe PO:  2026-08-18   slack -107 days
  2026-08-18 -> 2026-09-01   10 working days  Engineer reviews drawings (not in quoted lead time) (round 1 of 2)
  2026-09-01 -> 2026-09-15   10 working days  Engineer reviews drawings (not in quoted lead time) (round 2 of 2)
  2026-09-15 -> 2026-09-29           2 weeks  Vendor revises drawings (not in quoted lead time) (round 1 of 1)
  2026-09-29 -> 2027-05-25          34 weeks  Manufacture until ready to ship
  2027-05-25 -> 2027-06-01            1 week  Transit to site
  ! The lead time starts at the vendor's order acceptance (contract start date), not at the PO ...
  [verified] trigger = order_acceptance  (p.3) "All quoted lead-times will be based on this agreed contract start date."
  Ask the vendor: Could you please confirm how long after receipt of the purchase order the contract start date is usually set ...
```

Holdover on the same quote plus EnerSys and Schneider manuals, energizing on 2028-01-01:

```
Warranty: ends 2028-03-01 (12 months after shipment); 2.0 months left after energization
Battery refresh charges due: 2027-09-01
Threshold: Stored longer than 6-12 months: perform basic level preventive maintenance ...
! Storage humidity up to 80.0% exceeds the manual's 75.0%.
Action: Shipping on or after 2028-01-01 keeps 12 months of coverage after energization: ask the vendor to hold at factory or defer shipment.
```

## 🏗️ Architecture

```mermaid
flowchart LR
    A[Amber or any MCP client] -->|quote_clock · holdover · order_window| M[Leadline MCP server]
    C[leadline CLI] --> G
    M --> G[Agent]
    subgraph Read
      P[PDF / HTML reader<br/>glyph repair] --> X[LLM extraction<br/>value + quote + page]
    end
    subgraph Verify
      X --> V1[Citation check<br/>quote is on the page]
      V1 --> V2[Support check<br/>numbers, wording,<br/>column headers, pairing]
    end
    subgraph Decide["Decide (plain code, no model)"]
      V2 -->|verified terms| Q[Quote Clock<br/>latest safe PO]
      V2 -->|verified rules| H[Holdover<br/>warranty, refresh,<br/>storage, delay table]
      Q --> W[Order window]
      H --> W
    end
    V2 -->|rejected or low confidence| HO[Handoff to a person<br/>+ question for the vendor]
    G --> P
    W --> R[Answer with evidence,<br/>confidence, cost, time]
    HO --> R
```

The model only reads. It never computes a date and never decides a value on its own: what it proposes is checked
against the document, and everything after that is deterministic code that gives the same answer every time.

### 🎯 Confidence

| Evidence | Confidence |
|---|---:|
| Quote found on the cited page and it supports the value | 0.95 |
| Quote found on another page (moved to the nearest copy) | 0.80 |
| Support came from the table header or heading just above the quote | −0.10 |
| Quote missing, not in the document, or doesn't support the value | rejected |

A result's confidence is its weakest critical field. Below 0.7, or with any rejected critical field, the result is
handed to a person with the reason and a drafted vendor question.

### 🤝 Built as a specialist for Amber

Amber runs the long project and calls specialists for jobs that need depth. Leadline is three of them:

| MCP tool | Amber asks | Leadline returns |
|---|---|---|
| `quote_clock` | "When do we have to place this PO?" | Latest safe PO date, status (on track / at risk / late), worst-case timeline, warnings, evidence, handoff |
| `holdover` | "What happens if this gear sits until energization?" | Warranty left, refresh charges, thresholds crossed, delay table, actions, cost (only from given rates) |
| `order_window` | "When should we commit?" | "Commit between X and Y", or why there is no safe window and what to negotiate |

Each answer is structured JSON, so Amber can act on it, show the evidence, or forward the vendor question.

## 🛡️ How it avoids made-up numbers

A language model is used only to *find* values. It never decides them.

1. The model proposes each value with the exact sentence (or table row) and page it came from.
2. The quote is located in the PDF text (whitespace, hyphenation, ligatures and curly quotes normalised). A quote on
   the wrong page is moved to the nearest page that has it; a quote that isn't in the document is rejected.
3. The quote must **support** the value: every number must appear in it, and the wording must match what is claimed
   ("contract start" for order acceptance, "approval drawings" for a drawings column). Table values need the column
   header above them; a refresh interval must come from the storage-time column, not the audit column next to it;
   in "18 months from delivery or 12 months from startup", each number must belong to its own start event.
4. Anything rejected or uncertain goes to a person, with a drafted question for the vendor.
5. All dates are computed by plain code: calendar days, working days with holidays, weeks, month ends.
   Ranges use the worst case.

## 🧠 What Leadline understands

**From vendor quotes:** what starts the lead time (purchase order, order acceptance or contract start date,
approved drawings, release to manufacture, deposit), the lead time and whether it ends at shipment or delivery,
when approval drawings are due, whether customer approval time is excluded, factory-loading caveats, and quote expiry.

**From manuals and warranty terms:** warranty clocks (shipment, delivery, installation, startup, sale) and
"whichever comes first / later", battery refresh intervals by storage temperature, humidity and temperature limits,
space heater requirements, storage-time thresholds that trigger maintenance or a factory check-up, and periodic
checks during storage. Rules from several documents are merged, keeping the stricter one and flagging conflicts.

**Dates:** calendar days, working days with holidays, weeks, months (clamped to month end). Ranges are planned at the
worst case, computed backwards from the on-site date and checked forwards again.

## 🏁 How it meets the judging bar

| Criterion | What Leadline does |
|---|---|
| Accuracy | Tested on 3 real vendor quotes and 4 real manuals against 39 hand-checked facts; 0 wrong values in output. |
| Customer value | Answers the procurement manager's real question (the PO date and the cost of waiting) and drafts the vendor email for what is unclear. |
| Trustworthiness | Every value cited and verified; confidence per field; anything unsupported is handed to a person, never guessed. |
| Build quality | One `pip install`, 99 tests, cost and time on every run, offline option, re-runnable evaluation. |

## 📊 Results

Run on 9 cases from 7 real public documents: three vendor quotes (IEM, Rockwell Automation, Eaton) and four
manufacturer manuals (EnerSys, Schneider Electric), with every answer checked by hand against the PDF
(`eval/gold/`, 39 facts). Full report: [`eval/RESULTS.md`](eval/RESULTS.md).

**Corrupted claims** (no model involved): each correct claim was broken the way models actually fail.

| Corruption | Stopped |
|---|---:|
| Wrong number, real quote | 28/28 |
| Invented quote | 38/38 |
| Real quote that says something else | 32/32 |
| Wrong category (PO vs contract start, shipment vs startup) | 7/7 |
| **Correct claims kept** (including correct quote on the wrong page) | **76/76** |

**Live model run**, gemini-3.5-flash-lite, 9 cases, 39 facts:

| | Model alone | Leadline |
|---|---:|---:|
| Correct facts | 35 | 35 |
| **Wrong values in output** | **2** | **0** |
| Precision | 95% | 100% |
| Recall | 92% | 90% |
| Sent to a person instead | 3 | 4 |

Both wrong values were real table rows read from the wrong column: an approval-drawings figure reported as review
time, and a battery audit interval reported as storage time. Leadline stopped both and handed those facts to a
person. The other two facts sent to a person are ones the model didn't return at all.
The raw model answers are saved in `eval/runs/`, so these numbers can be re-checked without an API key.

Building the test set also found real problems that are now handled: a warranty number paired with the wrong start
event ("18 months from delivery or 12 months from startup"), a trigger claimed from a sentence that only mentions
approval, and a PDF that stores "ti" and "ft" as broken glyphs (`lead-Ɵmes`, `aŌer`).

Speed and cost: 4.4 s per document, about 7,000 input and 560 output tokens per document, which is about $0.0035 per document
at Gemini 3.5 Flash-Lite's list price ($0.30 input, $2.50 output per million tokens). An Order window run on a quote and two
manuals makes four model calls (quote terms, then rules from each document): about 18 s and $0.015.

## 🚀 Setup

Python 3.11 or newer.

```bash
git clone https://github.com/sameer-sde/leadline.git
cd leadline
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -q
```

On a fresh clone, 78 tests run and 13 are skipped, because the real-document tests need the PDFs.
After `python scripts/fetch_docs.py` (below), all 99 run.

Choose a model. Leadline talks to any OpenAI-compatible endpoint:

| Provider | Set | Runs |
|---|---|---|
| Gemini (used for the results above) | `LEADLINE_PROVIDER=gemini`, `GEMINI_API_KEY`, optionally `LEADLINE_MODEL=gemini-3.5-flash-lite` | Cloud |
| OpenAI | `LEADLINE_PROVIDER=openai`, `OPENAI_API_KEY` | Cloud |
| Ollama | `LEADLINE_PROVIDER=ollama`, `LEADLINE_MODEL=qwen2.5:7b` | On your machine, no data leaves it |
| llama.cpp server | `LEADLINE_PROVIDER=llamacpp` (`LEADLINE_BASE_URL` to change the port) | On your machine |

The cost of gemini-3.5-flash-lite is built in. For other cloud models, set `LEADLINE_PRICE_IN` and `LEADLINE_PRICE_OUT`
(USD per million tokens). Local models cost nothing per call.
Every result prints the model used, whether it ran locally, the time taken and the cost.

Get the documents (they are public, but not stored in this repo):

```bash
python scripts/fetch_docs.py
```

Some sites block scripts. For any line marked FAIL, open the URL in a browser, save the file to the path shown,
and run the script again.

## 💻 Usage

```bash
leadline quote data/docs/quote/palo-alto-iem-switchboard.pdf --item switchboard \
  --on-site 2027-06-01 --review "10 working days" --rounds 1 --transit "1 week"

leadline holdover data/docs/quote/palo-alto-iem-switchboard.pdf \
  data/docs/battery/enersys-opzv-iom-amer.pdf data/docs/switchgear/schneider-sureset-storage.pdf \
  --equipment "UPS with VRLA battery strings" --ship 2027-03-01 --on-site 2027-03-15 \
  --energize 2028-01-01 --temp 25 --humidity 80

leadline window data/docs/quote/palo-alto-iem-switchboard.pdf data/docs/battery/enersys-opzv-iom-amer.pdf \
  --energize 2028-01-01 --on-site 2027-06-01 --review "10 working days" --rounds 1 --transit "1 week"
```

Add `--json` for the full result, including every piece of evidence.
Holdover prices only what you give it (`--refresh-usd`, `--storage-usd-month`, `--checkup-usd`); anything else is
listed as unpriced rather than estimated.

### 🔌 As an MCP server

```bash
leadline-mcp            # stdio, for Claude Desktop, Claude Code and other MCP clients
leadline-mcp --http     # streamable HTTP
```

Tools: `quote_clock`, `holdover`, `order_window`.

### 🧪 Evaluation

Needs the documents from `scripts/fetch_docs.py`. No API key is needed for the first two.

```bash
python scripts/eval.py adversarial   # corrupted-claims test, no model needed
python scripts/eval.py replay        # re-score saved model runs, no key needed
python scripts/eval.py live          # run the configured model on every document and save its answers
```

## ⚠️ Limits

- Text PDFs, HTML and plain text only. Scanned PDFs (no text layer) and Word files are not read yet.
- The gold set is small: 9 cases from 7 documents. More quotes would make the numbers stronger.
- Local models (Ollama, llama.cpp) are supported but have not yet been scored on the test set; the results above are Gemini's.
- Leadline doesn't know a vendor's current factory backlog. When a quote says lead times depend on factory loading,
  it says so and asks for confirmation.
- It is a planning aid. A person should confirm any date before a purchase order is placed.

## 📁 Project layout

```
leadline/
  pdf_reader.py      PDF, HTML and text into pages
  citations.py       find a quote on a page, tolerant of PDF text quirks
  evidence.py        does the quote support the value?
  extract_quote.py   quote terms from the model, verified
  extract_rules.py   storage and warranty rules from manuals, verified
  quote_clock.py     latest safe PO date (deterministic)
  holdover.py        warranty, refresh, storage thresholds, delay simulation (deterministic)
  workdays.py        calendar and working-day arithmetic
  agent.py           ties extraction, checks and engines together; builds the handoff
  llm.py             OpenAI-compatible client with usage, latency and cost
  cli.py, mcp_server.py
eval/                gold answers, saved model runs, results
scripts/             document download, evaluation, demo
tests/               99 tests, including replays of real model mistakes
```

## 👥 Team

| Name | College | Course |
|---|---|---|
| Sameer Ahmed | Osmania University, Hyderabad | B.Tech CSE, 3rd year |
| Bhukya Narender | Indian Institute of Technology Jodhpur | B.Tech Materials Engineering, 3rd year |
| Sumaiah | Gokaraju Lailavathi Engineering College, Hyderabad | B.Tech CSE, 3rd year |
| B. Shiva Pushpa Anjali | Gokaraju Lailavathi Engineering College, Hyderabad | B.Tech CSE, 3rd year |

## 📜 License

MIT
