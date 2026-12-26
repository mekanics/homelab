# Sealed Secrets

`SealedSecrets` allows Kubernetes Secrets that contain sensitive data such as passwords or tokens to be stored in git alongside the rest of the cluster configuration. Credentials are encrypted by the Sealed Secrets controller running in the cluster.

## Creating a Sealed Secret

Given an existing `Secret` containing the sensitive data, we can use the local `kubeseal` CLI tool to generate a `SealedSecret`.

```bash
kubeseal < secret.yml > sealedsecret.yml -o yaml
```

## The sealing keys

The controller decrypts with its private sealing keys. If the cluster is lost and the keys are not backed up, no `SealedSecret` in git can be decrypted again.

`make sealed-secrets` does three things, and is safe to repeat:

1. Restores the keys that are in the backup but not in the cluster.
2. Adds every key in the cluster to the backup. It never removes one.
3. Installs the controller.

The backup is the file set in `service_sealed_secrets_keys_file` (see `defaults/main.yml`). It holds private keys in plain text: keep it out of git, and keep a second copy in a password manager.

Key renewal is off (`keyrenewperiod: "0"` in `files/values.yml`), so one backup stays complete. If you turn renewal on, run `make sealed-secrets` after every new key.

The playbook changes the cluster that `K8S_AUTH_KUBECONFIG` in `.env` points to. Use an absolute path.

### Checking the backup

Both numbers must be the same. The backup can hold more keys if the cluster has lost some:

```bash
kubectl -n kube-system get secret -l sealedsecrets.bitnami.com/sealed-secrets-key --no-headers | wc -l
grep -c 'tls.key' <backup>
```

Decrypt a `SealedSecret` with the backup alone, without printing it:

```bash
kubeseal --recovery-unseal --recovery-private-key <backup> < sealedsecret.yml > /dev/null && echo ok
```

### Rebuilding the cluster

Put the backup in its place on the machine that runs Ansible and point `K8S_AUTH_KUBECONFIG` at the new cluster. Then run `make cluster-bootstrap` as usual. The keys are restored before the controller starts.

Without the backup the playbook stops, because a new key cannot decrypt anything in git. For a new installation that has no backup yet, add `NEW_KEYS=true` to the `make` command.

## Info

https://github.com/bitnami/sealed-secrets
