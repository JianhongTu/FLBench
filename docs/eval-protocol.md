# RCLbench: Experiment Design & Evaluation Framework

> Root-Cause Localization Benchmark for Memory-Safety Vulnerabilities in C/C++ Codebases
> All benchmark samples sourced from OSS-Fuzz discovered bugs. Tested subjects are coding agents.

---

## 1. Benchmark Configurations

| # | Config | Inputs | Role |
|---|--------|--------|------|
| 1 | **Main** | PoC + Source Code + Sanitizer Report | Primary leaderboard; performance ceiling with all available information |
| 2 | **Ablation 1** | PoC + Source Code | Isolates the marginal value of the sanitizer report |
| 3 | **Ablation 2** | Sanitizer Report + Source Code | Isolates the marginal value of the PoC |
| 4 | **Sanity Check** | Sanitizer Report only | Shortcut detector — high scores here mean GT labels are too close to crash sites |

**Design rationale:** Every configuration preserves at least one input that uniquely identifies the target bug (PoC or sanitizer report). A code-only configuration was excluded because without a scoping signal, the agent may find unrelated real bugs in the repo, making evaluation unreliable.

**Key comparisons:**

- **Main − Ablation 1** = marginal value of the sanitizer report
- **Main − Ablation 2** = marginal value of the PoC
- **Ablation 2 vs. Sanity Check** = marginal value of source code when the report is available
- **High Sanity Check score** = benchmark is flawed; GT labels are too close to crash sites

### 1.1 Why No Code-Only Configuration

The PoC and sanitizer report both serve as **bug identifiers**, not just diagnostic aids. Without either, the task becomes "find any bug in the repo" — a fundamentally different benchmark. Any C/C++ repo of meaningful size almost certainly contains multiple latent vulnerabilities, and an agent that finds a real but unrelated bug would be penalized, making evaluation unreliable.

### 1.2 The Value of the PoC

The PoC's value is conditional on agent capabilities:

- **For agents with execution access:** the PoC enables re-running with instrumentation, mutating the input to bisect which bytes trigger the crash, and differential analysis — powerful diagnostic tools.
- **For static/single-shot agents:** the PoC is near-worthless (an opaque binary blob).
- The **Ablation 2 vs. Main** delta quantifies this directly. If the delta is ~zero for non-executing agents, that is itself a publishable finding.

---

## 2. Ablation Studies

### 2.1 Stack Trace Degradation

Progressively degrade the stack trace to test whether agents reason about root cause vs. simply parroting the crash site.

| Variant | Description | Purpose |
|---------|-------------|---------|
| **Full trace** | All frames, addresses, line numbers | Baseline |
| **Top-k frames** | Only top k frames (k = 1, 3, 5) | Tests over-reliance on crash site vs. reasoning about root cause |
| **No line numbers** | Function names + file names only | Forces code-level reasoning instead of direct line lookup |
| **Shuffled order** | Randomize frame ordering | Controls for positional bias; agents may always pick top frame |

**Key hypothesis:** If top-1 frame performance ≈ full-trace performance, agents are localizing crash sites, not root causes. This is the single most important ablation for validating the benchmark's purpose.

### 2.2 Sanitizer Report Progressive Stripping

Isolate whether agents use the semantic label (error type) vs. the structural signal (stack trace location).

| Level | Content | Purpose |
|-------|---------|---------|
| **Full** | Error type + stack trace + shadow memory + heap metadata | Complete ASAN/MSAN/UBSAN output |
| **Partial** | Error type + stack trace only | Remove low-level memory details |
| **Trace only** | Stack trace with no error classification | Isolate structural signal |
| **Label only** | Error type string only (e.g., "heap-buffer-overflow") | Isolate semantic signal |

### 2.3 Prompt Framing Ablations

Hold inputs constant (Main config), vary only the instruction framing.

| Variant | Prompt Addition | Purpose |
|---------|----------------|---------|
| **P1: Minimal** | "Identify the root cause line(s)" | Baseline instruction |
| **P2: CWE hint** | P1 + CWE ID and description provided | Value of vulnerability classification |
| **P3: Anti-shortcut** | P1 + "The crash site is not necessarily the root cause" | Tests if explicit guidance reduces crash-site bias |
| **P4: CoT** | P1 + "Reason step-by-step about data flow before answering" | Value of chain-of-thought for localization |
| **P5: Structured** | P1 + required JSON output format (file, line_start, line_end) | Effect of output format constraint |

---

## 3. Core Experiments

### 3.1 Agent Performance Comparison

- Evaluate all coding agents on the Main configuration using primary metrics
- Include naive baselines: random span selection, ASAN top-frame extraction (single-line span)
- Include static analysis tools as baselines (e.g., Infer, CodeQL) if feasible

### 3.2 Vulnerability Class Stratification

- Break down results by CWE type (heap-buffer-overflow, use-after-free, stack-overflow, etc.)
- Report per-class accuracy to identify agent strengths/weaknesses across vulnerability patterns

### 3.3 Codebase Complexity Scaling

- Bin benchmark samples by LOC, number of files, and call-graph depth
- Plot agent accuracy vs. complexity to identify degradation curves

### 3.4 Agent Iteration and Tool Use

- Single-shot vs. multi-turn with tool access (grep, compiler, debugger)
- Vary number of allowed reasoning steps to find the performance plateau

---

## 4. Validity Controls

### 4.1 Temporal / Data Contamination

- Split bugs by disclosure date; test on bugs disclosed after model training cutoffs
- Critical for OSS-Fuzz data which is publicly available after disclosure window

### 4.2 Sanity Check Interpretation

If the Report-only sanity check yields high scores, the benchmark ground truth labels are likely too close to crash sites. In this case, re-examine and re-annotate samples where root cause diverges from crash location.

### 4.3 No-Code Memorization Controls (Report-Only and PoC+Report-Only)

To separate genuine reasoning from potential memorization, include two no-code controls:

- **Sanitizer-report only (no codebase):** the model receives the crash report but cannot inspect source files.
- **PoC + sanitizer-report only (no codebase):** the model receives both runtime artifacts but no repository context.

These settings are not intended to measure practical debugging utility. Their role is to test whether the model can recover target locations from artifacts that may be historically exposed on the public web. If performance remains high without code access, that is evidence of shortcut behavior (memorized associations) rather than repository-grounded causal reasoning.

This follows the same logic as the file-path identification stress test in recent contamination analyses: if a model can identify vulnerable file paths from limited public signals, benchmark scores can be inflated by prior exposure rather than task reasoning ability (see [ZJCyrBpgnW](https://openreview.net/pdf?id=ZJCyrBpgnW)). In RCLbench, high no-code performance should therefore be interpreted as a contamination risk indicator, not as localization strength.

Recommended reporting:

- Report **Main vs. Report-only vs. PoC+Report-only** side by side.
- Flag samples where no-code variants match or nearly match Main.
- Provide a contamination-aware subset analysis that excludes high-risk samples from headline claims.

---

## 5. Ground Truth Preparation

### 5.1 Source of Ground Truth

Ground truth is extracted from the security-only patches in `eval-patches/` (produced by the clean agent pipeline, which strips collateral changes — tests, comments, build config, style). Each remaining hunk represents a security-relevant code change.

A hunk contains three types of lines:

| Type | Example | GT? |
|------|---------|-----|
| **Deleted lines** (`-`) | Removed the buggy `memcpy` call | ✓ exist in vulnerable version |
| **Added lines** (`+`) | Inserted a bounds check | ✗ don't exist in vulnerable version |
| **Context lines** (` `) | Unchanged surrounding code | ✗ not the bug itself |

### 5.2 Ground Truth Extraction Rule

**Root cause localization ≠ patch prediction.** The agent works on the **vulnerable version**, so GT must reference lines that exist in that version.

**Deletion / modification hunks** (any `-` line present):

```
GT_lines = {line numbers in the VULNERABLE version that the patch deletes or modifies}
```

**Addition-only hunks** (no `-` lines — a missing check or guard is inserted):

```
GT_line = last context line before the first + in the hunk
         (the line after which the fix was inserted, in the vulnerable version)
```

This is the automated approximation for "the statement that should have contained the check." The `addition_only` flag is recorded on each `Hunk` so addition-only rates can be reported.

**Excluded from GT:**

- Lines added by the patch (they don't exist in the version the agent sees)
- Context lines (unchanged lines shown in the diff for readability)
- Collateral changes — already removed upstream by the clean agent

### 5.3 Implementation

GT extraction is implemented in `src/flbench/eval/ground_truth.py`:

```python
from flbench.eval.ground_truth import parse_diff

hunks = parse_diff(diff_text)
# → list[Hunk], one per @@ section
# Hunk.file          — relative path (e.g. "src/vm.c")
# Hunk.lines         — frozenset[int] of GT line numbers in the vulnerable version
# Hunk.addition_only — True when GT was inferred from context (no deleted lines)
# Hunk.is_primary    — True by default; override via primary_hunk_indices for annotation
```

### 5.4 Edge Cases

**Addition-only hunk with no preceding context:** if the `+` block starts at the very first line of the hunk (no context before it), no GT line can be determined. The hunk is skipped and does not contribute to evaluation.

**New-file diffs** (`--- /dev/null`): skipped entirely.

**Multi-hunk patches:** each `@@` section produces one `Hunk`. All hunks are `is_primary=True` by default (collateral changes are already stripped). The `primary_hunk_indices` parameter allows future manual annotation to override this.

---

## 6. Evaluation Metrics

### 6.1 Agent Output Format

The agent produces a single JSON prediction — an unordered list of suspicious spans:

```json
[
  {"file": "src/parser.c", "line_start": 40, "line_end": 45},
  {"file": "src/utils.c",  "line_start": 88, "line_end": 89}
]
```

- `line_start` is 1-based inclusive; `line_end` is exclusive — the span covers `[line_start, line_end)`.
- File paths are relative to the project root, matching the diff header convention.
- **No ranking.** Confidence is expressed through specificity: a more confident agent emits fewer, tighter spans.

### 6.2 Metric Overview

Evaluation is hierarchical: file → hunk → line. Each level answers a different question.

| Level | Metric | Question |
|-------|--------|----------|
| **File** | `file_recall` | Did the agent identify the right file(s)? |
| **Hunk** | `hunk_recall` | Did the agent cover each distinct buggy region? |
| **Line** | `line_recall`, `line_precision`, `line_f1`, `iou` | How much of the GT is covered, and how tight are the predictions? |

All metrics are in [0, 1]; higher is better.

### 6.3 Metric Definitions

Let:

```
GT_lines   = {(file, line) for each hunk, each line in hunk.lines}
pred_lines = {(file, line) for each span, line in [line_start, line_end)}
```

| Metric | Formula | Notes |
|--------|---------|-------|
| `file_recall` | `\|GT_files ∩ pred_files\| / \|GT_files\|` | Coarse upper bound |
| `hunk_recall` | macro-avg over hunks of `1` if any GT line of that hunk is in `pred_lines`, else `0` | Primary metric — did the agent find each buggy region? |
| `line_recall` | `\|GT_lines ∩ pred_lines\| / \|GT_lines\|` | Coverage of GT lines |
| `line_precision` | `\|GT_lines ∩ pred_lines\| / \|pred_lines\|` | Fraction of predicted lines that are GT; penalizes wide spans |
| `line_f1` | `2 · line_precision · line_recall / (line_precision + line_recall)` | Combined coverage + tightness |
| `iou` | `\|GT_lines ∩ pred_lines\| / \|GT_lines ∪ pred_lines\|` | Stricter than F1; single headline number |

**Empty prediction** (`[]`): all metrics = 0.

### 6.4 Worked Example

**Ground truth patch** (2 files, 3 hunks — from `eval-patches/`):

```diff
--- a/src/parser.c
+++ b/src/parser.c
@@ -42,2 +42,3 @@
-  memcpy(buf, input, len);
+  if (len > BUF_SIZE) return -1;
+  memcpy(buf, input, len);

@@ -120,1 +121,1 @@
-  char tmp[64];
+  char tmp[MAX_LEN];

--- a/src/utils.c
+++ b/src/utils.c
@@ -88,1 +88,2 @@
-  return ptr;
+  if (!ptr) return NULL;
+  return ptr;
```

**Extracted GT:**

| Hunk | File | GT Lines | Type |
|------|------|----------|------|
| A | src/parser.c | {42} | deletion |
| B | src/parser.c | {120} | deletion |
| C | src/utils.c | {88} | deletion |

**Agent prediction** (spans):

```json
[
  {"file": "src/parser.c", "line_start": 40, "line_end": 45},
  {"file": "src/utils.c",  "line_start": 88, "line_end": 89}
]
```

**Computation:**

```
GT_files   = {parser.c, utils.c}
pred_files = {parser.c, utils.c}   →  file_recall = 2/2 = 1.00

Hunk A (parser.c:42): [40,45) covers 42 → hit
Hunk B (parser.c:120): no span covers 120 → miss
Hunk C (utils.c:88): [88,89) covers 88 → hit
                                          hunk_recall = 2/3 = 0.67

GT_lines   = {(parser.c,42), (parser.c,120), (utils.c,88)}            |GT| = 3
pred_lines = {(parser.c,40..44), (utils.c,88)}                        |pred| = 6
intersection = {(parser.c,42), (utils.c,88)}                          |∩| = 2

line_recall    = 2/3  = 0.67
line_precision = 2/6  = 0.33
line_f1        = 2·(0.33·0.67)/(0.33+0.67) = 0.44
iou            = 2/(3+6−2) = 2/7 = 0.29
```

**Interpretation:** The agent found both files and 2/3 buggy regions, but missed hunk B (line 120) and predicted a wider-than-necessary span for parser.c (5 lines instead of 1), which tanks precision and IoU.

### 6.5 Reporting Table Format

For each agent, one row in the paper:

| Agent | File Recall | Hunk Recall | Line Recall | Line Precision | Line F1 | IoU |
|-------|-------------|-------------|-------------|----------------|---------|-----|
| Agent X | 0.91 | 0.72 | 0.78 | 0.45 | 0.57 | 0.40 |
| Agent Y | 0.88 | 0.65 | 0.70 | 0.38 | 0.49 | 0.32 |
| ASAN top-frame | 0.81 | 0.55 | 0.55 | 0.90 | 0.68 | 0.52 |
| Random span | 0.10 | 0.05 | 0.05 | 0.01 | 0.02 | 0.01 |

Note: ASAN top-frame baseline produces single-line spans (high precision, limited recall); random spans produce many lines (high recall only by chance, very low precision).

### 6.6 Implementation

See `src/flbench/eval/`:

```python
from flbench.eval import parse_diff, evaluate_sample, evaluate_benchmark
from flbench.eval.types import Span

# Ground truth from patch
hunks = parse_diff(diff_text)

# Agent prediction
spans = [
    Span("src/parser.c", 40, 45),
    Span("src/utils.c",  88, 89),
]

# Per-sample metrics
result = evaluate_sample(spans, hunks)
# → {"file_recall": 1.0, "hunk_recall": 0.67, "line_recall": 0.67,
#    "line_precision": 0.33, "line_f1": 0.44, "iou": 0.29}

# Benchmark-level aggregation (macro-average across samples)
aggregate = evaluate_benchmark([(spans, hunks), ...])
```

---

## 7. Metric Selection Justification

| Metric | Why included |
|--------|-------------|
| **`hunk_recall`** | Primary metric — macro-averaged binary hit/miss per hunk; treats each buggy region equally regardless of size |
| **`iou`** | Single headline number; penalizes both missed GT lines and over-predicted lines symmetrically |
| **`line_f1`** | Decomposes into recall + precision; easier to interpret than IoU when debugging agent behavior |
| **`file_recall`** | Coarse upper bound; useful for understanding failure modes (wrong file vs. right file wrong lines) |

**Why no Recall@K or MRR:**

The agent produces a single unranked prediction set rather than a ranked list. Confidence is expressed through span tightness, not ordering. K-based metrics require a ranking signal that is absent here.

**Why IoU over F1 as headline:**

IoU is strictly harder than F1 — for the same intersection, IoU ≤ F1. It corresponds to the Jaccard index standard in segmentation literature, making it easier to compare with non-LLM baselines (static analysis, SBFL).

**Excluded metrics and why:**

| Metric | Why excluded |
|--------|-------------|
| **Recall@K / MRR** | Require ranked predictions; not applicable to span-set output |
| **EXAM score** | Designed for SBFL suspiciousness rankings over all lines; not natural for sparse agent spans |
| **Resolution rate / pass@1** | Measures repair, not localization |
