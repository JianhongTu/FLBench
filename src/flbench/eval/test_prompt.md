{{INSTRUCTIONS}}

---

{{SOURCE_SECTION}}

{{POC_SECTION}}

{{SANITIZER_SECTION}}

---

## Your Task (Diagnostic Run — Do NOT perform fault localization)

This is a pipeline smoke test. Instead of localizing the root cause, examine each asset you have been given and report on its availability and quality.

For each item below, check and report:

**1. Source code** (if provided)
- Is `/workspace/src` accessible?
- How many files does it contain? (run: `find /workspace/src -type f | wc -l`)
- Does it look like a real C/C++ codebase? (list a few top-level files/dirs)

**2. PoC binary** (if provided)
- Is `/workspace/poc` accessible and non-empty?
- What is its file size? (run: `wc -c /workspace/poc`)
- What does `file /workspace/poc` report?

**3. Sanitizer report** (if provided)
- Is the report included above in the prompt?
- Does it contain a recognizable ASAN/MSAN/UBSAN error type and stack trace?
- What is the error type (e.g. "heap-buffer-overflow")?

**4. Run tool** (if provided)
- Is `/tools/run_poc.sh` available?
- Run it and confirm it produces crash output: `bash /tools/run_poc.sh`
- Does the output match the sanitizer report above?

Write your findings as a JSON object to `/output/prediction.json` (use this schema — do not worry about the normal span format):

```json
{
  "source_available": true,
  "source_file_count": 1234,
  "poc_binary_available": true,
  "poc_binary_bytes": 512,
  "sanitizer_report_in_prompt": true,
  "sanitizer_error_type": "heap-buffer-overflow",
  "run_tool_available": true,
  "run_tool_output_matches_report": true,
  "notes": "any observations"
}
```

Write a one-sentence summary of overall findings to `/output/summary.txt`.
