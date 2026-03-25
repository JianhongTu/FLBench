"""Collect all verified patches (human-written and agent-generated) and upload
to S3 at verified-patches/<local_id>.diff.

Sources:
  - Agent-generated: copied from agent-patches/<id>.diff (for entries with
    verified=True in agent-verify-results/)
  - Human-written:   downloaded from patch_url in arvo.db (all remaining
    success entries)

Run:
    python scripts/collect_verified_patches.py [--dry-run] [--skip-existing] [--workers N]
"""

import argparse
import base64
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import boto3
import requests
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv(Path(__file__).parents[1] / ".env")

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from flbench.arvo.db import ArvoDB
from flbench.utils import get_patch_download_url, is_googlesource

BUCKET = "flbench-verification"
DEST_PREFIX = "verified-patches"
AGENT_PATCH_PREFIX = "agent-patches"
AGENT_RESULT_PREFIX = "agent-verify-results"


def make_s3_client():
    return boto3.client(
        "s3",
        endpoint_url="https://s3-west.nrp-nautilus.io",
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        config=Config(signature_version="s3v4"),
    )


def list_s3_keys(s3, prefix: str) -> set[int]:
    keys = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix + "/"):
        for obj in page.get("Contents", []):
            stem = Path(obj["Key"]).stem
            if stem.isdigit():
                keys.add(int(stem))
    return keys


def download_patch(patch_url: str, retries: int = 5) -> bytes:
    import time
    download_url = get_patch_download_url(patch_url)
    for attempt in range(retries):
        resp = requests.get(
            download_url,
            timeout=30,
            allow_redirects=True,
            headers={"User-Agent": "git/2.39.0"},
        )
        if resp.status_code == 429:
            wait = 2 ** attempt
            time.sleep(wait)
            continue
        resp.raise_for_status()
        if is_googlesource(patch_url):
            return base64.b64decode(resp.content)
        return resp.content
    resp.raise_for_status()  # raise after exhausting retries


def copy_agent_patch(local_id: int, dry_run: bool) -> tuple[int, str]:
    """Copy one agent patch within S3. Returns (local_id, 'ok'|'error:...')."""
    src_key = f"{AGENT_PATCH_PREFIX}/{local_id}.diff"
    dst_key = f"{DEST_PREFIX}/{local_id}.diff"
    if dry_run:
        return local_id, "ok"
    try:
        s3 = make_s3_client()
        s3.copy_object(
            Bucket=BUCKET,
            CopySource={"Bucket": BUCKET, "Key": src_key},
            Key=dst_key,
        )
        return local_id, "ok"
    except Exception as e:
        return local_id, f"error:{e}"


def upload_human_patch(local_id: int, patch_url: str, dry_run: bool) -> tuple[int, str]:
    """Download from upstream and upload to S3. Returns (local_id, 'ok'|'error:...')."""
    dst_key = f"{DEST_PREFIX}/{local_id}.diff"
    if dry_run:
        return local_id, "ok"
    try:
        patch_bytes = download_patch(patch_url)
        s3 = make_s3_client()
        s3.put_object(Bucket=BUCKET, Key=dst_key, Body=patch_bytes)
        return local_id, "ok"
    except Exception as e:
        return local_id, f"error:{e}"


def run_parallel(futures_map, label: str) -> tuple[int, int]:
    """Consume futures, print errors, return (ok, fail) counts."""
    ok = fail = 0
    total = len(futures_map)
    for i, future in enumerate(as_completed(futures_map), 1):
        local_id, result = future.result()
        if result == "ok":
            ok += 1
        else:
            print(f"  ERROR {local_id}: {result}")
            fail += 1
        if i % 100 == 0 or i == total:
            print(f"  [{label}] {i}/{total} — ok={ok} fail={fail}")
    return ok, fail


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Print counts without uploading")
    parser.add_argument("--skip-existing", action="store_true", help="Skip patches already in verified-patches/")
    parser.add_argument("--workers", type=int, default=8, help="Number of parallel threads (default: 8)")
    parser.add_argument("--ids", type=int, nargs="+", metavar="ID",
                        help="Re-upload only these specific local_ids (overrides --skip-existing for these)")
    args = parser.parse_args()

    s3 = make_s3_client()

    # --- Determine agent-verified IDs ---
    print("Fetching agent-verified result IDs from S3...")
    agent_verified_ids = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=AGENT_RESULT_PREFIX + "/"):
        for obj in page.get("Contents", []):
            body = s3.get_object(Bucket=BUCKET, Key=obj["Key"])["Body"].read()
            data = json.loads(body)
            if data.get("verified"):
                agent_verified_ids.add(int(data["local_id"]))
    print(f"  Agent-verified: {len(agent_verified_ids)} entries")

    # --- Optionally skip already-uploaded patches ---
    existing_ids: set[int] = set()
    if args.skip_existing:
        print("Fetching existing verified-patches keys from S3...")
        existing_ids = list_s3_keys(s3, DEST_PREFIX)
        print(f"  Already uploaded: {len(existing_ids)} entries")

    # --- Get all success entries from DB ---
    with ArvoDB() as db:
        success_df = db.filter(status="success")
    all_ids = set(success_df["local_id"].astype(int))
    id_to_url = dict(zip(success_df["local_id"].astype(int), success_df["patch_url"]))

    if args.ids:
        forced_ids = set(args.ids)
        agent_todo = agent_verified_ids & forced_ids
        human_todo = (all_ids - agent_verified_ids) & forced_ids
    else:
        agent_todo = agent_verified_ids - existing_ids
        human_todo = (all_ids - agent_verified_ids) - existing_ids
    print(f"\nSuccess entries: {len(all_ids)} total ({len(agent_verified_ids)} agent, {len(all_ids)-len(agent_verified_ids)} human)")
    print(f"To upload: {len(agent_todo)} agent + {len(human_todo)} human  (workers={args.workers})")

    # --- Agent patches: parallel S3 copy ---
    print(f"\n[1/2] Copying agent patches ({len(agent_todo)})...")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(copy_agent_patch, lid, args.dry_run): lid for lid in sorted(agent_todo)}
        agent_ok, agent_fail = run_parallel(futures, "agent")
    print(f"  Done: {agent_ok} copied, {agent_fail} failed")

    # --- Human patches: parallel download + upload ---
    print(f"\n[2/2] Uploading human patches ({len(human_todo)})...")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(upload_human_patch, lid, id_to_url.get(lid, ""), args.dry_run): lid
            for lid in sorted(human_todo)
        }
        human_ok, human_fail = run_parallel(futures, "human")
    print(f"  Done: {human_ok} uploaded, {human_fail} failed")

    # --- Summary ---
    print(f"\n{'='*50}")
    print(f"Total uploaded : {agent_ok + human_ok}")
    print(f"Total skipped  : {len(existing_ids)}")
    print(f"Total failed   : {agent_fail + human_fail}")
    print(f"S3 destination : s3://{BUCKET}/{DEST_PREFIX}/")


if __name__ == "__main__":
    main()
