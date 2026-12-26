#!/usr/bin/env python3
"""Assert init-doctor empties the compile cache when the image build changes.

Node writes one folder per Node version and one file per module path and
never deletes any. Every image bump therefore left its files behind until
the volume had no free inode (2026-12-26), and a full volume cannot take
new entries, so the cache stayed useless without any error.

Runs the rendered init-doctor command against a temporary directory, with
a stub `openclaw` that records its arguments.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from test_state_pvc_backup_labels import deployment_doc, render

BUILD_INFO = "/app/dist/build-info.json"
DOCTOR_ARGS = "doctor --fix --non-interactive"


def doctor_command(deployment: str) -> list[str]:
    out = subprocess.run(
        [
            "yq",
            "-o=json",
            '.spec.template.spec.initContainers[] | select(.name == "init-doctor") | .command',
        ],
        input=deployment,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out)


class Pod:
    """One volume, one image, and a way to start init-doctor on them."""

    def __init__(self, root: Path, command: list[str]) -> None:
        self.cache = root / "cache"
        self.cache.mkdir()
        (self.cache / "lost+found").mkdir()
        self.build_info = root / "build-info.json"
        self.calls = root / "calls"
        self.bin = root / "bin"
        self.bin.mkdir()
        self.stub(0)
        self.command = [arg.replace(BUILD_INFO, str(self.build_info)) for arg in command]

    def stub(self, code: int) -> None:
        openclaw = self.bin / "openclaw"
        openclaw.write_text(f'#!/bin/sh\necho "$*" >> "{self.calls}"\nexit {code}\n')
        openclaw.chmod(0o755)

    def start(self, build: str | None) -> int:
        self.build_info.unlink(missing_ok=True)
        if build is not None:
            self.build_info.write_text(json.dumps({"buildId": build}))
        self.calls.unlink(missing_ok=True)
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NODE_COMPILE_CACHE": str(self.cache),
        }
        code = subprocess.run(self.command, env=env, capture_output=True).returncode
        assert self.calls.read_text().strip() == DOCTOR_ARGS, "doctor must run once per start"
        return code

    def add(self, name: str) -> Path:
        entry = self.cache / name / "6451d33d"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("bytecode")
        return entry


def main() -> int:
    command = doctor_command(deployment_doc(render()))

    with tempfile.TemporaryDirectory() as tmp:
        pod = Pod(Path(tmp), command)

        unmarked = [pod.add("v24.19.0-arm64"), pod.add("openclaw/2026.9.4/1-2")]
        assert pod.start("a") == 0
        assert not any(e.exists() for e in unmarked), "a volume with no marker must be emptied"
        assert (pod.cache / "lost+found").is_dir(), "lost+found must stay"

        kept = pod.add("v24.24.0-arm64")
        assert pod.start("a") == 0
        assert kept.exists(), "a restart of the same build must keep the cache"

        assert pod.start("b") == 0
        assert not kept.exists(), "a new build must empty the cache"

        pod.stub(3)
        assert pod.start("b") == 3, "a doctor failure must still fail the init container"
        pod.stub(0)

        kept = pod.add("v24.24.0-arm64")
        assert pod.start(None) == 0, "a missing build-info.json must not block the start"
        assert kept.exists(), "a missing build-info.json must not empty the cache"

    with tempfile.TemporaryDirectory() as tmp:
        pod = Pod(Path(tmp), command)
        stuck = pod.add("v24.19.0-arm64")
        stuck.parent.chmod(0o500)
        try:
            assert pod.start("a") == 0, "a cleanup that fails must not block the start"
            assert stuck.exists()
        finally:
            stuck.parent.chmod(0o700)
        assert pod.start("a") == 0
        assert not stuck.exists(), "a cleanup that failed must run again on the next start"

    print("compile cache cleanup ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
