import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_formula.py"
REPO = "example/project"
OLD_URL = f"https://github.com/{REPO}/archive/refs/tags/v1.tar.gz"
NEW_URL = f"https://github.com/{REPO}/archive/refs/tags/v2.tar.gz"
PAIR = f'  url "{OLD_URL}"\n  sha256 "{"a" * 64}"\n'


def run_updater(path):
    import sys

    return subprocess.run(
        [sys.executable, str(SCRIPT), str(path), REPO, NEW_URL, "b" * 64],
        check=False,
        capture_output=True,
        text=True,
    )


def test_updates_only_adjacent_source_checksum(tmp_path):
    formula = tmp_path / "formula.rb"
    unrelated = f'  sha256 "{"c" * 64}"\n'
    formula.write_text(unrelated + PAIR + unrelated)
    result = run_updater(formula)
    assert result.returncode == 0, result.stderr
    assert formula.read_text() == unrelated + PAIR.replace(OLD_URL, NEW_URL).replace(
        "a" * 64, "b" * 64
    ) + unrelated


@pytest.mark.parametrize("content", [
    PAIR.replace(REPO, "example/other"),
    PAIR.replace("\n  sha256", "\n  # intervening line\n  sha256"),
    PAIR + PAIR,
    PAIR.replace("a" * 64, "invalid"),
])
def test_invalid_pair_leaves_formula_unchanged(tmp_path, content):
    formula = tmp_path / "formula.rb"
    formula.write_text(content)
    result = run_updater(formula)
    assert result.returncode != 0
    assert formula.read_text() == content
