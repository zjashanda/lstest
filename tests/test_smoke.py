from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts.core import ConnectionSpec
from lstest.scripts.smoke import run_smoke


PROFILE = {
    "schema_version": 2,
    "profile_id": "smoke-fixture",
    "ports": [],
    "commands": [],
}


class SmokeArtifactTests(unittest.TestCase):
    def test_dry_run_freezes_case_and_uses_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile_path = root / "profile.json"
            profile_path.write_text(json.dumps(PROFILE), encoding="utf-8")
            connection = ConnectionSpec.from_mapping({"result_root": root / "result"})

            summary = run_smoke(connection, profile_path, task_id="NOAH-SMOKE-1")

            self.assertEqual(summary["status"], "PASS")
            run_dir = Path(summary["result_directory"])
            task = json.loads((run_dir / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["task"]["task_id"], "NOAH-SMOKE-1")

            with (run_dir / "cases.csv").open(encoding="utf-8-sig", newline="") as handle:
                cases = list(csv.DictReader(handle))
            self.assertEqual([row["case_id"] for row in cases], ["SMOKE"])

            with (run_dir / "results.csv").open(encoding="utf-8-sig", newline="") as handle:
                results = list(csv.DictReader(handle))
            self.assertEqual([row["case_id"] for row in results], ["SMOKE"])
            self.assertEqual(results[0]["final_status"], "PASS")


if __name__ == "__main__":
    unittest.main()
