"""Unified OCEMS Console: Onboarding, Register Scanner, Collector Control, Live Monitor, Reports, Dashboard.

    streamlit run app.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st

from common.device_profile import list_site_paths, load_site_profile, site_label
from tools.collector_ui import page_collector_control
from tools.dashboard import page_dashboard
from tools.onboarding_ui import page_onboarding, page_scanner
from tools.process_control import collector_status, running_simulators_count
from tools.receiver_ui import render_page
from tools.reports import page_reports

PAGES = [
    "1. Factory Onboarding",
    "2. Register Scanner",
    "3. Collector & Simulator",
    "4. Live Monitor & DB",
    "5. Compliance Reports",
    "6. Environmental Dashboard",
]


def _sidebar_status() -> None:
    running_collectors = 0
    for path in list_site_paths():
        try:
            site_id = load_site_profile(path).site_id
            if collector_status(site_id)["running"]:
                running_collectors += 1
        except Exception:
            pass
    simulators = running_simulators_count()
    st.sidebar.divider()
    st.sidebar.caption(
        f"Active collectors: **{running_collectors}** | "
        f"Simulators: **{simulators} running**"
    )


def _page_live_monitor() -> None:
    site_paths = list_site_paths()
    if not site_paths:
        st.info("No site files found in config/sites. Create one in Factory Onboarding first.")
        return
    c1, c2, c3 = st.columns([2, 1, 0.8])
    with c1:
        choice = st.selectbox("Site", site_paths, format_func=site_label, key="mon_site")
    with c2:
        refresh = st.selectbox("Auto refresh", ["Off", "5 s", "10 s", "30 s"], index=0, key="mon_refresh")
    with c3:
        st.write("")
        st.button("Refresh now", key="mon_now", use_container_width=True)

    if refresh == "Off":
        render_page(str(choice))
    else:
        seconds = int(refresh.split()[0])
        st.fragment(run_every=seconds)(render_page)(str(choice))


def main() -> None:
    st.set_page_config(page_title="OCEMS Platform", layout="wide")
    st.sidebar.title("OCEMS Platform")
    page = st.sidebar.radio("Navigation", PAGES, key="nav_page")
    _sidebar_status()

    st.title(page)
    if page == PAGES[0]:
        page_onboarding()
    elif page == PAGES[1]:
        page_scanner()
    elif page == PAGES[2]:
        page_collector_control()
    elif page == PAGES[3]:
        _page_live_monitor()
    elif page == PAGES[4]:
        page_reports()
    else:
        page_dashboard()


if __name__ == "__main__":
    main()
