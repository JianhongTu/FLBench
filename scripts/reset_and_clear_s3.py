"""Reset arvo.db statuses and delete stale S3 results for a clean rerun.

Usage:
    python scripts/reset_and_clear_s3.py              # dry run (shows counts only)
    python scripts/reset_and_clear_s3.py --confirm    # actually delete + reset
    python scripts/reset_and_clear_s3.py --confirm --keep-success  # skip success entries (default)
    python scripts/reset_and_clear_s3.py --confirm --reset-all     # reset success entries too
"""

import argparse
import os
import sys

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parents[1] / "src"))

from flbench.arvo import ArvoDB

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
RESULTS_PREFIX = "results/"


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete S3 results and reset arvo.db for a clean rerun")
    parser.add_argument("--confirm", action="store_true", help="Actually perform the reset (default: dry run)")
    parser.add_argument("--reset-all", action="store_true",
                        help="Also reset 'success' entries (default: keep them)")
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required: set S3_ACCESS_KEY/S3_SECRET_KEY in .env or pass --access-key/--secret-key")

    # --- Count DB entries to be reset ---
    db = ArvoDB()
    if args.reset_all:
        sql = "SELECT COUNT(*) as n FROM arvo WHERE status != 'pending'"
    else:
        sql = "SELECT COUNT(*) as n FROM arvo WHERE status NOT IN ('pending', 'success')"
    count_df = db.query(sql)
    db_reset_count = int(count_df["n"].iloc[0])

    status_df = db.query(
        "SELECT status, COUNT(*) as n FROM arvo GROUP BY status ORDER BY n DESC"
    )
    print("Current DB status breakdown:")
    for _, row in status_df.iterrows():
        print(f"  {row['status'] or 'NULL':<35} {int(row['n'])}")
    print()

    # --- Count S3 objects ---
    s3 = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=args.access_key,
        aws_secret_access_key=args.secret_key,
        config=Config(signature_version="s3v4"),
    )
    paginator = s3.get_paginator("list_objects_v2")
    keys = [
        obj["Key"]
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=RESULTS_PREFIX)
        for obj in page.get("Contents", [])
    ]
    print(f"S3 result objects : {len(keys)}")
    print(f"DB entries to reset: {db_reset_count} ({'all non-pending' if args.reset_all else 'non-pending, non-success'})")
    print()

    if not args.confirm:
        print("[DRY RUN] Pass --confirm to actually delete S3 objects and reset DB.")
        db.close()
        return

    # --- Delete S3 objects in batches of 1000 ---
    deleted = 0
    for i in range(0, len(keys), 1000):
        batch = [{"Key": k} for k in keys[i : i + 1000]]
        s3.delete_objects(Bucket=S3_BUCKET, Delete={"Objects": batch})
        deleted += len(batch)
    print(f"Deleted {deleted} S3 result objects.")

    # --- Reset DB statuses ---
    if args.reset_all:
        cur = db._conn.execute(
            "UPDATE arvo SET status = 'pending', verified = 0 WHERE status != 'pending'"
        )
    else:
        cur = db._conn.execute(
            "UPDATE arvo SET status = 'pending', verified = 0"
            " WHERE status NOT IN ('pending', 'success')"
        )
    db._conn.commit()
    print(f"Reset {cur.rowcount} DB entries to 'pending'.")
    db.close()

    print("\nDone. Run submit.py to start a fresh verification run.")


if __name__ == "__main__":
    main()
