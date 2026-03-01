# Fixed Income Bank Run Emails Consolidation Tool

Automatically fetches bank run emails, parses them with AI into structured data, and displays everything in a trader dashboard. Supports **GPT-4o, Gemini and Claude** with automatic fallback, and a market-aware scheduler tuned to when investment banks actually send their runs.

---

## How It Works

```
Bank Emails (IMAP)
      ↓
Email Fetcher  ←── market-aware scheduler (heavy morning, light afternoon)
      ↓
AI Parser  ←── GPT-4o / Gemini / Claude (primary + auto-fallback)
      ↓
SQLite Database  (normalized, full audit trail)
      ↓
Web Dashboard  (search, filter by bank / model / currency / side / date)
```

1. **Email Fetcher** connects to your mailbox via IMAP and reads emails from a dedicated bank runs folder
2. **AI Parser** sends each email body to your configured LLM — regardless of format — and gets structured JSON back. If the primary model fails, it automatically tries the next available one
3. **Database** stores normalized bond data plus an email log for auditing
4. **Dashboard** lets traders search and filter runs, see which model parsed each row, and manually paste emails for on-demand parsing

---

## Files

| File | Purpose |
|---|---|
| `backend.py` | Flask API, IMAP fetcher, multi-LLM parser, SQLite database |
| `scheduler.py` | Market-aware auto-fetch scheduler |
| `dashboard.html` | Trader-facing web UI (open directly in browser) |
| `.env.example` | Environment variable template |
| `requirements.txt` | Python dependencies |

---

## Setup

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

Or install selectively — you only need the libraries for the LLMs you plan to use:
```bash
pip install flask flask-cors python-dotenv schedule pytz requests
pip install anthropic          # for Claude
pip install openai             # for GPT-4o
pip install google-generativeai  # for Gemini
```

### 2. Configure environment
```bash
cp .env.example .env
```

Edit `.env` with your credentials. You need **at least one** LLM API key — the others are optional fallbacks:

```env
ANTHROPIC_API_KEY=sk-ant-...     # Claude
OPENAI_API_KEY=sk-...            # GPT-4o
GEMINI_API_KEY=AIza...           # Gemini

PRIMARY_LLM=gpt                  # which to try first

IMAP_HOST=imap.outlook.com
IMAP_USER=trader@yourfirm.com
IMAP_PASS=your-app-password
RUNS_FOLDER=INBOX/Runs
```

### 3. Create a mail rule
In Outlook or Gmail, create a rule to automatically move all bank run emails into a dedicated folder (e.g. `INBOX/Runs`). This is what the fetcher watches. Keeping runs isolated also prevents noise from unrelated emails being sent to the AI.

### 4. Add your banks
In `backend.py`, edit the `BANK_MAPPINGS` dict to map each bank's email domain to a display name:

```python
BANK_MAPPINGS = {
    "@jpmorgan.com":     "JP Morgan",
    "@gs.com":           "Goldman Sachs",
    "@ms.com":           "Morgan Stanley",
    # add yours here
}
```

If a sender domain isn't in the map, the tool falls back to using the raw domain name (e.g. `barclays.com`).

### 5. Run the backend
```bash
python backend.py
# API runs on http://localhost:5050
```

### 6. Open the dashboard
Open `dashboard.html` directly in your browser — no web server needed.

### 7. Run the scheduler
```bash
python scheduler.py
```

The scheduler automatically adjusts fetch frequency based on time of day (see below). Set `TIMEZONE` at the top of `scheduler.py` to match your market.

---

## Fetch Schedule

Banks send the bulk of their runs in the early morning before market open. The scheduler reflects this:

| Window | Hours (local) | Fetch every | Lookback |
|---|---|---|---|
| Pre-open | 06:00 – 08:00 | 10 min | 2 h |
| Open | 08:00 – 10:00 | 15 min | 1 h |
| Mid-morning | 10:00 – 12:00 | 30 min | 1 h |
| Afternoon | 12:00 – 17:00 | 60 min | 2 h |
| Evening / Night | 17:00 – 06:00 | Off | — |
| Weekends | — | Off | — |

Adjust the `SCHEDULE` list in `scheduler.py` to suit your timezone and trading hours. The backend also exposes `POST /api/fetch-emails` if you want to trigger a fetch manually or from an external cron job.

---

## Multi-LLM Support

Three models are supported. Configure as many as you like — the more keys you add, the more resilient the system is to outages or rate limits.

| Model | Provider | Env key |
|---|---|---|
| Claude (claude-opus-4-6) | Anthropic | `ANTHROPIC_API_KEY` |
| GPT-4o | OpenAI | `OPENAI_API_KEY` |
| Gemini 1.5 Pro | Google | `GEMINI_API_KEY` |

**Fallback logic:** The primary LLM (set via `PRIMARY_LLM`) is tried first. If it returns malformed JSON, hits a rate limit, or throws any error, the next available model is tried automatically. This means parsing keeps working even if one provider has an outage.

**Per-request override:** You can force a specific model for any single parse by passing `"llm": "gpt"` (or `"claude"` / `"gemini"`) in the request body to `POST /api/parse-email`. This is exposed in the Manual Parse modal in the dashboard.

The dashboard header shows which models are configured (lit up) and how many securities each has parsed. There is also a **filter by model** option in the sidebar to compare extraction quality across providers.

---

## API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/api/runs` | GET | Query runs with filters |
| `/api/banks` | GET | List distinct banks seen |
| `/api/summary` | GET | Stats + LLM usage breakdown |
| `/api/llm-status` | GET | Which LLMs are configured and the fallback order |
| `/api/parse-email` | POST | Manually submit an email body for parsing |
| `/api/fetch-emails` | POST | Trigger an email fetch (optionally pass `since_hours` and `llm`) |
| `/api/email-log` | GET | Audit log of all processed emails |

### Query params for `GET /api/runs`

| Param | Example | Notes |
|---|---|---|
| `bank` | `JP Morgan` | Exact match |
| `isin` | `US9128` | Partial match |
| `ticker` | `AAPL` | Partial match |
| `currency` | `USD` | Exact match |
| `side` | `two-way` | `bid`, `offer`, or `two-way` |
| `parsed_by` | `claude` | Filter by which LLM parsed the row |
| `date_from` | `2025-03-01` | ISO date |
| `date_to` | `2025-03-31` | ISO date |
| `search` | `Apple` | Free text across ISIN, ticker, description |
| `limit` | `200` | Max rows (cap: 1000) |

---

## What the AI Extracts

From any email format — pipe-delimited tables, prose, Bloomberg-style, CSV-like — the parser produces:

| Field | Example |
|---|---|
| ISIN | US912828YH91 |
| Ticker | T / UST / AAPL |
| Description | Apple 3.85% 2043 |
| Maturity | 2043-05-04 |
| Coupon | 3.85 |
| Currency | USD |
| Bid Price | 98.750 |
| Ask Price | 99.125 |
| Bid Yield | 4.250% |
| Ask Yield | 4.180% |
| Bid Spread (bps) | +145 |
| Ask Spread (bps) | +140 |
| Size | 5MM |
| Side | two-way / bid / offer |
| Parsed By | claude / gpt / gemini |

The original source line is preserved in `raw_line` for every row, so you can always audit what the AI read.

---

## Production Notes

- **Database**: SQLite works well for a single trader. For a shared team setup, replace with PostgreSQL — only the connection string in `DB_PATH` needs changing
- **Authentication**: Add session-based auth (e.g. Flask-Login) before putting this on a shared network
- **Attachments**: Extend `get_email_body()` in `backend.py` to extract text from CSV or Excel attachments if your banks send those instead of plain-text emails
- **Deduplication**: Already handled — emails are keyed by `Message-ID` header, so re-fetching the same window never double-inserts
- **LLM cost**: One API call per email. At typical run email volumes (10–30 emails/day), cost is negligible across all three providers
