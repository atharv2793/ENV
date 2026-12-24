"""The one site selector of every page: sites come from the database, never from files."""
from __future__ import annotations

import streamlit as st

from storage.site_config import SiteConfig, list_sites, load_site_config


def pick_site(key: str, label: str = "Site", where=None, dsn: str | None = None) -> SiteConfig | None:
    """A selectbox of the activated sites; returns the chosen site's configuration, or None
    (with a message) when there is none or the database cannot be reached."""
    where = where or st
    try:
        entries = [e for e in list_sites(dsn) if e.ready]
    except Exception as exc:
        where.error(f"Sites are read from the database, which is not reachable: {exc}")
        return None
    if not entries:
        where.info("No activated sites in the database. Activate one in Factory Onboarding first.")
        return None
    names = {e.site_id: f"{e.site_id} ({e.name})" if e.name and e.name != e.site_id else e.site_id
             for e in entries}
    choice = where.selectbox(label, list(names), format_func=names.get, key=key)
    try:
        return load_site_config(choice, dsn)
    except Exception as exc:
        where.error(f"Could not load {choice}: {exc}")
        return None


def pick_device(cfg: SiteConfig, key: str, where=None) -> str:
    """The DAS to show when a site has several (the only one otherwise)."""
    if len(cfg.devices) == 1:
        return cfg.devices[0].device
    return (where or st).selectbox("DAS", cfg.device_names, key=key)
