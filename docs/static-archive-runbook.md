# Static archive runbook: one review zip of the current control panel

A manual, on-request procedure. It is **not** a stage of the period refresh, the decision refresh or the release
driver, and nothing in a release binds to it: it reads published generations, writes one zip outside the repository,
and changes no pin, pointer or generation. Run it when the owner asks for a self-contained copy of the current panel,
its data, its raw provider ledger and the strategy design documents, to review offline.

The build is `tools/build_static_archive.py`. This page is the procedure around it. If the panel payload layout
changes, change the tool and this page in the same pull request.

## 0. Rules

- **Output goes to the owner's retained output folder (OneDrive, `static/`), never into the repository and never
  into a scratch root that outlives the session.** Real portfolio data and the raw provider ledger: do not post it
  publicly, commit it, or send it to a QC model family without checking the owner rulings (rendered panel and raw
  ledger are handled differently; Portfolio123 web-route content is private-panel only).
- **Ledger is included by default** (owner ruling 2026-12-04). `--no-ledger` omits it; use that only when asked.
- **No hand-written build scripts.** An improvised PowerShell or Python build is not repeatable and cannot be
  reviewed. If the tool cannot do something, fix the tool.
- Nothing is staged. Entries are streamed from their sources into the zip; no temp copy, no extracted tree. Do not
  leave files in `%TEMP%` or a scratch root.

## 1. Inputs and what the tool resolves for you

| Input | Source | Resolved by |
|---|---|---|
| Panel generation | `dataPortfolio/control-panel/CURRENT.json` (state `PUBLISHED`) | the tool; `--panel-generation ID` to name another |
| Report generation | `report_generation_id` in the panel's `candidate.json` | the tool |
| Provider ledger | `dataPortfolio/provider-ledger/CURRENT.json` | the tool |
| Baseline (strategy version catalog) | `dataPortfolio/baseline/CURRENT.json` | the tool |
| Owner view, panel findings | `dataPortfolio/control-panel/validation/<panel id>/` | the tool |
| Design documents | the design-intake bundle admitted at R1 (issue #475): `evidence/releases/2026-10-19-r1/design-intake-admitted-sources.zip` and `audit/coding/2026-10-16_claude_475-design-intake/design-source-manifest*` | defaults; `--design-bundle` and `--design-manifest-dir` override |
| Data date | the cycle's `evaluated_on` (the date the data was generated) | **you pass `--data-date`** |

The design bundle is reused until the owner supplies a newer one. The README states which bundle it is, so a
reader is never told the design documents were refreshed when they were not. Do not refresh the bundle as part of
this procedure.

## 2. Preconditions

1. The release you are archiving is committed and the panel is the one `CURRENT.json` points to. Confirm the
   panel generation id and cutoff with the owner if more than one release is in flight.
2. The OneDrive data root is synced and readable (every source above exists). The tool refuses with a named missing
   path otherwise.
3. Know the release id, code commit and code tree if the README should quote them (`--release-id`, `--code-commit`,
   `--code-tree`); they are in the release evidence, not recomputed here.
4. Decide whether the README needs owner-reviewed notes (a known discrepancy, a caveat the validator does not
   state). Write them to a markdown file and pass `--notes-file`; the tool appends it verbatim.

## 3. Build

```bash
python tools/build_static_archive.py build --data-root <data root> --out-dir <data root>/static \
    --data-date YYYY-MM-DD --release-id <id> --code-commit <sha> --code-tree <sha> [--notes-file notes.md]
```

The file is named `qe_cp_<first 8 of the panel generation id>_<data date YYYYMMDD>_cutoff-<cutoff YYYYMMDD>.zip`.
The date is when the data was generated, not when the panel was built or the archive was made.

What the tool does, in order, and refuses on:

1. Resolves every source from the pointers above.
2. **Hash gate before writing:** each panel payload (`index.html`, `app.js`, `styles.css`, `analytics.css`,
   `data/dashboard_data.js`, `data/dashboard_data.json`, `data/freshness-health.json`) must match the sha256 in the
   panel's own `candidate.json`, and the report data must match the embedded-artifact hash there. A mismatch
   refuses; nothing is written.
3. Streams entries into `<name>.zip.part`, hashing as it writes, `README.md` first, `SHA256SUMS.txt` last.
4. **Read-back:** reopens the finished part file and checks every entry against `SHA256SUMS.txt`, and that no entry
   is extra or missing. Only then is it renamed to the final name. It refuses to overwrite an existing file.

## 4. What is in the zip, and what is not

In: the runnable panel (`panel/`), the same data as plain JSON (`data/`, including the full dashboard payload, the
report, the freshness assessment, the strategy version catalog and, by default, the raw provider ledger),
`manifests/` (candidate, panel generation, report generation and verifications, input declarations),
`qa/` (three result JSON files), `review/` (validator owner view and raw findings), and `strategy-design/` (the
design-intake manifest and the admitted source documents).

Out, on purpose: QA screenshots and PDF (listed by hash in the panel generation manifest), the per-lens
decomposition inputs (about 2 GB of build inputs, referenced by hash) and the per-provider raw captures behind the
ledger. If the owner wants any of these, add it to the tool as a named option; do not patch the zip by hand.

The plain JSON exists because the panel stores its report and dashboard data as gzip+base64 for the browser; a
reviewer cannot read those, and an archive that ships only the compressed form is "damaged" to anyone opening it
as text.

## 5. After the build

1. Re-run the read-back yourself on the final file:

```bash
python tools/build_static_archive.py verify --zip <data root>/static/<name>.zip
```

2. Open `panel/index.html` once (direct file, or `python -m http.server` in `panel/` if `file://` is blocked) and
   check the top bar shows the cutoff date. Stop any server you started.
3. Report to the owner: the path, size, SHA-256 of the zip, what is included, and the known gaps from
   `review/owner-view.md` (the README points to it). Say what was not verified.
4. Append a line to the control log: date, panel generation id, zip name and SHA-256.
5. Leave nothing behind: no `.part` file, no scratch output, no running server.

## 6. Failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `refused: missing source: ...` | a pointer's generation was cleaned up, or OneDrive has not synced it | restore from the release evidence or wait for sync; never substitute a different generation silently |
| `refused: panel <file>: sha256 ... != recorded ...` | the panel generation was modified after it was built | stop; this is a data integrity finding, report it, do not build |
| `refusing to overwrite` | the archive for this panel, data date and cutoff already exists | the owner decides: keep, or delete it and rebuild |
| `entries differ from SHA256SUMS` or `read-back mismatch` | a write or a sync fault | delete the `.part` file and rebuild once; if it repeats, report it |
| zip opens but the panel is blank | `file://` blocked, or the gzip+base64 payload was extracted as text | use a static server; the plain JSON is the readable copy |
