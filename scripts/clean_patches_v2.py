"""Produce clean, minimal patches using a single structured LLM call per patch.

Instead of an agentic loop, this script:
  1. Downloads each verified patch from S3.
  2. Parses it with `unidiff` into files and hunks.
  3. Sends a structured prompt to the LLM asking which hunks to DROP.
  4. Reconstructs a valid unified diff from the remaining hunks programmatically.

This guarantees correct hunk headers (@@ -a,b +c,d @@) regardless of what the
LLM decides, since serialization is done in Python, not by the model.

Output goes to clean_patches_v2/ at the repo root.

Usage:
    python scripts/clean_patches_v2.py --workers 32
    python scripts/clean_patches_v2.py --limit 20

Credentials are read from .env (S3_ACCESS_KEY, S3_SECRET_KEY, OPENAI_API_KEY,
OPENAI_BASE_URL, MODEL) or overridden via CLI flags.
"""

import argparse
import json
import os
import pathlib
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

import boto3
import unidiff
from botocore.client import Config
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

load_dotenv()

REPO_ROOT = pathlib.Path(__file__).parents[1]
OUTPUT_DIR = REPO_ROOT / "clean_patches_v2"
ASSETS_DIR = REPO_ROOT / "assets"

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
VERIFIED_PATCHES_PREFIX = "verified-patches/"

console = Console()


# ---------------------------------------------------------------------------
# Pydantic schema for structured LLM output
# ---------------------------------------------------------------------------

class HunkRef(BaseModel):
    file_index: int
    hunk_index: int


class FilterResult(BaseModel):
    drop: list[HunkRef]
    summary: str


# ---------------------------------------------------------------------------
# Diff formatting helpers
# ---------------------------------------------------------------------------

def _format_patch_for_llm(patch: unidiff.PatchSet) -> str:
    """Render the patch as a numbered listing for the LLM prompt."""
    lines = []
    for fi, pf in enumerate(patch):
        lines.append(f"=== FILE {fi}: {pf.target_file} ===")
        for hi, hunk in enumerate(pf):
            lines.append(f"[HUNK {hi}]  @@ -{hunk.source_start},{hunk.source_length} +{hunk.target_start},{hunk.target_length} @@"
                         + (f" {hunk.section_header}" if hunk.section_header else ""))
            for line in hunk:
                lines.append(f"{line.line_type}{line.value.rstrip()}")
        lines.append("")
    return "\n".join(lines)


def _hunk_to_str(hunk: unidiff.Hunk) -> str:
    header = (
        f"@@ -{hunk.source_start},{hunk.source_length}"
        f" +{hunk.target_start},{hunk.target_length} @@"
    )
    if hunk.section_header:
        header += f" {hunk.section_header}"
    body = "".join(f"{l.line_type}{l.value}" for l in hunk)
    return header + "\n" + body


def _file_header(pf: unidiff.PatchedFile) -> str:
    parts = []
    if pf.patch_info:
        parts.append(str(pf.patch_info).rstrip("\n") + "\n")
    parts.append(f"--- {pf.source_file}\n")
    parts.append(f"+++ {pf.target_file}\n")
    return "".join(parts)


def _reconstruct(patch: unidiff.PatchSet, drop: list[HunkRef]) -> str:
    """Build a valid unified diff string dropping the specified hunks."""
    drop_set = {(r.file_index, r.hunk_index) for r in drop}
    result = []
    for fi, pf in enumerate(patch):
        kept = [h for hi, h in enumerate(pf) if (fi, hi) not in drop_set]
        if not kept:
            continue
        result.append(_file_header(pf))
        result.extend(_hunk_to_str(h) for h in kept)
    return "".join(result)


# ---------------------------------------------------------------------------
# S3 helpers
# ---------------------------------------------------------------------------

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


def _download_patch(s3, local_id: int) -> str:
    key = f"{VERIFIED_PATCHES_PREFIX}{local_id}.diff"
    return s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read().decode(errors="replace")


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are a security patch analyst. You are given a unified diff with files and
hunks numbered for reference. Your task is to identify every hunk that contains
ONLY noise — changes unrelated to the core security fix — and return their
indices so they can be dropped.

Noise hunk types (drop these):
  comments     — the hunk only changes comment lines (// # * /* */)
  style        — the hunk only changes whitespace, indentation, or newlines
  readme       — the hunk is in a documentation file (*.md, *.rst, README*, CHANGELOG*)
  fuzzer       — the hunk is in a fuzzer harness (fuzz_*, fuzz/ dir)
  tests        — the hunk is in a test file (*_test.*, test_*.*, tests/)
  build-config — the hunk is in a build/config file (CMakeLists.txt, Makefile, *.cmake, *.in, *.m4)
  debug-code   — the hunk only adds/removes debug prints or logging

Rules:
  - Only drop a hunk if it is ENTIRELY noise. If a hunk mixes noise and logic,
    keep it.
  - ALWAYS keep call-site changes (adding, removing, or moving calls to a
    function) when that function is itself changed elsewhere in this patch —
    those are part of the fix.
  - If the patch is already clean (no noise hunks), return an empty drop list.
  - Also return a one-sentence summary of what the patch fixes.\
"""


def _call_llm(
    client: OpenAI,
    model: str,
    patch_text: str,
    noise_hint: str,
) -> FilterResult:
    hint_line = (
        f"\nThis patch is known to contain: {noise_hint}. Focus on those.\n"
        if noise_hint and noise_hint != "clean"
        else ""
    )
    user_content = hint_line + patch_text

    response = client.beta.chat.completions.parse(
        model=model,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        response_format=FilterResult,
        temperature=0.0,
    )
    return response.choices[0].message.parsed


# ---------------------------------------------------------------------------
# Per-patch worker
# ---------------------------------------------------------------------------

def _process(
    local_id: int,
    s3,
    client: OpenAI,
    model: str,
    noise_hint: str,
) -> bool:
    out_diff = OUTPUT_DIR / f"{local_id}.diff"
    out_json = OUTPUT_DIR / f"{local_id}.json"
    if out_diff.exists() and out_diff.stat().st_size > 0 and out_json.exists():
        return True  # already done

    raw = _download_patch(s3, local_id)

    # Parse — fall back to original on parse error.
    try:
        patch = unidiff.PatchSet(raw)
    except Exception:
        out_diff.write_text(raw)
        out_json.write_text(json.dumps({"summary": "", "dropped_hunks": 0}))
        return True

    patch_text = _format_patch_for_llm(patch)
    result = _call_llm(client, model, patch_text, noise_hint)

    # Validate refs — drop any that point to non-existent file/hunk indices.
    valid_drop = [
        r for r in result.drop
        if r.file_index < len(patch) and r.hunk_index < len(list(patch[r.file_index]))
    ]

    clean = _reconstruct(patch, valid_drop)
    if not clean.strip():
        clean = raw  # nothing survived — keep original

    out_diff.write_text(clean)
    out_json.write_text(json.dumps({
        "summary": result.summary,
        "dropped_hunks": len(valid_drop),
    }, indent=2))
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Clean verified patches via structured LLM hunk-drop decisions"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--api-key", default=os.getenv("OPENAI_API_KEY"))
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL"))
    parser.add_argument("--model", default=os.getenv("MODEL", "minimax-m2"))
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--limit", type=int, default=None, metavar="N")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    for name, val in [("--access-key", args.access_key), ("--secret-key", args.secret_key),
                      ("--api-key", args.api_key), ("--base-url", args.base_url)]:
        if not val:
            parser.error(f"{name} is required (or set in .env)")

    OUTPUT_DIR.mkdir(exist_ok=True)

    # Load noise category hints (optional).
    categories_map: dict[int, str] = {}
    cat_file = ASSETS_DIR / "patch_categories.json"
    if cat_file.exists():
        try:
            for entry in json.loads(cat_file.read_text()).get("entries", []):
                lid = entry.get("local_id")
                cats = entry.get("categories", [])
                if lid is not None:
                    categories_map[int(lid)] = ", ".join(cats)
            console.print(f"Loaded noise hints for [bold]{len(categories_map)}[/bold] patches.")
        except Exception as e:
            console.print(f"[yellow][WARN][/yellow] Could not load patch_categories.json: {e}")

    s3 = _s3_client(args.access_key, args.secret_key)
    with console.status("Listing verified patches from S3…"):
        ids = _list_verified_ids(s3)

    if args.limit:
        rng = random.Random(args.seed)
        ids = rng.sample(ids, min(args.limit, len(ids)))
        console.print(f"Sampled [bold]{len(ids)}[/bold] patches (seed={args.seed})")
    else:
        console.print(f"Found [bold]{len(ids)}[/bold] verified patches.")

    already_done = sum(1 for i in ids if (OUTPUT_DIR / f"{i}.diff").exists())
    if already_done:
        console.print(f"[dim]{already_done} already processed — skipping.[/dim]")

    client = OpenAI(api_key=args.api_key, base_url=args.base_url)

    success = failed = 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Cleaning patches…", total=len(ids))
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(
                    _process, lid, s3, client, args.model,
                    categories_map.get(lid, ""),
                ): lid
                for lid in ids
            }
            for fut in as_completed(futures):
                lid = futures[fut]
                try:
                    ok = fut.result()
                except Exception as e:
                    console.print(f"[red][ERROR][/red] {lid}: {e}")
                    ok = False
                if ok:
                    success += 1
                else:
                    failed += 1
                progress.advance(task)

    console.print(f"\n[bold green]Done:[/bold green] {success} cleaned, [bold red]{failed} failed[/bold red]")
    console.print(f"Output: {OUTPUT_DIR}/")


if __name__ == "__main__":
    main()
