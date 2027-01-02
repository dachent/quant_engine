# Period refresh runbook

This is what the refresh command is built against. **Target:** merge the code, sign in once, run one command,
no publish question (automatic checks, `restore-previous`). Nothing is copied, typed or edited by hand. A non-critical problem
warns and never stops the run.

**Today it is not that.** Captures are manual, and `release_driver.py cycle --through dry-run` on `main`
stops at the `g1` gate. Columns below: **Cmd?** = does the command do it on `main` today
(`yes`, `MANUAL`, `UNKNOWN` = not verified; `g<n>` = gap number at the end).
Branch `g1-wiring-20261231` (not merged) claims gaps 1 to 3 and part of 9; review it before building them again.

Detail lives elsewhere: captures in `docs/provider-capture-runbook.md` and `docs/providers/`, stages in
`docs/release-driver.md` and `ops/mvp2-release/release-stages.json`.

## 0. Invariants

- **One frozen SHA per cycle.** Outside a rehearsal the recipe refuses uncommitted tracked changes and a HEAD that
  is not on `origin/main`. A code fix mid-cycle re-runs the affected steps. Generation ids bind `repository_sha`.
  Generation ids bind `repository_sha`, so two SHAs give different ids for equal content.
- **No human publish approval (owner decision 2026-12-31).** `cycle --through pack-evidence` publishes when every
  gate and `g2:continuity` pass. The way back is `data_pipeline.py restore-previous --spec <prod spec>` (section 5).
- **Never hand-write a governed artifact** (findings, gate payload, spec, journal).
- **Plan a provider generation against the real `CURRENT.json`** (#1081), not a scratch world's copy.
- **Proof runs set `rehearsal_root`.** Without it the driver writes to the live data root. The guard sees
  Python writes only (not pyarrow, git, Node).

- **One run folder per publish.** Create it once (`New-ScratchRun.ps1 -Project qe -Class experiment`) and put the
  code checkout, `world`, `evidence_root`, `replica_workspace` and any retry in it. Never `evidence` or keep:
  such a run is never swept. The driver removes the working files itself (`release-driver.md`, "Sweeping scratch").

## 1. Before sign-in

| Step | Input | Source | Automatic check | Cmd? | Stops / warns |
|---|---|---|---|---|---|
| Merge and freeze the code | `main` HEAD | GitHub | `attest` at the end refuses unmerged or different code | MANUAL g10 | stop |
| Pick the cutoff | `--cutoff D` | you | g0 `release_cutoffs` | yes | stop |
| List every item and login | contract `contracts/capture-sources-v1.json` | `tools/capture_refresh.py --data-root --cutoff --pins --evidence-root` | prints missing and stale items by login | MANUAL g11 | `CANNOT PROCEED` = owner file (QSI): ask with the logins |
| Disk space | free space | local | `release_cache_setup` free-space floor | yes | stop under floor |

## 2. Capture (sign in once; release each login as soon as it is done)

A login is released after **its items pass the check and its provider generation builds**, not after `g1`
(sessions expire). Order: Schwab, John Hancock (shortest session), P123, Quantbase, Composer; keys and public
sources in parallel. Record each with `capture_refresh.py --record <run> --source <id> --cutoff D`.

| Source | Source address | Automatic check | Cmd? | Stops / warns |
|---|---|---|---|---|
| Schwab holdings, history, transactions, Balances | schwab.com; `schwab_capture_driver.py`, `schwab_zf_capture.py` | totals, cash, trades sum to cash; then generation build | MANUAL g11 | stop, keep login open |
| Schwab derive, ingest, declare, finality record | after official closes (`schwab-capture.md`, "exact chain") | finality reads `source-runs/refresh-<D>/schwab-finality.json` | MANUAL g6 | stop; `--waive-prior-closure` is a judgement |
| John Hancock overview + statements | account overview page; `record_john_hancock` | as-of = D, balances close; Brokerage line excluded | MANUAL g11 | stop; page shows latest day only |
| P123 books, designer model, AI Factor | `/p123/DownloadPort{Trans,Perf,Holdings}?portid=<id>`, `/spr/strategy/model/<id>?dm=true`; `p123_cdp_fetcher.py` | per-book identity and money checks | MANUAL g11, g4 | FAIL stops; warnings only print |
| Quantbase Volatis | `quantbase_shape_check.py` first, then HAR recorder + `quantbase_har_to_csv.py convert` | history, orders net to holdings; convert before release | MANUAL g11 | stop; HAR holds login data, so keep it in a private folder, never synced |
| Composer | Portfolio + documents pages; `record_composer` | total = cash + strategies; chart ends D | MANUAL g11 | stop |
| IBKR Flex | `quant_engine.ibkr.capture` `build-plan`, `live` (vault token) | NAV reconciles daily, `--since` last cutoff | MANUAL g11 | stop |
| Matrixport | `quant-engine-matrixport run` (vault key) | value = shares x NAV, no missing day | MANUAL g11 | stop |
| QSI archive | owner's "Quanta 72 Paid Sub Files" zip | newest week >= D | MANUAL (owner export) | stop |
| TuringTrader, Yahoo, governed prices, Robuxio, French | `tt_public_capture.py`, `yahoo_refresh_capture.py`, `capture_governed_price.py`, `robuxio_capture.py`, `french_fetch_driver.py` | complete, reaches D (French: month check) | MANUAL g11 | stop; French lag warns |
| Grizzly | retained capture (strategy closed 12/04) | pinned bytes | MANUAL g9 (`grizzly_capture`) | none |
| Lay the captures out as `captures\` for the provider steps | evidence root | recipe reads fixed folders | MANUAL g11 | stop |

**P123 identity and notes.** A book's identity is the id in the request URL. `capture-manifest.json` records no
URL today. Every warning note must be generated from the check's own `detail` text: the typed 12/24 reasons said
"no page record" for books 1853536, 1906462 and 1911997, whose warnings were holdings-count mismatches.
Do not carry those typed reasons forward.

## 3. Build: `python tools/release_driver.py cycle --config cycle.json --cutoff D --through dry-run`

| Step | Input | Automatic check | Cmd? | Stops / warns |
|---|---|---|---|---|
| Provider generations: IBKR, Schwab, Quantbase, P123, Matrixport, FX, fiat | captures + previous specs | each generator's gates | yes (needs `captures` set, Quantbase conversion done) | stop |
| P123 warning acceptance | `p123_identity_review` file | plan refuses a REVIEW without a reason | MANUAL g4 | should warn |
| Designer model, factors, styles, TT manifest, QSI, model-vs-actual, attribution | captures, previous release inputs | recipe steps | yes, given section 4 settings | stop |
| Designer model and QSI inputs | `downloads` folder outside scratch (a rehearsal may use its own run folder) | `qsi-history` refuses other scratch inputs | yes | stop |
| FX pin after new rates | `tools/pin_fx_generation.py <pinned> <new> D`, commit | refuses a changed past rate | MANUAL (before the freeze) g10 | stop |
| Planning pass, ledger, config | previous run | `--through baseline` in `<world>/plan` | yes | stop |
| Second `base-current` pass from this cycle's preparation plan | first pass output | `g1` | MANUAL g1 | stop |
| Place new generations in the workspace before `g1` | `release_world.py place-generations --apply` | `g1` | MANUAL g2 | stop |
| `g0`, `g1`, `g2` gates, declarations check | run config | `release_preflight`, `build_declarations` | yes (`g0`,`g1` run by the verb) | stop |
| Cash residual | ledger | tolerance | MANUAL g3 (typed `cash_residual`) | should warn |
| Calendar authority | the recipe reissues the predecessor's; the drive runs one attempt into `{cycle}/calattempt`, then `calendar-authority`, then binds `prep-spec` again | authority hash and interval returns | yes | stop |
| Attended run, QA, resume, registries, recipe, specs, semantic, preflight, plan, dry run | all above | stage gates, 11 native QA checks | yes (driver stages; never reached from an empty folder) | stop |
| Validation findings for all 20 targets | dry-run release | `findings-panel`, `findings-targets` | UNKNOWN from an empty folder | stop |

## 4. Settings in `cycle.json` (every one must get a rule)

| Key | Rule to build | Cmd? |
|---|---|---|
| `evaluated_on`, `refresh_started_at` | today; `T00:00:00Z` of that day | yes |
| `robuxio_report_day`, `tt_workbook_sha256`, `grizzly_capture` | newest report folder; carried from the last cycle's `cycle-settings.json` | yes |
| `matrixport_captured_on` | the capture's own date | MANUAL |
| `previous_run`, `previous_returns`, `reference_targets` | `previous_run` from `evidence/release-archives` (`data_root`, `predecessor_archive`); the rest from it | yes |
| `previous_p123_root`, `previous_ibkr_spec`, `matrixport_previous_spec`, `previous_capture_pins` | derived only for a recipe-built predecessor; typed for 12/18 | MANUAL once |
| `mva_start`, `mva_tag`, `eu_epoch`, `aif_epoch`, `qsi_epoch` | next weekday, next tag, next epoch after the previous spec | yes |
| `release_inputs_name`, `owner_instruction`, `cycle` | from the cutoff | yes |
| `repo_root`, `replica_workspace`, `world`, `downloads`, `evidence_root`, `data_root` | typed per machine | MANUAL |
| `baseline_declarations`, `security_aliases`, `provenance_certification` | carried in `cycle-settings.json`; the 12/18 predecessor has none, so typed once | yes after one cycle |
| no-transactions book 1765750 declaration | carry; a new book with no trades warns | MANUAL g9 |
| `robuxio_account`, `robuxio_usd_in` | derive from a captured statement; else carry and warn. Which capture holds it: UNKNOWN | MANUAL g9 |
| `quantbase_conversion`, `calendar_authority`, `p123_identity_review`, `cash_residual` | removed by g6, g5, g4, g3 | MANUAL |

## 5. Publish (no approval step)

| Step | Automatic check | Cmd? | Stops / warns |
|---|---|---|---|
| `attest`, replica copy and `lanes` (commit on a replica) | tree, lock and receipt match | yes (driver stages), not chained from `cycle --through dry-run` here: g12 | stop |
| Publish checks `g2:continuity` (`release_continuity.py`; thresholds in `release-driver.md`) | account values, change explained, nothing gone, sources reach cutoff | yes (g2) | fail keeps the live release; small differences warn |
| `commit` (`--replica-receipt` required) | commit gate | yes, the drive passes its own release id (unit-tested; never run for real) | stop |
| Restore the previous release: `data_pipeline.py restore-previous --spec <prod spec>` | journal, pointers, authority | one command (tested on a test release, never on live) | |
| `post-commit-verify`, `archive`, `release-record`, `pack-evidence` | COMMITTED journal | yes (driver stages) | stop |
| Rebuild capture inventory: `release-record` stage (`capture_required_list.py record`), written beside the release archive | next capture compares against it and refuses a stale one | yes (reached by `cycle --through pack-evidence`; unit-tested, never run for real) | stop |
| Sweep scratch: stage `sweep`, after `pack-evidence`; also a rehearsal that passed | verified release archive; never a kept, evidence, busy, unmerged or waiting run (`release-driver.md`) | yes (driver stage; synthetic tests only, never run on a real run) | prints bytes freed; a file it cannot remove warns |
| Keep what the next cycle reads | predecessor world comes from `evidence/release-archives` (`predecessor_archive`); P123 HARs inside it | predecessor yes; Quantbase recording still copied into scratch: g7 | stop |

## 6. Proof before the next real refresh

Run: `release_driver.py cycle --config cycle.json --cutoff D --through dry-run` with `rehearsal_root` set and an
empty world, then `release_compare.py` against the published release (`--help`; allowed differences in
`contracts/release-compare-allowed-v1.json`). For a replay, block the network (`HTTPS_PROXY=http://127.0.0.1:9`):
a capture item missing from the retained files is fetched live otherwise.

Result 2026-12-31 for 12/24 (predecessor 12/18): dry run passed. 340 files: 160 identical, 156 differ only as
allowed, 10 re-rendered, 14 unexplained by the tool, for these reasons:

- QSI backtest 2025-12-15 to 2026-01-02 (13 returns, about 1e-8): the published release read a hand-downloaded
  Yahoo file, the rebuild reads the capture. Carried into weekly returns, correlation, decompositions, report, panel.
- The HWM note compares with the live release (12/24 itself in a replay), not the pinned predecessor.
- Quantbase declared cash residual is the carried 61.52, published 62.76; the computed residual is the same. Warns.
- P123 books warn instead of carrying typed reviews; book 1765750 has no exemption declaration (13 more ledger rows).
- `index.html` and `dashboard_data.js` are rendered or compressed: not compared value by value.

Open:

- Replica commit: `replica-attest` refuses unmerged code, so run it from merged `main`. In a rehearsal the run
  config also needs `ceremony` set to `replica-only` and `source_workspace` to `<rehearsal_root>/mirror`, then
  `rerecord --through production-spec --confirm-same-config` and `run --through ceremony`.
- The driver's own publish step (`cycle --through pack-evidence`) has no replica route: unit tests only.
- Archive: `release_archive.py create`, `verify` and `restore --dest --cache-base` passed in scratch. Restore leaves
  out the 37 withheld login-data files and exits 1 naming them; `--workspace` and `--original` not run.
- 12/18 not run: its captures are not retained per source.

## Gap list (fix order)

1. Second `base-current` pass from this cycle's preparation plan.
2. Place new generations in the workspace before `g1`.
3. Compute the cash residual; warn outside tolerance.
4. P123: record the request URL and book id per file; identity from that; warnings print a note generated from
   the check detail and do not stop; FAIL checks unchanged.
5. Calendar authority built in the command from a first partial attempt. Closed: proven in a full rehearsal run on 2026-12-31 (values equal the published 12/24 release).
6. OPEN. Schwab derive, ingest, declare and the finality record, and the Quantbase conversion, run by the command: needs the `captures\` layout of g11 (raw capture run, closes, crosswalk, ingest config) and per-capture Quantbase flags.
7. Partly closed: predecessor from the release archive. OPEN: the Quantbase recording is still copied into scratch.
8. Closed: `downloads` usable inside a rehearsal root.
9. Partly closed (section 4 shows what is still typed).
10. Partly closed: refuses unmerged or unfrozen code. OPEN: the FX pin before the freeze is still a hand step.
11. Capture inside the command: list, one sign-in, per-login check and generation build, release, `captures\` layout.
12. Closed (owner decision): no publish question; automatic checks and `restore-previous` replace it.
13. Closed: `release-record` rebuilds it after publish.
14. Partly closed: predecessor pinned with `predecessor_archive`; `tools/release_compare.py` compares every value against `contracts/release-compare-allowed-v1.json`. OPEN: see section 6.
