# flbench.arvo.verify

Batch patch-verification pipeline for ARVO entries using Kubernetes and Ceph S3.

## Architecture

```
submit.py                      K8s cluster                      collect.py
─────────                   ────────────────                   ────────────
ArvoDB (unverified)   ──►  Job: n132/arvo:<id>-vul   ──►  S3 results/*.json
generate presigned URL         6-step shell script              update arvo.db
kubectl apply -f -             upload result JSON
```

**Result transport:** Each K8s job uploads a small JSON file to Ceph S3 via a
pre-signed PUT URL (generated locally, embedded in the job manifest — no S3
credentials ever enter the cluster).

## 6-Step Verification Process

| Step | Action | Expected outcome |
|---|---|---|
| 1 | Download patch from upstream | success |
| 2 | `arvo compile` (pre-patch) | exit 0 |
| 3 | `arvo` run PoC (pre-patch) | **non-zero** (crash exists) |
| 4 | `git apply patch.diff` at `.git` root | exit 0 |
| 5 | `arvo compile` (post-patch) | exit 0 |
| 6 | `arvo` run PoC (post-patch) | **exit 0** (crash gone) |

`verified = true` only when all six steps pass.

## Result JSON Schema

```json
{
  "local_id": 40096184,
  "verified": true,
  "failed_step": null,
  "steps": {
    "download_patch":   true,
    "compile_before":   true,
    "poc_before":       true,
    "patch_apply":      true,
    "compile_after":    true,
    "poc_after":        true
  }
}
```

## S3 Layout

```
flbench-verification/
└── results/
    ├── 40096184.json
    ├── 40096185.json
    └── ...
```

- **External endpoint** (local machine): `https://s3-west.nrp-nautilus.io`
- **Internal endpoint** (K8s pods): `http://rook-ceph-rgw-nautiluss3.rook`

## Usage

### 1. Submit jobs

```bash
# Dry-run: print manifests without applying
python -m flbench.arvo.verify.submit \
    --access-key $S3_ACCESS_KEY --secret-key $S3_SECRET_KEY \
    --namespace my-ns --limit 10 --dry-run

# Submit 100 C++ entries
python -m flbench.arvo.verify.submit \
    --access-key $S3_ACCESS_KEY --secret-key $S3_SECRET_KEY \
    --namespace my-ns --language c++ --limit 100
```

### 2. Collect results and update arvo.db

```bash
python -m flbench.arvo.verify.collect \
    --access-key $S3_ACCESS_KEY --secret-key $S3_SECRET_KEY \
    --summary
```

### 3. Query from Python

```python
from flbench.arvo import ArvoDB

with ArvoDB() as db:
    verified = db.filter(verified=1)
    print(f"{len(verified)} verified patches")
```

## Structure

```
verify/
├── __init__.py
├── job.py              # manifest generation + patch URL conversion
├── submit.py           # CLI: select entries → presign → kubectl apply
├── collect.py          # CLI: S3 download → update arvo.db
└── job_template.yaml   # K8s Job YAML template
```
