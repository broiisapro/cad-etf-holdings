# cad-etf-holdings

cad-etf-holdings collects the portfolio holdings Canadian ETF issuers publish, normalizes them into one point-in-time dataset, and answers questions like "how much do these two funds overlap?", "which funds own this stock?" and "which ETFs added it last quarter?". Collection is deliberately polite: every source has a recorded terms-of-use decision, and nothing is fetched or redistributed without one.

**[Live demo](https://cad-etf-holdings.streamlit.app/)** (dashboard) · **[Weekly digest](https://broiisapro.github.io/cad-etf-holdings/)** — both run on synthetic funds only.

![Dashboard overlap view: two synthetic funds share 24.84% of their portfolios](docs/img/overlap.png)

Releases `v1.0.0` to `v1.2.0` are tagged; Phase 4 ([depth and coverage](docs/epic-08-phase-4.md)) is on `main` and not yet tagged. Scheduled collection and the weekly Pages build are switched on. Publishing real derived aggregates (Pages or dataset release) is off.

## What it does

- **Collects what issuers publish.** Daily holdings files and quarterly disclosure PDFs, stored unmodified with URL, fetch time and SHA-256, so every number traces back to its file.
- **Normalizes it into one table.** Weights as fractions, exchanges as ISO 10383 MICs, and a security master that uses a provided ISIN/CUSIP first, then an exchange-qualified ticker, then a human-reviewed name. Never a silent merge.
- **Keeps it point-in-time.** Each distinct file content is a version with a `known_at` timestamp; analytics for a date use only files known by then.
- **Never passes off an old portfolio as current.** A portfolio too old for its date is [stale](#stale-portfolios-and-leveraged-weights): flagged where you name the fund, left out of cross-fund totals.
- **Analyzes.** Changes, overlap, concentration, ownership of a security across funds, trends over time and creation/redemption flow estimates with sanity checks, in a CLI and a Streamlit dashboard.
- **Publishes aggregates.** A weekly digest (static site and Atom feed) and a checksummed derived-aggregates dataset.
- **Studies large additions.** An exploratory event study with a placebo baseline and addition-size buckets.

## Coverage

298 real funds and 7 synthetic fixtures (`config/funds.csv`, counted 2026-12-23).

| Issuer | Funds | Daily holdings | Quarterly disclosures | Fund metrics |
|---|---:|---|---|---|
| BMO | 16 | yes | none retrieved yet | factsheet PDFs |
| Evolve | 47 | yes | yes | product pages |
| Purpose | 12 | ends 2026-10-28 | blocked | derived from daily files |
| Vanguard | 42 | no | yes | no |
| Global X | 181 | no | yes | no |

> **Known limitation:** Purpose Investments has blocked automated requests since 2026-10-29, so its 12 daily funds end at 2026-10-28. The block is not worked around. The source-health report marks `purpose_daily` stale and the scheduled run files an alert for it (see [Scheduled collection](#scheduled-collection)). Those portfolios are now stale: named-fund results flag them and cross-fund totals leave them out.

## Quick start (synthetic data)

Everything below runs offline against the committed fixtures.

```bash
uv sync --frozen
uv run ruff check . && uv run mypy etfh
uv run pytest -q                                                    # offline suite
uv run etfh build --raw tests/fixtures/raw_synthetic --out /tmp/etfh
uv run etfh qa --db /tmp/etfh/etfh.duckdb                           # exit 0; the injected bad files are reported
uv run etfh overlap SYNA SYNB --asof 2026-11-02 --db /tmp/etfh/etfh.duckdb   # 0.2484
uv run etfh changes --fund SYNA --from 2026-10-29 --to 2026-11-02 --db /tmp/etfh/etfh.duckdb
uv run etfh owners XTSE:MAPL --asof 2026-11-02 --db /tmp/etfh/etfh.duckdb    # who holds it
uv run etfh owners XTSE:MAPL --from 2026-10-29 --to 2026-11-02 --db /tmp/etfh/etfh.duckdb
uv run etfh trends --fund SYNA --from 2026-10-29 --to 2026-11-02 --db /tmp/etfh/etfh.duckdb
uv run etfh trends --pair SYNA,SYNB --from 2026-10-29 --to 2026-11-02 --db /tmp/etfh/etfh.duckdb
uv run etfh spotcheck --raw tests/fixtures/raw_synthetic --db /tmp/etfh/etfh.duckdb --n 5
uv run etfh export --db /tmp/etfh/etfh.duckdb --out /tmp/etfh-export --asof 2026-11-02
uv run etfh dataset build --db /tmp/etfh/etfh.duckdb --out /tmp/etfh-dataset --asof 2026-11-03
uv run etfh sources --health --raw tests/fixtures/raw_synthetic --date 2026-11-06   # real sources show stale: no files
uv run etfh verify-raw --raw tests/fixtures/raw_synthetic           # 15 files, no problems
uv run etfh sync-raw --from tests/fixtures/raw_synthetic --to /tmp/etfh-raw-copy
```

`etfh build` is a full rebuild: the same raw store produces byte-identical Parquet. `owners` and `trends` leave quarterly top-holdings lists out of complete totals and turnover, and flag them where shown. `overlap` prints both portfolio dates and warns about a stale side. `export` and `dataset build` write aggregates only, never holdings rows, names or individual weights; the dataset adds CSV and Parquet tables, a data dictionary, a manifest and `SHA256SUMS`.

The dashboard has six tabs: Fund, This week, Overlap, Heatmap, Owners and Trends.

```bash
ETFH_DB=/tmp/etfh/etfh.duckdb uv run streamlit run etfh/dashboard/app.py
uv run streamlit run streamlit_app.py                               # demo mode, synthetic store at startup
```

## Stale portfolios and leveraged weights

A daily portfolio is stale once it is more than 5 business days old on the date you ask about. A quarterly list is stale once the list two quarter-ends later should be published and collected, so a 31 March list goes stale on 6 December. The rule uses only the two dates, so past results do not change.

`overlap`, the heatmap and fund views still show a stale portfolio, with its date and a warning. `owners`, ownership history and the digest's ownership and overlap shifts leave it out. `trends` rows stay but carry no figures. The dataset and CSV exports have a `stale` column (the dataset's `flows` table has none).

Weights are fractions of net asset value, so a leveraged fund can hold a position, or a total, above 1 (100 %). The schema accepts -3 to 3. A partial list may sum to 1.10; a quarterly list that prints a total must also match it.

## Weekly digest

`etfh weekly` validates one digest document per Friday-to-Friday week and renders a static site: adds, drops, weight changes, turnover, concentration and overlap shifts per fund, the most widely held securities, and eight-week trend sparklines.

```bash
uv run etfh weekly --db /tmp/etfh/etfh.duckdb --out /tmp/etfh-site --week-end 2026-11-03
uv run etfh weekly --demo --out /tmp/etfh-demo-site      # synthetic store, no database needed
```

`--public` (the default) shows security names and weights only for synthetic funds or sources whose terms allow redistribution (none of the real ones); `--internal` includes them for every fund and must not be published. Without `--week-end`, the week follows the newest daily portfolio date in the database. A fund that is stale at the week end keeps its row, marked and dated, without turnover.

![Dashboard "This week" view: synthetic weekly fund changes and security changes](docs/img/week.png)

## Event study (exploratory)

A large addition is a security newly present at a weight of at least 1 %, or a position that gains at least 0.5 percentage points. Abnormal returns are measured from the first trading day on or after the file became known.

```bash
uv run etfh event-study --db /tmp/etfh/etfh.duckdb --raw tests/fixtures/raw_synthetic \
  --out /tmp/etfh-event-study --source synthetic
uv run etfh event-study --db /tmp/etfh/etfh.duckdb --raw tests/fixtures/raw_synthetic \
  --out /tmp/etfh-event-study --plan                     # what a live run would request
```

- `--source synthetic` uses simulated prices. The real source is Tiingo (`TIINGO_API_KEY`, internal use only).
- `--plan` makes no request and writes nothing: it shows the symbols, date ranges and how many runs the free-plan budget needs. A live run requests exactly that plan and, if the budget runs out, stops without results; rerunning the same command resumes.
- `--include-quarterly` adds events from disclosure lists, reported separately from daily ones.
- Outputs are aggregate `summary.json` and `car_by_day.csv`, plus `per_event.internal.csv` (internal only). This is research, not a strategy.

## Running on real data

Copy `.env.example` to `.env`, set `ETFH_USER_AGENT` to a contact-bearing identifier, and export it: the CLI does not read `.env` itself (the `ops/` scripts do).

```bash
set -a; . ./.env; set +a
uv run etfh collect --date today --raw ./raw       # daily files, then the quarterly disclosures that are due
uv run etfh collect-aum --date today --raw ./raw   # NAV, shares outstanding and AUM
uv run etfh verify-raw --raw ./raw
uv run etfh sources --health --raw ./raw           # how current each daily source is
uv run etfh build --raw ./raw --out ./build        # add --openfigi for composite FIGI ids
uv run etfh qa --db ./build/etfh.duckdb
uv run etfh flows --fund ZSP --from 2026-10-01 --to 2026-12-23 --check --db ./build/etfh.duckdb
uv run etfh backfill-qpd --issuer globalx_ca --quarters 8 --raw ./raw
uv run python scripts/discover_universe.py --out /tmp/universe.csv          # ETFs not yet tracked
uv run python scripts/discover_universe.py --qpd --out /tmp/universe-qpd.csv
```

- `collect --kind daily|quarterly` runs one pass; `--max-minutes N` stops before the next fund.
- Flows are `Δshares × NAV` estimates that ignore distributions and in-kind effects. `--check` adds warnings for inconsistent or stale metrics.
- Discovery only proposes: it never edits `config/funds.csv`.

Name-only holdings and bonds stay unmatched until a person approves a proposal. A bare issuer name in a bond or preferred-share fund never takes the issuer's common-stock match; where a balanced fund's quarterly list is unclear, the proposal is for that fund alone (`--name "<fund>|<printed name>"`).

The committed approvals hold composite FIGI ids, so review a build made with `--openfigi` (network needed for ids not yet cached; slow without `OPENFIGI_API_KEY`). On a default build `--confidence exact` stops with `already reviewed as a different security id` and writes nothing.

```bash
uv run etfh build --raw ./raw --out ./build --openfigi
uv run etfh review list --db ./build/etfh.duckdb --confidence exact
uv run etfh review approve --db ./build/etfh.duckdb --confidence exact \
  --reviewer "your name" --dry-run                 # drop --dry-run, then rebuild
```

## Scheduled collection

`.github/workflows/collect.yml` runs on weekdays. It collects daily files into a private data repository and pushes them, spends the remaining time on due quarterly disclosures, pushes again, then builds, runs QA and uploads derived aggregates. A quarterly source is due when the newest published quarter is missing and it has not answered a check in seven days, so a large universe fills in over many runs.

- **Alerts.** A failed or timed-out collection, or a failed Pages build, opens or updates one `ops-alert` issue, closed on recovery. A daily source more than five business days old gets its own `source-<id>` alert while the run stays green. A source delivering for under 80 % of its funds is `partial` and gets the same alert. A source that refuses three funds in a row is not asked again in that run. A missing `ops-alert` label is created. After collecting, the run turns red when the newest data date is more than four business days old; an old store never stops the collection itself.
- **Local collection.** `ops/install_launchd.sh` installs a macOS job that runs `ops/run_collect.sh` at most once a day.
- **Consumer mode.** `ops/install_launchd.sh --mode sync DATA_CHECKOUT` replaces that job with one that pulls the data repository, verifies and copies new files into `./raw`, rebuilds and runs QA, without contacting any issuer. Reload the LaunchAgent with the printed `launchctl` commands.

`pages.yml` publishes the synthetic digest weekly (real aggregates need `ETFH_PAGES_REAL`), and `dataset.yml` builds a demo dataset artifact (real releases need `ETFH_DATASET_RELEASE`).

## Responsible collection

- **Terms gate.** A source not marked `allowed` or `allowed_with_conditions` in `config/sources.yaml` is refused in code, at collector selection and on every request.
- **Polite, identifiable client.** At most one request per second per host, slower where robots.txt or recorded conditions say so. Every redirect hop is checked and spaced like any other request. robots.txt is honoured, retries back off, the User-Agent is never spoofed, and there are no logins or headless browsers. A source that blocks the client is left alone.
- **Nothing raw is redistributed.** Raw files and real holdings stay out of the public repository, its logs and artifacts. Public outputs show security-level lines only for synthetic funds or sources whose terms allow it.

## Architecture and data quality

Collectors write a hashed raw store; parsers, validation and the security master produce the `holdings` table and `qa_events`; every build recreates DuckDB and Parquet from scratch; analytics reads only what was known by the requested date. A file that fails validation gets no holdings rows but stays visible in `etfh qa`. Design: [`docs/architecture.md`](docs/architecture.md). Per-epic detail: [0](docs/epic-00-foundation.md), [1](docs/epic-01-pipeline-core.md), [2](docs/epic-02-real-data-integration.md), [3](docs/epic-03-phase-1-ship.md), [4](docs/epic-04-flows-and-history.md), [6](docs/epic-06-publication.md), [8](docs/epic-08-phase-4.md).

## Limitations

- **Unit classes that share one PDF are wrong in built tables.** When two funds store identical bytes (for example `BCCC` and `BCCC.U`), all rows go to the first: it is counted twice or more and the others have no holdings. `etfh qa` does not report it. On 2026-12-23 this emptied 2 classes in the live store and 31 in a larger test build.
- **Quarterly disclosures are top holdings only**, flagged `partial`. Coverage of the newly added quarterly funds is still filling in, and many Global X lists hold mainly another ETF with no printed identifier, so it stays unmatched.
- **A stale daily portfolio still beats a newer quarterly list** for the same fund.
- **Matching is conservative.** Evolve's daily files are almost entirely unmatched without `--openfigi`.
- **Flows are estimates**, and exist only where an issuer publishes static metrics.
- **The real event study has not been run**: without the cached OpenFIGI mappings, current events have no price symbol.
- **Research software**, not investment advice. There is no public dataset of individual fund holdings.

## Licence

MIT — see [`LICENSE`](LICENSE). Copyright (c) 2026 Moksh Siruvani.
