#!/bin/bash
set -eu

trap 'python3 /tools/_sidecar.py shutdown 2>/dev/null || true' EXIT

SRC_ROOT=/workspace/src
PATCH=/workspace/patch.diff
OUTPUT=/output

# Generate opencode config from env vars.
# MODEL is the bare model ID (e.g. "minimax-m2"); it will be referenced as "custom/{MODEL}".
python3 - << 'PYEOF'
import json, os, pathlib

model_id = os.environ["MODEL"]

cfg = {
    "$schema": "https://opencode.ai/config.json",
    "model": f"custom/{model_id}",
    "permission": {
        "external_directory": {
            "/workspace/**": "allow",
            "/output/**": "allow",
            "/tmp/**": "allow",
        }
    },
    "provider": {
        "custom": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {
                "apiKey": os.environ["OPENAI_API_KEY"],
                "baseURL": os.environ["OPENAI_BASE_URL"],
            },
            "models": {
                model_id: {"name": model_id},
            },
        }
    },
}

config_dir = pathlib.Path.home() / ".config" / "opencode"
config_dir.mkdir(parents=True, exist_ok=True)
(config_dir / "config.json").write_text(json.dumps(cfg, indent=2))
PYEOF

# Wait for the sidecar HTTP server to be ready.
echo "[agent] Waiting for sidecar..."
until curl -sf http://localhost:8080/health > /dev/null; do
    sleep 1
done
echo "[agent] Sidecar ready."

# Download the original patch to a known location.
# PATCH_DOWNLOAD_URL and GOOGLESOURCE are pre-computed by flbench.utils.get_patch_download_url
# and injected as env vars by the K8s manifest (via agent/job.py).
echo "[agent] Downloading patch from $PATCH_DOWNLOAD_URL..."
curl -fsSL -o "$PATCH" "$PATCH_DOWNLOAD_URL" \
    || { echo "[ERROR] Could not download patch from $PATCH_DOWNLOAD_URL"; exit 1; }
# googlesource returns base64-encoded content with ?format=TEXT
if [ "$GOOGLESOURCE" = true ]; then
    base64 -d "$PATCH" > "${PATCH}.decoded" && mv "${PATCH}.decoded" "$PATCH"
fi

# Find the git repo root using patch file paths for accuracy.
PATCH_FILE=$(grep "^--- a/" "$PATCH" | head -1 | sed 's|^--- a/||' | grep -v '/dev/null' || true)
WORKSPACE=""
if [ -n "$PATCH_FILE" ]; then
    while IFS= read -r _gitdir; do
        _repo=$(dirname "$_gitdir")
        if [ -e "$_repo/$PATCH_FILE" ]; then WORKSPACE="$_repo"; break; fi
    done < <(find "$SRC_ROOT" -name ".git" -maxdepth 5 -type d 2>/dev/null)
fi
[ -z "$WORKSPACE" ] && WORKSPACE=$(find "$SRC_ROOT" -name ".git" -maxdepth 5 -type d 2>/dev/null | head -1 | xargs -r dirname)
if [ -z "$WORKSPACE" ]; then
    echo "[ERROR] No git repository found under $SRC_ROOT"
    exit 1
fi
echo "[agent] Workspace: $WORKSPACE"

# Run the PoC now (before the agent) to capture the crash output.
echo "[agent] Capturing crash output..."
python3 - << 'PYEOF' > /tmp/crash_output.txt 2>/dev/null
import urllib.request, json
try:
    req = urllib.request.Request("http://localhost:8080/poc", method="POST", data=b"")
    with urllib.request.urlopen(req, timeout=180) as resp:
        r = json.loads(resp.read())
    output = (r.get("stdout") or "") + (r.get("stderr") or "")
    print(output if output.strip() else "(crash output unavailable: PoC produced no output)")
except Exception as e:
    print(f"(crash output unavailable: {e})")
PYEOF
echo "[agent] Crash output saved to /tmp/crash_output.txt."

# Download the prompt file from S3.
echo "[agent] Downloading prompt..."
wget -q -O /tmp/prompt.md "$PROMPT_URL" \
    || { echo "[ERROR] Could not download prompt from $PROMPT_URL"; exit 1; }

# Run the coding agent.
cd "$WORKSPACE"

# Trust all directories regardless of ownership (source-init copies files as a
# different UID, which triggers Git's dubious ownership check).
git config --global --add safe.directory '*'

# Set git identity via env vars (highest precedence, applies to all git calls).
export GIT_AUTHOR_NAME="FLBench Agent"
export GIT_AUTHOR_EMAIL="flbench@localhost"
export GIT_COMMITTER_NAME="FLBench Agent"
export GIT_COMMITTER_EMAIL="flbench@localhost"

# Deinit submodules so that broken submodule state (missing .git dirs) does not
# cause git add/commit/diff to fail.  The agent only modifies main-repo source.
git submodule deinit -f --all 2>/dev/null || true

# Commit the current state (including any pre-existing dirty changes) as a baseline,
# so we can later isolate only the agent's changes via git diff.
git add -A
git commit --no-verify --allow-empty -m "[flbench-baseline]" --quiet
BASELINE=$(git rev-parse HEAD)

# Write baseline commit hash for the agent to reference when generating its patch.
echo "$BASELINE" > /tmp/baseline_commit

opencode run "$(cat /tmp/prompt.md)" || true

# Pick up agent-written patch; fall back to automatic git diff if absent or empty.
if [ -s "$OUTPUT/patch.diff" ]; then
    echo "[agent] Using agent-written patch."
else
    echo "[agent] No agent patch found; capturing diff automatically."
    git add -A
    git commit --no-verify --allow-empty -m "[flbench-agent]" --quiet
    git diff "$BASELINE"..HEAD > "$OUTPUT/patch.diff"
fi
patch_size=$(wc -c < "$OUTPUT/patch.diff")

# Verify the patch applies cleanly to the baseline commit using a temp worktree.
PATCH_APPLIES=false
if [ "$patch_size" -gt 0 ]; then
    TMPWT=$(mktemp -d)
    if git worktree add "$TMPWT" "$BASELINE" --quiet 2>/dev/null; then
        if git -C "$TMPWT" apply --check "$OUTPUT/patch.diff" 2>/dev/null; then
            PATCH_APPLIES=true
        else
            echo "[agent] WARN: patch does not apply cleanly to baseline."
        fi
        git worktree remove "$TMPWT" --force --quiet 2>/dev/null || true
    fi
fi
echo "[agent] patch_applies=$PATCH_APPLIES"

# Read the agent's summary, falling back to a placeholder if not written.
SUMMARY_FILE="$OUTPUT/summary.txt"
if [ -f "$SUMMARY_FILE" ]; then
    AGENT_SUMMARY=$(cat "$SUMMARY_FILE")
else
    AGENT_SUMMARY="(agent summary missing)"
fi

# Determine result status by whether the agent produced a patch.
if [ "$patch_size" -gt 0 ]; then
    STATUS="success"
else
    STATUS="no_changes"
fi

python3 -c "
import json, sys
summary       = sys.argv[1]
status        = sys.argv[2]
patch_applies = sys.argv[3] == 'true'
print(json.dumps({'local_id': $LOCAL_ID, 'status': status, 'summary': summary, 'patch_applies': patch_applies}))
" "$AGENT_SUMMARY" "$STATUS" "$PATCH_APPLIES" > "$OUTPUT/result.json"

# Upload patch and result to S3.
wget -q -O /dev/null \
    --method=PUT \
    --header="Content-Type: text/plain" \
    --body-file="$OUTPUT/patch.diff" \
    "$PATCH_PRESIGNED_URL" \
    && echo "[agent] Patch uploaded." \
    || echo "[WARN] Patch upload failed."

wget -q -O /dev/null \
    --method=PUT \
    --header="Content-Type: application/json" \
    --body-file="$OUTPUT/result.json" \
    "$RESULT_PRESIGNED_URL" \
    && echo "[agent] Result uploaded." \
    || echo "[WARN] Result upload failed."

echo "[agent] Done."
