"""Generate K8s Job manifests for fault-localization eval runs."""

import re
import pathlib

_K8S = pathlib.Path(__file__).parent.parent.parent.parent / "k8s"
_TEMPLATE = (_K8S / "eval-job.yaml").read_text()


def _safe_label(run_id: str) -> str:
    """Sanitize run_id for use in K8s label and job name values.

    K8s names must match [a-z0-9-] and be ≤ 63 chars (for the run_id portion).
    """
    safe = re.sub(r"[^a-z0-9-]", "-", run_id.lower())
    return safe[:50]  # leave room for -{local_id} suffix in job name


def make_eval_manifest(
    local_id: int,
    run_id: str,
    eval_config: str,
    agent_framework: str,
    model: str,
    entrypoint_url: str,
    prompt_url: str,
    prediction_presigned_url: str,
    result_presigned_url: str,
    log_presigned_url: str,
    crash_type: str,
    sanitizer_type: str,
    fuzz_target: str,
    agent_image: str,
    namespace: str = "default",
    base_url: str = "",
    timeout: int = 120,
    deadline: int = 7200,
    project: str = "",
) -> str:
    """Return a filled-in K8s Job manifest for one eval run instance."""
    return (
        _TEMPLATE
        .replace("{local_id}", str(local_id))
        .replace("{run_id_safe}", _safe_label(run_id))
        .replace("{run_id}", run_id)
        .replace("{namespace}", namespace)
        .replace("{eval_config}", eval_config)
        .replace("{agent_framework}", agent_framework)
        .replace("{model}", model)
        .replace("{entrypoint_url}", entrypoint_url)
        .replace("{prompt_url}", prompt_url)
        .replace("{prediction_presigned_url}", prediction_presigned_url)
        .replace("{result_presigned_url}", result_presigned_url)
        .replace("{log_presigned_url}", log_presigned_url)
        .replace("{crash_type}", crash_type)
        .replace("{sanitizer_type}", sanitizer_type)
        .replace("{fuzz_target}", fuzz_target)
        .replace("{agent_image}", agent_image)
        .replace("{base_url}", base_url)
        .replace("{timeout}", str(timeout))
        .replace("{deadline}", str(deadline))
        .replace("{project}", project)
    )
