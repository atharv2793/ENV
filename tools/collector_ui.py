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
    collector_status,
    general_simulator_status,
    general_simulators,
    read_log_tail,
    site_simulator_status,
    start_collector,
    start_site_simulator,
    stop_collector,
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
        st.markdown("#### General simulator")
        if sims:
            for stat in sims.values():
                meta = stat.get("meta") or {}
                st.success(f"🟢 Running for **{meta.get('site_id') or '?'}** DAS **{meta.get('device') or '-'}** "
                           f"on port **{meta.get('port')}** (PID {stat['pid']})")
            if st.button("Stop general simulator", key="gen_sim_stop", use_container_width=True):
                stop_site_simulator()
                st.rerun()
        else:
            st.caption("⚪ Stopped")


def _collector_key(cfg, device: str):
    """(device argument for the collector, ...): a site with one DAS keeps its single collector."""
    return device if len(cfg.devices) > 1 else None


def _das_row(cfg, profile, health_map, db_dsn, other_site_sim) -> None:
    dev_arg = _collector_key(cfg, profile.device)
    status = collector_status(cfg.site_id, dev_arg)
    running = status["running"]
    sim = site_simulator_status(cfg.site_id, profile.device)
    sim_meta = sim.get("meta") or {}
    sim_running = sim["running"] and sim_meta.get("device") in (profile.device, None, "")
    conn = profile.connection
    endpoint = f"{conn.host}:{conn.port}" if conn.type == "tcp" else str(conn.serial_port)
    health = health_map.get((cfg.site_id, profile.device), {})
    key = f"{cfg.site_id}_{profile.device}"

    c1, c2, c3, c5, c4 = st.columns([2.0, 2.2, 2.4, 1.5, 1.2])
    with c1:
        st.markdown(f"**DAS {profile.device}**")
        st.caption(("🟢 Collector running" if running else "⚪ Collector stopped")
                   + (f" | PID {status['pid']}" if running else "") + f" | {len(profile.channels)} ch")
    with c2:
        st.write(f"`{conn.type.upper()}` {endpoint}")
        st.caption(f"sends {_kind(profile)} | poll every {profile.polling.interval_s:g} s")
    with c3:
        if health:
            last_ok = health.get("last_ok_at")
            st.write(f"**Last DB OK:** {last_ok.strftime('%Y-%m-%d %H:%M:%S') if last_ok else 'never'}")
            err = health.get("last_error")
            st.caption(f"Error: {err}" if err else
                       f"Faulty ch: {health.get('faulty_channels', 0)} | Seq: {health.get('minute_seq') or '-'} | "
                       f"Missed: {health.get('missed_minutes', 0)}")
        else:
            st.write("**Last DB OK:** -")
            st.caption("No collector_health row yet")
        first = cfg.devices[0].device == profile.device
        waiting = buffer_size(Settings().buffer_dir, cfg.site_id, None if first else profile.device)
        if waiting:
            st.caption(f"⏳ {waiting} reading(s) waiting in the disk buffer (stored when the database is reachable)")
    with c5:
        if sim_running:
            st.caption(f"🟢 Simulator :{sim_meta.get('port')}")
            if st.button("Stop simulator", key=f"sim_stop_{key}", use_container_width=True):
                stop_site_simulator(cfg.site_id, profile.device)
                st.rerun()
        elif _is_local_das(profile):
            if st.button("Start simulator", key=f"sim_start_{key}", disabled=bool(other_site_sim),
                         use_container_width=True,
                         help=(f"Stop the simulator for {other_site_sim} first" if other_site_sim
                               else f"Simulated DAS on port {conn.port} for this DAS only")):
                try:
                    start_site_simulator(cfg, profile.device)
                except Exception as exc:
                    st.session_state[f"sim_err_{key}"] = str(exc)
                else:
                    st.session_state.pop(f"sim_err_{key}", None)
                st.rerun()
    with c4:
        if running:
            if st.button("Stop", key=f"stop_{key}", use_container_width=True):
                stop_collector(cfg.site_id, dev_arg)
                st.rerun()
        elif st.button("Start", key=f"start_{key}", type="primary", use_container_width=True):
            start_collector(cfg.site_id, db_dsn, dev_arg)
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
        gen = general_simulator_status()
        sim_site = (gen.get("meta") or {}).get("site_id") if gen["running"] else None
        for entry in ready:
            try:
                cfg = load_site_config(entry.site_id, db_dsn)
            except Exception as exc:
                st.warning(f"Skipping {entry.site_id}: {exc}")
                continue
            p = cfg.profile
            with st.container(border=True):
                h1, h2, h3 = st.columns([4, 1.2, 1.2])
                h1.markdown(f"### {cfg.name} (`{cfg.site_id}`)")
                h1.caption(f"configuration v{cfg.version_no} | {len(cfg.devices)} DAS | "
                           f"{len(p.channels)} channels | {', '.join(p.industries) or '-'}"
                           + (" | database not reachable: last configuration loaded" if cfg.from_cache else ""))
                if len(cfg.devices) > 1:
                    if h2.button("Start all", key=f"start_all_{cfg.site_id}", type="primary",
                                 use_container_width=True):
                        for d in cfg.devices:
                            start_collector(cfg.site_id, db_dsn, d.device)
                        st.rerun()
                    if h3.button("Stop all", key=f"stop_all_{cfg.site_id}", use_container_width=True):
                        for d in cfg.devices:
                            stop_collector(cfg.site_id, d.device)
                        st.rerun()
                gaps = gap_counts.get(cfg.site_id)
                if gaps:
                    st.caption(f"Gaps (24 h): {gaps[0]} ({gaps[1]} values missing; "
                               f"{gaps[2]} while the collector was stopped)")
                other = sim_site if sim_site and sim_site != cfg.site_id else None
                for profile in cfg.devices:
                    _das_row(cfg, profile, health_map, db_dsn, other)
                if other:
                    st.caption(f"General simulator: running for **{other}**; stop it in the card below to "
                               "simulate this site.")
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
