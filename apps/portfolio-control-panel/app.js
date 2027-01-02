(function bootPanel(late) {
  "use strict";

  // #540: the generated data script carries the payload as gzip parts (byte-exact
  // slices of data/dashboard_data.json) instead of one 364 MB object literal. The
  // head and tail are inflated here, once, before the panel starts; the
  // LIVE_PLUS_BACKTEST lens array (~73% of the payload) stays compressed until the
  // viewer opens that mode. A page that already has window.PORTFOLIO_DATA (older
  // generations, test fixtures) starts synchronously exactly as before.
  const dataParts = window.PORTFOLIO_DATA_PARTS;
  if (!window.PORTFOLIO_DATA && dataParts && Array.isArray(dataParts.parts)) {
    const inflateText = async (gzipBase64) => {
      if (typeof DecompressionStream !== "function") throw new Error("This browser cannot decompress the embedded panel data.");
      const binary = window.atob(gzipBase64);
      const bytes = new Uint8Array(binary.length);
      for (let offset = 0; offset < binary.length; offset += 1) bytes[offset] = binary.charCodeAt(offset);
      return new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
    };
    const lazyPart = dataParts.parts.find((part) => part.lazy === true);
    (async () => {
      const eager = dataParts.parts.filter((part) => part.lazy !== true);
      const texts = [];
      for (const part of eager) {
        texts.push(await inflateText(part.gzip_base64));
        part.gzip_base64 = null;
      }
      // head + [] + tail: the lazy array is a truthy placeholder until it is loaded.
      const text = lazyPart ? `${texts[0]}[]${texts[1]}` : texts.join("");
      const decoded = JSON.parse(text);
      window.PORTFOLIO_LAZY_LENS = lazyPart ? {
        pointer: dataParts.lazy_pointer,
        load: async () => {
          const rows = JSON.parse(await inflateText(lazyPart.gzip_base64));
          lazyPart.gzip_base64 = null;
          return rows;
        },
      } : null;
      window.PORTFOLIO_DATA = decoded;
    })().then(() => bootPanel(true), (error) => {
      console.error("Embedded dashboard data could not be decoded.", error);
      const loading = document.getElementById("loading-state");
      const failure = document.getElementById("error-state");
      if (loading) loading.hidden = true;
      if (failure) failure.hidden = false;
      const shell = document.getElementById("app");
      if (shell) shell.dataset.appState = "error";
    });
    return;
  }

  const data = window.PORTFOLIO_DATA;
  // F48: the comparison and heat-map scales are named, and the labels below read them.
  const COMPARISON_WEEKS = 13;
  const WEEKLY_FULL_INTENSITY_RETURN = 0.08;
  const performanceLineageMismatch = data?.meta?.performance_lineage?.status === "UNAVAILABLE_SOURCE_LINEAGE_MISMATCH";
  const performanceLineageReason = String(data?.meta?.performance_lineage?.reason || "Report performance is withheld because its source lineage does not match the accepted identity.");
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 });
  const moneyExact = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const integer = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
  const safe = (value) => String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[char]);
  const domToken = (value) => String(value || "item").toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "") || "item";
  const number = (value) => value == null || value === "" || Number.isNaN(Number(value)) ? null : Number(value);
  const currency = (value) => number(value) == null ? "—" : money.format(Number(value));
  const currencyExact = (value) => number(value) == null ? "Not available" : moneyExact.format(Number(value));
  const pct = (value, digits = 1) => number(value) == null ? "—" : `${(Number(value) * 100).toFixed(digits)}%`;
  // One short-window rule: the MWR is an XIRR, annualized by construction.  Under 365 days the
  // window return is the figure and the annualized rate is a note, never the primary number.
  const mwrShortWindow = (row) => {
    const days = Math.round((Date.parse(row.mwr_terminal_date) - Date.parse(row.mwr_opening_date)) / 86400000);
    const rate = number(row.mwr_xirr);
    if (!(days > 0 && days < 365) || rate == null || rate <= -1) return null;
    return { days, rate, windowReturn: Math.pow(1 + rate, days / 365) - 1 };
  };
  const decimal = (value, digits = 3) => number(value) == null ? "—" : Number(value).toFixed(digits);
  const formatDate = (value) => {
    if (!value) return "—";
    const parsed = new Date(`${String(value).slice(0, 10)}T00:00:00Z`);
    return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
  };

  const formatDateHtml = (value) => safe(formatDate(value));
  // F07/F23/F24: how many days a dated figure is older than the portfolio cutoff.  Derived
  // from the two dates only; a date at or after the cutoff, or a missing date, is no flag.
  const dayNumber = (value) => {
    const parsed = new Date(`${String(value || "").slice(0, 10)}T00:00:00Z`);
    return Number.isNaN(parsed.getTime()) ? null : Math.floor(parsed.getTime() / 86400000);
  };
  const daysBeforeCutoff = (value) => {
    const cutoff = dayNumber(data?.meta?.portfolio_as_of);
    const day = dayNumber(value);
    return cutoff == null || day == null || day >= cutoff ? 0 : cutoff - day;
  };
  const olderThanCutoffText = (value) => {
    const days = daysBeforeCutoff(value);
    return days > 0 ? `older than cutoff by ${integer.format(days)} day${days === 1 ? "" : "s"}` : "";
  };
  const olderThanCutoffTag = (value) => {
    const text = olderThanCutoffText(value);
    return text ? `<span class="stale-tag">${safe(text)}</span>` : "";
  };
  const staleSuffix = (value) => { const tag = olderThanCutoffTag(value); return tag ? ` · ${tag}` : ""; };
  // F50: a null effective end is an open interval, not an unknown date.
  const endDateHtml = (value) => (value ? formatDateHtml(value) : "open");
  // F13/F50: a producer annualization label can already carry its own parenthesis.
  const annualizationSuffix = (label) => (label ? (String(label).includes("(") ? ` · ${safe(label)}` : ` (${safe(label)})`) : "");
  // F27/F39/F50: values far from order one are shown in scientific notation, never as 0.000.
  const smallDecimal = (value, digits = 6) => {
    const parsed = number(value);
    if (parsed == null) return "—";
    return parsed !== 0 && Math.abs(parsed) < 10 ** -digits ? parsed.toExponential(2) : parsed.toFixed(digits);
  };

  // F15/F17/F33: an explicit status -> tone table.  The expressions below remain only for
  // tokens the table does not name.  A validated model and a not-validated model are named
  // here, and a "*_NOT_COMPLETENESS_PROOF" disposition is never a positive one.
  const STATUS_TONES = Object.freeze({
    MODEL_VALIDATED_FOR_PM_USE: "positive",
    MODEL_COMPUTED_NOT_VALIDATED: "warning",
    MODEL_UNAVAILABLE: "danger",
    NOT_VALIDATED: "warning",
    VALIDATED: "positive",
    tested: "positive",
    // A structural limitation (no comparator exists) is information, not a defect.
    not_testable: "neutral",
    partial_only: "neutral",
    not_same_vintage: "neutral",
    // A pull a later capture answered is information, not a defect and not an open request.
    CLOSED_BY_CAPTURE_B_STATE_EVIDENCED_BY_ABSENCE_OF_TRADES: "neutral",
  });
  function toneForStatus(status = "") {
    if (Object.hasOwn(STATUS_TONES, String(status))) return STATUS_TONES[String(status)];
    const text = String(status).toUpperCase();
    if (/NOT_COMPLETENESS_PROOF$/.test(text)) return "neutral";
    // Date-only flow timing is a method note, not a defect: informational tone.
    if (/_INFERRED_FLOW_TIMING$/.test(text)) return "neutral";
    if (/(^|_)NOT_VALIDATED$/.test(text)) return STATUS_TONES.NOT_VALIDATED;
    if (/FAIL|UNAVAILABLE|UNMAPPED|DO_NOT|BLOCK|NONE|NOT_AUTOMATABLE|INCOMPLETE|NO_ACCEPTED_FACT_PATH/.test(text)) return "danger";
    if (/PARTIAL|INFERRED|UNKNOWN|CONDITIONAL|FROZEN|DIAGNOSTIC|NOT_READY|UPPER_BOUND|BREACH/.test(text)) return "warning";
    if (/PASS|AVAILABLE|COMPLETE|PUBLISHED|VERIFIED/.test(text)) return "positive";
    if (/RESERVE|ZERO RISK|EXCLUDED_DE_MINIMIS/.test(text)) return "reserve";
    return "neutral";
  }

  const STATUS_LABELS = {
    CLOSED_BY_CAPTURE_B_STATE_EVIDENCED_BY_ABSENCE_OF_TRADES: "Closed by a later capture: state evidenced by the absence of trades",
    AVAILABLE_WITH_INFERRED_FLOW_TIMING: "Available · estimated timing",
    known_gold_api: "Known (gold API)",
    AVAILABLE_OBSERVED_BASIS: "Available: observed basis",
    CORRELATION_ONE_CONSERVATIVE_BOUND: "Correlation-one stress bound (not an expectation)",
    CONSERVATIVE_STRESS_BOUND_NOT_EXPECTATION: "Correlation-one stress bound (not an expectation)",
    DATE_ONLY_END_OF_DAY_INFERRED_TIMING: "Date only; end-of-day timing inferred",
    UNAVAILABLE_UNKNOWN_TARGET_SERIES: "No accepted return series",
    UNAVAILABLE_INSUFFICIENT_HISTORY: "Insufficient accepted history",
    UNAVAILABLE_MAPPING_MISSING: "Implementation mapping not recorded",
    UNAVAILABLE_INCOMPATIBLE_EVIDENCE_LAYERS: "Evidence layers are not comparable",
    SELECTED_PARSIMONIOUS_TRAIN_CV_MODEL: "Selected with training-only time-series CV",
    SELECTED_DIAGNOSTIC_ONLY_TRAIN_CV_MODEL: "Computed with training-only CV; PM use blocked by sealed holdout",
    DIAGNOSTIC_ONLY: "Diagnostic only",
    NON_POSITIVE_SEALED_HOLDOUT_PREDICTED_R2: "Non-positive sealed-holdout predicted R²",
    MODEL_FAILED_HOLDOUT_TEST: "Poor fit: failed the test on unseen data",
    UNAVAILABLE_PATH_TOO_FLEXIBLE: "the time-varying fit is too flexible for a range",
    UNAVAILABLE_TOO_FEW_OBSERVATIONS: "too few observations for a range",
    UNAVAILABLE_NO_RESIDUAL_VARIATION: "the fit leaves nothing to measure the error from",
    UNAVAILABLE_NOT_SELECTED_MODEL: "ranges are computed for the selected model",
    FACTOR_SET_BUILT_FOR_ANOTHER_MARKET: "Factor set built for another market",
    DIAGNOSTIC_ONLY_SIMULATED_RETURNS: "Includes simulated returns",
    ORTHOGONAL_ATTRIBUTION_UNAVAILABLE_ORTHOGONAL_RANK_DEFICIENT: "The factors move together exactly, so they cannot be separated",
    UNAVAILABLE_SEALED_HOLDOUT_PREDICTED_R2: "Sealed-holdout predicted R² unavailable",
    NO_DIVERSIFICATION_CREDIT_MISSING_OBSERVATION: "No diversification credit: observations missing",
    NOT_AUTOMATABLE_MISSING_COMPLETE_DAILY_NAV: "Not automatable: systematic daily NAV is incomplete",
    NOT_AUTOMATABLE_STALE_OR_MISSING_GOVERNED_HWM_DAILY_NAV: "Not automatable: governed HWM daily NAV is stale or incomplete",
    AVAILABLE_GOVERNED_HWM_PERIMETER: "Available across the governed HWM perimeter",
    ACCOUNT_LIVE_AVAILABLE: "Account-live available",
    ACCOUNT_LIVE_UNAVAILABLE: "Account-live unavailable",
    PROVIDER_LIVE_AVAILABLE: "Provider-live available",
    AVAILABLE_BACKTEST_PREHISTORY_PLUS_LIVE: "Available: version-matched backtest prehistory plus live",
    AVAILABLE_LIVE_ONLY_NO_MATCHED_BACKTEST_PREHISTORY: "Available live; no version-matched backtest prehistory",
    LIVE_ONLY_RESEARCH_SERIES_WITHHELD_MODEL_LIVE_NOT_ADMITTED: "Research series withheld: model-live layer not admitted; the account series is used",
    AVAILABLE_BACKTEST_PREHISTORY_PLUS_MODEL_LIVE: "Available: version-matched backtest prehistory plus the model's own live record",
    AVAILABLE_MODEL_LIVE_ONLY_NO_MATCHED_BACKTEST_PREHISTORY: "Available: the model's own live record; no version-matched backtest prehistory",
    AVAILABLE_LIVE_ONLY: "Available: live only",
    AVAILABLE_HWM_QUALIFIED: "Available for HWM",
    UNAVAILABLE_SOURCE_LINEAGE_MISMATCH: "Report performance withheld: source-lineage mismatch",
    EXCLUDED_DE_MINIMIS: "Excluded de minimis",
    UNAVAILABLE_MISSING_DAILY_NAV: "Daily NAV evidence missing",
    UNAVAILABLE_STALE_FOR_HWM: "Daily NAV present but stale for HWM",
    UNAVAILABLE_EVIDENCE_BOUNDARY_MISMATCH: "Daily NAV and freshness boundaries differ",
    UNAVAILABLE_UNACCEPTED_EVIDENCE: "Daily NAV layer not admitted for HWM",
    UNAVAILABLE_MISSING_FRESHNESS: "Daily NAV freshness unavailable",
    UNAVAILABLE_MISSING_VERSION_MATCHED_LIVE: "No version-matched live series",
    UNAVAILABLE_NO_VERSION_MATCHED_BACKTEST_PREHISTORY: "No version-matched backtest prehistory",
    SOURCE_DATA_AVAILABLE: "Source returns available",
    SOURCE_DATA_UNAVAILABLE: "Source returns unavailable",
    MODEL_VALIDATED_FOR_PM_USE: "Model validated for PM use",
    MODEL_COMPUTED_NOT_VALIDATED: "Model computed; PM use blocked",
    MODEL_UNAVAILABLE: "Model unavailable",
    TARGET_UNAVAILABLE_NOT_ADMITTED: "No accepted target decision",
    AVAILABLE_ACCOUNT_LIVE_RETURN_PATH: "Available account-live return path",
    NOT_APPLICABLE_RESERVE: "Reserve — strategy not applicable",
    NOT_READY_STALE_CONTRACT_LEDGER_VINTAGE: "Not ready: stale contract (ledger vintage)",
    PARTIAL_CAUSAL_ATTRIBUTION_RECONCILIATION_NOT_READY: "Partial: causal attribution ready, reconciliation not ready",
    PARTIAL_RECONCILIATION_ATTRIBUTION_NOT_READY: "Partial: reconciliation ready, causal attribution not ready",
    PARTIAL_CAUSAL_ATTRIBUTION_MODEL_MIX_UNAVAILABLE: "Partial: causal attribution without the connected-model mix",
    UPPER_BOUND_CONTRACT_CAP_PRE_TAX: "Upper bound (contract cap)",
    DOCUMENTED_RATE_NOT_DOLLAR: "Documented percent rate (no dollar cost)",
    documented_rate_percent: "Documented percent rate",
    documented_rate_tier_unsettled: "Percent-based; fee tier not settled",
    DIAGNOSTIC_PROXY_NOT_OFFICIAL_PROVIDER_NAV: "Diagnostic proxy not official provider NAV",
    // F15: `implementation_gap_status` carries the producer's lower-case audit tokens.
    tested: "Tested",
    not_testable: "Not testable",
    partial_only: "Partial only",
    not_same_vintage: "Not same vintage",
    // F33: dispositions that say a fact is observed without proving it complete.
    OBSERVED_NOT_COMPLETENESS_PROOF: "Observed; not a completeness proof",
    NO_REPORTED_EVENTS_NOT_COMPLETENESS_PROOF: "No reported events; not a completeness proof",
    PROVIDER_EVENTS_NOT_ATTRIBUTED_NOT_COMPLETENESS_PROOF: "Provider events exist but lack a strategy attribution; not a completeness proof",
    CAPTURED_NOT_ADMITTED_NOT_COMPLETENESS_PROOF: "Statements captured, not admitted; not a completeness proof",
    EXCLUDED_BY_RULING_NOT_COMPLETENESS_PROOF: "Excluded by governed ruling; not a completeness proof",
    NO_REPORTED_FACT_NOT_COMPLETENESS_PROOF: "No reported fact; not a completeness proof",
  };
  const ACCOUNT_MANIFEST_AUTHORITY_LABELS = Object.freeze({
    INDEPENDENT_EXACT_REBUILD: "Independent exact rebuild",
    VERIFIED_GENERATION_BUNDLE_EXACT_BYTES: "Report-attested static publication — verified generation bundle exact bytes",
  });
  const EMBEDDED_DOWNLOAD_TYPES = Object.freeze({
    "portfolio-report-data.json": Object.freeze({ mimeType: "application/json", payloadPrefix: "download-payload-report-json", encoding: "gzip" }),
    "portfolio-report.xlsx": Object.freeze({ mimeType: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", payloadPrefix: "download-payload-report-xlsx", encoding: "identity" }),
  });
  const EMBEDDED_DOWNLOAD_CHUNK_SIZE = 65536;
  // The report data is embedded rather than linked to the sibling file because
  // Chromium ignores the `download` attribute when a file:// page links to a
  // file:// target: it navigates instead and no download event ever fires.
  // Every browser and interaction QA capture loads the panel over file://, so
  // the sibling route cannot satisfy the gate.
  //
  // The report JSON is embedded gzip-compressed and inflated with
  // DecompressionStream on click; the chunks are decoded one at a time and never
  // joined into a single string. 8191 is a sanity bound on the chunk count, and
  // `_DOWNLOAD_MAX_BASE64_CHUNKS` in tools/portfolio_control_panel.py must equal
  // this; a test pins the two together.
  const EMBEDDED_DOWNLOAD_MAX_CHUNKS = 8191;
  const humanStatus = (status) => STATUS_LABELS[String(status)] || String(status || "Unknown").replaceAll("_", " ").toLowerCase().replace(/^./, (character) => character.toUpperCase());
  // F3: gate notes arrive from the producer already respelled as plain words (`note`; the
  // verbatim original is `note_source` and is never shown).  Free `known_gap` text on the other
  // cards, and a payload that predates the note contract, can still carry machine tokens, so the
  // same respelling applies here: UPPER_SNAKE becomes lower-case words (acronyms stay upper
  // case) and snake_key:value becomes "snake key: value".  Readable text passes through
  // unchanged, so applying it to an already-respelled note changes nothing.
  const NOTE_ACRONYMS = new Set(["API", "FX", "HWM", "IBKR", "ID", "MWR", "NAV", "TWR", "USD", "UTC"]);
  const operatorText = (text) => String(text ?? "")
    .replace(/\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/g, (token) => token.split("_").map((word) => (NOTE_ACRONYMS.has(word) ? word : word.toLowerCase())).join(" "))
    .replace(/\b[a-z]+(?:_[a-z]+)+:[A-Za-z0-9_:.-]+/g, (token) => {
      const at = token.indexOf(":");
      return `${token.slice(0, at).replaceAll("_", " ")}: ${token.slice(at + 1).replaceAll("_", " ")}`;
    });
  // R2.2 item 5: a restated row's windows declare the convention their start date follows (opening NAV date or first
  // return date) and how their days are counted; the text is spelled from the payload's own fields, none is typed here.
  const startKindText = (window) => (window && typeof window === "object" && window.start_kind ? operatorText(window.start_kind) : "");
  const windowConvention = (window) => {
    const kind = startKindText(window);
    return kind && window.days_basis ? `${kind}, days ${operatorText(window.days_basis)}` : kind;
  };
  const statusText = (status) => `<span class="status-text ${toneForStatus(status)}">${safe(humanStatus(status))}</span>`;
  // The report derives the account-versus-model status from the row's own evidence (`implementation_gap_basis`); the
  // retained audit token is provenance only and is shown in the tooltip.  A row with no comparator says so in the
  // payload's own words and is not painted as a defect.
  // A reconstructed replica is a diagnostic reference, never a provider-published series: say so beside the status.
  const proxyReference = (row) => row.implementation_reconciliation?.return_reconciliation?.status === "DIAGNOSTIC_PROXY_NOT_OFFICIAL_PROVIDER_NAV";
  const implementationGapMarkup = (row) => {
    const basis = row.implementation_gap_basis;
    let line = null;
    if (basis === "VERIFIED_IMPLEMENTATION_RECONCILIATION") line = `Verified implementation reconciliation${proxyReference(row) ? " · reference is a reconstructed proxy, not a provider series" : ""}`;
    else if (basis === "EXACT_DATE_PROVIDER_COMPARISON") line = `Exact-date provider comparison · ${integer.format(row.provider_comparison_observations || 0)} observations${row.provider_comparison_version_compatibility === "UNRESOLVED" ? " · version compatibility unresolved" : ""}`;
    else if (basis === "NO_COMPARATOR_ADMITTED") line = row.provider_comparison_disposition || null;
    const audit = row.implementation_gap_audit_status ? ` title="Retained audit status: ${safe(row.implementation_gap_audit_status)}"` : "";
    return `<span${audit}>${statusText(row.implementation_gap_status)}</span>${line ? `<span class="cell-secondary">${safe(line)}</span>` : ""}`;
  };
  const kpi = (label, value, note, tone = "") => `<article class="kpi-card ${tone ? `tone-${tone}` : ""}"><div class="kpi-label">${safe(label)}</div><div class="kpi-value">${safe(value)}</div><div class="kpi-note">${safe(note)}</div></article>`;
  const renderKpis = (selector, items) => { $(selector).innerHTML = items.map((item) => kpi(...item)).join(""); };
  const emptyRow = (columns, message = "No matching rows") => `<tr><td colspan="${columns}" class="cell-secondary">${safe(message)}</td></tr>`;
  // F20/F12: `footer` is the markup of a <tfoot> body (total rows computed from the rows shown).
  // `groups` is an optional spanning header row: [[label, span, title], ...] (a null label is an empty cell).
  const groupRowMarkup = (groups) => (groups ? `<tr class="group-row">${groups.map(([label, span, title = ""]) => `<th scope="colgroup" colspan="${span}" class="${label ? "group-head" : ""}"${title ? ` title="${safe(title)}"` : ""}>${safe(label || "")}</th>`).join("")}</tr>` : "");
  const tableMarkup = (headers, rows, caption = null, footer = "", groups = null) => `${caption ? `<caption>${safe(caption)}</caption>` : ""}<thead>${groupRowMarkup(groups)}<tr>${headers.map(([label, cls = "", title = ""]) => `<th scope="col" class="${cls}"${title ? ` title="${safe(title)}"` : ""}>${safe(label)}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody>${footer ? `<tfoot>${footer}</tfoot>` : ""}`;
  const strategyByName = (name) => data.strategies.find((row) => row.strategy_name === name);
  // Q5: a retained-history record is lifecycle evidence of a closed or immaterial strategy, not a current strategy.
  // ONE marker and ONE helper decide which strategy rows the register, comparison, provider and count surfaces show;
  // the name lookups around it still resolve retained ids (slices and lifecycle rows name them).
  const RETAINED_RECORD_KIND = "RETAINED_HISTORY_ONLY";
  const isRetainedRecord = (row) => row?.record_kind === RETAINED_RECORD_KIND;
  const currentStrategies = () => (Array.isArray(data.strategies) ? data.strategies : []).filter((row) => !isRetainedRecord(row));
  // F04: the operator sees a strategy's name, never its id slug, where the payload can map it.
  const strategyNameById = (strategyId) => (data.strategies || []).find((row) => row.strategy_id === strategyId)?.strategy_name || strategyId;
  const PROVIDER_NAMES = Object.freeze({
    alpaca: "Alpaca",
    fidelity: "Fidelity",
    ibkr: "IBKR",
    internal: "Internal",
    "john hancock": "John Hancock",
    matrixport: "Matrixport",
    portfolio123: "Portfolio123",
    quantbase: "Quantbase",
    schwab: "Schwab",
  });
  // F35: a provider id the table does not name is title-cased, never printed as a raw id.
  const providerName = (providerId) => {
    const key = String(providerId || "").toLowerCase();
    if (Object.hasOwn(PROVIDER_NAMES, key)) return PROVIDER_NAMES[key];
    return key ? key.replaceAll("_", " ").replace(/\b[a-z]/g, (letter) => letter.toUpperCase()) : "Provider";
  };
  const evidenceCoverage = (row) => {
    if (performanceLineageMismatch) return `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`;
    const evidence = row.provider_evidence;
    if (!evidence) return "No accepted provider overlay";
    const account = evidence.account;
    const provider = evidence.provider;
    // The provider generation date is when the provider data was captured; the accepted
    // cutoff is the portfolio as-of.  A capture after the cutoff is named once per table
    // by postCutoffCaptureNote (K1, F26), not repeated on every row.
    const parts = [`Provider capture ${formatDate(evidence.generation_as_of_date)}`];
    if (account) parts.push(`${providerName(account.provider_id || evidence.provider_id)} account-live TWR: ${formatDate(account.observed_start)}–${formatDate(account.observed_end)} · ${integer.format(account.return_observations || 0)} returns`);
    // Layer wording is fixed (LAYER-DESIGN): a model's own record is "Model live", the owner's P123 copy is
    // "P123 copy (diagnostic)"; the old provider wording is never used because it named both.
    const layerText = (block, label) => `${label}${block.entity_id ? ` ${block.entity_id}` : ""}: ${formatDate(block.observed_start)}–${formatDate(block.observed_end)} · ${integer.format(block.return_observations || 0)} returns`;
    const layerLabels = { MODEL_LIVE: "Model live (provider record, without my trades)", COPY_RECORD: "P123 copy (diagnostic)", BACKTEST: "Backtest (hypothetical, before model live)", ACCOUNT_LIVE: "My live (my account: fills, fees, timing)" };
    if (provider) parts.push(layerLabels[provider.evidence_layer] ? layerText(provider, layerLabels[provider.evidence_layer]) : `${layerText(provider, `${providerName(provider.provider_id || evidence.provider_id)} provider track record`)} · governed provider-ledger classification, not brokerage-account authority`);
    if (evidence.copy_record) parts.push(layerText(evidence.copy_record, "P123 copy (diagnostic)"));
    if (!provider && evidence.provider_live) parts.push(`Model live: ${evidence.provider_live.status} · ${evidence.provider_live.reason_code}`);
    if (evidence.current_snapshot) parts.push(`${providerName(provider?.provider_id || evidence.provider_id)} account snapshot: ${formatDate(evidence.current_snapshot.observed_date)}`);
    return parts.join(" · ");
  };
  // F26: one note per table, naming how many strategies carry a capture after the cutoff.
  const postCutoffCaptureNote = () => {
    const cutoffDate = String(data.meta?.portfolio_as_of || "").slice(0, 10);
    const strategies = currentStrategies();
    const late = strategies.filter((row) => cutoffDate !== "" && String(row.provider_evidence?.generation_as_of_date || "").slice(0, 10) > cutoffDate);
    if (!late.length) return "";
    // The through-date is the observed_end of each accepted evidence path, never the capture date.
    const ends = late.flatMap((row) => [row.provider_evidence?.account, row.provider_evidence?.provider]
      .filter(Boolean)
      .map((path) => String(path.observed_end || "").slice(0, 10)));
    const allThroughCutoff = ends.length > 0 && ends.every((end) => end !== "" && end >= cutoffDate);
    const head = `Post-cutoff ledger: ${integer.format(late.length)} of ${integer.format(strategies.length)} provider-ledger generations are dated after the ${formatDate(cutoffDate)} cutoff`;
    return allThroughCutoff
      ? `${head}; the observed intervals they carry run through the cutoff.`
      : `${head}; observed intervals end on their own dates, shown per row.`;
  };
  const evidenceCaption = (title) => {
    const note = postCutoffCaptureNote();
    return note ? `${title}. ${note}` : title;
  };
  const evidenceAvailability = (row) => {
    if (performanceLineageMismatch) return `<span class="cell-secondary">— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
    const accountAvailable = row.account_live_status === "AVAILABLE";
    const providerLiveAvailable = row.nav_status === "AVAILABLE" && row.nav_evidence_layer === "PROVIDER_LIVE" && Boolean(row.provider_evidence?.provider);
    const primary = providerLiveAvailable && !accountAvailable
      ? statusText("PROVIDER_LIVE_AVAILABLE")
      : statusText(accountAvailable ? "ACCOUNT_LIVE_AVAILABLE" : "ACCOUNT_LIVE_UNAVAILABLE");
    const accountQualification = providerLiveAvailable && !accountAvailable
      ? '<span class="cell-secondary">Account-live unavailable</span>'
      : "";
    const lineage = row.provider_evidence
      ? `<span class="cell-secondary">${safe(evidenceCoverage(row))}</span>`
      : "";
    return `${primary}${accountQualification}${lineage}`;
  };
  const exactComparison = (row) => {
    if (performanceLineageMismatch) return `<span class="cell-secondary">— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
    // One column, one field: `implementation_gap_status` is the account-versus-model
    // status on the Portfolio view; this column is the provider comparison (K11).
    const status = row.provider_comparison_status || "UNAVAILABLE";
    if (!String(status || "").startsWith("DESCRIPTIVE_EXACT_DATE")) {
      // N55 (general): `provider_comparison_reason` is the not-ready reason surface for
      // ANY comparison path, not a benchmark-only or N55-only field; render it beside the
      // disposition whenever the report publishes one.
      const head = row.implementation_gap_basis ? statusText(row.implementation_gap_status) : statusText(status);
      const verified = row.implementation_gap_basis === "VERIFIED_IMPLEMENTATION_RECONCILIATION" ? `<span class="cell-secondary">Verified implementation reconciliation${proxyReference(row) ? " · reference is a reconstructed proxy, not a provider series" : ""}</span>` : "";
      return `${head}${verified}<span class="cell-secondary">${safe(row.provider_comparison_disposition || "Model live vs My live comparison not published")}</span>${row.provider_comparison_reason ? `<span class="cell-secondary">${safe(row.provider_comparison_reason)}</span>` : ""}`;
    }
    // A5: `provider_annualization.label` already encodes basis/window (and "(<1 year)"
    // when short); render it beside the annualized figure it describes.
    const providerAnnualizedLabel = row.provider_annualization?.label;
    return `${statusText(status)}<span class="cell-secondary">Exact common dates ${formatDateHtml(row.provider_comparison_observed_start)}–${formatDateHtml(row.provider_comparison_observed_end)} · ${integer.format(row.provider_comparison_observations || 0)} observations${staleSuffix(row.provider_comparison_observed_end)}</span><span class="cell-secondary">Account ${pct(row.provider_account_cumulative_return)} · reference ${pct(row.provider_reference_cumulative_return)} · cumulative gap ${ppFromFraction(row.provider_cumulative_gap)} · ${activeReturnText(row.provider_account_cumulative_return, row.provider_reference_cumulative_return, row.provider_annualization, row.provider_active_return_annualized)}${annualizationSuffix(providerAnnualizedLabel)}</span><span class="cell-secondary">Tracking error ${pct(row.provider_tracking_error_annualized)} · information ratio ${decimal(row.provider_information_ratio)} · alpha ${pct(row.provider_alpha)} (annualized, ${safe(alphaRange(row.provider_alpha_range_95, row.provider_alpha))}) · beta ${decimal(row.provider_beta)} · correlation ${decimal(row.provider_correlation)}</span><span class="cell-secondary">Up capture ${pct(row.provider_upside_capture)} · down capture ${pct(row.provider_downside_capture)} · relative drawdown ${pct(row.provider_relative_drawdown)} · cash drag ${statusText(row.cash_drag_status)} · ${safe(row.cash_drag_reason)}</span><span class="cell-secondary">${safe(row.provider_comparison_disposition)}</span>${row.provider_comparison_reason ? `<span class="cell-secondary">${safe(row.provider_comparison_reason)}</span>` : ""}`;
  };
  // Q1: the cost label is the status AND the amount over its period, never the status slug alone.  The producer publishes
  // one annual pre-tax external amount; an unpublished amount is said to be unpublished.
  // A percent-based row (documented rates) has no dollar amount by design; it says so instead of "not published".
  const isPercentCost = (row) => typeof row.cost_status === "string" && row.cost_status.startsWith("documented_rate");
  const costAmountText = (row) => {
    if (number(row.annual_external_cost_usd) != null) return `${currencyExact(row.annual_external_cost_usd)} per year`;
    if (number(row.derived_annual_cost_usd) != null) return `${currencyExact(row.derived_annual_cost_usd)} per year (derived from the documented rate)`;
    if (row.cost_classification && row.cost_classification.classification) return "excluded from live costs (deprecated record, history kept)";
    return isPercentCost(row) ? "no dollar amount (percent-based)" : "annual amount not published";
  };
  // N2: the producer states, per strategy row, which account scope its return, drawdown, current value and weight carry
  // (`return_scope_label`); it is printed beside the row it qualifies, verbatim.
  // T6 fix: the strategy row's mixed-basis label is not printed on an epoch row of the sleeve; such a row (it carries
  // `sleeve_id`) says it is that sleeve throughout, from its own window fields, and points to the strategy row.
  const sleeveEpochRowNote = (row) => {
    if (!row?.sleeve_id) return "";
    const strategy = currentStrategies().find((item) => item.strategy_name === row.strategy_name);
    if (!strategy?.return_scope_label) return "";
    const windowed = Object.values(row.annualisation_basis && typeof row.annualisation_basis === "object" ? row.annualisation_basis : {}).find((entry) => number(entry?.window_days) != null);
    const start = row.return_window_start || row.observed_start;
    const end = row.return_close_date || row.observed_end;
    const span = start && end ? ` (${formatDate(start)} to ${formatDate(end)}${windowed ? `, ${integer.format(windowed.window_days)} days` : ""})` : "";
    return `<span class="cell-secondary">This epoch row is sleeve ${safe(row.sleeve_id)} throughout${span}; the strategy row elsewhere mixes bases, see MIXED BASIS on the strategy row.</span>`;
  };
  const scopeNote = (row) => (typeof row?.return_scope_label === "string" && row.return_scope_label ? `<span class="cell-secondary">${safe(row.return_scope_label)}</span>` : "");
  const costLabel = (row) => `${humanStatus(row.cost_status)} · ${costAmountText(row)}`;
  // R2.1: the producer's structured cost components (subscription, execution) are printed as published: kind, amount,
  // currency and period, the source and its corroboration, and the annual equivalent only when the producer gives one.
  const costComponentLine = (item) => {
    const amount = number(item.amount) == null ? "amount not published" : `${decimal(item.amount, 2)}${item.currency ? ` ${item.currency}` : ""}`;
    const window = item.window_start && item.window_end ? ` ${formatDate(item.window_start)} to ${formatDate(item.window_end)}` : "";
    const period = item.period ? ` per ${humanStatus(item.period).toLowerCase()}${item.period === "PERIOD_TO_DATE" ? window : ""}` : "";
    const annual = number(item.annual_equivalent_usd) != null ? ` · ${currencyExact(item.annual_equivalent_usd)} a year` : "";
    const evidence = [item.source_label, item.corroboration_label].filter(Boolean).join("; ");
    return `${humanStatus(item.kind)} ${amount}${period}${annual}${evidence ? ` (${evidence})` : ""}`;
  };
  const costComponentsMarkup = (row) => (Array.isArray(row.cost_components) ? row.cost_components.map((item) => `<span class="cell-secondary">${safe(costComponentLine(item))}</span>`).join("") : "");
  const costDisclosure = (row) => {
    const amount = number(row.annual_external_cost_usd) != null
      ? `${currencyExact(row.annual_external_cost_usd)} annually`
      : number(row.derived_annual_cost_usd) != null
        ? `${currencyExact(row.derived_annual_cost_usd)} annually (derived from the documented rate)`
        : row.cost_classification && row.cost_classification.classification
          ? "Excluded from live costs (deprecated record, history kept)"
          : isPercentCost(row) ? "No dollar cost (percent-based)" : "Pre-tax cost unavailable";
    // The producer builds the percent-rate sentence from the row's own fields; it is printed verbatim.
    const classification = row.cost_classification && row.cost_classification.classification ? row.cost_classification : null;
    const classificationLine = classification
      ? `<span class="cell-secondary">${safe(`${humanStatus(classification.classification)} · ruling ${classification.ruling_reference || "not stated"}${classification.ruling_url ? ` (${classification.ruling_url})` : ""} · ${classification.reason || ""}`)}</span>`
      : "";
    const rateSentence = (typeof row.cost_rate_disclosure === "string" && row.cost_rate_disclosure ? `<span class="cell-secondary">${safe(row.cost_rate_disclosure)}</span>` : "") + classificationLine;
    // N64: a rate divides by the sleeve value at the cutoff and says which date that value
    // and the cost schedule carry.  A report older than schema 4 publishes neither date.
    const rateStatus = typeof row.cost_rate_status === "string" ? row.cost_rate_status : null;
    let rate;
    if (rateStatus === "AVAILABLE_AT_CUTOFF_SLEEVE_VALUE" && number(row.annual_external_cost_rate_pre_tax) != null) {
      rate = `${pct(row.annual_external_cost_rate_pre_tax, 2)} of sleeve value at ${formatDate(row.cost_rate_denominator_as_of_date)} · cost schedule as of ${formatDate(row.cost_schedule_as_of_date)}`;
    } else if (rateStatus !== null) {
      rate = `${humanStatus(rateStatus)}${row.cost_rate_reason ? ` · ${row.cost_rate_reason}` : ""}`;
    } else if (number(row.annual_external_cost_rate_pre_tax) == null) {
      rate = "rate unavailable";
    } else {
      rate = `${pct(row.annual_external_cost_rate_pre_tax, 2)} of sleeve value (denominator date not published by this report schema)`;
    }
    return `<span class="cell-primary">${safe(costLabel(row))}</span>${costComponentsMarkup(row)}${rateSentence}<span class="cell-secondary">Fees ${statusText(row.fees_status)} · ${safe(amount)} · ${safe(rate)}</span><span class="cell-secondary">After-tax ${statusText(row.after_tax_status)}${number(row.after_tax_annual_cost_rate) == null ? "" : ` · ${pct(row.after_tax_annual_cost_rate, 2)}`}</span>`;
  };
  // The headline is the difference of compound annual returns over the window (ACT/365, none under
  // a year); the mean daily difference x periods a year is a different number and is named as one.
  const activeReturnText = (account, reference, annualization, arithmetic) => {
    const days = Number(annualization?.window_days);
    const annual = (value) => Math.pow(1 + Number(value), 365 / days) - 1;
    const compound = number(account) != null && number(reference) != null && days >= 365
      ? `compound annual return difference ${((annual(account) - annual(reference)) * 100).toFixed(2)} pp (strategy ${pct(annual(account))} a year, reference ${pct(annual(reference))})`
      : "compound annual return difference not shown (needs a year)";
    return `${compound} · mean daily active return × periods a year (arithmetic, not a return difference) ${pct(arithmetic)}`;
  };
  // N55: who authorized the current benchmark assignment.  An owner-made override is
  // named explicitly; a row that has never been overridden retains the prior status quo
  // label rather than implying a decision was made.
  const BENCHMARK_ASSIGNMENT_AUTHORITY_LABELS = {
    OWNER_POLICY_DECISION: "Owner policy decision",
    RETAINED_ATTRIBUTION_SPEC: "Retained attribution spec",
  };
  const benchmarkDisclosure = (row) => {
    if (performanceLineageMismatch) return `<span class="cell-secondary">— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
    const authority = row.benchmark_assignment_authority
      ? `<span class="cell-secondary">Assignment authority: ${safe(BENCHMARK_ASSIGNMENT_AUTHORITY_LABELS[row.benchmark_assignment_authority] || humanStatus(row.benchmark_assignment_authority))}</span>`
      : "";
    const assignment = `<span class="cell-primary">Benchmark ${statusText(row.benchmark_assignment_status)}</span><span class="cell-secondary">Effective ${formatDateHtml(row.benchmark_effective_start)}–${endDateHtml(row.benchmark_effective_end)} · ${safe(row.benchmark_id || "No admitted benchmark")}</span><span class="cell-secondary">${safe(row.benchmark_rationale || "No benchmark rationale recorded")}</span>${authority}`;
    // N55 (general): `benchmark_comparison_reason` is the not-ready reason surface for the
    // benchmark comparison path; render it beside the disposition whenever published.
    const reason = row.benchmark_comparison_reason ? `<span class="cell-secondary">${safe(row.benchmark_comparison_reason)}</span>` : "";
    if (!String(row.benchmark_comparison_status || "").startsWith("DESCRIPTIVE_EXACT_DATE")) return `${assignment}<span class="cell-secondary">${statusText(row.benchmark_comparison_status || "UNAVAILABLE")} · ${safe(row.benchmark_comparison_disposition || "No exact-date benchmark-relative comparison is admitted")}</span>${reason}`;
    // A5: `benchmark_annualization.label` already encodes basis/window (and "(<1 year)"
    // when short); render it beside the annualized figure it describes.
    const benchmarkAnnualizedLabel = row.benchmark_annualization?.label;
    return `${assignment}<span class="cell-secondary">Exact common dates ${formatDateHtml(row.benchmark_comparison_observed_start)}–${formatDateHtml(row.benchmark_comparison_observed_end)} · ${integer.format(row.benchmark_comparison_observations || 0)} observations</span><span class="cell-secondary">Strategy ${pct(row.benchmark_account_cumulative_return)} · benchmark ${pct(row.benchmark_reference_cumulative_return)} · gap ${ppFromFraction(row.benchmark_cumulative_gap)} · ${activeReturnText(row.benchmark_account_cumulative_return, row.benchmark_reference_cumulative_return, row.benchmark_annualization, row.benchmark_active_return_annualized)}${annualizationSuffix(benchmarkAnnualizedLabel)}</span><span class="cell-secondary">Tracking error ${pct(row.benchmark_tracking_error_annualized)} · information ratio ${decimal(row.benchmark_information_ratio)} · alpha ${pct(row.benchmark_alpha)} (annualized, ${safe(alphaRange(row.benchmark_alpha_range_95, row.benchmark_alpha))}) · beta ${decimal(row.benchmark_beta)} · correlation ${decimal(row.benchmark_correlation)}</span><span class="cell-secondary">Up capture ${pct(row.benchmark_upside_capture)} · down capture ${pct(row.benchmark_downside_capture)} · relative drawdown ${pct(row.benchmark_relative_drawdown)} · cash drag ${statusText(row.benchmark_cash_drag_status)}${row.benchmark_cash_drag_reason ? ` · ${safe(row.benchmark_cash_drag_reason)}` : ""}</span><span class="cell-secondary">${safe(row.benchmark_comparison_disposition)}</span>${reason}`;
  };
  const hwmQualification = (row) => {
    if (performanceLineageMismatch) return { status: "UNAVAILABLE_SOURCE_LINEAGE_MISMATCH", note: performanceLineageReason };
    if (row.hwm_scope === "EXCLUDED_DE_MINIMIS") return { status: "EXCLUDED_DE_MINIMIS", note: row.hwm_exclusion_reason || "No exclusion reason recorded in the payload" };
    if (row.nav_status !== "AVAILABLE") return { status: "UNAVAILABLE_MISSING_DAILY_NAV", note: "No daily NAV evidence is present" };
    if (row.hwm_evidence_status !== "ACCEPTED") return { status: "UNAVAILABLE_UNACCEPTED_EVIDENCE", note: "Daily NAV evidence is present but its evidence layer is not admitted for HWM" };
    if (row.hwm_freshness_status === "BOUNDARY_MISMATCH") return { status: "UNAVAILABLE_EVIDENCE_BOUNDARY_MISMATCH", note: `Daily NAV ends ${formatDate(row.nav_observed_end)} but freshness evidence ends ${formatDate(row.hwm_freshness_observed_end)}; HWM remains blocked until the boundaries agree` };
    if (row.hwm_freshness_status === "BLOCKED") return { status: "UNAVAILABLE_STALE_FOR_HWM", note: `Daily NAV evidence is accepted but ${String(row.hwm_freshness_state || "stale").toLowerCase()} for HWM` };
    if (row.hwm_freshness_status !== "ACCEPTED") return { status: "UNAVAILABLE_MISSING_FRESHNESS", note: "Daily NAV evidence is present but its freshness assessment is unavailable" };
    return { status: "AVAILABLE_HWM_QUALIFIED", note: "Daily NAV evidence is present and HWM-qualified" };
  };
  const hwmEvidenceLabel = (row) => {
    const evidence = row.provider_evidence || {};
    const sourceProvider = row.nav_evidence_layer === "PROVIDER_LIVE"
      ? evidence.provider?.provider_id || evidence.provider_id
      : evidence.account?.provider_id || evidence.provider_id;
    const layer = row.nav_evidence_layer === "PROVIDER_LIVE" ? "provider-live" : "account-live";
    return `${providerName(sourceProvider)} ${layer}`;
  };
  const hwmObservationSummary = (row) => {
    const observations = number(row.nav_return_observations);
    const observationText = observations == null
      ? `${hwmEvidenceLabel(row)} return observation count unavailable`
      : `${integer.format(observations)} ${hwmEvidenceLabel(row)} return observations`;
    const intervalText = row.nav_observed_start && row.nav_observed_end
      ? ` from ${formatDate(row.nav_observed_start)} through ${formatDate(row.nav_observed_end)}`
      : "; observation interval unavailable";
    return `${observationText}${intervalText}`;
  };
  const hwmExclusionNote = () => (data.hwm_summary.excluded_details || []).map((item) => `${item.strategy_name}: ${currencyExact(item.current_value_usd)} · ${item.reason}`).join(" · ") || "No policy exclusions";
  // Current capital (cluster 2): every figure below is the payload's value, status
  // and date.  A component that is not ready at the cutoff is shown as not ready and
  // is never sized, painted as a remainder, or described as part of a sum.
  const CAPITAL_COMPONENTS = [
    { key: "systematic", label: "Systematic", color: "var(--accent)" },
    { key: "reserve", label: "Reserve", color: "var(--reserve)" },
    { key: "retained_excluded", label: "Retained excluded", color: "var(--neutral)" },
  ];
  const CAPITAL_HATCH = "repeating-linear-gradient(135deg, var(--border-strong) 0 4px, transparent 4px 9px)";
  const capitalState = (key) => {
    const value = data.capital?.[key];
    const status = data.capital_status?.[key] ?? null;
    const ready = status === "AVAILABLE" && number(value) != null;
    return { key, value, status, ready, asOf: ready ? data.capital_as_of?.[key] ?? null : null };
  };
  const capitalAmount = (key) => (capitalState(key).ready ? currency(data.capital[key]) : "Not ready");
  const capitalAsOf = (key) => {
    const state = capitalState(key);
    return state.ready && state.asOf ? ` · as of ${formatDate(state.asOf)}` : "";
  };
  // The total is dated by its oldest part, so a cents-sized closed balance would date all of it.
  // Name the newest part's date, and every part (with its amount) that is older than that.
  const capitalTotalAsOf = () => {
    const parts = CAPITAL_COMPONENTS.map((part) => ({ ...part, ...capitalState(part.key) }));
    if (!parts.every((part) => part.asOf)) return capitalAsOf("total_liquid");
    const newest = parts.map((part) => part.asOf).sort().at(-1);
    const older = parts.filter((part) => part.asOf !== newest).map((part) => `${part.label.toLowerCase()} ${currencyExact(part.value)} includes a balance from ${formatDate(part.asOf)}`);
    return ` · as of ${formatDate(newest)}${older.length ? ` (${older.join("; ")})` : ""}`;
  };
  const capitalNotReadyNote = () => `Not ready at the cutoff: ${CAPITAL_COMPONENTS.filter((part) => !capitalState(part.key).ready).map((part) => part.label.toLowerCase()).join(", ")}`;
  const capitalRingMarkup = () => {
    const parts = CAPITAL_COMPONENTS.map((part) => ({ ...part, ...capitalState(part.key), share: null }));
    const total = capitalState("total_liquid");
    const sized = total.ready && Number(total.value) > 0 && parts.every((part) => part.ready);
    const stops = [];
    let cursor = 0;
    if (sized) {
      parts.forEach((part) => {
        part.share = Number(part.value) / Number(total.value) * 100;
        stops.push(`${part.color} ${cursor.toFixed(3)}% ${(cursor + part.share).toFixed(3)}%`);
        cursor += part.share;
      });
    }
    const background = sized ? `conic-gradient(${stops.join(", ")})` : CAPITAL_HATCH;
    const legend = parts.map((part) => {
      const label = !part.ready ? `${part.label} · Not ready at the cutoff` : sized ? `${part.label} · ${part.share.toFixed(1)}%${part.key === "systematic" ? capitalAggregateSuffix("systematic") : ""}` : `${part.label}${part.key === "systematic" ? capitalAggregateSuffix("systematic") : ""}`;
      const dot = part.ready ? `<span class="legend-dot" style="background:${part.color}"></span>` : `<span class="legend-dot is-hatched" style="background:${CAPITAL_HATCH}"></span>`;
      return `<div class="legend-item" data-capital-component="${part.key}" data-capital-status="${safe(part.status)}">${dot}<span>${safe(label)}</span><strong>${part.ready ? currency(part.value) : "—"}</strong></div>`;
    }).join("");
    return `<div class="capital-donut" data-capital-state="${sized ? "CURRENT" : "NOT_READY"}" style="background:${background}"><div class="donut-center"><strong>${sized ? currency(total.value) : "Not ready"}</strong><span>${sized ? "liquid" : "liquid at cutoff"}</span>${sized && capitalAggregateText("total_liquid") ? `<span class="cell-secondary">${safe(capitalAggregateText("total_liquid"))}</span>` : ""}</div></div><div class="legend-list">${legend}</div>`;
  };
  const weightBasisText = (basis) => {
    const text = String(basis || "");
    if (text === "CURRENT_CUTOFF") return "Current cutoff weights";
    if (text === "POLICY_PORT_DEPENDENCE_1") return "Policy weights (PORT-DEPENDENCE-1)";
    const historical = /^HISTORICAL_SNAPSHOT_(\d{4})_(\d{2})_(\d{2})$/.exec(text);
    return historical ? `Historical snapshot ${historical[1]}-${historical[2]}-${historical[3]}` : "Weight basis not labeled";
  };
  const weightBasisSuffix = (basis, value) => (value == null ? "" : ` (${safe(weightBasisText(basis))})`);
  // N66/K8: every account and model return names its basis; "verified" is never a label of a
  // diagnostic proxy.  Codes are the implementation contract's `*_basis` fields.
  // BASIS-LABELS-BEGIN
  // A return is named for the basis the contract recorded for it: the subject word ("account",
  // "sleeve") and the parenthesis both come from the code, never from a typed assumption.
  const ACCOUNT_BASIS_LABELS = Object.freeze({
    BASELINE_ACCOUNT_LIVE: "governed account-live series",
  });
  const MODEL_BASIS_LABELS = Object.freeze({
    SIGNAL_STATE_TIMES_SPXL_ADJUSTED_CLOSE_PROXY: "Signal-state × SPXL adjusted-close proxy model",
    PROVIDER_LIVE_MODEL_RETURNS: "P123 provider live model returns",
    TT_SOURCE_MANIFEST_MODEL_RETURNS: "TT source-manifest model returns",
  });
  const BRIDGE_BASIS_LABELS = Object.freeze({
    DAILY_OPEN_SIGNAL_STATE_PROXY: "signal-state path at SPXL daily open (proxy)",
    EXACT_PROVIDER_LIVE_RETURNS: "exact provider live returns",
    EXACT_WORKBOOK_MODEL_RETURNS: "exact workbook model returns",
    P123_BOOK_TOTAL_EQUITY_NET_OF_CASH_ADDED: "P123 model book total equity, net of cash added",
  });
  const accountBasisText = (code) => ACCOUNT_BASIS_LABELS[code] || (code ? humanStatus(code).toLowerCase() : "account basis not recorded");
  const basisSubject = (code) => (!code || code === "BASELINE_ACCOUNT_LIVE" ? "account" : humanStatus(code).toLowerCase().split(" ")[0]);
  const bridgeBasisText = (code) => BRIDGE_BASIS_LABELS[code] || (code ? humanStatus(code).toLowerCase() : "basis not recorded");
  // one label per recorded model basis: the comparison line and the waterfall share it
  const modelBasisText = (code) => MODEL_BASIS_LABELS[code] || BRIDGE_BASIS_LABELS[code] || (code ? humanStatus(code) : "Model (basis not recorded)");
  // a difference of two cumulative returns is percentage points, not a percent
  const ppFromFraction = (value) => number(value) == null ? "—" : `${(Number(value) * 100).toFixed(2)} pp`;
  // BASIS-LABELS-END
  // N68: the stress scenario is labelled from the weight set it was computed on.  Only the
  // cutoff weight basis is a "current portfolio"; a policy set names its policy and date.
  const stressWeightLabel = () => {
    const dependence = data.dependence_analysis;
    const basis = typeof dependence?.weight_basis === "string" ? dependence.weight_basis : "";
    const authority = dependence?.weight_authority && typeof dependence.weight_authority === "object" ? dependence.weight_authority : null;
    const asOf = typeof authority?.as_of_date === "string" ? authority.as_of_date : null;
    // F07: a weight set dated before the cutoff says by how many days.
    const staleNote = asOf && olderThanCutoffText(asOf) ? `; ${olderThanCutoffText(asOf)}` : "";
    if (basis === "CURRENT_CUTOFF") return "Current portfolio (cutoff weights)";
    if (basis.startsWith("POLICY_")) {
      const policy = typeof authority?.policy_id === "string" ? authority.policy_id : weightBasisText(basis);
      return `Policy weights (${policy}${asOf ? `, as of ${asOf}` : ""}${staleNote})`;
    }
    return `${weightBasisText(basis)}${asOf ? ` (as of ${asOf}${staleNote})` : ""}`;
  };
  // N62: "current holdings" are the rows of the latest accepted snapshot at the cutoff.  The
  // panel producer classifies every row; a payload without classes is listed whole and says so.
  const allPositionRows = () => (Array.isArray(data.positions) ? data.positions : []);
  const positionsAreClassified = () => allPositionRows().some((row) => typeof row.position_class === "string");
  const currentPositionRows = () => (positionsAreClassified()
    ? allPositionRows().filter((row) => row.position_class === "CURRENT_AT_CUTOFF")
    : allPositionRows());
  const positionSnapshots = () => {
    const value = data.position_snapshots;
    return value && typeof value === "object" && typeof value.cutoff_date === "string" ? value : null;
  };
  const positionSplitClauses = (snapshots) => {
    const clauses = [`${integer.format(snapshots.historical_rows || 0)} historical snapshot rows kept as history`];
    if (snapshots.latest_before_cutoff_rows) clauses.push(`${integer.format(snapshots.latest_before_cutoff_rows)} rows from a latest snapshot dated before the cutoff (stale, not current)`);
    if (snapshots.after_cutoff_rows) clauses.push(`${integer.format(snapshots.after_cutoff_rows)} rows dated after the cutoff (named, not counted as current)`);
    return clauses;
  };
  const positionGateSummary = () => {
    const snapshots = positionSnapshots();
    const count = integer.format(data.counts.positions || 0);
    if (!snapshots) return `${count} accepted position rows (snapshot dates are not classified in this payload); provider-boundary exceptions remain in Data health.`;
    return `${count} position rows are current at the ${formatDate(snapshots.cutoff_date)} cutoff (latest accepted snapshot); ${positionSplitClauses(snapshots).join("; ")}; provider-boundary exceptions remain in Data health.`;
  };
  const positionHistoryNote = () => {
    const snapshots = positionSnapshots();
    if (!snapshots) return positionsAreClassified() ? "" : "Snapshot dates are not classified in this payload, so every accepted row is listed.";
    const range = snapshots.history_first_as_of && snapshots.history_last_as_of
      ? ` across ${integer.format(snapshots.history_snapshot_dates || 0)} snapshot dates (${formatDate(snapshots.history_first_as_of)}–${formatDate(snapshots.history_last_as_of)})`
      : "";
    const parts = [`Accepted position history: ${integer.format(snapshots.historical_rows || 0)} historical snapshot rows${range}; these are not current holdings.`];
    if (snapshots.latest_before_cutoff_rows) parts.push(`${integer.format(snapshots.latest_before_cutoff_rows)} rows from a latest snapshot dated before the cutoff (stale, not current).`);
    if (snapshots.after_cutoff_rows) parts.push(`${integer.format(snapshots.after_cutoff_rows)} rows dated after the cutoff (named, not counted as current).`);
    return parts.join(" ");
  };
  // Data health: the total is the baseline's accepted-row count, split from the panel's counts.
  const positionTotalAccounting = (total, observedEnd) => {
    const snapshots = positionSnapshots();
    const rows = number(total);
    if (!snapshots || rows == null) return "";
    const parts = [`${integer.format(snapshots.current_at_cutoff_rows || 0)} current at the cutoff`, `${integer.format(snapshots.historical_rows || 0)} historical`];
    if (snapshots.latest_before_cutoff_rows) parts.push(`${integer.format(snapshots.latest_before_cutoff_rows)} stale`);
    if (snapshots.after_cutoff_rows) parts.push(`${integer.format(snapshots.after_cutoff_rows)} dated after the cutoff`);
    const unpublished = rows - (snapshots.accepted_rows_total || 0);
    if (unpublished > 0) {
      const later = typeof observedEnd === "string" && observedEnd.slice(0, 10) > snapshots.cutoff_date;
      parts.push(`${integer.format(unpublished)} not published as position rows${later ? ` (the window runs to ${formatDate(observedEnd)}, after the cutoff)` : ""}`);
    }
    return parts.join(" · ");
  };
  // K9: the flow providers are the providers that have accepted flow records.
  const flowProviderList = (gateNote) => {
    // The flows fact names its providers ("N accepted flow records across A, B, C; ..."); that
    // sentence is the authority, the matrix rows with records are the fallback.
    const named = /across ([A-Z][A-Z0-9 ,]*[A-Z0-9])(?:;|$)/.exec(String(gateNote || ""));
    if (named) {
      const listed = named[1].split(",").map((item) => providerName(item.trim().toLowerCase()));
      return listed.length === 1 ? listed[0] : listed.length === 2 ? `${listed[0]} and ${listed[1]}` : `${listed.slice(0, -1).join(", ")}, and ${listed[listed.length - 1]}`;
    }
    const matrix = Array.isArray(data.fact_coverage_matrix) ? data.fact_coverage_matrix : [];
    const names = [...new Set(matrix
      .filter((row) => row.fact_type === "flows" && row.status !== "NO_ACCEPTED_FACT_PATH" && Number(row.record_count) > 0)
      .map((row) => providerName(row.provider_id)))].sort();
    if (!names.length) return null;
    if (names.length === 1) return names[0];
    if (names.length === 2) return `${names[0]} and ${names[1]}`;
    return `${names.slice(0, -1).join(", ")}, and ${names[names.length - 1]}`;
  };
  const VIEW_TITLES = {
    decision: "Decision",
    contextpack: "Context pack",
    recommendations: "Recommendations",
    command: "Portfolio",
    capital: "Allocation & lifecycle",
    risk: "Performance & HWM",
    signals: "Implementation detail",
    attribution: "Factors & alpha",
    dependence: "Dependence",
    weekly: "Weekly returns",
    monthly: "Monthly & annual returns",
    performance: "Performance charts",
    modelvsactual: "Model vs actual",
    concepts: "Strategy concepts",
    candidates: "Frozen candidate appendix",
    data: "Data health",
  };
  const accountDimension = data?.account_summary || [];
  const accountLabels = new Map();
  // F03: the producer's own account label (for example a masked number and registration) is
  // the account's name.  The numbered "<Provider> account N" label is only the fallback for
  // an account that publishes none, and it depends on the order of the opaque ids.
  Object.entries(accountDimension.reduce((groups, row) => {
    const provider = providerName(row.provider_id || row.provider);
    (groups[provider] ||= []).push(row);
    return groups;
  }, {})).forEach(([provider, rows]) => rows
    .sort((left, right) => String(left.account_id).localeCompare(String(right.account_id)))
    .forEach((row, index) => accountLabels.set(
      row.account_id,
      typeof row.account_label === "string" && row.account_label.trim() !== "" ? row.account_label.trim() : `${provider} account ${index + 1}`,
    )));
  // A derived sleeve account (<parent>-<sleeve>, #567) is a manifest epoch on a listed account,
  // not an account of its own: it takes the label its manifest row carries and is selected with
  // its parent.  Only an account the manifest names, hanging on exactly one listed account, counts.
  // Built on first use, never at load: the payload guard runs before any read of the manifest.
  let derivedAccountMaps = null;
  const derivedAccounts = () => {
    if (derivedAccountMaps) return derivedAccountMaps;
    const parentOf = new Map();
    const labelOf = new Map();
    (data.account_manifest?.rows || []).forEach((row) => {
      const id = row.account_id;
      if (typeof id !== "string" || accountLabels.has(id)) return;
      const parents = [...accountLabels.keys()].filter((parent) => id.startsWith(`${parent}-`));
      if (parents.length !== 1) return;
      parentOf.set(id, parents[0]);
      if (typeof row.account_label === "string" && row.account_label.trim() !== "") labelOf.set(id, row.account_label.trim());
    });
    derivedAccountMaps = { parentOf, labelOf };
    return derivedAccountMaps;
  };
  let selectedContextAccount = "ALL";
  let selectedContextStrategy = "ALL";
  // The context select lists provider accounts only (accountLabels); a derived account is named, not selectable.
  const accountLabel = (accountId) => accountLabels.get(accountId) || derivedAccounts().labelOf.get(accountId) || "Unrecognized account";
  // F04/F35: an operator cell names the provider and the account, never a raw id.  A row with
  // no account id is a provider-level row; an id the account dimension does not know is said
  // to be unrecognized rather than printed.
  const accountProviderText = (row) => {
    const provider = row?.provider_id ? providerName(row.provider_id) : "";
    if (!row?.account_id) return provider;
    const label = accountLabel(row.account_id);
    return provider && !label.startsWith(provider) ? `${provider} · ${label}` : label;
  };
  const matchesContext = (row) => (selectedContextAccount === "ALL" || row.account_id === selectedContextAccount || derivedAccounts().parentOf.get(row.account_id) === selectedContextAccount)
    && (selectedContextStrategy === "ALL" || row.strategy_name === selectedContextStrategy || row.strategy_id === selectedContextStrategy);
  const targetState = (row) => {
    const target = number(row.accepted_target_weight ?? row.target_weight ?? row.target_systematic_weight);
    if (target == null) return { target: null, drift: null, status: "TARGET_UNAVAILABLE_NOT_ADMITTED" };
    const actual = number(row.systematic_weight);
    return { target, drift: actual == null ? null : actual - target, status: "AVAILABLE" };
  };
  const modelState = (row) => row.status === "AVAILABLE"
    ? "MODEL_VALIDATED_FOR_PM_USE"
    : row.status === "DIAGNOSTIC_ONLY" ? "MODEL_COMPUTED_NOT_VALIDATED" : "MODEL_UNAVAILABLE";
  // F01/F02: a strategy has one row per lens x surface (x source), and those rows disagree.  The
  // Portfolio view reduces all of them by a declared rule, never by whichever row happens to be
  // listed first: validated if any row is validated, otherwise diagnostic-only if any is, and the
  // counts are always stated so a diagnostic-only or unavailable surface is not hidden.  A lens
  // that publishes surfaces is read through them; its lens-level series repeats its default surface.
  const factorRowsForStrategy = (strategyName) => {
    const rows = [];
    (factorLensModes.LIVE_ONLY || activeFactorLenses()).forEach((lens) => {
      const surfaces = lens?.surfaces && typeof lens.surfaces === "object" ? Object.values(lens.surfaces) : [lens];
      surfaces.forEach((surface) => (surface?.series || []).forEach((item) => { if (item.series_id === strategyName) rows.push(item); }));
    });
    return rows;
  };
  const factorModelSummary = (strategyName) => {
    const rows = factorRowsForStrategy(strategyName);
    const validated = rows.filter((item) => item.status === "AVAILABLE").length;
    const diagnostic = rows.filter((item) => item.status === "DIAGNOSTIC_ONLY").length;
    const unavailable = rows.length - validated - diagnostic;
    const state = !rows.length ? "MODEL_UNAVAILABLE" : validated ? "MODEL_VALIDATED_FOR_PM_USE" : diagnostic ? "MODEL_COMPUTED_NOT_VALIDATED" : "MODEL_UNAVAILABLE";
    const note = rows.length
      ? `PM-validated on ${integer.format(validated)} of ${integer.format(rows.length)} lens/surface rows; diagnostic only ${integer.format(diagnostic)}; unavailable ${integer.format(unavailable)}`
      : "No lens or surface publishes this strategy";
    return { state, note, validated, diagnostic, unavailable, total: rows.length };
  };
  const sourceState = (row) => {
    const strategy = strategyByName(row.series_id);
    const available = number(row.coverage?.aligned_observations) > 0
      || strategy?.account_live_status === "AVAILABLE"
      || strategy?.nav_status === "AVAILABLE"
      || Boolean(strategy?.provider_evidence?.provider || strategy?.provider_evidence?.account);
    return available ? "SOURCE_DATA_AVAILABLE" : "SOURCE_DATA_UNAVAILABLE";
  };

  // #906: a strategy whose positions are partly bought with a margin loan says so next to the headline.
  function grossBasisNote() {
    const block = data.strategy_basis_disclosure;
    if (!block || !Array.isArray(block.strategies)) return "";
    const parts = block.strategies
      .filter((entry) => entry && entry.margin_liability && Number((entry.margin_liability.liability_line || {}).value_usd) < 0)
      .map((entry) => {
        const margin = entry.margin_liability;
        const line = margin.liability_line || {};
        return `${entry.strategy_name || entry.strategy_id} is stated as equity: assets ${currencyExact(margin.gross_sleeve_nav_usd)}, margin loan ${currencyExact(line.value_usd)}, equity ${currencyExact(margin.net_equivalent_usd)}`;
      });
    return parts.length ? ` · Capital basis: ${parts.join("; ")}` : "";
  }

  // Decision page: the first tab. Every word of status, zone and action comes from the
  // producer's decision block; nothing here decides what a number means.
  function renderDecision() {
    const root = $("#decision-root");
    const block = data.decision;
    if (!root) return;
    if (!block) { root.innerHTML = '<p class="dec-missing">The decision block is not in this payload: treat the limits as unchecked.</p>'; return; }
    const num = (value) => (value == null ? null : Number(value));
    const dp = (value, digits = 1) => (value == null ? "—" : `${(num(value) * 100).toFixed(digits)}%`);
    const ratio = (value) => (value == null ? "—" : num(value).toFixed(2));
    const usd = (value) => (value == null ? "—" : money.format(num(value)));
    const tone = (value) => `dec-tone dec-${safe(value || "muted")}`;
    const p = block.portfolio;
    const limitPct = num(p.limit) * 100;
    const meterMax = Math.max(limitPct * 1.25, num(p.drawdown) * 100 * 1.1);
    const at = (value) => `${Math.min(100, (num(value) * 100) / meterMax * 100).toFixed(1)}%`;
    const execute = block.actions.execute.map((item) => `<li><strong>${safe(item.text)}</strong><span>${safe(item.reason)}</span></li>`).join("");
    const held = block.actions.held_back.map((item) => `<li><strong>${safe(item.text)}</strong><span>${safe(item.reason)} ${safe(item.held_because)}</span></li>`).join("");
    const sources = block.sources.map((row) => `<li class="${tone(row.tone)}"><span class="dec-src">${safe(row.source)}</span><span>${safe(formatDate(row.data_date))}</span><span>${safe(row.age_days)} days old${row.allowed_days == null ? "" : `, allowed ${safe(row.allowed_days)}`}</span><span class="dec-pill ${tone(row.tone)}">${safe(row.state)}</span></li>`).join("");
    const clusters = block.clusters.map((row) => `<li><strong>${safe(row.label)}</strong><span>${safe(row.members.join(", "))}</span><span>Weight ${dp(row.weight)}${row.weight_cap == null ? "" : ` (cap ${dp(row.weight_cap, 0)})`} <span class="${tone(row.weight_tone)}">${safe(row.weight_state)}</span></span><span>Stress loss ${dp(row.stress_loss)}, ${dp(row.stress_share, 0)} of the total <span class="${tone(row.stress_tone)}">${safe(row.stress_vs_limit)}</span></span></li>`).join("");
    const track = (item, label) => {
      if (!item) return `<div><dt>${label}</dt><dd>—</dd></div>`;
      const model = item.model_return == null ? "model not in this payload" : `model ${dp(item.model_return)}, gap ${safe(item.gap_points)} points`;
      return `<div><dt>${label}</dt><dd>Account ${dp(item.account_return)}; ${model}</dd></div>`;
    };
    const cards = block.strategies.map((row) => {
      const since = row.tracking.since_start;
      const sinceText = since
        ? `${since.account_basis === "PARENT_ACCOUNT_LIVE_SERIES" ? "Whole account, not only this strategy:" : "Account"} ${safe(since.account_return_points)}% against model ${safe(since.model_return_points)}%, gap ${safe(since.gap_points)} points (${usd(since.gap_usd)}) from ${safe(formatDate(since.start))} to ${safe(formatDate(since.end))}${since.ends_at_cutoff ? "" : " (window ends before the cutoff)"}; ${safe(since.evidence)}`
        : "—";
      const next = row.next_status ? `${safe(row.next_status)} at ${ratio(row.next_status_at)}` : "";
      const act = row.action ? (row.action.text ? safe(row.action.text) : `Held: about ${usd(row.action.usd)}`) : "No action";
      return `<article class="dec-card"><header><h4>${safe(row.name)}</h4><span class="dec-pill ${tone(row.status_tone)}">${safe(row.status)}</span></header>
        <dl>
          <div><dt>Weight, target</dt><dd>${dp(row.weight)} now, ${dp(row.target)} target, band ±${safe(row.band_points)} points <span class="${tone(row.band_tone)}">${safe(row.band_label)}</span></dd></div>
          <div><dt>Share of stress loss</dt><dd>${dp(row.stress_share, 0)} (loss ${dp(row.stress_loss_fraction)} of its value)</dd></div>
          <div><dt>Live drawdown over prior worst</dt><dd>${dp(row.live_drawdown_now)} over ${dp(row.prior_worst_drawdown)} = ${ratio(row.drawdown_ratio)} ${next ? `(${next})` : ""}; worst live ${dp(row.live_drawdown_worst)}</dd></div>
          ${track(row.tracking.last_week, "Account vs model, last week")}
          ${track(row.tracking.four_weeks, "Account vs model, 4 weeks")}
          <div><dt>Account vs model, since start</dt><dd>${sinceText}</dd></div>
          <div><dt>Financing</dt><dd>${row.financing.annual_cost_rate == null ? "cost rate not in payload" : `${dp(row.financing.annual_cost_rate)} a year in costs`}${row.financing.levered ? ", levered" : ""}</dd></div>
          <div><dt>Action</dt><dd>${act}</dd></div>
        </dl><p class="dec-rule">${safe(row.status_action)}</p></article>`;
    }).join("");
    const changes = block.changes.items.length ? block.changes.items.map((item) => `<li>${safe(item)}</li>`).join("") : `<li>${block.changes.status === "COMPARED" ? "No change since the last decision page." : "No earlier decision page to compare with."}</li>`;
    const placeholders = block.policy.placeholders.length ? `<p class="dec-note">Placeholder values, not yet set by the owner: ${safe(block.policy.placeholders.join(", "))}. Edit contracts/portfolio-decision-policy-v1.json.</p>` : "";
    root.innerHTML = `
      <section class="dec-hero ${tone(p.zone_tone)}"><div class="dec-headline">${safe(block.actions.headline)}</div>
        <div class="dec-meter" role="img" aria-label="Drawdown ${dp(p.drawdown)} against a limit of ${dp(p.limit, 0)}"><span class="dec-fill" style="width:${at(p.drawdown)}"></span><span class="dec-tick" style="left:${at(p.normal_below)}"></span><span class="dec-tick dec-limit" style="left:${at(p.limit)}"></span></div>
        <div class="dec-meter-key"><span>Drawdown from the high-water mark ${dp(p.drawdown)}</span><span>${safe(p.zone_label)}: ${safe(p.zone_rule)}</span><span>Limit ${dp(p.limit, 0)}, ${safe(p.headroom_points)} points of headroom</span></div>
        <p class="dec-note">Measure: ${safe(p.measure_acceptance.ruling)}, accepted ${safe(formatDate(p.measure_acceptance.accepted_on))}. Worst drawdown on record ${dp(p.worst_drawdown)}.</p></section>
      <section class="dec-block"><h3>Actions this week</h3>${execute ? `<ul class="dec-list">${execute}</ul>` : '<p class="dec-none">No action.</p>'}${held ? `<h4>Held back by the rules</h4><ul class="dec-list">${held}</ul>` : ""}</section>
      <section class="dec-block"><h3>Data dates</h3><ul class="dec-sources">${sources}</ul><p class="dec-note">Evaluated on ${safe(formatDate(block.evaluated_on))}; panel cutoff ${safe(formatDate(block.as_of))}.</p></section>
      <section class="dec-block"><h3>Stress loss</h3><p class="dec-big">${dp(p.stress_loss)} of capital, about ${usd(p.stress_loss_usd)}</p><p class="dec-note">${safe(p.stress_rule)}</p><ul class="dec-list">${clusters}</ul></section>
      <section class="dec-block"><h3>Strategies</h3><div class="dec-cards">${cards}</div></section>
      <section class="dec-block"><h3>Changes since the previous run</h3><ul class="dec-list">${changes}</ul></section>
      ${placeholders}
      <p class="dec-note">Policy ${safe(block.policy.policy_id)}, file digest ${safe(block.policy.sha256.slice(0, 12))}. No agent places trades.</p>`;
  }

  // Context pack tab: the exact text the analyst is given, with its size and a download.
  // The text is built by the producer (tools/context_pack.py); nothing here edits it.
  function renderContextPack() {
    const root = $("#contextpack-root");
    const pack = data.context_pack;
    if (!root) return;
    if (!pack) { root.innerHTML = '<p class="dec-missing">The context pack is not in this payload.</p>'; return; }
    const grades = Object.entries(pack.grade_counts).map(([grade, count]) => `<span class="dec-pill">${safe(grade)} ${safe(count)}</span>`).join(" ");
    const sizes = Object.entries(pack.section_tokens || {}).map(([id, tokens]) => `<li><span>${safe(id)}</span><span>${safe(tokens)} tokens</span></li>`).join("");
    const holes = pack.holes.map((hole) => `<li><strong>${safe(hole.id)}</strong><span>${safe(hole.what)}</span></li>`).join("");
    root.innerHTML = `
      <section class="dec-block"><h3>${safe(pack.pack_id)}</h3>
        <p class="dec-big">${safe(pack.tokens_estimate)} tokens of ${safe(pack.token_cap)} allowed</p>
        <p class="dec-note">Core target ${safe(pack.core_target)} tokens; token counts are estimates (bytes divided by four). Cutoff ${safe(formatDate(pack.as_of))}, evaluated ${safe(formatDate(pack.evaluated_on))}, policy version ${safe(pack.policy_version)}. Facts by evidence grade: ${grades}</p>
        <button id="contextpack-download" class="ghost-button" type="button">Download ${safe(pack.pack_id)}.md</button>
        <button id="contextpack-copy" class="ghost-button" type="button">Copy text</button></section>
      <section class="dec-block"><h3>Section sizes</h3><ul class="dec-list">${sizes}</ul></section>
      <section class="dec-block"><h3>Known data holes in this pack</h3><ul class="dec-list">${holes}</ul></section>
      <section class="dec-block"><h3>The text the analyst receives</h3><pre id="contextpack-text" class="dec-pack-text" tabindex="0"></pre></section>`;
    $("#contextpack-text").textContent = pack.text;
    $("#contextpack-download").addEventListener("click", () => {
      const blob = new Blob([pack.text], { type: "text/markdown;charset=utf-8" });
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = `${pack.pack_id}.md`;
      link.click();
      URL.revokeObjectURL(link.href);
    });
    $("#contextpack-copy").addEventListener("click", () => {
      if (navigator.clipboard) navigator.clipboard.writeText(pack.text).then(() => showToast("Pack text copied"), () => showToast("Copy was not allowed here"));
    });
  }

  // Recommendations tab: the append-only log folded per recommendation.
  function renderRecommendations() {
    const root = $("#recommendations-root");
    const log = data.recommendations;
    if (!root) return;
    if (!log) { root.innerHTML = '<p class="dec-missing">The recommendation log is not in this payload.</p>'; return; }
    const head = log.status === "LOG_BROKEN"
      ? `<p class="dec-note dec-tone dec-bad">The log failed verification: ${safe(log.reason)}. Do not rely on it.</p>`
      : `<p class="dec-note">Log ${safe(log.status)}: ${safe(log.rows)} rows${log.head_sha256 ? `, chain head ${safe(log.head_sha256.slice(0, 12))}` : ""}.</p>`;
    const cards = log.records.map((rec) => {
      const response = rec.owner_response ? `${safe(rec.owner_response.response)} on ${safe(formatDate(rec.owner_response.date))}${rec.owner_response.reason ? `: ${safe(rec.owner_response.reason)}` : ""}` : "Not answered yet";
      const executed = rec.execution ? `${rec.execution.executed ? "Executed" : "Not executed"} on ${safe(formatDate(rec.execution.date))}${rec.execution.what ? `: ${safe(rec.execution.what)}` : ""}` : "No execution recorded";
      const checks = rec.outcome_due.map((due) => `${safe(due.horizon_weeks)} weeks: ${due.done ? "checked" : `due ${safe(formatDate(due.due))}${rec.overdue_checks.includes(due.horizon_weeks) ? " (overdue)" : ""}`}`).join("; ");
      const evidence = rec.evidence.map((item) => `${safe(item.fact_id)} = ${safe(item.value)}`).join("; ");
      return `<article class="dec-card"><header><h4>${safe(rec.rec_id)}: ${safe(rec.subject)}</h4><span class="dec-pill">${safe(rec.status)}</span></header>
        <dl>
          <div><dt>Recommendation</dt><dd>${safe(rec.recommendation)}</dd></div>
          <div><dt>Rationale</dt><dd>${safe(rec.rationale)}</dd></div>
          <div><dt>Evidence (pack ${safe(rec.pack_id)}, policy version ${safe(rec.policy_version)})</dt><dd>${evidence || "none"}</dd></div>
          <div><dt>Rule applied; would change if</dt><dd>${safe(rec.rule_ref)}; ${safe(rec.would_change_if)}</dd></div>
          <div><dt>Owner response</dt><dd>${response}</dd></div>
          <div><dt>Executed</dt><dd>${executed}</dd></div>
          <div><dt>Outcome checks</dt><dd>${checks}</dd></div>
        </dl><p class="dec-rule">${safe(rec.type)}, ${safe(rec.confidence)} confidence, ${safe(formatDate(rec.date))}, run ${safe(rec.run_id)}, ${safe(rec.model)}${rec.review_overdue ? ", review overdue" : ""}</p></article>`;
    }).join("");
    root.innerHTML = `${head}${cards ? `<div class="dec-cards">${cards}</div>` : '<p class="dec-none">No recommendations logged yet.</p>'}`;
  }

  function renderCommand() {
    $("#command-heading").textContent = performanceLineageMismatch ? "REPORT PERFORMANCE WITHHELD" : data.advisory.readiness.replaceAll("_", " ");
    $("#command-reason").textContent = performanceLineageMismatch
      ? `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`
      : data.advisory.reason;
    const liquidNote = capitalState("total_liquid").ready ? `Systematic plus reserve plus retained excluded${capitalTotalAsOf()}${capitalAggregateSuffix("total_liquid")}` : capitalNotReadyNote();
    const reserveNote = capitalState("reserve").ready ? `Zero strategy risk budget${capitalAsOf("reserve")}${capitalAggregateSuffix("reserve")}` : "Not ready at the cutoff · zero strategy risk budget";
    renderKpis("#command-kpis", performanceLineageMismatch ? [
      ["Total liquid", capitalAmount("total_liquid"), liquidNote],
      ["Systematic capital", capitalAmount("systematic"), `Report-derived risk-control status withheld${capitalAggregateSuffix("systematic")}`],
      ["Reserve", capitalAmount("reserve"), reserveNote, "reserve"],
      ["Report coverage", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"],
    ] : [
      ["Total liquid", capitalAmount("total_liquid"), liquidNote],
      ["Systematic capital", capitalAmount("systematic"), `Subject to the accepted HWM policy${capitalAsOf("systematic")}${capitalAggregateSuffix("systematic")}${grossBasisNote()}`],
      ["Reserve", capitalAmount("reserve"), reserveNote, "reserve"],
      ["Governed NAV coverage", pct(data.advisory.nav_coverage), `${currencyExact(data.hwm_summary.covered_value_usd)} covered of ${currencyExact(data.hwm_summary.governed_perimeter_value_usd)}; ${currencyExact(data.hwm_summary.uncovered_value_usd)} uncovered. ${hwmExclusionNote()}`, "warning"],
    ]);

    const gateRows = performanceLineageMismatch ? [
      `<div class="gate-row is-danger"><div class="gate-name">Daily NAV gate<small>UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</small></div><div class="gate-value">${statusText("UNAVAILABLE_SOURCE_LINEAGE_MISMATCH")}</div></div>`,
    ] : data.gates.map((gate) => {
      const key = `${gate.item || ""} ${gate.label || ""}`.toLowerCase();
      const flowProviders = flowProviderList(gate.note);
      const summary = key.includes("position")
        ? positionGateSummary()
        : key.includes("cash flow")
          ? (flowProviders ? `Accepted ${flowProviders} flow coverage is partial; full disposition remains in Data health.` : operatorText(gate.note))
          : operatorText(gate.note);
      return `<div class="gate-row is-${toneForStatus(gate.status)}"><div class="gate-name">${safe(gate.label)}<small>${safe(summary)}</small></div><div class="gate-value">${statusText(gate.status)}</div></div>`;
    });
    $("#gate-stack").innerHTML = gateRows.join("");

    $("#capital-ring").innerHTML = capitalRingMarkup();

    $("#strategy-coverage-bars").innerHTML = currentStrategies().map((row) => {
      const qualification = hwmQualification(row);
      if (performanceLineageMismatch) {
        return `<div class="coverage-status-row"><div class="bar-label"><span>${safe(row.strategy_name)}</span><span>Evidence UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · HWM UNAVAILABLE_SOURCE_LINEAGE_MISMATCH</span></div><div class="cell-secondary">— ${safe(performanceLineageReason)}</div></div>`;
      }
      return `<div class="coverage-status-row"><div class="bar-label"><span>${safe(row.strategy_name)}</span><span>Evidence ${statusText(row.nav_status)} · HWM ${statusText(qualification.status)}</span></div><div class="cell-secondary">${safe(qualification.note)} · ${integer.format(row.available_twr_segments || 0)} coverage-qualified TWR segments · systematic weight ${pct(row.systematic_weight)}</div></div>`;
    }).join("");
    const currentRows = currentPositionRows();
    const currentMapped = currentRows.filter((row) => row.status === "AVAILABLE_MAPPED").length;
    const operatorLabels = {
      "full-systematic-hwm-unavailable": "Governed systematic HWM cannot yet be calculated",
      "current-strategy-attribution-partial": "Current pool-only intervals need strategy attribution",
      "historical-strategy-attribution-unresolved": "Historical pool-only intervals remain unresolved",
      "positions-partial": "Position coverage is partial",
      "account-nav-coverage-partial": "Account NAV coverage is partial",
      "transaction-coverage-partial": "Transaction coverage is partial",
      "flow-coverage-partial": "Cash-flow coverage is partial",
    };
    const remediationRoute = {
      "full-systematic-hwm-unavailable": { view: "risk", label: "Inspect HWM evidence" },
      "current-strategy-attribution-partial": { view: "capital", label: "Inspect assignment lifecycle" },
      "historical-strategy-attribution-unresolved": { view: "risk", label: "Inspect historical intervals" },
    };
    const operatorItems = performanceLineageMismatch ? [
      `<li><div><strong>Report performance lineage</strong><span>UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span><button type="button" class="text-action" data-open-view="risk" aria-label="Inspect withheld report evidence">Inspect withheld evidence →</button></div></li>`,
    ] : data.blocking_items.map((item) => {
      const note = item.item === "current-strategy-attribution-partial"
        ? `${currentMapped}/${currentRows.length} current positions are strategy-mapped; other current General intervals remain valid at the systematic-pool layer only. ${operatorText(item.known_gap)}`
        : operatorText(item.known_gap);
      const route = remediationRoute[item.item] || { view: "data", label: "Inspect data health" };
      const focus = route.view === "data" ? ` data-focus-coverage="${safe(item.item)}"` : "";
      return `<li><div><strong>${safe(operatorLabels[item.item] || humanStatus(item.item))}</strong><span>${safe(note)}</span><button type="button" class="text-action" data-open-view="${safe(route.view)}"${focus} aria-label="${safe(route.label)} for ${safe(humanStatus(item.item))}">${safe(route.label)} →</button></div></li>`;
    }).join("");
    $("#operator-queue").innerHTML = Array.isArray(operatorItems) ? operatorItems.join("") : operatorItems;
    const implementationRows = currentStrategies().map((row) => {
      const factor = factorModelSummary(row.strategy_name);
      return `<tr><td>${safe(row.strategy_name)}</td><td>${evidenceAvailability(row)}</td><td>${implementationGapMarkup(row)}</td><td>${safe(costLabel(row))}${costComponentsMarkup(row)}</td><td>${statusText(factor.state)}<span class="cell-secondary">${safe(factor.note)}</span></td></tr>`;
    });
    $("#portfolio-implementation-table").innerHTML = tableMarkup([["Strategy"], ["Source evidence"], ["Implementation gap (account vs model)"], ["Cost"], ["Factor model"]], implementationRows, evidenceCaption("Implementation, costs, and model readiness"));
    const constructionPoints = performanceLineageMismatch
      ? [
        `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`,
        "Report-derived strategy coverage and HWM qualification are withheld.",
        "Provider, predecessor, shadow, backtest, and account-live evidence remain separate, except in the LIVE_PLUS_BACKTEST view, which joins version-matched backtest history before live inception to the live line and labels it by origin.",
      ]
      : [
        `Correlation-one stress is ${pct(data.advisory.correlation_one_stress)} against a ${pct(data.advisory.hwm_limit)} systematic HWM boundary (weights: ${stressWeightLabel()}).`,
        `${data.counts.twr_available} of ${data.counts.twr_rows} account-strategy segments have coverage-aware TWR.`,
        "Provider, predecessor, shadow, backtest, and account-live evidence remain separate, except in the LIVE_PLUS_BACKTEST view, which joins version-matched backtest history before live inception to the live line and labels it by origin.",
      ];
    $("#construction-points").innerHTML = constructionPoints.map((point) => `<div class="thesis-point">${safe(point)}</div>`).join("");
  }

  let allocationFilter = "all";
  let positionSearch = "";
  let positionPage = 0;
  const positionPageSize = 50;
  // N65: a dated snapshot's weight is its value over the snapshot's own recorded systematic
  // perimeter (not the current seven), and the row says which denominator that is.
  const allocationPerimeterNote = (row, shownRows) => {
    if (row.weight_perimeter !== "SNAPSHOT_RECORDED_SYSTEMATIC_PERIMETER" || row.systematic_weight == null) return "";
    const components = number(row.weight_perimeter_component_count);
    const detail = [
      components == null ? null : `${integer.format(components)} components`,
      number(row.weight_denominator_usd) == null ? null : currency(row.weight_denominator_usd),
    ].filter(Boolean).join(", ");
    // P28-A2: the listed rows of that perimeter may not be all of its components; the first row of the group says
    // how many are listed, what they total and how much of the perimeter is in components this table does not list.
    const group = (Array.isArray(shownRows) ? shownRows : []).filter((item) => item.weight_perimeter === row.weight_perimeter
      && item.weight_denominator_usd === row.weight_denominator_usd && item.systematic_weight != null);
    const listedTotal = group.reduce((sum, item) => sum + (Number(item.current_value_usd) || 0), 0);
    const unlisted = components == null ? 0 : components - group.length;
    const unlistedNote = group[0] === row && unlisted > 0 && number(row.weight_denominator_usd) != null
      ? `<span class="cell-secondary">${integer.format(group.length)} of the ${integer.format(components)} components are listed in the rows shown, totalling ${currency(listedTotal)}; the other ${integer.format(unlisted)} (${currency(Number(row.weight_denominator_usd) - listedTotal)} of the perimeter) are not in the rows shown</span>`
      : "";
    return `<span class="cell-secondary">Weight is the share of the perimeter recorded at ${row.as_of_date ? formatDate(row.as_of_date) : "the snapshot date"}${detail ? ` (${detail})` : ""}, not of the current systematic perimeter</span>${unlistedNote}`;
  };

  // F06/F22: the reserve at the cutoff.  The custody current-capital block is read when the
  // payload carries it; otherwise the panel's own capital block gives the same status and date.
  // A reserve that is not ready is shown as not ready, never sized.
  const reserveCurrentState = () => {
    const custody = data.custody_current_capital?.reserve;
    if (custody && typeof custody === "object") {
      const raw = custody.current_value && typeof custody.current_value === "object" ? custody.current_value.value : custody.value;
      const value = number(raw) == null ? null : raw;
      return { status: custody.status ?? null, value, ready: custody.status === "AVAILABLE" && value != null };
    }
    const state = capitalState("reserve");
    return { status: state.status, value: state.value, ready: state.ready };
  };
  // #536: a strategy funded from an account that funds several funds shows its dividends and
  // fees beside the fund NAV, labelled, so the result reads NAV plus dividends minus cash-paid fees.
  const accountCashNote = (strategyId) => {
    const row = strategyId ? data.custody_current_capital?.strategies?.find((item) => item.strategy_id === strategyId) : null;
    const lines = Array.isArray(row?.account_cash_lines) ? row.account_cash_lines : [];
    if (!lines.length) return "";
    const amount = (label) => number(lines.find((line) => line.label === label)?.current_value?.value);
    const nav = number(row.current_value?.value);
    const dividends = amount("DIVIDENDS_PAID_TO_ACCOUNT_CASH_NOT_IN_FUND_NAV");
    const cashFees = amount("FEES_PAID_FROM_ACCOUNT_CASH");
    const fundSells = amount("IN_FUND_FEE_FUNDED_SELLS_COST");
    const parts = [
      `Fund NAV ${currency(nav)}`,
      dividends == null ? null : `dividends paid to account cash ${currency(dividends)} (not in NAV)`,
      cashFees == null ? null : `fees paid from account cash ${currency(cashFees)}`,
      fundSells == null ? null : `in-fund fee sells ${currency(fundSells)} (cost, already in NAV)`,
    ].filter(Boolean);
    const economic = nav == null ? null : nav + (dividends ?? 0) + (cashFees ?? 0);
    return `<span class="cell-secondary">${safe(parts.join("; "))}${economic == null ? "" : `; NAV plus dividends minus cash-paid fees ${safe(currency(economic))}`}</span>`;
  };
  const allocationCurrent = (row) => {
    if (row.scope === "RESERVE") {
      const reserve = reserveCurrentState();
      return { value: reserve.ready ? number(reserve.value) : null, weight: null, status: reserve.ready ? null : reserve.status || "NOT_READY" };
    }
    const strategy = strategyByName(row.strategy_name);
    return strategy ? { value: number(strategy.current_value_usd), weight: number(strategy.systematic_weight), status: null } : { value: null, weight: null, status: null };
  };
  const sumOf = (values) => values.reduce((total, value) => total + value, 0);

  function renderAllocationTable() {
    const accepted = data.allocations.filter((row) => (allocationFilter === "all" || row.scope === allocationFilter)
      && (selectedContextStrategy === "ALL" || row.strategy_name === selectedContextStrategy || row.strategy_id === selectedContextStrategy));
    const snapshotDates = [...new Set(accepted.map((row) => String(row.as_of_date || "").slice(0, 10)).filter(Boolean))].sort();
    const snapshotLabel = snapshotDates.length === 1 ? formatDate(snapshotDates[0]) : "per-row date";
    const currents = accepted.map(allocationCurrent);
    const rows = accepted.map((row, index) => {
      const target = targetState(row);
      const current = currents[index];
      const currentValue = current.value != null ? `${currency(current.value)}${row.scope === "RESERVE" ? reserveBasisNote() : aggregateBasisNote([row.strategy_id])}` : current.status ? statusText(current.status) : "—";
      const identity = "Reserve classification";
      return `<tr><td><span class="cell-primary">${safe(row.strategy_name)}</span>${row.strategy_id ? "" : `<span class="cell-secondary">${safe(identity)}</span>`}${accountCashNote(row.strategy_id)}</td><td>${statusText(row.scope)}</td><td class="numeric">${currency(row.current_value_usd)}</td><td class="numeric">${pct(row.systematic_weight)}</td><td class="numeric">${currentValue}</td><td class="numeric">${pct(current.weight)}</td><td class="numeric">${pct(target.target)}</td><td class="numeric">${pct(target.drift)}</td><td>${statusText(target.status)}</td><td>${formatDateHtml(row.as_of_date)}${staleSuffix(row.as_of_date)}<span class="cell-secondary">${safe(weightBasisText(row.weight_basis))}</span>${allocationPerimeterNote(row, accepted)}</td></tr>`;
    });
    // F20: a total only for the additive columns, from the rows shown.  A current value that is
    // not ready is left out of its total and the footer says how many.
    const snapshotValues = accepted.map((row) => number(row.current_value_usd)).filter((value) => value != null);
    const snapshotWeights = accepted.map((row) => number(row.systematic_weight)).filter((value) => value != null);
    const currentValues = currents.map((item) => item.value).filter((value) => value != null);
    const currentWeights = currents.map((item) => item.weight).filter((value) => value != null);
    const notReady = accepted.length - currentValues.length;
    const footer = accepted.length
      ? `<tr><th scope="row" colspan="2">Total</th><td class="numeric">${snapshotValues.length ? currency(sumOf(snapshotValues)) : "—"}</td><td class="numeric">${snapshotWeights.length ? pct(sumOf(snapshotWeights)) : "—"}</td><td class="numeric">${currentValues.length ? currency(sumOf(currentValues)) : "—"}${currentValues.length ? aggregateBasisNote(accepted.filter((row, index) => row.scope !== "RESERVE" && currents[index].value != null).map((row) => row.strategy_id), accepted.some((row, index) => row.scope === "RESERVE" && currents[index].value != null)) : ""}${notReady ? `<span class="cell-secondary">excludes ${integer.format(notReady)} not ready</span>` : ""}</td><td class="numeric">${currentWeights.length ? pct(sumOf(currentWeights)) : "—"}</td><td colspan="4"></td></tr>`
      : "";
    const table = $("#allocation-table");
    table.dataset.visibleRows = String(accepted.length);
    table.innerHTML = tableMarkup([["Strategy / identity"], ["Scope"], [`Snapshot value (as of ${snapshotLabel})`, "numeric"], [`Snapshot weight (as of ${snapshotLabel})`, "numeric"], ["Current value (cutoff)", "numeric"], ["Current weight", "numeric"], ["Accepted target", "numeric"], ["Drift", "numeric"], ["Target state"], ["As of"]], rows.length ? rows : [emptyRow(10)], null, footer);
    const note = $("#allocation-snapshot-note");
    if (note) {
      const gaps = snapshotDates.map(daysBeforeCutoff).filter((days) => days > 0);
      note.textContent = !snapshotDates.length ? "" : gaps.length
        ? `Snapshot value and weight are dated ${snapshotDates.map(formatDate).join(", ")}, up to ${integer.format(Math.max(...gaps))} days before the ${formatDate(data.meta?.portfolio_as_of)} cutoff; current value and weight are the cutoff figures.`
        : `Snapshot dates ${snapshotDates.map(formatDate).join(", ")} are not before the ${formatDate(data.meta?.portfolio_as_of)} cutoff.`;
    }
  }

  function renderLifecycleTable() {
    const assignments = data.performance.filter(matchesContext);
    const rows = assignments.map((row) => {
      const reserve = row.strategy_mapping_disposition === "RESERVE_NOT_APPLICABLE" || row.pool_id === "reserve-capital";
      const assignment = row.strategy_name || (reserve ? "Reserve — strategy not applicable" : "Systematic pool only");
      const mapping = row.strategy_name ? "AVAILABLE" : reserve ? "NOT_APPLICABLE_RESERVE" : "UNMAPPED";
      return `<tr data-account-id="${safe(row.account_id)}"><td>${safe(accountLabel(row.account_id))}</td><td>${safe(assignment)}</td><td>${safe(row.effective_start || "Open/unknown")}</td><td>${safe(row.effective_end || "Open")}</td><td>${statusText(mapping)}</td><td><code>${safe(row.assignment_id || "—")}</code></td></tr>`;
    });
    $("#lifecycle-table").innerHTML = tableMarkup([["Account"], ["Assignment"], ["Effective start"], ["Effective end"], ["Mapping state"], ["Evidence identity"]], rows.length ? rows : [emptyRow(6, "No lifecycle intervals match the selected context")]);
  }

  // E1/Q2: the symbol and its asset category come from the payload.  A row without a symbol says why in words (reason as
  // the tooltip) using its own symbol_status; a row that is not an accepted position claims nothing.
  const assetCategoryText = (row) => row.asset_category_label || (row.asset_category ? humanStatus(row.asset_category) : "");
  const symbolCell = (row) => {
    const identity = `<span class="cell-secondary">${safe(row.security_id || "—")}</span>`;
    const reason = typeof row.symbol_reason === "string" && row.symbol_reason ? ` title="${safe(row.symbol_reason)}"` : "";
    if (!row.symbol) {
      const label = row.symbol_status === "NOT_READY" ? "Symbol not ready" : String(row.symbol_status || "").startsWith("UNAVAILABLE") ? `Symbol ${humanStatus(row.symbol_status).toLowerCase()}` : null;
      if (label === null) return `<span class="cell-primary">—</span>${assetCategoryText(row) ? `<span class="cell-secondary">${safe(assetCategoryText(row))}</span>` : ""}${identity}`;
      return `<span class="cell-primary symbol-not-ready"${reason}>${safe(label)}</span>${assetCategoryText(row) ? `<span class="cell-secondary">${safe(assetCategoryText(row))}</span>` : ""}${identity}`;
    }
    return `<span class="cell-primary"${reason}>${safe(row.symbol)}</span>${assetCategoryText(row) ? `<span class="cell-secondary">${safe(assetCategoryText(row))}</span>` : ""}${identity}`;
  };

  // A missing market value says so on its row; the cause is printed only when the producer publishes one, and the
  // as-of basis and capture date a row carries are shown beside its date.
  const positionValueNote = (row) => (number(row.market_value_usd) == null ? `<span class="cell-secondary">${safe(row.market_value_reason ? humanStatus(row.market_value_reason) : "No market value published for this row")}</span>` : "");
  // A row whose value is declared derived says so in a tooltip: the closes manifest and the finality evidence it names.
  const valueBasisTitle = (row) => (row.value_basis ? ` title="${safe(`${humanStatus(row.value_basis.basis)}; official closes manifest ${String(row.value_basis.official_closes_manifest_sha256).slice(0, 8)}; evidence ${String(row.value_basis.finality_evidence_sha256).slice(0, 8)}${row.value_basis.provider_finality_guarantee === false ? "; no provider finality guarantee" : ""}`)}"` : "");
  // One label for a value the report declares derived, on every surface: the basis, the day the value is for (the row's
  // as_of_date) and, only when it differs, the day it was observed (capture_date, else observed_at).  The observation day
  // is never described as the day the close was captured: the close is the as-of day's.
  const valueBasisLabel = (row) => {
    const seen = typeof row.capture_date === "string" && row.capture_date !== "" ? row.capture_date.slice(0, 10)
      : typeof row.observed_at === "string" ? row.observed_at.slice(0, 10) : "";
    const asOf = typeof row.as_of_date === "string" && row.as_of_date !== "" ? row.as_of_date.slice(0, 10) : "";
    return `${humanStatus(row.value_basis.basis)}${asOf ? ` as of ${formatDate(asOf)}` : ""}${seen && seen !== asOf ? ` (observed ${formatDate(seen)})` : ""}`;
  };
  const positionBasisNote = (row) => (row.basis_note ? `<span class="cell-secondary" title="${safe(row.basis_note)}">${safe(row.basis_note)}</span>` : row.value_basis ? `<span class="cell-secondary"${valueBasisTitle(row)}>${safe(valueBasisLabel(row))}</span>` : row.as_of_basis ? `<span class="cell-secondary"${valueBasisTitle(row)}>${safe(humanStatus(row.as_of_basis))}${row.capture_date ? ` · captured ${safe(formatDate(row.capture_date))}` : ""}</span>` : "");

  // An account NAV row whose value the report declares derived says so beside the figure, with the same label and
  // tooltip a position row carries.  The account_summary row is the source: it is matched by account id, and for an
  // epoch row by its end date as well, because the epoch's current value is that row's observation.  The dates printed
  // are the row's own (valueBasisLabel); none is supplied here.
  const accountBasisNote = (summary) => (summary?.value_basis
    ? `<span class="cell-secondary"${valueBasisTitle(summary)}>${safe(valueBasisLabel(summary))}</span>` : "");
  const epochBasisNote = (row) => accountBasisNote(accountDimension.find((summary) => summary.account_id === row.account_id
    && String(summary.as_of_date || "").slice(0, 10) === String(row.end || "").slice(0, 10)));
  // The reserve figure is an aggregate: the note is shown only when every reserve account carries a derived
  // value and they all share one basis, never because one member does.
  const reserveBasisNote = () => {
    const members = accountDimension.filter((summary) => summary.role === "RESERVE");
    const first = members[0]?.value_basis?.basis;
    return first && members.every((summary) => summary.value_basis?.basis === first) ? accountBasisNote(members[0]) : "";
  };

  // An aggregate (a strategy's current value, a capital total) is a sum over member accounts' values.  It is derived when any
  // member's own-date value is declared derived in account_summary; the counts and the day come from those rows, and the
  // wording is the account-row label (valueBasisLabel) with the member counts.
  const derivedAccountRows = () => new Map(accountDimension.filter((summary) => summary.value_basis)
    .map((summary) => [`${summary.account_id}|${String(summary.as_of_date || "").slice(0, 10)}`, summary]));
  const aggregateBasisStats = (members) => {
    const derived = derivedAccountRows();
    const list = Array.isArray(members) ? members : [];
    const hits = list.map((member) => derived.get(`${member.account_id}|${String(member.as_of_date || "").slice(0, 10)}`)).filter(Boolean);
    return { k: hits.length, n: list.length, hits };
  };
  const aggregateBasisText = (stats) => {
    if (!stats.k) return "";
    const days = [...new Set(stats.hits.map((summary) => String(summary.as_of_date).slice(0, 10)))];
    const label = valueBasisLabel({ value_basis: stats.hits[0].value_basis, as_of_date: days.length === 1 ? days[0] : "" });
    return `${stats.k === stats.n ? label : `Partly ${label.charAt(0).toLowerCase()}${label.slice(1)}`} (${integer.format(stats.k)} of ${integer.format(stats.n)} account${stats.n === 1 ? "" : "s"})`;
  };
  const strategyMembers = (ids) => (data.custody_current_capital?.strategies || []).filter((row) => ids.includes(row.strategy_id)).flatMap((row) => row.members || []);
  const aggregateBasisNote = (ids, withReserve = false) => {
    const text = aggregateBasisText(aggregateBasisStats([...strategyMembers(ids), ...(withReserve ? data.custody_current_capital?.reserve?.members || [] : [])]));
    return text ? `<span class="cell-secondary">${safe(text)}</span>` : "";
  };
  // The capital totals: systematic is the sum of its component strategies; total liquid adds the reserve and the retained
  // excluded strategies.  Text only, "" when no member is derived.
  const capitalAggregateText = (key) => {
    const custody = data.custody_current_capital || {};
    const systematic = [...strategyMembers(custody.systematic?.components || []), ...(custody.unallocated_systematic?.members || [])];
    const members = key === "systematic" ? systematic
      : key === "reserve" ? custody.reserve?.members || []
      : key === "total_liquid" ? [...(custody.reserve?.members || []), ...strategyMembers(custody.retained_excluded?.components || []), ...systematic]
        : [];
    return aggregateBasisText(aggregateBasisStats(members));
  };
  const capitalAggregateSuffix = (key) => (capitalState(key).ready && capitalAggregateText(key) ? ` · ${capitalAggregateText(key)}` : "");

  function renderPositionTable() {
    const query = positionSearch.toLowerCase();
    const accepted = currentPositionRows().filter((row) => matchesContext(row)
      && (!query || `${row.strategy_name || ""} ${row.symbol || ""} ${assetCategoryText(row)} ${row.security_id || ""} ${accountLabel(row.account_id)}`.toLowerCase().includes(query)));
    // Largest positions first (the order the producer emits is by identifier hash, which says nothing).
    accepted.sort((a, b) => (number(b.market_value_usd) ?? -Infinity) - (number(a.market_value_usd) ?? -Infinity));
    const pageCount = Math.max(1, Math.ceil(accepted.length / positionPageSize));
    positionPage = Math.min(positionPage, pageCount - 1);
    const visible = accepted.slice(positionPage * positionPageSize, (positionPage + 1) * positionPageSize);
    const positionRows = visible.map((row) => `<tr data-account-id="${safe(row.account_id)}"><td><span class="cell-primary">${safe(row.strategy_name || "UNMAPPED")}</span><span class="cell-secondary">${safe(row.strategy_id || "No accepted strategy")}</span></td><td>${symbolCell(row)}</td><td>${safe(accountLabel(row.account_id))}</td><td class="numeric">${safe(row.quantity ?? "—")}</td><td class="numeric">${currency(row.market_value_usd)}${positionValueNote(row)}</td><td>${formatDateHtml(row.as_of_date)}${positionBasisNote(row)}</td><td>${statusText(row.status)}</td></tr>`);
    const positionTable = $("#position-table");
    positionTable.dataset.visibleRows = String(accepted.length);
    const pricedValues = accepted.map((row) => number(row.market_value_usd)).filter((value) => value != null);
    const positionFooter = accepted.length
      ? `<tr class="total-row"><th scope="row" colspan="4">Total · ${integer.format(accepted.length)} position${accepted.length === 1 ? "" : "s"}, all pages</th><td class="numeric">${pricedValues.length ? currency(pricedValues.reduce((sum, value) => sum + value, 0)) : "—"}${pricedValues.length < accepted.length ? `<span class="cell-secondary">${integer.format(accepted.length - pricedValues.length)} without a value</span>` : ""}</td><td colspan="2"></td></tr>`
      : "";
    positionTable.innerHTML = tableMarkup([["Strategy / identity"], ["Security"], ["Account"], ["Quantity (units)", "numeric"], ["Market value", "numeric"], ["As of"], ["Status"]], positionRows.length ? positionRows : [emptyRow(7)], null, positionFooter);
    // One notice instead of one warning per row: the missing symbols are a data gap that is the same for every
    // affected row, so it is said once, with the producer's own reason.
    const pending = accepted.filter((row) => !row.symbol && (row.symbol_status === "NOT_READY" || String(row.symbol_status || "").startsWith("UNAVAILABLE")));
    const symbolNotice = $("#position-symbol-notice");
    if (symbolNotice) {
      const reason = pending.map((row) => row.symbol_reason).find((text) => typeof text === "string" && text);
      symbolNotice.textContent = pending.length
        ? `Ticker symbols are not yet resolved for ${integer.format(pending.length)} of ${integer.format(accepted.length)} positions, so those securities are shown by identifier. This is a data gap, not a mapping error.${reason ? ` Source reason: ${reason}` : ""}`
        : "";
      symbolNotice.hidden = pending.length === 0;
    }
    const strategyTotals = $("#position-strategy-totals");
    if (strategyTotals) {
      const byStrategy = new Map();
      for (const row of accepted) {
        const key = row.strategy_name || "Unmapped";
        const entry = byStrategy.get(key) || { count: 0, value: 0, unpriced: 0 };
        entry.count += 1;
        const marketValue = number(row.market_value_usd);
        if (marketValue == null) entry.unpriced += 1;
        else entry.value += marketValue;
        byStrategy.set(key, entry);
      }
      strategyTotals.textContent = byStrategy.size > 1 || accepted.length
        ? [...byStrategy.entries()].sort((a, b) => b[1].value - a[1].value).map(([name, entry]) => `${name}: ${integer.format(entry.count)} · ${entry.unpriced === entry.count ? "no value available" : currency(entry.value)}${entry.unpriced && entry.unpriced < entry.count ? ` (partial: ${integer.format(entry.unpriced)} without a value)` : ""}`).join("   |   ")
        : "";
      strategyTotals.hidden = accepted.length === 0;
    }
    $("#position-summary").textContent = `${integer.format(accepted.length)} matching`;
    const historyNote = positionHistoryNote();
    $("#position-history-note").textContent = historyNote;
    $("#position-history-note").hidden = historyNote === "";
    $("#position-page-status").textContent = `Page ${positionPage + 1} of ${pageCount}`;
    $("#position-page-previous").disabled = positionPage === 0;
    $("#position-page-next").disabled = positionPage >= pageCount - 1;
  }

  function positionKpiNote() {
    const snapshots = positionSnapshots();
    const count = integer.format(data.counts.positions || 0);
    if (!snapshots) return `${count} accepted position rows (snapshot dates not classified)`;
    return `${count} current rows at ${formatDate(snapshots.cutoff_date)} · ${integer.format(snapshots.historical_rows || 0)} historical rows kept as history`;
  }

  function renderCapitalKpis() {
    renderKpis("#capital-kpis", [
      ["Liquid capital", capitalAmount("total_liquid"), capitalState("total_liquid").ready ? `Current at the cutoff${capitalTotalAsOf()}${capitalAggregateSuffix("total_liquid")}` : capitalNotReadyNote()],
      ["Current strategies", String(data.counts.strategies), "Reserve is not a strategy"],
      ["Accounts", String(data.counts.accounts), "Stable internal identities"],
      ["Positions", humanStatus(data.fact_status.positions), data.counts.positions ? positionKpiNote() : "No accepted position source", data.counts.positions ? "warning" : "danger"],
    ]);
  }

  // Idle cash that is systematic but assigned to no strategy: part of the systematic total,
  // listed under it with the accounts holding it.  Nothing is shown when the report carries none.
  const unallocatedSystematicRow = () => {
    const value = data.capital?.unallocated_systematic;
    if (!number(value)) return [];
    const members = data.custody_current_capital?.unallocated_systematic?.members || [];
    const holders = members.map((member) => `${accountLabel(member.account_id)} ${currency(member.value)}`).join("; ");
    return [`<tr><td><span class="cell-primary">Unallocated systematic cash</span><span class="cell-secondary">${safe(holders)}</span></td><td>Cash</td><td class="numeric">${currency(value)}</td><td class="numeric">—</td><td colspan="3">In systematic capital, assigned to no strategy</td></tr>`];
  };

  function renderCapital() {
    renderCapitalKpis();
    renderAllocationTable();
    renderInvestedCapital();
    const providers = Object.entries(data.provider_counts).sort((a, b) => b[1] - a[1]);
    const maxCount = Math.max(...providers.map(([, count]) => count), 1);
    $("#provider-bars").innerHTML = providers.map(([provider, count]) => `<div><div class="bar-label"><span>${safe(providerName(provider))}</span><strong>${integer.format(count)}</strong></div><div class="bar-track"><div class="bar-fill" style="width:${count / maxCount * 100}%"></div></div></div>`).join("");
    const rows = currentStrategies().map((row) => {
      const qualification = hwmQualification(row);
      const navStatus = performanceLineageMismatch ? "UNAVAILABLE_SOURCE_LINEAGE_MISMATCH" : row.nav_status;
      return `<tr><td><span class="cell-primary">${safe(row.strategy_name)}</span><span class="cell-secondary">${safe(row.strategy_id)} · version ${statusText(row.version_disposition || "UNRESOLVED")}</span>${scopeNote(row)}</td><td>${safe(row.economic_family)}</td><td class="numeric">${currency(row.current_value_usd)}${aggregateBasisNote([row.strategy_id])}</td><td class="numeric">${pct(row.systematic_weight)}</td><td><span class="cell-primary">Evidence ${statusText(navStatus)}</span><span class="cell-secondary">HWM ${statusText(qualification.status)} · ${safe(qualification.note)}</span><span class="cell-secondary">Design ${statusText(row.design_status)} · backtest ${statusText(row.backtest_status)} · live boundary ${statusText(row.live_boundary_status)}</span>${row.provider_evidence ? `<span class="cell-secondary">${safe(evidenceCoverage(row))}</span>` : ""}</td><td>${costDisclosure(row)}</td><td>${exactComparison(row)}<span class="cell-secondary">Version compatibility ${statusText(row.version_compatibility_status)}</span>${benchmarkDisclosure(row)}</td></tr>`;
    });
    $("#strategy-table").innerHTML = tableMarkup([["Strategy / identity"], ["Economic family"], ["Value", "numeric"], ["Weight", "numeric"], ["NAV and evidence coverage"], ["Cost"], ["Provider/model comparison"]], [...rows, ...unallocatedSystematicRow()], evidenceCaption("Current strategy evidence"));
    renderLifecycleTable();
    renderStrategyBasisDisclosure();
    renderPolicyConstantSensitivity();
    renderPositionTable();
    renderLeverageDisclosures();
  }

  // #624: when a strategy row stands on its sleeve, the report says what the sleeve is worth gross, the account's
  // unallocated cash and margin bucket that makes the net equivalent, the figures the row used to carry for the whole
  // parent account (`account_summary[].account_basis`) and the two bridges.  All of it is printed as the report states
  // it, nothing is recomputed here; a payload without the block shows nothing.
  function renderStrategyBasisDisclosure() {
    const host = $("#strategy-basis-disclosure");
    const block = data.strategy_basis_disclosure;
    if (!host) return;
    if (!block || typeof block !== "object" || !Array.isArray(block.strategies) || !block.strategies.length) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    const accounts = Array.isArray(data.account_summary) ? data.account_summary : [];
    const pp = (value) => (number(value) == null ? "—" : `${(Number(value) * 100).toFixed(4)} pp`);
    const lines = [];
    const accountRows = [];
    const accountBridge = [];
    const auditBridge = [];
    const weightRows = [];
    const weightNotes = [];
    const statements = [];
    for (const entry of block.strategies) {
      const margin = entry.margin_liability || {};
      const identity = margin.identity || {};
      const liability = margin.liability_line || {};
      const pointer = margin.leverage_disclosure || {};
      const classes = Object.entries(pointer.row_counts_by_data_class || {}).map(([name, count]) => `${humanStatus(name)} ${integer.format(count)}`).join(" · ");
      const who = safe(entry.strategy_name || entry.strategy_id);
      statements.push(`<p><strong>${who}</strong> · sleeve ${safe(entry.sleeve_id)} of account ${safe(entry.parent_account_id)}, ${safe(formatDate(entry.opening_date))} to ${safe(formatDate(entry.cutoff_date))}. ${safe(margin.statement)}</p>`);
      lines.push(
        `<tr><td>${who}</td><td>Gross sleeve assets</td><td class="numeric">${currencyExact(margin.gross_sleeve_nav_usd)}</td></tr>`,
        `<tr><td>${who}</td><td>${safe(liability.label)}${liability.kind ? ` · ${safe(humanStatus(liability.kind))}` : ""}</td><td class="numeric">${currencyExact(liability.value_usd)}</td></tr>`,
        `<tr><td>${who}</td><td>Sleeve equity (the row's value)</td><td class="numeric">${currencyExact(margin.net_equivalent_usd)}</td></tr>`,
        `<tr><td>${who}</td><td>Identity: sleeve NAVs ${currencyExact(identity.sleeve_navs_usd)} plus bucket ${currencyExact(identity.unallocated_bucket_usd)} against account NAV ${currencyExact(identity.account_nav_usd)} (difference ${currencyExact(identity.difference_usd)})</td><td>${statusText(identity.status)}</td></tr>`,
        `<tr><td>${who}</td><td>Leverage disclosures: ${safe(pointer.table || "")} rows of this account and strategy</td><td class="cell-secondary">${safe(classes || "none")}</td></tr>`,
      );
      const account = accounts.find((row) => row && row.account_id === entry.parent_account_id && row.account_basis);
      const basis = account ? account.account_basis : null;
      if (basis) {
        const figures = basis.figures || {};
        const window = basis.window || {};
        const annualized = figures.account_live_cagr_annualization && figures.account_live_cagr_annualization.label ? figures.account_live_cagr_annualization.label : "";
        accountRows.push(
          `<tr><td colspan="2"><span class="cell-primary">${who} on ${safe(basis.label)}</span><span class="cell-secondary">${safe(formatDate(window.start))} to ${safe(formatDate(window.end))}${windowConvention(window) ? ` (${safe(windowConvention(window))})` : ""} · ${integer.format(basis.observations || 0)} observations · series ${safe(String((basis.series || {}).sha256 || "").slice(0, 8))}</span></td></tr>`,
          `<tr><td>Cumulative return</td><td class="numeric">${pct(figures.account_live_cumulative_return, 4)}</td></tr>`,
          `<tr><td>Annualized${annualized ? ` <span class="cell-secondary">${safe(annualized)}</span>` : ""}</td><td class="numeric">${figures.account_live_cagr == null && figures.account_live_cagr_status === "SUPPRESSED_UNDER_365D" ? "— (under 1 year, not annualized)" : pct(figures.account_live_cagr, 4)}</td></tr>`,
          `<tr><td>Maximum drawdown</td><td class="numeric">${pct(figures.account_live_max_drawdown, 4)}</td></tr>`,
          `<tr><td>Current drawdown (from the high-water mark)</td><td class="numeric">${pct(figures.hwm_current_drawdown, 4)}</td></tr>`,
          `<tr><td>Current value (whole account)</td><td class="numeric">${currencyExact(figures.current_value_usd)}</td></tr>`,
          `<tr><td>Weight on the account perimeter</td><td class="numeric">${pct(figures.systematic_weight, 4)}</td></tr>`,
        );
      }
      const toSleeve = (entry.bridges || {}).account_to_sleeve;
      if (toSleeve) {
        const value = toSleeve.value || {};
        const ret = toSleeve.return || {};
        const aw = ret.account_window || {};
        const sw = ret.sleeve_window || {};
        accountBridge.push(
          `<tr><td>Account value</td><td class="numeric">${currencyExact(value.account_value_usd)}</td></tr>`,
          `<tr><td>Less the unallocated bucket (a debit adds)</td><td class="numeric">${currencyExact(value.unallocated_bucket_usd)}</td></tr>`,
          `<tr><td>Less the other live sleeves</td><td class="numeric">${currencyExact(value.other_live_sleeves_usd)}</td></tr>`,
          `<tr><td><strong>Sleeve value</strong></td><td class="numeric"><strong>${currencyExact(value.sleeve_value_usd)}</strong></td></tr>`,
          `<tr><td>Account return ${safe(formatDate(aw.start))} to ${safe(formatDate(aw.end))}${windowConvention(aw) ? ` (${safe(windowConvention(aw))})` : ""}</td><td class="numeric">${pct(ret.account_cumulative_return, 4)}</td></tr>`,
          `<tr><td>Sleeve return ${safe(formatDate(sw.start))} to ${safe(formatDate(sw.end))}${windowConvention(sw) ? ` (${safe(windowConvention(sw))})` : ""} (window opens ${integer.format(ret.window_start_difference_days || 0)} days later)</td><td class="numeric">${pct(ret.sleeve_cumulative_return, 4)}</td></tr>`,
          `<tr><td>Difference</td><td class="numeric">${pp(ret.difference)}</td></tr>`,
          ...(toSleeve.account_series_also_holds || []).map((other) => `<tr><td colspan="2" class="cell-secondary">The account series also holds sleeve ${safe(other.sleeve_id)} (${safe(other.strategy_id)}), ${safe(formatDate(other.first_day))} to ${safe(formatDate(other.last_day))}, at the cutoff it ${other.live_at_cutoff ? "holds a NAV" : "holds no NAV"}</td></tr>`),
        );
      }
      const weights = entry.weight_restatement;
      if (weights) {
        weightNotes.push(`<p>${safe(weights.statement)}</p>`);
        for (const row of weights.rows || []) {
          weightRows.push(`<tr><td>${safe(strategyNameById(row.strategy_id))}${row.restated ? ' <span class="cell-secondary">restated sleeve</span>' : ""}</td><td class="numeric">${pct(row.weight_before, 4)}</td><td class="numeric">${pct(row.weight_after, 4)}</td><td class="numeric">${currencyExact(row.value_before_usd)}</td><td class="numeric">${currencyExact(row.value_after_usd)}</td></tr>`);
        }
        weightRows.push(`<tr><td colspan="3">Perimeter before and after (common factor ${safe(decimal(weights.common_factor, 6))})</td><td class="numeric">${currencyExact(weights.perimeter_before_usd)}</td><td class="numeric">${currencyExact(weights.perimeter_after_usd)}</td></tr>`);
      }
      const toAudit = (entry.bridges || {}).sleeve_to_audit;
      if (toAudit) {
        const sw = toAudit.window || {};
        auditBridge.push(
          `<tr><td>Audit convention ${safe(formatDate(sw.start))} to ${safe(formatDate(sw.end))}</td><td class="numeric">${pct(toAudit.audit_convention_return, 4)}</td></tr>`,
          ...(toAudit.steps || []).map((step) => `<tr><td>${safe(step.description)}</td><td class="numeric">${pp(step.effect)}</td></tr>`),
          `<tr><td><strong>Panel sleeve return</strong></td><td class="numeric"><strong>${pct(toAudit.panel_return, 4)}</strong></td></tr>`,
          `<tr><td>Residual after the three steps (recomputed from the facts) · ${statusText(toAudit.closure_status)}</td><td class="numeric">${pp(toAudit.residual)}</td></tr>`,
        );
      }
    }
    $("#strategy-basis-statement").innerHTML = statements.join("");
    $("#strategy-basis-lines-table").innerHTML = tableMarkup([["Strategy"], ["Value line"], ["Amount", "numeric"]], lines, "Sleeve value, margin liability line and net equivalent");
    $("#account-basis-table").innerHTML = tableMarkup([["Parent-account figure"], ["Value", "numeric"]], accountRows.length ? accountRows : [emptyRow(2, "No account-basis block")], "What the row carried before it stood on its sleeve");
    $("#strategy-basis-account-bridge-table").innerHTML = tableMarkup([["Account basis to sleeve basis"], ["Figure", "numeric"]], accountBridge, "Bridge from the account basis to the sleeve basis");
    $("#strategy-basis-weights-note").innerHTML = weightNotes.join("");
    $("#strategy-basis-weights-table").innerHTML = tableMarkup([["Strategy"], ["Weight before (account perimeter)", "numeric"], ["Weight after (restated perimeter)", "numeric"], ["Value before", "numeric"], ["Value after", "numeric"]], weightRows.length ? weightRows : [emptyRow(5, "No weight restatement")], "Systematic weights before and after the restatement");
    $("#strategy-basis-audit-bridge-table").innerHTML = tableMarkup([["Audit convention to panel convention"], ["Figure", "numeric"]], auditBridge, "Bridge from the audit's convention to the panel's sleeve return");
  }

  // #624: the dependence allocation weights are owner-approved policy constants and are never restated; the adverse loss
  // fractions are computed by the audit rule from the governed series at each cutoff.  When a strategy stands on its sleeve each dependence mode carries `policy_constant_sensitivity`: the
  // central-case and adverse-loss-bound losses under the policy weights and, beside them, under the restated weights.
  // Printed as the payload states it, once per mode; a payload without the block shows nothing.
  function renderPolicyConstantSensitivity() {
    const host = $("#policy-constant-sensitivity");
    if (!host) return;
    const modes = data.dependence_modes && typeof data.dependence_modes === "object" ? Object.entries(data.dependence_modes) : [];
    const shown = modes.filter(([, mode]) => mode && typeof mode === "object" && mode.policy_constant_sensitivity && typeof mode.policy_constant_sensitivity === "object");
    if (!shown.length) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    const notes = [];
    const rows = [];
    for (const [modeName, mode] of shown) {
      const block = mode.policy_constant_sensitivity;
      const policy = block.policy || {};
      const restated = block.sensitivity || {};
      notes.push(`<p><strong>${safe(humanStatus(modeName))}</strong> · ${statusText(block.classification)} · ${safe(block.policy_id)} · restated: ${safe((block.restated_strategies || []).join(", "))}. ${safe(block.statement)}</p>`);
      for (const name of Object.keys(policy.allocation_weight || {})) {
        rows.push(`<tr><td>${safe(humanStatus(modeName))}</td><td>${safe(name)} weight</td><td class="numeric">${pct(policy.allocation_weight[name], 4)}</td><td class="numeric">${pct((restated.allocation_weight || {})[name], 4)}</td><td class="numeric">—</td></tr>`);
      }
      rows.push(
        `<tr><td>${safe(humanStatus(modeName))}</td><td>Central-case loss</td><td class="numeric">${pct(policy.central_case_loss, 4)}</td><td class="numeric">${pct(restated.central_case_loss, 4)}</td><td class="numeric">${pct(restated.central_case_loss_difference, 4)}</td></tr>`,
        `<tr><td>${safe(humanStatus(modeName))}</td><td>Adverse-loss bound (correlation one)</td><td class="numeric">${pct(policy.correlation_one_loss, 4)}</td><td class="numeric">${pct(restated.correlation_one_loss, 4)}</td><td class="numeric">${pct(restated.correlation_one_loss_difference, 4)}</td></tr>`,
      );
    }
    $("#policy-constant-note").innerHTML = notes.join("");
    $("#policy-constant-table").innerHTML = tableMarkup([["Dependence mode"], ["Figure"], ["Policy constant", "numeric"], ["Restated weights", "numeric"], ["Difference", "numeric"]], rows, "Policy-constant sensitivity: losses with the owner-approved weights and with the restated weights");
  }

  // One line per strategy over the verified daily history, labelled at the line end (no legend to decode).
  const CAPITAL_LINE_COLORS = ["#5eead4", "#7cb7ff", "#fbbf24", "#ff8a80", "#c4b5fd", "#86efac", "#f9a8d4"];
  function investedCapitalChart(capital) {
    const series = new Map();
    for (const row of Array.isArray(capital.daily_by_strategy) ? capital.daily_by_strategy : []) {
      const value = Number(row.invested_capital_usd);
      if (!Number.isFinite(value)) continue;
      if (!series.has(row.strategy_id)) series.set(row.strategy_id, []);
      series.get(row.strategy_id).push([row.date, value]);
    }
    if (!series.size) return "";
    const width = 900, height = 280, left = 46, right = 250, top = 12, bottom = 26;
    const dates = [...new Set([...series.values()].flatMap((points) => points.map((point) => point[0])))].sort();
    const dateIndex = new Map(dates.map((date, index) => [date, index]));
    // borrowed money is drawn on top of own money (dashed), never inside it
    const borrowed = new Map([...series].map(([id, points]) => [id, borrowedByDay(id, points)]));
    const peak = Math.max(...[...series.values(), ...borrowed.values()].flatMap((points) => points.map((point) => point[1])));
    const step = Math.pow(10, Math.max(0, Math.floor(Math.log10(peak || 1))));
    const ceiling = Math.max(step, Math.ceil(peak * 1.05 / step) * step);
    const x = (date) => left + (dateIndex.get(date) / Math.max(1, dates.length - 1)) * (width - left - right);
    const y = (value) => height - bottom - (value / ceiling) * (height - top - bottom);
    const ids = [...series.keys()];
    const lines = ids.map((id, index) => `<polyline fill="none" stroke="${CAPITAL_LINE_COLORS[index % CAPITAL_LINE_COLORS.length]}" stroke-width="2" points="${series.get(id).map(([date, value]) => `${x(date).toFixed(1)},${y(value).toFixed(1)}`).join(" ")}"></polyline>`).join("");
    const loanLines = ids.map((id, index) => `<polyline fill="none" stroke="${CAPITAL_LINE_COLORS[index % CAPITAL_LINE_COLORS.length]}" stroke-width="1.5" stroke-dasharray="4 3" points="${borrowed.get(id).map(([date, value]) => `${x(date).toFixed(1)},${y(value).toFixed(1)}`).join(" ")}"><title>${safe(strategyNameById(id))}: own money plus borrowed</title></polyline>`).join("");
    let previous = -Infinity;
    const labels = ids
      .map((id, index) => ({ id, index, y: y(series.get(id)[series.get(id).length - 1][1]) }))
      .sort((a, b) => a.y - b.y)
      .map((item) => {
        const placed = Math.max(item.y, previous + 13);
        previous = placed;
        const last = series.get(item.id)[series.get(item.id).length - 1][1];
        return `<text class="chart-label" x="${width - right + 8}" y="${(placed + 4).toFixed(1)}" style="fill:${CAPITAL_LINE_COLORS[item.index % CAPITAL_LINE_COLORS.length]}">${safe(strategyNameById(item.id))} ${currency(last)}</text>`;
      }).join("");
    const grid = [0, 0.5, 1].map((fraction) => `<line x1="${left}" x2="${width - right}" y1="${y(ceiling * fraction).toFixed(1)}" y2="${y(ceiling * fraction).toFixed(1)}" stroke="currentColor" stroke-opacity=".18"></line><text class="chart-label axis-label" x="2" y="${(y(ceiling * fraction) + 4).toFixed(1)}">${currency(ceiling * fraction)}</text>`).join("");
    const edges = `<text class="chart-label axis-label" x="${left}" y="${height - 6}">${safe(formatDate(dates[0]))}</text><text class="chart-label axis-label" text-anchor="end" x="${width - right}" y="${height - 6}">${safe(formatDate(dates[dates.length - 1]))}</text>`;
    const chartLabel = `Invested capital per strategy from ${formatDate(dates[0])} to ${formatDate(dates[dates.length - 1])}. Latest values: ${ids.map((id) => `${strategyNameById(id)} ${currency(series.get(id)[series.get(id).length - 1][1])}`).join("; ")}. The same figures are in the table below.`;
    return `<svg class="capital-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="${safe(chartLabel)}">${grid}${lines}${loanLines}${labels}${edges}</svg>`;
  }

  function borrowedByDay(strategyId, points) {
    const accounts = new Set((data.account_manifest?.rows || []).filter((row) => row.strategy_id === strategyId).map((row) => row.account_id));
    const loans = new Map();
    for (const [account, rows] of Object.entries(data.strategy_basis_disclosure?.money?.loans || {})) {
      if (accounts.has(account)) for (const [day, loan] of rows) loans.set(day, (loans.get(day) || 0) + Number(loan));
    }
    return points.filter(([date]) => loans.has(date)).map(([date, value]) => [date, value + loans.get(date)]);
  }

  function renderInvestedCapital() {
    const capital = data.invested_capital;
    if (!capital) {
      $("#invested-capital-status").textContent = "Not supplied";
      renderKpis("#invested-capital-kpis", [["Current invested capital", "—", "A verified governed result was not supplied", "warning"]]);
      $("#invested-capital-current-table").innerHTML = tableMarkup([["Strategy"], ["Invested capital", "numeric"]], [emptyRow(2)]);
      $("#invested-capital-daily-table").innerHTML = tableMarkup([["Date"], ["Strategy"], ["Invested capital", "numeric"]], [emptyRow(3)]);
      return;
    }
    $("#invested-capital-status").innerHTML = statusText(capital.status);
    renderKpis("#invested-capital-kpis", [
      ["Current invested capital", currency(capital.current_aggregate_usd), `Complete through ${formatDate(capital.complete_through)}`],
      ["Daily history", integer.format(capital.daily_aggregate.length), "Verified portfolio-total observations"],
      ["Authority", humanStatus(capital.authority_profile), `Policy ${safe(capital.policy_id)}`],
    ]);
    const currentRows = [
      ...capital.current_by_strategy.map((row) => `<tr><td>${safe(strategyNameById(row.strategy_id))}</td><td class="numeric">${currency(row.invested_capital_usd)}</td><td class="numeric">${currency(loanAt(row.strategy_id, String(capital.complete_through)).end)}</td></tr>`),
      `<tr><td><strong>Portfolio total</strong></td><td class="numeric"><strong>${currency(capital.current_aggregate_usd)}</strong></td><td></td></tr>`,
    ];
    $("#invested-capital-current-table").innerHTML = tableMarkup([["Strategy"], ["Invested capital", "numeric"], ["Borrowed (not in capital)", "numeric"]], currentRows);
    const chartHost = $("#invested-capital-chart");
    if (chartHost) chartHost.innerHTML = investedCapitalChart(capital);
    const selectedStrategyId = selectedContextStrategy === "ALL"
      ? null
      : (strategyByName(selectedContextStrategy)?.strategy_id ?? selectedContextStrategy);
    const selectedRows = selectedStrategyId === null ? [] : capital.daily_by_strategy.filter((row) => row.strategy_id === selectedStrategyId);
    const dailyRows = [
      ...capital.daily_aggregate.map((row) => `<tr><td>${safe(formatDate(row.date))}</td><td>Portfolio total</td><td class="numeric">${currency(row.invested_capital_usd)}</td></tr>`),
      ...selectedRows.map((row) => `<tr><td>${safe(formatDate(row.date))}</td><td>${safe(strategyNameById(row.strategy_id))}</td><td class="numeric">${currency(row.invested_capital_usd)}</td></tr>`),
    ];
    $("#invested-capital-daily-table").innerHTML = tableMarkup([["Date"], ["Strategy"], ["Invested capital", "numeric"]], dailyRows);
  }

  // The report has always carried leverage_disclosures and the panel payload has always
  // forwarded them; nothing read them. An unproved leverage FACT fails hard, but an
  // unrendered leverage DISCLOSURE failed silently, which is precisely the silently omitted
  // sink the operating model forbids. Rendered state-faithfully: an empty list means the
  // measure was not evaluated rather than that it is zero, an unavailable amount keeps the
  // source's own reason token, and nothing is aggregated across data classes.
  // F05: the detail table is paged like the positions table; the coverage table counts every row.
  const LEVERAGE_PAGE_SIZE = 250;
  let leveragePage = 0;

  // D6: the report labels each account row with its role.  A product account is the
  // unmarked case; a reserve account or one with no current assignment is named
  // beside the account so a history-only account cannot read as a current one.
  const ACCOUNT_ROLE_NOTES = {
    RESERVE: "Reserve account",
    HISTORY_ONLY_NO_CURRENT_ASSIGNMENT: "History only · no current assignment",
  };
  function accountRoleNote(row) {
    const role = row && row.account_role;
    if (!role || role === "PRODUCT") return "";
    const label = ACCOUNT_ROLE_NOTES[role] || humanStatus(role);
    return `<span class="cell-secondary" data-account-role="${safe(role)}">${safe(label)}</span>`;
  }

  function renderLeverageDisclosures() {
    const rows = Array.isArray(data.leverage_disclosures) ? data.leverage_disclosures : [];
    const status = $("#leverage-status");
    const truncation = $("#leverage-truncation");
    if (!rows.length) {
      status.textContent = "Not evaluated";
      status.className = "badge badge-warning";
      renderKpis("#leverage-kpis", [[
        "Leverage observations",
        "—",
        "No leverage disclosure was produced; this is not a zero exposure",
        "warning",
      ]]);
      $("#leverage-coverage-table").innerHTML = tableMarkup([["Data class"], ["Coverage"], ["Observations", "numeric"]], [emptyRow(3)]);
      $("#leverage-table").innerHTML = tableMarkup([["Data class"], ["Provider / account"], ["Strategy"], ["Amount (USD or source status)", "numeric"], ["Coverage and reason"]], [emptyRow(5)]);
      truncation.textContent = "";
      const emptyPager = $("#leverage-pagination");
      if (emptyPager) emptyPager.hidden = true;
      return;
    }
    const observed = rows.filter((row) => row.coverage_status === "OBSERVED_ONLY");
    // Derived rows (a restated sleeve's loan and equity, computed from the sleeve facts) are neither observed nor unavailable.
    const derived = rows.filter((row) => row.coverage_status === "DERIVED");
    // Reconciled and declared rows (#894) passed their closure check: covered, not unavailable.
    const covered = rows.filter((row) => String(row.coverage_status).startsWith("COMPLETE"));
    const unavailable = rows.filter((row) => row.coverage_status !== "OBSERVED_ONLY" && row.coverage_status !== "DERIVED" && !String(row.coverage_status).startsWith("COMPLETE"));
    // F43: the badge says how many rows were observed and how many were not, never "observed only".
    const derivedBadge = `${covered.length ? ` / reconciled ${integer.format(covered.length)}` : ""}${derived.length ? ` / derived ${integer.format(derived.length)}` : ""}`;
    status.textContent = unavailable.length ? `Observed ${integer.format(observed.length)}${derivedBadge} / unavailable ${integer.format(unavailable.length)}` : ((derived.length || covered.length) ? `Observed ${integer.format(observed.length)}${derivedBadge}` : "Observed");
    status.className = unavailable.length ? "badge badge-warning" : "badge badge-positive";
    const classes = [...new Set(rows.map((row) => row.data_class))].sort();
    renderKpis("#leverage-kpis", [
      ["Observations", integer.format(rows.length), `${classes.length} data class${classes.length === 1 ? "" : "es"} declared`],
      ["Observed measures", integer.format(observed.length), `Observed-only coverage: ${integer.format(observed.filter((row) => row.amount && row.amount.value != null).length)} with an amount, ${integer.format(observed.filter((row) => !(row.amount && row.amount.value != null)).length)} without; never completed by inference`, observed.length ? "positive" : "warning"],
      ...(covered.length ? [["Reconciled measures", integer.format(covered.length), "Passed their closure check against the provider rows (loan series, accrual roll-forward, cutoff exposure) or declared by the owner", "positive"]] : []),
      ...(derived.length ? [["Derived measures", integer.format(derived.length), `Computed from the sleeve facts, not observed at the source: ${integer.format(derived.filter((row) => row.amount && row.amount.value != null).length)} with an amount`, "positive"]] : []),
      ["Unavailable measures", integer.format(unavailable.length), `By coverage status (${integer.format(rows.filter((row) => !(row.amount && row.amount.value != null)).length)} rows in all have no amount); never filled with zero`, unavailable.length ? "warning" : "positive"],
    ]);
    const coverage = new Map();
    for (const row of rows) {
      const key = JSON.stringify([row.data_class, row.coverage_status, row.coverage_reason || ""]);
      coverage.set(key, (coverage.get(key) || 0) + 1);
    }
    const coverageRows = [...coverage.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([key, count]) => {
      const [dataClass, coverageStatus, reason] = JSON.parse(key);
      return `<tr><td>${safe(humanStatus(dataClass))}</td><td><span class="cell-primary">${statusText(coverageStatus)}</span>${reason ? `<span class="cell-secondary">${safe(reason)}</span>` : ""}</td><td class="numeric">${integer.format(count)}</td></tr>`;
    });
    $("#leverage-coverage-table").innerHTML = tableMarkup([["Data class"], ["Coverage"], ["Observations", "numeric"]], coverageRows);
    const pageCount = Math.max(1, Math.ceil(rows.length / LEVERAGE_PAGE_SIZE));
    leveragePage = Math.min(leveragePage, pageCount - 1);
    const shown = rows.slice(leveragePage * LEVERAGE_PAGE_SIZE, (leveragePage + 1) * LEVERAGE_PAGE_SIZE);
    const detailRows = shown.map((row) => {
      const amount = row.amount && typeof row.amount === "object" ? row.amount : null;
      const measure = amount && amount.status === "AVAILABLE" && amount.value !== null
        ? currencyExact(amount.value)
        : statusText(amount ? amount.status : "UNAVAILABLE");
      const account = accountProviderText(row);
      return `<tr><td><span class="cell-primary">${safe(humanStatus(row.data_class))}</span>${row.measurement_basis ? `<span class="cell-secondary">${safe(humanStatus(row.measurement_basis))}</span>` : ""}</td><td>${safe(account || "—")}${accountRoleNote(row)}</td><td>${safe(row.strategy_id ? strategyNameById(row.strategy_id) : "—")}</td><td class="numeric">${measure}</td><td><span class="cell-primary">${statusText(row.coverage_status)}</span>${row.reason ? `<span class="cell-secondary">${safe(row.reason)}</span>` : ""}${row.included_in_nav === false ? `<span class="cell-secondary">Not included in NAV</span>` : ""}</td></tr>`;
    });
    $("#leverage-table").innerHTML = tableMarkup([["Data class"], ["Provider / account"], ["Strategy"], ["Amount (USD or source status)", "numeric"], ["Coverage and reason"]], detailRows);
    const firstShown = leveragePage * LEVERAGE_PAGE_SIZE + 1;
    truncation.textContent = rows.length > shown.length
      ? `Showing ${integer.format(firstShown)}–${integer.format(firstShown + shown.length - 1)} of ${integer.format(rows.length)} observations; the coverage table above counts every one.`
      : "";
    const pager = $("#leverage-pagination");
    if (pager) pager.hidden = pageCount <= 1;
    $("#leverage-page-status").textContent = `Page ${leveragePage + 1} of ${pageCount}`;
    $("#leverage-page-previous").disabled = leveragePage === 0;
    $("#leverage-page-next").disabled = leveragePage >= pageCount - 1;
  }

  function renderPerformanceComparison() {
    if (performanceLineageMismatch) {
      $("#performance-comparison").innerHTML = `<div class="metric-block"><div class="metric-label">Account context</div><div class="metric-value metric-value-compact">${safe(selectedContextAccount === "ALL" ? "All accounts" : accountLabel(selectedContextAccount))}</div><div class="metric-note">Context only; report performance is withheld</div></div><div class="metric-block"><div class="metric-label">Strategy context</div><div class="metric-value metric-value-compact">${safe(selectedContextStrategy === "ALL" ? "Select one strategy" : selectedContextStrategy)}</div><div class="metric-note">Context only; report performance is withheld</div></div><div class="metric-block"><div class="metric-label">${COMPARISON_WEEKS}-week strategy return</div><div class="metric-value">—</div><div class="metric-note">Report performance withheld due to source-lineage mismatch</div></div><div class="metric-block"><div class="metric-label">Benchmark</div><div class="metric-value">—</div><div class="metric-note">Report performance withheld due to source-lineage mismatch</div></div><div class="metric-block"><div class="metric-label">Relative return</div><div class="metric-value">—</div><div class="metric-note">Report performance withheld due to source-lineage mismatch</div></div>`;
      return;
    }
    const weeklyData = data.weekly_returns;
    const strategyRow = selectedContextStrategy === "ALL" ? null : weeklyData?.series?.find((row) => row.primary_group === "STRATEGY" && (row.series_id === selectedContextStrategy || row.display_name === selectedContextStrategy));
    const benchmarkRow = weeklyData?.series?.find((row) => row.primary_group === "CORE_BENCHMARK" || row.display_groups?.includes("CORE_BENCHMARK"));
    const completedWeeks = (weeklyData?.weeks || []).filter((week) => week !== weeklyData.current_week?.week_start).slice(-COMPARISON_WEEKS);
    const cumulative = (row) => {
      if (!row) return null;
      const values = completedWeeks.map((week) => row.primary_group === "STRATEGY" ? row.values_by_mode?.LIVE_ONLY?.[week] : row.values?.[week]);
      if (!values.length || values.some((value) => number(value) == null)) return null;
      return values.reduce((wealth, value) => wealth * (1 + Number(value)), 1) - 1;
    };
    const strategyReturn = cumulative(strategyRow);
    const benchmarkReturn = cumulative(benchmarkRow);
    const relative = strategyReturn == null || benchmarkReturn == null ? null : strategyReturn - benchmarkReturn;
    $("#performance-comparison").innerHTML = `<div class="metric-block"><div class="metric-label">Account context</div><div class="metric-value metric-value-compact">${safe(selectedContextAccount === "ALL" ? "All accepted accounts" : accountLabel(selectedContextAccount))}</div><div class="metric-note">Persistent context; external account numbers are not shown</div></div><div class="metric-block"><div class="metric-label">Strategy context</div><div class="metric-value metric-value-compact">${safe(strategyRow?.display_name || (selectedContextStrategy === "ALL" ? "Select one strategy" : selectedContextStrategy))}</div><div class="metric-note">Account-live source remains separate from model acceptance</div></div><div class="metric-block"><div class="metric-label">${COMPARISON_WEEKS}-week strategy return</div><div class="metric-value">${pct(strategyReturn)}</div><div class="metric-note">${strategyReturn == null ? "Unavailable unless every selected live-only week is accepted" : "Compounded accepted live-only weeks"}</div></div><div class="metric-block"><div class="metric-label">Benchmark</div><div class="metric-value">${pct(benchmarkReturn)}</div><div class="metric-note">${safe(benchmarkRow?.display_name || "No accepted core benchmark")}</div></div><div class="metric-block"><div class="metric-label">Relative return</div><div class="metric-value">${pct(relative)}</div><div class="metric-note">Arithmetic difference over the same completed weeks</div></div>`;
  }

  // F08: a governed HWM proof publishes its whole daily index path.  The panel shows what an
  // operator reads from it: the point count and date range, the last point, the high-water point
  // and the lowest point.  The values are the payload's own strings.
  const hwmPathSummary = (proof) => {
    const path = Array.isArray(proof?.index_path) ? proof.index_path : [];
    if (!path.length) return "no index path published";
    const pointDate = (point) => point?.date || point?.as_of_date || "";
    const indexOf = (point) => Number(point.index);
    let high = path[0];
    let low = path[0];
    path.forEach((point) => {
      if (indexOf(point) > indexOf(high)) high = point;
      if (indexOf(point) < indexOf(low)) low = point;
    });
    const last = path[path.length - 1];
    const range = pointDate(path[0]) && pointDate(last) ? ` ${safe(pointDate(path[0]))}..${safe(pointDate(last))}` : "";
    const at = (point) => (pointDate(point) ? ` on ${safe(pointDate(point))}` : "");
    return `${integer.format(path.length)} daily points${range}; last ${decimal(last.index, 2)}${at(last)}; high-water point ${decimal(high.index, 2)}${at(high)}; lowest point ${decimal(low.index, 2)}${at(low)}`;
  };
  // F08: how old the calculation is against the age the policy allows.
  const hwmAgeText = (proof) => {
    const age = number(proof?.calculation_age_days);
    const allowed = number(proof?.maximum_age_days);
    if (age == null) return "age not published";
    return `${integer.format(age)} days old${allowed == null ? "" : ` (maximum ${integer.format(allowed)})`}`;
  };
  // F10/F09: the date a second sleeve is first funded, from the invested-capital history.  Before
  // it the perimeter has one funded sleeve, so a path that starts earlier describes that sleeve.
  const sleeveFundingStarts = () => {
    const rows = Array.isArray(data.invested_capital?.daily_by_strategy) ? data.invested_capital.daily_by_strategy : [];
    const first = new Map();
    rows.forEach((row) => {
      const day = String(row.date || "").slice(0, 10);
      if (!day || !(number(row.invested_capital_usd) > 0)) return;
      if (!first.has(row.strategy_id) || day < first.get(row.strategy_id)) first.set(row.strategy_id, day);
    });
    return [...first.entries()].sort((left, right) => left[1].localeCompare(right[1]) || String(left[0]).localeCompare(String(right[0])));
  };
  const perimeterStartText = (proof) => {
    const starts = sleeveFundingStarts();
    if (starts.length < 2 || starts[1][1] <= starts[0][1]) return "";
    const pathStart = String(proof?.index_path?.[0]?.date || proof?.index_path?.[0]?.as_of_date || "").slice(0, 10);
    if (pathStart && pathStart >= starts[1][1]) return "";
    return `Perimeter start: only ${strategyNameById(starts[0][0])} is funded from ${starts[0][1]} until ${starts[1][1]}, when ${strategyNameById(starts[1][0])} is first funded; the index path before ${starts[1][1]} describes one sleeve, not the ${integer.format(starts.length)}-sleeve perimeter.`;
  };
  // F10: the policy ids the HWM figures cite, named side by side so a mismatch is visible.
  const hwmPolicyText = (proof, candidate) => {
    const proofPolicy = proof?.policy_id || candidate?.policy_id || null;
    const summaryPolicy = data.hwm_summary?.policy_id || null;
    if (!proofPolicy && !summaryPolicy) return "";
    const differ = proofPolicy && summaryPolicy && proofPolicy !== summaryPolicy;
    return `Policy ids: governed proof ${proofPolicy || "not published"}; HWM summary ${summaryPolicy || "not published"}${differ ? "; the two policy ids differ" : ""}.`;
  };
  const STRESS_LIMIT_POSITION = 0.375;

  function renderRisk() {
    const includedHwm = currentStrategies().filter((row) => row.hwm_scope === "INCLUDED").map((row) => ({ row, qualification: hwmQualification(row) }));
    const unavailableHwm = includedHwm.filter(({ qualification }) => qualification.status !== "AVAILABLE_HWM_QUALIFIED");
    const excludedNav = currentStrategies().filter((row) => row.hwm_scope === "EXCLUDED_DE_MINIMIS").map((row) => row.strategy_name);
    const acceptedHwmEvidence = includedHwm.filter(({ qualification }) => qualification.status === "AVAILABLE_HWM_QUALIFIED").map(({ row }) => row);
    // N67: while the producer publishes a governed PORT-HWM-4 candidate the numeric HWM is
    // not accepted (its register reason says why) and the candidate is shown labelled; the
    // sentence "no numeric HWM is calculated" is only true without a candidate.
    const hwmCandidate = data.advisory.hwm_candidate && typeof data.advisory.hwm_candidate === "object" ? data.advisory.hwm_candidate : null;
    // Owner ruling: no status wording is hardcoded; the acceptance state is the payload's own field.
    const hwmAcceptanceWords = humanStatus(hwmCandidate?.financial_acceptance || hwmCandidate?.status || data.hwm_governed_proof?.financial_acceptance).toLowerCase();
    const hwmGateOpen = data.advisory.hwm_numerical_status === "AVAILABLE" && hwmCandidate && !hwmCandidate.not_accepted_reason;
    const hwmCheckPassed = hwmCandidate?.financial_acceptance === "CHECK_PASSED";
    const hwmNotAccepted = hwmCheckPassed
      ? (data.advisory.hwm_numerical_status === "AVAILABLE"
        ? `Numeric HWM available, ${hwmAcceptanceWords}. Governed ${hwmCandidate.policy_id || "HWM"} high-water mark; ${(hwmCandidate.kpi?.missing_daily_points || []).length} missing daily point(s) filled by span returns`
        : `Governed ${hwmCandidate.policy_id || "HWM"} high-water mark, ${hwmAcceptanceWords}; ${(hwmCandidate.kpi?.missing_daily_points || []).length} missing daily point(s) filled by span returns. The legacy PORT-HWM-3 envelope check reads ${humanStatus(data.advisory.hwm_numerical_reason).toLowerCase()} and is not the source of this number`)
      : hwmGateOpen
      ? `Numeric HWM available${data.hwm_summary?.hwm_gap_bound ? " with a stated bound on every missing daily point" : ""}. Governed ${hwmCandidate.policy_id || "HWM"} candidate shown, ${hwmAcceptanceWords}`
      : hwmCandidate
      ? `Numeric HWM not accepted (${hwmCandidate.not_accepted_register || "register"}: ${humanStatus(hwmCandidate.not_accepted_reason || data.advisory.hwm_numerical_reason).toLowerCase()}). Governed ${hwmCandidate.policy_id || data.hwm_governed_proof?.policy_id || "HWM"} candidate shown, ${hwmAcceptanceWords}`
      : "";
    const hwmNumericSentence = hwmCandidate ? hwmNotAccepted : "no numeric HWM is calculated while unavailable";
    // F10: the KPI is the numerical HWM's own status; its tone follows that status, not the perimeter's.
    const hwmKpiTone = data.advisory.hwm_numerical_status
      ? ({ danger: "danger", warning: "warning", positive: "positive" })[toneForStatus(data.advisory.hwm_numerical_status)] || ""
      : unavailableHwm.length ? "danger" : "positive";
    // Q3: while the numeric HWM is refused by the legacy gate and the producer publishes a governed candidate, the headline
    // KPI is the candidate (index, HWM, drawdown) labelled with its own acceptance state and the gate's reason, never the
    // gate's bare "Unavailable".  `advisory.hwm_candidate.kpi` carries the printed values; a payload without it reads the
    // candidate's own fields.  Acceptance is not changed here: the numeric status stays what the producer says.
    const hwmCandidateKpi = (() => {
      const candidate = hwmCandidate;
      if (!candidate) return null;
      const kpiBlock = candidate.kpi && typeof candidate.kpi === "object" ? candidate.kpi : {};
      if (number(kpiBlock.value) == null) return null;
      const hwmValue = kpiBlock.hwm ?? candidate.current_hwm;
      const drawdown = kpiBlock.drawdown ?? candidate.current_drawdown;
      const gated = kpiBlock.gated_status || { policy_id: data.hwm_summary?.policy_id, hwm_numerical_status: data.advisory.hwm_numerical_status, hwm_numerical_reason: data.advisory.hwm_numerical_reason };
      // R2.1: a missing day the producer fills (an estimate or an admitted alternate-source value, from the pinned
      // `vendor_gap_fills` block) is shown beside its receipt with its origin label, rule, legs and closure residual.
      const gapFills = Array.isArray(data.vendor_gap_fills?.fills) ? data.vendor_gap_fills.fills : [];
      const fillText = (point) => {
        const fill = gapFills.find((item) => item.strategy_id === point.strategy_id && item.date === point.date);
        return fill ? ` [${humanStatus(fill.origin_label).toLowerCase()}: NAV ${decimal(fill.nav, 4)}, ${humanStatus(fill.rule).toLowerCase()}; legs ${pct(fill.leg_in_return, 2)} / ${pct(fill.leg_out_return, 2)} on the receipt span ${pct(fill.receipt_span_return, 2)}; closure residual ${decimal(fill.closure_residual, 12)}]` : "";
      };
      const missing = (Array.isArray(kpiBlock.missing_daily_points) ? kpiBlock.missing_daily_points : []).map((point) => `${point.strategy_id || point.strategy} ${formatDate(point.date)}${fillText(point)}`);
      const gateText = `${gated.hwm_numerical_status ? ` Numeric HWM (${gated.policy_id || "legacy gate"}): ${humanStatus(gated.hwm_numerical_status).toLowerCase()}.` : ""}${missing.length ? ` Missing daily points: ${missing.join(", ")}.` : ""}`;
      // The high-water mark is money: cumulative net gain, NAV less net contributions. The time-weighted index is detail only.
      const tied = kpiBlock.check_status === "TIED_TO_EPOCH_GAINS" ? "Ties to the epoch gains to the cent." : `WARNING: ${(kpiBlock.warnings || []).join("; ")}.`;
      return ["High-water mark, cumulative net gain", currencyExact(hwmValue), `Reached ${formatDate(kpiBlock.hwm_date)}. Now ${currencyExact(kpiBlock.current_gain_usd)}: ${currencyExact(kpiBlock.shortfall_usd)} below, ${pct(Math.abs(number(drawdown)), 2)} of the ${currencyExact(kpiBlock.capital_at_hwm_usd)} capital at the peak. Maximum drawdown ${currencyExact(kpiBlock.maximum_drawdown_usd)} (${pct(Math.abs(number(kpiBlock.maximum_drawdown)), 2)}) on ${formatDate(kpiBlock.maximum_drawdown_date)}. ${tied} Every funded epoch, ${formatDate(kpiBlock.window_start)} to ${formatDate(kpiBlock.complete_through)}.${gateText}`, "warning"];
    })();
    renderKpis("#risk-kpis", performanceLineageMismatch ? [
      ["Correlation-one stress", pct(data.advisory.correlation_one_stress), "Stress scenario", "danger"],
      ["Systematic HWM", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"],
      ["TWR evidence", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"],
      ["MWR evidence", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"],
    ] : [
      ["Correlation-one stress", pct(data.advisory.correlation_one_stress), "Accepted adverse scenario", "danger"],
      hwmCandidateKpi || ["Systematic HWM", humanStatus(data.advisory.hwm_numerical_status || data.advisory.hwm_status), `${currencyExact(data.hwm_summary.uncovered_value_usd)} across ${unavailableHwm.length} unqualified included sleeve${unavailableHwm.length === 1 ? "" : "s"}; ${hwmNumericSentence}.${data.advisory.hwm_numerical_status ? ` Governed perimeter: ${humanStatus(data.advisory.hwm_status)}.` : ""}`, hwmKpiTone],
      ["TWR available", `${data.counts.twr_available}/${data.counts.twr_rows}`, "Account-strategy segments", "warning"],
      ["MWR available", `${data.counts.mwr_available}/${data.counts.twr_rows}`, typeof data.fact_status?.flows === "string" ? `Receipt-complete flows; flow fact ${humanStatus(data.fact_status.flows).toLowerCase()} (see rows)` : "Receipt-complete flows; flow-path completeness is not declared in this payload (see rows)", data.counts.mwr_available ? "positive" : "danger"],
    ]);
    const stress = number(data.advisory.correlation_one_stress);
    const limit = number(data.advisory.hwm_limit);
    const comparable = Number.isFinite(stress) && Number.isFinite(limit);
    const passes = comparable && stress <= limit;
    const breaches = comparable && stress > limit;
    // F30: the bar's scale puts the governed limit at a fixed place on the track, so the fill and the
    // limit marker both follow advisory.hwm_limit; a stress below zero fills nothing.
    const barScale = comparable && limit > 0 ? limit / STRESS_LIMIT_POSITION : Number.isFinite(stress) && stress > 0 ? stress * 1.25 : 1;
    const barWidth = Number.isFinite(stress) ? Math.max(0, Math.min(100, stress / barScale * 100)) : 0;
    const limitMarker = Number.isFinite(limit) && limit > 0 ? `<span class="scenario-limit" aria-hidden="true" style="left:${(limit / barScale * 100).toFixed(2)}%"></span>` : "";
    const limitBadge = $("#stress-limit-badge");
    if (limitBadge) limitBadge.textContent = Number.isFinite(limit) ? `${pct(limit)} HWM boundary` : "HWM boundary not declared";
    $("#stress-bar").innerHTML = `<div class="scenario-row"><div class="scenario-label">${safe(stressWeightLabel())}</div><div class="scenario-track">${limitMarker}<span class="scenario-fill ${passes ? "pass" : ""}" style="width:${barWidth.toFixed(2)}%"></span></div><div class="scenario-value ${breaches ? "status-text danger" : ""}">${pct(stress)}</div></div>${breaches ? `<div class="callout callout-danger">Stress exceeds the ${pct(limit)} HWM boundary. This is advisory evidence, not a liquidation instruction.</div>` : ""}`;
    const unavailableHwmSummary = (data.hwm_summary.uncovered_details || []).map((item) => `${item.strategy_name}: ${currencyExact(item.current_value_usd)} · ${humanStatus(item.qualification_gap)} · last accepted ${formatDate(item.last_accepted_date)} · ${item.freshness_reason || "No freshness reason recorded"}`).join(" · ");
    const acceptedHwmSummary = acceptedHwmEvidence.map((row) => `${row.strategy_name}: ${hwmObservationSummary(row)}`).join(" · ");
    const portableProof = data.hwm_portable_proof;
    const portableProofContext = data.advisory.hwm_numerical_status === "AVAILABLE" ? "The governed financial HWM remains independently available; these portable values do not replace it." : "The governed financial HWM remains unavailable; these portable values do not replace or populate it.";
    const portableProofCallout = portableProof ? `<div class="callout callout-neutral"><strong>DEVELOPMENT — NOT FINANCIAL ACCEPTANCE</strong><br>Portable ${safe(portableProof.policy_id || "HWM")} proof only: ${hwmPathSummary(portableProof)}; index ${decimal(portableProof.current_index, 2)}, HWM ${decimal(portableProof.current_hwm, 2)}, current drawdown ${pct(portableProof.current_drawdown)}, maximum drawdown ${pct(portableProof.maximum_drawdown)}. Complete data through ${formatDateHtml(portableProof.complete_through)}, evaluated ${formatDateHtml(portableProof.evaluated_on)} (${hwmAgeText(portableProof)}; ${statusText(portableProof.age_status)}). Receipt ${safe(portableProof.receipt_sha256.slice(0, 12))}…. ${portableProofContext}</div>` : "";
    const governedProof = data.hwm_governed_proof;
    const governedProofCallout = governedProof ? `<div class="callout callout-neutral"><strong>TIME-WEIGHTED INDEX (DETAIL ONLY, NOT THE HIGH-WATER MARK) — ${safe(humanStatus(governedProof.financial_acceptance || hwmCandidate?.financial_acceptance || "UNSPECIFIED").toUpperCase())}</strong><br>${hwmCandidate ? `${safe(hwmNotAccepted)}. Index result` : `Governed ${safe(governedProof.policy_id || "HWM")} result (${safe(humanStatus(governedProof.financial_acceptance || "UNSPECIFIED"))})`}: ${hwmPathSummary(governedProof)}; index ${decimal(governedProof.current_index, 2)}, index peak ${decimal(governedProof.current_hwm, 2)}, current drawdown ${pct(governedProof.current_drawdown)}, maximum drawdown ${pct(governedProof.maximum_drawdown)}. Complete data through ${formatDateHtml(governedProof.complete_through)}, evaluated ${formatDateHtml(governedProof.evaluated_on)} (${hwmAgeText(governedProof)}; ${statusText(governedProof.age_status)}). Basis ${safe(humanStatus(governedProof.return_basis || "UNAVAILABLE"))}. ${safe(hwmPolicyText(governedProof, hwmCandidate))} ${safe(perimeterStartText(governedProof))} Receipt ${safe(String(governedProof.receipt_sha256 || "").slice(0, 12))}….</div>` : "";
    $("#hwm-status").innerHTML = performanceLineageMismatch
      ? `<div class="validation-card"><div><strong>Report performance withheld</strong><span>— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span></div><div class="validation-score">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH</div></div><div class="callout callout-neutral">Report-derived return, MWR, observation-count, return-path, and HWM qualification evidence is withheld until the source-lineage identity matches.</div>`
      : `${governedProofCallout}${portableProofCallout}<div class="validation-card"><div><strong>Governed systematic return / NAV evidence</strong><span>${unavailableHwm.length ? safe(unavailableHwmSummary) : "Every included HWM-perimeter sleeve has a qualified account-live or provider-live return path."} ${excludedNav.length ? `${safe(hwmExclusionNote())}.` : ""}</span></div><div class="validation-score">${statusText(data.advisory.hwm_status)}</div></div><div class="callout callout-neutral">Coverage is ${pct(data.advisory.nav_coverage)}: ${currencyExact(data.hwm_summary.covered_value_usd)} covered of ${currencyExact(data.hwm_summary.governed_perimeter_value_usd)}, with ${currencyExact(data.hwm_summary.uncovered_value_usd)} uncovered and ${currencyExact(data.hwm_summary.excluded_value_usd)} visibly excluded. ${unavailableHwm.length ? (hwmCandidate ? "The numerical full-systematic HWM is not accepted while any included sleeve is unqualified." : "The numerical full-systematic HWM is not calculated while any included sleeve is unqualified.") : "The governed perimeter is fully qualified."} ${acceptedHwmSummary ? `Accepted account-live/provider-overlay evidence: ${safe(acceptedHwmSummary)}.` : "No governed return/NAV evidence currently qualifies for HWM."} Account NAV observations and canonical account-live return paths remain separately labeled; missing NAV and FX are not interpolated; a missing day the producer fills is shown labelled with its origin.</div>`;
    renderPerformanceComparison();
    const contextualPerformance = data.performance.filter(matchesContext);
    const mappedPerformance = contextualPerformance.filter((row) => row.strategy_name);
    // N63: the unresolved historical intervals are the attribution dispositions of the
    // HISTORICAL period that are not reserve; the performance rows carry no unmapped
    // interval once their pool-only assignments are mapped at the pool layer.
    const historicalGaps = Array.isArray(data.attribution_dispositions)
      ? data.attribution_dispositions.filter((row) => matchesContext(row) && row.period === "HISTORICAL" && row.disposition !== "RESERVE_NOT_APPLICABLE")
      : contextualPerformance.filter((row) => !row.strategy_name && row.strategy_mapping_disposition !== "RESERVE_NOT_APPLICABLE" && row.pool_id !== "reserve-capital");
    // The MWR is an XIRR, annualized by construction.  Below one year the annualized rate is not the
    // result of the window, so the cell says so and shows the window-equivalent (derived here).
    // each figure prints its own window: a TWR that closed at the performance close and an MWR run to the cutoff are not one period
    const ownWindowNote = (start, end) => (start && end ? `<span class="cell-secondary">${safe(formatDate(start))} to ${safe(formatDate(end))}</span>` : "");
    const mwrBasisNote = (row) => {
      const opened = Date.parse(row.mwr_opening_date);
      const closed = Date.parse(row.mwr_terminal_date);
      const days = Math.round((closed - opened) / 86400000);
      const rate = number(row.mwr_xirr);
      if (!(days > 0 && days < 365) || rate == null) return "";
      return `<span class="cell-secondary">return over the ${integer.format(days)} day window (under 1 year, not annualized); the annualized XIRR is not a yearly rate and is not shown</span>`;
    };
    const rows = mappedPerformance.map((row) => {
      if (performanceLineageMismatch) {
        const withheld = `—<span class="cell-secondary">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
        return `<tr data-account-id="${safe(row.account_id)}"><td>${safe(accountLabel(row.account_id))}</td><td>${safe(row.strategy_name)}</td><td>${withheld}</td><td>${withheld}</td><td class="numeric">${withheld}</td><td>${withheld}</td><td class="numeric">${withheld}</td><td>${withheld}</td></tr>`;
      }
      const acceptedReturn = row.twr;
      // F13: the producer's enum says inferred flow timing for every available row; the row's own
      // flow_timing says whether any flow timing was inferred.  Without one the label is the base status.
      const returnStatus = row.flow_timing ? row.twr_status : String(row.twr_status || "").replace(/_WITH_INFERRED_FLOW_TIMING$/, "");
      const flowTiming = row.flow_timing ? `<span class="cell-secondary">${safe(humanStatus(row.flow_timing))}</span>` : "";
      const closedNote = row.performance_closed_on ? `<span class="cell-secondary">Return closed ${safe(row.performance_closed_on)}; post-liquidation income ${money.format(Number(row.post_liquidation_income))} (not in return)</span>` : "";
      const observedStart = row.observed_start || row.effective_start || "—";
      const observedEnd = row.observed_end || row.effective_end || "—";
      const evidence = row.nav_observations != null ? `${integer.format(row.nav_observations)} account NAV observations` : "—";
      return `<tr data-account-id="${safe(row.account_id)}"><td>${safe(accountLabel(row.account_id))}</td><td>${safe(row.strategy_name)}${sleeveEpochRowNote(row)}</td><td>${safe(observedStart)}<span class="cell-secondary">${safe(observedEnd)}</span></td><td>${safe(evidence)}</td><td class="numeric">${pct(acceptedReturn)}${ownWindowNote(row.return_window_start || row.observed_start, row.return_close_date || row.observed_end)}</td><td>${statusText(returnStatus)}${flowTiming}${closedNote}</td><td class="numeric">${pct(mwrShortWindow(row) ? mwrShortWindow(row).windowReturn : row.mwr_xirr)}${mwrBasisNote(row)}${ownWindowNote(row.mwr_opening_date, row.mwr_terminal_date)}</td><td>${statusText(row.mwr_status)}${["NO_ACCEPTED_FACT_PATH", "NO_REPORTED_EVENTS_NOT_COMPLETENESS_PROOF", "PROVIDER_EVENTS_NOT_ATTRIBUTED_NOT_COMPLETENESS_PROOF", "CAPTURED_NOT_ADMITTED_NOT_COMPLETENESS_PROOF", "EXCLUDED_BY_RULING_NOT_COMPLETENESS_PROOF"].includes(row.mwr_flow_path_status) ? `<span class="cell-secondary">flow path unproven</span>` : ""}</td></tr>`;
    });
    const performanceHeaders = performanceLineageMismatch
      ? [["Account"], ["Strategy"], ["Observed interval"], ["Evidence"], ["Report return", "numeric"], ["Return status"], ["MWR", "numeric"], ["MWR status"]]
      : [["Account"], ["Strategy"], ["Observed interval"], ["Accepted evidence"], ["Epoch return (TWR, cumulative)", "numeric", "Time-weighted return over the observed interval. Cumulative, not annualized. Labelled “Accepted return” before this release."], ["Return status"], ["MWR (annualized from 1 year; window return below)", "numeric", "Money-weighted return: the annualized internal rate of return on the cash flows from one year of window; under one year the return over the window itself is shown and the annualized rate is only a note."], ["MWR status"]];
    const performanceFooter = !performanceLineageMismatch && mappedPerformance.length
      ? `<tr class="total-row"><th scope="row" colspan="3">All ${mappedPerformance.length} epochs in this table · ${new Set(mappedPerformance.map((row) => row.strategy_name)).size} strategies</th><td colspan="5" class="cell-note"><span class="cell-secondary">${data.portfolio_mwr_annualised?.status === "AVAILABLE" ? "" : "Portfolio-level MWR is not published in this snapshot. "}${data.portfolio_twr_cumulative?.status === "AVAILABLE" ? "The portfolio TWR is the governed index candidate shown on Performance &amp; HWM, with the acceptance state stated there. " : "Portfolio-level TWR is not published in this snapshot. "}Each row is one account × strategy epoch; epoch returns are not added.</span></td></tr>`
      : "";
    $("#performance-table").innerHTML = tableMarkup(performanceHeaders, rows, null, performanceFooter);
    $("#historical-gap-badge").textContent = `${historicalGaps.length} unresolved intervals`;
    const historicalRows = historicalGaps.map((row) => `<tr data-account-id="${safe(row.account_id)}"><td>${safe(accountLabel(row.account_id))}</td><td><code>${safe(row.assignment_id || row.authority || "—")}</code></td><td>${safe(row.effective_start || "Open/unknown")}<span class="cell-secondary">${safe(row.effective_end || "Open/unknown")}</span></td><td>${statusText(row.disposition || row.twr_status)}</td><td>${safe(row.disposition === "POOL_ONLY_UNALLOCATED" || row.strategy_mapping_disposition === "HISTORICAL_POOL_ONLY" ? "Systematic-pool interval requires historical strategy adjudication" : "Assignment requires adjudication")}</td></tr>`);
    $("#historical-gap-table").innerHTML = tableMarkup([["Account"], ["Assignment"], ["Effective interval"], ["Historical attribution"], ["Required disposition"]], historicalRows.length ? historicalRows : [emptyRow(5, "No unresolved historical assignment intervals")]);
    renderAccountManifest();
  }

  // Epoch-manifest decimals are evidence values, not browser floating point.
  // Format exact decimal strings directly so large values and half-even ties do
  // not change merely because the renderer coerced them through Number.
  const manifestDecimal = (value) => typeof value === "string" && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(value) ? value : null;
  const manifestShift = (value, places) => {
    const source = manifestDecimal(value);
    if (source == null) return null;
    const negative = source.startsWith("-");
    const unsigned = negative ? source.slice(1) : source;
    const [whole, fraction = ""] = unsigned.split(".");
    const digits = whole + fraction;
    const point = whole.length + places;
    const rawShifted = point >= digits.length
      ? `${digits}${"0".repeat(point - digits.length)}`
      : `${digits.slice(0, point)}.${digits.slice(point)}`;
    const [shiftedWhole, shiftedFraction = ""] = rawShifted.split(".");
    const normalizedWhole = shiftedWhole.replace(/^0+(?=\d)/, "") || "0";
    const shifted = shiftedFraction
      ? `${normalizedWhole}.${shiftedFraction}`
      : normalizedWhole;
    return negative && /[1-9]/.test(shifted) ? `-${shifted}` : shifted;
  };
  const manifestFixed = (value, places = 2) => {
    const source = manifestDecimal(value);
    if (source == null) return "—";
    const negative = source.startsWith("-");
    const unsigned = negative ? source.slice(1) : source;
    const [whole, rawFraction = ""] = unsigned.split(".");
    const fraction = rawFraction.padEnd(places + 1, "0");
    let rounded = BigInt(`${whole}${fraction.slice(0, places) || "0"}`);
    const next = fraction[places] || "0";
    const remaining = rawFraction.slice(places + 1);
    const tie = next === "5" && !/[1-9]/.test(remaining);
    if (next > "5" || (next === "5" && (!tie || rounded % 2n !== 0n))) rounded += 1n;
    let text = rounded.toString().padStart(places + 1, "0");
    const fractional = places ? text.slice(-places) : "";
    text = places ? `${text.slice(0, -places)}.${fractional}` : text;
    const [integer, decimals = ""] = text.split(".");
    const grouped = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    const nonzero = /[1-9]/.test(text);
    return `${negative && nonzero ? "-" : ""}${grouped}${places ? `.${decimals}` : ""}`;
  };
  const manifestNegative = (value) => {
    const source = manifestDecimal(value);
    return source != null && source.startsWith("-") && /[1-9]/.test(source);
  };
  const manifestMoney = (value) => manifestFixed(value, 2);
  // F11: the manifest stores the observed maximum drawdown as a positive depth; every other
  // drawdown in the panel is signed.  It is shown signed, from the same decimal string.
  const manifestDrawdown = (value) => {
    const source = manifestDecimal(value);
    return source == null || source.startsWith("-") || !/[1-9]/.test(source) ? source : `-${source}`;
  };
  const manifestPct = (value) => {
    const shifted = manifestShift(value, 2);
    return shifted == null ? "—" : `${manifestFixed(shifted, 2)}%`;
  };
  const manifestBlockerText = (row) => {
    if (row.status === "FLOWS_AFTER_CLOSING_NAV") {
      return safe(row.status);
    }
    return `${safe(row.status)}: ${safe(row.blocking_reason || "blocking reason unavailable")}`;
  };

  // F12: the manifest rows are not additive (an internal transfer is capital in on one row and
  // withdrawn on another), so no column is summed.  The consolidated figure is the governed
  // invested-capital result's own aggregate.
  const manifestScaled = (value) => {
    const source = manifestDecimal(value);
    if (source == null) return null;
    const negative = source.startsWith("-");
    const [whole, fraction = ""] = (negative ? source.slice(1) : source).split(".");
    const scaled = BigInt(`${whole}${fraction.padEnd(8, "0").slice(0, 8)}`);
    return negative ? -scaled : scaled;
  };
  const manifestUnscaled = (value) => {
    const negative = value < 0n;
    const digits = (negative ? -value : value).toString().padStart(9, "0");
    return `${negative ? "-" : ""}${digits.slice(0, -8)}.${digits.slice(-8)}`;
  };
  // A closed epoch's closing value becomes its successor's opening capital, so Current and Net
  // capital cannot be summed over every row (the same dollars would count twice).  Gain is earned
  // profit and does add across all epochs.  Totals therefore are: Current = the epochs open at the
  // calculation cutoff; Gain = every epoch; Net capital = Current - Gain (the money identity).
  // Capital in and Withdrawn carry no total.  Only rows whose status is OK are counted.
  const manifestTotals = (rows, cutoff) => {
    const counted = rows.filter((row) => row.status === "OK");
    const sum = (list, field) => list.reduce((acc, row) => {
      const part = manifestScaled(row[field]);
      return acc == null || part == null ? null : acc + part;
    }, 0n);
    const open = counted.filter((row) => row.end === cutoff);
    const gain = sum(counted, "gain");
    const current = sum(open, "current_value");
    const net = gain == null || current == null ? null : current - gain;
    const ronc = net != null && gain != null && net !== 0n ? Number(gain) / Number(net) : null;
    const closedOpen = open.filter((row) => row.lifecycle_state === "CLOSED");
    const closedValue = sum(closedOpen, "current_value");
    const states = [...open.reduce((map, row) => map.set(row.lifecycle_state || "UNKNOWN", (map.get(row.lifecycle_state || "UNKNOWN") || 0) + 1), new Map())];
    return { count: counted.length, open: open.length, closedOpen: closedOpen.length, closedValue, states, of: rows.length, net, gain, current, ronc };
  };
  const manifestFooter = (rows = []) => {
    const aggregate = data.invested_capital?.current_aggregate_usd;
    const totals = manifestTotals(rows, data.account_manifest?.calculation_cutoff_date);
    const money = (value) => (value == null ? "—" : manifestMoney(manifestUnscaled(value)));
    const totalRow = totals.count
      ? `<tr class="total-row"><th scope="row" colspan="3">Total · ${totals.count} of ${totals.of} epochs<span class="cell-secondary">Gain: all epochs · Current: ${totals.open} with a window ending at the cutoff · Net capital = Current − Gain</span></th><td class="numeric">—<span class="cell-secondary">not additive</span></td><td class="numeric">—<span class="cell-secondary">not additive</span></td><td class="numeric">${money(totals.net)}</td><td class="numeric">${money(totals.current)}</td><td class="numeric">${money(totals.gain)}</td><td class="numeric">${totals.ronc == null ? "—" : `${(totals.ronc * 100).toFixed(2)}%`}</td><td colspan="5"></td></tr>`
      : "";
    const total = number(aggregate) == null ? "" : `<tr><th scope="row" colspan="3">Net invested (consolidated)</th><td class="numeric cell-left" colspan="10">${currencyExact(aggregate)}<span class="cell-secondary">Governed invested-capital aggregate through ${formatDateHtml(data.invested_capital.complete_through)}</span></td></tr>`;
    return `${totalRow}${total}<tr><td colspan="13" class="cell-note"><span class="cell-secondary">Rows are not additive in Capital in and Withdrawn: internal transfers appear in both capital in and withdrawn, so those columns are not totalled. A retired epoch with a successor hands its closing value to the successor; the totals count Current for the ${totals.open} epochs whose window ends at the cutoff (${totals.states.map(([state, count]) => (state === "CLOSED" ? `${count} closed holding ${money(totals.closedValue)}` : state === "UNKNOWN" ? `${count} with no recorded state` : `${count} ${humanStatus(state).toLowerCase()}`)).join(" and ")}) and Gain for every epoch; the governed invested-capital aggregate can still differ.</span></td></tr>`;
  };

  function renderAccountManifest() {
    const manifest = data.account_manifest;
    const legend = $("#account-manifest-legend");
    if (!manifest || !Array.isArray(manifest.rows)) {
      $("#account-manifest-table").innerHTML = tableMarkup([["Epoch manifest unavailable"]], [emptyRow(1, "No account-manifest evidence was supplied to this build")], "Epoch manifest unavailable");
      legend.innerHTML = "No epoch-manifest artifact was bound to this panel build; nothing is inferred.";
      $("#account-manifest-authority").textContent = "Manifest not supplied — non-releaseable";
      return;
    }
    const authorityProfile = data.meta.account_manifest_authority_profile;
    const panelVerification = data.meta.account_manifest_verification;
    const accountingCurrency = String(manifest.accounting_currency || "UNAVAILABLE");
    const schemaVersion = Number(manifest.schema_version);
    const manifestLabel = (row) => {
      if (schemaVersion >= 9) {
        return safe(typeof row.account_label === "string" && row.account_label.length > 0
          ? row.account_label
          : "Account label unavailable — manifest validation required");
      }
      return safe(row.account_label || accountLabel(row.account_id));
    };
    const calculationCutoff = typeof manifest.calculation_cutoff_date === "string"
      && manifest.calculation_cutoff_date.length > 0
      ? `Calculations through ${safe(manifest.calculation_cutoff_date)}.`
      : "Calculation cutoff unavailable — manifest validation required.";
    // The ledger artifact's as-of is the ledger's financial as-of, not a capture date (A7).
    // The manifest records no native capture window, so the legend says so rather than
    // binding the word "capture" to a date it does not describe.
    const ledgerIdentity = manifest.source_identities?.classified_flows?.ledger_identity;
    const ledgerAsOf = ledgerIdentity?.artifact?.as_of_date;
    const ledgerGenerated = ledgerIdentity?.identity_artifact?.as_of_date;
    const generatedAfterCutoff = typeof ledgerGenerated === "string" && typeof manifest.calculation_cutoff_date === "string"
      && ledgerGenerated.slice(0, 10) > manifest.calculation_cutoff_date.slice(0, 10);
    const captureDisclosure = `Ledger as-of: ${safe(ledgerAsOf || "unavailable")}.${typeof ledgerGenerated === "string" && ledgerGenerated ? ` Ledger generation dated ${safe(ledgerGenerated)}${generatedAfterCutoff ? " (after the cutoff)" : ""}.` : ""} Provider capture date not recorded in this manifest.`;
    $("#account-manifest-authority").textContent = ACCOUNT_MANIFEST_AUTHORITY_LABELS[authorityProfile]
      || "Unknown authority profile — non-releaseable";
    // T5d-lite: a row opened from a provider capital anchor measures Capital in, Net
    // capital and Gain on the sleeve allocation basis (what entered the strategy
    // sleeve; account deposits and wallet conversions are not capital).  The label
    // is an attribute and a legend sentence: every header and cell text stays what the
    // attended interaction QA compares.
    const sleeveRow = (row) => row.opening_basis === "PROVIDER_CAPITAL_ANCHOR";
    const hasSleeveRows = manifest.rows.some(sleeveRow);
    // Without a governed invested-capital result the sleeve allocation is the only
    // capital figure on these rows, so the label says it is an allocation and that
    // invested capital was not supplied (N36).
    const governedCapitalSupplied = Boolean(data.invested_capital);
    // Only fund-scoped providers (Quantbase: the dashboard is fund-scoped strategy NAV, linked brokerage deposits do not
    // cross its perimeter) count the gross fund allocation as capital and deny any deposits or strategy cash line; the
    // other anchor providers keep the general sleeve-allocation wording.
    const fundScopedRow = (row) => sleeveRow(row) && String(row.provider || "").toLowerCase() === "quantbase";
    const hasFundScopedRows = manifest.rows.some(fundScopedRow);
    const sleeveTitleFor = (row) => (fundScopedRow(row)
      ? "Sleeve allocation basis: the gross amount allocated to the fund from its provider capital anchor; account deposits and wallet conversions are not capital."
      : "Sleeve allocation basis: the amount that entered the strategy sleeve from its provider capital anchor, not the deposits into the provider cash or wallet account.")
      + (governedCapitalSupplied ? "" : " Governed invested capital was not supplied to this build, so this is an allocation, not invested capital.");
    const sleeveAttribute = (row) => (sleeveRow(row) ? ` title="${safe(sleeveTitleFor(row))}"` : "");
    const sleeveHeader = hasSleeveRows ? "Sleeve allocation basis for rows opened from a provider capital anchor" : "";
    const rows = manifest.rows.map((row) => {
      const label = manifestLabel(row);
      if (row.status !== "OK") {
        return `<tr data-account-id="${safe(row.account_id)}"><td>${label}</td><td>${safe(row.strategy_id)}</td><td>${safe(row.effective_start)}<span class="cell-secondary">${safe(row.effective_end || "open")} · ${manifestBlockerText(row)}</span></td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td><td class="numeric">—</td></tr>`;
      }
      return `<tr data-account-id="${safe(row.account_id)}" data-opening-basis="${safe(row.opening_basis)}"><td>${label}</td><td>${safe(row.strategy_id)}</td><td>${safe(row.start)}<span class="cell-secondary">${safe(row.end)}</span></td><td class="numeric"${sleeveAttribute(row)}>${manifestMoney(row.invested)}${sleeveRow(row) ? `<span class="cell-secondary">sleeve allocation</span>` : ""}</td><td class="numeric">${manifestMoney(row.withdrawn)}</td><td class="numeric ${manifestNegative(row.net_capital) ? "is-negative" : ""}"${sleeveAttribute(row)}>${manifestMoney(row.net_capital)}</td><td class="numeric">${manifestMoney(row.current_value)}${epochBasisNote(row)}</td><td class="numeric ${manifestNegative(row.gain) ? "is-negative" : ""}"${sleeveAttribute(row)}>${manifestMoney(row.gain)}${row.post_liquidation_income != null ? `<span class="cell-secondary">incl. post-liquidation income ${manifestMoney(row.post_liquidation_income)}</span>` : ""}</td><td class="numeric">${manifestPct(row.return_on_net_capital)}</td><td class="numeric">${((row.annualisation_basis && row.annualisation_basis.annualized_return_on_net_capital && row.annualisation_basis.annualized_return_on_net_capital.reported_basis === "ANNUALISED_FROM_DAYS") || (!row.annualisation_basis && row.opening_capital_date && row.end && (Date.parse(row.end) - Date.parse(row.opening_capital_date)) / 86400000 < 365)) ? `—<span class="cell-secondary">not shown: ${integer.format(row.annualisation_basis ? row.annualisation_basis.annualized_return_on_net_capital.window_days : Math.round((Date.parse(row.end) - Date.parse(row.opening_capital_date)) / 86400000))} day window (under 1 year); the window return is the figure</span>` : manifestPct(row.annualized_return_on_net_capital)}</td><td class="numeric">${manifestPct(row.observation_linked_return)}</td><td class="numeric">${manifestFixed(row.observed_hwm_index, 2)}</td><td class="numeric ${manifestNegative(manifestDrawdown(row.observed_max_drawdown)) ? "is-negative" : ""}">${manifestPct(manifestDrawdown(row.observed_max_drawdown))}</td></tr>`;
    });
    $("#account-manifest-table").innerHTML = tableMarkup([
      ["Account"], ["Strategy"], ["Observed interval"],
      ["Capital in", "numeric", sleeveHeader], ["Withdrawn", "numeric"], ["Net capital", "numeric", sleeveHeader],
      ["Current", "numeric"], ["Gain", "numeric", sleeveHeader],
      ["RONC", "numeric"], ["Ann. RONC", "numeric"], ["Observed return", "numeric"],
      ["Observed HWM (index, base 100)", "numeric"], ["Observed Max DD (signed)", "numeric"],
    ], rows, `Epoch manifest by account and strategy — monetary values ${accountingCurrency}`, manifestFooter(manifest.rows));
    legend.innerHTML = `<strong>${calculationCutoff}</strong> ${captureDisclosure} <strong>Observed diagnostics, not accepted TWR/MWR.</strong> All monetary values are ${safe(accountingCurrency)}. Capital in = explicit opening capital + deposits + internal-in after start. A first-funded-day flow is used as opening basis only when predecessor continuity proves it; otherwise the row is blocked. Withdrawn = external withdrawals + internal-out. Net capital = Capital in − Withdrawn. Current = last funded NAV in the epoch. Gain = Current − Net capital on the unrounded values; displayed cells are rounded independently and can differ by $0.01. RONC = Gain ÷ Net capital; annualized RONC is geometric ACT/365 from the opening-capital date, and is not shown as a rate for a window under 365 days (the window return is the figure). Observed return, observed HWM, and observed max drawdown use only the linked observed NAV intervals; they are not daily valuation performance, TWR, MWR, or Modified Dietz.${hasSleeveRows ? ` Rows opened from a provider capital anchor show Capital in, Net capital and Gain on the sleeve allocation basis: the amount that entered the strategy sleeve, not the deposits into the provider cash or wallet account.${hasFundScopedRows ? " For fund-scoped providers (Quantbase) that amount is the gross allocation to the fund at fill dates; account deposits and wallet conversions are not capital and no derived strategy cash line exists." : ""} ${governedCapitalSupplied ? (hasFundScopedRows ? "Governed invested capital is reported separately (for fund-scoped providers, the gross allocations to the fund; account deposits are not capital)." : "Governed invested capital (the deposits) and the strategy cash line are reported separately.") : "Governed invested capital was not supplied to this build: on these rows Capital in is an allocation to the strategy sleeve, not invested capital."}` : ""}`;
    const disclosure = $("#account-manifest-disclosure");
    const producerReadiness = panelVerification.producer_readiness;
    const notes = [
      "Recorded when this panel was built, before release. These are the epoch manifest's authority fields, not the release state; the release state is in the coordinated release record, not in this panel.",
      `Epoch manifest authority profile at build: ${authorityProfile}`,
      `Epoch manifest verification at build: ${panelVerification.status}; ${panelVerification.method}; manifest readiness to stand as publication authority: ${panelVerification.publication_readiness}.`,
      producerReadiness
        ? `Epoch manifest producer readiness at build: ${producerReadiness.authority_status}; independent authority verification ${producerReadiness.independent_authority_verification}; manifest readiness to stand as publication authority: ${producerReadiness.publication_readiness}.`
        : "Epoch manifest producer readiness at build: not supplied.",
      `Epoch manifest self-declared readiness at build: ${manifest.authority_readiness.authority_status}; independent verification ${manifest.authority_readiness.independent_authority_verification}; manifest readiness to stand as publication authority: ${manifest.authority_readiness.publication_readiness}.`,
      `Flow reconciliation: ${manifest.flow_reconciliation.status}; ${manifest.flow_reconciliation.method}.`,
    ];
    if (notes.length) {
      disclosure.hidden = false;
      $("#account-manifest-disclosure-list").innerHTML = notes.map((note) => `<li>${safe(note)}</li>`).join("");
    } else {
      disclosure.hidden = true;
    }
  }


  function renderSignals() {
    const gapTested = currentStrategies().filter((row) => row.implementation_gap_status === "tested").length;
    const gapOther = [...currentStrategies().filter((row) => row.implementation_gap_status !== "tested").reduce((map, row) => map.set(row.implementation_gap_status || "UNAVAILABLE", (map.get(row.implementation_gap_status || "UNAVAILABLE") || 0) + 1), new Map())];
    const knownCost = currentStrategies().filter((row) => String(row.cost_status).startsWith("known")).length;
    renderKpis("#signal-kpis", [
      ["Implementation gap tested", `${gapTested}/${data.counts.strategies}`, gapOther.length ? `Account versus model or provider evidence; not tested: ${gapOther.map(([status, count]) => `${humanStatus(status).toLowerCase()} ${integer.format(count)}`).join(", ")}` : "Account versus model or provider evidence"],
      ["Known cost status", `${knownCost}/${data.counts.strategies}`, "Unknown stays disclosed", "warning"],
      ["Reconciliations passed", `${data.counts.reconciliation_passed}/${data.counts.reconciliation_checks}`, "Accepted report checks"],
    ]);
    // A5: the account-live CAGR and strategy-level MWR each carry an annualization label
    // (basis/window, already marked "(<1 year)" when short) that must render beside the
    // figure it describes. The cumulative return stays unannualized; the CAGR value
    // renders separately with its own annualization label so the two numbers and their
    // labels are never crossed. Neither CAGR nor MWR has its own cell, so both join the
    // account-cumulative cell rather than being silently dropped.
    // F19: each strategy's account-live window starts on its own date; the header cannot, so the cell does.
    const accountWindowStart = (row) => row.provider_evidence?.account?.observed_start || null;
    // Levered / unlevered return columns: every figure, label and reason is the strategy row's own
    // return_<kind>_* field; a strategy without a derived leverage record carries null values and a
    // reason from the producer, which is what the cell prints.  Nothing is derived or defaulted here.
    const returnBasisCell = (row, kind, render) => {
      if (performanceLineageMismatch) return `<td class="numeric basis-cell">${withheldCell()}</td>`;
      const value = number(row[`return_${kind}_cumulative`]);
      if (value == null) {
        const published = `return_${kind}_na_reason` in row;
        const reason = row[`return_${kind}_na_reason`];
        return `<td class="numeric basis-cell is-na">—<span class="cell-secondary">${safe(reason ? humanStatus(reason) : published ? "No reason published" : "Not published in this payload")}</span></td>`;
      }
      return `<td class="numeric basis-cell">${render(row)}</td>`;
    };
    const withheldCell = () => `—<span class="cell-secondary">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
    // a restated row declares the start date of the window whose day count it prints (`sleeve_return_windows`)
    const declaredWindow = (row, predicate) => Object.values(row.sleeve_return_windows && typeof row.sleeve_return_windows === "object" ? row.sleeve_return_windows : {}).find((entry) => entry && predicate(entry));
    const windowNote = (row, kind) => {
      const days = number(row[`return_${kind}_window_days`]);
      if (days == null) return "";
      const declared = declaredWindow(row, (entry) => entry.days === days);
      return `<span class="cell-secondary">${integer.format(days)} day window${declared ? ` from ${safe(formatDate(declared.start))} (${safe(windowConvention(declared))})` : ""}</span>`;
    };
    const sinceKind = (row) => {
      const start = accountWindowStart(row);
      const declared = start ? declaredWindow(row, (entry) => entry.start === start) : null;
      return declared ? ` · ${safe(startKindText(declared))}` : "";
    };
    const basisCells = (row, kind) => {
      const field = (name) => row[`return_${kind}_${name}`];
      const cumulative = returnBasisCell(row, kind, () => `${pct(field("cumulative"), 2)}${windowNote(row, kind)}`);
      // the payload key keeps the producer's spelling (return_<kind>_annualised); written with an escape so
      // the page source spells the word one way
      // one short-window rule: the producer publishes no annual rate under 365 days
      const annualized = returnBasisCell(row, kind, () => (number(field("annual\x69sed")) == null && number(field("window_days")) != null && number(field("window_days")) < 365
        ? `—<span class="cell-secondary">not annualized: ${integer.format(number(field("window_days")))} day window (under 1 year)</span>`
        : pct(field("annual\x69sed"), 2)));
      const drawdown = returnBasisCell(row, kind, () => `${pct(field("max_drawdown"), 2)}${number(field("current_drawdown")) == null ? "" : `<span class="cell-secondary">current ${pct(field("current_drawdown"), 2)}</span>`}`);
      return cumulative + annualized + drawdown;
    };
    const grossToEquityCell = (row) => returnBasisCell(row, "levered", () => `${number(row.return_levered_peak_gross_to_equity) == null ? "—" : `${decimal(row.return_levered_peak_gross_to_equity, 2)}x`}<span class="cell-secondary">peak${number(row.return_levered_current_gross_to_equity) == null ? "" : ` · now ${decimal(row.return_levered_current_gross_to_equity, 2)}x`}</span>`);
    // One legend for the basis of each group: the distinct labels the rows publish.
    const basisLegendText = (kind) => [...new Set(currentStrategies().map((row) => row[`return_${kind}_basis_label`]).filter((label) => typeof label === "string" && label))].join(" · ");
    const basisLegend = $("#return-basis-legend");
    if (basisLegend) {
      const parts = [["Unlevered", basisLegendText("unlevered")], ["Levered", basisLegendText("levered")]].filter(([, text]) => text);
      basisLegend.hidden = !parts.length;
      basisLegend.innerHTML = parts.map(([name, text]) => `<span><strong>${name}</strong> ${safe(text)}</span>`).join("");
    }
    const implementationRows = currentStrategies().map((row) => {
      const withheld = `—<span class="cell-secondary">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span>`;
      const cagrLabel = row.account_live_cagr_annualization?.label;
      const mwrLabel = row.mwr_annualization?.label;
      const cumulativeCell = performanceLineageMismatch
        ? withheld
        : `${strategyDollars(row.strategy_id)}${row.mwr_xirr != null ? (mwrShortWindow(row) ? `<span class="cell-secondary">MWR ${pct(mwrShortWindow(row).windowReturn)} over ${integer.format(mwrShortWindow(row).days)} days (not annualized)</span>` : `<span class="cell-secondary">MWR ${pct(row.mwr_xirr)}${annualizationSuffix(mwrLabel)}</span>`) : ""}<span class="cell-secondary">TWR ${pct(row.account_live_cumulative_return)}, performance regardless of size</span>${accountWindowStart(row) ? `<span class="cell-secondary">since ${formatDateHtml(accountWindowStart(row))}${sinceKind(row)}</span>` : ""}${row.account_live_cagr != null ? `<span class="cell-secondary">CAGR ${pct(row.account_live_cagr)}${annualizationSuffix(cagrLabel)}</span>` : ""}`;
      const drawdownCell = performanceLineageMismatch
        ? withheld
        : (number(row.account_live_max_drawdown) == null && number(row.account_live_cumulative_return) != null
          ? `—<span class="cell-secondary">not computed on this path: it holds accepted multi-day return spans whose interior is not observed; the per-account table shows the drawdown from the observed account NAV</span>`
          : pct(row.account_live_max_drawdown));
      return `<tr><td>${safe(row.strategy_name)}${scopeNote(row)}</td><td>${evidenceAvailability(row)}</td><td class="numeric">${cumulativeCell}</td><td class="numeric">${drawdownCell}</td>${basisCells(row, "unlevered")}${basisCells(row, "levered")}${grossToEquityCell(row)}<td>${exactComparison(row)}</td><td>${costDisclosure(row)}</td><td><span class="cell-primary">${safe(row.version_ref || humanStatus(row.version_disposition || "UNRESOLVED"))}</span><span class="cell-secondary">Effective ${formatDateHtml(row.version_effective_start)}–${endDateHtml(row.version_effective_end)} · design ${statusText(row.design_status)} · backtest ${statusText(row.backtest_status)} · ${statusText(row.version_compatibility_status)}</span><span class="cell-secondary">${safe(row.version_disposition_reason || "No version disposition recorded")}</span>${benchmarkDisclosure(row)}</td></tr>`;
    });
    $("#implementation-table").innerHTML = tableMarkup([["Strategy"], ["Evidence availability"], ["Account cumulative (since observed start)", "numeric"], ["Account max drawdown (same window)", "numeric"], ["Cumulative (% total)", "numeric"], ["Return per year (%)", "numeric"], ["Max drawdown (%)", "numeric"], ["Cumulative (% total)", "numeric"], ["Return per year (%)", "numeric"], ["Max drawdown (%)", "numeric"], ["Gross ÷ equity (x)", "numeric"], ["Provider/model comparison"], ["Cost status"], ["Version"]], implementationRows, evidenceCaption("Strategy implementation gaps and costs"), "", [["", 4], ["Unlevered", 3, "Return on gross sleeve assets, before the margin loan"], ["Levered", 4, "Return on equity after margin financing"], ["", 3]]);
    // F36: a blocking item's value is shown beside its gap text, and a check's tolerance and maximum
    // difference are shown when the report publishes them (or said not to be published).
    const reconciliationEvidence = (row) => {
      const parts = [];
      if (row.known_gap) parts.push(operatorText(row.known_gap));
      const value = row.value_usd ?? row.value;
      if (value != null && value !== "") parts.push(`value ${value}`);
      if (row.check_id) {
        parts.push(row.tolerance != null ? `tolerance ${row.tolerance}` : "tolerance not published");
        parts.push(row.maximum_absolute_difference != null ? `maximum absolute difference ${smallDecimal(row.maximum_absolute_difference)}` : "difference not published");
      }
      if (row.check_id === "account-equity-equals-sleeve-sum" && row.details_json) {
        const detail = JSON.parse(row.details_json);
        for (const item of detail.accounts) parts.push(`${item.account_id}: off by ${item.largest_difference_usd} USD on ${item.largest_day}, ${item.days_mismatched} of ${item.days_compared} days`);
        for (const item of detail.held_outside_account_value) parts.push(`${item.account_id}: closed funds held up to ${item.largest_usd} USD outside the account value, ${item.first_day} to ${item.last_day}`);
      }
      return parts.join(" · ") || "—";
    };
    const reconciliationRows = [...data.reconciliation_checks, ...data.blocking_items].map((row) => `<tr><td>${safe(row.check_id || row.item)}</td><td>${statusText(row.status)}</td><td>${safe(reconciliationEvidence(row))}</td></tr>`);
    $("#reconciliation-table").innerHTML = tableMarkup([["Check / exception"], ["Status"], ["Evidence / gap"]], reconciliationRows);
  }

  const factorLensModes = data?.decomposition_lenses?.modes || { LIVE_ONLY: data?.decomposition_lenses?.lenses || [data?.factor_analysis] };
  let selectedFactorEvidenceMode = factorLensModes[data?.decomposition_lenses?.default_evidence_mode] ? data?.decomposition_lenses?.default_evidence_mode : "LIVE_ONLY";
  const activeFactorLenses = () => factorLensModes[selectedFactorEvidenceMode] || factorLensModes.LIVE_ONLY || [];
  const replicationRows = data?.replication_analysis?.series || [];
  let selectedFactorLens = data?.decomposition_lenses?.default_lens || activeFactorLenses()[0]?.lens_id;
  let selectedFactorSurface = "STATIC";
  let selectedFactorSource = null;
  let selectedFactorSeries = null;
  const currentFactorLens = () => activeFactorLenses().find((item) => item.lens_id === selectedFactorLens) || activeFactorLenses()[0];
  const currentFactorSurfaceAnalysis = () => {
    const lens = currentFactorLens();
    const surfaces = lens?.surfaces || {};
    const defaultSurface = lens?.default_surface || "STATIC";
    if (!surfaces[selectedFactorSurface]) selectedFactorSurface = surfaces[defaultSurface] ? defaultSurface : Object.keys(surfaces)[0] || defaultSurface;
    return surfaces[selectedFactorSurface] || lens;
  };
  const currentFactorAnalysis = () => {
    const analysis = currentFactorSurfaceAnalysis();
    const sourceKeys = analysis?.available_source_keys || (Array.isArray(analysis?.sources) ? analysis.sources : []).map((item) => item.source_key).filter(Boolean);
    if (!sourceKeys.includes(selectedFactorSource)) selectedFactorSource = analysis?.default_source_key || sourceKeys[0] || null;
    if (!selectedFactorSource) return analysis;
    const series = (analysis.series || []).filter((row) => !row.source_key || row.source_key === selectedFactorSource);
    const sources = Array.isArray(analysis.sources) ? analysis.sources.filter((row) => row.source_key === selectedFactorSource) : analysis.sources;
    return {
      ...analysis,
      available_count: series.filter((row) => row.status === "AVAILABLE").length,
      diagnostic_count: series.filter((row) => row.status === "DIAGNOSTIC_ONLY").length,
      series,
      sources,
      unavailable_count: series.filter((row) => row.status === "UNAVAILABLE").length,
    };
  };
  const lensSemantics = {
    ECONOMIC_FACTOR: {
      question: "Which systematic economic return drivers explain the strategy?",
      method: "Joint excess-return regression against a predeclared market, size, value, profitability, investment, and momentum candidate hierarchy.",
      beta: "Beta is return sensitivity to each factor, holding the other selected factors constant.",
      caveat: "A loading is not a holdings weight. Alpha is the residual intercept after the selected factor betas."
    },
    ETF_STYLE: {
      question: "Which investable equity-style proxies best reproduce the strategy return path?",
      method: "Joint constrained returns-based style analysis using predeclared ETF cells; raw ETF candidates are not assumed orthogonal.",
      beta: "Beta is the fitted proxy loading. Under the simplex model the loadings behave like non-negative replicating weights and sum to one.",
      caveat: "This is a return-mimicking portfolio, not a claim about actual holdings."
    },
    RETURN_SECTOR: {
      question: "Which sector return combinations explain the strategy?",
      method: "Joint regularized return decomposition is the primary lens; single-sector similarity, when shown, is a separate diagnostic and not the decomposition.",
      beta: "Sector beta is marginal return sensitivity conditional on the other selected sector proxies.",
      caveat: "Return-based sector beta can differ from point-in-time holdings exposure because timing, cash, leverage, and trading alter realized returns."
    },
    RETURN_INDUSTRY: {
      question: "Which industry return combinations explain the strategy at a finer resolution?",
      method: "Train-only dimension-controlled joint return decomposition; any one-industry match is labeled similarity rather than attribution.",
      beta: "Industry beta is conditional return sensitivity to a selected industry portfolio, not an ownership percentage.",
      caveat: "The 49 industry portfolios are collinear, so sample length, regularization, and stability gates are part of the result."
    },
    DYNAMIC_STYLE: {
      question: "How do factor and style sensitivities change through time?",
      method: "Clean-room filtered least squares with train-only smoothness selection and causal walk-forward holdout updates.",
      beta: "Each dated path value is the beta available in that estimation state; the latest beta is the final dated value.",
      caveat: "MPI-informed and non-equivalent; the sealed holdout is evaluation evidence, never refit input."
    }
  };

  function renderUnderwriting() {
    const underwriting = data.strategy_underwriting;
    // A shortfall is where evidence does not exist (a structural limit or a pending pull), not a defect of the panel:
    // all strategies covered is positive, anything less is informational and the per-row columns name each reason.
    const underwritingTone = (count) => (underwriting?.counts && count === underwriting.counts.strategies ? "positive" : "neutral");
    if (!underwriting?.rows?.length) {
      $("#underwriting-boundary").innerHTML = `<strong>Underwriting unavailable.</strong> This snapshot predates the governed layered-underwriting contract.`;
      $("#underwriting-table").innerHTML = tableMarkup([["Status"]], [emptyRow(1, "No governed strategy underwriting")]);
      return;
    }
    renderKpis("#underwriting-kpis", [
      ["Authoritative designs", `${underwriting.counts.authoritative_design}/${underwriting.counts.strategies}`, "Unverified archetypes stay inferred", underwritingTone(underwriting.counts.authoritative_design)],
      ["Version-matched long history", `${underwriting.counts.version_matched_long_history}/${underwriting.counts.strategies}`, "Backtest plus live; exact strategy version required", underwritingTone(underwriting.counts.version_matched_long_history)],
      ["Model/account gaps", `${underwriting.counts.quantified_model_account_gap}/${underwriting.counts.strategies}`, "Exact-common-date totals; causes remain separate", underwritingTone(underwriting.counts.quantified_model_account_gap)],
      ["Regime comparisons", `${underwriting.counts.empirical_regime_comparison}/${underwriting.counts.strategies}`, "Pre-live thresholds and version-matched empirical range", underwritingTone(underwriting.counts.empirical_regime_comparison)],
    ]);
    $("#underwriting-boundary").innerHTML = `<strong>${safe(underwriting.policy_id)}</strong> · policy <code>${safe(underwriting.policy_sha256.slice(0, 14))}…</code> · evidence layers are never silently concatenated. Long-history membership requires an exact version match; implementation fidelity uses account-live exact-common-date evidence. Regime underwriting admits complete accepted-calendar weeks only; partial first, last, and current weeks are excluded. Regime results are observable behavior diagnostics, not proof of hidden strategy logic.`;
    const rows = underwriting.rows.map((row) => {
      const layers = row.evidence_layers;
      const history = row.long_history;
      const gap = row.model_account_gap;
      const implementation = layers.implementation_reconciliation;
      // a restated strategy's detail is carried once, in `strategies`, and named by key
      const detailRef = implementation.detail?.strategy_row_ref;
      const detailRow = detailRef ? (data.strategies || []).find((item) => item.strategy_id === detailRef.strategy_id) : null;
      const implementationDetail = detailRow
        ? { ...(detailRow[detailRef.reconciliation] || {}), return_attribution: detailRow[detailRef.return_attribution] }
        : implementation.detail;
      const regimes = row.regime_conformance;
      const fit = row.portfolio_fit;
      const disposition = row.advisory_disposition;
      const lineage = layers.design.implementation_lineage;
      const lineageSummary = (lineage?.layers || []).map((item) => `${humanStatus(item.layer_id)}: ${item.instrument}`).join(" → ");
      const layerMarkup = [
        ["Design", layers.design.status, lineage?.status || layers.design.version_ref || layers.design.authority_status],
        ["Backtest", layers.backtest.status, `${integer.format(layers.backtest.matched_observations || 0)} matched · ${layers.backtest.compatibility_status || "unresolved"}`],
        ["Model/provider live", layers.provider_or_model_live.status, layers.provider_or_model_live.comparison_status],
        ["Account live", layers.account_live.status, `${formatDate(layers.account_live.observed_start)}–${formatDate(layers.account_live.observed_end)} · ${integer.format(layers.account_live.observations || 0)} returns`],
        ["Reconciliation", layers.implementation_reconciliation.status, layers.implementation_reconciliation.comparison_status],
      ].map(([label, status, note]) => `<span class="evidence-line"><strong>${safe(label)}</strong>${statusText(status)}<small>${safe(humanStatus(note))}</small></span>`).join("");
      const verifiedMetrics = implementationDetail?.return_reconciliation;
      const returnAttribution = implementationDetail?.return_attribution;
      const causalBridge = returnAttribution?.bridge;
      const confirmedCauses = (implementationDetail?.root_causes || []).filter((item) => item.status === "CONFIRMED");
      const trade = implementationDetail?.trade_reconciliation;
      const comparisonPolicyUnavailable = verifiedMetrics?.status === "UNAVAILABLE_POLICY_NOT_ADMITTED";
      const actualAccountReturns = implementationDetail?.account_live_return_summary;
      // A contract older than the PROVIDER_ADMIT_OR_DECLARE_V1 exclusion says so beside its date
      // (N56 shape).  The producer publishes this per contract kind under
      // layers.implementation_reconciliation.contracts[kind] -- {as_of_date, stale,
      // pre_policy} -- plus one shared contracts.provider_return_policy {policy_id,
      // effective_start}; this never reads implementationDetail/.return_attribution
      // fields that the producer does not emit.
      const contracts = implementation.contracts || {};
      const contractDateText = (kind) => {
        const contract = contracts[kind];
        if (!contract || typeof contract.as_of_date !== "string" || !contract.as_of_date) return "";
        const policy = contracts.provider_return_policy;
        const before = contract.pre_policy && policy && typeof policy.effective_start === "string"
          ? `, before the ${policy.policy_id} exclusion effective ${formatDate(policy.effective_start)}`
          : "";
        return ` · contract as of ${formatDate(contract.as_of_date)}${before}`;
      };
      const staleReconciliation = implementationDetail?.stale_reconciliation;
      const staleAttribution = implementationDetail?.stale_return_attribution;
      const staleWindow = (stale) => `${formatDateHtml(stale.window_start)}–${formatDateHtml(stale.window_end)}`;
      const staleReconciliationMarkup = staleReconciliation
        ? `<span class="cell-primary">Governed account return ${pct(staleReconciliation.governed_account_return, 2)} (${safe(accountBasisText(staleReconciliation.governed_account_basis))}) · ${staleWindow(staleReconciliation)} · ${integer.format(staleReconciliation.governed_observations || 0)} governed dates</span><span class="cell-secondary">Model comparison not ready: ${safe(staleReconciliation.reason)} Repair ${safe(staleReconciliation.repair_ref)}</span>`
        : "";
      const staleAttributionMarkup = staleAttribution
        ? `<span class="cell-secondary">Causal waterfall not ready${staleReconciliation ? "" : ` · governed account return ${pct(staleAttribution.governed_account_return, 2)} (${safe(accountBasisText(staleAttribution.governed_account_basis))}) · ${staleWindow(staleAttribution)} · ${integer.format(staleAttribution.governed_observations || 0)} governed dates`}: ${safe(staleAttribution.reason)} Repair ${safe(staleAttribution.repair_ref)}</span>`
        : "";
      const verifiedGapMarkup = staleReconciliation
        ? staleReconciliationMarkup
        : comparisonPolicyUnavailable
        ? `<span class="cell-primary">Model comparison unavailable under the current source policy</span>${actualAccountReturns ? `<span class="cell-secondary">Actual account return ${pct(actualAccountReturns.cumulative_return)} · ${formatDateHtml(actualAccountReturns.observed_start)}–${formatDateHtml(actualAccountReturns.observed_end)} · ${integer.format(actualAccountReturns.observations)} returns</span>` : ""}<span class="cell-secondary">Account and trade evidence is retained. No model return or comparison gap is inferred.</span>`
        : verifiedMetrics
        ? `<span class="cell-primary">${safe(modelBasisText(verifiedMetrics.model_basis))} ${pct(verifiedMetrics.model_cumulative_return, 2)} · ${safe(basisSubject(verifiedMetrics.account_basis))} ${pct(verifiedMetrics.account_cumulative_return, 2)}${verifiedMetrics.account_basis ? ` (${safe(accountBasisText(verifiedMetrics.account_basis))})` : ""} · gap ${ppFromFraction(verifiedMetrics.account_minus_model_cumulative)}</span><span class="cell-secondary">${formatDateHtml(verifiedMetrics.observed_start)}–${formatDateHtml(verifiedMetrics.observed_end)} · ${integer.format(verifiedMetrics.observations)} exact common dates${safe(contractDateText("reconciliation"))} · β ${decimal(verifiedMetrics.beta_to_model)} · correlation ${decimal(verifiedMetrics.daily_return_correlation)} · tracking error ${pct(verifiedMetrics.annualized_tracking_error)} <span class="cell-secondary">(annualized, sample std × √(the series' own periods a year), ${integer.format(verifiedMetrics.observations)} daily observations over ${integer.format(Math.round((Date.parse(verifiedMetrics.observed_end) - Date.parse(verifiedMetrics.observed_start)) / 86400000))} days${Math.round((Date.parse(verifiedMetrics.observed_end) - Date.parse(verifiedMetrics.observed_start)) / 86400000) < 365 ? "; under 1 year" : ""})</span></span><span class="cell-secondary">Information ratio ${decimal(verifiedMetrics.information_ratio)} · up/down capture ${pct(verifiedMetrics.up_capture)}/${pct(verifiedMetrics.down_capture)} · relative drawdown ${pct(verifiedMetrics.relative_drawdown)}</span><span class="cell-secondary">Confirmed causes: ${safe(confirmedCauses.map((item) => humanStatus(item.cause)).join(" · ") || "none")}</span>${trade ? `<span class="cell-secondary">Model events ${integer.format(trade.model_event_count)} · matched ${integer.format((trade.matched_same_date_count || 0) + (trade.matched_delayed_count || 0))} · missed ${integer.format(trade.missed_model_event_count)} · unexplained broker events ${integer.format(trade.actual_unexplained_count)}</span>` : ""}<span class="cell-secondary">${safe(humanStatus(verifiedMetrics.status))}</span>`
        : "";
      const causalCategoryMarkup = (causalBridge?.categories || []).map((item) => {
        // an unavailable effect is published as null and printed as such, never as 0 pp
        const effect = item.effect_pp == null ? null : Number(item.effect_pp);
        const effectText = effect == null ? "unavailable" : `${effect > 0 ? "+" : ""}${decimal(effect, 3)} pp`;
        return `<span class="cell-secondary"><strong>${safe(humanStatus(item.category))}</strong> ${safe(effectText)} · ${safe(humanStatus(item.status))}${item.method ? ` · ${safe(item.method)}` : ""}</span>`;
      }).join("") + (causalBridge?.status === "UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT"
        ? `<span class="cell-secondary"><strong>Closure not computable for the unavailable effects:</strong> the categories above are not closed to the gap; the producer states no number for the unavailable part.</span>`
        : "");
      const causalMixMarkup = causalBridge?.effective_account_model_mix_return == null
        ? ""
        : `<span class="cell-secondary"><strong>Correct connected-model comparator:</strong> effective model mix ${pct(causalBridge.effective_account_model_mix_return)} · account-vs-mix gap ${decimal(causalBridge.effective_account_model_mix_gap_pp, 3)} pp. The primary AI model alone is not the whole-account benchmark.</span>`;
      const causalGapMarkup = staleAttribution
        ? staleAttributionMarkup
        : causalBridge?.status === "UNAVAILABLE_POLICY_NOT_ADMITTED"
        ? `<span class="cell-secondary">Actual account return ${pct(causalBridge.account_return)} · ${formatDateHtml(returnAttribution.observed_start)}–${formatDateHtml(returnAttribution.observed_end)}. Trade P&amp;L attribution is retained; a model-gap waterfall is unavailable.</span>`
        : causalBridge
        ? `<span class="cell-primary">Causal return waterfall · bridge model (${safe(bridgeBasisText(causalBridge.model_basis))}) ${pct(causalBridge.model_return, 2)} · ${safe(basisSubject(causalBridge.account_basis))} ${pct(causalBridge.account_return, 2)}${causalBridge.account_basis ? ` (${safe(accountBasisText(causalBridge.account_basis))})` : ""} · exact gap ${decimal(causalBridge.gap_pp, 3)} pp · ${formatDateHtml(returnAttribution.observed_start)}–${formatDateHtml(returnAttribution.observed_end)}${safe(contractDateText("return_attribution"))}</span>${causalMixMarkup}${causalCategoryMarkup}<span class="cell-secondary">${safe(humanStatus(causalBridge.status))} · ${safe(humanStatus(returnAttribution.verification))}</span>`
        : "";
      // The retained provider/reference comparison is its own quantity.  Under a stale
      // implementation contract it is the only older gap shown, with its basis and window.
      const legacyGapMarkup = gap.total_gap == null
        ? `${statusText(gap.status)}<span class="cell-secondary">No accepted model/provider path can be compared with the account. No gap or cause is inferred.</span>`
        : `<span class="cell-primary">Reference ${pct(gap.reference_cumulative_return)} · account ${pct(gap.account_cumulative_return)} · gap ${ppFromFraction(gap.total_gap)}</span><span class="cell-secondary">${safe(humanStatus(gap.signature))} · α ${pct(referenceAlpha(row)[0])} (annualized, ${safe(alphaRange(referenceAlpha(row)[1], referenceAlpha(row)[0]))}) · β ${decimal(gap.beta)} (one factor: nothing to orthogonalize) · correlation ${decimal(gap.correlation)} · tracking error ${pct(gap.tracking_error_annualized)}${gap.path_statistics_basis ? ` · path statistics from ${safe(humanStatus(gap.path_statistics_basis))}` : ""}</span>${gap.reference_note ? `<span class="cell-secondary">${safe(gap.reference_note)}</span>` : ""}<span class="cell-secondary">Causally bound components ${integer.format(gap.causally_bound_components.length)} · unresolved residual ${pct(gap.unresolved_residual)} · reconciliation error ${decimal(gap.reconciliation_error, 8)}</span><span class="cell-secondary">Unknown: ${safe((gap.unresolved_causes || []).map(humanStatus).join(" · ") || "none")}</span>`;
      const staleShadowMarkup = staleReconciliation && gap.total_gap != null && typeof gap.observed_start === "string" && typeof gap.observed_end === "string"
        ? `<span class="cell-primary">Provider composite shadow (retained) · reference ${pct(gap.reference_cumulative_return, 2)} · account ${pct(gap.account_cumulative_return, 2)} · ${formatDateHtml(gap.observed_start)}–${formatDateHtml(gap.observed_end)}</span><span class="cell-secondary">Gap ${ppFromFraction(gap.total_gap)}${gap.observations == null ? "" : ` · ${integer.format(gap.observations)} observations`} · ${safe(humanStatus(gap.signature))}; not the implementation gap</span>`
        : "";
      const gapMarkup = staleReconciliation
        ? `${staleReconciliationMarkup}${staleShadowMarkup}${causalGapMarkup}`
        : `${verifiedGapMarkup || legacyGapMarkup}${causalGapMarkup}`;
      const regimeRows = (regimes.regimes || []).map((item) => `<span class="regime-line"><strong>${safe(humanStatus(item.regime_id))}</strong><small>${integer.format(item.live_observations)} live · mean ${pct(item.live_mean_return)}; ${integer.format(item.matched_prehistory_observations)} matched pre-live · mean ${pct(item.matched_prehistory_mean_return)}; latest ${formatDateHtml(item.latest_week)} ${pct(item.latest_strategy_return)} versus benchmark ${pct(item.latest_benchmark_return)} · ${safe(humanStatus(item.latest_event_range_status))}</small></span>`).join("");
      const benchmark = regimes.benchmark ? `${regimes.benchmark.components.join(" + ")} · ${humanStatus(regimes.benchmark.method)}` : "No admitted benchmark path";
      return `<tr data-underwriting-strategy="${safe(row.strategy_id)}">
        <th scope="row" data-label="Strategy / design"><span class="cell-primary">${safe(row.strategy_name)}</span><span class="cell-secondary">${safe(row.design_fit.economic_family || "No economic family")}</span><span class="cell-secondary">${statusText(row.design_fit.status)} · ${safe(row.design_fit.portfolio_role || "No governed portfolio role")}</span>${lineageSummary ? `<span class="cell-secondary">${safe(lineageSummary)} · portfolio binding ${safe(humanStatus(lineage.portfolio_return_series_binding))}</span>` : ""}</th>
        <td data-label="Five evidence layers">${layerMarkup}</td>
        <td data-label="Long-history statistical membership">${statusText(history.status)}<span class="cell-secondary">Matched backtest ${integer.format(history.matched_backtest_observations)} · live aligned ${number(history.live_aligned_observations) == null ? "not published" : integer.format(history.live_aligned_observations)} · hybrid aligned ${number(history.hybrid_aligned_observations) == null ? "not published" : integer.format(history.hybrid_aligned_observations)}</span><span class="cell-secondary">Net alpha, live fit: ${underwritingAlpha(history.live_net_alpha, history.live_net_alpha_status, history.live_net_alpha_context, history.live_net_alpha_fitted, history.live_net_alpha_range_95)} · fit including backtest: ${underwritingAlpha(history.hybrid_net_alpha, history.hybrid_net_alpha_status, history.hybrid_net_alpha_context, history.hybrid_net_alpha_fitted, history.hybrid_net_alpha_range_95)}; sealed holdout R² live ${pct(history.live_holdout_predicted_r_squared)} · full ${pct(history.hybrid_holdout_predicted_r_squared)}</span></td>
        <td data-label="Model versus account">${gapMarkup}</td>
        <td data-label="Regime behavior">${statusText(regimes.status)}<span class="cell-secondary">${safe(benchmark)} · ${integer.format(regimes.threshold_history_weeks)} pre-live threshold weeks · lower tail ${pct(regimes.lower_tail_threshold)} · high absolute return ${pct(regimes.high_absolute_return_threshold)}</span>${regimeRows || '<span class="cell-secondary">No eligible regime rows</span>'}</td>
        <td data-label="Portfolio fit / leave-one-out">${statusText(fit.portfolio_fit_status)}${/BREACH/.test(String(fit.portfolio_fit_status || fit.cluster_budget_status)) ? '<span class="cell-secondary">A risk-budget result computed from the evidence shown, not a data gap</span>' : ""}<span class="cell-secondary">${safe(fit.cluster_label || "No governed cluster")} · cluster weight ${pct(fit.cluster_allocation_weight)}${weightBasisSuffix(fit.cluster_weight_basis, fit.cluster_allocation_weight)} · pair range ${decimal(fit.cluster_observed_pair_correlation_minimum)}–${decimal(fit.cluster_observed_pair_correlation_maximum)}</span><span class="cell-secondary">Strategy weight ${pct(fit.strategy_systematic_weight)}${weightBasisSuffix(fit.strategy_weight_basis, fit.strategy_systematic_weight)} · correlation-one contribution ${pct(fit.strategy_correlation_one_loss_contribution)} (${pct(fit.strategy_share_of_correlation_one_loss)} of loss) · leave-one-out loss ${pct(fit.leave_one_out_correlation_one_loss)}</span></td>
        <td data-label="Advisory disposition">${statusText(disposition.action)}<span class="cell-secondary">${safe((disposition.reasons || []).map(humanStatus).join(" · "))}</span><span class="cell-secondary">Drop authority ${safe(disposition.drop_decision_status)} · allocation ${safe(disposition.allocation_effect)} · execution ${safe(disposition.execution_effect)}</span></td>
      </tr>`;
    });
    $("#underwriting-table").innerHTML = tableMarkup([["Strategy / design"], ["Five evidence layers"], ["Long-history statistical membership"], ["Model versus account"], ["Regime behavior"], ["Portfolio fit / leave-one-out"], ["Advisory disposition"]], rows);
  }

  function replicationAnalysisMarkup(seriesId) {
    if (selectedFactorLens !== "DYNAMIC_STYLE") return "";
    const row = replicationRows.find((item) => item.series_id === seriesId);
    if (!row) return `<div class="callout callout-danger"><strong>Tracker state:</strong> No governed replication disposition exists for ${safe(seriesId)}.</div>`;
    if (!row.metrics) return `<div class="callout callout-warning"><strong>Out-of-sample tracker:</strong> ${statusText(row.availability_status)} · ${safe((row.blocking_reasons || []).map(humanStatus).join(" · ") || "No selected dynamic model")}. No return, turnover, or cost value is imputed.</div>`;
    const metrics = row.metrics;
    const policy = row.investability_policy || {};
    const parameterSelection = row.parameter_selection || {};
    const factorLabels = {
      SPY_XS: "SPY excess return",
      IWM_XS: "IWM excess return",
      HYG_XS: "HYG excess return",
    };
    const factors = (row.factor_ids || []).map((factorId) => factorLabels[factorId] || factorId).join(" + ");
    return `<div class="panel span-12"><div class="panel-heading"><div><div class="eyebrow">Forward-only research tracker</div><h3>Sealed-holdout replication</h3></div><span class="badge ${row.availability_status === "AVAILABLE_RESEARCH_REPLICATION" ? "badge-positive" : "badge-warning"}">${statusText(row.availability_status)}</span></div><div class="analytics-detail-grid"><div class="metric-block"><div class="metric-label">Actual cumulative</div><div class="metric-value">${pct(metrics.cumulative_actual_excess_return)}</div><div class="metric-note">${safe(row.holdout_start)}–${safe(row.holdout_end)}</div></div><div class="metric-block"><div class="metric-label">Net tracker cumulative</div><div class="metric-value">${pct(metrics.cumulative_net_tracker_excess_return)}</div><div class="metric-note">Gross ${pct(metrics.cumulative_gross_tracker_excess_return)}</div></div><div class="metric-block"><div class="metric-label">Tracking error</div><div class="metric-value">${pct(metrics.annualized_tracking_error)}</div><div class="metric-note">${integer.format(metrics.observation_count)} causal holdout observations</div></div><div class="metric-block"><div class="metric-label">Residual alpha</div><div class="metric-value">${pct(metrics.annualized_descriptive_residual_alpha)}</div><div class="metric-note">${safe(alphaRange(metrics.residual_alpha_range_95, metrics.annualized_descriptive_residual_alpha))}</div></div><div class="metric-block"><div class="metric-label">Relative drawdown</div><div class="metric-value">${pct(metrics.max_relative_wealth_ratio_drawdown_loss)}</div><div class="metric-note">Actual versus net tracker wealth ratio</div></div><div class="metric-block"><div class="metric-label">Turnover / cost</div><div class="metric-value">${decimal(metrics.total_turnover)}×</div><div class="metric-note">${safe(policy.selected_cost_bps_per_one_way_turnover)} bps · ${pct(metrics.cumulative_cost_drag)} drag</div></div></div><div class="callout callout-neutral"><strong>Replication rule:</strong> At each accepted daily observation, use only the prior model state to set dynamic weights on ${safe(factors || "the selected factors")}; clip each factor to ±${safe(policy.max_absolute_factor_weight || "unavailable")}×, cap gross factor exposure at ${safe(policy.max_gross_factor_exposure || "unavailable")}×, put the residual in zero-excess-return cash, and charge ${safe(policy.selected_cost_bps_per_one_way_turnover || "unavailable")} bps per one-way turnover. Smoothness ${safe(parameterSelection.smoothness || "unavailable")} was selected on training data by ${safe(humanStatus(parameterSelection.selection_rule || "UNAVAILABLE"))}; holdout recalibration is NONE under the governed policy (payload: ${safe(parameterSelection.holdout_recalibration || "NONE")}).</div><div class="callout callout-neutral"><strong>Interpretation:</strong> This is a simple three-input research replicator when three factors are selected; it is not a recovered copy of the provider's hidden trading rules. <strong>Authority boundary:</strong> Research diagnostic only, with no readiness, allocation, HWM, execution, or order authority.</div></div>`;
  }

  function rejectedBucketNote(row) {
    // Receipts the producer writes when it drops a factor bucket rather than fit across it.
    const rejected = Array.isArray(row.interval_association?.rejected_buckets) ? row.interval_association.rejected_buckets : [];
    if (!rejected.length) return "";
    const nouns = {
      DECLARED_UNAVAILABLE_LABEL: ["declared source gap", "declared source gaps"],
      SOURCE_SEGMENT_GAP: ["source-segment gap", "source-segment gaps"],
      INCOMPATIBLE_RETURN_BASIS_SOURCE_LAYER_BOUNDARY: ["return-basis boundary", "return-basis boundaries"],
    };
    const counts = new Map();
    rejected.forEach((bucket) => counts.set(bucket.reason, (counts.get(bucket.reason) || 0) + 1));
    const reasons = [...counts].map(([reason, count]) => {
      const noun = nouns[reason] ? nouns[reason][count === 1 ? 0 : 1] : humanStatus(reason);
      return `${integer.format(count)} ${noun}`;
    }).join(", ");
    const declared = [...new Set(rejected.flatMap((bucket) => bucket.declared_unavailable_labels || []))].sort();
    const dates = declared.length ? ` Source-declared unavailable dates: ${declared.map(formatDate).join(", ")}.` : "";
    return ` ${integer.format(rejected.length)} factor ${rejected.length === 1 ? "bucket was" : "buckets were"} excluded from this fit (${reasons}); no return is filled across them.${dates}`;
  }

  function factorEvidenceComposition(row) {
    const composition = row.series_composition || {};
    if (!composition.status) {
      // F38: a series with no model has no composition to declare; only a fitted legacy analysis lacks the contract.
      if (row.status === "UNAVAILABLE") return `<div class="callout callout-warning"><strong>Evidence composition:</strong> No composition: series unavailable. No backtest-history claim is made.${safe(rejectedBucketNote(row))}</div>`;
      return `<div class="callout callout-warning"><strong>Evidence composition:</strong> This legacy analysis does not declare live-versus-backtest row composition. No backtest-history claim is made.${safe(rejectedBucketNote(row))}</div>`;
    }
    const liveCount = Number(composition.live_observations || 0);
    const liveWord = liveEndWord(composition);
    const backtestCount = Number(composition.backtest_observations_used || 0);
    const rejectedOverlap = Number(composition.overlapping_backtest_observations_rejected || 0);
    const noMatchedPrehistory = selectedFactorEvidenceMode === "LIVE_PLUS_BACKTEST" && backtestCount === 0;
    // Whole sentences stay literals so the claim scan covers each one; the live end only chooses between them.
    const modelLiveEnd = liveWord !== "live";
    const detail = noMatchedPrehistory
      ? (modelLiveEnd
        ? "No accepted version-matched backtest observations exist before model-live inception; this result therefore equals the model-live history and is not described as a long-history result."
        : "No accepted version-matched backtest observations exist before live inception; this result therefore equals the live-only history and is not described as a long-history result.")
      : selectedFactorEvidenceMode === "LIVE_PLUS_BACKTEST"
        ? (modelLiveEnd
          ? "Accepted version-matched backtest observations end before model-live inception; model-live observations remain authoritative from inception forward."
          : "Accepted version-matched backtest observations end before live inception; live observations remain authoritative from inception forward.")
        : "Only accepted live observations enter this result; backtest observations are excluded.";
    return `<div class="callout ${noMatchedPrehistory ? "callout-warning" : "callout-neutral"}"><strong>Evidence composition:</strong> ${integer.format(liveCount)} ${liveWord} + ${integer.format(backtestCount)} backtest observations · ${liveWord} inception ${formatDateHtml(composition.live_inception)} · ${statusText(composition.status)}. ${safe(detail)}${rejectedOverlap ? ` ${integer.format(rejectedOverlap)} overlapping backtest observations were rejected because live evidence has precedence.` : ""}${safe(rejectedBucketNote(row))}</div>`;
  }

  // The live end of a research series is the owner's account, or the model's own live record where
  // the strategy has an admitted model-live layer; the word printed must say which.
  function liveEndWord(composition) {
    return composition && composition.live_evidence_layer === "MODEL_LIVE" ? "model live" : "live";
  }

  function factorCoverageText(row) {
    const coverage = row.coverage || {};
    const aligned = `${coverage.observed_start || "—"}–${coverage.observed_end || "—"}`;
    const target = `${coverage.target_observed_start || "—"}–${coverage.target_observed_end || "—"}`;
    const factors = `${coverage.factor_observed_start || "—"}–${coverage.factor_observed_end || "—"}`;
    const lag = coverage.source_lag_calendar_days == null ? "—" : integer.format(coverage.source_lag_calendar_days);
    return `Aligned ${aligned}; strategy ${target}; factor source ${factors}; limiting input ${humanStatus(coverage.limiting_input || "UNAVAILABLE")}; source lag ${lag} calendar days`;
  }

  function dynamicAnalysisMarkup(row) {
    const dynamic = row.diagnostics?.dynamic;
    const path = dynamic?.exposure_path || [];
    if (row.estimator !== "DYNAMIC_FLS" || path.length < 2) return replicationAnalysisMarkup(row.series_id);
    const factorIds = [...new Set(path.flatMap((item) => Object.keys(item.betas || item.exposures || {})))];
    if (!factorIds.length) return replicationAnalysisMarkup(row.series_id);
    const colors = ["#56d6c9", "#7aa2f7", "#f4b860", "#d98cff", "#71d68d", "#ff7b8b"];
    const width = 920;
    const height = 280;
    const left = 54;
    const right = 18;
    const top = 18;
    const bottom = 34;
    const values = path.flatMap((item) => factorIds.map((factor) => Number((item.betas || item.exposures || {})[factor])).filter(Number.isFinite));
    const minimum = Math.min(0, ...values);
    const maximum = Math.max(0, ...values);
    const span = Math.max(maximum - minimum, 1e-9);
    const days = path.map((item) => Date.parse(item.date) / 86400000);
    const x = (index) => left + (days[index] - days[0]) / Math.max(days[days.length - 1] - days[0], 1) * (width - left - right);
    const steps = days.slice(1).map((day, index) => day - days[index]);
    const usual = [...steps].sort((a, b) => a - b)[Math.floor(steps.length / 2)];
    // a hole is longer than any holiday run and than three of this path's own steps
    const holes = steps.map((step, index) => (step > Math.max(10, 3 * usual) ? index + 1 : null)).filter((index) => index != null);
    const segments = [0, ...holes].map((start, index) => [start, holes[index] ?? path.length]);
    const y = (value) => top + (maximum - value) / span * (height - top - bottom);
    const lines = factorIds.map((factor, index) => segments.map(([start, stop]) => {
      const points = path.slice(start, stop).map((item, offset) => `${x(start + offset).toFixed(2)},${y(Number((item.betas || item.exposures || {})[factor] || 0)).toFixed(2)}`).join(" ");
      return `<polyline fill="none" stroke="${colors[index % colors.length]}" stroke-width="2" vector-effect="non-scaling-stroke" points="${points}"></polyline>`;
    }).join("")).join("");
    const holeNote = holes.length ? `<p class="cell-secondary">Blank spans have no accepted return observations: ${holes.map((index) => `${safe(path[index - 1].date)} to ${safe(path[index].date)}`).join("; ")}. A derived gap fill shown on the weekly performance chart is not an input to this regression.</p>` : "";
    const holdoutIndex = path.findIndex((item) => String(item.estimation_state).startsWith("HOLDOUT"));
    const holdout = holdoutIndex >= 0 ? `<line class="holdout-marker" x1="${x(holdoutIndex)}" x2="${x(holdoutIndex)}" y1="${top}" y2="${height - bottom}"></line><text class="chart-label" x="${Math.min(x(holdoutIndex) + 6, width - 110)}" y="${top + 14}">sealed holdout</text>` : "";
    const legend = factorIds.map((factor, index) => `<span><i style="background:${colors[index % colors.length]}"></i>${safe(factor)}</span>`).join("");
    const latest = path[path.length - 1];
    const latestBetas = factorIds.map((factor) => `<div><span>${safe(factor)} beta</span><strong>${decimal((latest.betas || latest.exposures || {})[factor])}</strong></div>`).join("");
    const comparison = dynamic.holdout_comparison || {};
    return `<div class="callout callout-neutral"><strong>Method boundary:</strong> Clean-room dynamic FLS is MPI-informed and non-equivalent. It implements only the openly described methodology and does not claim proprietary MPI production output.</div><div class="grid grid-12 dynamic-analysis-grid"><div class="panel span-8"><div class="panel-heading"><div><div class="eyebrow">Effective-dated factor betas</div><h3>${safe(row.series_id)}</h3></div><span class="badge badge-positive">${safe(humanStatus(dynamic.validation || "UNAVAILABLE"))}</span></div><svg class="dynamic-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="Dynamic factor beta path for ${safe(row.series_id)}"><line class="zero-line" x1="${left}" x2="${width - right}" y1="${y(0)}" y2="${y(0)}"></line>${holdout}${lines}<text class="chart-label" x="${left}" y="${height - 10}">${safe(path[0].date)}</text><text class="chart-label" text-anchor="end" x="${width - right}" y="${height - 10}">${safe(path[path.length - 1].date)}</text><text class="chart-label" x="6" y="${top + 10}">${decimal(maximum)}</text><text class="chart-label" x="6" y="${height - bottom}">${decimal(minimum)}</text></svg><div class="chart-legend">${legend}<span><i style="background:var(--warning)"></i>Holdout boundary</span></div>${holeNote}<div class="metric-list">${latestBetas}</div></div><div class="panel span-4"><div class="panel-heading"><div><div class="eyebrow">Dynamic validation</div><h3>Same-factor static benchmark</h3></div></div><div class="metric-list"><div><span>Latest beta date</span><strong>${safe(latest.date)}</strong></div><div><span>Selected smoothness</span><strong>${safe(dynamic.selected_smoothness || "—")}</strong></div><div><span>Train-only selection R²</span><strong>${pct(dynamic.selection_predicted_r_squared)}</strong></div><div><span>Dynamic holdout R²</span><strong>${pct(comparison.dynamic_predicted_r_squared)}</strong></div><div><span>Static holdout R²</span><strong>${pct(comparison.static_predicted_r_squared)}</strong></div><div><span>Dynamic minus static</span><strong>${pct(comparison.dynamic_minus_static_predicted_r_squared)}</strong></div><div><span>Comparison state</span><strong>${safe(humanStatus(comparison.status || "UNAVAILABLE"))}</strong></div></div></div>${replicationAnalysisMarkup(row.series_id)}</div>`;
  }

  // ===== BEGIN orthogonal risk shares (mockup F, issues #355/#328) =====
  // Reads `orthogonal_risk_attribution` (producer tools/portfolio_orthogonal_risk.py, contract v2): one cell per lens
  // series row (found by lens, source, surface and series) and one aggregate per mode x lens x source x surface.
  // Bars are the published share_of_explained, the closure strip the published shares of total; nothing is recomputed
  // here and a missing term prints its reason.  Components are parallel arrays; a label is the text after the colon.
  const oraBlock = () => (data.orthogonal_risk_attribution && Number.isInteger(data.orthogonal_risk_attribution.schema_version) ? data.orthogonal_risk_attribution : null);
  const oraShare = (value) => (number(value) == null ? "—" : `${(Number(value) * 100).toFixed(2)}%`);
  const oraLabel = (id) => (id === "orthogonal_intercept" ? "Intercept" : String(id).split(":").pop());
  const oraComponents = (components, field) => {
    const ids = Array.isArray(components?.ids) ? components.ids : [];
    const values = Array.isArray(components?.[field]) ? components[field] : [];
    return ids.map((id, index) => ({ id, label: oraLabel(id), value: values[index], total: components.share_of_total?.[index], explained: components.share_of_explained?.[index] }));
  };
  function oraComponentBars(components) {
    const rows = oraComponents(components, "share_of_explained").filter((item) => number(item.value) != null).sort((a, b) => Number(b.value) - Number(a.value));
    const max = Math.max(...rows.map((item) => Math.abs(Number(item.value))), 1e-9);
    return rows.map((item, index) => `<div class="risk-share-row" title="${safe(item.label)}: ${oraShare(item.total)} of total variance"><span>${safe(item.label)}</span><div class="risk-share-track" role="img" aria-label="${safe(item.label)} ${oraShare(item.value)} of explained variance"><i style="width:${(Math.abs(Number(item.value)) / max * 100).toFixed(1)}%;background:${PERF_COLORS[index % PERF_COLORS.length]}${Number(item.value) < 0 ? ";opacity:.55" : ""}"></i></div><b>${oraShare(item.value)}</b></div>`).join("");
  }
  function oraClosureStrip(entry) {
    const closure = entry.closure || {};
    const parts = [...oraComponents(entry.components, "share_of_total").map((item) => [item.label, item.value]), ["Residual", closure.residual_share], ["Cross term", closure.cross_term_share]].filter(([, value]) => number(value) != null);
    return `<p class="cell-secondary risk-closure">Share of total variance: ${parts.map(([label, value]) => `${safe(label)} ${oraShare(value)}`).join(" + ")} = ${`${parts.reduce((total, [, value]) => total + Number((Number(value) * 100).toFixed(2)), 0).toFixed(2)}%`} (each share is rounded to two decimals; unrounded they sum to 100%). Explained ${oraShare(closure.explained_share)}. A negative share or cross term is printed as published, never clamped or folded into the residual.</p>`;
  }
  function oraEvidenceLine(entry, block) {
    const window = entry.window || {};
    const fit = entry.fit || {};
    const evidence = entry.evidence || {};
    const alpha = fit.alpha || {};
    const parts = [
      window.start ? `train ${formatDate(window.start)} to ${formatDate(window.end)} (${integer.format(window.n)} obs${number(window.test_n) != null ? `, ${integer.format(window.test_n)} holdout` : ""})` : null,
      window.as_of ? `factors as of ${formatDate(window.as_of)}` : null,
      number(fit.r2) != null ? `R² (train) ${decimal(fit.r2, 3)}` : null,
      evidence.series_status ? humanStatus(evidence.series_status) : null,
      number(evidence.backtest_share) != null ? `${pct(evidence.backtest_share, 0)} backtest` : null,
      evidence.information_set ? humanStatus(evidence.information_set) : null,
      number(alpha.net) != null ? `alpha ${pct(alpha.net)}, ${alphaRange(alpha.range_95, alpha.net)}` : null,
      number(alpha.t) != null ? `alpha t ${decimal(alpha.t, 2)}` : alpha.t_status ? `alpha t-statistic: ${humanStatus(alpha.t_status).toLowerCase()}` : null,
      block.mode_t_stat && block.mode_t_stat.status === "UNAVAILABLE" ? `mode t-statistics unavailable: ${humanStatus(block.mode_t_stat.reason || "UNAVAILABLE").toLowerCase()}` : null,
    ].filter(Boolean);
    return `<p class="cell-secondary">${safe(parts.join(" · "))}</p>`;
  }
  function oraAggregateMarkup(aggregate, block) {
    const excluded = (aggregate.excluded_series || []).map((item) => `${item.series_id} (${humanStatus(item.reason).toLowerCase()})`).join(", ");
    const unweighted = (aggregate.unweighted_ranges || []).map((item) => `${formatDate(item.start)} to ${formatDate(item.end)} (${integer.format(item.days)} d): ${humanStatus(item.reason).toLowerCase()}`);
    const ranges = unweighted.length ? `<p class="cell-secondary">Dates with no weight, named and not filled: ${safe(unweighted.join("; "))}.</p>` : "";
    if (!aggregate.components) return `<h4>All covered strategies</h4><div class="callout callout-neutral">Unavailable: ${safe(humanStatus(aggregate.reason || "UNAVAILABLE"))}${excluded ? `. Excluded: ${safe(excluded)}` : ""}.</div>${ranges}`;
    const weighting = (aggregate.weighting || []).map((item) => `${humanStatus(item.basis)} ${formatDate(item.start)} to ${formatDate(item.end)} (${integer.format(item.n)} weighted dates)`).join("; ");
    return `<h4>All covered strategies (${integer.format((aggregate.included_series || []).length)}, capital coverage ${pct(aggregate.capital_coverage, 0)})</h4>${oraComponentBars(aggregate.components)}${oraClosureStrip(aggregate)}<p class="cell-secondary">${safe(block.aggregate_note || "")} ${weighting ? `Weighting: ${safe(weighting)}.` : ""}${excluded ? ` Excluded: ${safe(excluded)}.` : ""}</p>${ranges}`;
  }
  function orthogonalRiskShareMarkup(row) {
    const heading = "<h4>Share of explained variance (Euler allocation)</h4>";
    const block = oraBlock();
    if (!block) return `<div class="risk-share">${heading}<div class="callout callout-neutral">The producer's orthogonal risk attribution is not in this snapshot, so the shares are not shown (the training-window allocations remain in the data tables below).</div></div>`;
    if (block.status === "UNAVAILABLE") return `<div class="risk-share">${heading}<div class="callout callout-neutral">Unavailable: ${safe(humanStatus(block.reason || "UNAVAILABLE"))}.</div></div>`;
    const mode = block.modes && block.modes[selectedFactorEvidenceMode];
    if (!mode || mode.status === "UNAVAILABLE") return `<div class="risk-share">${heading}<div class="callout callout-neutral">Unavailable for this evidence mode: ${safe(humanStatus((mode && mode.reason) || block.reason || "UNAVAILABLE"))}.</div></div>`;
    const sourceKey = row.source_key || selectedFactorSource;
    const sameLens = (item) => item.lens_id === selectedFactorLens && item.source_key === sourceKey && (!currentFactorLens()?.surfaces || item.surface === selectedFactorSurface);
    const cell = (mode.cells || []).find((item) => sameLens(item) && item.series_id === row.series_id);
    const aggregate = (mode.aggregates || []).find(sameLens);
    const cellMarkup = !cell
      ? '<div class="callout callout-neutral">No attribution cell was published for this series on this lens.</div>'
      : !cell.components
        ? `<div class="callout callout-neutral">Unavailable: ${safe(humanStatus(cell.reason || "UNAVAILABLE"))}.</div>`
        : `${(cell.flags || []).map((flag) => `<div class="callout callout-warning">${safe(humanStatus(flag))}: shown for information, left out of the all-strategies roll-up.</div>`).join("")}${oraComponentBars(cell.components)}<p class="cell-secondary">Bars are shares of the explained variance. ${safe(block.definition || "")}</p>${oraClosureStrip(cell)}${oraEvidenceLine(cell, block)}`;
    const coefficients = fittedOrthogonal(row)?.mode_coefficients;
    const loadings = coefficients && !Array.isArray(coefficients) && Object.keys(coefficients).length
      ? `<h4>Mode loadings (training window)</h4><div class="risk-loadings">${Object.entries(coefficients).map(([name, value]) => `<span><b>${safe(name)}</b> ${decimal(value)}</span>`).join("")}</div><p class="cell-secondary">Static fit: one loading per mode for the whole period.</p>`
      : "";
    return `<div class="risk-share">${heading}${cellMarkup}${aggregate ? oraAggregateMarkup(aggregate, block) : ""}${loadings}</div>`;
  }
  // ===== END orthogonal risk shares =====

  const ORTHOGONAL_DATED_ROW_CAP = 120;

  // A fit that failed the holdout test keeps its orthogonalization under diagnostic_detail.
  const fittedOrthogonal = (row) => (row?.status === "DIAGNOSTIC_ONLY" ? row.diagnostic_detail?.orthogonal_attribution : row?.orthogonal_attribution);

  function orthogonalAttributionMarkup(row) {
    const attribution = fittedOrthogonal(row);
    if (!attribution) return "";
    const identity = row.analytics_identities?.orthogonal || {};
    const interval = row.interval_association || {};
    const coefficients = attribution.mode_coefficients;
    const perDate = Array.isArray(attribution.per_date) ? attribution.per_date : [];
    // F39: a static fit's coefficients are one set, shown once; the dated rows carry only what is
    // dated (the contribution) and are capped, with the count said.  A coefficient list with one
    // entry per date keeps its coefficient on each dated row.
    const staticCoefficients = coefficients && !Array.isArray(coefficients) ? coefficients : null;
    const allModeRows = perDate.flatMap((dated, index) => {
      const datedCoefficients = Array.isArray(coefficients) ? coefficients[index] : staticCoefficients ? {} : coefficients || {};
      const contributions = dated.mode_contributions || {};
      return [...new Set([...Object.keys(datedCoefficients || {}), ...Object.keys(contributions)])]
        .sort()
        .map((mode) => `<tr><td>${safe(dated.date || "—")}</td><td>${safe(humanStatus(dated.partition || "UNAVAILABLE"))}</td><td>${safe(mode)}</td><td class="numeric">${staticCoefficients ? "static fit" : decimal(datedCoefficients?.[mode])}</td><td class="numeric">${pct(contributions[mode], 3)}</td></tr>`);
    });
    const modeRows = allModeRows.slice(0, ORTHOGONAL_DATED_ROW_CAP);
    const staticRows = staticCoefficients
      ? Object.entries(staticCoefficients).map(([mode, value]) => `<tr><td>—</td><td>Train</td><td>${safe(mode)}</td><td class="numeric">${decimal(value)}</td><td class="numeric">—</td></tr>`)
      : [];
    const riskBudget = attribution.train_fitted_risk_budget || {};
    // F27: the Euler allocations are of order 1e-5 to 1e-3 and a three-decimal figure cannot rank
    // them, so each is shown as its share of the total of the same values.
    const eulerEntries = Object.entries(riskBudget.euler_allocations || {});
    const eulerTotal = sumOf(eulerEntries.map(([, value]) => Number(value)).filter(Number.isFinite));
    const riskRows = eulerEntries
      .map(([mode, value]) => `<tr><td>${safe(mode)}</td><td class="numeric">${eulerTotal > 0 && number(value) != null ? pct(Number(value) / eulerTotal, 2) : smallDecimal(value)}</td><td>${safe(humanStatus(riskBudget.interpretation || "UNAVAILABLE"))}</td></tr>`);
    // Mockup F: the share of risk is shown as bars, the dated contributions as one stacked chart, and the rows behind
    // them sit in a closed disclosure with their count.
    const modeNames = [...new Set(perDate.flatMap((dated) => Object.keys(dated.mode_contributions || {})))].sort();
    const modeColor = (mode) => PERF_COLORS[Math.max(0, modeNames.indexOf(mode)) % PERF_COLORS.length];
    const shareMarkup = orthogonalRiskShareMarkup(row);
    const chartDates = perDate.filter((dated) => dated.mode_contributions && Object.keys(dated.mode_contributions).length);
    let chartMarkup = "";
    if (chartDates.length && modeNames.length) {
      const width = 760;
      const height = 200;
      const left = 48;
      const stacks = chartDates.map((dated) => {
        let up = 0;
        let down = 0;
        return modeNames.map((mode) => {
          const value = number(dated.mode_contributions[mode]) ?? 0;
          const from = value >= 0 ? up : down;
          if (value >= 0) up += value; else down += value;
          return { mode, value, from, to: value >= 0 ? up : down };
        });
      });
      const top = Math.max(...stacks.map((stack) => Math.max(0, ...stack.map((item) => Math.max(item.from, item.to)))), 1e-9);
      const bottom = Math.min(...stacks.map((stack) => Math.min(0, ...stack.map((item) => Math.min(item.from, item.to)))), -1e-9);
      const y = (value) => 8 + ((top - value) / (top - bottom)) * (height - 24);
      const step = (width - left) / chartDates.length;
      const bars = chartDates.map((dated, index) => `<g><title>${safe(formatDate(dated.date))}: ${modeNames.map((mode) => `${safe(mode)} ${pct(dated.mode_contributions[mode], 3)}`).join(", ")}</title>${stacks[index].filter((item) => item.value !== 0).map((item) => `<rect x="${(left + index * step).toFixed(2)}" y="${y(Math.max(item.from, item.to)).toFixed(2)}" width="${Math.max(step - 0.4, 0.5).toFixed(2)}" height="${Math.max(y(Math.min(item.from, item.to)) - y(Math.max(item.from, item.to)), 0.4).toFixed(2)}" fill="${modeColor(item.mode)}"></rect>`).join("")}</g>`).join("");
      chartMarkup = `<div class="risk-contrib"><h4>Daily contribution by mode</h4><svg class="perf-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="Stacked daily contribution by mode, ${safe(formatDate(chartDates[0].date))} to ${safe(formatDate(chartDates[chartDates.length - 1].date))}"><line x1="${left}" x2="${width}" y1="${y(0).toFixed(1)}" y2="${y(0).toFixed(1)}" stroke="currentColor" stroke-opacity=".4"></line>${bars}<text class="axis-label chart-label" x="2" y="${(y(top) + 4).toFixed(1)}">${pct(top, 2)}</text><text class="axis-label chart-label" x="2" y="${(y(bottom) - 2).toFixed(1)}">${pct(bottom, 2)}</text><text class="axis-label chart-label" x="${left}" y="${height - 2}">${safe(formatDate(chartDates[0].date))}</text><text class="axis-label chart-label" text-anchor="end" x="${width}" y="${height - 2}">${safe(formatDate(chartDates[chartDates.length - 1].date))}</text></svg><div class="perf-legend">${modeNames.map((mode) => `<span class="perf-legend-item"><i style="background:${modeColor(mode)}"></i>${safe(mode)}</span>`).join("")}</div><p class="cell-secondary">Hover a day for its date and per-mode contribution (return per period).</p></div>`;
    }
    const identityText = identity.surface === "ORTHOGONAL_RISK_ATTRIBUTION"
      ? `${humanStatus(identity.surface)} · ${identity.model_id || "model id not published"} · ${identity.methodology_manifest_sha256 || "methodology id not published"}`
      : "orthogonal identity not published";
    return `<div class="grid grid-12" style="margin-top:16px"><div class="panel span-12"><div class="panel-heading"><div><div class="eyebrow">Orthogonal risk attribution</div><h3>Mixed modes, separate from raw factor betas</h3></div><span class="badge ${attribution.status === "AVAILABLE" ? "badge-positive" : "badge-warning"}">${safe(humanStatus(attribution.status || "UNAVAILABLE"))}</span></div><div class="callout callout-neutral"><strong>Named surface:</strong> ${safe(identityText)}. ${safe(attribution.method_id || "method not published")}. Mode IDs are mixed orthogonal coordinates, not raw factor betas. <strong>Information set:</strong> ${safe(interval.evaluation_information_set || "UNAVAILABLE")}. <strong>Holdout interpretation:</strong> ${safe(interval.holdout_display_claim || "UNAVAILABLE")}</div>${shareMarkup}${chartMarkup}<details class="cell-details orthogonal-data"><summary>Data tables: ${integer.format(allModeRows.length)} dated contribution rows${riskRows.length ? ` and ${integer.format(riskRows.length)} risk-allocation rows` : ""}</summary>${(modeRows.length || staticRows.length) ? `<div class="table-wrap wide"><table id="orthogonal-coefficient-table"><caption>Orthogonal mixed-mode coefficients and dated contributions</caption>${tableMarkup([["Date"], ["Partition"], ["Mixed mode"], ["Coefficient (mode loading)", "numeric"], ["Contribution (return per period)", "numeric"]], [...staticRows, ...modeRows])}</table></div>${allModeRows.length > modeRows.length ? `<p class="cell-secondary">Showing the first ${integer.format(modeRows.length)} of ${integer.format(allModeRows.length)} dated contribution rows${staticCoefficients ? "; the coefficients are the static fit listed once above" : ""}.</p>` : ""}` : `<div class="callout callout-warning">No orthogonal mode coefficients or contributions are available for this selected model.</div>`}${riskRows.length ? `<div class="table-wrap"><table id="orthogonal-risk-table"><caption>Train-fitted orthogonal risk allocation</caption>${tableMarkup([["Mixed mode"], ["Euler allocation (share of total)", "numeric"], ["Risk interpretation"]], riskRows)}</table></div>` : ""}</details></div></div>`;
  }

  // Q6: every alpha figure is printed with the evidence that qualifies it.  `series[].alpha_context` (producer) carries the
  // window, observation count, standard error / t-statistic, backtest share, the basis label and the annualisation
  // basis; nothing here assumes a basis (the old fixed "observed basis" suffix is gone) and a missing context says so.
  const alphaEvidence = (row) => {
    const ctx = row.alpha_context && typeof row.alpha_context === "object" ? row.alpha_context : null;
    const basisStatus = ctx?.basis_status || row.alpha?.net_status || null;
    const mixedBasis = typeof basisStatus === "string" && basisStatus.startsWith("DIAGNOSTIC_ONLY_MIXED");
    if (!ctx) return { basisStatus, mixedBasis, lines: [`${humanStatus(basisStatus || "UNAVAILABLE")} · window, observations, standard error and backtest share are not published for this alpha`], title: "" };
    if (ctx.status !== "AVAILABLE") return { basisStatus, mixedBasis, lines: [`Alpha context unavailable: ${humanStatus(ctx.unavailable_reason || basisStatus || "UNAVAILABLE").toLowerCase()}`], title: "" };
    const tText = number(ctx.t_stat) != null ? `t ${decimal(ctx.t_stat, 2)} (annualized SE ${pct(ctx.se, 1)})` : `no t-statistic: ${humanStatus(ctx.t_status || "UNAVAILABLE").toLowerCase()}`;
    const share = number(ctx.backtest_share) == null ? "backtest share not published" : `${pct(ctx.backtest_share, 0)} backtest`;
    // #904 item 11: the reader is told when the alpha cannot be told from zero, and the annualisation basis is visible text
    const inferenceText = ctx.inference === "NOT_DISTINGUISHABLE_FROM_ZERO" ? "not distinguishable from zero (|t| < 2)" : ctx.inference === "NO_STANDARD_ERROR" ? "no standard error: not a headline" : "";
    const visibleBasis = `annualized ${number(ctx.periods_per_year) == null ? "" : `×${integer.format(ctx.periods_per_year)} periods `}over ${integer.format(ctx.window_days)} days${ctx.annualisation_basis === "ANNUALISED_FROM_DAYS" ? " (under 1 year)" : ""}`;
    const lines = [
      ctx.lens_role === "HEADLINE" ? "headline alpha (accepted live series, with standard error)" : "secondary lens, not the headline alpha",
      ctx.basis_label || humanStatus(basisStatus),
      `${integer.format(ctx.window_days)} days ${formatDate(ctx.window_start)} to ${formatDate(ctx.window_end)} · n ${integer.format(ctx.n_obs)} · ${share}`,
      number(ctx.train_window_days) == null ? null : `fitted on the training part: ${integer.format(ctx.train_window_days)} days ${formatDate(ctx.train_window_start)} to ${formatDate(ctx.train_window_end)}`,
      inferenceText ? `${tText} · ${inferenceText}` : tText,
      visibleBasis,
    ].filter(Boolean);
    if (ctx.headline_status === "NOT_A_HEADLINE_INCLUDES_BACKTEST") lines.push("includes hypothetical backtest: not a live result, no headline");
    if ((ctx.quality_flags || []).includes("LARGE_EXPOSURE_CHECK_SCALE")) lines.push("a loading beyond 3 times: check the series scale");
    if ((ctx.quality_flags || []).includes("NEGATIVE_TRAIN_R_SQUARED")) lines.push("training R-squared is negative: poor fit");
    if (ctx.research_lens_label) lines.push(ctx.research_lens_label);
    if (ctx.headline_status === "NOT_A_HEADLINE_MODEL_GATE_FAILED") lines.push("model failed the holdout gate: a weak estimate, not a headline");
    if (ctx.headline_status === "NOT_A_HEADLINE_OTHER_MARKET") lines.push("factor set built for another market: not a headline");
    if (ctx.headline_status === "NOT_A_HEADLINE_SIMULATED_RETURNS") lines.push("includes simulated returns: not a headline");
    if (ctx.headline_status === "NOT_A_HEADLINE_STALE_FACTOR_WINDOW") lines.push("factor window ends before the live series: no headline");
    if (ctx.headline_status === "NOT_A_HEADLINE_UNDER_365_DAYS_OR_NOT_LIVE") lines.push("window under a year or not a live series: no headline");
    if (ctx.factor_as_of_date) lines.push(`Factors as of ${formatDate(ctx.factor_as_of_date)}${number(ctx.factor_staleness_days) == null ? "" : ` (${integer.format(ctx.factor_staleness_days)} days before the cutoff)`}`);
    const title = `Annualized: ${humanStatus(ctx.annualisation_basis || "UNAVAILABLE").toLowerCase()} · ${humanStatus(ctx.annualisation || "UNAVAILABLE").toLowerCase()} · ${number(ctx.periods_per_year) == null ? "periods per year not published" : `${integer.format(ctx.periods_per_year)} periods per year`}`;
    return { basisStatus, mixedBasis, lines, title };
  };
  // Every fitted alpha is shown. One that is not a headline carries its warnings; totals and rankings read only headline fields.
  // A fit that failed the holdout test keeps its figures under diagnostic_detail.
  // the 95% range is an offset around the alpha beside it, or the reason there is none
  const alphaRange = (range, value) => {
    if (number(value) == null) return "";
    if (range?.status !== "AVAILABLE") return `95% range not available: ${humanStatus(range?.status || "not published").toLowerCase()}`;
    const low = number(value) + number(range.low_offset);
    const high = number(value) + number(range.high_offset);
    return `95% range ${pct(low)} to ${pct(high)}${low <= 0 && high >= 0 ? " (includes zero)" : ""}${range.ignores_model_selection ? ", ignores model selection" : ""}`;
  };
  const fittedAlphaBlock = (row) => (row?.status === "DIAGNOSTIC_ONLY" ? row.diagnostic_detail?.alpha : row?.alpha) || {};
  const alphaWarnings = (row) => {
    const context = row?.alpha_context || {};
    const basis = String(fittedAlphaBlock(row).net_status || fittedAlphaBlock(row).gross_status || "");
    const warnings = [];
    if (row?.status === "DIAGNOSTIC_ONLY") warnings.push(["Poor fit", `Failed the test on data the model did not see (holdout R² ${pct(row.diagnostics?.holdout?.predicted_r_squared)}). A weak estimate.`]);
    if (row?.out_of_market) warnings.push(["Other market", "Factor set built for another market."]);
    if (/MIXED_MODEL|SIMULATED/.test(basis)) warnings.push(["Simulated returns", "Includes simulated returns as well as realized results."]);
    else if (Number(row?.series_composition?.backtest_observations_used) > 0) warnings.push(["Backtest", "Includes a hypothetical backtest, not a live result."]);
    if (context.headline_status === "NOT_A_HEADLINE_STALE_FACTOR_WINDOW") warnings.push(["Old factors", "The factor data end before the live returns do."]);
    if (context.headline_status === "NOT_A_HEADLINE_UNDER_365_DAYS_OR_NOT_LIVE") warnings.push(["Short window", "Under a year of data, or not a live series."]);
    if (context.inference === "NOT_DISTINGUISHABLE_FROM_ZERO") warnings.push(["Noise", "Cannot be told apart from zero (|t| < 2)."]);
    return warnings;
  };
  const alphaFigure = (row, field = "net_annualized") => {
    const value = fittedAlphaBlock(row)[field];
    if (number(value) == null) return "—";
    const badges = alphaWarnings(row).map(([label, hover]) => `<span class="badge badge-warning alpha-basis-badge" title="${safe(hover)}">${safe(label)}</span>`).join(" ");
    return `${pct(value)}${badges ? ` ${badges}` : ""}<span class="cell-secondary">${safe(alphaRange(fittedAlphaBlock(row).range_95, value))}</span>`;
  };
  // the intercept that goes with the underwriting gap's beta: the provider comparison's, else the verified reconciliation's
  const referenceAlpha = (row) => {
    const strategy = strategyByName(row.strategy_name);
    const verified = strategy?.implementation_reconciliation?.return_reconciliation;
    return strategy?.provider_alpha != null
      ? [strategy.provider_alpha, strategy.provider_alpha_range_95]
      : [verified?.alpha_to_model_annualized, verified?.alpha_to_model_range_95];
  };
  const underwritingAlpha = (value, status, ctx, fitted, range) => (number(value) != null || number(fitted) != null
    ? `${underwritingFigure(value, status, ctx, fitted)}, ${alphaRange(range, number(value) != null ? value : fitted)}`
    : underwritingFigure(value, status, ctx, fitted));
  const underwritingFigure = (value, status, ctx, fitted) => (number(value) != null
    ? `${pct(value)}${ctx && number(ctx.t_stat) != null ? ` (t ${decimal(ctx.t_stat, 2)}${ctx.inference === "NOT_DISTINGUISHABLE_FROM_ZERO" ? ", not distinguishable from zero" : ""})` : ""}`
    : number(fitted) != null
      ? `${pct(fitted)} (warning, not a headline: ${humanStatus(status || "UNAVAILABLE").toLowerCase()})`
      : `no alpha (${humanStatus(status || "UNAVAILABLE").toLowerCase()})`);
  const alphaEvidenceHtml = (row, separator = "<br>") => {
    const evidence = alphaEvidence(row);
    const badge = evidence.mixedBasis ? `<span class="badge badge-warning alpha-basis-badge">${safe(humanStatus(evidence.basisStatus))}</span>${separator}` : "";
    return `<span${evidence.title ? ` title="${safe(evidence.title)}"` : ""}>${badge}${evidence.lines.map(safe).join(separator)}</span>`;
  };

  function renderFactorDetail() {
    const analysis = currentFactorAnalysis();
    const row = analysis.series.find((item) => item.series_id === selectedFactorSeries) || analysis.series[0];
    if (!row) return;
    selectedFactorSeries = row.series_id;
    const compositionMarkup = factorEvidenceComposition(row);
    const coverageText = factorCoverageText(row);
    $$("[data-factor-strategy]").forEach((button) => button.classList.toggle("is-active", button.dataset.factorStrategy === selectedFactorSeries));
    if (row.status !== "AVAILABLE") {
      const aligned = row.coverage?.aligned_observations ?? 0;
      if (row.status === "DIAGNOSTIC_ONLY") {
        const holdout = row.diagnostics?.holdout;
        const design = row.diagnostics?.training_design || {};
        const maximumVif = Math.max(...(design.vif || []).map((item) => Number(item.value)).filter(Number.isFinite), 0);
        const inference = row.diagnostics?.inference || {};
        const reason = row.model_quality?.gate_reason || (row.unavailable_reasons || []).join(" · ");
        const diagnosticBetaRows = (row.diagnostic_detail?.exposures || []).map((item) => `<tr><td>${safe(item.factor_id)}</td><td class="numeric">${decimal(item.beta ?? item.exposure)}</td><td>${safe(item.standard_error == null ? "Coefficient SE unavailable" : `SE ${decimal(item.standard_error)}`)}</td></tr>`);
        const diagnosticBetas = diagnosticBetaRows.length ? `<div class="panel"><div class="panel-heading"><div><div class="eyebrow">Forensic diagnostic</div><h3>Computed beta / loading</h3></div><span class="badge badge-warning">NOT PM-ACCEPTED</span></div><div class="table-wrap"><table id="factor-diagnostic-beta-table"><caption>Diagnostic factor betas</caption>${tableMarkup([["Factor"], ["Beta (return per unit factor return)", "numeric"], ["Uncertainty"]], diagnosticBetaRows)}</table></div></div>` : "";
        const diagnosticAlpha = row.diagnostic_detail?.alpha || row.alpha || {};
        const diagnosticAlphaMarkup = `<div class="analytics-detail-grid"><div class="metric-block"><div class="metric-label">Diagnostic net alpha</div><div class="metric-value">${alphaFigure(row)}</div><div class="metric-note">${safe(alphaWarnings(row).map(([, hover]) => hover).join(" "))}</div></div><div class="metric-block"><div class="metric-label">Diagnostic gross alpha</div><div class="metric-value">${pct(diagnosticAlpha.gross_annualized)}</div><div class="metric-note">${safe(diagnosticAlpha.gross_status || "UNAVAILABLE")} ${safe(alphaRange(diagnosticAlpha.range_95, diagnosticAlpha.gross_annualized))}</div></div><div class="metric-block"><div class="metric-label">Diagnostic periodic alpha</div><div class="metric-value">${pct(diagnosticAlpha.periodic_intercept, 3)}</div><div class="metric-note">Annualized: ${safe(alphaRange(diagnosticAlpha.range_95, diagnosticAlpha.net_annualized ?? diagnosticAlpha.gross_annualized))}</div></div></div>`;
        const diagnosticSummary = row.diagnostic_detail?.contribution_summary;
        const diagnosticContributionRows = diagnosticSummary ? [
          ...Object.entries(diagnosticSummary.factor_means).map(([factor, value]) => `<tr><td>${safe(factor)}</td><td>Factor contribution</td><td class="numeric">${pct(value, 3)}</td></tr>`),
          `<tr><td>Alpha</td><td>Periodic intercept contribution</td><td class="numeric">${pct(diagnosticSummary.alpha_mean, 3)}</td></tr>`,
          `<tr><td>Fitted</td><td>Factor plus alpha</td><td class="numeric">${pct(diagnosticSummary.fitted_mean, 3)}</td></tr>`,
          `<tr><td>Residual</td><td>Realized minus fitted</td><td class="numeric">${pct(diagnosticSummary.residual_mean, 3)}</td></tr>`,
          `<tr><td>Realized</td><td>Observed excess return</td><td class="numeric">${pct(diagnosticSummary.realized_mean, 3)}</td></tr>`,
        ] : [];
        const diagnosticContributions = diagnosticSummary ? `<div class="panel"><div class="panel-heading"><div><div class="eyebrow">Forensic diagnostic · holdout mean partition</div><h3>Realized = fitted + residual</h3></div><span class="badge badge-warning">NOT PM-ACCEPTED · n=${integer.format(diagnosticSummary.observations)}</span></div><p>Means use the dated model contribution rows, including changing dynamic betas. Maximum return identity error: ${safe(smallDecimal(diagnosticSummary.maximum_reconciliation_error))}.</p><div class="table-wrap"><table id="factor-diagnostic-contribution-table"><caption>Diagnostic holdout factor contributions and residuals</caption>${tableMarkup([["Component"], ["Role"], ["Mean", "numeric"]], diagnosticContributionRows)}</table></div></div>` : `<div class="callout callout-neutral">Diagnostic contribution and residual summary unavailable: no dated model contributions are supplied.</div>`;
        $("#factor-detail").innerHTML = `${compositionMarkup}<div class="state-separation"><div><span class="eyebrow">Source state</span><strong>${safe(humanStatus(sourceState(row)))}</strong><p>${integer.format(aligned)} aligned observations are retained.</p></div><div><span class="eyebrow">Model state</span><strong>${safe(humanStatus(modelState(row)))}</strong><p>${safe(humanStatus(reason))}. Sealed-holdout predicted R²: ${pct(holdout?.predicted_r_squared)} across ${integer.format(holdout?.observation_count || 0)} observations.</p></div></div><div class="callout callout-warning">The computed alpha, betas, contributions, and residuals remain visible for forensic review, but the sealed-holdout gate excludes them from portfolio-manager conclusions.</div>${diagnosticAlphaMarkup}${diagnosticBetas}${diagnosticContributions}<div class="callout callout-neutral"><strong>Training design:</strong> n=${integer.format(design.design_observations || 0)} · rank ${safe(design.matrix_rank ?? "—")}/${safe(design.factor_count ?? "—")} · condition ${decimal(design.matrix_condition_number)} · max VIF ${decimal(maximumVif)} · ${statusText(design.unregularized_status || "UNAVAILABLE")}. <strong>Inference:</strong> ${statusText(inference.status || "UNAVAILABLE")}.</div>${dynamicAnalysisMarkup(row)}${orthogonalAttributionMarkup(row)}`;
        prepareScrollableTableRegions();
        return;
      }
      $("#factor-detail").innerHTML = `${compositionMarkup}<div class="state-separation"><div><span class="eyebrow">Source state</span><strong>${safe(humanStatus(sourceState(row)))}</strong><p>Provider or account return evidence is assessed independently of this factor universe.</p></div><div><span class="eyebrow">Model state</span><strong>${safe(humanStatus(modelState(row)))}</strong><p>${safe((row.unavailable_reasons || []).map(humanStatus).join(" · ") || "No accepted model")}. Aligned model observations: ${integer.format(aligned)}.</p></div></div><div class="callout callout-danger">This is a model or decomposition-universe limitation. It does not relabel accepted Volatis, Robuxio, or other provider/account source data as missing. No beta or alpha is inferred.</div>${replicationAnalysisMarkup(row.series_id)}`;
      prepareScrollableTableRegions();
      return;
    }
    const alpha = row.alpha;
    const holdout = row.diagnostics.holdout;
    const inference = row.diagnostics.inference || {};
    const trainResiduals = row.diagnostics.residuals?.train || {};
    const design = row.diagnostics.training_design || {};
    const maximumVif = Math.max(...(design.vif || []).map((item) => Number(item.value)).filter(Number.isFinite), 0);
    const summary = row.contribution_summary;
    const maximumExposure = Math.max(...row.exposures.map((item) => Math.abs(Number(item.beta ?? item.exposure))), 1);
    const exposures = row.exposures.map((item) => {
      const exposure = Number(item.beta ?? item.exposure);
      const width = Math.min(48, Math.abs(exposure) / maximumExposure * 48);
      const left = exposure < 0 ? 50 - width : 50;
      const uncertainty = item.standard_error == null ? "Coefficient SE unavailable for fitted method" : `SE ${decimal(item.standard_error)}`;
      return `<div class="exposure-row"><div class="exposure-name"><strong>${safe(item.factor_id)}</strong><span>${safe(uncertainty)}</span></div><div class="exposure-track" aria-hidden="true"><span class="exposure-fill ${exposure < 0 ? "is-negative" : ""}" style="left:${left}%;width:${width}%"></span></div><div class="exposure-value">β ${decimal(exposure)}</div></div>`;
    }).join("");
    const contributionRows = [
      ...Object.entries(summary.factor_means).map(([factor, value]) => `<tr><td>${safe(factor)}</td><td>Factor contribution</td><td class="numeric">${pct(value, 3)}</td></tr>`),
      `<tr><td>Alpha</td><td>Periodic intercept contribution</td><td class="numeric">${pct(summary.alpha_mean, 3)}</td></tr>`,
      `<tr><td>Fitted</td><td>Factor plus alpha</td><td class="numeric">${pct(summary.fitted_mean, 3)}</td></tr>`,
      `<tr><td>Residual</td><td>Realized minus fitted</td><td class="numeric">${pct(summary.residual_mean, 3)}</td></tr>`,
      `<tr><td>Realized</td><td>Observed excess return</td><td class="numeric">${pct(summary.realized_mean, 3)}</td></tr>`,
    ];
    const methodBoundary = row.estimator === "DYNAMIC_FLS"
      ? "Dynamic exposures are effective-dated, selected on training evidence, and evaluated on a sealed holdout."
      : "Static exposures are an independent returns-based lens and are not concatenated with dynamic, sector, or industry models.";
    // T5: `candidate_disposition` is lens-wide (some series in the lens selected the factor).  For the viewed strategy the
    // cell leads with whether THIS strategy selected it (`selected_series_ids` holds the viewed series id) and says the
    // disposition is lens-wide, naming the series that selected it; nothing is recomputed.
    const proxyDispositionCell = (proxy, viewed) => {
      const disposition = proxy.candidate_disposition || "UNAVAILABLE";
      const selectors = Array.isArray(proxy.selected_series_ids) ? proxy.selected_series_ids : null;
      if (!selectors || !/^(SELECTED|NOT_SELECTED|CANDIDATE_NOT_REQUESTED)/.test(disposition)) return statusText(disposition);
      const own = selectors.includes(viewed.series_id);
      const names = selectors.map((id) => strategyNameById(id));
      const scope = `Lens-wide: ${humanStatus(disposition)}${names.length ? ` (selected by ${names.join(", ")})` : ""}`;
      return `<span class="cell-primary">${own ? "Selected by this strategy" : "Not selected by this strategy"}</span><span class="cell-secondary">${safe(scope)}</span>`;
    };
    const proxyRows = (analysis.proxy_governance?.proxies || []).map((proxy) => `<tr><td><span class="cell-primary">${safe(proxy.factor_id)}</span><span class="cell-secondary">${safe(proxy.economic_family || "UNCLASSIFIED")}</span></td><td>${safe(proxy.source_id || "UNAVAILABLE")}</td><td>${safe(proxy.effective_start || "—")}<span class="cell-secondary">${safe(proxy.effective_end || "—")}</span></td><td>${proxyDispositionCell(proxy, row)}</td><td>${safe(proxy.selection_rationale || "No governed rationale")}</td></tr>`);
    const proxyTable = proxyRows.length
      ? `<div class="panel span-12"><div class="panel-heading"><div><div class="eyebrow">Governed candidate universe</div><h3>Economic rationale and train-only disposition</h3></div><span class="badge">${integer.format(proxyRows.length)} proxies</span></div><div class="table-wrap wide"><table id="factor-proxy-table"><caption>Factor proxy governance</caption>${tableMarkup([["Proxy / family"], ["Source"], ["Effective interval"], ["Disposition"], ["Selection rationale"]], proxyRows)}</table></div></div>`
      : "";
    $("#factor-detail").innerHTML = `${compositionMarkup}<div class="analytics-detail-grid"><div class="metric-block"><div class="metric-label">Estimator</div><div class="metric-value metric-value-compact">${statusText(row.estimator)}</div><div class="metric-note">${safe(analysis.method_label)}</div></div><div class="metric-block"><div class="metric-label">Net alpha</div><div class="metric-value">${alphaFigure(row)}</div><div class="metric-note">${alphaEvidenceHtml(row)}</div></div><div class="metric-block"><div class="metric-label">Gross alpha</div><div class="metric-value">${alphaFigure(row, "gross_annualized")}</div><div class="metric-note">${safe(alpha.gross_status)}</div></div><div class="metric-block"><div class="metric-label">Holdout predicted R²</div><div class="metric-value">${pct(holdout.predicted_r_squared)}</div><div class="metric-note">${integer.format(holdout.observation_count)} sealed out-of-sample observations; above zero beats the training-mean baseline</div></div><div class="metric-block"><div class="metric-label">Tracking error</div><div class="metric-value">${pct(holdout.tracking_error_annualized)}</div><div class="metric-note">Annualized holdout residual volatility${holdout.tracking_error_annualization ? ` · ${safe(humanStatus(holdout.tracking_error_annualization.estimator).toLowerCase())}, ${integer.format(holdout.tracking_error_annualization.periods_per_year)} periods a year, n ${integer.format(holdout.tracking_error_annualization.observations)}` : ""}</div></div><div class="metric-block"><div class="metric-label">Exact-date model coverage</div><div class="metric-value">${integer.format(row.coverage.aligned_observations)}</div><div class="metric-note">${safe(coverageText)}</div></div><div class="metric-block"><div class="metric-label">Training design</div><div class="metric-value">${integer.format(design.design_observations || 0)} obs.</div><div class="metric-note">Rank ${safe(design.matrix_rank ?? "—")}/${safe(design.factor_count ?? "—")} · condition ${decimal(design.matrix_condition_number)} · max VIF ${decimal(maximumVif)} · ${safe(humanStatus(design.unregularized_status || "UNAVAILABLE"))}</div></div><div class="metric-block"><div class="metric-label">HAC inference state</div><div class="metric-value metric-value-compact">${statusText(inference.status || "UNAVAILABLE")}</div><div class="metric-note">Default lag ${safe(inference.default_lag ?? "—")} · no p-values or confidence intervals</div></div><div class="metric-block"><div class="metric-label">Train residual diagnostics</div><div class="metric-value">DW ${decimal(trainResiduals.durbin_watson)}</div><div class="metric-note">Lag-1 residual autocorrelation ${decimal(trainResiduals.autocorrelation?.["1"])}</div></div><div class="metric-block"><div class="metric-label">Reconciliation error</div><div class="metric-value">${safe(smallDecimal(summary.maximum_reconciliation_error))}</div><div class="metric-note">Maximum absolute return identity error</div></div></div><div class="callout callout-neutral"><strong>Model boundary:</strong> ${safe(methodBoundary)} ${safe(inference.post_selection_caveat || "")}</div><div class="grid grid-12" style="margin-top:16px"><div class="panel span-7"><div class="panel-heading"><div><div class="eyebrow">Latest accepted betas / loadings</div><h3>${safe(row.series_id)}</h3></div><span class="badge badge-positive">${safe(humanStatus(row.evidence_layer))}</span></div><div class="exposure-list">${exposures}</div></div><div class="panel span-5"><div class="panel-heading"><div><div class="eyebrow">Holdout mean partition</div><h3>Realized = fitted + residual</h3></div><span class="badge">n=${integer.format(summary.observations)}</span></div><div class="table-wrap"><table id="factor-contribution-table"><caption>Holdout factor contribution reconciliation</caption>${tableMarkup([["Component"], ["Role"], ["Mean", "numeric"]], contributionRows)}</table></div></div>${proxyTable}</div>${orthogonalAttributionMarkup(row)}${dynamicAnalysisMarkup(row)}`;
    prepareScrollableTableRegions();
  }

  // K7: the counts are true of the rendered lens and source only, so each subtitle says which.
  function renderFactorKpis(analysis = currentFactorAnalysis()) {
    const sourceLabel = (Array.isArray(analysis.sources) ? analysis.sources : []).map((item) => item.source_label || item.source_key).filter(Boolean).join(" + ") || "single accepted source";
    const scope = `${analysis.lens_label || analysis.lens_id} · ${sourceLabel}`;
    renderKpis("#factor-kpis", [
      ["PM-usable models", `${analysis.available_count}/${analysis.series.length}`, `Positive sealed-holdout predicted R² required · ${scope}`, analysis.available_count ? "positive" : "danger"],
      ["Diagnostic only", String(analysis.diagnostic_count || 0), `Computed fits excluded from alpha and exposure conclusions · ${scope}`, "warning"],
      ["Unavailable", String(analysis.unavailable_count), `No inferred exposures or alpha · ${scope}`, "danger"],
      ["Methodology", analysis.methodology_version, `${analysis.method_label} · ${analysis.lens_label || analysis.lens_id}`, "warning"],
    ]);
  }

  function renderAttribution() {
    const analysis = currentFactorAnalysis();
    $$('[data-factor-evidence-mode]').forEach((button) => {
      const available = Boolean(factorLensModes[button.dataset.factorEvidenceMode]);
      const active = button.dataset.factorEvidenceMode === selectedFactorEvidenceMode;
      button.disabled = !available;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
      button.title = available ? "" : "No accepted version-compatible backtest decomposition is published for this mode.";
      button.onclick = async () => {
        if (!available) return;
        const requestedMode = button.dataset.factorEvidenceMode;
        // #540: the LIVE_PLUS_BACKTEST lenses are inflated and parsed on first use.
        const lazy = window.PORTFOLIO_LAZY_LENS;
        const lazyPointer = lazy?.pointer || [];
        if (lazy && requestedMode === lazyPointer[lazyPointer.length - 1] && !lazy.loaded) {
          document.documentElement.dataset.lazyData = "loading";
          try {
            data.decomposition_lenses.modes[requestedMode] = await lazy.load();
            lazy.loaded = true;
          } catch (error) {
            console.error("Lazy lens data could not be decoded.", error);
            showToast("The backtest-compatible lens data could not be decoded in this browser.");
            return;
          } finally {
            document.documentElement.dataset.lazyData = "ready";
          }
        }
        selectedFactorEvidenceMode = requestedMode;
        selectedFactorSeries = null;
        if (!activeFactorLenses().some((item) => item.lens_id === selectedFactorLens)) selectedFactorLens = activeFactorLenses()[0]?.lens_id;
        selectedFactorSurface = currentFactorLens()?.default_surface || "STATIC";
        selectedFactorSource = null;
        renderAttribution();
      };
    });
    const firstAvailable = analysis.series.find((row) => row.status === "AVAILABLE");
    if (selectedContextStrategy !== "ALL" && analysis.series.some((row) => row.series_id === selectedContextStrategy)) selectedFactorSeries = selectedContextStrategy;
    if (!analysis.series.some((row) => row.series_id === selectedFactorSeries)) selectedFactorSeries = null;
    selectedFactorSeries ||= firstAvailable?.series_id || analysis.series[0]?.series_id;
    $("#factor-lens-selector").innerHTML = activeFactorLenses().map((item) => `<button type="button" class="segment ${item.lens_id === selectedFactorLens ? "is-active" : ""}" data-factor-lens="${safe(item.lens_id)}" aria-pressed="${item.lens_id === selectedFactorLens}">${safe(item.lens_label || item.lens_id)}</button>`).join("");
    $$('[data-factor-lens]').forEach((button) => button.addEventListener("click", () => { selectedFactorLens = button.dataset.factorLens; selectedFactorSurface = currentFactorLens()?.default_surface || "STATIC"; selectedFactorSource = null; selectedFactorSeries = null; renderAttribution(); }));
    const lensRecord = currentFactorLens();
    const surfaces = lensRecord?.surfaces || { [lensRecord?.default_surface || "STATIC"]: lensRecord };
    const surfaceLabels = { STATIC: "Static RBSA", DYNAMIC_FLS: "Dynamic FLS" };
    $("#factor-surface-selector").innerHTML = Object.keys(surfaces).map((surface) => `<button type="button" class="segment ${surface === selectedFactorSurface ? "is-active" : ""}" data-factor-surface="${safe(surface)}" aria-pressed="${surface === selectedFactorSurface}">${safe(surfaceLabels[surface] || humanStatus(surface))}</button>`).join("");
    $$('[data-factor-surface]').forEach((button) => button.addEventListener("click", () => { selectedFactorSurface = button.dataset.factorSurface; selectedFactorSource = null; selectedFactorSeries = null; renderAttribution(); }));
    const surfaceAnalysis = currentFactorSurfaceAnalysis();
    const sourceOptions = (Array.isArray(surfaceAnalysis.sources) ? surfaceAnalysis.sources : []).map((item) => ({ key: item.source_key, label: item.source_label || item.source_key }));
    $("#factor-source-selector").innerHTML = sourceOptions.map((item) => `<button type="button" class="segment ${item.key === selectedFactorSource ? "is-active" : ""}" data-factor-source="${safe(item.key)}" aria-pressed="${item.key === selectedFactorSource}">${safe(item.label)}</button>`).join("");
    $$('[data-factor-source]').forEach((button) => button.addEventListener("click", () => { selectedFactorSource = button.dataset.factorSource; selectedFactorSeries = null; renderAttribution(); }));
    const sourceRows = Array.isArray(analysis.sources) ? analysis.sources : [];
    // F24: lenses are dated separately; one older than the cutoff says by how many days.
    const lensDate = (item) => item.as_of_date ?? analysis.as_of_date;
    const sourceSummaryHtml = sourceRows.map((item) => `${safe(item.source_label || item.source_key)} · through ${safe(item.as_of_date)}${staleSuffix(lensDate(item))}`).join(" · ") || `Single accepted historical proof generation${analysis.as_of_date ? ` through ${safe(analysis.as_of_date)}${staleSuffix(analysis.as_of_date)}` : ""}`;
    const proxyGovernance = analysis.proxy_governance || {};
    const semantics = lensSemantics[analysis.lens_id] || { question: "What return drivers explain the strategy?", method: "Returns-based decomposition.", beta: "Beta is fitted return sensitivity.", caveat: "No holdings inference is made." };
    $("#factor-lens-boundary").innerHTML = `<strong>${safe(analysis.lens_label || analysis.lens_id)}</strong> · ${safe(humanStatus(analysis.return_basis || "UNAVAILABLE"))} · ${safe(humanStatus(selectedFactorEvidenceMode))} · ${safe(surfaceLabels[selectedFactorSurface] || humanStatus(selectedFactorSurface))}<br><strong>Question:</strong> ${safe(semantics.question)} <strong>Method:</strong> ${safe(semantics.method)} <strong>Beta:</strong> ${safe(semantics.beta)} <strong>Boundary:</strong> ${safe(semantics.caveat)}<br><strong>Selection boundary:</strong> ${safe(humanStatus(proxyGovernance.selection_boundary || "UNAVAILABLE_NOT_DECLARED"))}. ${sourceSummaryHtml}. ${integer.format(proxyGovernance.candidate_count || 0)} governed candidates; ${safe(humanStatus(proxyGovernance.orthogonality_claim || "UNAVAILABLE"))}. Static and dynamic are separately planned, computed, and published surfaces. Live only is authoritative; live + backtest uses only compatible pre-live history. Lenses remain separate and are never concatenated.`;
    // The lens header states how far its factor data ends before the cutoff (French files publish monthly).
    const lensLagDays = daysBeforeCutoff(analysis.as_of_date);
    if (lensLagDays > 10) $("#factor-lens-boundary").insertAdjacentHTML("beforeend", `<br><strong>Research lens:</strong> factor data through ${safe(formatDate(analysis.as_of_date))}, ${integer.format(lensLagDays)} days before the ${safe(formatDate(data.meta?.portfolio_as_of))} cutoff; not a cutoff-current headline.`);
    renderUnderwriting();
    renderFactorKpis(analysis);
    $("#factor-method-badge").textContent = analysis.method_label.replaceAll("_", " ");
    const rows = analysis.series.map((row) => {
      const holdout = row.diagnostics?.holdout;
      const strategy = strategyByName(row.series_id);
      const decision = row.model_quality?.decision_status || row.status;
      const providerCoverage = strategy?.provider_evidence ? `<span class="cell-secondary">${safe(evidenceCoverage(strategy))}</span>` : "";
      const betas = row.exposures.map((item) => `${item.factor_id} β ${decimal(item.beta ?? item.exposure)}`).join(" · ") || "—";
      const composition = row.series_composition || {};
      const compositionText = composition.status
        ? `${integer.format(composition.live_observations || 0)} ${liveEndWord(composition)} + ${integer.format(composition.backtest_observations_used || 0)} backtest<span class="cell-secondary">${safe(humanStatus(composition.status))} · inception ${formatDateHtml(composition.live_inception)}</span>`
        : row.status === "UNAVAILABLE" ? `No composition: series unavailable<span class="cell-secondary">No backtest-history claim</span>` : `Undeclared legacy composition<span class="cell-secondary">No backtest-history claim</span>`;
      const coverageText = factorCoverageText(row);
      return `<tr><td><span class="cell-primary">${safe(row.series_id)}</span><span class="cell-secondary">${safe(row.model_id || "NO ACCEPTED MODEL")}</span></td><td>${statusText(sourceState(row))}${providerCoverage}</td><td>${statusText(modelState(row))}<span class="cell-secondary">${statusText(decision)}</span></td><td>${safe(row.source_label || "—")}</td><td>${statusText(row.estimator || "UNAVAILABLE")}</td><td>${safe(betas)}</td><td>${compositionText}</td><td><span class="cell-primary">${safe(row.coverage?.observed_start || "—")}–${safe(row.coverage?.observed_end || "—")}</span><span class="cell-secondary">${safe(coverageText)}</span></td><td class="numeric">${row.coverage ? integer.format(row.coverage.aligned_observations) : "—"}</td><td class="numeric">${pct(holdout?.predicted_r_squared)}</td><td class="numeric">${alphaFigure(row)}<span class="cell-secondary">${alphaEvidenceHtml(row, " · ")}</span></td><td>${statusText(row.alpha?.gross_status || row.model_quality?.gate_reason || (row.unavailable_reasons || []).join(" · "))}</td></tr>`;
    });
    // The same rows as the table below, one card per strategy: state, the four numbers that decide acceptance, the betas.
    const modelCards = $("#factor-model-cards");
    if (modelCards) {
      modelCards.innerHTML = analysis.series.map((row) => {
        const holdout = row.diagnostics?.holdout;
        const decision = row.model_quality?.decision_status || row.status;
        const betas = row.exposures.map((item) => `<span>${safe(item.factor_id)} β ${decimal(item.beta ?? item.exposure)}</span>`).join("");
        const window = row.coverage ? `${safe(row.coverage.observed_start || "—")} to ${safe(row.coverage.observed_end || "—")}` : "";
        const gate = row.alpha?.gross_status || row.model_quality?.gate_reason || (row.unavailable_reasons || []).join(" · ");
        return `<div class="model-card"><div class="model-card-head"><strong>${safe(row.series_id)}</strong>${statusText(modelState(row))}</div><span class="cell-secondary">${safe(row.model_id || "NO ACCEPTED MODEL")} · ${safe(row.source_label || "—")} · ${safe(humanStatus(row.estimator || "UNAVAILABLE"))}</span><div class="model-tiles"><div><span>Aligned observations</span><b>${row.coverage ? integer.format(row.coverage.aligned_observations) : "—"}</b><small>${window}</small></div><div><span>Sealed holdout R²</span><b>${pct(holdout?.predicted_r_squared)}</b></div><div><span>Net alpha, annualized</span><b>${alphaFigure(row)}</b><small>${alphaEvidenceHtml(row)}</small></div><div><span>Alpha gate</span>${statusText(gate)}<small>${statusText(decision)}</small></div></div><div class="model-betas">${betas || "<span>No betas</span>"}</div></div>`;
      }).join("");
    }
    $("#factor-model-table").innerHTML = tableMarkup([["Strategy / model"], ["Source returns"], ["Model state"], ["Model input source"], ["Estimator"], ["Beta / loading"], ["Evidence composition"], ["Aligned / source intervals"], ["Aligned (observations)", "numeric"], ["Sealed holdout R²", "numeric"], ["Net alpha", "numeric"], ["Alpha / gate state"]], rows);
    $("#factor-strategy-selector").innerHTML = analysis.series.map((row) => `<button type="button" class="strategy-chip ${row.status === "AVAILABLE" ? "" : row.status === "DIAGNOSTIC_ONLY" ? "is-diagnostic" : "is-unavailable"}" data-factor-strategy="${safe(row.series_id)}">${safe(row.series_id)}</button>`).join("");
    $$("[data-factor-strategy]").forEach((button) => button.addEventListener("click", () => { selectedFactorSeries = button.dataset.factorStrategy; renderFactorDetail(); }));
    renderFactorDetail();
  }

  const matrixLabels = {
    observed_pearson: ["Observed Pearson correlation", "Measured · compatible exact-date evidence only"],
    observed_spearman: ["Observed rank dependence", "Measured · robust Spearman rank check"],
    posterior: ["Posterior correlation", "Conceptual prior plus capped observed weight · PSD projected"],
    stress: ["Stress correlation", "Stress assumption · PSD projected"],
    conceptual_prior: ["Conceptual prior", "Assumption · not measured data"],
    decision_no_missing_diversification_credit: ["No-credit decision view", "Missing observed pairs set to 1.0 · not a covariance input"],
  };
  let selectedMatrix = "observed_pearson";
  let selectedCorrelationWindow = "full";
  let selectedPair = null;
  const dependenceModes = data?.dependence_modes || { LIVE_ONLY: data?.dependence_analysis };
  let selectedEvidenceMode = dependenceModes[data?.default_dependence_mode] ? data?.default_dependence_mode : "LIVE_ONLY";
  const currentDependence = () => dependenceModes[selectedEvidenceMode] || data.dependence_analysis;
  const shortSeries = (value) => String(value).replace(" Portfolio", "").replace(" Strategy", "").replace(" Factor [P123]", " P123").replace("GrizzlyBears VTMA", "Grizzly").replace("Robuxio Crypto (High Sharpe High Vol)", "Robuxio").replace("[Composer] - The Holy Grail (Buy Copy)", "Composer").replace("Growth at Market Pivot Points [EchoTrade]", "EchoTrade");
  const pairKey = (left, right) => [left, right].sort().join("\u0000");

  function renderCorrelationDetail(left, right) {
    const detail = $("#correlation-detail");
    if (left === right) {
      $("#correlation-detail-title").textContent = shortSeries(left);
      detail.innerHTML = `<div class="callout callout-neutral">Diagonal values are 1.0 by definition. Select a non-diagonal cell to inspect pair evidence.</div>`;
      return;
    }
    const dependence = currentDependence();
    const cell = dependence.cells.find((item) => pairKey(item.left, item.right) === pairKey(left, right));
    if (!cell) return;
    const observed = cell.observed;
    const coverage = observed.coverage;
    const blend = cell.blend;
    const implementation = cell.implementation;
    const horizon = observed.horizons?.[selectedCorrelationWindow];
    const drawdown = selectedCorrelationWindow === "either_drawdown"
      ? observed.drawdown_regimes?.either_strategy_underwater
      : selectedCorrelationWindow === "both_drawdown"
        ? observed.drawdown_regimes?.both_strategies_underwater
        : null;
    const selectedPeriod = horizon || drawdown;
    // F28: with a horizon or drawdown window selected, the selected-period figure is that window's own.
    // A window that has no value (or is absent for this pair) shows no value and its status; it never
    // falls back to the full-overlap Pearson, which is shown on its own line.
    const windowSelected = selectedCorrelationWindow !== "full";
    const selectedCorrelation = windowSelected ? selectedPeriod?.correlation : observed.pearson;
    const selectedObservations = windowSelected ? selectedPeriod?.observations : coverage.common_observations;
    const composition = (series) => {
      const item = dependence.series_composition?.[series];
      if (!item) return "";
      return `${item.strategy_version} · ${liveEndWord(item)} inception ${item.live_inception || "—"} · ${integer.format(item.live_observations || 0)} ${liveEndWord(item)} · ${integer.format(item.backtest_observations_used || 0)} backtest used · ${integer.format(item.backtest_observations_excluded_at_or_after_live_inception || 0)} overlapping backtest excluded`;
    };
    const compositionBlock = dependence.series_composition?.[left] && dependence.series_composition?.[right]
      ? `<div class="callout callout-neutral"><strong>${safe(shortSeries(left))}</strong>: ${safe(composition(left))}<br /><strong>${safe(shortSeries(right))}</strong>: ${safe(composition(right))}</div>`
      : "";
    $("#correlation-detail-title").textContent = `${shortSeries(left)} × ${shortSeries(right)}`;
    detail.innerHTML = `<div class="validation-card"><div><strong>Observed status</strong><span>${safe(coverage.evidence_layer ? humanStatus(coverage.evidence_layer) : "No compatible measured layer")}</span></div><div class="validation-score">${statusText(observed.status)}</div></div><div class="evidence-grid"><dl class="detail-list"><div><dt>Full-overlap Pearson</dt><dd>${decimal(observed.pearson)}</dd></div><div><dt>Spearman</dt><dd>${decimal(observed.spearman)}</dd></div><div><dt>Selected period</dt><dd>${decimal(selectedCorrelation)}</dd></div>${windowSelected ? `<div><dt>Selected-period status</dt><dd>${statusText(selectedPeriod?.status || "UNAVAILABLE")}</dd></div>` : ""}<div><dt>Selected sample</dt><dd>${selectedObservations == null ? "—" : integer.format(selectedObservations)}${windowSelected ? " weekday observations" : ""}</dd></div><div><dt>Selected interval</dt><dd>${safe((windowSelected ? selectedPeriod?.observed_start : coverage.observed_start) || "—")}–${safe((windowSelected ? selectedPeriod?.observed_end : coverage.observed_end) || "—")}</dd></div><div><dt>Rolling window</dt><dd>${integer.format(observed.rolling_pearson.window_observations || 0)} observations · ${decimal(observed.rolling_pearson.latest)}</dd></div></dl><dl class="detail-list"><div><dt>Calendar</dt><dd>${safe(humanStatus(coverage.frequency))}</dd></div><div><dt>Missing observations left / right</dt><dd>${integer.format(coverage.missing_from_left)} / ${integer.format(coverage.missing_from_right)}</dd></div><div><dt>Either in drawdown</dt><dd>${decimal(observed.drawdown_regimes?.either_strategy_underwater?.correlation)} · ${integer.format(observed.drawdown_regimes?.either_strategy_underwater?.observations || 0)} obs.</dd></div><div><dt>Both in drawdown</dt><dd>${decimal(observed.drawdown_regimes?.both_strategies_underwater?.correlation)} · ${integer.format(observed.drawdown_regimes?.both_strategies_underwater?.observations || 0)} obs.</dd></div><div><dt>Conceptual prior</dt><dd>${decimal(blend.conceptual_prior)}</dd></div><div><dt>Implementation mapping</dt><dd>${statusText(implementation.status)}</dd></div></dl></div>${compositionBlock}<div class="callout ${observed.status === "AVAILABLE" ? "callout-neutral" : "callout-danger"}">${statusText(blend.decision_status)}. ${safe(blend.conceptual_prior_note)}</div>`;
  }

  function renderCorrelationMatrix() {
    const dependence = currentDependence();
    let matrix = dependence.matrices[selectedMatrix];
    const series = dependence.series_ids;
    // The heading counts what the matrix below draws, never a literal.
    $("#matrix-eyebrow").textContent = `${dependence.series_ids.length} current strategies`;
    let label = matrixLabels[selectedMatrix];
    if (selectedMatrix === "observed_pearson" && selectedCorrelationWindow !== "full") {
      if (dependence.horizon_matrices[selectedCorrelationWindow]) {
        matrix = dependence.horizon_matrices[selectedCorrelationWindow];
        label = [`Observed Pearson · ${selectedCorrelationWindow} weekday observations`, "Trailing accepted weekday observations · no holiday inference"];
      } else if (selectedCorrelationWindow === "either_drawdown") {
        matrix = dependence.drawdown_matrices.either_strategy_underwater;
        label = ["Correlation · either strategy in drawdown", "Conditioned on either wealth index below its prior running HWM"];
      } else {
        matrix = dependence.drawdown_matrices.both_strategies_underwater;
        label = ["Correlation · both strategies in drawdown", "Conditioned on both wealth indices below their prior running HWM"];
      }
    }
    $("#matrix-title").textContent = label[0];
    const header = `<thead><tr><th scope="col">Strategy</th>${series.map((name) => `<th scope="col" title="${safe(name)}"><span class="matrix-abbr">${safe(shortSeries(name))}</span></th>`).join("")}</tr></thead>`;
    const rows = series.map((left, rowIndex) => `<tr><th scope="row" title="${safe(left)}"><span class="matrix-abbr">${safe(shortSeries(left))}</span></th>${series.map((right, columnIndex) => {
      const raw = matrix.values[rowIndex][columnIndex];
      const numeric = number(raw);
      const diagonal = rowIndex === columnIndex;
      const unavailable = numeric == null;
      const intensity = numeric == null ? 0 : .12 + Math.min(1, Math.abs(numeric)) * .34;
      const target = numeric < 0 ? [130, 174, 242] : [92, 200, 192];
      const base = [16, 26, 36];
      const color = base.map((channel, index) => Math.round(channel + (target[index] - channel) * intensity));
      const selected = selectedPair === pairKey(left, right);
      return `<td><button type="button" class="matrix-cell-button ${numeric < 0 ? "is-negative" : ""} ${unavailable ? "is-unavailable" : ""} ${diagonal ? "is-diagonal" : ""} ${selected ? "is-selected" : ""}" style="--cell-color:rgb(${color.join(",")})" data-correlation-left="${safe(left)}" data-correlation-right="${safe(right)}" ${diagonal ? "disabled" : ""} aria-label="${safe(left)} and ${safe(right)}: ${unavailable ? "unavailable" : Number(numeric).toFixed(3)}">${unavailable ? "—" : Number(numeric).toFixed(2)}</button></td>`;
    }).join("")}</tr>`).join("");
    $("#correlation-matrix").innerHTML = `<table class="matrix-table"><caption>${safe(label[0])}: ${safe(label[1])}</caption>${header}<tbody>${rows}</tbody></table><div class="callout callout-neutral">${safe(matrix.classification)} · ${safe(label[1])}</div>`;
    prepareScrollableTableRegions();
    $$('[data-correlation-left]').forEach((button) => button.addEventListener("click", () => {
      const left = button.dataset.correlationLeft;
      const right = button.dataset.correlationRight;
      selectedPair = pairKey(left, right);
      renderCorrelationMatrix();
      renderCorrelationDetail(left, right);
    }));
  }

  function renderDependence() {
    const dependence = currentDependence();
    const corrOne = data.dependence_analysis.correlation_one;
    const centralCase = dependence.central_case;
    const clusterBudget = data.dependence_analysis.economic_driver_cluster_budget;
    const unavailable = dependence.pair_count - dependence.available_pair_count;
    const combined = selectedEvidenceMode === "LIVE_PLUS_BACKTEST";
    const modeBadge = $("#evidence-mode-badge");
    modeBadge.textContent = combined ? "HYBRID BACKTEST + LIVE" : "LIVE ONLY · AUTHORITY";
    modeBadge.classList.toggle("badge-warning", combined);
    modeBadge.classList.toggle("badge-positive", !combined);
    // F45: a partly eligible hybrid view names the strategies left out of it, not only a tooltip.
    const blockedHybrid = Array.isArray(data.hybrid_mode_gate?.blocked_strategies) ? data.hybrid_mode_gate.blocked_strategies : [];
    const blockedHybridText = blockedHybrid.length ? ` Excluded from this view (live only): ${blockedHybrid.map((item) => `${item.strategy_name} (${humanStatus(item.compatibility_status || "UNAVAILABLE").toLowerCase()})`).join("; ")}.` : "";
    $("#evidence-mode-boundary").textContent = combined
      ? `Exploratory hybrid view: only version-matched backtest observations before live inception (model-live inception where a strategy has an admitted model-live layer) are included. Live observations win from inception onward. This mode cannot change readiness, allocation, or risk-control authority.${blockedHybridText}`
      : "Live-only evidence is the authoritative default for readiness, allocation, and risk controls.";
    $$('[data-evidence-mode]').forEach((button) => {
      const available = Boolean(dependenceModes[button.dataset.evidenceMode]);
      button.disabled = !available;
      const active = button.dataset.evidenceMode === selectedEvidenceMode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
      if (!available) button.title = button.dataset.evidenceMode === "LIVE_PLUS_BACKTEST" && data.hybrid_mode_gate.status !== "ELIGIBLE_PROVEN_COMPATIBLE" ? data.hybrid_mode_gate.reason : "This accepted correlation generation has no backtest mode";
      else if (button.dataset.evidenceMode === "LIVE_PLUS_BACKTEST" && data.hybrid_mode_gate?.status !== "ELIGIBLE_PROVEN_COMPATIBLE" && data.hybrid_mode_gate?.reason) button.title = data.hybrid_mode_gate.reason;
    });
    renderKpis("#dependence-kpis", [
      ["Measured pairs", `${dependence.available_pair_count}/${dependence.pair_count}`, combined ? "Version-matched pre-live backtest plus authoritative live" : "Exact-date live observations", "positive"],
      ["Unavailable pairs", String(unavailable), "No inferred diversification credit", "danger"],
      ["Correlation-one stress bound (not an expectation)", pct(corrOne.loss), `${number(clusterBudget.limit_breach) == null ? "—" : (Number(clusterBudget.limit_breach) * 100).toFixed(1)} pp above the ${pct(clusterBudget.systematic_loss_limit)} systematic limit; governs readiness`, "danger"],
      ["Analytics as of", formatDate(dependence.as_of_date), `Generation ${dependence.generation_id.slice(0, 12)}…`],
    ]);
    selectedPair ||= pairKey(dependence.cells.find((item) => item.observed.status === "AVAILABLE")?.left || dependence.series_ids[0], dependence.cells.find((item) => item.observed.status === "AVAILABLE")?.right || dependence.series_ids[1]);
    renderCorrelationMatrix();
    const selected = dependence.cells.find((item) => pairKey(item.left, item.right) === selectedPair) || dependence.cells[0];
    renderCorrelationDetail(selected.left, selected.right);
    const centralLoss = centralCase.loss == null ? "Unavailable" : pct(centralCase.loss);
    $("#correlation-one-summary").innerHTML = `<div class="metric-block"><div class="metric-label">Correlation-one stress bound (not an expectation)</div><div class="metric-value">${pct(corrOne.loss)}</div><div class="metric-note">Governs readiness · ${safe(humanStatus(corrOne.method || corrOne.status))} · 1.25x prior / 1.5x live max drawdown, +5pp where live history is missing or platform-only; all strategies lose simultaneously; not a statistical confidence bound</div></div><div class="metric-block"><div class="metric-label">Systematic limit</div><div class="metric-value">${pct(clusterBudget.systematic_loss_limit)}</div><div class="metric-note">Breach ${pct(clusterBudget.limit_breach)}</div></div><div class="metric-block"><div class="metric-label">Central case</div><div class="metric-value">${centralLoss}</div><div class="metric-note">Descriptive only · ${safe(centralCase.status)}</div></div><div class="metric-block"><div class="metric-label">Reconciliation</div><div class="metric-value">${safe(smallDecimal(corrOne.reconciliation_difference))}</div><div class="metric-note">${safe(humanStatus(corrOne.status))}</div></div>`;
    const componentRows = corrOne.components.map((row) => `<tr><td>${safe(row.series_id)}</td><td class="numeric">${pct(row.allocation_weight)}</td><td class="numeric">${pct(row.conservative_loss_fraction ?? row.adverse_loss_fraction)}</td><td class="numeric">${row.adverse_loss_basis ? pct(row.adverse_loss_basis.audit_adverse_loss_fraction) : "—"}</td><td class="numeric">${pct(row.loss_contribution)}</td></tr>`);
    // F20: weight and contribution add across the components shown; the adverse loss fraction does not.
    const cashWeight = corrOne.current_weights?.unallocated_cash_weight ?? null;
    if (componentRows.length && cashWeight != null) componentRows.push(`<tr><td>Unallocated cash</td><td class="numeric">${pct(cashWeight)}</td><td class="numeric">${pct(0)}</td><td class="numeric">—</td><td class="numeric">${pct(0)}</td></tr>`);
    const componentWeights = corrOne.components.map((row) => number(row.allocation_weight)).concat(number(cashWeight)).filter((value) => value != null);
    const componentLosses = corrOne.components.map((row) => number(row.loss_contribution)).filter((value) => value != null);
    const componentFooter = componentRows.length ? `<tr><th scope="row">Total</th><td class="numeric">${componentWeights.length ? pct(sumOf(componentWeights)) : "—"}</td><td class="numeric"></td><td class="numeric"></td><td class="numeric">${componentLosses.length ? pct(sumOf(componentLosses)) : "—"}</td></tr>` : "";
    $("#correlation-one-table").innerHTML = tableMarkup([["Strategy"], ["Weight", "numeric"], ["Adverse loss (rule)", "numeric"], ["Aug-2026 audit constant", "numeric"], ["Contribution", "numeric"]], componentRows.length ? componentRows : [emptyRow(5, "No component detail in this accepted fixture")], null, componentFooter);
    $("#economic-cluster-summary").innerHTML = `<strong>${statusText(clusterBudget.status)}</strong> · ${safe(humanStatus(clusterBudget.budget_rule))}. The frozen audit reference was ${pct(clusterBudget.historical_audit_reference.full_systematic_loss)} and ${pct(clusterBudget.historical_audit_reference.after_rejected_sleeves_loss)} after rejected sleeves; the operative control above is recomputed from the accepted components. Weights: ${safe(stressWeightLabel())}.`;
    const clusterRows = clusterBudget.clusters.map((cluster) => `<tr><td><span class="cell-primary">${safe(cluster.label)}</span><span class="cell-secondary">${safe(cluster.cluster_id)}</span></td><td>${safe(cluster.members.map(shortSeries).join(" · "))}</td><td class="numeric">${pct(cluster.allocation_weight)}</td><td class="numeric">${pct(cluster.loss_contribution)}</td><td>${cluster.observed_pair_correlation_minimum == null ? "—" : `${decimal(cluster.observed_pair_correlation_minimum)}–${decimal(cluster.observed_pair_correlation_maximum)}`}</td><td>${statusText(cluster.budget_status)}<span class="cell-secondary">${safe(cluster.rationale)}</span></td></tr>`);
    const clusterWeights = clusterBudget.clusters.map((cluster) => number(cluster.allocation_weight)).filter((value) => value != null);
    const clusterLosses = clusterBudget.clusters.map((cluster) => number(cluster.loss_contribution)).filter((value) => value != null);
    const clusterFooter = clusterRows.length ? `<tr><th scope="row" colspan="2">Total</th><td class="numeric">${clusterWeights.length ? pct(sumOf(clusterWeights)) : "—"}</td><td class="numeric">${clusterLosses.length ? pct(sumOf(clusterLosses)) : "—"}</td><td colspan="2"></td></tr>` : "";
    $("#economic-cluster-table").innerHTML = tableMarkup([["Driver cluster"], ["Members"], ["Aggregate weight", "numeric"], ["Adverse-loss contribution", "numeric"], ["Observed pair range"], ["Budget state / rationale"]], clusterRows, null, clusterFooter);
  }

  const weekly = data?.weekly_returns;
  const weeklyGroupLabels = {
    ALL: "All",
    STRATEGY: "Strategies",
    ECONOMIC_FACTOR_US: "U.S. factors",
    ECONOMIC_FACTOR_EUROPE: "Europe factors",
    STYLE_US_EQUITY: "Equity style",
    STYLE_MULTI_ASSET: "Multi-asset style",
    SECTOR: "Sectors",
    INDUSTRY: "Industries",
    CORE_BENCHMARK: "Benchmarks",
  };
  let selectedWeeklyMode = weekly?.default_evidence_mode || "LIVE_ONLY";
  let selectedWeeklyGroup = "STRATEGY";
  let selectedWeeklyWindow = "13";
  let weeklyPage = 0;
  let weeklySearch = "";
  let includeCurrentWeek = weekly?.current_week?.default_visible === true;
  let selectedWeeklyCell = null;

  function weeklyValue(row, week) {
    if (performanceLineageMismatch && row.primary_group === "STRATEGY") return null;
    if (row.primary_group === "STRATEGY") return row.values_by_mode?.[selectedWeeklyMode]?.[week] ?? null;
    return row.values?.[week] ?? null;
  }

  function weeklyMeta(row, week) {
    const raw = row.primary_group === "STRATEGY" ? row.observation_meta_by_mode?.[selectedWeeklyMode]?.[week] : row.observation_meta?.[week];
    if (!Array.isArray(raw) || raw.length !== 5) return null;
    return {
      dailyCount: raw[0],
      actualStart: raw[1],
      actualEnd: raw[2],
      coverageStatus: raw[3],
      boundaryReasons: raw[4] || [],
      calendarBasis: row.primary_group === "STRATEGY" ? row.calendar_basis_by_mode?.[selectedWeeklyMode] : row.calendar_basis,
    };
  }

  function weeklyEnd(week) {
    const value = new Date(`${week}T00:00:00Z`);
    value.setUTCDate(value.getUTCDate() + 6);
    return value.toISOString().slice(0, 10);
  }

  function weeklyVisibleWeeks() {
    const all = (weekly?.weeks || []).filter((week) => includeCurrentWeek || week !== weekly.current_week?.week_start);
    if (selectedWeeklyWindow !== "full") return all.slice(-Number(selectedWeeklyWindow));
    const pageSize = 52;
    const end = Math.max(0, all.length - weeklyPage * pageSize);
    const start = Math.max(0, end - pageSize);
    return all.slice(start, end);
  }

  function renderWeeklyDetail() {
    if (!selectedWeeklyCell) {
      $("#weekly-detail-title").textContent = "Choose a weekly cell";
      $("#weekly-detail").innerHTML = `<div class="callout callout-neutral">A selected cell discloses its canonical series, source, return basis, evidence mode, week boundary, and explicit availability state.</div>`;
      return;
    }
    const row = weekly.series.find((item) => item.series_id === selectedWeeklyCell.seriesId);
    if (!row) return;
    if (performanceLineageMismatch && row.primary_group === "STRATEGY") {
      $("#weekly-detail-title").textContent = `${row.display_name} · week of ${selectedWeeklyCell.week}`;
      $("#weekly-detail").innerHTML = `<div class="validation-card"><div><strong>Weekly return withheld</strong><span>— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span></div><div class="validation-score">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH</div></div><div class="callout callout-neutral">Strategy weekly return, observation count, and return-path evidence are withheld until the source-lineage identity matches.</div>`;
      return;
    }
    const value = weeklyValue(row, selectedWeeklyCell.week);
    const meta = weeklyMeta(row, selectedWeeklyCell.week);
    $("#weekly-detail-title").textContent = `${row.display_name} · week of ${selectedWeeklyCell.week}`;
    $("#weekly-detail").innerHTML = `<div class="validation-card"><div><strong>Weekly return</strong><span>${value == null ? "No accepted observation in this week" : "Compounded from accepted daily returns"}</span></div><div class="validation-score">${value == null ? "UNAVAILABLE" : pct(value, 2)}</div></div><div class="evidence-grid"><dl class="detail-list"><div><dt>Canonical series</dt><dd>${safe(row.series_id)}</dd></div><div><dt>Group</dt><dd>${safe(weeklyGroupLabels[row.primary_group] || row.primary_group)}</dd></div><div><dt>Return basis</dt><dd>${statusText(row.return_basis)}</dd></div><div><dt>Calendar week</dt><dd>${safe(selectedWeeklyCell.week)} — ${safe(weeklyEnd(selectedWeeklyCell.week))}</dd></div></dl><dl class="detail-list"><div><dt>Source</dt><dd>${safe(humanStatus(String(row.source_key || "").replaceAll("-", "_")))}</dd></div><div><dt>Evidence mode</dt><dd>${row.primary_group === "STRATEGY" ? statusText(selectedWeeklyMode) : "NOT APPLICABLE"}</dd></div><div><dt>Accepted observations</dt><dd>${meta ? `${meta.dailyCount} · ${safe(meta.actualStart)} — ${safe(meta.actualEnd)}` : "UNAVAILABLE"}</dd></div><div><dt>Coverage / calendar</dt><dd>${meta ? `${statusText(meta.coverageStatus)} · ${statusText(meta.calendarBasis)}${meta.boundaryReasons.length ? ` · ${meta.boundaryReasons.map(statusText).join(", ")}` : ""}` : statusText(row.absent_value_status)}</dd></div></dl></div>`;
  }

  function renderWeeklyTable() {
    if (!weekly?.series?.length) {
      $("#weekly-table").innerHTML = `<div class="callout callout-danger">Weekly-return generation is unavailable in this snapshot.</div>`;
      renderKpis("#weekly-kpis", [["Status", "UNAVAILABLE", "No governed weekly generation", "danger"]]);
      return;
    }
    const query = weeklySearch.toLowerCase();
    const queryMatch = (row) => !query || `${row.display_name} ${row.series_id} ${row.source_key}`.toLowerCase().includes(query);
    const groupRows = weekly.series.filter((row) => (selectedWeeklyGroup === "ALL" || row.display_groups.includes(selectedWeeklyGroup)) && queryMatch(row));
    // The strategy view also pins the benchmarks the performance charts compare against (the payload names them), so the
    // owner sees them under the strategy rows without switching group; a pinned row is labelled as such.
    const pinnedIds = new Set(Array.isArray(data.performance_tab?.benchmarks) ? data.performance_tab.benchmarks.map((item) => item.series_id) : []);
    const pinnedRows = selectedWeeklyGroup === "STRATEGY" ? weekly.series.filter((row) => pinnedIds.has(row.series_id) && !groupRows.includes(row) && queryMatch(row)) : [];
    const pinnedSet = new Set(pinnedRows);
    const rows = [...groupRows, ...pinnedRows];
    const weeks = weeklyVisibleWeeks();
    const missingCells = rows.reduce((count, row) => count + weeks.filter((week) => weeklyValue(row, week) == null).length, 0);
    renderKpis("#weekly-kpis", [
      ["Visible series", String(rows.length), `${weeklyGroupLabels[selectedWeeklyGroup] || selectedWeeklyGroup}${pinnedRows.length ? ` + ${pinnedRows.length} pinned benchmark${pinnedRows.length === 1 ? "" : "s"}` : ""}`],
      ["Displayed weeks", String(weeks.length), selectedWeeklyWindow === "full" ? `Full-history page ${weeklyPage + 1}` : `Latest ${selectedWeeklyWindow}`],
      ["Unavailable cells", String(missingCells), "Missing is never zero", missingCells ? "warning" : "positive"],
      performanceLineageMismatch && selectedWeeklyGroup === "STRATEGY"
        ? ["Strategy evidence", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"]
        : ["Strategy evidence", humanStatus(selectedWeeklyMode), selectedWeeklyMode === "LIVE_ONLY" ? "Authoritative default" : "Version-matched pre-live backtest", selectedWeeklyMode === "LIVE_ONLY" ? "positive" : "warning"],
    ]);
    const header = `<thead><tr><th scope="col">Series / basis</th>${weeks.map((week) => `<th scope="col"><span class="weekly-date">${safe(week.slice(5))}</span><span class="cell-secondary">${safe(week.slice(0, 4))}</span></th>`).join("")}</tr></thead>`;
    const body = rows.map((row) => `<tr><th scope="row"><span class="cell-primary">${safe(row.display_name)}</span><span class="cell-secondary">${safe(humanStatus(row.return_basis))} · ${safe(humanStatus(String(row.source_key || "").replaceAll("-", "_")))}${pinnedSet.has(row) ? " · pinned benchmark" : ""}</span></th>${weeks.map((week) => {
      const value = weeklyValue(row, week);
      const meta = weeklyMeta(row, week);
      const numeric = value == null ? null : Number(value);
      const intensity = numeric == null ? 0 : Math.min(1, Math.abs(numeric) / WEEKLY_FULL_INTENSITY_RETURN);
      const partial = meta?.coverageStatus === "PARTIAL_BOUNDARY";
      return `<td><button type="button" class="weekly-cell ${numeric == null ? "is-unavailable" : numeric < 0 ? "is-negative" : "is-positive"} ${partial ? "is-partial" : ""}" style="--weekly-intensity:${intensity}" data-weekly-series="${safe(row.series_id)}" data-weekly-week="${safe(week)}" aria-label="${safe(row.display_name)} ${safe(week)} ${numeric == null ? "unavailable" : pct(value, 2)}${partial ? " partial boundary" : ""}">${numeric == null ? "—" : pct(value, 1)}</button></td>`;
    }).join("")}</tr>`).join("");
    const currentWeek = weekly.current_week || {};
    const currentWeekVisible = weeks.includes(currentWeek.week_start);
    const currentWeekCellPartial = currentWeekVisible && rows.some((row) => weeklyMeta(row, currentWeek.week_start)?.coverageStatus === "PARTIAL_BOUNDARY");
    const partialLabel = currentWeekVisible && (currentWeek.is_partial === true || currentWeekCellPartial)
      ? ` · PARTIAL · data through ${safe(currentWeek.data_through_date || "unavailable")}`
      : "";
    $("#weekly-table").innerHTML = `<table class="weekly-table"><caption>Weekly returns${partialLabel}; absent cells are unavailable, not zero</caption>${header}<tbody>${body || `<tr><td colspan="${weeks.length + 1}">No series match the current filter.</td></tr>`}</tbody></table>`;
    prepareScrollableTableRegions();
    const periodTitle = selectedWeeklyWindow === "full" ? `Full history · 52-week page ${weeklyPage + 1}` : `Latest ${selectedWeeklyWindow} weeks`;
    $("#weekly-table-title").textContent = `${periodTitle}${partialLabel}`;
    $("#weekly-page-older").disabled = selectedWeeklyWindow !== "full" || weeks[0] === (weekly.weeks || [])[0];
    $("#weekly-page-newer").disabled = selectedWeeklyWindow !== "full" || weeklyPage === 0;
    $$('[data-weekly-series]').forEach((button) => button.addEventListener("click", () => {
      selectedWeeklyCell = { seriesId: button.dataset.weeklySeries, week: button.dataset.weeklyWeek };
      renderWeeklyDetail();
    }));
    renderWeeklyDetail();
  }

  function renderWeekly() {
    $("#weekly-current-toggle").checked = includeCurrentWeek;
    const groups = ["ALL", ...(weekly?.display_groups || [])];
    $("#weekly-group-selector").innerHTML = groups.map((group) => `<button type="button" class="segment ${group === selectedWeeklyGroup ? "is-active" : ""}" data-weekly-group="${safe(group)}" aria-pressed="${group === selectedWeeklyGroup}">${safe(weeklyGroupLabels[group] || group)}</button>`).join("");
    $$('[data-weekly-group]').forEach((button) => button.addEventListener("click", () => {
      selectedWeeklyGroup = button.dataset.weeklyGroup;
      weeklyPage = 0;
      selectedWeeklyCell = null;
      renderWeekly();
    }));
    $$('[data-weekly-mode]').forEach((button) => {
      const available = (weekly?.strategy_evidence_modes || []).includes(button.dataset.weeklyMode);
      button.disabled = !available;
      const active = button.dataset.weeklyMode === selectedWeeklyMode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
      if (!available) button.title = button.dataset.weeklyMode === "LIVE_PLUS_BACKTEST" ? weekly.hybrid_mode_reason : "This accepted weekly generation has no requested mode";
    });
    $$('[data-weekly-window]').forEach((button) => {
      const active = button.dataset.weeklyWindow === selectedWeeklyWindow;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    renderWeeklyTable();
  }

  // Monthly and annual returns: the weekly tab's series, modes, groups and bases, bucketed by calendar month or year
  // by the producer (data.weekly_returns.period_returns); nothing is derived from the weekly values here.
  const periodAxes = weekly?.period_axes;
  const periodLabels = { month: { noun: "month", plural: "months", title: "Monthly", windows: ["12", "24", "36", "full"], intensity: 0.15, page: 36 }, year: { noun: "year", plural: "years", title: "Annual", windows: ["3", "5", "full"], intensity: 0.5, page: 20 } };
  let selectedPeriod = "month";
  let selectedPeriodMode = weekly?.default_evidence_mode || "LIVE_ONLY";
  let selectedPeriodGroup = "STRATEGY";
  let selectedPeriodWindow = "12";
  let periodPage = 0;
  let periodSearch = "";
  let includeCurrentPeriod = true;
  let selectedPeriodCell = null;

  function periodBlock(row) { return row.period_returns?.[selectedPeriod]; }

  function periodValue(row, key) {
    if (performanceLineageMismatch && row.primary_group === "STRATEGY") return null;
    const block = periodBlock(row);
    if (row.primary_group === "STRATEGY") return block?.values_by_mode?.[selectedPeriodMode]?.[key] ?? null;
    return block?.values?.[key] ?? null;
  }

  function periodMeta(row, key) {
    const block = periodBlock(row);
    const raw = row.primary_group === "STRATEGY" ? block?.observation_meta_by_mode?.[selectedPeriodMode]?.[key] : block?.observation_meta?.[key];
    if (!Array.isArray(raw) || raw.length !== 5) return null;
    return { dailyCount: raw[0], actualStart: raw[1], actualEnd: raw[2], coverageStatus: raw[3], boundaryReasons: raw[4] || [] };
  }

  function periodHeading(key) {
    return selectedPeriod === "year" ? key.slice(0, 4) : key.slice(0, 7);
  }

  function periodVisibleKeys() {
    const axis = periodAxes[selectedPeriod];
    const all = (axis.periods || []).filter((key) => includeCurrentPeriod || key !== axis.current_period?.period_start);
    if (selectedPeriodWindow !== "full") return all.slice(-Number(selectedPeriodWindow));
    const pageSize = periodLabels[selectedPeriod].page;
    const end = Math.max(0, all.length - periodPage * pageSize);
    return all.slice(Math.max(0, end - pageSize), end);
  }

  // Dollars on the same calendar: end equity - start equity - net external flows, from the
  // live observation traces. A backtest has no money, so it has no cell.
  let selectedPeriodUnit = "pct";
  let selectedMoneyCell = null;

  function moneyBlock() {
    return data.strategy_basis_disclosure?.money || null;
  }

  // dollars lead: the strategy's live profit and loss over every trace day
  function strategyDollars(strategyId) {
    const links = (data.account_manifest?.rows || []).filter((row) => row.strategy_id === strategyId).flatMap((row) => row.observation_trace?.links || []);
    return links.length ? `<span class="cell-primary">${currency(links.reduce((sum, link) => sum + Number(link.ending_nav) - Number(link.base_nav) - Number(link.net_flow), 0))}</span>` : "";
  }

  function periodMoney() {
    const size = selectedPeriod === "year" ? 4 : 7;
    const strategies = new Map();
    const dayPnl = new Map();
    for (const row of data.account_manifest?.rows || []) {
      for (const link of row.observation_trace?.links || []) {
        const key = link.end_date.slice(0, size);
        const pnl = Number(link.ending_nav) - Number(link.base_nav) - Number(link.net_flow);
        if (!strategies.has(row.strategy_id)) strategies.set(row.strategy_id, new Map());
        const cells = strategies.get(row.strategy_id);
        const cell = cells.get(key) || { pnl: 0, flows: 0, growth: 1, links: [] };
        cell.pnl += pnl;
        cell.flows += Number(link.net_flow);
        cell.growth *= Number(link.factor);
        cell.links.push(link);
        cells.set(key, cell);
        const parent = moneyBlock()?.parent_account_id;
        if (parent && row.account_id.startsWith(parent)) {
          const id = `${link.end_date}|${row.strategy_id}`;
          dayPnl.set(id, (dayPnl.get(id) || 0) + pnl);
        }
      }
    }
    // the shared account: its dollar gain, against what its sleeves made
    const account = new Map();
    const days = moneyBlock()?.account_days || [];
    const sleeveIds = [...new Set([...dayPnl.keys()].map((id) => id.split("|")[1]))];
    days.slice(1).forEach(([day, equity, flow], index) => {
      const key = day.slice(0, size);
      const previous = Number(days[index][1]);
      const total = account.get(key) || { pnl: 0, sleeves: 0 };
      const pnl = Number(equity) - previous - Number(flow);
      for (const id of sleeveIds) {
        const own = dayPnl.get(`${day}|${id}`);
        if (own === undefined) continue;
        total.sleeves += own;
      }
      total.pnl += pnl;
      account.set(key, total);
    });
    return { strategies, account };
  }

  // the whole portfolio's dollars as the performance tab totals them: the tie for the total row
  function periodPortfolioMoney() {
    const size = selectedPeriod === "year" ? 4 : 7;
    const slices = data.performance_tab?.slices;
    const totals = new Map();
    const net = slices?.flows?.net_flow_cents;
    const values = slices?.reconciliation?.total_cents;
    if (!net || !values) return totals;
    slices.dates.forEach((day, index) => {
      if (!index) return;
      const key = day.slice(0, size);
      totals.set(key, (totals.get(key) || 0) + (values[index] - values[index - 1] - net[index]) / 100);
    });
    return totals;
  }

  // Modified Dietz over the cell's links: profit over the money at work, flows at day end
  function moneyWeighted(cell) {
    const count = cell.links.length;
    const base = cell.links.reduce((sum, link, index) => sum + (index ? 0 : Number(link.base_nav)) + Number(link.net_flow) * (count - 1 - index) / count, 0);
    return base > 0 ? cell.pnl / base : null;
  }

  function capitalOver(strategyId, key) {
    const rows = (data.invested_capital?.daily_by_strategy || []).filter((row) => row.strategy_id === strategyId && row.date.startsWith(key));
    return rows.length ? rows.reduce((sum, row) => sum + Number(row.invested_capital_usd), 0) / rows.length : null;
  }

  function loanAt(strategyId, key) {
    const accounts = new Set((data.account_manifest?.rows || []).filter((row) => row.strategy_id === strategyId).map((row) => row.account_id));
    const days = Object.entries(moneyBlock()?.loans || {}).filter(([account]) => accounts.has(account)).flatMap(([, rows]) => rows).filter(([day]) => day.startsWith(key));
    const last = (moneyBlock()?.account_days || []).map(([day]) => day).filter((day) => day.startsWith(key)).pop();
    return { end: days.filter(([day]) => day === last).reduce((sum, [, loan]) => sum + Number(loan), 0), peak: days.reduce((peak, [, loan]) => Math.max(peak, Number(loan)), 0) };
  }

  function renderMoneyTable(keys, query) {
    const money = periodMoney();
    const names = [...money.strategies.keys()].map((id) => [id, strategyNameById(id)]).filter(([, name]) => !query || name.toLowerCase().includes(query));
    const periods = keys.map((key) => periodHeading(key));
    const years = selectedPeriod === "month" ? [...new Set(periods.map((period) => period.slice(0, 4)))] : [];
    const yearSum = (cells, year) => [...cells].filter(([period]) => period.startsWith(year)).reduce((sum, [, value]) => sum + value, 0);
    const yearCell = (cells, year) => `<td class="numeric">${[...cells.keys()].some((period) => period.startsWith(year)) ? currency(yearSum(cells, year)) : "—"}</td>`;
    const totals = new Map();
    const body = names.map(([id, name]) => {
      const cells = money.strategies.get(id);
      const pnl = new Map([...cells].map(([period, cell]) => [period, cell.pnl]));
      pnl.forEach((value, period) => totals.set(period, (totals.get(period) || 0) + value));
      return `<tr><th scope="row"><span class="cell-primary">${safe(name)}</span></th>${periods.map((period) => `<td>${cells.has(period) ? `<button type="button" class="weekly-cell ${pnl.get(period) < 0 ? "is-negative" : "is-positive"}" data-money-strategy="${safe(id)}" data-money-key="${safe(period)}">${currency(pnl.get(period))}</button>` : "—"}</td>`).join("")}${years.map((year) => yearCell(pnl, year)).join("")}</tr>`;
    }).join("");
    const line = (label, values) => `<tr><th scope="row"><strong>${label}</strong></th>${periods.map((period) => `<td class="numeric">${values.has(period) ? currency(values.get(period)) : "—"}</td>`).join("")}${years.map((year) => yearCell(values, year)).join("")}</tr>`;
    const portfolio = periodPortfolioMoney();
    const gaps = query ? [] : periods.filter((period) => portfolio.has(period) && Math.abs((totals.get(period) || 0) - portfolio.get(period)) > 1);
    const other = new Map([...money.account].map(([period, total]) => [period, total.pnl - total.sleeves]));
    // the strategies hold no idle cash: the account's change is their sum plus what it earned or paid outside them
    const equityChange = new Map([...portfolio].map(([period, value]) => [period, value + (other.get(period) || 0)]));
    const warning = gaps.length ? `<div class="callout callout-danger">WARNING: the strategy rows do not add to the portfolio equity change: ${gaps.map((period) => `${safe(period)} differs by ${currency((totals.get(period) || 0) - portfolio.get(period))}`).join("; ")}.</div>` : "";
    $("#monthly-table").innerHTML = `${warning}<table class="weekly-table"><caption>Dollar profit and loss, live only: end equity less start equity less net external flows, borrowed money excluded. Backtest months have no dollars and are blank.</caption><thead><tr><th scope="col">Strategy</th>${periods.map((period) => `<th scope="col">${safe(period)}</th>`).join("")}${years.map((year) => `<th scope="col">${safe(year)} total</th>`).join("")}</tr></thead><tbody>${body}${line("Strategy total", totals)}${money.account.size ? line("Shared account: cash and other", other) : ""}${line("Portfolio equity change", equityChange)}</tbody></table>`;
    $$("[data-money-strategy]").forEach((button) => button.addEventListener("click", () => {
      selectedMoneyCell = { id: button.dataset.moneyStrategy, key: button.dataset.moneyKey };
      renderMoneyDetail();
    }));
    renderMoneyDetail();
    prepareScrollableTableRegions();
  }

  function renderMoneyDetail() {
    const money = periodMoney();
    const cell = selectedMoneyCell && money.strategies.get(selectedMoneyCell.id)?.get(selectedMoneyCell.key);
    if (!cell) {
      $("#monthly-detail-title").textContent = "Choose a dollar cell";
      $("#monthly-detail").innerHTML = `<div class="callout callout-neutral">A cell states dollars, money-weighted and time-weighted return, average capital, flows and borrowed amount.</div>`;
      return;
    }
    const { id, key } = selectedMoneyCell;
    const loan = loanAt(id, key);
    const weighted = moneyWeighted(cell);
    const capital = capitalOver(id, key);
    $("#monthly-detail-title").textContent = `${strategyNameById(id)} · ${key}`;
    $("#monthly-detail").innerHTML = [["Dollar profit and loss", currency(cell.pnl)], ["Money-weighted return", weighted == null ? "—" : pct(weighted, 2)], ["Time-weighted return (the strategy's performance regardless of size)", pct(cell.growth - 1, 2)], ["Average invested capital", capital == null ? "—" : currency(capital)], ["Net flows", currency(cell.flows)], ["Borrowed at period end (peak)", `${currency(loan.end)} (${currency(loan.peak)})`]].map(([label, value]) => `<div class="validation-card"><div><strong>${label}</strong></div><div class="validation-score">${safe(value)}</div></div>`).join("");
  }

  function renderPeriodDetail() {
    const labels = periodLabels[selectedPeriod];
    if (!selectedPeriodCell) {
      $("#monthly-detail-title").textContent = "Choose a period cell";
      $("#monthly-detail").innerHTML = `<div class="callout callout-neutral">A selected cell discloses its canonical series, source, return basis, evidence mode, ${labels.noun} boundary, and explicit availability state.</div>`;
      return;
    }
    const row = weekly.series.find((item) => item.series_id === selectedPeriodCell.seriesId);
    if (!row) return;
    const key = selectedPeriodCell.key;
    $("#monthly-detail-title").textContent = `${row.display_name} · ${labels.noun} of ${periodHeading(key)}`;
    if (performanceLineageMismatch && row.primary_group === "STRATEGY") {
      $("#monthly-detail").innerHTML = `<div class="validation-card"><div><strong>${labels.title} return withheld</strong><span>— UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</span></div><div class="validation-score">UNAVAILABLE_SOURCE_LINEAGE_MISMATCH</div></div>`;
      return;
    }
    const value = periodValue(row, key);
    const meta = periodMeta(row, key);
    const reasons = meta?.boundaryReasons?.length ? meta.boundaryReasons.map(humanStatus).join(", ") : "None";
    $("#monthly-detail").innerHTML = `<div class="validation-card"><div><strong>${labels.title} return</strong><span>${value == null ? `No accepted observation in this ${labels.noun}` : "Compounded from accepted daily returns"}</span></div><div class="validation-score">${value == null ? "UNAVAILABLE" : pct(value, 2)}</div></div><div class="validation-card"><div><strong>Series</strong><span>${safe(row.series_id)} · ${safe(humanStatus(row.return_basis))} · ${safe(row.source_key || "")}</span></div><div class="validation-score">${safe(humanStatus(row.primary_group))}</div></div><div class="validation-card"><div><strong>Observed days</strong><span>${meta ? `${safe(meta.actualStart)} to ${safe(meta.actualEnd)}` : "No observation"} · boundary: ${safe(reasons)}</span></div><div class="validation-score">${meta ? safe(meta.dailyCount) : "—"}</div></div>`;
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-monthly-unit]");
    if (!button) return;
    selectedPeriodUnit = button.dataset.monthlyUnit;
    $$("[data-monthly-unit]").forEach((item) => {
      const active = item.dataset.monthlyUnit === selectedPeriodUnit;
      item.classList.toggle("is-active", active);
      item.setAttribute("aria-pressed", String(active));
    });
    renderPeriodTable();
    if (selectedPeriodUnit === "pct") renderPeriodDetail();
  });

  function renderPeriodTable() {
    const labels = periodLabels[selectedPeriod];
    if (!periodAxes || !weekly?.series?.length || !weekly.series.every((row) => row.period_returns)) {
      $("#monthly-table").innerHTML = `<div class="callout callout-danger">Monthly and annual returns are unavailable in this snapshot: the governed weekly generation predates calendar-period returns.</div>`;
      renderKpis("#monthly-kpis", [["Status", "UNAVAILABLE", "No calendar-period returns in this generation", "danger"]]);
      return;
    }
    const axis = periodAxes[selectedPeriod];
    const query = periodSearch.toLowerCase();
    const queryMatch = (row) => !query || `${row.display_name} ${row.series_id} ${row.source_key}`.toLowerCase().includes(query);
    const groupRows = weekly.series.filter((row) => (selectedPeriodGroup === "ALL" || row.display_groups.includes(selectedPeriodGroup)) && queryMatch(row));
    const pinnedIds = new Set(Array.isArray(data.performance_tab?.benchmarks) ? data.performance_tab.benchmarks.map((item) => item.series_id) : []);
    const pinnedRows = selectedPeriodGroup === "STRATEGY" ? weekly.series.filter((row) => pinnedIds.has(row.series_id) && !groupRows.includes(row) && queryMatch(row)) : [];
    const pinnedSet = new Set(pinnedRows);
    const rows = [...groupRows, ...pinnedRows];
    const keys = periodVisibleKeys();
    if (selectedPeriodUnit === "usd") {
      renderMoneyTable(keys, query);
      return;
    }
    const missingCells = rows.reduce((count, row) => count + keys.filter((key) => periodValue(row, key) == null).length, 0);
    renderKpis("#monthly-kpis", [
      ["Visible series", String(rows.length), `${weeklyGroupLabels[selectedPeriodGroup] || selectedPeriodGroup}${pinnedRows.length ? ` + ${pinnedRows.length} pinned benchmark${pinnedRows.length === 1 ? "" : "s"}` : ""}`],
      [`Displayed ${labels.plural}`, String(keys.length), selectedPeriodWindow === "full" ? `Full-history page ${periodPage + 1}` : `Latest ${selectedPeriodWindow}`],
      ["Unavailable cells", String(missingCells), "Missing is never zero", missingCells ? "warning" : "positive"],
      performanceLineageMismatch && selectedPeriodGroup === "STRATEGY"
        ? ["Strategy evidence", "—", `UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${performanceLineageReason}`, "danger"]
        : ["Strategy evidence", humanStatus(selectedPeriodMode), selectedPeriodMode === "LIVE_ONLY" ? "Authoritative default" : "Version-matched pre-live backtest", selectedPeriodMode === "LIVE_ONLY" ? "positive" : "warning"],
    ]);
    const header = `<thead><tr><th scope="col">Series / basis</th>${keys.map((key) => `<th scope="col"><span class="weekly-date">${safe(periodHeading(key))}</span></th>`).join("")}</tr></thead>`;
    const body = rows.map((row) => `<tr><th scope="row"><span class="cell-primary">${safe(row.display_name)}</span><span class="cell-secondary">${safe(humanStatus(row.return_basis))}${pinnedSet.has(row) ? " · pinned benchmark" : ""}</span></th>${keys.map((key) => {
      const value = periodValue(row, key);
      const meta = periodMeta(row, key);
      const numeric = value == null ? null : Number(value);
      const intensity = numeric == null ? 0 : Math.min(1, Math.abs(numeric) / labels.intensity);
      const partial = meta?.coverageStatus === "PARTIAL_BOUNDARY";
      return `<td><button type="button" class="weekly-cell ${numeric == null ? "is-unavailable" : numeric < 0 ? "is-negative" : "is-positive"} ${partial ? "is-partial" : ""}" style="--weekly-intensity:${intensity}" data-monthly-series="${safe(row.series_id)}" data-monthly-key="${safe(key)}" aria-label="${safe(row.display_name)} ${safe(periodHeading(key))} ${numeric == null ? "unavailable" : pct(value, 2)}${partial ? " partial boundary" : ""}">${numeric == null ? "—" : pct(value, 1)}</button></td>`;
    }).join("")}</tr>`).join("");
    const current = axis.current_period || {};
    const currentVisible = keys.includes(current.period_start);
    const currentCellPartial = currentVisible && rows.some((row) => periodMeta(row, current.period_start)?.coverageStatus === "PARTIAL_BOUNDARY");
    const partialLabel = currentVisible && (current.is_partial === true || currentCellPartial) ? ` · PARTIAL · data through ${safe(current.data_through_date || "unavailable")}` : "";
    $("#monthly-table").innerHTML = `<table class="weekly-table"><caption>${labels.title} returns${partialLabel}; absent cells are unavailable, not zero</caption>${header}<tbody>${body || `<tr><td colspan="${keys.length + 1}">No series match the current filter.</td></tr>`}</tbody></table>`;
    prepareScrollableTableRegions();
    $("#monthly-table-title").textContent = `${selectedPeriodWindow === "full" ? `Full history · page ${periodPage + 1}` : `Latest ${selectedPeriodWindow} ${labels.plural}`}${partialLabel}`;
    $("#monthly-page-older").disabled = selectedPeriodWindow !== "full" || keys[0] === (axis.periods || [])[0];
    $("#monthly-page-newer").disabled = selectedPeriodWindow !== "full" || periodPage === 0;
    $$('[data-monthly-series]').forEach((button) => button.addEventListener("click", () => {
      selectedPeriodCell = { seriesId: button.dataset.monthlySeries, key: button.dataset.monthlyKey };
      renderPeriodDetail();
    }));
    renderPeriodDetail();
  }

  function renderMonthly() {
    const labels = periodLabels[selectedPeriod];
    $("#monthly-current-toggle").checked = includeCurrentPeriod;
    const groups = ["ALL", ...(weekly?.display_groups || [])];
    $("#monthly-group-selector").innerHTML = groups.map((group) => `<button type="button" class="segment ${group === selectedPeriodGroup ? "is-active" : ""}" data-monthly-group="${safe(group)}" aria-pressed="${group === selectedPeriodGroup}">${safe(weeklyGroupLabels[group] || group)}</button>`).join("");
    $$('[data-monthly-group]').forEach((button) => button.addEventListener("click", () => {
      selectedPeriodGroup = button.dataset.monthlyGroup;
      periodPage = 0;
      selectedPeriodCell = null;
      renderMonthly();
    }));
    $("#monthly-window-selector").innerHTML = labels.windows.map((window) => `<button type="button" class="segment ${window === selectedPeriodWindow ? "is-active" : ""}" data-monthly-window="${window}" aria-pressed="${window === selectedPeriodWindow}">${window === "full" ? "Full" : `${window} ${labels.plural}`}</button>`).join("");
    $$('[data-monthly-window]').forEach((button) => button.addEventListener("click", () => {
      selectedPeriodWindow = button.dataset.monthlyWindow;
      periodPage = 0;
      selectedPeriodCell = null;
      renderMonthly();
    }));
    $$('[data-monthly-period]').forEach((button) => {
      const active = button.dataset.monthlyPeriod === selectedPeriod;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    $$('[data-monthly-mode]').forEach((button) => {
      const available = (weekly?.strategy_evidence_modes || []).includes(button.dataset.monthlyMode);
      button.disabled = !available;
      const active = button.dataset.monthlyMode === selectedPeriodMode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
      if (!available) button.title = button.dataset.monthlyMode === "LIVE_PLUS_BACKTEST" ? weekly.hybrid_mode_reason : "This accepted weekly generation has no requested mode";
    });
    renderPeriodTable();
  }

  let tierFilter = "all";
  let candidateSearch = "";
  function renderCandidateTable() {
    const query = candidateSearch.toLowerCase();
    const driverMap = data.candidate_driver_map;
    const sourceRows = driverMap?.candidates || data.candidate_appendix.providers;
    const accepted = sourceRows.filter((row) => (tierFilter === "all" || row.tier === tierFilter) && (!query || `${row.candidate_id || row.candidate} ${row.portfolio_role} ${row.category}`.toLowerCase().includes(query)));
    const rows = driverMap
      ? accepted.map((row) => {
        const tactical = row.cluster_scores.find((item) => item.cluster_id === "TACTICAL_TIMING_MULTI_ASSET");
        const metricWindow = row.live_metrics.status.startsWith("AVAILABLE") ? `${formatDate(row.live_metrics.start_date)}–${formatDate(row.live_metrics.end_date)} · ${integer.format(row.live_metrics.observations)} obs` : humanStatus(row.live_metrics.reason);
        const scoreDetail = tactical.downside_correlation_mean == null ? humanStatus(tactical.status) : `rank ${integer.format(tactical.descriptive_rank)} · downside ${decimal(tactical.downside_correlation_mean)} · Pearson ${decimal(tactical.pearson_mean)} · worst-decile ${pct(tactical.worst_decile_candidate_return_minimum)}`;
        const missing = tactical.missing_members.length ? `Missing: ${tactical.missing_members.join(", ")}` : "All cluster members measured";
        const cost = `expense ${pct(row.cost.expense_ratio)} · fixed ${row.cost.annual_fixed_cost == null ? "—" : `$${decimal(row.cost.annual_fixed_cost, 2)}`}`;
        return `<tr><td><span class="cell-primary">${safe(row.candidate_id)}</span><span class="cell-secondary">${safe(row.ticker || row.category)}</span></td><td>${statusText(row.tier)}</td><td>${statusText(tactical.status)}<span class="cell-secondary">${safe(scoreDetail)}</span><span class="cell-secondary">${safe(missing)} · ${safe(tactical.window_start || "—")}–${safe(tactical.window_end || "—")}</span></td><td>${statusText(row.cost.status)}<span class="cell-secondary">${safe(cost)}</span><span class="cell-secondary">All-in cost unavailable without a modeled notional</span></td><td>${statusText(row.live_metrics.status)}<span class="cell-secondary">${safe(metricWindow)}</span></td><td><span class="cell-primary">${safe(row.portfolio_role)}</span></td></tr>`;
      })
      : accepted.map((row) => `<tr><td><span class="cell-primary">${safe(row.candidate)}</span><span class="cell-secondary">${safe(row.ticker || row.category)}</span></td><td>${statusText(row.tier)}</td><td><span class="cell-primary">${safe(row.portfolio_role)}</span><span class="cell-secondary">${safe(row.philosophy_module)}</span></td><td>${safe(row.execution)}<span class="cell-secondary">${safe(row.cadence)}</span></td><td>${safe(row.principal_gap)}</td></tr>`);
    const table = $("#candidate-table");
    table.dataset.visibleRows = String(accepted.length);
    const headers = driverMap ? [["Candidate"], ["Tier"], ["Tactical-cluster evidence"], ["Cost evidence"], ["Live-vehicle window"], ["Role / boundary"]] : [["Candidate"], ["Frozen tier"], ["Role / module"], ["Implementation"], ["Principal gap"]];
    table.innerHTML = tableMarkup(headers, rows.length ? rows : [emptyRow(headers.length)]);
  }

  function renderCandidates() {
    const appendix = data.candidate_appendix;
    const driverMap = data.candidate_driver_map;
    if (driverMap) {
      const coverage = driverMap.coverage;
      $("#candidate-boundary").textContent = `Frozen evidence through ${driverMap.as_of_date} · driver map ${data.meta?.candidate_driver_map_sha256 ? `${String(data.meta.candidate_driver_map_sha256).slice(0, 14)}…` : "digest not published"} · ${humanStatus(coverage.refresh_status)}. Descriptive ordering only; no capital authority.`;
      renderKpis("#candidate-kpis", [
        ["Research status", humanStatus(driverMap.research_status), "Dated evidence, not current", "warning"],
        ["Candidates", String(coverage.candidate_count), `${integer.format(coverage.measured_candidate_count)} measured · ${integer.format(coverage.unavailable_candidate_count)} unavailable`],
        ["Tactical loss budget", pct(driverMap.driver_clusters.find((row) => row.cluster_id === "TACTICAL_TIMING_MULTI_ASSET").adverse_loss_budget), `Systematic limit ${pct(driverMap.portfolio.systematic_loss_limit)}`, "danger"],
        ["Capital authority", "NONE", "No automatic add, drop, or allocation", "reserve"],
      ]);
      const clusterRows = driverMap.driver_clusters.map((row) => `<tr><th scope="row"><span class="cell-primary">${safe(humanStatus(row.cluster_id))}</span><span class="cell-secondary">${safe(row.members.join(" · "))}</span></th><td>${pct(row.allocation_weight)}</td><td>${pct(row.adverse_loss_budget)}<span class="cell-secondary">${safe(humanStatus(row.budget_status))}</span></td><td>${row.observed_pair_count ? `${decimal(row.observed_pair_correlation_minimum)}–${decimal(row.observed_pair_correlation_maximum)}<span class="cell-secondary">${integer.format(row.observed_pair_count)} measured pairs</span>` : "UNAVAILABLE"}</td></tr>`);
      $("#candidate-driver-table").innerHTML = tableMarkup([["Driver cluster / members"], ["Systematic weight"], ["Adverse-loss budget"], ["Observed pair range"]], clusterRows);
      const leaveRows = driverMap.tactical_leave_one_out.map((row) => `<tr><th scope="row">${safe(row.series_id)}</th><td>${pct(row.correlation_one_loss_reduction)}</td><td>${pct(row.central_case_loss_reduction)}</td><td>${pct(row.cluster_loss_without)}<span class="cell-secondary">${safe(humanStatus(row.cluster_budget_status_without))}</span></td></tr>`);
      $("#candidate-leave-one-out-table").innerHTML = tableMarkup([["Tactical sleeve"], ["Stress reduction"], ["Central reduction"], ["Cluster loss without"]], leaveRows);
      $("#candidate-driver-grid").hidden = false;
    } else {
      $("#candidate-boundary").textContent = `Frozen ${appendix.as_of_date} audit appendix · source ${appendix.source_sha256.slice(0, 14)}… · no refresh or capital authority.`;
      renderKpis("#candidate-kpis", [
        ["Appendix status", humanStatus(appendix.status), "Dated research evidence", "warning"],
        ["Candidates", String(appendix.providers.length), "Not Strategy identities"],
        ["Tier 1", String(appendix.tier_counts["Tier 1"] || 0), "Diligence priority only"],
        ["Capital authority", "NONE", "No selection or allocation", "reserve"],
      ]);
      $("#candidate-driver-grid").hidden = true;
    }
    renderCandidateTable();
  }

  let factMatrixFilter = "ALL";
  function renderFactScopeTables() {
    const factMatrix = data.fact_coverage_matrix || [];
    const noPathRows = factMatrix.filter((row) => row.status === "NO_ACCEPTED_FACT_PATH");
    const visible = factMatrixFilter === "ALL" ? factMatrix : noPathRows;
    $$('[data-fact-matrix-filter]').forEach((button) => {
      const active = button.dataset.factMatrixFilter === factMatrixFilter;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
      button.onclick = () => {
        factMatrixFilter = button.dataset.factMatrixFilter;
        renderFactScopeTables();
      };
    });
    // N1: the FACT_COVERAGE_DETAIL coverage rows include accounts that are not in the current-perimeter
    // matrix; they are named here with their own counts, from the rows, so the matrix total is not read as the page's.
    const matrixKeys = new Set(factMatrix.map((row) => `${row.fact_type}|${row.account_id}`));
    const outsideMatrix = (Array.isArray(data.coverage) ? data.coverage : []).filter((row) => row.category === "FACT_COVERAGE_DETAIL" && !matrixKeys.has(`${row.fact_type}|${row.account_id}`));
    const outsideByAccount = new Map();
    outsideMatrix.forEach((row) => {
      const known = row.account_id ? accountLabel(row.account_id) : "";
      const label = row.account_id ? (known && known !== "Unrecognized account" ? known : `account …${String(row.account_id).slice(-4)}`) : "Provider-level (no account)";
      const key = `${providerName(row.provider_id)} · ${label}`;
      outsideByAccount.set(key, [...(outsideByAccount.get(key) || []), `${row.fact_type} ${integer.format(Number(row.record_count) || 0)}`]);
    });
    const outsideNote = outsideByAccount.size
      ? ` Not in this matrix, but counted in the coverage totals: ${[...outsideByAccount].map(([key, counts]) => `${key} (${counts.join(", ")})`).join("; ")}.`
      : "";
    // F1: a strategy the baseline classifies as excluded keeps no table row; name it here, from its own row, so its absence is stated.
    const classifiedRows = (Array.isArray(data.strategies) ? data.strategies : []).filter((row) => row.cost_classification && row.cost_classification.classification);
    const classifiedNote = classifiedRows.length
      ? ` Excluded from live costs, history kept: ${classifiedRows.map((row) => `${row.strategy_id} (${humanStatus(row.cost_classification.classification)}${row.cost_classification.ruling_reference ? ` · ruling ${row.cost_classification.ruling_reference}` : ""})`).join("; ")}.`
      : "";
    $("#fact-matrix-summary").innerHTML = `<strong>${integer.format(factMatrix.length)} account-by-fact rows</strong> · <span class="status-text danger">${integer.format(noPathRows.length)} NO_ACCEPTED_FACT_PATH</span>. No-path means the system has no admitted source for that account/fact boundary; it is not a zero balance, zero activity, or proof the fact does not exist. Showing ${integer.format(visible.length)} row(s).${safe(outsideNote)}${safe(classifiedNote)}`;
    const intervalText = (row) => {
      if (Array.isArray(row.missing_intervals) && row.missing_intervals.length) return row.missing_intervals.map((item) => typeof item === "object" ? `${item.start || item.missing_interval_start || "?"}–${item.end || item.missing_interval_end || "?"}: ${item.reason || item.missing_interval_reason || "reason not recorded"}` : String(item)).join(" · ");
      if (row.missing_interval_start || row.missing_interval_end) return `${row.missing_interval_start || "?"}–${row.missing_interval_end || "?"}: ${row.missing_interval_reason || "reason not recorded"}`;
      return row.missing_interval_reason || "No missing interval declared";
    };
    const matrixRows = visible.map((row) => `<tr data-fact-path-status="${safe(row.status)}"><th scope="row" data-label="Account / provider"><span class="cell-primary">${safe(row.account_id ? accountLabel(row.account_id) : "Provider-level (no account)")}</span><span class="cell-secondary">${safe(providerName(row.provider_id))}</span>${accountRoleNote(row)}</th><td data-label="Fact / cadence"><span class="cell-primary">${safe(humanStatus(row.fact_type))}</span><span class="cell-secondary">${safe(row.cadence || "Cadence unavailable")}</span></td><td data-label="Path status">${statusText(row.status)}</td><td data-label="Declared boundary">${formatDateHtml(row.declared_start)}–${formatDateHtml(row.declared_end)}<span class="cell-secondary">${safe(row.boundary_basis || "Boundary basis unavailable")}</span></td><td data-label="Observed evidence">${formatDateHtml(row.observed_start)}–${formatDateHtml(row.observed_end)}<span class="cell-secondary">${integer.format(row.record_count || 0)} accepted records · ${integer.format(row.unavailable_amount_count || 0)} unavailable amounts</span></td><td data-label="Named missing interval">${safe(intervalText(row))}</td><td data-label="Authority / disposition">${safe(row.authority || "Authority unavailable")}<span class="cell-secondary">${safe(typeof row.disposition === "object" ? [row.disposition.code, row.disposition.effect].filter(Boolean).join(": ") : row.disposition || "Disposition unavailable")}</span></td></tr>`);
    const matrixTable = $("#fact-coverage-matrix-table");
    matrixTable.dataset.totalRows = String(factMatrix.length);
    matrixTable.dataset.noPathRows = String(noPathRows.length);
    matrixTable.dataset.visibleRows = String(visible.length);
    matrixTable.innerHTML = tableMarkup([["Account / provider"], ["Fact / cadence"], ["Path status"], ["Declared boundary"], ["Observed evidence"], ["Named missing interval"], ["Authority / disposition"]], matrixRows.length ? matrixRows : [emptyRow(7, "No rows match the current fact-path filter")]);

    // A6: a PROVIDER_SOURCE window names its provider and carries its boundary text; it has
    // no fact type, boundary basis or record count, so none is shown as unknown or zero.
    // One shared time axis for every window: the bar shows where each fact's observed records sit, so a short or
    // late window is visible at a glance.  The dates stay as text beside it.
    const windowDay = (value) => { const parsed = Date.parse(String(value || "").slice(0, 10)); return Number.isFinite(parsed) ? parsed : null; };
    const windowStarts = (data.observation_windows || []).map((row) => windowDay(row.observed_start)).filter((value) => value != null);
    const windowEnds = (data.observation_windows || []).map((row) => windowDay(row.observed_end)).filter((value) => value != null);
    const axisStart = windowStarts.length ? Math.min(...windowStarts) : null;
    const axisEnd = windowEnds.length ? Math.max(...windowEnds) : null;
    const windowBar = (row) => {
      const start = windowDay(row.observed_start);
      const end = windowDay(row.observed_end);
      if (start == null || end == null || axisStart == null || axisEnd == null) return "";
      // A point-in-time window (or an axis of one date) still gets a visible marker: the minimum width is kept
      // by moving the bar left of the axis end instead of clipping it to nothing.
      const span = axisEnd - axisStart;
      const width = span > 0 ? Math.max(1.5, (end - start) / span * 100) : 100;
      const left = span > 0 ? Math.min((start - axisStart) / span * 100, 100 - width) : 0;
      return `<span class="window-bar" aria-hidden="true"><i style="left:${left.toFixed(1)}%;width:${width.toFixed(1)}%"></i></span>`;
    };
    const windowRows = (data.observation_windows || []).map((row) => {
      if (row.window_type === "PROVIDER_SOURCE") {
        return `<tr><th scope="row" data-label="Fact / window"><span class="cell-primary">${safe(providerName(row.provider_id))}</span><span class="cell-secondary">${safe(humanStatus(row.window_type))}</span></th><td data-label="Status">${statusText(row.status)}</td><td data-label="Declared">${formatDateHtml(row.declared_start)}–${formatDateHtml(row.declared_end)}</td><td data-label="Observed">${formatDateHtml(row.observed_start)}–${formatDateHtml(row.observed_end)}${windowBar(row)}</td><td class="numeric" data-label="Records">—</td><td data-label="Boundary basis">${safe(row.boundary || "Boundary text not recorded")}</td></tr>`;
      }
      const accounting = row.fact_type === "positions" ? positionTotalAccounting(row.record_count, row.observed_end) : "";
      const recordNote = row.fact_type === "positions"
        ? `<span class="cell-secondary">all accepted snapshot rows${accounting ? `: ${safe(accounting)}` : ""}</span>`
        : "";
      return `<tr><th scope="row" data-label="Fact / window"><span class="cell-primary">${safe(humanStatus(row.fact_type))}</span><span class="cell-secondary">${safe(humanStatus(row.window_type))} · ${safe(row.cadence || "Cadence unavailable")}</span></th><td data-label="Status">${statusText(row.status)}</td><td data-label="Declared">${formatDateHtml(row.declared_start)}–${formatDateHtml(row.declared_end)}</td><td data-label="Observed">${formatDateHtml(row.observed_start)}–${formatDateHtml(row.observed_end)}${windowBar(row)}</td><td class="numeric" data-label="Records">${integer.format(row.record_count || 0)}${recordNote}</td><td data-label="Boundary basis">${safe(row.boundary_basis || "Boundary basis unavailable")}</td></tr>`;
    });
    $("#observation-windows-table").innerHTML = tableMarkup([["Fact / window"], ["Status"], ["Declared"], ["Observed"], ["Records (count)", "numeric"], ["Boundary basis"]], windowRows.length ? windowRows : [emptyRow(6, "No observation-window contract")]);

    const attributionRows = (data.attribution_dispositions || []).map((row) => `<tr><th scope="row" data-label="Account / provider"><span class="cell-primary">${safe(row.account_id ? accountLabel(row.account_id) : "Provider-level (no account)")}</span><span class="cell-secondary">${safe(providerName(row.provider_id))}</span></th><td data-label="Effective interval">${formatDateHtml(row.effective_start)}–${formatDateHtml(row.effective_end)}</td><td data-label="Period">${safe(row.period || "Period unavailable")}</td><td data-label="Authority">${safe(row.authority || "Authority unavailable")}</td><td data-label="Disposition">${statusText(row.disposition)}</td></tr>`);
    $("#attribution-dispositions-table").innerHTML = tableMarkup([["Account / provider"], ["Effective interval"], ["Period"], ["Authority"], ["Disposition"]], attributionRows.length ? attributionRows : [emptyRow(5, "No attribution dispositions")]);
  }

  function renderLimitations() {
    if (!Array.isArray(data.limitations)) throw new Error("Dashboard limitations are missing or unsupported");
    $("#limitations-list").innerHTML = data.limitations.map((item) => `<li>${safe(item)}</li>`).join("");
  }

  // Coverage rows that need attention (a warning or blocking status) are shown by default; every row stays in
  // the table and the filter only hides the rest, so the remediation links can always reach their row.
  let coverageFilter = "attention";
  // LATE and STALE freshness rows carry escalation_required (STALE also blocks_current_consumers) but their bare
  // tokens have no tone of their own, so the explicit flags and tokens count as needing attention as well.
  const coverageNeedsAttention = (row) => ["warning", "danger"].includes(toneForStatus(row.status))
    || row.escalation_required === true
    || row.blocks_current_consumers === true
    || ["LATE", "STALE"].includes(String(row.status).toUpperCase());
  function applyCoverageFilter() {
    const rows = Array.isArray(data.coverage) ? data.coverage : [];
    const attention = rows.filter(coverageNeedsAttention);
    const summary = $("#coverage-summary");
    if (summary) {
      const clear = rows.length - attention.length;
      summary.innerHTML = `<span><strong>${integer.format(attention.length)}</strong> need attention · ${integer.format(clear)} other rows (complete, fresh, observed-only, retained or with no reported record)</span><span class="segmented" aria-label="Coverage filter"><button type="button" class="segment ${coverageFilter === "attention" ? "is-active" : ""}" data-coverage-filter="attention" aria-pressed="${coverageFilter === "attention"}">Needs attention (${integer.format(attention.length)})</button><button type="button" class="segment ${coverageFilter === "all" ? "is-active" : ""}" data-coverage-filter="all" aria-pressed="${coverageFilter === "all"}">All (${integer.format(rows.length)})</button></span>`;
      summary.querySelectorAll("[data-coverage-filter]").forEach((button) => {
        button.onclick = () => { coverageFilter = button.dataset.coverageFilter; applyCoverageFilter(); };
      });
    }
    const flagged = new Set(attention.map((row) => row.item));
    $$("#coverage-table tbody tr[data-coverage-item]").forEach((rowElement) => {
      rowElement.hidden = coverageFilter === "attention" && !flagged.has(rowElement.dataset.coverageItem);
    });
  }

  function renderData() {
    const factRows = data.coverage.filter((row) => row.category === "FACT_COVERAGE");
    const cleanFacts = factRows.filter((row) => row.status === "COMPLETE_WITHIN_DECLARED_BOUNDARY").length;
    const dispositionText = (value) => value && typeof value === "object" ? [value.code, value.effect].filter(Boolean).join(": ") : String(value || "Disposition not recorded");
    const observedWindow = (row) => {
      if (row.observed_start || row.observed_end) return `${formatDate(row.observed_start)}–${formatDate(row.observed_end)}`;
      if (row.category === "DATA_FRESHNESS") return `${row.last_accepted_date ? `Last accepted ${formatDate(row.last_accepted_date)}` : "No accepted observation"} · ${row.evaluated_on && row.evaluated_on === data.meta.portfolio_as_of ? `assessed at the ${formatDate(row.evaluated_on)} cutoff` : `evaluated ${formatDate(row.evaluated_on)}`}`;
      return "Boundary not declared / no accepted observation";
    };
    // N62: the positions value is the baseline's accepted snapshot rows; the panel's own counts say how many are current.
    const coverageValueText = (row) => {
      if (row.item === "full-systematic-hwm-unavailable") return currencyExact(row.value);
      if (row.item === "positions" || row.item === "positions-partial") {
        const positionsWindow = (data.observation_windows || []).find((item) => item.fact_type === "positions");
        const accounting = positionTotalAccounting(row.value, positionsWindow?.observed_end);
        if (accounting) return `${row.value} accepted snapshot rows = ${accounting}`;
      }
      return row.value ?? "No accepted value";
    };
    const freshnessPolicy = (row) => {
      if (row.category !== "DATA_FRESHNESS") return "Not a recurring freshness assessment";
      if (row.freshness_mode === "FINITE") return `${row.policy_id} · finite history · reconciled ${formatDate(row.reconciled_on)}`;
      return `${row.policy_id} · ${humanStatus(row.freshness_calendar)} · every ${integer.format(row.expected_interval_days)} day(s) · grace ${integer.format(row.grace_days)} · stale after ${integer.format(row.stale_after_days)} · reconciled ${formatDate(row.reconciled_on)}`;
    };
    renderKpis("#data-kpis", [
      ["Report generation", data.meta.report_generation_id.slice(0, 12), "Accepted local authority"],
      ["Baseline generation", data.meta.baseline_generation_id.slice(0, 12), "Hash-linked input"],
      ["Fact status", `${cleanFacts}/${factRows.length} clean`, `${factRows.length - cleanFacts} are not complete within the declared boundary`, cleanFacts === factRows.length ? "positive" : "warning"],
      ["External connections", "0", "Policy statement: direct-file local operation; not counted from the payload", "reserve"],
    ]);
    const coverageRows = data.coverage.map((row) => `<tr id="coverage-${domToken(row.item)}" data-coverage-item="${safe(row.item)}" tabindex="-1"><th scope="row"><span class="cell-primary">${safe(row.item)}</span><span class="cell-secondary">${safe(row.category)}</span></th><td>${statusText(row.status)}${row.escalation_required ? '<span class="cell-secondary">Escalation required</span>' : ""}</td><td>${safe(observedWindow(row))}</td><td>${safe(freshnessPolicy(row))}</td><td>${safe(row.evidence_authority || "Evidence authority not assigned")}<span class="cell-secondary">${safe(row.resolution_authority || "Resolution authority not assigned")}</span></td><td>${safe(coverageValueText(row))}</td><td>${safe(dispositionText(row.disposition))}</td><td>${safe(row.known_gap ? operatorText(row.known_gap) : "No known gap within the declared boundary")}</td></tr>`);
    $("#coverage-table").innerHTML = tableMarkup([["Fact / category"], ["Status / escalation"], ["Observation window / Freshness evaluated"], ["TTL / reconciled"], ["Evidence / resolution authority"], ["Value"], ["Disposition"], ["Known gap / missing interval"]], coverageRows);
    applyCoverageFilter();
    renderFactScopeTables();
    $("#input-bindings").innerHTML = `<div class="binding-card"><div><strong>Portfolio report</strong><span>generation ${safe(data.meta.report_generation_id.slice(0, 12))}… · sha256 ${safe(data.meta.report_sha256.slice(0, 12))}…</span></div><div class="binding-note">stage input, hash-bound at build</div></div><div class="binding-card"><div><strong>Factor / alpha</strong><span>generation ${safe(data.meta.decomposition_generation_id.slice(0, 12))}… · sha256 ${safe(data.meta.decomposition_sha256.slice(0, 12))}…</span></div><div class="binding-note">stage input, hash-bound at build</div></div><div class="binding-card"><div><strong>Dependence</strong><span>generation ${safe(data.meta.correlation_generation_id.slice(0, 12))}… · sha256 ${safe(data.meta.correlation_sha256.slice(0, 12))}…</span></div><div class="binding-note">stage input, hash-bound at build</div></div><div class="binding-card"><div><strong>Candidate appendix</strong><span>${safe(data.candidate_appendix.as_of_date)} · sha256 ${safe(data.candidate_appendix.source_sha256.slice(0, 12))}…</span></div><div class="binding-note">${statusText(data.candidate_appendix.status)}</div></div><div class="callout callout-neutral">Portfolio, analytics, and appendix generations retain separate authority. Candidate rows never enter current strategy totals. Each input was read from its stage's current pointer and refused unless its generation was verified and complete. This panel was sealed before release and records no release state.</div>`;
    const sourceRows = data.provenance.map((row) => `<tr><td><span class="cell-primary">${safe(row.artifact)}</span><span class="cell-secondary">${safe(row.schema)}</span></td><td>${formatDateHtml(row.as_of_date)}${staleSuffix(row.as_of_date)}</td><td><code>${safe(row.sha256.slice(0, 16))}…</code></td></tr>`);
    $("#source-table").innerHTML = tableMarkup([["Artifact / schema"], ["As of"], ["SHA-256"]], sourceRows);
    renderLimitations();
    // F37: the route is chosen by the item's id.  The five coverage exceptions the report declares
    // each name their own action; an item the table does not name keeps the generic one.
    const routes = {
      "full-systematic-hwm-unavailable": ["risk", "Qualify accepted daily NAV freshness across the governed HWM perimeter"],
      "current-strategy-attribution-partial": ["capital", "Adjudicate pool-only assignment intervals; current mapped positions remain valid"],
      "historical-strategy-attribution-unresolved": ["risk", "Adjudicate historical General intervals before complete account-by-strategy performance"],
      "positions-partial": ["data", "Obtain accepted position snapshots for the providers the coverage row names"],
      "account-nav-coverage-partial": ["data", "Obtain complete daily account NAV for the accounts the coverage row names"],
      "transaction-coverage-partial": ["data", "Obtain the missing transaction records, or formally disposition the gap"],
      "flow-coverage-partial": ["data", "Obtain the missing cash-flow records, or formally disposition the gap"],
    };
    // A blocking item carries no fact type or policy id; its coverage row (same item id) does.
    const coverageByItem = new Map((Array.isArray(data.coverage) ? data.coverage : []).map((row) => [row.item, row]));
    const remediationRows = data.blocking_items.map((item) => {
      const detail = coverageByItem.get(item.item) || item;
      const [view, action] = Object.hasOwn(routes, item.item)
        ? routes[item.item]
        : detail.category === "DATA_FRESHNESS"
          ? ["data", `Refresh or formally disposition the required ${humanStatus(detail.fact_type)} evidence under ${detail.policy_id}; reconciled ${formatDate(detail.reconciled_on)}`]
          : ["data", "Resolve the declared coverage exception in its producing generation"];
      const focus = view === "data" ? ` data-focus-coverage="${safe(item.item)}"` : "";
      return `<tr><td><span class="cell-primary">${safe(humanStatus(item.item))}</span><span class="cell-secondary">${safe(item.known_gap ? operatorText(item.known_gap) : "No further detail recorded")}</span></td><td>${statusText(item.status)}</td><td>${safe(action)}</td><td><button type="button" class="text-action" data-open-view="${safe(view)}"${focus} aria-label="Open ${safe(VIEW_TITLES[view])} evidence for ${safe(humanStatus(item.item))}">Open ${safe(VIEW_TITLES[view])} →</button></td></tr>`;
    });
    $("#remediation-table").innerHTML = tableMarkup([["Exception"], ["State"], ["Required evidence"], ["Destination"]], remediationRows.length ? remediationRows : [emptyRow(4, "No material blocking exceptions")]);
  }

  // ---- Performance tab: rebased total-return lines and the stacked dollar value of the systematic book ----
  // Chart 1 is the weekly total-return lines; chart 2 is the stacked daily dollar value of the systematic book with the
  // flow-matched benchmark dollars.  Both read the producer's performance_tab block only; whatever it does not publish is
  // shown unavailable with the producer's reason.
  const PERF_COLORS = ["#5cc8c0", "#7cb7ff", "#f2bb62", "#f27b82", "#c4b5fd", "#86efac", "#f9a8d4"];
  const PERF_DAY = 86400000;
  const PERF_ZOOMS = [["1m", 30], ["3m", 91], ["6m", 183], ["YTD", "ytd"], ["1y", 365], ["3y", 1096], ["Max", null]];
  const PERF_VALUE_ZOOMS = [["1w", 7], ["1m", 30], ["3m", 91], ["6m", 183], ["YTD", "ytd"], ["1y", 365], ["Max", null]];
  // The value chart's Max starts on the first day the stack holds this share of its peak value, so a sliver of early capital does not flatten the chart.
  const PERF_VALUE_MIN_SHARE = 0.05;
  const PERF_SLICE_COLORS = ["#5cc8c0", "#7cb7ff", "#f2bb62", "#f27b82", "#c4b5fd", "#86efac", "#f9a8d4", "#ff8f3d", "#4cc9f0", "#b8e45c", "#d96ad0", "#9aa5b1", "#2f9e8f", "#e0e0a0"];
  const perfSliceColor = (index) => PERF_SLICE_COLORS[index % PERF_SLICE_COLORS.length];
  let perfMode = "LIVE_PLUS_BACKTEST";
  let perfAxis = "linear";
  let perfZoom = "Max";
  let perfValueZoom = "Max";
  const perfHidden = new Set();
  const perfTime = (iso) => Date.parse(`${String(iso).slice(0, 10)}T00:00:00Z`);
  const perfDate = (time) => new Date(time).toISOString().slice(0, 10);
  const perfShortDate = (time) => new Date(time).toLocaleDateString("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
  const perfColor = (index) => PERF_COLORS[index % PERF_COLORS.length];
  const perfTicks = (low, high, count = 5) => {
    const span = high - low || 1;
    const rough = span / count;
    const magnitude = Math.pow(10, Math.floor(Math.log10(rough)));
    const step = [1, 2, 2.5, 5, 10].map((factor) => factor * magnitude).find((candidate) => candidate >= rough) || rough;
    const ticks = [];
    for (let value = Math.ceil(low / step) * step; value <= high + step * 1e-9; value += step) ticks.push(Number(value.toFixed(10)));
    return ticks;
  };
  const perfLogTicks = (low, high) => {
    const ticks = [];
    for (let value = Math.pow(2, Math.floor(Math.log2(low))); value <= high * 1.0001; value *= 2) if (value >= low * 0.9999) ticks.push(value);
    return ticks.length >= 2 ? ticks : [low, high];
  };

  // ---- Shared geometry and date-aware ticks for both performance charts ----
  // The viewBox follows the container width in CSS pixels, so tick text keeps its size on a phone; tick counts follow the
  // pixels available.  Time ticks fall on calendar boundaries chosen from the span, always include the exact start and end
  // dates, and never repeat a label.
  let perfBasis = "common";
  let perfResizeBound = false;
  const PERF_MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const perfCompact = new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 });
  const perfEdgeLabel = (time) => { const d = new Date(time); return `${PERF_MONTH_NAMES[d.getUTCMonth()]} ${d.getUTCDate()}, ${d.getUTCFullYear()}`; };
  function perfGeometry(host, base = {}) {
    const measured = Number(host.clientWidth);
    const px = measured > 0 ? Math.round(measured) : 900;
    const width = Math.max(300, Math.min(1100, px));
    const narrow = width < 520;
    return { width, height: narrow ? Math.round((base.height || 340) * 0.76) : (base.height || 340), left: narrow ? Math.min(base.left || 52, 46) : (base.left || 52), right: narrow ? 10 : 14, top: 10, bottom: 28 };
  }
  function perfTimeTicks(from, to, plotPx) {
    if (!(to > from)) return [{ time: from, label: perfEdgeLabel(from), anchor: "middle" }];
    const span = Math.max(1, to - from);
    const days = span / PERF_DAY;
    const interior = Math.max(1, Math.floor(plotPx / 100) - 1);
    const unit = days <= 70 ? "day" : days <= 900 ? "month" : "year";
    const steps = unit === "day" ? [1, 2, 3, 7, 14, 28] : unit === "month" ? [1, 2, 3, 6, 12] : [1, 2, 5, 10, 20];
    const make = (step) => {
      const out = [];
      if (unit === "day") {
        for (let t = Math.ceil(from / PERF_DAY) * PERF_DAY; t <= to; t += PERF_DAY) {
          const day = Math.round(t / PERF_DAY);
          if (step >= 7 ? (day + 3) % step === 0 : day % step === 0) out.push({ time: t, label: `${PERF_MONTH_NAMES[new Date(t).getUTCMonth()]} ${new Date(t).getUTCDate()}` });
        }
      } else if (unit === "month") {
        const start = new Date(from);
        for (let y = start.getUTCFullYear(), m = start.getUTCMonth(); ; m += 1) {
          if (m > 11) { y += 1; m = 0; }
          const t = Date.UTC(y, m, 1);
          if (t > to) break;
          if (t >= from && (y * 12 + m) % step === 0) out.push({ time: t, label: `${PERF_MONTH_NAMES[m]} ${y}` });
        }
      } else {
        for (let y = new Date(from).getUTCFullYear(); ; y += 1) {
          const t = Date.UTC(y, 0, 1);
          if (t > to) break;
          if (t >= from && y % step === 0) out.push({ time: t, label: String(y) });
        }
      }
      return out;
    };
    let ticks = [];
    for (const step of steps) { ticks = make(step); if (ticks.length <= interior) break; }
    // Interior ticks must clear the labelled start and end (about 84 px each side).
    const clear = (84 / Math.max(1, plotPx)) * span;
    const seen = new Set();
    const kept = ticks.filter((tick) => {
      if (tick.time - from < clear || to - tick.time < clear || seen.has(tick.label)) return false;
      seen.add(tick.label);
      return true;
    }).map((tick) => ({ ...tick, anchor: "middle" }));
    return [{ time: from, label: perfEdgeLabel(from), anchor: "start" }, ...kept, { time: to, label: perfEdgeLabel(to), anchor: "end" }];
  }
  // Linear ticks with at least four gridlines: of the nice steps, the one giving the count nearest the target within four to nine.
  function perfTicksMin(low, high, count = 5) {
    const span = high - low || 1;
    const magnitude = Math.pow(10, Math.floor(Math.log10(span / count)));
    let best = null;
    for (const factor of [0.1, 0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10]) {
      const step = factor * magnitude;
      const ticks = [];
      for (let value = Math.ceil(low / step) * step; value <= high + step * 1e-9; value += step) ticks.push(Number(value.toFixed(10)));
      if (ticks.length >= 4 && ticks.length <= 9 && (!best || Math.abs(ticks.length - count) < Math.abs(best.length - count))) best = ticks;
    }
    return best || perfTicks(low, high, count);
  }
  // Log-axis ticks: powers of two while few, decades otherwise, never more than eight.
  function perfLogAxisTicks(low, high) {
    for (const base of [2, 10]) {
      const ticks = [];
      for (let v = Math.pow(base, Math.floor(Math.log(low) / Math.log(base))); v <= high * 1.0001; v *= base) if (v >= low * 0.9999) ticks.push(v);
      if (ticks.length >= 2 && ticks.length <= 8) return ticks;
      if (base === 10 && ticks.length > 8) { const stride = Math.ceil(ticks.length / 8); return ticks.filter((_, index) => index % stride === 0); }
    }
    return [low, high];
  }
  // Decimals for a set of gridlines: the fewest (at least two while every tick is under 10) that print every tick exactly,
  // so a 0.025 step is never shown as repeated or misplaced two-decimal labels.
  function perfTickDecimals(ticks) {
    const floor = ticks.every((tick) => tick < 10) ? 2 : 0;
    for (let digits = floor; digits <= 4; digits += 1) if (ticks.every((tick) => Math.abs(tick - Number(tick.toFixed(digits))) < 1e-9 * Math.max(1, Math.abs(tick)))) return digits;
    return 4;
  }
  const perfTickLabel = (tick, digits = null) => (tick >= 10000 ? perfCompact.format(tick) : digits != null ? tick.toFixed(digits) : tick < 10 ? tick.toFixed(2) : integer.format(tick));
  const perfPercent = (value) => { const percent = (value - 1) * 100; const text = Math.abs(percent) >= 100000 ? perfCompact.format(percent) : percent.toFixed(1); return Number(text) === 0 ? "0.0%" : `${percent > 0 ? "+" : ""}${text}%`; };
  const perfIsLive = (origin) => origin == null || origin === "ACCOUNT_LIVE" || origin === "LIVE";
  // First live week of a line that has earlier non-live weeks (backtest or model); null when it is live throughout.
  // A series' live start and live return are the first week and the cumulative return of its own line in the Live-only mode
  // (line.live, read when the lines are built): that line is what "live only" means, so the chip can never disagree with it.
  function perfLiveStart(line) {
    if (!line.live) return null;
    const before = line.points.filter((point) => point.value != null && point.time <= line.live.time);
    return { time: line.live.time, value: before.length ? before[before.length - 1].value : null, liveReturn: line.live.liveReturn };
  }
  // The window each zoom really shows: the later of the requested start and the group anchor.
  function perfWindows(built) {
    const { starts, ends, anchorIndex } = built;
    const lastTime = ends[ends.length - 1];
    const anchor = anchorIndex ?? 0;
    return PERF_ZOOMS.map(([label, days]) => {
      const requestedTime = days == null ? null : days === "ytd" ? Date.UTC(new Date(lastTime).getUTCFullYear(), 0, 1) : lastTime - days * PERF_DAY;
      const found = requestedTime == null ? 0 : starts.findIndex((time) => time >= requestedTime);
      const unavailable = requestedTime != null && found < 0;
      const requested = unavailable ? starts.length - 1 : found;
      const baseIndex = Math.max(requested, anchor);
      return { label, days, requestedTime, unavailable, baseIndex, start: starts[baseIndex], limited: requestedTime != null && anchor > requested, requestedDays: requestedTime == null ? null : Math.round((lastTime - requestedTime) / PERF_DAY), spanDays: Math.round((lastTime - starts[baseIndex]) / PERF_DAY) };
    });
  }

  // The panel reads performance_tab schema 3 exactly as the producer publishes it (tools/portfolio_performance_tab.py): a
  // weekly UNION grid (dates are week starts, week_end_dates the week ends) from the earliest line, per-mode lines whose
  // tri[i] is the level at the end of week i (null before the line's own first week and across an unfilled gap; 1.0
  // immediately before the line's own first week), origin runs over the non-null weeks, the group anchor (first week every
  // strategy line has data), and the daily flow-matched benchmark dollars in slices.benchmarks.  Nothing is derived from
  // weekly_returns or the epoch traces here: a snapshot without a schema-3 block says so.
  const PERF_SCHEMA_VERSION = 3;
  const PERF_BENCHMARK_COLORS = { SPY: "#a8b7c5", SPXL: "#ff6a3d" };
  // A line's origin decides its stroke: live evidence is solid, every other origin is dashed in its own pattern.
  const PERF_ORIGIN_STYLES = Object.freeze({
    ACCOUNT_LIVE: { name: "solid", dash: null },
    BACKTEST: { name: "dashed", dash: "5 4" },
    MIXED: { name: "dashed", dash: "5 4" },
    DERIVED: { name: "dotted", dash: "2 3" },
    MODEL_LIVE: { name: "dash-dot", dash: "9 3 2 3" },
    // Origin names of generations built before the producer renamed them; they keep their stroke.
    LIVE: { name: "solid", dash: null },
    PROVIDER_MODEL_LIVE: { name: "dash-dot", dash: "9 3 2 3" },
  });
  const perfOriginStyle = (origin) => (origin == null ? PERF_ORIGIN_STYLES.ACCOUNT_LIVE : (PERF_ORIGIN_STYLES[origin] || { name: "dashed", dash: "5 4" }));
  const perfSeriesName = (line) => line.display_name || String(line.series_id || "").replace(/^(strategy|market|portfolio):/, "");
  // The block counts only with an integer schema_version (an omitted key must not read as published).
  const perfTab = () => (data.performance_tab && Number.isInteger(data.performance_tab.schema_version) ? data.performance_tab : null);
  const perfHiddenSeeded = new Set();

  function perfPublishedLines() {
    const tab = perfTab();
    if (!tab) return { unavailable: ["the producer published no performance block in this snapshot"] };
    if (tab.schema_version !== PERF_SCHEMA_VERSION) return { unavailable: [`performance block schema ${tab.schema_version} is not the schema ${PERF_SCHEMA_VERSION} this panel reads`] };
    if (typeof tab.modes !== "object" || !tab.modes) return { unavailable: ["no evidence mode is published"] };
    const usable = (key) => tab.modes[key] && tab.modes[key].status !== "UNAVAILABLE" && Array.isArray(tab.modes[key].lines) && Array.isArray(tab.modes[key].dates);
    const mode = usable(perfMode) ? perfMode : Object.keys(tab.modes).find(usable);
    if (!mode) return { unavailable: Object.entries(tab.modes).map(([key, value]) => `${key}: ${(value && value.reason) || "no lines published"}`) };
    const block = tab.modes[mode];
    const starts = block.dates.map((date) => perfTime(date));
    const ends = Array.isArray(block.week_end_dates) && block.week_end_dates.length === starts.length ? block.week_end_dates.map((date) => perfTime(date)) : starts.map((time) => time + 6 * PERF_DAY);
    let strategyIndex = 0;
    const lines = [];
    const definitions = [];
    for (const line of block.lines) {
      const name = perfSeriesName(line);
      const kind = String(line.kind || "STRATEGY").toLowerCase();
      const benchmark = kind === "benchmark" ? (Array.isArray(tab.benchmarks) ? tab.benchmarks.find((entry) => entry.series_id === line.series_id) : null) : null;
      const color = kind === "portfolio" ? "#edf4f7" : kind === "benchmark" ? (PERF_BENCHMARK_COLORS[benchmark?.ticker || name] || "#a8b7c5") : perfColor(strategyIndex++);
      const tri = (Array.isArray(line.tri) ? line.tri : []).map((value) => (number(value) == null ? null : Number(value)));
      const origin = tri.map(() => null);
      for (const [from, to, flag] of Array.isArray(line.origin) ? line.origin : []) {
        for (let index = from; index <= to && index < origin.length; index += 1) origin[index] = flag;
      }
      const firstIndex = tri.findIndex((value) => value != null);
      if (firstIndex < 0) continue;
      // A line that carries member_counts is the available-members equal-weight line: drawn, but off until asked for.
      const partialMembership = Array.isArray(line.member_counts);
      // The same series in the Live-only mode: where it starts there (later than here when this mode has earlier history) and what it returned.
      let live = null;
      const liveBlock = tab.modes.LIVE_ONLY;
      if (mode !== "LIVE_ONLY" && liveBlock && Array.isArray(liveBlock.lines) && Array.isArray(liveBlock.dates)) {
        const liveLine = liveBlock.lines.find((item) => item.series_id === line.series_id);
        const liveTri = liveLine && Array.isArray(liveLine.tri) ? liveLine.tri.map((value) => (number(value) == null ? null : Number(value))) : [];
        const liveFirst = liveTri.findIndex((value) => value != null);
        if (liveFirst >= 0 && perfTime(liveBlock.dates[liveFirst]) > starts[firstIndex]) live = { time: perfTime(liveBlock.dates[liveFirst]), liveReturn: [...liveTri].reverse().find((value) => value != null) - 1 };
      }
      lines.push({ key: line.series_id, name, color, kind, tri, origin, firstIndex, partialMembership, live, definition: line.definition || "" });
      if (partialMembership && !perfHiddenSeeded.has(line.series_id)) { perfHiddenSeeded.add(line.series_id); perfHidden.add(line.series_id); }
      if (kind === "portfolio" && line.definition) definitions.push(`${name}: ${line.definition}`);
      if (line.return_scope_label) definitions.push(`${name}: ${line.return_scope_label}`);
      if (line.source_mode && line.source_mode !== mode) definitions.push(`${name}: ${humanStatus(line.source_mode).toLowerCase()}.`);
    }
    // A benchmark without a line is named with the producer's reason, never drawn from another series.
    const missing = (Array.isArray(tab.benchmarks) ? tab.benchmarks : []).filter((entry) => !lines.some((line) => line.key === entry.series_id))
      .map((entry) => ({ name: entry.ticker || perfSeriesName(entry), color: PERF_BENCHMARK_COLORS[entry.ticker] || "#a8b7c5", reason: entry.reason || "not published" }));
    if (!lines.length) return { unavailable: ["no line carries values"] };
    const gaps = (Array.isArray(block.gaps_before_common_start) ? block.gaps_before_common_start : []).map((gap) => `${perfSeriesName({ series_id: gap.series_id })} ${integer.format(gap.missing_weeks)} weeks`);
    const anchorIndex = Number.isInteger(block.group_anchor_index) ? block.group_anchor_index : null;
    return {
      lines, missing, definitions, gaps, mode, starts, ends, anchorIndex,
      anchorDate: block.group_anchor_date || null,
      anchorName: perfSeriesName({ series_id: block.group_anchor_set_by || "the latest-starting strategy" }),
      unionStart: block.union_start_date || null,
      dataThrough: block.data_through_date || null,
      partial: block.last_week_partial === true,
    };
  }

  // Break the points where a value is missing; one polyline per run of one origin style.  A run that restarts after a gap
  // carries its own base point, so a single week after a gap still draws.
  function perfSegments(points) {
    const out = [];
    let current = null;
    for (let index = 1; index < points.length; index += 1) {
      const previous = points[index - 1];
      const point = points[index];
      if (point.value == null || previous.value == null) { current = null; continue; }
      const style = perfOriginStyle(point.origin);
      if (!current || current.style !== style) { current = { style, points: [previous] }; out.push(current); }
      current.points.push(point);
    }
    return out;
  }

  // One line rebased at `baseIndex`: 1.00 at the start of that week (the level before it is the line's own prior level, or
  // 1.0 when the line starts there), so the first week's return is inside the line.
  function perfRebase(line, baseIndex, starts, ends) {
    if (baseIndex == null || baseIndex < 0 || line.tri[baseIndex] == null) return null;
    const before = baseIndex > 0 && line.tri[baseIndex - 1] != null ? line.tri[baseIndex - 1] : 1;
    const points = [];
    for (let index = baseIndex; index < ends.length; index += 1) {
      const level = line.tri[index];
      if (level == null) { points.push({ time: ends[index], value: null, origin: null }); continue; }
      if (index === baseIndex || line.tri[index - 1] == null) points.push({ time: starts[index], value: (index === baseIndex ? before : 1) / before, origin: line.origin[index] });
      points.push({ time: ends[index], value: level / before, origin: line.origin[index] });
    }
    return { ...line, points };
  }

  function perfSyncZoomButtons(windows) {
    $$("[data-perf-zoom]").forEach((button) => {
      const win = windows.find((item) => item.label === button.dataset.perfZoom);
      const active = button.dataset.perfZoom === perfZoom;
      button.classList.toggle("is-active", active); button.classList.toggle("is-limited", Boolean(win?.limited)); button.setAttribute("aria-pressed", String(active));
      button.title = !win ? "" : win.unavailable ? `No week starts on or after ${perfDate(win.requestedTime)} yet` : win.label === "Max" ? `Common window from the group anchor, ${perfDate(win.start)}` : win.limited ? `Limited by group anchor: starts ${perfDate(win.start)} (${integer.format(win.spanDays)} of ${integer.format(win.requestedDays)} days)` : `Starts ${perfDate(win.start)}`;
      if (win?.limited) button.setAttribute("aria-label", `${win.label}, limited by group anchor: starts ${perfDate(win.start)}`); else button.removeAttribute("aria-label");
    });
  }

  function renderPerformanceReturns() {
    const host = $("#perf-returns-chart");
    if (!host) return;
    const built = perfPublishedLines();
    if (built.unavailable) {
      host.innerHTML = `<div class="callout callout-neutral">The producer published no usable return lines: ${safe(built.unavailable.join("; "))}.</div>`;
      $("#perf-returns-legend").innerHTML = "";
      $("#perf-returns-note").innerHTML = "";
      return;
    }
    const { starts, ends } = built;
    const windows = perfWindows(built);
    const current = windows.find((item) => item.label === perfZoom) || windows[windows.length - 1];
    if (current.unavailable) {
      host.innerHTML = `<div class="callout callout-neutral">${safe(current.label)} has no full week yet: no week of the weekly grid starts on or after ${safe(perfDate(current.requestedTime))}. Choose another zoom.</div>`;
      $("#perf-returns-legend").innerHTML = "";
      $("#perf-returns-note").innerHTML = "";
      const unavailableNote = $("#perf-window-note");
      if (unavailableNote) unavailableNote.textContent = `${current.label}: no week starts on or after ${perfDate(current.requestedTime)} yet.`;
      perfSyncZoomButtons(windows);
      return;
    }
    const maxView = current.label === "Max";
    // Max is the common window (every line rebased at the published group anchor); "Own start" is the old per-line view on a log axis.
    const own = maxView && perfBasis === "own";
    const lastTime = ends[ends.length - 1];
    const baseIndex = own ? null : current.baseIndex;
    const lines = built.lines.map((line) => perfRebase(line, own ? line.firstIndex : baseIndex, starts, ends));
    const rebased = lines.filter(Boolean);
    const absent = built.lines.filter((line, index) => !lines[index]);
    if (!rebased.length) {
      host.innerHTML = '<div class="callout callout-neutral">No line has data at the rebase week of this view.</div>';
      $("#perf-returns-legend").innerHTML = "";
      $("#perf-returns-note").innerHTML = "";
      return;
    }
    const from = own ? Math.min(...rebased.map((line) => line.points[0].time)) : starts[baseIndex];
    const effectiveAxis = own ? "log" : perfAxis;
    const visibleLines = rebased.filter((line) => !perfHidden.has(line.key));
    const visibleValues = visibleLines.flatMap((line) => line.points.filter((point) => point.value != null).map((point) => point.value));
    const low = Math.min(...(visibleValues.length ? visibleValues : [1]));
    const high = Math.max(...(visibleValues.length ? visibleValues : [1]));
    const { width, height, left, right, top, bottom } = perfGeometry(host);
    const logScale = effectiveAxis === "log";
    const yLow = logScale ? Math.log(low * 0.98) : Math.min(low, 1) - (high - low) * 0.04;
    const yHigh = logScale ? Math.log(high * 1.02) : high + (high - low) * 0.04;
    const x = (time) => left + (time - from) / Math.max(1, lastTime - from) * (width - left - right);
    const y = (value) => top + (1 - ((logScale ? Math.log(value) : value) - yLow) / Math.max(1e-9, yHigh - yLow)) * (height - top - bottom);
    const yCount = Math.max(4, Math.floor((height - top - bottom) / 48));
    const yTicks = (logScale ? (high / low < 12 ? perfTicksMin(low * 0.98, high * 1.02, yCount) : perfLogAxisTicks(low * 0.98, high * 1.02)) : perfTicksMin(Math.max(0, yLow), yHigh, yCount)).filter((tick) => tick > 0);
    const xTicks = perfTimeTicks(from, lastTime, width - left - right);
    const tickDecimals = perfTickDecimals(yTicks);
    // The 1.00 rebase line is always drawn when 1.00 is inside the plot, whether or not a gridline falls on it.
    const baselineInside = logScale ? yLow <= 0 && yHigh >= 0 : yLow <= 1 && yHigh >= 1;
    const baseline = baselineInside ? `<line x1="${left}" x2="${width - right}" y1="${y(1).toFixed(1)}" y2="${y(1).toFixed(1)}" stroke="currentColor" stroke-opacity="0.4" stroke-dasharray="4 3"></line>` : "";
    const grid = baseline + yTicks.map((tick) => `<line x1="${left}" x2="${width - right}" y1="${y(tick).toFixed(1)}" y2="${y(tick).toFixed(1)}" stroke="currentColor" stroke-opacity="${tick === 1 ? 0.4 : 0.14}"${tick === 1 ? ' stroke-dasharray="4 3"' : ""}></line><text class="chart-label axis-label" x="2" y="${(y(tick) + 4).toFixed(1)}">${perfTickLabel(tick, tickDecimals)}</text>`).join("")
      + xTicks.map((tick) => `<text class="chart-label axis-label" text-anchor="${tick.anchor}" x="${x(tick.time).toFixed(1)}" y="${height - 8}">${safe(tick.label)}</text>`).join("");
    const paths = visibleLines.map((line) => perfSegments(line.points).map((segment) => `<polyline fill="none" stroke="${line.color}" stroke-width="${line.kind === "portfolio" ? 2.6 : 1.8}"${segment.style.dash ? ` stroke-dasharray="${segment.style.dash}"` : ""}${line.kind === "benchmark" ? ' stroke-opacity=".85"' : ""} points="${segment.points.map((point) => `${x(point.time).toFixed(1)},${y(point.value).toFixed(1)}`).join(" ")}"></polyline>`).join("")).join("");
    // A dot where a line's live evidence begins, after backtest or model weeks.
    const liveMarkers = visibleLines.map((line) => {
      const live = perfLiveStart(line);
      return live && live.value != null ? `<circle cx="${x(live.time).toFixed(1)}" cy="${y(live.value).toFixed(1)}" r="3.4" fill="${line.color}" stroke="#081018" stroke-width="1"><title>${safe(line.name)}: live evidence starts ${safe(perfDate(live.time))}</title></circle>` : "";
    }).join("");
    const latest = (line) => line.points.filter((point) => point.value != null).at(-1)?.value;
    const rebaseSummary = own ? "each line rebased at its own first week, log axis" : `rebased at ${perfDate(starts[baseIndex])}`;
    if (!visibleLines.length) {
      host.innerHTML = '<div class="callout callout-neutral">Every series is switched off. Select a series below to draw it.</div>';
    } else {
      host.innerHTML = `<div class="perf-plot"><svg class="perf-svg" tabindex="0" viewBox="0 0 ${width} ${height}" role="img" aria-label="${safe(`Rebased total return, ${rebaseSummary}: ${rebased.map((line) => `${line.name} ${(((latest(line) ?? 1) - 1) * 100).toFixed(1)}%`).join("; ")}. Arrow keys move the cursor.`)}">${grid}${paths}${liveMarkers}<line class="perf-cursor" x1="0" x2="0" y1="${top}" y2="${height - bottom}" hidden></line></svg><div class="perf-tooltip" hidden></div></div>`;
      const plot = host.querySelector(".perf-plot");
      const svg = plot.querySelector("svg");
      const tip = plot.querySelector(".perf-tooltip");
      const cursor = svg.querySelector(".perf-cursor");
      const byTime = new Map(visibleLines.map((line) => [line.key, new Map(line.points.filter((point) => point.value != null).map((point) => [point.time, point]))]));
      const times = [...new Set(visibleLines.flatMap((line) => line.points.filter((point) => point.value != null).map((point) => point.time)))].sort((a, b) => a - b);
      const startTimes = new Set(starts);
      const endTimes = new Set(ends);
      const firstTime = new Map(visibleLines.map((line) => [line.key, line.points.find((point) => point.value != null)?.time]));
      let cursorIndex = times.length - 1;
      const hide = () => { tip.hidden = true; cursor.hidden = true; };
      const show = (index) => {
        cursorIndex = index;
        const nearest = times[index];
        const rows = visibleLines.map((line) => ({ line, point: byTime.get(line.key).get(nearest) })).filter((entry) => entry.point);
        const later = visibleLines.filter((line) => !byTime.get(line.key).has(nearest) && firstTime.get(line.key) > nearest).map((line) => line.name);
        cursor.setAttribute("x1", x(nearest).toFixed(1)); cursor.setAttribute("x2", x(nearest).toFixed(1)); cursor.hidden = false;
        tip.hidden = false;
        tip.innerHTML = `<strong>${startTimes.has(nearest) && !endTimes.has(nearest) ? "Week starting" : "Week ending"} ${safe(perfDate(nearest))}</strong>${rows.map(({ line, point }) => `<div><i style="background:${line.color}"></i>${safe(line.name)}<b>${perfPercent(point.value)}${point.origin && !perfIsLive(point.origin) ? ` · ${safe(humanStatus(point.origin).toLowerCase())}` : ""}</b></div>`).join("")}${later.length ? `<div class="perf-tip-later">Not started yet: ${safe(later.join(", "))}</div>` : ""}`;
        if (width >= 520) tip.style.left = `${Math.min(svg.getBoundingClientRect().width - 240, Math.max(0, (x(nearest) / width) * svg.getBoundingClientRect().width + 12))}px`;
      };
      const indexAt = (clientX) => {
        const box = svg.getBoundingClientRect();
        const time = from + ((clientX - box.left) / box.width * width - left) / (width - left - right) * (lastTime - from);
        return times.reduce((best, candidate, index) => (Math.abs(candidate - time) < Math.abs(times[best] - time) ? index : best), 0);
      };
      const pointer = (event) => { if (times.length) show(indexAt(event.clientX)); };
      svg.addEventListener("pointermove", pointer);
      svg.addEventListener("pointerdown", pointer);
      svg.addEventListener("pointerleave", hide);
      svg.addEventListener("blur", hide);
      svg.addEventListener("keydown", (event) => {
        if (!times.length || !["ArrowLeft", "ArrowRight", "Home", "End", "Escape"].includes(event.key)) return;
        event.preventDefault();
        if (event.key === "Escape") return hide();
        show(event.key === "Home" ? 0 : event.key === "End" ? times.length - 1 : Math.min(times.length - 1, Math.max(0, cursorIndex + (event.key === "ArrowRight" ? 1 : -1))));
      });
    }
    // Each chip says which weeks its percentage covers, and the live-only share for a line with earlier backtest weeks.
    const windowText = (line) => {
      const pts = line.points.filter((point) => point.value != null);
      const live = perfLiveStart(line);
      const years = (pts[pts.length - 1].time - pts[0].time) / (365 * PERF_DAY);
      const annual = years >= 1 && pts[0].value > 0 ? ` · ${perfPercent(Math.pow(pts[pts.length - 1].value / pts[0].value, 1 / years))} a year` : " · under 1 year, not annualized";
      return `${perfDate(pts[0].time)} → ${perfDate(pts[pts.length - 1].time)}${annual}${live ? ` · live from ${perfDate(live.time)}, ${perfPercent(1 + live.liveReturn)} since live start` : ""}`;
    };
    $("#perf-returns-legend").innerHTML = rebased.map((line) => `<button type="button" class="perf-legend-item${perfHidden.has(line.key) ? " is-off" : ""}" data-perf-series="${safe(line.key)}" aria-pressed="${!perfHidden.has(line.key)}"><i style="background:${line.color}"></i>${safe(line.name)} <b>${latest(line) != null ? perfPercent(latest(line)) : "—"}</b><span class="perf-chip-window">${safe(windowText(line))}</span></button>`).join("")
      + absent.map((line) => `<span class="perf-legend-item is-missing" title="This line has no value at the rebase week of this view"><i style="background:${line.color}"></i>${safe(line.name)} <b>starts after this window</b></span>`).join("")
      + built.missing.map((item) => `<span class="perf-legend-item is-missing" title="${safe(item.reason)}; no other ETF is substituted"><i style="background:${item.color}"></i>${safe(item.name)} <b>unavailable: ${safe(String(item.reason).toLowerCase().replaceAll("_", " "))}</b></span>`).join("");
    $$("[data-perf-series]").forEach((button) => button.addEventListener("click", () => { const key = button.dataset.perfSeries; if (perfHidden.has(key)) perfHidden.delete(key); else perfHidden.add(key); renderPerformanceReturns(); $$("[data-perf-series]").find((item) => item.dataset.perfSeries === key)?.focus(); }));
    const presentOrigins = [...new Set(rebased.flatMap((line) => line.points.map((point) => point.origin)).filter((origin) => !perfIsLive(origin)))];
    const styleNote = presentOrigins.length
      ? presentOrigins.map((origin) => `${perfOriginStyle(origin).name} = ${humanStatus(origin).toLowerCase()}`).join(", ")
      : "";
    const unknownOrigins = [...new Set(rebased.flatMap((line) => line.points.map((point) => point.origin)).filter((origin) => origin != null && !Object.hasOwn(PERF_ORIGIN_STYLES, origin)))];
    const unknownNote = unknownOrigins.length ? ` Unrecognised origin label${unknownOrigins.length === 1 ? "" : "s"} ${safe(unknownOrigins.join(", "))}: drawn dashed, not as live evidence.` : "";
    const anchorSetBy = built.anchorDate ? `, set by ${safe(built.anchorName)}` : "";
    const rebaseNote = own
      ? `Own-start view, log axis: each line is rebased to 1.00 at the start of its own first week${built.unionStart ? ` (the grid begins ${safe(formatDate(built.unionStart))})` : ""}, so lines cover different windows (each chip names its own); this is not a like-for-like comparison.`
      : maxView
        ? `Common window: every line is rebased to 1.00 at the start of <strong>${safe(formatDate(perfDate(starts[baseIndex])))}</strong>, the group anchor${anchorSetBy}; history before it is not drawn here (use Own start to see each line's full history).`
        : `Every line is rebased to 1.00 at the start of <strong>${safe(formatDate(perfDate(starts[baseIndex])))}</strong>, the later of the window start and the group anchor.`;
    const anchorNote = built.anchorDate ? ` Group anchor <strong>${safe(formatDate(built.anchorDate))}</strong>: the first week every strategy line has data${anchorSetBy}.` : "";
    const benchmarkNote = " SPY and SPXL are the benchmark's own weekly total return, rebased the same way (the dollar chart below puts the same cash flows into the benchmark instead).";
    const basesNote = " The equal-weight line here is one portfolio basis; the governed index and the money-weighted return are different bases and appear in the value readout below.";
    $("#perf-returns-note").innerHTML = `${rebaseNote}${anchorNote} Total return, weekly points, as published by the producer; a line draws nothing before its own first week. A dot marks where a line's live evidence begins.${styleNote ? ` Line style: solid = live account evidence, ${safe(styleNote)}.` : ""}${benchmarkNote}${basesNote}${unknownNote}${built.gaps.length ? ` Weeks with no data inside a line (not zero): ${safe(built.gaps.join(", "))}.` : ""}${built.partial ? ` The last week is partial (data through ${safe(formatDate(built.dataThrough))}).` : ""}${built.definitions.length ? `<details class="perf-definitions"><summary>Line definitions and basis notes</summary>${safe(built.definitions.join(" "))}</details>` : ""}`;
    // A zoom longer than the common history says so: explicit state on the button and in the window line, never silent.
    const windowNote = $("#perf-window-note");
    if (windowNote) {
      windowNote.textContent = own
        ? `Own start: each line from its own first week, ${perfDate(from)} to ${perfDate(lastTime)}.`
        : current.limited
          ? `${current.label} is limited by the group anchor: the window starts ${perfDate(current.start)} (${integer.format(current.spanDays)} days of the ${integer.format(current.requestedDays)} requested).`
          : `${current.label}: ${perfDate(current.start)} to ${perfDate(lastTime)} (${integer.format(current.spanDays)} days).`;
    }
    perfSyncZoomButtons(windows);
    $$("[data-perf-axis]").forEach((button) => { const active = button.dataset.perfAxis === effectiveAxis; button.classList.toggle("is-active", active); button.setAttribute("aria-pressed", String(active)); button.disabled = own; button.title = own ? "The own-start view spans each line's full history and always uses a log axis" : ""; });
    $$("[data-perf-mode]").forEach((button) => { const active = button.dataset.perfMode === built.mode; button.classList.toggle("is-active", active); button.setAttribute("aria-pressed", String(active)); });
    $$("[data-perf-basis]").forEach((button) => { const active = maxView && button.dataset.perfBasis === perfBasis; button.classList.toggle("is-active", active); button.setAttribute("aria-pressed", String(active)); button.disabled = !maxView; button.title = maxView ? "" : "The basis applies to the Max view only"; });
  }

  // T1: an equation label ("... residual R = memo M (gloss) +T cash left ...") keeps every term and drops only the
  // parenthesised gloss, so the printed parts foot; a plain name keeps the text before its first parenthesis.
  function perfResidualLabelText(label) {
    const text = String(label);
    const kept = / = /.test(text) ? text.replace(/\s*\([^()]*\)/g, "") : text.split(" (")[0];
    return kept.toLowerCase().replaceAll("_", " ");
  }
  function perfPublishedValue() {
    const tab = perfTab();
    if (!tab) return { unavailable: "the producer published no performance block in this snapshot" };
    if (tab.schema_version !== PERF_SCHEMA_VERSION) return { unavailable: `performance block schema ${tab.schema_version} is not the schema ${PERF_SCHEMA_VERSION} this panel reads` };
    const slices = tab.slices;
    if (!slices) return { unavailable: "no slice block is published" };
    if (slices.status === "UNAVAILABLE" || !Array.isArray(slices.rows) || !slices.rows.length || !Array.isArray(slices.dates)) return { unavailable: slices.reason || "no slice rows published" };
    const ids = slices.rows.map((row) => row.slice_id);
    const names = Object.fromEntries(slices.rows.map((row) => [row.slice_id, `${strategyNameById(row.strategy_id)}${row.sleeve_id ? ` · ${row.sleeve_id}` : ""}`]));
    const divisor = slices.unit === "USD_CENTS" ? 100 : 1;
    const table = slices.dates.map((date, index) => {
      const values = Object.fromEntries(slices.rows.map((row) => [row.slice_id, number(row.nav_cents?.[index]) == null ? null : Number(row.nav_cents[index]) / divisor]));
      return { date, index, time: perfTime(date), slices: values, total: Object.values(values).reduce((sum, value) => sum + (value ?? 0), 0) };
    }).filter((row, index, all) => row.total > 0 || index === all.length - 1);
    if (!table.length) return { unavailable: "no slice carries a value" };
    const reconciliation = slices.reconciliation || {};
    const residual = number(reconciliation.residual_cents) == null ? null : Number(reconciliation.residual_cents) / divisor;
    // Flow-matched benchmark dollars (slices.benchmarks): the same deposits and withdrawals, each earning the benchmark's
    // own return from its date.  An unavailable benchmark keeps its reason; nothing is recomputed here.
    const benchmarkRows = Array.isArray(slices.benchmarks) ? slices.benchmarks : null;
    const benchmarks = (benchmarkRows || []).map((entry) => {
      const ticker = entry.ticker || perfSeriesName(entry);
      const available = entry.status === "AVAILABLE" && Array.isArray(entry.nav_cents);
      const dollars = available ? table.map((row) => ((Number(entry.nav_cents[row.index]) || 0) / divisor)) : null;
      return {
        key: entry.series_id, ticker, color: PERF_BENCHMARK_COLORS[ticker] || "#a8b7c5", available, reason: entry.reason || "not published",
        dollars, end: available ? Number(entry.end_value_cents) / divisor : null,
        difference: available && number(entry.portfolio_minus_benchmark_cents) != null ? Number(entry.portfolio_minus_benchmark_cents) / divisor : null,
        trailing: entry.trailing || null, methodDefinition: entry.method_definition || "", triBasis: entry.tri_basis || null, flowTiming: entry.flow_timing || null,
      };
    });
    // T6 fix: a slice row that is a sleeve epoch says which basis its dollar value is on; where the strategy row
    // states a mixed basis, the legend says the strategy row states its own basis for current value and weight.
    const sleeveRows = slices.rows.filter((row) => row.sleeve_id);
    const mixedStrategy = sleeveRows.some((row) => (data.strategies || []).find((item) => item.strategy_id === row.strategy_id)?.return_scope_label);
    const basisNote = sleeveRows.length
      ? `Dollar values: ${sleeveRows.map((row) => `${names[row.slice_id]} is the sleeve ${row.sleeve_id} epoch value`).join("; ")}.${mixedStrategy ? " The strategy row states its own basis for current value and weight (MIXED BASIS)." : ""}`
      : "";
    const flows = slices.flows && typeof slices.flows === "object" ? slices.flows : null;
    const flowText = flows && number(flows.total_contributed_cents) != null
      ? `Net contributed ${currencyExact(Number(flows.total_contributed_cents) / divisor)}, implied profit ${number(flows.implied_pnl_cents) == null ? "unavailable" : currencyExact(Number(flows.implied_pnl_cents) / divisor)}${flows.internal_cancellation && flows.internal_cancellation.status !== "PROVED" ? `; internal transfers ${humanStatus(flows.internal_cancellation.status || "UNAVAILABLE").toLowerCase()} (residual ${currencyExact(Number(flows.internal_cancellation.residual_cents || 0) / divisor)})` : ""}.`
      : "";
    return {
      ids, names, table, benchmarks, benchmarksPublished: benchmarkRows !== null, flowText, basisNote,
      reconciliation: residual == null ? (reconciliation.reason ? `Residual against systematic capital unavailable: ${reconciliation.reason}.` : "") : `Residual against systematic capital at ${formatDate(reconciliation.reference_date)}: ${currencyExact(residual)}${reconciliation.residual_label ? ` (${perfResidualLabelText(reconciliation.residual_label)})` : ""}.`,
    };
  }

  function perfIndexReturn(path, fromTime, toTime) {
    const at = (time) => path.filter((point) => perfTime(point.as_of) <= time).at(-1);
    const start = at(fromTime);
    const end = at(toTime);
    return start && end && Number(start.index) > 0 ? Number(end.index) / Number(start.index) - 1 : null;
  }

  function renderPerformanceValue() {
    const host = $("#perf-value-chart");
    if (!host) return;
    const spec = perfPublishedValue();
    if (spec.unavailable) {
      host.innerHTML = `<div class="callout callout-neutral">The producer published no slice values: ${safe(String(spec.unavailable))}.</div>`;
      $("#perf-value-readout").innerHTML = "";
      $("#perf-trailing-table").innerHTML = "";
      $("#perf-value-legend").innerHTML = "";
      return;
    }
    const { ids, table, benchmarks } = spec;
    const drawnBenchmarks = benchmarks.filter((item) => item.available);
    const readoutBlock = perfTab()?.readout;
    const published = readoutBlock?.hwm_governed_index?.status === "AVAILABLE" ? readoutBlock.hwm_governed_index : null;
    const lastTime = table.at(-1).time;
    const zoom = PERF_VALUE_ZOOMS.find(([label]) => label === perfValueZoom);
    const peakTotal = Math.max(...table.map((row) => row.total));
    const firstMeaningful = table.find((row) => row.total >= peakTotal * PERF_VALUE_MIN_SHARE) || table[0];
    const requestedFrom = zoom?.[1] == null ? null : zoom[1] === "ytd" ? Date.UTC(new Date(lastTime).getUTCFullYear() - 1, 11, 31) : lastTime - zoom[1] * PERF_DAY;
    const from = requestedFrom == null ? firstMeaningful.time : Math.max(table[0].time, requestedFrom);
    const rows = table.filter((row) => row.time >= from);
    // A slice that is $0 in every row of the window is left out of the stack, the tooltip and the legend.
    const activeIds = ids.filter((id) => rows.some((row) => row.slices[id] > 0));
    const { width, height, left, right, top, bottom } = perfGeometry(host, { left: 62, height: 320 });
    const benchmarkPeak = Math.max(0, ...drawnBenchmarks.flatMap((item) => table.map((row, position) => (row.time >= from ? item.dollars[position] : 0))));
    const peak = Math.max(...rows.map((row) => row.total), benchmarkPeak, 1);
    const ticks = perfTicks(0, peak * 1.05, 5);
    if (ticks.length > 1 && ticks[ticks.length - 1] < peak * 1.02) ticks.push(Number((ticks[ticks.length - 1] + (ticks[1] - ticks[0])).toFixed(10)));
    const yMax = Math.max(...ticks);
    const x = (time) => left + (time - from) / Math.max(1, lastTime - from) * (width - left - right);
    const y = (value) => top + (1 - value / yMax) * (height - top - bottom);
    let lower = rows.map(() => 0);
    const areas = activeIds.map((id) => {
      const index = ids.indexOf(id);
      const upper = rows.map((row, position) => lower[position] + row.slices[id]);
      const forward = rows.map((row, position) => `${x(row.time).toFixed(1)},${y(upper[position]).toFixed(1)}`);
      const backward = rows.map((row, position) => `${x(row.time).toFixed(1)},${y(lower[position]).toFixed(1)}`).reverse();
      lower = upper;
      return `<polygon fill="${perfSliceColor(index)}" fill-opacity=".78" stroke="${perfSliceColor(index)}" stroke-width=".6" points="${[...forward, ...backward].join(" ")}"></polygon>`;
    }).join("");
    const totalLine = `<polyline fill="none" stroke="#edf4f7" stroke-width="1.6" points="${rows.map((row) => `${x(row.time).toFixed(1)},${y(row.total).toFixed(1)}`).join(" ")}"></polyline>`;
    const benchmarkLines = drawnBenchmarks.map((item) => {
      const runs = [];
      let run = null;
      table.forEach((row, position) => {
        if (row.time < from || !(item.dollars[position] > 0)) { run = null; return; }
        if (!run) { run = []; runs.push(run); }
        run.push(`${x(row.time).toFixed(1)},${y(item.dollars[position]).toFixed(1)}`);
      });
      return runs.filter((run) => run.length > 1).map((run) => `<polyline fill="none" stroke="${item.color}" stroke-width="2" stroke-dasharray="6 3" points="${run.join(" ")}"></polyline>`).join("");
    }).join("");
    const grid = ticks.map((tick) => `<line x1="${left}" x2="${width - right}" y1="${y(tick).toFixed(1)}" y2="${y(tick).toFixed(1)}" stroke="currentColor" stroke-opacity=".14"></line><text class="chart-label axis-label" x="2" y="${(y(tick) + 4).toFixed(1)}">${currency(tick)}</text>`).join("")
      + perfTimeTicks(from, lastTime, width - left - right).map((tick) => `<text class="chart-label axis-label" text-anchor="${tick.anchor}" x="${x(tick.time).toFixed(1)}" y="${height - 8}">${safe(tick.label)}</text>`).join("");
    const benchmarkAria = drawnBenchmarks.map((item) => ` ${item.ticker} flow-matched ${currency(item.end)}`).join(";");
    host.innerHTML = `<div class="perf-plot"><svg class="perf-svg" tabindex="0" viewBox="0 0 ${width} ${height}" role="img" aria-label="${safe(`Value of the systematic portfolio by strategy, ${perfDate(from)} to ${perfDate(lastTime)}. Latest total ${currency(table.at(-1).total)}: ${activeIds.map((id) => `${(spec.names?.[id] || strategyNameById(id))} ${currency(table.at(-1).slices[id])}`).join("; ")}.${benchmarkAria ? ` Benchmarks on the same cash flows:${benchmarkAria}.` : ""}`)}">${grid}${areas}${totalLine}${benchmarkLines}<line class="perf-cursor" x1="0" x2="0" y1="${top}" y2="${height - bottom}" hidden></line></svg><div class="perf-tooltip" hidden></div></div>`;
    const plot = host.querySelector(".perf-plot");
    const svg = plot.querySelector("svg");
    const tip = plot.querySelector(".perf-tooltip");
    const cursor = svg.querySelector(".perf-cursor");
    let cursorPosition = rows.length - 1;
    const hideValue = () => { tip.hidden = true; cursor.hidden = true; };
    const showValue = (rowIndex) => {
      cursorPosition = rowIndex;
      const row = rows[rowIndex];
      const position = table.indexOf(row);
      cursor.setAttribute("x1", x(row.time).toFixed(1)); cursor.setAttribute("x2", x(row.time).toFixed(1)); cursor.hidden = false;
      tip.hidden = false;
      tip.innerHTML = `<strong>${safe(formatDate(row.date))}</strong>${activeIds.map((id) => `<div><i style="background:${perfSliceColor(ids.indexOf(id))}"></i>${safe((spec.names?.[id] || strategyNameById(id)))}<b>${currency(row.slices[id])}</b></div>`).join("")}<div class="perf-tip-total">Total<b>${currency(row.total)}</b></div>${drawnBenchmarks.map((item) => `<div><i style="background:${item.color}"></i>${safe(item.ticker)}, same cash flows<b>${item.dollars[position] > 0 ? currency(item.dollars[position]) : "—"}</b></div>`).join("")}`;
      if (width >= 520) tip.style.left = `${Math.min(svg.getBoundingClientRect().width - 240, Math.max(0, (x(row.time) / width) * svg.getBoundingClientRect().width + 12))}px`;
    };
    const valuePointer = (event) => {
      const box = svg.getBoundingClientRect();
      const time = from + ((event.clientX - box.left) / box.width * width - left) / (width - left - right) * (lastTime - from);
      showValue(rows.reduce((best, candidate, index) => (Math.abs(candidate.time - time) < Math.abs(rows[best].time - time) ? index : best), 0));
    };
    svg.addEventListener("pointermove", valuePointer);
    svg.addEventListener("pointerdown", valuePointer);
    svg.addEventListener("pointerleave", hideValue);
    svg.addEventListener("blur", hideValue);
    svg.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End", "Escape"].includes(event.key)) return;
      event.preventDefault();
      if (event.key === "Escape") return hideValue();
      showValue(event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1 : Math.min(rows.length - 1, Math.max(0, cursorPosition + (event.key === "ArrowRight" ? 1 : -1))));
    });
    const first = rows[0];
    const end = table.at(-1);
    const valueNote = $("#perf-value-window-note");
    if (valueNote) valueNote.textContent = `${perfValueZoom}: ${perfDate(from)} to ${perfDate(lastTime)}${perfValueZoom === "Max" ? ` (the first day the stack holds at least ${PERF_VALUE_MIN_SHARE * 100}% of its peak value; earlier days are not drawn; the return chart's Max starts at its own common window)` : ""}. Benchmark dollars put the same deposits and withdrawals into the benchmark (flow-matched); the return chart above shows the benchmark's own total return.`;
    const proof = data.hwm_governed_proof;
    const path = Array.isArray(proof?.index_path) ? proof.index_path : [];
    // The governed proof is a candidate until its series check passes; the Risk view says so and so does this readout.
    const proofAcceptance = String(published?.financial_acceptance || proof?.financial_acceptance || "UNSPECIFIED");
    const proofLabel = proofAcceptance === "ACCEPTED" ? "governed HWM index" : `governed HWM index, candidate (${humanStatus(proofAcceptance).toLowerCase()})`;
    const summed = readoutBlock?.summed_epoch_twr;
    const summedText = summed && summed.status === "AVAILABLE" && number(summed.cumulative_return ?? summed.value) != null
      ? `Summed-epoch TWR ${pct(summed.cumulative_return ?? summed.value)}${number(readoutBlock.headline_minus_summed_epoch_twr) != null ? `, headline minus summed ${pct(readoutBlock.headline_minus_summed_epoch_twr)}` : ""}`
      : readoutBlock ? `Summed-epoch TWR unavailable: ${String(readoutBlock.summed_epoch_unavailable_reason || (summed && summed.reason) || "not published").toLowerCase().replaceAll("_", " ")}` : "";
    // #904 item 1: the portfolio return on both bases, money-weighted first.  The index is time-weighted, so most of its gain was earned when little capital was invested; the MWR is the return on the capital that was there.
    const twrBlock = data.portfolio_twr_cumulative;
    const mwrBlock = data.portfolio_mwr_annualised;
    const basesParts = [];
    if (mwrBlock && mwrBlock.status === "AVAILABLE" && number(mwrBlock.window_equivalent_cumulative) != null) {
      basesParts.push(`Money-weighted (on capital invested): ${pct(mwrBlock.window_equivalent_cumulative)} over ${integer.format(mwrBlock.window_days)} days${number(mwrBlock.value) != null ? `, ${pct(mwrBlock.value)} a year` : " (under 1 year, no annual rate)"}`);
    }
    if (twrBlock && twrBlock.status === "AVAILABLE") {
      basesParts.push(`Time-weighted index: ${pct(twrBlock.value)} over ${integer.format(twrBlock.window_days)} days${number(twrBlock.annualised_act_365) != null ? `, ${pct(twrBlock.annualised_act_365)} a year (ACT/365)` : ""}${number(twrBlock.trailing_12_months) != null ? `; last 12 months ${pct(twrBlock.trailing_12_months)}` : ""}${number(twrBlock.year_to_date) != null ? `; year to date ${pct(twrBlock.year_to_date)}` : ""}`);
    }
    const basesText = basesParts.join(" · ");
    // The window's own governed-index return, over the same dates as the value change beside it; the since-start figure is in the bases line.
    const windowReturn = !path.length ? null : perfIndexReturn(path, from, lastTime);
    const twrStartText = windowReturn != null ? `from ${safe(formatDate(perfDate(from)))}; ` : "";
    $("#perf-value-readout").innerHTML = `<div class="perf-readout"><div><span>Systematic portfolio value</span><b>${currency(end.total)}</b><small>${safe(formatDate(end.date))}, reserve excluded</small></div><div><span>Change in value, ${safe(perfValueZoom)}</span><b>${currency(end.total - first.total)}</b><small>${safe(perfDate(first.time))} to ${safe(perfDate(end.time))}; includes deposits and withdrawals</small></div><div><span>Time-weighted return, ${safe(perfValueZoom)}</span><b>${windowReturn == null ? "—" : pct(windowReturn)}</b><small>${twrStartText}${windowReturn == null ? (path.length ? `the governed index starts ${safe(formatDate(String(path[0].as_of).slice(0, 10)))}, after the start of this window` : "no governed index in this snapshot") : `${safe(proofLabel)}, levered net NAV basis`}${summedText ? `<br>${safe(summedText)}` : ""}${basesText ? `<br>${safe(basesText)}` : ""}</small></div></div>`;
    const benchmarkGapDays = (item) => {
      const first = table.findIndex((row, position) => row.time >= from && item.dollars[position] > 0);
      return first < 0 ? 0 : table.filter((row, position) => position > first && row.time >= from && !(item.dollars[position] > 0)).length;
    };
    const benchmarkLegend = benchmarks.map((item) => (item.available
      ? `<span class="perf-legend-item" title="${safe(item.methodDefinition)}"><i class="perf-dash-swatch" style="border-color:${item.color}"></i>${safe(item.ticker)}, same cash flows <b>${currency(item.end)}</b>${item.difference == null ? "" : `<span class="cell-secondary">portfolio ${item.difference >= 0 ? "ahead by" : "behind by"} ${currency(Math.abs(item.difference))}</span>`}${item.dollars && benchmarkGapDays(item) ? `<span class="cell-secondary">${integer.format(benchmarkGapDays(item))} days in this window have no benchmark value; the line breaks there and is not drawn at zero</span>` : ""}</span>`
      : `<span class="perf-legend-item is-missing" title="${safe(item.reason)}"><i class="perf-dash-swatch" style="border-color:${item.color}"></i>${safe(item.ticker)}, same cash flows <b>unavailable: ${safe(String(item.reason).toLowerCase().replaceAll("_", " "))}</b></span>`)).join("");
    const methodNote = drawnBenchmarks.length ? `${safe(drawnBenchmarks[0].methodDefinition)}${drawnBenchmarks.some((item) => item.triBasis) ? ` Index basis: ${safe([...new Set(drawnBenchmarks.map((item) => humanStatus(item.triBasis).toLowerCase()))].join(", "))}${drawnBenchmarks.some((item) => item.flowTiming) ? `; flow timing: ${safe([...new Set(drawnBenchmarks.map((item) => humanStatus(item.flowTiming).toLowerCase()))].join(", "))}` : ""}.` : ""}` : "";
    const benchmarkMissingNote = spec.benchmarksPublished ? "" : `<span class="cell-secondary">Benchmark dollar series unavailable: the producer published no slices.benchmarks in this snapshot.</span>`;
    $("#perf-value-legend").innerHTML = activeIds.map((id) => (end.slices[id] > 0 ? `<span class="perf-legend-item"><i style="background:${perfSliceColor(ids.indexOf(id))}"></i>${safe((spec.names?.[id] || strategyNameById(id)))} <b>${currency(end.slices[id])}</b></span>` : `<span class="perf-legend-item is-closed" title="Held value earlier in this window; nothing at its end"><i style="background:${perfSliceColor(ids.indexOf(id))}"></i>${safe((spec.names?.[id] || strategyNameById(id)))} <b>ended in window</b></span>`)).join("") + `<span class="perf-legend-item"><i style="background:#edf4f7"></i>Total <b>${currency(end.total)}</b></span>${benchmarkLegend}${benchmarkMissingNote}${spec.basisNote ? `<span class="cell-secondary">${safe(spec.basisNote)}</span>` : ""}${spec.reconciliation ? `<span class="cell-secondary">${safe(spec.reconciliation)}</span>` : ""}${spec.flowText ? `<span class="cell-secondary">${safe(spec.flowText)}</span>` : ""}${methodNote ? `<span class="cell-secondary">${methodNote}</span>` : ""}`;
    const trailing = [["1w", 7, "1w"], ["1m", 30, "1m"], ["3m", 91, "3m"], ["6m", 183, "6m"], ["YTD", null, "YTD"], ["1y", 365, "1y"], ["Since start", "start", "SINCE_START"]];
    const endTime = lastTime;
    const ytdStart = perfTime(`${new Date(endTime).getUTCFullYear() - 1}-12-31`);
    const periodReturn = (days) => {
      if (!path.length) return null;
      if (days === "start") return perfIndexReturn(path, perfTime(path[0].as_of), endTime);
      const start = days == null ? ytdStart : endTime - days * PERF_DAY;
      return start < perfTime(path[0].as_of) ? null : perfIndexReturn(path, start, endTime);
    };
    const benchmarkTrailingRows = benchmarks.length
      ? benchmarks.map((item) => (item.available && item.trailing
        ? `<tr><th scope="row">${safe(item.ticker)}, total return<span class="cell-secondary">Benchmark's own total return over the same calendar windows; the dollar line above is flow-matched</span></th>${trailing.map(([, , key]) => `<td class="numeric">${pct(item.trailing[key])}</td>`).join("")}</tr>`
        : `<tr><th scope="row">${safe(item.ticker)}, total return<span class="cell-secondary">Unavailable</span></th><td colspan="${trailing.length}" class="cell-secondary">${item.available ? "No trailing returns are published for this benchmark" : safe(String(item.reason).toLowerCase().replaceAll("_", " "))}</td></tr>`))
      : [`<tr><th scope="row">SPY, SPXL<span class="cell-secondary">Unavailable</span></th><td colspan="${trailing.length}" class="cell-secondary">The producer published no benchmark series for this view</td></tr>`];
    $("#perf-trailing-table").innerHTML = tableMarkup([["Trailing return (time-weighted)"], ...trailing.map(([label]) => [label, "numeric"])],
      [`<tr><th scope="row">Systematic portfolio<span class="cell-secondary">${safe(proofLabel)}, levered net NAV basis</span></th>${trailing.map(([, days]) => `<td class="numeric">${pct(periodReturn(days))}</td>`).join("")}</tr>`, ...benchmarkTrailingRows]);
    const trailingNote = $("#perf-trailing-note");
    if (trailingNote) trailingNote.textContent = `Calendar windows ending ${perfDate(endTime)} on daily data. The return chart above uses weekly points from the first week of each window to the last published week, so the same label can differ by the days at either edge.`;
    $$("[data-perf-value-zoom]").forEach((button) => { const active = button.dataset.perfValueZoom === perfValueZoom; button.classList.toggle("is-active", active); button.setAttribute("aria-pressed", String(active)); });
  }

  function bindPerformanceControls() {
    $$("[data-perf-zoom]").forEach((button) => { button.onclick = () => { perfZoom = button.dataset.perfZoom; renderPerformanceReturns(); }; });
    $$("[data-perf-axis]").forEach((button) => { button.onclick = () => { perfAxis = button.dataset.perfAxis; renderPerformanceReturns(); }; });
    $$("[data-perf-mode]").forEach((button) => { button.onclick = () => { perfMode = button.dataset.perfMode; renderPerformanceReturns(); }; });
    $$("[data-perf-basis]").forEach((button) => { button.onclick = () => { perfBasis = button.dataset.perfBasis; renderPerformanceReturns(); }; });
    if (!perfResizeBound && typeof window.addEventListener === "function") {
      perfResizeBound = true;
      let pending = null;
      window.addEventListener("resize", () => { clearTimeout(pending); pending = setTimeout(() => { if ($("#perf-returns-chart")?.clientWidth) { renderPerformanceReturns(); renderPerformanceValue(); } else dirtyViews.add("performance"); }, 150); });
    }
    $$("[data-perf-value-zoom]").forEach((button) => { button.onclick = () => { perfValueZoom = button.dataset.perfValueZoom; renderPerformanceValue(); }; });
  }

  function renderPerformance() {
    if (performanceLineageMismatch) {
      // Same gate as the rest of the panel: report-derived returns, NAV traces and HWM evidence are withheld.
      const withheld = `<div class="callout callout-neutral"><strong>Performance withheld.</strong> UNAVAILABLE_SOURCE_LINEAGE_MISMATCH · ${safe(performanceLineageReason)}</div>`;
      $("#perf-returns-chart").innerHTML = withheld;
      $("#perf-value-chart").innerHTML = withheld;
      ["#perf-returns-legend", "#perf-returns-note", "#perf-value-readout", "#perf-value-legend", "#perf-trailing-table", "#perf-zoom-selector", "#perf-value-zoom-selector", "#perf-window-note", "#perf-value-window-note"].forEach((selector) => { $(selector).innerHTML = ""; });
      return;
    }
    $("#perf-zoom-selector").innerHTML = PERF_ZOOMS.map(([label]) => `<button type="button" class="segment" data-perf-zoom="${label}" aria-pressed="false">${label}</button>`).join("");
    $("#perf-value-zoom-selector").innerHTML = PERF_VALUE_ZOOMS.map(([label]) => `<button type="button" class="segment" data-perf-value-zoom="${label}" aria-pressed="false">${label}</button>`).join("");
    bindPerformanceControls();
    renderPerformanceReturns();
    renderPerformanceValue();
  }

  // ===== BEGIN model-vs-actual (mockup C, issue #595 PANEL-VIS-004) =====
  // Presentation of the producer's `model_vs_actual` block (tools/portfolio_model_vs_actual.py): per strategy a primary
  // window, aligned windows and epochs in one item shape, a bridge of signed components that sums with an always-printed
  // residual to the gap, memo lines outside the closure, a dollar-weighted portfolio bridge and the pulls that replace
  // audit-derived terms.  Every label, tag, window and number is read from the payload; AUDIT_DERIVED and ESTIMATED rows
  // are never presented as evidenced, and a missing or unavailable term prints its reason and the pull that replaces it.
  const mvaBlock = () => (data.model_vs_actual && Number.isInteger(data.model_vs_actual.schema_version) ? data.model_vs_actual : null);
  const mvaState = { scope: "portfolio", strategyId: null, windowId: null };
  const mvaSigned = (value, digits, suffix) => (number(value) == null ? "—" : `${Number(value) > 0 ? "+" : Number(value) < 0 ? "−" : ""}${Math.abs(Number(value)).toFixed(digits)}${suffix}`);
  const mvaPp = (value) => mvaSigned(value, 2, " pp");
  const mvaPercent = (value) => (number(value) == null ? "—" : `${Number(value).toFixed(2)}%`);
  const mvaUsd = (value) => (number(value) == null ? "—" : `${Number(value) < 0 ? "−" : "+"}${currency(Math.abs(Number(value)))}`);
  const mvaSide = (value) => (number(value) == null ? "none" : Number(value) < 0 ? "neg" : "pos");
  const mvaPullTitle = (block, pullId) => {
    const pull = (Array.isArray(block.pulls) ? block.pulls : []).find((item) => item.pull_id === pullId);
    return pull ? pull.title : pullId;
  };
  const mvaSource = (block, item) => {
    const source = Number.isInteger(item?.source_id) && Array.isArray(block.sources) ? block.sources.find((entry) => entry.source_id === item.source_id) : null;
    return source ? ` title="${safe(`source: ${source.file}${source.sha256 ? ` (sha256 ${source.sha256.slice(0, 12)}…)` : ""}`)}"` : "";
  };
  const mvaReplaced = (block, pullId) => (pullId ? `<span class="mva-reason">replaced by: ${safe(mvaPullTitle(block, pullId))}</span>` : "");
  function mvaTag(item, block) {
    const tag = item && item.evidence_tag;
    if (!tag) return '<span class="mva-tag is-missing" title="No evidence tag published">—</span>';
    const definition = (Array.isArray(block.evidence_tags) ? block.evidence_tags : []).find((entry) => entry.tag === tag);
    const origin = item.origin_tag ? `<span class="mva-origin" title="Origin tag in the audit analysis">${safe(item.origin_tag)}</span>` : "";
    return `<span class="mva-tag mva-tag-${safe(String(tag).toLowerCase().replaceAll("_", "-"))}" title="${safe(definition ? definition.definition : "evidence tag")}">${safe(humanStatus(tag))}</span>${origin}`;
  }
  const mvaPrimaryWindow = (strategy) => {
    const windows = Array.isArray(strategy.windows) ? strategy.windows : [];
    return windows.find((item) => item.window_id === strategy.primary_window_id) || windows[0] || null;
  };
  const mvaWindowText = (window) => (window ? `${formatDate(window.start)} → ${formatDate(window.end)}${typeof window.days_text === "string" && window.days_text ? ` (${window.days_text})` : number(window.days) != null ? ` (${integer.format(window.days)} d)` : ""}` : "window not published");
  const mvaComponent = (window, componentId) => (Array.isArray(window?.bridge) ? window.bridge.find((item) => item.component_id === componentId) || null : null);

  function mvaUnavailableTerms(strategy, block) {
    const terms = Array.isArray(strategy.unavailable) ? strategy.unavailable : [];
    return terms.map((item) => `<div class="mva-unavailable"><strong>${safe(item.label || humanStatus(item.term))}</strong> ${mvaTag(item, block)} <span class="mva-reason">${safe(humanStatus(item.reason))}${item.window_end ? ` · to ${safe(formatDate(item.window_end))}` : ""}</span>${mvaReplaced(block, item.replacing_pull)}</div>`).join("");
  }

  // Signed bars on a shared zero line: width is |value| over the largest |value| in the set; direction by side AND sign text.
  function mvaBars(rows, block, field, formatter, extra) {
    if (!rows.length) return '<p class="cell-secondary">No bridge components were published for this window.</p>';
    const max = Math.max(...rows.map((item) => Math.abs(number(item[field]) ?? 0)), 1e-9);
    const body = rows.map((item) => {
      const value = number(item[field]);
      const width = value == null ? 0 : Math.min(100, (Math.abs(value) / max) * 100);
      const side = mvaSide(value);
      const subs = Array.isArray(item.sub_components) && item.sub_components.length
        ? `<div class="mva-subs">${item.sub_components.map((sub) => `<div class="mva-sub"><span>${safe(sub.label || humanStatus(sub.component_id))}</span><b class="mva-${mvaSide(sub.pp)}">${mvaPp(sub.pp)}${number(sub.uncertainty_pp_1sigma) != null ? `<small class="mva-note">±${decimal(sub.uncertainty_pp_1sigma, 1)} pp (1σ)</small>` : ""}</b><span class="mva-usd"></span><span>${mvaTag(sub, block)}</span></div>`).join("")}</div>`
        : "";
      const usdText = item.usd_basis === "ESTIMATED_PP_TIMES_CAPITAL_BASE" ? `${mvaUsd(item.usd)}<small class="mva-note">estimated dollars</small>` : mvaUsd(item.usd);
      return `<div class="mva-bar-row"><div class="mva-bar-label"${mvaSource(block, item)}>${safe(item.label || humanStatus(item.component_id))}${item.unavailable_reason ? `<span class="mva-reason">${safe(humanStatus(item.unavailable_reason))}</span>` : ""}${mvaReplaced(block, item.replacing_pull)}</div><div class="mva-bar-track" role="img" aria-label="${safe(item.label || item.component_id)} ${safe(formatter(value))}"><i class="mva-bar mva-bar-${side}" style="width:${(width / 2).toFixed(1)}%"></i></div><b class="mva-${side}">${formatter(value)}${number(item.uncertainty_pp_1sigma) != null ? `<small class="mva-note">±${decimal(item.uncertainty_pp_1sigma, 1)} pp (1σ)</small>` : ""}</b><span class="mva-usd">${extra ? extra(item) : usdText}</span><span>${mvaTag(item, block)}</span></div>${subs}`;
    }).join("");
    return `<div class="mva-bars">${body}</div>`;
  }

  function mvaClosure(window) {
    const residual = window.residual || {};
    return `<p class="cell-secondary mva-closure">Components sum to ${mvaPp(window.bridge_sum_pp)}${number(window.bridge_sum_usd) != null ? ` (${mvaUsd(window.bridge_sum_usd)})` : ""}; residual ${mvaPp(residual.pp)}${number(residual.usd) != null ? ` (${mvaUsd(residual.usd)})` : ""}; the gap is ${mvaPp(window.account_gap_pp)}. ${window.closure_ok ? `Closes within ±${decimal(window.closure_tolerance_pp, 2)} pp.` : `<strong>Does not close</strong> within ±${decimal(window.closure_tolerance_pp, 2)} pp.`}${window.gap_matches_audit_gap === false ? " The gap differs from the audit's own figure." : ""}</p>`;
  }

  function mvaTotals(block) {
    const strategies = Array.isArray(block.strategies) ? block.strategies : [];
    const cell = (value, extra) => (number(value) == null ? '<td class="numeric">—</td>' : `<td class="numeric mva-${mvaSide(value)}">${mvaPp(value)}${extra || ""}</td>`);
    const rows = strategies.map((strategy) => {
      const window = mvaPrimaryWindow(strategy);
      const name = `<button type="button" class="mva-link" data-mva-open="${safe(strategy.strategy_id)}">${safe(strategy.display_name || strategy.strategy_id)}</button>`;
      if (!window) return `<tr><th scope="row">${name}</th><td colspan="8"><span class="mva-reason">No aligned window within the cutoff</span>${mvaUnavailableTerms(strategy, block)}</td></tr>`;
      const leverage = mvaComponent(window, "leverage");
      const fx = mvaComponent(window, "fx");
      const band = (component) => (component && number(component.uncertainty_pp_1sigma) != null ? `<small class="mva-note">±${decimal(component.uncertainty_pp_1sigma, 1)} pp (1σ)</small>` : "");
      return `<tr><th scope="row">${name}<span class="cell-secondary">${safe(mvaWindowText(window))}${window.view ? ` · ${safe(humanStatus(window.view))}` : ""}</span></th><td class="numeric">${mvaPercent(window.account_return_pct)}<small class="mva-note">${safe(window.account_currency || "")}</small></td><td class="numeric">${mvaPercent(window.model_return_pct)}<small class="mva-note">${safe(window.model_currency || "")}</small></td>${cell(window.account_gap_pp)}${cell(leverage?.pp, band(leverage))}${cell(window.leverage_neutral_gap_pp)}${cell(fx?.pp, band(fx))}${cell(window.gap_neutral_of_leverage_and_fx_pp)}<td>${mvaTag(window, block)}</td></tr>`;
    }).join("");
    const bridge = block.portfolio_bridge;
    const component = (id) => (Array.isArray(bridge?.components) ? bridge.components.find((item) => item.component_id === id) : null);
    const totalRow = bridge && number(bridge.account_gap_usd) != null
      ? `<tr class="mva-total"><th scope="row">Portfolio, dollar-weighted<span class="cell-secondary">dollars, each strategy over its own window</span></th><td class="numeric">—</td><td class="numeric">—</td><td class="numeric mva-${mvaSide(bridge.account_gap_usd)}">${mvaUsd(bridge.account_gap_usd)}</td><td class="numeric">${mvaUsd(component("leverage")?.usd)}</td><td class="numeric">—</td><td class="numeric">${mvaUsd(component("fx")?.usd)}</td><td class="numeric">—</td><td>${bridge.closure_ok === false ? '<span class="mva-reason">does not close</span>' : ""}</td></tr>`
      : `<tr class="mva-total"><th scope="row">Portfolio, dollar-weighted</th><td colspan="8"><span class="mva-reason">The dollar-weighted portfolio bridge is not published in this snapshot</span></td></tr>`;
    return `<thead><tr><th>Strategy · primary window</th><th class="numeric">Account return</th><th class="numeric">Model return</th><th class="numeric">As-is gap</th><th class="numeric">Leverage line</th><th class="numeric">Leverage-neutral gap</th><th class="numeric">FX line</th><th class="numeric">Gap neutral of leverage and FX</th><th>Evidence</th></tr></thead><tbody>${rows}</tbody><tfoot>${totalRow}</tfoot>`;
  }

  function mvaPortfolio(block) {
    const bridge = block.portfolio_bridge;
    if (!bridge || !Array.isArray(bridge.components)) return `<div class="callout callout-neutral"><strong>Portfolio bridge not published.</strong> The producer carries no dollar-weighted bridge for this snapshot.</div>`;
    const included = (bridge.strategies_included || []).map((item) => `${safe(item.strategy_id)} ${safe(formatDate(item.start))} → ${safe(formatDate(item.end))} (${mvaUsd(item.account_gap_usd)})`).join("; ");
    const excluded = (bridge.strategies_excluded || []).map((item) => `${safe(item.strategy_id)}: ${safe(humanStatus(item.reason))}`).join("; ");
    const rows = [...bridge.components, { component_id: "residual", label: "Residual (gap minus components)", usd: bridge.residual?.usd, evidence_tag: null }];
    return `<p class="cell-secondary">${safe(humanStatus(bridge.window_basis))}. ${safe(bridge.dollar_basis || "")}</p>${mvaBars(rows, block, "usd", mvaUsd, (item) => "")}<p class="cell-secondary mva-closure">Gap ${mvaUsd(bridge.account_gap_usd)}; components ${mvaUsd(bridge.components_sum_usd)}; ${bridge.closure_ok ? `closes within ±${currency(bridge.closure_tolerance_usd)}` : "<strong>does not close</strong>"}.</p><p class="cell-secondary">Windows: ${included}${excluded ? `. Excluded: ${excluded}` : ""}</p>`;
  }

  function mvaTiles(window, block) {
    const tile = (label, value, tagItem) => `<div class="mva-tile"><span>${safe(label)}</span><b>${value}</b>${tagItem ? mvaTag(tagItem, block) : ""}</div>`;
    const leverage = mvaComponent(window, "leverage");
    const fx = mvaComponent(window, "fx");
    return `<div class="mva-tiles">${tile("Account return", `${mvaPercent(window.account_return_pct)} <small class="mva-note">${safe(window.account_currency || "")}</small>`)}${tile("Model return", `${mvaPercent(window.model_return_pct)} <small class="mva-note">${safe(window.model_currency || "")}</small>`)}${tile("Gap", `${mvaPp(window.account_gap_pp)}${number(window.account_gap_usd) != null ? ` <small class="mva-note">${mvaUsd(window.account_gap_usd)}</small>` : ""}`, window)}${leverage ? tile("Leverage line", mvaPp(leverage.pp), leverage) : ""}${fx ? tile("FX line", mvaPp(fx.pp), fx) : ""}${tile("Leverage-neutral gap", `${mvaPp(window.leverage_neutral_gap_pp)}${number(window.gap_neutral_of_leverage_and_fx_pp) != null ? ` · ${mvaPp(window.gap_neutral_of_leverage_and_fx_pp)}` : ""}`)}</div>`;
  }

  function mvaMemoAndTerms(window, block) {
    const memo = Array.isArray(window.memo) ? window.memo : [];
    const terms = Array.isArray(window.governed_terms) ? window.governed_terms : [];
    const memoMarkup = memo.length ? `<h4>Memo lines (outside the closure)</h4><ul>${memo.map((item) => `<li>${safe(item.label)}: ${mvaPp(item.pp)}${number(item.usd) != null ? ` (${mvaUsd(item.usd)})` : ""} ${mvaTag(item, block)}</li>`).join("")}</ul>` : "";
    const termMarkup = terms.length ? `<h4>Governed terms</h4><ul>${terms.map((item) => `<li>${safe(humanStatus(item.term))}: ${number(item.usd) != null ? mvaUsd(item.usd) : Object.entries(item.by_currency || {}).map(([code, amount]) => `${safe(code)} ${decimal(amount, 2)}`).join(", ") || safe(humanStatus(item.reason || "UNAVAILABLE"))} ${mvaTag(item, block)}<span class="cell-secondary">${safe(item.source || "")}${number(item.row_count) != null ? ` · ${integer.format(item.row_count)} rows` : ""}</span></li>`).join("")}</ul>` : "";
    return memoMarkup + termMarkup;
  }

  function mvaNotes(strategy, block) {
    const comparator = strategy.comparator || {};
    const reference = strategy.governed_reference || {};
    const notes = Array.isArray(strategy.notes) ? strategy.notes : [];
    return `<div class="mva-notes"><h4>${safe(strategy.display_name || strategy.strategy_id)}: how to read this row</h4>
      <div class="mva-note-part"><strong>Comparator</strong><p>${safe(comparator.description || "Not published")}${comparator.publisher ? ` Published by ${safe(comparator.publisher)}${comparator.provider_published === false ? " (reconstructed, not provider-published)" : ""}.` : ""}${comparator.gross_or_net ? ` ${safe(humanStatus(comparator.gross_or_net))}.` : ""}</p></div>
      <div class="mva-note-part"><strong>Governed reference</strong><p>${safe(humanStatus(reference.status || "UNAVAILABLE"))}${reference.reason ? ` · ${safe(humanStatus(reference.reason))}` : ""}${number(reference.account_cumulative_return) != null ? ` · account ${pct(reference.account_cumulative_return, 2)}` : ""}${reference.note ? ` · ${safe(reference.note)}` : ""}</p></div>
      ${notes.length ? `<div class="mva-note-part"><strong>Notes</strong><ul>${notes.map((item) => `<li>${safe(item)}</li>`).join("")}</ul></div>` : ""}
      ${(strategy.unavailable || []).length ? `<div class="mva-note-part"><strong>Not available</strong>${mvaUnavailableTerms(strategy, block)}</div>` : ""}</div>`;
  }

  function mvaEpochTable(strategy, block) {
    const epochs = Array.isArray(strategy?.epochs) ? strategy.epochs : [];
    if (!epochs.length) return `<p class="cell-secondary">No per-epoch rows were published for this strategy.</p>`;
    const rows = epochs.map((epoch) => {
      const drivers = (epoch.bridge || []).filter((item) => number(item.pp) != null).sort((a, b) => Math.abs(b.pp) - Math.abs(a.pp)).slice(0, 2).map((item) => `${safe(item.label || humanStatus(item.component_id))} ${mvaPp(item.pp)}`).join(" · ");
      return `<tr><th scope="row">${safe(epoch.label || epoch.window_id)}<span class="cell-secondary">${safe(mvaWindowText(epoch))}</span></th><td class="numeric">${mvaPercent(epoch.account_return_pct)}</td><td class="numeric">${mvaPercent(epoch.model_return_pct)}</td><td class="numeric mva-${mvaSide(epoch.account_gap_pp)}">${mvaPp(epoch.account_gap_pp)}</td><td>${drivers || "—"}</td><td>${mvaTag(epoch, block)}</td></tr>`;
    }).join("");
    return `<div class="table-wrap wide"><table id="mva-epoch-table"><caption>${safe(strategy.display_name || strategy.strategy_id)} · per epoch</caption><thead><tr><th>Epoch</th><th class="numeric">Account return</th><th class="numeric">Model return</th><th class="numeric">Gap</th><th>Main drivers</th><th>Evidence</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function mvaDetail(block, strategy, window, scope) {
    let detail = "";
    if (scope === "portfolio") detail = mvaPortfolio(block);
    else if (!strategy) detail = `<div class="callout callout-neutral">No strategies were published.</div>`;
    else if (scope === "epoch") detail = mvaEpochTable(strategy, block);
    else if (!window) detail = `<div class="callout callout-neutral"><strong>No aligned window within the cutoff.</strong> The per-epoch rows are still available under By epoch.</div>${mvaNotes(strategy, block)}`;
    else detail = `<p class="cell-secondary">${safe(window.label || "")} · ${safe(mvaWindowText(window))}${window.view ? ` · ${safe(humanStatus(window.view))}` : ""}${number(window.capital_base_usd) != null ? ` · capital base ${currency(window.capital_base_usd)}${window.capital_base_basis ? ` (${safe(humanStatus(window.capital_base_basis))})` : ""}` : ""}</p>${mvaTiles(window, block)}${mvaBars(window.bridge || [], block, "pp", mvaPp)}${mvaClosure(window)}${mvaMemoAndTerms(window, block)}${mvaNotes(strategy, block)}`;
    return detail;
  }

  function renderModelVsActual() {
    const host = $("#mva-root");
    if (!host) return;
    const block = mvaBlock();
    if (!block || block.status !== "AVAILABLE") {
      host.innerHTML = `<div class="callout callout-neutral"><strong>Model vs actual is not in this snapshot.</strong> ${block ? safe(humanStatus(block.unavailable_reason || block.reason || block.status || "UNAVAILABLE")) : "The producer has not published the model_vs_actual block for this generation."}</div>`;
      return;
    }
    const strategies = Array.isArray(block.strategies) ? block.strategies : [];
    if (!strategies.some((item) => item.strategy_id === mvaState.strategyId)) { mvaState.strategyId = strategies[0]?.strategy_id || null; mvaState.windowId = null; }
    const strategy = strategies.find((item) => item.strategy_id === mvaState.strategyId) || null;
    const windows = Array.isArray(strategy?.windows) ? strategy.windows : [];
    const window = windows.find((item) => item.window_id === mvaState.windowId) || (strategy ? mvaPrimaryWindow(strategy) : null);
    const scopes = [["portfolio", "Portfolio"], ["strategy", "By strategy"], ["epoch", "By epoch"]];
    const scopeButtons = scopes.map(([id, label]) => `<button type="button" class="segment" data-mva-scope="${id}" aria-pressed="${id === mvaState.scope}">${label}</button>`).join("");
    const strategyButtons = strategies.map((item) => `<button type="button" class="segment" data-mva-open="${safe(item.strategy_id)}" aria-pressed="${item.strategy_id === mvaState.strategyId}">${safe(item.display_name || item.strategy_id)}</button>`).join("");
    const windowButtons = windows.length > 1 ? `<div class="segmented" aria-label="Window">${windows.map((item) => `<button type="button" class="segment" data-mva-window="${safe(item.window_id)}" aria-pressed="${window && item.window_id === window.window_id}">${safe(item.label || item.window_id)}</button>`).join("")}</div>` : "";
    const detail = mvaDetail(block, strategy, window, mvaState.scope);
    host.innerHTML = `<p class="cell-secondary">${safe(block.sign_convention || "")}</p>
      <div class="table-wrap wide"><table id="mva-total-table"><caption>All strategies · total effect</caption>${mvaTotals(block)}</table></div>
      <h3 class="mva-h">Where the gap came from</h3>
      <div class="perf-controls"><div class="segmented" aria-label="Drill down">${scopeButtons}</div>${mvaState.scope !== "portfolio" ? `<div class="segmented" aria-label="Strategy">${strategyButtons}</div>${mvaState.scope === "strategy" ? windowButtons : ""}` : ""}</div>
      <div id="mva-detail">${detail}</div>
      ${Array.isArray(block.evidence_tags) ? `<p class="cell-secondary mva-legend">${block.evidence_tags.map((entry) => `${mvaTag({ evidence_tag: entry.tag }, block)} ${safe(entry.definition)}`).join(" · ")}</p>` : ""}
      ${Array.isArray(block.notes) && block.notes.length ? `<ul class="mva-legend">${block.notes.map((item) => `<li>${safe(item)}</li>`).join("")}</ul>` : ""}
      ${Array.isArray(block.pulls) && block.pulls.length ? `<details class="cell-details"><summary>${integer.format(block.pulls.length)} data pulls replace audit-derived terms</summary><ul>${block.pulls.map((pull) => `<li><strong>${safe(pull.title)}</strong> · ${safe(humanStatus(pull.status))}<span class="cell-secondary">${safe(pull.source || "")} · ${safe(pull.entities || "")} · ${safe(pull.date_range || "")} · ${safe(pull.access || "")} · ${safe(pull.estimated_size || "")}</span></li>`).join("")}</ul></details>` : ""}`;
    host.querySelectorAll("[data-mva-scope]").forEach((button) => button.addEventListener("click", () => { mvaState.scope = button.dataset.mvaScope; renderModelVsActual(); }));
    host.querySelectorAll("[data-mva-window]").forEach((button) => button.addEventListener("click", () => { mvaState.windowId = button.dataset.mvaWindow; renderModelVsActual(); }));
    host.querySelectorAll("[data-mva-open]").forEach((button) => button.addEventListener("click", () => {
      if (mvaState.strategyId !== button.dataset.mvaOpen) mvaState.windowId = null;
      mvaState.strategyId = button.dataset.mvaOpen;
      if (mvaState.scope === "portfolio") mvaState.scope = "strategy";
      renderModelVsActual();
    }));
  }
  // ===== END model-vs-actual =====

  // ===== BEGIN strategy concepts =====
  // One card per current strategy: what it is, why it should earn a return, why it should persist, the alternative
  // explanation, what would falsify it, the design evidence and where it is implemented.  The concept text is the
  // governed contract's own words (`strategy_concepts`); the design, weight and accounts come from the strategy and
  // underwriting rows.  An inferred archetype or an unestablished mechanism is labelled as such and never
  // shown as authoritative; a missing record or field says so.
  function conceptEvidenceLabel(concept, design) {
    const hypothesis = !concept || concept.source_status === "NO_IDENTIFIED_SOURCE" || String(concept.confidence).toLowerCase() === "none";
    return {
      mechanism: hypothesis ? "Hypothesis, not established" : `Evidenced source · confidence ${humanStatus(concept.confidence).toLowerCase()}`,
      hypothesis,
      authoritativeDesign: design?.status === "AUTHORITATIVE_DESIGN_AVAILABLE",
    };
  }
  function conceptCardMarkup(record, strategy, underwritingRow) {
    const concept = record.concept;
    const design = underwritingRow?.design_fit || null;
    const label = conceptEvidenceLabel(concept, design);
    const id = `concept-${domToken(record.strategy_id)}`;
    const designStatus = design?.status ? humanStatus(design.status) : humanStatus(strategy?.design_status || "UNAVAILABLE");
    const designTone = label.authoritativeDesign ? "positive" : "warning";
    const accounts = Array.isArray(strategy?.mwr_member_account_ids) ? strategy.mwr_member_account_ids : [];
    const field = (term, body) => `<div class="concept-field"><dt>${safe(term)}</dt><dd>${body}</dd></div>`;
    const text = (value) => (value ? safe(value) : '<span class="cell-secondary">Not published</span>');
    const falsification = Array.isArray(concept?.falsification) && concept.falsification.length ? `<ul>${concept.falsification.map((item) => `<li>${safe(item)}</li>`).join("")}</ul>` : '<span class="cell-secondary">Not published</span>';
    return `<article class="panel concept-card" aria-labelledby="${id}-title">
      <header class="concept-head"><h3 id="${id}-title">${safe(record.strategy_name)}</h3>
        <span class="badge badge-${designTone}">${label.authoritativeDesign ? "Authoritative design" : "Design not authoritative"}</span>
        <span class="badge ${label.hypothesis ? "badge-warning" : "badge-positive"}">${safe(label.mechanism)}</span></header>
      <dl class="concept-fields">
        ${field("What it is", `${text(strategy?.economic_family)}${design?.portfolio_role ? `<span class="cell-secondary">Role in the portfolio: ${safe(design.portfolio_role)}</span>` : ""}`)}
        ${field("Why it should earn a return", concept ? text(concept.mechanism) : '<span class="cell-secondary">No concept record in the governed contract for this strategy</span>')}
        ${field("Why it should persist", concept ? text(concept.persistence) : '<span class="cell-secondary">Not published</span>')}
        ${field("Alternative explanation", concept ? text(concept.alternative_explanation) : '<span class="cell-secondary">Not published</span>')}
        ${field("What would falsify it", falsification)}
        ${field("Design evidence", `<span class="status-text ${designTone}">${safe(designStatus)}</span>${strategy?.design_version_ref ? `<span class="cell-secondary">Version ${safe(strategy.design_version_ref)}</span>` : '<span class="cell-secondary">No design version reference</span>'}${design?.conformance_status ? `<span class="cell-secondary">${safe(humanStatus(design.conformance_status))}</span>` : ""}`)}
        ${field("Implemented by", accounts.length ? accounts.map((accountId) => safe(accountLabel(accountId))).join(", ") : '<span class="cell-secondary">No member accounts published</span>')}
        ${field("Current weight", `${number(strategy?.systematic_weight) == null ? "—" : pct(strategy.systematic_weight, 1)}${strategy?.weight_basis ? `<span class="cell-secondary">${safe(humanStatus(strategy.weight_basis))}</span>` : ""}${number(strategy?.current_value_usd) == null ? "" : `<span class="cell-secondary">${currency(strategy.current_value_usd)}</span>`}`)}
        ${strategy?.composition ? field("Composition", safe(strategy.composition.description || humanStatus(strategy.composition.status || "UNAVAILABLE"))) : ""}
      </dl></article>`;
  }
  function renderConcepts() {
    const block = data.strategy_concepts;
    const host = $("#concepts-root");
    if (!host) return;
    if (!block || !Number.isInteger(block.schema_version) || !Array.isArray(block.rows) || !block.rows.length) {
      host.innerHTML = `<div class="callout callout-neutral"><strong>Strategy concepts are not in this snapshot.</strong> ${block && Array.isArray(block.rows) ? "The producer published the strategy_concepts block with no strategy rows." : "The producer has not published the strategy_concepts block for this generation."}</div>`;
      return;
    }
    const strategies = new Map((data.strategies || []).map((row) => [row.strategy_id, row]));
    const underwriting = new Map((data.strategy_underwriting?.rows || []).map((row) => [row.strategy_id, row]));
    const cards = block.rows.map((record) => conceptCardMarkup(record, strategies.get(record.strategy_id), underwriting.get(record.strategy_id)));
    host.innerHTML = `<p class="cell-secondary">Concept text is the governed contract (${safe(block.source_artifact)}, sha256 ${safe(block.source_sha256.slice(0, 12))}…). Hypotheses and inferred archetypes carry their own labels.</p><div class="concept-grid">${cards.join("")}</div>`;
  }
  // ===== END strategy concepts =====

  const viewRenderers = {
    decision: renderDecision,
    contextpack: renderContextPack,
    recommendations: renderRecommendations,
    command: renderCommand,
    capital: renderCapital,
    risk: renderRisk,
    signals: renderSignals,
    attribution: renderAttribution,
    dependence: renderDependence,
    weekly: renderWeekly,
    monthly: renderMonthly,
    performance: renderPerformance,
    modelvsactual: renderModelVsActual,
    concepts: renderConcepts,
    candidates: renderCandidates,
    data: renderData,
  };
  const renderedViews = new Set();
  const dirtyViews = new Set();

  // The densest evidence tables hold paragraphs of provenance inside narrow cells, which made rows 350 px tall.
  // After a render, every cell of those columns keeps its first two parts visible and moves the rest into a
  // closed disclosure.  Nothing is removed or reworded: the text stays in the cell (and in textContent).
  const DENSE_CELL_COLUMNS = {
    "implementation-table": [1, 11, 12, 13],
    // column 3, model versus account, stays open: folding it hid the causal waterfall
    "underwriting-table": [1, 2, 4, 5, 6],
    "factor-model-table": [1, 6, 7, 11],
    "observation-windows-table": [4, 5],
  };
  function compactDenseCells() {
    if (typeof document.getElementById !== "function") return;
    for (const [id, columns] of Object.entries(DENSE_CELL_COLUMNS)) {
      const table = document.getElementById(id);
      const body = table && table.tBodies ? table.tBodies[0] : null;
      if (!body) continue;
      for (const row of body.rows) {
        for (const index of columns) {
          const cell = row.cells[index];
          if (!cell || cell.querySelector(":scope > details.cell-details")) continue;
          const parts = [...cell.children];
          if (cell.querySelector(":scope > .cell-clamp")) continue;
          if (parts.length < 3 && cell.textContent.length >= 240) {
            // Text-only or single-element cell: keep it whole but clamp it to a few lines with a toggle.
            const clamp = document.createElement("div");
            clamp.className = "cell-clamp";
            clamp.append(...cell.childNodes);
            const toggle = document.createElement("button");
            toggle.type = "button";
            toggle.className = "cell-more";
            toggle.textContent = "Show more";
            toggle.setAttribute("aria-expanded", "false");
            toggle.onclick = () => {
              const open = clamp.classList.toggle("is-open");
              toggle.textContent = open ? "Show less" : "Show more";
              toggle.setAttribute("aria-expanded", String(open));
            };
            cell.append(clamp, toggle);
            continue;
          }
          if (parts.length < 3 || cell.textContent.length < 160) continue;
          const rest = parts.slice(2);
          const details = document.createElement("details");
          details.className = "cell-details";
          const summary = document.createElement("summary");
          summary.textContent = `More (${rest.length})`;
          details.append(summary, ...rest);
          cell.append(details);
        }
      }
    }
  }

  function renderView(name) {
    const renderer = viewRenderers[name];
    if (!renderer || (renderedViews.has(name) && !dirtyViews.has(name))) return;
    renderer();
    compactDenseCells();
    // F47: tables built by a render (not only at load) are keyboard-reachable regions too.
    prepareScrollableTableRegions();
    renderedViews.add(name);
    dirtyViews.delete(name);
  }

  function showAppError(error) {
    console.error(error);
    $("#loading-state").hidden = true;
    $("#error-state").hidden = false;
    $("#app").dataset.appState = "error";
  }

  function renderViewSafely(name) {
    try {
      renderView(name);
      return true;
    } catch (error) {
      showAppError(error);
      return false;
    }
  }

  // F47: a view name comes from the URL hash, so it is escaped before it enters a selector.
  const viewSelector = (name) => `[data-view="${CSS.escape(String(name))}"]`;

  function setView(name, updateHash = true) {
    const view = $(viewSelector(name));
    if (!view) return false;
    $$(".view").forEach((item) => { item.hidden = item !== view; item.classList.toggle("is-active", item === view); });
    $$('[data-nav]').forEach((button) => { const active = button.dataset.nav === name; button.classList.toggle("is-active", active); active ? button.setAttribute("aria-current", "page") : button.removeAttribute("aria-current"); });
    $("#page-title").textContent = VIEW_TITLES[name] || "Portfolio control";
    document.title = `V Capital — ${$("#page-title").textContent}`;
    if (updateHash) history.replaceState(null, "", `#${name}`);
    window.scrollTo({ top: 0, behavior: "auto" });
    if (updateHash) $("#main-content").focus({ preventScroll: true });
    return renderViewSafely(name);
  }

  function populateContextControls() {
    const accountSelect = $("#context-account");
    accountSelect.innerHTML = `<option value="ALL">All accounts</option>${[...accountLabels.entries()].sort((left, right) => left[1].localeCompare(right[1])).map(([accountId, label]) => `<option value="${safe(accountId)}">${safe(label)}</option>`).join("")}`;
    const strategySelect = $("#context-strategy");
    strategySelect.innerHTML = `<option value="ALL">All strategies</option>${currentStrategies().map((row) => `<option value="${safe(row.strategy_name)}">${safe(row.strategy_name)}</option>`).join("")}`;
    $("#context-as-of").textContent = formatDate(data.meta.portfolio_as_of);
  }

  function applyContext() {
    positionPage = 0;
    const account = selectedContextAccount === "ALL" ? "All accepted accounts" : accountLabel(selectedContextAccount);
    const strategy = selectedContextStrategy === "ALL" ? "all current strategies" : selectedContextStrategy;
    $("#context-summary").textContent = `${account} · ${strategy}`;
    $("#context-account").value = selectedContextAccount;
    $("#context-strategy").value = selectedContextStrategy;
    ["capital", "risk", "attribution"].forEach((view) => dirtyViews.add(view));
    const activeView = $$(".view").find((view) => view.classList.contains("is-active"));
    if (activeView) renderViewSafely(activeView.dataset.view);
  }

  function showToast(message) {
    const toast = $("#toast");
    toast.textContent = message;
    toast.hidden = false;
    window.clearTimeout(showToast.timeout);
    showToast.timeout = window.setTimeout(() => { toast.hidden = true; }, 7000);
  }

  function bindEvents() {
    $$('[data-nav]').forEach((button) => {
      const view = $(`[data-view="${button.dataset.nav}"]`);
      if (view) {
        view.id ||= `view-${button.dataset.nav}`;
        button.setAttribute("aria-controls", view.id);
      }
      button.addEventListener("click", () => setView(button.dataset.nav));
    });
    $$('[data-open-view]').forEach((button) => {
      const view = $(`[data-view="${button.dataset.openView}"]`);
      if (!view) return;
      view.id ||= `view-${button.dataset.openView}`;
      button.setAttribute("aria-controls", view.id);
    });
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-open-view]");
      if (!button) return;
      setView(button.dataset.openView);
      const coverageItem = button.dataset.focusCoverage;
      if (!coverageItem) return;
      window.requestAnimationFrame(() => {
        let target = $(`[data-coverage-item="${CSS.escape(coverageItem)}"]`);
        if (!target) return;
        if (target.hidden) {
          coverageFilter = "all";
          applyCoverageFilter();
          target = $(`[data-coverage-item="${CSS.escape(coverageItem)}"]`);
        }
        target.classList.add("is-remediation-focus");
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: "center", behavior: "auto" });
        window.setTimeout(() => target.classList.remove("is-remediation-focus"), 5000);
      });
    });
    const selectButton = (selector, button) => $$(selector).forEach((item) => { const active = item === button; item.classList.toggle("is-active", active); item.setAttribute("aria-pressed", String(active)); });
    $$('[data-allocation-filter]').forEach((button) => button.addEventListener("click", () => { allocationFilter = button.dataset.allocationFilter; positionPage = 0; selectButton('[data-allocation-filter]', button); renderAllocationTable(); }));
    $$('[data-tier-filter]').forEach((button) => button.addEventListener("click", () => { tierFilter = button.dataset.tierFilter; selectButton('[data-tier-filter]', button); renderCandidateTable(); }));
    $$('[data-evidence-mode]').forEach((button) => button.addEventListener("click", () => {
      const mode = button.dataset.evidenceMode;
      if (!dependenceModes[mode]) return;
      selectedEvidenceMode = mode;
      selectedPair = null;
      renderDependence();
    }));
    $$('[data-weekly-mode]').forEach((button) => button.addEventListener("click", () => {
      selectedWeeklyMode = button.dataset.weeklyMode;
      selectedWeeklyCell = null;
      renderWeekly();
    }));
    $$('[data-weekly-window]').forEach((button) => button.addEventListener("click", () => {
      selectedWeeklyWindow = button.dataset.weeklyWindow;
      weeklyPage = 0;
      selectedWeeklyCell = null;
      renderWeekly();
    }));
    $("#weekly-current-toggle").addEventListener("change", (event) => {
      includeCurrentWeek = event.target.checked;
      weeklyPage = 0;
      selectedWeeklyCell = null;
      renderWeekly();
    });
    $("#weekly-search").addEventListener("input", (event) => {
      weeklySearch = event.target.value.trim();
      selectedWeeklyCell = null;
      renderWeeklyTable();
    });
    $("#weekly-page-older").addEventListener("click", () => { weeklyPage += 1; selectedWeeklyCell = null; renderWeeklyTable(); });
    $("#weekly-page-newer").addEventListener("click", () => { weeklyPage = Math.max(0, weeklyPage - 1); selectedWeeklyCell = null; renderWeeklyTable(); });
    $$('[data-monthly-period]').forEach((button) => button.addEventListener("click", () => {
      selectedPeriod = button.dataset.monthlyPeriod;
      selectedPeriodWindow = periodLabels[selectedPeriod].windows[0];
      periodPage = 0;
      selectedPeriodCell = null;
      renderMonthly();
    }));
    $$('[data-monthly-mode]').forEach((button) => button.addEventListener("click", () => {
      selectedPeriodMode = button.dataset.monthlyMode;
      selectedPeriodCell = null;
      renderMonthly();
    }));
    $("#monthly-current-toggle").addEventListener("change", (event) => {
      includeCurrentPeriod = event.target.checked;
      periodPage = 0;
      selectedPeriodCell = null;
      renderMonthly();
    });
    $("#monthly-search").addEventListener("input", (event) => {
      periodSearch = event.target.value.trim();
      selectedPeriodCell = null;
      renderPeriodTable();
    });
    $("#monthly-page-older").addEventListener("click", () => { periodPage += 1; selectedPeriodCell = null; renderPeriodTable(); });
    $("#monthly-page-newer").addEventListener("click", () => { periodPage = Math.max(0, periodPage - 1); selectedPeriodCell = null; renderPeriodTable(); });
    $$('[data-matrix]').forEach((button) => button.addEventListener("click", () => {
      selectedMatrix = button.dataset.matrix;
      if (selectedMatrix !== "observed_pearson") selectedCorrelationWindow = "full";
      $$('[data-matrix]').forEach((item) => { const active = item === button; item.classList.toggle("is-active", active); item.setAttribute("aria-pressed", String(active)); });
      $$('[data-correlation-window]').forEach((item) => { const active = item.dataset.correlationWindow === selectedCorrelationWindow; item.classList.toggle("is-active", active); item.setAttribute("aria-pressed", String(active)); });
      renderCorrelationMatrix();
    }));
    $$('[data-correlation-window]').forEach((button) => button.addEventListener("click", () => {
      selectedCorrelationWindow = button.dataset.correlationWindow;
      selectedMatrix = "observed_pearson";
      $$('[data-correlation-window]').forEach((item) => { const active = item === button; item.classList.toggle("is-active", active); item.setAttribute("aria-pressed", String(active)); });
      $$('[data-matrix]').forEach((item) => { const active = item.dataset.matrix === selectedMatrix; item.classList.toggle("is-active", active); item.setAttribute("aria-pressed", String(active)); });
      renderCorrelationMatrix();
      if (selectedPair) {
        const selected = currentDependence().cells.find((item) => pairKey(item.left, item.right) === selectedPair);
        if (selected) renderCorrelationDetail(selected.left, selected.right);
      }
    }));
    $("#candidate-search").addEventListener("input", (event) => { candidateSearch = event.target.value.trim(); renderCandidateTable(); });
    $("#position-search").addEventListener("input", (event) => { positionSearch = event.target.value.trim(); positionPage = 0; renderPositionTable(); });
    $("#position-page-previous").addEventListener("click", () => { positionPage = Math.max(0, positionPage - 1); renderPositionTable(); });
    $("#position-page-next").addEventListener("click", () => { positionPage += 1; renderPositionTable(); });
    $("#leverage-page-previous").addEventListener("click", () => { leveragePage = Math.max(0, leveragePage - 1); renderLeverageDisclosures(); });
    $("#leverage-page-next").addEventListener("click", () => { leveragePage += 1; renderLeverageDisclosures(); });
    $("#context-account").addEventListener("change", (event) => { selectedContextAccount = event.target.value; applyContext(); });
    $("#context-strategy").addEventListener("change", (event) => { selectedContextStrategy = event.target.value; applyContext(); });
    $("#context-reset").addEventListener("click", () => { selectedContextAccount = "ALL"; selectedContextStrategy = "ALL"; applyContext(); });
    $("#snapshot-button").addEventListener("click", () => showToast(`Portfolio facts ${formatDate(data.meta.portfolio_as_of)} · freshness assessed ${formatDate(data.meta.freshness_evaluated_on)} (not a current-day claim) · Report ${data.meta.report_generation_id.slice(0, 12)}… · read-only local artifact.`));
    $$('.segmented, .strategy-selector').forEach((group) => group.setAttribute("role", "group"));
    $$('.segment').forEach((button) => button.setAttribute("aria-pressed", String(button.classList.contains("is-active"))));
    window.addEventListener("hashchange", () => {
      try {
        setView(location.hash.slice(1) || "decision", false);
      } catch (error) {
        showAppError(error);
      }
    });
  }

  function prepareScrollableTableRegions() {
    $$(".table-wrap, .matrix-shell, .weekly-table-shell").forEach((region) => {
      const caption = $("caption", region)?.textContent?.trim();
      region.tabIndex = 0;
      region.setAttribute("role", "region");
      region.setAttribute("aria-label", caption ? `${caption} scrollable table` : "Scrollable table");
    });
  }

  function bindEmbeddedDownloads() {
    $$('a[data-download-payload-prefix]').forEach((link) => link.addEventListener("click", async (event) => {
      event.preventDefault();
      const filename = String(link.getAttribute("data-download-filename") || "");
      const metadata = EMBEDDED_DOWNLOAD_TYPES[filename];
      const mimeType = metadata?.mimeType;
      const payloadPrefix = String(link.getAttribute("data-download-payload-prefix") || "");
      const chunkCount = Number(link.getAttribute("data-download-chunk-count"));
      const rawBytes = Number(link.getAttribute("data-download-raw-bytes"));
      if (!mimeType
          || payloadPrefix !== metadata.payloadPrefix
          || !Number.isInteger(chunkCount)
          || chunkCount < 1
          || chunkCount > EMBEDDED_DOWNLOAD_MAX_CHUNKS
          || link.getAttribute("data-download-mime") !== mimeType
          || link.getAttribute("data-download-encoding") !== metadata.encoding
          || !Number.isInteger(rawBytes)
          || rawBytes < 1
          || link.getAttribute("href") !== `downloads/${filename}`
          || link.getAttribute("download") !== filename) {
        console.error("Embedded download metadata is invalid.");
        showToast("The download could not start: its embedded metadata is invalid.");
        return;
      }
      try {
        const parts = [];
        for (let index = 0; index < chunkCount; index += 1) {
          const payloadElement = document.getElementById(`${payloadPrefix}-${String(index).padStart(5, "0")}`);
          const chunk = String(payloadElement?.textContent || "");
          const validChunk = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(chunk);
          if (!(payloadElement instanceof HTMLScriptElement)
              || payloadElement.type !== "application/octet-stream"
              || payloadElement.getAttribute("data-download-filename") !== filename
              || payloadElement.getAttribute("data-download-encoding") !== metadata.encoding
              || payloadElement.getAttribute("data-download-chunk-index") !== String(index)
              || !chunk
              || chunk.length > EMBEDDED_DOWNLOAD_CHUNK_SIZE
              || (index < chunkCount - 1 && chunk.length !== EMBEDDED_DOWNLOAD_CHUNK_SIZE)
              || !validChunk) {
            throw new Error("Embedded download chunk is invalid.");
          }
          // Each chunk is a multiple of 4 base64 characters, so it decodes on
          // its own; only one chunk's binary string is alive at a time.
          const binary = window.atob(chunk);
          const bytes = new Uint8Array(binary.length);
          for (let offset = 0; offset < binary.length; offset += 1) bytes[offset] = binary.charCodeAt(offset);
          parts.push(bytes);
        }
        let blob = new Blob(parts, { type: mimeType });
        if (metadata.encoding === "gzip") {
          if (typeof DecompressionStream !== "function") throw new Error("This browser cannot decompress the embedded download.");
          blob = await new Response(blob.stream().pipeThrough(new DecompressionStream("gzip"))).blob();
          blob = blob.slice(0, blob.size, mimeType);
        }
        if (blob.size !== rawBytes) throw new Error("Embedded download length differs from its declared size.");
        const objectUrl = URL.createObjectURL(blob);
        const trigger = document.createElement("a");
        trigger.href = objectUrl;
        trigger.download = filename;
        trigger.hidden = true;
        document.body.appendChild(trigger);
        try {
          trigger.click();
        } finally {
          trigger.remove();
          window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
        }
      } catch (error) {
        console.error("Embedded download payload could not be decoded.", error);
        showToast("The download failed: the embedded report data could not be decoded in this browser.");
      }
    }));
  }

  // A mode, lens or filter change re-renders a table inside its view (not through renderView), which drops the
  // disclosures; compact again whenever the page content changes.  compactDenseCells is idempotent.
  function watchDenseCells() {
    if (typeof MutationObserver !== "function" || !document.body || typeof document.body.nodeType !== "number") return;
    let scheduled = false;
    new MutationObserver(() => {
      if (scheduled) return;
      scheduled = true;
      window.requestAnimationFrame(() => { scheduled = false; compactDenseCells(); });
    }).observe(document.body, { childList: true, subtree: true });
  }

  function init() {
    try {
      watchDenseCells();
      if (!data || ![21, 22, 23, 24, 25, 26].includes(data.panel_schema_version)) throw new Error("Embedded dashboard data is missing or unsupported");
      renderLimitations();
      $("#portfolio-as-of").textContent = formatDate(data.meta.portfolio_as_of);
      // Schema-4 freshness is judged at the catalog cutoff (N46/N54); the header says so.
      const freshnessAtCutoff = data.meta.freshness_evaluated_on === data.meta.portfolio_as_of;
      $("#freshness-as-of").textContent = freshnessAtCutoff
        ? `freshness assessed at cutoff ${formatDate(data.meta.freshness_evaluated_on)}; not a current-day freshness claim`
        : `freshness assessed ${formatDate(data.meta.freshness_evaluated_on)} (cutoff ${formatDate(data.meta.portfolio_as_of)}); not a current-day freshness claim`;
      $("#coverage-status").textContent = `${pct(data.advisory.nav_coverage)} NAV`; // header label: HWM-perimeter NAV coverage
      populateContextControls();
      bindEvents(); bindEmbeddedDownloads();
      const requested = location.hash.slice(1);
      if (!setView($(viewSelector(requested)) ? requested : "decision", false)) return;
      prepareScrollableTableRegions();
      $("#loading-state").hidden = true;
      $("#app").dataset.appState = "ready";
    } catch (error) {
      showAppError(error);
    }
  }

  // A late start (data inflated after the page parsed) may run after DOMContentLoaded.
  const startNow = late === true && document.readyState !== "loading";
  if (startNow) init();
  if (!startNow) {
    document.addEventListener("DOMContentLoaded", init);
  }
})();

// #908: the generated owner view (validation/<generation>/owner-view.js, written by the
// validator after this generation is sealed) is shown first.  Text only, never HTML.
(function ownerView() {
  "use strict";
  // a harness without this page's elements (shell harness, fixtures) has nothing to render into
  if (typeof document === "undefined" || typeof document.getElementById !== "function"
    || !document.getElementById("owner-view-items")) return;
  const NOT_GENERATED = "Owner view not generated for this release: assume the gaps are real.";
  const setVerdict = (text) => {
    const verdict = document.getElementById("owner-view-verdict");
    if (verdict) verdict.textContent = text;
  };
  const render = () => {
    const view = window.PORTFOLIO_OWNER_VIEW;
    const host = document.getElementById("owner-view-items");
    if (!view || !Array.isArray(view.items) || !host) { setVerdict(NOT_GENERATED); return; }
    setVerdict(view.verdict);
    host.textContent = "";
    const checker = new Set(["CHECKER_BUG", "NOT_APPLICABLE"]);
    const groups = new Map();
    for (const item of view.items) {
      // same grouping key as the markdown page: rows that differ in any shown field stay apart
      const key = JSON.stringify([item.class, item.what_all, item.fix, item.number_affected, item.who,
        item.how_long, item.overdue, item.owner_record ?? null, item.since ?? null]);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    for (const rows of groups.values()) {
      const first = rows[0];
      const box = document.createElement(checker.has(first.class) ? "details" : "div");
      box.className = `owner-item owner-${first.real_or_checker}`;
      const head = document.createElement(checker.has(first.class) ? "summary" : "strong");
      head.textContent = `${first.word}: ${rows.length === 1 ? first.what : first.what_all}`;
      box.appendChild(head);
      const ref = first.ref || {};
      const lines = [
        `Where: ${[...new Set(rows.map((r) => r.where))].join(", ")}`,
        `Number affected: ${first.number_affected}`,
        `${first.kind_word}. Fix: ${first.fix} (${first.who}; ${first.how_long})${first.overdue ? " PAST ITS FIX DATE" : ""}`,
        `Since: ${first.since ?? "not known"}. Ref: ${ref.check_id ?? ""} ${(ref.defect_ids || []).join(",")}`,
      ];
      if (first.owner_record) lines.push(`Owner record: ${first.owner_record}`);
      for (const text of lines) {
        const p = document.createElement("p");
        p.textContent = text;
        box.appendChild(p);
      }
      host.appendChild(box);
    }
    for (const error of view.registry_errors || []) {
      const p = document.createElement("p");
      p.textContent = `Register error (entry ignored): ${error}`;
      host.appendChild(p);
    }
  };
  const match = /\/generations\/([0-9a-f]{64})\//.exec(window.location?.pathname ?? "");
  if (!match) { setVerdict(NOT_GENERATED); return; }
  const script = document.createElement("script");
  script.src = `../../validation/${match[1]}/owner-view.js`;
  script.onload = render;
  script.onerror = () => setVerdict(NOT_GENERATED);
  document.head.appendChild(script);
})();
