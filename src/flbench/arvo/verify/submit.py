"""Submit K8s jobs for ARVO patch verification or source extraction.

Modes
-----
verify (default)
    Run the 6-step patch verification pipeline for pending/error entries.

    python -m flbench.arvo.verify.submit \\
        --namespace my-ns --concurrency 64 --limit 300

extract-source
    Tar /src from the vulnerable Docker image and upload to S3 (sources/<id>.tar.gz).
    Targets entries with status 'failed:patch_apply'.

    python -m flbench.arvo.verify.submit --mode extract-source \\
        --namespace my-ns --language c++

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
from .job import make_agent_verify_manifest, make_clean_verify_manifest, make_final_verify_manifest, make_job_manifest, make_source_extract_manifest

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX = "results/"
SOURCES_PREFIX = "sources/"
AGENT_PATCHES_PREFIX = "agent-patches/"
AGENT_VERIFY_RESULTS_PREFIX = "agent-verify-results/"
VERIFIED_PATCHES_PREFIX = "verified-patches/"
FINAL_VERIFY_RESULTS_PREFIX = "final-verify-results/"
CLEAN_PATCHES_PREFIX = "clean-patches/"
CLEAN_VERIFY_RESULTS_PREFIX = "clean-verify-results/"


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


def _presigned_get_agent_patch_url(s3, local_id: int, ttl: int = 86400 * 7) -> str:
    """Return a presigned GET URL for the agent patch (7-day TTL by default)."""
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": f"{AGENT_PATCHES_PREFIX}{local_id}.diff"},
        ExpiresIn=ttl,
    )


def _presigned_put_agent_verify_result_url(s3, local_id: int, ttl: int = 86400) -> str:
    """Return a presigned PUT URL for the agent-patch verification result."""
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{AGENT_VERIFY_RESULTS_PREFIX}{local_id}.json",
            "ContentType": "application/json",
        },
        ExpiresIn=ttl,
    )


def _existing_agent_patch_ids(s3) -> set[int]:
    """Return local_ids that have an agent patch file in S3."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=AGENT_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(AGENT_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _existing_agent_verify_result_ids(s3) -> set[int]:
    """Return local_ids that already have an agent-verify result in S3 (to skip re-runs)."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=AGENT_VERIFY_RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(AGENT_VERIFY_RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _presigned_get_verified_patch_url(s3, local_id: int, ttl: int = 86400 * 7) -> str:
    """Return a presigned GET URL for the final verified patch (7-day TTL by default)."""
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": f"{VERIFIED_PATCHES_PREFIX}{local_id}.diff"},
        ExpiresIn=ttl,
    )


def _presigned_put_final_verify_result_url(s3, local_id: int, ttl: int = 86400) -> str:
    """Return a presigned PUT URL for the final verification result."""
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{FINAL_VERIFY_RESULTS_PREFIX}{local_id}.json",
            "ContentType": "application/json",
        },
        ExpiresIn=ttl,
    )


def _existing_final_verify_result_ids(s3) -> set[int]:
    """Return local_ids that already have a final-verify result in S3 (to skip re-runs)."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=FINAL_VERIFY_RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(FINAL_VERIFY_RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _existing_verified_patch_ids(s3) -> set[int]:
    """Return local_ids that have a patch file in verified-patches/ in S3."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=VERIFIED_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(VERIFIED_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _presigned_get_clean_patch_url(s3, local_id: int, ttl: int = 86400 * 7) -> str:
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": f"{CLEAN_PATCHES_PREFIX}{local_id}.diff"},
        ExpiresIn=ttl,
    )


def _presigned_put_clean_verify_result_url(s3, local_id: int, ttl: int = 86400) -> str:
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{CLEAN_VERIFY_RESULTS_PREFIX}{local_id}.json",
            "ContentType": "application/json",
        },
        ExpiresIn=ttl,
    )


def _existing_clean_patch_ids(s3) -> set[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=CLEAN_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(CLEAN_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _existing_clean_verify_result_ids(s3) -> set[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=CLEAN_VERIFY_RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(CLEAN_VERIFY_RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _presigned_put_source_url(s3, local_id: int, ttl: int = 86400) -> str:
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{SOURCES_PREFIX}{local_id}.tar.gz",
            "ContentType": "application/gzip",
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


def _count_active_jobs(namespace: str, app_label: str = "arvo-verify") -> int:
    """Count all pods for the given app label (all phases, including recently completed).

    Completed pods persist until their TTL expires and still consume quota slots,
    so we count them here to avoid exceeding the namespace pod quota.
    """
    result = subprocess.run(
        [
            "kubectl", "get", "pods",
            "-n", namespace,
            "-l", f"app={app_label}",
            "--no-headers", "-o", "name",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return 0
    lines = [l for l in result.stdout.strip().splitlines() if l]
    return len(lines)


def _get_oom_killed_ids(namespace: str, seen: set[int], app_label: str = "arvo-verify") -> list[int]:
    """Return local_ids of newly OOMKilled pods not already in `seen`."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={app_label}", "-o", "json"],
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


def _delete_job(namespace: str, local_id: int, job_prefix: str = "arvo-verify") -> None:
    """Delete a K8s job by local_id to free up pod quota slots."""
    subprocess.run(
        ["kubectl", "delete", "job", f"{job_prefix}-{local_id}",
         "-n", namespace, "--ignore-not-found"],
        capture_output=True,
        text=True,
    )


_IMAGE_PULL_ERRORS = {"ErrImagePull", "ImagePullBackOff"}


def _get_image_pull_error_ids(namespace: str, seen: set[int], app_label: str = "arvo-verify") -> list[int]:
    """Return local_ids of pods stuck in ErrImagePull/ImagePullBackOff."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={app_label}", "-o", "json"],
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


def _get_failed_pod_ids(namespace: str, seen: set[int], app_label: str = "arvo-verify") -> list[int]:
    """Return local_ids of newly failed (non-OOMKilled) pods not in `seen`."""
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={app_label}",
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
    parser.add_argument("--seed", type=int, default=42,
                        help="Random seed for deterministic sampling (default: 42)")
    parser.add_argument("--concurrency", type=int, default=64,
                        help="Max concurrent jobs in the namespace (default: 64)")
    parser.add_argument("--poll-interval", type=int, default=30,
                        help="Seconds between active-job polls when waiting for slots (default: 30)")
    parser.add_argument("--language", default=None, help="Filter by language (e.g. c++)")
    parser.add_argument("--timeout", type=int, default=120, help="PoC run timeout (seconds)")
    parser.add_argument("--submit-delay", type=float, default=0.3,
                        help="Seconds between kubectl create calls to avoid API server overload (default: 0.3)")
    parser.add_argument("--dry-run", action="store_true", help="Print manifests, do not apply")
    parser.add_argument(
        "--mode", choices=["verify", "extract-source", "verify-agent", "verify-final", "verify-clean"], default="verify",
        help="verify: run patch verification pipeline (default); "
             "extract-source: tar /src from failed:patch_apply images and upload to S3; "
             "verify-agent: run verification on agent-generated patches from S3; "
             "verify-final: re-verify all success entries using curated patches from verified-patches/ in S3; "
             "verify-clean: verify LLM-cleaned patches from clean-patches/ in S3",
    )
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required: pass --access-key/--secret-key or set S3_ACCESS_KEY/S3_SECRET_KEY in .env")

    extract_mode = args.mode == "extract-source"
    agent_verify_mode = args.mode == "verify-agent"
    final_verify_mode = args.mode == "verify-final"
    clean_verify_mode = args.mode == "verify-clean"
    if extract_mode:
        app_label = "arvo-extract"
    elif agent_verify_mode:
        app_label = "arvo-verify-agent"
    elif final_verify_mode:
        app_label = "arvo-verify-final"
    elif clean_verify_mode:
        app_label = "arvo-verify-clean"
    else:
        app_label = "arvo-verify"
    job_prefix = app_label

    if extract_mode:
        title = "[bold]ARVO Source Extraction — Job Submitter[/bold]"
    elif agent_verify_mode:
        title = "[bold]ARVO Agent Patch Verification — Job Submitter[/bold]"
    elif final_verify_mode:
        title = "[bold]ARVO Final Verification — Job Submitter[/bold]"
    elif clean_verify_mode:
        title = "[bold]ARVO Clean Patch Verification — Job Submitter[/bold]"
    else:
        title = "[bold]ARVO Patch Verification — Job Submitter[/bold]"
    console.print(Panel.fit(title, border_style="cyan"))

    # 1. Load entries from DB (keep connection open for status writes during submission)
    db = ArvoDB()
    with console.status("Loading entries from arvo.db…"):
        if extract_mode:
            sql = "SELECT localId, patch_url, repo_addr, project FROM arvo WHERE status = 'failed:patch_apply'"
            params = ()
            if args.language:
                sql += " AND language = ?"
                params = (args.language,)
            df = db.query(sql, params)
        elif agent_verify_mode:
            sql = "SELECT localId, patch_url, project FROM arvo WHERE status = 'failed:patch_apply'"
            params = ()
            if args.language:
                sql += " AND language = ?"
                params = (args.language,)
            df = db.query(sql, params)
        elif final_verify_mode:
            sql = "SELECT localId, patch_url, project FROM arvo WHERE status = 'success'"
            params = ()
            if args.language:
                sql += " AND language = ?"
                params = (args.language,)
            df = db.query(sql, params)
        elif clean_verify_mode:
            sql = "SELECT localId, patch_url, project FROM arvo WHERE status = 'success'"
            params = ()
            if args.language:
                sql += " AND language = ?"
                params = (args.language,)
            df = db.query(sql, params)
        elif args.language:
            df = db.query(
                "SELECT localId, patch_url, project FROM arvo"
                " WHERE status IN ('pending', 'error') AND language = ?",
                (args.language,),
            )
        else:
            df = db.query("SELECT localId, patch_url, project FROM arvo WHERE status IN ('pending', 'error')")

    # For verify-agent: cross-reference with S3 to keep only entries with an agent patch,
    # and skip entries already verified.
    if agent_verify_mode:
        with console.status("Checking S3 for agent patches and existing results…"):
            s3_early = _s3_client(args.access_key, args.secret_key)
            patch_ids = _existing_agent_patch_ids(s3_early)
            done_ids = _existing_agent_verify_result_ids(s3_early)
        before = len(df)
        df = df[df["local_id"].isin(patch_ids) & ~df["local_id"].isin(done_ids)].reset_index(drop=True)
        console.print(
            f"  Agent patches in S3 : [cyan]{len(patch_ids)}[/cyan]\n"
            f"  Already verified    : [cyan]{len(done_ids)}[/cyan]\n"
            f"  Eligible to submit  : [cyan]{len(df)}[/cyan] "
            f"(of {before} failed:patch_apply)"
        )

    # For verify-final: cross-reference with S3 to keep only entries with a verified patch,
    # and skip entries already run.
    if final_verify_mode:
        with console.status("Checking S3 for verified patches and existing final-verify results…"):
            s3_early = _s3_client(args.access_key, args.secret_key)
            patch_ids = _existing_verified_patch_ids(s3_early)
            done_ids = _existing_final_verify_result_ids(s3_early)
        before = len(df)
        df = df[df["local_id"].isin(patch_ids) & ~df["local_id"].isin(done_ids)].reset_index(drop=True)
        console.print(
            f"  Verified patches in S3 : [cyan]{len(patch_ids)}[/cyan]\n"
            f"  Already run            : [cyan]{len(done_ids)}[/cyan]\n"
            f"  Eligible to submit     : [cyan]{len(df)}[/cyan] "
            f"(of {before} success)"
        )

    # For verify-clean: cross-reference with S3 to keep only entries with a clean patch,
    # and skip entries already run.
    if clean_verify_mode:
        with console.status("Checking S3 for clean patches and existing clean-verify results…"):
            s3_early = _s3_client(args.access_key, args.secret_key)
            patch_ids = _existing_clean_patch_ids(s3_early)
            done_ids = _existing_clean_verify_result_ids(s3_early)
        before = len(df)
        df = df[df["local_id"].isin(patch_ids) & ~df["local_id"].isin(done_ids)].reset_index(drop=True)
        console.print(
            f"  Clean patches in S3 : [cyan]{len(patch_ids)}[/cyan]\n"
            f"  Already run         : [cyan]{len(done_ids)}[/cyan]\n"
            f"  Eligible to submit  : [cyan]{len(df)}[/cyan] "
            f"(of {before} success)"
        )

    with console.status("Sampling entries…"):
        n = min(args.limit, len(df)) if args.limit else len(df)
        df = df.sample(n=n, random_state=args.seed).reset_index(drop=True)

    if df.empty:
        console.print("[yellow]No matching entries found.[/yellow]")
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
        s3 = s3_early if (agent_verify_mode or final_verify_mode) else _s3_client(args.access_key, args.secret_key)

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
            for oom_id in _get_oom_killed_ids(args.namespace, seen_oom, app_label):
                console.print(f"[red][OOMKilled][/red] local_id={oom_id}")
                if not extract_mode and not agent_verify_mode and not final_verify_mode and not clean_verify_mode:
                    db.set_status(oom_id, STATUS_OOM)
                _delete_job(args.namespace, oom_id, job_prefix)
                seen_oom.add(oom_id)
                oom_count += 1

            # Clean up failed pods (result already uploaded to S3 by the job)
            for failed_id in _get_failed_pod_ids(args.namespace, seen_failed | seen_oom, app_label):
                console.print(f"[yellow][FAILED][/yellow] local_id={failed_id}, deleting job")
                _delete_job(args.namespace, failed_id, job_prefix)
                seen_failed.add(failed_id)
                failed_count += 1

            # Clean up pods stuck on image pull errors
            seen_all = seen_image_pull | seen_oom | seen_failed
            for ip_id in _get_image_pull_error_ids(args.namespace, seen_all, app_label):
                console.print(f"[red][ImagePullError][/red] local_id={ip_id}")
                if not extract_mode and not agent_verify_mode and not final_verify_mode and not clean_verify_mode:
                    db.set_status(ip_id, STATUS_ERROR)
                _delete_job(args.namespace, ip_id, job_prefix)
                seen_image_pull.add(ip_id)
                image_pull_count += 1

            active = _count_active_jobs(args.namespace, app_label)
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
                if extract_mode:
                    presigned_url = _presigned_put_source_url(s3, local_id)
                    manifest = make_source_extract_manifest(
                        local_id=local_id,
                        presigned_url=presigned_url,
                        repo_addr=row["repo_addr"],
                        namespace=args.namespace,
                    )
                elif agent_verify_mode:
                    patch_download_url = _presigned_get_agent_patch_url(s3, local_id)
                    presigned_url = _presigned_put_agent_verify_result_url(s3, local_id)
                    manifest = make_agent_verify_manifest(
                        local_id=local_id,
                        patch_download_url=patch_download_url,
                        presigned_url=presigned_url,
                        namespace=args.namespace,
                        timeout=args.timeout,
                        project=row.get("project", "") or "",
                    )
                elif final_verify_mode:
                    patch_download_url = _presigned_get_verified_patch_url(s3, local_id)
                    presigned_url = _presigned_put_final_verify_result_url(s3, local_id)
                    manifest = make_final_verify_manifest(
                        local_id=local_id,
                        patch_download_url=patch_download_url,
                        presigned_url=presigned_url,
                        namespace=args.namespace,
                        timeout=args.timeout,
                        project=row.get("project", "") or "",
                    )
                elif clean_verify_mode:
                    patch_download_url = _presigned_get_clean_patch_url(s3, local_id)
                    presigned_url = _presigned_put_clean_verify_result_url(s3, local_id)
                    manifest = make_clean_verify_manifest(
                        local_id=local_id,
                        patch_download_url=patch_download_url,
                        presigned_url=presigned_url,
                        namespace=args.namespace,
                        timeout=args.timeout,
                        project=row.get("project", "") or "",
                    )
                else:
                    presigned_url = _presigned_put_url(s3, local_id)
                    manifest = make_job_manifest(
                        local_id=local_id,
                        patch_url=row["patch_url"],
                        presigned_url=presigned_url,
                        namespace=args.namespace,
                        timeout=args.timeout,
                        project=row.get("project", "") or "",
                    )
                err = _apply(manifest, args.dry_run)
                if err:
                    console.print(f"[red][ERROR][/red] {local_id}: {err}")
                    if not extract_mode and not agent_verify_mode and not final_verify_mode and not clean_verify_mode:
                        db.set_status(local_id, STATUS_ERROR)
                    errors += 1
                else:
                    submitted += 1
                idx += 1
                progress.advance(task)
                if args.submit_delay and not args.dry_run:
                    time.sleep(args.submit_delay)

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
