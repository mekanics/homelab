"""Run Helm only when its major version is the one Argo CD renders with.

Helm 3 and Helm 4 render some values differently: a `null` in umbrella values
removes a subchart default on Helm 3 and keeps it on Helm 4. A chart test that
runs on the wrong major can pass on a change Argo CD would not apply.
"""

from __future__ import annotations

import functools
import os
import re
import subprocess

ARGO_HELM_MAJOR = 4  # Argo CD's repo-server renders with its bundled Helm

INSTALL_HINT = f"Install Helm {ARGO_HELM_MAJOR} or set HELM=/path/to/helm."


@functools.cache
def _version(binary: str) -> str:
    """Return the version of a Helm binary, e.g. `4.3.3`."""
    unreadable = f"Cannot read the Helm version from {binary}: "
    try:
        result = subprocess.run(
            [binary, "version", "--template", "{{.Version}}"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise SystemExit(f"Helm not found ({binary}). {INSTALL_HINT}") from None
    except OSError as exc:  # e.g. not executable
        raise SystemExit(f"{unreadable}{exc}") from None
    match = re.fullmatch(r"v(\d+\.\d+\.\d+[^\s+]*)(\+\S+)?", result.stdout.strip())
    if result.returncode != 0 or match is None:
        raise SystemExit(f"{unreadable}{(result.stdout + result.stderr).strip()}")
    return match[1]


def helm(args: list[str], **run_kwargs) -> subprocess.CompletedProcess[str]:
    """Run Helm after checking its major version.

    Binary: $HELM, else `helm` on PATH. Raises SystemExit when the binary is
    missing, its version cannot be read, or its major is not ARGO_HELM_MAJOR.
    The version is read once per process. run_kwargs go to subprocess.run.
    """
    binary = os.environ.get("HELM") or "helm"
    version = _version(binary)
    if int(version.split(".")[0]) != ARGO_HELM_MAJOR:
        raise SystemExit(
            f"Helm {version} found; Argo CD renders with Helm {ARGO_HELM_MAJOR}. "
            f"{INSTALL_HINT}"
        )
    return subprocess.run([binary, *args], **run_kwargs)
