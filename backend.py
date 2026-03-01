"""
Fixed Income Runs Consolidation Tool - Backend
==============================================
Multi-LLM parser: Claude, GPT-4o, and Gemini with automatic fallback.
Fetches bank run emails via IMAP, normalises data, exposes REST API.

Install:
    pip install anthropic openai google-generativeai flask flask-cors python-dotenv
"""

import imaplib
import email
import json
import sqlite3
import os
import re
import logging
from datetime import datetime, timedelta
from email.header import decode_header

from flask import Flask, jsonify, request
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

DB_PATH = os.getenv("DB_PATH", "runs.db")


# ─────────────────────────────────────────────────────────────
#  DATABASE
# ─────────────────────────────────────────────────────────────

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            bank        TEXT    NOT NULL,
            email_from  TEXT,
            email_date  TEXT,
            isin        TEXT,
            ticker      TEXT,
            description TEXT,
            maturity    TEXT,
            coupon      REAL,
            currency    TEXT    DEFAULT 'USD',
            bid_price   REAL,
            ask_price   REAL,
            bid_yield   REAL,
            ask_yield   REAL,
            bid_spread  REAL,
            ask_spread  REAL,
            size        TEXT,
            side        TEXT,
            raw_line    TEXT,
            parsed_at   TEXT    NOT NULL,
            email_id    TEXT,
            parsed_by   TEXT    -- which LLM did the parsing
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email_id    TEXT UNIQUE,
            bank        TEXT,
            subject     TEXT,
            received_at TEXT,
            status      TEXT,
            note        TEXT,
            parsed_by   TEXT
        )
    """)
    conn.commit()
    conn.close()
    logger.info("Database ready at %s", DB_PATH)


def save_runs(runs: list, bank: str, email_from: str,
              email_date: str, email_id: str, parsed_by: str):
    conn = sqlite3.connect(DB_PATH)
    now = datetime.utcnow().isoformat()
    n = 0
    for r in runs:
        try:
            conn.execute("""
                INSERT INTO runs
                    (bank, email_from, email_date, isin, ticker, description,
                     maturity, coupon, currency, bid_price, ask_price,
                     bid_yield, ask_yield, bid_spread, ask_spread,
                     size, side, raw_line, parsed_at, email_id, parsed_by)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                bank, email_from, email_date,
                r.get("isin"), r.get("ticker"), r.get("description"),
                r.get("maturity"), r.get("coupon"), r.get("currency", "USD"),
                r.get("bid_price"), r.get("ask_price"),
                r.get("bid_yield"), r.get("ask_yield"),
                r.get("bid_spread"), r.get("ask_spread"),
                r.get("size"), r.get("side"), r.get("raw_line"),
                now, email_id, parsed_by,
            ))
            n += 1
        except Exception as e:
            logger.error("Row insert error: %s | %s", e, r)
    conn.commit()
    conn.close()
    logger.info("Saved %d runs from %s (via %s)", n, bank, parsed_by)


# ─────────────────────────────────────────────────────────────
#  MULTI-LLM PARSER
# ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a Fixed Income data extraction specialist.
Parse the bank run email and extract every bond or security mentioned.

Return ONLY a valid JSON array — no explanation, no markdown fences, no extra text.

Each element must have these fields (null if unknown):
{
  "isin":        string|null,    // e.g. "US912828YH91"
  "ticker":      string|null,    // e.g. "T", "UST", "AAPL"
  "description": string|null,    // e.g. "Apple 3.85% 2043"
  "maturity":    string|null,    // e.g. "2043-05-04"
  "coupon":      number|null,    // e.g. 3.85
  "currency":    string,         // e.g. "USD"
  "bid_price":   number|null,    // clean price e.g. 98.75
  "ask_price":   number|null,
  "bid_yield":   number|null,    // percentage e.g. 4.25
  "ask_yield":   number|null,
  "bid_spread":  number|null,    // basis points
  "ask_spread":  number|null,
  "size":        string|null,    // e.g. "5MM"
  "side":        string,         // "bid", "offer", or "two-way"
  "raw_line":    string          // original source line
}

Rules:
- "98.50 / 98.75" means bid 98.50, ask 98.75
- Yields are percentages; spreads are basis points
- Extract ALL securities, even one-sided
- Never fabricate — use null when uncertain
"""

def _clean_json(raw: str) -> list:
    """Strip markdown fences and parse JSON."""
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\s*```$", "", raw, flags=re.MULTILINE)
    return json.loads(raw.strip())


def _user_message(email_body: str, bank: str) -> str:
    return (
        f"Bank: {bank}\n\nEmail body:\n---\n{email_body[:8000]}\n---\n\n"
        "Extract all bond/security runs from the above email."
    )


# ── Claude ───────────────────────────────────────────────────
def parse_with_claude(email_body: str, bank: str) -> list:
    import anthropic
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    resp = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _user_message(email_body, bank)}],
    )
    return _clean_json(resp.content[0].text)


# ── GPT-4o ───────────────────────────────────────────────────
def parse_with_gpt(email_body: str, bank: str) -> list:
    from openai import OpenAI
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    resp = client.chat.completions.create(
        model="gpt-4o",
        temperature=0,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": _user_message(email_body, bank)},
        ],
    )
    return _clean_json(resp.choices[0].message.content)


# ── Gemini ───────────────────────────────────────────────────
def parse_with_gemini(email_body: str, bank: str) -> list:
    import google.generativeai as genai
    genai.configure(api_key=os.environ["GEMINI_API_KEY"])
    model = genai.GenerativeModel(
        model_name="gemini-1.5-pro",
        system_instruction=SYSTEM_PROMPT,
    )
    resp = model.generate_content(_user_message(email_body, bank))
    return _clean_json(resp.text)


# ── Registry & Router ─────────────────────────────────────────

LLM_PARSERS = {
    "claude": parse_with_claude,
    "gpt":    parse_with_gpt,
    "gemini": parse_with_gemini,
}

def available_llms() -> list:
    """Return list of LLMs with API keys configured."""
    out = []
    if os.getenv("ANTHROPIC_API_KEY"): out.append("claude")
    if os.getenv("OPENAI_API_KEY"):    out.append("gpt")
    if os.getenv("GEMINI_API_KEY"):    out.append("gemini")
    return out


def parse_run_with_ai(email_body: str, bank: str,
                      preferred: str = None) -> tuple:
    """
    Try the preferred LLM first, then fall back through remaining available ones.
    Returns (runs: list, llm_name_used: str).
    """
    order = available_llms()
    if not order:
        logger.error("No LLM API keys configured.")
        return [], "none"

    # Put preferred provider first
    preferred = preferred or os.getenv("PRIMARY_LLM", order[0])
    if preferred in order:
        order = [preferred] + [x for x in order if x != preferred]

    for llm in order:
        try:
            logger.info("Parsing with %s…", llm)
            runs = LLM_PARSERS[llm](email_body, bank)
            logger.info("%s extracted %d securities", llm, len(runs))
            return runs, llm
        except json.JSONDecodeError as e:
            logger.warning("%s returned bad JSON (%s) — trying next", llm, e)
        except KeyError:
            logger.warning("No API key for %s — skipping", llm)
        except Exception as e:
            logger.warning("%s failed (%s) — trying next", llm, e)

    logger.error("All LLMs failed for %s email", bank)
    return [], "none"


# ─────────────────────────────────────────────────────────────
#  EMAIL FETCHER (IMAP)
# ─────────────────────────────────────────────────────────────

BANK_MAPPINGS = {
    "@jpmorgan.com":      "JP Morgan",
    "@gs.com":            "Goldman Sachs",
    "@ms.com":            "Morgan Stanley",
    "@citi.com":          "Citi",
    "@hsbc.com":          "HSBC",
    "@barclays.com":      "Barclays",
    "@bofa.com":          "Bank of America",
    "@ubs.com":           "UBS",
    "@db.com":            "Deutsche Bank",
    "@credit-suisse.com": "Credit Suisse",
    # Add your banks here
}

def identify_bank(sender: str) -> str:
    s = sender.lower()
    for domain, name in BANK_MAPPINGS.items():
        if domain in s:
            return name
    m = re.search(r"@([\w.-]+)", s)
    return m.group(1) if m else sender

def decode_mime_str(s) -> str:
    parts = decode_header(s)
    out = []
    for part, enc in parts:
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(part)
    return " ".join(out)

def get_email_body(msg) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if (part.get_content_type() == "text/plain"
                    and "attachment" not in str(part.get("Content-Disposition", ""))):
                try:
                    body += part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace")
                except Exception:
                    pass
    else:
        try:
            body = msg.get_payload(decode=True).decode(
                msg.get_content_charset() or "utf-8", errors="replace")
        except Exception:
            pass
    return body


def fetch_and_process_emails(since_hours: int = 4, preferred_llm: str = None):
    IMAP_HOST   = os.getenv("IMAP_HOST", "imap.gmail.com")
    IMAP_USER   = os.getenv("IMAP_USER")
    IMAP_PASS   = os.getenv("IMAP_PASS")
    RUNS_FOLDER = os.getenv("RUNS_FOLDER", "INBOX/BankRuns")

    if not IMAP_USER or not IMAP_PASS:
        logger.error("IMAP credentials missing"); return

    db = sqlite3.connect(DB_PATH)
    try:
        mail = imaplib.IMAP4_SSL(IMAP_HOST)
        mail.login(IMAP_USER, IMAP_PASS)
        mail.select(RUNS_FOLDER)

        since = (datetime.utcnow() - timedelta(hours=since_hours)).strftime("%d-%b-%Y")
        _, ids = mail.search(None, f"SINCE {since}")
        email_ids = ids[0].split()
        logger.info("Found %d emails since %s", len(email_ids), since)

        for eid in email_ids:
            _, data = mail.fetch(eid, "(RFC822)")
            msg = email.message_from_bytes(data[0][1])

            uid     = msg.get("Message-ID", eid.decode())
            subject = decode_mime_str(msg.get("Subject", ""))
            sender  = msg.get("From", "")
            date_s  = msg.get("Date", "")
            bank    = identify_bank(sender)

            if db.execute("SELECT id FROM email_log WHERE email_id=?", (uid,)).fetchone():
                logger.info("Already processed: %s", subject)
                continue

            body = get_email_body(msg)
            if not body.strip():
                db.execute("INSERT OR IGNORE INTO email_log VALUES (null,?,?,?,?,?,?,?)",
                           (uid, bank, subject, date_s, "skipped", "Empty body", None))
                db.commit()
                continue

            logger.info("Processing [%s] %s", bank, subject)
            runs, used_llm = parse_run_with_ai(body, bank, preferred=preferred_llm)

            if runs:
                save_runs(runs, bank, sender, date_s, uid, used_llm)
                status = "parsed"
                note   = f"{len(runs)} securities via {used_llm}"
            else:
                status   = "failed"
                note     = "All LLMs returned no data"
                used_llm = None

            db.execute("INSERT OR IGNORE INTO email_log VALUES (null,?,?,?,?,?,?,?)",
                       (uid, bank, subject, date_s, status, note, used_llm))
            db.commit()

        mail.logout()
    except Exception as e:
        logger.error("Email fetch error: %s", e)
    finally:
        db.close()


# ─────────────────────────────────────────────────────────────
#  REST API
# ─────────────────────────────────────────────────────────────

app = Flask(__name__)
CORS(app)


@app.route("/api/runs", methods=["GET"])
def get_runs():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    where, params = [], []

    for col in ["bank", "currency", "side", "parsed_by"]:
        if v := request.args.get(col):
            where.append(f"{col} = ?"); params.append(v)
    for col in ["isin", "ticker"]:
        if v := request.args.get(col):
            where.append(f"{col} LIKE ?"); params.append(f"%{v}%")
    if v := request.args.get("date_from"):
        where.append("email_date >= ?"); params.append(v)
    if v := request.args.get("date_to"):
        where.append("email_date <= ?"); params.append(v)
    if v := request.args.get("search"):
        where.append("(description LIKE ? OR ticker LIKE ? OR isin LIKE ?)")
        params += [f"%{v}%"] * 3

    wc    = f"WHERE {' AND '.join(where)}" if where else ""
    limit = min(int(request.args.get("limit", 200)), 1000)
    rows  = conn.execute(
        f"SELECT * FROM runs {wc} ORDER BY parsed_at DESC LIMIT {limit}", params
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/banks", methods=["GET"])
def get_banks():
    conn = sqlite3.connect(DB_PATH)
    banks = [r[0] for r in conn.execute(
        "SELECT DISTINCT bank FROM runs ORDER BY bank"
    ).fetchall()]
    conn.close()
    return jsonify(banks)


@app.route("/api/summary", methods=["GET"])
def get_summary():
    conn = sqlite3.connect(DB_PATH)
    today = datetime.utcnow().date().isoformat()
    total   = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    today_n = conn.execute("SELECT COUNT(*) FROM runs WHERE date(parsed_at)=?", (today,)).fetchone()[0]
    banks_n = conn.execute("SELECT COUNT(DISTINCT bank) FROM runs").fetchone()[0]
    emails  = conn.execute("SELECT COUNT(*) FROM email_log WHERE status='parsed'").fetchone()[0]
    llm_counts = dict(conn.execute(
        "SELECT parsed_by, COUNT(*) FROM runs WHERE parsed_by IS NOT NULL GROUP BY parsed_by"
    ).fetchall())
    conn.close()
    return jsonify({
        "total_runs":    total,
        "today_runs":    today_n,
        "banks_seen":    banks_n,
        "emails_parsed": emails,
        "llm_usage":     llm_counts,
        "available_llms": available_llms(),
        "primary_llm":   os.getenv("PRIMARY_LLM", (available_llms() or ["none"])[0]),
    })


@app.route("/api/parse-email", methods=["POST"])
def parse_email_manual():
    data       = request.json or {}
    bank       = data.get("bank", "Unknown")
    email_body = data.get("email_body", "")
    llm        = data.get("llm")          # optional: "claude", "gpt", "gemini"

    if not email_body:
        return jsonify({"error": "email_body required"}), 400

    runs, used = parse_run_with_ai(email_body, bank, preferred=llm)
    if runs:
        fid = f"manual-{datetime.utcnow().isoformat()}"
        save_runs(runs, bank, "manual", datetime.utcnow().isoformat(), fid, used)
        return jsonify({"parsed": len(runs), "parsed_by": used, "runs": runs})

    return jsonify({"error": "No securities extracted"}), 422


@app.route("/api/fetch-emails", methods=["POST"])
def trigger_fetch():
    body  = request.json or {}
    hours = int(body.get("since_hours", 4))
    llm   = body.get("llm")
    fetch_and_process_emails(since_hours=hours, preferred_llm=llm)
    return jsonify({"status": "done"})


@app.route("/api/email-log", methods=["GET"])
def email_log():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM email_log ORDER BY received_at DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/llm-status", methods=["GET"])
def llm_status():
    key_map = {
        "claude": "ANTHROPIC_API_KEY",
        "gpt":    "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
    }
    status = {name: ("configured" if os.getenv(key) else "no_key")
              for name, key in key_map.items()}
    return jsonify({
        "llms":           status,
        "primary":        os.getenv("PRIMARY_LLM", (available_llms() or ["none"])[0]),
        "fallback_order": available_llms(),
    })


if __name__ == "__main__":
    init_db()
    logger.info("LLMs available: %s", available_llms())
    logger.info("Starting Runs API on :5050")
    app.run(debug=True, port=5050)
