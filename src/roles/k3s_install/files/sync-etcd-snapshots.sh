#!/bin/sh
# Ship this node's k3s etcd snapshots to the NAS. Run by root's crontab.
#   sync-etcd-snapshots.sh <snapshot dir> <NFS mount point> <destination dir>
set -eu

src="$1"
mount_point="$2"
dest="$3"

# The destination only exists on the share. Without the share, rsync would
# write the snapshots to the node's own disk underneath the mount point and
# exit 0, so a failed mount ends the run here instead.
if ! mountpoint -q "$mount_point"; then
  echo "$(date) $mount_point is not mounted, mounting"
  mount "$mount_point"
fi

rsync -rlpt --delete "$src/" "$dest/"
