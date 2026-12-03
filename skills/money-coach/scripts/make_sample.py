#!/usr/bin/env python3
"""Generate made-up bank and credit card statements for trying money-coach.

Everything here is fictional. Usage:
    python3 make_sample.py --out ./sample --country IN   (or US)
"""
import argparse
import csv
import random
from datetime import date, timedelta
from pathlib import Path

MONTHS = [(2026, 8), (2026, 9), (2026, 10), (2026, 11)]

IN = {
    "salary": ("SALARY CREDIT NORTHWIND TECH PVT LTD", 185000),
    "rent": ("NEFT DR RENT NOV LANDLORD R SHARMA", 42000),
    "sip": ("ACH D- GROWW MF SIP 7781234", 15000),
    "fixed_bank": [
        (3, "UPI/{r}/BESCOM ELECTRICITY/bescom@ybl", (1800, 2600)),
        (7, "UPI/{r}/AIRTEL BROADBAND/airtel@icici", (999, 999)),
        (12, "ACH D- LIC OF INDIA PREMIUM", (3200, 3200)),
    ],
    "card_subs": [
        (2, "NETFLIX.COM MUMBAI", [649, 649, 649, 649]),
        (9, "SPOTIFY INDIA", [119, 119, 139, 139]),
        (15, "CULT FIT MEMBERSHIP", [1499, 1499, 1499, 1499]),
        (21, "GOOGLE ONE STORAGE", [130, 130, 130, 130]),
    ],
    "bank_var": [
        ("UPI/{r}/SWIGGY/swiggy@icici", 9, (220, 780)),
        ("UPI/{r}/ZOMATO/zomato@hdfcbank", 6, (250, 900)),
        ("UPI/{r}/BLINKIT/blinkit@ybl", 7, (300, 1400)),
        ("UPI/{r}/BIGBASKET/bb@okaxis", 3, (1500, 3800)),
        ("UPI/{r}/UBER INDIA/uber@icici", 8, (180, 650)),
        ("UPI/{r}/RAPIDO/rapido@ybl", 5, (60, 180)),
        ("UPI/{r}/RAHUL VERMA/rahulv@okicici", 2, (500, 2500)),
        ("UPI/{r}/HPCL FUEL STATION/hpcl@sbi", 2, (1500, 2500)),
    ],
    "card_var": [
        ("AMAZON PAY INDIA", 4, (450, 3800)),
        ("MYNTRA DESIGNS", 1, (1200, 4200)),
        ("BOOKMYSHOW", 1, (500, 1400)),
        ("APOLLO PHARMACY", 1, (300, 1200)),
        ("STARBUCKS COFFEE", 2, (350, 700)),
    ],
    "nov_extra_card": [("CROMA RETAIL", 54990, 18)],
    "nov_dining_boost": 2.0,
    "cc_payment": "CRED CLUB CC PAYMENT",
    "card_payment_in": "PAYMENT RECEIVED - THANK YOU",
    "bank_header": ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
    "bank_date": "%d/%m/%y",
    "card_date": "%d/%m/%Y",
    "start_bal": 210000,
    "preamble": ["SAMPLE BANK - STATEMENT OF ACCOUNT", "Account Holder: SAMPLE USER", "Account No: XXXXXXXX4821",
                 "Statement Period: 01/08/2026 to 30/11/2026", ""],
}

US = {
    "salary": ("NORTHWIND TECH PAYROLL DIRECT DEP", 3100),
    "salary_twice": True,
    "rent": ("RENT PAYMENT OAKWOOD APTS", 2150),
    "sip": ("VANGUARD BUY INVESTMENT", 600),
    "fixed_bank": [
        (4, "PG&E WEB ONLINE PAYMENT", (95, 160)),
        (8, "COMCAST XFINITY INTERNET", (80, 80)),
        (14, "GEICO AUTO INSURANCE", (142, 142)),
    ],
    "card_subs": [
        (2, "NETFLIX.COM", [15.49, 15.49, 15.49, 15.49]),
        (9, "SPOTIFY USA", [11.99, 11.99, 12.99, 12.99]),
        (15, "PLANET FITNESS CLUB", [24.99, 24.99, 24.99, 24.99]),
        (21, "GOOGLE ONE STORAGE", [2.99, 2.99, 2.99, 2.99]),
    ],
    "bank_var": [
        ("TRADER JOE'S #552", 4, (45, 140)),
        ("SHELL OIL 5741", 3, (38, 62)),
    ],
    "card_var": [
        ("DOORDASH*THAI BASIL", 5, (24, 58)),
        ("UBER *TRIP", 5, (12, 34)),
        ("AMAZON.COM*MK2", 4, (18, 140)),
        ("STARBUCKS STORE 1182", 6, (6, 11)),
        ("TARGET T-2231", 2, (30, 110)),
        ("CVS/PHARMACY #3321", 1, (12, 45)),
        ("CHIPOTLE 2211", 3, (12, 18)),
    ],
    "nov_extra_card": [("BEST BUY 00012", 1299.99, 18)],
    "nov_dining_boost": 2.0,
    "cc_payment": "CREDIT CARD AUTOPAY",
    "card_payment_in": "PAYMENT THANK YOU",
    "bank_header": ["Date", "Description", "Amount", "Balance"],
    "bank_date": "%m/%d/%Y",
    "card_date": "%m/%d/%Y",
    "start_bal": 9200,
    "preamble": [],
}


def rd(rng, lo, hi, cents):
    v = rng.uniform(lo, hi)
    return round(v, 2) if cents else float(round(v))


def gen(cfg, out, cents):
    rng = random.Random(42)
    bank, card = [], []
    is_dining = lambda d: any(k in d for k in ("SWIGGY", "ZOMATO", "DOORDASH", "STARBUCKS", "CHIPOTLE"))
    for mi, (y, m) in enumerate(MONTHS):
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
        bank.append((date(y, m, 1), cfg["salary"][0], cfg["salary"][1]))
        if cfg.get("salary_twice"):
            bank.append((date(y, m, 15), cfg["salary"][0], cfg["salary"][1]))
        bank.append((date(y, m, 2), cfg["rent"][0], -cfg["rent"][1]))
        bank.append((date(y, m, 5), cfg["sip"][0], -cfg["sip"][1]))
        for day, desc, (lo, hi) in cfg["fixed_bank"]:
            bank.append((date(y, m, day), desc.format(r=rng.randint(10**11, 10**12 - 1)), -rd(rng, lo, hi, cents)))
        for desc, n, (lo, hi) in cfg["bank_var"]:
            k = int(n * cfg["nov_dining_boost"]) if (mi == 3 and is_dining(desc)) else n
            for _ in range(k):
                bank.append((date(y, m, rng.randint(1, last)), desc.format(r=rng.randint(10**11, 10**12 - 1)),
                             -rd(rng, lo, hi, cents)))
        for day, desc, prices in cfg["card_subs"]:
            card.append((date(y, m, day), desc, -prices[mi]))
        for desc, n, (lo, hi) in cfg["card_var"]:
            k = int(n * cfg["nov_dining_boost"]) if (mi == 3 and is_dining(desc)) else n
            for _ in range(k):
                card.append((date(y, m, rng.randint(1, last)), desc, -rd(rng, lo, hi, cents)))
        if mi == 3:
            for desc, amt, day in cfg["nov_extra_card"]:
                card.append((date(y, m, day), desc, -amt))
    # pay each month's card bill on the 6th of the next month (if inside the window)
    for mi, (y, m) in enumerate(MONTHS[:-1]):
        total = -round(sum(a for d, _, a in card if d.year == y and d.month == m and a < 0), 2)
        ny, nm = MONTHS[mi + 1]
        bank.append((date(ny, nm, 6), cfg["cc_payment"], -total))
        card.append((date(ny, nm, 7), cfg["card_payment_in"], total))
    bank.sort(key=lambda r: r[0])
    card.sort(key=lambda r: r[0])

    out.mkdir(parents=True, exist_ok=True)
    with open(out / "sample_bank_statement.csv", "w", newline="") as f:
        for line in cfg["preamble"]:
            f.write(line + "\n")
        w = csv.writer(f)
        w.writerow(cfg["bank_header"])
        bal = cfg["start_bal"]
        for d, desc, amt in bank:
            bal = round(bal + amt, 2)
            ds = d.strftime(cfg["bank_date"])
            if len(cfg["bank_header"]) == 7:
                w.writerow([ds, desc, f"{rng.randint(10**11, 10**12-1):012d}", ds,
                            f"{-amt:,.2f}" if amt < 0 else "", f"{amt:,.2f}" if amt > 0 else "", f"{bal:,.2f}"])
            else:
                w.writerow([ds, desc, f"{amt:.2f}", f"{bal:.2f}"])
    with open(out / "sample_credit_card.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Transaction Date", "Description", "Amount"])
        for d, desc, amt in card:  # card exports list purchases as positive numbers
            w.writerow([d.strftime(cfg["card_date"]), desc, f"{-amt:.2f}"])
    return bal


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="./money-coach-sample")
    ap.add_argument("--country", default="IN", choices=["IN", "US"])
    a = ap.parse_args()
    cfg = IN if a.country == "IN" else US
    bal = gen(cfg, Path(a.out), cents=(a.country == "US"))
    print(f"Wrote {a.out}/sample_bank_statement.csv and sample_credit_card.csv (closing bank balance {bal:,.2f})")


if __name__ == "__main__":
    main()
