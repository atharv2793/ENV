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
from gateway.buffer import buffer_size
from gateway.settings import Settings
from tools.process_control import (
    collector_status,
    general_simulator_status,
    read_log_tail,
    site_simulator_status,
    start_collector,
    start_site_simulator,
    stop_collector,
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
    """Only a site whose DAS is on this computer can be simulated (never a real network DAS)."""
    conn = profile.connection
    return conn.type == "tcp" and str(conn.host or "").strip().lower() in LOCAL_HOSTS


def _general_simulator_card(site_paths: list[Path]) -> None:
    stat = general_simulator_status()
    meta = stat.get("meta") or {}
    with st.container(border=True):
        st.markdown("#### General simulator")
        if stat["running"]:
            st.success(f"🟢 Running for **{meta.get('site_id') or '?'}** on port **{meta.get('port')}** "
                       f"(PID {stat['pid']})")
            if st.button("Stop general simulator", key="gen_sim_stop", use_container_width=True):
                stop_site_simulator()
                st.rerun()
        else:
            st.caption("⚪ Stopped")


def page_collector_control() -> None:
    default_dsn = Settings().db_dsn
    db_dsn = st.text_input("PostgreSQL DSN", value=default_dsn, key="ctrl_db_dsn")

    col_ref, _ = st.columns([1, 4])
    with col_ref:
        st.button("Refresh status", key="ctrl_refresh")

    health_map, db_err = _fetch_health_map(db_dsn)
    gap_counts = _fetch_gap_counts(db_dsn)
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

            gen = general_simulator_status()
            gen_meta = gen.get("meta") or {}
            other_sim = gen["running"] and gen_meta.get("site_id") != profile.site_id
            local = _is_local_das(profile)

            with st.container(border=True):
                c1, c2, c3, c5, c4 = st.columns([2.4, 1.9, 2.3, 1.5, 1.2])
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
                    st.caption(f"Device: `{profile.device}` | sends "
                               f"{DAS_KIND.get(profile.das_type, profile.das_type)}")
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
                    waiting = buffer_size(Settings().buffer_dir, profile.site_id)
                    if waiting:
                        st.caption(f"⏳ {waiting} reading(s) waiting in the disk buffer "
                                   "(stored when the database is reachable)")
                    gaps = gap_counts.get(profile.site_id)
                    if gaps:
                        st.caption(f"Gaps (24 h): {gaps[0]} ({gaps[1]} values missing; "
                                   f"{gaps[2]} while the collector was stopped)")
                with c5:
                    if sim_running:
                        if st.button("Stop simulator", key=f"sim_stop_{profile.site_id}",
                                     use_container_width=True):
                            stop_site_simulator(profile.site_id)
                            st.rerun()
                    elif local:
                        if st.button("Start simulator", key=f"sim_start_{profile.site_id}",
                                     disabled=other_sim, use_container_width=True,
                                     help=(f"Stop the simulator for {gen_meta.get('site_id')} first"
                                           if other_sim else "Simulated DAS for this site only")):
                            try:
                                start_site_simulator(profile.site_id, str(path))
                            except Exception as exc:
                                st.session_state[f"sim_err_{profile.site_id}"] = str(exc)
                            else:
                                st.session_state.pop(f"sim_err_{profile.site_id}", None)
                            st.rerun()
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
                        f"General simulator: 🟢 Running for this site on port **{sim_port}** "
                        f"(PID {sim_status['pid']}) — collector reads generated config `{sim_site_path}`"
                    )
                    collector_path = (status.get("meta") or {}).get("site_path")
                    if running and sim_site_path and collector_path and \
                            Path(collector_path).resolve() != Path(sim_site_path).resolve():
                        st.warning("The collector was started before this simulator, so it is not reading it. "
                                   "Stop the collector and start it again.")
                elif local:
                    if other_sim:
                        st.caption(f"General simulator: running for **{gen_meta.get('site_id')}**, not this "
                                   "site. Stop it in the General simulator card below to simulate this site.")
                    else:
                        st.caption("General simulator: ⚪ Not running for this site "
                                   "(press **Start simulator**, then **Start**).")
                    if other_sim and conn.type == "tcp" and str(conn.port) == str(gen_meta.get("port")):
                        st.warning(f"This site's DAS address ({endpoint}) is the port of the simulator for "
                                   f"{gen_meta.get('site_id')}: a collector started now would read "
                                   f"{gen_meta.get('site_id')}'s data, not this site's.")
                sim_err = st.session_state.get(f"sim_err_{profile.site_id}")
                if sim_err:
                    st.error(f"Could not start the simulator: {sim_err}")

                log_tail = read_log_tail(status.get("log_path"), lines=25)
                if log_tail:
                    with st.expander(f"Collector log ({profile.site_id})"):
                        st.code(log_tail, language="text")

    if health_map:
        with st.expander("All collector_health rows in PostgreSQL"):
            st.dataframe(pd.DataFrame(list(health_map.values())), width="stretch", hide_index=True)

    st.divider()
    st.subheader("Simulator")
    _general_simulator_card(site_paths)


def main() -> None:
    st.set_page_config(page_title="OCEMS Collector Control", layout="wide")
    st.title("OCEMS Collector & Simulator Control")
    page_collector_control()


if __name__ == "__main__":
    main()
