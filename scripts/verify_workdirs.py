"""Verify that /src/{project}/ is the correct git root for ARVO container images.

For each entry, a K8s job runs inside n132/arvo:{id}-vul, downloads the original
patch, and checks whether `git apply --check` succeeds at /src/{project}.
Results are uploaded to S3 as JSON and collected locally.

Usage:
    # Submit probe jobs (all entries with project + patch_url)
    python scripts/verify_workdirs.py submit

    # Submit only verified entries
    python scripts/verify_workdirs.py submit --verified-only

    # Debug subset
    python scripts/verify_workdirs.py submit --limit 10

    # Collect results from S3 and save to file
    python scripts/verify_workdirs.py collect

    # Collect to a custom output file
    python scripts/verify_workdirs.py collect --out data/my_results.json
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from flbench.arvo import ArvoDB
from flbench.utils import get_patch_download_url, is_googlesource

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX = "workdir-verify-results/"
APP_LABEL = "arvo-workdir-verify"
JOB_PREFIX = "arvo-wv"
DEFAULT_OUT = Path("data/workdir_verify_results.json")

# Probe script: download patch, check git apply at /src/{project}, upload result JSON.
# PATCH_DOWNLOAD_URL and GOOGLESOURCE are pre-computed by flbench.utils and injected as env vars.
_PROBE_SCRIPT = r"""
set -e
DIR_EXISTS=false
PATCH_APPLIES=false
DETAIL=""

# Ensure curl is available
command -v curl >/dev/null 2>&1 || apt-get install -y -qq curl >/dev/null 2>&1

# Download patch
if ! curl -fsSL -o /tmp/patch.diff "$PATCH_DOWNLOAD_URL" 2>/tmp/dl_err; then
    python3 -c "
import json, os, urllib.request
data = {
    'local_id': int('$LOCAL_ID'), 'project': '$PROJECT',
    'dir_exists': False, 'patch_applies': False,
    'status': 'error', 'detail': 'patch download failed: $(cat /tmp/dl_err | head -1)',
}
body = json.dumps(data).encode()
req = urllib.request.Request(os.environ['RESULT_URL'], data=body, method='PUT')
req.add_header('Content-Type', 'application/json')
urllib.request.urlopen(req, timeout=30)
"
    exit 0
fi

if [ "$GOOGLESOURCE" = "true" ]; then
    base64 -d /tmp/patch.diff > /tmp/patch.dec && mv /tmp/patch.dec /tmp/patch.diff
fi

# Check 1: does /src/{project} exist?
TARGET="/src/$PROJECT"
if [ -d "$TARGET" ]; then
    DIR_EXISTS=true
fi

# Check 2: does the patch apply at /src/{project}?
if [ "$DIR_EXISTS" = "true" ]; then
    cd "$TARGET"
    git config --global --add safe.directory '*' 2>/dev/null || true
    git submodule deinit -f --all 2>/dev/null || true
    git clean -fdx 2>/dev/null || true
    git checkout -- . 2>/dev/null || true
    if APPLY_OUT=$(git apply --check /tmp/patch.diff 2>&1); then
        PATCH_APPLIES=true
    else
        DETAIL="$APPLY_OUT"
    fi
fi

# Derive overall status
if [ "$DIR_EXISTS" = "true" ] && [ "$PATCH_APPLIES" = "true" ]; then
    STATUS="ok"
elif [ "$DIR_EXISTS" = "false" ]; then
    STATUS="no_dir"
else
    STATUS="patch_fail"
fi

python3 -c "
import json, os, sys, urllib.request
dir_exists    = sys.argv[1] == 'true'
patch_applies = sys.argv[2] == 'true'
status        = sys.argv[3]
detail        = sys.argv[4]
data = {
    'local_id': int('$LOCAL_ID'), 'project': '$PROJECT',
    'dir_exists': dir_exists, 'patch_applies': patch_applies,
    'status': status, 'detail': detail,
}
body = json.dumps(data).encode()
req = urllib.request.Request(os.environ['RESULT_URL'], data=body, method='PUT')
req.add_header('Content-Type', 'application/json')
urllib.request.urlopen(req, timeout=30)
print('uploaded ok')
" "$DIR_EXISTS" "$PATCH_APPLIES" "$STATUS" "$DETAIL"
"""

_JOB_TEMPLATE = """\
apiVersion: batch/v1
kind: Job
metadata:
  name: {job_name}
  namespace: {namespace}
  labels:
    app: arvo-workdir-verify
    local-id: "{local_id}"
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 300
  template:
    metadata:
      labels:
        app: arvo-workdir-verify
        local-id: "{local_id}"
    spec:
      containers:
      - name: probe
        image: n132/arvo:{local_id}-vul
        imagePullPolicy: IfNotPresent
        command: ["/bin/bash", "-c"]
        args:
        - |
{probe_script}
        env:
        - name: LOCAL_ID
          value: "{local_id}"
        - name: PROJECT
          value: "{project}"
        - name: PATCH_DOWNLOAD_URL
          value: "{patch_download_url}"
        - name: GOOGLESOURCE
          value: "{googlesource}"
        - name: RESULT_URL
          value: "{result_url}"
        resources:
          requests:
            memory: "1Gi"
            cpu: "1"
          limits:
            memory: "1Gi"
            cpu: "1"
      restartPolicy: Never
"""


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _presigned_put(s3, local_id: int) -> str:
    key = f"{RESULTS_PREFIX}{local_id}.json"
    return s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": "application/json"},
        ExpiresIn=86400,
    )


def _existing_result_ids(s3) -> set[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _count_active(namespace: str) -> int:
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={APP_LABEL}",
         "--no-headers", "-o", "name"],
        capture_output=True, text=True,
    )
    return len([l for l in result.stdout.strip().splitlines() if l])


def _make_manifest(local_id: int, project: str, patch_url: str, result_url: str, namespace: str) -> str:
    patch_download_url = get_patch_download_url(patch_url)
    googlesource = "true" if is_googlesource(patch_url) else "false"
    indented = "\n".join("          " + line for line in _PROBE_SCRIPT.splitlines())
    return (
        _JOB_TEMPLATE
        .replace("{job_name}", f"{JOB_PREFIX}-{local_id}")
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{project}", project)
        .replace("{patch_download_url}", patch_download_url)
        .replace("{googlesource}", googlesource)
        .replace("{result_url}", result_url)
        .replace("{probe_script}", indented)
    )


def _apply(manifest: str, dry_run: bool) -> str | None:
    if dry_run:
        console.print(manifest)
        return None
    result = subprocess.run(
        ["kubectl", "create", "-f", "-"],
        input=manifest, capture_output=True, text=True,
    )
    return result.stderr.strip() if result.returncode != 0 else None


def cmd_submit(args) -> None:
    access_key = args.access_key or os.getenv("S3_ACCESS_KEY")
    secret_key = args.secret_key or os.getenv("S3_SECRET_KEY")
    if not access_key or not secret_key:
        console.print("[red]S3 credentials required[/red]")
        sys.exit(1)

    s3 = _s3_client(access_key, secret_key)
    db = ArvoDB()

    query = "SELECT localId, project, patch_url FROM arvo WHERE project IS NOT NULL AND patch_url IS NOT NULL"
    if args.verified_only:
        query += " AND verified = 1"
    df = db.query(query)
    db.close()

    with console.status("Checking existing S3 results…"):
        done_ids = _existing_result_ids(s3)

    rows = [(int(r["local_id"]), r["project"], r["patch_url"])
            for _, r in df.iterrows() if int(r["local_id"]) not in done_ids]

    if args.limit:
        import random
        rows = random.Random(args.seed).sample(rows, min(args.limit, len(rows)))

    console.print(
        f"[bold]{len(df)}[/bold] eligible entries, "
        f"[cyan]{len(done_ids)}[/cyan] already in S3, "
        f"[bold]{len(rows)}[/bold] to submit."
    )

    preview = Table(title=f"Probe jobs (showing up to 10 of {len(rows)})")
    preview.add_column("ARVO ID", style="cyan")
    preview.add_column("Project")
    for lid, proj, _ in rows[:10]:
        preview.add_row(str(lid), proj)
    console.print(preview)

    if not args.dry_run and not Confirm.ask("Submit?"):
        return

    idx = submitted = errors = 0
    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Submitting probe jobs…", total=len(rows))
        while idx < len(rows):
            active = _count_active(args.namespace)
            slots = args.concurrency - active
            if slots <= 0:
                progress.tasks[task].description = f"Waiting (active={active})…"
                time.sleep(args.poll_interval)
                continue

            progress.tasks[task].description = "Submitting probe jobs…"
            for local_id, project, patch_url in rows[idx: idx + slots]:
                result_url = _presigned_put(s3, local_id)
                manifest = _make_manifest(local_id, project, patch_url, result_url, args.namespace)
                err = _apply(manifest, args.dry_run)
                if err:
                    console.print(f"[red][ERROR][/red] {local_id}: {err}")
                    errors += 1
                else:
                    submitted += 1
                idx += 1
                progress.advance(task)
                if args.submit_delay and not args.dry_run:
                    time.sleep(args.submit_delay)

    console.print(Panel(
        f"Submitted: [green]{submitted}[/green]  Errors: [red]{errors}[/red]",
        title="Done",
    ))


def cmd_collect(args) -> None:
    access_key = args.access_key or os.getenv("S3_ACCESS_KEY")
    secret_key = args.secret_key or os.getenv("S3_SECRET_KEY")
    if not access_key or not secret_key:
        console.print("[red]S3 credentials required[/red]")
        sys.exit(1)

    s3 = _s3_client(access_key, secret_key)

    with console.status("Listing S3 results…"):
        result_ids = _existing_result_ids(s3)
    console.print(f"Found [bold]{len(result_ids)}[/bold] results in S3.")

    if args.limit:
        import random
        result_ids = set(random.Random(args.seed).sample(sorted(result_ids), min(args.limit, len(result_ids))))
        console.print(f"Sampling [bold]{len(result_ids)}[/bold] (seed={args.seed}).")

    results: list[dict] = []
    errors = 0

    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Collecting…", total=len(result_ids))
        for local_id in result_ids:
            try:
                obj = s3.get_object(Bucket=S3_BUCKET, Key=f"{RESULTS_PREFIX}{local_id}.json")
                data = json.loads(obj["Body"].read())
                results.append(data)
            except Exception as e:
                console.print(f"[yellow][WARN][/yellow] {local_id}: {e}")
                errors += 1
            progress.advance(task)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2))

    # Summary
    total = len(results)
    counts = {}
    for r in results:
        counts[r.get("status", "unknown")] = counts.get(r.get("status", "unknown"), 0) + 1
    dir_exists_n   = sum(1 for r in results if r.get("dir_exists"))
    patch_applies_n = sum(1 for r in results if r.get("patch_applies"))

    status_lines = "\n".join(
        f"  {s}: [bold]{n}[/bold]" for s, n in sorted(counts.items())
    )
    console.print(Panel(
        f"Total: [bold]{total}[/bold]\n"
        f"{status_lines}\n"
        f"  /src/{{project}} exists : [green]{dir_exists_n}[/green]/{total}\n"
        f"  patch applies        : [green]{patch_applies_n}[/green]/{total}\n"
        f"  S3 errors            : [red]{errors}[/red]\n"
        f"  Saved to: {out_path}",
        title="Collect Done",
    ))

    mismatches = [r for r in results if r.get("status") == "mismatch"]
    if mismatches:
        t = Table(title=f"Mismatches (showing up to 20 of {len(mismatches)})")
        t.add_column("ARVO ID", style="cyan")
        t.add_column("Project")
        t.add_column("Detail", overflow="fold")
        for r in mismatches[:20]:
            t.add_row(str(r["local_id"]), r.get("project", ""), r.get("detail", "")[:120])
        console.print(t)

    no_dir = [r for r in results if r.get("status") == "no_dir"]
    if no_dir:
        t = Table(title=f"Missing /src/{{project}} dirs ({len(no_dir)} entries)")
        t.add_column("ARVO ID", style="cyan")
        t.add_column("Project")
        for r in no_dir[:20]:
            t.add_row(str(r["local_id"]), r.get("project", ""))
        console.print(t)

    if args.write_db:
        workdirs = {
            r["local_id"]: f"/src/{r['project']}"
            for r in results if r.get("status") == "ok"
        }
        db = ArvoDB()
        db.bulk_set_image_workdirs(workdirs)
        db.close()
        console.print(f"Wrote [green]{len(workdirs)}[/green] image_workdir entries to arvo.db.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify /src/{project} workdir pattern via K8s probe jobs")
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--namespace", default="wang-research-lab")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_submit = sub.add_parser("submit", help="Submit probe jobs")
    p_submit.add_argument("--verified-only", action="store_true")
    p_submit.add_argument("--limit", type=int, default=None)
    p_submit.add_argument("--seed", type=int, default=42)
    p_submit.add_argument("--concurrency", type=int, default=128)
    p_submit.add_argument("--poll-interval", type=int, default=15)
    p_submit.add_argument("--submit-delay", type=float, default=0.1)
    p_submit.add_argument("--dry-run", action="store_true")

    p_collect = sub.add_parser("collect", help="Download S3 results and save locally")
    p_collect.add_argument("--out", default=str(DEFAULT_OUT))
    p_collect.add_argument("--limit", type=int, default=None, help="Sample N results (for debugging)")
    p_collect.add_argument("--seed", type=int, default=42, help="Random seed for sampling (default: 42)")
    p_collect.add_argument("--write-db", action="store_true",
                           help="Write image_workdir=/src/{project} to arvo.db for all ok entries")

    args = parser.parse_args()
    if args.cmd == "submit":
        cmd_submit(args)
    elif args.cmd == "collect":
        cmd_collect(args)


if __name__ == "__main__":
    main()
