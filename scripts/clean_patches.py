"""Produce clean, minimal patches from the verified-patches S3 collection.

For each verified patch, runs a Docker agent (flbench-agent image) that
downloads the patch, uses opencode to strip comments / docs / fuzzer noise,
and writes a minimal patch. Results are collected into clean_patches/ at the
repo root.

Usage:
    python scripts/clean_patches.py --model minimax-m2 --workers 4

Credentials are read from .env (S3_ACCESS_KEY, S3_SECRET_KEY, OPENAI_API_KEY,
OPENAI_BASE_URL) or overridden via CLI flags.
"""

import argparse
import json
import os
import pathlib
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
from botocore.client import Config
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

load_dotenv()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
VERIFIED_PATCHES_PREFIX = "verified-patches/"

REPO_ROOT = pathlib.Path(__file__).parents[1]
OUTPUT_DIR = REPO_ROOT / "clean_patches"
ASSETS_DIR = REPO_ROOT / "assets"
ENTRYPOINT = pathlib.Path(__file__).parent / "clean_patches_entrypoint.sh"

console = Console()


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _list_verified_ids(s3) -> list[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=VERIFIED_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(VERIFIED_PATCHES_PREFIX).removesuffix(".diff")
            try:
                ids.append(int(stem))
            except ValueError:
                pass
    return sorted(ids)


def _presigned_get(s3, local_id: int, ttl: int = 3600) -> str:
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": f"{VERIFIED_PATCHES_PREFIX}{local_id}.diff"},
        ExpiresIn=ttl,
    )


def _run_agent(
    local_id: int,
    s3,
    agent_image: str,
    model: str,
    base_url: str,
    api_key: str,
    timeout: int,
    noise_categories: str = "",
) -> bool:
    """Run a Docker agent to clean one patch. Returns True on success."""
    out_path = OUTPUT_DIR / f"{local_id}.diff"
    json_path = OUTPUT_DIR / f"{local_id}.json"
    if out_path.exists() and out_path.stat().st_size > 0 and json_path.exists():
        return True  # already done

    # Generate URL just-in-time so it never expires before the container starts.
    patch_url = _presigned_get(s3, local_id)
    container_name = f"flbench-clean-{local_id}"
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = pathlib.Path(tmpdir) / "container.log"
        cmd = [
            "docker", "run", "--rm", "--name", container_name,
            "--network=host",
            "-e", f"LOCAL_ID={local_id}",
            "-e", f"PATCH_URL={patch_url}",
            "-e", f"MODEL={model}",
            "-e", f"OPENAI_BASE_URL={base_url}",
            "-e", f"OPENAI_API_KEY={api_key}",
            "-e", f"NOISE_CATEGORIES={noise_categories}",
            "-v", f"{tmpdir}:/output",
            "-v", f"{ENTRYPOINT}:/entrypoint.sh:ro",
            "--entrypoint", "/bin/bash",
            agent_image,
            "/entrypoint.sh",
        ]
        failed = False
        with open(log_file, "wb") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=timeout)
                if proc.returncode != 0:
                    failed = True
            except subprocess.TimeoutExpired:
                # Gracefully stop the container so in-progress writes can flush.
                subprocess.run(["docker", "stop", "-t", "10", container_name],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                proc.wait()
                failed = True

        if failed:
            tag = "TIMEOUT" if proc.returncode is None else f"EXIT {proc.returncode}"
            (OUTPUT_DIR / f"{local_id}.log").write_text(
                f"[{tag}]\n{log_file.read_text(errors='replace')}"
            )

        clean_diff = pathlib.Path(tmpdir) / "clean.diff"
        if clean_diff.exists() and clean_diff.stat().st_size > 0:
            out_path.write_bytes(clean_diff.read_bytes())
            summary_src = pathlib.Path(tmpdir) / "summary.json"
            if summary_src.exists():
                (OUTPUT_DIR / f"{local_id}.json").write_bytes(summary_src.read_bytes())
            return True

    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean verified patches with an LLM agent")
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--api-key", default=os.getenv("OPENAI_API_KEY"))
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL"))
    parser.add_argument("--model", default=os.getenv("MODEL", "minimax-m2"))
    parser.add_argument("--agent-image", default="tovitu/flbench-agent:latest")
    parser.add_argument("--workers", type=int, default=12, help="Parallel Docker containers (default: 4)")
    parser.add_argument("--timeout", type=int, default=600, help="Per-patch timeout in seconds (default: 600)")
    parser.add_argument("--limit", type=int, default=None, help="Process at most N patches")
    args = parser.parse_args()

    for name, val in [("--access-key", args.access_key), ("--secret-key", args.secret_key),
                      ("--api-key", args.api_key), ("--base-url", args.base_url)]:
        if not val:
            parser.error(f"{name} is required (or set in .env)")

    OUTPUT_DIR.mkdir(exist_ok=True)

    # Load noise categories from categorization run (optional — safe if missing).
    categories_map: dict[int, str] = {}
    categories_file = ASSETS_DIR / "patch_categories.json"
    if categories_file.exists():
        try:
            cat_data = json.loads(categories_file.read_text())
            for entry in cat_data.get("entries", []):
                lid = entry.get("local_id")
                cats = entry.get("categories", [])
                if lid is not None and cats:
                    categories_map[int(lid)] = ", ".join(cats)
            console.print(f"Loaded noise categories for [bold]{len(categories_map)}[/bold] patches.")
        except Exception as e:
            console.print(f"[yellow][WARN][/yellow] Could not load patch_categories.json: {e}")
    else:
        console.print("[dim]No patch_categories.json found — running without noise hints.[/dim]")

    s3 = _s3_client(args.access_key, args.secret_key)

    console.print("Listing verified patches from S3...")
    ids = _list_verified_ids(s3)
    if args.limit:
        ids = ids[:args.limit]
    console.print(f"Found [bold]{len(ids)}[/bold] verified patches.")

    already_done = sum(1 for i in ids if (OUTPUT_DIR / f"{i}.diff").exists())
    if already_done:
        console.print(f"[dim]{already_done} already cleaned — skipping.[/dim]")

    success = 0
    failed = 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Cleaning patches…", total=len(ids))
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(
                    _run_agent, local_id, s3,
                    args.agent_image, args.model, args.base_url, args.api_key, args.timeout,
                    categories_map.get(local_id, ""),
                ): local_id
                for local_id in ids
            }
            for future in as_completed(futures):
                local_id = futures[future]
                try:
                    ok = future.result()
                except Exception as e:
                    console.print(f"[yellow][WARN][/yellow] {local_id}: {e}")
                    ok = False
                if ok:
                    success += 1
                else:
                    failed += 1
                progress.advance(task)

    console.print(f"\n[bold green]Done:[/bold green] {success} cleaned, [bold red]{failed} failed[/bold red]")

    # Aggregate all summary JSONs into a single results file, dropping duplicates.
    # patch_key is written by the entrypoint: git commit hash if available,
    # otherwise sha256 of the original patch file. Always stable (pre-LLM).
    entries = []
    seen_keys: set[str] = set()
    n_duplicates = 0
    for json_path in sorted(p for p in OUTPUT_DIR.glob("*.json") if p.name != "results.json"):
        try:
            data = json.loads(json_path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        local_id = int(json_path.stem)
        patch_key = data.get("patch_key")
        if patch_key and patch_key in seen_keys:
            n_duplicates += 1
            continue
        if patch_key:
            seen_keys.add(patch_key)
        entries.append({"local_id": local_id, "summary": data.get("summary", "")})

    results = {
        "total": len(entries),
        "duplicates_dropped": n_duplicates,
        "entries": entries,
    }
    results_path = OUTPUT_DIR / "results.json"
    results_path.write_text(json.dumps(results, indent=2))
    console.print(f"Results: {results_path} ({len(entries)} entries, {n_duplicates} duplicates dropped)")
    console.print(f"Output: {OUTPUT_DIR}/")


if __name__ == "__main__":
    main()
