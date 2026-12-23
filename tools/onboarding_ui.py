"""Factory onboarding UI: the rule-driven guided wizard (tools/onboarding_wizard.py) plus
shared helpers (validation, read-only connection test, file writing).

Compliance limits are never entered here; they come from the regulatory catalogue.

    streamlit run tools/onboarding_ui.py

Also has a register scanner helper (sidebar) to find raw register addresses on an unknown DAS.
"""
from __future__ import annotations

import hashlib
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st
import yaml

from common import device_profile as dp
from common.device_profile import load_site_profile
from common.state_rules import load_data_rules
from tools.validate_site import LiveCheck, main_period, main_value, validate_live, validate_profile

SITES_DIR = dp.SITES_DIR
DEVICES_DIR = dp.DEVICES_DIR
from onboarding.legacy_config import (  # noqa: E402,F401  (re-exported for compatibility)
    CHANNEL_COLS, DEFAULT_STATUS_MAP, VALID_FLAGS, VALID_WORD_ORDERS, _blank_row, _cell, _float,
    _int, _status_text, _text, _uniform_layout, _word_order, build_configs, default_rows,
    parse_key_values, parse_status_map,
)


# ---- pure helpers (also testable without Streamlit) -----------------------

def _rows_df(rows: list) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=CHANNEL_COLS)



def fingerprint(*texts: str) -> str:
    return hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()


def validate_texts(site_text: str, device_text: str, state_name: str, industry: str):
    """Validates through the collector's own loaders in a temp folder.
    Returns (profile, errors)."""
    errors = []
    try:
        load_data_rules()      # the universal data rules (state_name is no longer used)
    except Exception as exc:
        errors.append(f"data rules: {exc}")
    if industry:
        from regulatory.catalogue import load_catalogue
        if industry not in load_catalogue().industries:
            errors.append(f"industry '{industry}' is not in the regulatory catalogue (config/regulatory)")

    profile = None
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        try:
            site_raw = yaml.safe_load(site_text)
            device_name = site_raw["site"]["device"]
            (tmpdir / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
            (tmpdir / "site.yaml").write_text(site_text, encoding="utf-8")
            profile = load_site_profile(tmpdir / "site.yaml")
            errors.extend(validate_profile(profile))
        except Exception as exc:
            errors.append(str(exc))
    return profile, errors






# ---- UI -------------------------------------------------------------------

def show_readings(profile, live=None, temporary: bool = False):
    """Readings table. temporary=True: a short temporary-simulator run, which never lasts long
    enough to finish a 15-minute block, so an empty block is shown as "not yet", not as a fault."""
    if live is None:
        live = validate_live(profile)
    for w in live.warnings:
        st.warning(w)
    for e in live.errors:
        st.error(e)
    if any("cannot connect to DAS" in str(e).lower() for e in live.errors):
        conn = profile.connection
        endpoint = f"{conn.host}:{conn.port}" if conn.type == "tcp" else str(conn.serial_port)
        st.info(
            f"Nothing is listening at {endpoint}. For a real DAS, check the IP/port and cable. "
            "For a new site that will use the General simulator: no simulator exists for this site yet — "
            "validate offline, then click '4. Save & start General simulator' (or save and start it from "
            "'Collector & Simulator'). It picks a free port automatically and the collector uses that "
            "generated port."
        )
    if not live.readings:
        return live
    def fmt_t(t):
        return t.strftime("%Y-%m-%d %H:%M") if t else "-"

    def no_block_yet(r) -> bool:
        return temporary and r.block_start is None and r.block_value is None

    def error_text(r) -> str:
        empty = tuple(name for name, yet in (("block:", no_block_yet(r)),
                                             ("hour:", temporary and r.hour_start is None)) if yet)
        if not empty:
            return r.error or ""
        # drop only the not-yet-published messages; keep any real error
        parts = [p.strip() for p in str(r.error or "").split(";") if p.strip() and not p.strip().startswith(empty)]
        return "; ".join(parts)

    das_type = getattr(profile, "das_type", "das_averages")
    label_main, prefix = main_period(profile)
    first = "live" if das_type == "instant" else "1-min"
    rows = []
    for r in live.readings:
        row = {"station": r.station_id, "parameter": r.parameter}
        if das_type in ("das_averages", "instant"):
            row.update({f"{first} value": None if r.minute_value is None else round(r.minute_value, 3),
                        f"{first} flag": r.minute_status})
            if das_type == "das_averages":
                row["1-min time"] = fmt_t(r.minute_start)
        if das_type in ("das_averages", "period_15m", "period_n"):
            blk = "15-min" if das_type != "period_n" else f"{profile.period_minutes}-min"
            row.update({f"{blk} value": None if r.block_value is None else round(r.block_value, 3),
                        f"{blk} flag": "not yet" if no_block_yet(r) else r.block_status,
                        f"{blk} time": fmt_t(r.block_start)})
        if das_type == "period_1h":
            hour_yet = temporary and r.hour_start is None
            row.update({"1-h value": None if r.hour_value is None else round(r.hour_value, 3),
                        "1-h flag": "not yet" if hour_yet else r.hour_status,
                        "1-h time": fmt_t(r.hour_start)})
        row.update({"unit": r.unit, "error": error_text(r)})
        rows.append(row)
    df = pd.DataFrame(rows)
    usable = sum(1 for r in live.readings if main_value(r, prefix)[1] == "U")
    st.write(f"Read at {datetime.now(ZoneInfo(profile.timezone)):%Y-%m-%d %H:%M:%S}. "
             f"{usable}/{len(df)} channels have a usable {label_main}.")
    st.dataframe(df, width="stretch", hide_index=True)
    st.caption(report_periods_text(profile))
    return live


def report_periods_text(profile) -> str:
    """Which report periods this DAS allows (whole multiples of what it sends)."""
    from common.device_profile import das_period_minutes
    from common.periods import period_label, report_available, report_periods

    das = das_period_minutes(profile)
    codes = report_periods(das)
    yes = [period_label(c) for c in codes if report_available(c, das)]
    no = [period_label(c) for c in codes if not report_available(c, das)]
    text = "Reports for this DAS: " + ", ".join(yes) + "."
    if no:
        text += " Not available (shorter than, or not a whole multiple of, what the DAS sends): " \
                + ", ".join(no) + "."
    return text


def _check_with_temp_general_simulator(site_text: str, device_text: str) -> tuple:
    """Start a temporary General simulator from the form configs, test Modbus, then stop it.

    Prints/returns (LiveCheck, runtime_profile_or_None). Takes up to ~1 minute because the
    unchanged DAS engine publishes its first 1-minute values just after a minute boundary.
    """
    from tools.build_site_sim import find_free_port, write_site_sim

    runtime_root = ROOT / ".runtime"
    runtime_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="onb_sim_", dir=str(runtime_root)))
    proc = None
    try:
        site_obj = yaml.safe_load(site_text) or {}
        device_name = str((site_obj.get("site") or {}).get("device") or "device")
        (tmp / "site.yaml").write_text(site_text, encoding="utf-8")
        (tmp / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
        port = find_free_port(5400, 5600)
        sim = write_site_sim(tmp / "site.yaml", port=port, out_dir=tmp / "sim")

        # Faster polling only inside this temporary test config (DAS logic unchanged).
        plant_path = Path(sim["plant_config"])
        plant_raw = yaml.safe_load(plant_path.read_text(encoding="utf-8")) or {}
        plant_raw.setdefault("simulation", {})["poll_seconds"] = 1
        plant_path.write_text(yaml.safe_dump(plant_raw, sort_keys=False, allow_unicode=True),
                              encoding="utf-8")

        log_path = tmp / "sim.log"
        log_file = open(log_path, "w", encoding="utf-8")
        kwargs: dict = {"cwd": str(ROOT), "stdout": log_file, "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(
            [sys.executable, "-m", "das_simulator.run_site",
             "--config-dir", sim["config_dir"], "--port", str(port)],
            **kwargs,
        )
        log_file.close()

        deadline = time.time() + 15
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            with socket.socket() as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", int(port))) == 0:
                    if proc.poll() is not None:
                        break
                    ready = True
                    break
            time.sleep(0.2)
        if not ready:
            tail = ""
            try:
                tail = "\n".join(
                    log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-10:])
            except Exception:
                pass
            return LiveCheck(False, [f"temporary General simulator did not start: {tail or 'port not open'}"]), None

        # The DAS engine publishes the first 1-minute value just after the next minute boundary.
        now = datetime.now()
        next_boundary = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        wait_s = max(0.0, (next_boundary - now).total_seconds()) + 3.0
        time.sleep(wait_s)

        profile = load_site_profile(sim["site_path"])
        live = validate_live(profile, fresh_simulator=True)
        return live, profile
    except Exception as exc:
        return LiveCheck(False, [f"temporary General simulator test failed: {exc}"]), None
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


def _write_onboarded_site(factory_folder: bool, site_file: str, device_name: str,
                          site_text: str, device_text: str) -> Path:
    if factory_folder:
        folder = SITES_DIR / site_file
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "site.yaml").write_text(site_text, encoding="utf-8")
        (folder / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
        return folder / "site.yaml"
    SITES_DIR.mkdir(parents=True, exist_ok=True)
    DEVICES_DIR.mkdir(parents=True, exist_ok=True)
    (DEVICES_DIR / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
    saved = SITES_DIR / f"{site_file}.yaml"
    saved.write_text(site_text, encoding="utf-8")
    return saved


def _upsert_site_to_db(saved_site: Path) -> str:
    try:
        import psycopg
        from gateway.collector import store_site
        from gateway.settings import Settings

        saved_profile = load_site_profile(saved_site)
        with psycopg.connect(Settings().db_dsn, connect_timeout=3) as conn:
            store_site(conn, saved_profile)
        return ("Company info, address, geographic state and conditions upserted into PostgreSQL `sites`. "
                "Run sql/migrate_add_company_info.sql on an older database to add the new columns.")
    except Exception as exc:
        return ("Saved files; PostgreSQL site info will be upserted when the collector starts "
                f"(not updated now: {exc}).")


def page_onboarding() -> None:
    """Rule-driven 8-step onboarding. Limits are never typed here: they come from the
    regulatory catalogue (config/regulatory) and are confirmed by a reviewer."""
    from tools.onboarding_wizard import page_guided_onboarding
    page_guided_onboarding()


def _swap_bytes(reg: int) -> int:
    return ((reg & 0xFF) << 8) | ((reg >> 8) & 0xFF)


def page_scanner() -> None:
    st.header("Register scanner (read-only helper)")
    st.caption("For finding addresses on an unknown DAS. Reads holding (FC3) or input (FC4) "
               "registers and shows raw words plus common interpretations. "
               "Cross-check with the DAS's own screen.")
    c1, c2, c3 = st.columns(3)
    with c1:
        ctype = st.selectbox("Connection", ["tcp", "rtu"], key="scan_type")
        if ctype == "tcp":
            host = st.text_input("Host / IP", value="127.0.0.1", key="scan_host")
            port = st.number_input("Port", min_value=1, max_value=65535, value=502, step=1, key="scan_port")
        else:
            serial_port = st.text_input("Serial port", value="COM1", key="scan_serial")
            baudrate = st.number_input("Baud rate", min_value=300, value=9600, step=100, key="scan_baud")
            parity = st.selectbox("Parity", ["N", "E", "O"], key="scan_parity")
    with c2:
        unit_id = st.number_input("Unit / slave ID", min_value=0, max_value=247, value=1, step=1,
                                  key="scan_unit")
        timeout_s = st.number_input("Timeout (s)", min_value=0.1, value=2.0, step=0.1, key="scan_timeout")
        scan_register = st.selectbox("Register type", ["holding", "input"], key="scan_register")
    with c3:
        start = st.number_input("Start address (documented)", min_value=0, value=0, step=1,
                                key="scan_start")
        address_base = st.number_input("Address base", min_value=0, value=0, step=1,
                                       key="scan_base",
                                       help="Subtracted before the Modbus request: 0 for 0-based, "
                                            "1 for 1-based, 40001 for 4xxxx.")
        count = st.number_input("Register count (max 500)", min_value=2, max_value=500, value=60, step=1,
                                key="scan_count")

    if st.button("Scan registers"):
        protocol_start = int(start) - int(address_base)
        if protocol_start < 0:
            st.error("Start address is below the address base.")
            return
        try:
            from pymodbus.client import ModbusSerialClient, ModbusTcpClient
            if ctype == "tcp":
                client = ModbusTcpClient(host, port=int(port), timeout=float(timeout_s))
            else:
                client = ModbusSerialClient(
                    port=serial_port, baudrate=int(baudrate), bytesize=8,
                    parity=parity, stopbits=1, timeout=float(timeout_s))
            if not client.connect():
                st.error("Could not connect to the DAS.")
                return
        except Exception as exc:
            st.error(f"Connection error: {exc}")
            return

        try:
            regs = {}
            remaining = int(count)
            addr = protocol_start
            while remaining > 0:
                chunk = min(remaining, 100)
                if scan_register == "input":
                    rr = client.read_input_registers(addr, count=chunk, slave=int(unit_id))
                else:
                    rr = client.read_holding_registers(addr, count=chunk, slave=int(unit_id))
                if rr.isError():
                    st.warning(f"Read error at {addr} (count {chunk}): {rr}")
                else:
                    for i, val in enumerate(rr.registers):
                        regs[addr + i] = int(val)
                addr += chunk
                remaining -= chunk
        finally:
            client.close()

        if not regs:
            st.error("No registers returned.")
            return

        raw_df = pd.DataFrame([
            {"address": a, "documented": a + int(address_base),
             "decimal": v, "hex": f"0x{v:04X}"} for a, v in sorted(regs.items())
        ])
        st.subheader(f"Raw {scan_register} registers")
        st.dataframe(raw_df, width="stretch", hide_index=True)

        def words_for(values: list, order: str) -> list:
            """Reorder registers as the DAS would send them for ABCD/CDAB/BADC/DCBA."""
            if order == "ABCD":
                return list(values)
            if order == "BADC":
                return [_swap_bytes(v) for v in values]
            if order == "CDAB":
                return [v for i in range(0, len(values), 2) for v in (values[i + 1], values[i])]
            return [_swap_bytes(v) for v in reversed(values)]

        pair_rows = []
        addrs = sorted(regs)
        for a in addrs:
            if a + 1 not in regs:
                continue
            hi, lo = regs[a], regs[a + 1]
            row = {"address": f"{a}-{a + 1}",
                   "documented": f"{a + int(address_base)}-{a + 1 + int(address_base)}"}
            for order in VALID_WORD_ORDERS:
                words = words_for([hi, lo], order)
                unsigned = (words[0] << 16) | words[1]
                signed = unsigned - 0x100000000 if unsigned >= 0x80000000 else unsigned
                f32 = struct.unpack(">f", struct.pack(">HH", words[0], words[1]))[0]
                row[f"float32 {order}"] = round(f32, 4) if math.isfinite(f32) else None
                row[f"uint32 {order}"] = unsigned
                row[f"int32 {order}"] = signed
            pair_rows.append(row)
        st.subheader("Pair interpretations (use with the DAS display to identify addresses)")
        st.dataframe(pd.DataFrame(pair_rows), width="stretch", hide_index=True)

        quad_rows = []
        for a in addrs:
            if not all(a + k in regs for k in range(4)):
                continue
            values = [regs[a + k] for k in range(4)]
            row = {"address": f"{a}-{a + 3}",
                   "documented": f"{a + int(address_base)}-{a + 3 + int(address_base)}"}
            for order in VALID_WORD_ORDERS:
                words = words_for(values, order)
                f64 = struct.unpack(">d", struct.pack(">HHHH", *words))[0]
                row[f"float64 {order}"] = round(f64, 6) if math.isfinite(f64) else None
                unsigned = 0
                for w in words:
                    unsigned = (unsigned << 16) | w
                row[f"int64 {order}"] = unsigned - (1 << 64) if unsigned >= (1 << 63) else unsigned
            quad_rows.append(row)
        st.subheader("Quad interpretations (float64 / int64 use 4 registers)")
        st.dataframe(pd.DataFrame(quad_rows), width="stretch", hide_index=True)


def main() -> None:
    st.set_page_config(page_title="OCEMS onboarding", layout="wide")
    st.title("OCEMS factory onboarding")
    page = st.sidebar.radio("Page", ["Onboarding wizard", "Register scanner"])
    if page == "Onboarding wizard":
        page_onboarding()
    else:
        page_scanner()


if __name__ == "__main__":
    main()
