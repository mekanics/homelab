#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml"]
# ///
"""Check that the playbooks keep secrets private and the sealing keys safe.

ansible.cfg prints diffs and keeps a log, so a task that writes a secret into a
file also writes it to ansible.log unless it has `no_log: true`.

The tasks under test are the real ones, run on localhost with fake secrets.
The cluster is a stand-in: a fake kubernetes.core collection that answers from
a JSON file and records every change it is asked to make.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path

import yaml

ROLES = Path(__file__).resolve().parent
ROOT = ROLES.parent.parent
FAKE = "FAKE-SECRET-0123456789"
KEY_LABEL = "sealedsecrets.bitnami.com/sealed-secrets-key"

FAKE_K8S_INFO = """
import json, os
from ansible.module_utils.basic import AnsibleModule
m = AnsibleModule(supports_check_mode=True, argument_spec={k: dict(type=t) for k, t in dict(
    api_version="str", kind="str", namespace="str", name="str", label_selectors="list").items()})
state = json.load(open(os.environ["FAKE_CLUSTER"]))
m.exit_json(changed=False, resources=state.get(m.params["kind"], []))
"""

FAKE_CHANGE = """
import json, os, uuid
from ansible.module_utils.basic import AnsibleModule
m = AnsibleModule(supports_check_mode=True, argument_spec={k: dict(type="raw") for k in ARGS})
params = {k: v for k, v in m.params.items() if v is not None}
if m.check_mode:
    m.exit_json(changed=True)
path = os.environ["FAKE_CLUSTER"]
state = json.load(open(path))
new = []
if MODULE == "k8s":
    new = params["definition"]
    if any("resourceVersion" in item["metadata"] for item in new):
        m.fail_json(msg="resourceVersion should not be set on objects to be created")
elif state.get("helm_is_down"):
    m.fail_json(msg="cannot be reached")
elif not state["Secret"]:
    new = state.get("first_key", [])
for item in new:
    item["metadata"]["uid"] = str(uuid.uuid4())
state["Secret"] += new
json.dump(state, open(path, "w"))
with open(path + ".calls", "a") as calls:
    calls.write(json.dumps([MODULE, params]) + "\\n")
m.exit_json(changed=MODULE != "helm")
"""

K8S_ARGS = ["state", "definition"]
HELM_ARGS = [
    "name", "chart_ref", "chart_repo_url", "chart_version",
    "release_namespace", "values", "wait",
]  # fmt: skip


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# ── Reading the roles ────────────────────────────────────────────────────────


def walk(tasks: list[dict] | None) -> Iterator[dict]:
    for task in tasks or []:
        yield task
        for section in ("block", "rescue", "always"):
            yield from walk(task.get(section))


def load_tasks(path: Path) -> list[dict]:
    return list(walk(yaml.safe_load(path.read_text())))


def lift(file: str, name: str) -> dict:
    for task in load_tasks(ROLES / file):
        if task.get("name") == name:
            return task
    raise LookupError(f"{file}: no task named {name!r}; update this test if it was renamed")


# ── Running them ─────────────────────────────────────────────────────────────


class Sandbox:
    """A temporary directory with its own log, inventory and fake cluster."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.log = self.dir / "ansible.log"
        self.cluster = self.dir / "cluster.json"
        (self.dir / "play").mkdir()
        (self.dir / "inventory").write_text(
            "[servers]\nfirst ansible_host=192.0.2.1\nsecond ansible_host=192.0.2.3\n"
        )
        modules = self.dir / "collections/ansible_collections/kubernetes/core/plugins/modules"
        modules.mkdir(parents=True)
        (modules / "k8s_info.py").write_text(FAKE_K8S_INFO)
        for name, args in (("k8s", K8S_ARGS), ("helm", HELM_ARGS)):
            (modules / f"{name}.py").write_text(f"MODULE = {name!r}\nARGS = {args!r}\n{FAKE_CHANGE}")

    def play(
        self, *, hosts: str, variables: dict, flags: Iterable[str] = (), **content: object
    ) -> subprocess.CompletedProcess:
        playbook = self.dir / "play" / "play.yml"
        # ansible_become as a variable wins over `become: true` on a task.
        play = {
            "hosts": hosts,
            "connection": "local",
            "gather_facts": False,
            "vars": {
                "ansible_become": False,
                "ansible_python_interpreter": "{{ ansible_playbook_python }}",
                **variables,
            },
            **content,
        }
        playbook.write_text(yaml.safe_dump([play], sort_keys=False))
        env = {
            **os.environ,
            "ANSIBLE_CONFIG": str(ROOT / "ansible.cfg"),
            "ANSIBLE_LOG_PATH": str(self.log),
            "ANSIBLE_INVENTORY": str(self.dir / "inventory"),
            "ANSIBLE_ROLES_PATH": str(ROLES),
            "ANSIBLE_STDOUT_CALLBACK": "default",
            "FAKE_CLUSTER": str(self.cluster),
            # A task that bypasses the fake must not reach a real cluster.
            "KUBECONFIG": os.devnull,
            "K8S_AUTH_KUBECONFIG": os.devnull,
        }
        if "roles" in content:
            env["ANSIBLE_COLLECTIONS_PATH"] = str(self.dir / "collections")
        return subprocess.run(
            ["ansible-playbook", "-v", *flags, str(playbook)],
            env=env, cwd=self.dir, capture_output=True, text=True,
        )  # fmt: skip

    def leaks(self, run: subprocess.CompletedProcess, *secrets: str) -> list[str]:
        places = {"the screen": run.stdout + run.stderr, "ansible.log": self.log.read_text()}
        return [
            f"a secret is on {place}"
            for place, text in places.items()
            if any(secret in text for secret in secrets)
        ]


def failed(run: subprocess.CompletedProcess) -> list[str]:
    return [f"ansible-playbook exited {run.returncode}: {run.stdout[-1500:]}"] if run.returncode else []


def mode(path: Path) -> str:
    return oct(stat.S_IMODE(path.stat().st_mode))


# ── Credentials written by the bootstrap and k3s roles ───────────────────────


def check_credentials_stay_out_of_the_output() -> list[str]:
    box = Sandbox()
    kubeconfig, token = box.dir / "play" / "kubeconfig.yaml", box.dir / "token"
    source = box.dir / "source"
    source.write_text(f"server: https://127.0.0.1:6443\nclient-key-data: {FAKE}\n")
    k3s = "k3s_install/tasks/k3s.yml"
    read_config = lift(k3s, "Get Kubernetes config file")
    read_token = lift(k3s, "Get k3s token")
    for task in (read_config, read_token):
        task["ansible.builtin.slurp"]["src"] = str(source)
    run = box.play(
        hosts="all",
        variables={
            "bootstrap_server_ip": "192.0.2.1",
            "apiserver_vip": "192.0.2.2",
            "k3s_token_file": str(token),
        },
        tasks=[
            read_config,
            lift(k3s, "Write Kubernetes config file with bootstrap server IP"),
            read_token,
            lift(k3s, "Ensure all nodes have the same token"),
            lift("k3s_cilium/tasks/main.yml", "Rewrite kubeconfig to use API server VIP"),
        ],
    )
    errors = failed(run) + box.leaks(run, FAKE, b64(source.read_text()))
    for path in (kubeconfig, token):
        if not path.exists() or FAKE not in path.read_text():
            errors.append(f"{path.name} was not written")
    if not errors and "https://192.0.2.2:6443" not in kubeconfig.read_text():
        errors.append("the kubeconfig does not use the API server VIP")
    return errors


def check_generated_ssh_key_is_usable() -> list[str]:
    box = Sandbox()
    key = box.dir / "id_ed25519"
    run = box.play(
        hosts="first",
        variables={
            "deploy_account": {"user": "ansible", "group": "ansible", "sshKey": str(key)},
            "stat_ssh": {"stat": {"exists": False}},
        },
        tasks=[lift("host_bootstrap/tasks/common.yml", "Create local {{ deploy_account.user }} SSH key")],
    )
    if errors := failed(run):
        return errors
    loaded = subprocess.run(
        ["ssh-keygen", "-y", "-P", "", "-f", str(key)], capture_output=True, text=True
    )
    if loaded.returncode != 0:
        errors.append(f"OpenSSH refuses the key: {loaded.stderr.strip()}")
    if mode(key) != "0o600":
        errors.append(f"the private key has mode {mode(key)}")
    return errors


# ── The rule for every task ──────────────────────────────────────────────────

SECRET_SOURCE = re.compile(
    r"lookup\('file',[^)]*(kubeconfig|keys_file)|kubectl[^|]*\bget\b[^|]*\bsecrets?\b"
)


def secret_tasks(role: Path) -> Iterator[tuple[str, dict]]:
    """Tasks that read a secret or put one into a module argument."""
    tasks = [
        (f"{path.relative_to(ROLES)}: {task.get('name')}", task)
        for path in sorted(role.glob("tasks/*.yml"))
        for task in load_tasks(path)
        if "block" not in task
    ]
    # A module can be called by its short name too.
    modules = {label: {key.rsplit(".", 1)[-1]: args for key, args in task.items()} for label, task in tasks}
    names: set[str] = set()
    found: dict[str, dict] = {}
    while True:
        before = len(found)
        for label, task in tasks:
            called = modules[label]
            info = called.get("k8s_info") or {}
            reads = "slurp" in called or info.get("kind") == "Secret"
            # Conditions are never printed, so using a secret there is fine.
            shown = str({k: v for k, v in task.items() if k not in ("when", "until", "name")})
            uses = any(re.search(rf"\b{name}\b", shown) for name in names)
            if reads or uses or SECRET_SOURCE.search(shown):
                found[label] = task
                if "register" in task and reads:
                    names.add(task["register"])
                # A hash does not give the secret away.
                facts = called.get("set_fact") or {}
                names.update(fact for fact, value in facts.items() if "| hash(" not in str(value))
        if len(found) == before:
            return iter(found.items())


def check_every_secret_task_is_hidden() -> list[str]:
    found = [item for role in sorted(ROLES.iterdir()) if role.is_dir() for item in secret_tasks(role)]
    if not found:
        return ["found no secret task at all, so this check is not looking at the roles"]
    return [f"{label}: needs `no_log: true`" for label, task in found if task.get("no_log") is not True]


# ── Sealed Secrets keys ──────────────────────────────────────────────────────


def pem(kind: str, text: str) -> str:
    return b64(f"-----BEGIN {kind}-----\n{text}\n-----END {kind}-----\n")


def sealing_key(name: str, version: int = 1, label: str = "active") -> dict:
    """A sealing key the way the API server returns it."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "kubernetes.io/tls",
        "metadata": {
            "name": name,
            "namespace": "kube-system",
            "labels": {KEY_LABEL: label},
            "uid": f"uid-{name}",
            "resourceVersion": str(version),
            "creationTimestamp": "2026-01-01T00:00:00Z",
        },
        "data": {"tls.crt": pem("CERTIFICATE", f"crt-{name}"), "tls.key": pem("PRIVATE KEY", f"{FAKE}-{name}")},
    }


class SealedSecrets:
    """The whole role, against the fake cluster."""

    def __init__(self, *, live: list[str], backup: list[str] | None) -> None:
        self.box = Sandbox()
        self.file = self.box.dir / "kube" / "keys.yaml"
        self.set_live(sealing_key(name) for name in live)
        if backup is not None:
            self.file.parent.mkdir()
            items = [sealing_key(name) for name in backup]
            self.file.write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "List", "items": items}))

    def set_live(self, keys: Iterable[dict], **state: object) -> None:
        self.box.cluster.write_text(json.dumps({"Secret": list(keys), **state}))

    def live(self) -> list[dict]:
        return json.loads(self.box.cluster.read_text())["Secret"]

    def run(self, *, check_mode: bool = False, **variables: object) -> subprocess.CompletedProcess:
        return self.box.play(
            hosts="localhost",
            variables={
                "service_sealed_secrets_keys_file": str(self.file),
                "service_sealed_secrets_key_retries": 1,
                "service_sealed_secrets_key_delay": 0,
                **variables,
            },
            roles=["service_sealed_secrets"],
            flags=["--check"] if check_mode else [],
        )

    def saved(self) -> dict[str, dict]:
        items = yaml.safe_load(self.file.read_text())["items"] if self.file.exists() else []
        return {item["metadata"]["name"]: item for item in items}

    def calls(self) -> list[tuple[str, dict]]:
        calls = Path(f"{self.box.cluster}.calls")
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def changes(self) -> list[str]:
        """What the role asked the cluster to do, in order."""
        steps = []
        for module, params in self.calls():
            if module == "helm":
                steps.append("install")
            else:
                steps += [f"restore {item['metadata']['name']}" for item in params["definition"]]
        return steps

    def pod_annotations(self) -> dict:
        """Helm replaces the controller pod when these differ from the last install."""
        return [params["values"]["podAnnotations"] for module, params in self.calls() if module == "helm"][-1]

    def leaks(self, run: subprocess.CompletedProcess) -> list[str]:
        return self.box.leaks(run, FAKE, *(sealing_key(name)["data"]["tls.key"] for name in "abc"))


def expect(what: str, got: object, want: object) -> list[str]:
    return [] if got == want else [f"{what}: {got!r} (want {want!r})"]


def check_backup_keeps_old_keys_and_adds_new_ones() -> list[str]:
    role = SealedSecrets(live=["c", "b"], backup=["a", "b"])
    run = role.run()
    if errors := failed(run) + role.leaks(run):
        return errors
    saved = role.saved()
    if errors := expect("keys in the backup", list(saved), ["a", "b", "c"]):
        return errors
    wrong = [name for name, item in saved.items() if item["data"] != sealing_key(name)["data"]]
    return (
        expect("keys with altered data", wrong, [])
        + expect("labels", saved["c"]["metadata"]["labels"], {KEY_LABEL: "active"})
        + expect("mode of the backup", mode(role.file), "0o600")
    )


def check_rerun_changes_nothing() -> list[str]:
    role = SealedSecrets(live=["b", "a"], backup=None)
    if errors := failed(role.run()):
        return errors
    first, annotations = role.file.read_bytes(), role.pod_annotations()
    role.set_live(sealing_key(name, version=2) for name in "ab")
    run = role.run()
    return (
        failed(run)
        + expect("backup unchanged", role.file.read_bytes() == first, True)
        + expect("changed=0 in the recap", bool(re.search(r"changed=0\b", run.stdout)), True)
        + expect("pod annotations", role.pod_annotations(), annotations)
    )


def check_keys_are_restored_before_the_install() -> list[str]:
    role = SealedSecrets(live=[], backup=["a", "b"])
    return failed(role.run()) + expect("steps", role.changes(), ["restore a", "restore b", "install"])


def check_controller_restarts_when_keys_were_restored() -> list[str]:
    # The controller was installed with both keys, then the cluster lost one. A
    # controller that restarted in between runs without it.
    role = SealedSecrets(live=["a", "b"], backup=None)
    errors = failed(role.run())
    before = role.pod_annotations()
    remaining = [key for key in role.live() if key["metadata"]["name"] == "a"]
    role.set_live(remaining)
    errors += failed(role.run())
    after = role.pod_annotations()
    errors += expect("pod annotations changed in one run", after != before, True)

    # The restore works, then Helm fails. The rerun finds nothing left to restore.
    role.set_live(remaining, helm_is_down=True)
    errors += expect("the interrupted run fails", role.run().returncode != 0, True)
    role.set_live(role.live())
    errors += failed(role.run())
    errors += expect(
        "pod annotations changed after an interrupted run", role.pod_annotations() not in (before, after), True
    )
    return errors


def check_keys_are_saved_before_the_install() -> list[str]:
    role = SealedSecrets(live=[], backup=["a"])
    role.set_live([sealing_key("a"), sealing_key("b")], helm_is_down=True)
    run = role.run()
    return expect("the role fails", run.returncode != 0, True) + expect(
        "keys in the backup", list(role.saved()), ["a", "b"]
    )


def check_a_different_key_with_the_same_name_stops_the_role() -> list[str]:
    role = SealedSecrets(live=[], backup=["a", "b"])
    role.set_live([{**sealing_key("a"), "data": sealing_key("c")["data"]}])
    before = role.file.read_bytes()
    run = role.run()
    return (
        expect("the role fails", run.returncode != 0, True)
        + expect("the reason is given", "same name" in run.stdout, True)
        + expect("backup unchanged", role.file.read_bytes() == before, True)
        + expect("cluster changes", role.changes(), [])
        + role.leaks(run)
    )


def check_a_new_key_needs_consent() -> list[str]:
    # Forgetting the backup in a rebuild must not end in a green run with a key
    # that decrypts nothing.
    role = SealedSecrets(live=[], backup=None)
    role.set_live([], first_key=[sealing_key("a")])
    run = role.run()
    errors = expect("refused without a backup", run.returncode != 0, True)
    errors += expect("the way out is given", "NEW_KEYS=true" in run.stdout, True)
    errors += expect("cluster changes", role.changes(), [])
    errors += failed(role.run(service_sealed_secrets_allow_new_key="true"))
    return errors or expect("keys in the backup", list(role.saved()), ["a"])


def check_check_mode_works_on_an_empty_cluster() -> list[str]:
    role = SealedSecrets(live=[], backup=["a"])
    return failed(role.run(check_mode=True)) + expect("cluster changes", role.changes(), [])


def check_backup_follows_a_changed_label() -> list[str]:
    role = SealedSecrets(live=[], backup=["a", "b"])
    role.set_live([sealing_key("a", label="compromised"), sealing_key("b")])
    if errors := failed(role.run()):
        return errors
    labels = [key["metadata"]["labels"][KEY_LABEL] for key in role.saved().values()]
    return expect("labels in the backup", labels, ["compromised", "active"])


def check_unreadable_backup_stops_the_role() -> list[str]:
    errors = []
    incomplete = []
    for part in ("type", "metadata", "data"):
        key = sealing_key("a")
        del key[part]
        incomplete.append(yaml.safe_dump({"items": [sealing_key("b"), key]}))
    only_certificate = {"tls.crt": sealing_key("a")["data"]["tls.crt"]}
    cut_short = {**sealing_key("a")["data"], "tls.key": sealing_key("a")["data"]["tls.key"][:40]}
    for data in (only_certificate, cut_short):
        incomplete.append(yaml.safe_dump({"items": [{**sealing_key("a"), "data": data}]}))
    for text in ("", "not a key list", "a: [", "kind: List\nitems: []\n", *incomplete):
        role = SealedSecrets(live=["b"], backup=[])
        role.file.write_text(text)
        run = role.run()
        errors += expect(f"{text!r} is refused", run.returncode != 0, True)
        errors += expect(f"{text!r} is named in the error", "not a sealing key backup" in run.stdout, True)
        errors += expect(f"file after {text!r}", role.file.read_text(), text)
        errors += expect(f"cluster changes after {text!r}", role.changes(), [])
    return errors


def check_no_keys_means_no_backup() -> list[str]:
    role = SealedSecrets(live=[], backup=None)
    run = role.run(service_sealed_secrets_allow_new_key=True)
    return expect("the role fails", run.returncode != 0, True) + expect(
        "a backup was written", role.file.exists(), False
    )


CHECKS = {
    "credentials stay out of the output": check_credentials_stay_out_of_the_output,
    "a generated ssh key is usable": check_generated_ssh_key_is_usable,
    "every secret task is hidden": check_every_secret_task_is_hidden,
    "the backup keeps old keys and adds new ones": check_backup_keeps_old_keys_and_adds_new_ones,
    "a rerun changes nothing": check_rerun_changes_nothing,
    "keys are restored before the install": check_keys_are_restored_before_the_install,
    "the controller restarts when keys were restored": check_controller_restarts_when_keys_were_restored,
    "keys are saved before the install": check_keys_are_saved_before_the_install,
    "a different key with the same name stops the role": check_a_different_key_with_the_same_name_stops_the_role,
    "a new key needs consent": check_a_new_key_needs_consent,
    "check mode works on an empty cluster": check_check_mode_works_on_an_empty_cluster,
    "the backup follows a changed label": check_backup_follows_a_changed_label,
    "an unreadable backup stops the role": check_unreadable_backup_stops_the_role,
    "no keys means no backup": check_no_keys_means_no_backup,
}


def main() -> int:
    broken = False
    for name, check in CHECKS.items():
        for error in check():
            print(f"{name}: {error}", file=sys.stderr)
            broken = True
    if broken:
        return 1
    print("secret output ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
