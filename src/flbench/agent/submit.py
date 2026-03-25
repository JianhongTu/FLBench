"""Submit ARVO agent jobs to K8s.

The agent targets entries with status 'failed:patch_apply'. For each entry it:
  1. Generates presigned PUT URLs for the patch and result outputs.
  2. Submits a K8s Job whose agent container downloads the patch at runtime
     and runs opencode with the prompt loaded from /prompt.md in the image.

Usage:
    python -m flbench.agent.submit \\
        --agent-image myuser/flbench-agent:latest \\
        --namespace wang-research-lab --limit 10
"""

import argparse
import os
import pathlib
import subprocess
import time

import boto3
import pandas as pd
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

from flbench.arvo import ArvoDB
from .job import make_agent_manifest, make_agent_clean_manifest

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
PATCHES_PREFIX = "agent-patches/"
RESULTS_PREFIX = "agent-results/"
PROMPT_KEY = "agent-prompt.md"
CLEAN_PROMPT_KEY = "agent-clean-prompt.md"
CLEAN_ENTRYPOINT_KEY = "agent-clean-entrypoint.sh"
VERIFIED_PATCHES_PREFIX = "verified-patches/"
CLEAN_PATCHES_PREFIX = "clean-patches/"
CLEAN_RESULTS_PREFIX = "clean-results/"

_DEFAULT_PROMPT = pathlib.Path(__file__).parent / "prompt.md"
_DEFAULT_CLEAN_PROMPT = pathlib.Path(__file__).parent / "clean_prompt.md"
_DEFAULT_CLEAN_ENTRYPOINT = pathlib.Path(__file__).parent / "image" / "clean_entrypoint.sh"


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _upload_prompt(s3, prompt_path: pathlib.Path) -> str:
    """Upload prompt.md to S3 and return a presigned GET URL valid for 24h."""
    s3.put_object(
        Bucket=S3_BUCKET, Key=PROMPT_KEY,
        Body=prompt_path.read_bytes(), ContentType="text/markdown",
    )
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": PROMPT_KEY},
        ExpiresIn=86400,
    )


def _upload_clean_entrypoint(s3, script_path: pathlib.Path) -> str:
    """Upload clean_entrypoint.sh to S3 and return a presigned GET URL valid for 24h."""
    s3.put_object(
        Bucket=S3_BUCKET, Key=CLEAN_ENTRYPOINT_KEY,
        Body=script_path.read_bytes(), ContentType="text/x-shellscript",
    )
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": CLEAN_ENTRYPOINT_KEY},
        ExpiresIn=86400,
    )


def _presigned_put(s3, prefix: str, local_id: int, suffix: str, content_type: str) -> str:
    key = f"{prefix}{local_id}{suffix}"
    return s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=86400,
    )


def _count_active(namespace: str, label: str = "app=arvo-agent") -> int:
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace, "-l", label,
         "--no-headers", "-o", "custom-columns=STATUS:.status.phase"],
        capture_output=True, text=True,
    )
    return sum(
        1 for line in result.stdout.splitlines()
        if line.strip() in ("Pending", "Running")
    )


def _existing_result_ids(s3) -> set[int]:
    """Return local_ids that already have a result file in S3."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            name = obj["Key"].removeprefix(RESULTS_PREFIX)
            stem = name.removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _list_verified_ids(s3) -> list[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=VERIFIED_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(VERIFIED_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.append(int(stem))
    return sorted(ids)


def _existing_clean_result_ids(s3) -> set[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=CLEAN_RESULTS_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(CLEAN_RESULTS_PREFIX).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _presigned_get(s3, prefix: str, local_id: int, suffix: str) -> str:
    key = f"{prefix}{local_id}{suffix}"
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": key},
        ExpiresIn=86400,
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Submit ARVO agent jobs to K8s"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--namespace", default="wang-research-lab")
    parser.add_argument("--agent-image", default="tovitu/flbench-agent:latest",
                        help="Docker image for the agent container")
    parser.add_argument("--model", default="minimax-m2",
                        help="Model ID passed as MODEL env var (e.g. minimax-m2)")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL"),
                        help="OpenAI-compatible endpoint base URL (or set OPENAI_BASE_URL in .env)")
    parser.add_argument("--mode", choices=["fix", "clean"], default="fix",
                        help="fix: patch failed entries (default); clean: strip noise from verified patches")
    parser.add_argument("--prompt", type=pathlib.Path, default=None,
                        help="Path to the prompt markdown file (overrides mode default)")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--concurrency", type=int, default=32,
                        help="Max concurrent agent jobs (default: 32)")
    parser.add_argument("--poll-interval", type=int, default=30)
    parser.add_argument("--submit-delay", type=float, default=0.3)
    parser.add_argument("--timeout", type=int, default=120,
                        help="PoC run timeout in seconds (default: 120)")
    parser.add_argument("--deadline", type=int, default=7200,
                        help="Max wall-clock seconds per agent job (default: 7200)")
    parser.add_argument("--language", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required")
    if not args.base_url:
        parser.error("OpenAI-compatible base URL required: pass --base-url or set OPENAI_BASE_URL in .env")

    s3 = _s3_client(args.access_key, args.secret_key)

    # -----------------------------------------------------------------------
    # Clean mode: strip noise from verified patches
    # -----------------------------------------------------------------------
    if args.mode == "clean":
        prompt_path = args.prompt or _DEFAULT_CLEAN_PROMPT
        console.print(f"Uploading clean prompt from [bold]{prompt_path}[/bold]...")
        prompt_url = _upload_prompt(s3, prompt_path)
        console.print(f"Uploading clean entrypoint from [bold]{_DEFAULT_CLEAN_ENTRYPOINT}[/bold]...")
        entrypoint_url = _upload_clean_entrypoint(s3, _DEFAULT_CLEAN_ENTRYPOINT)

        with console.status("Listing verified patches…"):
            all_ids = _list_verified_ids(s3)
        with console.status("Checking existing clean results…"):
            done_ids = _existing_clean_result_ids(s3)

        db_clean = ArvoDB()
        project_map = {
            int(r["local_id"]): r.get("project", "") or ""
            for _, r in db_clean.query("SELECT localId, project FROM arvo").iterrows()
        }
        db_clean.close()

        if args.limit:
            import random
            rng = random.Random(args.seed)
            ids = rng.sample(all_ids, min(args.limit, len(all_ids)))
        else:
            ids = [i for i in all_ids if i not in done_ids]

        console.print(f"[bold]{len(all_ids)}[/bold] verified patches, "
                      f"[cyan]{len(done_ids)}[/cyan] already cleaned, "
                      f"[bold]{len(ids)}[/bold] remaining.")

        preview = Table(title=f"Clean jobs to submit (showing up to 10 of {len(ids)})")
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
            task = progress.add_task("Submitting clean jobs…", total=len(ids))
            while idx < len(ids):
                active = _count_active(args.namespace, label="app=arvo-clean")
                slots = args.concurrency - active
                if slots <= 0:
                    progress.tasks[task].description = f"Waiting (active={active})…"
                    time.sleep(args.poll_interval)
                    continue

                progress.tasks[task].description = "Submitting clean jobs…"
                for local_id in ids[idx: idx + slots]:
                    patch_url = _presigned_get(s3, VERIFIED_PATCHES_PREFIX, local_id, ".diff")
                    clean_patch_presigned = _presigned_put(s3, CLEAN_PATCHES_PREFIX, local_id, ".diff", "text/plain")
                    result_presigned = _presigned_put(s3, CLEAN_RESULTS_PREFIX, local_id, ".json", "application/json")

                    manifest = make_agent_clean_manifest(
                        local_id=local_id,
                        patch_url=patch_url,
                        prompt_url=prompt_url,
                        entrypoint_url=entrypoint_url,
                        clean_patch_presigned_url=clean_patch_presigned,
                        result_presigned_url=result_presigned,
                        agent_image=args.agent_image,
                        model=args.model,
                        project=project_map.get(local_id, ""),
                        base_url=args.base_url,
                        namespace=args.namespace,
                        deadline=args.deadline,
                    )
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
        return

    # -----------------------------------------------------------------------
    # Fix mode (default): patch failed:patch_apply entries
    # -----------------------------------------------------------------------
    prompt_path = args.prompt or _DEFAULT_PROMPT
    console.print(f"Uploading prompt from [bold]{prompt_path}[/bold]...")
    prompt_url = _upload_prompt(s3, prompt_path)

    db = ArvoDB()
    df = db.query(
        "SELECT localId, patch_url, project FROM arvo WHERE status = 'failed:patch_apply'"
        + (f" AND language = '{args.language}'" if args.language else "")
    )

    with console.status("Checking existing S3 results…"):
        done_ids = _existing_result_ids(s3)
    if done_ids:
        before = len(df)
        df = df[~df["local_id"].isin(done_ids)].reset_index(drop=True)
        console.print(f"Skipping [cyan]{before - len(df)}[/cyan] entries with existing results ({len(df)} remaining).")

    n = min(args.limit, len(df)) if args.limit else len(df)
    df = df.sample(n=n, random_state=args.seed).reset_index(drop=True)

    preview = Table(title=f"Jobs to submit (showing up to 10 of {n})")
    preview.add_column("ARVO ID", style="cyan")
    preview.add_column("Patch URL", overflow="fold")
    for _, row in df.head(10).iterrows():
        preview.add_row(str(int(row["local_id"])), row["patch_url"])
    console.print(preview)

    if not args.dry_run and not Confirm.ask("Submit?"):
        return

    rows_list = list(df.iterrows())
    idx = 0
    submitted = errors = 0

    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Submitting jobs…", total=len(rows_list))
        while idx < len(rows_list):
            active = _count_active(args.namespace)
            slots = args.concurrency - active
            if slots <= 0:
                progress.tasks[task].description = f"Waiting (active={active})…"
                time.sleep(args.poll_interval)
                continue

            progress.tasks[task].description = "Submitting jobs…"
            batch = rows_list[idx: idx + slots]
            for _, row in batch:
                local_id = int(row["local_id"])
                patch_presigned = _presigned_put(s3, PATCHES_PREFIX, local_id, ".diff", "text/plain")
                result_presigned = _presigned_put(s3, RESULTS_PREFIX, local_id, ".json", "application/json")

                manifest = make_agent_manifest(
                    local_id=local_id,
                    patch_url=row["patch_url"],
                    prompt_url=prompt_url,
                    patch_presigned_url=patch_presigned,
                    result_presigned_url=result_presigned,
                    agent_image=args.agent_image,
                    model=args.model,
                    base_url=args.base_url,
                    namespace=args.namespace,
                    timeout=args.timeout,
                    deadline=args.deadline,
                    project=row.get("project", "") or "",
                )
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

    db.close()
    console.print(Panel(
        f"Submitted: [green]{submitted}[/green]  Errors: [red]{errors}[/red]",
        title="Done",
    ))


if __name__ == "__main__":
    main()
