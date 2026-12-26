#!/usr/bin/env python3
"""Guard the etcd snapshot alerts and the metric path they depend on.

Two control-plane nodes once shipped no etcd snapshot to the NAS for 72 days
and nothing reported it. The alerts exist to make that loud, so the ways they
can go quiet are what this file checks:

- The sync script reports through a node-exporter textfile metric.
  values.yaml repeats the chart's default node-exporter flags to add the
  textfile one (lists replace on merge). A chart bump that changes the
  defaults leaves our copy stale (C1), and a path edited in one place only
  points node-exporter at a directory the script does not write to (C2).
- A node that never reported has no series at all. A rule that only compares
  ages stays silent for it, which is the failure we had (R1).
- A threshold in the wrong unit, a lost role filter, or a counter reset read
  as "no snapshots" turn the alerts into noise or silence (R2 to R5).

The rules run in vmalert-tool, started with Docker, in the version of
vmalert that the rendered chart deploys.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from test_dropped_metrics import LAB_DIR, build_chart, find_doc, render, top_value

NODE_EXPORTER = "monitoring-system-prometheus-node-exporter"
RULE = "etcd-snapshot-alerts"
TEXTFILE_FLAG = "--collector.textfile.directory="
ROLE_DIR = LAB_DIR.parent / "src/roles/k3s_install"
SYNC_SCRIPT = ROLE_DIR / "files/sync-etcd-snapshots.sh"
ROLE_VARS = ROLE_DIR / "vars/main.yml"

# vmalert-tool starts its clock on 2000-01-01, not at 0. A timestamp gauge
# counted from 0 would be thirty years stale at every evaluation.
T0 = 946684800
SIX_HOURS = 6 * 3600
SYNC_METRIC = "homelab_etcd_snapshot_sync_last_success_timestamp_seconds"
SAVE_COUNTER = "k3s_etcd_snapshot_save_duration_seconds_count"

# The whole Slack message: the receiver for warnings prints the summary only.
SYNC_SUMMARY = (
    "No etcd snapshot of {node} reached the NAS in the last 13 hours. "
    "See /var/log/etcd-snapshot-sync.log on the node."
)
SAVE_SUMMARY = (
    "k3s saved no etcd snapshot on {node} in the last 13 hours. "
    "See journalctl -u k3s on the node."
)


def held(value: int | str, hours: int) -> str:
    """One sample a minute at `value` for `hours`, in promtool notation."""
    return f"{value}x{hours * 60 - 1}"


def etcd_node(node: str) -> str:
    return (
        f"      - series: 'kube_node_role{{node=\"{node}\",role=\"etcd\",pod=\"ksm-1\"}}'\n"
        f"        values: '{held(1, 48)}'\n"
    )


def series(selector: str, values: str) -> str:
    return f"      - series: '{selector}'\n        values: '{values}'\n"


def expect(time: str, alert: str, summary: str, nodes: list[str]) -> str:
    text = (
        f"      - eval_time: {time}\n"
        "        groupname: etcd-snapshots\n"
        f"        alertname: {alert}\n"
        "        exp_alerts:"
    )
    if not nodes:
        return text + " []\n"
    for node in nodes:
        text += (
            f"\n          - exp_labels: {{node: {node}, severity: warning}}\n"
            "            exp_annotations:\n"
            f"              summary: '{summary.format(node=node)}'"
        )
    return text + "\n"


def rule_tests() -> str:
    every_six_hours = " ".join(held(T0 + i * SIX_HOURS, 6) for i in range(8))
    return (
        "rule_files: [rules.yaml]\n"
        "evaluation_interval: 1m\n"
        "tests:\n"
        "  - name: sync to the NAS\n"
        "    interval: 1m\n"
        "    input_series:\n"
        + etcd_node("fresh")
        + etcd_node("stale")
        + etcd_node("never")
        + series('kube_node_role{node="fresh",role="control-plane",pod="ksm-1"}', held(1, 48))
        + series('kube_node_role{node="worker",role="worker",pod="ksm-1"}', held(1, 48))
        + series(f'{SYNC_METRIC}{{node="fresh",instance="10.0.0.1:9100"}}', every_six_hours)
        # Synced once, then every run failed: the file stays on the node's disk.
        + series(f'{SYNC_METRIC}{{node="stale",instance="10.0.0.2:9100"}}', held(T0, 48))
        + "    alert_rule_test:\n"
        + expect("12h", "EtcdSnapshotSyncStale", SYNC_SUMMARY, ["never"])
        + expect("14h", "EtcdSnapshotSyncStale", SYNC_SUMMARY, ["never", "stale"])
        + "  - name: snapshots taken by k3s\n"
        "    interval: 1m\n"
        "    input_series:\n"
        + etcd_node("fresh")
        + etcd_node("stuck")
        + etcd_node("restarted")
        + etcd_node("never")
        + series(
            f'{SAVE_COUNTER}{{job="kubelet",node="fresh",status="success"}}',
            " ".join(held(5 + i, 6) for i in range(8)),
        )
        # Saves once at hour 6, then only fails.
        + series(
            f'{SAVE_COUNTER}{{job="kubelet",node="stuck",status="success"}}',
            f"{held(5, 6)} {held(6, 42)}",
        )
        + series(
            f'{SAVE_COUNTER}{{job="kubelet",node="stuck",status="error"}}',
            f"{held(0, 12)} " + " ".join(held(1 + i, 6) for i in range(6)),
        )
        # k3s restarts at hour 12. Its counter is gone until the next save,
        # which starts it again at 1.
        + series(
            f'{SAVE_COUNTER}{{job="kubelet",node="restarted",status="success"}}',
            f"{held(130, 6)} {held(131, 6)} {held('_', 7)} "
            + " ".join(held(1 + i, 6) for i in range(4)),
        )
        + "    alert_rule_test:\n"
        + expect("17h30m", "K3sEtcdSnapshotStale", SAVE_SUMMARY, ["never"])
        + expect("30h", "K3sEtcdSnapshotStale", SAVE_SUMMARY, ["never", "stuck"])
    )


def container_args(doc: str) -> list[str]:
    lines = doc.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "args:")
    args = []
    for line in lines[start + 1 :]:
        if not line.strip().startswith("- "):
            break
        args.append(line.strip()[2:])
    return args


def check_flags(ours: list[str], defaults: list[str]) -> list[str]:
    errors = []
    for arg in defaults:
        if arg not in ours:
            errors.append(f"C1: node-exporter lost the chart's default flag {arg}")
    added = [arg for arg in ours if arg not in defaults]
    if len(added) != 1 or not added[0].startswith(TEXTFILE_FLAG):
        errors.append(f"C1: flags added to the chart's defaults: {added} (want only {TEXTFILE_FLAG}…)")
    return errors


def check_textfile_directory(doc: str, args: list[str]) -> list[str]:
    flags = [arg for arg in args if arg.startswith(TEXTFILE_FLAG)]
    if not flags:
        return [f"C2: node-exporter runs without {TEXTFILE_FLAG}…, the sync metric is never read"]
    directory = flags[0][len(TEXTFILE_FLAG) :]
    mount = re.search(rf"- name: (\S+)\n\s+mountPath: {re.escape(directory)}\s*\n", doc)
    if mount is None:
        return [f"C2: node-exporter reads {directory}, which no volume is mounted at"]
    volume = re.search(
        rf"- name: {re.escape(mount.group(1))}\n\s+hostPath:\n\s+path: (\S+)\n(?:\s+type: (\S+))?",
        doc,
    )
    if volume is None:
        return [f"C2: volume {mount.group(1)} at {directory} is not a host path"]
    errors = []
    host_path, kind = volume.group(1), volume.group(2)
    if kind != "DirectoryOrCreate":
        errors.append(
            f"C2: host path {host_path} has type {kind}; a node without the directory "
            "would raise NodeTextFileCollectorScrapeError"
        )
    written = re.search(r"NODE_EXPORTER_TEXTFILE_DIR:-([^}]+)\}", SYNC_SCRIPT.read_text())
    if written is None:
        errors.append(f"C2: {SYNC_SCRIPT.name} no longer has a default textfile directory")
    elif written.group(1) != host_path:
        errors.append(
            f"C2: the sync script writes to {written.group(1)}, node-exporter reads {host_path}"
        )
    created = re.search(r"^node_exporter_textfile_dir:\s*(\S+)\s*$", ROLE_VARS.read_text(), re.M)
    if created is None:
        errors.append("C2: the k3s_install role no longer sets node_exporter_textfile_dir")
    elif created.group(1) != host_path:
        errors.append(
            f"C2: the k3s_install role creates {created.group(1)}, node-exporter reads {host_path}"
        )
    return errors


def vmalert_tool_image(docs: list[str]) -> str | None:
    """vmalert-tool in the version of vmalert that the chart deploys."""
    for doc in docs:
        tag = re.search(r"^  image:\n    tag: (\S+)$", doc, flags=re.M)
        if top_value(doc, "kind") == "VMAlert" and tag:
            return f"victoriametrics/vmalert-tool:{tag.group(1)}"
    return None


def rule_groups(doc: str) -> str:
    """The rule's spec as a vmalert rule file."""
    lines = doc.splitlines()
    start = lines.index("spec:")
    return "\n".join(line[2:] for line in lines[start + 1 :]) + "\n"


def check_rules(doc: str, image: str | None) -> list[str]:
    if image is None:
        return ["R: no VMAlert with an image tag is rendered, vmalert's version is unknown"]
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        (work / "rules.yaml").write_text(rule_groups(doc))
        (work / "test.yaml").write_text(rule_tests())
        try:
            result = subprocess.run(
                ["docker", "run", "--rm", "-v", f"{work}:/work:ro", "-w", "/work"]
                + [image, "unittest", "--files=/work/test.yaml"],
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            return ["R: docker is not installed, so the alert rules were not run"]
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()
        return [f"R: {image} unittest failed:\n{output}"]
    return []


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        ours_chart, defaults_chart = build_chart(Path(tmp))
        docs = render(ours_chart)
        default_docs = render(defaults_chart)

    errors: list[str] = []
    ours = find_doc(docs, "DaemonSet", NODE_EXPORTER)
    default = find_doc(default_docs, "DaemonSet", NODE_EXPORTER)
    if ours is None or default is None:
        errors.append(f"C1/C2: DaemonSet {NODE_EXPORTER} is not rendered")
    else:
        args = container_args(ours)
        errors += check_flags(args, container_args(default))
        errors += check_textfile_directory(ours, args)

    rule = find_doc(docs, "PrometheusRule", RULE)
    if rule is None:
        errors.append(f"R: PrometheusRule {RULE} is not rendered")
    else:
        errors += check_rules(rule, vmalert_tool_image(docs))

    if errors:
        print("\n".join(errors), file=sys.stderr)
        print("etcd snapshot alerts failed", file=sys.stderr)
        return 1
    print("etcd snapshot alerts ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
