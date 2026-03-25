"""Download agent results from S3 and print a summary.

Usage:
    python -m flbench.arvo.agent.collect --summary
"""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum


class AgentStatus(str, Enum):
    SUCCESS = "success"
    NO_CHANGES = "no_changes"

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX_FIX = "agent-results/"
RESULTS_PREFIX_CLEAN = "clean-results/"

console = Console()


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _fetch_all_results(s3, prefix: str, workers: int = 32) -> list[dict]:
    paginator = s3.get_paginator("list_objects_v2")
    keys = [
        obj["Key"]
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix)
        for obj in page.get("Contents", [])
    ]

    def _fetch(key: str) -> dict | None:
        body = s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            console.print(f"[yellow][WARN][/yellow] Could not parse {key}: {e}")
            return None

    results = []
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Downloading results…", total=len(keys))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in as_completed(pool.submit(_fetch, k) for k in keys):
                value = future.result()
                if value is not None:
                    results.append(value)
                progress.advance(task)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect ARVO agent results from S3")
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--summary", action="store_true", help="Print a summary table")
    parser.add_argument("--mode", choices=["fix", "clean"], default="fix",
                        help="fix: collect fix-mode results (agent-results/); "
                             "clean: collect clean-mode results (clean-results/)")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required")

    prefix = RESULTS_PREFIX_CLEAN if args.mode == "clean" else RESULTS_PREFIX_FIX
    s3 = _s3_client(args.access_key, args.secret_key)
    results = _fetch_all_results(s3, prefix=prefix, workers=args.workers)

    if not results:
        console.print("No agent results found.")
        return

    def _status(r: dict) -> str:
        # Support both old format (success: bool) and new format (status: str).
        if "status" in r:
            return r["status"]
        return AgentStatus.SUCCESS if r.get("success") else AgentStatus.NO_CHANGES

    counts = {s: sum(1 for r in results if _status(r) == s) for s in AgentStatus}

    if args.summary:
        n_applies = sum(1 for r in results if r.get("patch_applies") is True)
        table = Table(title=f"Agent Results ({len(results)} total)")
        table.add_column("Success", style="green")
        table.add_column("No Changes", style="yellow")
        table.add_column("Patch Applies", style="cyan")
        table.add_row(
            str(counts[AgentStatus.SUCCESS]),
            str(counts[AgentStatus.NO_CHANGES]),
            str(n_applies),
        )
        console.print(table)

        non_success = [r for r in results if _status(r) != AgentStatus.SUCCESS]
        if non_success:
            console.print("\n[bold]Non-success summaries:[/bold]")
            for r in non_success:
                console.print(f"  [{r.get('local_id', '?')}] [{_status(r)}] {r.get('summary', '')}")


if __name__ == "__main__":
    main()
