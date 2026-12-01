import json
from pathlib import Path
import tempfile
import unittest

from test_taskctl import SCRIPT, cmd


class RunStateTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name) / "repo"
        cmd("git", "init", "-b", "main", str(self.root))
        cmd("git", "config", "user.name", "Test Agent", cwd=self.root)
        cmd("git", "config", "user.email", "agent@example.invalid", cwd=self.root)
        (self.root / "README.md").write_text("initial\n", encoding="utf-8")
        cmd("git", "add", "README.md", cwd=self.root)
        cmd("git", "commit", "-m", "chore: initial", cwd=self.root)

    def taskctl(self, *args, ok=True):
        result = cmd("python3", str(SCRIPT), *args, cwd=self.root, ok=ok)
        return json.loads(result.stdout if result.returncode == 0 else result.stderr)

    def test_run_state_is_recorded_and_listed(self):
        self.taskctl("workspace", "get", "--issue", "4")
        self.assertEqual(self.taskctl("workspace", "list")["workspaces"][0]["state"], {"value": "pending"})
        self.taskctl("workspace", "state", "--issue", "4", "--set", "interrupted", "--reason", "usage limit")
        listed = self.taskctl("workspace", "list")["workspaces"][0]["state"]
        self.assertEqual((listed["value"], listed["reason"]), ("interrupted", "usage limit"))
        error = cmd("python3", str(SCRIPT), "workspace", "state", "--issue", "4", "--set", "lost",
                    cwd=self.root, ok=False)
        self.assertIn("invalid choice", error.stderr)


if __name__ == "__main__":
    unittest.main()
