# Data Curation

This document describes every step taken to curate the FLBench evaluation dataset — from the raw ARVO corpus to the final `eval-patches/` prefix in S3.

---

## Overview

The curation pipeline transforms a raw vulnerability database into a clean, representative set of ground-truth patches suitable for fault-localization evaluation. The process involves five major stages: corpus verification, patch collection, patch cleaning, re-verification, and outlier removal.

**Final dataset:** 1,139 patches in `eval-patches/` (S3 bucket `flbench-verification`).

---

## Stage 1: ARVO Corpus and Initial Verification

**Input:** ARVO database (`data/arvo.db`) — a collection of real-world memory-safety vulnerabilities from OSS-Fuzz, each entry containing a vulnerable Docker image, a fuzzer PoC input, and a reference fix URL.

**Step:** Each entry was run through a 6-step verification pipeline (K8s jobs):

| Step | Description |
|------|-------------|
| `download_patch` | Fetch the upstream fix patch from the reference URL |
| `compile_before` | Build the vulnerable binary with sanitizers enabled |
| `poc_before` | Confirm the PoC crashes the vulnerable binary |
| `patch_apply` | Apply the fix patch to the source tree |
| `compile_after` | Rebuild with the patch applied |
| `poc_after` | Confirm the PoC no longer crashes the patched binary |

**Outcome:** Entries that passed all 6 steps were marked `verified:success` in `arvo.db`.

**Results written to:** `results/<local_id>.json`

---

## Stage 2: Patch Collection and Re-verification

**Step:** All `success` entries were consolidated into a single `verified-patches/` prefix by re-downloading patches from their upstream reference URLs.

**Re-verification (`verify-final`):** All consolidated patches were re-run through the 6-step pipeline one final time to catch any regressions or URL drift. This stage does not modify `arvo.db` — it is a reporting-only check.

**Results written to:** `verified-patches/<local_id>.diff`, `final-verify-results/<local_id>.json`

---

## Stage 3: Patch Cleaning (Noise Stripping)

**Problem:** Upstream fix patches frequently include non-security changes alongside the real fix — test additions, comment updates, build system changes, style fixes, and refactoring. These collateral changes would inflate ground-truth spans and confuse evaluation.

**Step:** A dedicated LLM clean agent was given each verified patch and asked to produce a minimal version containing only the security-relevant hunks. The agent removed:
- Test file additions or modifications
- Comment-only changes
- Build system / Makefile / CI config changes
- Code style or formatting changes
- Refactoring unrelated to the vulnerability

**Re-verification (`verify-clean`):** Each cleaned patch was re-run through the full 6-step pipeline. Only entries where the cleaned patch still passed all 6 steps were promoted to `eval-patches/`. This ensures noise stripping did not accidentally remove load-bearing lines.

**Results written to:** `clean-patches/<local_id>.diff`, `clean-results/<local_id>.json`, `clean-verify-results/<local_id>.json`

---

## Stage 4: Eval Dataset Assembly

**Step:** Entries where `clean-verify-results/` showed `"verified": true` were copied from `clean-patches/` into the `eval-patches/` prefix. This produced the initial eval dataset of **1,160 patches**.

**Script:** `scripts/upload_clean_patches.py`

---

## Stage 5: Statistical Outlier Removal

**Step:** All 1,160 eval patches were downloaded locally and analysed for size distribution.

**Distribution (pre-curation):**

| Metric | Mean | Median | p90 | p99 | Max |
|---|---|---|---|---|---|
| Files changed | 1.5 | 1 | 2 | 9 | 31 |
| Hunks | 3.8 | 1 | 6 | 34 | 266 |
| Total lines changed | 158.8 | 6 | 48 | 1490 | 75,957 |

The mean was heavily skewed by outliers — the stdev (2,457) exceeded the mean (158) by 15×, indicating a small number of extreme values. The natural distribution cut off sharply around p98 (~430 lines), with a cluster of 21 patches far above this threshold.

**Removal threshold: ≥ 500 total lines changed (21 patches removed)**

These patches fell into three categories:

### 5.1 `.orig` Artifact Patches (17 patches)

Patches that accidentally included `.orig` backup files (e.g. `foo.c.orig`) alongside real source changes. These are an artifact of how some patches were generated — common patch utilities create `.orig` copies when applying patches. The actual security fix in these entries was small, but the backup files inflated line counts by 10–100×.

*Example:* `417078295` — 75,957 total lines, but the real fix was ~7 lines in 2 files; the remaining 75,950 lines were `.orig` copies of `NEWS`, `zend_vm_def.h`, and `zend_vm_execute.h`.

Affected IDs: `417078295`, `42528067`, `376515526`, `42473117`, `42473044`, `42475118`, `42493917`, `42522771`, `42513703`, `42529935`, `42483290`, `42516009`, `42488015`, `42496981`, `42487068`, `42487105`, `42536161`

### 5.2 Generated / Vendored File Patches (2 patches)

Patches that modify auto-generated lookup tables or vendored single-header libraries rather than hand-written source code. These are not representative of fault-localization tasks.

- **`42502890`** — modifies `json.hpp` (vendored single-file JSON library) across 266 hunks (28,248 lines). This is a library version upgrade, not a targeted security fix in application logic.
- **`42522894`** — modifies `utf8_to_utf16_tables.h` (generated character encoding table) across 240 hunks (1,442 lines).

### 5.3 Mass Refactor Patches (2 entries, 3 patch variants)

Patches that propagate a type-system or API change across 28–31 files simultaneously. While technically security fixes, these are unrepresentative of the targeted single-location root-cause localization that the benchmark is designed to measure.

- **`42477212`, `42477222`, `42477302`** — libavc H.264 decoder, systemic integer-type refactor touching nearly the entire codebase (28–31 files, 134–144 hunks). The three entries appear to be the same fix applied to slightly different project snapshots.

**Distribution (post-curation):**

| Metric | Mean | Median | p90 | p99 | Max |
|---|---|---|---|---|---|
| Files changed | 1.4 | 1 | 2 | 7 | 15 |
| Hunks | 2.9 | 1 | 6 | 24 | 97 |
| Total lines changed | 19.6 | 6 | 42 | 284 | 434 |

**Final dataset: 1,139 patches.**

---

## Notes for Future Curation

- **Near-duplicate patches:** entries `42477212` and `42477222` had identical file lists and hunk counts, suggesting the same fix applied to different project snapshots. When adding new entries, check for near-duplicates using patch similarity.
- **Test-only additions:** patches that add test files alongside a fix are retained. Test additions accompany real fixes and do not distort ground-truth line numbers in the source files.
- **Multi-file patches:** patches touching up to 15 files are retained. They represent legitimate cases where a vulnerability spans an API boundary (a size field defined in a header, used across multiple translation units).
- **Re-running curation:** to reproduce Stage 5, download `eval-patches/` from S3 and run the statistics script. The 500-line threshold corresponds to the p98 boundary of the clean distribution.
