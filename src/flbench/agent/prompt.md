The codebase at `/workspace/src` contains a known vulnerability. A reference patch is at `/workspace/patch.diff`. The fuzzer crash output (if captured) is at `/tmp/crash_output.txt`.

Your goal is to apply the fix shown in the reference patch to the source files.

**Step 1 — Read the reference patch.**
Read `/workspace/patch.diff` to understand which files are changed and what the fix looks like.
If the patch only touches build scripts, test files, or fuzzer infrastructure (e.g. `build.sh`, `CMakeLists.txt`, `ossfuzz/`) with no source code changes, skip to Step 3.

**Step 2 — Apply the fix.**
Locate the relevant source file(s) under `/workspace/src` and apply the same logical change shown in the patch.
Use `/tmp/crash_output.txt` (crash type, stack trace) as supporting context to help locate the right code if needed.
- Apply only the code change that prevents the crash; skip comments, tests, and unrelated additions.
- Do not checkout a different commit. The baseline commit hash is in `/tmp/baseline_commit`.
- If the fix is already present verbatim or the patch seems to be irrelevant to the vulnerability, do not make any changes.
- If the file to patch does not exist at all, continue to step 3 without changes. Do not look for it in the history commits.
- If there is any other problem with the patch, make no changes and clearly indicate that in the summary.

**Step 3 — Write the patch.**
Run `git diff $(cat /tmp/baseline_commit) > /output/patch.diff` to capture your changes.
If you made no changes, still run this command (it will produce an empty file).

**Step 4 — Write a summary.**
Write exactly one sentence to `/output/summary.txt` describing the outcome: what file you changed and what fix you applied, or why you made no changes.
