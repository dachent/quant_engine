# Provider capture runbook: what to get, how, and the QC before a login is released

One section per provider. The exact files are the `items` of `contracts/capture-sources-v1.json`;
the exact checks are `tools/capture_stages/item_numbers.py`. If this page and the code differ, the
code is right and this page is a bug. The build steps are in `docs/period-refresh-runbook.md`.

## The rule

**No login is released until the command prints `RELEASE <LOGIN>`.** Nothing else counts as done: not
"the file is there", not "the tool finished".

1. Table: `python tools/capture_refresh.py --cutoff <D> --pins <pins.json> --evidence-root <E>`.
   It lists every item to get, grouped by login. `CANNOT PROCEED: <item> is missing` means a file only
   the owner can export. Ask for it, and for every login, in **one** message, before anything else.
2. Work through one login at a time. Capture into a new directory `<E>\<source_id>\<run>\`.
3. Right after each extract, while the page is still signed in:

   ```powershell
   python tools/capture_refresh.py --record <E>\<source_id>\<run> --source <source_id> --cutoff <D>
   ```

   - `KEEP <LOGIN> OPEN` (exit 1) names each item that is missing, too old or whose numbers do not
     close. Download those again now, into a **new** run directory, and record that.
   - `RELEASE <LOGIN>` (exit 0): everything behind that login is here and its numbers close.
4. Run the table again. Build only when it prints `ITEMS COMPLETE`. The build gate (G0) repeats every
   check, so a skipped step refuses the build before it starts.

While a login is open: never reload its page during a capture, never park on an owner question, and
do the public sources (no login) in parallel or afterwards, not in between.

A failed item prints `ITEM_MISSING`, `ITEM_STALE`, `ITEM_NO_DATE`, `ITEM_TAMPERED` (the file changed
after it was recorded: capture again) or `ITEM_NUMBERS_<code>` (the codes are named below).

## Order

| # | Login | Source ids |
|---|---|---|
| 1 | Schwab | `schwab_balances_nav`, `schwab_daily_cash` |
| 2 | John Hancock (shortest session) | `john_hancock_nav` |
| 3 | Portfolio123 (most files) | `p123_model_live` |
| 4 | Quantbase | `vtma_volatis_robuxio_models` |
| 5 | Composer | `composer_balance` |
| - | stored key, no sign-in | `ibkr_flex_history`, `matrixport_margin` |
| - | owner's file | QSI archive, in `tt_qsi_series` |
| - | public | `tt_qsi_series`, `yahoo_market_data`, `governed_price_tqqq_shv`, `french_factors` |
| - | built from the above | `model_vs_actual_audit_input` |
| - | closed 2026-12-04 | `grizzlybulls_signals` (keep the last capture; no new login) |

## Schwab

- **Get:** holdings of every account; each account's daily balance history; **every page** of each
  account's transactions; each account's Balances page (cash).
- **How:** `tools/schwab_capture_driver.py capture` for holdings, balance history and transactions;
  `tools/schwab_zf_capture.py` (or `record_schwab_pages`) for the Balances pages. Browser port 9334.
  Details: `docs/providers/schwab-refresh-path.md`.
- **QC:**
  - accounts add up to the grand total; each account = cash + positions;
  - balance history has every calendar day;
  - transaction pages are complete (the last page has no "more" mark), and **all trades of an account
    add up to its cash to the cent** (`TRADES_DO_NOT_SUM_TO_CASH` = rows are missing);
  - each Balances page shows account value = cash + market value.
- **Limit:** Schwab serves four years. The sum-to-cash check needs an account's whole life, so it holds
  until February 2028 for the oldest account.

## John Hancock

- **Get:** the Account Overview page (the value at the cutoff) and the text of every quarterly statement up
  to the last finished quarter (history).
- **How:** `record_john_hancock` in `tools/capture_stages/recorders.py`.
- **QC:** the page's "as of" date is the cutoff itself; its investments add up to its balance; opening
  balance + activity = closing balance in each statement.
- **Trap:** the page shows its latest day only. Capture it before the next market day's value replaces it.
- **Trap:** the "Brokerage Account" line is the Schwab account that Schwab reports itself. The builder leaves
  it out of the John Hancock value; adding it counts the same money twice (the 12/18 release did).

## Portfolio123

- **Get:** for each book in the contract, three files taken **together**: daily performance, transactions,
  holdings. Also the dated holdings page of two books, the EU designer model (summary, performance, every
  ledger page, holdings) and the followed AI Factor strategy (performance, account, trades, holdings).
- **How:** one allowlist with all of it, then one run:
  `python -m tools.p123_cdp_fetcher make-allowlist --out <a.json> --page-record --book <id> ... --designer-model <id> --route <kind>:<id> ...`,
  then `python -m tools.p123_cdp_fetcher run --cdp-url <port> --allowlist <a.json> --allowlist-sha256 <printed hash> --download-dir <run dir> --as-of <D> --no-reference`.
  Details: `docs/providers/p123-capture.md`.
- **QC, per book:**
  - every trading day of the last year is there; equity = cash + positions on every day;
  - **trades add up to the cash line** within $1 (after accrued dividends);
  - holdings value = shares x price, and held shares = bought minus sold (tickers with a split excepted);
  - designer and followed strategies: the rows reach the end date the chart states; no ledger page is
    skipped.
- **Traps:** an empty file with only a header is what the site returns when its page was not ready;
  download it again. Two stopped simulations hold nothing and export one cash row; the contract marks
  them `ENDED` and only their performance file is checked.

## Quantbase

- **Get:** Volatis price history, Volatis holdings, Volatis rebalance history, account activity.
- **How:** `tools/quantbase_cdp_har_recorder.py capture` while the owner's pages are opened, then
  `tools/quantbase_har_to_csv.py convert`. Record the converted CSV directory. The recording itself
  carries login tokens: keep it out of synced folders. Convert **before** releasing the login.
- **QC:** price history has every calendar day; return = value over cost; **filled orders add up to the
  held shares**; holdings value = shares x price; holding weights add up to 100%; each rebalance adds up
  to 100%.

## Composer

- **Get:** the Portfolio page and the documents list. On or after the cutoff.
- **How:** `record_composer` in `tools/capture_stages/recorders.py`.
- **QC:** account total = available cash + each strategy's value; the chart's last day is the cutoff. The builder
  takes the value at the cutoff from this page, not from the last monthly statement.

## IBKR

- **Get:** one Flex statement per trading day, **from the day after the last release's cutoff** to the
  cutoff, all accounts.
- **How:** `python -m quant_engine.ibkr.capture build-plan --first-day ... --last-day ...`, then `live`.
  The token comes from the key vault. If it is refused as expired, the owner renews it on the IBKR site.
- **QC:** each account's daily total = the ending value of its NAV-change report; no trading day is
  missing between the run's first and last day.
- **Limit:** the check cannot know where the last release ended, so the first day of the plan is yours to
  get right.

## Matrixport

- **Get:** daily NAV, daily holdings, current holdings, subscriptions.
- **How:** `quant-engine-matrixport run` with the stored key; record the `csv` directory's run.
- **QC:** daily holdings has every calendar day; value = shares x NAV every day; current shares = newest
  daily shares = subscribed minus redeemed. The provider's own NAV list skips some days; daily holdings
  does not.

## QSI

- **Get:** the newest "Quanta 72 Paid Sub Files" archive (`.zip`). Only the owner can export it.
- **How:** first look in the owner's QSI strategy folder for a newer file than the
  last one used. If there is none, the table stops with `CANNOT PROCEED: qsi_subscription_archive`; ask.
- **QC:** the archive opens with the history builder's own reader and its newest week ends on
  the cutoff or later.

## TuringTrader

- **Get:** for each strategy: performance chart, allocation history, current holdings.
- **How:** `python tools/tt_public_capture.py capture --out <run dir> --cutoff <D>`.
- **QC:** every trading day of the last year, no day twice, values above zero; allocations are present and
  between 0 and 125%.

## Yahoo and governed prices

- **Get:** every price group in the contract; TQQQ and SHV pulled twice.
- **How:** `python tools/yahoo_refresh_capture.py run --cutoff <D> --label <L> --out-root <run dir>`;
  `python tools/capture_governed_price.py --symbols TQQQ,SHV --start ... --end ... --out-dir <run dir>`.
- **QC:** every requested ticker is there, all end on the same day, every trading day of the last year (a
  foreign listing keeps its own holidays: no hole over seven days), no day twice, close between low and
  high; the two governed pulls are identical.

## French factors

- **Get:** US and Europe five factors, US and Europe momentum, 49 US industries (daily).
- **How:** `python tools/french_fetch_driver.py fetch --config <config> --stage-root <run dir> --run-id <id> --cutoff <D>`.
- **QC:** every trading day of the file's last year, no day twice, none of the library's -99.99 "missing"
  marks in the last 250 rows. It is published about six weeks late; the build checks the month.

## Model versus actual

- **Get:** nothing new; `tools/portfolio_model_vs_actual_derive.py` builds it from the captures above.
- **QC:** the panel's own reader accepts the file.

## When a source changes

Add the item to the contract and its check to `item_numbers.py` in the same change. A source without a
check fails `tests/capture_pipeline/test_item_numbers.py`.
