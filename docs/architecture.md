# Architecture — cad-etf-holdings

cad-etf-holdings collects the portfolio holdings that Canadian ETF issuers publish, normalizes them into one point-in-time dataset, detects changes, and computes overlap and concentration across funds. It also tracks who owns each security and how funds trend, publishes a weekly digest and an aggregate dataset, and measures abnormal returns around large additions. This document is the cross-cutting design. Per-epic detail lives in `docs/epic-NN-<slug>.md`.

## 1. Goals and constraints

- **Responsible collection.** Every source has a recorded terms-of-use decision in `config/sources.yaml`. Nothing is fetched without `allowed` or `allowed_with_conditions`. At most one request per second per host, slower when robots.txt `Crawl-delay` or recorded conditions require it. Identifiable User-Agent with a contact address. No logins, no paywalls, no headless browsers.
- **Point-in-time correctness.** Analytics as of date *t* use only files whose `known_at <= t`. A republished file is a new version, never an overwrite.
- **No silent merges.** A holding that cannot be mapped to a security through a provided identifier, an exchange-qualified ticker or a human-reviewed name override stays unmatched and is reported.
- **Reproducible.** `uv.lock` pins the environment; `etfh build` from the same raw store produces identical tables, the digest validates before it is rendered and the site is byte-identical for the same documents.
- **Small.** About 300 funds, 75 with daily files. Everything runs on one laptop or a hosted runner; tests are offline.

## 2. Data flow

```
config/sources.yaml ─┐
config/funds.csv ────┴─> registry (terms gate)
                              │ allowed sources only
                              v
     collectors ──(etfh.http: limiter, robots, retries, UA)──> issuer sites
       │  daily files and metrics first; quarterly only when due (etfh.quarterly)
       v
     raw store (unmodified files + .meta.json, SHA-256, fetched_at)   [outside git]
       │            ├──> etfh verify-raw / sync-raw (SHA-256 audit)
       │            └──> etfh sources --health (age of each daily source)
       v
     parsers (per issuer format: CSV / XLSX / JSON / QPD PDF)
       │  HoldingsFrame (raw-normalized: units, columns)
       v
     validation (Pandera schema + file-level checks) ──> qa_events
       │ passing files only
       v
     security master (overrides → non-security ids → ISIN/CUSIP → MIC+ticker
       │              → reviewed name override) ──> unmatched + proposals
       │                                              │  (names and bond keys)
       │                                              v
       │                                  etfh review approve ──>
       │                                  config/security_overrides.csv
       v
     build: file_versions, sources, holdings, holdings_changes, fund_metrics
       │                        (DuckDB + Parquet)
       ├──> analytics · ownership · trends · flowcheck (all as-of aware)
       │         └──> CLI · Streamlit dashboard · derived exports
       ├──> etfh.dataset ──> aggregate tables, manifest, SHA256SUMS
       ├──> etfh.events ──> etfh.eventstudy ──> public CAR tables
       │                          ^  adjusted closes
       │                    etfh.prices (Tiingo: planned, cached, budgeted)
       └──> etfh.digest.build_digest (week over week, D79 policy)
                 └──> etfh.site.render_site ──> static site + Atom feed
```

Three scheduled workflows run outside the laptop:

```
private data repo (broiisapro/cad-etf-holdings-data)
   ^  raw/ and .etfh/quarterly_checks.json, pushed by the collect job (deploy key)
   │
collect.yml ──> daily collect · collect-aum · verify · push
             ──> due quarterly (time budget) · verify · push
             ──> sources --health (source alerts) · build · qa · export
             ──> freshness check ──> ops-alert issues
             ──> derived aggregates only as artifacts (D77)

pages.yml   ──> ops/build_digest.sh demo|real ──> actions/deploy-pages
dataset.yml ──> synthetic dataset artifact · real dataset release (off)

Mac (consumer mode): git pull data repo ──> verify-raw · sync-raw · build · qa
```

## 3. Package layout

```
etfh/
  __init__.py
  types.py          RawFile, ParsedFile, Collector & Parser protocols, SourceKind enums
  registry.py       load sources.yaml / funds.csv (pydantic v2), terms gate
  http.py           PoliteClient: per-host limiter, robots cache, tenacity retries,
                    checked redirects, conditional GET, request headers, gate re-check
  storage.py        raw-store layout, write/iter raw files, sidecar metadata, SHA-256
  rawcheck.py       verify_raw_store and sync_raw_store (both-or-neither pairs,
                    conflicts never overwritten); `python -m etfh.rawcheck verify|sync`
  quarterly.py      when a quarterly disclosure is due; the last-check log
  source_health.py  per-run source tallies and refusal rule; age of each daily source
  backfill.py       historical quarterly disclosures, every fund-quarter reported
  asof.py           the as-of cutoff (D30)
  schema.py         pandera.polars models: Holdings, QaEvent, HoldingsChange,
                    ParsedFundMetrics, FundMetrics; DuckDB DDL
  units.py          weight-unit normalization (percent ↔ fraction), numeric parsing
  synthetic.py      deterministic synthetic issuer-format generator
  collect/          one module per issuer; *_qpd.py for disclosures; universe.py
                    (fund-list discovery); _evolve_page.py (one page request a day)
  parse/            one module per issuer format; qpd_pdf.py for disclosure tables;
                    purpose_metrics.py reads NAV/AUM out of stored purpose_daily files;
                    _physical.py names directly held crypto
  secmaster/        identifiers.py, resolve.py, overrides.py, names.py, bondkey.py
                    (coupon/maturity proposals), evidence.py (may a bare name take a
                    stock?), review.py, openfigi.py (cached, opt-in)
  validate.py       file-level checks → qa_events; balancing-line and commodity predicates
  build.py          rebuild DuckDB from raw store; versions; changes; sources;
                    fund_metrics; review reports; diverts prices and metrics files
  qa.py             QA summary, markdown report and exit status
  analytics.py      overlap, top-10, Herfindahl, breakdowns, metrics_asof, flows,
                    and the one staleness rule (is_stale)
  ownership.py      funds holding a security, at a date or over a range
  trends.py         daily concentration, turnover and pair overlap series
  flowcheck.py      warnings on fund metrics and flow estimates
  events.py         large_additions: point-in-time add/increase events
  eventstudy.py     CARs, t-stats, bootstrap intervals, placebo, size buckets
  prices/           symbols.py (US listing from ticker or cached OpenFIGI), tiingo.py,
                    plan.py, synthetic.py, budget.py, frames.py
  digest/           window.py, policy.py (D79), compare.py, ownership.py, trend.py,
                    document.py (build_digest), schema.py (validate_digest)
  site/             model.py, pages.py, feed.py, format.py, style.py, render.py
  dataset.py        versioned derived-aggregates release
  export.py         overlap matrix, concentration, sector breakdown, trends CSVs
  spotcheck.py      sampled raw values next to normalized weights
  cli.py            Typer app: collect, collect-aum, sources, parse, build, qa,
                    overlap, changes, owners, trends, flows, backfill-qpd, spotcheck,
                    export, dataset build, weekly, event-study, prices fetch,
                    verify-raw, sync-raw, review
  dashboard/        app.py (Streamlit + Altair), demo.py, weekly.py, owners.py,
                    trends.py, quality.py, format.py
config/
  sources.yaml      source registry + terms-of-use records
  funds.csv         fund universe
  security_overrides.csv   human-reviewed identifier and name overrides
  validation.yaml   weight-sum and disclosure tolerances
scripts/
  discover_universe.py     propose ETFs not yet tracked (never edits config)
  make_screenshots.py      README images from the synthetic demo
ops/
  run_collect.sh, actions_collect.sh   the collection pass (Mac, Actions)
  collect_budget.sh                    time budgets both share
  collect_guard.sh, install_launchd.sh, launchd/   once-a-day job; --mode sync
  sync_from_data_repo.sh               consume the data repository
  alert_issue.sh, check_staleness.sh   alerting
  build_digest.sh, seed_data_repo.sh, action_pins.json
.github/workflows/
  ci.yml            lint, types, tests (required) + secrets (gitleaks, not required)
  collect.yml       weekday collection (ETFH_ACTIONS_COLLECT)
  pages.yml         weekly digest build + Pages deploy (ETFH_PAGES)
  dataset.yml       weekly dataset build; real release behind ETFH_DATASET_RELEASE
tests/
  fixtures/raw_synthetic/  synthetic raw store (generated by etfh.synthetic)
  fixtures/digest*/        digest documents, golden weeks and a rendered-site snapshot
```

## 4. Core interfaces (frozen in Epic 0)

- **`RawFile`** (frozen dataclass): `source_id`, `issuer`, `fund_ticker`, `as_of_hint: date | None`, `fetched_at: datetime (UTC)`, `url`, `path`, `sha256`, `content_type`, `ext`.
- **`Collector` protocol:** `source_id: str`; `fetch(fund: Fund, date: date, client: PoliteClient, store: RawStore) -> list[RawFile]`. A collector never bypasses `PoliteClient`.
- **`Parser` protocol:** `formats: frozenset[str]`; `can_parse(raw: RawFile) -> bool`; `parse(raw: RawFile) -> ParsedFile` where `ParsedFile` carries `as_of_date`, optional `published_at`, the `HoldingsFrame` (Polars) and parser notes. Weight unit is declared by the parser, not guessed. Metrics parsers return `ParsedFundMetrics` instead.
- **`HoldingsFrame` schema** (columns, all in the normalized `holdings` table): `fund_ticker`, `as_of_date`, `known_at`, `file_version`, `security_id` (nullable), `security_name`, `security_ticker`, `exchange` (MIC), `isin`, `cusip`, `asset_class`, `sector`, `country`, `currency`, `weight` (fraction of net asset value), `shares`, `market_value`, `source_id`, `raw_file_sha256`.
- **`known_at`:** fetch time for daily files; the stated publication date for disclosures when one is stated, otherwise fetch time.

## 5. Point-in-time model

- A **file version** is identified by (`source_id`, `fund_ticker`, `as_of_date`, `raw_file_sha256`). Its `known_at` is the earliest fetch that produced that hash. A later fetch with the same hash adds nothing. A later fetch with a different hash for the same fund and as-of date is a new `file_version` (1, 2, …) with its own `known_at`.
- **As-of query for date *t*:** for each fund, consider versions with `known_at <= t`; take the latest `as_of_date`, and within it the highest `file_version`. Nothing known after *t* can affect the result.
- **Change detection** compares consecutive `as_of_date`s per fund (latest version of each), emitting `add`, `drop`, and `weight_change` rows above a configurable threshold.
- **Events** (`etfh.events`) walk the same versions in `known_at` order and emit an add/increase only when the version that first shows it was known on its `known_date`; a republished version never duplicates an event.
- **The weekly digest** selects two snapshots the same way, at the week-start and week-end cutoffs, and never reads `holdings_changes`.
- **Stale portfolios.** The as-of query returns the newest version however old it is, so
  `analytics.is_stale(as_of_date, asof)` says whether it still counts as current. A daily
  portfolio is stale after more than 5 business days (Monday to Friday, the limit source
  health uses). A quarterly list is stale once the list two quarter-ends later should be
  published (60 days) and collected (7 days): 31 March goes stale on 6 December,
  30 September on 6 June. Only the two dates enter, never today's, so a fund that was
  current on a past date still counts there (D7).

## 6. Security master

`etfh.secmaster` resolves every holding row to a natural-key `security_id` using
time-invariant evidence only (D41): the row's own provided identifiers, its
exchange-qualified ticker, the human-reviewed overrides file and, optionally, cached
OpenFIGI mappings. Links are never learned from other holdings files, so a file known later
cannot change how an earlier file's rows resolve. Every override carries the reviewer and the
review date. The order is:

1. Reviewed override in `config/security_overrides.csv` for a specific identifier or fund
   row, most specific first (`isin`, `cusip`, `ticker` as `MIC:TICKER`, `name` as
   `<fund_ticker>|<exact name>`).
2. Cash → `CASH:<CCY>` (`CASH:XXX`, ISO 4217 "no currency", when none is stated); fx and
   derivative rows → `DERIV:<fund>:<normalized ticker or full name>`, with stable `#2`,
   `#3` suffixes when two rows in one file still collide (D33). Non-security ids count in
   weight sums but never in overlap.
3. Provided valid ISIN → `ISIN:<isin>`.
4. Provided valid CUSIP → derived `ISIN:` for CA/US issuers (structural CUSIP→ISIN), else
   `CUSIP:<cusip>`.
5. MIC + ticker → `TKR:<MIC>:<TICKER>`. Issuers that publish only a Bloomberg exchange code
   keep it in `security_ticker` with a null `exchange` (`"AAPL US"`, D57); `assign` splits a
   trailing single-venue code into its MIC, while a country-composite code (`US`, `CN`) is
   never a venue and is used only for FIGI lookups. The same ticker on two exchanges never
   merges.
6. A global `*|<normalized name>` override, only for a row with no identifier evidence
   (no valid ISIN or CUSIP, no exchange-qualified ticker, no Bloomberg code) whose name the
   row itself supports (below).
7. Otherwise the row stays unmatched (`security_id` null) and appears in
   `reports/unmatched.csv`.

A global name is approved for one security, usually a common stock, while fixed-income and
preferred-share lists print the same bare issuer name for its debt. `secmaster/evidence.py`
decides from the row and the static configuration alone, strongest evidence first:

- a printed coupon or year identifies one instrument, so an equal name applies in any fund;
- a bond word that normalization drops ("Notes", "Debentures"), or a class or heading that
  says debt or preferred shares, blocks it; a "common shares" heading allows it;
- an equity fund allows it; a fixed-income fund (preferred-share funds included) blocks it;
- in any other fund a daily row allows it, and so does a quarterly row under an equities
  heading. Other quarterly rows are unclear.

Unclear rows are proposed one fund at a time (`<fund_ticker>|<printed name>`, always
`fuzzy`), so approving one writes an override for that fund only. Blocked rows are not
proposed.

Name-only rows are never merged automatically (D8, D54). The build writes
`reports/name_proposals.csv` for each unmatched normalized name: candidates are drawn from
identifier-bearing rows anywhere in the raw store and carry `confidence=exact` (normalized
names equal, countries agree when both are known, exactly one candidate id) or
`confidence=fuzzy` (score at or above the threshold). `etfh review list` shows them, and
`etfh review approve --confidence exact` (or one or more `--name`s) appends global name
overrides with the reviewer and date to `config/security_overrides.csv`; nothing is applied
by the build itself.

The same report carries **bond keys** (`secmaster/bondkey.py`): issuer, coupon and maturity
parsed from a bond's name. A unique match against an identifier-backed row is proposed as
`exact`, an ambiguous one as `fuzzy`; a name without both coupon and maturity gets none.

With `--openfigi` (D47, D55) every mappable `ISIN:` or `TKR:` id — provided, derived, or
from an override — is expressed as `FIGI:<compositeFIGI>`, so ticker-only and ISIN issuers
share one id space. Cash, derivative and unmapped rows keep their ids; lookups are cached
on disk and the mode is off by default. The cache keeps every listing of an answer, which
`FigiLookup.listings_for` reads without a request.

## 7. Validation

Per file, before it enters derived tables:
- Pandera schema: types, required columns, `weight` finite and within `[-3, 3]`. Weights
  are fractions of net asset value, so a leveraged fund can hold a position above 1
  (D107); the sum and stated-total checks decide whether a file is right.
- Weight sums. A daily file must sum to 1 within an asset-class tolerance; a quarterly
  disclosure (a partial top-holdings list) is instead checked against the total printed in
  the document, never against 1 (D38). Any file whose weights sum to more than
  `1 + tolerance` is an error (`weight_sum_over_one`), daily or quarterly (D56); the one
  exception is the partial-list allowance below. The tolerance accounts for rounding:
  `min(0.02, max(asset-class tolerance, n_rows × half of the smallest unit printed in the
  file))`, using the parser's `weight_decimals` note.
- Duplicate lines (D51). The same non-null `security_id` on two rows is an error
  (`duplicate_security`, file excluded) only when the rows reach that id through different
  identifier forms (a double listing) or are identical in every parsed field; the same
  identifier repeated with different quantities is an `info` finding (`duplicate_lines`)
  and the rows stay separate.
- Partial lists (D52). When a parser records `partial_list=true` with evidence from the
  source, a daily file's sum-to-1 check becomes a warning and the file is analysed as
  partial. A partial list, daily (D80a) or quarterly (D107), whose weights sum to at most
  1.10 is admitted with its published weights unchanged; a quarterly file must still match
  its stated total when it prints one.
- `as_of_date` not after the fetch date in America/Toronto; numeric fields parse (no stray
  `-`, `%` or thousands separators); a unit contradiction is reported only when the other
  unit actually fits.

Failures write `qa_events` (file, check, severity, detail) and exclude the file from
derived tables. `etfh qa` exits 0 when every failing file is excluded and reported, 1 when
the tables are missing or an errored file is not excluded, and 3 when
`--max-unmatched-share X` is exceeded by an included daily file.

Some rows are not securities and stay out of the unmatched share: cash, fx and
derivatives, balancing lines (D80c), and physical bullion (class `commodity`, note
`commodity_quantity`, D82) or directly held crypto (class `crypto`, note
`physical_crypto`, D107). QA counts the last three on their own lines.

## 8. Analytics

All take an `asof` date and use the as-of query and the staleness rule in §5. Results about
funds the caller names keep a stale portfolio and flag it; counts and totals across funds
leave it out.
- Pairwise overlap `Σ min(w_i, w_j)` over common `security_id`s (unmatched and non-security rows excluded), plus the list of common holdings, both portfolio dates and a stale flag per side.
- Top-10 weight, Herfindahl index `Σ w²`, number of holdings, sector and country breakdowns.
- Changes between two dates for a fund.
- `metrics_asof` and `flows` for fund-level NAV, shares and AUM, with the D67 estimate and its mandatory method label.
- A fund with several sources uses its daily holdings when a daily version is known; a
  quarterly top-holdings list is used only when no daily file exists and is flagged
  `partial` (D42, D53). The choice reads the build's `sources` table, never a weight-sum
  heuristic.
- `ownership.owners` and `ownership_history` list the funds holding a security. A value is
  `weight × AUM` only when AUM for the same date is known by then. Partial lists are excluded
  unless asked for, and are totalled separately. Stale funds are not owners; history names
  them per day in `stale_funds`.
- `trends.fund_trends` and `pair_trends` give one row per calendar as-of date; turnover is
  null whenever either side is partial. A stale row stays, flagged, with null figures, and
  turnover is also null on the first current day after it.
- `flowcheck.flow_checks` reports `aum_identity`, `shares_unit_scale`, `nav_jump`,
  `flow_residual` and `stale_factsheet` as warnings; it never changes a flow or an exit code.
- The dataset (schema 2) and the CSV exports carry a `stale` column, except the dataset's
  `flows` table, whose rows are metrics with their own dates.

## 9. Collection

- `PoliteClient` wraps `httpx.Client`: per-host minimum interval `max(1s, robots Crawl-delay,
  source condition)`; robots.txt fetched once per host per run and obeyed per RFC 9309 —
  2xx obeys the file, 3xx follows up to five redirects, 4xx (including 401/403) means no
  restrictions, 5xx or unreachable disallows all for the run (D46); tenacity retries with
  exponential backoff and jitter on 429/5xx/timeouts; `Retry-After` honoured up to 120 s;
  conditional GET; an identifiable User-Agent from `ETFH_USER_AGENT`. Extra request headers
  are allowed for APIs, but the User-Agent cannot be overridden.
- The terms gate runs twice (D3): `etfh collect` refuses any source whose record is not
  `allowed`/`allowed_with_conditions` before a collector is looked up, and `PoliteClient.get`
  re-checks the record for the exact `Source` bound to the collector. `collector_for` returns
  a copy of the registered collector with its `source` set, so `etfh collect --config DIR`
  gates every request with DIR's terms record. Price fetches use the same gate.
- Collectors prefer direct download links (CSV/XLSX/JSON/PDF). A source that needs
  JavaScript with no underlying link, or that blocks the identifiable User-Agent, is marked
  unsupported rather than worked around.
- **Redirects** are followed by `PoliteClient` itself. Every hop re-runs the terms gate,
  obeys its own host's robots.txt and waits that host's interval. The interval is kept per
  process, so two commands run back to back can reach one host sooner (a known gap).
- **Order and budgets.** `collect --kind daily` runs first, then metrics, then the quarterly
  disclosures that are due, least recently attempted first, stopping at `--max-minutes`. A
  source is due when the newest quarter-end at least 60 days old is missing and the issuer
  has not answered a check in 7 days. `ops/collect_budget.sh` gives the daily pass at most 25
  minutes and the quarterly pass what is left of about 27.
- **Refusals.** A source whose first 3 funds end in 403 or a given-up 429, with none
  answering, is not asked again in that run. Blocks are never worked around (D104).
- **One page a day.** `evolve_daily` saves the product page it fetches; `evolve_metrics`
  and `evolve_qpd` use that response without asking again.
- **Source health.** A daily source is stale when its newest data is more than 5 business
  days old, and `partial` when fewer than 80 % of the funds that ever had a file are
  current. `funds_without_files` counts the funds that never had one.
- **Alerting.** `ops/alert_issue.sh` keeps one `ops-alert` issue per key (`collect`, `pages`,
  `source-<id>`). It creates a missing label, and opens the issue without it if that fails.
  A stale or partial source gets an alert but does not fail the run.
- **Freshness.** `ops/check_staleness.sh` runs after the collection, also after a failed one,
  so an old store never stops files being fetched. It turns the run red when the newest
  date an issuer stated is more than 4 business days old; fetch dates of undated files do
  not count. It looks at the whole store, so one healthy source keeps it green.
- **Consumer mode.** `ops/sync_from_data_repo.sh` pulls the data repository, verifies, copies
  new pairs without overwriting, builds and runs QA, so the Mac need not collect.
- **Local schedule.** `ops/install_launchd.sh` installs a `launchd` job behind
  `ops/collect_guard.sh`, which runs `ops/run_collect.sh` at most once per local day after
  18:00 (or immediately after a missed day) and stamps the day only when something was
  fetched or confirmed unchanged (D64).
- **Scheduled collection (FR-2.3).** `.github/workflows/collect.yml` runs weekdays at
  23:17 UTC with a 45-minute limit when `vars.ETFH_ACTIONS_COLLECT == 'true'`. It checks out
  the private data repository with a deploy key; `ops/actions_collect.sh` pushes after the
  daily pass and again after the quarterly one (`git -c` identity from
  `ETFH_GIT_NAME`/`ETFH_GIT_EMAIL`, D81), then reports source health, builds into the
  runner's temporary directory, appends the QA report to the job summary and exports derived
  aggregates. QA's exit status is the job's. Raw files never enter the public repository, its
  logs, summaries or artifacts (D77).
- **Seeding.** `ops/seed_data_repo.sh RAW_DIR DATA_CHECKOUT` verifies the local store, syncs
  it into `DATA_CHECKOUT/raw` and commits there; it never pushes.

## 10. Storage

- Raw store: files outside git (`./raw` by default), laid out `raw/<issuer>/<ticker>/<YYYY-MM-DD>/<fetched_at>.<ext>` with a `.meta.json` sidecar (URL, source, SHA-256, HTTP status, ETag/Last-Modified). The weekday collection pushes the same layout to the private data repository. A file that
  would share its fetch second with another in the same directory is stamped at the next
  free second, never an earlier one.
- Build output: `<out>/etfh.duckdb`, `parquet/<table>.parquet` and `reports/` (`unmatched.csv`,
  `fuzzy_proposals.csv`, `name_proposals.csv`). The tables are the frozen `file_versions`,
  `holdings`, `qa_events` and `holdings_changes` plus the additive
  `sources(source_id, issuer, kind, format)` table written from the build's config (D53)
  and `fund_metrics`. Every table is rebuilt from scratch and sorted on a documented key
  before writing, so the same raw store produces byte-identical Parquet.
- A raw file the build cannot parse, or that names an unknown source or fund, still gets a
  `file_versions` row with `status='excluded'` and a `qa_events` error, so the QA report can
  account for every file it saw. Metrics inputs are versioned and validated as metrics
  files, never as holdings. Price responses (`SourceKind.prices`) are diverted before the
  holdings path and get no `file_versions` row at all — they are a price cache, not a
  holdings source.
- **Known defect.** The build parses each distinct file content once, keyed by SHA-256
  alone. Funds that store identical bytes (a Global X fund and its other unit classes share
  one PDF) therefore all get the first fund's rows under the first fund's ticker: it is
  counted once per class, the others have a `file_versions` row and no holdings, and QA
  does not report it.
- Command state lives in `<raw>/../.etfh/`, outside the store that is synced file-for-file:
  `price_budget.json`, `quarterly_checks.json` (the only one committed to the data
  repository) and `pages/`, the day's saved Evolve pages.

## 11. Weekly digest and the static site

- **Window.** `week_start = week_end - 7 days`; the default week end is the most recent
  Friday (`etfh.digest.default_week_end`). The cutoff for each end is
  `etfh.asof.cutoff_utc(date)`, the America/Toronto start of the next day.
- **Comparison.** Start snapshot = latest portfolio known by the week-start cutoff; if none,
  the earliest comparable portfolio inside the window (`new_in_window`); end snapshot = the
  latest known by the week-end cutoff. The same version at both ends is `no_change_data`.
  Partial quarterly disclosures are removed before the choice, so they never mix into a
  comparison.
- **Document.** `build_digest` returns a JSON-ready dict (`schema_version: 3`; versions 1
  and 2 are still validated and rendered) with one entry
  per fund: status, portfolio dates, counts of adds/drops/weight changes, turnover
  (`0.5 · Σ|Δw|`), top-10 weight at both ends, flow-estimate sum, and the change lines when
  D79 permits security-level detail. It also carries overlap shifts for pairs present at both
  cutoffs and the file/fund accounting under `quality`. Version 2 adds `ownership` (the ten
  securities held by most funds, at both ends of the week; named only when every holder
  discloses) and a per-fund `trend` of up to eight weekly top-10 and turnover points.
  Version 3 adds `stale` per fund and `quality.stale_funds`: a stale fund keeps its dated
  row with null turnover and trend values and is left out of `ownership` and
  `overlap_shifts`, as is a shift for a pair with a side stale at the week start. Floats are rounded to 6 dp and
  `json.dumps(doc, sort_keys=True)` is byte-stable for the same database.
  `validate_digest` rejects a malformed document before anything is rendered.
- **Policy (D79).** `securities_disclosed` is true for an internal document, for a synthetic
  fund, or when every source of the fund records `terms.redistribution_allowed`; a source id
  missing from the registry fails closed. The site drops change lines again at parse time
  and sanitises the JSON it publishes.
- **Site.** `etfh.site.render_site(digests, out_dir, *, site_title, base_url=None)` writes
  `index.html` (latest week, with a `table#changes`), `weeks/<week_end>.html`,
  `archive.html`, `data/<week_end>.json`, `feed.xml` (Atom) and `.nojekyll`; trends are
  inline SVG sparklines with text alternatives. No JavaScript,
  no external requests, inline CSS with light/dark tokens, semantic tables, a demo banner on
  demo weeks and "Derived data · exploratory · not investment advice" on every page. Stale
  dated week files from an earlier run are pruned.
- **Command.** `etfh weekly` builds one document per requested week end, validates each,
  renders the site and prints the index path. Empty weeks are reported and left out;
  `--public` (default) applies D79, `--internal` includes security lines for every fund;
  `--demo` builds the committed synthetic store.
- **Pages.** `.github/workflows/pages.yml` runs Saturdays at 13:23 UTC and is skipped unless
  `ETFH_PAGES == 'true'`. It runs `ops/build_digest.sh demo - site` (synthetic store, one
  week) or, with `ETFH_PAGES_REAL == 'true'`, checks out the private data repository and runs
  `ops/build_digest.sh real data site` (rebuild + eight public weeks). The script fails if
  `index.html` is missing and, in real mode, if any published file contains the absolute data
  checkout path.

## 12. Prices and the event study

- **Events.** `etfh.events.large_additions(con, *, min_weight=0.01, min_increase=0.005,
  start=None, end=None, include_quarterly=False)` returns one row per add/increase with the
  fund, security, portfolio date, `known_date` (the Toronto date of the version's `known_at`),
  weights, delta and source kind. Cash, fx, derivative, balancing-line and unmatched rows
  never become events; duplicate lines for one security are summed first. Quarterly mode is
  off by default (`--include-quarterly`), forms its own per-fund chain, counts additions
  only and carries a `window_note`, since the trade date within the quarter is unknown.
- **Prices.** `etfh.prices` implements the `PriceSource` protocol: `daily_closes(symbols,
  start, end)` returns `symbol, date, close` with split- and dividend-adjusted closes, sorted,
  and omits unknown symbols instead of failing. `symbol_for` maps only US-listed MICs
  (`XNYS`, `XNAS`, `XASE`, `ARCX`, `BATS`) to a ticker (`BRK.B` → `BRK-B`);
  `cached_figi_resolver` then tries the cached OpenFIGI listings and resolves a row with
  exactly one US listing. Everything else resolves to `None`. `TiingoPrices.from_env`
  reads `TIINGO_API_KEY` (sent only as a request header, never logged or stored), goes
  through `PoliteClient`, refuses unless `tiingo_prices` passes the terms gate (D84), caches
  raw responses in the raw store and checks `PriceBudget` before every request.
  `SyntheticPrices` is the deterministic offline source used by demos and tests.
- **Planning.** `etfh event-study --plan` (`prices/plan.py`) reads only the raw store and the
  budget file and shows the merged date ranges and runs needed. A live run requests exactly
  that plan and writes no results if the budget stops it.
- **Method.** Day 0 is the first benchmark trading day on or after `known_date` (within ten
  calendar days). Simple returns are computed over a benchmark-defined trading calendar;
  `market_adjusted` uses `AR = r − r_benchmark`, `market_model` estimates OLS α/β over
  `[-120, -11]` (at least 60 usable days). CARs are reported for `[-1,1]`, `[0,1]`, `[0,5]`
  and `[-5,5]` when they fit the requested window, with a cross-sectional mean, t-statistic
  and a percentile bootstrap 95 % interval. Every skipped event is counted under
  `no_symbol`, `no_prices`, `short_estimation`, `window_incomplete` or `duplicate`, and
  `n_events = n_used + Σ skipped`.
- **Robustness.** Daily and quarterly events are reported apart under `by_source_kind`, never
  pooled. Each has a seeded placebo baseline (pseudo-events of the same symbol that do not
  overlap the real window) and terciles by `weight_after`.
- **Outputs.** `write_outputs` writes `summary.json` (aggregates, label `exploratory`),
  `car_by_day.csv` (aggregates) and `per_event.internal.csv` (security-level, internal
  only). `etfh event-study` prints only the public summary.

## 13. Testing

- Offline by default; live tests are marked `@pytest.mark.network` and excluded from CI.
  Price fetches and collection are faked or served from local fixtures, so the suite needs
  no key and no network.
- CI runs the same `lint`, `types` and `tests` jobs on GitHub-hosted `ubuntu-latest`
  runners (D81/D87/D88); the `runs-on` label set still comes from the repository variable
  `CI_RUNS_ON` (D60). A non-required `secrets` job runs gitleaks on every PR. The required
  checks use the non-strict policy (D48): a branch need not be up to date with `main` to
  merge.
- Synthetic fixtures generated deterministically by `etfh.synthetic` in issuer-like formats, including two injected bad files, a republished file, a percent-vs-fraction pair, a same-ticker-different-exchange pair, and a late-known file that would change overlap if lookahead leaked. Digest fixtures add golden weeks and a rendered-site snapshot; the event study has an injected-return acceptance test.
- Classic-bug tests: collector refuses non-allowed source; percent vs fraction weights normalized; weight-sum tolerance by asset class; same ticker on different exchanges not merged; overlap uses only files known by as-of; republished file creates a new version; prices never become holdings rows; the public digest never carries a closed security line.

## 14. Key decisions and alternatives considered

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| DataFrame engine | Polars 2.x | pandas | Faster, stricter types, native DuckDB interop, native Pandera support. Polars 2 streaming collect does not keep row order, so outputs are sorted explicitly. |
| Storage model | Rebuild DuckDB from the raw store each build | Incremental upserts into a long-lived DB | Data is small; full rebuild makes builds reproducible and versioning auditable. |
| PDF tables | pdfplumber + issuer rules, camelot 2.x fallback | camelot first | pdfplumber gives fine control of table settings without system dependencies; camelot 2 now uses pdfium (no Ghostscript). |
| Excel | Polars `read_excel` (calamine) | openpyxl only | Calamine is fast and now the Polars default; openpyxl kept for writing fixtures and as fallback. |
| Security ids | Natural-key ids (`ISIN:`, `CUSIP:`, `TKR:<MIC>:`, optional `FIGI:`) | Surrogate integer master table | Deterministic across rebuilds, self-describing, and makes the "never merge across exchanges" rule visible in the key. |
| Unidentified names | Reviewed global name overrides (`*\|<normalized name>`) | Automatic fuzzy merge | Name-only issuers can overlap with identifier issuers without ever guessing; every override names its reviewer and date. |
| JS-rendered sources | Mark unsupported | Headless browser | Keeps collection polite, fast and maintainable; matches the terms-first stance. |
| Config | pydantic v2 models over YAML/CSV | Untyped dicts | Bad terms records fail loudly at load, which the terms gate depends on. |
| Digest transport | One validated JSON document, one renderer | Query the database in each page | The document is the publishable contract; validation happens once, the site and the JSON cannot disagree. |
| Public detail | Aggregates for real funds (D79) | Publish real holdings lines | Source terms forbid redistribution; the policy fails closed and is enforced in the producer, the site parser and the JSON. |
| Prices | Tiingo behind a `PriceSource` protocol | Vendor SDK | The free plan fits an exploratory study, the protocol keeps the provider replaceable, and the budget file enforces the plan limits. |

## 15. Redistribution and publication

The public repository contains code, synthetic fixtures and derived aggregates (overlap,
concentration, counts, flow estimates) only, unless a source's terms record permits more.
Raw files and the normalized holdings of real funds stay outside git, and scheduled
collection writes them to the private data repository only. Public outputs follow D79: a
security-level line may be shown only for a synthetic fund or a source whose terms record
`redistribution_allowed: true`; everything else is published as aggregates. Publishing real
aggregates, on Pages (`ETFH_PAGES_REAL`) or as a dataset release (`ETFH_DATASET_RELEASE`),
still requires the maintainer's explicit go-ahead. The dataset builder rejects
security-level columns.
