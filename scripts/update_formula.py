"""Update exactly one source archive URL and its adjacent checksum."""

import re
import sys
from pathlib import Path


def update_formula(path: Path, repository: str, url: str, sha256: str) -> None:
    archive = rf"https://github\.com/{re.escape(repository)}/archive/refs/tags/v[^\"\s]+\.tar\.gz"
    if not re.fullmatch(archive, url) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError("invalid source archive URL or checksum")
    pattern = re.compile(
        rf'^(?P<indent>[ \t]*)url "{archive}"(?P<newline>\r?\n)'
        r'(?P=indent)sha256 "[0-9a-f]{64}"(?=\r?$)',
        re.MULTILINE,
    )
    with path.open(newline="") as source:
        original = source.read()
    matches = list(pattern.finditer(original))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one source URL/checksum pair, found {len(matches)}")
    revised = pattern.sub(
        lambda match: (
            f'{match["indent"]}url "{url}"{match["newline"]}'
            f'{match["indent"]}sha256 "{sha256}"'
        ),
        original,
    )
    with path.open("w", newline="") as destination:
        destination.write(revised)


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print("Usage: update_formula.py PATH REPOSITORY URL SHA256", file=sys.stderr)
        sys.exit(2)
    update_formula(Path(sys.argv[1]), *sys.argv[2:])
