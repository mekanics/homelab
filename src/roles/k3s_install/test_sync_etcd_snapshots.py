#!/usr/bin/env python3
"""Run sync-etcd-snapshots.sh against stubbed mountpoint, mount and rsync.

The destination is a directory under an NFS mount point. If the share is not
mounted, rsync must not run: it would write the snapshots onto the node's own
disk and report success while nothing reaches the NAS.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "files" / "sync-etcd-snapshots.sh"

STUBS = {
    "mountpoint": '#!/bin/sh\n[ -e "$STUB_STATE/mounted" ]\n',
    "mount": (
        "#!/bin/sh\n"
        'echo "$@" >> "$STUB_STATE/mount.calls"\n'
        'if [ "${STUB_MOUNT_WORKS:-0}" = 1 ]; then touch "$STUB_STATE/mounted"; exit 0; fi\n'
        'echo "mount.nfs: Connection timed out" >&2\n'
        "exit 32\n"
    ),
    "rsync": '#!/bin/sh\necho "$@" >> "$STUB_STATE/rsync.calls"\n',
}


class Run:
    def __init__(self, *, mounted: bool, mount_works: bool) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.state = root / "state"
        stubs = root / "bin"
        for directory in (self.state, stubs):
            directory.mkdir()
        for name, body in STUBS.items():
            path = stubs / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        if mounted:
            (self.state / "mounted").touch()
        self.result = subprocess.run(
            ["/bin/sh", str(SCRIPT), "/snapshots", "/mnt/nas", "/mnt/nas/node-1"],
            env={
                **os.environ,
                "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
                "STUB_STATE": str(self.state),
                "STUB_MOUNT_WORKS": "1" if mount_works else "0",
            },
            capture_output=True,
            text=True,
        )

    def calls(self, tool: str) -> list[str]:
        log = self.state / f"{tool}.calls"
        return log.read_text().splitlines() if log.exists() else []


WANT_RSYNC = ["-rlpt --delete /snapshots/ /mnt/nas/node-1/"]


def check_mounted_share_is_synced() -> list[str]:
    run = Run(mounted=True, mount_works=False)
    errors = []
    if run.result.returncode != 0:
        errors.append(f"exited {run.result.returncode}: {run.result.stderr.strip()}")
    if run.calls("rsync") != WANT_RSYNC:
        errors.append(f"rsync calls: {run.calls('rsync')} (want {WANT_RSYNC})")
    if run.calls("mount"):
        errors.append(f"mounted an already mounted share: {run.calls('mount')}")
    return errors


def check_missing_share_is_mounted_then_synced() -> list[str]:
    run = Run(mounted=False, mount_works=True)
    errors = []
    if run.result.returncode != 0:
        errors.append(f"exited {run.result.returncode}: {run.result.stderr.strip()}")
    if run.calls("mount") != ["/mnt/nas"]:
        errors.append(f"mount calls: {run.calls('mount')} (want ['/mnt/nas'])")
    if run.calls("rsync") != WANT_RSYNC:
        errors.append(f"rsync calls: {run.calls('rsync')} (want {WANT_RSYNC})")
    return errors


def check_unmountable_share_is_not_synced() -> list[str]:
    run = Run(mounted=False, mount_works=False)
    errors = []
    if run.result.returncode == 0:
        errors.append("exited 0 although the share could not be mounted")
    if run.calls("rsync"):
        errors.append(f"rsync ran against the bare mount point: {run.calls('rsync')}")
    return errors


def main() -> int:
    checks = {
        "a mounted share is synced": check_mounted_share_is_synced(),
        "a missing share is mounted, then synced": check_missing_share_is_mounted_then_synced(),
        "a share that cannot be mounted is not synced": check_unmountable_share_is_not_synced(),
    }
    failed = False
    for name, errors in checks.items():
        for error in errors:
            print(f"{name}: {error}", file=sys.stderr)
            failed = True
    if failed:
        return 1
    print("etcd snapshot sync ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
