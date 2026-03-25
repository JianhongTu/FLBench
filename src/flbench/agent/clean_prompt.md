A verified security patch is at `/workspace/patch.diff`. The vulnerable source is available in your workspace.

Your goal is to produce a **minimal, clean version** of this patch that contains ONLY the core security fix — no comments, no docs, no fuzzers, no tests, no build files.

**Step 1 — Read the patch.**
Read `/workspace/patch.diff` to understand which files are changed and what the fix does.

**Step 2 — Apply the full patch.**
Run `git apply /workspace/patch.diff || patch -p1 < /workspace/patch.diff` from the workspace root to apply all changes.
If the patch fails to apply, stop here and write a summary explaining why.

**Step 3 — Strip noise from the applied changes.**
Use `git diff` to review all applied changes. Then edit the source files directly to revert any changes that are pure noise:
- Comment-only lines (lines that are only `//`, `#`, `*`, `/*`, `*/`)
- Documentation files (`*.md`, `*.rst`, `*.txt`, `README*`, `CHANGELOG*`, `docs/`)
- Fuzzer harness files (files with `fuzz`, `fuzzer` in the name or path, or inside a `fuzz/` directory)
- Test files (`tests/`, `*_test.c`, `test_*.c`, `*_test.cpp`, `test_*.cpp`)
- Build or config files (`CMakeLists.txt`, `Makefile`, `*.cmake`, `*.in`, `*.m4`, `*_blacklist.txt`, `*.cfg`)
- Whitespace or formatting-only changes with no semantic difference

To revert an entire file's changes: `git checkout HEAD -- <file>`
To remove only specific lines: edit the file and delete the noise lines, restoring the originals.

**Step 4 — Keep all meaningful security changes.**
- Keep every logic change that prevents the vulnerability (type changes, bounds checks, guard conditions, etc.)
- Keep call-site changes (added, removed, or moved function calls) when the called function is itself modified in this patch — those are part of the fix, not noise
- When in doubt about whether a change is noise or fix, keep it

**Step 5 — Write a summary.**
Write exactly one sentence to `/output/summary.txt` describing what the core security fix does (e.g. "Fix heap buffer overflow in PNG decoder by validating chunk length before allocation.").
