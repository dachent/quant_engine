# Release and refresh run times

How long a refresh or a release takes, stage by stage, measured on real runs, in plain language. Use it to plan a cycle and to see where the time goes. It holds no account numbers and no amounts.

## 0. Current times (2026-12-27)

Measured on a `replica-only` rehearsal at main `ea2d7cbe` (cutoff 2026-12-18, the same inputs and the same sealed cache base as the release before it, one session on the machine), against that release (F4, 2026-12-26). Sections 1 to 6 describe the older runs and explain what each stage is for.

| Stage | F4 (s) | Now (s) |
|---|---:|---:|
| attended | 3,458 | 1,655 |
| g2 | 77 | 74 |
| qa-browser and qa-interaction (now at the same time) | 410 | 203 |
| resume | 1,263 | 335 |
| recipe-probe, recipe | 75 | 14 |
| production-spec | 521 | 259 |
| replica-spec | 358 | 174 |
| the ceremony on the replica | 3,318 | 674 |

The whole rehearsal, first stage to the end of the replica ceremony, took **67.8 minutes** of driver time (waiting for the merge is left out, and so is the restart that a missing dependency caused). A full release runs the real lane beside the replica lane and then adds `commit` and `post-commit-verify`. Those two were not run on the live roots with this code: E 8 to 10 minutes, from the same steps on the replica, so E about 77 minutes in total. The `archive` stage, added after the rehearsal, took 3 minutes on that release's own data (17,873 inputs and 2,495 saved calculations, 1.8 GB stored), so plan on E 80 minutes. Replace the estimates with the next release's own numbers.

What changed: a verification runs in full once per set of inputs and is re-hashed after that (`docs/release-driver.md`, "One full pass per check"). The financial-outcome check ran 19 times in F4; the rehearsal ran it three times in full (production spec, replica spec, replica preflight) and reused it six times. `post-commit-verify` always runs in full. The diagnostic `preflight`, `plan`, `dry-run` and findings stages are not part of a release.

A change that only touches panel text still takes the full path. Accepting the finished analytics and report under a new code version would save E 25 minutes, because the panel, both specs, the lanes and the commit must run anyway. It is not built: it would let a release mix code versions.

## The older runs

Two real runs are measured. **A5** (cold: its own empty fit cache) was a full release at cutoff 2026-11-06. **D34** was the full release at cutoff 2026-11-19, the run that followed a provisional refresh at the same cutoff. Machine: 32 threads, other sessions running at the same time, so times are as-run, not best case. Seconds are the driver's own stage walls (`release-driver-timing.log`, written by the #882 counters) unless marked E (estimate).

## 1. The two tiers

The hours in this table are the November runs. For planning use section 0: E about 80 minutes for a full release.

| Tier | What it is | Stages it includes | Writes to real roots? | D34 wall (pure compute) |
|---|---|---|---|---|
| **Provisional decision refresh** | The same frozen code on newer data; produces a stamped, never-publishable root so the owner can look at current numbers. See `docs/decision-refresh-runbook.md`. | staging to ledger, prep chain, attended run, QA, resume, production-spec, then the **replica-only** ceremony | No | about 4.4 h (staging 0.3 h, attended + QA + resume 2.2 h, recipe to production-spec 0.4 h, replica copy plus the replica-only ceremony 1.5 h; the ceremony figure, 4,708 s, is from the provisional run, not D34) |
| **Full release** | Same as above, then the real lanes and the commit. | the above, plus attest, preflight, plan, dry-run, findings, release note, the replica lane, the real lane, **commit**, post-commit verify, evidence pack | Yes (generations, pointers, attestation) | about 7.0 h compute; D34 elapsed 10.7 h because decisions and one refusal were waited for |

A full release does not repeat the provisional ceremony: it replaces the replica-only ceremony stage by the replica lane plus the real lane. Plan on the full release of section 0 when a commit is the goal.

## 2. What each stage is for, and what it cost (D34)

| Stage (driver id) | What it is for | Seconds |
|---|---|---:|
| cycle-seeds, cycle-resolve, provenance-spec, provenance | pin the cycle's inputs and the code identity, resolve the provider generations | 12 |
| ledger-spec, ledger | build the provider ledger from the captured sources | 166 |
| implementation-reconciliation, implementation-return-attribution | reconcile the implementation sleeves against provider data | 70 |
| baseline-spec, baseline, attribution-spec | independent expected baseline and the attribution spec | 31 |
| selected-build, selected-inputs, pre-chain | choose and verify the exact input files | 141 |
| calendar-seed, calendar-authority | the calendar of observation days the run is allowed to use | 103 |
| prep-spec | the preparation spec the attended run consumes | 132 |
| **attended** | builds ledger, baseline, attribution, analytics (decomposition and lenses), the report and the panel candidate | 4,198 |
| g2 | quality findings on the candidate panel (payload size, validator findings) | 132 |
| qa-browser, qa-interaction, qa-native | browser and interaction checks of the candidate panel | 646 |
| **resume** | publishes the panel after QA | 2,743 |
| recipe-probe, registries, recipe, pipeline-spec, semantic, financial-artifacts, provider-generations | assemble the production recipe and spec inputs | 226 |
| **production-spec** | derives the production spec and replays the financial outcomes (the model fits happen here) | 903 |
| attest | records which merged code identity runs (create-only) | 1 |
| replica-copy, replica-inventory, replica-spec | a private copy of the workspace to rehearse the commit | 611 |
| preflight | the real quality gate; includes the financial-outcome validation | 500 |
| plan, dry-run | plan the commit and rehearse it on the real roots without moving a pointer | 1,202 |
| findings-panel, findings-targets, release-note | the findings the owner reads | 108 |
| **lane-replica** | the full ceremony on the replica | 5,381 |
| **lane-real** | the same checks and dry-run on the real roots | 1,764 |
| **commit** | installs the generations and moves the pointers | 1,743 |
| **post-commit-verify** | reads everything back from the real roots | 2,766 |
| pack-evidence | copy the run's evidence to a durable folder | 391 |

The sum of recorded stage time is 23,969 s (6.7 h); it counts the successful stage runs only and leaves out the failed first ledger attempt (88 s) and the refused first preflight attempt (500 s). The driver also spends about 37 s between consecutive stages on its own rechecks (45 gaps, 28 min in D34).

## 3. The earlier cold run (A5) for comparison

| Part | Minutes | Note |
|---|---:|---|
| staging and prep chain | about 12 | no model fits |
| attended | 52.5 | of which the report and panel candidate re-verify about 21 min of identical bytes; the decomposition and lens builds about 13 min of model fits |
| QA | 6 | |
| resume | 20 | re-verification |
| production-spec chain | 13.4 | 5,404 model fits; a replica run of the same inputs took 0 fits (it reuses the receipts) |
| lane-real / lane-replica | 22 / 63 | run in parallel in A5, so the wall was the longer one |
| commit | 18.2 | |

D34's attended step is slower than A5's (70 min against 52.5) and its resume far slower (46 min against 20). The two runs were not instrumented the same way, so the difference is not separated; section 5 lists the known candidates (repeated verification passes, a shared machine). D34's release ceremony is also serial: the replica lane and the real lane ran one after the other, where A5 ran them in parallel.

## 4. What a cycle one trading day later reuses and what it rebuilds

Reused as is (verify the hash, never assume): the frozen code and its environment if no code changed, the fit cache and its base (restored from the newest release archive; content-addressed, so rows whose training window did not change hit), the input bundles that do not depend on the cutoff, the declarations and policies, the helper scripts.

Rebuilt every time: the ledger, baseline, attribution and selected inputs (they are bound to the cutoff), the calendar authority (a first attempt that stops at the calendar gap by design, then the authority stage), the attended output and its panel, the QA, the production spec, the replica workspace, both lanes, the commit, the verify and the pack. A rerecord (`release_driver rerecord`) re-binds only stages produced under the same configuration, so it does not apply to a new cutoff and does not apply after a code change either.

Realistic wall clock for one more day, once its inputs are captured and pinned: **E about 80 minutes** for a full release (section 0). Two things are not in that figure:

- The rehearsal it comes from used the same cutoff as the release before it. A new day also calculates the windows that contain it; that extra time is not measured yet.
- Capturing the sources, deriving the audit inputs, and any wait for a decision.

Until 2026-12-27 this section said 8 to 9 hours. That was right for the November runs and is wrong now.

## 5. Known slow spots

The five slow spots of the November runs, and where each stands after the 2026-12-27 rehearsal:

| Slow spot in November | Cost then | Now |
|---|---|---|
| Any edit to the decomposition producer or `uv.lock` made every cached fit miss | a full refit (5,440 fits in D34's production-spec) | the key covers only the fit code and the numeric stack (PR 1065). `production-spec` still replays 5,440 fits as an independent check, in 259 s |
| `resume` read every finished stage again, three times, before writing anything | about 21 of 46 minutes (D34) | 335 s for the whole stage (PR 1068 and the receipts of section 0) |
| The report and the panel were verified again after the stage before had proved them | about 21 minutes (A5) | verified once per set of inputs, then re-hashed (section 0) |
| `preflight` checked the provider generations only after 500 s of financial validation | 500 s before a refusal | the provider check runs first (PR 1068) |
| The replica lane and `post-commit-verify` | 5,381 s and 2,766 s (D34) | 674 s for the replica-only ceremony; `post-commit-verify` always runs in full and is not timed yet with this code |

What is left is mostly real work: `attended` (1,655 s), the replica ceremony (674 s), `resume` (335 s) and `production-spec` (259 s).

## 6. Keep the timing evidence

The per-stage timing files and the per-child counters of a run live in the run's output tree and are the only record of where its minutes went. Keep them in the retained evidence when the run's scratch is cleaned up; a cleanup that removes them makes the next "where did the time go" question unanswerable.
