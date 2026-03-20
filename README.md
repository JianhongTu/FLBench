# FLBench

A research benchmark for fault localization, built on top of the [ARVO](https://github.com/n132/ARVO) dataset of reproducible OSS-Fuzz vulnerabilities.

Each ARVO entry includes a vulnerable Docker image, a fixed Docker image, a patch URL, and a crash reproducer — making it a self-contained ground truth for fault localization experiments.

## Overview

FLBench provides two main capabilities:

1. **Query** the ARVO vulnerability database (6,138 entries across C/C++, Python, and other languages), each with metadata including project, crash type, sanitizer, language, and fix commit.
2. **Verify patches at scale** by running a 6-step pipeline inside K8s jobs on the vulnerable Docker images, collecting results back into the local database. This includes generating patches with an LLM agent for entries that fail native patch application.

See the module READMEs for details:
- [`src/flbench/arvo/`](src/flbench/arvo/README.md) — database interface (`ArvoDB`, `ArvoBug`)
- [`src/flbench/arvo/verify/`](src/flbench/arvo/verify/README.md) — patch verification pipeline (K8s jobs, S3 result transport)
- [`src/flbench/agent/`](src/flbench/agent/README.md) — LLM agent that generates patches for `failed:patch_apply` entries

## Setup

**1. Create the environment:**
```bash
micromamba env create -f environment.yml
micromamba activate flbench
```

**2. Install the package:**
```bash
pip install -e .
```

**3. Download the database:**
```bash
bash scripts/downlaod_arvo_db.sh
```

**4. Set credentials** (S3 and, for the agent, an OpenAI-compatible API key):
```bash
cp .env.example .env  # then fill in S3_ACCESS_KEY, S3_SECRET_KEY, OPENAI_BASE_URL
```

## Quick Start

### Query the database

```python
from flbench.arvo import ArvoDB

with ArvoDB() as db:
    bug = db.get(40096184)
    print(bug.project, bug.crash_type)

    df = db.filter(language="c++", sanitizer="asan")
```

### Run the full patch-verification pipeline

```bash
# 1. Verify pending entries
python -m flbench.arvo.verify.submit --namespace my-ns --limit 100
python -m flbench.arvo.verify.collect --summary

# 2. Generate agent patches for failed:patch_apply entries
python -m flbench.agent.submit --model minimax-m2 --namespace my-ns --limit 50
python -m flbench.agent.collect --summary

# 3. Verify agent-generated patches
python -m flbench.arvo.verify.submit --mode verify-agent --namespace my-ns
python -m flbench.arvo.verify.collect --mode verify-agent --summary
```

See [`src/flbench/arvo/verify/README.md`](src/flbench/arvo/verify/README.md) for all pipeline modes and options.

## Contributing

### Branching

- **Never commit directly to `main`.** All new functionality must be developed on a dedicated feature branch:
  ```bash
  git checkout -b feature/<short-description>
  ```
- Keep each branch focused on a single feature or fix.

### Pull Requests

- Open a pull request against `main` when the feature is ready.
- The PR must include a **cleaned codebase** — remove debug prints, temporary files, and dead code before requesting review.
- Write a clear PR description explaining what the change does and why.

### Review Requirements

All PRs must pass the following before merging:

1. **Agent code review** — all code changes produced or assisted by a coding agent must be explicitly reviewed by a human contributor. Read through the diff and understand every line.
2. **Functional validation** — demonstrate that the new functionality works as intended. For pipeline changes, include a test run (e.g. a dry-run submission or a sample query output).
3. **No regressions** — confirm existing functionality (database queries, job submission, result collection) still works after the change.

> Merging without completing these steps is not allowed, regardless of how the code was authored.
