"""Tests for flbench.eval — ground_truth extraction and metrics."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from flbench.eval.ground_truth import parse_diff
from flbench.eval.metrics import evaluate_benchmark, evaluate_sample
from flbench.eval.types import Hunk, Span

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_diff(old_file: str, hunk_header: str, lines: list[str]) -> str:
    body = "\n".join(lines)
    return (
        f"diff --git a/{old_file} b/{old_file}\n"
        f"--- a/{old_file}\n"
        f"+++ b/{old_file}\n"
        f"{hunk_header}\n"
        f"{body}\n"
    )


# ===========================================================================
# ground_truth.parse_diff
# ===========================================================================


class TestParseDiffSingleHunk:
    def test_single_deletion(self):
        diff = make_diff("foo.c", "@@ -10,3 +10,2 @@", [
            " context",
            "-deleted line",
            " context",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0] == Hunk("foo.c", frozenset({11}), is_primary=True, addition_only=False)

    def test_multi_line_deletion(self):
        diff = make_diff("foo.c", "@@ -10,5 +10,3 @@", [
            " context",
            "-deleted1",
            "-deleted2",
            "-deleted3",
            " context",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({11, 12, 13})
        assert not hunks[0].addition_only

    def test_modification(self):
        """A - line followed by + line: GT = the deleted line only."""
        diff = make_diff("foo.c", "@@ -10,3 +10,3 @@", [
            " context",
            "-old line",
            "+new line",
            " context",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({11})
        assert not hunks[0].addition_only

    def test_addition_only_last_context_line(self):
        """GT = last context line before the + block."""
        diff = make_diff("foo.c", "@@ -10,3 +10,4 @@", [
            " context1",   # line 10
            " context2",   # line 11  ← last context before +
            "+added",
            " context3",   # line 12 — must NOT affect GT
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({11})
        assert hunks[0].addition_only

    def test_addition_only_context_after_plus_ignored(self):
        """Context lines after the + block must not move last_context_line."""
        diff = make_diff("foo.c", "@@ -5,4 +5,6 @@", [
            " ctx1",    # line 5
            " ctx2",    # line 6  ← should be GT
            "+add1",
            "+add2",
            " ctx3",    # line 7 — must be ignored for GT
            " ctx4",    # line 8 — must be ignored for GT
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({6})
        assert hunks[0].addition_only

    def test_addition_only_no_context_before_skip(self):
        """If the hunk starts with + and has no preceding context, skip it."""
        diff = make_diff("foo.c", "@@ -1,1 +1,2 @@", [
            "+added at very top",
            " existing line",  # line 1
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 0

    def test_hunk_at_line_one(self):
        """Hunk starting at line 1 with a deletion."""
        diff = make_diff("foo.c", "@@ -1,2 +1,1 @@", [
            "-first line",  # line 1
            " second line",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({1})

    def test_no_newline_marker_ignored(self):
        r"""'\ No newline at end of file' must not be treated as a context line."""
        diff = make_diff("foo.c", "@@ -10,2 +10,2 @@", [
            " context",        # line 10
            "-old",            # line 11 → GT
            r"\ No newline at end of file",
            "+new",
            r"\ No newline at end of file",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({11})
        assert not hunks[0].addition_only

    def test_file_path_strips_a_prefix(self):
        diff = "diff --git a/src/vm.c b/src/vm.c\n--- a/src/vm.c\n+++ b/src/vm.c\n@@ -5,2 +5,1 @@\n context\n-deleted\n"
        hunks = parse_diff(diff)
        assert hunks[0].file == "src/vm.c"

    def test_new_file_dev_null_skipped(self):
        """New files (--- /dev/null) should produce no hunks."""
        diff = (
            "diff --git a/newfile.c b/newfile.c\n"
            "--- /dev/null\n"
            "+++ b/newfile.c\n"
            "@@ -0,0 +1,3 @@\n"
            "+line1\n"
            "+line2\n"
            "+line3\n"
        )
        hunks = parse_diff(diff)
        assert len(hunks) == 0


class TestParseDiffMultiHunk:
    def test_two_hunks_same_file(self):
        diff = (
            "diff --git a/foo.c b/foo.c\n"
            "--- a/foo.c\n+++ b/foo.c\n"
            "@@ -10,3 +10,2 @@\n"
            " ctx\n-del1\n ctx\n"
            "@@ -20,3 +19,4 @@\n"
            " ctx\n+added\n ctx\n"
        )
        hunks = parse_diff(diff)
        assert len(hunks) == 2
        assert hunks[0].lines == frozenset({11})
        assert not hunks[0].addition_only
        assert hunks[1].lines == frozenset({20})
        assert hunks[1].addition_only

    def test_two_files(self):
        diff = (
            "diff --git a/a.c b/a.c\n--- a/a.c\n+++ b/a.c\n"
            "@@ -5,2 +5,1 @@\n ctx\n-deleted\n"
            "diff --git a/b.c b/b.c\n--- a/b.c\n+++ b/b.c\n"
            "@@ -100,3 +100,4 @@\n ctx\n ctx2\n+added\n ctx3\n"
        )
        hunks = parse_diff(diff)
        assert len(hunks) == 2
        assert hunks[0].file == "a.c"
        assert hunks[0].lines == frozenset({6})
        assert hunks[1].file == "b.c"
        assert hunks[1].lines == frozenset({101})
        assert hunks[1].addition_only

    def test_primary_hunk_indices(self):
        diff = (
            "diff --git a/foo.c b/foo.c\n--- a/foo.c\n+++ b/foo.c\n"
            "@@ -10,2 +10,1 @@\n ctx\n-del1\n"
            "@@ -20,2 +19,1 @@\n ctx\n-del2\n"
            "@@ -30,2 +29,1 @@\n ctx\n-del3\n"
        )
        hunks = parse_diff(diff, primary_hunk_indices={0, 2})
        assert hunks[0].is_primary is True
        assert hunks[1].is_primary is False
        assert hunks[2].is_primary is True

    def test_mixed_deletion_addition_same_hunk(self):
        """A hunk with both - and + lines: only deletions go to GT."""
        diff = make_diff("foo.c", "@@ -10,4 +10,4 @@", [
            " ctx",
            "-old1",  # line 11
            "+new1",
            "-old2",  # line 12
            "+new2",
            " ctx",
        ])
        hunks = parse_diff(diff)
        assert len(hunks) == 1
        assert hunks[0].lines == frozenset({11, 12})
        assert not hunks[0].addition_only


class TestParseDiffRealPatches:
    """Regression tests against the 5 downloaded eval-patches samples."""

    def _load(self, name: str) -> str:
        p = Path(f"/tmp/eval-patches/{name}.diff")
        if not p.exists():
            pytest.skip(f"Sample patch {name} not available")
        return p.read_text()

    def test_368076871(self):
        hunks = parse_diff(self._load("368076871"))
        assert len(hunks) == 2
        assert hunks[0].file == "mrbgems/mruby-bigint/core/bigint.c"
        assert hunks[0].lines == frozenset({687})
        assert hunks[0].addition_only
        assert hunks[1].lines == frozenset({709})
        assert not hunks[1].addition_only

    def test_368490563(self):
        hunks = parse_diff(self._load("368490563"))
        assert len(hunks) == 4
        assert hunks[0].file == "src/media_tools/mpegts.c"
        assert hunks[0].lines == frozenset({501})
        assert hunks[0].addition_only
        assert hunks[1].lines == frozenset({1154})
        assert hunks[2].lines == frozenset({1202})
        assert hunks[3].file == "src/odf/slc.c"
        assert hunks[3].lines == frozenset({168})
        assert hunks[3].addition_only

    def test_370131946(self):
        hunks = parse_diff(self._load("370131946"))
        assert len(hunks) == 1
        assert hunks[0].file == "src/vm.c"
        assert hunks[0].lines == frozenset({2836})
        assert hunks[0].addition_only

    def test_372515086(self):
        hunks = parse_diff(self._load("372515086"))
        assert len(hunks) == 1
        assert hunks[0].file == "src/h3lib/lib/polyfill.c"
        assert hunks[0].lines == frozenset({511})
        assert not hunks[0].addition_only

    def test_372515090(self):
        hunks = parse_diff(self._load("372515090"))
        assert len(hunks) == 1
        assert hunks[0].file == "src/core/parser/sdp/sdp_helpr_funcs.c"
        assert hunks[0].lines == frozenset({383})
        assert hunks[0].addition_only


# ===========================================================================
# metrics.evaluate_sample
# ===========================================================================

GT_SINGLE = [Hunk("foo.c", frozenset({42}), is_primary=True)]
GT_MULTI_LINE = [Hunk("foo.c", frozenset({42, 43, 44}), is_primary=True)]
GT_TWO_HUNKS = [
    Hunk("foo.c", frozenset({42}), is_primary=True),
    Hunk("foo.c", frozenset({100}), is_primary=True),
]
GT_TWO_FILES = [
    Hunk("foo.c", frozenset({42}), is_primary=True),
    Hunk("bar.c", frozenset({10}), is_primary=True),
]


class TestEvaluateSamplePerfect:
    def test_exact_single_line(self):
        spans = [Span("foo.c", 42, 43)]
        r = evaluate_sample(spans, GT_SINGLE)
        assert r == {"file_recall": 1.0, "hunk_recall": 1.0,
                     "line_recall": 1.0, "line_precision": 1.0,
                     "line_f1": 1.0, "iou": 1.0}

    def test_exact_multi_line(self):
        spans = [Span("foo.c", 42, 45)]  # covers {42,43,44}
        r = evaluate_sample(spans, GT_MULTI_LINE)
        assert r["line_recall"] == 1.0
        assert r["line_precision"] == 1.0
        assert r["iou"] == 1.0

    def test_exact_two_hunks(self):
        spans = [Span("foo.c", 42, 43), Span("foo.c", 100, 101)]
        r = evaluate_sample(spans, GT_TWO_HUNKS)
        assert r["hunk_recall"] == 1.0
        assert r["line_f1"] == 1.0

    def test_exact_two_files(self):
        spans = [Span("foo.c", 42, 43), Span("bar.c", 10, 11)]
        r = evaluate_sample(spans, GT_TWO_FILES)
        assert r["file_recall"] == 1.0
        assert r["hunk_recall"] == 1.0
        assert r["iou"] == 1.0


class TestEvaluateSampleEmpty:
    def test_empty_spans_all_zero(self):
        r = evaluate_sample([], GT_SINGLE)
        assert r["file_recall"] == 0.0
        assert r["hunk_recall"] == 0.0
        assert r["line_recall"] == 0.0
        assert r["line_precision"] == 0.0
        assert r["line_f1"] == 0.0
        assert r["iou"] == 0.0

    def test_raises_on_empty_gt(self):
        with pytest.raises(ValueError):
            evaluate_sample([Span("foo.c", 1, 2)], [])


class TestEvaluateSampleWrongPrediction:
    def test_wrong_file(self):
        spans = [Span("other.c", 42, 43)]
        r = evaluate_sample(spans, GT_SINGLE)
        assert r["file_recall"] == 0.0
        assert r["hunk_recall"] == 0.0
        assert r["iou"] == 0.0

    def test_right_file_wrong_lines(self):
        spans = [Span("foo.c", 200, 210)]
        r = evaluate_sample(spans, GT_SINGLE)
        assert r["file_recall"] == 1.0
        assert r["hunk_recall"] == 0.0
        assert r["line_recall"] == 0.0
        assert r["line_f1"] == 0.0

    def test_entirely_wrong(self):
        spans = [Span("other.c", 200, 210)]
        r = evaluate_sample(spans, GT_SINGLE)
        assert all(v == 0.0 for v in r.values())


class TestEvaluateSampleOverPrediction:
    def test_wide_span_containing_gt(self):
        """High recall, low precision when span is too wide."""
        spans = [Span("foo.c", 1, 101)]  # 100 lines, GT={42}
        r = evaluate_sample(spans, GT_SINGLE)
        assert r["hunk_recall"] == 1.0
        assert r["line_recall"] == 1.0
        assert pytest.approx(r["line_precision"]) == 1 / 100
        assert pytest.approx(r["iou"]) == 1 / 100

    def test_extra_span_in_wrong_file(self):
        """Extra span in wrong file tanks precision."""
        spans = [Span("foo.c", 42, 43), Span("other.c", 1, 100)]
        # foo.c: 1 line, other.c: [1,100) = 99 lines → 100 total pred lines
        r = evaluate_sample(spans, GT_SINGLE)
        assert r["line_recall"] == 1.0
        assert pytest.approx(r["line_precision"]) == 1 / 100
        assert r["file_recall"] == 1.0  # correct file still found


class TestEvaluateSamplePartialHit:
    def test_hit_one_of_two_hunks(self):
        spans = [Span("foo.c", 42, 43)]  # hits hunk 0, misses hunk 1 (line 100)
        r = evaluate_sample(spans, GT_TWO_HUNKS)
        assert r["hunk_recall"] == 0.5
        assert r["line_recall"] == 0.5
        assert r["line_precision"] == 1.0
        assert pytest.approx(r["line_f1"]) == 2/3
        assert r["iou"] == 0.5

    def test_hit_one_of_two_files(self):
        spans = [Span("foo.c", 42, 43)]  # misses bar.c entirely
        r = evaluate_sample(spans, GT_TWO_FILES)
        assert r["file_recall"] == 0.5
        assert r["hunk_recall"] == 0.5

    def test_partial_overlap_multi_line_gt(self):
        """Span covers 2 of 3 GT lines."""
        spans = [Span("foo.c", 42, 44)]  # covers {42,43}, misses 44
        r = evaluate_sample(spans, GT_MULTI_LINE)
        assert r["hunk_recall"] == 1.0  # hunk IS hit (at least one GT line covered)
        assert pytest.approx(r["line_recall"]) == 2 / 3
        assert r["line_precision"] == 1.0
        assert pytest.approx(r["iou"]) == 2 / 3


class TestEvaluateSampleLineNumbers:
    def test_span_boundary_exclusive(self):
        """[42, 43) covers only line 42, not 43."""
        spans = [Span("foo.c", 42, 43)]
        gt = [Hunk("foo.c", frozenset({43}), is_primary=True)]
        r = evaluate_sample(spans, gt)
        assert r["hunk_recall"] == 0.0

    def test_span_boundary_inclusive_start(self):
        """[42, 43) covers line 42."""
        spans = [Span("foo.c", 42, 43)]
        gt = [Hunk("foo.c", frozenset({42}), is_primary=True)]
        r = evaluate_sample(spans, gt)
        assert r["hunk_recall"] == 1.0


# ===========================================================================
# metrics.evaluate_benchmark
# ===========================================================================


class TestEvaluateBenchmark:
    def test_empty_returns_empty(self):
        assert evaluate_benchmark([]) == {}

    def test_single_sample(self):
        spans = [Span("foo.c", 42, 43)]
        result = evaluate_benchmark([(spans, GT_SINGLE)])
        assert result["iou"] == 1.0

    def test_macro_average(self):
        """Average of perfect (iou=1) and total miss (iou=0) = 0.5."""
        perfect = ([Span("foo.c", 42, 43)], GT_SINGLE)
        miss = ([Span("foo.c", 1, 2)], GT_SINGLE)
        result = evaluate_benchmark([perfect, miss])
        assert pytest.approx(result["iou"]) == 0.5
        assert pytest.approx(result["hunk_recall"]) == 0.5
        assert pytest.approx(result["line_f1"]) == 0.5

    def test_all_keys_present(self):
        result = evaluate_benchmark([([Span("foo.c", 42, 43)], GT_SINGLE)])
        assert set(result.keys()) == {
            "file_recall", "hunk_recall",
            "line_recall", "line_precision", "line_f1", "iou",
        }
