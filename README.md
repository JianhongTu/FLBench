# FLBench

A research benchmark for fault localization, built on top of the [ARVO](https://github.com/n132/ARVO) dataset of reproducible OSS-Fuzz vulnerabilities.

## Overview

FLBench provides tooling to:
1. **Query** the ARVO vulnerability database (6,138 entries with vulnerable/fixed Docker images and patches)
2. **Verify** patches at scale by submitting batch jobs to a Kubernetes cluster and collecting results back into the local database

Each ARVO entry includes a vulnerable Docker image, a fixed Docker image, a patch URL, and a crash reproducer — making it a self-contained ground truth for fault localization experiments.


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

## Usage

### Query the database

```python
from flbench.arvo import ArvoDB

with ArvoDB() as db:
    # Get a single entry
    bug = db.get(40096184)
    print(bug.project, bug.crash_type)

    # Filter by language and sanitizer
    df = db.filter(language="c++", sanitizer="asan")

    # Raw SQL
    top = db.query(
        "SELECT project, COUNT(*) as n FROM arvo GROUP BY project ORDER BY n DESC LIMIT 5"
    )
```

### Patch verification pipeline

The verification pipeline runs each ARVO entry through 6 steps inside a K8s job using the vulnerable Docker image:

| Step | Action | Expected |
|---|---|---|
| 1 | Download patch | success |
| 2 | `arvo compile` (pre-patch) | exit 0 |
| 3 | `arvo` run PoC | **crash** (non-zero) |
| 4 | `git apply patch.diff` | exit 0 |
| 5 | `arvo compile` (post-patch) | exit 0 |
| 6 | `arvo` run PoC | **no crash** (exit 0) |

Results are uploaded to Ceph S3 and collected back into `arvo.db`.

**Submit jobs:**
```bash
python -m flbench.arvo.verify.submit \
    --access-key $S3_ACCESS_KEY --secret-key $S3_SECRET_KEY \
    --namespace <your-namespace> \
    --language c++ --limit 100
```

**Collect results:**
```bash
python -m flbench.arvo.verify.collect \
    --access-key $S3_ACCESS_KEY --secret-key $S3_SECRET_KEY \
    --summary
```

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
