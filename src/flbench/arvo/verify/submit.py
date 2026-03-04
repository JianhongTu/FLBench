"""Submit K8s patch-verification jobs for unverified ARVO entries.

Usage:
    python -m flbench.arvo.verify.submit \\
        --namespace my-ns --concurrency 64 --limit 300

Credentials are read from the .env file (S3_ACCESS_KEY / S3_SECRET_KEY)
or overridden with --access-key / --secret-key.
"""

import argparse
import json
import os
import subprocess
import time

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

from flbench.arvo import ArvoDB
from flbench.arvo.db import STATUS_ERROR, STATUS_OOM
from .job import make_job_manifest

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX = "results/"


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _presigned_put_url(s3, local_id: int, ttl: int = 86400) -> str:
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{RESULTS_PREFIX}{local_id}.json",
            "ContentType": "application/json",
        },
        ExpiresIn=ttl,
    )


def _apply(manifest: str, dry_run: bool) -> str | None:
    """Apply a manifest via kubectl. Returns error string or None on success."""
    if dry_run:
        console.print(manifest, markup=False)
        console.rule()
        return None
    result = subprocess.run(
        ["kubectl", "create", "-f", "-"],
        input=manifest,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return result.stderr.strip()
    return None


def _count_active_jobs(namespace: str) -> int:
    """Count all arvo-verify pods (all phases, including recently completed).

    Completed pods persist until their TTL expires and still consume quota slots,
    so we count them here to avoid exceeding the namespace pod quota.
    """
    result = subprocess.run(
        [
            "kubectl", "get", "pods",
            "-n", namespace,
            "-l", "app=arvo-verify",
            "--no-headers", "-o", "name",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return 0
    lines = [l for l in result.stdout.strip().splitlines() if l]
    return len(lines)


def _get_oom_killed_ids(namespace: str, seen: set[int]) -> list[int]:
    """Return local_ids of newly OOMKilled arvo-verify pods not already in `seen`."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", "app=arvo-verify", "-o", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
        new_oom = []
        for pod in data.get("items", []):
            for cs in pod.get("status", {}).get("containerStatuses", []):
                if cs.get("state", {}).get("terminated", {}).get("reason") == "OOMKilled":
                    local_id_str = pod["metadata"]["labels"].get("local-id")
                    if local_id_str:
                        local_id = int(local_id_str)
                        if local_id not in seen:
                            new_oom.append(local_id)
        return new_oom
    except (json.JSONDecodeError, KeyError, ValueError):
        return []


def _delete_job(namespace: str, local_id: int) -> None:
    """Delete a K8s job by local_id to free up pod quota slots."""
    subprocess.run(
        ["kubectl", "delete", "job", f"arvo-verify-{local_id}",
         "-n", namespace, "--ignore-not-found"],
        capture_output=True,
        text=True,
    )


_IMAGE_PULL_ERRORS = {"ErrImagePull", "ImagePullBackOff"}


def _get_image_pull_error_ids(namespace: str, seen: set[int]) -> list[int]:
    """Return local_ids of arvo-verify pods stuck in ErrImagePull/ImagePullBackOff."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", "app=arvo-verify", "-o", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
        error_ids = []
        for pod in data.get("items", []):
            is_pull_error = any(
                cs.get("state", {}).get("waiting", {}).get("reason") in _IMAGE_PULL_ERRORS
                for cs in pod.get("status", {}).get("containerStatuses", [])
            )
            if not is_pull_error:
                continue
            local_id_str = pod["metadata"]["labels"].get("local-id")
            if local_id_str:
                local_id = int(local_id_str)
                if local_id not in seen:
                    error_ids.append(local_id)
        return error_ids
    except (json.JSONDecodeError, KeyError, ValueError):
        return []


def _get_failed_pod_ids(namespace: str, seen: set[int]) -> list[int]:
    """Return local_ids of newly failed (non-OOMKilled) arvo-verify pods not in `seen`."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", "app=arvo-verify",
         "--field-selector=status.phase=Failed", "-o", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
        failed_ids = []
        for pod in data.get("items", []):
            is_oom = any(
                cs.get("state", {}).get("terminated", {}).get("reason") == "OOMKilled"
                for cs in pod.get("status", {}).get("containerStatuses", [])
            )
            if is_oom:
                continue
            local_id_str = pod["metadata"]["labels"].get("local-id")
            if local_id_str:
                local_id = int(local_id_str)
                if local_id not in seen:
                    failed_ids.append(local_id)
        return failed_ids
    except (json.JSONDecodeError, KeyError, ValueError):
        return []


def _preview_table(df) -> Table:
    t = Table(title="Jobs to submit", header_style="bold cyan", show_lines=False)
    t.add_column("local_id", style="dim", no_wrap=True)
    t.add_column("patch_url", overflow="fold")
    for _, row in df.head(10).iterrows():
        t.add_row(str(int(row["local_id"])), row["patch_url"])
    if len(df) > 10:
        t.add_row("…", f"({len(df) - 10} more)")
    return t


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Submit ARVO patch verification jobs to K8s"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"), help="S3 access key")
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"), help="S3 secret key")
    parser.add_argument("--namespace", default="wang-research-lab", help="K8s namespace")
    parser.add_argument("--limit", type=int, default=None, help="Max total jobs to submit")
    parser.add_argument("--concurrency", type=int, default=64,
                        help="Max concurrent jobs in the namespace (default: 64)")
    parser.add_argument("--poll-interval", type=int, default=30,
                        help="Seconds between active-job polls when waiting for slots (default: 30)")
    parser.add_argument("--language", default=None, help="Filter by language (e.g. c++)")
    parser.add_argument("--timeout", type=int, default=120, help="PoC run timeout (seconds)")
    parser.add_argument("--dry-run", action="store_true", help="Print manifests, do not apply")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required: pass --access-key/--secret-key or set S3_ACCESS_KEY/S3_SECRET_KEY in .env")

    console.print(Panel.fit(
        "[bold]ARVO Patch Verification — Job Submitter[/bold]",
        border_style="cyan",
    ))

    # 1. Load entries from DB (keep connection open for status writes during submission)
    db = ArvoDB()
    with console.status("Loading pending/error entries from arvo.db…"):
        if args.language:
            df = db.query(
                "SELECT localId, patch_url FROM arvo"
                " WHERE status IN ('pending', 'error') AND language = ?",
                (args.language,),
            )
        else:
            df = db.query("SELECT localId, patch_url FROM arvo WHERE status IN ('pending', 'error')")
        if args.limit:
            df = df.head(args.limit)
        df = df.sample(frac=1).reset_index(drop=True)

    if df.empty:
        console.print("[yellow]No pending or error entries found.[/yellow]")
        return

    concurrency = args.concurrency

    # 2. Show preview and confirm
    console.print(_preview_table(df))
    console.print(
        f"  Namespace  : [bold]{args.namespace}[/bold]\n"
        f"  Total jobs : [bold]{len(df)}[/bold]\n"
        f"  Concurrency: [bold]{concurrency}[/bold]\n"
        f"  PoC timeout: [bold]{args.timeout}s[/bold]\n"
        f"  Dry run    : [bold]{args.dry_run}[/bold]"
    )

    if not args.dry_run and not Confirm.ask(f"\nSubmit [bold]{len(df)}[/bold] job(s)?"):
        console.print("[yellow]Aborted.[/yellow]")
        return

    # 4. Connect to S3
    with console.status("Connecting to S3…"):
        s3 = _s3_client(args.access_key, args.secret_key)

    # 5. Rolling submission: fill up to `concurrency` slots, poll until slots free, repeat
    rows = list(df.iterrows())
    total = len(rows)
    idx = submitted = errors = oom_count = failed_count = image_pull_count = 0
    seen_oom: set[int] = set()
    seen_failed: set[int] = set()
    seen_image_pull: set[int] = set()

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    with progress:
        task = progress.add_task("Submitting jobs…", total=total)

        while idx < total:
            # Check for newly OOMKilled pods each poll cycle
            for oom_id in _get_oom_killed_ids(args.namespace, seen_oom):
                console.print(f"[red][OOMKilled][/red] local_id={oom_id}")
                db.set_status(oom_id, STATUS_OOM)
                _delete_job(args.namespace, oom_id)
                seen_oom.add(oom_id)
                oom_count += 1

            # Clean up failed pods (result already uploaded to S3 by the job)
            for failed_id in _get_failed_pod_ids(args.namespace, seen_failed | seen_oom):
                console.print(f"[yellow][FAILED][/yellow] local_id={failed_id}, deleting job")
                _delete_job(args.namespace, failed_id)
                seen_failed.add(failed_id)
                failed_count += 1

            # Clean up pods stuck on image pull errors
            seen_all = seen_image_pull | seen_oom | seen_failed
            for ip_id in _get_image_pull_error_ids(args.namespace, seen_all):
                console.print(f"[red][ImagePullError][/red] local_id={ip_id}")
                db.set_status(ip_id, STATUS_ERROR)
                _delete_job(args.namespace, ip_id)
                seen_image_pull.add(ip_id)
                image_pull_count += 1

            active = _count_active_jobs(args.namespace)
            slots = concurrency - active

            if slots <= 0:
                progress.tasks[task].description = (
                    f"Waiting for slots… ({active} active)"
                )
                time.sleep(args.poll_interval)
                continue

            progress.tasks[task].description = "Submitting jobs…"
            batch = rows[idx: idx + slots]
            for _, row in batch:
                local_id = int(row["local_id"])
                presigned_url = _presigned_put_url(s3, local_id)
                manifest = make_job_manifest(
                    local_id=local_id,
                    patch_url=row["patch_url"],
                    presigned_url=presigned_url,
                    namespace=args.namespace,
                    timeout=args.timeout,
                )
                err = _apply(manifest, args.dry_run)
                if err:
                    console.print(f"[red][ERROR][/red] {local_id}: {err}")
                    db.set_status(local_id, STATUS_ERROR)
                    errors += 1
                else:
                    submitted += 1
                idx += 1
                progress.advance(task)

    db.close()

    # 6. Summary
    label = "Would submit" if args.dry_run else "Submitted"
    style = "green" if not errors else "yellow"
    console.print(
        f"\n[{style}]{label} {submitted} job(s)[/{style}]"
        + (f"  [red]{errors} error(s)[/red]" if errors else "")
        + (f"  [red]{oom_count} OOMKilled[/red]" if oom_count else "")
        + (f"  [yellow]{failed_count} failed (cleaned)[/yellow]" if failed_count else "")
        + (f"  [red]{image_pull_count} image-pull error(s)[/red]" if image_pull_count else "")
    )


if __name__ == "__main__":
    main()
