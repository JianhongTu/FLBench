"""Download verification results from S3 and update arvo.db.

Usage:
    python -m flbench.arvo.verify.collect \\
        --access-key KEY --secret-key SECRET
"""

import argparse
import json

import boto3
from botocore.client import Config

from flbench.arvo import ArvoDB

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


def _fetch_all_results(s3) -> list[dict]:
    """Download every result JSON from the S3 results/ prefix."""
    paginator = s3.get_paginator("list_objects_v2")
    results = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            body = s3.get_object(Bucket=S3_BUCKET, Key=obj["Key"])["Body"].read()
            try:
                results.append(json.loads(body))
            except json.JSONDecodeError as e:
                print(f"[WARN] Could not parse {obj['Key']}: {e}")
    return results


def _update_db(results: list[dict], db: ArvoDB) -> tuple[int, int]:
    """Write verified flags to arvo.db. Returns (verified, failed) counts."""
    verified_count = failed_count = 0
    conn = db._conn
    for r in results:
        local_id = r.get("local_id")
        verified = 1 if r.get("verified") else 0
        conn.execute(
            "UPDATE arvo SET verified = ? WHERE localId = ?",
            (verified, local_id),
        )
        if verified:
            verified_count += 1
        else:
            failed_count += 1
    conn.commit()
    return verified_count, failed_count


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Pull S3 verification results and update arvo.db"
    )
    parser.add_argument("--access-key", required=True, help="S3 access key")
    parser.add_argument("--secret-key", required=True, help="S3 secret key")
    parser.add_argument(
        "--summary", action="store_true",
        help="Print per-entry failure steps instead of just counts"
    )
    args = parser.parse_args()

    s3 = _s3_client(args.access_key, args.secret_key)
    results = _fetch_all_results(s3)
    print(f"Downloaded {len(results)} result(s) from S3.")

    if args.summary:
        from collections import Counter
        step_counts = Counter(
            r.get("failed_step") or "verified" for r in results
        )
        print("\nOutcome breakdown:")
        for step, count in step_counts.most_common():
            print(f"  {step:<20} {count}")

    with ArvoDB() as db:
        verified, failed = _update_db(results, db)

    print(f"\narvo.db updated — verified: {verified}, failed: {failed}")


if __name__ == "__main__":
    main()
