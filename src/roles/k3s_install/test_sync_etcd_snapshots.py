#!/usr/bin/env python3
"""Run sync-etcd-snapshots.sh against stubbed mountpoint, mount and rsync.

The destination is a directory under an NFS mount point. If the share is not
mounted, rsync must not run: it would write the snapshots onto the node's own
disk and report success while nothing reaches the NAS.

A sync that succeeded records its time in a node-exporter textfile metric,
which the EtcdSnapshotSyncStale alert reads. Any run that did not put the
snapshots on the share must leave that metric alone.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import time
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
    "rsync": (
        "#!/bin/sh\n"
        'echo "$@" >> "$STUB_STATE/rsync.calls"\n'
        'if [ "${STUB_RSYNC_UNMOUNTS:-0}" = 1 ]; then rm -f "$STUB_STATE/mounted"; fi\n'
        'exit "${STUB_RSYNC_EXIT:-0}"\n'
    ),
}

METRIC = 'homelab_etcd_snapshot_sync_last_success_timestamp_seconds{node="node-1"}'
# What an earlier successful run left behind.
EARLIER = f"{METRIC} 1000\n"


class Run:
    def __init__(
        self,
        *,
        mounted: bool,
        mount_works: bool,
        rsync_exit: int = 0,
        rsync_unmounts: bool = False,
        textfile_dir_exists: bool = True,
        earlier_metric: bool = False,
    ) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.state = root / "state"
        stubs = root / "bin"
        for directory in (self.state, stubs):
            directory.mkdir()
        self.textfile_dir = root / "textfile"
        self.metric_file = self.textfile_dir / "etcd_snapshot_sync.prom"
        if textfile_dir_exists:
            self.textfile_dir.mkdir()
        if earlier_metric:
            self.metric_file.write_text(EARLIER)
        for name, body in STUBS.items():
            path = stubs / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        if mounted:
            (self.state / "mounted").touch()
        self.started = int(time.time())
        self.result = subprocess.run(
            ["/bin/sh", str(SCRIPT), "/snapshots", "/mnt/nas", "/mnt/nas/node-1"],
            env={
                **os.environ,
                "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
                "STUB_STATE": str(self.state),
                "STUB_MOUNT_WORKS": "1" if mount_works else "0",
                "STUB_RSYNC_EXIT": str(rsync_exit),
                "STUB_RSYNC_UNMOUNTS": "1" if rsync_unmounts else "0",
                "NODE_EXPORTER_TEXTFILE_DIR": str(self.textfile_dir),
            },
            capture_output=True,
            text=True,
        )
        self.finished = int(time.time())

    def calls(self, tool: str) -> list[str]:
        log = self.state / f"{tool}.calls"
        return log.read_text().splitlines() if log.exists() else []

    def metric(self) -> str | None:
        return self.metric_file.read_text() if self.metric_file.exists() else None

    def samples(self) -> list[tuple[str, str]]:
        """Return (series, value) for every sample line in the metric file."""
        lines = (self.metric() or "").splitlines()
        return [tuple(line.rsplit(" ", 1)) for line in lines if line and not line.startswith("#")]

    def recorded_this_run(self) -> list[str]:
        """Errors unless the file holds exactly this run's success time."""
        samples = self.samples()
        if len(samples) != 1 or samples[0][0] != METRIC:
            return [f"metric file holds {samples} (want one sample of {METRIC})"]
        value = samples[0][1]
        if not value.isdigit() or not self.started <= int(value) <= self.finished:
            return [f"recorded {value}, the run went from {self.started} to {self.finished}"]
        return []

    def kept_earlier_metric(self) -> list[str]:
        if self.metric() != EARLIER:
            return [f"metric file changed to {self.metric()!r} (want it left at {EARLIER!r})"]
        return []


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


def check_successful_sync_is_recorded() -> list[str]:
    run = Run(mounted=True, mount_works=False, earlier_metric=True)
    errors = []
    if run.result.returncode != 0:
        errors.append(f"exited {run.result.returncode}: {run.result.stderr.strip()}")
    return errors + run.recorded_this_run()


def check_metric_is_readable_by_node_exporter() -> list[str]:
    run = Run(mounted=True, mount_works=False)
    if not run.metric_file.exists():
        return ["no metric file was written"]
    mode = stat.S_IMODE(run.metric_file.stat().st_mode)
    if mode != 0o644:
        return [f"metric file mode is {mode:o} (want 644, node-exporter is not root)"]
    return []


def check_unmountable_share_is_not_recorded() -> list[str]:
    run = Run(mounted=False, mount_works=False, earlier_metric=True)
    errors = []
    if run.result.returncode == 0:
        errors.append("exited 0 although the share could not be mounted")
    return errors + run.kept_earlier_metric()


def check_failed_rsync_is_not_recorded() -> list[str]:
    run = Run(mounted=True, mount_works=False, rsync_exit=12, earlier_metric=True)
    errors = []
    if run.result.returncode != 12:
        errors.append(f"exited {run.result.returncode} (want rsync's 12)")
    return errors + run.kept_earlier_metric()


def check_vanished_file_is_a_successful_sync() -> list[str]:
    # rsync exits 24 when k3s prunes a snapshot while it is being copied.
    run = Run(mounted=True, mount_works=False, rsync_exit=24, earlier_metric=True)
    errors = []
    if run.result.returncode != 0:
        errors.append(f"exited {run.result.returncode}: {run.result.stderr.strip()}")
    return errors + run.recorded_this_run()


def check_share_lost_during_rsync_is_not_recorded() -> list[str]:
    run = Run(mounted=True, mount_works=False, rsync_unmounts=True, earlier_metric=True)
    errors = []
    if run.result.returncode == 0:
        errors.append("exited 0 although the share was gone after rsync")
    return errors + run.kept_earlier_metric()


def check_unwritable_metric_does_not_fail_the_sync() -> list[str]:
    run = Run(mounted=True, mount_works=False, textfile_dir_exists=False)
    errors = []
    if run.result.returncode != 0:
        errors.append(f"exited {run.result.returncode} although the snapshots were synced")
    if str(run.textfile_dir) not in run.result.stderr:
        errors.append(f"stderr does not name {run.textfile_dir}: {run.result.stderr.strip()!r}")
    return errors


def main() -> int:
    checks = {
        "a mounted share is synced": check_mounted_share_is_synced(),
        "a missing share is mounted, then synced": check_missing_share_is_mounted_then_synced(),
        "a share that cannot be mounted is not synced": check_unmountable_share_is_not_synced(),
        "a successful sync is recorded": check_successful_sync_is_recorded(),
        "node-exporter can read the metric": check_metric_is_readable_by_node_exporter(),
        "a share that cannot be mounted is not recorded": check_unmountable_share_is_not_recorded(),
        "a failed rsync is not recorded": check_failed_rsync_is_not_recorded(),
        "a file that vanished during rsync is a successful sync": (
            check_vanished_file_is_a_successful_sync()
        ),
        "a share lost during rsync is not recorded": check_share_lost_during_rsync_is_not_recorded(),
        "a metric that cannot be written does not fail the sync": (
            check_unwritable_metric_does_not_fail_the_sync()
        ),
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
