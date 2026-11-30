import concurrent.futures
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "skills/cli-agents/scripts/routing_cache.py"
)


class RoutingCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / "cache.json"

    def call(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--file", str(self.cache), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0 if ok else 2, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def record(self, key, kind="local_observation"):
        path = self.root / (key + ".json")
        path.write_text(
            json.dumps(
                {
                    "key": key,
                    "kind": kind,
                    "source": "local test",
                    "task_type": "review",
                    "model": "test-model",
                    "finding": "Synthetic cache fixture, not a model rating",
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        )
        return path

    def test_hit_filter_and_get_without_mutation_or_network(self):
        self.assertEqual(self.call("get")["status"], "miss")
        self.assertFalse(self.cache.exists())
        self.call("put", "--record-file", str(self.record("one")))
        before = self.cache.read_bytes()
        result = self.call("get", "--task-type", "review")
        self.assertEqual(result["status"], "hit")
        self.assertFalse(result["network_used"])
        self.assertEqual(self.call("get", "--task-type", "design")["status"], "miss")
        self.assertEqual(before, self.cache.read_bytes())

    def test_expired_records_are_not_fresh_and_quota_cannot_be_long_lived(self):
        self.call("put", "--record-file", str(self.record("one")))
        data = json.loads(self.cache.read_text())
        data["records"][0]["expires_at"] = "2000-01-01T00:00:00+00:00"
        self.cache.write_text(json.dumps(data))
        self.assertEqual(self.call("get")["records"], [])
        self.assertEqual(
            self.call("get", "--include-stale")["records"][0]["cache_state"], "stale"
        )
        before = self.cache.read_bytes()
        self.call(
            "put",
            "--record-file",
            str(self.record("quota", "quota")),
            "--ttl",
            "61",
            ok=False,
        )
        self.assertEqual(before, self.cache.read_bytes())

    def test_concurrent_merge_preserves_distinct_records(self):
        records = [self.record(f"record-{i}") for i in range(12)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(
                pool.map(
                    lambda record: self.call("put", "--record-file", str(record)),
                    records,
                )
            )
        self.assertEqual(len(self.call("get")["records"]), 12)
        self.call("put", "--record-file", str(records[0]))
        self.assertEqual(len(self.call("get")["records"]), 12)

    def test_quality_evidence_is_task_specific_and_unknown_is_not_a_score(self):
        path = self.record("quality", "benchmark")
        data = json.loads(path.read_text())
        data["task_type"] = "any"
        path.write_text(json.dumps(data))
        self.call("put", "--record-file", str(path), ok=False)
        data["task_type"] = "review"
        data["finding"] = "unknown"
        path.write_text(json.dumps(data))
        self.call("put", "--record-file", str(path), ok=False)
        catalog = self.record("catalog", "catalog")
        value = json.loads(catalog.read_text())
        value["task_type"] = "any"
        catalog.write_text(json.dumps(value))
        self.call("put", "--record-file", str(catalog))
        self.assertEqual(
            self.call("get", "--kind", "benchmark", "--task-type", "review")["status"],
            "miss",
        )
        self.assertEqual(
            self.call("get", "--kind", "catalog", "--task-type", "review")["status"],
            "hit",
        )

    def test_measurement_expiry_uses_observed_time_and_huge_ttl_is_rejected(self):
        path = self.record("quota", "quota")
        data = json.loads(path.read_text())
        observed = datetime.now(timezone.utc) - timedelta(seconds=120)
        data["observed_at"] = observed.isoformat()
        path.write_text(json.dumps(data))
        self.call("put", "--record-file", str(path))
        self.assertEqual(self.call("get")["status"], "stale")
        stored = json.loads(self.cache.read_text())["records"][0]
        self.assertEqual(
            datetime.fromisoformat(stored["expires_at"]),
            observed + timedelta(seconds=60),
        )
        before = self.cache.read_bytes()
        self.call(
            "put",
            "--record-file",
            str(self.record("huge")),
            "--ttl",
            str(10**20),
            ok=False,
        )
        self.assertEqual(before, self.cache.read_bytes())

    def test_delayed_older_measurement_cannot_replace_newer_one(self):
        path = self.record("pool", "quota")
        data = json.loads(path.read_text())
        data.update(
            {
                "observed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=10)
                ).isoformat(),
                "remaining": 0,
            }
        )
        path.write_text(json.dumps(data))
        self.call("put", "--record-file", str(path))
        before = self.cache.read_bytes()
        data.update(
            {
                "observed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=50)
                ).isoformat(),
                "remaining": 40,
            }
        )
        path.write_text(json.dumps(data))
        result = self.call("put", "--record-file", str(path))
        self.assertFalse(result["stored"])
        self.assertEqual(result["reason"], "older_observation")
        self.assertEqual(before, self.cache.read_bytes())
        self.assertEqual(self.call("get")["records"][0]["remaining"], 0)

    def test_valid_measurement_can_replace_legacy_invalid_observation(self):
        path = self.record("pool", "quota")
        for observed in (None, 123, "not-a-date", "2026-01-01T00:00:00"):
            with self.subTest(observed_at=observed):
                previous = {"key": "pool", "kind": "quota"}
                if observed is not None:
                    previous["observed_at"] = observed
                self.cache.write_text(json.dumps({"version": 1, "records": [previous]}))
                result = self.call("put", "--record-file", str(path))
                self.assertTrue(result["stored"])
                self.assertEqual(self.call("get")["status"], "hit")


if __name__ == "__main__":
    unittest.main()
