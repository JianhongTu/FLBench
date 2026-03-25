"""Download verification results from S3 and update arvo.db.

Usage:
    python -m flbench.arvo.verify.collect --summary

Credentials are read from the .env file (S3_ACCESS_KEY / S3_SECRET_KEY)
or overridden with --access-key / --secret-key.
"""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

from flbench.arvo import ArvoDB

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX = "results/"
AGENT_VERIFY_RESULTS_PREFIX = "agent-verify-results/"
FINAL_VERIFY_RESULTS_PREFIX = "final-verify-results/"
CLEAN_VERIFY_RESULTS_PREFIX = "clean-verify-results/"


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _fetch_all_results(s3, workers: int = 32, prefix: str = RESULTS_PREFIX) -> list[dict]:
    """Download every result JSON from the given S3 prefix in parallel."""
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
            print(f"[WARN] Could not parse {key}: {e}")
            return None

    results = []
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Downloading results…", total=len(keys))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for result in as_completed(pool.submit(_fetch, k) for k in keys):
                value = result.result()
                if value is not None:
                    results.append(value)
                progress.advance(task)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pull S3 verification results and update arvo.db"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"), help="S3 access key")
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"), help="S3 secret key")
    parser.add_argument(
        "--summary", action="store_true",
        help="Print per-status breakdown"
    )
    parser.add_argument("--workers", type=int, default=32,
                        help="Parallel download threads (default: 32)")
    parser.add_argument("--csv", default=None, metavar="PATH",
                        help="Write instance_id,status CSV to this file (verify-final only)")
    parser.add_argument(
        "--mode", choices=["verify", "verify-agent", "verify-final", "verify-clean"], default="verify",
        help="verify: read results/ and update all statuses (default); "
             "verify-agent: read agent-verify-results/ and only promote verified entries to success; "
             "verify-final: read final-verify-results/ and print a summary (no DB writes); "
             "verify-clean: read clean-verify-results/ and print a summary (no DB writes)",
    )
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required: pass --access-key/--secret-key or set S3_ACCESS_KEY/S3_SECRET_KEY in .env")

    s3 = _s3_client(args.access_key, args.secret_key)

    if args.mode == "verify-agent":
        prefix = AGENT_VERIFY_RESULTS_PREFIX
        results = _fetch_all_results(s3, workers=args.workers, prefix=prefix)
        print(f"Downloaded {len(results)} agent-verify result(s) from S3.")
        # Only promote entries that passed verification; leave failures as-is in the DB.
        successes = [r for r in results if r.get("verified")]
        with ArvoDB() as db:
            for r in successes:
                db.set_status(int(r["local_id"]), "success")
        print(f"\narvo.db updated — {len(successes)} of {len(results)} agent-verified entries promoted to success.")
        if args.summary:
            n_failed = len(results) - len(successes)
            print(f"  success  {len(successes)}")
            print(f"  failed   {n_failed}")
    elif args.mode in ("verify-final", "verify-clean"):
        prefix = FINAL_VERIFY_RESULTS_PREFIX if args.mode == "verify-final" else CLEAN_VERIFY_RESULTS_PREFIX
        label = "final" if args.mode == "verify-final" else "clean"
        results = _fetch_all_results(s3, workers=args.workers, prefix=prefix)
        print(f"Downloaded {len(results)} {label}-verify result(s) from S3.")
        successes = [r for r in results if r.get("verified")]
        failures = [r for r in results if not r.get("verified")]
        print(f"\n{label.capitalize()} verification: {len(successes)} passed, {len(failures)} failed (arvo.db unchanged).")
        if args.summary:
            from collections import Counter
            step_counts = Counter(r.get("failed_step") for r in failures)
            print("\nFailure breakdown:")
            for step, count in step_counts.most_common():
                print(f"  {step or 'unknown':<30} {count}")
        if args.csv:
            import csv
            rows = sorted(results, key=lambda r: int(r["local_id"]))
            with open(args.csv, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["instance_id", "status", "compile_time_seconds"])
                for r in rows:
                    status = "success" if r.get("verified") else f"failed:{r['failed_step']}" if r.get("failed_step") else "error"
                    writer.writerow([int(r["local_id"]), status, r.get("compile_time_seconds", "")])
            print(f"\nCSV written to {args.csv} ({len(rows)} rows)")
    else:
        results = _fetch_all_results(s3, workers=args.workers)
        print(f"Downloaded {len(results)} result(s) from S3.")
        with ArvoDB() as db:
            counts = db.update_results(results)
        print(f"\narvo.db updated — {len(results)} result(s) written.")
        if args.summary:
            print("\nStatus breakdown:")
            for status, count in sorted(counts.items(), key=lambda x: -x[1]):
                print(f"  {status:<30} {count}")


if __name__ == "__main__":
    main()
