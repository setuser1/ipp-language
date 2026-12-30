import json
import os
from pathlib import Path
import re
import subprocess


_LABELER_LABEL_PATTERN = re.compile(
    r'^(?:"([^"]+)"|\'([^\']+)\'|([^:\s][^:]*)):\s*$',
    re.MULTILINE,
)


def _labeler_labels(labeler_config: str) -> set[str]:
    return {
        next(group for group in match if group).strip()
        for match in _LABELER_LABEL_PATTERN.findall(labeler_config)
    }


def build_pr_agent_pyproject(
    repository_labels: list[dict[str, str | None]],
    labeler_config: str,
) -> str:
    labeler_labels = _labeler_labels(labeler_config)
    labels = {}

    for item in repository_labels:
        name = item["name"]
        if name in labeler_labels:
            continue

        description = " ".join((item.get("description") or "").split())
        if description:
            description = (
                f'Use when the PR matches the repository label "{name}": '
                f"{description}"
            )
        else:
            description = f'Use when the PR matches the repository label "{name}".'
        labels[name] = description

    if not labels:
        raise ValueError(
            "No existing repository labels remain after excluding labeler labels"
        )

    lines = [
        "[tool.pr-agent.config]",
        "enable_custom_labels = true",
        "",
    ]
    for name, description in labels.items():
        lines.extend(
            [
                f"[tool.pr-agent.custom_labels.{json.dumps(name)}]",
                f"description = {json.dumps(description, ensure_ascii=False)}",
                "",
            ]
        )

    return "\n".join(lines)


def write_pr_agent_pyproject(content: str, path: Path) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as config_file:
        config_file.write(content)


def main() -> None:
    raw_labels = subprocess.check_output(
        [
            "gh",
            "label",
            "list",
            "--repo",
            os.environ["GITHUB_REPOSITORY"],
            "--limit",
            "1000",
            "--json",
            "name,description",
        ],
        text=True,
    )
    repository_labels = json.loads(raw_labels)
    labeler_config = Path(".github/labeler.yml").read_text(encoding="utf-8")
    content = build_pr_agent_pyproject(repository_labels, labeler_config)
    write_pr_agent_pyproject(content, Path("pyproject.toml"))


if __name__ == "__main__":
    main()
