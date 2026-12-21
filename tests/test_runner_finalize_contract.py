import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class RunnerFinalizeContractTests(unittest.TestCase):
    def test_every_task_artifacts_runner_finalizes(self) -> None:
        offenders = []
        for path in sorted(SCRIPTS.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "TaskArtifacts(" not in text:
                continue
            if ".finalize(" not in text:
                offenders.append(path.name)
        self.assertEqual(
            offenders,
            [],
            f"runner 创建了 TaskArtifacts 却从未 finalize，task.json 会停在 running：{offenders}",
        )


if __name__ == "__main__":
    unittest.main()
