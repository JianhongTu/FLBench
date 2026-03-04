"""Download verification results from S3 and update arvo.db.

Usage:
    python -m flbench.arvo.verify.collect --summary

Credentials are read from the .env file (S3_ACCESS_KEY / S3_SECRET_KEY)
or overridden with --access-key / --secret-key.
"""

import argparse
import json
import os

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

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
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required: pass --access-key/--secret-key or set S3_ACCESS_KEY/S3_SECRET_KEY in .env")

    s3 = _s3_client(args.access_key, args.secret_key)
    results = _fetch_all_results(s3)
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
