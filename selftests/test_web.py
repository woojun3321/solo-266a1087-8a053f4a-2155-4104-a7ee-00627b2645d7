"""End-to-end checks for the Flask layer (no network sockets needed)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(REPO_ROOT))

from app import config, database, engine, tracing  # noqa: E402
from app.web import create_app  # noqa: E402

TARGET = "tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account"
PREFIXES = [
    "tests.test_a_noise.TestNoise.test_01_sanity",
    "tests.test_a_noise.TestNoise.test_02_string_ops",
    "tests.test_a_noise.TestNoise.test_03_resets_own_state",
    "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
    "tests.test_c_account.TestAccountCreation.test_05_creates_account",
]

# Shipped file-cache pollution sample (appeared with the tracing feature).
FC_TARGET = "tests.test_e_file_cache.TestBillingFromCache.test_fc_05_target_reads_ci_cache"
FC_PREFIXES = [
    "tests.test_e_file_cache.TestCacheLifecycle.test_fc_01_cache_miss_writes_clean",
    "tests.test_e_file_cache.TestCacheLifecycle.test_fc_02_legacy_step_leaves_stale_account",
    "tests.test_e_file_cache.TestFixtureSeededCache.test_fc_03_fixture_seeds_stale_cache",
]


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ddm-web-"))
        config.DB_PATH = cls.tmp / "web.db"
        config.TEST_ROOT = REPO_ROOT / "samples" / "pollution"
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def test_01_index_lists_discovered_ids(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(TARGET, body)
        self.assertIn(PREFIXES[0], body)

    def test_02_create_job_rejects_unknown_id(self):
        resp = self.client.post("/jobs", data={
            "target": "tests.nope.DoesNot.exist",
            "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        self.assertEqual(resp.status_code, 400)

    def test_03_create_job_and_wait_for_minimized_result(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET,
            "prefixes_order": ",".join(PREFIXES),
            "max_attempts": "40",
            "timeout_seconds": "30",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_REPRODUCED, job["note"])
        shortest = json.loads(job["shortest_json"])
        self.assertEqual(shortest, [
            "tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment",
            "tests.test_c_account.TestAccountCreation.test_05_creates_account",
            TARGET,
        ])
        verification = json.loads(job["verification_json"])
        self.assertEqual(len(verification), 2)
        self.assertTrue(all(v["necessary"] for v in verification))

        # Job page renders records and the output endpoint serves text.
        page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
        self.assertIn("最短复现序列", page)
        self.assertIn("逐项验证", page)
        attempts = database.list_attempts(job_id)
        out = self.client.get(
            f"/jobs/{job_id}/attempts/{attempts[0]['id']}/output"
        )
        self.assertEqual(out.status_code, 200)
        self.assertIn("AssertionError", out.get_data(as_text=True))

    def test_04_target_alone_job_is_not_reproduced(self):
        resp = self.client.post("/jobs", data={
            "target": TARGET, "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        })
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        job = self._wait_terminal(job_id)
        self.assertEqual(job["status"], engine.JOB_NOT_REPRODUCED)

    def test_05_file_trace_job_timeline_and_body_download(self):
        resp = self.client.post("/jobs", data={
            "target": FC_TARGET,
            "prefixes_order": ",".join(FC_PREFIXES),
            "max_attempts": "40",
            "timeout_seconds": "30",
            "watch_file": "cache/ci_cache.json",
            "trace_body_limit": "65536",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        job_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])

        job = self._wait_terminal(job_id, timeout=120.0)
        self.assertEqual(job["status"], engine.JOB_REPRODUCED, job["note"])
        self.assertEqual(job["watch_file"], "cache/ci_cache.json")
        self.assertEqual(job["trace_body_limit"], 65536)
        # The minimizer converges on the fixture-seeding case as the sole
        # necessary prefix (fc01/fc02 writes are redundant once setUp seeds).
        shortest = json.loads(job["shortest_json"])
        self.assertEqual(shortest, [FC_PREFIXES[2], FC_TARGET])

        page = self.client.get(f"/jobs/{job_id}").get_data(as_text=True)
        self.assertIn("文件污染检查点时间线", page)
        self.assertIn("cache/ci_cache.json", page)
        self.assertIn("下载正文", page)
        # The baseline timeline attributes the fixture overwrite to fc03.
        self.assertIn(FC_PREFIXES[2], page)
        self.assertIn("用例执行期间（含 setUp/tearDown 夹具）", page)

        attempts = database.list_attempts(job_id)
        baseline = attempts[0]
        cps = database.list_checkpoints(baseline["id"])
        kinds = [c["kind"] for c in cps]
        self.assertEqual(kinds[0], "before_load")
        self.assertEqual(kinds[-1], "sequence_end")
        self.assertEqual(kinds.count("case_start"), 4)  # 3 prefixes + target

        timeline = tracing.annotate_timeline(
            [dict(c) for c in cps], 65536
        )
        self.assertEqual(timeline["unfinished_cases"], [])

        # fc01's end snapshot is the clean body and must be downloadable with
        # its original bytes even though later checkpoints overwrote the file.
        fc01_end = next(c for c in cps
                         if c["kind"] == "case_end" and c["case_id"] == FC_PREFIXES[0])
        dl1 = self.client.get(
            f"/jobs/{job_id}/attempts/{baseline['id']}/checkpoints/"
            f"{fc01_end['id']}/body"
        )
        self.assertEqual(dl1.status_code, 200)
        body1 = dl1.get_data(as_text=True)
        self.assertIn("fresh-run", body1)
        self.assertIn('"accounts": 0', body1)
        self.assertIn("attachment", dl1.headers["Content-Disposition"])

        fc02_end = next(c for c in cps
                         if c["kind"] == "case_end" and c["case_id"] == FC_PREFIXES[1])
        dl2 = self.client.get(
            f"/jobs/{job_id}/attempts/{baseline['id']}/checkpoints/"
            f"{fc02_end['id']}/body"
        )
        self.assertEqual(dl2.status_code, 200)
        self.assertIn("legacy-ci-step", dl2.get_data(as_text=True))

        # The transition into fc03's end checkpoint is attributed to the
        # fc03 case span (its setUp fixture performed the overwrite).
        fc03_tl = next(r for r in timeline["rows"]
                        if r["kind"] == "case_end" and r["case_id"] == FC_PREFIXES[2])
        self.assertEqual(fc03_tl["change"], "changed")
        self.assertIn(FC_PREFIXES[2], fc03_tl["attribution"])
        self.assertIn("夹具", fc03_tl["attribution"])

        # JSON timeline endpoint and ownership checks.
        js = self.client.get(
            f"/jobs/{job_id}/attempts/{baseline['id']}/checkpoints"
        )
        self.assertEqual(js.status_code, 200)
        self.assertEqual(js.get_json()["watch_file"], "cache/ci_cache.json")
        missing = self.client.get(
            f"/jobs/{job_id}/attempts/{baseline['id']}/checkpoints/999999/body"
        )
        self.assertEqual(missing.status_code, 404)
        other_attempt = self.client.get(
            f"/jobs/{job_id}/attempts/999999/checkpoints"
        )
        self.assertEqual(other_attempt.status_code, 404)

    def test_06_trace_form_validation(self):
        base = {
            "target": TARGET, "prefixes_order": "",
            "max_attempts": "10", "timeout_seconds": "30",
        }
        bad_cases = [
            {"watch_file": "/etc/passwd", "trace_body_limit": "100"},
            {"watch_file": "../escape.txt", "trace_body_limit": "100"},
            {"watch_file": "cache/../../etc/passwd", "trace_body_limit": "100"},
            {"watch_file": "cache/x.json", "trace_body_limit": "99999999999"},
            {"watch_file": "cache/x.json", "trace_body_limit": "not-an-int"},
        ]
        for extra in bad_cases:
            resp = self.client.post("/jobs", data={**base, **extra})
            self.assertEqual(resp.status_code, 400, msg=f"accepted {extra}")

        # Empty watch path disables tracing and still creates a job.
        resp = self.client.post("/jobs", data={
            **base, "watch_file": "  ", "trace_body_limit": "100",
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

    def _wait_terminal(self, job_id: int, timeout: float = 60.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = database.get_job(job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.2)
        self.fail(f"job {job_id} did not finish in time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
