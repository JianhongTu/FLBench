# flbench.arvo

Read-only Python interface to the [ARVO-Meta](https://github.com/n132/ARVO-Meta) SQLite database, which contains 6,138 OSS-Fuzz vulnerability records.

## Structure

```
arvo/
├── __init__.py   # Exports ArvoDB, ArvoBug
├── db.py         # ArvoDB — main query interface
└── models.py     # ArvoBug — typed dataclass for a single record
```

## Database Schema

The `arvo` table contains one row per OSS-Fuzz issue with the following fields:

| Column | Type | Description |
|---|---|---|
| `local_id` | int | OSS-Fuzz issue ID |
| `project` | str | OSS-Fuzz project name |
| `reproduced` | bool | Whether the bug has been reproduced |
| `reproducer_vul` | str | Docker command to run the vulnerable version |
| `reproducer_fix` | str | Docker command to run the fixed version |
| `patch_located` | bool | Whether the fixing patch was located |
| `patch_url` | str | URL to the patch |
| `verified` | bool | Whether reproduction has been verified |
| `fuzz_target` | str | Fuzz target name |
| `fuzz_engine` | str | Fuzzing engine (`afl`, `libfuzzer`, …) |
| `sanitizer` | str | Sanitizer used (`asan`, `ubsan`, …) |
| `crash_type` | str | Crash category (e.g. `Heap-buffer-overflow READ 1`) |
| `crash_output` | str | Raw sanitizer crash output |
| `severity` | str | Severity level (`High`, `Medium`, …) |
| `report` | str | URL to the OSS-Fuzz issue |
| `fix_commit` | str | Commit hash that fixed the bug |
| `language` | str | Programming language |
| `repo_addr` | str | Source repository URL |
| `submodule_bug` | bool | Whether the bug is in a submodule |

## Setup

```bash
micromamba env create -f environment.yml
micromamba activate flbench
bash scripts/downlaod_arvo_db.sh  # if data/arvo.db is not yet present
```

## Usage

```python
from flbench.arvo import ArvoDB, ArvoBug

# Open as context manager (auto-closes connection)
with ArvoDB() as db:
    # Get a single bug by OSS-Fuzz ID
    bug: ArvoBug = db.get(40096184)
    print(bug.project, bug.crash_type)

    # Get all bugs as a pandas DataFrame
    df = db.all()

    # Filter by one or more columns (snake_case names)
    asan_cpp = db.filter(language="c++", sanitizer="asan")

    # Raw SQL for complex queries
    top_projects = db.query(
        "SELECT project, COUNT(*) as n FROM arvo GROUP BY project ORDER BY n DESC LIMIT 10"
    )
```

You can also pass a custom database path:

```python
db = ArvoDB("/path/to/custom/arvo.db")
```

## Verification Status

The `status` column tracks the result of the 6-step patch verification pipeline (see [`verify/`](verify/README.md)).

| Status | Count | Description |
|---|---|---|
| `success` | 1,362 | All 6 steps passed |
| `failed:patch_apply` | 1,910 | Patch could not be applied |
| `oom` | 1,137 | Container OOMKilled |
| `failed:compile_after` | 737 | Post-patch compilation failed |
| `failed:compile_before` | 434 | Pre-patch compilation failed |
| `failed:poc_after` | 247 | Patch did not fix the crash |
| `failed:download_patch` | 232 | Patch URL unreachable |
| `failed:poc_before` | 19 | PoC did not crash before patch |
| `error` | 42 | Unexpected error |
| `pending` | 18 | Not yet attempted |

Of the **1,362 verified entries**, 201 were fixed by agent-generated patches and 1,161 by the original human-written patches. All verified patches are collected in S3 at `s3://flbench-verification/verified-patches/<local_id>.diff`.
