"""Factory onboarding UI. Collects everything a real DAS cannot tell us automatically,
validates it, tests the connection read-only, and saves the device + site config files.

    streamlit run tools/onboarding_ui.py

Also has a register scanner helper (sidebar) to find raw register addresses on an unknown DAS.
"""
from __future__ import annotations

import hashlib
import math
import struct
import sys
import tempfile
from datetime import datetime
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
from common.state_rules import load_state
from gateway.modbus_source import ModbusSource

SITES_DIR = Path("config/sites")
DEVICES_DIR = Path("config/devices")
STATES_DIR = Path("config/states")
INDUSTRIES_FILE = Path("config/compliance/industries.yaml")
DEFAULT_STATUS_MAP = "0:U,1:C,2:M,3:F,4:Z,5:D"
VALID_FLAGS = set("UCZMDF")

CHANNEL_COLS = [
    "station", "type", "process", "parameter", "pollutant", "unit",
    "minute_addr", "minute_status_addr", "minute_ts_addr",
    "block_addr", "block_status_addr", "block_ts_addr",
    "word_order", "status_map", "scale", "offset", "min", "max",
]


# ---- pure helpers (also testable without Streamlit) -----------------------

def _rows_df(rows: list) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=CHANNEL_COLS)


def _blank_row() -> dict:
    return {
        "station": "", "type": "STACK", "process": "", "parameter": "",
        "pollutant": "", "unit": "",
        "minute_addr": 0, "minute_status_addr": 2, "minute_ts_addr": 3,
        "block_addr": 5, "block_status_addr": 7, "block_ts_addr": 8,
        "word_order": "big", "status_map": DEFAULT_STATUS_MAP,
        "scale": 1.0, "offset": 0.0, "min": None, "max": None,
    }


def default_rows() -> list:
    return [_blank_row()]


def _cell(row: dict, key: str):
    v = row.get(key)
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if isinstance(v, str) and v.strip() == "":
        return None
    return v


def _text(row: dict, key: str, default: str = "") -> str:
    v = _cell(row, key)
    return default if v is None else str(v).strip()


def _int(row: dict, key: str, default=None, required: bool = True):
    v = _cell(row, key)
    if v is None:
        if required:
            raise ValueError(f"'{key}' is required")
        return default
    try:
        f = float(str(v).strip())
    except ValueError:
        raise ValueError(f"'{key}' must be an integer, got {v!r}")
    if math.isnan(f) or not f.is_integer():
        raise ValueError(f"'{key}' must be an integer, got {v!r}")
    if f < 0:
        raise ValueError(f"'{key}' cannot be negative")
    return int(f)


def _float(row: dict, key: str, default=None):
    v = _cell(row, key)
    if v is None:
        return default
    try:
        f = float(str(v).strip())
    except ValueError:
        raise ValueError(f"'{key}' must be a number, got {v!r}")
    if math.isnan(f):
        return default
    return f


def parse_status_map(text: str) -> dict:
    out = {}
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        sep = ":" if ":" in part else ("=" if "=" in part else None)
        if sep is None:
            raise ValueError(f"status_map: '{part}' must be code:flag (e.g. 0:U)")
        code_s, flag_s = part.split(sep, 1)
        try:
            code = int(code_s.strip())
        except ValueError:
            raise ValueError(f"status_map: '{code_s}' is not an integer")
        flag = flag_s.strip().upper()
        if flag not in VALID_FLAGS:
            raise ValueError(f"status_map: flag '{flag}' must be one of {sorted(VALID_FLAGS)}")
        out[code] = flag
    if not out:
        raise ValueError("status_map cannot be empty")
    return out


def parse_key_values(text: str) -> dict:
    """'commissioned=after_2014_08_25, category=small' -> dict."""
    out = {}
    for part in str(text or "").replace("\n", ",").split(","):
        part = part.strip()
        if not part:
            continue
        sep = "=" if "=" in part else (":" if ":" in part else None)
        if sep is None:
            raise ValueError(f"attributes: '{part}' must be key=value")
        k, v = part.split(sep, 1)
        if not k.strip():
            raise ValueError(f"attributes: missing key in '{part}'")
        out[k.strip()] = v.strip()
    return out


def build_configs(rows: list, device_name: str, site_cfg: dict, conn_cfg: dict) -> tuple:
    """Builds the device and site dictionaries from the onboarding form values."""
    device_name = str(device_name or "").strip()
    if not device_name:
        raise ValueError("device name is required")
    site_name = str(site_cfg.get("name") or "").strip()
    if not site_name:
        raise ValueError("site name is required")
    state = str(site_cfg.get("state") or "").strip()
    if not state:
        raise ValueError("state rules are required")
    tz = str(site_cfg.get("timezone") or "").strip()
    if not tz:
        raise ValueError("timezone is required")
    try:
        ZoneInfo(tz)
    except Exception:
        raise ValueError(f"unknown timezone '{tz}'")

    tags, channels = [], []
    n = 0
    for row_no, row in enumerate(rows, start=1):
        if not _cell(row, "station") and not _cell(row, "parameter"):
            continue
        n += 1
        station = _text(row, "station")
        parameter = _text(row, "parameter")
        if not station:
            raise ValueError(f"row {row_no}: station is required")
        if not parameter:
            raise ValueError(f"row {row_no}: parameter is required")
        stype = _text(row, "type", "STACK").upper()
        if stype not in ("STACK", "EFFLUENT"):
            raise ValueError(f"row {row_no}: type must be STACK or EFFLUENT")
        word_order = _text(row, "word_order", "big").lower()
        if word_order not in ("big", "little"):
            raise ValueError(f"row {row_no}: word_order must be big or little")
        status_map = parse_status_map(_text(row, "status_map", DEFAULT_STATUS_MAP))
        scale = _float(row, "scale", 1.0)
        offset = _float(row, "offset", 0.0)
        min_val = _float(row, "min", None)
        max_val = _float(row, "max", None)
        if min_val is not None and max_val is not None and min_val > max_val:
            raise ValueError(f"row {row_no}: min cannot be greater than max")

        minute_addr = _int(row, "minute_addr")
        minute_status_addr = _int(row, "minute_status_addr", default=None, required=False)
        minute_ts_addr = _int(row, "minute_ts_addr")
        block_addr = _int(row, "block_addr")
        block_status_addr = _int(row, "block_status_addr", default=None, required=False)
        block_ts_addr = _int(row, "block_ts_addr")

        no = f"{n:02d}"
        min_tag = {
            "key": f"ch{no}_min", "address": minute_addr, "count": 2,
            "datatype": "float32", "word_order": word_order,
            "scale": scale, "offset": offset,
        }
        if minute_status_addr is not None:
            min_tag["status_address"] = minute_status_addr
            min_tag["status_map"] = status_map
        if min_val is not None:
            min_tag["min"] = min_val
        if max_val is not None:
            min_tag["max"] = max_val

        blk_tag = {
            "key": f"ch{no}_blk", "address": block_addr, "count": 2,
            "datatype": "float32", "word_order": word_order,
            "scale": scale, "offset": offset,
        }
        if block_status_addr is not None:
            blk_tag["status_address"] = block_status_addr
            blk_tag["status_map"] = status_map
        if min_val is not None:
            blk_tag["min"] = min_val
        if max_val is not None:
            blk_tag["max"] = max_val

        tags += [
            min_tag,
            {"key": f"ch{no}_min_ts", "address": minute_ts_addr, "count": 2,
             "datatype": "uint32", "word_order": word_order},
            blk_tag,
            {"key": f"ch{no}_blk_ts", "address": block_ts_addr, "count": 2,
             "datatype": "uint32", "word_order": word_order},
        ]
        channels.append({
            "station": station, "type": stype, "process": _text(row, "process"),
            "parameter": parameter,
            "pollutant": _text(row, "pollutant", parameter),
            "unit": _text(row, "unit"),
            "minute": f"ch{no}_min", "minute_ts": f"ch{no}_min_ts",
            "block": f"ch{no}_blk", "block_ts": f"ch{no}_blk_ts",
        })
    if not channels:
        raise ValueError("add at least one channel row (station + parameter)")

    ctype = str(conn_cfg.get("type", "tcp")).lower()
    connection = {
        "type": ctype,
        "timeout_s": float(conn_cfg.get("timeout_s", 3)),
        "unit_id": int(conn_cfg.get("unit_id", 1)),
    }
    if ctype == "tcp":
        if not str(conn_cfg.get("host") or "").strip():
            raise ValueError("connection host is required for TCP")
        connection["host"] = str(conn_cfg["host"]).strip()
        connection["port"] = int(conn_cfg.get("port", 502))
    else:
        if not str(conn_cfg.get("serial_port") or "").strip():
            raise ValueError("serial_port is required for RTU")
        connection["serial_port"] = str(conn_cfg["serial_port"]).strip()
        connection["baudrate"] = int(conn_cfg.get("baudrate", 9600))
        connection["parity"] = str(conn_cfg.get("parity", "N"))
        connection["stopbits"] = int(conn_cfg.get("stopbits", 1))

    polling = {
        "interval_s": max(1.0, float(conn_cfg.get("interval_s", 10))),
        "retries": max(1, int(conn_cfg.get("retries", 3))),
        "backoff_s": max(0.0, float(conn_cfg.get("backoff_s", 1))),
    }

    industries = [i.strip() for i in str(site_cfg.get("industries") or "").split(",") if i.strip()]
    site = {
        "site": {
            "name": site_name,
            "state": state,
            "timezone": tz,
            "device": device_name,
            "industries": industries,
            "industry_name": str(site_cfg.get("industry_name") or "").strip(),
            "attributes": parse_key_values(site_cfg.get("attributes") or ""),
        },
        "channels": channels,
    }
    device = {
        "device": {
            "name": str(site_cfg.get("device_label") or "").strip() or device_name,
            "connection": connection,
            "polling": polling,
        },
        "tags": tags,
    }
    return device, site


def fingerprint(*texts: str) -> str:
    return hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()


def state_names() -> list:
    if not STATES_DIR.exists():
        return []
    out = []
    for p in sorted(STATES_DIR.glob("*.yaml")):
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            out.append(str(raw.get("state") or p.stem.upper()))
        except Exception:
            out.append(p.stem.upper())
    return out


def template_industries() -> dict:
    if not INDUSTRIES_FILE.exists():
        return {}
    raw = yaml.safe_load(INDUSTRIES_FILE.read_text(encoding="utf-8")) or {}
    return raw.get("industries") or {}


def validate_texts(site_text: str, device_text: str, state_name: str, industry: str):
    """Validates through the collector's own loaders in a temp folder.
    Returns (profile, errors)."""
    errors = []
    try:
        load_state(state_name)
    except Exception as exc:
        errors.append(f"state rules: {exc}")
    if industry:
        industries = template_industries()
        if industry not in industries:
            errors.append(f"industry '{industry}' is not in {INDUSTRIES_FILE}")

    original_dir = dp.DEVICES_DIR
    profile = None
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        try:
            device_name = yaml.safe_load(site_text)["site"]["device"]
            (tmpdir / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
            (tmpdir / "site.yaml").write_text(site_text, encoding="utf-8")
            dp.DEVICES_DIR = tmpdir
            profile = load_site_profile(tmpdir / "site.yaml")
        except Exception as exc:
            errors.append(str(exc))
        finally:
            dp.DEVICES_DIR = original_dir
    return profile, errors


def example_rows() -> list:
    """Loads the current simulator site/device files into channel rows."""
    site_path = SITES_DIR / "simulator_site.yaml"
    if not site_path.exists():
        return default_rows()
    site_raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    device_name = str((site_raw.get("site") or {}).get("device") or "simulator")
    device_path = DEVICES_DIR / f"{device_name}.yaml"
    if not device_path.exists():
        return default_rows()
    device_raw = yaml.safe_load(device_path.read_text(encoding="utf-8")) or {}
    tags = {str(t["key"]): t for t in (device_raw.get("tags") or [])}
    rows = []
    for ch in site_raw.get("channels") or []:
        mt = tags.get(str(ch.get("minute")), {})
        mts = tags.get(str(ch.get("minute_ts")), {})
        bt = tags.get(str(ch.get("block")), {})
        bts = tags.get(str(ch.get("block_ts")), {})
        smap = mt.get("status_map") or {}
        smap_text = ",".join(f"{k}:{v}" for k, v in smap.items()) or DEFAULT_STATUS_MAP
        rows.append({
            "station": ch.get("station", ""),
            "type": ch.get("type", "STACK"),
            "process": ch.get("process", ""),
            "parameter": ch.get("parameter", ""),
            "pollutant": ch.get("pollutant", ch.get("parameter", "")),
            "unit": ch.get("unit", ""),
            "minute_addr": mt.get("address"),
            "minute_status_addr": mt.get("status_address"),
            "minute_ts_addr": mts.get("address"),
            "block_addr": bt.get("address"),
            "block_status_addr": bt.get("status_address"),
            "block_ts_addr": bts.get("address"),
            "word_order": mt.get("word_order", "big"),
            "status_map": smap_text,
            "scale": mt.get("scale", 1.0),
            "offset": mt.get("offset", 0.0),
            "min": mt.get("min"),
            "max": mt.get("max"),
        })
    return rows or default_rows()


# ---- UI -------------------------------------------------------------------

def show_readings(profile) -> None:
    source = ModbusSource(profile)
    try:
        source._ensure_connected()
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
        "1-min value": None if r.minute_value is None else round(r.minute_value, 3),
        "1-min flag": r.minute_status, "1-min time": fmt_t(r.minute_start),
        "15-min value": None if r.block_value is None else round(r.block_value, 3),
        "15-min flag": r.block_status, "15-min time": fmt_t(r.block_start),
        "unit": r.unit, "error": r.error or "",
    } for r in readings]
    df = pd.DataFrame(rows)
    usable = int((df["1-min flag"] == "U").sum())
    st.write(f"Read at {datetime.now(ZoneInfo(profile.timezone)):%Y-%m-%d %H:%M:%S}. "
             f"{usable}/{len(df)} channels have a usable 1-minute value.")
    st.dataframe(df, width="stretch", hide_index=True)
    st.caption("Compare these values with the DAS's own screen before saving or running the collector.")


def page_onboarding() -> None:
    st.caption("Fill in what the DAS cannot tell us: factory details, connection, and channel register "
               "addresses. Validate, test the connection read-only, then save.")

    t1, t2, t3, t4 = st.tabs([
        "1. Factory & compliance", "2. Connection", "3. Stations & channels", "4. Test & save",
    ])

    with t1:
        c1, c2 = st.columns(2)
        with c1:
            site_file = st.text_input("Site file name (saved as config/sites/<name>.yaml)",
                                      value="new_site", key="site_file")
            site_name = st.text_input("Factory / site name", value="New factory", key="site_name")
            states = state_names() or ["CPCB_MPCB"]
            state = st.selectbox("State rules", states, key="state_name")
            timezone = st.text_input("Timezone", value="Asia/Kolkata", key="timezone")
        with c2:
            device_name = st.text_input("Logger / device model (config/devices/<name>.yaml)",
                                        value="new_logger", key="device_name")
            device_label = st.text_input("Logger display name", value="Factory DAS", key="device_label")
            industries = template_industries()
            ind_options = ["(none)"] + sorted(industries.keys())
            industry = st.selectbox("Industry (compliance limits)", ind_options, key="industry")
            industry_name = st.text_input("Industry label stored in DB",
                                          value="", key="industry_name")
        c3, c4 = st.columns(2)
        with c3:
            industry_codes = st.text_input("Industry codes (comma separated, for site file)",
                                           value="", key="industry_codes",
                                           help="e.g. DISTILLERY. Leave blank if not using compliance limits.")
        with c4:
            attributes = st.text_input("Variant attributes (key=value, comma separated)",
                                       value="", key="attributes",
                                       help="e.g. commissioned=after_2014_08_25")
        st.caption("Process names are entered per channel in tab 3; they are stored in station_metadata.")

    with t2:
        c1, c2, c3 = st.columns(3)
        with c1:
            conn_type = st.selectbox("Connection type", ["tcp", "rtu"], key="conn_type")
            if conn_type == "tcp":
                host = st.text_input("Host / IP", value="127.0.0.1", key="host")
                port = st.number_input("Port", min_value=1, max_value=65535, value=502, step=1, key="port")
            with_c = st.number_input("Unit / slave ID", min_value=0, max_value=247, value=1, step=1,
                                     key="unit_id")
        with c2:
            timeout_s = st.number_input("Timeout (s)", min_value=0.1, value=3.0, step=0.1, key="timeout_s")
            interval_s = st.number_input("Poll interval (s)", min_value=1.0, value=10.0, step=1.0,
                                         key="interval_s")
            retries = st.number_input("Retries", min_value=1, value=3, step=1, key="retries")
        with c3:
            backoff_s = st.number_input("Retry backoff (s)", min_value=0.0, value=1.0, step=0.1,
                                        key="backoff_s")
            if conn_type == "rtu":
                serial_port = st.text_input("Serial port", value="COM1", key="serial_port")
                baudrate = st.number_input("Baud rate", min_value=300, value=9600, step=100, key="baudrate")
                parity = st.selectbox("Parity", ["N", "E", "O"], key="parity")
                stopbits = st.selectbox("Stop bits", [1, 2], key="stopbits")
        st.caption("Values are float32 (2 registers, word order big/little); timestamps are uint32 "
                   "Unix seconds. Status codes map to U/C/Z/M/D/F.")

    with t3:
        st.write("One row per channel (station + pollutant). Register addresses are holding-register "
                 "addresses from the DAS vendor document.")
        if "ch_version" not in st.session_state:
            st.session_state.ch_version = 0
        if "rows_df" not in st.session_state:
            st.session_state.rows_df = _rows_df(default_rows())

        b1, b2 = st.columns([1, 1])
        with b1:
            if st.button("Load example from simulator files"):
                st.session_state.rows_df = _rows_df(example_rows())
                st.session_state.ch_version += 1
                st.session_state.pop("tested_for", None)
        with b2:
            if st.button("Clear rows"):
                st.session_state.rows_df = _rows_df(default_rows())
                st.session_state.ch_version += 1
                st.session_state.pop("tested_for", None)

        edited = st.data_editor(
            st.session_state.rows_df,
            num_rows="dynamic",
            width="stretch",
            key=f"channel_editor_{st.session_state.ch_version}",
            column_config={
                "type": st.column_config.SelectboxColumn("type", options=["STACK", "EFFLUENT"]),
                "word_order": st.column_config.SelectboxColumn("word_order", options=["big", "little"]),
                "status_map": st.column_config.TextColumn(
                    "status_map", help="code:flag pairs, e.g. " + DEFAULT_STATUS_MAP),
            },
        )
        channel_rows = edited.to_dict("records")

    with t4:
        conn_cfg = {
            "type": conn_type, "timeout_s": float(timeout_s), "unit_id": int(with_c),
            "interval_s": float(interval_s), "retries": int(retries), "backoff_s": float(backoff_s),
        }
        if conn_type == "tcp":
            conn_cfg.update({"host": host, "port": int(port)})
        else:
            conn_cfg.update({
                "serial_port": serial_port, "baudrate": int(baudrate),
                "parity": parity, "stopbits": int(stopbits),
            })
        site_cfg = {
            "name": site_name, "state": state, "timezone": timezone,
            "device_label": device_label,
            "industries": industry_codes,
            "industry_name": industry_name,
            "attributes": attributes,
        }

        try:
            device_dict, site_dict = build_configs(channel_rows, device_name, site_cfg, conn_cfg)
            site_text = yaml.safe_dump(site_dict, sort_keys=False, allow_unicode=True)
            device_text = yaml.safe_dump(device_dict, sort_keys=False, allow_unicode=True)
        except Exception as exc:
            st.error(f"Fix the onboarding inputs: {exc}")
            return

        current = fingerprint(site_text, device_text)
        with st.expander("Preview generated device and site YAML"):
            st.write("**config/devices/" + device_name + ".yaml**")
            st.code(device_text, language="yaml")
            st.write("**config/sites/" + site_file + ".yaml**")
            st.code(site_text, language="yaml")

        if st.button("1. Validate"):
            profile, errors = validate_texts(site_text, device_text, state, industry if industry != "(none)" else "")
            if errors:
                st.session_state.pop("validated_for", None)
                st.session_state.pop("tested_for", None)
                st.error("\n".join(errors))
            else:
                st.session_state["validated_for"] = current
                st.success(f"Valid: {len(profile.channels)} channels, state {profile.state}.")

        if st.button("2. Test connection (read-only)"):
            profile, errors = validate_texts(site_text, device_text, state, industry if industry != "(none)" else "")
            if errors:
                st.error("\n".join(errors))
            else:
                show_readings(profile)
                st.session_state["tested_for"] = current

        tested = st.session_state.get("tested_for") == current
        st.write("Connection tested for these exact files." if tested
                 else "Connection not tested for these files yet.")
        if st.button("3. Save files", disabled=not tested):
            SITES_DIR.mkdir(parents=True, exist_ok=True)
            DEVICES_DIR.mkdir(parents=True, exist_ok=True)
            (DEVICES_DIR / f"{device_name}.yaml").write_text(device_text, encoding="utf-8")
            (SITES_DIR / f"{site_file}.yaml").write_text(site_text, encoding="utf-8")
            st.success(f"Saved config/devices/{device_name}.yaml and config/sites/{site_file}.yaml. "
                       f"Run: python -m gateway.collector config/sites/{site_file}.yaml")
            st.caption("If the table station_metadata does not exist yet, run sql/metadata_schema.sql "
                       "in PGAdmin once. Station labels stored in the site file are used when the DAS "
                       "has no metadata registers.")


def page_scanner() -> None:
    st.header("Register scanner (read-only helper)")
    st.caption("For finding addresses on an unknown DAS. Reads holding registers and shows raw words "
               "and common float interpretations. Cross-check with the DAS's own screen.")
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
    with c3:
        start = st.number_input("Start address", min_value=0, value=0, step=1, key="scan_start")
        count = st.number_input("Register count (max 500)", min_value=2, max_value=500, value=60, step=1,
                                key="scan_count")

    if st.button("Scan registers"):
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
            addr = int(start)
            while remaining > 0:
                chunk = min(remaining, 100)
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
            {"address": a, "decimal": v, "hex": f"0x{v:04X}"} for a, v in sorted(regs.items())
        ])
        st.subheader("Raw holding registers")
        st.dataframe(raw_df, width="stretch", hide_index=True)

        pair_rows = []
        addrs = sorted(regs)
        for a in addrs:
            if a + 1 not in regs:
                continue
            hi, lo = regs[a], regs[a + 1]
            big = struct.unpack(">f", struct.pack(">HH", hi, lo))[0]
            little = struct.unpack(">f", struct.pack(">HH", lo, hi))[0]
            pair_rows.append({
                "address": f"{a}-{a + 1}",
                "uint32 big": (hi << 16) | lo,
                "uint32 little": (lo << 16) | hi,
                "float32 big": round(big, 4) if math.isfinite(big) else "NaN",
                "float32 little": round(little, 4) if math.isfinite(little) else "NaN",
            })
        st.subheader("Pair interpretations (use with the DAS display to identify addresses)")
        st.dataframe(pd.DataFrame(pair_rows), width="stretch", hide_index=True)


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
