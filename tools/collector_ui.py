"""Collector & Simulator control page for managing site collectors from the UI."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from common.device_profile import list_site_paths, load_site_profile, site_label
from gateway.settings import Settings
from tools.process_control import (
    SCENARIO_SIMULATORS,
    collector_status,
    general_simulator_status,
    read_log_tail,
    scenario_simulator_status,
    site_simulator_status,
    start_collector,
    start_scenario_simulator,
    start_site_simulator,
    stop_collector,
    stop_scenario_simulator,
    stop_site_simulator,
)


def _fetch_health_map(db_dsn: str) -> tuple[dict, str | None]:
    """Return ({site_id: health_row_dict}, error_or_none)."""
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
        return {r["site_id"]: r for r in rows}, None
    except Exception as exc:
        return {}, str(exc)


def _scenario_simulator_card(key_name: str) -> None:
    spec = SCENARIO_SIMULATORS[key_name]
    stat = scenario_simulator_status(key_name)
    meta = stat.get("meta") or {}
    with st.container(border=True):
        st.markdown(f"#### {spec['label']}")
        st.caption(f"Scenario: `{Path(spec['scenario']).name}`")
        if stat["running"]:
            st.success(f"🟢 Running on port **{meta.get('port')}** (PID {stat['pid']})")
            st.caption(f"Site: `{meta.get('site_id', '-')}` | config: `{meta.get('config_dir', '-')}`")
            if st.button(f"Stop {key_name} simulator", key=f"sim_{key_name}_stop",
                         use_container_width=True):
                stop_scenario_simulator(key_name)
                st.rerun()
        else:
            st.caption("⚪ Stopped")
            if st.button(f"Start {key_name} simulator", key=f"sim_{key_name}_start",
                         type="primary", use_container_width=True):
                try:
                    start_scenario_simulator(key_name)
                except Exception as exc:
                    st.error(f"Could not start simulator: {exc}")
                else:
                    st.rerun()
        log_tail = read_log_tail(stat.get("log_path"), lines=15)
        if log_tail:
            with st.expander("Log"):
                st.code(log_tail, language="text")


def _general_simulator_card(site_paths: list[Path]) -> None:
    stat = general_simulator_status()
    meta = stat.get("meta") or {}
    with st.container(border=True):
        st.markdown("#### General simulator")
        st.caption("Parameter-driven simulation from an onboarded site (`config/compliance/parameters.yaml`).")
        if not site_paths:
            st.info("No onboarded site files found. Create one in Factory Onboarding first.")
            return
        gen_site = st.selectbox("Onboarded site", site_paths, format_func=site_label,
                                key="gen_sim_site")
        try:
            gen_profile = load_site_profile(gen_site)
        except Exception as exc:
            st.error(f"Could not load selected site: {exc}")
            return
        running_site = meta.get("site_id")
        if stat["running"]:
            st.success(f"🟢 Running on port **{meta.get('port')}** (PID {stat['pid']})")
            st.caption(f"Site: `{running_site}` | config: `{meta.get('sim_site_path', '-')}`")
            if running_site and running_site != gen_profile.site_id:
                st.warning(f"Currently running for `{running_site}`. Stop it before starting "
                           f"`{gen_profile.site_id}`.")
            if st.button("Stop general simulator", key="gen_sim_stop", use_container_width=True):
                stop_site_simulator()
                st.rerun()
        else:
            st.caption("⚪ Stopped")
            if st.button("Start general simulator", key="gen_sim_start", type="primary",
                         use_container_width=True):
                try:
                    start_site_simulator(gen_profile.site_id, str(gen_site))
                except Exception as exc:
                    st.error(f"Could not start simulator: {exc}")
                else:
                    st.rerun()

        preview_rows = [{
            "Station": ch.station_id,
            "Type": ch.station_type,
            "Process": ch.process or "-",
            "Parameter": ch.parameter,
            "Unit": ch.unit,
            "Pollutant": ch.pollutant or ch.parameter,
        } for ch in gen_profile.channels]
        with st.expander(f"Parameters ({len(preview_rows)} channels)"):
            st.dataframe(pd.DataFrame(preview_rows), width="stretch", hide_index=True)
        gen_log = read_log_tail(stat.get("log_path"), lines=15)
        if gen_log:
            with st.expander("Log"):
                st.code(gen_log, language="text")


def page_collector_control() -> None:
    st.caption("Start or stop background collectors for onboarded sites without opening separate terminals.")

    default_dsn = Settings().db_dsn
    db_dsn = st.text_input("PostgreSQL DSN", value=default_dsn, key="ctrl_db_dsn")

    col_ref, _ = st.columns([1, 4])
    with col_ref:
        st.button("Refresh status", key="ctrl_refresh")

    health_map, db_err = _fetch_health_map(db_dsn)
    if db_err:
        st.warning(f"Database status unavailable: {db_err}")

    site_paths = list_site_paths()
    if not site_paths:
        st.info("No site files found in config/sites. Create one in Factory Onboarding first.")
    else:
        st.subheader("Onboarded Sites (Collectors)")
        for path in site_paths:
            try:
                profile = load_site_profile(path)
            except Exception as exc:
                st.warning(f"Skipping {path.name}: {exc}")
                continue

            status = collector_status(profile.site_id)
            sim_status = site_simulator_status(profile.site_id)
            sim_running = sim_status["running"]
            sim_meta = sim_status.get("meta") or {}
            sim_port = sim_meta.get("port")
            sim_site_path = sim_meta.get("sim_site_path")
            health = health_map.get(profile.site_id, {})
            conn = profile.connection
            endpoint = f"{conn.host}:{conn.port}" if conn.type == "tcp" else str(conn.serial_port)
            running = status["running"]

            with st.container(border=True):
                c1, c2, c3, c4 = st.columns([2.5, 2, 2.5, 1.3])
                with c1:
                    badge = "🟢 Running" if running else "⚪ Stopped"
                    st.markdown(f"**{profile.name}** (`{profile.site_id}`)")
                    st.caption(
                        f"{badge}"
                        + (f" | PID {status['pid']}" if running else "")
                        + f" | {len(profile.channels)} ch | {', '.join(profile.industries) or '-'}"
                    )
                with c2:
                    st.write(f"**DAS:** `{conn.type.upper()}` {endpoint}")
                    st.caption(f"Device: `{profile.device}` | {profile.state}")
                with c3:
                    if health:
                        last_ok = health.get("last_ok_at")
                        ok_txt = last_ok.strftime("%Y-%m-%d %H:%M:%S") if last_ok else "never"
                        st.write(f"**Last DB OK:** {ok_txt}")
                        err = health.get("last_error")
                        if err:
                            st.caption(f"Error: {err}")
                        else:
                            st.caption(
                                f"Faulty ch: {health.get('faulty_channels', 0)} | "
                                f"Seq: {health.get('minute_seq') or '-'} | "
                                f"Missed: {health.get('missed_minutes', 0)}"
                            )
                    else:
                        st.write("**Last DB OK:** -")
                        st.caption("No collector_health row yet")
                with c4:
                    if running:
                        if st.button("Stop", key=f"stop_{profile.site_id}", use_container_width=True):
                            stop_collector(profile.site_id)
                            st.rerun()
                    else:
                        if st.button("Start", key=f"start_{profile.site_id}", type="primary",
                                     use_container_width=True):
                            target = sim_site_path if (sim_running and sim_site_path) else str(path)
                            start_collector(profile.site_id, target, db_dsn)
                            st.rerun()

                if sim_running:
                    st.caption(
                        f"General simulator: 🟢 Running on port **{sim_port}** (PID {sim_status['pid']}) — "
                        f"collector reads generated config `{sim_site_path}`"
                    )
                else:
                    st.caption("General simulator: ⚪ Not running for this site "
                               "(start it from the Simulators section below).")

                log_tail = read_log_tail(status.get("log_path"), lines=25)
                if log_tail:
                    with st.expander(f"Collector log ({profile.site_id})"):
                        st.code(log_tail, language="text")

    if health_map:
        with st.expander("All collector_health rows in PostgreSQL"):
            st.dataframe(pd.DataFrame(list(health_map.values())), width="stretch", hide_index=True)

    st.divider()
    st.subheader("Simulators")
    st.caption("Three simulators are available: Sugar, Distillery and the General (parameter-driven) simulator.")
    sim_c1, sim_c2, sim_c3 = st.columns(3)
    with sim_c1:
        _scenario_simulator_card("sugar")
    with sim_c2:
        _scenario_simulator_card("distillery")
    with sim_c3:
        _general_simulator_card(site_paths)


def main() -> None:
    st.set_page_config(page_title="OCEMS Collector Control", layout="wide")
    st.title("OCEMS Collector & Simulator Control")
    page_collector_control()


if __name__ == "__main__":
    main()
