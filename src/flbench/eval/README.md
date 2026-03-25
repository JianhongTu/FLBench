# flbench.eval — Fault Localization Evaluation Module

End-to-end pipeline for evaluating coding agents on the root-cause localization benchmark. See [`docs/eval_protocol.md`](../../../../docs/eval_protocol.md) for the full protocol design.

---

## Structure

```
src/flbench/eval/
├── __init__.py          # Public API: Hunk, Span, parse_diff, evaluate_sample, evaluate_benchmark
├── types.py             # Hunk and Span dataclasses
├── ground_truth.py      # GT extraction from unified diffs (parse_diff)
├── metrics.py           # evaluate_sample, evaluate_benchmark
├── prompt.md            # Agent-facing eval prompt (config-aware template)
├── job.py               # K8s manifest generator (make_eval_manifest)
├── submit.py            # Submitter — dispatches parallel eval jobs
├── score.py             # Scorer — pulls predictions from S3, writes scores to DB
└── image/
    └── entrypoint.sh    # Container entrypoint (framework dispatcher)
```

---

## Pipeline Overview

```
submit.py  →  K8s Job (k8s/eval-job.yaml)
                ├── initContainer  : copies source from n132/arvo:{id}-vul
                ├── sidecar        : exposes /health + /poc HTTP endpoints
                └── agent          : entrypoint.sh → prediction.json → S3

score.py (local, run after jobs complete)
  → list S3 eval-predictions/{run_id}/
  → fetch prediction JSON + clean-patches/{id}.diff
  → parse_diff() + evaluate_sample()
  → insert_eval_run() → eval_runs DB table
  → print aggregate summary
```

---

## Run ID Convention

A **run ID** uniquely identifies an evaluation configuration:

```
{agent_framework}+{model}+{config}
```

Examples:
- `opencode+minimax-m2+main`
- `claudecode+claude-sonnet-4-6+ablation1`

Results in S3 are partitioned by run ID:
- `eval-predictions/{run_id}/{local_id}.json`
- `eval-results/{run_id}/{local_id}.json`

---

## Benchmark Configs (`--config`)

| Config | Inputs given to agent | Purpose |
|--------|----------------------|---------|
| `main` | source + PoC crash + sanitizer report | Primary leaderboard |
| `ablation1` | source + PoC crash | Value of sanitizer report |
| `ablation2` | source + sanitizer report | Value of PoC |
| `sanity` | sanitizer report only | Shortcut detector |

---

## Supported Agent Frameworks (`--agent-framework`)

| Value | Invocation |
|-------|-----------|
| `opencode` | `opencode run "$(cat /tmp/prompt.md)"` |
| `claudecode` | `claude --print "$(cat /tmp/prompt.md)"` |
| `codex` | `codex "$(cat /tmp/prompt.md)"` |
| `mini-swe-agent` | stub — writes empty prediction |

---

## Usage

### 1. Submit eval jobs

```bash
python -m flbench.eval.submit \
    --agent-image tovitu/flbench-agent:latest \
    --agent-framework opencode \
    --model minimax-m2 \
    --base-url https://your-endpoint/ \
    --config main \
    --namespace wang-research-lab \
    --concurrency 32
```

Retries automatically: any entry without an existing result is (re-)submitted.

### 2. Score predictions (after jobs complete)

```bash
python -m flbench.eval.score \
    --run-id "opencode+minimax-m2+main"
```

Writes per-instance rows to the `eval_runs` SQLite table and prints aggregate metrics.

### 3. Query results from DB

```python
from flbench.arvo import ArvoDB

db = ArvoDB()
df = db.get_eval_runs(run_id="opencode+minimax-m2+main")
print(df[["local_id", "hunk_recall", "iou"]].describe())
db.close()
```

---

## Agent Output Format

The agent must write `/output/prediction.json`:

```json
[
  {"file": "src/parser.c", "line_start": 40, "line_end": 45},
  {"file": "src/utils.c",  "line_start": 88, "line_end": 89}
]
```

- `line_start`: 1-based inclusive
- `line_end`: exclusive — span covers `[line_start, line_end)`
- Paths relative to the project root
- Empty list `[]` = no prediction

---

## Metrics

| Metric | Description |
|--------|-------------|
| `file_recall` | Fraction of GT files covered |
| `hunk_recall` | Fraction of GT hunks with ≥1 GT line predicted (primary metric) |
| `line_recall` | `\|GT ∩ pred\| / \|GT\|` |
| `line_precision` | `\|GT ∩ pred\| / \|pred\|` |
| `line_f1` | Harmonic mean of recall and precision |
| `iou` | `\|GT ∩ pred\| / \|GT ∪ pred\|` (headline metric) |
