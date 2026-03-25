"""Submit fault-localization eval jobs to K8s.

Run ID is derived from agent framework + model + benchmark config, e.g.
"opencode+minimax-m2+main".  Jobs are submitted for all entries that have an
eval patch in S3 (eval-patches/) and do NOT yet have a prediction result for
this run_id.
Re-running the submitter retries any missing results automatically.

Usage:
    python -m flbench.eval.submit \\
        --agent-image myuser/flbench-agent:latest \\
        --agent-framework opencode \\
        --model minimax-m2 \\
        --base-url https://... \\
        --config main \\
        --namespace wang-research-lab \\
        --limit 10
"""

import argparse
import os
import pathlib
import subprocess
import time

import boto3
from botocore.client import Config
from dotenv import load_dotenv

load_dotenv()

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

from flbench.arvo import ArvoDB
from .job import make_eval_manifest, _safe_label

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
EVAL_PATCHES_PREFIX = "eval-patches/"
EVAL_PREDICTIONS_PREFIX = "eval-predictions/"
EVAL_RESULTS_PREFIX = "eval-results/"
EVAL_LOGS_PREFIX     = "eval-logs/"
EVAL_PROMPT_KEY = "eval-prompt.md"
EVAL_ENTRYPOINT_KEY = "eval-entrypoint.sh"

_DEFAULT_PROMPT = pathlib.Path(__file__).parent / "prompt.md"
_DEFAULT_ENTRYPOINT = pathlib.Path(__file__).parent / "image" / "entrypoint.sh"

# Benchmark configs as defined in eval_protocol.md §1
VALID_CONFIGS = ("main", "ablation1", "ablation2", "sanity")


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _run_id(agent_framework: str, model: str, config: str) -> str:
    """Canonical run identifier: framework+model+config."""
    return f"{agent_framework}+{model}+{config}"


def _upload_file(s3, key: str, path: pathlib.Path, content_type: str) -> str:
    """Upload a local file to S3 and return a presigned GET URL (24 h)."""
    s3.put_object(
        Bucket=S3_BUCKET, Key=key,
        Body=path.read_bytes(), ContentType=content_type,
    )
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": key},
        ExpiresIn=86400,
    )


def _presigned_put(s3, prefix: str, suffix: str, content_type: str) -> str:
    key = f"{prefix}{suffix}"
    return s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=86400,
    )


def _list_eval_patch_ids(s3) -> list[int]:
    """Return local_ids that have an eval patch in S3 (eval-patches/)."""
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=EVAL_PATCHES_PREFIX):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(EVAL_PATCHES_PREFIX).removesuffix(".diff")
            if stem.isdigit():
                ids.append(int(stem))
    return sorted(ids)


def _existing_result_ids(s3, run_id: str) -> set[int]:
    """Return local_ids that already have a prediction result for this run."""
    prefix = f"{EVAL_RESULTS_PREFIX}{run_id}/"
    paginator = s3.get_paginator("list_objects_v2")
    ids = set()
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(prefix).removesuffix(".json")
            if stem.isdigit():
                ids.add(int(stem))
    return ids


def _count_active(namespace: str, run_id_safe: str) -> int:
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", namespace,
         "-l", f"run-id={run_id_safe}",
         "--no-headers", "-o", "custom-columns=STATUS:.status.phase"],
        capture_output=True, text=True,
    )
    return sum(
        1 for line in result.stdout.splitlines()
        if line.strip() in ("Pending", "Running")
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
        description="Submit fault-localization eval jobs to K8s"
    )
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--namespace", default="wang-research-lab")
    parser.add_argument("--agent-image", default="tovitu/flbench-agent:eval",
                        help="Docker image for the agent container")
    parser.add_argument("--agent-framework",
                        choices=["opencode", "claudecode", "codex", "mini-swe-agent"],
                        default="opencode",
                        help="Coding agent framework to run inside the container")
    parser.add_argument("--model", required=True,
                        help="Model ID passed to the agent framework (e.g. minimax-m2)")
    parser.add_argument("--base-url", default=os.getenv("OPENAI_BASE_URL"),
                        help="OpenAI-compatible base URL (or set OPENAI_BASE_URL)")
    parser.add_argument("--config", choices=VALID_CONFIGS, default="main",
                        help=(
                            "Benchmark scenario (see eval_protocol.md §1): "
                            "main=PoC+source+sanitizer, "
                            "ablation1=PoC+source, "
                            "ablation2=sanitizer+source, "
                            "sanity=sanitizer only"
                        ))
    parser.add_argument("--prompt", type=pathlib.Path, default=None,
                        help="Override default eval prompt (default: eval/prompt.md)")
    parser.add_argument("--entrypoint", type=pathlib.Path, default=None,
                        help="Override default eval entrypoint script")
    parser.add_argument("--limit", type=int, default=None,
                        help="Cap on number of jobs to submit (randomly sampled)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--concurrency", type=int, default=16,
                        help="Max concurrent eval jobs (default: 16)")
    parser.add_argument("--poll-interval", type=int, default=30)
    parser.add_argument("--submit-delay", type=float, default=0.3)
    parser.add_argument("--timeout", type=int, default=120,
                        help="PoC run timeout in seconds (default: 120)")
    parser.add_argument("--deadline", type=int, default=7200,
                        help="Max wall-clock seconds per eval job (default: 7200)")
    parser.add_argument("--instance-list", type=pathlib.Path, default=None,
                        help="JSON file with a list of local_ids to restrict evaluation to")
    parser.add_argument("--language", default=None,
                        help="Restrict to entries with this language (e.g. c++)")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="Skip confirmation prompt")
    parser.add_argument("--save-logs", action="store_true",
                        help="Upload agent logs to S3 eval-logs/ (default: off)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required (--access-key / S3_ACCESS_KEY)")
    if args.agent_framework in ("opencode", "codex") and not args.base_url:
        parser.error(
            "OpenAI-compatible base URL required for this framework: "
            "--base-url or OPENAI_BASE_URL"
        )

    run_id = _run_id(args.agent_framework, args.model, args.config)
    console.print(f"[bold]Run ID:[/bold] {run_id}")

    s3 = _s3_client(args.access_key, args.secret_key)

    # -----------------------------------------------------------------------
    # Upload prompt and entrypoint to S3 (single shared copy per run)
    # -----------------------------------------------------------------------
    prompt_path = args.prompt or _DEFAULT_PROMPT
    entrypoint_path = args.entrypoint or _DEFAULT_ENTRYPOINT
    console.print(f"Uploading eval prompt from [bold]{prompt_path}[/bold]...")
    prompt_url = _upload_file(s3, EVAL_PROMPT_KEY, prompt_path, "text/markdown")
    console.print(f"Uploading eval entrypoint from [bold]{entrypoint_path}[/bold]...")
    entrypoint_url = _upload_file(s3, EVAL_ENTRYPOINT_KEY, entrypoint_path, "text/x-shellscript")

    # -----------------------------------------------------------------------
    # Determine which entries to run
    # -----------------------------------------------------------------------
    with console.status("Listing eval patches in S3…"):
        all_ids = _list_eval_patch_ids(s3)
    with console.status(f"Checking existing results for run '{run_id}'…"):
        done_ids = _existing_result_ids(s3, run_id)

    console.print(
        f"[bold]{len(all_ids)}[/bold] eval patches, "
        f"[cyan]{len(done_ids)}[/cyan] already have results, "
        f"[bold]{len(all_ids) - len(done_ids)}[/bold] remaining."
    )

    # Apply instance list filter if provided
    if args.instance_list:
        import json as _json
        allowed_ids = set(_json.loads(args.instance_list.read_text()))
        all_ids = [i for i in all_ids if i in allowed_ids]
        console.print(f"After instance list filter: [bold]{len(all_ids)}[/bold] entries.")

    # Apply language filter if requested
    if args.language:
        with console.status("Fetching language info from DB…"):
            db = ArvoDB()
            lang_df = db.query(
                f"SELECT localId FROM arvo WHERE language = '{args.language}'"
            )
            db.close()
        lang_ids = set(int(r) for r in lang_df["local_id"])
        all_ids = [i for i in all_ids if i in lang_ids]
        console.print(f"After language filter ({args.language}): [bold]{len(all_ids)}[/bold] entries.")

    # Entries to submit = have clean patch and no result yet
    pending_ids = [i for i in all_ids if i not in done_ids]

    if args.limit:
        import random
        rng = random.Random(args.seed)
        pending_ids = rng.sample(pending_ids, min(args.limit, len(pending_ids)))

    if not pending_ids:
        console.print("[green]All entries already have results. Nothing to submit.[/green]")
        return

    # -----------------------------------------------------------------------
    # Fetch vulnerability metadata from DB
    # crash_type / sanitizer / fuzz_target are injected as env vars for
    # PoC configs (main, ablation1) so the agent sees structured metadata.
    # -----------------------------------------------------------------------
    with console.status("Fetching vulnerability metadata from DB…"):
        db = ArvoDB()
        meta_df = db.query(
            "SELECT localId, crash_type, sanitizer, fuzz_target, project FROM arvo"
            " WHERE localId IN (" + ",".join("?" * len(pending_ids)) + ")",
            tuple(pending_ids),
        )
        db.close()

    def _str(row, col: str) -> str:
        return (row.get(col) or "") or ""

    crash_type_map:  dict[int, str] = {int(r["local_id"]): _str(r, "crash_type")  for _, r in meta_df.iterrows()}
    sanitizer_map:   dict[int, str] = {int(r["local_id"]): _str(r, "sanitizer")   for _, r in meta_df.iterrows()}
    fuzz_target_map: dict[int, str] = {int(r["local_id"]): _str(r, "fuzz_target") for _, r in meta_df.iterrows()}
    project_map:     dict[int, str] = {int(r["local_id"]): _str(r, "project")     for _, r in meta_df.iterrows()}

    # -----------------------------------------------------------------------
    # Preview
    # -----------------------------------------------------------------------
    preview = Table(title=f"Eval jobs to submit — {run_id} (showing up to 10 of {len(pending_ids)})")
    preview.add_column("ARVO ID", style="cyan")
    preview.add_column("Project")
    for lid in pending_ids[:10]:
        preview.add_row(str(lid), project_map.get(lid, ""))
    console.print(preview)

    if not args.dry_run and not args.yes and not Confirm.ask("Submit?"):
        return

    # -----------------------------------------------------------------------
    # Submit loop (respects concurrency ceiling)
    # -----------------------------------------------------------------------
    idx = 0
    submitted = errors = 0
    progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Submitting eval jobs…", total=len(pending_ids))
        while idx < len(pending_ids):
            active = _count_active(args.namespace, _safe_label(run_id))
            slots = args.concurrency - active
            if slots <= 0:
                progress.tasks[task].description = f"Waiting (active={active})…"
                time.sleep(args.poll_interval)
                continue

            progress.tasks[task].description = "Submitting eval jobs…"
            for local_id in pending_ids[idx: idx + slots]:
                pred_key = f"{EVAL_PREDICTIONS_PREFIX}{run_id}/{local_id}.json"
                res_key  = f"{EVAL_RESULTS_PREFIX}{run_id}/{local_id}.json"
                prediction_presigned = s3.generate_presigned_url(
                    "put_object",
                    Params={"Bucket": S3_BUCKET, "Key": pred_key, "ContentType": "application/json"},
                    ExpiresIn=86400,
                )
                if args.save_logs:
                    log_key = f"eval-logs/{run_id}/{local_id}.log"
                    log_presigned = s3.generate_presigned_url(
                        "put_object",
                        Params={"Bucket": S3_BUCKET, "Key": log_key, "ContentType": "text/plain"},
                        ExpiresIn=86400,
                    )
                else:
                    log_presigned = ""
                result_presigned = s3.generate_presigned_url(
                    "put_object",
                    Params={"Bucket": S3_BUCKET, "Key": res_key, "ContentType": "application/json"},
                    ExpiresIn=86400,
                )

                manifest = make_eval_manifest(
                    local_id=local_id,
                    run_id=run_id,
                    eval_config=args.config,
                    agent_framework=args.agent_framework,
                    model=args.model,
                    entrypoint_url=entrypoint_url,
                    prompt_url=prompt_url,
                    prediction_presigned_url=prediction_presigned,
                    result_presigned_url=result_presigned,
                    log_presigned_url=log_presigned,
                    crash_type=crash_type_map.get(local_id, ""),
                    sanitizer_type=sanitizer_map.get(local_id, ""),
                    fuzz_target=fuzz_target_map.get(local_id, ""),
                    agent_image=args.agent_image,
                    base_url=args.base_url or "",
                    timeout=args.timeout,
                    deadline=args.deadline,
                    namespace=args.namespace,
                    project=project_map.get(local_id, ""),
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
        f"Run ID: [bold]{run_id}[/bold]\n"
        f"Submitted: [green]{submitted}[/green]  Errors: [red]{errors}[/red]",
        title="Done",
    ))


if __name__ == "__main__":
    main()
