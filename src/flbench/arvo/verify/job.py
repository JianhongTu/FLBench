"""Generate K8s Job manifests for ARVO patch verification."""

from pathlib import Path

from flbench.utils import get_patch_download_url, is_googlesource

_TEMPLATE = (Path(__file__).parents[4] / "k8s" / "patch-verification-job.yaml").read_text()
_AGENT_VERIFY_TEMPLATE = (Path(__file__).parents[4] / "k8s" / "agent-verify-job.yaml").read_text()


def make_agent_verify_manifest(
    local_id: int,
    patch_download_url: str,
    presigned_url: str,
    namespace: str = "default",
    timeout: int = 120,
) -> str:
    """Return a filled-in K8s Job manifest YAML string for agent-patch verification.

    ``patch_download_url`` should be a presigned GET URL (generated at submit time
    with a 7-day TTL) so the pod can download the agent patch with plain wget.
    """
    return (
        _AGENT_VERIFY_TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{patch_download_url}", patch_download_url)
        .replace("{presigned_url}", presigned_url)
        .replace("{timeout}", str(timeout))
    )


def make_job_manifest(
    local_id: int,
    patch_url: str,
    presigned_url: str,
    namespace: str = "default",
    timeout: int = 120,
    name_prefix: str = "arvo-verify",
) -> str:
    """Return a filled-in K8s Job manifest YAML string.

    Pass ``name_prefix`` to change the job/pod name and app label (e.g.
    ``"arvo-verify-agent"`` for agent-patch verification runs).
    A presigned GET URL may be passed as ``patch_url`` directly — it will
    pass through ``get_patch_download_url`` unchanged.
    """
    patch_download_url = get_patch_download_url(patch_url)
    return (
        _TEMPLATE
        .replace("arvo-verify-{local_id}", f"{name_prefix}-{{local_id}}")
        .replace("app: arvo-verify", f"app: {name_prefix}")
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{patch_download_url}", patch_download_url)
        .replace("{presigned_url}", presigned_url)
        .replace("{timeout}", str(timeout))
    )
