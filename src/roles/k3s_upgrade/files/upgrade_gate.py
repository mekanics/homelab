#!/usr/bin/env python3
"""Decide from live cluster state whether a k3s node upgrade may proceed.

    upgrade_gate.py preflight --node <name>                      may it be drained?
    upgrade_gate.py settled --node <name> --version <version>    is it back?
    upgrade_gate.py volumes                                      is storage healthy?

Exit 0: every check passed. Exit 1: at least one check failed, one line per
failure on stderr. Exit 2: kubectl gave no usable answer; the gate never passes
on missing data.

KUBECTL overrides the kubectl command (default "k3s kubectl").
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable

LONGHORN_NAMESPACE = "longhorn-system"
FINISHED_PHASES = ("Succeeded", "Failed")
KUBECTL_TIMEOUT_SECONDS = 60
SELECTOR_OPERATORS = ("In", "NotIn", "Exists", "DoesNotExist")

Check = tuple[str, Callable[[], list[str]]]


class NoAnswer(Exception):
    """A kubectl call failed or returned something the gate cannot read."""


class Malformed(Exception):
    """An object lacks a field the gate decides on, or holds nonsense in it."""


def kubectl(*args: str) -> str:
    command = [*shlex.split(os.environ.get("KUBECTL") or "k3s kubectl"), *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NoAnswer(f"{shlex.join(command)}: {error}") from error
    if result.returncode != 0:
        raise NoAnswer(
            f"{shlex.join(command)}: exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout


def kubectl_list(validate: Callable[[dict], None], *args: str) -> dict:
    """The parsed list, once `validate` has accepted every item in it."""
    args = (*args, "-o", "json")
    output = kubectl(*args)
    try:
        document = json.loads(output)
    except ValueError as error:
        raise NoAnswer(f"kubectl {shlex.join(args)}: output is not JSON: {error}") from error
    if not isinstance(document, dict) or not isinstance(document.get("items"), list):
        raise NoAnswer(f"kubectl {shlex.join(args)}: output is not a list of objects")
    for index, item in enumerate(document["items"]):
        try:
            validate(item)
        except Malformed as error:
            raise NoAnswer(
                f"kubectl {shlex.join(args)}: item {index} ({describe(item)}): {error}"
            ) from error
    return document


def field(item: object, path: str, kind: type, *, optional: bool = False, within: str = ""):
    """The value at a dotted path, which must be of type `kind`.

    An absent or null value is Malformed, or the empty `kind` if the field is
    optional. `within` is where the item itself sits, for messages.
    """
    value = item
    for key in path.split("."):
        if value is None:
            break
        if not isinstance(value, dict):
            raise Malformed(f"{within}{path} cannot be read")
        value = value.get(key)
    if value is None and optional:
        return kind()
    if value is None or (value == "" and kind is str and not optional):
        raise Malformed(f"{within}{path} is missing")
    # Not isinstance: a bool is an int to Python.
    if type(value) is not kind:
        raise Malformed(f"{within}{path} is not of type {kind.__name__}")
    return value


def require_strings(values: Iterable[object], path: str) -> None:
    if not all(isinstance(value, str) for value in values):
        raise Malformed(f"{path} has a value that is not a string")


def describe(item: object) -> str:
    try:
        return field(item, "metadata.name", str)
    except Malformed:
        return "unnamed"


# Each validator covers only what its gate reads: a new node or pod has an
# incomplete status, and that must not stop a gate that does not look at it.


def validate_conditions(item: dict) -> None:
    for condition in field(item, "status.conditions", list, optional=True):
        field(condition, "type", str, within="status.conditions[].")
        field(condition, "status", str, within="status.conditions[].")


def validate_node_availability(node: dict) -> None:
    field(node, "metadata.name", str)
    field(node, "spec.unschedulable", bool, optional=True)
    validate_conditions(node)


def validate_node_version(node: dict, target: str) -> None:
    if field(node, "metadata.name", str) == target:
        field(node, "status.nodeInfo.kubeletVersion", str, optional=True)
        validate_conditions(node)


def validate_pod(pod: dict) -> None:
    for path in ("metadata.name", "metadata.namespace", "spec.nodeName", "status.phase"):
        field(pod, path, str)


def validate_pod_labels(pod: dict) -> None:
    validate_pod(pod)
    require_strings(
        field(pod, "metadata.labels", dict, optional=True).values(), "metadata.labels"
    )


def validate_pod_readiness(pod: dict) -> None:
    validate_pod(pod)
    for owner in field(pod, "metadata.ownerReferences", list, optional=True):
        field(owner, "kind", str, within="metadata.ownerReferences[].")
    if is_daemon(pod) and not is_finished(pod):
        validate_conditions(pod)


def validate_budget(pdb: dict) -> None:
    field(pdb, "metadata.name", str)
    field(pdb, "metadata.namespace", str)
    field(pdb, "status.disruptionsAllowed", int, optional=True)
    field(pdb, "spec", dict)
    field(pdb, "spec.selector", dict, optional=True)
    match_labels = field(pdb, "spec.selector.matchLabels", dict, optional=True)
    require_strings(match_labels.values(), "spec.selector.matchLabels")
    for expression in field(pdb, "spec.selector.matchExpressions", list, optional=True):
        validate_expression(expression, "spec.selector.matchExpressions[].")


def validate_expression(expression: dict, within: str) -> None:
    field(expression, "key", str, within=within)
    operator = field(expression, "operator", str, within=within)
    if operator not in SELECTOR_OPERATORS:
        raise Malformed(f"unknown label selector operator {operator!r}")
    values = field(expression, "values", list, optional=True, within=within)
    require_strings(values, f"{within}values")
    if operator in ("In", "NotIn") and not values:
        raise Malformed(f"{within}values is empty for {operator}")
    if operator in ("Exists", "DoesNotExist") and values:
        raise Malformed(f"{within}values is not empty for {operator}")


def validate_volume(volume: dict) -> None:
    field(volume, "metadata.name", str)
    if field(volume, "status.state", str) == "attached":
        field(volume, "status.robustness", str)


def get_nodes(validate: Callable[[dict], None]) -> dict:
    return kubectl_list(validate, "get", "nodes")


def get_pods(validate: Callable[[dict], None], node: str) -> dict:
    return kubectl_list(
        validate, "get", "pods", "--all-namespaces", "--field-selector", f"spec.nodeName={node}"
    )


def is_ready(item: dict) -> bool:
    """Whether a node or a pod reports the Ready condition as True."""
    return any(
        condition["type"] == "Ready" and condition["status"] == "True"
        for condition in field(item, "status.conditions", list, optional=True)
    )


def is_finished(pod: dict) -> bool:
    return pod["status"]["phase"] in FINISHED_PHASES


def is_daemon(pod: dict) -> bool:
    owners = field(pod, "metadata.ownerReferences", list, optional=True)
    return any(owner["kind"] == "DaemonSet" for owner in owners)


def find_node(nodes: dict, name: str) -> dict | None:
    return next((node for node in nodes["items"] if node["metadata"]["name"] == name), None)


def kubelet_version(node: dict) -> str | None:
    """The version the node reports; None, never "", if it reports none yet."""
    return field(node, "status.nodeInfo.kubeletVersion", str, optional=True) or None


def qualified_name(item: dict) -> str:
    return f"{item['metadata']['namespace']}/{item['metadata']['name']}"


def running_pods(pods: dict, node: str) -> list[dict]:
    """The pods on the node that have not run to completion."""
    return [
        pod
        for pod in pods["items"]
        if pod["spec"]["nodeName"] == node and not is_finished(pod)
    ]


def expression_matches(expression: dict, labels: dict) -> bool:
    key, operator = expression["key"], expression["operator"]
    if operator == "In":
        return key in labels and labels[key] in expression["values"]
    if operator == "NotIn":
        # As in Kubernetes, a pod without the label matches.
        return key not in labels or labels[key] not in expression["values"]
    if operator == "Exists":
        return key in labels
    return key not in labels


def selector_matches(selector: dict | None, labels: dict) -> bool:
    """Whether the selector matches; none matches nothing, an empty one everything."""
    if selector is None:
        return False
    match_labels = field(selector, "matchLabels", dict, optional=True)
    expressions = field(selector, "matchExpressions", list, optional=True)
    return all(labels.get(key) == value for key, value in match_labels.items()) and all(
        expression_matches(expression, labels) for expression in expressions
    )


def unready_nodes(nodes: dict) -> list[str]:
    """One line per reason a node is out: NotReady, cordoned, or both."""
    problems = []
    for node in nodes["items"]:
        name = node["metadata"]["name"]
        if not is_ready(node):
            problems.append(f"{name} is not Ready")
        if field(node, "spec.unschedulable", bool, optional=True):
            problems.append(f"{name} is cordoned")
    return problems


def blocking_budgets(pdbs: dict, pods: dict, node: str) -> list[str]:
    """One line per pod on the node that a disruption budget keeps from eviction."""
    problems = []
    for pdb in pdbs["items"]:
        namespace = pdb["metadata"]["namespace"]
        # Longhorn removes its own budgets when the node is cordoned.
        if namespace == LONGHORN_NAMESPACE:
            continue
        if field(pdb, "status.disruptionsAllowed", int, optional=True) > 0:
            continue
        for pod in running_pods(pods, node):
            if pod["metadata"]["namespace"] == namespace and selector_matches(
                pdb["spec"].get("selector"), field(pod, "metadata.labels", dict, optional=True)
            ):
                problems.append(
                    f"{qualified_name(pdb)} allows no disruption of {qualified_name(pod)}"
                )
    return problems


def unhealthy_volumes(volumes: dict) -> list[str]:
    """One line per attached volume that is not healthy.

    Detached volumes always report robustness "unknown", so they say nothing.
    """
    problems = []
    for volume in volumes["items"]:
        status = volume["status"]
        if status["state"] == "attached" and status["robustness"] != "healthy":
            problems.append(f"{volume['metadata']['name']} is {status['robustness']}")
    return problems


def node_at_version(nodes: dict, node: str, version: str) -> bool:
    """Whether the node is Ready and its kubelet runs exactly this version."""
    found = find_node(nodes, node)
    return found is not None and is_ready(found) and kubelet_version(found) == version


def unready_daemonset_pods(pods: dict, node: str) -> list[str]:
    """One line per DaemonSet pod on the node that is not Ready."""
    return [
        f"{qualified_name(pod)} is not Ready"
        for pod in running_pods(pods, node)
        if is_daemon(pod) and not is_ready(pod)
    ]


def check_nodes(node: str) -> list[str]:
    nodes = get_nodes(validate_node_availability)
    problems = unready_nodes(nodes)
    # A mistyped name has no pods, so every other check would pass.
    if find_node(nodes, node) is None:
        problems.append(f"{node} is not in the cluster")
    return problems


def check_apiserver() -> list[str]:
    answer = kubectl("get", "--raw", "/readyz").strip()
    return [] if answer == "ok" else [f"/readyz returned {answer!r}"]


def check_volumes() -> list[str]:
    crd = kubectl("get", "crd", "volumes.longhorn.io", "--ignore-not-found", "-o", "name")
    if not crd.strip():
        return []
    return unhealthy_volumes(
        kubectl_list(
            validate_volume, "get", "volumes.longhorn.io", "--namespace", LONGHORN_NAMESPACE
        )
    )


def check_budgets(node: str) -> list[str]:
    pdbs = kubectl_list(validate_budget, "get", "poddisruptionbudgets", "--all-namespaces")
    return blocking_budgets(pdbs, get_pods(validate_pod_labels, node), node)


def check_version(node: str, version: str) -> list[str]:
    nodes = get_nodes(lambda item: validate_node_version(item, node))
    if node_at_version(nodes, node, version):
        return []
    found = find_node(nodes, node)
    if found is None:
        return [f"{node} is not in the cluster"]
    state = "Ready" if is_ready(found) else "not Ready"
    current = kubelet_version(found) or "an unknown version"
    return [f"{node} is {state} on {current}, want Ready on {version}"]


def check_daemonsets(node: str) -> list[str]:
    return unready_daemonset_pods(get_pods(validate_pod_readiness, node), node)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Decide from live cluster state whether a k3s node upgrade may proceed."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight", help="may this node be drained?")
    preflight.add_argument("--node", required=True)
    settled = commands.add_parser("settled", help="is this node back on the new version?")
    settled.add_argument("--node", required=True)
    settled.add_argument("--version", required=True, help="k3s version, e.g. v1.34.1+k3s1")
    commands.add_parser("volumes", help="are all attached Longhorn volumes healthy?")
    return parser.parse_args()


def checks_for(args: argparse.Namespace) -> list[Check]:
    if args.command == "preflight":
        return [
            ("nodes", lambda: check_nodes(args.node)),
            ("apiserver", check_apiserver),
            ("volumes", check_volumes),
            ("budgets", lambda: check_budgets(args.node)),
        ]
    if args.command == "settled":
        return [
            ("version", lambda: check_version(args.node, args.version)),
            ("daemonsets", lambda: check_daemonsets(args.node)),
        ]
    return [("volumes", check_volumes)]


def main() -> int:
    failed = False
    try:
        for name, check in checks_for(parse_args()):
            for problem in check():
                print(f"{name}: {problem}", file=sys.stderr)
                failed = True
    except NoAnswer as error:
        print(f"no answer from the cluster: {error}", file=sys.stderr)
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
