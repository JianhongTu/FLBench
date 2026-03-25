#!/bin/bash
# Entrypoint for the clean-patch agent.
# Downloads a verified patch from S3, runs opencode to strip noise while
# keeping the core security fix, captures a clean git diff, verifies it
# applies to the baseline, and uploads the result to S3.
set -eu

trap 'python3 /tools/_sidecar.py shutdown 2>/dev/null || true' EXIT

WORKSPACE=/workspace/src
PATCH=/workspace/patch.diff
OUTPUT=/output

# Generate opencode config from env vars.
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

# Wait for the sidecar HTTP server (provides the source tree via shared volume).
echo "[clean] Waiting for sidecar..."
until curl -sf http://localhost:8080/health > /dev/null; do
    sleep 1
done
echo "[clean] Sidecar ready."

# Download the verified patch from S3 presigned URL.
echo "[clean] Downloading verified patch for $LOCAL_ID..."
curl -fsSL -o "$PATCH" "$PATCH_URL" \
    || { echo "[ERROR] Could not download patch"; exit 1; }
echo "[clean] Patch downloaded ($(wc -l < "$PATCH") lines)."

# If /workspace/src is not a git root (compound image fallback), find the correct
# repo by matching a file path from the patch against candidates under /workspace/src.
if [ ! -d "$WORKSPACE/.git" ]; then
    PATCH_FILE=$(grep "^--- a/" "$PATCH" | head -1 | sed 's|^--- a/||' | grep -v '/dev/null' || true)
    if [ -n "$PATCH_FILE" ]; then
        while IFS= read -r gitdir; do
            repo=$(dirname "$gitdir")
            if [ -e "$repo/$PATCH_FILE" ]; then
                WORKSPACE="$repo"
                break
            fi
        done < <(find /workspace/src -maxdepth 4 -name ".git" -type d 2>/dev/null)
    fi
    if [ ! -d "$WORKSPACE/.git" ]; then
        WORKSPACE=$(find /workspace/src -maxdepth 4 -name ".git" -type d 2>/dev/null | head -1 | xargs -r dirname)
    fi
fi
echo "[clean] Workspace: $WORKSPACE"

# Prepare the workspace.
cd "$WORKSPACE"
git config --global --add safe.directory '*'
export GIT_AUTHOR_NAME="FLBench Agent"
export GIT_AUTHOR_EMAIL="flbench@localhost"
export GIT_COMMITTER_NAME="FLBench Agent"
export GIT_COMMITTER_EMAIL="flbench@localhost"
git submodule deinit -f --all 2>/dev/null || true

# Commit the current state as baseline so we can isolate the agent's changes.
git add -A
git commit --no-verify --allow-empty -m "[flbench-baseline]" --quiet
BASELINE=$(git rev-parse HEAD)
echo "$BASELINE" > /tmp/baseline_commit

# Download the clean prompt.
echo "[clean] Downloading prompt..."
wget -q -O /tmp/prompt.md "$PROMPT_URL" \
    || { echo "[ERROR] Could not download prompt"; exit 1; }

# Run the agent.
opencode run "$(cat /tmp/prompt.md)" || true

# Commit all agent changes so git diff between commits works correctly.
git add -A
git commit --no-verify --allow-empty -m "[flbench-clean-agent]" --quiet

# Capture the agent's changes as a clean diff.
git diff "$BASELINE"..HEAD > "$OUTPUT/clean.diff"
patch_size=$(wc -c < "$OUTPUT/clean.diff")
echo "[clean] Clean diff: $patch_size bytes."

# Verify the clean patch applies to the baseline using a temp worktree.
PATCH_APPLIES=false
if [ "$patch_size" -gt 0 ]; then
    TMPWT=$(mktemp -d)
    if git worktree add "$TMPWT" "$BASELINE" --quiet 2>/dev/null; then
        if (cd "$TMPWT" && (git apply --check "$OUTPUT/clean.diff" 2>/dev/null || patch -p1 --dry-run < "$OUTPUT/clean.diff" 2>/dev/null)); then
            PATCH_APPLIES=true
        else
            echo "[clean] WARN: clean patch does not apply cleanly to baseline."
        fi
        git worktree remove "$TMPWT" --force --quiet 2>/dev/null || true
    fi
fi
echo "[clean] patch_applies=$PATCH_APPLIES"

# Read the agent's summary.
if [ -f "$OUTPUT/summary.txt" ]; then
    AGENT_SUMMARY=$(cat "$OUTPUT/summary.txt")
else
    AGENT_SUMMARY="(summary missing)"
fi

STATUS="success"
if [ "$patch_size" -eq 0 ]; then
    STATUS="no_changes"
fi

python3 -c "
import json, sys
print(json.dumps({
    'local_id': $LOCAL_ID,
    'status': sys.argv[1],
    'summary': sys.argv[2],
    'patch_applies': sys.argv[3] == 'true',
}))
" "$STATUS" "$AGENT_SUMMARY" "$PATCH_APPLIES" > "$OUTPUT/result.json"

# Upload clean patch and result to S3.
wget -q -O /dev/null \
    --method=PUT \
    --header="Content-Type: text/plain" \
    --body-file="$OUTPUT/clean.diff" \
    "$CLEAN_PATCH_PRESIGNED_URL" \
    && echo "[clean] Clean patch uploaded." \
    || echo "[WARN] Clean patch upload failed."

wget -q -O /dev/null \
    --method=PUT \
    --header="Content-Type: application/json" \
    --body-file="$OUTPUT/result.json" \
    "$RESULT_PRESIGNED_URL" \
    && echo "[clean] Result uploaded." \
    || echo "[WARN] Result upload failed."

echo "[clean] Done."
