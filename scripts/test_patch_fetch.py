"""Test that patch URLs in arvo.db are downloadable and contain valid diff content.

Usage:
    python scripts/test_patch_fetch.py                    # sample 50 random entries
    python scripts/test_patch_fetch.py --limit 200        # sample 200
    python scripts/test_patch_fetch.py --ids 42500429 42472101  # test specific IDs
    python scripts/test_patch_fetch.py --domain github.com      # filter by URL domain
    python scripts/test_patch_fetch.py --status failed:download_patch  # re-test previously failed
"""

import argparse
import base64
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

from rich.console import Console
from rich.table import Table

# Add src/ to path so we can import flbench without installing
sys.path.insert(0, str(__import__("pathlib").Path(__file__).parents[1] / "src"))

from flbench.arvo import ArvoDB
from flbench.utils import get_patch_download_url, is_googlesource

console = Console()

_DIFF_MARKERS = (b"diff --git", b"--- a/", b"+++ b/", b"@@ -", b"Index: ")
_HTML_MARKERS = (b"<html", b"<!doctype", b"<HTML", b"<!DOCTYPE")

_HEADERS = {
    # git/2.x bypasses bot-detection on hosting sites like git.ffmpeg.org / cgit.ghostscript.com
    "User-Agent": "git/2.39.0",
    "Accept": "*/*",
}


def _is_valid_diff(content: bytes) -> bool:
    """Return True if the content looks like a code patch, not HTML or garbage."""
    if not content:
        return False
    # Only check the first 256 bytes for HTML markers — real HTML pages have
    # DOCTYPE/html at the very top, but valid diffs may contain these strings
    # much later (e.g. a patch that adds <!DOCTYPE to an XML file).
    header = content[:256].lower()
    if any(m.lower() in header for m in _HTML_MARKERS):
        return False
    return any(m in content for m in _DIFF_MARKERS)


def _fetch_patch(original_url: str, timeout: int = 30) -> tuple[bool, str, int]:
    """Download the patch and validate it.

    Returns (is_valid, reason, size_bytes).
    Retries up to 3 times with exponential backoff on HTTP 429.
    """
    import time

    download_url = get_patch_download_url(original_url)
    req = urllib.request.Request(download_url, headers=_HEADERS)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content = resp.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                wait = 2 ** attempt  # 1s, 2s, 4s
                time.sleep(wait)
                continue
            return False, f"HTTP {e.code}", 0
        except urllib.error.URLError as e:
            return False, f"URLError: {e.reason}", 0
        except Exception as e:
            return False, f"Error: {e}", 0
    else:
        return False, "HTTP 429 (rate limited after retries)", 0

    if is_googlesource(original_url):
        try:
            content = base64.b64decode(content)
        except Exception as e:
            return False, f"base64 decode failed: {e}", len(content)

    if _is_valid_diff(content):
        return True, "ok", len(content)
    else:
        snippet = content[:120].decode(errors="replace").replace("\n", " ")
        return False, f"invalid content: {snippet!r}", len(content)


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate patch downloads from arvo.db")
    parser.add_argument("--limit", type=int, default=50, help="Number of entries to sample (default: 50)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    parser.add_argument("--ids", type=int, nargs="+", help="Test specific local_ids only")
    parser.add_argument("--domain", help="Filter entries whose patch_url contains this domain")
    parser.add_argument("--status", help="Filter by DB status (e.g. 'failed:download_patch')")
    parser.add_argument("--workers", type=int, default=4, help="Parallel download threads (default: 4)")
    parser.add_argument("--timeout", type=int, default=30, help="Per-request timeout in seconds (default: 30)")
    args = parser.parse_args()

    db = ArvoDB()

    if args.ids:
        placeholders = ",".join("?" * len(args.ids))
        df = db.query(f"SELECT localId, patch_url, status FROM arvo WHERE localId IN ({placeholders})", tuple(args.ids))
    else:
        sql = "SELECT localId, patch_url, status FROM arvo WHERE patch_url IS NOT NULL AND patch_url != ''"
        params: list = []
        if args.status:
            sql += " AND status = ?"
            params.append(args.status)
        df = db.query(sql, tuple(params))
        if args.domain:
            df = df[df["patch_url"].str.contains(args.domain, na=False)]
        n = min(args.limit, len(df))
        df = df.sample(n=n, random_state=args.seed).reset_index(drop=True)

    db.close()

    if df.empty:
        console.print("[yellow]No entries matched the filter.[/yellow]")
        return

    console.print(f"Testing [bold]{len(df)}[/bold] patch URL(s)…\n")

    rows = list(df.itertuples(index=False))
    results: dict[int, tuple[bool, str, int, str]] = {}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(_fetch_patch, row.patch_url, args.timeout): row
            for row in rows
        }
        done = 0
        for future in as_completed(futures):
            row = futures[future]
            is_valid, reason, size = future.result()
            download_url = get_patch_download_url(row.patch_url)
            domain = urlparse(download_url).netloc
            results[row.local_id] = (is_valid, reason, size, domain)
            done += 1
            status_str = "[green]ok[/green]" if is_valid else f"[red]FAIL[/red]"
            console.print(f"  [{done}/{len(rows)}] {row.local_id:>10}  {status_str}  {reason[:80]}")

    # Summary table
    passed = sum(1 for v, *_ in results.values() if v)
    failed = len(results) - passed

    console.print()
    if failed > 0:
        table = Table(title="Failed entries", header_style="bold cyan", show_lines=False)
        table.add_column("local_id", style="dim", no_wrap=True)
        table.add_column("domain", overflow="fold")
        table.add_column("size", justify="right")
        table.add_column("reason", overflow="fold")

        for row in rows:
            is_valid, reason, size, domain = results[row.local_id]
            if is_valid:
                continue
            size_str = f"{size:,}" if size else "-"
            table.add_row(str(row.local_id), domain, size_str, reason)

        console.print(table)
    console.print(
        f"\n[bold green]{passed} passed[/bold green]  "
        f"[bold red]{failed} failed[/bold red]  "
        f"out of {len(results)} total"
    )

    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
