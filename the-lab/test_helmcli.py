#!/usr/bin/env python3
"""Assert the Helm wrapper runs only the major version Argo CD renders with.

Helm 3 and Helm 4 render some values differently, so a chart test that runs
on the wrong major can pass on a change Argo CD would not apply. The wrapper
must refuse that Helm, or one whose version it cannot read, and say what to do
when there is none. Otherwise it passes the call through unchanged, to the
same binary it checked.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from helmcli import helm


def script(path: Path, version_command: str, label: str = "ran") -> str:
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = version ]; then {version_command}; else echo "{label}: $*"; fi\n'
    )
    path.chmod(0o755)
    return str(path)


def stub(path: Path, version: str, label: str = "ran") -> str:
    return script(path, f'echo "{version}"', label)


def exit_message(args: list[str], **run_kwargs) -> str | None:
    """Return the message Helm was refused with, or None if it ran.

    Any other exception comes back as its repr, which no case accepts.
    """
    try:
        helm(args, capture_output=True, text=True, **run_kwargs)
    except SystemExit as exc:
        return str(exc)
    except Exception as exc:
        return repr(exc)
    return None


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        helm4 = stub(directory / "helm4", "v4.3.3+gcd79a89")

        os.environ["HELM"] = stub(directory / "helm3", "v3.20.2+g8fb76d6")
        message = exit_message(["template", "x"])
        if message != (
            "Helm 3.20.2 found; Argo CD renders with Helm 4. "
            "Install Helm 4 or set HELM=/path/to/helm."
        ):
            failures.append(f"Helm 3 not refused as expected: {message!r}")

        os.environ["HELM"] = helm4
        result = helm(["template", "x"], capture_output=True, text=True)
        if result.returncode != 0 or result.stdout != "ran: template x\n":
            failures.append(f"Helm 4 call not passed through: {result}")

        os.environ["HELM"] = str(directory / "missing")
        message = exit_message(["version"])
        if message is None or "Helm not found" not in message or "HELM=" not in message:
            failures.append(f"missing Helm not explained: {message!r}")

        os.environ["HELM"] = stub(directory / "malformed", "v4.3.3.9")
        message = exit_message(["template", "x"])
        if not (message or "").startswith("Cannot read the Helm version from"):
            failures.append(f"malformed version not refused: {message!r}")

        unreadable = {
            "leading-spaces": "printf '  v4.3.3\\n'",
            "not-utf8": "printf '\\377\\n'",
            "exit-3": "echo v4.3.3; exit 3",
        }
        for name, version_command in unreadable.items():
            os.environ["HELM"] = script(directory / name, version_command)
            message = exit_message(["template", "x"])
            if not (message or "").startswith("Cannot read the Helm version from"):
                failures.append(f"{name} version not refused: {message!r}")

        os.environ["HELM"] = stub(directory / "prerelease", "v4.0.0-rc.1+gabc")
        message = exit_message(["template", "x"])
        if message is not None:
            failures.append(f"Helm 4 pre-release refused: {message!r}")

        # Found on PATH, not through an absolute $HELM: only then could the
        # PATH in env= select another binary than the one that was checked.
        del os.environ["HELM"]
        stub(directory / "checked" / "helm", "v4.3.3+gcd79a89", "checked")
        stub(directory / "other" / "helm", "v3.20.2+g8fb76d6", "other")
        os.environ["PATH"] = f"{directory / 'checked'}{os.pathsep}{os.environ['PATH']}"
        result = helm(
            ["template", "x"],
            env={"PATH": str(directory / "other")},
            capture_output=True,
            text=True,
        )
        if result.stdout != "checked: template x\n":
            failures.append(f"env= changed which Helm ran: {result}")

        os.environ["HELM"] = helm4
        message = exit_message(["version"], executable="/bin/echo")
        if message != "helm() picks the binary itself; do not pass executable=.":
            failures.append(f"executable= not refused: {message!r}")

    if failures:
        print(*failures, sep="\n", file=sys.stderr)
        return 1
    print("helmcli ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
