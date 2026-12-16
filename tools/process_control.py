"""Lightweight process manager for running collectors (and demo simulator) from the UI."""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ROOT / ".runtime"
PID_FILE = RUNTIME_DIR / "processes.json"


def _load_state() -> dict:
    if not PID_FILE.exists():
        return {}
    try:
        return json.loads(PID_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def is_pid_running(pid: int | None) -> bool:
    """Return True if the given OS process ID is currently alive."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) == 0:
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _safe_name(key: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in key)


def start_managed_process(key: str, args: list[str], extra_env: dict | None = None,
                          meta: dict | None = None) -> dict:
    """Start a background Python module process if not already running under `key`."""
    state = _load_state()
    existing = state.get(key)
    if existing and is_pid_running(existing.get("pid")):
        return existing

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUNTIME_DIR / f"{_safe_name(key)}.log"
    env = os.environ.copy()
    if extra_env:
        env.update({k: str(v) for k, v in extra_env.items() if v is not None})

    kwargs: dict = {
        "cwd": str(ROOT),
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

    log_file = open(log_path, "a", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [sys.executable, *args],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
    finally:
        log_file.close()

    entry = {
        "key": key,
        "pid": proc.pid,
        "args": args,
        "log_path": str(log_path),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        **(meta or {}),
    }
    state[key] = entry
    _save_state(state)
    return entry


def stop_managed_process(key: str) -> bool:
    """Stop the tracked background process for `key`. Returns True if stopped or already dead."""
    state = _load_state()
    entry = state.pop(key, None)
    _save_state(state)
    if not entry:
        return False
    pid = entry.get("pid")
    if not is_pid_running(pid):
        return False
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
    return True


def get_process_status(key: str) -> dict:
    """Return current status dict for `key`, pruning stale dead entries."""
    state = _load_state()
    entry = state.get(key)
    if not entry:
        return {"running": False, "pid": None, "started_at": None, "log_path": None}
    alive = is_pid_running(entry.get("pid"))
    if not alive:
        state.pop(key, None)
        _save_state(state)
    return {
        "running": alive,
        "pid": entry.get("pid") if alive else None,
        "started_at": entry.get("started_at") if alive else None,
        "log_path": entry.get("log_path"),
        "meta": {k: v for k, v in entry.items()
                 if k not in ("key", "pid", "args", "log_path", "started_at")},
    }


def read_log_tail(log_path: str | None, lines: int = 40) -> str:
    if not log_path:
        return ""
    p = Path(log_path)
    if not p.exists():
        return ""
    text = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:])


def start_collector(site_id: str, site_path: str, db_dsn: str) -> dict:
    return start_managed_process(
        key=f"collector:{site_id}",
        args=["-m", "gateway.collector", str(site_path)],
        extra_env={"DB_DSN": db_dsn},
        meta={"site_id": site_id, "site_path": str(site_path)},
    )


def stop_collector(site_id: str) -> bool:
    return stop_managed_process(f"collector:{site_id}")


def collector_status(site_id: str) -> dict:
    return get_process_status(f"collector:{site_id}")


def start_simulator(scenario_path: str, port: int = 5020) -> dict:
    return start_managed_process(
        key="simulator",
        args=["-m", "das_simulator.run_scenario", str(scenario_path), "--port", str(int(port))],
        meta={"scenario": str(scenario_path), "port": int(port)},
    )


def stop_simulator() -> bool:
    return stop_managed_process("simulator")


def simulator_status() -> dict:
    return get_process_status("simulator")
