# finance — local spending audit

A privacy-first personal finance pipeline. It pulls your card and bank transactions from
[SimpleFIN Bridge](https://beta-bridge.simplefin.org), backfills older history from issuer CSV
exports, stores everything in a local DuckDB file, and finds recurring subscriptions, price hikes,
and "convenience creep".

Your transactions stay on your machine. The only data that leaves it:

- **SimpleFIN Bridge**: the read-only connection you set up yourself.
- **Anthropic API** (optional): for spending merchants that no rule in `rules.yaml` matches,
  the cleaned merchant name, up to 3 raw statement descriptions, the charge count and the median
  amount. It sends no account names, account numbers, balances, dates, or transfer/P2P
  descriptions. Each merchant is classified once and cached locally. Run with `--no-llm` (or leave
  `ANTHROPIC_API_KEY` unset) to keep everything offline.

```
finance/
├── config.py        paths, .env loading, rules.yaml parsing
├── db.py            DuckDB schema, idempotent upserts, fuzzy dedupe, manual overrides
├── sync.py          SimpleFIN token claim + daily sync
├── import_csv.py    Chase / Discover / Amex / Capital One / Fidelity / generic CSV backfill
├── categorizer.py   merchant cleaning, kind detection, rules, Claude fallback + cache
├── analytics.py     SQL for burn rate, top merchants, recurring detection, creep buckets
├── audit.py         terminal report
├── app.py           Streamlit dashboard
├── demo.py          synthetic data for trying the report and dashboard
├── rules.yaml       categories, merchant regexes, payment/transfer patterns, creep buckets
└── tests/           pytest suite (no network)
```

## 1. Install

You need Python 3.11 or newer.

```bash
cd finance
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt        # or: pip install -e '.[dev]'
cp .env.example .env && chmod 600 .env
```

To try the report and dashboard before you connect any accounts:

```bash
FINANCE_DB=demo.duckdb python demo.py
FINANCE_DB=demo.duckdb python audit.py
FINANCE_DB=demo.duckdb streamlit run app.py
```

## 2. Connect SimpleFIN

1. Create an account at <https://beta-bridge.simplefin.org> (about $15/yr) and link your banks and
   card issuers there.
2. In the Bridge dashboard, go to **Apps → New Connection** and copy the **Setup Token**. It is a
   long base64 string.
3. Claim it. This can only be done once per token:

   ```bash
   python sync.py --claim-token 'aHR0cHM6Ly9iZXRhLWJyaWRnZS5zaW1wbGVmaW4ub3JnL3NpbXBsZWZpbi9jbGFpbS8...'
   ```

   This exchanges the token for a permanent `SIMPLEFIN_ACCESS_URL`
   (`https://user:pass@bridge.../simplefin`) and writes it to `.env` with mode `600`. Treat that
   URL like a password. If it leaks, revoke the connection in the Bridge dashboard and claim a new
   token.

4. Optional: add `ANTHROPIC_API_KEY=...` to `.env` to turn on LLM categorization. The default model
   is `claude-haiku-4-5`. You can override it with `FINANCE_LLM_MODEL`; for example,
   `claude-haiku-5-5` is newer and cheaper per token.

## 3. First sync and historical backfill

```bash
python sync.py                 # last 90 days for every linked account
python sync.py --days 365      # deeper, if your institutions return it (many cap at ~90 days)
```

SimpleFIN usually returns about 90 days, so use issuer CSV exports for older history. **Run
`sync.py` first** so the accounts exist; then point each CSV at the matching synced account:

```bash
python import_csv.py ~/Downloads/Chase_Activity_2025.csv --account "Sapphire"
python import_csv.py ~/Downloads/discover-2025.csv       --account "Discover It"
python import_csv.py ~/Downloads/activity.csv            --account "Gold Card" --issuer amex
python import_csv.py ~/Downloads/History_for_Account.csv --account "Fidelity Cash Management"
python import_csv.py ~/Downloads/*.csv --account "Sapphire" --dry-run     # preview only
```

- **Format detection.** Profiles are detected from the CSV headers: Chase card and Chase bank,
  Discover, Amex, Capital One (separate debit/credit columns), Fidelity brokerage (preamble and
  footer lines are skipped), and Fidelity Visa. A plain `Date, Description, Amount` file falls back
  to a generic profile that infers the sign convention: card payments are inflows, so the other
  sign is purchases. For any other layout:
  `--date-col "Txn Date" --desc-col Memo --amount-col Value --outflow negative|positive`.
- **Deduplication:**
  - Each row's id is `sha256(account_name|date|amount|description)`, so re-importing a file does
    nothing. Two identical charges on the same day in one file get distinct ids (`#2`, …), so both
    are kept.
  - A CSV row that matches a SimpleFIN transaction on the same account, with the same amount and a
    posted date within ±2 days (`--day-window`), is skipped.
  - If you import CSVs *before* syncing, every sync removes CSV rows that duplicate SimpleFIN rows,
    keeps the SimpleFIN copy, and carries over any manual category you set on the CSV row.
- `--account` matches synced accounts by exact name or by a unique substring. If nothing matches,
  a CSV-only account is created and the importer warns you, because fuzzy dedupe only works
  within the same account.

## 4. Audit and dashboard

```bash
python audit.py                     # terminal report
python audit.py --as-of 2026-06-30  # report as of a past date
streamlit run app.py                # http://localhost:8501
```

The terminal report shows:

- monthly burn rate (90-day and 12-month), split into Fixed, Elastic and One-Off
- top 15 merchants over 90 days and over 12 months
- convenience-creep buckets (food delivery, coffee and takeout, digital subscriptions, online
  retail): charges per week, average ticket, and change against the prior 90 days
- every active recurring charge, with its annualized cost and next expected date
- price increases

The dashboard has three tabs:

- **Overview**: monthly spend stacked by spend type, a category breakdown for any period, and top
  merchants.
- **Transactions**: a filterable table where you can edit category, spend type and kind inline,
  then click **Save**. Tick **Apply edits to merchant** to re-tag that merchant's past rows, and
  its future rows through the merchant cache.
- **Subscriptions & Leaks**: recurring charges (with a toggle for lapsed ones), what is due in the
  next 30 days, price increases, and creep trends.

## 5. Schedule the daily sync

Run `crontab -e` and add a line like this one (it runs daily at 6:17am):

```cron
17 6 * * * cd /path/to/personal-os/finance && .venv/bin/python sync.py >> logs/sync.log 2>&1
```

Create the log directory first with `mkdir -p logs`. Each run is idempotent and makes 1–2
SimpleFIN requests; Bridge asks clients to stay under about 24 requests a day. On macOS, give
`cron` Full Disk Access, or use a `launchd` agent with the same command. DuckDB allows one writer
at a time, so the dashboard opens short-lived read-only connections and every entry point retries
for a few seconds while the database is locked.

## How it works

**Sign convention.** In `transactions.amount`, a positive number is money out and a negative
number is money in. The `kind` column decides what counts as spending:

| kind | counted as spend? | examples |
|---|---|---|
| `expense` | yes | purchases, bills, fees |
| `refund` | yes, as a negative | returns and credits on a card |
| `payment` | no | the card's "PAYMENT THANK YOU" and the bank's "CHASE CREDIT CRD AUTOPAY" |
| `transfer` | no | moves between your own accounts, brokerage transfers, Venmo/Zelle by default |
| `income` | no | payroll, interest, dividends |

Both sides of a card bill payment are excluded, so the purchases on the card are counted once.
Generic phrases like "ONLINE PAYMENT" only count as a card payment when they are an *inflow on a
credit card*. Paying your landlord by bill-pay from checking still counts as spending. SimpleFIN
does not report account type, so credit cards are inferred from the account name (Sapphire,
Freedom, Amex, Visa, …). If a guess is wrong, set it with `account_types:` in `rules.yaml`.

**Categorization order.** Each transaction is categorized by the first of these that applies:

1. A rule in `rules.yaml`.
2. The `merchant_cache` table, which holds earlier LLM answers and the dashboard's "apply to
   merchant" overrides.
3. Claude, using structured outputs with the category list as an enum. Uncategorized merchants are
   sent in batches of 40.

Manual edits are never overwritten by a sync or by `python categorizer.py --reapply`. Run that
command after you edit `rules.yaml` to re-tag all rows that weren't edited by hand.

**Recurring detection.** This runs in `analytics.detect_recurring` and uses DuckDB `LAG` window
functions:

1. Charges are collapsed to one point per merchant per day.
2. A cadence is chosen from the median gap between charges: weekly (5–9 days), monthly (26–35),
   quarterly (84–97) or annual (350–380).
3. The merchant must then pass three checks:
   - at least 60% of the gaps fall within that cadence's tolerance;
   - it has the cadence's minimum number of charges (4 weekly, 3 monthly, 2 annual);
   - the amount is stable enough. Weekly is strict, so weekly grocery runs aren't flagged.
     Monthly allows some variation, so utility bills still count.
4. A merchant counts as active if its last charge is within 1.5× the cadence.

Price increases compare the latest charge with the previous one and with the first one seen.
Utilities, phone and housing are left out of the price-increase list because their amounts follow
usage.

## Tests

```bash
cd finance && python -m pytest -q
```

The tests use temporary databases and a fake Anthropic client, so they need no network access and
no API key.
