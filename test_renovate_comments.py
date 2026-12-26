#!/usr/bin/env python3
"""Check that every Renovate comment is one the custom manager can read.

Renovate says nothing about a comment its regex does not match: the version
below it just stops getting updates. Each `# renovate datasource=...` comment
in a tracked YAML file must match the regex in renovate.json.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# The "#" that opens the comment, whatever stands between it and "datasource=".
COMMENT = re.compile(r"#(?=[^#\n]*renovate)(?=.*datasource=)")


def manager_regex() -> re.Pattern[str]:
    config = json.loads((ROOT / "renovate.json").read_text())
    pattern = config["customManagers"][0]["matchStrings"][0]
    return re.compile(pattern.replace("(?<", "(?P<"))


def tracked_yaml_files() -> list[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.yml", "*.yaml"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [name for name in listing.split("\0") if name]


def check_file(name: str, regex: re.Pattern[str]) -> list[str]:
    text = (ROOT / name).read_text()
    errors = []
    for comment in COMMENT.finditer(text):
        line = text.count("\n", 0, comment.start()) + 1
        match = regex.match(text, comment.start())
        if match is None:
            errors.append(
                f"{name}:{line}: the regex in renovate.json does not match; write "
                "`# renovate datasource=<datasource> depName=<name>` right above `<key>: <version>`"
            )
        elif re.search(r"\s", match["depName"]):
            errors.append(f"{name}:{line}: depName contains whitespace: {match['depName']!r}")
    return errors


def main() -> int:
    regex = manager_regex()
    errors = [error for name in tracked_yaml_files() for error in check_file(name, regex)]
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print("renovate comments ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
