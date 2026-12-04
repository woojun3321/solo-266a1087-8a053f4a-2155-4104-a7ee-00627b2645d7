"""Self-tests for the file-pollution checkpoint tracing feature.

Covers:

* the runner-side ``FileTracer`` budget accounting and JSONL transport;
* the subprocess runner emitting the required checkpoint points with correct
  SHA-256 digests and immutable body snapshots;
* engine import/persistence into SQLite, including crash/timeout
  preservation and unfinished-case detection;
* watch-path validation and the timeline attribution model.

These tests build their own temporary unittest trees and point the app config
at them, so they do not depend on the shipped sample tree.  The Flask/HTTP
layer for tracing is covered in ``selftests/test_web.py``.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine, tracing  # noqa: E402

RUNNER = REPO_ROOT / "app" / "runner.py"

W1 = "trace_pkg.test_writers.TestWriters.test_w1_creates"
W2 = "trace_pkg.test_writers.TestWriters.test_w2_changes"
W3 = "trace_pkg.test_writers.TestWriters.test_w3_deletes"
TARGET = "trace_pkg.test_target.TestTarget.test_t_reads_fresh"
CRASH = "trace_pkg.test_crash.TestCrash.test_crashes_after_write"
SLOW = "trace_pkg.test_slow.TestSlow.test_loops_after_write"

# Generated test sources.  Raw strings keep the embedded ``\n`` escapes as
# literal backslash-n in the files written to the temporary trees.
FILE_HELPER = r'''
from pathlib import Path

CACHE = Path("cache") / "state.txt"


def read():
    return CACHE.read_text(encoding="utf-8") if CACHE.is_file() else None


def write(text):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(text, encoding="utf-8")


def delete():
    try:
        CACHE.unlink()
    except FileNotFoundError:
        pass
'''

WRITERS_SRC = r'''
import unittest
from . import filehelper as fh


class TestWriters(unittest.TestCase):
    def test_w1_creates(self):
        self.assertIsNone(fh.read())
        fh.write("body-one\n")

    def test_w2_changes(self):
        fh.write("body-two-stale\n")

    def test_w3_deletes(self):
        fh.write("about-to-delete\n")
        fh.delete()
'''

TARGET_SRC = r'''
import unittest
from . import filehelper as fh


class TestTarget(unittest.TestCase):
    def test_t_reads_fresh(self):
        self.assertEqual(fh.read(), "fresh\n")
'''

CRASH_SRC = r'''
import os
import unittest
from . import filehelper as fh


class TestCrash(unittest.TestCase):
    def test_crashes_after_write(self):
        fh.write("before-crash\n")
        os.kill(os.getpid(), 9)
'''

SLOW_SRC = r'''
import time
import unittest
from . import filehelper as fh


class TestSlow(unittest.TestCase):
    def test_loops_after_write(self):
        fh.write("before-timeout\n")
        while True:
            time.sleep(5)
'''

TRACE_TREE = {
    "trace_pkg/__init__.py": "",
    "trace_pkg/filehelper.py": FILE_HELPER,
    "trace_pkg/test_writers.py": WRITERS_SRC,
    "trace_pkg/test_target.py": TARGET_SRC,
    "trace_pkg/test_crash.py": CRASH_SRC,
    "trace_pkg/test_slow.py": SLOW_SRC,
}


def write_tree(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="ddm-trace-tree-"))
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return root


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WatchPathValidationTests(unittest.TestCase):
    def test_relative_paths_accepted(self):
        self.assertEqual(
            tracing.validate_watch_rel("cache/ci_cache.json").as_posix(),
            "cache/ci_cache.json",
        )
        self.assertEqual(tracing.validate_watch_rel("state.txt").parts, ("state.txt",))

    def test_absolute_and_traversal_rejected(self):
        for bad in ("/etc/passwd", "../escape.txt", "cache/../../etc/passwd",
                    "a/../b/../../c", ""):
            with self.assertRaises(ValueError, msg=f"accepted {bad!r}"):
                tracing.validate_watch_rel(bad)


class FileTracerUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ddm-trace-unit-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.trace_dir = self.tmp / "trace"
        self.trace_dir.mkdir()

    def test_absent_then_digest_and_snapshot(self):
        tracer = tracing.FileTracer(
            self.work, Path("cache/state.txt"), self.trace_dir, 1000
        )
        c1 = tracer.checkpoint(tracing.KIND_BEFORE_LOAD)
        self.assertFalse(c1["exists"])
        self.assertIsNone(c1["sha256"])
        self.assertFalse(c1["body_saved"])

        cache_dir = self.work / "cache"
        cache_dir.mkdir()
        (cache_dir / "state.txt").write_bytes(b"hello")
        c2 = tracer.checkpoint(tracing.KIND_CASE_END, "pkg.T.test_x")
        self.assertTrue(c2["exists"])
        self.assertEqual(c2["size"], 5)
        self.assertEqual(c2["sha256"], sha256_bytes(b"hello"))
        self.assertTrue(c2["body_saved"])
        self.assertEqual(c2["body_bytes"], 5)
        tracer.close()

        lines = (self.trace_dir / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        ev2 = json.loads(lines[1])
        self.assertEqual(ev2["kind"], tracing.KIND_CASE_END)
        body = (self.trace_dir / "bodies" / ev2["body_file"]).read_bytes()
        self.assertEqual(body, b"hello")

    def test_budget_cumulative_cap_and_digest_only_overflow(self):
        watched = self.work / "f.txt"
        watched.write_bytes(b"0123456789")  # 10 bytes

        tracer = tracing.FileTracer(self.work, Path("f.txt"), self.trace_dir, 10)
        c1 = tracer.checkpoint(tracing.KIND_CASE_END)
        self.assertTrue(c1["body_saved"])
        self.assertEqual(c1["body_bytes"], 10)
        self.assertEqual(tracer.saved_bytes, 10)

        # Grow the file beyond the remaining (zero) budget.
        watched.write_bytes(b"x" * 20)
        c2 = tracer.checkpoint(tracing.KIND_SEQUENCE_END)
        self.assertFalse(c2["body_saved"])
        self.assertEqual(c2["note"], tracing.NOTE_BUDGET_EXCEEDED)
        self.assertEqual(c2["sha256"], sha256_bytes(b"x" * 20))
        self.assertEqual(tracer.saved_bytes, 10)  # earlier snapshot untouched
        tracer.close()

        # Budget 0 => digest-only mode with an explicit marker.
        td0 = self.tmp / "trace0"
        tracer0 = tracing.FileTracer(self.work, Path("f.txt"), td0, 0)
        c3 = tracer0.checkpoint(tracing.KIND_BEFORE_LOAD)
        self.assertTrue(c3["exists"])
        self.assertFalse(c3["body_saved"])
        self.assertEqual(c3["note"], tracing.NOTE_BUDGET_ZERO)
        tracer0.close()

    def test_partial_fit_saves_when_it_exactly_fits(self):
        watched = self.work / "f.txt"
        watched.write_bytes(b"0123456789")  # 10
        td = self.tmp / "trace-fit"
        tracer = tracing.FileTracer(self.work, Path("f.txt"), td, 16)
        tracer.checkpoint(tracing.KIND_CASE_END)  # saves 10, remaining 6
        watched.write_bytes(b"abcdef")  # 6 exactly fits
        c2 = tracer.checkpoint(tracing.KIND_CASE_END)
        self.assertTrue(c2["body_saved"])
        self.assertEqual(c2["body_bytes"], 6)
        self.assertEqual(tracer.saved_bytes, 16)
        tracer.close()

    def test_annotate_timeline_attribution_and_unfinished(self):
        cps = [
            {"seq": 1, "kind": tracing.KIND_BEFORE_LOAD, "case_id": None,
             "exists": False, "size": None, "sha256": None,
             "body_saved": False, "body_bytes": 0, "note": None},
            {"seq": 2, "kind": tracing.KIND_AFTER_LOAD, "case_id": None,
             "exists": False, "size": None, "sha256": None,
             "body_saved": False, "body_bytes": 0, "note": None},
            {"seq": 3, "kind": tracing.KIND_CASE_START, "case_id": "P.T.test_a",
             "exists": False, "size": None, "sha256": None,
             "body_saved": False, "body_bytes": 0, "note": None},
            {"seq": 4, "kind": tracing.KIND_CASE_END, "case_id": "P.T.test_a",
             "exists": True, "size": 3, "sha256": "aaa",
             "body_saved": True, "body_bytes": 3, "note": None},
            {"seq": 5, "kind": tracing.KIND_CASE_START, "case_id": "P.T.test_b",
             "exists": True, "size": 3, "sha256": "aaa",
             "body_saved": False, "body_bytes": 0, "note": None},
        ]
        tl = tracing.annotate_timeline(cps, 100)
        rows = tl["rows"]
        self.assertEqual(rows[0]["change"], tracing.CHANGE_INITIAL)
        self.assertEqual(rows[1]["change"], tracing.CHANGE_ABSENT)
        self.assertIn("加载", rows[1]["attribution"])
        self.assertEqual(rows[3]["change"], tracing.CHANGE_CREATED)
        self.assertIn("P.T.test_a", rows[3]["attribution"])
        self.assertEqual(rows[4]["change"], tracing.CHANGE_UNCHANGED)
        self.assertIn("用例之间", rows[4]["attribution"])
        self.assertEqual(tl["unfinished_cases"], ["P.T.test_b"])
        self.assertEqual(tl["saved_bytes"], 3)
        self.assertEqual(tl["body_count"], 1)


class RunnerTraceSubprocessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = write_tree(TRACE_TREE)

    def _run_runner(self, ids: list[str], budget: int = 100_000,
                     timeout: int = 30):
        workdir = Path(tempfile.mkdtemp(prefix="ddm-trace-work-"))
        trace_dir = Path(tempfile.mkdtemp(prefix="ddm-trace-dir-"))
        proc = subprocess.run(
            [sys.executable, "-I", str(RUNNER),
             "--root", str(self.root), "--workdir", str(workdir),
             "--trace-dir", str(trace_dir),
             "--watch-file", "cache/state.txt",
             "--trace-body-budget", str(budget),
             "--ids", *ids],
            capture_output=True, text=True, timeout=timeout,
        )
        report = engine._extract_report(proc.stdout)
        self.assertIsNotNone(report, proc.stdout + proc.stderr)
        events = [
            json.loads(line)
            for line in (trace_dir / "checkpoints.jsonl")
            .read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return report, events, trace_dir, workdir

    def test_required_checkpoint_points_digests_and_snapshots(self):
        ids = [W1, W2, TARGET]
        report, events, trace_dir, _workdir = self._run_runner(ids)
        self.assertEqual(report["ran"], ids)

        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds[0], tracing.KIND_BEFORE_LOAD)
        self.assertIn(tracing.KIND_AFTER_LOAD, kinds)
        self.assertEqual(kinds[-1], tracing.KIND_SEQUENCE_END)
        self.assertEqual(kinds.count(tracing.KIND_CASE_START), 3)
        self.assertEqual(kinds.count(tracing.KIND_CASE_END), 3)

        # Start/end pairs appear in requested execution order.
        pairs = [(e["kind"], e["case_id"]) for e in events
                 if e["kind"] in (tracing.KIND_CASE_START, tracing.KIND_CASE_END)]
        self.assertEqual(
            pairs,
            [(tracing.KIND_CASE_START, W1), (tracing.KIND_CASE_END, W1),
             (tracing.KIND_CASE_START, W2), (tracing.KIND_CASE_END, W2),
             (tracing.KIND_CASE_START, TARGET), (tracing.KIND_CASE_END, TARGET)],
        )

        w2_end = next(e for e in events
                      if e["kind"] == tracing.KIND_CASE_END and e["case_id"] == W2)
        self.assertEqual(w2_end["sha256"], sha256_bytes(b"body-two-stale\n"))
        self.assertEqual(w2_end["size"], len(b"body-two-stale\n"))

        # The W1 snapshot must still hold the old clean body even though W2
        # overwrote the file later in the same attempt.
        w1_end = next(e for e in events
                      if e["kind"] == tracing.KIND_CASE_END and e["case_id"] == W1)
        w1_body = (trace_dir / "bodies" / w1_end["body_file"]).read_bytes()
        self.assertEqual(w1_body, b"body-one\n")

        total_saved = sum(e["body_bytes"] for e in events if e["body_saved"])
        self.assertLessEqual(total_saved, 100_000)

        # The target really failed on the stale content (reproduction input).
        target_result = report["results"][TARGET]
        self.assertEqual(target_result["outcome"], "fail")

    def test_tiny_budget_marks_unsaved_and_keeps_first_snapshot(self):
        _report, events, trace_dir, _workdir = self._run_runner([W1, W2], budget=12)
        saved_total = sum(e["body_bytes"] for e in events if e["body_saved"])
        self.assertLessEqual(saved_total, 12)

        blocked = [e for e in events if e["note"] == tracing.NOTE_BUDGET_EXCEEDED]
        self.assertTrue(blocked, "expected budget-exceeded markers")
        for event in blocked:
            self.assertFalse(event["body_saved"])
            self.assertTrue(event["sha256"])  # digest still recorded

        w1_end = next(e for e in events
                      if e["kind"] == tracing.KIND_CASE_END and e["case_id"] == W1)
        self.assertTrue(w1_end["body_saved"])
        self.assertEqual(w1_end["body_bytes"], len(b"body-one\n"))
        self.assertEqual(
            (trace_dir / "bodies" / w1_end["body_file"]).read_bytes(),
            b"body-one\n",
        )


class EngineTracePersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = write_tree(TRACE_TREE)
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-trace-engine-"))
        config.DB_PATH = cls.tmp / "trace.db"
        config.TEST_ROOT = cls.root
        database.init_db()
        cls.work_root = cls.tmp / "work"

    def _attempt(self, sequence: list[str], timeout: int = 30,
                 budget: int = 100_000):
        job_id = database.create_job(
            sequence[-1], sequence[:-1], 20, timeout,
            watch_file="cache/state.txt", trace_body_limit=budget,
        )
        # No web worker is started in this module; mark running so no external
        # queue could claim the fixture job.
        database.update_job(job_id, status="running")
        rec = engine.run_attempt(
            job_id, 1, engine.PHASE_BASELINE, sequence, timeout,
            self.work_root, None, watch_file="cache/state.txt",
            trace_body_limit=budget,
        )
        attempt_id = database.list_attempts(job_id)[0]["id"]
        return job_id, attempt_id, rec

    def test_checkpoints_persisted_and_bodies_immune_to_later_file_changes(self):
        job_id, attempt_id, rec = self._attempt([W1, W2, TARGET])
        # Target reads "body-two-stale\n" instead of "fresh\n" -> baseline
        # target failure with no expected fingerprint => reproduced.
        self.assertEqual(rec["verdict"], engine.JOB_REPRODUCED)

        cps = database.list_checkpoints(attempt_id)
        kinds = [c["kind"] for c in cps]
        self.assertEqual(kinds[0], tracing.KIND_BEFORE_LOAD)
        self.assertIn(tracing.KIND_SEQUENCE_END, kinds)
        self.assertEqual(kinds.count(tracing.KIND_CASE_START), 3)

        w1_end = next(c for c in cps
                      if c["kind"] == tracing.KIND_CASE_END and c["case_id"] == W1)
        cp = database.get_checkpoint(w1_end["id"], job_id, attempt_id)
        self.assertEqual(cp["body"], b"body-one\n")

        # After the attempt, overwrite and then delete the live workdir file:
        # the retained DB body must be unaffected.
        attempt_row = database.list_attempts(job_id)[0]
        watched = Path(attempt_row["workdir"]) / "cache" / "state.txt"
        self.assertTrue(watched.exists())
        watched.write_bytes(b"OVERWRITTEN AFTER RUN")
        self.assertEqual(
            database.get_checkpoint(w1_end["id"], job_id, attempt_id)["body"],
            b"body-one\n",
        )
        watched.unlink()
        self.assertEqual(
            database.get_checkpoint(w1_end["id"], job_id, attempt_id)["body"],
            b"body-one\n",
        )

        timeline = tracing.annotate_timeline(
            [dict(c) for c in cps], 100_000
        )
        self.assertEqual(timeline["unfinished_cases"], [])
        w2_tl = next(r for r in timeline["rows"]
                      if r["kind"] == tracing.KIND_CASE_END and r["case_id"] == W2)
        self.assertEqual(w2_tl["change"], tracing.CHANGE_CHANGED)
        self.assertIn(W2, w2_tl["attribution"])

    def test_crash_preserves_checkpoints_and_marks_unfinished_case(self):
        job_id, attempt_id, rec = self._attempt([W1, CRASH], timeout=15)
        self.assertEqual(rec["verdict"], "crashed")

        cps = database.list_checkpoints(attempt_id)
        kinds = [c["kind"] for c in cps]
        self.assertIn(tracing.KIND_BEFORE_LOAD, kinds)
        self.assertIn(tracing.KIND_CASE_START, kinds)
        self.assertFalse(
            any(c["kind"] == tracing.KIND_CASE_END and c["case_id"] == CRASH
                for c in cps)
        )
        # A killed sequence never reaches its final checkpoint.
        self.assertNotIn(tracing.KIND_SEQUENCE_END, kinds)

        timeline = tracing.annotate_timeline([dict(c) for c in cps], 100_000)
        self.assertIn(CRASH, timeline["unfinished_cases"])

        # The completed W1 case's body snapshot is fully recorded and kept.
        w1_end = next(c for c in cps
                      if c["kind"] == tracing.KIND_CASE_END and c["case_id"] == W1)
        cp = database.get_checkpoint(w1_end["id"], job_id, attempt_id)
        self.assertEqual(cp["body"], b"body-one\n")

    def test_timeout_preserves_checkpoints_and_marks_unfinished_case(self):
        job_id, attempt_id, rec = self._attempt([W1, SLOW], timeout=2)
        self.assertEqual(rec["verdict"], "timeout")

        cps = database.list_checkpoints(attempt_id)
        kinds = [c["kind"] for c in cps]
        self.assertIn(tracing.KIND_CASE_START, kinds)
        self.assertFalse(
            any(c["kind"] == tracing.KIND_CASE_END and c["case_id"] == SLOW
                for c in cps)
        )
        self.assertNotIn(tracing.KIND_SEQUENCE_END, kinds)

        timeline = tracing.annotate_timeline([dict(c) for c in cps], 100_000)
        self.assertIn(SLOW, timeline["unfinished_cases"])

    def test_budget_overflow_persists_digest_only_markers(self):
        job_id, attempt_id, _rec = self._attempt([W1, W2], budget=12)
        cps = database.list_checkpoints(attempt_id)
        saved_total = sum(c["body_bytes"] for c in cps if c["body_saved"])
        self.assertLessEqual(saved_total, 12)

        blocked = [c for c in cps if c["body_note"] == tracing.NOTE_BUDGET_EXCEEDED]
        self.assertTrue(blocked)
        self.assertTrue(all(c["body_saved"] == 0 for c in blocked))

        # DB rows expose the reason as ``body_note``; the timeline model must
        # still derive the budget-blocked banner from that key.
        timeline = tracing.annotate_timeline([dict(c) for c in cps], 12)
        self.assertTrue(timeline["budget_blocked"])
        self.assertEqual(timeline["budget_blocked_count"], len(blocked))

        w1_end = next(c for c in cps
                      if c["kind"] == tracing.KIND_CASE_END and c["case_id"] == W1)
        self.assertEqual(w1_end["body_bytes"], len(b"body-one\n"))
        cp = database.get_checkpoint(w1_end["id"], job_id, attempt_id)
        self.assertEqual(cp["body"], b"body-one\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
