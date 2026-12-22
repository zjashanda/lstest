import unittest
from pathlib import Path

from lstest.scripts import collect_gate


class CollectGateTaskRootTests(unittest.TestCase):
    def test_linux_task_root_uses_current_home(self):
        self.assertEqual(collect_gate.LINUX_TASK_ROOT, Path.home() / "workspace" / "tasks")
        self.assertNotIn("zhsh", str(collect_gate.LINUX_TASK_ROOT))

    def test_task_root_for_matches_home_workspace(self):
        sample = Path.home() / "workspace" / "tasks" / "NOAH-1"
        self.assertEqual(collect_gate._task_root_for(sample), collect_gate.LINUX_TASK_ROOT)


if __name__ == "__main__":
    unittest.main()
