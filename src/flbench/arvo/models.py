from dataclasses import dataclass
from typing import Optional


@dataclass
class ArvoBug:
    local_id: int
    project: str
    reproduced: bool
    reproducer_vul: Optional[str]
    reproducer_fix: Optional[str]
    patch_located: bool
    patch_url: Optional[str]
    verified: bool
    status: str
    fuzz_target: Optional[str]
    fuzz_engine: Optional[str]
    sanitizer: Optional[str]
    crash_type: Optional[str]
    crash_output: Optional[str]
    severity: Optional[str]
    report: Optional[str]
    fix_commit: Optional[str]
    language: Optional[str]
    repo_addr: Optional[str]
    submodule_bug: bool
