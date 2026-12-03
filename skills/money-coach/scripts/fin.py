#!/usr/bin/env python3
"""money-coach: a local personal-finance ledger and analysis engine.

Standard library only. All data stays on this machine in $MONEY_COACH_HOME
(default ~/.money-coach). Every number Claude reports should come from here,
never from mental arithmetic.
"""
import argparse
import csv
import hashlib
import html
import json
import os
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

HOME = Path(os.environ.get("MONEY_COACH_HOME", Path.home() / ".money-coach")).expanduser()
DB_PATH = HOME / "ledger.db"
PROFILE_PATH = HOME / "profile.json"
RULES_PATH = Path(__file__).resolve().parent / "default_rules.json"

CATEGORIES = [
    "Income", "Housing", "Utilities", "Groceries", "Dining & Delivery", "Transport", "Fuel",
    "Shopping", "Subscriptions", "Entertainment", "Health", "Insurance", "Education", "Travel",
    "Personal Care", "Gifts & Donations", "Family", "Debt Payments", "Fees & Interest", "Taxes", "Cash",
    "Investments", "Transfer", "Other", "Uncategorized",
]
NOT_SPENDING = {"Income", "Investments", "Transfer"}
VARIABLE_BILLS = {"Utilities", "Housing", "Insurance", "Fees & Interest"}


def avg_cents(values):
    """Mean rounded to a whole currency unit, so reports never show fractional averages."""
    values = list(values)
    return int(round(statistics.mean(values) / 100.0)) * 100 if values else None

PROFILE_TEMPLATE = {
    "country": "IN",
    "currency": "INR",
    "currency_symbol": "₹",
    "date_order": "DMY",
    "monthly_take_home": None,
    "own_names": [],
    "essential_categories": ["Housing", "Utilities", "Groceries", "Transport", "Fuel", "Health",
                             "Insurance", "Education", "Debt Payments", "Fees & Interest", "Taxes"],
    "goals": [],
    "debts": [],
    "notes": "",
}

# ----------------------------------------------------------------- helpers

def die(msg, code=1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def connect():
    HOME.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(HOME, 0o700)
    except OSError:
        pass
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript("CREATE TABLE IF NOT EXISTS _meta (k TEXT PRIMARY KEY, v TEXT);")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY,
            hash TEXT UNIQUE,
            account TEXT NOT NULL,
            date TEXT NOT NULL,
            description TEXT NOT NULL,
            merchant TEXT NOT NULL,
            amount_cents INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT 'Uncategorized',
            cat_source TEXT NOT NULL DEFAULT 'none',
            is_transfer INTEGER NOT NULL DEFAULT 0,
            source_file TEXT,
            imported_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_tx_date ON transactions(date);
        CREATE INDEX IF NOT EXISTS ix_tx_merchant ON transactions(merchant);
        CREATE TABLE IF NOT EXISTS rules (
            merchant TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS statements (
            account TEXT NOT NULL,
            start TEXT NOT NULL,
            end TEXT NOT NULL,
            source_file TEXT,
            guessed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (account, start, end)
        );
        CREATE TABLE IF NOT EXISTS actions (
            id INTEGER PRIMARY KEY,
            month TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS balances (
            date TEXT NOT NULL,
            account TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('asset','liability')),
            liquid INTEGER NOT NULL DEFAULT 0,
            amount_cents INTEGER NOT NULL,
            PRIMARY KEY (date, account)
        );
        """
    )
    cols = {r[1] for r in con.execute("PRAGMA table_info(transactions)")}
    for col, typ in (("orig_cents", "INTEGER"), ("orig_ccy", "TEXT")):
        if col not in cols:
            con.execute(f"ALTER TABLE transactions ADD COLUMN {col} {typ}")
    scols = {r[1] for r in con.execute("PRAGMA table_info(statements)")}
    if "guessed" not in scols:
        con.execute("ALTER TABLE statements ADD COLUMN guessed INTEGER NOT NULL DEFAULT 0")
    return con


def load_profile():
    if not PROFILE_PATH.exists():
        return dict(PROFILE_TEMPLATE, _missing=True)
    with open(PROFILE_PATH) as f:
        p = json.load(f)
    merged = dict(PROFILE_TEMPLATE)
    merged.update(p)
    return merged


def money(cents, sym="", signed=False):
    v = cents / 100.0
    neg = v < 0
    v = abs(v)
    if sym == "₹":  # Indian digit grouping: 12,34,567
        whole = int(v)
        frac = round(v - whole, 2)
        s = str(whole)
        if len(s) > 3:
            head, tail = s[:-3], s[-3:]
            head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
            s = head + "," + tail
        out = s if frac == 0 else f"{s}.{int(round(frac * 100)):02d}"
    else:
        out = f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"
    sign = "-" if neg else ("+" if signed and cents > 0 else "")
    return f"{sign}{sym}{out}"


def money_whole(cents, sym="", signed=False):
    return money(int(round(cents / 100.0)) * 100, sym, signed)


def mask_numbers(text):
    return re.sub(r"\d{6,}", lambda m: "****" + m.group()[-4:], text)


NOISE = re.compile(
    r"\b(UPI|POS|NEFT|IMPS|RTGS|ACH|ECS|NACH|DEBIT|CREDIT|CARD|PURCHASE|PAYMENT|PMT|TXN|TRANSACTION|"
    r"REF|NO|INR|USD|VISA|MASTERCARD|RUPAY|PVT|LTD|LIMITED|INC|LLC|CORP|ONLINE|WWW|COM|IN|P2M|P2A|ECOM|"
    r"INTL|DR|CR|SQ|TST|SP|PAYPAL|RAZORPAY|PAYU|BILLDESK|CCAVENUE|AUTO|MANDATE|SI|TO|FROM|THE|AND|OF|"
    r"BANK|AXIS|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC|HDFC|ICICI|SBI|KOTAK|YBL|OKAXIS|OKHDFCBANK|OKICICI|OKSBI|PAYTM|IBL|APL|BLR|MUM|DEL)\b"
)


def merchant_key(desc):
    m = re.search(r"\bTO:\s*(.+)", desc, re.I)      # "PayNow Transfer 123 To: FAIRPRICE XTRA OTHR ...": key on the payee
    if m:
        desc = re.split(r"\bOTHR\b", m.group(1), flags=re.I)[0]
    s = re.sub(r"[/|:*\\]", " ", desc.upper())  # split UPI-style a/b/c narrations
    s = re.sub(r"\S+@\S+", " ", s)          # UPI VPAs / emails
    s = re.sub(r"[^A-Z&' ]", " ", s)         # digits and punctuation
    s = s.replace("'", "")
    s = NOISE.sub(" ", s)
    s = re.sub(r"\bX{3,}\b", " ", s)       # masked card numbers
    toks = [t for t in s.split() if len(t) > 2]
    key = " ".join(toks[:2]).strip(" &")
    return key or re.sub(r"\s+", " ", desc.upper()).strip()[:24]


ACRONYMS = {"USA", "UK", "UAE", "US", "ATM", "AWS", "CVS", "IRA", "HSA", "BP", "KFC", "HBO", "NYC", "LLC", "QR", "GST",
            "EMI", "UPI", "SBI", "DBS", "UOB", "ICICI", "HDFC", "LIC", "IBM", "TJX", "AT&T", "PG&E", "H&M", "AMC", "DMV"}


def nice_name(key):
    """'SPOTIFY USA' -> 'Spotify USA', 'BEST BUY' -> 'Best Buy': known acronyms, '&' names and vowel-less tokens stay upper case."""
    return " ".join(t if t in ACRONYMS or "&" in t or not re.search(r"[AEIOUY]", t) else t.capitalize()
                    for t in key.split())

def kw_regex(kw):
    """Whole-word match; keywords of 5+ letters may also start a longer token ("AIRBNBBENGALURU")."""
    k = kw.upper()
    right = "" if len(re.sub(r"[^A-Z]", "", k)) >= 5 else r"(?![A-Z0-9])"
    return re.compile(r"(?<![A-Z0-9])" + re.escape(k) + right)


def load_default_rules():
    with open(RULES_PATH) as f:
        d = json.load(f)
    rules = [(kw_regex(k), cat, sign) for k, cat, sign in d["rules"]]
    transfers = [kw_regex(k) for k in d["transfer_keywords"]]
    transfers += [re.compile(x) for x in d.get("transfer_patterns", [])]
    return rules, transfers


def own_name_patterns(profile):
    """The account holder's own name(s): money moving to or from them is a transfer, not spending or income."""
    pats = []
    for n in profile.get("own_names") or []:
        toks = re.findall(r"[A-Z]+", n.upper())
        if len(toks) >= 2:
            pats.append(re.compile(r"(?<![A-Z])" + r"[^A-Z]{0,3}".join(toks) + r"(?![A-Z])"))
    return pats


def classify(desc, merchant, amount_cents, user_rules, default_rules, transfer_kws, own_names=()):
    """Return (category, source, is_transfer)."""
    if merchant in user_rules:
        cat = user_rules[merchant]
        return cat, "user", 1 if cat == "Transfer" else 0
    D = re.sub(r"\s+", " ", desc.upper())
    for rx in transfer_kws:
        if rx.search(D):
            return "Transfer", "default", 1
    found = None
    for rx, cat, sign in default_rules:
        if sign == "in" and amount_cents <= 0:
            continue
        if sign == "out" and amount_cents >= 0:
            continue
        if rx.search(D):
            found = cat
            break
    if found in ("Income", "Investments"):
        return found, "default", 0  # salary and investment narrations often contain your own name too
    if any(rx.search(D) for rx in own_names):
        return "Transfer", "default", 1
    if found:
        return found, "default", 0
    return "Uncategorized", "none", 0


# ----------------------------------------------------------------- parsing

DATE_FORMATS = {
    "DMY": ["%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y", "%d.%m.%y"],
    "MDY": ["%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y"],
    "ANY": ["%Y-%m-%d", "%Y/%m/%d", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%d %b %y", "%b %d, %Y",
            "%b %d %Y", "%d/%b/%Y", "%d %B %Y", "%B %d, %Y", "%B %d %Y", "%d %b, %Y", "%Y-%m-%dT%H:%M:%S", "%Y%m%d"],
}

HEADERS = {
    "date": ["transaction date", "txn date", "tran date", "trans date", "date", "posting date",
             "post date", "posted date", "value date", "value dt", "transaction date and time"],
    "desc": ["description", "narration", "particulars", "transaction details", "transaction remarks",
             "transaction particulars", "details",
             "transaction description", "merchant", "payee", "memo", "remarks", "name"],
    "amount": ["amount", "transaction amount", "amt", "amount inr", "amount usd", "billing amount"],
    "debit": ["debit", "withdrawal amt", "withdrawal", "withdrawals", "debit amount", "withdrawal amount",
              "dr amount", "dr"],
    "credit": ["credit", "deposit amt", "deposit", "deposits", "credit amount", "deposit amount",
               "cr amount", "cr"],
    "type": ["dr/cr", "cr/dr", "debit/credit", "type", "transaction type", "txn type"],
}


def norm_header(h):
    h = (h or "").lower().replace("﻿", "")
    h = re.sub(r"[^a-z/ ]", " ", h)
    h = re.sub(r"\s*/\s*", "/", h)
    return re.sub(r"\s+", " ", h).strip()


def find_col(headers, key, taken):
    cands = HEADERS[key]
    for c in cands:  # exact
        for i, h in enumerate(headers):
            if i not in taken and h == c:
                return i
    for c in cands:  # prefix, only for longer names
        if len(c) < 4:
            continue
        for i, h in enumerate(headers):
            if i not in taken and h.startswith(c):
                return i
    return None


def detect_layout(rows):
    for idx, row in enumerate(rows[:60]):
        hs = [norm_header(c) for c in row]
        taken = set()
        d = find_col(hs, "date", taken)
        if d is None:
            continue
        taken.add(d)
        ds = find_col(hs, "desc", taken)
        if ds is None:
            continue
        taken.add(ds)
        cols = {"date": d, "desc": ds}
        for k in ("debit", "credit"):
            c = find_col(hs, k, taken)
            if c is not None:
                cols[k] = c
                taken.add(c)
        a = find_col(hs, "amount", taken)
        if a is not None:
            cols["amount"] = a
            taken.add(a)
        t = find_col(hs, "type", taken)
        if t is not None:
            cols["type"] = t
        if "amount" in cols or ("debit" in cols and "credit" in cols):
            return idx, cols, row
    return None, None, None


def try_parse_date(s, fmt):
    s = s.strip()
    for cand in (s, s.split(" ")[0], s.split("T")[0]):
        try:
            return datetime.strptime(cand, fmt).date()
        except ValueError:
            continue
    return None


def choose_date_format(values, prefer):
    values = [v for v in values if v and v.strip()]
    if not values:
        return None
    order = DATE_FORMATS["ANY"] + (DATE_FORMATS["DMY"] + DATE_FORMATS["MDY"] if prefer != "MDY"
                                   else DATE_FORMATS["MDY"] + DATE_FORMATS["DMY"])
    best, best_n = None, 0
    for fmt in order:
        n = sum(1 for v in values if try_parse_date(v, fmt))
        if n > best_n:
            best, best_n = fmt, n
    return best if best_n >= 0.6 * len(values) else None


def parse_amount(s):
    if s is None:
        return None
    t = str(s).strip()
    if not t or t in {"-", "–", "--"}:
        return None
    neg = False
    u = t.upper().replace(" ", "")
    if u.endswith("DR"):
        neg, t = True, t[: t.upper().rfind("DR")]
    elif u.endswith("CR"):
        t = t[: t.upper().rfind("CR")]
    t = t.strip()
    if t.startswith("(") and t.endswith(")"):
        neg, t = True, t[1:-1]
    if t.startswith("-"):
        neg = True
    t = re.sub(r"[^\d.]", "", t)
    if t in {"", "."}:
        return None
    v = float(t)
    cents = int(round(v * 100))
    return -cents if neg else cents


def read_rows(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:5000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [r for r in csv.reader(text.splitlines(), dialect)]


def parse_statement(path, flip=False, date_fmt=None, prefer="DMY", card=False):
    rows = read_rows(path)
    hidx, cols, header = detect_layout(rows)
    if hidx is None:
        die("could not find a header row with date, description and amount columns. "
            "Open the file, find the columns, and pass a cleaned CSV.")
    body = [r for r in rows[hidx + 1:] if any(c.strip() for c in r)]
    fmt = date_fmt or choose_date_format([r[cols["date"]] for r in body if len(r) > cols["date"]], prefer)
    if not fmt:
        die("could not work out the date format; pass --date-format, e.g. %d/%m/%Y")
    out, skipped = [], 0
    for r in body:
        if len(r) <= max(cols.values()):
            skipped += 1
            continue
        d = try_parse_date(r[cols["date"]], fmt)
        if not d:
            skipped += 1
            continue
        desc = re.sub(r"\s+", " ", r[cols["desc"]]).strip()
        if "amount" in cols and not ("debit" in cols and "credit" in cols):
            amt = parse_amount(r[cols["amount"]])
            if amt is None:
                skipped += 1
                continue
            if card and "type" not in cols:
                # card exports: plain numbers are purchases; "Cr", a minus sign or brackets mark credits
                raw = r[cols["amount"]].strip().upper().replace(" ", "")
                is_credit = raw.endswith("CR") or raw.startswith(("-", "("))
                amt = abs(amt) if is_credit else -abs(amt)
            if "type" in cols:
                ty = r[cols["type"]].strip().upper()
                if ty.startswith(("DR", "DEBIT", "D", "WITHDRAW", "SALE", "PURCHASE")):
                    amt = -abs(amt)
                elif ty.startswith(("CR", "CREDIT", "C", "DEPOSIT", "PAYMENT", "REFUND", "RETURN")):
                    amt = abs(amt)
        else:
            dr = parse_amount(r[cols["debit"]]) or 0
            cr = parse_amount(r[cols["credit"]]) or 0
            if dr == 0 and cr == 0:
                skipped += 1
                continue
            amt = abs(cr) - abs(dr)
        if flip:
            amt = -amt
        out.append({"date": d.isoformat(), "description": mask_numbers(desc), "amount_cents": amt})
    info = {
        "header_row": hidx + 1,
        "columns": {k: header[v] for k, v in cols.items()},
        "date_format": fmt,
        "rows_parsed": len(out),
        "rows_skipped": skipped,
    }
    return out, info



# ----------------------------------------------------------------- PDF statements

PDF_DATE = re.compile(
    r"^\s*(?:\d{1,3}%\s+)?(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}[ -](?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[ ,-]+\d{2,4})"
    r"(?:\s*[|·]\s*\d{1,2}:\d{2}(?::\d{2})?)?\s*", re.I)
PDF_AMT = re.compile(r"(?<![\w.])([+-])?\s?(?:₹|`|RS\.?|INR|C)?\s?(\d{1,3}(?:,\d{2,3})+\.\d{2}|\d+\.\d{2})(\s?(?:CR|DR))?(?![\d,])", re.I)
FOREIGN_AFTER = re.compile(r"^\s?(?!CR\b|DR\b)[A-Z]{3}\b")           # "2.75 SGD": original-currency column
BALANCE_ROW = re.compile(r"\b(B/F|C/F|BROUGHT FORWARD|CARRIED FORWARD|BALANCE FORWARD|OPENING BALANCE|CLOSING BALANCE|"
                         r"PREVIOUS BALANCE|NEW BALANCE|BALANCE B/F|TOTAL)\b", re.I)
DATE_HEADER = re.compile(r"^\s*(?:(?:MON|TUE|WED|THU|FRI|SAT|SUN)[A-Z]*,?\s+)?(\d{1,2} (?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]* \d{4})\s*$", re.I)
CCY_AMT_END = re.compile(r"(?:\b[A-Z]{3}\s*)?(-\s*)?(\d{1,3}(?:,\d{3})+\.\d{2}|\d+\.\d{2})\s*$")
PDF_TAGS = re.compile(r"\b(EMI|PAYMENT|REFUND|REVERSAL)\s*$", re.I)


PDF_OCR_USED = set()


def pdf_text(path):
    import shutil
    import subprocess
    if str(path).lower().endswith(".txt"):
        return Path(path).read_text(errors="replace")
    if not shutil.which("pdftotext"):
        die("reading PDFs needs pdftotext (macOS: brew install poppler). Or export the statement as CSV.")
    p = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, text=True)
    if p.returncode != 0:
        die("pdftotext could not read this PDF. If it is password-protected, open it, save an unlocked copy, and import that.")
    if len(re.sub(r"\s|Page \d+ of \d+", "", p.stdout)) >= 200:
        return p.stdout
    # a scanned PDF has no text layer: OCR it locally if tesseract is installed
    if not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        die("this PDF is a scanned image. Install OCR (brew install tesseract) or export the statement as CSV.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", str(path), f"{td}/p"], check=True)
        pages = []
        for img in sorted(Path(td).glob("p-*.png")):
            subprocess.run(["tesseract", str(img), str(img.with_suffix("")), "--psm", "6"], capture_output=True)
            pages.append(img.with_suffix(".txt").read_text(errors="replace"))
    PDF_OCR_USED.add(str(path))
    return "\n".join(pages)


PERIOD_DATE = r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}[ -][A-Za-z]{3,9},?[ -]\d{4}|[A-Za-z]{3,9} \d{1,2},? \d{4})"
PERIOD_RX = re.compile(r"(?:from|period|cycle|statement for)\b[^0-9A-Za-z]{0,40}?(?:\n?\s*)" + PERIOD_DATE
                       + r"\s*(?:-|–|to|TO|To)\s*" + PERIOD_DATE, re.I)


def find_period(text, prefer="DMY"):
    """The statement's own date range ("Statement From 01/10/2026 To 31/10/2026", "Billing Cycle 25 Sep 2026 - 24 Oct 2026")."""
    flat = re.sub(r"[ \t]+", " ", "\n".join(text.splitlines()[:120]))
    flat = re.sub(r"(cycle|period)\s*\n[^\n]*?(?=\d{1,2}[ /-])", r"\1 ", flat, flags=re.I)
    for m in PERIOD_RX.finditer(flat):
        a, b = (re.sub(r"[ ,]+", " ", x).strip() for x in m.groups())
        fmt = choose_date_format([a, b], prefer)
        if fmt:
            da, db = try_parse_date(a, fmt), try_parse_date(b, fmt)
            if da and db and da <= db and (db - da).days <= 400:
                return da.isoformat(), db.isoformat()
    # fallback: the first bare "date - date" range near the top (card statements print it beside the card number)
    for m in re.finditer(PERIOD_DATE + r"\s*(?:-|–|to|TO|To)\s*" + PERIOD_DATE, flat):
        a, b = (re.sub(r"[ ,]+", " ", x).strip() for x in m.groups())
        fmt = choose_date_format([a, b], prefer)
        if fmt:
            da, db = try_parse_date(a, fmt), try_parse_date(b, fmt)
            if da and db and da < db and 20 <= (db - da).days <= 400:
                return da.isoformat(), db.isoformat()
    return None


def parse_date_headed(lines, prefer="DMY"):
    """Layouts where a date sits on its own line and the transactions below it end in an amount,
    with a minus sign for money out ("SGD - 4,800.00")."""
    cur, out = None, []
    for i, line in enumerate(lines):
        h = DATE_HEADER.match(line)
        if h:
            cur = try_parse_date(h.group(1), "%d %b %Y") or try_parse_date(h.group(1), "%d %B %Y")
            continue
        if not cur:
            continue
        m = CCY_AMT_END.search(line.strip())
        if not m or BALANCE_ROW.search(line) or re.search(r"balance|transactions as of", line, re.I):
            continue
        desc = line.strip()[: m.start()].strip()
        if len(desc) < 3:
            continue
        v = int(round(float(m.group(2).replace(",", "")) * 100))
        out.append({"date": cur.isoformat(), "description": mask_numbers(desc)[:160], "amount_cents": -v if m.group(1) else v})
    if not out:
        return None
    text = "\n".join(lines)
    return out, {"source": "pdf", "date_format": "date headings", "rows_parsed": len(out), "rows_skipped": 0,
                 "header_row": None, "columns": {"layout": "date headings, amount at line end"},
                 "period": find_period(text, prefer)}


def parse_pdf_statement(path, prefer="DMY", card=False):
    """Line-based parser for text statements: a transaction starts with a date; amounts carry two decimals.

    3+ amounts on a line = debit, credit, balance. 2 = amount, balance (sign from the balance moving).
    1 = card style: '+', 'Cr', or a Payment/Refund tag mean money in, otherwise money out.
    Narrations wrapped onto following lines are joined; a date line with no text takes the lines above it.
    """
    lines = pdf_text(path).splitlines()
    raw = []  # (date_str, desc, amounts[(sign, value_cents, suffix)], tags, line_no)
    for i, line in enumerate(lines):
        m = PDF_DATE.match(line)
        if not m:
            continue
        rest = line[m.end():]
        amts = [(a.group(1) or "", int(round(float(a.group(2).replace(",", "")) * 100)), (a.group(3) or "").strip().upper(), a.start())
                for a in PDF_AMT.finditer(rest) if not FOREIGN_AFTER.match(rest[a.end():])]
        if not amts:
            continue
        if BALANCE_ROW.search(rest[: amts[0][3]]):
            raw.append({"balance_only": amts[-1][1], "i": i, "d": m.group(1), "desc": "", "amts": amts, "tags": set()})
            continue
        desc_part = rest[: amts[0][3]]
        desc_part = re.sub(r"\s[+-]\s?\d[\d,]*\s*$", " ", desc_part)       # reward points like "+ 265" / "- 195"
        tag = PDF_TAGS.search(desc_part.strip())
        tags = {tag.group(1).upper()} if tag else set()
        desc_part = PDF_TAGS.sub("", desc_part.strip())
        desc_part = re.sub(r"^\s*EMI\s{2,}", "", desc_part)                  # HDFC "EMI eligible" column
        raw.append({"d": m.group(1), "desc": re.sub(r"\s+", " ", desc_part).strip(), "amts": amts, "tags": tags, "i": i})
    if not [r for r in raw if "balance_only" not in r]:
        dated = parse_date_headed(lines, prefer)
        if dated is not None:
            return dated
        return [], {"source": "pdf", "date_format": None, "rows_parsed": 0, "rows_skipped": 0, "header_row": None,
                    "columns": {"layout": "no transaction lines"}, "period": find_period("\n".join(lines), prefer),
                    "note": "No transactions found. If the statement really has none (an unused account), that's fine; "
                            "otherwise its layout isn't supported yet."}
    # attach wrapped narration lines
    starts = [r["i"] for r in raw] + [len(lines)]
    for k, r in enumerate(raw):
        nxt = starts[k + 1]
        cont = []
        for j in range(r["i"] + 1, min(nxt, r["i"] + 5)):
            t = lines[j].strip()
            if not t or PDF_AMT.search(t) or re.search(r"page \d+ of \d+", t, re.I):
                break
            cont.append(t)
        r["after"] = cont
        lo = raw[k - 1]["i"] + 1 if k else max(0, r["i"] - 3)
        before = [lines[j].strip() for j in range(max(lo, r["i"] - 3), r["i"]) if lines[j].strip()]
        r["before"] = [b for b in before if not PDF_AMT.search(b) and len(b) < 90]
    for k, r in enumerate(raw):
        if not r["desc"] and "balance_only" not in r:
            # a date line with no text: its narration is printed around it, so take it back from the row above
            r["desc"] = " ".join(r["before"] + r["after"])
            r["after"] = []
            if k and r["before"]:
                raw[k - 1]["after"] = [x for x in raw[k - 1]["after"] if x not in r["before"]]
    for r in raw:
        if r["after"] and r["desc"]:
            r["desc"] = (r["desc"] + " " + " ".join(r["after"])).strip()
        r["desc"] = re.sub(r"\s*Value Dt \d{2}/\d{2}/\d{4}.*$", "", r["desc"])  # HDFC bank tail
    fmt = choose_date_format([re.sub(r"[ ,]+", " ", r["d"]).strip() for r in raw if "balance_only" not in r], prefer)
    out, prev_bal = [], None
    for r in raw:
        if "balance_only" in r:
            prev_bal = r["balance_only"]
            continue
        d = try_parse_date(re.sub(r"[ ,]+", " ", r["d"]).strip(), fmt) if fmt else None
        if not d:
            continue
        a = r["amts"]
        if len(a) >= 3:
            amt = a[-2][1] - a[-3][1]
            prev_bal = a[-1][1]
        elif len(a) == 2 and not card:
            bal = a[1][1]
            if prev_bal is None:
                prev_bal = bal + a[0][1]  # assume a debit when there is no earlier balance
            amt = a[0][1] if bal > prev_bal else -a[0][1]
            prev_bal = bal
        else:
            sign, v, suf = a[-1][0], a[-1][1], a[-1][2]   # the billed amount is the right-most one
            credit = sign == "+" or suf == "CR" or bool(r["tags"] & {"PAYMENT", "REFUND", "REVERSAL"})
            amt = v if credit else -v
        out.append({"date": d.isoformat(), "description": mask_numbers(r["desc"])[:160], "amount_cents": amt})
    info = {"source": "pdf", "date_format": fmt, "rows_parsed": len(out), "rows_skipped": len(raw) - len(out),
            "columns": {"layout": "pdftotext -layout, line based"}, "header_row": None,
            "period": find_period("\n".join(lines), prefer)}
    return out, info

# ----------------------------------------------------------------- commands

def cmd_init(a):
    con = connect()
    con.close()
    if PROFILE_PATH.exists() and not a.force:
        print(f"Profile already exists at {PROFILE_PATH}")
        return
    p = dict(PROFILE_TEMPLATE)
    if a.country.upper() == "US":
        p.update(country="US", currency="USD", currency_symbol="$", date_order="MDY")
    elif a.country.upper() != "IN":
        p.update(country=a.country.upper(), currency=a.currency or "", currency_symbol=a.symbol or "",
                 date_order=a.date_order or "DMY")
    with open(PROFILE_PATH, "w") as f:
        json.dump(p, f, indent=2, ensure_ascii=False)
    os.chmod(PROFILE_PATH, 0o600)
    print(f"Initialised ledger at {DB_PATH}\nProfile template written to {PROFILE_PATH}")


def cmd_status(a):
    p = load_profile()
    con = connect()
    r = con.execute("SELECT COUNT(*) n, MIN(date) lo, MAX(date) hi FROM transactions").fetchone()
    accts = con.execute("SELECT account, COUNT(*) n, MIN(date) lo, MAX(date) hi FROM transactions "
                        "GROUP BY account ORDER BY account").fetchall()
    unc = con.execute("SELECT COUNT(*) FROM transactions WHERE category='Uncategorized' AND is_transfer=0").fetchone()[0]
    bal = con.execute("SELECT COUNT(DISTINCT account) FROM balances").fetchone()[0]
    out = {
        "data_dir": str(HOME),
        "profile_exists": not p.get("_missing", False),
        "country": p["country"], "currency": p["currency"],
        "transactions": r["n"], "first_date": r["lo"], "last_date": r["hi"],
        "accounts": [dict(x) for x in accts],
        "uncategorized": unc,
        "balance_accounts": bal,
        "goals": len(p.get("goals") or []), "debts": len(p.get("debts") or []),
    }
    print(json.dumps(out, indent=2))


def apply_transfer_pairs(con, days=4):
    """Mark matching opposite-sign, same-size moves between two different accounts as transfers."""
    # candidates: rows nobody has labelled yet, plus rows a transfer keyword already marked
    rows = con.execute("SELECT id, account, date, amount_cents FROM transactions "
                       "WHERE (category='Uncategorized' AND cat_source='none') "
                       "OR (is_transfer=1 AND cat_source='default')").fetchall()
    by_amt = defaultdict(list)
    for r in rows:
        by_amt[abs(r["amount_cents"])].append(r)
    used, pairs = set(), 0
    for amt, group in by_amt.items():
        if amt == 0 or len(group) < 2:
            continue
        outs = [g for g in group if g["amount_cents"] < 0]
        ins = [g for g in group if g["amount_cents"] > 0]
        for o in outs:
            od = date.fromisoformat(o["date"])
            for i in ins:
                if i["id"] in used or o["id"] in used or i["account"] == o["account"]:
                    continue
                if abs((date.fromisoformat(i["date"]) - od).days) <= days:
                    used.update({o["id"], i["id"]})
                    pairs += 1
                    break
    if used:
        con.executemany("UPDATE transactions SET is_transfer=1, category='Transfer', cat_source='pair' WHERE id=?",
                        [(i,) for i in used])
    return pairs


def recategorize(con, only_ids=None):
    user_rules = {r["merchant"]: r["category"] for r in con.execute("SELECT merchant, category FROM rules")}
    dr, tk = load_default_rules()
    own = own_name_patterns(load_profile())
    q = "SELECT id, description, merchant, amount_cents FROM transactions WHERE cat_source NOT IN ('manual','pair')"
    rows = con.execute(q).fetchall()
    if only_ids is not None:
        rows = [r for r in rows if r["id"] in only_ids]
    upd = []
    for r in rows:
        cat, src, tr = classify(r["description"], r["merchant"], r["amount_cents"], user_rules, dr, tk, own)
        upd.append((cat, src, tr, r["id"]))
    con.executemany("UPDATE transactions SET category=?, cat_source=?, is_transfer=? WHERE id=?", upd)
    return len(upd)


def cmd_import(a):
    p = load_profile()
    if a.file.lower().endswith((".pdf", ".txt")):
        rows, info = parse_pdf_statement(a.file, prefer=p.get("date_order", "DMY"), card=a.card)
        if a.flip:
            rows = [dict(r, amount_cents=-r["amount_cents"]) for r in rows]
    else:
        rows, info = parse_statement(a.file, flip=a.flip, date_fmt=a.date_format, prefer=p.get("date_order", "DMY"),
                                     card=a.card)
    if a.period:
        info["period"] = tuple(a.period)
    if not info.get("period") and rows:
        # no stated period: guess from the transactions, rounding to month edges when they are close
        lo = date.fromisoformat(min(r["date"] for r in rows))
        hi = date.fromisoformat(max(r["date"] for r in rows))
        if lo.day <= 10:
            lo = lo.replace(day=1)
        if hi.day >= 21:
            hi = month_bounds(hi.strftime("%Y-%m"))[1]
        info["period"] = (lo.isoformat(), hi.isoformat())
        info["period_guessed"] = True
    if str(a.file) in PDF_OCR_USED:
        info.setdefault("warnings", [])
        info["ocr"] = True
    if a.currency and a.currency.upper() != p["currency"]:
        if not a.rate:
            die(f"--currency {a.currency} needs --rate (how many {p['currency']} one {a.currency.upper()} is worth)")
        for r in rows:
            r["orig_cents"], r["orig_ccy"] = r["amount_cents"], a.currency.upper()
            r["amount_cents"] = int(round(r["amount_cents"] * a.rate))
        info["converted"] = f"1 {a.currency.upper()} = {a.rate} {p['currency']}"
    info["total_in"] = money_whole(sum(r["amount_cents"] for r in rows if r["amount_cents"] > 0), p["currency_symbol"])
    info["total_out"] = money_whole(-sum(r["amount_cents"] for r in rows if r["amount_cents"] < 0), p["currency_symbol"])
    pos = sum(1 for r in rows if r["amount_cents"] > 0)
    neg = len(rows) - pos
    info.update(inflows=pos, outflows=neg,
                first_date=min((r["date"] for r in rows), default=None),
                last_date=max((r["date"] for r in rows), default=None),
                net=money(sum(r["amount_cents"] for r in rows), p["currency_symbol"]))
    warnings = list(info.get("warnings") or [])
    if info.get("note"):
        warnings.append(info["note"])
    if info.get("ocr"):
        warnings.append("Read with OCR from a scanned PDF: check a few amounts against the statement before trusting totals.")
    if rows and pos > 0.7 * len(rows):
        warnings.append("Most rows are inflows. If this is a credit card export, re-run with --card "
                        "(purchases become spending, 'Cr' rows become payments/refunds).")
    if info["rows_skipped"] > 0.2 * max(1, info["rows_parsed"] + info["rows_skipped"]):
        warnings.append("Many rows were skipped; check the preview against the file.")
    info["warnings"] = warnings
    if a.dry_run:
        info["preview"] = [dict(r, merchant=merchant_key(r["description"]),
                                amount=money(r["amount_cents"], p["currency_symbol"])) for r in rows[:10]]
        print(json.dumps(info, indent=2, ensure_ascii=False))
        print("\nDry run: nothing saved. Check signs (spending must be negative) and dates, then re-run without --dry-run.")
        return
    con = connect()
    seen = Counter()
    now = datetime.now().isoformat(timespec="seconds")
    new_ids, dup = [], 0
    for r in rows:
        m = merchant_key(r["description"])
        key = f"{a.account}|{r['date']}|{r['amount_cents']}|{r['description'].upper()}"
        seen[key] += 1
        h = hashlib.sha256(f"{key}|{seen[key]}".encode()).hexdigest()[:32]
        try:
            cur = con.execute(
                "INSERT INTO transactions(hash, account, date, description, merchant, amount_cents, source_file, imported_at, "
                "orig_cents, orig_ccy) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (h, a.account, r["date"], r["description"], m, r["amount_cents"], Path(a.file).name, now,
                 r.get("orig_cents"), r.get("orig_ccy")))
            new_ids.append(cur.lastrowid)
        except sqlite3.IntegrityError:
            dup += 1
    if info.get("period"):
        con.execute("INSERT OR IGNORE INTO statements(account, start, end, source_file, guessed) VALUES (?,?,?,?,?)",
                    (a.account, info["period"][0], info["period"][1], Path(a.file).name, 1 if info.get("period_guessed") else 0))
    recategorize(con, set(new_ids))
    pairs = apply_transfer_pairs(con)
    con.commit()
    unc = con.execute("SELECT COUNT(*) FROM transactions WHERE category='Uncategorized' AND is_transfer=0").fetchone()[0]
    print(json.dumps({"account": a.account, "imported": len(new_ids), "duplicates_skipped": dup,
                      "transfer_pairs_found": pairs, "uncategorized_total": unc,
                      "statement_period": info.get("period"), "total_in": info["total_in"], "total_out": info["total_out"],
                      **{k: info[k] for k in ("first_date", "last_date", "date_format", "warnings")}}, indent=2))


def cmd_uncategorized(a):
    p = load_profile()
    con = connect()
    rows = con.execute(
        "SELECT merchant, COUNT(*) n, SUM(amount_cents) total, MIN(description) example, MIN(date) first, MAX(date) last "
        "FROM transactions WHERE category='Uncategorized' AND is_transfer=0 "
        "GROUP BY merchant ORDER BY ABS(SUM(amount_cents)) DESC LIMIT ?", (a.limit,)).fetchall()
    print(json.dumps([dict(r, total=money(r["total"], p["currency_symbol"])) for r in rows], indent=2, ensure_ascii=False))


def cmd_merchants(a):
    p = load_profile()
    con = connect()
    q = ("SELECT merchant, category, COUNT(*) n, SUM(amount_cents) total FROM transactions WHERE is_transfer=0 "
         + ("AND category=? " if a.category else "") + "GROUP BY merchant, category ORDER BY SUM(amount_cents) LIMIT ?")
    args = ([a.category] if a.category else []) + [a.limit]
    rows = con.execute(q, args).fetchall()
    print(json.dumps([dict(r, total=money(r["total"], p["currency_symbol"])) for r in rows], indent=2, ensure_ascii=False))


def cmd_set_category(a):
    if a.category not in CATEGORIES:
        die(f"unknown category {a.category!r}. Use one of: {', '.join(CATEGORIES)}")
    con = connect()
    if a.id:
        tr = 1 if a.category == "Transfer" else 0
        n = con.execute("UPDATE transactions SET category=?, cat_source='manual', is_transfer=? WHERE id=?",
                        (a.category, tr, a.id)).rowcount
        con.commit()
        print(f"Set transaction {a.id} to {a.category} ({n} row)")
        return
    if not a.merchant:
        die("pass --merchant KEY (from uncategorized/merchants) or --id N")
    exists = con.execute("SELECT COUNT(*) FROM transactions WHERE merchant=?", (a.merchant,)).fetchone()[0]
    if not exists and not a.force:
        like = [r[0] for r in con.execute("SELECT DISTINCT merchant FROM transactions WHERE merchant LIKE ? LIMIT 10",
                                          (f"%{a.merchant.upper()}%",))]
        if len(like) == 1:
            print(f"No merchant is called {a.merchant!r} exactly; using {like[0]!r}.")
            a.merchant = like[0]
        else:
            hint = f" Did you mean: {', '.join(repr(x) for x in like)}?" if like else ""
            die(f"no transactions have merchant {a.merchant!r}.{hint} Copy the key from `uncategorized`, "
                "or pass --force to save the rule for future imports only.")
    con.execute("INSERT OR REPLACE INTO rules(merchant, category, created_at) VALUES (?,?,?)",
                (a.merchant, a.category, datetime.now().isoformat(timespec="seconds")))
    ids = {r[0] for r in con.execute("SELECT id FROM transactions WHERE merchant=?", (a.merchant,))}
    recategorize(con, ids)
    con.commit()
    print(f"Rule saved: {a.merchant} -> {a.category} ({len(ids)} transactions updated, future imports included)")


def cmd_recategorize(a):
    con = connect()
    n = recategorize(con)
    pairs = apply_transfer_pairs(con)
    con.commit()
    print(f"Re-applied rules to {n} transactions; {pairs} transfer pairs found")


def cmd_balance(a):
    con = connect()
    d = a.date or date.today().isoformat()
    con.execute("INSERT OR REPLACE INTO balances(date, account, kind, liquid, amount_cents) VALUES (?,?,?,?,?)",
                (d, a.account, a.kind, 1 if a.liquid else 0, int(round(a.amount * 100))))
    con.commit()
    print(f"Recorded {a.kind} balance for {a.account} on {d}")


def cmd_sql(a):
    q = a.query.strip()
    if not re.match(r"(?is)^\s*(select|with)\b", q) or ";" in q.rstrip(";"):
        die("only a single read-only SELECT/WITH query is allowed")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(q).fetchall()
    print(json.dumps([dict(r) for r in rows[: a.limit]], indent=2, ensure_ascii=False, default=str))
    if len(rows) > a.limit:
        print(f"... {len(rows) - a.limit} more rows", file=sys.stderr)


# ----------------------------------------------------------------- analysis

def month_bounds(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, 1), date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


def account_periods(con):
    """Each account's covered date ranges: its statements' own periods, else its first..last transaction."""
    per = defaultdict(list)
    # only periods printed on a statement can say a month is unfinished; guesses from transaction dates can't
    for r in con.execute("SELECT account, start, end FROM statements WHERE guessed=0"):
        per[r["account"]].append((date.fromisoformat(r["start"]), date.fromisoformat(r["end"])))
    for r in con.execute("SELECT account, MIN(date) lo, MAX(date) hi FROM transactions GROUP BY account"):
        if r["account"] not in per:
            lo = date.fromisoformat(r["lo"])
            lo = lo.replace(day=1) if lo.day <= 10 else lo
            per[r["account"]].append((lo, month_bounds(r["hi"][:7])[1]))
    return per


def coverage(con, ym):
    """For each account touching this month: the days of it that its statements cover."""
    lo, hi = month_bounds(ym)
    out = []
    for acct, spans in sorted(account_periods(con).items()):
        days = set()
        for a, b in spans:
            d = max(a, lo)
            while d <= min(b, hi):
                days.add(d)
                d += timedelta(days=1)
        if not days:
            continue
        out.append({"account": acct, "from": min(days).isoformat(), "to": max(days).isoformat(),
                    "days": len(days), "month_days": (hi - lo).days + 1})
    return out


def month_complete(con, ym):
    cov = coverage(con, ym)
    return bool(cov) and all(c["days"] >= c["month_days"] - 2 for c in cov)


def months_with_data(con, complete_only=False):
    ms = [r[0] for r in con.execute("SELECT DISTINCT substr(date,1,7) m FROM transactions ORDER BY m")]
    if complete_only:
        ms = [m for m in ms if month_complete(con, m)]
    return ms


def month_summary(con, ym):
    rows = con.execute("SELECT * FROM transactions WHERE substr(date,1,7)=? AND is_transfer=0", (ym,)).fetchall()
    income = invested = 0
    spend = defaultdict(int)
    unclassified_in = 0
    for r in rows:
        c, amt = r["category"], r["amount_cents"]
        if c == "Income":
            income += amt
        elif c == "Investments":
            invested += -amt
        elif c == "Uncategorized" and amt > 0:
            unclassified_in += amt
        else:
            spend[c] += -amt
    total = sum(spend.values())
    income_source = "statements"
    if income == 0:
        th = load_profile().get("monthly_take_home")
        if th:
            income, income_source = int(round(float(th) * 100)), "profile"
    return {"income_source": income_source,
        "month": ym, "income": income, "spending": total, "invested": invested,
        "saved": income - total, "savings_rate": (income - total) / income if income > 0 else None,
        "by_category": dict(sorted(spend.items(), key=lambda kv: -kv[1])),
        "unclassified_inflows": unclassified_in, "transactions": len(rows),
    }


def detect_recurring(con, as_of=None):
    rows = con.execute("SELECT merchant, date, amount_cents, category FROM transactions "
                       "WHERE is_transfer=0 AND amount_cents<0 AND category NOT IN ('Investments','Cash') ORDER BY date").fetchall()
    last_date = as_of or con.execute("SELECT MAX(date) FROM transactions").fetchone()[0]
    if not last_date:
        return []
    last = date.fromisoformat(last_date)
    by_m = defaultdict(list)
    for r in rows:
        by_m[r["merchant"]].append(r)
    out = []
    for m, txs in by_m.items():
        if len(txs) < 2:
            continue
        dates = [date.fromisoformat(t["date"]) for t in txs]
        amts = [-t["amount_cents"] for t in txs]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:]) if (b - a).days > 0]
        if not gaps:
            continue
        g = statistics.median(gaps)
        if len(txs) >= 3 and all(20 <= x <= 40 for x in gaps[-4:]) and 26 <= g <= 35:
            period, per_month = "monthly", 1.0
        elif len(txs) >= 4 and all(5 <= x <= 9 for x in gaps[-6:]):
            period, per_month = "weekly", 52 / 12
        elif all(350 <= x <= 380 for x in gaps):
            period, per_month = "yearly", 1 / 12
        else:
            continue
        variable = txs[-1]["category"] in VARIABLE_BILLS
        if variable:
            med = statistics.median(amts[-3:])
            if med <= 0 or any(abs(x - med) / med > 0.35 for x in amts[-3:]):
                continue
        else:
            # a fixed charge: one price, or one clean step to a new price (a price change)
            recent = amts[-4:]
            levels = list(dict.fromkeys(recent))
            if len(levels) > 2:
                continue  # several different prices: a habit, not a subscription
            if len(levels) == 2:
                steps = sum(1 for a, b in zip(recent, recent[1:]) if a != b)
                ratio = levels[1] / max(levels[0], 1)
                if steps > 1 or not 0.5 <= ratio <= 1.6:
                    continue
        active = (last - dates[-1]).days <= g * 1.5 + 3
        increase = None
        if not variable:
            # most recent price change, if it happened within the last 3 charges and went up
            for k in range(len(amts) - 1, max(0, len(amts) - 3) - 1, -1):
                if k > 0 and amts[k] != amts[k - 1]:
                    if amts[k] > amts[k - 1] * 1.02:
                        increase = {"from": amts[k - 1], "to": amts[-1],
                                    "pct": round((amts[-1] / amts[k - 1] - 1) * 100, 1),
                                    "since": dates[k].isoformat()}
                    break
        out.append({
            "merchant": m, "category": txs[-1]["category"], "period": period, "count": len(txs),
            "last_amount": amts[-1], "last_date": dates[-1].isoformat(), "active": active,
            "monthly_cost": int(round(amts[-1] * per_month)), "yearly_cost": int(round(amts[-1] * per_month * 12)),
            "price_increase": increase,
        })
    out.sort(key=lambda x: -x["monthly_cost"])
    return out


def latest_balances(con, upto=None):
    q = ("SELECT b.* FROM balances b JOIN (SELECT account, MAX(date) d FROM balances "
         + ("WHERE date<=? " if upto else "") + "GROUP BY account) x ON b.account=x.account AND b.date=x.d")
    return con.execute(q, (upto,) if upto else ()).fetchall()


FIXED_CATEGORIES = ["Housing", "Insurance", "Utilities", "Debt Payments", "Taxes", "Education"]


def balances_for(con, cutoff):
    """Latest balance per account on or before cutoff; an account first recorded later uses that first record."""
    got = {b["account"]: b for b in latest_balances(con, upto=cutoff)}
    for b in con.execute("SELECT b.* FROM balances b JOIN (SELECT account, MIN(date) d FROM balances GROUP BY account) x "
                         "ON b.account=x.account AND b.date=x.d").fetchall():
        got.setdefault(b["account"], b)
    return list(got.values())


def add_months(ym, k):
    y, m = map(int, ym.split("-"))
    m += k
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def months_between(ym_from, ym_to):
    y1, m1 = map(int, ym_from.split("-"))
    y2, m2 = map(int, ym_to[:7].split("-"))
    return (y2 - y1) * 12 + (m2 - m1)


GOAL_ALIASES = {"by": ("target_month", "target_date", "month"), "monthly_contribution": ("monthly", "contribution"),
                "expected_return_pct": ("expected_return", "return_pct")}


def goal_status(goal, monthly_saving, from_ym):
    goal = dict(goal)
    for key, alts in GOAL_ALIASES.items():           # tolerate the obvious alternative names
        for a in alts:
            if goal.get(key) is None and goal.get(a) is not None:
                goal[key] = goal[a]
    goal["by"] = str(goal["by"])[:7]
    target, saved = goal["target"], goal.get("saved", 0)
    n = max(1, months_between(from_ym, goal["by"]))
    r = (goal.get("expected_return_pct") or 0) / 100 / 12
    grown = saved * (1 + r) ** n
    gap = max(0.0, target - grown)
    need = gap / n if r == 0 else gap * r / ((1 + r) ** n - 1)
    alloc = goal.get("monthly_contribution")
    status = None
    if alloc is not None:
        status = "on track" if alloc >= need * 0.98 else "behind"
    # months to reach at current contribution
    eta = None
    contrib = alloc if alloc is not None else None
    if contrib:
        bal, k = saved, 0
        while bal < target and k < 600:
            bal = bal * (1 + r) + contrib
            k += 1
        eta = add_months(from_ym, k) if k < 600 else "never at this rate"
    return {"name": goal["name"], "target": target, "saved": saved, "by": goal["by"], "months_left": n,
            "required_monthly": round(need), "planned_monthly": alloc, "status": status, "eta_at_planned": eta,
            "shortfall_monthly": max(0, round(need) - round(alloc)) if alloc is not None else None,
            "progress_pct": round(100 * saved / target, 1) if target else None}


def debt_sim(debts, extra, method):
    ds = [dict(d, bal=float(d["balance"])) for d in debts]
    total_interest, month = 0.0, 0
    order = []
    while any(d["bal"] > 0.005 for d in ds) and month < 600:
        month += 1
        for d in ds:
            if d["bal"] > 0:
                i = d["bal"] * d["apr_pct"] / 100 / 12
                d["bal"] += i
                total_interest += i
        budget = sum(d["min_payment"] for d in debts) + extra
        for d in ds:
            if d["bal"] > 0:
                pay = min(d["min_payment"], d["bal"])
                d["bal"] -= pay
                budget -= pay
        live = [d for d in ds if d["bal"] > 0.005]
        live.sort(key=(lambda d: -d["apr_pct"]) if method == "avalanche" else (lambda d: d["bal"]))
        for d in live:
            if budget <= 0:
                break
            pay = min(budget, d["bal"])
            d["bal"] -= pay
            budget -= pay
        for d in ds:
            if d["bal"] <= 0.005 and d["name"] not in order:
                order.append(d["name"])
    return {"method": method, "months_to_debt_free": month if month < 600 else None,
            "total_interest": round(total_interest), "payoff_order": order}


def cmd_debt(a):
    p = load_profile()
    debts = p.get("debts") or []
    if not debts:
        die("no debts in profile.json; add {name, balance, apr_pct, min_payment} entries first")
    sym = p["currency_symbol"]
    res = [debt_sim(debts, a.extra, m) for m in ("avalanche", "snowball")]
    base = debt_sim(debts, 0, "avalanche")
    for r in res:
        r["interest_saved_vs_minimums"] = base["total_interest"] - r["total_interest"]
        r["months_saved_vs_minimums"] = (base["months_to_debt_free"] or 600) - (r["months_to_debt_free"] or 600)
    out = {"extra_per_month": a.extra, "minimums_only": base, "plans": res}
    if a.json:
        print(json.dumps(out, indent=2))
        return
    print(f"Debt plan with {money(int(a.extra*100), sym)} extra per month\n")
    print(f"Minimums only: debt-free in {base['months_to_debt_free']} months, interest {money(base['total_interest']*100, sym)}")
    for r in res:
        print(f"{r['method'].title():10}: debt-free in {r['months_to_debt_free']} months, interest "
              f"{money(r['total_interest']*100, sym)} (saves {money(r['interest_saved_vs_minimums']*100, sym)}, "
              f"{r['months_saved_vs_minimums']} months); order: {' -> '.join(r['payoff_order'])}")


def pick_month(con, requested):
    ms = months_with_data(con)
    if not ms:
        die("no transactions yet; import a statement first")
    if requested:
        if requested not in ms:
            die(f"no data for {requested}; months available: {', '.join(ms)}")
        return requested, ms, None
    ym = ms[-1]
    note = None
    if not month_complete(con, ym) and len(ms) > 1:
        # prefer the latest month the statements fully cover, else the one with the most coverage
        full = [m for m in ms if month_complete(con, m)]
        best = full[-1] if full else max(ms[-2:], key=lambda m: sum(c["days"] for c in coverage(con, m)))
        if best != ym:
            note = f"{ym} is only partly covered by the statements; reporting {best}. Pass --month {ym} to force."
            ym = best
    return ym, ms, note


def make_headline(cur, avg_rate, avg_spending, signals, sym):
    """One plain sentence: was the month good or bad, and the main reason."""
    W = lambda c: money_whole(c, sym)
    if not cur["income"]:
        return (f"You spent {W(cur['spending'])} this month. Your income isn't in these statements, "
                "so there's no savings rate yet.")
    rate = cur["savings_rate"]
    if rate is None:
        return f"You spent {W(cur['spending'])} this month."
    if avg_rate is None:
        return f"You saved {rate:.0%} of your income this month."
    if rate >= avg_rate - 0.02:
        word = "better than" if rate > avg_rate + 0.02 else "in line with"
        return f"You saved {rate:.0%} this month, {word} your usual {avg_rate:.0%}."
    s = f"You saved {rate:.0%} this month against your usual {avg_rate:.0%}"
    extra = cur["spending"] - avg_spending if avg_spending is not None else 0
    one_offs = sorted([x for x in signals if x["type"] == "one_off"], key=lambda x: -x["amount"])
    ups = sorted([x for x in signals if x["type"] in ("category_up", "creep")],
                 key=lambda x: -(x.get("delta") or (x["series"][-1] - x["series"][0] if x.get("series") else 0)))
    if one_offs and extra > 0:
        o = one_offs[0]
        how = "mostly" if o["amount"] >= 0.5 * extra else "partly"
        return s + f", {how} because of one {W(o['amount'])} purchase."
    if ups:
        return s + f", mostly because {ups[0]['category'].lower()} went up."
    return s + "."


def build_report(con, p, ym, ms, note):
    sym = p["currency_symbol"]
    cur = month_summary(con, ym)
    complete = months_with_data(con, complete_only=True)
    here = {c["account"] for c in coverage(con, ym)}
    prev = [m for m in complete if m < ym and here <= {c["account"] for c in coverage(con, m)}][-3:]
    base = [month_summary(con, m) for m in prev]
    signals = []
    if note:
        signals.append({"type": "note", "text": note})
    if cur.get("income_source") == "profile":
        signals.append({"type": "note", "text": "No income in these statements; using your stated take-home pay from the profile."})
    for c in coverage(con, ym):
        if c["days"] < c["month_days"] - 2:
            signals.append({"type": "note", "text": f"{c['account']}: statements cover {c['from']} to {c['to']} only; "
                                                    "the rest of the month is in another statement."})
    if cur["income"] == 0:
        signals.append({"type": "note", "text": "No income in these statements (salary may land in an account not imported). "
                                                "Add monthly_take_home to the profile to see a savings rate."})
    if not prev:
        signals.append({"type": "note", "text": "No complete earlier month to compare with yet; trends start next month."})

    # one-off purchases: very large, or a large first purchase at a new merchant
    income_ref = cur["income"] or (statistics.mean([b["income"] for b in base]) if base else 0)
    if not income_ref:
        income_ref = 2 * cur["spending"]  # no income in the data: size thresholds against spending instead
    txs = con.execute("SELECT id, date, description, merchant, amount_cents, category FROM transactions "
                      "WHERE substr(date,1,7)=? AND is_transfer=0 AND amount_cents<0 "
                      "AND category NOT IN ('Investments','Housing','Debt Payments')", (ym,)).fetchall()
    largest = sorted(txs, key=lambda r: r["amount_cents"])[:5]
    seen_before = {r[0] for r in con.execute("SELECT DISTINCT merchant FROM transactions WHERE date < ?", (ym + "-01",))}
    # a charge refunded in full at the same merchant within a week cancels out: drop it from one-offs
    reversed_ids, reversal_notes = set(), []
    refunds = con.execute("SELECT id, date, merchant, amount_cents, account FROM transactions WHERE is_transfer=0 "
                          "AND amount_cents>0 AND date BETWEEN ? AND ?",
                          (ym + "-01", (month_bounds(ym)[1] + timedelta(days=7)).isoformat())).fetchall()
    for rf in refunds:
        for t in sorted(txs, key=lambda t: t["date"]):
            if (t["id"] not in reversed_ids and t["merchant"] == rf["merchant"] and -t["amount_cents"] == rf["amount_cents"]
                    and 0 <= (date.fromisoformat(rf["date"]) - date.fromisoformat(t["date"])).days <= 7):
                reversed_ids.add(t["id"])
                reversal_notes.append((f"{t['merchant']} {money_whole(-t['amount_cents'], sym)} on {t['date']} "
                                       f"was refunded on {rf['date']}", -t["amount_cents"],
                                       {"merchant": t["merchant"], "date": t["date"], "refund_date": rf["date"]}))
                break
    for n, amt, info in reversal_notes:
        if amt >= 100 * 100:  # skip card-verification pennies
            signals.append({"type": "reversed", "amount": amt, **info, "text": f"Cancelled out: {n}"})
    one_offs = {}
    for t in txs:
        if t["id"] in reversed_ids:
            continue
        amt = -t["amount_cents"]
        is_new = bool(seen_before) and t["merchant"] not in seen_before
        if income_ref and (amt >= 0.15 * income_ref or (is_new and amt >= 0.03 * income_ref)):
            one_offs[t["id"]] = dict(t, amount=amt, new=is_new)
    one_off_by_cat = defaultdict(int)
    for o in one_offs.values():
        one_off_by_cat[o["category"]] += o["amount"]

    # category deltas vs trailing average, with one-offs separated from habits
    cats = []
    hist = {m: month_summary(con, m) for m in [m for m in complete if m <= ym][-6:]}
    hist_months = sorted(hist)
    for c in sorted(set(cur["by_category"]) | {k for b in base for k in b["by_category"]},
                    key=lambda c: -cur["by_category"].get(c, 0)):
        now = cur["by_category"].get(c, 0)
        avg = avg_cents(b["by_category"].get(c, 0) for b in base) if base else None
        delta = now - avg if avg is not None else None
        cats.append({"category": c, "amount": now, "avg_prev": avg, "delta": delta,
                     "one_off": one_off_by_cat.get(c, 0),
                     "share_of_income": round(now / income_ref, 3) if income_ref else None,
                     "essential": c in p["essential_categories"],
                     "fixed": c in p.get("fixed_categories", FIXED_CATEGORIES)})
        floor = max(0.02 * income_ref, 100 * 100) if income_ref else 100 * 100
        habit_now = now - one_off_by_cat.get(c, 0)
        series = [hist[m]["by_category"].get(c, 0) for m in hist_months][-4:]
        creeping = (len(series) == 4 and all(b > a for a, b in zip(series, series[1:]))
                    and series[0] > 0 and series[-1] >= 1.3 * series[0] and series[-1] - series[0] > floor)
        if creeping:
            signals.append({"type": "creep", "category": c, "series": series,
                            "text": f"{c} has risen {len(series) - 1} months in a row: "
                                    + " -> ".join(money(x, sym) for x in series)})
        elif (avg is not None and len(base) >= 2 and habit_now - avg > floor
              and (avg == 0 or habit_now > avg * 1.25)):
            extra = f" (not counting one-offs of {money(one_off_by_cat[c], sym)})" if one_off_by_cat.get(c) else ""
            signals.append({"type": "category_up", "category": c, "amount": now, "avg_prev": avg, "delta": habit_now - avg,
                            "text": f"{c} {money(habit_now, sym)} vs {money(avg, sym)} average{extra}"})

    for o in sorted(one_offs.values(), key=lambda o: -o["amount"]):
        signals.append({"type": "one_off", "id": o["id"], "merchant": o["merchant"], "amount": o["amount"],
                        "category": o["category"], "date": o["date"],
                        "text": f"One-off: {o['merchant']} {money(o['amount'], sym)} on {o['date']} ({o['category']}"
                                + (", first purchase there" if o["new"] else "") + ")"})

    # new subscriptions start small, so flag every one
    for t in txs:
        if (t["category"] == "Subscriptions" and t["merchant"] not in seen_before and prev
                and t["id"] not in one_offs and t["id"] not in reversed_ids):
            signals.append({"type": "new_subscription", "merchant": t["merchant"], "amount": -t["amount_cents"],
                            "text": f"New subscription: {t['merchant']} {money(-t['amount_cents'], sym)}"})

    # regular income change (medians ignore one-off bonuses)
    inc = [hist[m]["income"] for m in hist_months]
    if len(inc) >= 4:
        k = len(inc) // 2
        before, after = statistics.median(inc[:k]), statistics.median(inc[k:])
        if before > 0 and abs(after / before - 1) >= 0.05:
            word = "up" if after > before else "down"
            signals.append({"type": "income_change", "from": int(before), "to": int(after),
                            "text": f"Regular income {word} {abs(after / before - 1):.0%}: about {money(avg_cents([before]), sym)}"
                                    f" -> {money(avg_cents([after]), sym)} a month (bonuses excluded)"})

    # savings rate trend
    if cur["savings_rate"] is not None and base:
        rates = [b["savings_rate"] for b in base if b["savings_rate"] is not None]
        if rates:
            avg_rate = statistics.mean(rates)
            if cur["savings_rate"] < avg_rate - 0.05:
                why = " (one-offs explain part of it)" if one_offs else ""
                signals.append({"type": "savings_rate_down", "now": cur["savings_rate"], "avg_prev": avg_rate,
                                "text": f"Savings rate {cur['savings_rate']:.0%} vs {avg_rate:.0%} average{why}"})

    # recurring charges
    rec = [r for r in detect_recurring(con, as_of=add_months(ym, 1) + "-01") if r["active"]]
    for r in rec:
        if r["price_increase"]:
            pi = r["price_increase"]
            signals.append({"type": "price_increase", "merchant": r["merchant"], "from": pi["from"], "to": pi["to"], "pct": pi["pct"],
                            "text": f"{r['merchant']} went up {pi['pct']}% ({money(pi['from'], sym)} -> {money(pi['to'], sym)})"})
    rec_total = sum(r["monthly_cost"] for r in rec)

    # transfers out with no matching inflow in any imported account: spending we can't see
    outs = con.execute("SELECT id, date, account, merchant, amount_cents FROM transactions WHERE substr(date,1,7)=? "
                       "AND is_transfer=1 AND amount_cents<0", (ym,)).fetchall()
    unseen = []
    for t in outs:
        d0 = date.fromisoformat(t["date"])
        lo_d, hi_d = (d0 - timedelta(days=4)).isoformat(), (d0 + timedelta(days=4)).isoformat()
        hit = con.execute("SELECT 1 FROM transactions WHERE account!=? AND amount_cents=? AND date BETWEEN ? AND ? LIMIT 1",
                          (t["account"], -t["amount_cents"], lo_d, hi_d)).fetchone()
        if not hit:
            unseen.append(t)
    unseen_total = -sum(t["amount_cents"] for t in unseen)
    if unseen and unseen_total >= 0.05 * max(cur["spending"], 1):
        top = sorted(unseen, key=lambda t: t["amount_cents"])[:3]
        signals.append({"type": "unseen_transfers", "amount": unseen_total, "count": len(unseen),
                        "text": f"{money_whole(unseen_total, sym)} moved to accounts or cards with no statement here ("
                                + ", ".join(f"{t['merchant']} {money_whole(-t['amount_cents'], sym)}" for t in top)
                                + "). If any is a credit card bill, that card's spending is missing from this review."})

    # emergency fund
    bals = balances_for(con, add_months(ym, 1) + "-01")
    liquid = sum(b["amount_cents"] for b in bals if b["liquid"] and b["kind"] == "asset")
    ess_months = base + [cur]
    ess = statistics.mean([sum(v for k, v in s["by_category"].items() if k in p["essential_categories"])
                           for s in ess_months]) if ess_months else 0
    emergency = None
    if bals:
        emergency = {"liquid": liquid, "essential_monthly": int(round(ess / 100.0)) * 100,
                     "months_covered": round(liquid / ess, 1) if ess > 0 else None}
        has_housing = con.execute("SELECT COUNT(*) FROM transactions WHERE category IN ('Housing','Debt Payments') "
                                  "AND is_transfer=0").fetchone()[0]
        inc_ref = statistics.mean([s["income"] for s in ess_months]) if ess_months else 0
        if not has_housing and inc_ref > 0 and ess < 0.10 * inc_ref:
            emergency["months_covered"] = None
            emergency["incomplete"] = True
            signals.append({"type": "note", "text": "Essentials look incomplete (no rent, housing or EMIs in these statements), "
                                                    "so the safety net can't be sized in months yet. Add the account rent is paid from, "
                                                    "or set monthly_essentials in the profile."})
        if emergency["months_covered"] is not None:
            tgt = p.get("emergency_target_months", 6)
            emergency["target_months"] = tgt
            emergency["gap"] = max(0, tgt * emergency["essential_monthly"] - liquid)
            emergency["months_short"] = round(max(0.0, tgt - emergency["months_covered"]), 1)
        if emergency["months_covered"] is not None and emergency["months_covered"] < 3:
            signals.append({"type": "emergency_low", "months": emergency["months_covered"], "text": f"Emergency fund covers {emergency['months_covered']} months of essentials"})
    assets = sum(b["amount_cents"] for b in bals if b["kind"] == "asset")
    liabilities = sum(b["amount_cents"] for b in bals if b["kind"] == "liability")

    # goals
    avg_saved = statistics.mean([s["saved"] for s in ess_months]) if ess_months else 0
    goals = [goal_status(g, avg_saved / 100, add_months(ym, 1)) for g in (p.get("goals") or [])]
    for g in goals:
        if g["status"] == "behind":
            signals.append({"type": "goal_behind", "goal": g["name"],
                            "text": f"{g['name']}: needs {money(g['required_monthly']*100, sym)}/month, plan is "
                                    f"{money((g['planned_monthly'] or 0)*100, sym)}"})

    unc = con.execute("SELECT COUNT(*), COALESCE(SUM(amount_cents),0) FROM transactions WHERE substr(date,1,7)=? "
                      "AND category='Uncategorized' AND is_transfer=0", (ym,)).fetchone()
    for c in cats:
        if c["amount"] < 0:
            signals.append({"type": "net_refund", "category": c["category"],
                            "text": f"{c['category']} is negative ({money_whole(c['amount'], sym)}): refunds this month "
                                    "were bigger than purchases, probably for something bought earlier"})
    if unc[0]:
        signals.append({"type": "uncategorized", "text": f"{unc[0]} transactions still uncategorized ({money(unc[1], sym)})"})

    b_inc = avg_cents(b["income"] for b in base) if base else None
    b_sp = avg_cents(b["spending"] for b in base) if base else None
    b_rates = [b["savings_rate"] for b in base if b["savings_rate"] is not None]
    b_rate = statistics.mean(b_rates) if b_rates else None
    vs_avg = {"income": cur["income"] - b_inc if b_inc is not None else None,
              "spending": cur["spending"] - b_sp if b_sp is not None else None,
              "savings_rate_pts": round(100 * (cur["savings_rate"] - b_rate)) if b_rate is not None and cur["savings_rate"] is not None else None}
    headline = make_headline(cur, b_rate, b_sp, signals, sym)

    previous_actions = [dict(x) for x in con.execute(
        "SELECT id, month, text, status FROM actions WHERE month<? ORDER BY month DESC, id LIMIT 6", (ym,))]
    return {
        "month": ym, "currency": p["currency"], "currency_symbol": sym, "compared_with": prev,
        "headline": headline, "vs_avg": vs_avg,
        "previous_actions": previous_actions,
        "summary": cur, "baseline": {"avg_income": avg_cents(b["income"] for b in base) if base else None,
                                     "avg_spending": avg_cents(b["spending"] for b in base) if base else None,
                                     "avg_savings_rate": statistics.mean([b["savings_rate"] for b in base if b["savings_rate"] is not None])
                                     if any(b["savings_rate"] is not None for b in base) else None},
        "categories": cats, "largest": [dict(t) for t in largest],
        "recurring": rec, "recurring_monthly_total": rec_total,
        "emergency_fund": emergency, "net_worth": {"assets": assets, "liabilities": liabilities,
                                                    "net": assets - liabilities} if bals else None,
        "avg_monthly_saved_cents": int(avg_saved), "goals": goals, "signals": signals,
        "history": [{"month": s["month"], "income": s["income"], "spending": s["spending"], "saved": s["saved"],
                     "savings_rate": s["savings_rate"]} for s in ess_months],
    }


def render_markdown(r):
    sym = r["currency_symbol"]
    M = lambda c, **k: money(int(round(c / 100.0)) * 100, sym, **k)
    s = r["summary"]
    L = [f"# Money review: {r['month']}", ""]
    rate = f"{s['savings_rate']:.0%}" if s["savings_rate"] is not None else "n/a"
    if s["income"] > 0:
        L.append(f"Income {M(s['income'])} | Spent {M(s['spending'])} | Saved {M(s['saved'])} "
                 f"({rate}, including {M(s['invested'])} invested)")
    else:
        L.append(f"Spent {M(s['spending'])} | Income not in these statements, so no savings rate")
    b = r["baseline"]
    if b["avg_spending"] is not None:
        L.append(f"Previous {len(r['compared_with'])}-month average: spent {M(b['avg_spending'])}, "
                 f"savings rate {b['avg_savings_rate']:.0%}" if b["avg_savings_rate"] is not None else "")
    L += ["", "## Spending by category", "", "| Category | This month | Avg before | Change | % of income |",
          "|---|---:|---:|---:|---:|"]
    for c in r["categories"]:
        if c["amount"] == 0 and not c["avg_prev"]:
            continue
        if c["amount"] < 0:
            L.append(f"| {c['category']} | {M(c['amount'])} (refunds exceeded purchases) | - | - | - |")
            continue
        L.append(f"| {c['category']}{' *' if c['essential'] else ''} | {M(c['amount'])} | "
                 f"{M(c['avg_prev']) if c['avg_prev'] is not None else '-'} | "
                 f"{M(c['delta'], signed=True) if c['delta'] is not None else '-'} | "
                 + (f"{c['share_of_income']:.0%} |" if c["share_of_income"] is not None else "- |"))
    L.append("\n\\* essential")
    if r["recurring"]:
        L += ["", f"## Recurring charges ({M(r['recurring_monthly_total'])}/month, "
                  f"{M(r['recurring_monthly_total']*12)}/year)", ""]
        for x in r["recurring"]:
            pi = f"  ⚠ up {x['price_increase']['pct']}%" if x["price_increase"] else ""
            L.append(f"- {x['merchant']} ({x['category']}, {x['period']}): {M(x['last_amount'])}{pi}")
    if r["emergency_fund"]:
        e = r["emergency_fund"]
        L += ["", "## Safety net", "", f"Liquid savings {M(e['liquid'])} covers "
              f"{e['months_covered']} months of essentials ({M(e['essential_monthly'])}/month)."
              if e["months_covered"] is not None else f"Liquid savings {M(e['liquid'])} (essentials not fully visible yet)."]
    if r["net_worth"]:
        n = r["net_worth"]
        L.append(f"Net worth {M(n['net'])} (assets {M(n['assets'])}, debts {M(n['liabilities'])}).")
    if r["goals"]:
        L += ["", "## Goals", ""]
        for g in r["goals"]:
            L.append(f"- {g['name']}: {M(g['saved']*100)} of {M(g['target']*100)} "
                     f"({g['progress_pct']}%), needs {M(g['required_monthly']*100)}/month until {g['by']}"
                     + (f"; planned {M(g['planned_monthly']*100)} -> {g['status']}" if g["planned_monthly"] is not None else ""))
    L += ["", "## Signals", ""] + ([f"- {x['text']}" for x in r["signals"]] or ["- none"])
    return "\n".join(x for x in L if x is not None)


REPORT_CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1d1d1b;--mute:#6b675f;--line:#e7e4dc;--track:#efece5;--acc:#2f6f5e;--warn:#c2552d;
--soft:#cfe2da;--oneoff:#8a8579;--actbg:#1d1d1b;--acttx:#fff;--actmute:#cfcbc1;--tagbg:#fbe6dc}
@media (prefers-color-scheme:dark){:root{--bg:#161614;--card:#22221f;--ink:#ecebe6;--mute:#a9a59c;--line:#363530;--track:#2f2e2a;
--acc:#6fb79f;--warn:#e07a52;--soft:#2f4a41;--oneoff:#9c978b;--actbg:#2b3a35;--acttx:#f3f1ea;--actmute:#c9d6d0;--tagbg:#3a2a22}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:36px 28px 48px}
.sample{background:#fff4d6;border:1px solid #e8d49a;color:#4f4110;padding:10px 14px;border-radius:12px;font-size:14px;margin-bottom:20px}
.sample a{color:inherit}
@media (prefers-color-scheme:dark){.sample{background:#3a331c;border-color:#5c5128;color:#f1e6c2}}
header{display:flex;justify-content:space-between;align-items:baseline;gap:8px 20px;flex-wrap:wrap}
h1{font:600 31px/1.15 Georgia,"Times New Roman",serif;margin:0;letter-spacing:-.01em}
.meta{color:var(--mute);font-size:14px;margin:0}
.lede{font-size:18px;line-height:1.45;margin:10px 0 22px;max-width:46em}
h2{margin:0 0 12px;font-size:13px;font-weight:650;text-transform:uppercase;letter-spacing:.07em;color:var(--mute)}
h2 .sub{text-transform:none;letter-spacing:0;font-weight:500}
h3{margin:16px 0 6px;font-size:14px;font-weight:600}
ul,ol{margin:0;padding:0}ul{list-style:none}
.card,.kpi{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.kpi h2{margin:0}.kv{font-size:27px;font-weight:650;margin-top:2px;font-variant-numeric:tabular-nums}
.ks{font-size:13px;color:var(--mute);min-height:1.5em}
.good{color:var(--acc);font-weight:600}.bad{color:var(--warn);font-weight:600}
.actions{background:var(--actbg);color:var(--acttx);border-radius:14px;padding:18px 22px;margin:14px 0}
.actions h2{color:var(--actmute)}.actions ol{padding-left:22px}.actions li{padding:3px 0;font-size:16px}
.grid{display:grid;grid-template-columns:1.5fr 1fr;gap:14px;align-items:start}
.stack>*+*{margin-top:14px}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;color:var(--mute);margin:0 0 4px}
.legend li{display:flex;align-items:center;gap:6px}
.sw{display:inline-block;width:14px;height:10px;border-radius:3px}
.sw.now{background:var(--acc)}.sw.over{background:var(--warn)}.sw.one{background:repeating-linear-gradient(135deg,var(--oneoff) 0 2px,transparent 2px 5px);border:1px solid var(--oneoff)}
.sw.avg{width:3px;height:14px;border-radius:1px;background:var(--ink)}.sw.saved{background:var(--soft)}
.cats li{display:grid;grid-template-columns:150px 1fr 96px 92px;gap:12px;align-items:center;padding:6px 0;font-size:14px}
.cn{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar{position:relative;height:12px;background:var(--track);border-radius:6px}
.seg{position:absolute;top:0;bottom:0;border-radius:6px}
.seg.now{left:0;background:var(--acc)}.seg.over{background:var(--warn)}
.seg.one{background:repeating-linear-gradient(135deg,var(--oneoff) 0 2px,transparent 2px 5px);border:1px solid var(--oneoff);border-radius:0 6px 6px 0}
.mark{position:absolute;top:-4px;bottom:-4px;width:3px;margin-left:-1px;background:var(--ink);border-radius:1px;box-shadow:0 0 0 1px var(--card)}
.amt{text-align:right;font-variant-numeric:tabular-nums}
.cd{text-align:right;font-size:13px;color:var(--mute);font-variant-numeric:tabular-nums;white-space:nowrap}
.cd.bad{color:var(--warn)}
.months li{display:grid;grid-template-columns:44px 1fr 150px;gap:12px;align-items:center;padding:6px 0;font-size:14px}
.months li.cur .ml{font-weight:700}.months .bar{height:14px}
.months li:not(.cur) .seg{opacity:.55}
.mv{text-align:right;font-size:13px;color:var(--mute);line-height:1.3;font-variant-numeric:tabular-nums}
.months li.cur .mv{color:var(--ink)}
.rows li{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-bottom:1px solid var(--line);font-size:14px}
.rows li:last-child{border:0}.rows .v{font-variant-numeric:tabular-nums;white-space:nowrap}
.tag{background:var(--tagbg);color:var(--warn);font-size:13px;font-weight:600;padding:1px 7px;border-radius:9px;margin-left:6px}
.sig li{padding:7px 0;border-bottom:1px solid var(--line);font-size:14px}.sig li:last-child{border:0}
.sig li.note{color:var(--mute)}
.big{font-size:26px;font-weight:650}.big small{font-size:15px;font-weight:500;color:var(--mute)}
.gauge{position:relative;height:12px;background:var(--track);border-radius:6px;margin:12px 0 22px}
.gauge .seg{left:0}.gauge .tick{position:absolute;top:-4px;bottom:-4px;width:3px;margin-left:-1px;background:var(--ink);border-radius:1px}
.gauge .tl{position:absolute;top:16px;transform:translateX(-50%);font-size:13px;color:var(--mute);white-space:nowrap}
.fine{font-size:13px;color:var(--mute);margin:4px 0 0}
.gt{display:flex;justify-content:space-between;font-size:15px;font-weight:600}
.goal+.goal{margin-top:16px}.goal .gauge{margin:8px 0 6px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
footer{margin-top:18px;font-size:13px;color:var(--mute)}
@media screen and (max-width:760px){
.wrap{padding:22px 16px 36px}header{display:block}h1{font-size:26px}.meta{margin-top:4px}.lede{font-size:16px}
.kpis{grid-template-columns:repeat(2,1fr);gap:10px}.kpi{padding:14px}.kv{font-size:22px}
.grid{grid-template-columns:1fr}
.cats li{grid-template-columns:1fr 84px;grid-template-areas:"n a" "b d";gap:4px 12px}
.cats .cn{grid-area:n}.cats .bar{grid-area:b}.cats .amt{grid-area:a}.cats .cd{grid-area:d}
.months li{grid-template-columns:40px 1fr;grid-template-areas:"m b" "m v";gap:4px 12px}
.months .ml{grid-area:m}.months .bar{grid-area:b}.months .mv{grid-area:v;text-align:left}
.actions{padding:16px 18px}.actions li{font-size:15px}}
@media print{
:root{--bg:#fff;--card:#fff;--actbg:#fff;--acttx:#1d1d1b;--actmute:#6b675f}
body{font-size:13px}.wrap{max-width:none;padding:0}.grid{display:block}.stack>*+*,.grid>.stack+.stack{margin-top:10px}
.lede{margin-bottom:12px}.actions{margin:10px 0}.card{padding:10px 16px}.cats li,.months li{padding:2px 0}
.rows li,.sig li{padding:3px 0}h2{margin-bottom:6px}h3{margin:8px 0 2px}.kpi{padding:10px 14px}.kv{font-size:22px}
.big{font-size:20px}.gauge{margin:8px 0 18px}footer{margin-top:8px}
.grid>.stack+.stack{display:grid;grid-template-columns:1fr 1fr;gap:10px;align-items:start}
.grid>.stack+.stack>*{margin-top:0}.grid>.stack+.stack>:first-child{grid-row:span 2}
.card,.kpi,.actions{break-inside:avoid;box-shadow:none}.actions{border:2px solid #1d1d1b}
.sample{display:none}*{-webkit-print-color-adjust:exact;print-color-adjust:exact}
@page{margin:10mm}h1{font-size:26px}footer{font-size:13px}}
"""

FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' "
           "rx='7' fill='%232f6f5e'/%3E%3Crect x='7' y='16' width='4' height='9' rx='1' fill='%23fff'/%3E%3Crect x='14' "
           "y='10' width='4' height='15' rx='1' fill='%23fff'/%3E%3Crect x='21' y='6' width='4' height='19' rx='1' "
           "fill='%23fff'/%3E%3C/svg%3E")


def _day(iso):
    d = date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def _mon(ym, fmt="%b"):
    return datetime.strptime(ym, "%Y-%m").strftime(fmt)


def plain_signals(r, actions):
    """'What I noticed' in the same plain voice as the actions; drops what the headline or an action already says."""
    sym = r["currency_symbol"]
    W = lambda c: money_whole(c, sym)
    out = []
    for x in r["signals"]:
        t, nums, note = x["type"], [], False
        if t == "savings_rate_down":
            continue                                    # the headline says it
        if t == "category_up":
            nums = [W(x["amount"]), W(x["avg_prev"])]
            txt = f"{x['category']} came to {nums[0]}, against a usual {nums[1]}."
        elif t == "creep":
            nums = [W(v) for v in x["series"]]
            txt = f"{x['category']} has gone up {len(x['series']) - 1} months in a row: " + " → ".join(nums) + "."
        elif t == "one_off":
            nums = [W(x["amount"])]
            txt = (f"One-off: {nice_name(x['merchant'])}, {nums[0]} on {_day(x['date'])}"
                   + (", the first purchase there" if "first purchase" in x["text"] else "")
                   + f". It's counted in {x['category'].lower()}, but kept apart from your habits.")
        elif t == "new_subscription":
            nums = [W(x["amount"])]
            txt = f"New subscription: {nice_name(x['merchant'])}, {nums[0]} a month."
        elif t == "price_increase":
            nums = [W(x["from"]), W(x["to"])]
            txt = f"{nice_name(x['merchant'])} went up {round(x['pct'])}%: {nums[0]} → {nums[1]} a month."
        elif t == "income_change":
            nums = [W(x["from"]), W(x["to"])]
            word = "up" if x["to"] > x["from"] else "down"
            txt = f"Your regular pay is {word}: about {nums[0]} → {nums[1]} a month, bonuses aside."
        elif t == "goal_behind":
            g = next((g for g in r["goals"] if g["name"] == x["goal"]), None)
            if not g:
                continue
            nums = [W(g["required_monthly"] * 100), W((g["planned_monthly"] or 0) * 100)]
            txt = f"{g['name']} needs {nums[0]} a month; you're putting in {nums[1]}."
        elif t == "reversed":
            nums = [W(x["amount"])]
            txt = (f"{nice_name(x['merchant'])} charged {nums[0]} on {_day(x['date'])} and refunded it on "
                   f"{_day(x['refund_date'])}, so it's left out.")
        elif t == "emergency_low":
            txt = f"Your safety net covers {x['months']} months of essentials. Under 3 months is the first thing to fix."
        elif t == "unseen_transfers":
            nums = [W(x["amount"])]
            txt = (f"{nums[0]} went to accounts or cards with no statement here. If one is a credit card bill, "
                   "that card's spending is missing from this review.")
        elif t == "net_refund":
            txt = f"{x['category']}: refunds were bigger than purchases this month, probably for something bought earlier."
        elif t == "uncategorized":
            txt, note = x["text"].replace("still uncategorized", "still need a category") + ".", True
        else:
            txt = re.sub(r"\b(\d{4}-\d{2}-\d{2})\b", lambda mm: _day(mm.group(1)), x["text"]).rstrip(".") + "."
            note = True
        if nums and actions and all(any(n in a for a in actions) for n in nums):
            continue                                    # an action already says this
        out.append((txt, note))
    return [o for o in out if not o[1]] + [o for o in out if o[1]]   # observations first, caveats after


def render_html(r, actions, path, banner_html=""):
    sym = r["currency_symbol"]
    esc = html.escape
    W = lambda c: money_whole(c, sym)
    m = lambda c: esc(W(c))
    s, b, va = r["summary"], r["baseline"], r.get("vs_avg") or {}
    month_name = _mon(r["month"], "%B %Y")

    def delta(v, good_when_up, unit="money", label="vs avg"):
        if v is None:
            return ""
        if (unit == "money" and abs(v) < 100) or (unit == "pts" and v == 0):
            return f'<span aria-label="same as average">– same as avg</span>'
        up = v > 0
        mag = m(abs(v)) if unit == "money" else f"{abs(v)} pts"
        cls = "good" if up == good_when_up else "bad"
        word = "up" if up else "down"
        return (f'<span class="{cls}"><span aria-hidden="true">{"▲" if up else "▼"}</span>'
                f'<span class="sr">{word} </span> {mag}</span> {label}')

    def kpi(label, val, sub):
        return f'<li class="kpi"><h2>{label}</h2><div class="kv">{val}</div><div class="ks">{sub or "&nbsp;"}</div></li>'

    rate = f"{s['savings_rate']:.0%}" if s["savings_rate"] is not None else "n/a"
    if s["income"] > 0:
        kpis = (kpi("Income", m(s["income"]),
                    "stated take-home" if s.get("income_source") == "profile" else (delta(va.get("income"), True) or "this month"))
                + kpi("Spent", m(s["spending"]), delta(va.get("spending"), False) or "no average yet")
                + kpi("Saved", m(s["saved"]), f"incl. {m(s['invested'])} invested" if s["invested"] else "after spending")
                + kpi("Savings rate", rate, delta(va.get("savings_rate_pts"), True, unit="pts") or "of income"))
    else:
        top = max(r["categories"], key=lambda c: c["amount"], default=None)
        kpis = (kpi("Spent", m(s["spending"]), delta(va.get("spending"), False) or "no average yet")
                + kpi("Biggest category", esc(top["category"]) if top else "–", m(top["amount"]) if top else "")
                + kpi("Recurring", m(r["recurring_monthly_total"]), "per month")
                + kpi("Savings rate", "?", "income not in these statements"))

    # ---- where it went: fixed and flexible, each on its own scale
    def cat_rows(cats):
        mx = max([c["amount"] for c in cats] + [c["avg_prev"] or 0 for c in cats] + [1])
        rows = []
        for c in cats:
            one = max(0, min(c.get("one_off") or 0, c["amount"]))
            habit = c["amount"] - one
            avg = c["avg_prev"]
            over = bool(avg) and habit > avg * 1.25
            hw, ow = 100 * habit / mx, 100 * one / mx
            d = c["delta"]
            if d is None:
                dt = '<span class="sr">no earlier month</span>'
            elif abs(d) < 100:
                dt = '–<span class="sr"> no change</span>'
            else:
                dt = (f'<span aria-hidden="true">{"▲" if d > 0 else "▼"}</span>'
                      f'<span class="sr">{"up" if d > 0 else "down"} </span> {m(abs(d))}')
            label = (f"{c['category']}: {W(c['amount'])} this month"
                     + (f", including a {W(one)} one-off" if one else "")
                     + (f"; previous average {W(avg)}" if avg is not None else "")
                     + ("; habits well over average" if over else ""))
            rows.append(
                f'<li><span class="cn">{esc(c["category"])}</span>'
                f'<span class="bar" role="img" aria-label="{esc(label)}">'
                f'<span class="seg now{" over" if over else ""}" style="width:{hw:.1f}%"></span>'
                + (f'<span class="seg one" style="left:{hw:.1f}%;width:{ow:.1f}%"></span>' if one else "")
                + (f'<span class="mark" style="left:{100 * avg / mx:.1f}%"></span>' if avg else "")
                + f'</span><span class="amt">{m(c["amount"])}</span>'
                f'<span class="cd{" bad" if over else ""}">{dt}</span></li>')
        return "".join(rows)

    cats = [c for c in r["categories"] if c["amount"] > 0]
    fixed = [c for c in cats if c.get("fixed")]
    flex = [c for c in cats if not c.get("fixed")][:10]
    where = ('<ul class="legend" aria-label="Legend"><li><i class="sw now"></i>this month</li>'
             '<li><i class="sw over"></i>well over average</li><li><i class="sw avg"></i>previous average</li>'
             '<li><i class="sw one"></i>one-off purchase</li></ul>')
    if flex:
        where += f'<h3>Flexible spending</h3><ul class="cats">{cat_rows(flex)}</ul>'
    if fixed:
        where += f'<h3>Fixed costs</h3><ul class="cats">{cat_rows(fixed)}</ul>'

    # ---- income vs spending, one row per month
    hist = r["history"]
    hmax = max([h["income"] for h in hist] + [h["spending"] for h in hist] + [1])
    mrows = []
    for h in hist:
        cur = h["month"] == r["month"]
        sw = 100 * min(h["spending"], max(h["income"], h["spending"])) / hmax
        iw = 100 * h["income"] / hmax
        saved = h["income"] - h["spending"]
        if not h["income"]:
            res = "income not in statements"
        else:
            res = (f'saved {m(saved)}' if saved >= 0 else
                   f'<span class="bad"><span aria-hidden="true">▼</span> overspent {m(-saved)}</span>')
        mrows.append(
            f'<li class="{"cur" if cur else ""}"><span class="ml">{_mon(h["month"])}</span>'
            f'<span class="bar" role="img" aria-label="{esc(_mon(h["month"], "%B"))}: income {esc(W(h["income"]))}, '
            f'spent {esc(W(h["spending"]))}">'
            f'<span class="seg" style="left:0;width:{iw:.1f}%;background:var(--soft)"></span>'
            f'<span class="seg now" style="width:{sw:.1f}%"></span></span>'
            f'<span class="mv">{m(h["spending"])}' + (f' of {m(h["income"])}' if h["income"] else " spent")
            + f'<br>{res}</span></li>')
    trend = ('<ul class="legend" aria-label="Legend"><li><i class="sw now"></i>spent</li>'
             '<li><i class="sw saved"></i>left over</li></ul>'
             f'<ul class="months">{"".join(mrows)}</ul>') if hist else ""

    # ---- recurring
    rec = "".join(
        f'<li><span>{esc(nice_name(x["merchant"]))}</span><span class="v">{m(x["last_amount"])}'
        + (f'<span class="tag"><span aria-hidden="true">▲</span><span class="sr">price up </span> {round(x["price_increase"]["pct"])}%</span>'
           if x["price_increase"] else "") + "</span></li>"
        for x in r["recurring"])

    # ---- safety net
    ef = r["emergency_fund"]
    ef_html = ""
    if ef:
        if ef.get("months_covered") is not None:
            tgt = ef.get("target_months", 6)
            scale = max(tgt * 1.25, ef["months_covered"])
            pct, tp = 100 * ef["months_covered"] / scale, 100 * tgt / scale
            if ef.get("gap"):
                status = (f'<span class="bad"><span aria-hidden="true">▼</span> {ef["months_short"]} months short</span>, '
                          f'{m(ef["gap"])} to go')
            else:
                status = (f'<span class="good"><span aria-hidden="true">✓</span> at or above</span> '
                          f'your {tgt}-month target')
            ef_html = (f'<section class="card"><h2>Safety net</h2>'
                       f'<div class="big">{ef["months_covered"]} months <small>of essentials</small></div>'
                       f'<div class="gauge" role="img" aria-label="{ef["months_covered"]} of {tgt} months target">'
                       f'<span class="seg now" style="width:{pct:.1f}%"></span>'
                       f'<span class="tick" style="left:{tp:.1f}%"></span>'
                       f'<span class="tl" style="left:{tp:.1f}%">{tgt}-month target</span></div>'
                       f'<p class="fine" style="color:var(--ink)">{status}</p>'
                       f'<p class="fine">{m(ef["liquid"])} set aside · essentials {m(ef["essential_monthly"])} a month</p></section>')
        else:
            ef_html = (f'<section class="card"><h2>Safety net</h2><div class="big">{m(ef["liquid"])}</div>'
                       '<p class="fine">set aside. Essentials (like rent) aren\'t all in these statements yet, '
                       'so this can\'t be counted in months.</p></section>')

    # ---- goals
    goals = []
    for g in r["goals"]:
        pct = round(g["progress_pct"] or 0)
        by = _mon(g["by"], "%B %Y") if re.match(r"^\d{4}-\d{2}$", str(g["by"])) else esc(str(g["by"]))
        if g["status"] == "on track":
            st = '<span class="good"><span aria-hidden="true">✓</span> on track</span>'
        elif g["status"] == "behind":
            st = (f'<span class="bad"><span aria-hidden="true">▼</span> {m(g["shortfall_monthly"] * 100)}/mo short</span> '
                  f'(needs {m(g["required_monthly"] * 100)}, you put in {m((g["planned_monthly"] or 0) * 100)})')
        else:
            st = f'needs {m(g["required_monthly"] * 100)}/mo'
        goals.append(
            f'<div class="goal"><div class="gt"><span>{esc(g["name"])}</span><span>{pct}%</span></div>'
            f'<div class="gauge" role="img" aria-label="{esc(g["name"])}: {pct}% saved">'
            f'<span class="seg now" style="width:{min(100, pct)}%"></span></div>'
            f'<p class="fine">{m(g["saved"] * 100)} of {m(g["target"] * 100)} · by {by}</p>'
            f'<p class="fine" style="color:var(--ink)">{st}</p></div>')

    icon = '<span aria-hidden="true">ⓘ </span>'
    noticed = "".join(f'<li class="{"note" if n else ""}">{icon if n else ""}{esc(t)}</li>'
                      for t, n in plain_signals(r, actions)[:8])
    acts = "".join(f"<li>{esc(a)}</li>" for a in actions)
    cw = r["compared_with"]
    meta = ("vs " + (_mon(cw[0]) if len(cw) == 1 else f"{_mon(cw[0])}–{_mon(cw[-1])}") + " average") if cw else "first month on record"

    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<title>Money review – {esc(month_name)}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="Monthly money review for {esc(month_name)}, generated locally by money-coach.">
<meta name="color-scheme" content="light dark">
<link rel="icon" href="{FAVICON}"><style>{REPORT_CSS}</style></head><body><main class="wrap">
{banner_html}
<header><h1>Money review · {esc(month_name)}</h1><p class="meta">{esc(meta)}</p></header>
<p class="lede">{esc(r.get("headline") or "")}</p>
<section aria-label="Summary"><ul class="kpis">{kpis}</ul></section>
{'<section class="actions"><h2>This month, do three things</h2><ol>' + acts + '</ol></section>' if acts else '<div style="height:14px"></div>'}
<div class="grid"><div class="stack">
<section class="card"><h2>Where it went</h2>{where}</section>
{'<section class="card"><h2>Income vs spending</h2>' + trend + '</section>' if trend else ''}
{'<section class="card"><h2>What I noticed</h2><ul class="sig">' + noticed + '</ul></section>' if noticed else ''}
</div><div class="stack">
<section class="card"><h2>Recurring <span class="sub">· {m(r['recurring_monthly_total'])}/mo</span></h2><ul class="rows">{rec or '<li>None detected yet</li>'}</ul></section>
{ef_html}
{'<section class="card"><h2>Goals</h2>' + ''.join(goals) + '</section>' if goals else ''}
</div></div>
<footer>Generated locally by money-coach from your own statements. Nothing left this computer. Education, not investment or tax advice.</footer>
</main></body></html>"""
    Path(path).write_text(doc, encoding="utf-8")


def cmd_report(a):
    p = load_profile()
    con = connect()
    ym, ms, note = pick_month(con, a.month)
    r = build_report(con, p, ym, ms, note)
    if a.action:
        con.execute("DELETE FROM actions WHERE month=? AND status='open'", (ym,))
        con.executemany("INSERT INTO actions(month, text, created_at) VALUES (?,?,?)",
                        [(ym, t, datetime.now().isoformat(timespec="seconds")) for t in a.action])
        con.commit()
    if a.html:
        render_html(r, a.action or [], a.html)
        print(f"HTML report written to {a.html}", file=sys.stderr)
    if a.json:
        print(json.dumps(r, indent=2, ensure_ascii=False, default=str))
    elif not a.html or a.markdown:
        print(render_markdown(r))


def cmd_recurring(a):
    p = load_profile()
    con = connect()
    rec = detect_recurring(con)
    if not a.all:
        rec = [r for r in rec if r["active"]]
    sym = p["currency_symbol"]
    print(json.dumps([dict(r, last_amount=money(r["last_amount"], sym), monthly_cost=money(r["monthly_cost"], sym),
                           yearly_cost=money(r["yearly_cost"], sym)) for r in rec], indent=2, ensure_ascii=False))


def cmd_trend(a):
    p = load_profile()
    con = connect()
    ms = months_with_data(con)[-a.months:]
    sym = p["currency_symbol"]
    out = []
    for ym in ms:
        s = month_summary(con, ym)
        row = {"month": ym, "income": money(s["income"], sym), "spending": money(s["spending"], sym),
               "saved": money(s["saved"], sym),
               "savings_rate": f"{s['savings_rate']:.0%}" if s["savings_rate"] is not None else None}
        if a.category:
            row[a.category] = money(s["by_category"].get(a.category, 0), sym)
        out.append(row)
    print(json.dumps(out, indent=2, ensure_ascii=False))


def cmd_goals(a):
    p = load_profile()
    con = connect()
    ms = months_with_data(con)
    start = add_months(ms[-1], 1) if ms else date.today().strftime("%Y-%m")
    print(json.dumps([goal_status(g, 0, start) for g in (p.get("goals") or [])], indent=2, ensure_ascii=False))


def cmd_actions(a):
    con = connect()
    if a.done or a.skip:
        st, i = ("done", a.done) if a.done else ("skipped", a.skip)
        n = con.execute("UPDATE actions SET status=? WHERE id=?", (st, i)).rowcount
        con.commit()
        print(f"Action {i} marked {st} ({n} row)")
        return
    rows = con.execute("SELECT id, month, text, status FROM actions ORDER BY month DESC, id LIMIT ?", (a.limit,)).fetchall()
    print(json.dumps([dict(r) for r in rows], indent=2, ensure_ascii=False))


def cmd_afford(a):
    """Size a purchase against this person's real surplus, safety net and goals."""
    p = load_profile()
    con = connect()
    ym, ms, _ = pick_month(con, None)
    recent = [month_summary(con, m) for m in [m for m in ms if m <= ym][-3:]]
    sym = p["currency_symbol"]
    cost = int(round(a.amount * 100))
    # cash surplus = what is left after spending AND regular investing
    surplus = statistics.median([s["saved"] - s["invested"] for s in recent])
    income = statistics.median([s["income"] for s in recent])
    ess = statistics.mean([sum(v for k, v in s["by_category"].items() if k in p["essential_categories"]) for s in recent])
    bals = latest_balances(con)
    liquid = sum(b["amount_cents"] for b in bals if b["liquid"] and b["kind"] == "asset") if bals else None
    out = {"amount": money_whole(cost, sym), "based_on_months": [s["month"] for s in recent],
           "typical_monthly_income": money_whole(int(income), sym),
           "typical_cash_surplus_after_investing": money_whole(int(surplus), sym)}
    if a.monthly:
        new_surplus = surplus - cost
        out.update(kind="monthly", surplus_after=money_whole(int(new_surplus), sym),
                   savings_rate_before=f"{(surplus + statistics.median([s['invested'] for s in recent])) / income:.0%}" if income else None,
                   savings_rate_after=f"{(new_surplus + statistics.median([s['invested'] for s in recent])) / income:.0%}" if income else None,
                   yearly_cost=money_whole(cost * 12, sym))
        verdict = "comfortable" if new_surplus >= 0.5 * surplus else ("stretch" if new_surplus > 0 else "not without cutting elsewhere")
    else:
        months_of_surplus = cost / surplus if surplus > 0 else None
        out.update(kind="one-time", months_of_surplus=round(months_of_surplus, 1) if months_of_surplus else None)
        if liquid is not None and ess > 0:
            out.update(safety_net_months_now=round(liquid / ess, 1),
                       safety_net_months_if_paid_from_savings=round((liquid - cost) / ess, 1))
        after = (liquid - cost) / ess if liquid is not None and ess > 0 else None
        if months_of_surplus is not None and months_of_surplus <= 1:
            verdict = "comfortable: one month of surplus covers it"
        elif after is not None and after >= 6:
            verdict = "comfortable from savings: the safety net stays at 6+ months"
        elif months_of_surplus is not None and months_of_surplus <= 3:
            n = int(-(-months_of_surplus // 1))
            verdict = (f"stretch: set aside the surplus for about {n} months first"
                       + (f"; paying today from savings would leave the safety net at {after:.1f} months" if after is not None else ""))
        else:
            verdict = "not yet: it is more than 3 months of surplus"
    goals = p.get("goals") or []
    if goals and surplus > 0:
        out["goal_delay_months_if_taken_from_goal_money"] = round((cost * (12 if a.monthly else 1)) / surplus, 1)
    out["verdict"] = verdict
    print(json.dumps(out, indent=2, ensure_ascii=False))


# ----------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(prog="fin.py", description=__doc__)
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("init", help="create the ledger and a profile template")
    s.add_argument("--country", default="IN", help="IN, US, or another ISO code")
    s.add_argument("--currency"); s.add_argument("--symbol"); s.add_argument("--date-order", choices=["DMY", "MDY"])
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_init)

    s = sp.add_parser("status", help="what is in the ledger"); s.set_defaults(fn=cmd_status)

    s = sp.add_parser("import", help="import a CSV statement")
    s.add_argument("file"); s.add_argument("--account", required=True, help="a short name, e.g. 'Savings' or 'Credit card'")
    s.add_argument("--card", action="store_true",
                   help="credit card export: unsigned amounts are purchases, 'Cr'/minus/brackets are payments and refunds")
    s.add_argument("--flip", action="store_true", help="negate every amount (last resort if signs are still reversed)")
    s.add_argument("--date-format", help="strptime format, e.g. %%d/%%m/%%Y")
    s.add_argument("--currency", help="the statement's currency if not your home currency, e.g. AED, SGD, USD")
    s.add_argument("--rate", type=float, help="home-currency units per 1 unit of --currency (state where the rate came from)")
    s.add_argument("--period", nargs=2, metavar=("START", "END"),
                   help="statement period as YYYY-MM-DD YYYY-MM-DD, if the file does not say")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_import)

    s = sp.add_parser("uncategorized", help="merchants still needing a category")
    s.add_argument("--limit", type=int, default=40); s.set_defaults(fn=cmd_uncategorized)

    s = sp.add_parser("merchants", help="merchants with category and totals")
    s.add_argument("--category"); s.add_argument("--limit", type=int, default=60); s.set_defaults(fn=cmd_merchants)

    s = sp.add_parser("set-category", help="teach a merchant's category (saved as a rule) or fix one transaction")
    s.add_argument("--merchant"); s.add_argument("--id", type=int); s.add_argument("--category", required=True)
    s.add_argument("--force", action="store_true", help="save a rule even if no current transaction matches")
    s.set_defaults(fn=cmd_set_category)

    s = sp.add_parser("recategorize", help="re-apply all rules"); s.set_defaults(fn=cmd_recategorize)

    s = sp.add_parser("balance", help="record an account balance (for safety net and net worth)")
    s.add_argument("--account", required=True); s.add_argument("--amount", type=float, required=True)
    s.add_argument("--kind", choices=["asset", "liability"], default="asset")
    s.add_argument("--liquid", action="store_true", help="counts toward the emergency fund")
    s.add_argument("--date"); s.set_defaults(fn=cmd_balance)

    s = sp.add_parser("report", help="monthly review")
    s.add_argument("--month", help="YYYY-MM; default latest complete month")
    s.add_argument("--json", action="store_true"); s.add_argument("--markdown", action="store_true")
    s.add_argument("--html", help="write a one-page HTML report to this path")
    s.add_argument("--action", action="append", help="an action line for the HTML report (repeat up to 3)")
    s.set_defaults(fn=cmd_report)

    s = sp.add_parser("recurring", help="subscriptions and other fixed charges")
    s.add_argument("--all", action="store_true", help="include ones that stopped"); s.set_defaults(fn=cmd_recurring)

    s = sp.add_parser("trend", help="month-by-month totals")
    s.add_argument("--months", type=int, default=12); s.add_argument("--category"); s.set_defaults(fn=cmd_trend)

    s = sp.add_parser("goals", help="what each goal needs per month"); s.set_defaults(fn=cmd_goals)

    s = sp.add_parser("debt", help="avalanche vs snowball payoff plans")
    s.add_argument("--extra", type=float, default=0, help="extra paid per month on top of minimums")
    s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_debt)

    s = sp.add_parser("actions", help="actions from past reviews, to follow up on")
    s.add_argument("--done", type=int, help="mark an action id done"); s.add_argument("--skip", type=int)
    s.add_argument("--limit", type=int, default=12); s.set_defaults(fn=cmd_actions)

    s = sp.add_parser("afford", help="can I afford X? sized against surplus, safety net and goals")
    s.add_argument("amount", type=float, help="cost in whole currency units")
    s.add_argument("--monthly", action="store_true", help="a recurring monthly cost (EMI, subscription, rent rise)")
    s.set_defaults(fn=cmd_afford)

    s = sp.add_parser("sql", help="read-only SQL for ad-hoc questions")
    s.add_argument("query"); s.add_argument("--limit", type=int, default=200); s.set_defaults(fn=cmd_sql)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
