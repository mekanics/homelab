#!/usr/bin/env python3
"""Guard the drop rule on the API server scrape.

The apiserver job writes more series than every other job together, and
most of them are never read. values.yaml drops those families before
storage. Three things can break that quietly:

- A chart bump renames the values key and the drop rule vanishes, so
  VictoriaMetrics fills up again (T1).
- Lists replace on merge, so values.yaml repeats the chart's default
  endpoint to attach the rule. A chart bump that changes the default
  auth, port or TLS leaves our copy stale, and the scrape goes down (T2).
- A wider regex, or an upstream rule or dashboard that starts reading a
  dropped family, turns an alert or a panel silent (T3).

Most alert rules and dashboards are not in `helm template` output: the
sync-job downloads them from upstream main/master on every deploy, and
the rendered chart only carries their URLs. T3 therefore downloads every
enabled URL and scans it, together with the rendered rules, the rendered
dashboard ConfigMaps and the repo's own YAML and JSON.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helmcli import helm  # noqa: E402

CHART_DIR = Path(__file__).resolve().parent
LAB_DIR = CHART_DIR.parents[1]
RELEASE = "monitoring-system"
SCRAPE = "monitoring-system-vm-kube-api-server"
SYNC_CONFIG = "monitoring-system-vm-sync-job-config"
# The chart's own name settings, without our overrides, so the default
# render yields the same resource name.
DEFAULT_VALUES = (
    "victoria-metrics-k8s-stack:\n"
    "  argocdReleaseOverride: monitoring-system\n"
    "  nameOverride: vm\n"
)

MUST_DROP = ["etcd_request_duration_seconds_bucket", "apiserver_watch_events_sizes_bucket"]
# apiserver_request_duration_seconds_* is read by a dashboard.
MUST_KEEP = ["apiserver_request_total", "apiserver_request_duration_seconds_bucket"]
# Every apiserver rule upstream reads this; a scan that never sees it
# downloaded nothing useful.
CANARY = "apiserver_request_total"

METRIC_TOKEN = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
# A backslash escape such as \n inside an embedded JSON string would
# glue its letter onto the next metric name.
ESCAPE = re.compile(r"\\.")


def build_chart(work: Path) -> tuple[Path, Path]:
    """Return (our chart, a chart-defaults chart) with dependencies built."""
    ours = work / "ours"
    shutil.copytree(CHART_DIR, ours, ignore=shutil.ignore_patterns("__pycache__"))
    helm(
        ["dependency", "build", "--skip-refresh", str(ours)],
        check=True,
        capture_output=True,
        text=True,
    )
    defaults = work / "defaults"
    defaults.mkdir()
    shutil.copy(ours / "Chart.yaml", defaults / "Chart.yaml")
    shutil.copytree(ours / "charts", defaults / "charts")
    (defaults / "values.yaml").write_text(DEFAULT_VALUES)
    return ours, defaults


def render(chart: Path) -> list[str]:
    built = helm(
        ["template", RELEASE, str(chart), "--namespace", RELEASE],
        check=True,
        capture_output=True,
        text=True,
    )
    return [doc for doc in re.split(r"^---\s*$", built.stdout, flags=re.M) if doc.strip()]


def top_value(doc: str, key: str) -> str | None:
    match = re.search(rf"^{key}:\s*(\S+)\s*$", doc, flags=re.M)
    return match.group(1) if match else None


def doc_name(doc: str) -> str | None:
    match = re.search(r"^metadata:\s*\n(?:  .*\n)*?  name:\s*(\S+)", doc, flags=re.M)
    return match.group(1) if match else None


def labels(doc: str) -> dict[str, str]:
    lines = doc.splitlines()
    found: dict[str, str] = {}
    for i, line in enumerate(lines):
        if line.rstrip() != "  labels:":
            continue
        for label in lines[i + 1 :]:
            if not label.startswith("    "):
                break
            key, _, value = label.strip().partition(":")
            found[key] = value.strip().strip("\"'")
        break
    return found


def find_doc(docs: list[str], kind: str, name: str) -> str | None:
    for doc in docs:
        if top_value(doc, "kind") == kind and doc_name(doc) == name:
            return doc
    return None


def endpoints_block(doc: str) -> list[str]:
    lines = doc.splitlines()
    start = lines.index("  endpoints:")
    end = next(i for i in range(start, len(lines)) if lines[i].startswith("  jobLabel:"))
    return lines[start:end]


def split_relabels(block: list[str]) -> tuple[list[str], list[str]]:
    """Return (block without metricRelabelConfigs, the relabel lines)."""
    kept: list[str] = []
    relabels: list[str] = []
    inside = False
    for line in block:
        if line == "    metricRelabelConfigs:":
            inside = True
            continue
        if inside and (line.startswith("    - ") or line.startswith("      ")):
            relabels.append(line)
            continue
        inside = False
        kept.append(line)
    return kept, relabels


def unquote(value: str) -> str:
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    if value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    return value


def drop_regex(relabels: list[str]) -> str | None:
    items: list[list[str]] = []
    for line in relabels:
        if line.startswith("    - "):
            items.append([])
        if items:
            items[-1].append(line[6:])
    for item in items:
        text = "\n".join(item)
        regex = re.search(r"^regex:\s*(.+?)\s*$", text, flags=re.M)
        if (
            re.search(r"^action:\s*drop\s*$", text, flags=re.M)
            and re.search(r"__name__", text)
            and regex
        ):
            return unquote(regex.group(1))
    return None


def check_regex(regex: str | None) -> list[str]:
    if regex is None:
        return [f"T1: scrape {SCRAPE} has no drop rule on __name__ in its endpoint"]
    try:
        re.compile(regex)
    except re.error as err:
        return [f"T1: drop regex {regex!r} does not compile: {err}"]
    errors = []
    for name in MUST_DROP:
        if not re.fullmatch(regex, name):
            errors.append(f"T1: drop regex does not match {name}, which it must drop")
    for name in MUST_KEEP:
        if re.fullmatch(regex, name):
            errors.append(f"T1: drop regex matches {name}, which a consumer reads")
    return errors


def check_endpoint(ours: list[str], defaults: list[str]) -> list[str]:
    if ours == defaults:
        return []
    return [
        "T2: endpoint of "
        + SCRAPE
        + " differs from the chart default (metricRelabelConfigs removed).\n"
        + "--- ours\n"
        + "\n".join(ours)
        + "\n--- chart default\n"
        + "\n".join(defaults)
    ]


def enabled_urls(sync_config: str) -> list[str]:
    urls: list[str] = []
    lines = sync_config.splitlines()
    for i, line in enumerate(lines):
        if line.strip() != "sources:":
            continue
        indent = len(line) - len(line.lstrip())
        entries: list[dict[str, str]] = []
        for entry in lines[i + 1 :]:
            if entry.strip() and len(entry) - len(entry.lstrip()) <= indent:
                break
            stripped = entry.strip()
            if stripped.startswith("- "):
                entries.append({})
                stripped = stripped[2:]
            key, _, value = stripped.partition(":")
            if entries and key in ("enabled", "url"):
                entries[-1][key] = value.strip().strip("\"'")
        urls.extend(e["url"] for e in entries if "url" in e and e.get("enabled") != "false")
    return urls


def download(url: str) -> tuple[str, str | None, str]:
    result = subprocess.run(
        ["curl", "-fsS", "--max-time", "30", url], capture_output=True, text=True
    )
    if result.returncode != 0:
        return url, None, result.stderr.strip()
    return url, result.stdout, ""


def metric_names(text: str) -> set[str]:
    return set(METRIC_TOKEN.findall(ESCAPE.sub(" ", text)))


def rendered_consumers(docs: list[str]) -> dict[str, str]:
    found = {}
    for doc in docs:
        kind = top_value(doc, "kind")
        is_dashboard = kind == "ConfigMap" and "grafana_dashboard" in labels(doc)
        if kind in ("PrometheusRule", "VMRule") or is_dashboard:
            found[f"rendered {kind}/{doc_name(doc)}"] = doc
    return found


def repo_consumers() -> dict[str, str]:
    found = {}
    for pattern in ("*.yaml", "*.json"):
        for path in sorted(LAB_DIR.rglob(pattern)):
            found[str(path.relative_to(LAB_DIR.parent))] = path.read_text()
    return found


def check_consumers(regex: str | None, docs: list[str]) -> list[str]:
    if regex is None:
        return ["T3: consumers not checked, there is no drop regex (see T1)"]
    sync = find_doc(docs, "ConfigMap", SYNC_CONFIG)
    if sync is None:
        return [f"T3: ConfigMap {SYNC_CONFIG} is not rendered, upstream sources unknown"]
    urls = enabled_urls(sync)
    errors = []
    sources = {**rendered_consumers(docs), **repo_consumers()}
    downloaded = ""
    with ThreadPoolExecutor(max_workers=8) as pool:
        for url, body, err in pool.map(download, urls):
            if body is None:
                errors.append(f"T3: download failed for {url}: {err}")
                continue
            sources[url] = body
            downloaded += body
    if not urls:
        errors.append(f"T3: {SYNC_CONFIG} lists no enabled source URL")
    if CANARY not in metric_names(downloaded):
        errors.append(
            f"T3: {CANARY} not found in the {len(urls)} downloaded sources, "
            "so the scan read nothing useful"
        )
    for source, text in sources.items():
        for name in sorted(n for n in metric_names(text) if re.fullmatch(regex, n)):
            errors.append(f"T3: {source} reads {name}, which the drop regex discards")
    return errors


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        ours_chart, defaults_chart = build_chart(Path(tmp))
        docs = render(ours_chart)
        default_docs = render(defaults_chart)

    errors: list[str] = []
    ours = find_doc(docs, "VMServiceScrape", SCRAPE)
    default = find_doc(default_docs, "VMServiceScrape", SCRAPE)
    regex = None
    if ours is None or default is None:
        errors.append(f"T1/T2: VMServiceScrape {SCRAPE} is not rendered")
    else:
        kept, relabels = split_relabels(endpoints_block(ours))
        default_kept, _ = split_relabels(endpoints_block(default))
        regex = drop_regex(relabels)
        regex_errors = check_regex(regex)
        if any("does not compile" in e for e in regex_errors):
            regex = None
        errors += regex_errors
        errors += check_endpoint(kept, default_kept)
    errors += check_consumers(regex, docs)

    if errors:
        print("\n".join(errors), file=sys.stderr)
        print("monitoring dropped metrics failed", file=sys.stderr)
        return 1
    print("monitoring dropped metrics ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
