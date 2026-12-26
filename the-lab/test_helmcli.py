#!/usr/bin/env python3
"""Assert the Helm wrapper runs only the major version Argo CD renders with.

Helm 3 and Helm 4 render some values differently, so a chart test that runs
on the wrong major can pass on a change Argo CD would not apply. The wrapper
must refuse that Helm, say what to do when there is none, and otherwise pass
the call through unchanged.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from helmcli import helm


def stub(directory: Path, version: str) -> str:
    path = directory / f"helm-{version}"
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = version ]; then echo "{version}"; else echo "ran: $*"; fi\n'
    )
    path.chmod(0o755)
    return str(path)


def exit_message(args: list[str]) -> str | None:
    """Return the message Helm was refused with, or None if it ran."""
    try:
        helm(args, capture_output=True, text=True)
    except SystemExit as exc:
        return str(exc)
    return None


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)

        os.environ["HELM"] = stub(directory, "v3.20.2+g8fb76d6")
        expected = (
            "Helm 3.20.2 found; Argo CD renders with Helm 4. "
            "Install Helm 4 or set HELM=/path/to/helm."
        )
        message = exit_message(["template", "x"])
        if message != expected:
            print("Helm 3 not refused as expected:", repr(message), file=sys.stderr)
            return 1

        os.environ["HELM"] = stub(directory, "v4.3.3+gcd79a89")
        result = helm(["template", "x"], capture_output=True, text=True)
        if result.returncode != 0 or result.stdout != "ran: template x\n":
            print("Helm 4 call not passed through:", result, file=sys.stderr)
            return 1

        os.environ["HELM"] = str(directory / "missing")
        message = exit_message(["version"])
        if message is None or "Helm not found" not in message or "HELM=" not in message:
            print("missing Helm not explained:", repr(message), file=sys.stderr)
            return 1

    print("helmcli ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
