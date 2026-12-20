from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[3]
RUNBOOK = ROOT / "docs/deployment.md"
DOCUMENTS = tuple(sorted({
    ROOT / "README.md",
    ROOT / "README.zh-CN.md",
    *(ROOT / "docs").rglob("*.md"),
}))


def markdown_anchors(source: str) -> set[str]:
    source = re.sub(r"```.*?```", "", source, flags=re.DOTALL)
    anchors = set(re.findall(r"(?:id|name)=[\"']([^\"']+)", source))
    counts: dict[str, int] = {}
    for heading in re.findall(r"^#{1,6}\s+(.+)$", source, re.MULTILINE):
        key = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        index = counts.get(key, 0)
        counts[key] = index + 1
        anchors.add(key + (f"-{index}" if index else ""))
    return anchors


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: str(path.relative_to(ROOT)))
def test_budget_documentation_local_links_exist(document: Path) -> None:
    source = re.sub(r"```.*?```", "", document.read_text(), flags=re.DOTALL)
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", source):
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc:
            continue
        path = (document.parent / unquote(parsed.path)).resolve() if parsed.path else document
        assert path.is_relative_to(ROOT), f"{document}: link leaves repository: {target}"
        assert path.exists(), f"{document}: missing local link: {target}"
        if parsed.fragment and path.suffix == ".md":
            assert unquote(parsed.fragment) in markdown_anchors(path.read_text()), (
                f"{document}: missing local anchor: {target}"
            )


def test_budget_operations_keeps_one_section_per_topic() -> None:
    source = RUNBOOK.read_text()
    headings = re.findall(r"^## (.+)$", source, re.MULTILINE)
    topics = [heading.casefold() for heading in headings]
    assert len(topics) == len(set(topics)), "Merge repeated topics instead of appending snapshots"


@pytest.mark.parametrize(("module", "argument"), [
    ("scripts.prepare_budget_execution", "--configuration"),
    ("scripts.budget_execution_upgrade", "--current-parent"),
    ("scripts.install_budget_execution", "--plan"),
])
def test_documented_budget_cli_works_without_a_pythonpath_override(
    module: str, argument: str,
) -> None:
    source = RUNBOOK.read_text()
    assert f"uv run python -m {module} --help" in source
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-m", module, "--help"], cwd=ROOT, env=environment,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "usage:" in result.stdout and argument in result.stdout
