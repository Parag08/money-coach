# money-coach

**A Claude Code skill that turns your bank and credit card statements into a personal finance coach.** Drop in last month's statements. Claude finds where the money went, catches subscriptions and price rises, checks your safety net and goals, and writes a one-page monthly review that ends with three actions sized in dollars. Everything runs on your own computer.

<p align="center">
  <img src="docs/sample-review.png" alt="A sample money-coach monthly review: income, spending and savings rate, spending by category against the previous average, recurring charges, safety net, goals, what changed, and three actions" width="800">
</p>

<p align="center">
  <a href="https://parag08.github.io/money-coach/"><b>▶ Open the sample review</b></a> (made-up numbers)
  &nbsp;·&nbsp; <a href="#install">Install</a>
  &nbsp;·&nbsp; <a href="#usage">Usage</a>
  &nbsp;·&nbsp; <a href="#how-it-works">How it works</a>
</p>

---

## What it does

- **Reads your statements as they come from the bank**: CSV exports and PDFs, including scanned ones and accounts in other currencies.
- **Sorts spending into categories** and remembers every correction, so it only asks about a merchant once. It asks you about payments to people (Zelle, Venmo, UPI) instead of guessing.
- **Leaves transfers out**: card bill payments and moves between your own accounts aren't counted twice.
- **Notices what a planner would notice**: a category that creeps up month after month, a one-off big purchase (reported once, not three times), a new subscription, a price rise, a raise in pay, a charge that was refunded.
- **Tracks the slow stuff**: savings rate, how many months your emergency fund covers, net worth, goals ("needs $467 a month to land by September"), and debt payoff (avalanche vs snowball, with the interest each one costs).
- **Answers questions** like "can I afford a $1,500 laptop?" against your actual surplus, safety net and goals.
- **Remembers its advice.** Next month's review starts by asking how last month's three actions went.
- **Says what it can't see.** If a month is only partly covered, income isn't in the statements, or money went to a card you didn't import, the review says so instead of showing a flattering number.

Works for the US (USD) and India (INR) out of the box, with US and India notes (401(k), IRA, HSA, PPF, NPS, tax regimes) in `references/`.

## Install

### Option 1: Claude Code plugin (recommended)

Run these in Claude Code **as two separate messages**:

```text
/plugin marketplace add https://github.com/Parag08/money-coach
```

```text
/plugin install money-coach@money-coach
```

**In the Claude desktop app** (or anywhere `/plugin` opens a dialog you can't finish), run the same two steps in a terminal:

```bash
claude plugin marketplace add https://github.com/Parag08/money-coach
```

```bash
claude plugin install money-coach@money-coach
```

Then start a new session: skills load when a session starts.

### Option 2: skills CLI

```bash
npx skills add Parag08/money-coach
```

### Option 3: manual

```bash
git clone https://github.com/Parag08/money-coach.git
mkdir -p ~/.claude/skills
cp -r money-coach/skills/money-coach ~/.claude/skills/
```

### Requirements

- Python 3.9+ (standard library only, nothing to `pip install`)
- For PDF statements: `pdftotext` (`brew install poppler` / `apt install poppler-utils`)
- For scanned PDFs: `tesseract` (`brew install tesseract`)

## Usage

Just talk to Claude:

- "Set up money-coach for me" (a short interview: take-home pay, goals, debts, which accounts are your emergency fund)
- "Import these statements" and point it at a folder of CSVs or PDFs
- "Review last month"
- "Where did my money go this year?"
- "Can I afford a $2,400 trip in March?"
- "What subscriptions am I paying for?"
- "How do I pay off my cards fastest with an extra $300 a month?"

Try it without real data first: ask Claude to "try money-coach with sample data", or run the generator from a clone of this repo:

```bash
python3 skills/money-coach/scripts/make_sample.py --out ./money-coach-sample --country US
```

That writes six months of fictional statements in different bank layouts. The [sample review](https://parag08.github.io/money-coach/) was made from them. To rebuild it after changing the report template, run `python3 docs/build_sample.py`.

The review is one self-contained HTML file: inline CSS, no scripts, fonts or network requests. It follows your system's light or dark theme and prints cleanly to PDF on A4 or Letter.

## How it works

Two rules make it trustworthy:

1. **Every number comes from code, never from the model's arithmetic.** Claude runs `fin.py` for totals, averages, comparisons and what-ifs, and writes the coaching around those numbers.
2. **Your data never leaves your machine.** Statements go into a local SQLite ledger at `~/.money-coach/` (override with `MONEY_COACH_HOME`). Account numbers are masked on import. The review is a local HTML file.

```
skills/money-coach/
├── SKILL.md                 how Claude coaches: setup, import, categorize, review, answer
├── scripts/fin.py           the engine (CLI + SQLite ledger), Python standard library only
├── scripts/default_rules.json   ~280 merchant rules + transfer patterns (US, India, a few foreign)
├── scripts/make_sample.py   fictional statements for trying it out
├── references/playbook.md   coaching priorities: safety net and expensive debt before optimizing
├── references/us.md, india.md   country notes (accounts, tax-advantaged options, limits to re-check yearly)
└── tests/eval.py            scored end-to-end test
```

`fin.py` commands: `init`, `status`, `import` (`--card`, `--currency/--rate`, `--period`, `--dry-run`), `uncategorized`, `set-category`, `recategorize`, `balance`, `report` (`--json`, `--markdown`, `--html`), `recurring`, `trend`, `goals`, `debt`, `afford`, `actions`, `sql` (read-only).

**Importing.** CSV headers are detected across common bank layouts (separate debit/credit columns, a "Dr/Cr" flag, signed amounts, newest-first). Credit card exports use `--card`, where plain amounts are purchases and `Cr`/minus/brackets are refunds. PDFs are read with `pdftotext -layout`, with OCR as the fallback for scans. Narrations that wrap over several lines are joined, and the statement's own period is stored so a card cycle ending on the 23rd doesn't look like spending stopped. After a PDF import the skill tells Claude to reconcile `total_in`/`total_out` against the totals printed on the statement and to stop if they differ. Re-importing overlapping statements is safe: duplicates are skipped.

**Categorizing.** Rules apply in order: your own saved rules first, then transfer keywords and patterns, then merchant keywords that know direction (a refund isn't income). Transfers are also found by matching equal and opposite amounts across accounts within 4 days.

**Signals.** Each review computes:
- `creep` (a category rising several months in a row) and `category_up` (a jump, one-offs excluded)
- `one_off`
- `new_subscription` and `price_increase` (recurring charges are detected weekly, monthly and yearly, allowing one price step)
- `income_change` (medians, so a bonus doesn't fake a raise) and `savings_rate_down`
- `emergency_low` and `goal_behind`
- `reversed` (charges refunded within a week cancel out) and `net_refund`
- `unseen_transfers` (money that went to an account or card you didn't import)
- `note` (anything the data can't show)

Baselines only use months that are fully covered by the same accounts.

**Testing.** `python3 skills/money-coach/tests/eval.py` builds six months of messy statements across four bank layouts, with known answers, runs the whole pipeline, and scores parsing, transfers, categories, monthly totals, subscriptions and review signals out of 100. The score went from 63.7 to 99.4 over five rounds of test, observe and improve. The last two rounds used real statements from three countries; their totals were reconciled to the cent against the printed statement totals, and those statements never left the machine.

## Limits

money-coach gives education and does the maths. It isn't a licensed financial, tax or investment adviser, and it won't recommend specific stocks, funds or insurance products. Tax limits change every year; it marks them as "check this year's limit".

## License

MIT
