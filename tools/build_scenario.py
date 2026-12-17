"""Builds the simulator config from a scenario. Baselines, plausible ranges and planned
excursions are derived from the government limits in config/compliance/industries.yaml.

    python -m tools.build_scenario scenarios/distillery.yaml [--port 5020]

Writes:
  config/plant_config.yaml          simulator plant (raw, pre-O2-correction values)
  config/devices/simulator.yaml     Modbus map (published values)
  config/sites/simulator_site.yaml  channels, pollutant codes, attributes, industry
"""
import re
import sys
from pathlib import Path

import yaml

from common import register_map as rm
from das_simulator import metadata_map as mm

INDUSTRIES_FILE = Path("config/compliance/industries.yaml")
STATUS_MAP = {0: "U", 1: "C", 2: "M", 3: "F", 4: "Z", 5: "D"}
O2_CORRECTED = ("SO2", "NOx")
DEFAULT_MIN_FRACTION = 0.4
DEFAULT_NOISE_REL = 0.01
DEFAULT_DRIFT_REL = 0.004
RANGE_MARGIN = 0.2


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).strip().lower()).strip("_")


def _extract_limits(raw_limits: dict, attr_keys: set[str], pol_id: str) -> tuple:
    """Resolve (limit_min, limit_max) from a monitoring parameter's limits mapping."""
    lo = next((raw_limits[k] for k in ("min", "min_exclusive", "limit_min") if raw_limits.get(k) is not None), None)
    hi = next((raw_limits[k] for k in ("max", "max_exclusive", "limit_max") if raw_limits.get(k) is not None), None)
    if hi is None:
        for k, v in raw_limits.items():
            if _norm_key(k) in attr_keys and v is not None:
                hi = v
                break
    if lo is None and hi is None:
        raise ValueError(f"{pol_id}: no matching limit in {list(raw_limits.keys())} for scenario attributes")
    return (None if lo is None else float(lo), None if hi is None else float(hi))


def load_limits(industry: str, attributes: dict) -> dict:
    """pollutant code -> (limit_min, limit_max) for the industry and site attributes."""
    data = yaml.safe_load(INDUSTRIES_FILE.read_text(encoding="utf-8")) or {}
    industries = data.get("industries") or {}
    if industry not in industries:
        raise ValueError(f"industry {industry} is not in {INDUSTRIES_FILE}")
    entry = industries[industry]
    attrs = {str(k): str(v) for k, v in (attributes or {}).items()}

    if "monitoring" in entry:
        attr_keys = {_norm_key(v) for v in attrs.values() if v is not None}
        out = {}
        for section in (entry.get("monitoring") or {}).values():
            if not isinstance(section, dict):
                continue
            for unit in section.get("units_of_operation") or []:
                for station in unit.get("stations") or []:
                    for p in station.get("parameters") or []:
                        pol_id = str(p["id"])
                        raw_limits = p.get("limits") or {}
                        if raw_limits:
                            out[pol_id] = _extract_limits(raw_limits, attr_keys, pol_id)
        return out

    for v in entry.get("variants") or []:
        when = v.get("when") or {}
        if all(want == "any" or attrs.get(k) == str(want) for k, want in when.items()):
            out = {}
            for pol, r in (v.get("requirements") or {}).items():
                lo = r.get("limit_min")
                hi = r.get("limit_max")
                out[pol] = (None if lo is None else float(lo), None if hi is None else float(hi))
            return out
    raise ValueError(f"no variant of {industry} matches attributes {attrs}")


def _factor(unit: dict, param: dict, o2_base: dict) -> float:
    """Published value = raw value x factor. Only SO2 and NOx are corrected by the engine."""
    if param["pollutant"] not in O2_CORRECTED or unit.get("ref_o2") is None:
        return 1.0
    o2 = o2_base.get(unit["station"])
    if o2 is None or o2 >= 21.0:
        raise ValueError(f"{unit['station']}: cannot compute O2 correction without an O2 baseline")
    return (21.0 - float(unit["ref_o2"])) / (21.0 - o2)


def _limit_values(param: dict, lo, hi) -> tuple:
    """Published (baseline, min, max) derived from a limit."""
    if hi is not None and lo is None:
        of = float(param["operating_fraction"])
        mf = float(param["max_fraction"])
        mnf = float(param.get("min_fraction", DEFAULT_MIN_FRACTION))
        return of * hi, mnf * of * hi, mf * hi
    if lo is not None and hi is not None:
        mid = (lo + hi) / 2.0
        margin = RANGE_MARGIN * (hi - lo)
        return mid, lo - margin, hi + margin
    if lo is not None:
        return lo * 1.1, lo * 0.9, lo * 1.5
    raise ValueError("limit has neither limit_min nor limit_max")


def resolve_scenario(path) -> dict:
    """Returns the scenario with every parameter's raw and published values filled in,
    and planned excursion levels converted to raw values."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    sc = raw["scenario"]
    limits = load_limits(sc["industry"], sc.get("attributes") or {})
    units = raw["units_of_operation"]

    o2_base = {}
    for u in units:
        for p in u["parameters"]:
            if p["pollutant"] == "O2":
                if "baseline" not in p:
                    raise ValueError(f"{u['station']}: O2 needs an explicit baseline")
                o2_base[u["station"]] = float(p["baseline"])

    anchors = {}
    for u in units:
        for p in u["parameters"]:
            lo, hi = limits.get(p["pollutant"], (None, None))
            has_limit = lo is not None or hi is not None
            if has_limit:
                # Fractions are needed only for an upper-limit-only pollutant (e.g. PM, COD).
                # Two-sided limits (pH) use the midpoint of the range.
                needs_fractions = hi is not None and lo is None
                if needs_fractions and ("operating_fraction" not in p or "max_fraction" not in p):
                    raise ValueError(f"{u['station']} {p['name']}: set operating_fraction and max_fraction")
                pub_base, pub_min, pub_max = _limit_values(p, lo, hi)
                anchors[(u["station"], p["pollutant"])] = hi if hi is not None else lo
            else:
                for k in ("baseline", "min", "max"):
                    if k not in p:
                        raise ValueError(f"{u['station']} {p['name']}: no limit for {p['pollutant']}, "
                                         f"so set baseline, min and max explicitly")
                pub_base, pub_min, pub_max = float(p["baseline"]), float(p["min"]), float(p["max"])

            factor = _factor(u, p, o2_base)
            p["factor"] = factor
            p["pub_min"] = pub_min
            p["pub_max"] = pub_max
            p["pub_baseline"] = pub_base
            p["baseline"] = pub_base / factor
            p["min"] = pub_min / factor
            p["max"] = pub_max / factor
            p["noise"] = float(p.get("noise", DEFAULT_NOISE_REL * abs(p["baseline"])))
            p["drift"] = float(p.get("drift", DEFAULT_DRIFT_REL * abs(p["baseline"])))
            p["reversion"] = float(p.get("reversion", 0.02))

    for e in raw.get("planned_excursions") or []:
        match = [p for u in units if u["station"] == e["station"]
                 for p in u["parameters"] if p["pollutant"] == e["pollutant"]]
        if not match:
            raise ValueError(f"excursion: {e['station']} has no {e['pollutant']} parameter")
        p = match[0]
        if "level" in e:
            pub_level = float(e["level"])
        elif "level_fraction" in e:
            anchor = anchors.get((e["station"], e["pollutant"]))
            if anchor is None:
                raise ValueError(f"excursion {e['station']} {e['pollutant']}: no limit to scale from")
            pub_level = float(e["level_fraction"]) * anchor
        else:
            raise ValueError(f"excursion {e['station']} {e['pollutant']}: set level or level_fraction")
        e["level_published"] = pub_level
        e["level"] = pub_level / p["factor"]

    return raw


def build_plant(raw: dict) -> dict:
    sc = raw["scenario"]
    templates, stations = {}, []
    for i, u in enumerate(raw["units_of_operation"]):
        tname = f"SCN_{i + 1}"
        templates[tname] = [_param_template(p) for p in u["parameters"]]
        stations.append({
            "id": u["station"],
            "type": u["type"],
            "template": tname,
            "analyser_prefix": f"SCN{i + 1:02d}",
            **({"ref_o2": u["ref_o2"]} if u.get("ref_o2") is not None else {}),
        })
    return {
        "plant": {"name": sc["site_name"], "timezone": sc["timezone"]},
        "simulation": {
            "poll_seconds": 10,
            "seed": 42,
            "gap_probability": 0.002,
            "outage_probability_per_minute": 0.0,
            "outage_seconds": [60, 120],
            "calibration_schedule": [],
        },
        "templates": templates,
        "stations": stations,
    }


def _param_template(p: dict) -> dict:
    return {
        "name": p["name"],
        "param_id": f"PARAM_{p['pollutant']}",
        "analyser": p["name"],
        "unit": p["unit"],
        "baseline": p["baseline"],
        "min": p["min"],
        "max": p["max"],
        "calib": p["baseline"],
        "noise": p["noise"],
        "drift": p["drift"],
        "reversion": p["reversion"],
        "o2_correct": p["pollutant"] in O2_CORRECTED,
        "load_follow": p["name"] in ("PM", "SO2", "NOx", "FLOW"),
    }


FIELD_LAYOUT = {
    "minute_value": rm.MIN_VAL,
    "minute_status": rm.MIN_STATUS,
    "minute_ts": rm.MIN_TS,
    "block_value": rm.BLK_VAL,
    "block_status": rm.BLK_STATUS,
    "block_ts": rm.BLK_TS,
}


def build_device(plant_channels: list, port: int = 5020) -> tuple:
    """profile_version 2: one layout describes every channel's register block."""
    device = {
        "profile_version": 2,
        "device": {
            "name": "DAS simulator (scenario)",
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
                "fields": dict(FIELD_LAYOUT),
            },
            "registers": {
                "heartbeat": rm.HEARTBEAT_REG,
                "minute_seq": rm.MINUTE_SEQ_REG,
                "channel_count": rm.CHANNEL_COUNT_REG,
            },
            "metadata": {
                "register": "holding",
                "industry": {"address": mm.INDUSTRY_BASE, "registers": mm.INDUSTRY_REGS},
                "channel": {
                    "base": mm.CH_META_BASE,
                    "stride": mm.CH_META_STRIDE,
                    "station": {"offset": mm.STATION_OFF, "registers": mm.STATION_REGS},
                    "process": {"offset": mm.PROCESS_OFF, "registers": mm.PROCESS_REGS},
                    "type": {"offset": mm.TYPE_OFF, "registers": mm.TYPE_REGS},
                },
            },
        },
    }
    channels = [{
        "index": ch["index"],
        "station": ch["station"],
        "type": ch["type"],
        "parameter": ch["name"],
        "pollutant": ch["pollutant"],
        "unit": ch["unit"],
        "min": ch["pub_min"],
        "max": ch["pub_max"],
    } for ch in plant_channels]
    return device, channels


def print_summary(raw: dict) -> None:
    print(f"{'station':<18}{'pollutant':<9}{'typical':>10}{'min':>9}{'max':>9}{'O2 factor':>11}")
    for u in raw["units_of_operation"]:
        for p in u["parameters"]:
            print(f"{u['station']:<18}{p['pollutant']:<9}"
                  f"{p['pub_baseline']:>10.2f}{p['pub_min']:>9.2f}{p['pub_max']:>9.2f}{p['factor']:>11.3f}")
    print("\nPlanned excursions (published level):")
    for e in raw.get("planned_excursions") or []:
        print(f"  {e['station']} {e['pollutant']}: {e['level_published']:.2f} "
              f"from minute {e['start_minute']} for {e['duration_minutes']} min")


def build_scenario_bundle(scenario_path, port: int = 5020) -> dict:
    """Return plant/device/site config dicts for one scenario."""
    raw = resolve_scenario(scenario_path)
    sc = raw["scenario"]
    plant = build_plant(raw)

    plant_channels, idx = [], 0
    for u in raw["units_of_operation"]:
        for p in u["parameters"]:
            plant_channels.append({
                "index": idx, "no": f"{idx + 1:02d}", "station": u["station"], "type": u["type"],
                "name": p["name"], "pollutant": p["pollutant"], "unit": p["unit"],
                "pub_min": p["pub_min"], "pub_max": p["pub_max"],
            })
            idx += 1

    device, channels = build_device(plant_channels, port)
    site = {
        "site": {
            "site_id": str(sc.get("site_id") or sc["name"]).strip(),
            "name": sc["site_name"], "state": sc["state"], "timezone": sc["timezone"],
            "device": "simulator", "industries": [sc["industry"]],
            "industry_name": sc.get("industry_name", ""),
            "attributes": sc.get("attributes") or {},
        },
        "channels": channels,
    }
    return {
        "raw": raw,
        "scenario": sc,
        "plant": plant,
        "device": device,
        "site": site,
        "channels": channels,
        "channel_count": len(plant_channels),
    }


def write_scenario_runtime(scenario_path, port: int = 5020, out_dir=None) -> dict:
    """Write an isolated runtime config for a scenario under .runtime/sim/scenario_<name>/.

    Keeping sugar and distillery in separate directories lets both run at the same time
    on different ports without overwriting each other's device/site files.
    """
    bundle = build_scenario_bundle(scenario_path, port=int(port))
    sc = bundle["scenario"]
    stem = Path(scenario_path).stem
    site_id = str(bundle["site"]["site"]["site_id"])
    device_name = f"{site_id}_sim"
    bundle["site"]["site"]["device"] = device_name
    bundle["device"]["device"]["name"] = f"{sc['site_name']} (scenario simulator)"

    run_dir = Path(out_dir) if out_dir is not None else Path(".runtime") / "sim" / f"scenario_{stem}"
    run_dir.mkdir(parents=True, exist_ok=True)
    plant_path = run_dir / "plant_config.yaml"
    device_path = run_dir / f"{device_name}.yaml"
    site_path = run_dir / "site.yaml"
    plant_path.write_text(yaml.safe_dump(bundle["plant"], sort_keys=False, allow_unicode=True), encoding="utf-8")
    device_path.write_text(yaml.safe_dump(bundle["device"], sort_keys=False, allow_unicode=True), encoding="utf-8")
    site_path.write_text(yaml.safe_dump(bundle["site"], sort_keys=False, allow_unicode=True), encoding="utf-8")
    return {
        "scenario": sc["name"],
        "site_id": site_id,
        "port": int(port),
        "config_dir": str(run_dir),
        "plant_config": str(plant_path),
        "device_path": str(device_path),
        "site_path": str(site_path),
        "channel_count": bundle["channel_count"],
    }


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print("usage: python -m tools.build_scenario scenarios/<scenario>.yaml [--port 5020]")
        sys.exit(1)
    port = 5020
    if "--port" in args:
        i = args.index("--port")
        port = int(args[i + 1])
        args = args[:i] + args[i + 2:]
    bundle = build_scenario_bundle(args[0], port)
    raw, sc = bundle["raw"], bundle["scenario"]
    plant = bundle["plant"]

    Path("config").mkdir(exist_ok=True)
    with open("config/plant_config.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(plant, f, sort_keys=False, allow_unicode=True)

    Path("config/devices").mkdir(parents=True, exist_ok=True)
    Path("config/sites").mkdir(parents=True, exist_ok=True)
    with open("config/devices/simulator.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(bundle["device"], f, sort_keys=False, allow_unicode=True)
    with open("config/sites/simulator_site.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(bundle["site"], f, sort_keys=False, allow_unicode=True)

    print(f"Scenario {sc['name']}: {len(plant['stations'])} units, {bundle['channel_count']} channels\n")
    print_summary(raw)
    print("\nWrote config/plant_config.yaml, config/devices/simulator.yaml, config/sites/simulator_site.yaml")


if __name__ == "__main__":
    main()