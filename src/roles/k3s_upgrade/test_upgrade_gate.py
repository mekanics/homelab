#!/usr/bin/env python3
"""Run upgrade_gate.py against a stubbed kubectl.

The gate decides whether a control-plane node may be drained and whether it has
come back. A wrong pass takes a second node out of a three-node cluster or
detaches storage mid-rebuild; a wrong failure blocks every upgrade.
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "files" / "upgrade_gate.py"

NODE = "pi-homelab-master-1.local"
OTHER_NODE = "pi-homelab-master-2.local"
NODES = ("pi-homelab.local", NODE, OTHER_NODE)
OLD_VERSION = "v1.34.1+k3s1"
NEW_VERSION = "v1.35.12+k3s1"

GET_NODES = "get nodes -o json"
GET_READYZ = "get --raw /readyz"
GET_BUDGETS = "get poddisruptionbudgets --all-namespaces -o json"
GET_CRD = "get crd volumes.longhorn.io --ignore-not-found -o name"
GET_VOLUMES = "get volumes.longhorn.io --namespace longhorn-system -o json"

# Answers from responses.json, keyed by the joined arguments. Anything the gate
# is not supposed to run fails, as a typo would against a real cluster.
STUB = """#!{python}
import json, pathlib, sys
args = " ".join(sys.argv[1:])
responses = json.loads(pathlib.Path(__file__).with_name("responses.json").read_text())
if args not in responses:
    sys.exit("stub kubectl: no response for: " + args)
if responses[args] is None:
    sys.exit("The connection to the server was refused")
sys.stdout.write(responses[args])
"""


def get_pods(node: str) -> str:
    return f"get pods --all-namespaces --field-selector spec.nodeName={node} -o json"


def items(*objects: dict) -> str:
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": list(objects)})


def ready_condition(ready: bool) -> list[dict]:
    return [{"type": "Ready", "status": "True" if ready else "False"}]


def node(
    name: str, *, ready: bool = True, cordoned: bool = False, version: str = OLD_VERSION
) -> dict:
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {
            "conditions": ready_condition(ready),
            "nodeInfo": {"kubeletVersion": version},
        },
    }


def pod(
    name: str,
    *,
    namespace: str = "postgres",
    on: str = NODE,
    labels: dict | None = None,
    owner: str = "ReplicaSet",
    ready: bool = True,
    phase: str = "Running",
) -> dict:
    return {
        "metadata": {
            "namespace": namespace,
            "name": name,
            "labels": labels or {},
            "ownerReferences": [{"kind": owner, "name": "owner"}],
        },
        "spec": {"nodeName": on},
        "status": {"phase": phase, "conditions": ready_condition(ready)},
    }


def budget(
    name: str, selector: dict | None, *, namespace: str = "postgres", allowed: int = 0
) -> dict:
    return {
        "metadata": {"namespace": namespace, "name": name},
        "spec": {"minAvailable": 1, "selector": selector},
        "status": {"disruptionsAllowed": allowed},
    }


def volume(name: str, state: str, robustness: str) -> dict:
    return {"metadata": {"name": name}, "status": {"state": state, "robustness": robustness}}


def without(item: dict, path: str) -> dict:
    """A copy of the item that lacks the field at the dotted path."""
    item = copy.deepcopy(item)
    *parents, last = path.split(".")
    parent = item
    for key in parents:
        parent = parent[key]
    del parent[last]
    return item


def replaced(item: dict, path: str, value: object) -> dict:
    """A copy of the item with another value at the dotted path."""
    item = copy.deepcopy(item)
    *parents, last = path.split(".")
    parent = item
    for key in parents:
        parent = parent[key]
    parent[last] = value
    return item


def without_conditions(item: dict) -> list[dict]:
    """The ways an object can report no conditions at all, as a new one does."""
    return [
        without(item, "status.conditions"),
        replaced(item, "status.conditions", None),
        replaced(item, "status.conditions", []),
    ]


PRIMARY_LABELS = {"cnpg.io/cluster": "postgres-cluster", "cnpg.io/instanceRole": "primary"}
PRIMARY_BUDGET = budget("postgres-cluster-primary", {"matchLabels": PRIMARY_LABELS})


def gate(*args: str, **overrides: str | None) -> subprocess.CompletedProcess[str]:
    """Run the gate against a healthy cluster, changed by `overrides`.

    An override of None makes that kubectl call fail.
    """
    responses = {
        GET_NODES: items(*(node(name) for name in NODES)),
        GET_READYZ: "ok",
        GET_BUDGETS: items(),
        GET_CRD: "customresourcedefinition.apiextensions.k8s.io/volumes.longhorn.io\n",
        GET_VOLUMES: items(volume("pvc-healthy", "attached", "healthy")),
        **{get_pods(name): items() for name in NODES},
        **overrides,
    }
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "kubectl"
        stub.write_text(STUB.format(python=sys.executable))
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        (Path(tmp) / "responses.json").write_text(json.dumps(responses))
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env={**os.environ, "KUBECTL": shlex.quote(str(stub))},
            capture_output=True,
            text=True,
        )


def preflight(**overrides: str | None) -> subprocess.CompletedProcess[str]:
    return gate("preflight", "--node", NODE, **overrides)


def settled(**overrides: str | None) -> subprocess.CompletedProcess[str]:
    return gate("settled", "--node", NODE, "--version", NEW_VERSION, **overrides)


def volumes(**overrides: str | None) -> subprocess.CompletedProcess[str]:
    return gate("volumes", **overrides)


def expect_pass(result: subprocess.CompletedProcess[str]) -> list[str]:
    if result.returncode != 0:
        return [f"exited {result.returncode} (want 0): {result.stderr.strip()}"]
    return []


def expect_failure(
    result: subprocess.CompletedProcess[str], check: str, *fragments: str
) -> list[str]:
    """Only `check` failed, and one of its lines contains every fragment."""
    errors = []
    lines = result.stderr.splitlines()
    if result.returncode != 1:
        errors.append(f"exited {result.returncode} (want 1): {result.stderr.strip()}")
    if any(not line.startswith(f"{check}: ") for line in lines):
        errors.append(f"stderr has lines that are not from {check}: {lines}")
    if not any(all(fragment in line for fragment in fragments) for line in lines):
        errors.append(f"no stderr line contains {fragments}: {lines}")
    return errors


def expect_no_answer(result: subprocess.CompletedProcess[str], command: str) -> list[str]:
    errors = []
    if result.returncode != 2:
        errors.append(f"{command}: exited {result.returncode} (want 2)")
    if command not in result.stderr:
        errors.append(f"{command}: not named in stderr: {result.stderr.strip()}")
    return errors


def check_exhausted_budget_blocks() -> list[str]:
    return expect_failure(
        preflight(
            **{
                GET_BUDGETS: items(PRIMARY_BUDGET),
                get_pods(NODE): items(pod("postgres-cluster-1", labels=PRIMARY_LABELS)),
            }
        ),
        "budgets",
        "postgres-cluster-primary",
        "postgres-cluster-1",
    )


def check_budget_of_another_node_is_ignored() -> list[str]:
    primary = pod("postgres-cluster-1", labels=PRIMARY_LABELS, on=OTHER_NODE)
    return expect_pass(
        preflight(**{GET_BUDGETS: items(PRIMARY_BUDGET), get_pods(OTHER_NODE): items(primary)})
    )


def check_longhorn_budget_is_ignored() -> list[str]:
    labels = {"longhorn.io/component": "instance-manager"}
    return expect_pass(
        preflight(
            **{
                GET_BUDGETS: items(
                    budget("instance-manager", {"matchLabels": labels}, namespace="longhorn-system")
                ),
                get_pods(NODE): items(
                    pod("instance-manager", namespace="longhorn-system", labels=labels)
                ),
            }
        )
    )


def check_expression_budget_blocks() -> list[str]:
    selector = {"matchExpressions": [{"key": "app", "operator": "In", "values": ["api", "web"]}]}
    return expect_failure(
        preflight(
            **{
                GET_BUDGETS: items(budget("web-budget", selector)),
                get_pods(NODE): items(pod("web-0", labels={"app": "web"})),
            }
        ),
        "budgets",
        "web-budget",
        "web-0",
    )


def check_budget_selects_as_kubernetes_does() -> list[str]:
    def expression(key: str, operator: str, *values: str) -> dict:
        return {"matchExpressions": [{"key": key, "operator": operator, "values": list(values)}]}

    app = {"matchLabels": {"app": "web"}}
    web = pod("web-0", labels={"app": "web"})
    cases = {
        "In, other value": (budget("b", expression("app", "In", "api")), web, False),
        "NotIn, other value": (budget("b", expression("app", "NotIn", "api")), web, True),
        "NotIn, same value": (budget("b", expression("app", "NotIn", "web")), web, False),
        "NotIn, absent key": (budget("b", expression("tier", "NotIn", "db")), web, True),
        "Exists, present key": (budget("b", expression("app", "Exists")), web, True),
        "Exists, absent key": (budget("b", expression("tier", "Exists")), web, False),
        "DoesNotExist, present key": (budget("b", expression("app", "DoesNotExist")), web, False),
        "DoesNotExist, absent key": (budget("b", expression("tier", "DoesNotExist")), web, True),
        "labels match, expression does not": (
            budget("b", {**app, **expression("tier", "Exists")}),
            web,
            False,
        ),
        "empty label value": (
            budget("b", {"matchLabels": {"app": ""}}),
            pod("web-0", labels={"app": ""}),
            True,
        ),
        "empty selector": (budget("b", {}), web, True),
        "no selector": (without(budget("b", app), "spec.selector"), web, False),
        "null selector": (budget("b", None), web, False),
        "another namespace": (budget("b", app, namespace="other"), web, False),
        "an eviction left": (budget("b", app, allowed=1), web, False),
        "no status yet": ({**budget("b", app), "status": {}}, web, True),
        "completed pod": (
            budget("b", app),
            pod("web-0", labels={"app": "web"}, phase="Succeeded"),
            False,
        ),
        "failed pod": (
            budget("b", app),
            pod("web-0", labels={"app": "web"}, phase="Failed"),
            False,
        ),
    }
    errors = []
    for name, (pdb, target, blocks) in cases.items():
        result = preflight(**{GET_BUDGETS: items(pdb), get_pods(NODE): items(target)})
        found = expect_failure(result, "budgets", "web-0") if blocks else expect_pass(result)
        errors.extend(f"{name}: {error}" for error in found)
    return errors


def check_rebuilding_volume_blocks() -> list[str]:
    degraded = {
        GET_VOLUMES: items(
            volume("pvc-healthy", "attached", "healthy"),
            volume("pvc-rebuilding", "attached", "degraded"),
        )
    }
    return [
        *expect_failure(volumes(**degraded), "volumes", "pvc-rebuilding", "degraded"),
        *expect_failure(preflight(**degraded), "volumes", "pvc-rebuilding", "degraded"),
    ]


def check_detached_volume_is_ignored() -> list[str]:
    return expect_pass(
        volumes(
            **{
                GET_VOLUMES: items(
                    volume("pvc-healthy", "attached", "healthy"),
                    volume("pvc-idle", "detached", "unknown"),
                )
            }
        )
    )


def check_cluster_without_longhorn_passes() -> list[str]:
    return expect_pass(volumes(**{GET_CRD: "", GET_VOLUMES: None}))


def check_other_node_out_blocks() -> list[str]:
    errors = []
    for out in (
        node(OTHER_NODE, cordoned=True),
        node(OTHER_NODE, ready=False),
        *without_conditions(node(OTHER_NODE)),
    ):
        nodes = items(node(NODES[0]), node(NODE), out)
        errors.extend(expect_failure(preflight(**{GET_NODES: nodes}), "nodes", OTHER_NODE))
    return errors


def check_preflight_ignores_what_it_does_not_read() -> list[str]:
    errors = []
    pending = pod("svclb-traefik-x", owner="DaemonSet", phase="Pending")
    for daemon in without_conditions(pending):
        errors.extend(expect_pass(preflight(**{get_pods(NODE): items(daemon)})))
    for new in (node(OTHER_NODE, version=""), without(node(OTHER_NODE), "status.nodeInfo")):
        nodes = items(node(NODES[0]), node(NODE), new)
        errors.extend(expect_pass(preflight(**{GET_NODES: nodes})))
    return errors


def check_unknown_node_blocks() -> list[str]:
    typo = "pi-homelab-master-9.local"
    no_pods = {get_pods(typo): items()}
    return [
        *expect_failure(gate("preflight", "--node", typo, **no_pods), "nodes", typo),
        *expect_failure(
            gate("settled", "--node", typo, "--version", OLD_VERSION, **no_pods), "version", typo
        ),
    ]


def check_unready_apiserver_blocks() -> list[str]:
    return expect_failure(
        preflight(**{GET_READYZ: "[-]etcd failed: reason withheld"}), "apiserver", "etcd failed"
    )


def check_old_or_unready_kubelet_is_not_settled() -> list[str]:
    errors = expect_failure(settled(), "version", OLD_VERSION, NEW_VERSION)
    upgraded = node(NODE, version=NEW_VERSION)
    for target in (
        node(NODE, version=NEW_VERSION, ready=False),
        *without_conditions(upgraded),
        node(NODE, version=""),
        without(upgraded, "status.nodeInfo"),
    ):
        result = settled(**{GET_NODES: items(target)})
        errors.extend(expect_failure(result, "version", NODE, NEW_VERSION))
    # An unset variable in the caller must not match an unknown version.
    unset = gate(
        "settled", "--node", NODE, "--version", "", **{GET_NODES: items(node(NODE, version=""))}
    )
    errors.extend(expect_failure(unset, "version", NODE))
    return errors


def check_settled_ignores_other_nodes() -> list[str]:
    errors = []
    for new in without_conditions(node(OTHER_NODE, version="")):
        nodes = items(node(NODE, version=NEW_VERSION), new)
        errors.extend(expect_pass(settled(**{GET_NODES: nodes})))
    return errors


def check_unready_daemonset_pod_is_not_settled() -> list[str]:
    errors = []
    upgraded = {GET_NODES: items(node(NODE, version=NEW_VERSION, cordoned=True))}
    pending = pod("svclb-traefik-x", namespace="kube-system", owner="DaemonSet", phase="Pending")
    for svclb in (
        pod("svclb-traefik-x", namespace="kube-system", owner="DaemonSet", ready=False),
        *without_conditions(pending),
    ):
        result = settled(**upgraded, **{get_pods(NODE): items(svclb)})
        errors.extend(expect_failure(result, "daemonsets", "svclb-traefik-x"))
    return errors


def check_upgraded_node_is_settled() -> list[str]:
    return expect_pass(
        settled(
            **{
                # Still cordoned: the role uncordons only after this passes.
                GET_NODES: items(node(NODE, version=NEW_VERSION, cordoned=True)),
                get_pods(NODE): items(
                    pod("svclb-traefik-x", owner="DaemonSet"),
                    # The kubelet leaves no conditions on a pod it refused to run.
                    without(
                        pod("evicted-daemon", owner="DaemonSet", phase="Failed"),
                        "status.conditions",
                    ),
                    pod("web-0", ready=False),
                    without(
                        without(pod("bare", ready=False), "metadata.ownerReferences"),
                        "metadata.labels",
                    ),
                ),
            }
        )
    )


def check_missing_data_never_passes() -> list[str]:
    volume_calls = (GET_CRD, GET_VOLUMES)
    calls = {
        preflight: (GET_NODES, GET_READYZ, *volume_calls, GET_BUDGETS, get_pods(NODE)),
        settled: (GET_NODES, get_pods(NODE)),
        volumes: volume_calls,
    }
    errors = []
    for run, commands in calls.items():
        for command in commands:
            errors.extend(expect_no_answer(run(**{command: None}), command))
            if command.endswith("-o json"):
                for garbage in ("Warning: not json", "{}"):
                    errors.extend(expect_no_answer(run(**{command: garbage}), command))
    return errors


def check_malformed_items_never_pass() -> list[str]:
    """Each item gives exit 2 and a message that says what is wrong with it."""

    def expression(**fields: object) -> dict:
        return budget("b", {"matchExpressions": [{"key": "app", **fields}]})

    degraded = volume("pvc-rebuilding", "attached", "degraded")
    daemon = pod("svclb-traefik-x", owner="DaemonSet", ready=False)
    ownerless = copy.deepcopy(daemon)
    del ownerless["metadata"]["ownerReferences"][0]["kind"]
    upgraded = node(NODE, version=NEW_VERSION)
    web_budget = budget("b", {"matchLabels": {"app": "web"}})
    pods = get_pods(NODE)
    values = "spec.selector.matchExpressions[].values"
    cases = (
        (volumes, GET_VOLUMES, without(degraded, "status.state"), "status.state is missing"),
        (preflight, GET_VOLUMES, without(degraded, "status.state"), "status.state is missing"),
        (
            volumes,
            GET_VOLUMES,
            without(degraded, "status.robustness"),
            "status.robustness is missing",
        ),
        (volumes, GET_VOLUMES, {}, "metadata.name is missing"),
        (volumes, GET_VOLUMES, None, "metadata.name is missing"),
        (settled, pods, without(daemon, "spec.nodeName"), "spec.nodeName is missing"),
        (preflight, pods, without(daemon, "spec.nodeName"), "spec.nodeName is missing"),
        (settled, pods, without(daemon, "metadata.name"), "metadata.name is missing"),
        (settled, pods, without(daemon, "status.phase"), "status.phase is missing"),
        (
            settled,
            pods,
            replaced(daemon, "status.conditions", "Ready"),
            "status.conditions is not of type list",
        ),
        (settled, pods, ownerless, "metadata.ownerReferences[].kind is missing"),
        (
            settled,
            pods,
            replaced(daemon, "metadata.ownerReferences", ""),
            "metadata.ownerReferences is not of type list",
        ),
        (
            preflight,
            pods,
            replaced(daemon, "metadata.labels", ""),
            "metadata.labels is not of type dict",
        ),
        (
            preflight,
            pods,
            replaced(daemon, "metadata.labels", {"app": None}),
            "metadata.labels has a value that is not a string",
        ),
        (preflight, GET_NODES, without(node(NODE), "metadata.name"), "metadata.name is missing"),
        (
            preflight,
            GET_NODES,
            replaced(node(NODE), "spec.unschedulable", ""),
            "spec.unschedulable is not of type bool",
        ),
        (settled, GET_NODES, without(upgraded, "metadata.name"), "metadata.name is missing"),
        (
            preflight,
            GET_NODES,
            replaced(node(NODE), "status.conditions", "Ready"),
            "status.conditions is not of type list",
        ),
        (
            settled,
            GET_NODES,
            replaced(upgraded, "status.conditions", "Ready"),
            "status.conditions is not of type list",
        ),
        (
            settled,
            GET_NODES,
            replaced(upgraded, "status.nodeInfo.kubeletVersion", 1),
            "status.nodeInfo.kubeletVersion is not of type str",
        ),
        (
            preflight,
            GET_BUDGETS,
            without(web_budget, "metadata.namespace"),
            "metadata.namespace is missing",
        ),
        (preflight, GET_BUDGETS, without(web_budget, "spec"), "spec is missing"),
        (
            preflight,
            GET_BUDGETS,
            replaced(web_budget, "status.disruptionsAllowed", True),
            "status.disruptionsAllowed is not of type int",
        ),
        (
            preflight,
            GET_BUDGETS,
            replaced(web_budget, "spec.selector", ""),
            "spec.selector is not of type dict",
        ),
        (
            preflight,
            GET_BUDGETS,
            budget("b", {"matchLabels": ""}),
            "spec.selector.matchLabels is not of type dict",
        ),
        (
            preflight,
            GET_BUDGETS,
            budget("b", {"matchLabels": {"app": None}}),
            "spec.selector.matchLabels has a value that is not a string",
        ),
        (
            preflight,
            GET_BUDGETS,
            budget("b", {"matchExpressions": ""}),
            "spec.selector.matchExpressions is not of type list",
        ),
        (
            preflight,
            GET_BUDGETS,
            expression(values=["web"]),
            "spec.selector.matchExpressions[].operator is missing",
        ),
        (
            preflight,
            GET_BUDGETS,
            expression(operator="Near", values=["web"]),
            "unknown label selector operator 'Near'",
        ),
        (preflight, GET_BUDGETS, expression(operator="In"), f"{values} is empty for In"),
        (preflight, GET_BUDGETS, expression(operator="In", values=[]), f"{values} is empty for In"),
        (
            preflight,
            GET_BUDGETS,
            expression(operator="NotIn", values=[]),
            f"{values} is empty for NotIn",
        ),
        (
            preflight,
            GET_BUDGETS,
            expression(operator="In", values=[None]),
            f"{values} has a value that is not a string",
        ),
        (
            preflight,
            GET_BUDGETS,
            expression(operator="Exists", values=["web"]),
            f"{values} is not empty for Exists",
        ),
        (
            preflight,
            GET_BUDGETS,
            expression(operator="DoesNotExist", values=["web"]),
            f"{values} is not empty for DoesNotExist",
        ),
    )
    errors = []
    for run, command, item, diagnosis in cases:
        # A sound pod, so that a budget's selector has something to match.
        overrides = {pods: items(pod("web-0", labels={"app": "web"})), command: items(item)}
        if run is settled and command != GET_NODES:
            overrides[GET_NODES] = items(upgraded)
        result = run(**overrides)
        found = expect_no_answer(result, command)
        # The command itself contains "spec.nodeName", so it must not count.
        if diagnosis not in result.stderr.replace(command, ""):
            found.append(f"not in stderr: {result.stderr.strip()}")
        errors.extend(f"{run.__name__}, {diagnosis}: {error}" for error in found)
    return errors


def main() -> int:
    checks = {
        "T1 an exhausted budget on the node blocks": check_exhausted_budget_blocks(),
        "T2 a budget whose pod is elsewhere is ignored": check_budget_of_another_node_is_ignored(),
        "T3 Longhorn's own budgets are ignored": check_longhorn_budget_is_ignored(),
        "T4 an expression-only budget blocks": check_expression_budget_blocks(),
        "T4 a budget selects as Kubernetes does": check_budget_selects_as_kubernetes_does(),
        "T5 a rebuilding volume blocks": check_rebuilding_volume_blocks(),
        "T6 detached volumes are ignored": check_detached_volume_is_ignored(),
        "T6 a cluster without Longhorn passes": check_cluster_without_longhorn_passes(),
        "T7 another node being out blocks": check_other_node_out_blocks(),
        "T7 preflight ignores what it does not read": (
            check_preflight_ignores_what_it_does_not_read()
        ),
        "T7 a node that does not exist blocks": check_unknown_node_blocks(),
        "T7 an API server that is not ready blocks": check_unready_apiserver_blocks(),
        "T8 an old or NotReady kubelet is not settled": (
            check_old_or_unready_kubelet_is_not_settled()
        ),
        "T8 other nodes do not matter to settled": check_settled_ignores_other_nodes(),
        "T9 an unready DaemonSet pod is not settled": check_unready_daemonset_pod_is_not_settled(),
        "T9 an upgraded node is settled": check_upgraded_node_is_settled(),
        "T10 missing data never passes": check_missing_data_never_passes(),
        "T10 a malformed item never passes": check_malformed_items_never_pass(),
    }
    failed = False
    for name, errors in checks.items():
        for error in errors:
            print(f"{name}: {error}", file=sys.stderr)
            failed = True
    if failed:
        return 1
    print("upgrade gate ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
