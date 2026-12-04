"""File-change checkpoint tracing for the CI stale-cache investigation.

The feature answers "which test case (or fixture) left the stale file behind".
A job can name an *ordinary file's relative path* inside each per-attempt
temporary working directory and a per-attempt byte cap for retained body
snapshots.

Checkpoint points (recorded by the subprocess runner around one sequence)
------------------------------------------------------------------------
* ``before_load``  - immediately before the requested test ids are loaded
                     (module import / collection happens inside loading);
* ``after_load``   - after every id has been loaded, before execution;
* ``case_start``   - when a actually-executed case starts (before its
                     ``setUp`` fixture runs);
* ``case_end``     - when that case finishes (after ``tearDown`` / cleanups);
* ``sequence_end`` - after the whole ordered sequence has run.

Each checkpoint stores whether the watched file exists, its size and a
SHA--256 digest.  When a body snapshot fits inside the remaining per-attempt
byte budget the exact bytes are copied into a snapshot file next to a
JSONL event log; otherwise only the digest is kept and the checkpoint is
marked ``body_saved=False`` with a reason.

Crash / timeout safety
----------------------
The runner appends one fully flushed JSON event per checkpoint (and fsyncs
saved body files first).  The parent imports every complete event after the
subprocess exits -- including SIGKILL timeouts / crashes -- so checkpoints
recorded before the kill survive.  A ``case_start`` without a matching
``case_end`` is reported as an unfinished case.

The runner is launched with ``python -I`` and may execute this module as a
sibling script, so this module only uses the Python standard library.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

# Checkpoint kinds.
KIND_BEFORE_LOAD = "before_load"
KIND_AFTER_LOAD = "after_load"
KIND_CASE_START = "case_start"
KIND_CASE_END = "case_end"
KIND_SEQUENCE_END = "sequence_end"

KIND_LABELS = {
    KIND_BEFORE_LOAD: "加载用例前",
    KIND_AFTER_LOAD: "加载完成",
    KIND_CASE_START: "用例开始",
    KIND_CASE_END: "用例结束",
    KIND_SEQUENCE_END: "整串结束",
}

# Why a body was not retained.
NOTE_BUDGET_ZERO = "body_budget_zero"
NOTE_BUDGET_EXCEEDED = "budget_exceeded"

# Transition labels between two consecutive checkpoints.
CHANGE_INITIAL = "initial"
CHANGE_CREATED = "created"
CHANGE_DELETED = "deleted"
CHANGE_CHANGED = "changed"
CHANGE_UNCHANGED = "unchanged"
CHANGE_ABSENT = "absent"

CHANGE_LABELS = {
    CHANGE_INITIAL: "首个检查点（基线状态）",
    CHANGE_CREATED: "文件被创建",
    CHANGE_DELETED: "文件被删除",
    CHANGE_CHANGED: "内容变化（SHA-256 不同）",
    CHANGE_UNCHANGED: "内容未变",
    CHANGE_ABSENT: "文件仍不存在",
}


def validate_watch_rel(raw: str) -> Path:
    """Validate the user-supplied relative watch path.

    The path must be relative and stay inside the per-attempt workdir: no
    absolute paths and no ``..`` traversal parts.
    """
    if raw is None:
        raise ValueError("watch path is empty")
    raw = raw.strip()
    if not raw or "\x00" in raw:
        raise ValueError("watch file path must be a non-empty relative path")
    p = Path(raw)
    if p.is_absolute() or any(part == ".." for part in p.parts):
        raise ValueError(
            f"watch file must be a relative path inside the workdir: {raw!r}"
        )
    return p


class FileTracer:
    """Record checkpoints for one runner invocation into a trace directory."""

    def __init__(self, workdir: Path | str, watch_rel: Path | str,
                 trace_dir: Path | str, body_budget: int):
        self.watch_path = Path(workdir) / Path(watch_rel)
        self.trace_dir = Path(trace_dir)
        self.body_dir = self.trace_dir / "bodies"
        self.events_path = self.trace_dir / "checkpoints.jsonl"
        self.body_budget = max(0, int(body_budget or 0))
        # Cumulative bytes of bodies actually retained for this attempt.
        # Saved snapshots are append-only: later checkpoints can never evict
        # or overwrite an already retained body.
        self.saved_bytes = 0
        self.seq = 0
        self.started = time.monotonic()
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.body_dir.mkdir(parents=True, exist_ok=True)
        self._fh = self.events_path.open("a", encoding="utf-8")

    def checkpoint(self, kind: str, case_id: str | None = None) -> dict[str, Any]:
        """Take one checkpoint and durably append its event record."""
        self.seq += 1
        rec: dict[str, Any] = {
            "seq": self.seq,
            "kind": kind,
            "case_id": case_id,
            "elapsed_ms": max(0, int((time.monotonic() - self.started) * 1000)),
            "exists": False,
            "size": None,
            "sha256": None,
            "body_saved": False,
            "body_bytes": 0,
            "body_file": None,
            "note": None,
        }
        try:
            if self.watch_path.exists():
                st = self.watch_path.stat()
                rec["exists"] = True
                rec["size"] = st.st_size
                digest = hashlib.sha256()
                with self.watch_path.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 16), b""):
                        digest.update(chunk)
                rec["sha256"] = digest.hexdigest()

                remaining = self.body_budget - self.saved_bytes
                if self.body_budget == 0:
                    # Digest-only mode explicitly requested.
                    rec["note"] = NOTE_BUDGET_ZERO
                elif st.st_size <= remaining:
                    # The whole current body fits in the remaining budget;
                    # copy it as an immutable snapshot before recording.
                    data = self.watch_path.read_bytes()
                    body_name = f"cp{self.seq:04d}.bin"
                    body_path = self.body_dir / body_name
                    with body_path.open("wb") as bf:
                        bf.write(data)
                        bf.flush()
                        os.fsync(bf.fileno())
                    rec["body_file"] = body_name
                    rec["body_bytes"] = len(data)
                    rec["body_saved"] = True
                    self.saved_bytes += len(data)
                else:
                    # Does not fit: keep the digest only and mark it.  Already
                    # saved bodies are untouched by this decision.
                    rec["note"] = NOTE_BUDGET_EXCEEDED
        except OSError as exc:  # unreadable / vanished mid-checkpoint
            rec["note"] = f"read_error: {exc!r}"

        self._append_event(rec)
        return rec

    def _append_event(self, rec: dict[str, Any]) -> None:
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        self._fh.write(line + "\n")
        self._fh.flush()
        try:
            os.fsync(self._fh.fileno())
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


def diff_checkpoints(prev: dict[str, Any], cur: dict[str, Any]) -> tuple[str, int | None]:
    """Classify the transition from ``prev`` to ``cur``."""
    prev_exists = bool(prev.get("exists"))
    cur_exists = bool(cur.get("exists"))
    if not prev_exists and not cur_exists:
        return CHANGE_ABSENT, None
    if not prev_exists and cur_exists:
        return CHANGE_CREATED, cur.get("size")
    if prev_exists and not cur_exists:
        return CHANGE_DELETED, -(prev.get("size") or 0)
    if prev.get("sha256") == cur.get("sha256"):
        return CHANGE_UNCHANGED, 0
    delta = None
    if prev.get("size") is not None and cur.get("size") is not None:
        delta = int(cur["size"]) - int(prev["size"])
    return CHANGE_CHANGED, delta


def attribute_interval(prev: dict[str, Any], cur: dict[str, Any]) -> str:
    """Human-readable attribution of the file change between two points.

    A transition strictly inside ``case_start(c) -> case_end(c)`` belongs to
    that case (including its fixtures/cleanups); every other interval is
    outside any executed case (loading/import, inter-case gap, sequence tail).
    """
    pk, ck = prev.get("kind"), cur.get("kind")
    pc, cc = prev.get("case_id"), cur.get("case_id")
    if pk == KIND_CASE_START and ck == KIND_CASE_END and pc == cc and pc:
        return f"用例执行期间（含 setUp/tearDown 夹具）：{pc}"
    if pk == KIND_CASE_END and ck == KIND_CASE_START:
        return f"用例之间（用例外）：{pc} 结束 → {cc} 开始前"
    if pk == KIND_BEFORE_LOAD and ck == KIND_AFTER_LOAD:
        return "用例加载 / 模块导入阶段（用例外）"
    if pk == KIND_AFTER_LOAD and ck == KIND_CASE_START:
        return f"加载完成 → {cc} 开始前（用例外）"
    if pk == KIND_CASE_END and ck == KIND_SEQUENCE_END:
        return f"整串收尾阶段（用例外）：{pc} 结束之后"
    if pk == KIND_BEFORE_LOAD and ck == KIND_CASE_START:
        return f"加载阶段至 {cc} 开始前（用例外）"
    if pk == KIND_CASE_START and ck == KIND_SEQUENCE_END:
        return f"用例 {pc} 开始后未见其结束点（进程可能在此期间终止）"
    return "其他区间（用例边界之外）"


def annotate_timeline(checkpoints: list[dict[str, Any]],
                      budget: int | None) -> dict[str, Any]:
    """Build the presentation model for one attempt's checkpoint list."""
    ended_cases = {
        cp.get("case_id") for cp in checkpoints
        if cp.get("kind") == KIND_CASE_END and cp.get("case_id")
    }
    unfinished: list[str] = []
    for cp in checkpoints:
        cid = cp.get("case_id")
        if cp.get("kind") == KIND_CASE_START and cid and cid not in ended_cases:
            if cid not in unfinished:
                unfinished.append(cid)

    rows: list[dict[str, Any]] = []
    prev: dict[str, Any] | None = None
    for cp in checkpoints:
        row = dict(cp)
        row["kind_label"] = KIND_LABELS.get(cp.get("kind"), str(cp.get("kind")))
        if prev is None:
            row["change"] = CHANGE_INITIAL
            row["change_label"] = CHANGE_LABELS[CHANGE_INITIAL]
            row["size_delta"] = None
            row["attribution"] = "检查点序列的起点"
        else:
            change, delta = diff_checkpoints(prev, cp)
            row["change"] = change
            row["change_label"] = CHANGE_LABELS[change]
            row["size_delta"] = delta
            row["attribution"] = attribute_interval(prev, cp)
        rows.append(row)
        prev = cp

    saved_bytes = sum(
        int(cp.get("body_bytes") or 0) for cp in checkpoints if cp.get("body_saved")
    )
    body_count = sum(1 for cp in checkpoints if cp.get("body_saved"))
    # Runner event records use ``note``; persisted SQLite rows use ``body_note``.
    budget_notes = [
        (cp.get("note") or cp.get("body_note"))
        for cp in checkpoints
        if (cp.get("note") or cp.get("body_note"))
        in (NOTE_BUDGET_EXCEEDED, NOTE_BUDGET_ZERO)
    ]
    return {
        "rows": rows,
        "unfinished_cases": unfinished,
        "saved_bytes": saved_bytes,
        "body_count": body_count,
        "budget": budget,
        "budget_blocked": bool(budget_notes),
        "budget_blocked_count": len(budget_notes),
    }
