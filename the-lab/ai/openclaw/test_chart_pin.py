#!/usr/bin/env python3
"""Assert OpenClaw renders refuse a chart that differs from the pin.

The tests here render against a local checkout of the openclaw chart,
while Argo CD pulls the version pinned in Chart.yaml. When the two
differ, a values change is tested against one chart and deployed with
another. So render() must stop unless the checkout is the pinned version.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from test_state_pvc_backup_labels import check_pin, dep_version, local_dep_version

WRAPPER = """\
apiVersion: v2
name: wrapper
version: 0.0.0
dependencies:
  - name: other
    version: 9.9.9
    repository: https://example.invalid/
  - name: openclaw
    version: 1.2.3
    repository: https://example.invalid/
"""


def main() -> int:
    version = dep_version(WRAPPER, "openclaw")
    if version != "1.2.3":
        print("openclaw dependency version:", version, file=sys.stderr)
        return 1

    # YAML quoting and comments do not change the local chart version.
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "Chart.yaml").write_text(
            'version: "1.2.3" # chart release\nappVersion: 9.9.9\n'
        )
        check_pin(version, local_dep_version(Path(tmp)))

    try:
        check_pin("0.6.0", "0.7.0")
    except SystemExit as refusal:
        message = str(refusal)
    else:
        print("check_pin accepted chart 0.7.0 for pin 0.6.0", file=sys.stderr)
        return 1
    if "0.6.0" not in message or "0.7.0" not in message:
        print("check_pin must name both versions:", message, file=sys.stderr)
        return 1

    check_pin("0.6.0", "0.6.0")

    print("chart pin ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
