#!/usr/bin/env python3
"""Scored evaluation for money-coach.

Builds six months of fictional, deliberately messy statements in four layouts that
mimic real Indian bank and card exports, with a ground-truth label for every row,
runs fin.py on them exactly as the skill would, and scores:

  parse      rows imported, signs correct
  categories auto-categorized share, accuracy, questions the user must answer
  transfers  precision / recall of transfer detection
  totals     monthly income and spending error vs truth (after the user answers)
  recurring  precision / recall of subscription and fixed-charge detection
  signals    whether the planted events show up in the November review

Usage: python3 eval.py [--keep DIR] [--verbose]
"""
import argparse
import csv
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

FIN = Path(__file__).resolve().parent.parent / "scripts" / "fin.py"
MONTHS = [(2026, m) for m in range(6, 12)]  # Jun..Nov 2026
NOT_SPEND = {"Income", "Investments", "Transfer"}


# --------------------------------------------------------------- fixtures

class Book:
    def __init__(self):
        self.rows = []  # dicts: acct, date, desc, amt (rupees, signed), cat, transfer, merchant_truth

    def add(self, acct, d, desc, amt, cat, transfer=False, sub=None):
        self.rows.append(dict(acct=acct, date=d, desc=desc, amt=round(amt, 2), cat=cat,
                              transfer=transfer, sub=sub))


def build(seed=7):
    rng = random.Random(seed)
    b = Book()
    ref = lambda: str(rng.randint(10**11, 10**12 - 1))
    for mi, (y, m) in enumerate(MONTHS):
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
        D = lambda d: date(y, m, min(d, last))
        sal = 185000 if m < 10 else 205000  # hike in October
        b.add("A", D(1), f"NEFT CR-CITI0000001-NORTHWIND TECHNOLOGIES PVT LTD-SALARY {['JUN','JUL','AUG','SEP','OCT','NOV'][mi]}", sal, "Income")
        if m == 10:
            b.add("A", D(20), "NEFT CR-CITI0000001-NORTHWIND TECHNOLOGIES-DIWALI BONUS", 100000, "Income")
        # rent paid by UPI to a person: only the user can say it's rent
        b.add("A", D(3), f"UPI/{ref()}/SURESH KUMAR/sureshk77@oksbi/Payment from Ph", -42000, "Housing", sub="rent")
        b.add("A", D(5), f"ACH D- ICCL GROWW MUTUAL FUND-{ref()}", -15000, "Investments")
        b.add("A", D(10), f"EMI 0{mi+3}/24 BAJAJ FINANCE LTD LOAN {ref()}", -4500, "Debt Payments", sub="emi")
        b.add("A", D(6), f"UPI/{ref()}/BESCOM/bescom.bbps@hdfcbank/Electricity bill", -round(rng.uniform(1700, 2800)), "Utilities", sub="electricity")
        b.add("A", D(8), f"UPI/{ref()}/AIRTEL/airtelpayments@airtel/Broadband", -1178, "Utilities", sub="airtel")
        # move money to other own accounts, narration gives no hint it's a self transfer
        b.add("A", D(2), f"IMPS/P2A/{ref()}/RAVI K/ICIC0001234/savings", -20000, "Transfer", transfer=True)
        b.add("B", D(2), f"IMPS CR {ref()} RAVI K HDFC0000123", 20000, "Transfer", transfer=True)
        b.add("A", D(4), f"NEFT DR-KKBK0000456-RAVI K JOINT-{ref()}", -25000, "Transfer", transfer=True)
        b.add("C", D(4), f"NEFT CR HDFC0000123 RAVI K {ref()}", 25000, "Transfer", transfer=True)
        n_food = 8 + 3 * mi  # food delivery creeps up every month
        for _ in range(n_food):
            app = rng.choice(["SWIGGY", "ZOMATO"])
            b.add("A", D(rng.randint(1, last)), f"UPI/{ref()}/{app}/{app.lower()}@icici/Order", -round(rng.uniform(250, 750)), "Dining & Delivery")
        for _ in range(6):
            b.add("A", D(rng.randint(1, last)), f"UPI/{ref()}/BLINKIT/blinkit.payu@hdfcbank/Pay", -round(rng.uniform(300, 1500)), "Groceries")
        for _ in range(7):
            b.add("A", D(rng.randint(1, last)), f"UPI/{ref()}/Uber India Systems/uber.rzp@axisbank/ride", -round(rng.uniform(150, 600)), "Transport")
        b.add("A", D(rng.randint(10, 25)), f"ATW-{ref()[:6]}XXXXXX1234-S1ANBG12-BANGALORE", -5000, "Cash")
        # friends paying back their share of dinners: should reduce dining, not count as income
        b.add("A", D(rng.randint(5, 25)), f"UPI/{ref()}/ANKIT SHARMA/ankit.s@okaxis/dinner split", round(rng.uniform(600, 1400)), "Dining & Delivery")
        if m == 8:
            b.add("A", D(17), f"BIL/ONL/{ref()}/STAR HEALTH AND ALLIED INS/POLICY RENEWAL", -28000, "Insurance")
        # B: second savings account
        b.add("B", D(last), "Int.Pd:01-06-2026 to 30-06-2026" if m == 6 else f"Int.Pd:{last:02d}-{m:02d}-2026", round(rng.uniform(380, 520), 2), "Income")
        b.add("B", D(12), f"RD INSTALLMENT {ref()}", -5000, "Investments")
        # C: joint account for household
        b.add("C", D(7), f"UPI/{ref()}/MOM/mom.sharma@okhdfcbank/home", -10000, "Family", sub="mom")
        for _ in range(2):
            b.add("C", D(rng.randint(1, last)), f"POS {ref()[:4]}XXXXXXXX{ref()[:4]} DMART AVENUE SUPERMA", -round(rng.uniform(2500, 5500)), "Groceries")
        b.add("C", D(rng.randint(1, last)), f"UPI/{ref()}/SHELL INDIA MARKETS/shell@icici/fuel", -round(rng.uniform(2000, 3200)), "Fuel")
        # D: credit card
        b.add("D", D(4), "NETFLIX.COM MUMBAI IN", -(499 if m < 9 else 649), "Subscriptions", sub="netflix")
        b.add("D", D(11), "SPOTIFY SI MUMBAI", -119, "Subscriptions", sub="spotify")
        if m >= 7:
            b.add("D", D(14), "APPLE.COM/BILL CORK", -179, "Subscriptions", sub="apple")
        b.add("D", D(16), "CULTFIT CUREFIT HEALTHCARE BANGALORE", -1499, "Health", sub="cult")
        for _ in range(3):
            b.add("D", D(rng.randint(1, last)), "AMAZON PAY IN E COMMERC BANGALORE", -round(rng.uniform(400, 3500)), "Shopping")
        if m == 9:
            b.add("D", D(22), "AMAZON PAY IN E COMMERC BANGALORE REFUND", 2199, "Shopping")
            b.add("D", D(25), "LATE PAYMENT FEE", -750, "Fees & Interest")
            b.add("D", D(25), "IGST-VPS2509251234-RATE 18.0 -27 (Ref# ST252680083000010046735)", -135, "Fees & Interest")
        if m == 10:
            b.add("D", D(9), "MAKEMYTRIP INDIA PVT LTD NEW DELHI", -38400, "Travel")
        if m == 11:
            b.add("D", D(18), "RELIANCE DIGITAL RETAIL MUMBAI", -62000, "Shopping")
            b.add("D", D(2), "LINKEDIN PREMIUM SINGAPORE", -2499, "Subscriptions")
        b.add("D", D(rng.randint(1, last)), "MYNTRA DESIGNS PVT LTD BANGALORE", -round(rng.uniform(900, 3500)), "Shopping")

    # pay last month's card bill around the 7th, using a bank narration with no "credit card" words
    card_by_month = defaultdict(float)
    for r in b.rows:
        if r["acct"] == "D" and r["amt"] < 0:
            card_by_month[(r["date"].year, r["date"].month)] -= r["amt"]
        if r["acct"] == "D" and r["amt"] > 0 and not r["transfer"]:
            card_by_month[(r["date"].year, r["date"].month)] -= r["amt"]
    for (y, m), nxt in zip(MONTHS, MONTHS[1:]):
        amt = round(card_by_month[(y, m)], 2)
        b.add("A", date(*nxt, 7), f"BIL/ONL/{rng.randint(10**9, 10**10)}/HDFC CARDS/{rng.randint(10**5, 10**6)}", -amt, "Transfer", transfer=True)
        b.add("D", date(*nxt, 8), "PAYMENT RECEIVED BBPS", amt, "Transfer", transfer=True)
    b.rows.sort(key=lambda r: (r["date"], r["acct"]))
    return b


def money_in(v):  # Indian grouping 1,23,456.00
    s = f"{abs(v):.2f}"
    whole, frac = s.split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        out = ""
        while len(head) > 2:
            out = "," + head[-2:] + out
            head = head[:-2]
        whole = head + out + "," + tail
    return f"{whole}.{frac}"


def write_files(b, out):
    out.mkdir(parents=True, exist_ok=True)
    A = [r for r in b.rows if r["acct"] == "A"]
    # A: HDFC-like, split into two overlapping files (Jun-Aug and Aug-Nov)
    for name, lo, hi in (("bank_a_jun_aug.csv", date(2026, 6, 1), date(2026, 8, 31)),
                         ("bank_a_aug_nov.csv", date(2026, 8, 1), date(2026, 11, 30))):
        with open(out / name, "w", newline="") as f:
            f.write("SAMPLE BANK A\nStatement of account\n\nAccount No : XXXXXXXX4821\n\n")
            w = csv.writer(f)
            w.writerow(["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"])
            for r in A:
                if lo <= r["date"] <= hi:
                    ds = r["date"].strftime("%d/%m/%y")
                    w.writerow([ds, r["desc"], "0000" + str(abs(hash(r["desc"])) % 10**8), ds,
                                money_in(r["amt"]) if r["amt"] < 0 else "", money_in(r["amt"]) if r["amt"] > 0 else "", ""])
            f.write("\n*** End of statement ***\n")
    # B: ICICI-like, newest first, "(INR )" headers, serial numbers
    with open(out / "bank_b.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["S No.", "Value Date", "Transaction Date", "Cheque Number", "Transaction Remarks",
                    "Withdrawal Amount (INR )", "Deposit Amount (INR )", "Balance (INR )"])
        rows = sorted([r for r in b.rows if r["acct"] == "B"], key=lambda r: r["date"], reverse=True)
        for i, r in enumerate(rows, 1):
            ds = r["date"].strftime("%d/%m/%Y")
            w.writerow([i, ds, ds, "-", r["desc"], f"{-r['amt']:.2f}" if r["amt"] < 0 else "0.00",
                        f"{r['amt']:.2f}" if r["amt"] > 0 else "0.00", ""])
    # C: Kotak-like, one Amount column plus a "Dr / Cr" column
    with open(out / "bank_c.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Sl. No.", "Transaction Date", "Value Date", "Description", "Chq / Ref No.", "Amount", "Dr / Cr", "Balance", "Dr / Cr"])
        for i, r in enumerate([r for r in b.rows if r["acct"] == "C"], 1):
            ds = r["date"].strftime("%d-%m-%Y")
            w.writerow([i, ds, ds, r["desc"], "", money_in(r["amt"]), "DR" if r["amt"] < 0 else "CR", "", "CR"])
    # D: credit card, purchases unsigned, credits carry a "Cr" suffix
    with open(out / "card_d.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Transaction Details", "Amount (in Rs.)"])
        for r in [r for r in b.rows if r["acct"] == "D"]:
            amt = money_in(r["amt"]) + (" Cr" if r["amt"] > 0 else "")
            w.writerow([r["date"].strftime("%d %b %Y"), r["desc"], amt])


# --------------------------------------------------------------- running fin.py

def run(home, *args, check=True):
    env = dict(os.environ, MONEY_COACH_HOME=str(home))
    p = subprocess.run([sys.executable, str(FIN), *args], capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        return None, p.stderr.strip()
    out = p.stdout
    try:
        return json.loads(out[: out.rindex("]" if out.lstrip().startswith("[") else "}") + 1]), None
    except (ValueError, json.JSONDecodeError):
        return out, None


IMPORT_PLAN = [  # (file, account, extra args) as the skill's import step would choose them
    ("bank_a_jun_aug.csv", "Salary account", []),
    ("bank_a_aug_nov.csv", "Salary account", []),
    ("bank_b.csv", "Savings", []),
    ("bank_c.csv", "Joint", []),
    ("card_d.csv", "Credit card", ["--card"]),
]
ACCT = {"A": "Salary account", "B": "Savings", "C": "Joint", "D": "Credit card"}


def evaluate(work, verbose=False, supports_card=True):
    home = work / "home"
    fx = work / "fixtures"
    b = build()
    write_files(b, fx)
    run(home, "init", "--country", "IN")
    res = {"import_errors": []}
    for fname, acct, extra in IMPORT_PLAN:
        if extra == ["--card"] and not supports_card:
            extra = ["--flip"]
        out, err = run(home, "import", str(fx / fname), "--account", acct, *extra)
        if err:
            res["import_errors"].append(f"{fname}: {err.splitlines()[-1]}")

    db = home / "ledger.db"
    import sqlite3
    con = sqlite3.connect(db) if db.exists() else None
    got = [dict(zip(("id", "account", "date", "description", "merchant", "amount_cents", "category", "cat_source", "is_transfer"), r))
           for r in con.execute("SELECT id, account, date, description, merchant, amount_cents, category, cat_source, is_transfer FROM transactions")] if con else []

    # match imported rows to truth by account, date and absolute amount (+ desc prefix)
    truth = b.rows
    pool = defaultdict(list)
    for g in got:
        pool[(g["account"], g["date"], abs(g["amount_cents"]))].append(g)
    matched, missing = [], []
    for t in truth:
        k = (ACCT[t["acct"]], t["date"].isoformat(), int(round(abs(t["amt"]) * 100)))
        if pool[k]:
            strip = lambda x: re.sub(r"[^A-Z]", "", x.upper())[:20]
            best = next((g for g in pool[k] if strip(g["description"]) == strip(t["desc"])), pool[k][-1])
            pool[k].remove(best)
            matched.append((t, best))
        else:
            missing.append(t)
    extra = sum(len(v) for v in pool.values())
    sign_ok = sum(1 for t, g in matched if (g["amount_cents"] > 0) == (t["amt"] > 0))
    res["parse"] = {"truth_rows": len(truth), "imported": len(got), "matched": len(matched),
                    "missing": len(missing), "unexpected": extra,
                    "sign_accuracy": round(sign_ok / max(1, len(matched)), 3)}

    # transfers
    tp = sum(1 for t, g in matched if t["transfer"] and g["is_transfer"])
    fp = sum(1 for t, g in matched if not t["transfer"] and g["is_transfer"])
    fn = sum(1 for t, g in matched if t["transfer"] and not g["is_transfer"])
    res["transfers"] = {"precision": round(tp / max(1, tp + fp), 3), "recall": round(tp / max(1, tp + fn), 3),
                        "false_positives": fp, "missed": fn}

    # categories before the user answers anything
    nt = [(t, g) for t, g in matched if not t["transfer"]]
    auto = [(t, g) for t, g in nt if g["category"] != "Uncategorized"]
    acc = sum(1 for t, g in auto if g["category"] == t["cat"])
    wrong = [(t["desc"][:48], t["cat"], g["category"]) for t, g in auto if g["category"] != t["cat"]]
    # the questions the skill must ask: one per uncategorized merchant
    unc, _ = run(home, "uncategorized", "--limit", "500")
    unc = unc if isinstance(unc, list) else []
    res["categories"] = {"auto_share": round(len(auto) / max(1, len(nt)), 3),
                         "auto_accuracy": round(acc / max(1, len(auto)), 3),
                         "questions_for_user": len(unc), "wrong_examples": wrong[:8]}

    # simulate the user answering: label each uncategorized merchant with its true majority category
    by_m = defaultdict(lambda: defaultdict(int))
    for t, g in matched:
        by_m[g["merchant"]][t["cat"]] += 1
    for u in unc:
        cats = by_m.get(u["merchant"])
        if cats:
            cat = max(cats, key=cats.get)
            run(home, "set-category", "--merchant", u["merchant"], "--category", cat, check=False)

    # monthly totals vs truth
    errs = []
    for (y, m) in MONTHS:
        ym = f"{y:04d}-{m:02d}"
        rows = [t for t in truth if t["date"].strftime("%Y-%m") == ym and not t["transfer"]]
        t_inc = sum(t["amt"] for t in rows if t["cat"] == "Income")
        t_sp = -sum(t["amt"] for t in rows if t["cat"] not in NOT_SPEND)
        rep, err = run(home, "report", "--month", ym, "--json")
        if not isinstance(rep, dict):
            errs.append({"month": ym, "error": err or "no report"})
            continue
        s = rep["summary"]
        errs.append({"month": ym, "income_truth": round(t_inc), "income_got": round(s["income"] / 100),
                     "spend_truth": round(t_sp), "spend_got": round(s["spending"] / 100),
                     "spend_err_pct": round(100 * abs(s["spending"] / 100 - t_sp) / max(1, t_sp), 2)})
    res["totals"] = {"max_spend_err_pct": max([e.get("spend_err_pct", 100) for e in errs]),
                     "max_income_err": max([abs(e.get("income_got", 0) - e.get("income_truth", 0)) for e in errs]),
                     "months": errs if verbose else None}

    # recurring
    rec, _ = run(home, "recurring")
    rec = rec if isinstance(rec, list) else []
    truth_subs = {t["sub"] for t in truth if t["sub"]}
    sub_of = {}
    for t, g in matched:
        if t["sub"]:
            sub_of[g["merchant"]] = t["sub"]
    found = {sub_of.get(r["merchant"]) for r in rec}
    found.discard(None)
    fps = [r["merchant"] for r in rec if r["merchant"] not in sub_of]
    res["recurring"] = {"recall": round(len(found & truth_subs) / len(truth_subs), 3),
                        "precision": round(len(found) / max(1, len(found) + len(fps)), 3),
                        "missed": sorted(truth_subs - found), "false_positives": fps,
                        "netflix_increase_flagged": any(r.get("price_increase") and sub_of.get(r["merchant"]) == "netflix" for r in rec)}

    # November signals
    rep, _ = run(home, "report", "--month", "2026-11", "--json")
    texts = [s["text"] for s in rep.get("signals", [])] if isinstance(rep, dict) else []
    expect = {
        "dining_up": lambda: any("Dining" in t for t in texts),
        "big_purchase": lambda: any("RELIANCE" in t.upper() for t in texts),
        "new_subscription": lambda: any("LINKEDIN" in t.upper() for t in texts),
        "income_rise": lambda: any("income" in t.lower() and ("up" in t.lower() or "rose" in t.lower()) for t in texts),
        "one_off_reported_once": lambda: sum("RELIANCE" in t.upper() for t in texts) == 1,
    }
    res["signals"] = {k: f() for k, f in expect.items()}
    res["signals"]["noise"] = len(texts)
    if verbose:
        res["signals"]["texts"] = texts
    return res


def score(res):
    """One headline number out of 100, for comparing iterations."""
    p = res["parse"]
    parse = 25 * (p["matched"] / p["truth_rows"]) * p["sign_accuracy"] * (1 if p["unexpected"] == 0 else 0.8)
    tr = 15 * (res["transfers"]["precision"] + res["transfers"]["recall"]) / 2
    c = res["categories"]
    cat = 20 * (0.5 * c["auto_share"] + 0.5 * c["auto_accuracy"])
    tot = 20 * max(0.0, 1 - res["totals"]["max_spend_err_pct"] / 10)
    r = res["recurring"]
    rec = 10 * (r["recall"] + r["precision"]) / 2
    keys = ("dining_up", "big_purchase", "new_subscription", "income_rise", "one_off_reported_once")
    sig = 10 * sum(1 for k in keys if res["signals"][k]) / len(keys)
    rec = rec * (1 if r["netflix_increase_flagged"] else 0.8)
    return round(parse + tr + cat + tot + rec + sig, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", help="keep fixtures and ledger in this directory")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    work = Path(a.keep) if a.keep else Path(tempfile.mkdtemp(prefix="mc-eval-"))
    if work.exists() and a.keep:
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    help_txt = subprocess.run([sys.executable, str(FIN), "import", "-h"], capture_output=True, text=True).stdout
    res = evaluate(work, a.verbose, supports_card="--card" in help_txt)
    res["score"] = score(res)
    print(json.dumps(res, indent=2, ensure_ascii=False, default=str))
    if not a.keep:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
