"""Local configuration and test UI.

    pip install streamlit
    streamlit run tools/config_ui.py

Side 1: edit a device file (how to read a logger).
Side 2: edit a site file (factory, stations, channels).
Test connection reads the DAS once (read-only) and shows what the collector would store.
Nothing is saved until the files pass validation and the connection test has run.
"""
from __future__ import annotations

import hashlib
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
import yaml

from common import device_profile as dp
from common.device_profile import load_site_profile
from gateway.modbus_source import ModbusSource

SITES_DIR = Path("config/sites")
DEVICES_DIR = Path("config/devices")
CHANNEL_COLS = ["station", "type", "parameter", "unit", "minute", "minute_ts", "block", "block_ts"]

DEVICE_TEMPLATE = """device:
  name: "New logger"
  connection:
    type: tcp
    port: 502
    timeout_s: 3
    unit_id: 1
  polling:
    interval_s: 10
    retries: 3
    backoff_s: 1
tags:
  - key: pm_min
    address: 0
    count: 2
    datatype: float32
    word_order: big
    status_address: 2
    status_map: {0: U, 1: C, 2: M, 3: F, 4: Z, 5: D}
    min: 0
    max: 200
  - key: pm_min_ts
    address: 3
    count: 2
    datatype: uint32
    word_order: big
  - key: pm_blk
    address: 5
    count: 2
    datatype: float32
    word_order: big
    status_address: 7
    status_map: {0: U, 1: C, 2: M, 3: F, 4: Z, 5: D}
    min: 0
    max: 200
  - key: pm_blk_ts
    address: 8
    count: 2
    datatype: uint32
    word_order: big
"""


def validate(site_text: str, device_text: str):
    """Load the site and its device through the collector's own loader, using a temp folder.
    Returns (profile, None) on success or (None, error message)."""
    original_dir = dp.DEVICES_DIR
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        try:
            device_name = yaml.safe_load(site_text)["site"]["device"]
            (tmpdir / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
            (tmpdir / "site.yaml").write_text(site_text, encoding="utf-8")
            dp.DEVICES_DIR = tmpdir
            return load_site_profile(tmpdir / "site.yaml"), None
        except Exception as exc:
            return None, str(exc)
        finally:
            dp.DEVICES_DIR = original_dir


def fingerprint(*texts: str) -> str:
    return hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()


def list_files(folder: Path) -> list:
    return sorted(p.stem for p in folder.glob("*.yaml")) if folder.exists() else []


def show_readings(profile) -> None:
    source = ModbusSource(profile)
    try:
        readings = source.read_snapshot()
    except Exception as exc:
        st.error(f"Connection failed: {exc}")
        return
    finally:
        source.close()

    def fmt_t(t):
        return t.strftime("%Y-%m-%d %H:%M") if t else "-"

    rows = [{
        "station": r.station_id, "parameter": r.parameter,
        "1-min value": None if r.minute_value is None else round(r.minute_value, 2),
        "1-min flag": r.minute_status, "1-min time": fmt_t(r.minute_start),
        "15-min value": None if r.block_value is None else round(r.block_value, 2),
        "15-min flag": r.block_status, "15-min time": fmt_t(r.block_start),
        "unit": r.unit, "error": r.error or "",
    } for r in readings]
    df = pd.DataFrame(rows)
    usable = int((df["1-min flag"] == "U").sum())
    st.write(f"Read at {datetime.now(ZoneInfo(profile.timezone)):%Y-%m-%d %H:%M:%S}. "
             f"{usable}/{len(df)} channels have a usable 1-minute value.")
    st.dataframe(df, use_container_width=True)
    st.caption("Compare these values with the logger's own screen before saving or running the collector.")


def page_test() -> None:
    st.header("Test a site (read-only)")
    names = list_files(SITES_DIR)
    if not names:
        st.info("No site files found in config/sites.")
        return
    choice = st.selectbox("Site file", names)
    if st.button("Test connection"):
        try:
            profile = load_site_profile(SITES_DIR / f"{choice}.yaml")
        except Exception as exc:
            st.error(f"Site file is not valid: {exc}")
            return
        show_readings(profile)


def page_edit() -> None:
    st.header("Edit a logger and a site")
    st.caption("Validate, then test the connection, then save. Saving is blocked until both are done.")

    st.subheader("Side 1: logger (device) file")
    device_name = st.text_input("Device name (file name)", value="new_logger")
    device_text = st.text_area("Device YAML", value=DEVICE_TEMPLATE, height=300)

    st.subheader("Side 2: site (factory) file")
    c1, c2 = st.columns(2)
    with c1:
        site_file = st.text_input("Site file name", value="new_site")
        site_name = st.text_input("Factory name", value="Factory name")
        state = st.text_input("State rules", value="CPCB_MPCB")
        timezone = st.text_input("Timezone", value="Asia/Kolkata")
    with c2:
        host = st.text_input("Logger IP (TCP)", value="192.168.1.50")
        port = st.number_input("Port", value=502, step=1)
        unit_id = st.number_input("Unit ID", value=1, step=1)

    st.write("Channels (one row per station and parameter; type is STACK or EFFLUENT)")
    template = pd.DataFrame([{c: "" for c in CHANNEL_COLS}])
    channels = st.data_editor(template, num_rows="dynamic", use_container_width=True, key="channels")

    rows = [{k: str(r.get(k, "") or "").strip() for k in CHANNEL_COLS}
            for r in channels.to_dict("records") if str(r.get("station", "") or "").strip()]
    site_dict = {
        "site": {"name": site_name, "state": state, "timezone": timezone, "device": device_name},
        "connection": {"host": host, "port": int(port), "unit_id": int(unit_id)},
        "channels": rows,
    }
    site_text = yaml.safe_dump(site_dict, sort_keys=False, allow_unicode=True)
    current = fingerprint(site_text, device_text)

    if st.button("1. Validate"):
        profile, err = validate(site_text, device_text)
        if err:
            st.session_state.pop("ok", None)
            st.error(err)
        else:
            st.session_state["ok_for"] = None
            st.session_state["profile_ok"] = current
            st.success(f"Valid: {len(profile.channels)} channels, state {profile.state}.")

    if st.button("2. Test connection"):
        profile, err = validate(site_text, device_text)
        if err:
            st.error(err)
        else:
            show_readings(profile)
            st.session_state["tested_for"] = current

    tested = st.session_state.get("tested_for") == current
    st.write("Connection tested for these exact files." if tested else "Connection not tested for these files yet.")
    if st.button("3. Save files", disabled=not tested):
        DEVICES_DIR.mkdir(parents=True, exist_ok=True)
        SITES_DIR.mkdir(parents=True, exist_ok=True)
        (DEVICES_DIR / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
        (SITES_DIR / f"{site_file}.yaml").write_text(site_text, encoding="utf-8")
        st.success(f"Saved config/devices/{device_name}.yaml and config/sites/{site_file}.yaml. "
                   f"Run: python -m gateway.collector config/sites/{site_file}.yaml")


def main() -> None:
    st.set_page_config(page_title="OCEMS configuration", layout="wide")
    st.title("OCEMS configuration")
    page = st.sidebar.radio("Page", ["Test a site", "Edit logger and site"])
    if page == "Test a site":
        page_test()
    else:
        page_edit()


if __name__ == "__main__":
    main()