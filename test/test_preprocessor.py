import os
from pathlib import Path
import subprocess
import sys
import unittest


class PreprocessorTests(unittest.TestCase):
    def test_auto_detects_uppercase_windows_amd64(self):
        root = Path(__file__).resolve().parent.parent
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(root / "src")
        script = (
            "import platform; "
            "platform.machine = lambda: 'AMD64'; "
            "import main; "
            "main.compile_file('test/issue-109-selective-import-full.ix')"
        )

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
