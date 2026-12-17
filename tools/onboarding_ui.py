"""Factory onboarding UI. Collects everything a real DAS cannot tell us automatically,
validates it, tests the connection read-only, and saves the device + site config files.

    streamlit run tools/onboarding_ui.py

Also has a register scanner helper (sidebar) to find raw register addresses on an unknown DAS.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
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

from common import compliance as _compliance
from common import device_profile as dp
from common.device_profile import load_site_profile
from common.state_rules import load_state, match_state_for_geography
from gateway.modbus_source import ModbusSource
from tools.validate_site import LiveCheck, validate_live, validate_profile

SITES_DIR = dp.SITES_DIR
DEVICES_DIR = dp.DEVICES_DIR
STATES_DIR = ROOT / "config" / "states"
INDUSTRIES_FILE = ROOT / "config" / "compliance" / "industries.yaml"
DEFAULT_STATUS_MAP = "0:U,1:C,2:M,3:F,4:Z,5:D"
VALID_FLAGS = set("UCZMDF")
VALID_WORD_ORDERS = ["ABCD", "CDAB", "BADC", "DCBA"]

CHANNEL_COLS = [
    "station", "type", "process", "parameter", "pollutant", "unit",
    "minute_addr", "minute_status_addr", "minute_ts_addr",
    "block_addr", "block_status_addr", "block_ts_addr",
    "datatype", "word_order", "status_map", "scale", "offset", "min", "max",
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
        "datatype": "float32", "word_order": "ABCD", "status_map": DEFAULT_STATUS_MAP,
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


def _word_order(text: str) -> str:
    order = dp.WORD_ORDER_ALIASES.get(str(text).strip().lower(),
                                     str(text).strip().upper())
    if order not in dp.VALID_WORD_ORDERS:
        raise ValueError(f"word_order must be one of {sorted(dp.VALID_WORD_ORDERS)}, got {text!r}")
    return order


def _status_text(mapping: dict) -> str:
    return ",".join(f"{k}:{v}" for k, v in mapping.items()) or DEFAULT_STATUS_MAP


def build_configs(rows: list, device_name: str, site_cfg: dict, conn_cfg: dict) -> tuple:
    """Builds the device and site dictionaries from the onboarding form values.

    Emits a profile_version: 2 repeating layout when the rows form a uniform layout,
    otherwise emits explicit tags (still fully supported by the loader)."""
    device_name = str(device_name or "").strip()
    if not device_name:
        raise ValueError("device name is required")
    site_name = str(site_cfg.get("name") or "").strip()
    if not site_name:
        raise ValueError("site name is required")
    site_id = str(site_cfg.get("site_id") or "").strip()
    if not site_id:
        raise ValueError("site ID is required (stable database key)")
    if not dp.SITE_ID_RE.fullmatch(site_id):
        raise ValueError(f"site ID {site_id!r} must be 1-40 letters/digits/_/-, starting alphanumeric")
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

    parsed = []
    for row_no, row in enumerate(rows, start=1):
        if not _cell(row, "station") and not _cell(row, "parameter"):
            continue
        station = _text(row, "station")
        parameter = _text(row, "parameter")
        if not station:
            raise ValueError(f"row {row_no}: station is required")
        if not parameter:
            raise ValueError(f"row {row_no}: parameter is required")
        stype = _text(row, "type", "STACK").upper()
        if stype not in ("STACK", "EFFLUENT"):
            raise ValueError(f"row {row_no}: type must be STACK or EFFLUENT")
        datatype = _text(row, "datatype", "float32").lower()
        if datatype not in dp.VALID_DATATYPES:
            raise ValueError(f"row {row_no}: datatype must be one of {sorted(dp.VALID_DATATYPES)}")
        word_order = _word_order(_text(row, "word_order", "ABCD"))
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
        block_addr = _int(row, "block_addr", default=None, required=False)
        block_status_addr = _int(row, "block_status_addr", default=None, required=False)
        block_ts_addr = _int(row, "block_ts_addr", default=None, required=False)
        if block_addr is None and block_ts_addr is not None:
            raise ValueError(f"row {row_no}: block_ts_addr needs block_addr")
        if block_addr is not None and block_ts_addr is None:
            # A block value without a timestamp is allowed by the profile format.
            block_ts_addr = None

        parsed.append({
            "station": station, "type": stype, "process": _text(row, "process"),
            "parameter": parameter, "pollutant": _text(row, "pollutant", parameter),
            "unit": _text(row, "unit"), "datatype": datatype, "word_order": word_order,
            "status_map": status_map, "scale": scale, "offset": offset,
            "min": min_val, "max": max_val,
            "minute_addr": minute_addr, "minute_status_addr": minute_status_addr,
            "minute_ts_addr": minute_ts_addr, "block_addr": block_addr,
            "block_status_addr": block_status_addr, "block_ts_addr": block_ts_addr,
        })
    if not parsed:
        raise ValueError("add at least one channel row (station + parameter)")

    ctype = str(conn_cfg.get("type", "tcp")).lower()
    connection = {
        "type": ctype,
        "timeout_s": float(conn_cfg.get("timeout_s", 3)),
        "unit_id": int(conn_cfg.get("unit_id", 1)),
        "address_base": int(conn_cfg.get("address_base", 0)),
        "register": str(conn_cfg.get("register", "holding")).lower(),
    }
    if connection["register"] not in dp.VALID_REGISTERS:
        raise ValueError(f"register must be one of {sorted(dp.VALID_REGISTERS)}")
    if connection["address_base"] < 0:
        raise ValueError("address_base cannot be negative")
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
    site_meta = {
        "site_id": site_id,
        "name": site_name,
        "state": state,
        "timezone": tz,
        "device": device_name,
        "industries": industries,
        "industry_name": str(site_cfg.get("industry_name") or "").strip(),
        "attributes": parse_key_values(site_cfg.get("attributes") or ""),
    }
    # Additive factory/company intro fields; omitted when blank for backward compatibility.
    for key in ("address", "city", "district", "state_name"):
        value = str(site_cfg.get(key) or "").strip()
        if value:
            site_meta[key] = value
    conditions = site_cfg.get("conditions")
    if isinstance(conditions, dict) and conditions:
        site_meta["conditions"] = conditions
    site = {
        "site": site_meta,
        "channels": [],
    }

    layout = _uniform_layout(parsed)
    if layout is not None:
        device = {
            "profile_version": 2,
            "device": {
                "name": str(site_cfg.get("device_label") or "").strip() or device_name,
                "connection": connection,
                "polling": polling,
                "layout": layout,
            },
        }
        for i, p in enumerate(parsed):
            ch = {
                "index": i, "station": p["station"], "type": p["type"],
                "process": p["process"], "parameter": p["parameter"],
                "pollutant": p["pollutant"], "unit": p["unit"],
            }
            if p["scale"] != 1.0:
                ch["scale"] = p["scale"]
            if p["offset"] != 0.0:
                ch["offset"] = p["offset"]
            if p["min"] is not None:
                ch["min"] = p["min"]
            if p["max"] is not None:
                ch["max"] = p["max"]
            site["channels"].append(ch)
        return device, site

    tags, channels = [], []
    for n, p in enumerate(parsed, start=1):
        no = f"{n:02d}"
        count = dp.DATATYPE_REGS[p["datatype"]]
        min_tag = {
            "key": f"ch{no}_min", "address": p["minute_addr"], "count": count,
            "datatype": p["datatype"], "word_order": p["word_order"],
            "scale": p["scale"], "offset": p["offset"],
        }
        if p["minute_status_addr"] is not None:
            min_tag["status_address"] = p["minute_status_addr"]
            min_tag["status_map"] = p["status_map"]
        if p["min"] is not None:
            min_tag["min"] = p["min"]
        if p["max"] is not None:
            min_tag["max"] = p["max"]
        tags.append(min_tag)
        tags.append({
            "key": f"ch{no}_min_ts", "address": p["minute_ts_addr"], "count": 2,
            "datatype": "uint32", "word_order": p["word_order"],
        })
        if p["block_addr"] is not None:
            blk_tag = {
                "key": f"ch{no}_blk", "address": p["block_addr"], "count": count,
                "datatype": p["datatype"], "word_order": p["word_order"],
                "scale": p["scale"], "offset": p["offset"],
            }
            if p["block_status_addr"] is not None:
                blk_tag["status_address"] = p["block_status_addr"]
                blk_tag["status_map"] = p["status_map"]
            if p["min"] is not None:
                blk_tag["min"] = p["min"]
            if p["max"] is not None:
                blk_tag["max"] = p["max"]
            tags.append(blk_tag)
            if p["block_ts_addr"] is not None:
                tags.append({
                    "key": f"ch{no}_blk_ts", "address": p["block_ts_addr"], "count": 2,
                    "datatype": "uint32", "word_order": p["word_order"],
                })
        ch = {
            "station": p["station"], "type": p["type"], "process": p["process"],
            "parameter": p["parameter"], "pollutant": p["pollutant"], "unit": p["unit"],
            "minute": f"ch{no}_min", "minute_ts": f"ch{no}_min_ts",
        }
        if p["block_addr"] is not None:
            ch["block"] = f"ch{no}_blk"
            if p["block_ts_addr"] is not None:
                ch["block_ts"] = f"ch{no}_blk_ts"
        site["channels"].append(ch)

    device = {
        "device": {
            "name": str(site_cfg.get("device_label") or "").strip() or device_name,
            "connection": connection,
            "polling": polling,
        },
        "tags": tags,
    }
    return device, site


def _uniform_layout(parsed: list):
    """Return a v2 layout dict when every row is the same channel block, else None."""
    p0 = parsed[0]
    keys = ("datatype", "word_order", "status_map")
    for p in parsed[1:]:
        if any(p[k] != p0[k] for k in keys):
            return None
        # presence of status/block fields must match, values are offsets relative to the block base
        if any((p[k] is not None) != (p0[k] is not None) for k in
               ("minute_status_addr", "block_addr", "block_status_addr", "block_ts_addr")):
            return None

    if len(parsed) > 1:
        stride = parsed[1]["minute_addr"] - parsed[0]["minute_addr"]
        if stride <= 0:
            return None
        for i, p in enumerate(parsed):
            if p["minute_addr"] != p0["minute_addr"] + i * stride:
                return None
    else:
        stride = max(10, dp.DATATYPE_REGS[p0["datatype"]] + 8)

    field_names = ["minute_value", "minute_ts"]
    if p0["minute_status_addr"] is not None:
        field_names.append("minute_status")
    if p0["block_addr"] is not None:
        field_names.append("block_value")
        if p0["block_status_addr"] is not None:
            field_names.append("block_status")
        if p0["block_ts_addr"] is not None:
            field_names.append("block_ts")

    def addr_of(p, name):
        return {
            "minute_value": p["minute_addr"], "minute_status": p["minute_status_addr"],
            "minute_ts": p["minute_ts_addr"], "block_value": p["block_addr"],
            "block_status": p["block_status_addr"], "block_ts": p["block_ts_addr"],
        }[name]

    # Use the lowest field address of the first channel as the channel block base.
    base = min(addr_of(p0, f) for f in field_names if addr_of(p0, f) is not None)
    offsets = {f: addr_of(p0, f) - base for f in field_names
               if addr_of(p0, f) is not None}
    for i, p in enumerate(parsed):
        for f, off in offsets.items():
            if addr_of(p, f) != base + i * stride + off:
                return None
    if base < 0 or any(o < 0 for o in offsets.values()):
        return None
    sizes = {"minute_value": dp.DATATYPE_REGS[p0["datatype"]], "minute_status": 1,
             "minute_ts": 2, "block_value": dp.DATATYPE_REGS[p0["datatype"]],
             "block_status": 1, "block_ts": 2}
    if any(off + sizes[f] > stride for f, off in offsets.items()):
        return None

    return {
        "base": base,
        "stride": stride,
        "value_datatype": p0["datatype"],
        "value_word_order": p0["word_order"],
        "ts_datatype": "uint32",
        "ts_word_order": p0["word_order"],
        "status_map": dict(p0["status_map"]),
        "fields": offsets,
    }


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


def example_rows() -> list:
    """Loads the current simulator site/device files into channel rows (v2 layout or legacy tags)."""
    site_path = SITES_DIR / "simulator_site.yaml"
    if not site_path.exists():
        return default_rows()
    site_raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    device_name = str((site_raw.get("site") or {}).get("device") or "simulator")
    device_path = DEVICES_DIR / f"{device_name}.yaml"
    if not device_path.exists():
        return default_rows()
    device_raw = yaml.safe_load(device_path.read_text(encoding="utf-8")) or {}
    d = device_raw.get("device") or {}
    rows = []
    if "layout" in d:
        layout = d["layout"]
        fields = {str(k): int(v) for k, v in (layout.get("fields") or {}).items()}
        base, stride = int(layout.get("base", 0)), int(layout.get("stride", 0))
        smap = layout.get("status_map") or {}
        smap_text = _status_text(smap)
        for i, ch in enumerate(site_raw.get("channels") or []):
            idx = int(ch.get("index", i))
            b = base + idx * stride
            rows.append({
                "station": ch.get("station", ""), "type": ch.get("type", "STACK"),
                "process": ch.get("process", ""), "parameter": ch.get("parameter", ""),
                "pollutant": ch.get("pollutant", ch.get("parameter", "")),
                "unit": ch.get("unit", ""),
                "minute_addr": b + fields.get("minute_value", 0),
                "minute_status_addr": b + fields["minute_status"] if "minute_status" in fields else None,
                "minute_ts_addr": b + fields["minute_ts"],
                "block_addr": b + fields["block_value"] if "block_value" in fields else None,
                "block_status_addr": b + fields["block_status"] if "block_status" in fields else None,
                "block_ts_addr": b + fields["block_ts"] if "block_ts" in fields else None,
                "datatype": layout.get("value_datatype", "float32"),
                "word_order": layout.get("value_word_order", "ABCD"),
                "status_map": smap_text,
                "scale": ch.get("scale", layout.get("scale", 1.0)),
                "offset": ch.get("offset", layout.get("offset", 0.0)),
                "min": ch.get("min"), "max": ch.get("max"),
            })
        return rows or default_rows()

    tags = {str(t["key"]): t for t in (device_raw.get("tags") or [])}
    for ch in site_raw.get("channels") or []:
        mt = tags.get(str(ch.get("minute")), {})
        mts = tags.get(str(ch.get("minute_ts")), {})
        bt = tags.get(str(ch.get("block")), {})
        bts = tags.get(str(ch.get("block_ts")), {})
        smap = mt.get("status_map") or {}
        rows.append({
            "station": ch.get("station", ""), "type": ch.get("type", "STACK"),
            "process": ch.get("process", ""), "parameter": ch.get("parameter", ""),
            "pollutant": ch.get("pollutant", ch.get("parameter", "")),
            "unit": ch.get("unit", ""),
            "minute_addr": mt.get("address"), "minute_status_addr": mt.get("status_address"),
            "minute_ts_addr": mts.get("address"), "block_addr": bt.get("address"),
            "block_status_addr": bt.get("status_address"), "block_ts_addr": bts.get("address"),
            "datatype": mt.get("datatype", "float32"),
            "word_order": _word_order(mt.get("word_order", "ABCD")),
            "status_map": _status_text(smap),
            "scale": mt.get("scale", 1.0), "offset": mt.get("offset", 0.0),
            "min": mt.get("min"), "max": mt.get("max"),
        })
    return rows or default_rows()


# ---- UI -------------------------------------------------------------------

def show_readings(profile, live=None):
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

    rows = [{
        "station": r.station_id, "parameter": r.parameter,
        "1-min value": None if r.minute_value is None else round(r.minute_value, 3),
        "1-min flag": r.minute_status, "1-min time": fmt_t(r.minute_start),
        "15-min value": None if r.block_value is None else round(r.block_value, 3),
        "15-min flag": r.block_status, "15-min time": fmt_t(r.block_start),
        "unit": r.unit, "error": r.error or "",
    } for r in live.readings]
    df = pd.DataFrame(rows)
    usable = int((df["1-min flag"] == "U").sum())
    st.write(f"Read at {datetime.now(ZoneInfo(profile.timezone)):%Y-%m-%d %H:%M:%S}. "
             f"{usable}/{len(df)} channels have a usable 1-minute value.")
    st.dataframe(df, width="stretch", hide_index=True)
    if live.das:
        st.caption(f"DAS status registers: { {k: v for k, v in live.das.items() if k != 'errors'} }")
    st.caption("Compare these values with the DAS's own screen before saving or running the collector.")
    return live


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).strip().lower()).strip("_")


def _pretty_label(field: str) -> str:
    return field.replace("_", " ").strip().title()


def _parse_condition_spec(field: str, spec) -> dict | None:
    """Normalize any condition entry from industries.yaml into a UI widget descriptor."""
    if isinstance(spec, list):
        if not spec:
            return None
        return {
            "field": field,
            "label": _pretty_label(field),
            "input_type": "multiselect" if len(spec) > 12 else "select",
            "options": [str(x) for x in spec],
            "unit": "",
            "default": None,
            "help": "",
        }
    if isinstance(spec, dict):
        unit = str(spec.get("unit") or "").strip()
        label = str(spec.get("label") or _pretty_label(field)).strip()
        if unit and f"({unit})" not in label:
            label = f"{label} ({unit})"
        options = spec.get("options")
        raw_type = str(spec.get("input_type") or "").strip().lower()
        if isinstance(options, list) and options:
            input_type = "multiselect" if raw_type == "multiselect" or (not raw_type and len(options) > 12) else "select"
            return {
                "field": field,
                "label": label,
                "input_type": input_type,
                "options": [str(x) for x in options],
                "unit": unit,
                "default": spec.get("default"),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
        if raw_type in ("number", "float", "int") or "unit" in spec or "value" in spec:
            return {
                "field": field,
                "label": label,
                "input_type": "number",
                "options": [],
                "unit": unit,
                "default": spec.get("value"),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
        if raw_type == "text":
            return {
                "field": field,
                "label": label,
                "input_type": "text",
                "options": [],
                "unit": unit,
                "default": str(spec.get("value") or ""),
                "help": str(spec.get("description") or spec.get("help") or "").strip(),
            }
    return None


def _industry_conditions(industry_code: str) -> dict | None:
    """Read monitoring conditions for an industry from industries.yaml."""
    return _compliance.industry_conditions(industry_code)


def _selected_keys_for_section(selected_conditions: dict, section: str) -> set[str]:
    """Normalized condition values for a monitoring section (with cross-section fallback)."""
    keys: set[str] = set()
    sec_vals = (selected_conditions or {}).get(section) or {}
    sources = [sec_vals] if sec_vals else list((selected_conditions or {}).values())
    for group in sources:
        if not isinstance(group, dict):
            continue
        for val in group.values():
            if isinstance(val, list):
                keys.update(_norm_key(v) for v in val if v is not None and str(v).strip())
            elif val is not None and str(val).strip():
                keys.add(_norm_key(val))
    return keys


def _resolve_param_limits(raw_limits, selected_keys: set[str]) -> tuple[float | None, float | None]:
    """Resolve (min, max) from fixed or condition-keyed limits in industries.yaml."""
    if raw_limits is None:
        return None, None
    if isinstance(raw_limits, (int, float)):
        return None, float(raw_limits)
    if not isinstance(raw_limits, dict):
        return None, None

    lo = next((raw_limits[k] for k in ("min", "min_exclusive", "limit_min")
               if raw_limits.get(k) is not None), None)
    hi = next((raw_limits[k] for k in ("max", "max_exclusive", "limit_max")
               if raw_limits.get(k) is not None), None)
    lo_f = None if lo is None else float(lo)
    hi_f = None if hi is None else float(hi)

    for k, v in raw_limits.items():
        if _norm_key(k) in selected_keys and v is not None:
            sub_lo, sub_hi = _resolve_param_limits(v, selected_keys)
            if sub_lo is not None:
                lo_f = sub_lo
            if sub_hi is not None:
                hi_f = sub_hi
    return lo_f, hi_f


def industry_parameter_preview(industry_code: str, selected_conditions: dict) -> list[dict]:
    """Return resolved stations, parameters, units, and compliance limits for the selected industry."""
    return _compliance.industry_parameter_preview(industry_code, selected_conditions)


def _short_station_id(industry_code: str, station_name: str, seen: set[str]) -> str:
    prefix = re.sub(r"[^A-Z0-9]+", "_", industry_code.upper()).strip("_")[:6]
    body = re.sub(r"[^A-Z0-9]+", "_", station_name.upper()).strip("_")
    cand = f"{prefix}_{body}" if prefix and not body.startswith(prefix) else body
    cand = (cand or "STATION")[:20].rstrip("_")
    if cand not in seen:
        seen.add(cand)
        return cand
    n = 2
    while True:
        suffix = f"_{n}"
        numbered = f"{cand[:20 - len(suffix)]}{suffix}"
        if numbered not in seen:
            seen.add(numbered)
            return numbered
        n += 1


def industry_channel_rows(industry_code: str, selected_conditions: dict) -> list[dict]:
    """Build channel editor rows for the selected industry with resolved limits."""
    items = industry_parameter_preview(industry_code, selected_conditions)
    if not items:
        return default_rows()
    station_ids: dict[tuple[str, str], str] = {}
    seen_ids: set[str] = set()
    rows = []
    for idx, item in enumerate(items):
        key = (item["section"], item["station_name"])
        if key not in station_ids:
            station_ids[key] = _short_station_id(industry_code, item["station_name"], seen_ids)
        base = idx * 10
        rows.append({
            "station": station_ids[key],
            "type": item["type"],
            "process": item["station_name"],
            "parameter": item["parameter"],
            "pollutant": item["pollutant"],
            "unit": item["unit"],
            "minute_addr": base,
            "minute_status_addr": base + 2,
            "minute_ts_addr": base + 3,
            "block_addr": base + 5,
            "block_status_addr": base + 7,
            "block_ts_addr": base + 8,
            "datatype": "float32",
            "word_order": "ABCD",
            "status_map": DEFAULT_STATUS_MAP,
            "scale": 1.0,
            "offset": 0.0,
            "min": item["min"],
            "max": item["max"],
        })
    return rows


def _sync_industry_defaults() -> None:
    """Keep industry_name and industry_codes synced when the user switches industry."""
    ind = st.session_state.get("industry", "(none)")
    industries = template_industries()
    if ind != "(none)" and ind in industries:
        st.session_state["industry_name"] = str(industries[ind].get("name") or ind)
        st.session_state["industry_codes"] = ind
    else:
        st.session_state["industry_name"] = ""
        st.session_state["industry_codes"] = ""
    st.session_state.pop("tested_for", None)
    st.session_state.pop("validated_for", None)


def sync_channel_limits(rows: list[dict], industry_code: str, selected_conditions: dict) -> list[dict]:
    """Update min/max on existing channel rows from the resolved industry limits without touching registers."""
    preview = industry_parameter_preview(industry_code, selected_conditions)
    updated = []
    for r in rows:
        row = dict(r)
        match = _compliance.match_preview_item(
            preview,
            station_type=str(row.get("type") or "").strip().upper(),
            station=str(row.get("station") or ""),
            process=str(row.get("process") or ""),
            pollutant=str(row.get("pollutant") or row.get("parameter") or ""),
        )
        if match is not None:
            row["min"] = match["min"]
            row["max"] = match["max"]
        updated.append(row)
    return updated


def _sync_state_from_geography() -> None:
    """Select the matching state rules board file when geographic state changes."""
    matched = match_state_for_geography(st.session_state.get("geo_state", ""))
    if matched and matched in (state_names() or []):
        st.session_state["state_name"] = matched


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
        live = validate_live(profile)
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
    st.caption("Fill in what the DAS cannot tell us: factory details, connection, and channel register "
               "addresses. Validate, test the connection read-only, then save.")

    t1, t2, t3, t4 = st.tabs([
        "1. Factory & compliance", "2. Connection", "3. Stations & channels", "4. Test & save",
    ])

    with t1:
        c1, c2 = st.columns(2)
        with c1:
            site_file = st.text_input("Site file / folder name (under config/sites)",
                                      value="new_site", key="site_file")
            site_id = st.text_input("Site ID (stable database key)", value="new_site", key="site_id",
                                    help="Letters, digits, '_' or '-'; used as site_id in PostgreSQL.")
            site_name = st.text_input("Company / factory name", value="New factory", key="site_name")
            states = state_names() or ["CPCB_MPCB"]
            default_state_idx = states.index("CPCB_MPCB") if "CPCB_MPCB" in states else 0
            state = st.selectbox("State board rules", states, index=default_state_idx,
                                 key="state_name",
                                 help="Rules file under config/states. Saved in sites.state and used by the DAS/collector.")
            timezone = st.text_input("Timezone", value="Asia/Kolkata", key="timezone")
            factory_folder = st.checkbox(
                "Save in a per-factory folder (site.yaml + device file together)", value=False,
                key="factory_folder",
                help="config/sites/<site_file>/site.yaml and the device file next to it.")
        with c2:
            device_name = st.text_input("Logger / device model (config/devices/<name>.yaml)",
                                        value="new_logger", key="device_name")
            device_label = st.text_input("Logger display name", value="Factory DAS", key="device_label")
            industries = template_industries()
            ind_options = ["(none)"] + sorted(industries.keys())
            industry = st.selectbox("Industry (compliance limits)", ind_options, key="industry",
                                    on_change=_sync_industry_defaults)
            industry_name = st.text_input("Industry label stored in DB",
                                          value="", key="industry_name")

        c3, c4 = st.columns(2)
        with c3:
            industry_codes = st.text_input("Industry codes (comma separated, for site file)",
                                           value="", key="industry_codes",
                                           help="e.g. SUGAR or DISTILLERY. Leave blank if not using compliance limits.")
        with c4:
            attributes = st.text_input("Extra site attributes (key=value, comma separated)",
                                       value="", key="attributes",
                                       help="Optional extra attributes; industry conditions below are saved automatically.")

        g1, g2 = st.columns(2)
        with g1:
            address = st.text_input("Factory address", value="", key="address")
            city = st.text_input("City", value="", key="city")
        with g2:
            district = st.text_input("District", value="", key="district")
            geo_state = st.text_input(
                "Geographic state", value="Maharashtra", key="geo_state",
                on_change=_sync_state_from_geography,
                help="State where the factory is located (e.g. Maharashtra, Gujarat). "
                     "Maps to the matching config/states board file; saved as state_name in PostgreSQL.")
            matched_state = match_state_for_geography(geo_state)
            if matched_state:
                st.caption(f"Matching board rules file: `{matched_state}`")
            else:
                st.caption("No board file mapped for this state; choose State board rules manually.")

        st.caption("Process names (e.g. Boiler stack, ETP Outlet, STP Outlet) are entered per channel in tab 3; "
                   "they are stored in station_metadata.")

        selected_conditions: dict = {}
        if industry and industry != "(none)":
            conds = _industry_conditions(industry)
            if conds:
                with st.expander(f"{industries[industry].get('name', industry)} — conditions", expanded=True):
                    for section, specs in conds.items():
                        st.markdown(f"**{section}**")
                        sec_selected = {}
                        cols = st.columns(2)
                        for idx, spec in enumerate(specs):
                            field = spec["field"]
                            wkey = f"cond_{industry}_{section}_{field}"
                            with cols[idx % 2]:
                                if spec["input_type"] == "multiselect":
                                    val = st.multiselect(
                                        spec["label"], spec["options"],
                                        key=wkey, help=spec["help"] or None,
                                    )
                                    if val:
                                        sec_selected[field] = val
                                elif spec["input_type"] == "select":
                                    opts = spec["options"]
                                    d_idx = opts.index(spec["default"]) if spec["default"] in opts else 0
                                    val = st.selectbox(
                                        spec["label"], opts, index=d_idx,
                                        key=wkey, help=spec["help"] or None,
                                    )
                                    sec_selected[field] = val
                                elif spec["input_type"] == "number":
                                    d_val = float(spec["default"]) if spec["default"] is not None else 0.0
                                    val = st.number_input(
                                        spec["label"], min_value=0.0, value=d_val, step=1.0,
                                        key=wkey, help=spec["help"] or None,
                                    )
                                    if val > 0:
                                        sec_selected[field] = val
                                else:
                                    val = st.text_input(
                                        spec["label"], value=str(spec["default"] or ""),
                                        key=wkey, help=spec["help"] or None,
                                    )
                                    if val.strip():
                                        sec_selected[field] = val.strip()
                        if sec_selected:
                            selected_conditions[section] = sec_selected
            else:
                st.info(f"{industries[industry].get('name', industry)} has no selectable conditions; fixed compliance limits apply.")

            preview = industry_parameter_preview(industry, selected_conditions)
            if preview:
                def _limit_text(p: dict) -> str:
                    lo, hi = p.get("min"), p.get("max")
                    if lo is not None and hi is not None:
                        return f"{lo:g} - {hi:g}"
                    if hi is not None:
                        return f"<= {hi:g}"
                    if lo is not None:
                        return f">= {lo:g}"
                    return "-"

                categories: dict[tuple, dict] = {}
                for p in preview:
                    ckey = (p["section"], p["type"], p["unit_name"], p["station_name"])
                    row = categories.setdefault(ckey, {
                        "Section": p["section"],
                        "Type": p["type"],
                        "Category": p["unit_name"] or "-",
                        "Station / Outlet": p["station_name"],
                        "Parameters": [],
                    })
                    unit_txt = f" ({p['unit']})" if p.get("unit") else ""
                    row["Parameters"].append(
                        f"{p['parameter']}{unit_txt} [{_limit_text(p)}]")
                category_df = pd.DataFrame([
                    {**row, "Parameters": ", ".join(row["Parameters"])}
                    for row in categories.values()
                ])

                with st.expander("Applicable parameters & compliance limits (live preview)", expanded=True):
                    st.caption("Station categories (one row per outlet, grouped like Sugar Industry):")
                    st.dataframe(category_df, width="stretch", hide_index=True)
                    with st.expander("All parameter rows & limits", expanded=False):
                        st.dataframe(pd.DataFrame([{
                            "Section": p["section"],
                            "Type": p["type"],
                            "Category": p["unit_name"] or "-",
                            "Station / Outlet": p["station_name"],
                            "Parameter": p["parameter"],
                            "Pollutant": p["pollutant"],
                            "Unit": p["unit"],
                            "Min": p["min"],
                            "Max": p["max"],
                        } for p in preview]), width="stretch", hide_index=True)
                    if st.button("Load these channels & limits into Tab 3", key="load_ind_t1"):
                        st.session_state.rows_df = _rows_df(industry_channel_rows(industry, selected_conditions))
                        st.session_state.ch_version += 1
                        st.session_state.pop("tested_for", None)
                        st.session_state.pop("validated_for", None)
                        st.success(f"Loaded {len(preview)} channels in {len(category_df)} station categories "
                                   f"for {industry} into Tab 3 (Stations & channels).")

        st.session_state["industry_conditions"] = selected_conditions

    with t2:
        c1, c2, c3 = st.columns(3)
        with c1:
            conn_type = st.selectbox("Connection type", ["tcp", "rtu"], key="conn_type")
            if conn_type == "tcp":
                host = st.text_input("Host / IP", value="127.0.0.1", key="host")
                port = st.number_input(
                    "Port", min_value=1, max_value=65535, value=502, step=1, key="port",
                    help="Real DAS Modbus TCP port is usually 502. For the General simulator you do not "
                         "need to match this: save the site, start General simulator in Collector & "
                         "Simulator (it assigns a free port), and the collector uses that generated port.")
            with_c = st.number_input("Unit / slave ID", min_value=0, max_value=247, value=1, step=1,
                                     key="unit_id")
        with c2:
            timeout_s = st.number_input("Timeout (s)", min_value=0.1, value=3.0, step=0.1, key="timeout_s")
            interval_s = st.number_input("Poll interval (s)", min_value=1.0, value=10.0, step=1.0,
                                         key="interval_s")
            retries = st.number_input("Retries", min_value=1, value=3, step=1)
        with c3:
            backoff_s = st.number_input("Retry backoff (s)", min_value=0.0, value=1.0, step=0.1,
                                        key="backoff_s")
            register_type = st.selectbox("Register type", ["holding", "input"], key="register_type",
                                         help="holding = FC3, input = FC4")
            address_base = st.number_input(
                "Address base", min_value=0, value=0, step=1, key="address_base",
                help="0 for 0-based protocol offsets, 1 for 1-based register numbers, "
                     "40001 for 4xxxx documented addresses.")
            if conn_type == "rtu":
                serial_port = st.text_input("Serial port", value="COM1", key="serial_port")
                baudrate = st.number_input("Baud rate", min_value=300, value=9600, step=100, key="baudrate")
                parity = st.selectbox("Parity", ["N", "E", "O"], key="parity")
                stopbits = st.selectbox("Stop bits", [1, 2], key="stopbits")
        st.caption("Device datatypes: uint16, int16, uint32, int32, float32, float64, int64. "
                   "Word orders: ABCD (big-endian), CDAB, BADC, DCBA. Timestamps are uint32 Unix "
                   "seconds. Status codes map to U/C/Z/M/D/F. Row addresses are documented addresses; "
                   "the loader subtracts the address base.")

    with t3:
        st.write("One row per channel (station + pollutant). Register addresses are register "
                 "addresses from the DAS vendor document. Leave block addresses blank if the DAS "
                 "publishes only 1-minute values.")
        if "ch_version" not in st.session_state:
            st.session_state.ch_version = 0
        if "rows_df" not in st.session_state:
            st.session_state.rows_df = _rows_df(default_rows())

        b1, b2, b3 = st.columns([1.4, 1.4, 1])
        with b1:
            if st.button("Load from selected industry", disabled=(industry == "(none)")):
                st.session_state.rows_df = _rows_df(industry_channel_rows(industry, selected_conditions))
                st.session_state.ch_version += 1
                st.session_state.pop("tested_for", None)
                st.session_state.pop("validated_for", None)
        with b2:
            if st.button("Load example from simulator files"):
                st.session_state.rows_df = _rows_df(example_rows())
                st.session_state.ch_version += 1
                st.session_state.pop("tested_for", None)
                st.session_state.pop("validated_for", None)
        with b3:
            if st.button("Clear rows"):
                st.session_state.rows_df = _rows_df(default_rows())
                st.session_state.ch_version += 1
                st.session_state.pop("tested_for", None)
                st.session_state.pop("validated_for", None)

        edited = st.data_editor(
            st.session_state.rows_df,
            num_rows="dynamic",
            width="stretch",
            key=f"channel_editor_{st.session_state.ch_version}",
            column_config={
                "type": st.column_config.SelectboxColumn("type", options=["STACK", "EFFLUENT"]),
                "datatype": st.column_config.SelectboxColumn(
                    "datatype", options=sorted(dp.VALID_DATATYPES)),
                "word_order": st.column_config.SelectboxColumn(
                    "word_order", options=VALID_WORD_ORDERS),
                "status_map": st.column_config.TextColumn(
                    "status_map", help="code:flag pairs, e.g. " + DEFAULT_STATUS_MAP),
            },
        )
        channel_rows = edited.to_dict("records")
        if industry != "(none)" and st.button("Sync min/max limits from Tab 1 conditions"):
            st.session_state.rows_df = _rows_df(
                sync_channel_limits(channel_rows, industry, selected_conditions))
            st.session_state.ch_version += 1
            st.session_state.pop("tested_for", None)
            st.session_state.pop("validated_for", None)
            st.rerun()

    with t4:
        conn_cfg = {
            "type": conn_type, "timeout_s": float(timeout_s), "unit_id": int(with_c),
            "interval_s": float(interval_s), "retries": int(retries), "backoff_s": float(backoff_s),
            "register": register_type, "address_base": int(address_base),
        }
        if conn_type == "tcp":
            conn_cfg.update({"host": host, "port": int(port)})
        else:
            conn_cfg.update({
                "serial_port": serial_port, "baudrate": int(baudrate),
                "parity": parity, "stopbits": int(stopbits),
            })
        site_cfg = {
            "site_id": site_id, "name": site_name, "state": state, "timezone": timezone,
            "device_label": device_label,
            "industries": industry_codes.strip() or (industry if industry != "(none)" else ""),
            "industry_name": (industry_name.strip()
                              or (industries[industry].get("name", "") if industry != "(none)" else "")),
            "attributes": attributes,
            "address": address, "city": city, "district": district,
            "state_name": geo_state,
            "conditions": st.session_state.get("industry_conditions") or {},
        }

        try:
            device_dict, site_dict = build_configs(channel_rows, device_name, site_cfg, conn_cfg)
            site_text = yaml.safe_dump(site_dict, sort_keys=False, allow_unicode=True)
            device_text = yaml.safe_dump(device_dict, sort_keys=False, allow_unicode=True)
        except Exception as exc:
            st.error(f"Fix the onboarding inputs: {exc}")
            return

        current = fingerprint(site_text, device_text)
        if factory_folder:
            site_path_preview = f"config/sites/{site_file}/site.yaml"
            device_path_preview = f"config/sites/{site_file}/{device_name}.yaml"
        else:
            site_path_preview = f"config/sites/{site_file}.yaml"
            device_path_preview = f"config/devices/{device_name}.yaml"

        with st.expander("Preview generated device and site YAML"):
            st.write("**" + device_path_preview + "**")
            st.code(device_text, language="yaml")
            st.write("**" + site_path_preview + "**")
            st.code(site_text, language="yaml")

        if st.button("1. Validate"):
            profile, errors = validate_texts(
                site_text, device_text, state, industry if industry != "(none)" else "")
            if errors:
                st.session_state.pop("validated_for", None)
                st.session_state.pop("tested_for", None)
                st.error("\n".join(errors))
            else:
                st.session_state["validated_for"] = current
                st.success(f"Valid: {len(profile.channels)} channels, site_id {profile.site_id}, "
                           f"state {profile.state}, profile v{profile.profile_version}.")
        validated = st.session_state.get("validated_for") == current
        if not validated:
            st.caption("Not validated for the current form values yet.")

        test_target = st.radio(
            "Test connection against",
            ["Real DAS (TCP/RTU, read-only)", "General simulator (temporary test, no save needed)"],
            horizontal=True, key="conn_test_target",
            help="Real DAS connects to the address on Tab 2. General simulator starts a temporary "
                 "parameter-driven simulator from this form, reads Modbus from it, shows readings, then stops it.")
        if st.button("2. Test connection (read-only)"):
            profile, errors = validate_texts(
                site_text, device_text, state, industry if industry != "(none)" else "")
            if errors:
                st.session_state.pop("tested_for", None)
                st.session_state.pop("sim_tested_for", None)
                st.error("\n".join(errors))
            elif test_target.startswith("General"):
                with st.spinner("Starting temporary General simulator and waiting for the first "
                                "1-minute value (up to ~1 minute)..."):
                    live, runtime_profile = _check_with_temp_general_simulator(site_text, device_text)
                if runtime_profile is not None:
                    show_readings(runtime_profile, live)
                else:
                    for e in live.errors:
                        st.error(e)
                if live.ok:
                    st.session_state["sim_tested_for"] = current
                    st.success("General simulator test passed: Modbus reads and 1-minute values work. "
                               "(Temporary test simulator was stopped; no site files were saved.)")
                else:
                    st.session_state.pop("sim_tested_for", None)
            else:
                live = show_readings(profile)
                if live.ok:
                    st.session_state["tested_for"] = current
                    st.success("Real DAS live validation passed.")
                else:
                    st.session_state.pop("tested_for", None)

        tested = st.session_state.get("tested_for") == current
        sim_tested = st.session_state.get("sim_tested_for") == current
        st.write("Offline validation: passed" if validated else "Offline validation: not passed / stale.")
        if tested:
            st.write("Real DAS connection tested for these exact files.")
        elif sim_tested:
            st.write("General simulator test passed for these exact files (temporary test stopped).")
        else:
            st.write("Connection not tested for these files yet.")
        if not tested:
            st.caption("Live connection test is optional when creating a new simulated site: validate offline, "
                       "then use '4. Save & start General simulator' (or save and start it from "
                       "'Collector & Simulator').")
        save_col, start_col = st.columns(2)
        with save_col:
            save_clicked = st.button("3. Save files", disabled=not validated, use_container_width=True)
        with start_col:
            start_clicked = st.button("4. Save & start General simulator", disabled=not validated,
                                      type="primary", use_container_width=True,
                                      help="Saves the site, then starts the parameter-driven General simulator "
                                           "for this site on a free port.")
        if save_clicked or start_clicked:
            saved_site = _write_onboarded_site(
                factory_folder, site_file, device_name, site_text, device_text)
            rel = saved_site.relative_to(ROOT) if str(saved_site).startswith(str(ROOT)) else saved_site
            st.success(f"Saved {site_path_preview} and {device_path_preview}. "
                       f"Start collecting from '3. Collector & Simulator' (or run: python -m gateway.collector {rel})")
            st.caption(_upsert_site_to_db(saved_site))
            st.caption("The collector upserts the site row, station labels, minute values and DAS "
                       "blocks into PostgreSQL. Run sql/schema.sql (or sql/migrate_add_company_info.sql on an "
                       "existing database) once.")
            if start_clicked:
                try:
                    from tools.process_control import start_site_simulator

                    saved_profile = load_site_profile(saved_site)
                    entry = start_site_simulator(saved_profile.site_id, str(saved_site))
                    st.success(
                        f"General simulator started for **{saved_profile.name}** (`{saved_profile.site_id}`) "
                        f"on port **{entry.get('port')}** (PID {entry.get('pid')}). "
                        "Now open 'Collector & Simulator' and click Start on this site's collector.")
                except Exception as exc:
                    st.error(f"Saved files, but could not start General simulator: {exc}")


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
