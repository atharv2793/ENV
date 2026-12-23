"""Generate a generic DAS simulator config from an onboarded site file.

The simulator is parameter-driven: each channel uses a simulation profile from
config/compliance/parameters.yaml, re-centred on the channel's compliance limit from
the regulatory catalogue when one applies (regulatory.limits).

    python -m tools.build_site_sim config/sites/<site>.yaml [--port 5020]

Writes per-site runtime files under .runtime/sim/<site_id>/:
  plant_config.yaml   PlantSimulator / DasEngine config
  <device>.yaml       Modbus device profile (same profile_version 2 layout)
  site.yaml           Runtime site file for the collector (points at 127.0.0.1:<port>)

The DAS engine, register map and Modbus framing are not changed.
"""
from __future__ import annotations

import argparse
import re
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml

from common.device_profile import load_site_profile, resolve_site_path
from common import register_map as rm

PARAMETERS_FILE = ROOT / "config" / "compliance" / "parameters.yaml"
RUNTIME_DIR = ROOT / ".runtime" / "sim"


STATUS_MAP = {0: "U", 1: "C", 2: "M", 3: "F", 4: "Z", 5: "D"}

FIELD_LAYOUT = {
    "minute_value": rm.MIN_VAL,
    "minute_status": rm.MIN_STATUS,
    "minute_ts": rm.MIN_TS,
    "block_value": rm.BLK_VAL,
    "block_status": rm.BLK_STATUS,
    "block_ts": rm.BLK_TS,
}


# Which registers each simulated DAS type exposes (common/register_map.py).
MODE_FIELDS = {
    "das_averages": dict(FIELD_LAYOUT),
    "instant": {"minute_value": rm.MIN_VAL, "minute_status": rm.MIN_STATUS},
    "period_15m": {"block_value": rm.BLK_VAL, "block_status": rm.BLK_STATUS, "block_ts": rm.BLK_TS},
    "period_1h": {"hour_value": rm.BLK_VAL, "hour_status": rm.BLK_STATUS, "hour_ts": rm.BLK_TS},
    "period_n": {"block_value": rm.BLK_VAL, "block_status": rm.BLK_STATUS, "block_ts": rm.BLK_TS},
}


def source_das_options(profile) -> tuple:
    """(das_type, status encoding) of the onboarded site, so its simulator behaves alike."""
    tag = next((t for c in profile.channels for t in (c.minute, c.block, c.hour) if t is not None), None)
    encoding = "bits" if tag is not None and tag.status_type == "bits" else "code"
    return getattr(profile, "das_type", "das_averages"), encoding


def build_device(plant_channels: list, port: int = 5020, das_type: str = "das_averages",
                 status_encoding: str = "code", period_minutes: int = 0) -> tuple:
    """profile_version 2: one layout describes every channel's register block."""
    device = {
        "profile_version": 2,
        "device": {
            "name": "DAS simulator (general)",
            "connection": {"type": "tcp", "host": "127.0.0.1", "port": int(port),
                           "timeout_s": 3, "unit_id": 1, "address_base": 0},
            "polling": {"interval_s": 10, "retries": 3, "backoff_s": 1},
            "layout": {
                "base": rm.CH_BASE,
                "stride": rm.CH_STRIDE,
                "value_datatype": "float32",
                "value_word_order": "ABCD",
                "ts_datatype": "uint32",
                "ts_word_order": "ABCD",
                "status_map": dict(STATUS_MAP),
                "fields": dict(MODE_FIELDS[das_type]),
            },
            "registers": {
                "heartbeat": rm.HEARTBEAT_REG,
                "minute_seq": rm.MINUTE_SEQ_REG,
                "channel_count": rm.CHANNEL_COUNT_REG,
            },
        },
    }
    if das_type != "das_averages":
        device["device"]["das_type"] = das_type
    if das_type == "period_n":
        device["device"]["period_minutes"] = int(period_minutes)
    if status_encoding == "bits":
        layout = device["device"]["layout"]
        del layout["status_map"]
        layout["status_type"] = "bits"
        layout["status_bits"] = [dict(x) for x in rm.SIM_STATUS_BITS_PRIORITY]
    channels = [{
        "index": ch["index"],
        "station": ch["station"],
        "type": ch["type"],
        "parameter": ch["name"],
        "pollutant": ch["pollutant"],
        "unit": ch["unit"],
        "range_min": ch["pub_min"],   # simulator output range (plausibility), not a limit
        "range_max": ch["pub_max"],
    } for ch in plant_channels]
    return device, channels


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def load_catalog(path=None) -> tuple[dict, dict]:
    """Return ({normalized alias: spec}, defaults) from parameters.yaml."""
    p = Path(path) if path is not None else PARAMETERS_FILE
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    defaults = dict(raw.get("defaults") or {})
    lookup: dict = {}
    for key, spec in (raw.get("parameters") or {}).items():
        if not isinstance(spec, dict):
            continue
        entry = {"key": key, "name": str(spec.get("name") or key), **spec}
        names = {key, entry["name"], spec.get("label", "")}
        names.update(spec.get("aliases") or [])
        for name in names:
            norm = _norm(name)
            if norm:
                lookup[norm] = entry
    return lookup, defaults


def _ascii_unit(unit, fallback="") -> str:
    text = str(unit or fallback or "").strip()
    text = text.replace("°C", "degC").replace("°", "deg")
    text = text.encode("ascii", errors="replace").decode("ascii")
    return text[:16]


def _limit_bounds(limit) -> tuple:
    """(min, max) of the catalogue limit for a channel (regulatory.limits.ChannelLimit)."""
    if limit is None:
        return None, None
    return limit.min, limit.max


def _fallback_spec(channel, limit=None) -> dict:
    """Sensible simulation profile for a parameter missing from the catalog."""
    lo, hi = _limit_bounds(limit)
    if lo is None and hi is None:
        lo, hi = 0.0, 100.0
    elif lo is None:
        lo = 0.0
    elif hi is None:
        hi = lo * 2.0 if lo > 0 else 100.0
    if hi <= lo:
        hi = lo + 1.0
    base = (lo + hi) / 2.0
    return {
        "key": channel.parameter,
        "name": channel.parameter,
        "unit": channel.unit,
        "simulation": {
            "mode": "free", "baseline": base, "min": lo, "max": hi,
            "load_follow": False,
        },
        "_fallback": True,
    }


def _lookup_spec(channel, lookup: dict, limit=None) -> dict:
    for candidate in (channel.pollutant, channel.parameter):
        norm = _norm(candidate)
        if norm and norm in lookup:
            return lookup[norm]
    return _fallback_spec(channel, limit)


def _effective_spec(channel, lookup: dict, limit=None) -> dict:
    """Use the channel's catalogue limit as the simulation reference when there is one.

    The limit comes from the regulatory catalogue (regulatory.limits), never from the
    site/device channel. Driving the simulation from it keeps readings appropriate for
    the outlet (e.g. Blast Furnace TSS 50 vs Coke Oven TSS 100); channels without a
    limit keep the generic reference values from parameters.yaml.
    """
    spec = _lookup_spec(channel, lookup, limit)
    lo, hi = _limit_bounds(limit)
    if lo is None and hi is None:
        return spec

    eff = dict(spec)
    sim = dict(spec.get("simulation") or {})
    if lo is not None and hi is not None and float(hi) > float(lo):
        sim["mode"] = "range"
        sim["min_ref"] = float(lo)
        sim["max_ref"] = float(hi)
        sim.pop("limit_ref", None)
        sim.setdefault("margin_fraction", 0.2)
    elif hi is not None:
        sim["mode"] = "upper"
        sim["limit_ref"] = float(hi)
        sim.setdefault("operating_fraction", 0.6)
        sim.setdefault("max_fraction", 1.4)
        sim.setdefault("min_fraction", 0.4)
    elif lo is not None:
        sim["mode"] = "free"
        sim["baseline"] = float(lo) * 1.1
        sim["min"] = float(lo) * 0.9
        sim["max"] = float(lo) * 1.5
        sim.pop("limit_ref", None)
    eff["simulation"] = sim
    return eff


def _published_values(spec: dict) -> tuple[float, float, float]:
    """Return (baseline, min, max) published values for a catalog simulation spec."""
    sim = spec.get("simulation") or {}
    mode = str(sim.get("mode", "upper")).strip().lower()
    if mode == "upper":
        limit_ref = float(sim.get("limit_ref", 100.0))
        operating = float(sim.get("operating_fraction", 0.6))
        max_frac = float(sim.get("max_fraction", 1.4))
        min_frac = float(sim.get("min_fraction", 0.4))
        base = operating * limit_ref
        lo = min_frac * base
        hi = max_frac * limit_ref
    elif mode == "range":
        lo_ref = float(sim.get("min_ref", 0.0))
        hi_ref = float(sim.get("max_ref", 10.0))
        if hi_ref < lo_ref:
            raise ValueError(f"{spec.get('name')}: range max_ref < min_ref")
        base = (lo_ref + hi_ref) / 2.0
        margin = float(sim.get("margin_fraction", 0.2)) * (hi_ref - lo_ref)
        lo, hi = lo_ref - margin, hi_ref + margin
    elif mode == "free":
        base = float(sim["baseline"])
        lo = float(sim["min"])
        hi = float(sim["max"])
    else:
        raise ValueError(f"{spec.get('name')}: unsupported simulation mode {mode!r}")
    if hi <= lo:
        raise ValueError(f"{spec.get('name')}: simulation max {hi} must be greater than min {lo}")
    if not (lo <= base <= hi):
        raise ValueError(f"{spec.get('name')}: simulation baseline {base} is outside [{lo}, {hi}]")
    return base, lo, hi


def build_sim_configs(site_path, port: int = 5020) -> dict:
    """Build plant/device/runtime-site config dicts for one onboarded site."""
    site_path = resolve_site_path(site_path)
    profile = load_site_profile(site_path)
    raw = yaml.safe_load(site_path.read_text(encoding="utf-8")) or {}
    site_meta = dict(raw.get("site") or {})
    lookup, defaults = load_catalog()
    from regulatory.limits import site_channel_limits
    limits = site_channel_limits(site_path, profile=profile)

    # Group channels by station (first-appearance order).
    stations: dict = {}
    for ch in profile.channels:
        st = stations.get(ch.station_id)
        if st is None:
            st = {"id": ch.station_id, "type": ch.station_type,
                  "process": ch.process or "", "channels": []}
            stations[ch.station_id] = st
        elif st["type"] != ch.station_type:
            raise ValueError(f"station {ch.station_id}: mixed station types "
                             f"{st['type']} and {ch.station_type}")
        elif not st["process"] and ch.process:
            st["process"] = ch.process
        st["channels"].append(ch)

    site_id = profile.site_id
    device_name = f"{site_id}_sim"
    das_type, status_encoding = source_das_options(profile)
    period_minutes = int(getattr(profile, "period_minutes", 0) or 0)
    noise_default = float(defaults.get("noise_fraction", 0.01))
    drift_default = float(defaults.get("drift_fraction", 0.004))
    reversion_default = float(defaults.get("reversion", 0.02))

    templates: dict = {}
    stations_cfg: list = []
    plant_channels: list = []
    summary: list = []
    channel_index = 0

    for st_no, st in enumerate(stations.values(), start=1):
        template_name = f"SCN_{st_no}"
        tpl_params: list = []
        station_specs = [(ch, _effective_spec(ch, lookup, limits.get((ch.station_id, ch.parameter))))
                         for ch in st["channels"]]

        station_meta = {
            "id": st["id"],
            "type": st["type"],
            "template": template_name,
            "analyser_prefix": f"SCN{st_no:02d}",
        }
        stations_cfg.append(station_meta)

        for ch, spec in station_specs:
            sim_cfg = spec.get("simulation") or {}
            pub_base, pub_min, pub_max = _published_values(spec)
            raw_base, raw_min, raw_max = pub_base, pub_min, pub_max
            unit = _ascii_unit(ch.unit, spec.get("unit", ""))

            noise_frac = float(sim_cfg.get("noise_fraction", noise_default))
            drift_frac = float(sim_cfg.get("drift_fraction", drift_default))
            reversion = float(sim_cfg.get("reversion", reversion_default))
            tpl_params.append({
                "name": str(spec.get("name") or ch.parameter),
                "param_id": f"PARAM_{spec.get('name') or ch.parameter}",
                "analyser": str(ch.parameter),
                "unit": unit,
                "baseline": raw_base,
                "min": raw_min,
                "max": raw_max,
                "calib": raw_base,
                "noise": noise_frac * abs(raw_base),
                "drift": drift_frac * abs(raw_base),
                "reversion": reversion,
                "load_follow": bool(sim_cfg.get("load_follow")) and str(spec.get("name", "")).upper() != "FLOW",
            })
            plant_channels.append({
                "index": channel_index,
                "no": f"{channel_index + 1:02d}",
                "station": st["id"],
                "type": st["type"],
                "process": ch.process or st["process"],
                "name": ch.parameter,
                "pollutant": ch.pollutant or ch.parameter,
                "unit": unit,
                "pub_min": pub_min,
                "pub_max": pub_max,
            })
            summary.append({
                "station": st["id"], "type": st["type"],
                "parameter": ch.parameter, "pollutant": ch.pollutant or ch.parameter,
                "unit": unit, "baseline": round(pub_base, 3),
                "min": round(pub_min, 3), "max": round(pub_max, 3),
                "fallback": bool(spec.get("_fallback")),
            })
            channel_index += 1

        templates[template_name] = tpl_params

    if channel_index == 0:
        raise ValueError("site has no channels")
    if channel_index > 99:
        raise ValueError("simulator supports at most 99 channels (two-digit channel number)")

    plant_cfg = {
        "plant": {
            "name": str(site_meta.get("name") or profile.name),
            "timezone": str(site_meta.get("timezone") or profile.timezone),
        },
        "simulation": {
            "poll_seconds": 10,
            "seed": 42,
            "gap_probability": 0.002,
            "outage_probability_per_minute": 0.0,
            "outage_seconds": [60, 120],
            "calibration_schedule": [],
            "das_mode": das_type,
            "status_encoding": status_encoding,
            "das_period_minutes": period_minutes,
        },
        "templates": templates,
        "stations": stations_cfg,
    }

    device, channels = build_device(plant_channels, port=int(port), das_type=das_type,
                                    status_encoding=status_encoding, period_minutes=period_minutes)
    device["device"]["name"] = f"{site_meta.get('name') or profile.name} simulator"
    for site_ch, src in zip(channels, plant_channels):
        site_ch["process"] = src.get("process", "")

    runtime_site = dict(site_meta)
    runtime_site["device"] = device_name

    return {
        "site_id": site_id,
        "device_name": device_name,
        "port": int(port),
        "plant": plant_cfg,
        "device": device,
        "site": {"site": runtime_site, "channels": channels},
        "provenance": {
            "source_site_file": str(site_path),
            "stations": len(stations_cfg),
            "channels": channel_index,
            "summary": summary,
        },
    }


def write_site_sim(site_path, port: int = 5020, out_dir=None) -> dict:
    """Write runtime simulator configs for a site and return their paths."""
    built = build_sim_configs(site_path, port=port)
    sim_dir = Path(out_dir) if out_dir is not None else RUNTIME_DIR / built["site_id"]
    sim_dir.mkdir(parents=True, exist_ok=True)
    device_name = built["device_name"]

    plant_path = sim_dir / "plant_config.yaml"
    device_path = sim_dir / f"{device_name}.yaml"
    site_out = sim_dir / "site.yaml"

    plant_path.write_text(yaml.safe_dump(built["plant"], sort_keys=False, allow_unicode=True), encoding="utf-8")
    device_path.write_text(yaml.safe_dump(built["device"], sort_keys=False, allow_unicode=True), encoding="utf-8")
    site_out.write_text(yaml.safe_dump(built["site"], sort_keys=False, allow_unicode=True), encoding="utf-8")

    return {
        "site_id": built["site_id"],
        "port": built["port"],
        "config_dir": str(sim_dir),
        "plant_config": str(plant_path),
        "device_path": str(device_path),
        "site_path": str(site_out),
        "source_site_path": str(resolve_site_path(site_path)),
        "provenance": built["provenance"],
    }


def find_free_port(start: int = 5020, end: int = 5300) -> int:
    """Return the first free TCP port on 127.0.0.1 in [start, end)."""
    for port in range(int(start), int(end)):
        # Skip anything already accepting connections. On Windows a bind probe alone can
        # succeed even when another process is listening with SO_REUSEADDR.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.15)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"no free TCP port in range {start}-{end - 1}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Build generic simulator config from an onboarded site file")
    ap.add_argument("site", help="site file, e.g. config/sites/<site>.yaml")
    ap.add_argument("--port", type=int, default=5020)
    ap.add_argument("--out-dir", default=None, help="output directory (default .runtime/sim/<site_id>)")
    args = ap.parse_args()

    result = write_site_sim(args.site, port=args.port, out_dir=args.out_dir)
    print(f"Generated simulator for site {result['site_id']} on port {result['port']}")
    print(f"  {result['plant_config']}")
    print(f"  {result['device_path']}")
    print(f"  {result['site_path']}\n")
    print(f"{'station':<22}{'parameter':<16}{'unit':<10}{'typical':>10}{'min':>10}{'max':>10}")
    for row in result["provenance"]["summary"]:
        note = " (fallback)" if row["fallback"] else ""
        print(f"{row['station']:<22}{row['parameter']:<16}{row['unit']:<10}"
              f"{row['baseline']:>10.2f}{row['min']:>10.2f}{row['max']:>10.2f}{note}")


if __name__ == "__main__":
    main()
