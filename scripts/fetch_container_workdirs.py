"""Fetch the correct git root for every ARVO container image and save to arvo.db.

Each ARVO image may have:
  - WORKDIR = /src/projectname  (git repo directly at WORKDIR)
  - WORKDIR = /src              (non-git parent containing multiple repos)

For each entry, a lightweight K8s probe pod runs inside the ARVO image, finds all
git repos + their remote URLs, and uploads a JSON result to S3.  A separate
collect step downloads results, resolves the correct repo via remote URL matching
against arvo.db's repo_addr, and writes image_workdir to the DB.

Usage:
    # Submit probe jobs for all entries with image_workdir IS NULL
    python scripts/fetch_container_workdirs.py submit

    # Collect results from S3 and update arvo.db
    python scripts/fetch_container_workdirs.py collect

    # Submit only verified entries (faster, highest priority)
    python scripts/fetch_container_workdirs.py submit --verified-only

    # Debug subset
    python scripts/fetch_container_workdirs.py submit --limit 10
"""

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import boto3
import pandas as pd
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from flbench.arvo import ArvoDB

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
WORKDIR_RESULTS_PREFIX = "workdir-results/"

_PROBE_SCRIPT = r"""
set -eu
(
  if [ -d "$PWD/.git" ]; then
    echo "WORKDIR:$PWD"
  else
    for gitdir in $(find /src -name ".git" -maxdepth 5 -type d 2>/dev/null); do
      repo=$(dirname "$gitdir")
      remote=$(git -C "$repo" remote get-url origin 2>/dev/null || true)
      echo "REPO:$repo:$remote"
    done
  fi
) | python3 -c "
import sys, json, os, urllib.request
lines = sys.stdin.read().strip().splitlines()
data = {'workdir': None, 'candidates': []}
for line in lines:
    if line.startswith('WORKDIR:'):
        data['workdir'] = line[8:]
    elif line.startswith('REPO:'):
        rest = line[5:]
        path, _, remote = rest.partition(':')
        data['candidates'].append({'path': path, 'remote': remote})
body = json.dumps(data).encode()
url = os.environ['RESULT_URL']
req = urllib.request.Request(url, data=body, method='PUT')
req.add_header('Content-Type', 'application/json')
urllib.request.urlopen(req, timeout=30)
print('uploaded ok')
"
"""

_JOB_TEMPLATE = """\
apiVersion: batch/v1
kind: Job
metadata:
  name: arvo-workdir-{local_id}
  namespace: {namespace}
  labels:
    app: arvo-workdir-probe
    local-id: "{local_id}"
spec:
  backoffLimit: 1
  ttlSecondsAfterFinished: 300
  template:
    metadata:
      labels:
        app: arvo-workdir-probe
        local-id: "{local_id}"
    spec:
      containers:
      - name: probe
        image: n132/arvo:{local_id}-vul
        command: ["/bin/bash", "-c"]
        args:
        - |
{probe_script}
        env:
        - name: RESULT_URL
          value: "{result_url}"
        resources:
          requests:
            memory: "256Mi"
            cpu: "100m"
          limits:
            memory: "512Mi"
            cpu: "500m"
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
    key = f"{WORKDIR_RESULTS_PREFIX}{local_id}.json"
    return s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": "application/json"},
        ExpiresIn=86400,
    )


def _existing_result_ids(s3) -> set[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=WORKDIR_RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(WORKDIR_RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _count_active(namespace: str) -> int:
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", "app=arvo-workdir-probe",
         "--no-headers", "-o", "custom-columns=STATUS:.status.phase"],
        capture_output=True, text=True,
    )
    return sum(1 for line in result.stdout.splitlines() if line.strip() in ("Pending", "Running"))


def _make_manifest(local_id: int, result_url: str, namespace: str) -> str:
    indented = "\n".join("          " + line for line in _PROBE_SCRIPT.splitlines())
    return (
        _JOB_TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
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


def _normalize_url(url: str) -> str:
    """Normalize a git remote URL for comparison (strip .git, lowercase, drop protocol)."""
    url = url.lower().strip()
    url = re.sub(r'^https?://', '', url)
    url = re.sub(r'^git://', '', url)
    url = re.sub(r'^git@([^:]+):', r'\1/', url)
    url = url.rstrip('/')
    url = re.sub(r'\.git$', '', url)
    return url


def cmd_submit(args) -> None:
    access_key = args.access_key or os.getenv("S3_ACCESS_KEY")
    secret_key = args.secret_key or os.getenv("S3_SECRET_KEY")
    if not access_key or not secret_key:
        console.print("[red]S3 credentials required[/red]")
        sys.exit(1)

    s3 = _s3_client(access_key, secret_key)
    db = ArvoDB()

    if args.verified_only:
        df = db.query("SELECT localId FROM arvo WHERE verified = 1 AND image_workdir IS NULL")
    else:
        df = db.query("SELECT localId FROM arvo WHERE image_workdir IS NULL")
    db.close()

    with console.status("Checking existing S3 results…"):
        done_ids = _existing_result_ids(s3)

    ids = [lid for lid in df["local_id"].tolist() if lid not in done_ids]

    if args.limit:
        import random
        ids = random.Random(args.seed).sample(ids, min(args.limit, len(ids)))

    console.print(
        f"[bold]{len(df)}[/bold] entries need workdir, "
        f"[cyan]{len(done_ids)}[/cyan] already in S3, "
        f"[bold]{len(ids)}[/bold] to submit."
    )

    preview = Table(title=f"Probe jobs (showing up to 10 of {len(ids)})")
    preview.add_column("ARVO ID", style="cyan")
    for lid in ids[:10]:
        preview.add_row(str(lid))
    console.print(preview)

    if not args.dry_run and not Confirm.ask("Submit?"):
        return

    idx = 0
    submitted = errors = 0
    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Submitting probe jobs…", total=len(ids))
        while idx < len(ids):
            active = _count_active(args.namespace)
            slots = args.concurrency - active
            if slots <= 0:
                progress.tasks[task].description = f"Waiting (active={active})…"
                time.sleep(args.poll_interval)
                continue

            progress.tasks[task].description = "Submitting probe jobs…"
            for local_id in ids[idx: idx + slots]:
                result_url = _presigned_put(s3, local_id)
                manifest = _make_manifest(local_id, result_url, args.namespace)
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
    import json

    access_key = args.access_key or os.getenv("S3_ACCESS_KEY")
    secret_key = args.secret_key or os.getenv("S3_SECRET_KEY")
    if not access_key or not secret_key:
        console.print("[red]S3 credentials required[/red]")
        sys.exit(1)

    s3 = _s3_client(access_key, secret_key)
    db = ArvoDB()
    repo_df = db.query("SELECT localId, repo_addr, project FROM arvo")
    repo_map = {int(row["local_id"]): row["repo_addr"] for _, row in repo_df.iterrows() if row["repo_addr"]}
    project_map = {int(row["local_id"]): row["project"] for _, row in repo_df.iterrows() if row["project"]}

    with console.status("Listing S3 results…"):
        result_ids = _existing_result_ids(s3)
    console.print(f"Found [bold]{len(result_ids)}[/bold] results in S3.")

    workdirs: dict[int, str | None] = {}
    unresolved = 0
    pattern_matches = 0
    pattern_mismatches: list[tuple[int, str, str]] = []  # (local_id, expected, actual)

    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Collecting…", total=len(result_ids))
        for local_id in result_ids:
            try:
                obj = s3.get_object(Bucket=S3_BUCKET, Key=f"{WORKDIR_RESULTS_PREFIX}{local_id}.json")
                data = json.loads(obj["Body"].read())
            except Exception as e:
                console.print(f"[yellow][WARN][/yellow] {local_id}: {e}")
                progress.advance(task)
                continue

            if data.get("workdir"):
                # WORKDIR was already a git repo
                workdirs[local_id] = data["workdir"]
            else:
                candidates = data.get("candidates", [])
                repo_addr = repo_map.get(local_id, "")
                norm_repo = _normalize_url(repo_addr) if repo_addr else ""

                resolved = None
                for c in candidates:
                    if norm_repo and _normalize_url(c.get("remote", "")) == norm_repo:
                        resolved = c["path"]
                        break
                if resolved is None and candidates:
                    # No remote URL match — take first candidate (last resort)
                    resolved = candidates[0]["path"]
                    unresolved += 1

                workdirs[local_id] = resolved

            # Verify against /src/{project} pattern
            resolved_workdir = workdirs.get(local_id)
            project = project_map.get(local_id, "")
            if resolved_workdir and project:
                expected = f"/src/{project}"
                if resolved_workdir == expected:
                    pattern_matches += 1
                else:
                    pattern_mismatches.append((local_id, expected, resolved_workdir))

            progress.advance(task)

    db.bulk_set_image_workdirs(workdirs)
    db.close()

    found = sum(1 for v in workdirs.values() if v)
    total_checked = pattern_matches + len(pattern_mismatches)
    match_pct = 100 * pattern_matches / total_checked if total_checked else 0
    console.print(Panel(
        f"Saved: [green]{found}[/green]  "
        f"Unresolved (fallback used): [yellow]{unresolved}[/yellow]  "
        f"Failed: [red]{len(result_ids) - len(workdirs)}[/red]\n"
        f"Pattern /src/{{project}} match: [green]{pattern_matches}[/green]/{total_checked} ({match_pct:.1f}%)",
        title="Collect Done",
    ))

    if pattern_mismatches:
        mismatch_table = Table(title=f"Pattern mismatches (showing up to 20 of {len(pattern_mismatches)})")
        mismatch_table.add_column("ARVO ID", style="cyan")
        mismatch_table.add_column("Expected", style="yellow")
        mismatch_table.add_column("Actual", style="green")
        for lid, expected, actual in pattern_mismatches[:20]:
            mismatch_table.add_row(str(lid), expected, actual)
        console.print(mismatch_table)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch ARVO container workdirs via K8s probe jobs")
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

    p_collect = sub.add_parser("collect", help="Download S3 results and update arvo.db")

    args = parser.parse_args()
    if args.cmd == "submit":
        cmd_submit(args)
    elif args.cmd == "collect":
        cmd_collect(args)


if __name__ == "__main__":
    main()
