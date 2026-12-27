# Upgrade k3s and Cilium

> **Never run `make cluster-install` after changing `k3s_version`.** The same goes for `src/01-playbook-k3s-install.yml` without `--tags`. That playbook runs the k3s install script on every node at once and swaps all binaries with no drain. Upgrades go only through `make cluster-upgrade`.

## The cluster

| Node | Hardware |
| --- | --- |
| `pi-homelab.local` | Pi 4, 8 GB |
| `pi-homelab-master-1.local` | Pi 5, 8 GB |
| `pi-homelab-master-2.local` | Pi 5, 16 GB |

All three nodes are control-plane + etcd. Quorum survives one node down.

Run everything from the Mac, in the root of this repository, unless a step says otherwise. Point `kubectl` and `helm` at the cluster first:

```sh
export KUBECONFIG=~/.kube/kubeconfig-homelab.yaml
```

Check these settings in `.env`, which `make` loads:

- `DEPLOY_SSH_KEY_FILE`: the SSH key for the nodes.
- `ANSIBLE_INVENTORY=src/inventory.yml`: the inventory. If it points to a file that does not exist, Ansible prints `No inventory was parsed`, matches no hosts and exits 0, so a run that did nothing looks like a success.
- `K8S_AUTH_KUBECONFIG`: set this to the absolute path of the same homelab kubeconfig as `KUBECONFIG`. Otherwise the Ansible Cilium play can target a different cluster from the pre-flight check.

## Rules

- Move k3s one minor at a time.
- Keep k3s below 1.36 until ingress-nginx is replaced. Its last release supports Kubernetes up to 1.35.
- k3s 1.37 additionally needs a Cilium release that supports it. It also moves etcd from 3.6 to 3.7.
- Keep Cilium on 1.18.x until every node's kernel provides BTF (`ls /sys/kernel/btf/vmlinux`). From 1.19 on the agent needs it to load its datapath. The Raspberry Pi kernel `6.12.75+rpt` on the nodes has none: the upgrade to 1.19.12 on 2026-12-27 left all three agents unable to initialise the datapath and was rolled back.
- Cilium 1.18 lists Kubernetes up to 1.33, and 1.19 lists 1.32–1.35. Whether to take k3s 1.35 on Cilium 1.18 is an open decision. Do not start the 1.35 hop until it is made.
- Move Cilium one minor at a time too.
- Never combine a k3s hop with a Longhorn or Cilium upgrade.
- Leave at least 48 hours between hops.

The version bump itself is a Renovate pull request. It changes `src/inventory.yml` for k3s and `src/roles/k3s_cilium/defaults/main.yml` for Cilium. Merging it changes nothing on the cluster until the playbook runs.

For this upgrade, merge and apply **one bump at a time**, in this order:

1. [Rehearse the k3s procedure](#before-each-k3s-hop) on the current minor: `v1.34.1+k3s1` → `v1.34.13+k3s1` on all three nodes.
2. ~~[Upgrade Cilium](#the-cilium-hop) from `1.18.3` to `1.19.12`.~~ Blocked: the nodes' kernels have no BTF. See [Rules](#rules).
3. [Repeat the k3s procedure](#before-each-k3s-hop) for `v1.35.12+k3s1`.

## Prerequisites

- [ ] The k3s server token is saved off the nodes. A snapshot cannot be restored onto a rebuilt node without it. Check that the macOS login Keychain has the entry without printing the token:

  ```sh
  security find-generic-password -s homelab-k3s-server-token
  ```

- [ ] After Argo CD syncs the preparation changes, confirm `postgres-cluster-primary`, `influx-influxdb2` and `influx-telegraf` are gone. Preflight on the canary alone cannot detect budgets that block the other nodes.

  ```sh
  kubectl -n postgres get pdb
  kubectl -n influx get pdb
  ```

- [ ] Snapshot shipping works on all three servers. Run this on each node. It must show an NFS mount:

  ```sh
  findmnt /mnt/mercury-k3s-snapshots
  ```

- [ ] `.env` sets `ANSIBLE_INVENTORY=src/inventory.yml`. `make -n cluster-upgrade` shows the command without running it, but not the inventory. A real run must list the node name in its `PLAY RECAP`. If it does not, nothing was upgraded.

  ```sh
  grep '^ANSIBLE_INVENTORY=' .env
  make -n cluster-upgrade
  ```

## Before each k3s hop

- [ ] All three nodes are Ready and schedulable, all Argo CD applications are Synced and Healthy, and all **attached** Longhorn volumes are healthy. Detached volumes can report `unknown`:

  ```sh
  kubectl get nodes
  kubectl -n argocd get applications
  kubectl -n longhorn-system get volumes.longhorn.io
  ```

- [ ] A fresh Postgres dump exists. Replace `+` with `-` in the target version. Creating the job only starts the backup; do not drain until the new job shows `Complete`:

  ```sh
  kubectl -n postgres create job --from=cronjob/postgres-backup pre-k3s-<version>
  kubectl -n postgres get job pre-k3s-<version>
  ```

- [ ] The 8 GB nodes have room. Draining `pi-homelab-master-2.local` moves its pods onto them. If either has less than 2 GB free, scale the media-srv workloads down for the window.

  ```sh
  kubectl top nodes
  ```

- [ ] The window is clear of the scheduled jobs. A hop takes about 45 minutes. Good starts are 14:30–16:00 or 19:00–22:00.

| Job | Times (CET) |
| --- | --- |
| etcd snapshots | 00:00, 06:00, 12:00, 18:00 |
| etcd snapshot sync to the NAS | 00:30, 06:30, 12:30, 18:30 |
| Longhorn backups | 01:00, 09:00, 17:00 |
| Longhorn snapshots | 01:00, 13:00 |
| Longhorn trim | 03:00 |
| Longhorn snapshot cleanup | 04:00 |
| Postgres dumps | 02:00, 14:00 |

## The k3s hop

Merge the Renovate pull request and pull `main`. Check `k3s_version` in `src/inventory.yml` against the intended hop. Run the commands **one at a time**. The lightest node goes first as the canary, the largest goes last. Before continuing, check that the command succeeded and `kubectl get nodes` shows the upgraded node Ready, schedulable and on the target version.

```sh
make cluster-upgrade LIMIT=pi-homelab.local
make cluster-upgrade LIMIT=pi-homelab-master-1.local
make cluster-upgrade LIMIT=pi-homelab-master-2.local
```

The role does this on each node, in this order:

| Step | On failure |
| --- | --- |
| Take the snapshot `pre-<version>` on the first server, ship it to the NAS and compare it byte for byte (only while no node is on the target version) | Nothing touched |
| Preflight gate: all nodes Ready and uncordoned, API server ready, all attached volumes healthy, no disruption budget with 0 allowed evictions on this node, except in `longhorn-system` | Nothing touched. The message names what blocks |
| Drain | Node uncordoned again, nothing upgraded |
| Install the binary, restart k3s | — |
| Wait until the node reports the new version and its DaemonSet pods are Ready | Node stays cordoned. Quorum holds with two of three |
| Uncordon | — |
| Wait until every attached Longhorn volume is healthy (80 retries, 15 seconds apart) | Node is uncordoned. Do not start the next node until attached volumes are healthy |

The snapshot prefix uses the target version with `-` in place of `+`, for example `pre-v1.34.13-k3s1`. k3s adds the node name and a timestamp to the file name.

The preflight gate ignores disruption budgets in the `longhorn-system` namespace, because Longhorn removes its own when a node is cordoned. A budget there with 0 allowed evictions does not block the preflight.

### If a run stops

The role skips a node once its installed k3s binary reports the target version or newer. What to do depends on where the run stopped. The next node's preflight gate blocks while a node is cordoned or an attached volume is unhealthy.

**At the snapshot, the preflight gate or the drain.** The binary is unchanged. A failed drain may already have evicted pods. The role attempts to uncordon the node; if the rescue failed or the run was interrupted, check `kubectl get nodes` and run `kubectl uncordon <node>` if needed. Fix the blocker and run the same command again.

**After the drain, but before the uncordon.** This covers the install, the restart and the wait for the new version. The node stays cordoned and k3s may not have been restarted. Once the new binary is installed, a re-run skips this node and does not repeat the remaining checks. Finish it by hand:

1. On the node, check the installed version and whether the role left its backup of the systemd unit behind:

   ```sh
   k3s --version
   ls /etc/systemd/system/k3s.service.bak
   ```

   If the backup exists, the run stopped before it cleaned up. Put the original unit back:

   ```sh
   sudo cp -p /etc/systemd/system/k3s.service.bak /etc/systemd/system/k3s.service
   sudo systemctl daemon-reload
   ```

   If `k3s --version` still shows the old version, the install did not happen. Run `kubectl uncordon <node>` from the Mac, then run the same `make` command again. Skip the steps below.

2. On the node, check k3s. Restart it if it is not running the new version:

   ```sh
   systemctl status k3s
   sudo systemctl restart k3s
   ```

3. From the Mac, wait until the node shows the new version and Ready, and its DaemonSet pods are Ready:

   ```sh
   kubectl get node <node>
   kubectl get pods -A --field-selector spec.nodeName=<node>
   ```

4. Uncordon the node:

   ```sh
   kubectl uncordon <node>
   ```

5. Wait until every attached Longhorn volume is healthy. Only then start the next node:

   ```sh
   kubectl -n longhorn-system get volumes.longhorn.io
   ```

**At the wait for healthy volumes.** The node is already upgraded and uncordoned. Do not re-run the command for this node. Wait until every attached volume is healthy, then start the next node:

```sh
kubectl -n longhorn-system get volumes.longhorn.io
```

### Expected impact

- Draining `pi-homelab-master-1.local` stops Postgres until the node is back, because its volume is local to that node. paperless and n8n are down for those minutes. Metrics and openclaw degrade.
- The API VIP (192.168.10.110) and the ingress VIP (192.168.10.111) move from `pi-homelab-master-1.local` to another node within seconds.
- Draining `pi-homelab-master-2.local` stops media downloads and openclaw.

## After each k3s hop

- [ ] All three nodes are Ready on the new version and the API server's readiness checks pass:

  ```sh
  kubectl get nodes
  kubectl get --raw '/readyz?verbose'
  ```

- [ ] Restore any media-srv workloads scaled down for the window. Check that all Argo CD applications are Synced and Healthy and all attached volumes are healthy:

  ```sh
  kubectl -n argocd get applications
  kubectl -n longhorn-system get volumes.longhorn.io
  ```

- [ ] The 8 GB nodes are not tight. If they are, move pods back onto `pi-homelab-master-2.local`.

  ```sh
  kubectl top nodes
  ```

- [ ] The previous hop's snapshot is deleted. On-demand snapshots are never pruned. Run this on the first server, `pi-homelab.local`, and keep the snapshot of the hop you just did:

  ```sh
  sudo k3s etcd-snapshot ls
  sudo k3s etcd-snapshot delete <name>
  ```

## Roll back k3s

### Patch hop (same minor)

Do this on the node. The install script can replace the systemd unit, so the unit is saved first and put back afterwards. Run all blocks in the same shell session, because they share variables.

1. Choose the saved unit. The upgrade role keeps its own temporary backup in `k3s.service.bak`. If that file exists, a role run was interrupted and it is the original unit: keep it and restore from it. Otherwise this saves the current unit to `k3s.service.manual-rollback`, unless an interrupted rollback already did.

   ```sh
   unit=/etc/systemd/system/k3s.service
   saved=$unit.manual-rollback
   if [ -e "$unit.bak" ]; then
     saved=$unit.bak
   elif [ ! -e "$saved" ]; then
     sudo cp -p "$unit" "$saved"
   fi
   echo "$saved"
   ```

2. Reinstall the previous version without starting it, then put the unit back:

   ```sh
   sudo INSTALL_K3S_SKIP_START=true INSTALL_K3S_VERSION=<old> /usr/local/bin/k3s-install.sh
   sudo cp -p "$saved" "$unit"
   sudo systemctl daemon-reload
   ```

3. Restart k3s. Delete the saved unit only once k3s runs the previous version, so that a later rollback does not restore an outdated one:

   ```sh
   sudo systemctl restart k3s
   systemctl status k3s
   sudo rm "$saved"
   ```

### One node fails during a minor hop

Stop. Do not start another node. Fix forward on that node.

### Cluster broken after a minor hop

**This stops every workload on the cluster.** It also returns the Kubernetes state to the moment of the snapshot. Longhorn and NFS data are not in etcd and survive.

This is the k3s [Rolling Back](https://docs.k3s.io/upgrades/roll-back) procedure. It needs the `pre-<version>` snapshot, which is in two places:

- on `pi-homelab.local`, in `/var/lib/rancher/k3s/server/db/snapshots/`
- on the NAS, in the share the nodes mount, under `/mnt/mercury-k3s-snapshots/pi-homelab.local/`

Finish each step on every node it names before you start the next one.

1. If the Kubernetes API is still available, drain all nodes from the Mac so that workloads stop gracefully:

   ```sh
   kubectl drain --ignore-daemonsets --delete-emptydir-data pi-homelab.local pi-homelab-master-1.local pi-homelab-master-2.local
   ```

   A disruption budget can keep this from finishing, because evicted pods have no node left to start on. In that case stop it with Ctrl-C and go on. The next step stops everything that is left.

2. On every node, stop k3s and all its containers:

   ```sh
   sudo k3s-killall.sh
   ```

3. On every node, reinstall the old version without starting it. Do steps 1 and 2 of the patch rollback above. Do not do its step 3, which restarts k3s.

4. On `pi-homelab.local` only, restore the snapshot, then start k3s. This is the node without a `server:` line in `/etc/rancher/k3s/config.yaml`.

   ```sh
   sudo k3s server --cluster-reset --cluster-reset-restore-path=<snapshot>
   sudo systemctl start k3s
   ```

5. On `pi-homelab-master-1.local` and `pi-homelab-master-2.local`, delete the old etcd data, then start k3s. **Never run this on `pi-homelab.local`.**

   ```sh
   sudo rm -rf /var/lib/rancher/k3s/server/db
   sudo systemctl start k3s
   ```

6. From the Mac, check that all three nodes are Ready on the old version. Uncordon any node that shows `SchedulingDisabled`:

   ```sh
   kubectl get nodes
   kubectl uncordon <node>
   ```

7. On every node, once k3s runs the old version, delete the saved systemd unit:

   ```sh
   sudo rm -f /etc/systemd/system/k3s.service.bak /etc/systemd/system/k3s.service.manual-rollback
   ```

## The Cilium hop

`make cilium-upgrade` runs the whole `k3s_cilium` role, not only the Helm upgrade. Before you start:

- [ ] For Cilium 1.19 or newer: every node's kernel provides BTF. Run this on each node. It must print the path:

  ```sh
  ls /sys/kernel/btf/vmlinux
  ```

  The pre-flight check below does not test this. It validates images and network policies, not whether the datapath loads.

- [ ] The checkout has `src/kubeconfig.yaml`. The last task of the role reads and rewrites this file. Git ignores it, so use the main checkout, not a fresh worktree. Exporting `KUBECONFIG` does not replace it. Without the file, the Helm upgrade can succeed and the play then fails.

  ```sh
  ls src/kubeconfig.yaml
  ```

- [ ] The three nodes are reachable over SSH. The first play of the playbook still gathers facts from them, although the tag filter skips its tasks.

The steps:

1. Run the pre-flight check from [Cilium's upgrade guide](https://docs.cilium.io/en/stable/operations/upgrade/) for the target version:

   ```sh
   helm install cilium-preflight cilium \
     --repo https://helm.cilium.io \
     --version <target> \
     --namespace kube-system \
     --set preflight.enabled=true \
     --set agent=false \
     --set operator.enabled=false \
     --set k8sServiceHost=127.0.0.1 \
     --set k8sServicePort=6444
   ```

2. Wait until the `cilium-pre-flight-check` DaemonSet is Ready on three nodes and its Deployment is available:

   ```sh
   kubectl -n kube-system get daemonset,deployment | grep cilium-pre-flight-check
   ```

3. Remove the pre-flight release:

   ```sh
   helm delete cilium-preflight -n kube-system
   ```

4. Merge the Renovate pull request and pull `main`. Check `ls src/kubeconfig.yaml` again if you changed checkouts. Then upgrade:

   ```sh
   make cilium-upgrade
   ```

5. Wait for the Cilium DaemonSet to show three Ready, up-to-date and available agents. Check there is one agent pod on each node:

   ```sh
   kubectl -n kube-system get daemonset cilium
   kubectl -n kube-system get pods -l k8s-app=cilium -o wide
   ```

6. Run the first command **once per agent pod** from step 5. All three must report `OK`. Then check the API VIP returns `ok` and an ingress host returns `200`.

   ```sh
   kubectl -n kube-system exec <agent-pod> -c cilium-agent -- cilium-dbg status --brief
   kubectl --server=https://192.168.10.110:6443 get --raw /readyz
   curl -sS -o /dev/null -w '%{http_code}\n' https://<ingress host>
   ```

7. Check that each agent loaded its datapath. `status --brief` prints `OK` even when it did not, and the API VIP and the ingress keep answering on the programs the previous version left in the kernel. Run both commands **once per agent pod**. The first must print `0`. The second must list no endpoint outside `ready` a few minutes after the rollout:

   ```sh
   kubectl -n kube-system logs <agent-pod> -c cilium-agent | grep -c 'Failed to initialize datapath'
   kubectl -n kube-system exec <agent-pod> -c cilium-agent -- cilium-dbg endpoint list
   ```

   If the count is not `0`, roll back at once. New and restarted pods get no working network in that state.

### Roll back Cilium

Find the last revision that worked, then roll back to it by number:

```sh
helm -n kube-system history cilium
helm -n kube-system rollback cilium <revision>
```

The Helm client talks to the API VIP, which moves when the agent holding it restarts. If the command ends with `connection reset by peer`, the rollback was applied but the release stays in `pending-rollback`. Run the same `helm rollback cilium <revision>` again once the agents are back; it changes nothing on the cluster and sets the release to `deployed`. Always give the revision: without it, Helm rolls back to the release before the current one, which is then the failed upgrade.

Then revert the version bump on `main`, so that `make cilium-upgrade` does not install the failed version again.
