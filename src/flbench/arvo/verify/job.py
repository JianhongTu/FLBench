"""Generate K8s Job manifests for ARVO patch verification."""

from pathlib import Path

_TEMPLATE = (Path(__file__).parents[4] / "k8s" / "patch-verification-job.yaml").read_text()


def get_patch_download_url(patch_url: str) -> str:
    """Convert a web-view patch URL to a directly downloadable diff URL."""
    url = patch_url.rstrip("/")
    if "github.com" in url and not url.endswith(".patch"):
        return url + ".patch"
    # googlesource: add ?format=TEXT to get a plain-text diff
    if "googlesource.com" in url:
        return url + "?format=TEXT"
    return url


def make_job_manifest(
    local_id: int,
    patch_url: str,
    presigned_url: str,
    namespace: str = "default",
    timeout: int = 120,
) -> str:
    """Return a filled-in K8s Job manifest YAML string."""
    patch_download_url = get_patch_download_url(patch_url)
    return (
        _TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{patch_download_url}", patch_download_url)
        .replace("{presigned_url}", presigned_url)
        .replace("{timeout}", str(timeout))
    )
