"""Unified OCEMS Console: Onboarding, Register Scanner, Collector Control, Live Monitor, Compliance Report.

    streamlit run app.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st

from tools.collector_ui import page_collector_control
from tools.onboarding_ui import page_onboarding, page_scanner
from tools.process_control import running_simulators_count
from tools.receiver_ui import render_page
from tools.reports import page_reports

PAGES = [
    "1. Factory Onboarding",
    "2. Register Scanner",
    "3. Collector & Simulator",
    "4. Live Monitor & DB",
    "5. Compliance Report",
]


def _sidebar_status() -> None:
    from tools.process_control import list_process_statuses
    running_collectors = len(list_process_statuses("collector"))      # one per DAS
    simulators = running_simulators_count()
    st.sidebar.divider()
    st.sidebar.caption(
        f"Active collectors: **{running_collectors}** | "
        f"Simulators: **{simulators} running**"
    )


def _page_live_monitor() -> None:
    from tools.site_picker import pick_device, pick_site
    c1, c2, c3 = st.columns([2, 1, 0.8])
    with c1:
        cfg = pick_site("mon_site")
    if cfg is None:
        return
    device = pick_device(cfg, "mon_das", where=c1)
    with c2:
        refresh = st.selectbox("Auto refresh", ["Off", "5 s", "10 s", "30 s"], index=0, key="mon_refresh")
    with c3:
        st.write("")
        st.button("Refresh now", key="mon_now", use_container_width=True)

    if refresh == "Off":
        render_page(cfg.site_id, device)
    else:
        seconds = int(refresh.split()[0])
        st.fragment(run_every=seconds)(render_page)(cfg.site_id, device)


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
    else:
        page_reports()


if __name__ == "__main__":
    main()
