"""Run Helm only when its major version is the one Argo CD renders with.

Helm 3 and Helm 4 render some values differently: a `null` in umbrella values
removes a subchart default on Helm 3 and keeps it on Helm 4. A chart test that
runs on the wrong major can pass on a change Argo CD would not apply.

`helm()` runs the binary it checked with the arguments it was given, never
through a shell. It refuses any option that could change what is executed.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess

ARGO_HELM_MAJOR = 4  # Argo CD's repo-server renders with its bundled Helm

INSTALL_HINT = f"Install Helm {ARGO_HELM_MAJOR} or set HELM=/path/to/helm."

# What helm() passes on to subprocess.run. Others can change what is executed,
# as executable= and shell= do.
RUN_KWARGS = ("capture_output", "check", "cwd", "env", "input", "text", "timeout")

# The whole output of `helm version`, with at most one line ending. Matched as
# bytes: every accepted character is ASCII, so output that is not UTF-8 fails
# the match instead of raising a decode error.
VERSION_OUTPUT = re.compile(
    rb"v([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?)(?:\+[0-9A-Za-z.-]+)?(?:\r?\n)?"
)


@functools.cache
def _version(binary: str) -> str:
    """Return the version of a Helm binary, e.g. `4.3.3`."""
    unreadable = f"Cannot read the Helm version from {binary}: "
    try:
        result = subprocess.run(
            [binary, "version", "--template", "{{.Version}}"],
            capture_output=True,
        )
    except OSError as exc:  # e.g. built for another platform
        raise SystemExit(f"{unreadable}{exc}") from None
    match = VERSION_OUTPUT.fullmatch(result.stdout)
    if result.returncode != 0 or match is None:
        raise SystemExit(f"{unreadable}{result.stdout + result.stderr!r}")
    return match[1].decode()


def _resolve(name: str) -> str:
    """Return an absolute path to the file the system would run for a name.

    The path is never normalised as text: after a symlink, collapsing `..`
    can name another file.
    """
    path = shutil.which(name)
    if path is None:
        raise SystemExit(f"Helm not found ({name}). {INSTALL_HINT}")
    return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)


def helm(
    args: list[str] | tuple[str, ...], **run_kwargs
) -> subprocess.CompletedProcess[str]:
    """Run Helm after checking its major version.

    Binary: $HELM, else `helm` on PATH. Raises SystemExit when the binary is
    missing, its version cannot be read, or its major is not ARGO_HELM_MAJOR.
    A successful version read is cached per absolute path per process. A failed
    read may be repeated on the next call.

    The command is always the argument vector [<checked absolute path>, *args],
    never a shell command, so env= and cwd= cannot make another binary run.
    args is a list or tuple of strings. run_kwargs are limited to RUN_KWARGS and
    go to subprocess.run unchanged. Anything else raises SystemExit before
    anything is run: first for a keyword argument, by name, then for args.
    """
    refused = sorted(run_kwargs.keys() - set(RUN_KWARGS))
    if refused and refused[0] == "executable":
        raise SystemExit("helm() picks the binary itself; do not pass executable=.")
    if refused:
        raise SystemExit(
            f"helm() does not accept {refused[0]}=; allowed: {', '.join(RUN_KWARGS)}."
        )
    if not isinstance(args, (list, tuple)) or not all(isinstance(a, str) for a in args):
        raise SystemExit("helm() takes its arguments as a list of strings.")
    binary = _resolve(os.environ.get("HELM") or "helm")
    version = _version(binary)
    if version.split(".")[0] != str(ARGO_HELM_MAJOR):
        raise SystemExit(
            f"Helm {version} found; Argo CD renders with Helm {ARGO_HELM_MAJOR}. "
            f"{INSTALL_HINT}"
        )
    return subprocess.run([binary, *args], **run_kwargs)
