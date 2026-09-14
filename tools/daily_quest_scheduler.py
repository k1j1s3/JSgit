#!/usr/bin/env python3
"""Run both four-character daily rotations once at the configured local time."""

from __future__ import annotations
import argparse, json, logging, subprocess, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "daily_quest_rotation.json"
SHUTDOWN_REQUEST = ROOT / "data" / "auto-hunt" / "shutdown-request"

def atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)

def run_rotations(config: dict, python: str, logger: logging.Logger) -> bool:
    marker = ROOT / config.get("quest_mode_marker", "data/auto-hunt/quest-mode.json")
    commands = []
    for device in config.get("scheduled_devices", ["emulator-5554", "emulator-5556"]):
        commands.append([
            python, str(ROOT / "tools" / "daily_quest_rotation.py"),
            "--config", str(DEFAULT_CONFIG), "--device", device, "--run-all", "--no-marker"
        ])
    atomic_json(marker, {"enabled": True, "mode": "daily-quests", "updated_at": time.time()})
    processes = []
    try:
        for command in commands:
            processes.append(subprocess.Popen(command, cwd=ROOT))
        codes = [process.wait() for process in processes]
        logger.info("daily rotations exited codes=%s", codes)
        return all(code == 0 for code in codes)
    finally:
        atomic_json(marker, {"enabled": False, "mode": "daily-quests", "updated_at": time.time()})

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--devices", nargs="+")
    parser.add_argument("--once", action="store_true", help="run immediately for verification")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if not config.get("enabled", False):
        print("Daily quest automation is disabled in config; scheduler was not started.")
        return
    if args.devices:
        config["scheduled_devices"] = args.devices
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("daily.scheduler")
    state_path = ROOT / config.get("scheduler_state_file", "data/auto-hunt/daily-scheduler.json")
    if args.once:
        raise SystemExit(0 if run_rotations(config, args.python, logger) else 1)
    while True:
        if SHUTDOWN_REQUEST.exists():
            logger.info("shutdown request detected; scheduler exits cleanly")
            return
        now = datetime.now()
        scheduled = config.get("schedule_local_time", "07:00")
        hour, minute = (int(part) for part in scheduled.split(":"))
        key = now.date().isoformat()
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
            state = {}
        within_window = now.hour == hour and minute <= now.minute < minute + int(config.get("schedule_window_minutes", 10))
        if within_window and state.get("last_attempt_day") != key:
            atomic_json(state_path, {"last_attempt_day": key, "started_at": now.isoformat(), "status": "running"})
            success = run_rotations(config, args.python, logger)
            atomic_json(state_path, {"last_attempt_day": key, "finished_at": datetime.now().isoformat(), "status": "complete" if success else "failed"})
        # Wake frequently enough for the control-panel OFF button while still
        # retaining the configured schedule polling interval.
        deadline = time.monotonic() + float(config.get("scheduler_poll_seconds", 15))
        while time.monotonic() < deadline:
            if SHUTDOWN_REQUEST.exists():
                logger.info("shutdown request detected; scheduler exits cleanly")
                return
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

if __name__ == "__main__":
    main()
