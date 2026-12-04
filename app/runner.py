"""Subprocess entry point that runs one ordered unittest sequence.

The parent (engine.py) spawns a fresh interpreter for every attempt and
points it at a freshly created temporary working directory.  This script:

* adds the configured test root to ``sys.path`` so package / module imports
  behave like a normal unittest invocation from that tree;
* loads every requested dotted test id *individually* so the exact requested
  order is preserved (unittest otherwise sorts cases inside a class);
* runs them in a single TestResult, i.e. one process for prefix + target;
* prints a machine-readable JSON report delimited by marker lines, while
  keeping the normal unittest text output available for debugging.

The script is deliberately dependency-free and safe to run with ``python -I``.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import sys
import traceback
import unittest
from pathlib import Path

# The runner is launched as ``python -I /path/app/runner.py``.  On Python
# 3.11+ isolated mode implies -P, which leaves the script's own directory off
# sys.path; add it explicitly so the sibling tracing module loads regardless.
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

from tracing import (  # noqa: E402
    KIND_AFTER_LOAD,
    KIND_BEFORE_LOAD,
    KIND_CASE_END,
    KIND_CASE_START,
    KIND_SEQUENCE_END,
    FileTracer,
    validate_watch_rel,
)

MARK_BEGIN = "@@@DDM_RESULT_BEGIN@@@"
MARK_END = "@@@DDM_RESULT_END@@@"


class CapturingResult(unittest.TextTestResult):
    """TextTestResult that also keeps the live exc_info per case."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exc_info_by_id = {}

    def addFailure(self, test, err):
        self.exc_info_by_id[test.id()] = err
        super().addFailure(test, err)

    def addError(self, test, err):
        self.exc_info_by_id[test.id()] = err
        super().addError(test, err)


class TracingResult(CapturingResult):
    """CapturingResult that takes a file checkpoint around every real case.

    ``startTest``/``stopTest`` bracket the whole ``TestCase.run`` span, so the
    checkpoints cover the case method together with its ``setUp`` /
    ``tearDown`` and cleanup fixtures.
    """

    def __init__(self, *args, tracer: FileTracer | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._ddm_tracer = tracer

    def startTest(self, test):
        super().startTest(test)
        if self._ddm_tracer is not None:
            self._ddm_tracer.checkpoint(KIND_CASE_START, test.id())

    def stopTest(self, test):
        # Record the end point before the base hook; by now tearDown and
        # addCleanup callbacks have already run inside TestCase.run.
        if self._ddm_tracer is not None:
            self._ddm_tracer.checkpoint(KIND_CASE_END, test.id())
        super().stopTest(test)


def _first_user_frame(tb, test_root: str):
    """Return (relative_file, lineno) of the deepest frame inside test_root."""
    frames = traceback.extract_tb(tb)
    for frame in reversed(frames):
        if os.path.abspath(frame.filename).startswith(os.path.abspath(test_root)):
            rel = os.path.relpath(frame.filename, test_root)
            return f"{rel}:{frame.lineno}"
    if frames:
        return f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
    return "<no-frame>:0"


def _fingerprint(exc_tuple, test_root: str) -> dict:
    exc_type, exc_value, tb = exc_tuple
    location = _first_user_frame(tb, test_root)
    message = str(exc_value).splitlines()[0] if str(exc_value) else ""
    return {
        "location": location,
        "exc_type": exc_type.__name__ if exc_type else "Unknown",
        "message": message,
        "signature": f"{location}|{exc_type.__name__ if exc_type else 'Unknown'}|{message}",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--ids", nargs="+", required=True)
    # Optional file-pollution tracing (see app/tracing.py).
    parser.add_argument("--watch-file", default=None,
                        help="relative path of the traced file inside --workdir")
    parser.add_argument("--trace-dir", default=None,
                        help="directory for the incremental checkpoint JSONL")
    parser.add_argument("--trace-body-budget", type=int, default=0,
                        help="max total retained body bytes for this attempt")
    args = parser.parse_args()

    test_root = os.path.abspath(args.root)
    # Tests use plain module imports (tests.test_x), so the root goes on path.
    if test_root not in sys.path:
        sys.path.insert(0, test_root)
    os.chdir(args.workdir)

    tracer: FileTracer | None = None
    if args.watch_file:
        try:
            watch_rel = validate_watch_rel(args.watch_file)
        except ValueError as exc:
            print(MARK_BEGIN)
            print(json.dumps({"runner_error": f"invalid --watch-file: {exc}"}))
            print(MARK_END)
            return 2
        if not args.trace_dir:
            parser.error("--trace-dir is required when --watch-file is set")
        tracer = FileTracer(
            Path(args.workdir), watch_rel, Path(args.trace_dir),
            args.trace_body_budget,
        )
        # Required checkpoint #1: before any test id is loaded (imported).
        tracer.checkpoint(KIND_BEFORE_LOAD)

    report = {
        "loaded": [],
        "missing": [],
        "ran": [],
        "results": {},
        "load_errors": [],
        "runner_error": None,
    }

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for test_id in args.ids:
        try:
            test = loader.loadTestsFromName(test_id)
            count = test.countTestCases()
            failed = [
                c for c in _iter_cases(test)
                if isinstance(c, unittest.loader._FailedTest)
            ]
        except Exception:  # malformed id / import failure for this id
            report["missing"].append(test_id)
            report["load_errors"].append(
                {"id": test_id, "traceback": traceback.format_exc()}
            )
            continue
        if count == 0 or failed:
            # Unknown id / unimportable module: unittest wraps it in a
            # _FailedTest instead of raising.  Record it explicitly so the
            # parent can flag "target did not run".
            report["missing"].append(test_id)
            if failed:
                report["load_errors"].append(
                    {"id": test_id,
                     "traceback": str(getattr(failed[0], "_exception", failed[0]))}
                )
            continue
        suite.addTest(test)
        report["loaded"].append(test_id)

    # Loading (and therefore module-level import side effects) is complete.
    if tracer is not None:
        tracer.checkpoint(KIND_AFTER_LOAD)

    all_cases = list(_iter_cases(suite))
    result_class = CapturingResult
    if tracer is not None:
        result_class = functools.partial(TracingResult, tracer=tracer)
    runner = unittest.TextTestRunner(
        stream=sys.stderr, verbosity=2, resultclass=result_class
    )
    try:
        result = runner.run(suite)
    finally:
        # Required final checkpoint of a complete (non-killed) sequence.
        # On SIGKILL/timeout this line never runs and the incremental JSONL
        # still holds every checkpoint that was fully recorded.
        if tracer is not None:
            tracer.checkpoint(KIND_SEQUENCE_END)
            tracer.close()

    # Per-case outcome.  unittest stores (case, traceback) pairs; map them back
    # onto the dotted ids the parent asked for.
    failed_ids = {case.id(): tb for case, tb in result.failures}
    errored_ids = {case.id(): tb for case, tb in result.errors}
    skipped = {case.id() for case, _reason in result.skipped}

    for case in all_cases:
        cid = case.id()
        report["ran"].append(cid)
        if cid in failed_ids or cid in errored_ids:
            is_fail = cid in failed_ids
            tb_text = failed_ids[cid] if is_fail else errored_ids[cid]
            exc_tuple = result.exc_info_by_id.get(
                cid, (Exception, Exception("unknown"), None)
            )
            report["results"][cid] = {
                "outcome": "fail" if is_fail else "error",
                "traceback": tb_text,
                "fingerprint": _fingerprint(exc_tuple, test_root),
            }
        elif cid in skipped:
            report["results"][cid] = {"outcome": "skip", "traceback": ""}
        else:
            report["results"][cid] = {"outcome": "pass", "traceback": ""}

    report["success"] = result.wasSuccessful()
    print(MARK_BEGIN)
    print(json.dumps(report, ensure_ascii=False))
    print(MARK_END)
    return 0


def _iter_cases(suite):
    # TestSuite stores nested suites either as TestSuite instances or as
    # bound-method callables (added before the parent suite was started);
    # calling the latter yields the flattened children.  Plain TestCase
    # objects are simply yielded.
    for item in suite._tests:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_cases(item)
        elif isinstance(item, unittest.TestCase):
            yield item
        elif callable(item):
            for child in item():
                if isinstance(child, unittest.TestSuite):
                    yield from _iter_cases(child)
                elif child is not None:
                    yield child


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # A failure here means the harness itself broke; surface it as JSON so
        # the parent classifies it instead of seeing a bare crash.
        print(MARK_BEGIN)
        print(json.dumps({"runner_error": traceback.format_exc()}))
        print(MARK_END)
        sys.exit(2)
