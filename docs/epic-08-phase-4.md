# Epic 08 — Phase 4: depth and coverage

**Status: merged on `main`; not yet tagged. Counts and dates below are as of
2026-12-23 unless another date is given.**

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

Publication of real data stays off (D79). On 2026-12-23 the offline suite had
2,243 tests passing, with 14 network tests deselected.

An audit on 2026-12-23 (D106) held the release for four fixes, now merged: the
freshness check no longer blocks collection, stale portfolios no longer count as
current, common-stock name matches stay off bond rows, and redirects keep the
request interval. A fifth change accepts leveraged weights and physical crypto
(D107).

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
3. source-health report, build, QA, derived exports;
4. freshness check (a separate workflow step, run even when collection failed).

A quarterly source is **due** when the raw store has no disclosure for the
newest quarter-end at least 60 days old and the issuer has not answered a check
in the last 7 days (`etfh/quarterly.py`). A refused or unreachable request is
not an answer, so the fund stays due but moves to the back of the queue. Check
dates live in `quarterly_checks.json` under `.etfh/` beside the raw store, and
are committed to the data repository with the files.

`etfh collect` and `collect-aum` both read Evolve's product pages. The holdings
pass now saves each response under `.etfh/pages/`, and the metrics pass stores
that response instead of requesting the page again (141 to 94 requests for the
47 funds over both passes). The Evolve quarterly pass reads the saved page too.

`PoliteClient` follows redirects itself, so every hop passes the terms gate and
its host's robots.txt and waits that host's interval. The raw store stamps a
file at the next free second when another file of that fund and date already
has its fetch second.

### Alerting and source health

- `ops/alert_issue.sh` keeps one `ops-alert` issue per key: `collect` on a
  failed or cancelled collection, `pages` on a failed or cancelled site build.
  A green run closes it. A missing label is created; if that fails, the issue is
  opened without it.
- `ops/check_staleness.sh` runs after the collection and fails the run when the
  newest data date is more than 4 business days old. Only dates an issuer
  stated count. The limit covers one day of publication lag, two consecutive
  weekday closures and one late file, without a holiday calendar.
- Within a run, a source whose first 3 funds end in 403 or a given-up 429, with
  none answering, is skipped (`skipped: source … refused 3 funds in a row`).
  Every run ends with a `summary:` line per source.
- `etfh sources --health` reads only the raw store and marks a daily source
  stale when its newest data is more than 5 business days old, and `partial`
  when fewer than 80 % of the funds that ever had a file are current. The
  workflow puts the table in the job summary and opens a `source-<id>` alert per
  stale or partial source, with at most one comment a week. Neither turns the
  run red, so a known outage cannot hide a new failure.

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
- Directly held crypto ("Physical Bitcoin", ether, solana, XRP) is classed
  `crypto`, counted on its own QA line and left out of the unmatched share.
- A leveraged fund's printed weight is kept: the schema bound is -3 to 3, and a
  quarterly partial list may sum to 1.10 like a daily one (D107). The sum and
  stated-total checks still decide whether a file is right.

### Security master and prices

- The OpenFIGI cache now keeps every listing of an answer, not only the chosen
  composite. Old cache files still read.
- The price symbol resolver uses those listings: exactly one US listing
  resolves; several count as ambiguous.
- Bond names are parsed into issuer, coupon and maturity. A unique match against
  an identifier-backed row is written as an `exact` name proposal. Nothing
  applies until a person approves it with `etfh review approve`.
- A reviewed common-stock name no longer matches a bare issuer name in a bond or
  preferred-share fund. The row or the fund's class has to support the reading
  (`etfh/secmaster/evidence.py`); unclear rows of balanced funds are proposed
  for one fund at a time.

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
- One rule, `analytics.is_stale`, marks a portfolio too old for the query date:
  more than 5 business days for daily data, and for quarterly lists once the
  list two quarter-ends later should be in. Named-fund results flag it,
  cross-fund totals leave it out, and trend rows go null. The digest becomes
  `schema_version: 3` and the dataset schema 2, both adding `stale`.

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
- **Keep the printed weight.** A position above 100 % is stored as printed
  (D107); capping it failed the stated-total check.
- **Staleness depends on two dates only**, the portfolio's and the query's, so a
  past result never changes (D7).
- **Partial lists never mix with complete ones** in totals, turnover or event
  statistics (D52).
- **Real publication ships switched off** (D79), for the dataset as for Pages.

## Interfaces

- **CLI:** `etfh owners QUERY --db P [--asof D | --from D1 --to D2]
  [--include-partial] [--json]`; `etfh trends (--fund X | --pair A,B) --from D1
  --to D2 --db P [--json]`; `etfh flows … --check`; `etfh sources --health --raw
  DIR [--date D] [--format text|markdown]`; `etfh collect --kind
  daily|quarterly|all --max-minutes N`; `etfh dataset build --db P --out DIR
  --asof D`; `etfh event-study … [--plan] [--include-quarterly]`. `overlap`,
  `owners`, `trends` and `weekly` name stale funds.
- **Modules:** `etfh.ownership`, `etfh.trends`, `etfh.flowcheck`,
  `etfh.dataset`, `etfh.quarterly`, `etfh.source_health`,
  `etfh.collect.universe`, `etfh.secmaster.bondkey`, `etfh.prices.plan`,
  `etfh.digest.ownership`, `etfh.digest.trend`, `etfh.secmaster.evidence`.
- **Contracts:** `FigiLookup.listings_for(id_type, value)` (cache only);
  `large_additions` output gains `window_note`; `run_event_study` takes
  `placebo`, requires `weight_after` and `source_kind`, and reports under
  `summary["by_source_kind"]`; digest v1 and v2 documents still validate and
  render; `analytics.is_stale` and `oldest_current_date`; `owners(…,
  include_stale=False)`; `etfh.schema.WEIGHT_BOUND`.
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
- **Run time misses the target.** Dispatched green runs took 34 minutes on
  2026-12-22 and 32 on 2026-12-23, against about 30 aimed for and a 45-minute
  limit.
- **Three tasks were added during the phase:** collection run time, the
  source-health report and Evolve page reuse. The audit's fix round came after
  those (see Goal).
- **`owners` and the digest count differently.** The digest includes partial
  daily files, `owners` excludes them unless `--include-partial` is given.

## Known limitations

Data correctness:

- **Unit classes that share one PDF are wrong in built tables.** `etfh build`
  parses identical bytes once, so every class's rows land on the first ticker.
  That fund is counted once per class (BCCC sums to 200 %), the others have no
  holdings, and `etfh qa` still exits 0. On 2026-12-23 it emptied 2 classes in a
  copy of the live store and 31 in the same copy plus the Phase 4 test
  collection. The fix is to key the parse cache by fund as well as SHA-256.
- **A stale daily portfolio still beats a newer quarterly list** (D42), so a
  Purpose fund shows its flagged 2026-10-28 file.

Operations:

- **Purpose data ends at 2026-10-28**, as above. Only the issuer can restore it.
- **No scheduled run has been green on the final code.** The last scheduled run
  (2026-12-23 UTC) collected and pushed but was red because the `ops-alert` label
  did not exist then. A dispatched run that day was green, before the later
  redirect, matching, staleness and weight changes. The Mac keeps collecting
  until two scheduled runs are green, then can switch to consumer mode.
- A red freshness step, the label fallback and a `partial` alert are covered by
  tests only.
- The freshness check reads the whole store, so one healthy source keeps it
  green; the per-source report covers the rest.
- A failure confined to the Pages `deploy` job is not alerted.
- The request interval is kept per process, so two commands run back to back can
  reach a host sooner than the recorded interval.

Data coverage:

- **No BMO quarterly disclosure has been retrieved**: the listing is unreachable
  from the development machine.
- **Quarterly coverage is still filling in.** After the 2026-12-22 proving run
  264 quarterly funds awaited a check; Global X allows only a few per run.
- **Few files are excluded.** Test builds on 2026-12-23:

  | Raw store | File versions | Included | Excluded |
  |---|---:|---:|---:|
  | copy of the live store | 3,786 | 3,784 | 2 |
  | plus the Phase 4 test collection | 4,097 | 4,093 | 4 |

  The live copy excludes one BMO factsheet without a date and one Evolve metrics
  file without a NAV. The larger build adds a second such Evolve file and one
  Global X file whose weights sum to 115 % of a stated 100 %. Three partial
  lists there print no total, so nothing cross-checks their sums below 1.10.
- **Global X quarterly lists are mostly unmatched** (median file 100 % in both
  builds): many hold mainly another ETF, with no identifier printed.
- Balanced funds' quarterly bare names wait for review, although some are
  probably stock: the matcher cannot see the document's asset mix.
- Evolve daily rows are almost entirely unmatched without `--openfigi`.

Research and publication:

- **No live Tiingo request has been made.** On the 2026-12-21 build, `--plan`
  without an OpenFIGI cache resolves none of 70 daily events; a trial cache
  resolved 9.
- The staleness rule models no market holidays, and assumes calendar quarter-ends
  for quarterly lists.
- On real data the public digest's ownership list is counts only, so its rows
  say little.
- Real-data Pages and dataset releases are off.
