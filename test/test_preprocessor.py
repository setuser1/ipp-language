import os
from pathlib import Path
import subprocess
import sys
import unittest


class PreprocessorTests(unittest.TestCase):
    def test_preprocessor_selects_only_linux_x86_64_macro(self):
        root = Path(__file__).resolve().parent.parent
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(root / "src")
        script = (
            "import platform; "
            "platform.machine = lambda: 'aarch64'; "
            "import main; "
            "source = '''"
            "#define FEATURE 1\\n"
            "#ifdef __x86_64__\\n"
            "x86_branch\\n"
            "#endif\\n"
            "#ifdef __ARM64__\\n"
            "arm_branch\\n"
            "#endif\\n"
            "#ifdef _WIN32\\n"
            "windows_branch\\n"
            "#endif\\n"
            "#ifdef FEATURE\\n"
            "#define EXTRA 1\\n"
            "ordinary_ifdef_branch\\n"
            "#endif\\n"
            "#if defined(EXTRA)\\n"
            "ordinary_defined_branch\\n"
            "#endif\\n"
            "#include <stdio.h>\\n"
            "'''; "
            "print(main.preprocess_source(source))"
        )

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout
        self.assertIn("x86_branch", output)
        self.assertNotIn("arm_branch", output)
        self.assertNotIn("windows_branch", output)
        self.assertIn("ordinary_ifdef_branch", output)
        self.assertIn("ordinary_defined_branch", output)
        self.assertIn("#include <stdio.h>", output)

    def test_main_import_resolves_codegen_package(self):
        root = Path(__file__).resolve().parent.parent
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(root / "src")
        script = (
            "import main; "
            "import codegen; "
            "from codegen import assembler; "
            "print(codegen.__file__); "
            "print(main.assembler is assembler, assembler.__name__)"
        )

        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith("codegen/__init__.py"))
        self.assertEqual(lines[1], "True codegen.assembler")

    def test_cli_rejects_unsupported_target_and_format(self):
        root = Path(__file__).resolve().parent.parent
        main_path = root / "src" / "main.py"

        for option in (("--target", "arm64"), ("--format", "macho")):
            with self.subTest(option=option):
                result = subprocess.run(
                    [sys.executable, str(main_path), *option],
                    cwd=root,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 2, result.stderr)


if __name__ == "__main__":
    unittest.main()
