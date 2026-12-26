#!/bin/sh
# Ship this node's k3s etcd snapshots to the NAS. Run by root's crontab.
#   sync-etcd-snapshots.sh <snapshot dir> <NFS mount point> <destination dir>
#
# The last component of <destination dir> is the node's name. A run that put
# the snapshots on the share records its time in a node-exporter textfile
# metric labelled with that name; the EtcdSnapshotSyncStale alert reads it.
set -eu

src="$1"
mount_point="$2"
dest="$3"
# The monitoring-system chart mounts this same path into node-exporter.
textfile_dir="${NODE_EXPORTER_TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}"

# The destination only exists on the share. Without the share, rsync would
# write the snapshots to the node's own disk underneath the mount point and
# exit 0, so a failed mount ends the run here instead.
if ! mountpoint -q "$mount_point"; then
  echo "$(date) $mount_point is not mounted, mounting"
  mount "$mount_point"
fi

# rsync exits 24 when a source file vanished. k3s prunes old snapshots, and
# one it deleted during the copy is not one to ship.
rc=0
rsync -rlpt --delete "$src/" "$dest/" || rc=$?
if [ "$rc" -eq 24 ]; then
  echo "$(date) a snapshot was pruned during the copy (rsync 24), counted as synced"
elif [ "$rc" -ne 0 ]; then
  exit "$rc"
fi

# An unmount during the copy leaves rsync writing under the bare mount point.
if ! mountpoint -q "$mount_point"; then
  echo "$(date) $mount_point is no longer mounted, the snapshots are not on the share" >&2
  exit 1
fi

# node-exporter reads *.prom only, so it never sees the file half-written,
# and it does not run as root, hence the mode.
record_success() {
  metric=homelab_etcd_snapshot_sync_last_success_timestamp_seconds
  tmp=$(mktemp "$textfile_dir/.etcd_snapshot_sync.XXXXXX") || return
  {
    echo "# HELP $metric Unix time of the last etcd snapshot sync to the NAS that succeeded."
    echo "# TYPE $metric gauge"
    echo "${metric}{node=\"$(basename "$dest")\"} $(date +%s)"
  } > "$tmp" &&
    chmod 0644 "$tmp" &&
    mv "$tmp" "$textfile_dir/etcd_snapshot_sync.prom" ||
    { rm -f "$tmp"; return 1; }
}

# The snapshots are on the share either way. A metric that is not written
# goes stale, and the alert reports that.
record_success || echo "$(date) could not write the sync metric in $textfile_dir" >&2
