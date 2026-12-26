import sys
import tempfile
import tomllib
import unittest
from pathlib import Path


SCRIPT_DIRECTORY = Path(__file__).resolve().parent.parent / ".github" / "scripts"
sys.path.insert(0, str(SCRIPT_DIRECTORY))

try:
    import pr_agent_label_config
except ModuleNotFoundError as error:
    if error.name != "pr_agent_label_config":
        raise
    pr_agent_label_config = None


class PRAgentLabelConfigTests(unittest.TestCase):
    def _module(self):
        self.assertIsNotNone(
            pr_agent_label_config,
            "the PR Agent label config helper must be available",
        )
        return pr_agent_label_config

    def test_generated_config_excludes_labels_managed_by_labeler(self):
        module = self._module()
        repository_labels = [
            {"name": "documentation", "description": "Docs changes"},
            {"name": "testing area", "description": "Test changes"},
            {"name": "architecture", "description": "Architecture work"},
        ]
        labeler_config = (
            "documentation:\n"
            "  - changed-files:\n"
            "      - any-glob-to-any-file: ['docs/**']\n"
            '"testing area":\n'
            "  - changed-files:\n"
            "      - any-glob-to-any-file: ['test/**']\n"
        )

        parsed = tomllib.loads(
            module.build_pr_agent_pyproject(repository_labels, labeler_config)
        )
        settings = parsed["tool"]["pr-agent"]

        self.assertTrue(settings["config"]["enable_custom_labels"])
        self.assertEqual(set(settings["custom_labels"]), {"architecture"})

    def test_generated_toml_escapes_labels_and_normalizes_descriptions(self):
        module = self._module()
        repository_labels = [
            {
                "name": "operations / follow-up",
                "description": 'First "quoted"\nSecond line',
            },
            {"name": "unlabeled description", "description": None},
        ]

        parsed = tomllib.loads(
            module.build_pr_agent_pyproject(repository_labels, "")
        )
        labels = parsed["tool"]["pr-agent"]["custom_labels"]

        self.assertEqual(
            labels["operations / follow-up"]["description"],
            'Use when the PR matches the repository label "operations / follow-up": '
            'First "quoted" Second line',
        )
        self.assertEqual(
            labels["unlabeled description"]["description"],
            'Use when the PR matches the repository label "unlabeled description".',
        )

    def test_empty_eligible_label_set_is_rejected(self):
        module = self._module()

        with self.assertRaises(ValueError):
            module.build_pr_agent_pyproject(
                [{"name": "documentation", "description": "Docs"}],
                "documentation:\n  - changed-files: []\n",
            )

    def test_writer_does_not_overwrite_existing_pyproject(self):
        module = self._module()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pyproject.toml"
            path.write_text("keep existing config", encoding="utf-8")

            with self.assertRaises(FileExistsError):
                module.write_pr_agent_pyproject("replace config", path)

            self.assertEqual(
                path.read_text(encoding="utf-8"),
                "keep existing config",
            )


if __name__ == "__main__":
    unittest.main()
