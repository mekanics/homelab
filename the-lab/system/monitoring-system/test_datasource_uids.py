#!/usr/bin/env python3
"""Check that provisioned Grafana datasources keep the uid Grafana stored.

Grafana finds a provisioned datasource by name, then updates it by uid. When
the uid in the file differs from the one in its database, the update fails
with "data source not found". A new pod survives that, because the sidecar
writes the file after Grafana is up. A restarted container finds the file at
startup and exits, every time.

Two edits bring that back without any error at sync time:

- A chart bump renames the values key that pins the Alertmanager uid, and
  the chart default (Alertmanager) returns.
- Someone gives an existing datasource a nicer uid.

InfluxDB is not checked: its definition is in a SealedSecret.

Needs helm and network access. Run it before a chart bump merges.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

from test_dropped_metrics import build_chart, find_doc, render

CONFIG = "monitoring-system-vm-grafana-ds"
# From GET /api/datasources on the live Grafana. A file may leave the uid
# out, Grafana then keeps the stored one.
STORED_UIDS = {
    "Alertmanager": "alertmanager",
    "Loki": "P8E80F9AEF21F6940",
    "Prometheus": "prometheus",
    "Sun and Moon": "P64382691D9610877",
}


def datasource_uids(doc: str) -> dict[str, str | None]:
    """Return {name: uid, or None when the file sets none}."""
    _, _, items = doc.partition("datasources:")
    first = re.search(r"^( +)- ", items, flags=re.M)
    if first is None:
        return {}
    # Match the indent exactly: a nested list, such as Loki's derivedFields,
    # has its own dashes and names.
    indent = first.group(1)
    found: dict[str, str | None] = {}
    for item in re.split(rf"^{indent}- ", items, flags=re.M)[1:]:
        fields = dict(re.findall(rf"^(?:{indent}  )?(name|uid): *(.+?) *$", item, flags=re.M))
        found[fields["name"]] = fields.get("uid")
    return found


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        chart, _ = build_chart(Path(tmp))
        doc = find_doc(render(chart), "ConfigMap", CONFIG)

    errors: list[str] = []
    if doc is None:
        errors.append(f"ConfigMap {CONFIG} is not rendered")
    else:
        uids = datasource_uids(doc)
        for name, stored in STORED_UIDS.items():
            if name not in uids:
                errors.append(f"{name} is not provisioned; if that is intended, remove it here")
            elif uids[name] not in (None, stored):
                errors.append(f"{name} has uid {uids[name]}, Grafana stored {stored}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        print("grafana datasource uids failed", file=sys.stderr)
        return 1
    print("grafana datasource uids ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
