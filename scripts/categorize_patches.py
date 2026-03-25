"""Categorize verified patches by the types of changes they contain.

Downloads patches from S3 verified-patches/ and asks an LLM to label each
patch with all applicable change categories (multi-label). This runs before
the clean-patches pipeline to understand what types of noise are present.

Categories:
  clean         — patch contains only the core security fix, nothing to strip
  comments      — comment-only line changes
  style         — whitespace / formatting-only changes
  readme        — documentation file changes (*.md, *.rst, README*, CHANGELOG*)
  fuzzer        — fuzzer harness changes
  tests         — test file changes (including examples/)
  build-config  — build / configuration file changes (CMake, Makefile, *.in,
                  sanitizer blacklists, version files, utility scripts …)
  debug-code    — debug print / assertion additions or removals

Results are aggregated into assets/patch_categories.json.

Usage:
    python scripts/categorize_patches.py --model <model-id> --workers 8
    python scripts/categorize_patches.py --model <model-id> --limit 20

Credentials are read from .env (S3_ACCESS_KEY, S3_SECRET_KEY, OPENAI_API_KEY,
OPENAI_BASE_URL, MODEL) or overridden via CLI flags.
"""

import argparse
import json
import os
import pathlib
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Literal

import boto3
from botocore.client import Config
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

load_dotenv()

REPO_ROOT = pathlib.Path(__file__).parents[1]
ASSETS_DIR = REPO_ROOT / "assets"
OUTPUT_FILE = ASSETS_DIR / "patch_categories.json"

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
VERIFIED_PATCHES_PREFIX = "verified-patches/"

console = Console()

ChangeCategoryLiteral = Literal[
    "clean",
    "comments",
    "style",
    "readme",
    "fuzzer",
    "tests",
    "build-config",
    "debug-code",
]


class CategoryResult(BaseModel):
    categories: list[ChangeCategoryLiteral]


_SYSTEM_PROMPT = """\
You are a code-review analyst. Given a security patch diff, identify ALL
types of non-core changes (noise) it contains by selecting every applicable
category from the schema. Every patch has already been verified to fix a
vulnerability, so focus only on categorizing the extra changes bundled with it.

Category definitions:
  clean        — patch contains only the core security fix with no noise whatsoever
  comments     — changes to comment-only lines (// # * /* */)
  style        — whitespace, indentation, newline, or formatting-only changes
                 with no semantic difference (includes trailing newlines)
  readme       — changes to documentation files (*.md, *.rst, *.txt, README*,
                 CHANGELOG*, NEWS*, AUTHORS*)
  fuzzer       — changes to fuzzer harness files (fuzz_*, *_fuzz*, fuzz/ dir)
  tests        — changes to test files (*_test.*, test_*.*, tests/, examples/)
  build-config — changes to build or configuration files
                 (CMakeLists.txt, Makefile, *.cmake, *.in, configure*, *.m4,
                 sanitizer blacklists, version files, utility scripts,
                 config headers, #line directives)
  debug-code   — removal or addition of debug print statements, assertions,
                 or logging calls that are not part of the security fix

A patch may belong to multiple categories. If a patch contains only the
security fix with no extra changes, return ["clean"] and nothing else.\
"""


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _list_patch_ids(s3) -> list[int]:
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=VERIFIED_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(VERIFIED_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.append(int(stem))
    return sorted(ids)


def _download_patch(s3, local_id: int) -> str:
    key = f"{VERIFIED_PATCHES_PREFIX}{local_id}.diff"
    body = s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
    return body.decode(errors="replace")


def _categorize(s3, client: OpenAI, model: str, local_id: int) -> dict:
    diff_text = _download_patch(s3, local_id)

    response = client.beta.chat.completions.parse(
        model=model,
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": diff_text},
        ],
        response_format=CategoryResult,
        temperature=0.0,
    )

    result: CategoryResult = response.choices[0].message.parsed
    return {"local_id": local_id, "categories": result.categories}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Categorize verified patches by change type (multi-label)"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--api-key", default=os.getenv("OPENAI_API_KEY"))
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL"))
    parser.add_argument("--model", default=os.getenv("MODEL", "minimax-m2"))
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="Randomly sample N patches instead of running all")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for --limit sampling")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required (pass --access-key/--secret-key or set in .env)")
    if not args.api_key:
        parser.error("OPENAI_API_KEY not set (pass --api-key or set in .env)")

    s3 = _s3_client(args.access_key, args.secret_key)
    with console.status("Listing verified patches from S3…"):
        local_ids = _list_patch_ids(s3)
    console.print(f"Found [bold]{len(local_ids)}[/bold] verified patches on S3.")

    if args.limit:
        rng = random.Random(args.seed)
        local_ids = rng.sample(local_ids, min(args.limit, len(local_ids)))
        console.print(f"Sampled [bold]{len(local_ids)}[/bold] patches (seed={args.seed})")

    client = OpenAI(api_key=args.api_key, base_url=args.base_url)

    results: list[dict] = []
    errors: list[dict] = []

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Categorizing…", total=len(local_ids))
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(_categorize, s3, client, args.model, i): i for i in local_ids}
            for fut in as_completed(futures):
                lid = futures[fut]
                try:
                    results.append(fut.result())
                except Exception as e:
                    errors.append({"local_id": lid, "error": str(e)})
                    console.print(f"[red][ERROR][/red] {lid}: {e}")
                progress.advance(task)

    results.sort(key=lambda r: r["local_id"])

    category_counts: Counter = Counter()
    for r in results:
        for cat in r.get("categories", []):
            category_counts[cat] += 1

    output = {
        "model": args.model,
        "total": len(results),
        "errors": len(errors),
        "category_counts": dict(category_counts.most_common()),
        "entries": results,
        "failed": errors,
    }

    ASSETS_DIR.mkdir(exist_ok=True)
    OUTPUT_FILE.write_text(json.dumps(output, indent=2))

    console.print(f"\n[green]Done.[/green] Results saved to [bold]{OUTPUT_FILE.relative_to(REPO_ROOT)}[/bold]")
    console.print("\n[bold]Category breakdown (patches containing each):[/bold]")
    for cat, count in category_counts.most_common():
        console.print(f"  {cat:<20} {count}")


if __name__ == "__main__":
    main()
