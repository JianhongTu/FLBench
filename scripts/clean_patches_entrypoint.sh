#!/bin/bash
# Docker entrypoint for the patch-cleaning agent.
# Downloads a verified patch from S3, runs opencode to strip non-essential
# changes (comments, docs, fuzzers), and writes a minimal patch to /output/clean.diff.
set -eu

PATCH=/workspace/patch.diff
OUTPUT=/output/clean.diff

mkdir -p /workspace /output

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

# Download the patch.
echo "[clean] Downloading patch for $LOCAL_ID..."
curl -fsSL -o "$PATCH" "$PATCH_URL" \
    || { echo "[ERROR] Could not download patch"; exit 1; }
echo "[clean] Patch downloaded ($(wc -l < "$PATCH") lines)."

# Extract a stable patch key: git commit hash if present, otherwise sha256 of
# the original patch file. Computed before the LLM runs so it is always stable.
PATCH_KEY=$(grep -oP "^From \K[0-9a-f]{40}" "$PATCH" | head -1 || true)
if [ -z "$PATCH_KEY" ]; then
    PATCH_KEY=$(sha256sum "$PATCH" | cut -c1-64)
fi
echo "[clean] Patch key: $PATCH_KEY"

# Run the agent.
cd /workspace
opencode run "$(cat << 'PROMPT'
You are given a patch file at /workspace/patch.diff. Produce a clean, minimal version that captures only the core security fix, and a JSON summary of the fix.

Steps:
1. Read /workspace/patch.diff carefully.
2. Identify which changes are the actual security fix (logic changes in core source files).
3. Strip all of the following from the patch:
   - Changes to comment-only lines (lines starting with //, #, *, /*, */)
   - Changes to documentation files (*.md, *.rst, *.txt, docs/, README*)
   - Changes to fuzzer harness files (any file with "fuzzer", "fuzz_", "_fuzz" in its name or path, or inside a fuzz/ directory)
   - Changes to test files (*_test.*, test_*.*, tests/)
   - Changes to build or configuration files (CMakeLists.txt, Makefile, *.cmake, *.in, configure*, *.m4)
   - Hunks that only change whitespace or formatting with no logic difference
4. Write the filtered result as a valid unified diff to /output/clean.diff.
   - Keep all file headers (--- / +++ lines) for files that still have hunks.
   - If a file has no remaining hunks after filtering, omit it entirely.
   - If nothing remains after filtering, copy the original patch unchanged.
5. Write /output/summary.json with exactly two fields:
   - "summary": a single sentence describing what the patch fixes (e.g. "Fix buffer overflow in HTTP header parser by bounds-checking the length field.")
   - "issues": a comma-separated list of the specific code problems resolved (e.g. "buffer overflow, missing bounds check, use-after-free")

Example summary.json:
{
  "summary": "Fix heap buffer overflow in PNG decoder by validating chunk length before allocation.",
  "issues": "heap buffer overflow, missing length validation, out-of-bounds write"
}
PROMPT
)" || true

# Fall back to original patch if the agent wrote nothing.
if [ ! -s "$OUTPUT" ]; then
    echo "[clean] Agent produced no output; using original patch."
    cp "$PATCH" "$OUTPUT"
fi

# Inject patch_key into summary.json (create minimal JSON if agent omitted it).
SUMMARY=/output/summary.json
if [ -s "$SUMMARY" ]; then
    python3 -c "
import json, sys
data = json.load(open('$SUMMARY'))
data['patch_key'] = sys.argv[1]
open('$SUMMARY', 'w').write(json.dumps(data, indent=2))
" "$PATCH_KEY"
else
    python3 -c "
import json, sys
open('$SUMMARY', 'w').write(json.dumps({'summary': '', 'issues': '', 'patch_key': sys.argv[1]}, indent=2))
" "$PATCH_KEY"
fi

echo "[clean] Done ($(wc -l < "$OUTPUT") lines in clean patch)."
