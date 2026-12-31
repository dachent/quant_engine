# Period refresh runbook: new data -> attended run -> release commit

The complete procedure for refreshing the control panel with a new period of
provider data and committing the release. Every command below was executed for
the 2026-09-17-cutoff release (release id `ab216539b6f7dd1098b8c496ab86cf2eb
0bb19017038edb7fc9aa04b69f1077e`, recorded in the coordination root's
`CURRENT_RELEASE.json`, released 2026-10-13). Read
`docs/attended-generation-runbook.md` first for the run-stage details; this
file covers the full cycle including the release tail. Where a flag is not
shown, run the subcommand with `--help` and read the argparse source — flags
change between cycles and this document is not regenerated automatically.

## 0. Invariants that burned before (read first)

- **One frozen SHA per cycle.** The attended run, its resume, and the release
  commit all execute from the same repo HEAD, clean tree. Any code fix
  mid-cycle (including acceptance/validator fixes) forces the affected steps
  to re-run at the new SHA.
- **Code identity is versioned (RELEASE-HASHTIME-001 cut 5).** `git-commit-v1`
  (default; R1 and R2) binds `HEAD`; `git-tree-v2` binds `HEAD^{tree}` so a
  candidate built at the PR head survives the merge. Opt in with
  `attended --code-identity-scheme git-tree-v2` and a recipe `release_commit`
  equal to `git rev-parse HEAD^{tree}`. Before `execute --commit` (and the replica
  commit) run, from the same repo root checked out at the merge commit,
  `python -m quant_engine.core.code_identity attest --repo <root>
  --candidate-commit <PR head> --base-ref origin/main --coordination-root
  <coordination root of the spec being committed>` (real and replica specs each
  read `<their coordination root>/merge-attestation.json`; a replica copy made
  after the attestation inherits it). The attestation is mandatory; any tree, merged-commit or runtime-lock
  difference refuses. Never reinterpret an old release id under the other scheme.
  The spec binds the absolute `repo_root` and lock path, and that checkout must
  still pass. Under `git-tree-v2`, promotion also verifies the code that is
  actually executing (loaded `quant_engine` modules and the entry-script
  directory, found by `__file__`): the owning git checkout must have the attested
  tree, no modified tracked file and no untracked `*.py`, and each loaded file
  must equal the attested tree's blob. The path does not matter, so promoting from
  a second worktree of the same tree is accepted; promotion by code of a different
  tree, a dirty tree or a non-git copy refuses (`EXECUTING_CODE_*` reasons). A
  `git-commit-v1` promotion is unchanged.
  The production specification carries no orchestration contract, so it names
  no repo root or lock path: there the gate takes the executing checkout as the
  repo root and its `uv.lock` as the runtime lock, and a `git-tree-v2` production
  `execute --commit` refuses without the same attestation, tree and lock.
- **Generation ids bind `repository_sha`.** Two runs at different SHAs with
  cold caches produce different generation ids for identical content (layered
  history -> decomposition plan bundle -> lens generations -> panel candidate
  hash all move). Identical-candidate proof across roots requires the same SHA
  plus a warm cache. This is the allowed identity class, not drift; prove it
  with a leaf-level dashboard diff (values equal, only hex ids move).
- **`execute --commit` is not revertible by tooling.** Run it only after the
  dry-run inspection matched and the commit authorization was emitted.
- **Post-commit-only checks refuse before the commit by design:**
  `--profile post-release-verify` and `tools/data_recovery_rehearsal.py` both
  require a COMMITTED journal. A pre-commit refusal there is sequencing, not
  failure.
- **Never hand-write a governed artifact** (findings, semantic gate payload,
  specs, release journal). Every step below has a producer command; use it.
  (Moving aside regenerable tail outputs before a re-run — see the section-4
  preamble — is not an edit of a governed artifact: the tail regenerates
  them.)
- **Plan a provider generation against the real CURRENT (#1081).** A
  generation staged in a scratch world inherits that world's pointer, which can
  be the previous release. Read the real data root's `CURRENT.json` generation
  id and pass it to `tools/portfolio123_generation.py plan
  --expected-current-generation-id <id>`; the plan refuses when the data root
  it is given, or an explicit `--previous-generation-id`, is anything else.
  Preflight: the plan's `previous.generation_id` must equal that id before
  `stage`.

## 1. One pass: table, one login, capture everything, gate, build

Do these in order. Nothing is built until step 5 passes, and no source is visited twice.

1. **Run the table.**

   ```powershell
   python tools/capture_refresh.py --data-root <data root> --cutoff <cutoff> --pins <pins.json> --evidence-root <dir>
   ```

   `contracts/capture-sources-v1.json` declares every source and, for each one, every **item** the
   build needs: its kind, the end of its file name, the tool that captures it, and how its end is
   judged (`LAST_DATE`, `CAPTURED`, or `ENDED` with the reason it stops early). The table prints one
   row per missing or stale item, grouped by login. When the build starts to read something new, add
   the item to the contract in the same change.
2. **Log in once.** Exit code 3 means a login or credential is needed: ask the owner for all of them
   in one message. Stages never type credentials, 2FA or captchas.
3. **Capture and check, one login at a time**, as `docs/provider-capture-runbook.md` says for each
   provider. Give each tool an output directory `<evidence root>\<source_id>\<run>\`, then at once:

   ```powershell
   python tools/capture_refresh.py --data-root <data root> --record <evidence root>\<source_id>\<run> --source <source_id> --cutoff <cutoff>
   ```

   It checks every item behind that login: present, unchanged, new enough, numbers closing.
   `KEEP <LOGIN> OPEN` means download the named items again now. Only `RELEASE <LOGIN>` lets a login go.
   Only recorded runs count, and edited bytes do not. If the tool wrote its own
   `capture-manifest.json` in the run directory, give it a subdirectory and record the directory above.
   `CANNOT PROCEED: <item>` is a file only the owner can export; ask for it with the logins in step 2.
4. **Run the table again** until its last line is `ITEMS COMPLETE`. `NOT READY TO BUILD` means
   another capture, never a build with the older file. `CAPTURED_NOT_ADMITTED` means the items are
   there and only S3 and S4 are left: S3 runs the source's freshness rule and closure checks, S4
   copies the hashed files to the evidence root and pins them (`tools/capture_pipeline.py`). Readers
   open an admitted file only through `captured_input(source_id, name, ...)`.
5. **Gate.** Write the mechanical inputs with one command; do not hand-edit or script them:

   ```powershell
   python tools/release_prepare_cycle.py --previous-run <last committed run json> --world <new world> --cutoff <D> --name p1 --evidence-root <captures> --yahoo-stage <quantbase Yahoo pull>\stage --quantbase-csv <quantbase source run>\artifacts\csv --base-dir <new world>\in\<base-current bundle> --targets <targets csv> --fx-generation <generation> --p123-generation <generation> --har-root <P123 har-root> --zero-financing <Schwab history pages> --refresh-started-at <first login, UTC> --owner-instruction "<owner's words>"
   ```

   It writes the cycle manifest, the Quantbase rollback and position closes, the account financing
   declaration, the predecessor preparation and ledger specs, the P123 version evidence and the
   Schwab zero-financing capture, and refuses rather than decide anything (a Quantbase trade after
   the cutoff, a nonzero margin balance, a window that does not end on the previous cutoff).

   The other hand-built inputs are steps of one recipe (`contracts/release-cycle-recipe-v1.json`), run in four phases by one command:

   ```powershell
   python tools/release_driver.py cycle --config <cycle.json> --cutoff <D>
   ```

   `inputs` builds what follows from the captures; `plan` writes a provisional cycle manifest and run config and drives them through the baseline in `<world>/plan`; `ledger` and `config` then write the cycle's own inputs and `run-<cycle>.json`. `--phase` and `--only <step id,step id>` repeat part of it. `cycle.json` holds `world`, `cycle`, `previous_run`, `downloads` (a durable folder: `qsi-history` refuses inputs under scratch), the capture-dependent values a step asks for by name (`tt_min_capture_date`, `qsi_previous_end`, `matrixport_previous_spec`, `har_root` and `statement_stage_root` are derived unless given), and the owner's declarations: statement and provenance certification wording (`provenance_certification`), re-issued security ids (`security_aliases`), `cash_residual`, `baseline_declarations`, the robuxio account and funded USD, the model-versus-actual epoch keys, and `owner_instruction`. A step names a missing key and stops. Still needed before the command: the provider generations in the world, `calendar_authority`, and the typed settings above. `base-current` carries the predecessor bundle's targets and interval authority, because no preparation plan of this cycle exists yet.

   **Proof or trial runs: rehearse.** Put `"rehearsal_root": "<scratch run folder>"` in `cycle.json`, with `world`, `replica_workspace` and the cycle inside it. The run config the recipe writes then points the release roots at a copy under `<rehearsal_root>/mirror` (made on the first `run`, read from the live roots), evidence at `<rehearsal_root>/evidence`, and every Python child refuses to write anywhere else. The driver refuses the publication stages, so stop with `--through dry-run`. The guard sees Python writes only, not native writers (pyarrow, git, Node). Never rehearse by editing a copy of a live run config by hand.

   Identities, dates and wording that no capture carries live in the data root, not in the repository (`declarations` in `cycle.json` overrides the folder): `declarations/release-cycle.json` (strategy books and model ids, inception dates, the cash-drag sources path) and `declarations/mva-labels.json` (model-versus-actual label wording; without it the labels stay long).

   Then update every remaining hand-kept declaration and
   run

   ```powershell
   python tools/build_declarations.py --config <run.json>
   python tools/release_preflight.py g0 --config <run.json>
   ```

   The first lists each hand-kept declaration the build reads and refuses one whose window, snapshot
   or date ends before the cutoff. Changing only `as_of_date` does not pass: the admit windows are
   read. G0 repeats the item check and the declaration check for the run's cutoff, and refuses an
   empty `retained_cache_base` unless the run config says `"cold_run": true`. The base is seeded for
   you (`docs/attended-run-storage.md`, "Warm start for the next release").
6. **Build** (sections 2 and 3), only through `tools/release_driver.py`. In a full ceremony, once the
   cycle is resolved and before G1, place the new provider generations in the real workspace:
   `python tools/release_world.py place-generations --resolved <cycle>\resolved-cycle.json --workspace <real workspace>`
   (dry run; add `--apply`). It never overwrites and never moves a `CURRENT.json`.

What a capture must carry is in `docs/providers/`, `docs/data-policy.md` and
`docs/data-authority.md`:

- Every capture needs a generation record + finality evidence in the
  source-phase provenance (provider_data_date, finality basis, and a capture
  window for natively observed providers).
- The newest `provider ledger` generation must be (re-)admitted against the
  current `financial-mvp-source` contract before anything consumes it: the
  runner refuses on ledger/contract identity mismatch.

**Stops and warnings.** Only a contract item that is missing, altered, or short of what the build reads
stops the run. A history that a live series takes over from (`end.hands_over_to`, today the Portfolio123
backtest twin) must reach that series' first date; still pull it in full, and if it lags the cutoff the
check prints `WARNING` and carries on. `--record` also compares the files with last release
(`contracts/capture-inventory-v1.json`) and prints `WARNING` for a missing file, a shorter history or a
smaller request set: fix what you can while the login is live. After publishing, rebuild that inventory:

```powershell
python tools/capture_inventory.py build <release evidence root> contracts/capture-inventory-v1.json
```

**New FX rates need no approval.** After building this cycle's FX generation, move the pin and commit,
before the run freezes `code_commit`. It refuses if any earlier rate changed or the file is short:

```powershell
python tools/pin_fx_generation.py <pinned generation dir> <new generation dir> <cutoff>
```
## 2. Rebuild the admission chain (ledger -> baseline -> history)

Start only after step 5 of section 1 passes. If any input moved, re-derive the dependent
generations in order with the retained-cache base warm so unchanged generations are reused:

1. Ledger: provider ledger generation + `admit-or-declare-receipt.json`.
2. Baseline: `baseline-spec.json` -> baseline generation (strategy NAV plus
   derived custody cash per OWNER_318).
3. Layered history: binds `repository_sha` (see 0) — rebuild at the cycle's
   frozen HEAD.
4. Dependence, attribution, calendar authority: re-derive against the new
   ledger/baseline identities (the runner refuses stale pins).

5. Reference data. These inputs do not come from a provider ledger, so nothing upstream
   notices when they are left at the previous period. Rebuild each one every cycle, from the files
   captured in section 1 (no new download here):
   - public factors, sector and style bundles, through the last month the source has published
     (`tools/portfolio_public_decomposition_sources.py`, `tools/portfolio_public_style_sources.py`);
   - the benchmark and provider-model return file: `tools/attribution_reference_inputs.py`
     extracts the provider series, `tools/portfolio_attribution_returns.py` assembles them; then
     repin `return_source` and every `version_ref` in the attribution template;
   - cash drag: `tools/portfolio_cash_drag_spec.py` writes the reasons into that template, each
     with the dates it covers;

Always build through `tools/release_driver.py`. Its stage graph runs the g0, g1 and g2 gates;
running `attended` by hand skips them. That is how the first 2026-12-18 build carried September
factors and July comparisons: `g1:public-factor-month` and `g1:comparison-dates` now refuse both.

Pin every retained generation into the input spec (the `chain2/in/spec.json`
pattern: `provider_ledger_generation_root`, `expected_staged_baseline`,
`retained_verified_generations`, `plans`, `calendar_authority`).

## 3. Attended run

The driver's `attended` stage runs this command from the frozen run worktree (repo root = the run
HEAD, `--python` = that worktree's venv). It is shown to explain the flags; do not run it by hand:

```powershell
.venv\Scripts\python.exe tools/portfolio_pipeline_materialize.py attended `
  --repo-root <run-worktree> --python <run-worktree>\.venv\Scripts\python.exe `
  --workspace-root <workspace root> `
  --output-root <cycle>\out --retained-cache-root <cycle>\cache `
  --retained-cache-base <cycle>\cachebase `
  --requested-as-of <cutoff> --evaluated-on <evaluation-date> `
  --preparation-spec <input-spec.json> --qa-hold --execute
```

- Second run (different output root, `--retained-cache-base <first>\cache`
  on `--retained-cache-root <second>\cache`): proves root-independence AND
  zero-refit. Check `<out>\stage-results\analytics.json`
  `numerical_producer_evidence.work_counters`: all zero on the warm run.
  One cold + one warm run is the full proof set. The first run of a cycle starts from the last
  promoted base; a deliberately cold run says `"cold_run": true` in its config.
- The run stops at the panel QA hold. Run browser + interaction QA
  (`apps/portfolio-control-panel/browser_qa.mjs`, `interaction_qa.mjs`;
  both require env `PLAYWRIGHT_MODULE` (and optionally
  `PLAYWRIGHT_EXECUTABLE_PATH`) and the required arg
  `--expected-calculation-cutoff`). `interaction_qa.mjs` uses Playwright's
  default 30s `page.goto` timeout: a timeout there is a machine-load
  symptom more often than a defect — check for orphaned
  `pyenv exec python -` stdin scripts pegging CPU first.
- Native QA: `tools/portfolio_control_panel.py qa --candidate-dir <candidate>
  --qa-dir <qa-dir>` (11 checks; refuses on failure).
- Resume: the same attended command with `--execute --resume
  --qa-dir <qa-dir>`.
- Validate the panel generation: `tools/validate_generation.py <gen-dir>
  --cutoff <cutoff>
  --crosswalk <epoch-generation>\authority\account-assignment-crosswalk.json
  --provider-ledger <ledger-generation>\provider-ledger.json`.
  Zero `BLOCKER_*` is the gate. Without `--provider-ledger` the disclosed
  value-basis and coverage ends are `NOT_READY`, not verified.

## 4. Release tail (the ceremony)

Run root = the passed run's `out`. If a prior tail attempt left outputs in
the run root, move them aside first (`pipeline-spec.json`,
`portfolio-orchestration-contract.json`, the `financial-mvp-*` contracts,
`evidence/semantic-details.json`) — they are regenerable tail outputs and the
new tail would collide with them.

1. **Vertical recipe** = the attended run's own
   `<out>\preparation\release-recipe.json` (NOT the CLI
   `portfolio_release_builder.py recipe`, which lacks the run's clock fields).
2. **Pipeline recipe:**
   `materialize recipe --vertical-recipe <release-recipe.json>
   --proof-root <out> --qa-dir <qa-dir> --pipeline-id <id>
   --financial-mvp-contract <product contract json>
   --financial-mvp-source-matrix <source matrix json>
   [--correction-registry <r.json> --rederive-receipt-registry <r.json>]
   --output <cycle>\pipeline-recipe.json`.
   `CORRECTION_AUTHORITY_REQUIRED` is cleared by drafting the registries
   (see `ops/mvp2-release/scripts/draft_correction_registries.py`) and
   re-running with them.
3. **Pipeline spec:** `materialize spec --recipe <pipeline-recipe.json>
   --output-root <out> --spec <out>\pipeline-spec.json` plus the governed
   HWM/capital inputs from `<out>\preparation`, the ledger admission receipt,
   `--financial-input-contract`, `--portfolio-root`, and
   `--retained-cache-root`. The spec must sit in the prepared root (the
   production spec reads the orchestration contract beside it).
4. **Semantic gate:** `materialize semantic --recipe <pipeline-recipe.json>
   --output <out>\evidence\post-build-semantic.json`. Expect every check
   PASS, including `financial_identities` (NAV + derived custody cash).
5. **Production spec** (all seven required flags; there is no
   auto-discovery of the semantic gate — pass its output path):
   `materialize production-spec --recipe <pipeline-recipe.json>
   --prepared-root <out> --semantic-gate <out>\evidence\post-build-semantic.json
   --portfolio-root <live dataPortfolio root> --state-root <run retained cache
   root> --spec <production-spec.json> --financial-artifacts
   <cycle>\production\financial-artifacts.json`.
   `--financial-artifacts` comes from `ops` (see
   `build_financial_artifacts.py --run <out> --cycle <cycle> --out ...`).
   Do NOT pass `--financial-input-contract` here unless it truly differs
   from the product contract: the consumer's strict key set rejects the
   extra `input_contract` key (known producer/consumer seam).
6. **Release-preflight:** `tools/portfolio_qc.py --profile release-preflight
   --spec <production-spec.json> --evidence-dir <production>\evidence
   --emit-commit-authorization <production>\commit-authorization.json`.
   Must PASS and emit `{"evidence_sha256": <spec sha>, "gate_id":
   "owner-publication-authorization"}`.
7. **Validation findings (the commit gate requires findings for all 20
   release targets):** `tools/validate_generation.py
   <dataPortfolio>\control-panel\generations\<gid>
   --cutoff <cutoff>` with the same `--crosswalk` and `--provider-ledger`
   (writes the panel findings), then `tools/validate_release_targets.py --spec
   <production-spec.json> --release-id <release-id>` (writes the other 19;
   refuses unless the panel findings are clean). Missing findings files are
   the PR481 commit-gate refusal.
8. **Plan + dry run:** `tools/data_pipeline.py plan --spec <spec>` (must
   show `financial_mvp.ready_for_execution: true`, zero blocking reasons),
   then `execute --spec <spec>` WITHOUT `--commit`: prepares the release,
   moves no pointer. Snapshot `CURRENT_RELEASE.json` and the root
   `CURRENT.json` files before/after to prove nothing moved.
9. **The real commit (owner-authorized only):** `tools/data_pipeline.py
   execute --spec <production-spec.json> --commit --commit-authorization
   <commit-authorization.json> --replica-receipt <replica-receipt.json>`.
   The receipt comes from `tools/release_replica.py ceremony` (or `lanes`, which
   runs it beside the real-roots dry-run); the commit refuses without a receipt
   whose steps all passed for this release's code commit and full normalized spec.
10. **Post-commit:** `tools/portfolio_qc.py --profile post-release-verify
    --spec <spec> --preflight-receipt <preflight receipt json>
    --evidence-dir <post-release evidence dir>`, then
    `tools/data_recovery_rehearsal.py --spec <spec> --release-id <id>
    --output-root <cycle>\recovery-rehearsal --harness-code-commit <HEAD>`.
    Both PASS against a COMMITTED journal.

Code changes go through cross-family review (two non-implementer model
families) and the merge choke point. The verdict-file and `reviews/superseded`
conventions are program-workspace conventions (state/tools/prmerge.ps1), not
part of this repo.
