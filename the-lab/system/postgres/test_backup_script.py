#!/usr/bin/env python3
"""Run the rendered postgres-backup script against stubbed tools.

The backup volume is a soft NFS mount, so a copy can stop half way. Whatever
is left under a final `pg_dumpall-*.sql.gz` name counts as a restorable dump
and takes a retention slot, so only complete dumps may ever carry that name.
"""

from __future__ import annotations

import gzip
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helmcli import helm  # noqa: E402

CHART_DIR = Path(__file__).resolve().parent
RETAIN = 3
DUMP_SQL = "".join(f"INSERT INTO t VALUES ({n});\n" for n in range(2000))

PG_DUMPALL_STUB = """#!/bin/sh
cat "$STUB_DUMP_SQL"
exit "${STUB_DUMP_EXIT:-0}"
"""

# ok: real copy. fail: half the bytes, then an I/O error, as a soft mount
# reports a timeout. truncate: half the bytes and a clean exit.
CP_STUB = """#!/bin/sh
case "${STUB_CP_MODE:-ok}" in
  ok) exec /bin/cp "$@" ;;
  fail) head -c 200 "$1" > "$2"; echo "cp: Input/output error" >&2; exit 1 ;;
  truncate) head -c 200 "$1" > "$2"; exit 0 ;;
esac
"""


def render() -> str:
    templated = helm(
        [
            "template", "postgres", str(CHART_DIR),
            "--namespace", "postgres",
            "--set", f"backup.retainCount={RETAIN}",
        ],
        capture_output=True,
        text=True,
    )
    if templated.returncode != 0:
        sys.stderr.write(templated.stderr or templated.stdout)
        raise SystemExit("helm template failed")
    return templated.stdout


def backup_container(manifest: str) -> tuple[str, str]:
    """Return (interpreter, script) of the postgres-backup CronJob."""
    for doc in manifest.split("\n---\n"):
        if "kind: CronJob" in doc and "name: postgres-backup" in doc:
            break
    else:
        raise SystemExit("rendered manifests have no CronJob named postgres-backup")

    command = re.search(r"command: \['(/bin/(?:ba)?sh)', '-c'\]", doc)
    if command is None:
        raise SystemExit("postgres-backup command is not a shell -c invocation")

    lines = doc.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "- |")
    indent = len(lines[start + 1]) - len(lines[start + 1].lstrip())
    script: list[str] = []
    for line in lines[start + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        script.append(line[indent:])
    return command.group(1), "\n".join(script) + "\n"


def write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Run:
    def __init__(self, interpreter: str, script: str, **stub_env: str) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.work = root / "work"
        self.backup = root / "backup"
        stubs = root / "bin"
        for directory in (self.work, self.backup, stubs):
            directory.mkdir()
        write_stub(stubs, "pg_dumpall", PG_DUMPALL_STUB)
        write_stub(stubs, "cp", CP_STUB)
        dump = root / "dump.sql"
        dump.write_text(DUMP_SQL)
        self._argv = [interpreter, "-c", script]
        self._env = {
            **os.environ,
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "WORK_DIR": str(self.work),
            "BACKUP_DIR": str(self.backup),
            "STUB_DUMP_SQL": str(dump),
            **stub_env,
        }

    def seed(self, name: str, content: bytes, age_seconds: int) -> Path:
        path = self.backup / name
        path.write_bytes(content)
        past = path.stat().st_mtime - age_seconds
        os.utime(path, (past, past))
        return path

    def execute(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(self._argv, env=self._env, capture_output=True, text=True)

    def dumps(self) -> list[Path]:
        return sorted(self.backup.glob("pg_dumpall-*.sql.gz"))

    def backup_files(self) -> list[str]:
        return sorted(path.name for path in self.backup.iterdir())


def check_complete_dump_is_stored(interpreter: str, script: str) -> list[str]:
    run = Run(interpreter, script)
    result = run.execute()
    if result.returncode != 0:
        return [f"backup exited {result.returncode}: {result.stderr.strip()}"]
    dumps = run.dumps()
    if len(dumps) != 1:
        return [f"want one dump in the backup store, found {run.backup_files()}"]
    errors = []
    if gzip.decompress(dumps[0].read_bytes()).decode() != DUMP_SQL:
        errors.append("stored dump does not decompress to what pg_dumpall wrote")
    if run.backup_files() != [dumps[0].name]:
        errors.append(f"backup store holds more than the dump: {run.backup_files()}")
    return errors


def check_failure_stores_no_dump(
    interpreter: str, script: str, **stub_env: str
) -> list[str]:
    run = Run(interpreter, script, **stub_env)
    result = run.execute()
    errors = []
    if result.returncode == 0:
        errors.append("backup exited 0")
    if run.dumps():
        errors.append(
            f"backup store holds {[path.name for path in run.dumps()]} "
            f"({run.dumps()[0].stat().st_size} bytes) as if it were a dump"
        )
    return errors


def check_retention_ignores_abandoned_copy(interpreter: str, script: str) -> list[str]:
    run = Run(interpreter, script)
    valid = gzip.compress(DUMP_SQL.encode())
    old = [
        run.seed(f"pg_dumpall-2026010{n}-020000.sql.gz", valid, age_seconds=n * 3600)
        for n in range(1, RETAIN + 1)
    ]
    run.seed("pg_dumpall-20260109-020000.sql.gz.partial", valid[:200], age_seconds=60)

    result = run.execute()
    if result.returncode != 0:
        return [f"backup exited {result.returncode}: {result.stderr.strip()}"]
    kept = run.backup_files()
    oldest = old[-1].name
    newer = [path.name for path in old[:-1]]
    errors = []
    if len(run.dumps()) != RETAIN:
        errors.append(f"want {RETAIN} dumps retained, found {kept}")
    if oldest in kept:
        errors.append(f"oldest dump {oldest} was not pruned")
    if any(name not in kept for name in newer):
        errors.append(f"a dump inside the retention window was pruned: {kept}")
    if any(name.endswith(".partial") for name in kept):
        errors.append(f"abandoned copy from an earlier run was left behind: {kept}")
    return errors


def main() -> int:
    interpreter, script = backup_container(render())
    checks = {
        "a complete dump is stored": check_complete_dump_is_stored(interpreter, script),
        "a copy that errors half way stores no dump": check_failure_stores_no_dump(
            interpreter, script, STUB_CP_MODE="fail"
        ),
        "a copy that is silently cut short stores no dump": check_failure_stores_no_dump(
            interpreter, script, STUB_CP_MODE="truncate"
        ),
        "a pg_dumpall that dies mid-dump stores no dump": check_failure_stores_no_dump(
            interpreter, script, STUB_DUMP_EXIT="1"
        ),
        "retention ignores and removes an abandoned copy": (
            check_retention_ignores_abandoned_copy(interpreter, script)
        ),
    }
    failed = False
    for name, errors in checks.items():
        for error in errors:
            print(f"{name}: {error}", file=sys.stderr)
            failed = True
    if failed:
        return 1
    print("postgres backup script ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
