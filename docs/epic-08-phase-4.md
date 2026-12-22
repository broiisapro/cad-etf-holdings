# Epic 08 — Phase 4: depth and coverage

**Status: merged on `main`; not yet tagged. Counts and dates below are as of
2026-12-22.**

## Goal

Phase 4 (D96) makes the shipped dataset deeper, wider and dependable enough to
run unattended:

- **Operations.** Repair scheduled collection, which had failed every run since
  2026-12-08, and make the next failure loud.
- **Coverage.** Track every ETF the already-approved sources publish, and fix
  the parsers the larger universe breaks. No terms decision changes.
- **Security master.** Resolve more cross-listed securities and make name-only
  bonds reviewable.
- **Analytics and publication.** Ownership, trends, flow sanity checks, new
  dashboard views, digest sections and a derived-aggregates dataset.
- **Research.** Quarterly events, robustness checks and a plan for a live price
  run within the free budget.

Publication of real data stays off (D79).

## How it works

### Scheduled collection

The outage came from one BMO factsheet that was a blank template. It was stored,
failed to parse, and left no `file_versions` row, so `etfh qa` judged the
database inconsistent and exited 1 on every later run. The BMO metrics
collector now parses a factsheet before storing it, and the build records an
errored metrics file as an excluded version. The stored file was not touched.

The larger universe then pushed the run past its 45-minute limit. The order in
`ops/actions_collect.sh` (and `ops/run_collect.sh`) is now:

1. daily holdings, then fund metrics, `verify-raw`, push;
2. due quarterly disclosures within a time budget (`ops/collect_budget.sh`),
   `verify-raw`, push;
3. source-health report, build, QA, derived exports.

A quarterly source is **due** when the raw store has no disclosure for the
newest quarter-end at least 60 days old and the issuer has not answered a check
in the last 7 days (`etfh/quarterly.py`). A refused or unreachable request is
not an answer, so the fund stays due but moves to the back of the queue. Check
dates live in `quarterly_checks.json` under `.etfh/` beside the raw store, and
are committed to the data repository with the files.

`etfh collect` and `collect-aum` both read Evolve's product pages. The holdings
pass now saves each response under `.etfh/pages/`, and the metrics pass stores
that response instead of requesting the page again (141 to 94 requests for the
47 funds over both passes).

### Alerting and source health

- `ops/alert_issue.sh` keeps one `ops-alert` issue per key: `collect` on a
  failed or cancelled collection, `pages` on a failed or cancelled site build.
  A green run closes it.
- `ops/check_staleness.sh` fails a weekday collection when the newest date in
  the data repository is more than 4 calendar days old. It runs before the
  collection step (see the limitation below).
- Within a run, a source whose first 3 funds end in 403 or a given-up 429, with
  none answering, is skipped (`skipped: source … refused 3 funds in a row`).
  Every run ends with a `summary:` line per source.
- `etfh sources --health` reads only the raw store and marks a daily source
  stale when its newest data is more than 5 business days old. The workflow puts
  the table in the job summary and opens a `source-<id>` alert per stale source,
  with at most one comment a week. A stale source leaves the run green, so a
  known outage cannot hide a new failure.

The case this exists for: **Purpose Investments has blocked automated requests
since 2026-10-29, so its 12 daily funds end at 2026-10-28** (D104). Its errors
were per fund, so runs stayed green and no alert was raised. The block is not
worked around.

### The Mac as a consumer

`ops/sync_from_data_repo.sh DATA_CHECKOUT RAW_DIR` pulls the data repository
fast-forward only, verifies it, copies missing pairs with `sync-raw` (a conflict
stops the run; nothing is overwritten), then builds and runs QA.
`ops/install_launchd.sh --mode sync DATA_CHECKOUT` installs it under the same
LaunchAgent label and once-a-day guard. Switching is a human step (D97).

### Coverage and parsing

`scripts/discover_universe.py` (`--qpd` for disclosure listings) reads each
approved source's public fund list through `PoliteClient` and writes a proposal
CSV; it never edits the configuration. It added 41 Evolve ETFs and 205 Vanguard
and Global X ETFs, giving 298 real funds: 75 with daily sources (16 BMO, 47
Evolve, 12 Purpose) and 223 quarterly only (42 Vanguard, 181 Global X).

The wider universe exposed layouts the parsers misread:

- Global X disclosures: swap-fund constituent lists, forward-hedge lines,
  wrapped names, long/short captions, shifted baselines and gapped totals.
- Evolve disclosures: wrapped name tails and table boundaries.
- Evolve daily files: bonds, deposits and futures were typed as equity, and many
  bonds resolved to the issuer's common stock. Coupon and maturity are now part
  of the name and the rows are classed correctly.
- Quarterly bullion rows are classed `commodity` and counted as physical
  commodity lines (D82).

### Security master and prices

- The OpenFIGI cache now keeps every listing of an answer, not only the chosen
  composite. Old cache files still read.
- The price symbol resolver uses those listings: exactly one US listing
  resolves; several count as ambiguous.
- Bond names are parsed into issuer, coupon and maturity. A unique match against
  an identifier-backed row is written as an `exact` name proposal. Nothing
  applies until a person approves it with `etfh review approve`.

### Analytics, dashboard and publication

- `etfh owners` lists the funds holding a security at a date, or its ownership
  over a range. A value appears only when AUM for the same date is known.
- `etfh trends` gives daily top-10 weight, Herfindahl index and turnover for a
  fund, or overlap for a pair. `etfh export` also writes `trends.csv`.
- `etfh flows --check` and `etfh qa` report five metrics checks (AUM identity,
  share unit scale, NAV jump, flow residual, stale factsheet) as warnings only.
- The dashboard adds **Owners** and **Trends** tabs and shows flow warnings on
  **Fund**.
- Digest `schema_version: 2` adds the ten most widely held securities and an
  eight-week trend per fund, drawn as inline SVG sparklines. A security is named
  only when every fund holding it discloses securities (D79).
- `etfh dataset build` writes aggregate tables as CSV and Parquet with a data
  dictionary, manifest and `SHA256SUMS`. `dataset.yml` builds the synthetic one
  weekly; a real release needs `ETFH_DATASET_RELEASE=true`.

### Event study

- `--include-quarterly` adds additions between consecutive disclosure lists,
  dated by when the disclosure was known and reported apart from daily events.
- Each kind carries a seeded placebo baseline (pseudo-events on non-overlapping
  days of the same symbol) and results by addition-size tercile.
- `--plan` shows the requests a live run would make and how they fit the Tiingo
  limits. The live run follows the plan and stops without results when the
  budget runs out; stored responses let it resume.

## Key decisions

- **Fix the cause, keep QA strict.** QA still exits 1 on an inconsistent
  database; the blank file is prevented at collection and accounted for in the
  build.
- **Push before anything that can fail or run long.** A daily file not fetched
  today is gone, so it is committed before the quarterly pass and the build.
- **The quarterly budget is the time left**, not a constant, because the daily
  pass grows with the universe.
- **A refusal is final for the run and never worked around** (D3, D46, D104).
- **Capped weights stay excluded.** The schema stores at most 100 %; admitting a
  capped file would defeat the stated-total check.
- **Partial lists never mix with complete ones** in totals, turnover or event
  statistics (D52).
- **Real publication ships switched off** (D79), for the dataset as for Pages.

## Interfaces

- **CLI:** `etfh owners QUERY --db P [--asof D | --from D1 --to D2]
  [--include-partial] [--json]`; `etfh trends (--fund X | --pair A,B) --from D1
  --to D2 --db P [--json]`; `etfh flows … --check`; `etfh sources --health --raw
  DIR [--date D] [--format text|markdown]`; `etfh collect --kind
  daily|quarterly|all --max-minutes N`; `etfh dataset build --db P --out DIR
  --asof D`; `etfh event-study … [--plan] [--include-quarterly]`.
- **Modules:** `etfh.ownership`, `etfh.trends`, `etfh.flowcheck`,
  `etfh.dataset`, `etfh.quarterly`, `etfh.source_health`,
  `etfh.collect.universe`, `etfh.secmaster.bondkey`, `etfh.prices.plan`,
  `etfh.digest.ownership`, `etfh.digest.trend`.
- **Contracts:** `FigiLookup.listings_for(id_type, value)` (cache only);
  `large_additions` output gains `window_note`; `run_event_study` takes
  `placebo`, requires `weight_after` and `source_kind`, and reports under
  `summary["by_source_kind"]`; digest v1 documents still validate and render.
- **Scripts:** `scripts/discover_universe.py`, `ops/alert_issue.sh`,
  `ops/check_staleness.sh`, `ops/collect_budget.sh`,
  `ops/sync_from_data_repo.sh`, `ops/collect_guard.sh --mode sync`,
  `ops/install_launchd.sh --mode sync`.
- **Workflows:** `dataset.yml` (new); `collect.yml` and `pages.yml` gain alert
  steps with `issues: write` on the one job that needs it. Action versions are
  pinned in `ops/action_pins.json`.
- **State beside the raw store:** `.etfh/quarterly_checks.json`,
  `.etfh/pages/`, `.etfh/price_budget.json`.

## Deviations

- **BMO and Purpose fund lists were not expanded.** Their listing pages could
  not be read from the development machine (robots unreachable, bot challenge).
  The parsers are tested on fictional fixtures only, not against live pages.
- **The full Global X backfill was not run.** At the recorded 30-second interval
  it takes many hours; an eight-fund subset was backfilled instead.
- **Run time misses the target.** The proving run (dispatched, green) took 34
  minutes against about 30 aimed for and a 45-minute limit. Evolve page reuse
  merged afterwards and has not been timed on Actions.
- **Three tasks were added during the phase:** collection run time, the
  source-health report and Evolve page reuse.
- **`owners` and the digest count differently.** The digest includes partial
  daily files, `owners` excludes them unless `--include-partial` is given.

## Known limitations

Operations:

- **The staleness check can lock collection out.** A failed check skips the
  collection step, so after any gap of more than 4 calendar days every later run
  fails without collecting, until the data repository is updated by other means
  or the workflow is fixed.
- **Purpose data ends at 2026-10-28**, as above. Only the issuer can restore it.
- **Alerts need the `ops-alert` label**, which did not exist on 2026-12-22.
  Without it, opening an alert fails.
- **No scheduled run has completed with the final code.** The last scheduled run
  was cancelled at 45 minutes, before the fix. The Mac keeps collecting until two
  scheduled runs are green, then can switch to consumer mode.
- A failure confined to the Pages `deploy` job is not alerted.
- Redirect hops skip the per-host interval and the target's robots check, so an
  Evolve product page costs two requests close together.
- Two files of one fund and date stored in the same second would collide.

Data:

- **Old portfolios are carried forward without a flag** in overlap,
  concentration, ownership, trends, the digest and the dataset.
- **No BMO quarterly disclosure has been retrieved**: the listing is unreachable
  from the development machine.
- **Quarterly coverage is still filling in.** After the proving run 264
  quarterly funds awaited a check; Global X allows only a few per run.
- **34 files stayed excluded** in a test build of the expanded store: 27 Global X
  files with a position above 100 % of net assets, 3 top-holdings lists summing
  slightly above 100 %, and 4 issuer data errors. The first two groups need a
  decision on the schema bound and the validation rule.
- Some bond rows in quarterly lists that print only an issuer name pick up an
  equity name override. Physical crypto holdings are typed as equity.
- Evolve daily rows are almost entirely unmatched without `--openfigi`.

Research and publication:

- **No live Tiingo request has been made.** On the 2026-12-21 build, `--plan`
  without an OpenFIGI cache resolves none of 70 daily events; a trial cache
  resolved 9.
- On real data the public digest's ownership list is counts only, so its rows
  say little.
- Real-data Pages and dataset releases are off.
