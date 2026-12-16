"""Collector & Simulator control page for managing site collectors from the UI."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
import streamlit as st

from common.device_profile import list_site_paths, load_site_profile
from gateway.settings import Settings
from tools.process_control import (
    collector_status,
    read_log_tail,
    simulator_status,
    start_collector,
    start_simulator,
    stop_collector,
    stop_simulator,
)

SCENARIOS_DIR = ROOT / "scenarios"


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
                            start_collector(profile.site_id, str(path), db_dsn)
                            st.rerun()

                log_tail = read_log_tail(status.get("log_path"), lines=25)
                if log_tail:
                    with st.expander(f"Collector log ({profile.site_id})"):
                        st.code(log_tail, language="text")

    if health_map:
        with st.expander("All collector_health rows in PostgreSQL"):
            st.dataframe(pd.DataFrame(list(health_map.values())), width="stretch", hide_index=True)

    st.divider()
    with st.expander("Demo DAS Simulator (optional, for testing without real hardware)", expanded=False):
        scenarios = sorted(SCENARIOS_DIR.glob("*.yaml")) if SCENARIOS_DIR.exists() else []
        if not scenarios:
            st.info("No scenario files found in scenarios/.")
            return
        sim_stat = simulator_status()
        c1, c2, c3 = st.columns([2, 1, 1.2])
        with c1:
            scen = st.selectbox("Scenario", scenarios, format_func=lambda p: p.name, key="ctrl_scen")
        with c2:
            port = st.number_input("Modbus TCP Port", min_value=1, max_value=65535, value=5020,
                                   step=1, key="ctrl_sim_port")
        with c3:
            st.write("")
            if sim_stat["running"]:
                if st.button("Stop simulator", key="stop_sim", use_container_width=True):
                    stop_simulator()
                    st.rerun()
            else:
                if st.button("Start simulator", key="start_sim", use_container_width=True):
                    start_simulator(str(scen), int(port))
                    st.rerun()
        if sim_stat["running"]:
            meta = sim_stat.get("meta") or {}
            st.success(f"Simulator running (PID {sim_stat['pid']}) — {meta.get('scenario', '')} on port {meta.get('port', '')}")
        sim_log = read_log_tail(sim_stat.get("log_path"), lines=20)
        if sim_log:
            st.code(sim_log, language="text")


def main() -> None:
    st.set_page_config(page_title="OCEMS Collector Control", layout="wide")
    st.title("OCEMS Collector & Simulator Control")
    page_collector_control()


if __name__ == "__main__":
    main()
