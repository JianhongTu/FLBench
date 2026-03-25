"""Upload deduplicated clean patches from clean_patches/ to S3 under clean-patches/.

Only the entries listed in clean_patches/results.json (after deduplication) are
uploaded — duplicates are not re-uploaded under their dropped local_ids.

Usage:
    python scripts/upload_clean_patches.py
    python scripts/upload_clean_patches.py --dry-run
"""

import argparse
import json
import os
import pathlib
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
from botocore.client import Config
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

load_dotenv()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
CLEAN_PATCHES_PREFIX = "clean-patches/"

REPO_ROOT = pathlib.Path(__file__).parents[1]
CLEAN_DIR = REPO_ROOT / "clean_patches"
RESULTS_JSON = CLEAN_DIR / "results.json"

console = Console()


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _existing_keys(s3) -> set[str]:
    paginator = s3.get_paginator("list_objects_v2")
    return {
        obj["Key"]
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=CLEAN_PATCHES_PREFIX)
        for obj in page.get("Contents", [])
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload clean patches to S3")
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required (or set S3_ACCESS_KEY/S3_SECRET_KEY in .env)")

    results = json.loads(RESULTS_JSON.read_text())
    local_ids = [entry["local_id"] for entry in results["entries"]]
    console.print(f"Entries to upload (deduplicated): [bold]{len(local_ids)}[/bold]")

    s3 = _s3_client(args.access_key, args.secret_key)
    with console.status("Checking existing S3 keys…"):
        existing = _existing_keys(s3)
    already = sum(1 for i in local_ids if f"{CLEAN_PATCHES_PREFIX}{i}.diff" in existing)
    if already:
        console.print(f"[dim]{already} already uploaded — skipping.[/dim]")

    to_upload = [i for i in local_ids if f"{CLEAN_PATCHES_PREFIX}{i}.diff" not in existing]
    if not to_upload:
        console.print("[green]All patches already in S3.[/green]")
        return

    def _upload(local_id: int) -> int:
        diff_path = CLEAN_DIR / f"{local_id}.diff"
        if not diff_path.exists():
            raise FileNotFoundError(f"{diff_path} not found")
        if not args.dry_run:
            s3.put_object(
                Bucket=S3_BUCKET,
                Key=f"{CLEAN_PATCHES_PREFIX}{local_id}.diff",
                Body=diff_path.read_bytes(),
                ContentType="text/plain",
            )
        return local_id

    success = errors = 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Uploading…", total=len(to_upload))
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(_upload, i): i for i in to_upload}
            for fut in as_completed(futures):
                try:
                    fut.result()
                    success += 1
                except Exception as e:
                    console.print(f"[red][ERROR][/red] {futures[fut]}: {e}")
                    errors += 1
                progress.advance(task)

    label = "Would upload" if args.dry_run else "Uploaded"
    console.print(f"\n{label}: [bold]{success}[/bold]  errors: [bold]{errors}[/bold]")


if __name__ == "__main__":
    main()
