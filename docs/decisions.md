# Design decisions

One entry per decision: the question, what I chose, what I rejected, and what it costs.
Newest first.

## What counts as a break episode, an open break, and a match
- **Question:** how do I turn a daily list of flagged positions into something with an age?
- **Chose:** an episode is an unbroken run of break days for one security, counted in trading days, so a break from Friday into Monday is one episode. A gap of one trading day ends it, and a return starts a new episode with a fresh age. An episode is open if it is still flagged on the latest date. Match rate counts matched and timing_difference as good standing.
- **Rejected:** counting calendar days (a weekend would look like a gap), and one row per security (it would merge a break that cleared and came back into a single item).
- **Costs:** every planted error in the simulation stays unresolved, so all episodes are open and old. The aging buckets will not show a mix until the simulator can also resolve some breaks. A break that changes type while open keeps one episode, and the model records its first and last type.

## Scoring the recon on detection date, not just detection
- **Question:** how do I know the recon works when the custodian feed is simulated?
- **Chose:** plant known errors and score the recon against an answer key. The test fails on a missed break, a false alarm on a clean control, or a first flag on the wrong day.
- **Rejected:** only checking that each planted security is flagged on any day. That passes a recon that flags the right security for the wrong reason, or weeks late.
- **Costs:** the answer key is a simulation fixture and cannot exist for real data, so it proves the logic, not real-world coverage. Break type is checked only as a warning (`assert_planted_breaks_are_quantity_breaks`), because one planted cause could in principle show up under more than one status. With the current seed all 14 come out as quantity breaks, so the warning is silent. Making it a hard failure would turn a seed change into a broken build.

## Custodian feed built from prices, not from the book
- **Question:** what should the simulated custodian be built from?
- **Chose:** raw transactions plus the split-indexed prices. It never reads `fct_positions`.
- **Rejected:** copying our own positions and perturbing them. That would make the recon agree by construction, and any disagreement would be my own bug in disguise.
- **Costs:** the simulator depends on pipeline output, so the DAG needs a partial dbt build before it. The split math is read from one model, not duplicated in Python, so there is a single source of truth.

## Timing differences are not breaks
- **Question:** should a gap caused by unsettled trades count as a break?
- **Chose:** a separate `timing_difference` status when the custodian matches our settled book. Only the other statuses set `is_break`. Once the settlement date passes and the gap is still there, it is no longer timing, and it shows up as a quantity break.
- **Rejected:** treating every difference as a break, which would bury real problems under T+1 noise.
- **Costs:** the settled-basis book must be modeled too, and a real break that happens to equal the settled quantity would be hidden for a day.

## Recon as a full outer join
- **Question:** which join keeps securities that exist on only one side?
- **Chose:** a full outer join on security and date, with absent treated as zero.
- **Rejected:** an inner join, which silently drops missing-on-custodian and missing-in-book rows, the most common real breaks.
- **Costs:** the model has to treat nulls as zero and filter out dates where neither side holds anything.

## Splits on an as-of basis
- **Question:** should share counts be restated to today's terms or reported as of each date?
- **Chose:** as-of, because a custodian statement for a date uses that date's share count and raw prices.
- **Rejected:** back-adjusted shares and prices, which suit return calculations. Mixing one adjusted side with one raw side would be a silent error.
- **Costs:** the query is harder, and a trade on the ex-date is deliberately not adjusted.

## The pipeline creates its own `raw` schema
- **Question:** who creates the `raw` schema in a new database?
- **Chose:** the loader runs `CREATE SCHEMA IF NOT EXISTS raw` inside the load transaction.
- **Rejected:** creating it by hand once, as I did on the first run. A clean clone failed at `load_reference_data` with `schema "raw" does not exist`, which is how I found the gap.
- **Costs:** one extra statement per load, and the loader now needs permission to create schemas.

## Rules baseline first, and it says unknown when two trades fit
- **Question:** how do I decide why a break happened, and how will I know an AI step adds anything?
- **Chose:** a rules-only baseline. It takes the gap against the settled book, finds the trades that settle on the first break day, and checks whether the gap is -1x, +1x or +9x one trade, or a split ratio. Anything else is unknown, and so is a case where two trades both fit. It is scored against the answer key, and the harder cases are dbt unit tests.
- **Rejected:** going straight to an LLM, or picking one of two trades that both fit. A guess there is a coin flip dressed up as an answer.
- **Costs:** the baseline gets 14 of 14 on the real data, so an AI step has nothing to beat there and the comparison only means something on the hard cases. Saying unknown on two identical trades also gives up a cause that is arguably knowable.

## A person signs off on anything the AI labels
- **Question:** who gets the final say when an AI labels a break?
- **Chose:** a person. Anything an LLM labels is at least Level 2 (review), the LLM never closes a break, and every call gets logged: input, output, model version, prompt version. The step is built in `classify/llm_step.py`, and the experiment below is how it was tested.
- **Rejected:** letting the model's label stand on its own. It can be confidently wrong, and on big breaks, corporate actions or old breaks a wrong label hides the problem instead of flagging it. A person is also the one who can be held accountable.
- **Costs:** more review time, and the AI saves less effort than it would if I trusted it.

## Requires-action levels and thresholds
- **Question:** when does a break need a person, and how urgently?
- **Chose:** three levels, where the highest one that fires wins and `action_reason` says why. Gap size is in basis points of the portfolio, not dollars, because fund materiality is quoted as a percent of NAV. The 50 bp NAV error line is the one public number I found. The 5 bp and 0.5 bp levels are scaled from it or from a vendor example. The age limits (3 and 6 trading days), the 10% relative gap and the 20 day recurrence window are placeholders, because I found no public number.
- **Rejected:** fixed dollar thresholds, and the 30/60/90 day aging buckets, which come from month-end ledger reconciliation and are far too slow for daily positions.
- **Costs:** the thresholds live in two places (`classify/action_policy.py` and `dbt_project.yml`) and can drift apart. The placeholders will need tuning on real data.

## Not tuning the thresholds to the simulation
- **Question:** all 14 open breaks are Level 3. Do I change the thresholds?
- **Chose:** no. On day one they hit Level 3 on size: each planted error is a whole trade, on a portfolio of only 19 securities, so every gap is a big share of the portfolio or of its position. They are also 18 to 117 trading days old now, because the simulation never resolves a break.
- **Rejected:** loosening the thresholds until the levels look balanced. That fits the policy to made-up data.
- **Costs:** this data cannot show a break climbing from Level 1 to 3 as it ages. The unit test with hand-made cases is what shows the levels working. A later simulation could include small breaks that get resolved.

## The custodian feed is a snapshot, so staging takes the latest file whole
- **Question:** when the custodian sends its statement again, which rows does staging keep?
- **Chose:** only the latest ingest, as one complete snapshot. A custodian statement leaves out positions that are zero, so a missing row means zero shares.
- **Rejected:** keeping the latest row per date and security, which is what I had at first. When I regenerated the trades on Nov 5, 139 rows from the older file had no newer row to replace them, so they would have stayed as phantom holdings and shown up as fake breaks.
- **Costs:** every custodian file has to be complete. A half-delivered file would wipe out good rows, so a real feed would need a check (for example, the row count against the day before) before it replaces anything.

## Security history as a Type 2 dimension built from raw, not a dbt snapshot
- **Question:** if a security changes ticker or name, how do I keep what it was called on each date?
- **Chose:** `dim_security_history`, one row per version, with `valid_from` (inclusive) and `valid_to` (exclusive). A new version starts when any tracked attribute differs from the previous OpenFIGI snapshot, so a change back to an old value still counts. It is rebuilt every run from `raw.openfigi_mappings`, which keeps every ingest. The first version of each security starts at 1900-01-01, and `fct_holdings_daily` gets a `security_key` for the version valid on that day. `dim_security_master` stays as the current view.
- **Rejected:** a dbt snapshot, which records the table at the moment it runs. If the snapshot table were ever rebuilt, the history would be gone, and a clean clone would not match. Also rejected: starting the first version at its first ingest date. My trades start in April and my first OpenFIGI pull was in October, so April trades would join to nothing.
- **Costs:** `valid_from` is when I learned about a change (the ingest date), not when it happened in the market, so a change shows up a few days late. That is knowledge time, not valid time, and real bitemporal tables keep both. Starting at 1900-01-01 assumes the first thing I saw was always true. None of my 20 securities have changed in eight pulls, so the logic is proven by a unit test (FB to META, and X to Y and back to X), not by real data.

## Testing the AI step against the rules, then on cases I never tuned against
- **Question:** does the LLM add anything over the rules, and how do I know a good score is real?
- **Chose:** an experiment on 62 invented cases with known answers (`classify/evalset/`), scoring the rules alone, the model alone, and the pipeline (rules first, model only where the rules say unknown). Each answer counts as correct, abstained (said unknown when a cause could be named, so a person looks) or wrong (named a cause the facts do not support). Prompt v1 scored 54 of 62. Reading the audit log showed two problems with my prompt, not the model: it said a missing trade leaves a gap of "-1x that trade's quantity", which has the wrong sign for every SELL, and it never explained `baseline_method`, so the model treated "ambiguous" as a reason to doubt evidence that settled the case. Prompt v2 states every cause against the signed `effect_on_day` and explains what `baseline_method` means. It fixed all 8 misses and changed no other answer. Because I wrote v2 after reading v1's failures, I then built a held-out set of 62 new cases with a different seed, did not read it, and scored it once. v2 got 62 of 62 there too, said unknown on all 7 cases where two different causes fit, and was never confidently wrong.
- **Rejected:** trusting v2's 62 of 62 on the cases I tuned against, which is like grading a strategy on the data it was fitted to. Also rejected: using the model's confidence to decide what needs review. In v1 its two wrong answers were as confident (0.6 and 0.7) as its right ones.
- **Costs:** every case is invented, and the held-out set comes from the same recipes with new numbers, so this shows the fix generalises to new numbers and combinations, not to new kinds of breaks or messy real custodian wording. It is one run of one small model. The model also answers differently on runs that look alike, so every label it gives still goes to a person at Level 2 or above, and the audit log keeps the exact prompt and reply for every decision.


## One machine with Docker Compose, not serverless or Kubernetes
- **Question:** where should the pipeline run, and how do I make sure it can be rebuilt?
- **Chose:** Docker Compose on one machine. The Airflow image is built from a Dockerfile with pinned versions, the data lives in volumes, and CI builds the image whenever it changes, so any machine can rebuild the stack from the repo. The warehouse has a healthcheck, and Airflow waits for it.
- **Rejected:** Kubernetes and autoscaling, because three containers and 350 trades have nothing to scale. Serverless functions, because the pipeline is a short daily batch that needs dbt and Airflow installed, which suits a container better.
- **Costs:** it runs on one machine, so it has no redundancy. Infrastructure as code (Terraform) is saved for the Snowflake step and Project B, where there is cloud infrastructure to declare.

## Snowflake as the real warehouse, Postgres kept for development and CI
- **Question:** the pipeline already loads Postgres. Why add Snowflake, and do both stay?
- **Chose:** both. Ingest runs once and writes Parquet to the landing zone. Each warehouse has its own small loader (`load_to_postgres.py`, `load_to_snowflake.py`) that reads that same landing zone, and the same dbt project runs on either one through a dbt target (`dev` is Postgres, `snowflake` is Snowflake). Postgres stays because it is free, instant and what CI uses on every push. Snowflake is the target that matches how this is done in industry. Porting the models proves the logic is not tied to one database.
- **Rejected:** replacing Postgres (CI would then need a Snowflake account and credentials on every push), and one loader with a switch inside it (the two warehouses load files in completely different ways, so the shared part would be small and the branches many).
- **Costs:** two loaders and two SQL dialects to keep in step. A test checks that the Snowflake table columns match `ci/raw_schema.sql`, and the answer-key test plus a row-count comparison are the check that both warehouses give the same result.

## Snowflake loads: one transaction per partition, no lock
- **Question:** Postgres used an advisory lock so two loaders could never run at once. Snowflake has none. What guards the Snowflake loader?
- **Chose:** only the DAG's `max_active_runs=1`. The loader also makes a rerun safe on its own: each partition is deleted and reloaded inside one transaction (a failure or a wrong row count rolls it back), and the files are uploaded to a stage path that is unique to each run, so overlapping runs never read each other's files. DDL (stage, file format, tables) runs once before any transaction, because in Snowflake a DDL statement silently commits an open transaction.
- **Rejected:** a lock table, which is extra code and a new thing that can break, to cover cases I judge unlikely for a one-person project.
- **Costs:** `max_active_runs=1` only limits runs of that one DAG. It can go wrong if: I run `load_to_snowflake.py` by hand while the DAG is loading; a second DAG or a second Airflow installation writes the same RAW tables; or anything else outside Airflow touches them. Two loads on the same partition at once could then delete each other's rows or both insert. I accepted that. The interaction of Snowflake's READ COMMITTED isolation with delete-then-insert is untested; running two loads at once is the test to do if this ever matters.

## Key-pair service user, STANDARD warehouse, 20-credit cap
- **Question:** how does the pipeline log in to Snowflake, and how do I keep the trial from costing money?
- **Chose:** a `TYPE = SERVICE` user (`RECON_SVC`) that has no password and logs in with an RSA key. The private key stays on my machine, outside the repo (`*.p8`, `*.pem` and `.snowflake/` are in `.gitignore`). Only `ACCOUNTADMIN` ran the setup script. The pipeline uses role `RECON_PIPELINE`. The warehouse is X-Small, `WAREHOUSE_TYPE = STANDARD`, suspends after 60 seconds, and a resource monitor with a 20-credit monthly quota notifies at 80% and suspends at 100%.
- **Rejected:** a password in `.env` (a leaked file would be a working login), and the account's default warehouse type, which turned out to be ADAPTIVE with no size and no auto-suspend settings I could control.
- **Costs:** the resource monitor stops the warehouse a little after the limit, not exactly at it. `RECON_PIPELINE` has `ALL PRIVILEGES` on its five schemas, which is about 90 privileges each and more than the pipeline needs. It is marked `TODO(tighten)` in `snowflake/setup.sql`; the plan is to run the pipeline, then replace it with the short list of privileges actually used.
