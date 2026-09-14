"""Keep one auto-hunt worker alive and record unexpected exits."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SHUTDOWN_REQUEST = ROOT / "data" / "auto-hunt" / "shutdown-request"


def note(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{timestamp} {message}\n")


def publish_status(path: Path, device: str, state: str, worker_pid: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "device": device,
        "state": state,
        "supervisor_pid": os.getpid(),
        "worker_pid": worker_pid,
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--log-file", type=Path, required=True)
    parser.add_argument("--error-log", type=Path, required=True)
    parser.add_argument("--supervisor-log", type=Path, required=True)
    parser.add_argument("--status-file", type=Path, required=True)
    args = parser.parse_args()

    command = [
        args.python,
        str(ROOT / "tools" / "ldplayer_auto_hunt.py"),
        "--device",
        args.device,
        "--log-file",
        str(args.log_file),
    ]
    restart_delay = 2.0
    note(args.supervisor_log, f"supervisor started device={args.device}")
    publish_status(args.status_file, args.device, "starting", None)

    while not SHUTDOWN_REQUEST.exists():
        args.error_log.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with args.error_log.open("a", encoding="utf-8") as errors:
            worker = subprocess.Popen(
                command,
                cwd=ROOT,
                stdout=errors,
                stderr=errors,
            )
            note(args.supervisor_log, f"worker started pid={worker.pid}")
            publish_status(args.status_file, args.device, "worker-running", worker.pid)
            while worker.poll() is None and not SHUTDOWN_REQUEST.exists():
                publish_status(args.status_file, args.device, "worker-running", worker.pid)
                time.sleep(1.0)

            if SHUTDOWN_REQUEST.exists() and worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=2)

        code = worker.returncode
        runtime = time.monotonic() - started
        if SHUTDOWN_REQUEST.exists():
            publish_status(args.status_file, args.device, "off", None)
            note(args.supervisor_log, f"shutdown completed worker_exit={code}")
            return 0

        publish_status(args.status_file, args.device, "restarting", None)
        note(
            args.supervisor_log,
            f"unexpected worker exit code={code} runtime_seconds={runtime:.1f}; "
            f"restart_in_seconds={restart_delay:.1f}",
        )
        deadline = time.monotonic() + restart_delay
        while time.monotonic() < deadline and not SHUTDOWN_REQUEST.exists():
            publish_status(args.status_file, args.device, "restarting", None)
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        if runtime >= 60:
            restart_delay = 2.0
        else:
            restart_delay = min(30.0, restart_delay * 2)

    publish_status(args.status_file, args.device, "off", None)
    note(args.supervisor_log, "shutdown marker found before worker start")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
