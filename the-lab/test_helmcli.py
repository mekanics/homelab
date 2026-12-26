#!/usr/bin/env python3
"""Assert the Helm wrapper runs only the major version Argo CD renders with.

Helm 3 and Helm 4 render some values differently, so a chart test that runs
on the wrong major can pass on a change Argo CD would not apply. The wrapper
must refuse that Helm, or one whose version it cannot read, and say what to do
when there is none. It must also refuse a call that could run anything but the
binary it checked with the arguments it was given.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from helmcli import helm

UNREADABLE = "Cannot read the Helm version from"
WRONG_MAJOR = (
    "Helm 3.20.2 found; Argo CD renders with Helm 4. "
    "Install Helm 4 or set HELM=/path/to/helm."
)
ALLOWED = "allowed: capture_output, check, cwd, env, input, text, timeout."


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


def outcome(args: object, **run_kwargs) -> tuple[type[BaseException] | None, str]:
    """Return the exception type and message of a call, or (None, "") if it ran.

    The type matters: a refusal is a SystemExit. Any other exception with the
    same message would reach the maintainer as a traceback.
    """
    try:
        helm(args, capture_output=True, text=True, **run_kwargs)
    except (SystemExit, Exception) as exc:
        return type(exc), str(exc)
    return None, ""


def main() -> int:
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        helm4 = stub(directory / "helm4", "v4.3.3+gcd79a89")

        os.environ["HELM"] = stub(directory / "helm3", "v3.20.2+g8fb76d6")
        raised, message = outcome(["template", "x"])
        if raised is not SystemExit or message != WRONG_MAJOR:
            failures.append(f"Helm 3 not refused as expected: {raised} {message!r}")

        os.environ["HELM"] = helm4
        result = helm(["template", "x"], capture_output=True, text=True)
        if result.returncode != 0 or result.stdout != "ran: template x\n":
            failures.append(f"Helm 4 call not passed through: {result}")

        os.environ["HELM"] = str(directory / "missing")
        raised, message = outcome(["version"])
        explained = "Helm not found" in message and "HELM=" in message
        if raised is not SystemExit or not explained:
            failures.append(f"missing Helm not explained: {raised} {message!r}")

        os.environ["HELM"] = stub(directory / "malformed", "v4.3.3.9")
        raised, message = outcome(["template", "x"])
        if raised is not SystemExit or not message.startswith(UNREADABLE):
            failures.append(f"malformed version not refused: {raised} {message!r}")

        unreadable = {
            "leading-spaces": "printf '  v4.3.3\\n'",
            "not-utf8": "printf '\\377'",
            "exit-3": "echo v4.3.3; exit 3",
        }
        for name, version_command in unreadable.items():
            os.environ["HELM"] = script(directory / name, version_command)
            raised, message = outcome(["template", "x"])
            if raised is not SystemExit or not message.startswith(UNREADABLE):
                failures.append(f"{name} version not refused: {raised} {message!r}")

        os.environ["HELM"] = stub(directory / "prerelease", "v4.0.0-rc.1+gabc")
        raised, message = outcome(["template", "x"])
        if raised is not None:
            failures.append(f"Helm 4 pre-release refused: {raised} {message!r}")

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

        # `current` links to release/tools, so current/../bin is release/bin for
        # the operating system. Collapsing the `..` as text would give bin/helm.
        (directory / "release" / "tools").mkdir(parents=True)
        (directory / "current").symlink_to("release/tools")
        stub(directory / "release" / "bin" / "helm", "v3.20.2+g8fb76d6")
        stub(directory / "bin" / "helm", "v4.3.3+gcd79a89", "collapsed")
        os.environ["HELM"] = f"{directory}/current/../bin/helm"
        raised, message = outcome(["template", "x"])
        if raised is not SystemExit or message != WRONG_MAJOR:
            failures.append(f"another Helm than $HELM checked: {raised} {message!r}")

        os.environ["HELM"] = helm4
        raised, message = outcome(["version"], executable="/bin/echo")
        expected = "helm() picks the binary itself; do not pass executable=."
        if raised is not SystemExit or message != expected:
            failures.append(f"executable= not refused: {raised} {message!r}")

        raised, message = outcome(["template", "x"], shell=True)
        expected = f"helm() does not accept shell=; {ALLOWED}"
        if raised is not SystemExit or message != expected:
            failures.append(f"shell= not refused: {raised} {message!r}")

        raised, message = outcome(["template", "x"], stdout=None, preexec_fn=None)
        expected = f"helm() does not accept preexec_fn=; {ALLOWED}"
        if raised is not SystemExit or message != expected:
            failures.append(f"preexec_fn= not refused: {raised} {message!r}")

        raised, message = outcome("template x")
        expected = "helm() takes its arguments as a list of strings."
        if raised is not SystemExit or message != expected:
            failures.append(f"string arguments not refused: {raised} {message!r}")

        # Several refusals apply: keyword arguments come before args, and the
        # first name in sorted order is reported.
        raised, message = outcome(
            ["template", "x"], encoding="utf-8", executable="/bin/echo"
        )
        expected = f"helm() does not accept encoding=; {ALLOWED}"
        if raised is not SystemExit or message != expected:
            failures.append(f"encoding= not reported first: {raised} {message!r}")

        raised, message = outcome(["template", "x"], executable="/bin/echo", shell=True)
        expected = "helm() picks the binary itself; do not pass executable=."
        if raised is not SystemExit or message != expected:
            failures.append(f"executable= not reported first: {raised} {message!r}")

        raised, message = outcome("template x", shell=True)
        expected = f"helm() does not accept shell=; {ALLOWED}"
        if raised is not SystemExit or message != expected:
            failures.append(f"shell= not reported before args: {raised} {message!r}")

        result = helm(
            ["template", "x"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            input="",
            cwd="/",
            env={"PATH": ""},
        )
        if result.stdout != "ran: template x\n":
            failures.append(f"allowed arguments not passed through: {result}")

    if failures:
        print(*failures, sep="\n", file=sys.stderr)
        return 1
    print("helmcli ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
