"""Submit K8s patch-verification jobs for unverified ARVO entries.

Usage:
    python -m flbench.arvo.verify.submit \\
        --access-key KEY --secret-key SECRET \\
        --namespace my-ns --limit 100
"""

import argparse
import subprocess

import boto3
from botocore.client import Config
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Confirm
from rich.table import Table

from flbench.arvo import ArvoDB
from .job import make_job_manifest

console = Console()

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


def _presigned_put_url(s3, local_id: int, ttl: int = 86400) -> str:
    return s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": f"{RESULTS_PREFIX}{local_id}.json",
            "ContentType": "application/json",
        },
        ExpiresIn=ttl,
    )


def _apply(manifest: str, dry_run: bool) -> str | None:
    """Apply a manifest via kubectl. Returns error string or None on success."""
    if dry_run:
        console.print(manifest, markup=False)
        console.rule()
        return None
    result = subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=manifest,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        return result.stderr.strip()
    return None


def _preview_table(df) -> Table:
    t = Table(title="Jobs to submit", header_style="bold cyan", show_lines=False)
    t.add_column("local_id", style="dim", no_wrap=True)
    t.add_column("patch_url", overflow="fold")
    for _, row in df.head(10).iterrows():
        t.add_row(str(int(row["local_id"])), row["patch_url"])
    if len(df) > 10:
        t.add_row("…", f"({len(df) - 10} more)")
    return t


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Submit ARVO patch verification jobs to K8s"
    )
    parser.add_argument("--access-key", required=True, help="S3 access key")
    parser.add_argument("--secret-key", required=True, help="S3 secret key")
    parser.add_argument("--namespace", default="default", help="K8s namespace")
    parser.add_argument("--limit", type=int, default=None, help="Max jobs to submit")
    parser.add_argument("--language", default=None, help="Filter by language (e.g. c++)")
    parser.add_argument("--timeout", type=int, default=120, help="PoC run timeout (seconds)")
    parser.add_argument("--dry-run", action="store_true", help="Print manifests, do not apply")
    args = parser.parse_args()

    console.print(Panel.fit(
        "[bold]ARVO Patch Verification — Job Submitter[/bold]",
        border_style="cyan",
    ))

    # 1. Load entries from DB
    with console.status("Loading unverified entries from arvo.db…"):
        with ArvoDB() as db:
            if args.language:
                df = db.filter(verified=0, language=args.language)[["local_id", "patch_url"]]
            else:
                df = db.query("SELECT localId, patch_url FROM arvo WHERE verified = 0")
            if args.limit:
                df = df.head(args.limit)

    if df.empty:
        console.print("[yellow]No unverified entries found.[/yellow]")
        return

    # 2. Show preview and confirm
    console.print(_preview_table(df))
    console.print(
        f"  Namespace : [bold]{args.namespace}[/bold]\n"
        f"  PoC timeout: [bold]{args.timeout}s[/bold]\n"
        f"  Dry run   : [bold]{args.dry_run}[/bold]"
    )

    if not args.dry_run and not Confirm.ask(f"\nSubmit [bold]{len(df)}[/bold] job(s)?"):
        console.print("[yellow]Aborted.[/yellow]")
        return

    # 3. Connect to S3
    with console.status("Connecting to S3…"):
        s3 = _s3_client(args.access_key, args.secret_key)

    # 4. Submit with progress bar
    submitted = errors = 0
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    with progress:
        task = progress.add_task("Submitting jobs…", total=len(df))
        for _, row in df.iterrows():
            local_id = int(row["local_id"])
            presigned_url = _presigned_put_url(s3, local_id)
            manifest = make_job_manifest(
                local_id=local_id,
                patch_url=row["patch_url"],
                presigned_url=presigned_url,
                namespace=args.namespace,
                timeout=args.timeout,
            )
            err = _apply(manifest, args.dry_run)
            if err:
                console.print(f"[red][ERROR][/red] {local_id}: {err}")
                errors += 1
            else:
                submitted += 1
            progress.advance(task)

    # 5. Summary
    label = "Would submit" if args.dry_run else "Submitted"
    style = "green" if not errors else "yellow"
    console.print(
        f"\n[{style}]{label} {submitted} job(s)[/{style}]"
        + (f"  [red]{errors} error(s)[/red]" if errors else "")
    )


if __name__ == "__main__":
    main()
