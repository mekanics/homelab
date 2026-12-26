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

Ansible needs `DEPLOY_SSH_KEY_FILE`. It is set in `.env`, which `make` loads.

## Rules

- Move k3s one minor at a time.
- Keep k3s below 1.36 until ingress-nginx is replaced. Its last release supports Kubernetes up to 1.35.
- k3s 1.37 additionally needs a Cilium release that supports it. It also moves etcd from 3.6 to 3.7.
- Upgrade Cilium before k3s. Cilium 1.19 supports Kubernetes 1.32–1.35. Cilium 1.20 supports 1.33–1.36.
- Move Cilium one minor at a time too.
- Never combine a k3s hop with a Longhorn or Cilium upgrade.
- Leave at least 48 hours between hops.

The version bump itself is a Renovate pull request. It changes `src/inventory.yml` for k3s and `src/roles/k3s_cilium/defaults/main.yml` for Cilium. Merging it changes nothing on the cluster until the playbook runs.

## Prerequisites

- [ ] The k3s server token is saved off the nodes. A snapshot cannot be restored onto a rebuilt node without it. It is in the macOS login Keychain. This command prints it:

  ```sh
  security find-generic-password -s homelab-k3s-server-token -w
  ```

- [ ] Snapshot shipping works on all three servers. Run this on each node. It must show an NFS mount:

  ```sh
  findmnt /mnt/mercury-k3s-snapshots
  ```

## Before each k3s hop

- [ ] All nodes are Ready, all Argo CD applications are Synced and Healthy, and all Longhorn volumes are healthy:

  ```sh
  kubectl get nodes
  kubectl -n argocd get applications
  kubectl -n longhorn-system get volumes.longhorn.io
  ```

- [ ] A fresh Postgres dump exists. Write the version without the `+`, which is not allowed in a job name:

  ```sh
  kubectl -n postgres create job --from=cronjob/postgres-backup pre-k3s-<version>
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

Merge the Renovate pull request and pull `main`. Then upgrade one node at a time, in this order. The lightest node goes first as the canary, the largest goes last. Start the next node only when the previous command has succeeded.

```sh
make cluster-upgrade LIMIT=pi-homelab.local
make cluster-upgrade LIMIT=pi-homelab-master-1.local
make cluster-upgrade LIMIT=pi-homelab-master-2.local
```

The role does this on each node, in this order:

| Step | On failure |
| --- | --- |
| Take the snapshot `pre-<version>` on the first server, ship it to the NAS and compare it byte for byte (only while no node is on the target version) | Nothing touched |
| Preflight gate: all nodes Ready and uncordoned, API server ready, all attached volumes healthy, no disruption budget with 0 allowed evictions on this node | Nothing touched. The message names what blocks |
| Drain | Node uncordoned again, nothing upgraded |
| Install the binary, restart k3s | — |
| Wait until the node reports the new version and its DaemonSet pods are Ready | Node stays cordoned. Quorum holds with two of three |
| Uncordon | — |
| Wait until every attached Longhorn volume is healthy (up to 20 minutes) | Node is fine. Do not start the next node until volumes are healthy |

`<version>` is the target version with `-` in place of `+`, for example `pre-v1.34.1-k3s1`. k3s adds the node name and a timestamp to the file name.

Re-running the same command resumes: an upgraded node is skipped.

A skipped node is not uncordoned. If the run failed after the new binary was installed, a re-run leaves the node cordoned, and the preflight gate blocks the next node. Fix the node, check that it is Ready on the new version and that its DaemonSet pods are Ready, then uncordon it by hand:

```sh
kubectl get nodes
kubectl get pods -A -o wide --field-selector spec.nodeName=<node>
kubectl uncordon <node>
```

### Expected impact

- Draining `pi-homelab-master-1.local` stops Postgres until the node is back, because its volume is local to that node. paperless and n8n are down for those minutes. Metrics and openclaw degrade.
- The API VIP (192.168.10.110) and the ingress VIP (192.168.10.111) move from `pi-homelab-master-1.local` to another node within seconds.
- Draining `pi-homelab-master-2.local` stops media downloads and openclaw.

## After each k3s hop

- [ ] The new version shows three times:

  ```sh
  kubectl get nodes
  ```

- [ ] All Argo CD applications are Synced and Healthy, and all volumes are healthy:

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

Reinstall the previous binary on the node and restart k3s. The install script can replace the systemd unit, so save the unit first and put it back:

```sh
sudo cp -p /etc/systemd/system/k3s.service /etc/systemd/system/k3s.service.bak
sudo INSTALL_K3S_SKIP_START=true INSTALL_K3S_VERSION=<old> /usr/local/bin/k3s-install.sh
sudo mv /etc/systemd/system/k3s.service.bak /etc/systemd/system/k3s.service
sudo systemctl daemon-reload
sudo systemctl restart k3s
```

### One node fails during a minor hop

Stop. Do not start another node. Fix forward on that node.

### Cluster broken after a minor hop

**This stops every workload on the cluster.** It also returns the Kubernetes state to the moment of the snapshot. Longhorn and NFS data are not in etcd and survive.

This is the k3s [Rolling Back](https://docs.k3s.io/upgrades/roll-back) procedure. It needs the `pre-<version>` snapshot, which is in two places:

- on `pi-homelab.local`, in `/var/lib/rancher/k3s/server/db/snapshots/`
- on the NAS, in the share the nodes mount, under `/mnt/mercury-k3s-snapshots/pi-homelab.local/`

Finish each step on every node it names before you start the next one.

1. On every node, stop k3s and all its containers:

   ```sh
   sudo k3s-killall.sh
   ```

2. On every node, reinstall the old version without starting it. Save the systemd unit and put it back, as in a patch rollback:

   ```sh
   sudo cp -p /etc/systemd/system/k3s.service /etc/systemd/system/k3s.service.bak
   sudo INSTALL_K3S_SKIP_START=true INSTALL_K3S_VERSION=<old> /usr/local/bin/k3s-install.sh
   sudo mv /etc/systemd/system/k3s.service.bak /etc/systemd/system/k3s.service
   sudo systemctl daemon-reload
   ```

3. On `pi-homelab.local` only, restore the snapshot, then start k3s. This is the node without a `server:` line in `/etc/rancher/k3s/config.yaml`.

   ```sh
   sudo k3s server --cluster-reset --cluster-reset-restore-path=<snapshot>
   sudo systemctl start k3s
   ```

4. On `pi-homelab-master-1.local` and `pi-homelab-master-2.local`, delete the old etcd data, then start k3s. **Never run this on `pi-homelab.local`.**

   ```sh
   sudo rm -rf /var/lib/rancher/k3s/server/db
   sudo systemctl start k3s
   ```

## The Cilium hop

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

4. Merge the Renovate pull request and pull `main`. Then upgrade:

   ```sh
   make cilium-upgrade
   ```

5. Verify. The first command prints `OK`. The second reaches the API on its VIP and prints `ok`. The third prints `200` for an ingress host.

   ```sh
   kubectl -n kube-system exec ds/cilium -- cilium-dbg status --brief
   kubectl --server=https://192.168.10.110:6443 get --raw /readyz
   curl -sS -o /dev/null -w '%{http_code}\n' https://<ingress host>
   ```

### Roll back Cilium

```sh
helm -n kube-system rollback cilium
```
