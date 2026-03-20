"""Shared utilities for the FLBench codebase."""

import re
from urllib.parse import urlparse

# GitLab-based hosting that does not have "gitlab" in the domain name
_GITLAB_HOSTS = frozenset({
    "foss.heptapod.net",
    "invent.kde.org",
    "code.qt.io",
    "code.videolan.org",
})

# Gitiles-based hosting (returns base64-encoded diffs with ?format=TEXT, same as googlesource)
_GITILES_HOSTS = frozenset({
    "git.libreoffice.org",
})


def _fix_fused_hash(url: str) -> str:
    """Fix URLs where a 40-char hex hash was concatenated to a path segment
    without a separator (data-quality issue from scraping).

    Example (bad):  .../graphicsmagick53ff1a445fb6d04ef4a337bb7ab0a09c53a24216
    Example (fixed):.../graphicsmagick/-/commit/53ff1a445fb6d04ef4a337bb7ab0a09c53a24216
    """
    if not re.search(r"[^/=?;#][0-9a-f]{40}$", url):
        return url

    prefix = url[:-40]       # everything before the 40-char hash
    hash_val = url[-40:]

    parsed = urlparse(url)
    host = parsed.netloc.lower()

    # GitLab-based hosts: /-/commit/HASH  (our existing /-/commit/ → .patch transform then applies)
    if "gitlab" in host or "heptapod" in host or host in _GITLAB_HOSTS:
        prefix = re.sub(r"\.git$", "", prefix)
        return f"{prefix}/-/commit/{hash_val}"

    # Mercurial/hgweb hosts: restore the missing slash only;
    # the existing hgweb transform in get_patch_download_url will add /raw-rev/
    if re.match(r"hg\.", host):
        return f"{prefix}/{hash_val}"

    # Gitiles hosts: /+/HASH^!  (^! = commit diff; get_patch_download_url will add ?format=TEXT)
    if host in _GITILES_HOSTS:
        return f"{prefix}/+/{hash_val}^!"

    # cgit and other HTTP/HTTPS git hosts: /patch/?id=HASH is the raw download endpoint
    if parsed.scheme in ("http", "https"):
        return f"{prefix}/patch/?id={hash_val}"

    # git:// protocol or other non-HTTP — cannot be fixed
    return url


def get_patch_download_url(patch_url: str) -> str:
    """Convert a web-view patch URL to a directly downloadable diff URL.

    Handles GitHub, googlesource, hgweb, GitLab, and gitweb URL formats.
    Returns the URL unchanged if no known pattern matches.
    """
    url = _fix_fused_hash(patch_url.rstrip("/"))
    if "github.com" in url:
        # GitHub commit URL: append .patch
        return url if url.endswith(".patch") else url + ".patch"
    if "googlesource.com" in url or any(h in url for h in _GITILES_HOSTS):
        # googlesource / Gitiles: ?format=TEXT returns base64-encoded plain-text diff
        return url + "?format=TEXT"
    if re.match(r"https?://hg\.", url):
        # hgweb (e.g. hg.nginx.org, hg.mozilla.org): insert /raw-rev/ before the 40-char hex hash
        return re.sub(r"/([0-9a-f]{40})$", r"/raw-rev/\1", url)
    if "/-/commit/" in url:
        # GitLab: append .patch to the commit URL
        return url if url.endswith(".patch") else url + ".patch"
    if "/commitdiff/" in url:
        # gitweb (e.g. git.ffmpeg.org): replace /commitdiff/ with /patch/
        return url.replace("/commitdiff/", "/patch/")
    if "/commit/?id=" in url:
        # cgit (e.g. code.qt.io, w1.fi): /commit/?id=HASH → /patch/?id=HASH
        return url.replace("/commit/?id=", "/patch/?id=")
    if re.search(r"/commit/[0-9a-f]{40}$", url):
        # Gitea and similar hosts: /commit/HASH → /commit/HASH.patch
        return url + ".patch"
    if "a=commitdiff" in url:
        # gitweb query-param style (e.g. sourceware.org): a=commitdiff → a=patch
        return url.replace("a=commitdiff", "a=patch")
    return url


def is_googlesource(patch_url: str) -> bool:
    """Return True if the URL requires base64 decoding after download (googlesource or Gitiles)."""
    return "googlesource.com" in patch_url or any(h in patch_url for h in _GITILES_HOSTS)
