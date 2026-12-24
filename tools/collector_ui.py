"""Collector & Simulator control page for managing site collectors from the UI."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from gateway.buffer import buffer_size
from gateway.settings import Settings
from tools.process_control import (
    das_collector_status,
    general_simulators,
    read_log_tail,
    site_simulator_status,
    start_das_collector,
    start_site_simulator,
    stop_das_collector,
    stop_site_simulator,
)


def _fetch_health_map(db_dsn: str) -> tuple[dict, str | None]:
    """Return ({(site_id, device): health_row_dict}, error_or_none)."""
    try:
        import psycopg
        with psycopg.connect(db_dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT site_id, device, last_cycle_at, last_ok_at, last_error, "
                    "heartbeat, minute_seq, missed_minutes, faulty_channels "
                    "FROM collector_health ORDER BY site_id, device"
                )
                cols = [d.name for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        return {(r["site_id"], r["device"]): r for r in rows}, None
    except Exception as exc:
        return {}, str(exc)


def _fetch_gap_counts(db_dsn: str) -> dict:
    """{site_id: (gaps, missing values, collector_down gaps)} in the last 24 h.
    Empty without migration 003 (no ingestion_gaps table)."""
    try:
        import psycopg
        with psycopg.connect(db_dsn, connect_timeout=3) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT site_id, COUNT(*), COALESCE(SUM(missing), 0), "
                "COUNT(*) FILTER (WHERE cause = 'collector_down') "
                "FROM ingestion_gaps WHERE gap_end >= now() - interval '24 hours' GROUP BY site_id")
            return {r[0]: (int(r[1]), int(r[2]), int(r[3])) for r in cur.fetchall()}
    except Exception:
        return {}


DAS_KIND = {"das_averages": "1-min averages", "instant": "live values (collector averages)",
            "period_15m": "15-min values only", "period_1h": "1-hour values only"}


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _is_local_das(profile) -> bool:
    """Only a DAS on this computer can be simulated (never a real network DAS)."""
    conn = profile.connection
    return conn.type == "tcp" and str(conn.host or "").strip().lower() in LOCAL_HOSTS


def _kind(profile) -> str:
    if profile.das_type == "period_n":
        return f"{profile.period_minutes}-min values"
    return DAS_KIND.get(profile.das_type, profile.das_type)


def _general_simulator_card() -> None:
    sims = general_simulators()
    with st.container(border=True):
        st.markdown("#### Simulators running")
        if sims:
            for stat in sorted(sims.values(), key=lambda s: int((s.get("meta") or {}).get("port") or 0)):
                meta = stat.get("meta") or {}
                st.markdown(f"🟢 port **{meta.get('port')}**: **{meta.get('site_id') or '?'}** DAS "
                            f"**{meta.get('device') or '-'}** (PID {stat['pid']})")
            if st.button(f"Stop all simulators ({len(sims)})", key="gen_sim_stop", use_container_width=True):
                stop_site_simulator()
                st.rerun()
        else:
            st.caption("⚪ Stopped")


def _is_simulated(cfg, profile) -> bool:
    """Simulated as set in onboarding Step 7 (older configurations: any DAS on this computer)."""
    devices = (cfg.draft or {}).get("devices") or []
    d = next((x for x in devices if x.get("device_id") == profile.device), None)
    if d is not None and "simulated" in d:
        return bool(d["simulated"]) and _is_local_das(profile)
    return _is_local_das(profile)


def das_state(cfg, profile) -> dict:
    """What runs for one DAS, and the next thing to do (the one highlighted button)."""
    running = das_collector_status(cfg, profile.device)
    sim = site_simulator_status(cfg.site_id, profile.device)
    simulated = _is_simulated(cfg, profile)
    sim_running = bool(sim["running"]) and simulated
    if simulated and not sim_running:
        nxt = "simulator"
    elif not running["running"]:
        nxt = "collector"
    else:
        nxt = None
    return {"collector": running, "simulator": sim, "simulated": simulated, "sim_running": sim_running,
            "next": nxt}


def header_actions(states: list) -> dict:
    """Site header: which buttons to show, from the collectors' state of every DAS."""
    total = len(states)
    on = sum(1 for s in states if s["collector"]["running"])
    if on == 0:
        return {"start": "Start all", "stop": False, "label": f"○ 0 of {total} collectors running"}
    if on < total:
        rest = [s["device"] for s in states if not s["collector"]["running"]]
        return {"start": f"Start the rest ({', '.join(rest)})", "stop": True,
                "label": f"◐ {on} of {total} collectors running"}
    return {"start": None, "stop": True, "label": f"● {total} of {total} collectors running"}


def _das_row(cfg, profile, health_map, db_dsn) -> None:
    state = das_state(cfg, profile)
    status = state["collector"]
    running = status["running"]
    sim_meta = state["simulator"].get("meta") or {}
    conn = profile.connection
    endpoint = f"{conn.host}:{conn.port}" if conn.type == "tcp" else str(conn.serial_port)
    health = health_map.get((cfg.site_id, profile.device), {})
    key = f"{cfg.site_id}_{profile.device}"

    c1, c2, c3, c4, c5 = st.columns([2.3, 2.6, 1.7, 1.4, 1.4])
    with c1:
        st.markdown(f"**DAS {profile.device}** · `{conn.type.upper()}` {endpoint}")
        st.caption(f"sends {_kind(profile)} | poll every {profile.polling.interval_s:g} s | "
                   f"{len(profile.channels)} ch")
    with c2:
        st.markdown(f"🟢 collector running (PID {status['pid']})" if running else "⚪ collector stopped")
        if health:
            last_ok = health.get("last_ok_at")
            err = health.get("last_error")
            line = f"last stored {last_ok.strftime('%Y-%m-%d %H:%M:%S') if last_ok else 'never'}"
            if err:
                st.caption(f"{line} | :red[error: {err}]")
            else:
                missed = health.get("missed_minutes") or 0
                st.caption(f"{line} | faulty {health.get('faulty_channels', 0)}"
                           + (f" | missed {missed} min" if missed else ""))
        else:
            st.caption("nothing stored yet")
        first = cfg.devices[0].device == profile.device
        waiting = buffer_size(Settings().buffer_dir, cfg.site_id, None if first else profile.device)
        if waiting:
            st.caption(f"⏳ {waiting} reading(s) waiting in the disk buffer (stored when the database is reachable)")
    with c3:
        if not state["simulated"]:
            st.markdown("real DAS")
            st.caption("not simulated")
        elif state["sim_running"]:
            st.markdown(f"🟢 simulator :{sim_meta.get('port')}")
        else:
            st.markdown("⚪ simulator stopped")
    with c4:
        if running:
            if st.button("Stop collector", key=f"stop_{key}", use_container_width=True):
                stop_das_collector(cfg, profile.device)
                st.rerun()
        elif st.button("Start collector", key=f"start_{key}", use_container_width=True,
                       type="primary" if state["next"] == "collector" else "secondary"):
            start_das_collector(cfg, profile.device, db_dsn)
            st.rerun()
    with c5:
        if state["sim_running"]:
            if st.button("Stop simulator", key=f"sim_stop_{key}", use_container_width=True):
                stop_site_simulator(cfg.site_id, profile.device)
                st.rerun()
        elif state["simulated"]:
            if st.button("Start simulator", key=f"sim_start_{key}", use_container_width=True,
                         type="primary" if state["next"] == "simulator" else "secondary",
                         help=f"Simulated DAS on port {conn.port} for this DAS only"):
                try:
                    start_site_simulator(cfg, profile.device)
                except Exception as exc:
                    st.session_state[f"sim_err_{key}"] = str(exc)
                else:
                    st.session_state.pop(f"sim_err_{key}", None)
                st.rerun()
    sim_err = st.session_state.get(f"sim_err_{key}")
    if sim_err:
        st.error(f"Could not start the simulator: {sim_err}")
    log_tail = read_log_tail(status.get("log_path"), lines=25)
    if log_tail:
        with st.expander(f"Collector log ({cfg.site_id} {profile.device})"):
            st.code(log_tail, language="text")


def page_collector_control() -> None:
    from storage.site_config import list_sites, load_site_config

    default_dsn = Settings().db_dsn
    db_dsn = st.text_input("PostgreSQL DSN", value=default_dsn, key="ctrl_db_dsn")

    col_ref, _ = st.columns([1, 4])
    with col_ref:
        st.button("Refresh status", key="ctrl_refresh")

    health_map, db_err = _fetch_health_map(db_dsn)
    gap_counts = _fetch_gap_counts(db_dsn)
    if db_err:
        st.warning(f"Database status unavailable: {db_err}")

    try:
        entries = list_sites(db_dsn)
    except Exception as exc:
        st.error(f"Sites are read from the database, which is not reachable: {exc}")
        entries = []
    ready = [e for e in entries if e.ready]
    if not ready:
        st.info("No activated sites in the database. Activate one in Factory Onboarding first.")
    else:
        st.subheader("Onboarded sites (one collector per DAS)")
        for entry in ready:
            try:
                cfg = load_site_config(entry.site_id, db_dsn)
            except Exception as exc:
                st.warning(f"Skipping {entry.site_id}: {exc}")
                continue
            p = cfg.profile
            with st.container(border=True):
                h1, h2, h3 = st.columns([4, 1.6, 1.2])
                h1.markdown(f"### {cfg.name} (`{cfg.site_id}`)")
                h1.caption(f"configuration v{cfg.version_no} | {len(cfg.devices)} DAS | "
                           f"{len(p.channels)} channels | {', '.join(p.industries) or '-'}"
                           + (" | database not reachable: last configuration loaded" if cfg.from_cache else ""))
                if len(cfg.devices) > 1:
                    states = [{**das_state(cfg, d), "device": d.device} for d in cfg.devices]
                    actions = header_actions(states)
                    h2.markdown(actions["label"])
                    if actions["start"] and h2.button(actions["start"], key=f"start_all_{cfg.site_id}",
                                                      type="primary", use_container_width=True):
                        for d in cfg.devices:
                            start_das_collector(cfg, d.device, db_dsn)
                        st.rerun()
                    if actions["stop"] and h3.button("Stop all", key=f"stop_all_{cfg.site_id}",
                                                     use_container_width=True):
                        for d in cfg.devices:
                            stop_das_collector(cfg, d.device)
                        st.rerun()
                gaps = gap_counts.get(cfg.site_id)
                if gaps:
                    st.caption(f"Gaps (24 h): {gaps[0]} ({gaps[1]} values missing; "
                               f"{gaps[2]} while the collector was stopped)")
                for profile in cfg.devices:
                    _das_row(cfg, profile, health_map, db_dsn)
    incomplete = [e for e in entries if not e.ready]
    if incomplete:
        with st.expander(f"{len(incomplete)} site(s) with setup incomplete"):
            st.caption("These sites are in the database without a run-time setup. Activate them again in "
                       "Factory Onboarding (or run python -m tools.import_sites for a site that still has "
                       "its old YAML files).")
            st.dataframe(pd.DataFrame([{"site_id": e.site_id, "name": e.name, "reason": e.reason}
                                       for e in incomplete]), width="stretch", hide_index=True)

    if health_map:
        with st.expander("All collector_health rows in PostgreSQL"):
            st.dataframe(pd.DataFrame(list(health_map.values())), width="stretch", hide_index=True)

    st.divider()
    st.subheader("Simulator")
    _general_simulator_card()


def main() -> None:
    st.set_page_config(page_title="OCEMS Collector Control", layout="wide")
    st.title("OCEMS Collector & Simulator Control")
    page_collector_control()


if __name__ == "__main__":
    main()
