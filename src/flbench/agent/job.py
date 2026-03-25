"""Generate K8s Job manifests for ARVO agent runs."""

import pathlib

from flbench.utils import get_patch_download_url, is_googlesource

_K8S = pathlib.Path(__file__).parent.parent.parent.parent / "k8s"
_TEMPLATE = (_K8S / "agent-job.yaml").read_text()
_CLEAN_TEMPLATE = (_K8S / "agent-clean-job.yaml").read_text()


def make_agent_clean_manifest(
    local_id: int,
    patch_url: str,
    prompt_url: str,
    entrypoint_url: str,
    clean_patch_presigned_url: str,
    result_presigned_url: str,
    agent_image: str,
    model: str,
    namespace: str = "default",
    base_url: str = "",
    deadline: int = 7200,
    project: str = "",
) -> str:
    """Return a filled-in K8s Job manifest for the clean-patch agent."""
    return (
        _CLEAN_TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{patch_url}", patch_url)
        .replace("{prompt_url}", prompt_url)
        .replace("{entrypoint_url}", entrypoint_url)
        .replace("{clean_patch_presigned_url}", clean_patch_presigned_url)
        .replace("{result_presigned_url}", result_presigned_url)
        .replace("{agent_image}", agent_image)
        .replace("{model}", model)
        .replace("{base_url}", base_url)
        .replace("{deadline}", str(deadline))
        .replace("{project}", project)
    )


def make_agent_manifest(
    local_id: int,
    patch_url: str,
    prompt_url: str,
    patch_presigned_url: str,
    result_presigned_url: str,
    agent_image: str,
    model: str,
    namespace: str = "default",
    base_url: str = "",
    timeout: int = 120,
    deadline: int = 7200,
    project: str = "",
) -> str:
    patch_download_url = get_patch_download_url(patch_url)
    googlesource = "true" if is_googlesource(patch_url) else "false"
    return (
        _TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{namespace}", namespace)
        .replace("{patch_download_url}", patch_download_url)
        .replace("{googlesource}", googlesource)
        .replace("{prompt_url}", prompt_url)
        .replace("{patch_presigned_url}", patch_presigned_url)
        .replace("{result_presigned_url}", result_presigned_url)
        .replace("{agent_image}", agent_image)
        .replace("{model}", model)
        .replace("{base_url}", base_url)
        .replace("{timeout}", str(timeout))
        .replace("{deadline}", str(deadline))
        .replace("{project}", project)
    )
