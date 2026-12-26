#!/usr/bin/env python3
"""Assert the OpenClaw pod sets no fsGroup.

With an fsGroup, kubelet walks every volume at mount and gives the group
access to the stores OpenClaw keeps private (client/, control/ and the
state root come back as 2770). OpenClaw narrows them again at start, but
drops log records until it has. Nothing needs the group: uid 1024 owns
the volumes.

The value that turns it off is `podSecurityContext.fsGroup: false`, not
null: Argo CD renders with Helm 4, which keeps the chart's fsGroup 1000
when the key is null. The rest of the chart's pod securityContext must
survive, so the seccomp profile is checked too.
"""

from __future__ import annotations

import json
import subprocess
import sys

from test_state_pvc_backup_labels import deployment_doc, render

SECCOMP_PROFILE = "RuntimeDefault"


def pod_security_context(deployment: str) -> dict:
    out = subprocess.run(
        ["yq", "-o=json", ".spec.template.spec.securityContext"],
        input=deployment,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return json.loads(out) or {}


def main() -> int:
    context = pod_security_context(deployment_doc(render()))
    fs_group = {k: v for k, v in context.items() if k.startswith("fsGroup")}
    if fs_group:
        print("pod securityContext must not set fsGroup:", fs_group, file=sys.stderr)
        return 1
    seccomp = (context.get("seccompProfile") or {}).get("type")
    if seccomp != SECCOMP_PROFILE:
        print(f"pod seccompProfile.type is {seccomp}, want {SECCOMP_PROFILE}", file=sys.stderr)
        return 1
    print("no fsGroup in pod securityContext")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
