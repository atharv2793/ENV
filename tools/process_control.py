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

# The console exposes exactly three simulators: sugar, distillery and the generic one.
GENERAL_SIMULATOR_KEY = "simulator:general"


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
    env.setdefault("PYTHONUNBUFFERED", "1")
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


def list_process_statuses(prefix: str) -> dict:
    """Return {key: status} for live processes whose key is `prefix` or starts `prefix:`."""
    state = _load_state()
    out, changed = {}, False
    for key, entry in list(state.items()):
        if key != prefix and not key.startswith(f"{prefix}:"):
            continue
        alive = is_pid_running(entry.get("pid"))
        if not alive:
            state.pop(key, None)
            changed = True
            continue
        out[key] = {
            "running": True,
            "pid": entry.get("pid"),
            "started_at": entry.get("started_at"),
            "log_path": entry.get("log_path"),
            "meta": {k: v for k, v in entry.items()
                     if k not in ("key", "pid", "args", "log_path", "started_at")},
        }
    if changed:
        _save_state(state)
    return out


def running_simulators_count() -> int:
    return len(list_process_statuses("simulator"))


def read_log_tail(log_path: str | None, lines: int = 40) -> str:
    if not log_path:
        return ""
    p = Path(log_path)
    if not p.exists():
        return ""
    text = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:])


def collector_key(site_id: str, device: str | None = None) -> str:
    return f"collector:{site_id}:{device}" if device else f"collector:{site_id}"


def start_collector(site_id: str, db_dsn: str, device: str | None = None) -> dict:
    """One collector process per DAS (device given) or for a site's only DAS. It loads the
    site from the database; no file is passed."""
    args = ["-m", "gateway.collector", site_id] + (["--device", device] if device else [])
    return start_managed_process(
        key=collector_key(site_id, device), args=args, extra_env={"DB_DSN": db_dsn},
        meta={"site_id": site_id, "device": device or ""})


def stop_collector(site_id: str, device: str | None = None) -> bool:
    return stop_managed_process(collector_key(site_id, device))


def collector_status(site_id: str, device: str | None = None) -> dict:
    return get_process_status(collector_key(site_id, device))


def das_collector_device(cfg, device: str) -> str | None:
    """The --device argument of a DAS's collector: none for a site with one DAS (its single
    collector, as before), the DAS name when there are several."""
    return device if len(cfg.devices) > 1 else None


def das_collector_status(cfg, device: str) -> dict:
    """Status of the collector reading this DAS. A collector started while the site had one
    DAS (no --device) keeps reading its first DAS after a reload, so it counts for that DAS."""
    status = collector_status(cfg.site_id, das_collector_device(cfg, device))
    if status["running"] or len(cfg.devices) == 1 or device != cfg.devices[0].device:
        return status
    single = collector_status(cfg.site_id, None)
    return single if single["running"] else status


def start_das_collector(cfg, device: str, db_dsn: str) -> bool:
    """Start the collector of one DAS unless one already reads it. True when started."""
    if das_collector_status(cfg, device)["running"]:
        return False
    start_collector(cfg.site_id, db_dsn, das_collector_device(cfg, device))
    return True


def stop_das_collector(cfg, device: str) -> bool:
    """Stop the collector reading this DAS (also one started before the site had several)."""
    if stop_collector(cfg.site_id, das_collector_device(cfg, device)):
        return True
    if len(cfg.devices) > 1 and device == cfg.devices[0].device:
        return stop_collector(cfg.site_id, None)
    return False


def _running_simulator_ports(state: dict | None = None) -> set[int]:
    state = _load_state() if state is None else state
    used: set[int] = set()
    for key, entry in state.items():
        if not (key == "simulator" or key.startswith("simulator:")):
            continue
        if isinstance(entry, dict) and is_pid_running(entry.get("pid")) and entry.get("port"):
            try:
                used.add(int(entry["port"]))
            except (TypeError, ValueError):
                pass
    return used


def _allocate_simulator_port(start: int = 5020, state: dict | None = None) -> int:
    from tools.build_site_sim import find_free_port

    used = _running_simulator_ports(state)
    port = int(find_free_port(int(start)))
    while port in used:
        port = int(find_free_port(port + 1))
    return port


def _sim_key(site_id: str, device: str) -> str:
    return f"{GENERAL_SIMULATOR_KEY}:{site_id}:{device}"


def general_simulators() -> dict:
    """{key: status} of every running General simulator process (one per simulated DAS)."""
    return list_process_statuses(GENERAL_SIMULATOR_KEY)


def general_simulator_status() -> dict:
    """Running when any General simulator process runs; meta of the first (site_id, port ...)."""
    sims = general_simulators()
    if not sims:
        return {"running": False, "pid": None, "started_at": None, "log_path": None, "meta": {}}
    first = next(iter(sims.values()))
    return {**first, "count": len(sims)}


def _port_open(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", int(port))) == 0


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def simulator_on_port(port: int) -> tuple | None:
    """(site_id, device) of the running simulator listening on this port, or None."""
    for stat in general_simulators().values():
        meta = stat.get("meta") or {}
        if str(meta.get("port")) == str(port):
            return meta.get("site_id") or "?", meta.get("device") or "-"
    return None


def start_site_simulator(cfg, device: str | None = None, port: int | None = None) -> dict:
    """Start the General simulator for one DAS of a site (storage.site_config.SiteConfig),
    on the port that DAS is configured with, so the collector (which reads the database
    configuration) reads it. One simulator process per DAS; any number of sites at once, as
    long as no two use the same port."""
    from gateway.collector import device_profile
    from tools.build_site_sim import write_site_sim

    profile = device_profile(cfg, device)
    conn = profile.connection
    if conn.type != "tcp" or str(conn.host or "").strip().lower() not in LOCAL_HOSTS:
        raise RuntimeError(f"DAS {profile.device} is not on this computer ({conn.type} "
                           f"{conn.host or conn.serial_port}); only a local DAS can be simulated")
    key = _sim_key(cfg.site_id, profile.device)
    mine = general_simulators().get(key)
    if mine:
        return {**mine, "port": (mine.get("meta") or {}).get("port")}
    port = int(port or conn.port)
    holder = simulator_on_port(port)
    if holder:
        raise RuntimeError(f"port {port} is used by the simulator of {holder[0]} DAS {holder[1]}: stop that "
                           "simulator first, or give this DAS another port in onboarding Step 7")
    if _port_open(port):
        raise RuntimeError(f"port {port} is already in use by another program: stop it first, or give "
                           "this DAS another port in onboarding Step 7")
    sim = write_site_sim(cfg, port=port, device=profile.device)
    return start_managed_process(
        key=key,
        args=["-m", "das_simulator.run_site", "--config-dir", sim["config_dir"], "--port", str(port)],
        meta={"simulator": "general", "site_id": cfg.site_id, "device": profile.device,
              "config_dir": sim["config_dir"], "port": port})


def stop_site_simulator(site_id: str | None = None, device: str | None = None) -> bool:
    """Stop the General simulator processes (all, a site's, or one DAS's)."""
    stopped = False
    for key, stat in general_simulators().items():
        meta = stat.get("meta") or {}
        if site_id and meta.get("site_id") and meta.get("site_id") != site_id:
            continue
        if device and meta.get("device") and meta.get("device") != device:
            continue
        stopped = stop_managed_process(key) or stopped
    return stopped


def site_simulator_status(site_id: str, device: str | None = None) -> dict:
    for key, stat in general_simulators().items():
        meta = stat.get("meta") or {}
        if meta.get("site_id") == site_id and (device is None or meta.get("device") in (device, None, "")):
            return stat
    return {"running": False, "pid": None, "started_at": None, "log_path": None, "meta": {}}
