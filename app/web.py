"""Flask web application + background worker thread."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request,
    url_for,
)

from . import config, database, discovery, engine, tracing

worker_started = False
_worker_lock = threading.Lock()


def _worker_loop() -> None:
    while True:
        try:
            job = database.next_queued_job()
            if job is None:
                time.sleep(0.5)
                continue
            engine.process_job(job)
        except Exception as exc:  # never let the worker die silently
            print(f"[worker] unexpected error: {exc!r}", flush=True)
            time.sleep(1.0)


def ensure_worker() -> None:
    global worker_started
    with _worker_lock:
        if not worker_started:
            threading.Thread(target=_worker_loop, name="ddm-worker",
                             daemon=True).start()
            worker_started = True


def create_app() -> Flask:
    app = Flask(__name__)
    database.init_db()
    ensure_worker()

    @app.route("/")
    def index():
        test_ids = discovery.discover_test_ids()
        jobs = [_job_view(j) for j in database.list_jobs()]
        return render_template(
            "index.html", test_ids=test_ids, jobs=jobs,
            default_max=config.DEFAULT_MAX_ATTEMPTS,
            default_timeout=config.DEFAULT_TIMEOUT,
            default_trace_limit=config.DEFAULT_TRACE_BODY_LIMIT,
            trace_limit_max=config.TRACE_BODY_LIMIT_MAX,
            test_root=str(config.TEST_ROOT),
            file_sample=_file_sample(),
        )

    @app.route("/jobs", methods=["POST"])
    def create_job():
        target = (request.form.get("target") or "").strip()
        prefixes = _parse_ordered_prefixes(request.form.get("prefixes_order", ""))
        try:
            max_attempts = int(request.form.get("max_attempts", ""))
            timeout_seconds = int(request.form.get("timeout_seconds", ""))
        except ValueError:
            abort(400, "max_attempts / timeout must be integers")
        if not target:
            abort(400, "target test id is required")
        if not (1 <= max_attempts <= 500):
            abort(400, "max_attempts must be between 1 and 500")
        if not (1 <= timeout_seconds <= 3600):
            abort(400, "timeout must be between 1 and 3600 seconds")
        if target in prefixes:
            abort(400, "target must not also be listed as a prefix")

        watch_file, trace_body_limit = _parse_trace_form(request.form)

        known = set(discovery.discover_test_ids())
        unknown = [x for x in [*prefixes, target] if x not in known]
        if unknown:
            abort(400, "unknown test ids: " + ", ".join(unknown))
        job_id = database.create_job(
            target, prefixes, max_attempts, timeout_seconds,
            watch_file=watch_file, trace_body_limit=trace_body_limit,
        )
        return redirect(url_for("job_detail", job_id=job_id))

    @app.route("/jobs/<int:job_id>")
    def job_detail(job_id: int):
        job = database.get_job(job_id)
        if job is None:
            abort(404)
        attempts = [_attempt_view(a) for a in database.list_attempts(job_id)]
        trace_sections = []
        trace_counts: dict[int, int] = {}
        for attempt in attempts:
            cp_rows = database.list_checkpoints(attempt["id"])
            if not cp_rows:
                continue
            timeline = tracing.annotate_timeline(
                [dict(r) for r in cp_rows],
                job["trace_body_limit"] if "trace_body_limit" in job.keys() else None,
            )
            trace_sections.append({
                "attempt": attempt,
                "timeline": timeline,
            })
            trace_counts[attempt["id"]] = len(cp_rows)
        return render_template(
            "job.html", job=_job_view(job), attempts=attempts,
            trace_sections=trace_sections, trace_counts=trace_counts,
            poll_ms=config.POLL_INTERVAL_MS,
        )

    @app.route("/jobs/<int:job_id>/attempts/<int:attempt_id>/output")
    def attempt_output(job_id: int, attempt_id: int):
        for row in database.list_attempts(job_id):
            if row["id"] == attempt_id:
                return (row["output"] or "", 200,
                        {"Content-Type": "text/plain; charset=utf-8"})
        abort(404)

    @app.route(
        "/jobs/<int:job_id>/attempts/<int:attempt_id>/checkpoints/<int:cp_id>/body"
    )
    def checkpoint_body(job_id: int, attempt_id: int, cp_id: int):
        cp = database.get_checkpoint(cp_id, job_id, attempt_id)
        if cp is None:
            abort(404)
        if not cp["body_saved"] or cp["body"] is None:
            abort(404, "this checkpoint has no saved body (digest only)")
        base = Path(cp["watch_file"] or "watched-file").name
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "watched-file"
        download_name = f"cp{cp['seq']:03d}_{safe}"
        response = Response(cp["body"], mimetype="application/octet-stream")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{download_name}"'
        )
        return response

    @app.route("/jobs/<int:job_id>/attempts/<int:attempt_id>/checkpoints")
    def attempt_checkpoints_json(job_id: int, attempt_id: int):
        job = database.get_job(job_id)
        if job is None:
            abort(404)
        if not any(a["id"] == attempt_id for a in database.list_attempts(job_id)):
            abort(404)
        rows = [dict(r) for r in database.list_checkpoints(attempt_id)]
        timeline = tracing.annotate_timeline(
            rows, job["trace_body_limit"] if "trace_body_limit" in job.keys() else None
        )
        return jsonify({"watch_file": job["watch_file"], "timeline": timeline})

    return app


def _parse_trace_form(form) -> tuple[str | None, int | None]:
    """Validate the optional file-tracing fields from the new-job form."""
    raw_watch = (form.get("watch_file") or "").strip()
    if not raw_watch:
        return None, None
    try:
        watch_rel = tracing.validate_watch_rel(raw_watch)
    except ValueError as exc:
        abort(400, str(exc))
    watch_file = watch_rel.as_posix()
    raw_limit = (form.get("trace_body_limit") or "").strip()
    if not raw_limit:
        body_limit = config.DEFAULT_TRACE_BODY_LIMIT
    else:
        try:
            body_limit = int(raw_limit)
        except ValueError:
            abort(400, "trace_body_limit must be an integer byte count")
    if not (0 <= body_limit <= config.TRACE_BODY_LIMIT_MAX):
        abort(400, f"trace_body_limit must be between 0 and "
                   f"{config.TRACE_BODY_LIMIT_MAX}")
    return watch_file, body_limit


def _file_sample() -> dict:
    """Web-operable file-pollution sample shipped under samples/pollution."""
    return {
        "watch_file": "cache/ci_cache.json",
        "body_limit": min(65536, config.TRACE_BODY_LIMIT_MAX),
        "prefixes": [
            "tests.test_e_file_cache.TestCacheLifecycle."
            "test_fc_01_cache_miss_writes_clean",
            "tests.test_e_file_cache.TestCacheLifecycle."
            "test_fc_02_legacy_step_leaves_stale_account",
            "tests.test_e_file_cache.TestFixtureSeededCache."
            "test_fc_03_fixture_seeds_stale_cache",
        ],
        "target": (
            "tests.test_e_file_cache.TestBillingFromCache."
            "test_fc_05_target_reads_ci_cache"
        ),
    }


def _parse_ordered_prefixes(raw: str) -> list[str]:
    seen = set()
    ordered = []
    for item in raw.split(","):
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _job_view(row) -> dict:
    view = dict(row)
    view["prefixes"] = json.loads(row["prefixes_json"])
    view["shortest"] = json.loads(row["shortest_json"]) if row["shortest_json"] else None
    view["baseline_fingerprint"] = (
        json.loads(row["baseline_fingerprint_json"])
        if row["baseline_fingerprint_json"] else None
    )
    view["verification"] = (
        json.loads(row["verification_json"]) if row["verification_json"] else None
    )
    return view


def _attempt_view(row) -> dict:
    view = dict(row)
    view["sequence"] = json.loads(row["sequence_json"])
    view["fingerprint"] = (
        json.loads(row["fingerprint_json"]) if row["fingerprint_json"] else None
    )
    return view
