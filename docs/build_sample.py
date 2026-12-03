#!/usr/bin/env python3
"""Rebuild docs/index.html, the public sample review, from fictional statements.

    python3 docs/build_sample.py

Everything is made up: statements come from make_sample.py, balances and the goal are set below.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "money-coach" / "scripts"
FIN = str(SCRIPTS / "fin.py")
OUT = ROOT / "docs" / "index.html"

ACTIONS = [
    "Cap food delivery at $350 this month: it hit $551 vs a $285 average, so the cap frees about $200.",
    "Rebuild the safety net: it covers 5.5 months of essentials. $1,534 more reaches 6 months, about 4 months at $400.",
    "The Japan trip needs $467 a month to land by Sept 2027; at $400 it slips to Nov. Move $67 of the dining savings into it.",
]
BANNER = ('<p class="sample">Sample report with made-up numbers, generated from the fictional statements in '
          '<code>make_sample.py</code>. <a href="https://github.com/Parag08/money-coach">Get the skill on GitHub</a>.</p>')


def run(*args):
    subprocess.run([sys.executable, *args], check=True, stdout=subprocess.DEVNULL)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MONEY_COACH_HOME"] = str(Path(tmp) / "home")
        stm = Path(tmp) / "statements"
        run(str(SCRIPTS / "make_sample.py"), "--out", str(stm), "--country", "US")
        run(FIN, "init", "--country", "US")
        for f in sorted(stm.glob("*.csv")):
            run(FIN, "import", str(f), "--account", f.stem, *(["--card"] if "card" in f.stem.lower() else []))
        for acct, amt, extra in [("High-yield savings", 14200, ["--liquid"]), ("Checking", 3100, ["--liquid"]),
                                 ("401(k)", 48500, []), ("Visa card", 1840, ["--kind", "liability"])]:
            run(FIN, "balance", "--account", acct, "--amount", str(amt), *extra)
        prof = Path(os.environ["MONEY_COACH_HOME"]) / "profile.json"
        p = json.loads(prof.read_text())
        p["goals"] = [{"name": "Japan trip", "target": 6000, "by": "2027-09", "saved": 1800,
                       "monthly_contribution": 400, "expected_return_pct": 0}]
        prof.write_text(json.dumps(p, indent=2))

        sys.path.insert(0, str(SCRIPTS))
        import fin
        con = fin.connect()
        prof_d = fin.load_profile()
        ym, ms, note = fin.pick_month(con, None)
        r = fin.build_report(con, prof_d, ym, ms, note)
        fin.render_html(r, ACTIONS, OUT, banner_html=BANNER)
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
