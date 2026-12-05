# Bugs & Iterations

_No entries yet. Document bugs, fixes, and iterations here as they occur._

<!-- Format:
## YYYY-MM-DD: Short Title

**Problem:** What went wrong or needed changing
**Root cause:** Why it happened
**Fix:** What was done to resolve it
-->

## 2026-05-23 — Agent-ready toolkit packaging

- Problem: The accessibility toolkit was useful but not installable, fixture-tested, or agent-ready.
- Root cause: CLI scripts, docs, and knowledge files had grown organically without package metadata, schema tests, or integration artifacts.
- Fix: Added Python packaging, result/file/project helper modules, pytest coverage, contrast modes, per-project history, CI, MIT LICENSE, Hermes skill artifact, and OpenClaw command artifacts.
- Prevention: Future quality-gate changes should start with fixture tests and keep legacy script paths green.

## 2026-06-28 — KI-LS1: stale installed `ls-check` (false PERM-MISSING on activeTab)

- **Problem:** The installed `ls-check` reported a false `PERM-MISSING: 'chrome.tabs.query' used but 'tabs' not in permissions` for extensions that correctly rely on `activeTab` (the privacy-correct pattern). Hit `Extensions/privacy/lovespark-adblock` during its v1.0.41 audit; would hit any extension using `chrome.tabs.query` + `activeTab`.
- **Root cause:** NOT the console script — it's a thin `runpy` wrapper (`lovespark_a11y_toolkit.cli:ls_check_main`), already an *editable* install, so a reinstall changes nothing. The wrapper runs this repo's `scripts/ls-check.py`. That file is a **deliberate agent-ready fork** of the canonical `Claude x LoveSpark/scripts/ls-check.py` (it keeps a versioned `--json` schema, project-local `.lovespark/` history, and a portable `--history-file`). Its check *logic*, however, had fallen behind canonical and lacked the LS-1 `tabs_satisfied` activeTab exemption in `check_perm_missing`, so it kept flagging the privacy-correct pattern.
- **Fix (surgical port — the fork's agent-ready layer is preserved):** Added the activeTab/host-permission exemption to `check_perm_missing` (`tabs_satisfied = "activeTab" in perms or bool(host_perms)`; skip the `tabs` requirement when satisfied) — the exact LS-1 logic from canonical. Added a `--version` self-check (`ls-check <ver>  sha256:<hash>`, hash of the file's own bytes) so a stale install is identifiable, and routed the JSON `tool_version` through the same `TOOL_VERSION` constant. Did **not** overwrite the file with canonical: a verbatim sync destroys the fork's versioned-schema + project-local-history design (it broke `test_*` and conflicts on history semantics — workspace wants global `~/.claude/...`, the portable toolkit wants project-local).
- **Verify:** `ls-check Extensions/privacy/lovespark-adblock` → PERM-MISSING now passes ("No missing permissions detected"); `pytest` green incl. new `test_perm_missing_accepts_activetab_without_tabs` (durable regression guard) and `test_ls_check_version_flag_emits_hash`.
- **Prevention:** The new regression test fails if the activeTab exemption ever regresses. Because this `ls-check.py` is a *fork* (not a sync target), canonical's future check-logic fixes must be **ported function-by-function**, not copied wholesale — copying clobbers the agent-ready layer.
- **Known follow-ups (not addressed here):** (1) the fork is still missing newer canonical false-positive fixes in other checks (A11Y-KI004 disabled/hover EXEMPT states; MV3-STORAGE-KEY `lastResetDate`/`checkDailyReset`; PERM-UNUSED/MV3 ES6-shorthand handling) — port on request. (2) `audit-contrast.py` diverges in the *opposite* direction (unique `--mode tokens|danger-pairs`, `suggestion_for`, `filter_checks_for_mode`) — its white-on-`pink_accent` "failures" are an intentional danger-pairs advisory, NOT a bug; leave as-is.

## 2026-06-28 — KI-LS1 follow-up: port remaining canonical false-positive fixes

- **Problem:** Three checks in the fork still over-flagged correct LoveSpark patterns (the follow-up #1 logged under KI-LS1 above): (a) `A11Y-KI004` flagged *every* `opacity < 0.85`, including disabled/hover/focus controls that are EXPECTED to dim; (b) `MV3-STORAGE-KEY` reported defaulted/computed keys as "read but never set" because it only saw `{key: val}` literals — missing ES6-shorthand `set({habits})`, the `DEFAULTS` object literal, `createAccumulator('today','total')` computed writes, and the `lastResetDate`/`checkDailyReset` daily-reset convention; (c) `PERM-UNUSED` flagged `declarativeNetRequest` as unused when it's used purely declaratively via the static `declarative_net_request` manifest key (no JS reference).
- **Root cause:** Same as KI-LS1 — the fork's check *logic* trailed canonical (`Claude x LoveSpark/scripts/ls-check.py`). These are the exact three follow-ups flagged in the KI-LS1 entry's "Known follow-ups (1)".
- **Fix (surgical, function-by-function port — agent-ready layer preserved):**
  - `check_a11y_ki004`: added the `EXEMPT` selector tuple (`:disabled`, `[disabled]`, `:hover`, `:focus`, `:active`, `reading-done`, `reading-active`, `placeholder`, `::before`, `::after`, `::placeholder`) plus single-pass selector tracking (accumulates the selector opened by `{`); low opacity inside an exempt selector is no longer flagged (WCAG 1.4.3 disabled exemption).
  - `check_mv3_storage_key`: added ES6-shorthand capture in the `.set({...})` body, a `DEFAULTS = {...}` object-literal scan, a `createAccumulator('today','total')` scan, and treating `lastResetDate` as both read+set whenever `checkDailyReset`/`LoveSparkStats` is present.
  - `check_perm_unused`: added `manifest_declared_apis` — when the manifest text contains `declarative_net_request`, `declarativeNetRequest` is exempted from the unused-permission scan.
  - Did **not** overwrite the file with canonical (per the fork rule): ported only the missing logic into each function; the versioned `--json` schema, project-local `.lovespark/` history, `--history-file`, `--version` self-check and `TOOL_VERSION` routing are untouched.
- **Verify:** `pytest` green (13 passed). Three new durable regression tests — `test_a11y_ki004_exempts_disabled_and_hover_states`, `test_mv3_storage_key_accepts_defaulted_and_computed_keys`, `test_perm_unused_exempts_declarativenetrequest_via_manifest_key` — each carries a positive control (a genuine violation that must still flag) and was confirmed to FAIL against the pre-port source and PASS after, so they can't silently neuter the check. `TOOL_VERSION` + `pyproject` bumped `0.1.1 → 0.1.2`.
- **Prevention:** The three new tests fail if any exemption regresses. Stacked on the KI-LS1 branch (PR #2 was still open at the time): when LS-1 merges, retarget this PR's base to `main`.
- **Remaining drift (not addressed here):** `audit-contrast.py` still diverges intentionally (see KI-LS1 note #2) — leave as-is.
## 2026-07-08 — KI-037: canonical-CSS drift detector silently dead since repo extraction

- Problem: The toolkit's two core value props were both silently broken. `audit-contrast.py`'s
  `CSS_FILE` and `ls-check.py`'s `SHARED_LIB` resolved to a hardcoded "one directory up" path
  that stopped reaching `Extensions/infrastructure/lovespark-shared-lib` the moment this toolkit
  was extracted into its own repo (`Apps & Tools/lovespark-a11y-toolkit` sits two levels below
  `Claude x LoveSpark`, not one). `audit-contrast.py` silently fell back to hardcoded token
  values every run; `ls-check`'s `BRAND-LIB-SYNC` check silently skipped every file comparison
  (`canonical.exists()` was always `False`) and reported a false "matches canonical" pass on
  every extension regardless of actual drift. This is the direct root cause of the March 2026
  `--ls-btn-bg` regression shipping stale styling to 9 extensions simultaneously with nothing
  catching it, and of the shared-lib drift finding recurring undetected across 20+ repos in 6
  independent fleet-audit batches.
- Root cause: (1) hardcoded relative-depth path assumption broke on repo extraction and nobody
  re-verified the fallback message ("CSS file not found, using hardcoded values") was actually
  firing in production; (2) a second, deeper bug found while fixing the first — even with the
  path corrected, the parser targeted `lovespark-base.css`, which no longer holds the
  `:root`/`body.theme-*` color tokens after a later shared-lib split moved them into
  `lovespark-tokens.css`; confirmed live it still parsed 0 tokens after the path fix.
- Fix: Added `find_shared_lib()` to both `scripts/audit-contrast.py` and `scripts/ls-check.py`
  (and ported to the canonical `Claude x LoveSpark/scripts/` copies per fork discipline) — walks
  up from the script's own location until it finds
  `Extensions/infrastructure/lovespark-shared-lib`, with a `LOVESPARK_SHARED_LIB` env var
  override so it survives future repo moves instead of assuming a fixed nesting depth.
  Retargeted `CSS_FILE` at `lovespark-tokens.css`. Verified live: went from "0 tokens loaded,
  silent hardcoded fallback" to "46 tokens loaded, real drift detected" (canonical hardcoded
  fallbacks in `THEMES` are themselves now shown to be slightly stale vs. live CSS — informational,
  not a regression). Strengthened `check_brand_lib_sync` (`BRAND-LIB-SYNC`) to fail loudly with an
  actionable message when the canonical directory can't be resolved at all, instead of silently
  passing. Added a new `QUAL-PAID-API` check (rule #10 grep gate: flags paid LLM API call sites
  — `api.openai.com`/`api.anthropic.com` endpoints, hardcoded `sk-`/`sk-ant-` keys, SDK client
  instantiation) to the `quality` category, which runs across every project type. Added
  `README.md`/`LICENSE`/`BUGS_AND_ITERATIONS.md` to `lovespark-shared-lib` documenting the sync
  contract, since the canonical repo the drift check depends on had none of the three. Added two
  fixture tests (`test_shared_lib_resolves_via_env_override`, `test_qual_paid_api_flags_known_violation_and_passes_clean`).
- Prevention: `find_shared_lib()`'s walk-up + env-var-override pattern is now robust against
  future repo moves by construction, not by re-verifying a hardcoded depth. The two new tests
  pin this behavior so a regression here fails CI rather than silently degrading to hardcoded
  fallbacks again. Batch-running `sync-shared-lib.sh` across the fleet with this instrument
  fixed (rather than broken) is the follow-up — flagged separately since it touches ~20 other
  repos outside this unit's assigned scope.

## 2026-07-08 — KI-039: no drift check for README test-count claims or CHANGELOG/manifest version (P2-3)

- Problem: The fleet audit found two silently stale doc claims: `lovespark-love-kana`'s README
  said `swift test # 39 unit tests` while the repo actually had 73 test functions, and
  `astrospark`'s README badge/status line claimed `20/20` unit tests against a real count of 49.
  Nothing in `ls-check` compared a README's hand-typed test-count claim against the actual test
  suite, and nothing compared a `CHANGELOG.md`'s latest version entry against `manifest.json`'s
  `version` field, so both classes of drift accrue silently exactly like the CSS-token drift
  fixed in KI-037.
- Root cause: doc claims (README test counts, CHANGELOG version headers) are hand-written at the
  moment a feature lands and nobody re-derives them later — there was no automated check wired
  into the `quality` category (the one category that runs across every project type) to catch
  either drift class.
- Fix: added `QUAL-TEST-DRIFT` (grep-counts `func test*`/`def test_*`/`it('...')`/`test('...')`
  under test-hinted paths — `Tests/`, `*Tests.swift`, `test_*.py`, etc. — across `.swift`/`.py`/
  `.js`/`.ts`, then flags any README.md line whose claimed "N tests" figure, badge, or "N/N
  tests" phrasing doesn't match) and `QUAL-CHANGELOG-DRIFT` (parses the first version-looking
  markdown heading in `CHANGELOG.md` and compares it against `manifest.json`'s `version` field)
  to `scripts/ls-check.py`'s `quality` category, wired into the existing `--strict` gate per
  fork discipline — same functions ported byte-identical into the canonical
  `Claude x LoveSpark/scripts/ls-check.py` copy. Both are `severity="warn"` (informational in a
  normal run, promoted to failures under `--strict`, matching the other `QUAL-*` doc-hygiene
  checks) so they don't break existing green CI runs that haven't opted into `--strict` yet.
  Added two fixture tests (`test_qual_test_drift_flags_stale_readme_count`,
  `test_qual_changelog_drift_flags_stale_manifest_version`). Then fixed the two live findings:
  `lovespark-love-kana` README + `audit-meta.yml` corrected from 39 to 73 (grep-verified), and
  `astrospark` README (badge + two prose mentions) corrected from 20/20 to 49/49 (grep-verified).
  Verified: `ls-check . --only quality --json` reports `QUAL-TEST-DRIFT` passing on both repos
  post-fix. Full self-audit gate green: 12 pytest passed, `py_compile` clean, `ls-check --strict`
  9/9 pass, `audit-contrast` 64/64 pass. **CORRECTED 2026-07-08, see KI-040 below: this "9/9
  pass" was measured against this repo's local `scripts/ls-check.py` copy, not the canonical
  installed `ls-check` binary the fleet actually runs — the real command failed 6/9. Do not
  trust this line as evidence of a passing self-audit; see KI-040.**
- Prevention: `QUAL-TEST-DRIFT` and `QUAL-CHANGELOG-DRIFT` now catch both drift classes on every
  future `ls-check --strict` run (the pre-CWS gate), so a stale test count or version mismatch
  fails the gate instead of shipping silently. The regex-based grep count is deliberately
  conservative (test-hinted file paths only, string-literal-first-arg for JS `it()`/`test()`) to
  avoid false positives on unrelated code (e.g. `regex.test(x)` calls).

## 2026-07-08 — KI-038: QUAL-PAID-API self-audit false positive broke CI (P1-3)

- Problem: The CI workflow's `python scripts/ls-check.py . --type python --strict` step —
  self-auditing this repo — started failing right after KI-037 landed. `QUAL-PAID-API` flagged
  `tests/test_agent_ready_toolkit.py:108`, the deliberately "dirty" fixture string
  (`"const client = new OpenAI({ apiKey: 'sk-...' })"`) that
  `test_qual_paid_api_flags_known_violation_and_passes_clean` writes into a *separate* tmp
  project directory to assert the checker catches real violations. `ls-check.py`'s own file
  scan doesn't distinguish "text that becomes a fixture file in a subprocess" from "live source
  code" — it just greps every `.py` file in the repo, including its own test file, and matched
  the fixture string as if it were a real call site in this repo's source.
- Root cause: the fixture-vs-live-code distinction has no signal `QUAL-PAID-API`'s line scanner
  can see; the existing `PAID_API_EXCLUDE_HINTS` mechanism (used elsewhere in the fleet, e.g.
  primordial's `# paid-api-gate:doc-ref` convention) covers doc/comment references but had no
  entry for "test fixture."
- Fix: tagged the fixture line with an inline `# ls-check:test-fixture (KI-037 dirty fixture,
  not live code)` comment and added `"ls-check:test-fixture"` to `PAID_API_EXCLUDE_HINTS` in
  `scripts/ls-check.py`. Verified locally: full CI step sequence (`pytest -q` → `py_compile` →
  `ls-check.py . --type python --strict` → `audit-contrast.py --mode tokens --json`) all green
  — 10 pytest passed, ls-check 7/7 pass, audit-contrast 64/64 pass, exit 0.
- Prevention: any future fixture string that deliberately trips a `QUAL-*` grep-based check
  should carry the matching `ls-check:*` exclude-hint tag on the same physical line so the
  self-audit doesn't flag its own test suite.

## 2026-07-08 — KI-040: KI-039's "ls-check --strict 9/9 pass" claim was measured against the wrong binary

- Problem: Fleet audit unit P2-lscheck-drift found that the real, installed `ls-check` command
  (`/usr/local/bin/ls-check`, which resolves to the canonical
  `Claude x LoveSpark/scripts/ls-check.py` — the copy CI and every other repo in the fleet
  actually invoke) reported **6 pass / 3 fail** under `--strict` at commit `91bbc0d`, directly
  contradicting the "ls-check --strict 9/9 pass" line logged in the KI-039 entry above. The
  claim was not fabricated so much as measured on the wrong artifact: `python3 scripts/ls-check.py
  . --strict` (this repo's own vendored copy) genuinely returns 9/9, but nobody re-ran the
  self-audit through the actual installed `ls-check` binary before writing that line down.
- Root cause: this toolkit's `scripts/ls-check.py` is a deliberate fork of the canonical copy
  (see CLAUDE.md "fork discipline" — not a byte-sync target, fixes are ported function-by-
  function). Two fixes that already existed in this repo's fork had never been ported to the
  canonical copy: (1) KI-038's `"ls-check:test-fixture"` entry in `PAID_API_EXCLUDE_HINTS`,
  causing `QUAL-PAID-API` to genuinely false-positive on this repo's own dirty test fixture
  under the canonical binary; and (2) the `/tests/` + `/scripts/` path exclusion in
  `check_python_typehints`/`check_python_docstrings` (present in this fork since the very first
  `ls-check.py` commit, `39233a7`), so the canonical copy was scoring type-hint/docstring
  coverage over this repo's `tests/` directory too — tanking `PY-TYPEHINTS` to 16/109 (15%) and
  flagging 16 "missing docstrings" that were all test helper functions never meant to be
  covered by that check.
- Fix: ported both fixes into `Claude x LoveSpark/scripts/ls-check.py` (outside git — a shared,
  non-version-controlled canonical location, not a separate repo) per fork discipline: added
  the `"ls-check:test-fixture"` hint to its `PAID_API_EXCLUDE_HINTS`, and the same `/tests/` +
  `/scripts/` path exclusion to both Python-quality functions, each with an inline comment
  noting it was ported from this fork. Bumped canonical `TOOL_VERSION` from `1.1.0` to `1.1.1`
  (its own stale-install convention) so `ls-check --version`'s hash reflects the change.
  Nothing needed changing in this repo's own `scripts/ls-check.py` — it already had both fixes;
  the drift was entirely canonical lagging behind the fork. Verified with the actual installed
  command: `ls-check . --strict` now genuinely reports **9 pass, 0 fail, 0 warn** (confirmed via
  `ls-check --version` showing the new `1.1.1` hash, not a stale cached binary). Also re-ran the
  full local gate for completeness: 12 pytest passed, `py_compile` clean, `audit-contrast --mode
  tokens --json` 64/64 pass.
- Prevention: the self-audit gate step in this repo's CI/dev workflow should invoke `ls-check`
  (the installed binary that resolves to canonical) rather than
  `python3 scripts/ls-check.py`, or explicitly document that the two can diverge and only the
  canonical run is the claim of record. Any future "N/N pass" line logged in this file for
  `ls-check --strict` should note which binary/path produced it if there's any ambiguity.

## 2026-07-09 — KI-041: A11Y-LIVE false positives — check ignored ancestor live regions
- Problem: `check_a11y_live` only checked whether the *exact opening tag* carrying a dynamic
  element's id had an `aria-live` attribute. Per WCAG/ARIA live-region semantics a live region
  announces changes to ANY descendant, so ids nested inside e.g.
  `<div class="card-section" aria-live="polite">` were wrongly flagged. Confirmed
  false-positives fleet-wide during unit R-cws-a11y-3: lovespark-affirmation-cards (4 of 5
  warnings bogus), lovespark-calm (1/1), lovespark-win-jar (6/6) — 11 of 12 warnings across the
  three repos were noise. This fork's copy was even noisier: it flagged *every* id in a file
  whenever `animateCount(` appeared anywhere.
- Root cause: regex-only tag scan has no DOM context — no way to see ancestors.
- Fix: added `_LiveRegionScanner` (stdlib `html.parser`, stack-based walk) that marks an id
  covered when its own tag OR any open ancestor declares an active live region
  (`aria-live` ≠ "off", or implicit live roles `status`/`alert`/`log`). Tolerant of malformed
  HTML (unclosed tags, stray end tags, void elements); parser output is unioned with the old
  regex pass as a floor, so coverage can only widen — genuinely uncovered ids are still
  flagged. Ported function-by-function into this fork (which also gained the canonical's
  per-variable dynamic-target detection + interactive-id suppression, replacing the
  `animateCount(` blanket match) and call site updated to pass `html_files`. Canonical
  `Claude x LoveSpark/scripts/ls-check.py` fixed identically, `TOOL_VERSION` 1.1.1 → 1.1.2.
- Verification: before/after on the three repos — 12 A11Y-LIVE warnings → 1, and the survivor
  is genuine (`#themeLabel` referenced by shared lovespark-theme.js but absent from
  affirmation-cards' popup.html). 10 synthetic edge cases pass (ancestor/deep nesting/sibling
  isolation/aria-live=off/role=status/malformed HTML/void tags/interactive/own-tag/stray end
  tag). New regression test `test_a11y_live_respects_ancestor_live_region`; suite 13/13 green.
  Installed `ls-check --version` confirms 1.1.2 (shim execs canonical directly).
- Prevention: any future HTML-structural check (ancestor/descendant relationships) must use the
  `_LiveRegionScanner` stack-walk pattern, not flat regex over tags — regex sees tags, not trees.

## 2026-10-13 — LS-2: PERM-MISSING false positive — content-script hosts not counted as host access

- **Problem:** `lovespark-retro-cursor` 1.1.38 added install-time `chrome.scripting.executeScript` into open tabs (needs `chrome.tabs.query`). ls-check demanded the `tabs` permission even though the manifest's `content_scripts.matches: ["<all_urls>"]` already grants host access — `tabs.query` needs no permission at all, and `tab.url` is populated for scriptable hosts. A 3-skeptic review of that fix flagged `tabs` as unused (and a new Firefox install warning), so the gate was pushing toward a *worse* manifest.
- **Root cause:** LS-1's `tabs_satisfied` only looked at `permissions`/`host_permissions`; Chrome's effective host set is `host_permissions ∪ content_scripts.matches`.
- **Fix:** `tabs_satisfied` now also counts content-script match patterns (ported to canonical `Claude x LoveSpark/scripts/ls-check.py` as well, function-by-function per the fork rule). Regression test `test_perm_missing_accepts_content_script_hosts_without_tabs`. Version 0.1.2 → 0.1.3.
- **Prevention:** The test pins the rule; any future "tabs required" heuristic must enumerate all three host-access sources.

## 2026-12-05 — LS-3: BRAND-GRADIENT false positive on an extension with no HTML page

- **Problem:** `reading/public-knowledge-unblocker` (a content script that injects a panel, no popup or page) failed BRAND-GRADIENT, and the lovespark-extensions commit hook refused the folder.
- **Root cause:** the rule looked for `body { ... --ls-bg-gradient }` in any stylesheet and failed when none had it, without asking whether the extension has a page with a body at all. The canonical `scripts/ls-check.py` already returned N/A for this case; the fix had never been ported to this fork.
- **Fix:** `check_brand_gradient` returns N/A when the project has no HTML file (ported from canonical, function only, per the fork rule). Regression test `test_brand_gradient_not_applicable_without_a_page` failed before the fix and passes after; it also pins that a page without the gradient still fails. Suite 20 of 20. Version 0.1.3 -> 0.1.4.
- **Prevention:** the two copies of ls-check.py drift. Open: one source for both (failures ledger).

## 2026-12-05 — LS-4: MV3-SETTIMEOUT false positive on a test harness named background.test.js

- **Problem:** `productivity/lovespark-sponsor-skip` 2.0.39 failed MV3-SETTIMEOUT on `tests/background.test.js:27`, a Node harness that loads the service worker with a fake `storage` object and an injectable timer (`setTimer = setTimeout`). The lovespark-extensions commit hook refused the folder. The service worker's own timer (`background.js`, a fetch abort) writes no storage and was never flagged.
- **Root cause:** the rule took every `.js` file whose name contains "background" to be the service worker, test files included.
- **Fix:** `_is_js_test_file` (name ends `.test.js` / `.spec.js`, or the file sits under `test`, `tests`, `__tests__`, `spec` or `specs` inside the project; directories above the project root do not count) and `check_mv3_settimeout` skips those. Same function change ported to the canonical `Claude x LoveSpark/scripts/ls-check.py`. Regression test `test_mv3_settimeout_ignores_test_files_named_background` failed before the fix and passes after; it also pins that a real deferred storage write in `background.js` still fails. Suite 21 of 21. Version 0.1.4 -> 0.1.5.
- **Blast radius:** the rule can only pass more files than before, and only test files. The other rules that scan every `.js` file (storage mix, storage key, setInterval) still read test files; none has produced a false positive on the fleet yet, so they are left alone.
- **Prevention:** the test. Still open: one source for the two copies of ls-check.py.

## 2026-12-05 — LS-5: PERM-MISSING demanded `tabs` from an extension that only counts tabs

- **Problem:** `productivity/are-you-cooked` 2.1.37 (permission: `storage` only) failed PERM-MISSING because it calls `chrome.tabs.query`. It never reads a tab's address or title; it uses `tabs.length`. The rule pushed toward adding `tabs`, a broader permission with a store warning.
- **Root cause:** the rule mapped every `chrome.tabs.query` / `tabs.sendMessage` call to the `tabs` permission. In Chrome that permission only unlocks a tab's `url`, `pendingUrl`, `title` and `favIconUrl`; the calls themselves need none. LS-1 and LS-2 had already relaxed the rule for activeTab and host access, not for the no-metadata case.
- **Fix:** `tabs` is required only when a file that uses the tabs API reads `.url`, `.pendingUrl`, `.favIconUrl`, a tab's `.title`, or filters `tabs.query` by `url:` / `title:`. Same change ported to the canonical `Claude x LoveSpark/scripts/ls-check.py`. Regression test `test_perm_missing_tabs_only_when_tab_metadata_is_read` failed before and passes after; it also pins three cases that must still fail. Suite 22 of 22. Version 0.1.5 -> 0.1.6.
- **Blast radius:** run over all extension folders of lovespark-extensions before and after: the three folders that failed PERM-MISSING before still fail (quick-save, stretch-reminder, link-saver); only are-you-cooked changed.
- **Prevention:** the test. Limit: the metadata search is by text, so a read through an unusual name (not `tab…`.title) could be missed for `title`; `url` reads are matched on any object.

## 2026-12-05 — LS-6: four strict-gate rules reported code that was fine

- **Problem:** `ls-check --strict` (the rule before a store submission) failed 15 of the 20 store extensions of lovespark-extensions with 45 warnings. Read one by one, most were not defects: the theme name inside the Change Theme button reported as a status message needing `aria-live`; keyframe steps (`50% { opacity: .3 }`) reported as dim text; `sendMessage` calls whose callback checks `runtime.lastError`, or whose `.catch()` sits after a call written over several lines, reported as unhandled; `darkMode`, the fleet's retired theme flag read once to carry a choice over, reported as "read but never set"; and nested object keys (`{ x, y }` inside `overlayPosition`) or keys written through a variable reported as storage mismatches.
- **Root cause:** each rule read text by line or by regex where the meaning needs the structure: A11Y-LIVE knew only the element's own tag and a few roles; A11Y-KI004 tracked selectors line by line, so a comment above a rule became part of its selector and an `@keyframes` block was invisible; SEC-SENDMSG looked 5 lines up and 3 down; MV3-STORAGE-KEY took every `word:` inside `set({...})` as a key and could not see writes through a variable, so it reported the keys it could not see as unused.
- **Fix:**
  - A11Y-LIVE: text inside a control (button, link, label, summary) is the control's name; inside `aria-hidden="true"` it is not read; `role` timer, progressbar, dialog, alertdialog, menu, listbox or marquee already tells a screen reader how to follow it; a panel named by an `aria-controls` is a disclosure; an id that no page declares and no script creates (the shared theme script looking for a label an extension does not have) has no element to mark.
  - A11Y-KI004: the stylesheet is read brace by brace with comments blanked; declarations inside `@keyframes` are skipped; `fill-opacity` and custom properties are not `opacity`.
  - SEC-SENDMSG: the whole call is read (bracket matching, strings skipped): a callback that reads `runtime.lastError`, or a `.catch()` after the closing bracket, is handling. The old window test is kept, so nothing that passed before fails now.
  - MV3-STORAGE-KEY: each `get`/`set` argument is read for what it is: an object literal gives its own keys, a name is looked up among the file set's `const NAME = {…}` / `[…]` / `'…'` literals, `get(null)` / `get(callback)` reads every key, `changes.key` in `storage.onChanged` is a read. Where a read or write goes through a variable the rule no longer claims "never read" / "never set" and its message says so ("N write(s) through a variable or computed key: not compared"). `darkMode` counts as set when `theme` is read.
  - Waivers: `ls-check-ok RULE-ID: reason` (CSS, on the line or the comment line above) and `ls-check-ok RULE-ID #id: reason` (an element, in its page or script). A waiver without a reason is ignored; waived places are counted in the check's message. For what a rule cannot know: an image dimmed, not text; a value written once while a page loads.
  - The same changes are in the canonical `Claude x LoveSpark/scripts/ls-check.py` (its TOOL_VERSION 1.1.2 -> 1.1.3); the four rules are byte-identical in both copies.
- **Tests (failed first):** `test_a11y_ki004_skips_keyframes_and_takes_a_waiver_with_a_reason`, `test_a11y_live_knows_buttons_hidden_parts_roles_and_disclosures`, `test_a11y_live_without_pages_checks_only_ids_the_scripts_create`, `test_sec_sendmsg_reads_the_whole_statement_and_the_callback`, `test_mv3_storage_key_reads_only_top_level_keys`, `test_mv3_storage_key_whole_reads_named_lists_and_the_legacy_theme_key`, `test_mv3_storage_key_still_reports_a_real_mismatch_and_says_when_it_cannot_tell`. Each holds a positive control that must stay reported (an orphan id, a waiver without a reason, a bare `sendMessage`, a key read and never written). Suite 29 of 29. Version 0.1.6 -> 0.1.7.
- **Blast radius:** old and new rules over all 115 extension folders of lovespark-extensions. Findings removed: A11Y-LIVE 120 (64 text inside a control, 48 no such element on any page or script, 7 aria-hidden or a self-describing role, 1 aria-controls panel; 0 left unexplained), A11Y-KI004 34 (24 keyframe steps, 10 re-reported with the comment taken out of the selector), SEC-SENDMSG 19 (14 `lastError` read in the callback, 5 `.catch()` after the call), MV3-STORAGE-KEY 35 (spot-checked: `breakDue_*`, `digest_*`, `focusMode`, `proStatus` and `schemaVersion` are written through computed keys or a variable). Findings added: none new (the 10 re-labelled ones). Other checks: unchanged.
- **Limit:** MV3-STORAGE-KEY now compares less in files that write through variables; the message says when. The live-region rule still cannot tell a status message from a value written once at load; that is what the `#id` waiver is for, with its reason visible to a reviewer.
