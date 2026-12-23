"""Legacy site/device YAML builder (moved unchanged from tools/onboarding_ui.py).

Builds the profile_version 2 (uniform layout) or explicit-tag device file and the
site file that common.device_profile.load_site_profile, the collector, the DAS
simulator tooling and the register scanner already understand.
"""
from __future__ import annotations

import math
from zoneinfo import ZoneInfo

from common import device_profile as dp

DEFAULT_STATUS_MAP = "0:U,1:C,2:M,3:F,4:Z,5:D"
VALID_FLAGS = set("UCZMDF")
VALID_WORD_ORDERS = ["ABCD", "CDAB", "BADC", "DCBA"]

CHANNEL_COLS = [
    "station", "type", "process", "parameter", "pollutant", "unit",
    "minute_addr", "minute_status_addr", "minute_ts_addr",
    "block_addr", "block_status_addr", "block_ts_addr",
    "datatype", "word_order", "status_map", "scale", "offset",
]


def _blank_row() -> dict:
    return {
        "station": "", "type": "STACK", "process": "", "parameter": "",
        "pollutant": "", "unit": "",
        "minute_addr": 0, "minute_status_addr": 2, "minute_ts_addr": 3,
        "block_addr": 5, "block_status_addr": 7, "block_ts_addr": 8,
        "datatype": "float32", "word_order": "ABCD", "status_map": DEFAULT_STATUS_MAP,
        "scale": 1.0, "offset": 0.0,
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


# Device options for other kinds of DAS (common/device_profile.py). Blank = default, and
# with every option at its default the files are written exactly as before.
DAS_OPTION_DEFAULTS = {"das_type": "das_averages", "status_type": "code", "status_bits": "",
                       "ts_format": "unix", "period_minutes": ""}
DAS_TYPE_LABELS = {
    "das_averages": "DAS sends 1-min (+15-min) averages",
    "instant": "DAS sends live values only (collector averages)",
    "period_15m": "DAS sends 15-min values only",
    "period_1h": "DAS sends 1-hour values only",
    "period_n": "DAS sends averages every N minutes (enter N in 'every N min')",
}
TS_FORMAT_LABELS = {"unix": "Unix seconds", "unix_ms": "Unix milliseconds",
                    "datetime6": "6 registers Y M D h m s", "none": "no time register (collector clock)"}
TS_REGS = {"unix": ("uint32", 2), "unix_ms": ("int64", 4), "datetime6": ("uint16", 6)}


def parse_status_bits(text) -> list:
    """'3:F,5:C,0:U' -> [{'bit': 3, 'flag': 'F'}, ...] in the order given (first set bit wins)."""
    pairs = []
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(f"status_bits: '{part}' must be bit:flag (e.g. 3:F)")
        bit, flag = part.split(":", 1)
        try:
            pairs.append((int(bit.strip()), flag.strip().upper()))
        except ValueError:
            raise ValueError(f"status_bits: '{bit}' is not a bit number")
    checked = dp._status_bits([{"bit": b, "flag": f} for b, f in pairs])   # duplicates, flags
    return [{"bit": b, "flag": f} for b, f in checked]


def _option_text(value, default: str) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)) or not str(value).strip():
        return default
    return str(value).strip()


def das_options(cfg: dict) -> dict:
    """The device's DAS options (das_type, status_type, status_bits, ts_format,
    period_minutes), checked. period_minutes is an int for period_n, else 0."""
    out = {k: _option_text((cfg or {}).get(k), d) for k, d in DAS_OPTION_DEFAULTS.items()}
    for key, valid in (("das_type", tuple(DAS_TYPE_LABELS)), ("status_type", dp.VALID_STATUS_TYPES),
                       ("ts_format", dp.VALID_TS_FORMATS)):
        out[key] = out[key].lower()
        if out[key] not in valid:
            raise ValueError(f"{key} must be one of {list(valid)}, got {out[key]!r}")
    n = out["period_minutes"]
    if isinstance(n, str) and n.replace(".", "", 1).isdigit() and float(n) == int(float(n)):
        n = int(float(n))                      # a number column may come back as "10.0"
    out["period_minutes"] = dp._period_minutes_option(out["das_type"], n or None)
    out["status_bits"] = parse_status_bits(out["status_bits"]) if out["status_type"] == "bits" else []
    if out["status_type"] == "bits" and not out["status_bits"]:
        raise ValueError("status_type bits needs status_bits, e.g. 3:F,5:C,6:M,0:U")
    return out


def default_options(opts: dict) -> bool:
    return (opts["das_type"], opts["status_type"], opts["ts_format"]) == ("das_averages", "code", "unix")


def required_addresses(das_type: str, ts_format: str) -> tuple:
    """(value column, time column or None) a channel row needs for this kind of DAS.
    For period_1h the block_* columns hold the 1-hour registers."""
    value, ts = {"das_averages": ("minute_addr", "minute_ts_addr"), "instant": ("minute_addr", None),
                 "period_15m": ("block_addr", "block_ts_addr"),
                 "period_1h": ("block_addr", "block_ts_addr"),
                 "period_n": ("block_addr", "block_ts_addr")}[das_type]
    return value, (None if ts_format == "none" else ts)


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
    state = str(site_cfg.get("state") or "").strip()     # older setups only; data rules are universal now
    tz = str(site_cfg.get("timezone") or "").strip()
    if not tz:
        raise ValueError("timezone is required")
    try:
        ZoneInfo(tz)
    except Exception:
        raise ValueError(f"unknown timezone '{tz}'")

    standard = str(site_cfg.get("standard") or "").strip()
    if standard:
        from common.standards import load_standard
        load_standard(standard)            # unknown code: ValueError naming the files

    opts = das_options(conn_cfg)
    value_col, ts_col = required_addresses(opts["das_type"], opts["ts_format"])
    if default_options(opts):
        value_col, ts_col = "minute_addr", "minute_ts_addr"     # as always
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

        minute_addr = _int(row, "minute_addr", required=value_col == "minute_addr")
        minute_status_addr = _int(row, "minute_status_addr", default=None, required=False)
        minute_ts_addr = _int(row, "minute_ts_addr", required=ts_col == "minute_ts_addr")
        if value_col == "block_addr" and _cell(row, "block_addr") is None:
            raise ValueError(f"row {row_no}: block_addr is required ({DAS_TYPE_LABELS[opts['das_type']]})")
        if ts_col == "block_ts_addr" and _cell(row, "block_ts_addr") is None:
            raise ValueError(f"row {row_no}: block_ts_addr is required "
                             f"({DAS_TYPE_LABELS[opts['das_type']]}), or choose no time register")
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
        **({"state": state} if state else {}),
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
    # Monitoring standard; omitted for India (the default), so India files stay as before.
    if standard and standard != "india_cpcb":
        site_meta["standard"] = standard
    conditions = site_cfg.get("conditions")
    if isinstance(conditions, dict) and conditions:
        site_meta["conditions"] = conditions
    site = {
        "site": site_meta,
        "channels": [],
    }

    if not default_options(opts):
        return _option_configs(parsed, opts, site, connection, polling,
                               str(site_cfg.get("device_label") or "").strip() or device_name)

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


def _option_configs(parsed: list, opts: dict, site: dict, connection: dict, polling: dict,
                    device_label: str) -> tuple:
    """Explicit tags for a DAS with non-default options (status bits, other time formats,
    instant / 15-min-only / 1-hour-only)."""
    das_type, status_type, ts_format = opts["das_type"], opts["status_type"], opts["ts_format"]
    ts_datatype, ts_count = TS_REGS.get(ts_format, (None, 0))
    used = {"das_averages": ("minute", "block"), "instant": ("minute",),
            "period_15m": ("block",), "period_1h": ("block",), "period_n": ("block",)}[das_type]
    ref_name = {"minute": "minute", "block": "hour" if das_type == "period_1h" else "block"}
    tags = []
    for n, p in enumerate(parsed, start=1):
        no = f"{n:02d}"
        ch = {"station": p["station"], "type": p["type"], "process": p["process"],
              "parameter": p["parameter"], "pollutant": p["pollutant"], "unit": p["unit"]}
        for col in used:
            if p[f"{col}_addr"] is None:
                continue
            ref = ref_name[col]
            value = {"key": f"ch{no}_{ref}", "address": p[f"{col}_addr"],
                     "count": dp.DATATYPE_REGS[p["datatype"]], "datatype": p["datatype"],
                     "word_order": p["word_order"], "scale": p["scale"], "offset": p["offset"]}
            if p[f"{col}_status_addr"] is not None and status_type != "none":
                value["status_address"] = p[f"{col}_status_addr"]
                if status_type == "bits":
                    value["status_type"] = "bits"
                    value["status_bits"] = [dict(b) for b in opts["status_bits"]]
                else:
                    value["status_map"] = p["status_map"]
            tags.append(value)
            ch[ref] = value["key"]
            if p[f"{col}_ts_addr"] is not None and ts_format != "none" and das_type != "instant":
                tags.append({"key": f"ch{no}_{ref}_ts", "address": p[f"{col}_ts_addr"],
                             "count": ts_count, "datatype": ts_datatype,
                             "word_order": p["word_order"], "ts_format": ts_format})
                ch[f"{ref}_ts"] = f"ch{no}_{ref}_ts"
        if ts_format == "none":
            ch["ts_format"] = "none"
        site["channels"].append(ch)
    device = {"device": {"name": device_label, "connection": connection, "polling": polling},
              "tags": tags}
    if das_type != "das_averages":
        device["device"]["das_type"] = das_type
    if das_type == "period_n":
        device["device"]["period_minutes"] = opts["period_minutes"]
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
