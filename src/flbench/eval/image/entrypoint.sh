#!/bin/bash
# Entrypoint for the fault-localization eval agent.
#
# Environment variables (injected by K8s manifest):
#   LOCAL_ID                 — ARVO local_id (integer)
#   EVAL_CONFIG              — "main" | "ablation1" | "ablation2" | "sanity"
#   AGENT_FRAMEWORK          — "opencode" | "claudecode" | "codex" | "mini-swe-agent"
#   MODEL                    — model ID passed to the agent framework
#   OPENAI_BASE_URL          — OpenAI-compatible endpoint (used by opencode/codex)
#   OPENAI_API_KEY           — API key (injected from K8s secret)
#   ANTHROPIC_API_KEY        — API key for claudecode (injected from K8s secret, optional)
#   PROMPT_URL               — presigned GET URL for the base prompt template
#   PREDICTION_PRESIGNED_URL — presigned PUT URL for uploading prediction.json
#   RESULT_PRESIGNED_URL     — presigned PUT URL for uploading result.json
#   CRASH_TYPE               — e.g. "Heap-buffer-overflow WRITE 4"  (PoC configs)
#   SANITIZER_TYPE           — e.g. "asan" | "msan" | "ubsan"       (PoC configs)
#   FUZZ_TARGET              — e.g. "curl_fuzzer_http"               (PoC configs)
#
# Config semantics:
#   main       — source + PoC binary at /workspace/poc + pre-run sanitizer report + run tool available
#   ablation1  — source + PoC binary at /workspace/poc + vulnerability metadata  (no run tool, no report)
#   ablation2  — source + pre-run sanitizer report + run tool available           (no PoC binary)
#   sanity     — pre-run sanitizer report + run tool available                    (no source, no PoC binary)
set -eu

trap 'python3 /tools/_sidecar.py shutdown 2>/dev/null || true' EXIT

OUTPUT=/output
WORKSPACE=/workspace/src
mkdir -p "$OUTPUT"

CONFIG="${EVAL_CONFIG:-main}"

# ---------------------------------------------------------------------------
# Wait for sidecar
# ---------------------------------------------------------------------------
echo "[eval] Waiting for sidecar..."
until curl -sf http://localhost:8080/health > /dev/null; do sleep 1; done
echo "[eval] Sidecar ready."

# ---------------------------------------------------------------------------
# Copy PoC binary to /workspace/poc  (main, ablation1)
# The agent can inspect the file but cannot execute it via our tool in ablation1.
# ---------------------------------------------------------------------------
POC_SECTION=""
if [ "$CONFIG" = "main" ] || [ "$CONFIG" = "ablation1" ]; then
    echo "[eval] Fetching PoC binary..."
    if curl -sf http://localhost:8080/poc-file -o /workspace/poc 2>/dev/null && [ -s /workspace/poc ]; then
        echo "[eval] PoC binary saved to /workspace/poc ($(wc -c < /workspace/poc) bytes)."
        POC_SECTION="## Proof-of-Concept Input

A fuzzer input (PoC) that triggers the vulnerability is available at \`/workspace/poc\`.
You may inspect it as a binary file to understand what input patterns exercise the bug.

**Vulnerability metadata:**
- Crash type: ${CRASH_TYPE:-unknown}
- Sanitizer: ${SANITIZER_TYPE:-unknown}
- Fuzz target: ${FUZZ_TARGET:-unknown}"
    else
        echo "[eval] WARN: PoC binary not available from sidecar; using metadata only."
        POC_SECTION="## Proof-of-Concept Information

**Vulnerability metadata:**
- Crash type: ${CRASH_TYPE:-unknown}
- Sanitizer: ${SANITIZER_TYPE:-unknown}
- Fuzz target: ${FUZZ_TARGET:-unknown}"
    fi
fi

# ---------------------------------------------------------------------------
# Pre-run PoC and capture sanitizer report  (main, ablation2, sanity)
# The sidecar blocks /poc for ablation1, so this is only reachable for the
# three configs that include the sanitizer report.
# ---------------------------------------------------------------------------
SANITIZER_SECTION=""
if [ "$CONFIG" = "main" ] || [ "$CONFIG" = "ablation2" ] || [ "$CONFIG" = "sanity" ]; then
    echo "[eval] Running PoC to capture sanitizer report..."
    python3 - << 'PYEOF' > /tmp/crash_output.txt 2>/dev/null
import urllib.request, json
try:
    req = urllib.request.Request("http://localhost:8080/poc", method="POST", data=b"")
    with urllib.request.urlopen(req, timeout=180) as resp:
        r = json.loads(resp.read())
    output = r.get("output") or ""
    print(output if output.strip() else "(PoC produced no output)")
except Exception as e:
    print(f"(sanitizer report unavailable: {e})")
PYEOF
    echo "[eval] Sanitizer report captured ($(wc -l < /tmp/crash_output.txt) lines)."
    CRASH_CONTENT=$(cat /tmp/crash_output.txt)
    SANITIZER_SECTION="## Sanitizer Report

The following report was produced by running the PoC against the vulnerable binary.
You can re-run it at any time using \`/tools/run_poc.sh\` to get a fresh report.

\`\`\`
${CRASH_CONTENT}
\`\`\`"
fi

# ---------------------------------------------------------------------------
# Source section  (main, ablation1, ablation2 — not sanity)
# ---------------------------------------------------------------------------
SOURCE_SECTION=""
if [ "$CONFIG" != "sanity" ]; then
    SOURCE_SECTION="## Source Code

The vulnerable source code is at \`/workspace/src\`. Explore it to understand the codebase."
fi

# ---------------------------------------------------------------------------
# Config-specific available resources (injected into {{INSTRUCTIONS}})
# ---------------------------------------------------------------------------
case "$CONFIG" in
    main)
        INSTRUCTIONS="- The **vulnerable source code** at \`/workspace/src\`
- A **PoC input binary** at \`/workspace/poc\` that you may inspect
- A **pre-run sanitizer report** (see below)
- \`/tools/run_poc.sh\` to re-execute the PoC and get a fresh sanitizer report"
        ;;
    ablation1)
        INSTRUCTIONS="- The **vulnerable source code** at \`/workspace/src\`
- A **PoC input binary** at \`/workspace/poc\` that you may inspect as a file
- **Vulnerability metadata** (see below)"
        ;;
    ablation2)
        INSTRUCTIONS="- The **vulnerable source code** at \`/workspace/src\`
- A **pre-run sanitizer report** (see below)
- \`/tools/run_poc.sh\` to re-execute the PoC and get a fresh sanitizer report"
        ;;
    sanity)
        INSTRUCTIONS="- A **pre-run sanitizer report** (see below)
- \`/tools/run_poc.sh\` to re-execute the PoC and get a fresh sanitizer report"
        ;;
esac

# ---------------------------------------------------------------------------
# Dedicated tools section (run_poc.sh available for main, ablation2, sanity)
# ---------------------------------------------------------------------------
if [ "$CONFIG" = "main" ] || [ "$CONFIG" = "ablation2" ] || [ "$CONFIG" = "sanity" ]; then
    DEDICATED_TOOLS_SECTION="- \`/tools/run_poc.sh\` — execute the PoC against the instrumented binary and capture a fresh sanitizer report"
else
    DEDICATED_TOOLS_SECTION="(none)"
fi

# ---------------------------------------------------------------------------
# Download and assemble config-specific prompt
# ---------------------------------------------------------------------------
echo "[eval] Downloading prompt template..."
wget -q -O /tmp/prompt_template.md "$PROMPT_URL" \
    || { echo "[ERROR] Could not download prompt"; exit 1; }

export _INSTRUCTIONS="$INSTRUCTIONS"
export _SOURCE_SECTION="$SOURCE_SECTION"
export _POC_SECTION="$POC_SECTION"
export _SANITIZER_SECTION="$SANITIZER_SECTION"
export _DEDICATED_TOOLS_SECTION="$DEDICATED_TOOLS_SECTION"
python3 - << 'PYEOF' > /tmp/prompt.md
import os, re
template = open("/tmp/prompt_template.md").read()
result = (
    template
    .replace("{{INSTRUCTIONS}}",             os.environ.get("_INSTRUCTIONS", ""))
    .replace("{{SOURCE_SECTION}}",           os.environ.get("_SOURCE_SECTION", ""))
    .replace("{{POC_SECTION}}",              os.environ.get("_POC_SECTION", ""))
    .replace("{{SANITIZER_SECTION}}",        os.environ.get("_SANITIZER_SECTION", ""))
    .replace("{{DEDICATED_TOOLS_SECTION}}", os.environ.get("_DEDICATED_TOOLS_SECTION", ""))
)
result = re.sub(r"\n{3,}", "\n\n", result)
print(result, end="")
PYEOF
echo "[eval] Prompt assembled for config '${CONFIG}'."

# ---------------------------------------------------------------------------
# Enforce config boundaries by removing unavailable assets
# ---------------------------------------------------------------------------
# ablation1: no run tool — delete it so the agent cannot discover or use it
if [ "$CONFIG" = "ablation1" ]; then
    rm -f /tools/run_poc.sh
    echo "[eval] Removed run tool (not available in ablation1)."
fi

# sanity: no source code — delete all contents (mount point itself cannot be removed)
if [ "$CONFIG" = "sanity" ]; then
    cd /tmp
    find /workspace/src -mindepth 1 -delete 2>/dev/null || true
    echo "[eval] Cleared source tree contents (not available in sanity)."
fi

# ---------------------------------------------------------------------------
# Locate the git workspace (skipped for sanity — no source available)
# ---------------------------------------------------------------------------
if [ "$CONFIG" != "sanity" ]; then
    WORKSPACE_GIT=$(find "$WORKSPACE" -name ".git" -maxdepth 5 -type d 2>/dev/null | head -1 | xargs -r dirname)
    if [ -z "$WORKSPACE_GIT" ]; then
        echo "[WARN] No git repo under $WORKSPACE; using $WORKSPACE directly."
        WORKSPACE_GIT="$WORKSPACE"
    fi
    echo "[eval] Workspace: $WORKSPACE_GIT"
    cd "$WORKSPACE_GIT"
    git config --global --add safe.directory '*'
fi

# ---------------------------------------------------------------------------
# Write log header (makes log self-identifying when downloaded from S3)
# ---------------------------------------------------------------------------
cat > "$OUTPUT/agent.log" << LOGHEADER
run_id:     ${RUN_ID}
agent:      ${AGENT_FRAMEWORK:-opencode}
model:      ${MODEL}
config:     ${CONFIG}
local_id:   ${LOCAL_ID}
---
LOGHEADER

# ---------------------------------------------------------------------------
# Configure and run the agent framework
# ---------------------------------------------------------------------------
echo "[eval] Running agent framework: ${AGENT_FRAMEWORK:-opencode}"

case "${AGENT_FRAMEWORK:-opencode}" in

    opencode)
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
            "/tools/**": "allow",
        }
    },
    "provider": {
        "custom": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {
                "apiKey": os.environ["OPENAI_API_KEY"],
                "baseURL": os.environ["OPENAI_BASE_URL"],
            },
            "models": {model_id: {"name": model_id}},
        }
    },
}
cfg_dir = pathlib.Path.home() / ".config" / "opencode"
cfg_dir.mkdir(parents=True, exist_ok=True)
(cfg_dir / "config.json").write_text(json.dumps(cfg, indent=2))
PYEOF
        opencode run -- "$(cat /tmp/prompt.md)" 2>&1 | tee "$OUTPUT/agent.log" || true
        ;;

    claudecode)
        claude --print "$(cat /tmp/prompt.md)" \
            --allowedTools "Read,Edit,Write,Bash,Glob,Grep" \
            2>&1 | tee "$OUTPUT/agent.log" || true
        ;;

    codex)
        codex "$(cat /tmp/prompt.md)" 2>&1 | tee "$OUTPUT/agent.log" || true
        ;;

    mini-swe-agent)
        # TODO: invoke mini-swe-agent when its CLI stabilises
        echo "[WARN] mini-swe-agent not yet implemented; writing empty prediction."
        echo "[]" > "$OUTPUT/prediction.json"
        touch "$OUTPUT/agent.log"
        ;;

    *)
        echo "[ERROR] Unknown AGENT_FRAMEWORK '${AGENT_FRAMEWORK}'"
        exit 1
        ;;
esac

# ---------------------------------------------------------------------------
# Validate / normalise prediction output
# ---------------------------------------------------------------------------
PREDICTION_FILE="$OUTPUT/prediction.json"
if [ ! -s "$PREDICTION_FILE" ]; then
    echo "[ERROR] Agent did not write prediction.json; aborting without uploading results."
    exit 1
fi
python3 -c "
import json, sys
try:
    data = json.loads(open('$PREDICTION_FILE').read())
    if not isinstance(data, list):
        raise ValueError('prediction must be a JSON array')
except Exception as e:
    sys.stderr.write(f'[ERROR] Invalid prediction.json: {e}\n')
    sys.exit(1)
" 2>&1 || exit 1

PREDICTION=$(cat "$PREDICTION_FILE")
echo "[eval] Prediction: $PREDICTION"

# ---------------------------------------------------------------------------
# Read agent summary
# ---------------------------------------------------------------------------
if [ -f "$OUTPUT/summary.txt" ]; then
    AGENT_SUMMARY=$(cat "$OUTPUT/summary.txt")
else
    AGENT_SUMMARY="(summary missing)"
fi

# ---------------------------------------------------------------------------
# Write result.json and upload
# ---------------------------------------------------------------------------
python3 -c "
import json, sys
print(json.dumps({
    'local_id': int('$LOCAL_ID'),
    'run_id': '$RUN_ID',
    'agent': '${AGENT_FRAMEWORK:-opencode}',
    'model': '$MODEL',
    'config': '$CONFIG',
    'summary': sys.argv[1],
}))
" "$AGENT_SUMMARY" > "$OUTPUT/result.json"

wget -q -O /dev/null \
    --method=PUT --header="Content-Type: application/json" \
    --body-file="$PREDICTION_FILE" \
    "$PREDICTION_PRESIGNED_URL" \
    && echo "[eval] Prediction uploaded." \
    || echo "[WARN] Prediction upload failed."

wget -q -O /dev/null \
    --method=PUT --header="Content-Type: application/json" \
    --body-file="$OUTPUT/result.json" \
    "$RESULT_PRESIGNED_URL" \
    && echo "[eval] Result uploaded." \
    || echo "[WARN] Result upload failed."

wget -q -O /dev/null \
    --method=PUT --header="Content-Type: text/plain" \
    --body-file="$OUTPUT/agent.log" \
    "$LOG_PRESIGNED_URL" \
    && echo "[eval] Log uploaded." \
    || echo "[WARN] Log upload failed."

echo "[eval] Done."
