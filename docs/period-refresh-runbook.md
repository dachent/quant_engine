# Period refresh runbook

This is what the refresh command is built against. **Target:** merge the code, sign in once, run one command,
answer one id-specific publish question. Nothing is copied, typed or edited by hand. A non-critical problem
warns and never stops the run.

**Today it is not that.** Captures are manual, and `release_driver.py cycle --through dry-run` on `main`
stops at the `g1` gate. Columns below: **Cmd?** = does the command do it on `main` today
(`yes`, `MANUAL`, `UNKNOWN` = not verified; `g<n>` = gap number at the end).
Branch `g1-wiring-20261231` (not merged) claims gaps 1 to 3 and part of 9; review it before building them again.

Detail lives elsewhere: captures in `docs/provider-capture-runbook.md` and `docs/providers/`, stages in
`docs/release-driver.md` and `ops/mvp2-release/release-stages.json`.

## 0. Invariants

- **One frozen SHA per cycle.** Merge code before sign-in. A code fix mid-cycle re-runs the affected steps.
  Generation ids bind `repository_sha`, so two SHAs give different ids for equal content.
- **`execute --commit` cannot be undone by tooling.** It needs `--confirm-release-id <exact id>`.
- **Never hand-write a governed artifact** (findings, gate payload, spec, journal).
- **Plan a provider generation against the real `CURRENT.json`** (#1081), not a scratch world's copy.
- **Proof runs set `rehearsal_root`.** Without it the driver writes to the live data root. The guard sees
  Python writes only (not pyarrow, git, Node).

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
| Designer model and QSI inputs | `downloads` folder outside scratch | `qsi-history` refuses scratch inputs | MANUAL g8: a rehearsal refuses the write to `downloads` unless it is inside `rehearsal_root` | stop |
| FX pin after new rates | `tools/pin_fx_generation.py <pinned> <new> D`, commit | refuses a changed past rate | MANUAL (before the freeze) g10 | stop |
| Planning pass, ledger, config | previous run | `--through baseline` in `<world>/plan` | yes | stop |
| Second `base-current` pass from this cycle's preparation plan | first pass output | `g1` | MANUAL g1 | stop |
| Place new generations in the workspace before `g1` | `release_world.py place-generations --apply` | `g1` | MANUAL g2 | stop |
| `g0`, `g1`, `g2` gates, declarations check | run config | `release_preflight`, `build_declarations` | yes (`g0`,`g1` run by the verb) | stop |
| Cash residual | ledger | tolerance | MANUAL g3 (typed `cash_residual`) | should warn |
| Calendar authority | a first partial attempt's staged run (`calendar_attempt_run`), then `run --only calendar-authority` and a second attempt | authority hash and interval returns | MANUAL g5: a finished file is handed in | stop |
| Attended run, QA, resume, registries, recipe, specs, semantic, preflight, plan, dry run | all above | stage gates, 11 native QA checks | yes (driver stages; never reached from an empty folder) | stop |
| Validation findings for all 20 targets | dry-run release | `findings-panel`, `findings-targets` | UNKNOWN from an empty folder | stop |

## 4. Settings in `cycle.json` (every one must get a rule)

| Key | Rule to build | Cmd? |
|---|---|---|
| `evaluated_on`, `refresh_started_at` | derive: first capture's time | MANUAL g9 |
| `matrixport_captured_on`, `robuxio_report_day`, `tt_workbook_sha256`, `grizzly_capture` | derive from the capture files | MANUAL g9 |
| `previous_run`, `previous_returns`, `previous_p123_root`, `previous_ibkr_spec`, `matrixport_previous_spec`, `previous_capture_pins`, `reference_targets` | derive from the committed predecessor release | MANUAL g9 |
| `mva_start`, `mva_tag`, `eu_epoch`, `aif_epoch`, `qsi_epoch` | derive from previous spec (next tag, next epoch) | MANUAL g9 |
| `release_inputs_name`, `owner_instruction`, `repo_root`, `replica_workspace`, `world`, `cycle`, `downloads`, `evidence_root` | default from run folder and cutoff | MANUAL g9 |
| `baseline_declarations`, `security_aliases`, `provenance_certification` | carry from last release; a new case warns in the release report | MANUAL g9 |
| no-transactions book 1765750 declaration | carry; a new book with no trades warns | MANUAL g9 |
| `robuxio_account`, `robuxio_usd_in` | derive from a captured statement; else carry and warn. Which capture holds it: UNKNOWN | MANUAL g9 |
| `quantbase_conversion`, `calendar_authority`, `p123_identity_review`, `cash_residual` | removed by g6, g5, g4, g3 | MANUAL |

## 5. Publish (your one step)

| Step | Automatic check | Cmd? | Stops / warns |
|---|---|---|---|
| `attest`, replica copy and `lanes` (commit on a replica) | tree, lock and receipt match | yes (driver stages), not chained from `cycle --through dry-run` here: g12 | stop |
| Show the release id and warnings; **you answer yes to that id** | `commit` refuses any other `--confirm-release-id` | MANUAL g12 (`cycle` drops the flag) | stop |
| `commit` (`--replica-receipt` required) | commit gate | yes, as `release_driver.py run --config run-<cycle>.json --through commit --confirm-release-id <id>` | stop |
| `post-commit-verify`, `archive`, `release-record`, `pack-evidence` | COMMITTED journal | yes (driver stages) | stop |
| Rebuild capture inventory: `capture_inventory.py build <evidence root> contracts/capture-inventory-v1.json` | next capture compares against it | MANUAL g13 | warn |
| Keep what the next cycle reads (predecessor world, P123 HARs, Quantbase recording) outside swept scratch | restore test before any delete | MANUAL g7. `qe-refresh-20261220-out` holds the 12/18 world and HARs | stop |

## 6. Proof before the next real refresh

1. Run from an empty folder, `rehearsal_root` set, with `downloads` inside it and no hand-made declaration files.
2. **Pin the predecessor to 12/18 (`c7ac6f09`).** `rebind-predecessor` and the rehearsal mirror read the live
   release, which is now 12/24 itself, so a 12/24 replay rebinds to its own result (g14).
3. Compare **values** with the published 12/24 release. Allowed differences, listed before the run: ids and
   hashes that follow from `repository_sha` or new generation ids, paths, timestamps, note wording. Any other
   difference is explained or fixed.
4. Rehearsal refuses `commit`, `post-commit-verify`, `archive`, `release-record`, `pack-evidence`. Test commit
   with the replica lane (`lane-replica`); test the other four with their unit tests on a committed replica.
   A replica route for them is UNKNOWN (g14).
5. If the 12/18 captures are complete, run 12/18 too.

## Gap list (fix order)

1. Second `base-current` pass from this cycle's preparation plan.
2. Place new generations in the workspace before `g1`.
3. Compute the cash residual; warn outside tolerance.
4. P123: record the request URL and book id per file; identity from that; warnings print a note generated from
   the check detail and do not stop; FAIL checks unchanged.
5. Calendar authority built in the command from a first partial attempt.
6. Schwab derive, ingest, declare and the finality record, and the Quantbase conversion, run by the command.
7. Move what the next cycle reads out of swept scratch; read the Quantbase recording in place from a private folder.
8. `downloads` usable inside a rehearsal root.
9. Derive, carry or default every setting in section 4.
10. Refuse to start on unmerged or unfrozen code; do the FX pin before the freeze.
11. Capture inside the command: list, one sign-in, per-login check and generation build, release, `captures\` layout.
12. One publish question: chain attest and lanes, show the id, pass `--confirm-release-id` on yes.
13. Rebuild the capture inventory after publish.
14. Proof support: pinned predecessor, value comparison with the allowed-difference list, route for testing archive.
