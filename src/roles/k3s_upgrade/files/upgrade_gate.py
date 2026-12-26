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
from collections.abc import Callable

LONGHORN_NAMESPACE = "longhorn-system"
FINISHED_PHASES = ("Succeeded", "Failed")
KUBECTL_TIMEOUT_SECONDS = 60

Check = tuple[str, Callable[[], list[str]]]


class NoAnswer(Exception):
    """A kubectl call failed or returned something the gate cannot read."""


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


def kubectl_list(*args: str) -> dict:
    args = (*args, "-o", "json")
    output = kubectl(*args)
    try:
        document = json.loads(output)
    except ValueError as error:
        raise NoAnswer(f"kubectl {shlex.join(args)}: output is not JSON: {error}") from error
    if not isinstance(document, dict) or not isinstance(document.get("items"), list):
        raise NoAnswer(f"kubectl {shlex.join(args)}: output is not a list of objects")
    return document


def get_nodes() -> dict:
    return kubectl_list("get", "nodes")


def get_pods(node: str) -> dict:
    return kubectl_list(
        "get", "pods", "--all-namespaces", "--field-selector", f"spec.nodeName={node}"
    )


def is_ready(item: dict) -> bool:
    """Whether a node or a pod reports the Ready condition as True."""
    conditions = item.get("status", {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def find_node(nodes: dict, name: str) -> dict | None:
    return next((node for node in nodes["items"] if node["metadata"]["name"] == name), None)


def kubelet_version(node: dict) -> str | None:
    return node.get("status", {}).get("nodeInfo", {}).get("kubeletVersion")


def qualified_name(item: dict) -> str:
    return f"{item['metadata']['namespace']}/{item['metadata']['name']}"


def running_pods(pods: dict, node: str) -> list[dict]:
    """The pods on the node that have not run to completion."""
    return [
        pod
        for pod in pods["items"]
        if pod["spec"].get("nodeName") == node
        and pod.get("status", {}).get("phase") not in FINISHED_PHASES
    ]


def expression_matches(expression: dict, labels: dict) -> bool:
    key, operator = expression["key"], expression["operator"]
    values = expression.get("values") or []
    if operator == "In":
        return key in labels and labels[key] in values
    if operator == "NotIn":
        # As in Kubernetes, a pod without the label matches.
        return key not in labels or labels[key] not in values
    if operator == "Exists":
        return key in labels
    if operator == "DoesNotExist":
        return key not in labels
    raise NoAnswer(f"unknown label selector operator {operator!r}")


def selector_matches(selector: dict | None, labels: dict) -> bool:
    if selector is None:
        # In policy/v1 a missing selector selects nothing, an empty one everything.
        return False
    match_labels = selector.get("matchLabels") or {}
    expressions = selector.get("matchExpressions") or []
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
        if node.get("spec", {}).get("unschedulable"):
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
        if pdb.get("status", {}).get("disruptionsAllowed", 0) > 0:
            continue
        for pod in running_pods(pods, node):
            if pod["metadata"]["namespace"] == namespace and selector_matches(
                pdb["spec"].get("selector"), pod["metadata"].get("labels") or {}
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
        status = volume.get("status", {})
        if status.get("state") == "attached" and status.get("robustness") != "healthy":
            problems.append(f"{volume['metadata']['name']} is {status.get('robustness')}")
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
        if any(o.get("kind") == "DaemonSet" for o in pod["metadata"].get("ownerReferences") or [])
        and not is_ready(pod)
    ]


def check_nodes(node: str) -> list[str]:
    nodes = get_nodes()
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
        kubectl_list("get", "volumes.longhorn.io", "--namespace", LONGHORN_NAMESPACE)
    )


def check_budgets(node: str) -> list[str]:
    pdbs = kubectl_list("get", "poddisruptionbudgets", "--all-namespaces")
    return blocking_budgets(pdbs, get_pods(node), node)


def check_version(node: str, version: str) -> list[str]:
    nodes = get_nodes()
    if node_at_version(nodes, node, version):
        return []
    found = find_node(nodes, node)
    if found is None:
        return [f"{node} is not in the cluster"]
    state = "Ready" if is_ready(found) else "not Ready"
    return [f"{node} is {state} on {kubelet_version(found)}, want Ready on {version}"]


def check_daemonsets(node: str) -> list[str]:
    return unready_daemonset_pods(get_pods(node), node)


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
