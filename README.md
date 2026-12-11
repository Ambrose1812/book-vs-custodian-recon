# Book vs. Custodian Reconciliation Pipeline

[![CI](https://github.com/Ambrose1812/book-vs-custodian-recon/actions/workflows/ci.yml/badge.svg)](https://github.com/Ambrose1812/book-vs-custodian-recon/actions/workflows/ci.yml)

Does our book of record match the custodian, and where are the breaks?

A batch pipeline that rebuilds a portfolio's daily positions from trades and reconciles them against a custodian holdings feed. Built with Python, Postgres, dbt, Airflow, and Docker. Identifiers (OpenFIGI) and prices and splits (Tiingo) are real; the transactions and the custodian feed are simulated, and the recon is scored against known planted errors. The reasoning behind each design choice, including what I rejected and what it costs, is in [docs/decisions.md](docs/decisions.md).

## Why this matters
A fund's internal records (the book of record) and its custodian bank's records
should agree on what is owned. Differences are called breaks and need
investigation. This project simulates that daily process.

## Status
- **Phase 1 (complete):** batch pipeline from raw sources to split-adjusted positions, orchestrated by Airflow.
- **Phase 2 (complete):** simulated custodian feed with planted breaks, daily book holdings, a break-detecting recon scored against an answer key, and break aging with daily KPIs.

## Result
Latest scoring run: 14 planted errors (13 trade errors and one skipped stock split) across 20 securities, 6 left clean as controls. The recon flags all 14 on the day each one starts and flags none of the controls. This is checked by a dbt test, so a regression fails the build. Breaks are grouped into episodes with an age: all 14 are still open and all are quantity breaks, 9 older than 30 trading days and 5 between 11 and 30.

## Where to look
| To see | Open |
| --- | --- |
| The recon logic (full outer join, classification) | `dbt/recon_dbt/models/marts/fct_recon_positions.sql` |
| Split-adjusted positions on an as-of basis | `dbt/recon_dbt/models/marts/fct_positions.sql`, `dbt/recon_dbt/models/intermediate/int_prices_split_indexed.sql` |
| Break episodes and aging | `dbt/recon_dbt/models/marts/fct_break_episodes.sql` |
| The answer-key test | `dbt/recon_dbt/tests/assert_recon_finds_planted_breaks.sql` |
| The idempotent loader and advisory lock | `ingest/load_to_postgres.py` |
| The orchestration | `dags/recon_pipeline.py` |
| Why each choice was made | `docs/decisions.md` |

## Architecture
```
OpenFIGI + Tiingo + simulated transactions
        -> Python ingest -> Parquet (landing zone, partitioned by ingest date)
        -> Postgres `raw` (append-only history)
        -> dbt: staging (latest ingest wins) -> intermediate -> marts
        -> simulated custodian feed (built from prices + security master, with planted breaks)
        -> dbt: recon of book vs custodian, scored against the answer key
        -> Airflow (LocalExecutor) runs the whole chain; everything in Docker
```

| Layer | Models | Purpose |
| --- | --- | --- |
| staging | `stg_openfigi_mappings`, `stg_openfigi_mapping_history`, `stg_prices`, `stg_transactions`, `stg_custodian_holdings` | Latest ingest per record, except the custodian feed (a snapshot, so the latest file as a whole) and the OpenFIGI history (every snapshot kept, for the Type 2 dimension) |
| intermediate | `int_prices_split_indexed`, `int_book_daily_holdings` | Cumulative split factor per ticker and date; our book's daily holdings on trade-date and settled bases |
| marts | `dim_security_master`, `fct_positions`, `fct_recon_positions`, `fct_break_episodes`, `fct_recon_daily_kpis`, `fct_open_breaks_summary` | Security dimension; split-adjusted position and market value per trade; book vs custodian per security per trading day, classified; one row per unbroken run of break days with its age; daily match rate and break counts; open breaks by type and age bucket |

## Key design decisions
Short versions here; the full entries (question, choice, rejected alternative, cost) are in [docs/decisions.md](docs/decisions.md).

- **Raw is append-only; staging picks the latest ingest.** Reruns never overwrite history, and a corrected source row replaces the old one downstream.
- **Idempotent loads.** The loader deletes and inserts one `ingest_date` partition per table in a single transaction, and holds a Postgres advisory lock so two loads cannot overlap.
- **Splits use an as-of basis (custodian style).** Prices stay raw; shares are rebuilt as `F_D x sum(q_i / F_i)` using the cumulative split factor at each date. A trade on the split's ex-date is not adjusted.
- **Recon is a full outer join.** An inner join would drop securities held on only one side, and those are often the real problems. Statuses: `matched`, `timing_difference` (custodian agrees with our settled book, so the gap is trades that have not settled yet, not an error), `missing_on_custodian`, `missing_in_book`, `quantity_break`. Differences within a small tolerance count as rounding.
- **The custodian feed is independent of our book.** It is built from raw transactions and prices, not from `fct_positions`, so any disagreement has a real cause. It reports settled holdings and omits zero positions, like a real statement.
- **Scored against an answer key.** The simulator plants known errors (missing, 10x, and duplicated trades, plus a skipped stock split) and keeps control securities clean. A dbt test fails if the recon misses a planted break, flags a control, or first flags a break on the wrong day. The answer key is a simulation fixture and never feeds the recon models.
- **Breaks are grouped into episodes.** One problem shows up as many flagged days, so a run of consecutive trading days in break is one episode with a start, an age and an open or closed flag. A clean day ends an episode; a return starts a new one with its age reset.
- **Tests.** 70 dbt data tests (two are warn-level) and 7 dbt unit tests (mocked inputs, expected outputs for the split math, the recon classification, break episodes, cause rules, action levels, positions and the Type 2 security history), plus 37 Python tests for the AI step and its test set.
- **CI.** GitHub Actions runs on every push: the Python tests, `dbt parse`, and the dbt unit tests against a throwaway Postgres with empty raw tables (`ci/raw_schema.sql`). A second workflow builds the Airflow image and checks the compose file, the pipeline's imports and the DAG file, but only when `docker/`, `docker-compose.yml` or `dags/` change. CI cannot run the full pipeline, because the data is not in the repo and the ingest needs API keys; the full run with real data is the local DAG run and the clean-clone gate.

## Run it
1. Copy `.env.example` to `.env` and fill in `TIINGO_API_KEY`, the Postgres settings, and optionally `OPENFIGI_API_KEY` (the OpenFIGI ingest also works without a key, at a lower rate limit).
2. If another copy of this project is running, run `docker compose down` in that folder first. The Postgres container has a fixed name and the ports (5433, 8080) can only be used once. Then run `docker compose up -d --build` (Postgres on host port 5433, Airflow UI at http://localhost:8080, login `airflow` / `airflow`). The Postgres user, password and database name in `.env` can be any values you choose; a fresh database is created with them, including the `raw` schema.
3. Open Airflow, unpause `recon_pipeline`, and trigger it. The DAG runs: OpenFIGI ingest, reference load, security master, then transactions seed and Tiingo ingest in parallel, raw load, a partial dbt build of prices, the custodian simulator, a second raw load (custodian feed and answer key), the full `dbt run`, `dbt test`. The custodian simulator reads built prices, which is why it sits after a partial dbt build.

## Data sources
- OpenFIGI: real identifier mappings
- Tiingo: daily prices (raw `close` plus `splitFactor`)
- Transactions: **simulated**, generated by `ingest/simulate_transactions.py` and reused on later runs, so the book of record is never silently replaced
- Custodian feed: **simulated** from the transactions and prices, with planted errors and an answer key (no real custodian data is used)

## Known limitations
- Small simulated scale (20 securities, 350 transactions, about 2,500 price rows).
- The custodian feed and its errors are simulated, so the detection result above is measured against the errors the simulator plants, not real ones.
- Only four kinds of break are planted. Real custodians also produce price, currency, and corporate-action timing differences. The skipped-split case rests on one real split (APH, 2-for-1 on 2026-09-03), because it is the only split in the date range.
- Simulated settlement treats Good Friday as a business day; the custodian is filtered to trading days, so it causes no false breaks.
- Every planted break stays open, so aging shows old open breaks and never a resolved one. Age is counted through the last date in the data, not today's date.
- The DAG is manually triggered, with no schedule yet.
- Only splits are handled; dividends and other corporate actions are not.
- Idempotent reruns are tested with unchanged prices; a changed price replacing an old one is not yet covered by a test.
