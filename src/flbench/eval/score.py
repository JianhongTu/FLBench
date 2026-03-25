"""Compute and persist per-instance eval scores.

Pulls agent predictions and clean patches from S3, evaluates each sample
with the metrics module, and writes per-instance rows to the eval_runs DB
table. Prints an aggregate summary table.

Usage:
    python -m flbench.eval.score \\
        --run-id "opencode+minimax-m2+main" \\
        --access-key ... --secret-key ...
"""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
from botocore.client import Config
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

load_dotenv()

from flbench.arvo import ArvoDB
from flbench.eval.ground_truth import parse_diff
from flbench.eval.metrics import evaluate_sample
from flbench.eval.types import Span

console = Console()

S3_ENDPOINT = "https://s3-west.nrp-nautilus.io"
S3_BUCKET = "flbench-verification"
EVAL_PREDICTIONS_PREFIX = "eval-predictions/"
EVAL_RESULTS_PREFIX = "eval-results/"
EVAL_PATCHES_PREFIX = "eval-patches/"


def _s3_client(access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version="s3v4"),
    )


def _get_text(s3, key: str) -> str | None:
    """Fetch an S3 object as text; return None on error."""
    try:
        body = s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
        return body.decode("utf-8", errors="replace")
    except Exception:
        return None


def _list_prediction_ids(s3, run_id: str) -> list[int]:
    """Return local_ids that have a prediction for this run in S3."""
    prefix = f"{EVAL_PREDICTIONS_PREFIX}{run_id}/"
    paginator = s3.get_paginator("list_objects_v2")
    ids = []
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            stem = obj["Key"].removeprefix(prefix).removesuffix(".json")
            if stem.isdigit():
                ids.append(int(stem))
    return sorted(ids)


def _parse_prediction(prediction_json: str) -> list[Span]:
    """Parse a prediction JSON string into a list of Span objects.

    Returns an empty list if the JSON is malformed or has wrong structure.
    """
    try:
        data = json.loads(prediction_json)
        if not isinstance(data, list):
            return []
        spans = []
        for item in data:
            if not isinstance(item, dict):
                continue
            file = item.get("file", "")
            ls = item.get("line_start")
            le = item.get("line_end")
            if file and isinstance(ls, int) and isinstance(le, int) and le > ls:
                spans.append(Span(file, ls, le))
        return spans
    except (json.JSONDecodeError, TypeError):
        return []


def _fetch_and_score(
    s3,
    run_id: str,
    local_id: int,
) -> dict | None:
    """Fetch prediction + clean patch for one instance and compute metrics.

    Returns a dict with keys: local_id, metrics, prediction_json, agent, model, config.
    Returns None if either artifact is missing or GT extraction fails.
    """
    pred_key  = f"{EVAL_PREDICTIONS_PREFIX}{run_id}/{local_id}.json"
    patch_key = f"{EVAL_PATCHES_PREFIX}{local_id}.diff"
    res_key   = f"{EVAL_RESULTS_PREFIX}{run_id}/{local_id}.json"

    pred_text  = _get_text(s3, pred_key)
    patch_text = _get_text(s3, patch_key)
    result_text = _get_text(s3, res_key)

    if pred_text is None:
        console.print(f"[yellow][SKIP][/yellow] {local_id}: prediction not found")
        return None
    if patch_text is None:
        console.print(f"[yellow][SKIP][/yellow] {local_id}: clean patch not found")
        return None

    hunks = parse_diff(patch_text)
    if not hunks:
        console.print(f"[yellow][SKIP][/yellow] {local_id}: no GT hunks extracted from patch")
        return None

    spans = _parse_prediction(pred_text)
    metrics = evaluate_sample(spans, hunks)

    # Parse run metadata from result.json if available
    agent = model = config = ""
    if result_text:
        try:
            res = json.loads(result_text)
            agent  = res.get("agent", "")
            model  = res.get("model", "")
            config = res.get("config", "")
        except (json.JSONDecodeError, TypeError):
            pass

    return {
        "local_id": local_id,
        "metrics": metrics,
        "prediction_json": pred_text,
        "agent": agent,
        "model": model,
        "config": config,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Score eval predictions and write results to the DB"
    )
    parser.add_argument("--run-id", required=True,
                        help='Run identifier, e.g. "opencode+minimax-m2+main"')
    parser.add_argument("--access-key", default=os.getenv("S3_ACCESS_KEY"))
    parser.add_argument("--secret-key", default=os.getenv("S3_SECRET_KEY"))
    parser.add_argument("--workers", type=int, default=16,
                        help="Parallel S3 fetch workers (default: 16)")
    parser.add_argument("--no-db", action="store_true",
                        help="Skip writing to the database (print summary only)")
    parser.add_argument("--instance-list", default=None,
                        help="Path to JSON file with list of local_ids to restrict scoring to")
    args = parser.parse_args()

    if not args.access_key or not args.secret_key:
        parser.error("S3 credentials required")

    run_id = args.run_id
    s3 = _s3_client(args.access_key, args.secret_key)

    with console.status(f"Listing predictions for run '{run_id}'…"):
        local_ids = _list_prediction_ids(s3, run_id)

    if not local_ids:
        console.print(f"[yellow]No predictions found for run '{run_id}'.[/yellow]")
        return

    if args.instance_list:
        with open(args.instance_list) as f:
            allowed_ids = set(json.load(f))
        local_ids = [i for i in local_ids if i in allowed_ids]
        console.print(f"After instance list filter: [bold]{len(local_ids)}[/bold] predictions.")

    console.print(f"[bold]{len(local_ids)}[/bold] predictions to score.")

    # -----------------------------------------------------------------------
    # Fetch and score in parallel
    # -----------------------------------------------------------------------
    scored: list[dict] = []
    failed = 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(),
    )
    with progress:
        task = progress.add_task("Scoring…", total=len(local_ids))
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(_fetch_and_score, s3, run_id, lid): lid
                for lid in local_ids
            }
            for future in as_completed(futures):
                result = future.result()
                if result is not None:
                    scored.append(result)
                else:
                    failed += 1
                progress.advance(task)

    if not scored:
        console.print("[red]No samples scored successfully.[/red]")
        return

    # -----------------------------------------------------------------------
    # Write to DB
    # -----------------------------------------------------------------------
    if not args.no_db:
        # Infer agent/model/config from first scored result if metadata is present;
        # fall back to parsing the run_id components.
        first = scored[0]
        agent  = first.get("agent")  or run_id.split("+")[0]
        model  = first.get("model")  or (run_id.split("+")[1] if "+" in run_id else "")
        config = first.get("config") or (run_id.split("+")[2] if run_id.count("+") >= 2 else "")

        db = ArvoDB()
        for item in scored:
            db.insert_eval_run(
                local_id=item["local_id"],
                run_id=run_id,
                agent=item.get("agent") or agent,
                model=item.get("model") or model,
                config=item.get("config") or config,
                metrics=item["metrics"],
                prediction=item["prediction_json"],
            )
        db.close()
        console.print(f"[green]Wrote {len(scored)} rows to eval_runs.[/green]")

    # -----------------------------------------------------------------------
    # Aggregate and print summary (macro-average over per-instance metrics)
    # -----------------------------------------------------------------------
    metric_keys = ["file_recall", "hunk_recall", "line_recall", "line_precision", "line_f1", "iou"]
    agg = {
        k: sum(item["metrics"][k] for item in scored) / len(scored)
        for k in metric_keys
    }

    table = Table(title=f"Aggregate Results — {run_id} (n={len(scored)})")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    for k in metric_keys:
        table.add_row(k, f"{agg[k]:.4f}")
    console.print(table)

    if failed:
        console.print(f"[yellow]{failed} instance(s) skipped (missing prediction or patch).[/yellow]")

    console.print(Panel(
        f"Run: [bold]{run_id}[/bold]   Scored: [green]{len(scored)}[/green]   "
        f"hunk_recall=[bold]{agg['hunk_recall']:.3f}[/bold]   iou=[bold]{agg['iou']:.3f}[/bold]",
        title="Summary",
    ))


if __name__ == "__main__":
    main()
