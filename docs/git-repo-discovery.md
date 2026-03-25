# Git Repo Discovery: Issue & Fixes

## The Problem

ARVO container images (`n132/arvo:{id}-vul`) have two structures:

1. **Simple**: WORKDIR = `/src/projectname` — the git repo is directly at WORKDIR
2. **Compound**: WORKDIR = `/src` — a non-git parent containing multiple git repos
   (e.g. `/src/mruby/`, `/src/aflplusplus/`, `/src/libprotobuf-mutator/`)

The original code used `find /src -name ".git" | head -1 | xargs dirname` everywhere,
which picks an **arbitrary** repo (filesystem ordering). For compound images this
could select `aflplusplus` or another unrelated repo instead of the target project,
causing patch application to silently fail or succeed on the wrong codebase.

This affected verified entries — a patch that was already confirmed to fix a
vulnerability could fail or be applied to the wrong project in subsequent pipelines.

## The Fix

Use the **patch file paths** to identify the correct repo:

```bash
PATCH_FILE=$(grep "^--- a/" /path/to/patch.diff | head -1 | sed 's|^--- a/||' | grep -v '/dev/null' || true)
GIT_ROOT=""
if [ -n "$PATCH_FILE" ]; then
    while IFS= read -r _gitdir; do
        _repo=$(dirname "$_gitdir")
        if [ -e "$_repo/$PATCH_FILE" ]; then GIT_ROOT="$_repo"; break; fi
    done < <(find /src -name ".git" -maxdepth 5 -type d 2>/dev/null)
fi
[ -z "$GIT_ROOT" ] && GIT_ROOT=$(find /src -name ".git" -maxdepth 5 -type d 2>/dev/null | head -1 | xargs -I% dirname %)
[ -z "$GIT_ROOT" ] && GIT_ROOT=/src
```

Also: init containers must use `cp -a . /shared/src/` (copy from WORKDIR) instead of
`cp -a /src/. /shared/src/` (copy from hardcoded `/src`), so the agent only sees the
target project's files.

## Status

| File | Issue | Fix | Status |
|------|-------|-----|--------|
| `k8s/patch-verification-job.yaml:105` | `find \| head -1` for GIT_ROOT | patch-path matching | ✅ Fixed |
| `k8s/agent-verify-job.yaml:101` | `find \| head -1` for GIT_ROOT | patch-path matching | ✅ Fixed |
| `k8s/final-verify-job.yaml:101` | `find \| head -1` for GIT_ROOT | patch-path matching | ✅ Fixed |
| `k8s/clean-verify-job.yaml:101` | `find \| head -1` for GIT_ROOT | patch-path matching | ✅ Fixed |
| `k8s/agent-job.yaml:40` | init container `cp -a /src/.` | `cp -a .` (use WORKDIR) | ✅ Fixed |
| `src/flbench/agent/image/entrypoint.sh:11` | `find \| head -1`, before patch download | patch-path matching after patch download | ✅ Fixed |
| `src/flbench/agent/image/clean_entrypoint.sh` | `WORKSPACE=/workspace/src` hardcoded | `cp -a .` + patch-path fallback | ✅ Fixed |
| `k8s/source-extract-job.yaml:55` | `find \| head -1` as fallback | low priority — primary uses remote URL matching | ⚠️ Deferred |

## Known Affected Entries

Entries confirmed to have compound WORKDIR = `/src` with multiple git repos:
- `42513169` — mruby (also contains aflplusplus, libprotobuf-mutator, mruby_seeds)
- `42529838` — unknown (same symptom observed)
- `42509570` — elfutils (WORKDIR = `/src/elfutils`, was picking aflplusplus)
- `42518753` — ghostpdl (WORKDIR = `/src/ghostpdl`)

## Validation

After fixes, re-run debug sample to confirm workspace detection is correct:
```bash
micromamba run -n flbench python -m flbench.agent.submit --mode clean --limit 5
```
