"""One-time import: today's YAML sites -> their run-time setup in the database.

    python -m tools.import_sites            # show what would be imported (nothing written)
    python -m tools.import_sites --apply    # write
    python -m tools.import_sites --apply --site zz_sugar_two_stacks [--force]

For each site file in config/sites it adds a new configuration version that holds the
site's run-time setup (one profile per DAS + its onboarding section), copied from the
current active version (draft, applicability) when there is one. The previous version is
retired, never deleted. A site whose active version already holds a run-time setup is
skipped (--force imports it again). After this, nothing reads the YAML files at run time
(storage/site_config.py); the YAML files are not needed after the import.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml

from common.device_profile import list_site_paths, load_site_profile
from storage.site_config import runtime_section

ACTIVE_SQL = """SELECT cv.id, cv.version_no, cv.snapshot FROM sites s
                JOIN config_versions cv ON cv.id = s.active_config_version_id WHERE s.site_id = %s"""


def plan_import(path: Path) -> dict:
    """What importing this site file stores (no database access)."""
    profile = load_site_profile(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    onboarding = raw.get("onboarding") if isinstance(raw.get("onboarding"), dict) else {}
    return {"path": path, "profile": profile, "runtime": runtime_section([profile], onboarding)}


def _draft_from_file(path: Path):
    from onboarding.drafts import draft_from_site
    from regulatory.catalogue import load_catalogue
    try:
        return draft_from_site(path, load_catalogue())
    except Exception:
        return None


def import_site(conn, item: dict, force: bool = False) -> str:
    """Store one planned import. Returns what was done (one line)."""
    from gateway.collector import store_site
    profile, runtime, path = item["profile"], item["runtime"], item["path"]
    site_id = profile.site_id
    with conn.cursor() as cur:
        cur.execute(ACTIVE_SQL, (site_id,))
        row = cur.fetchone()
    if row and (row[2] or {}).get("runtime") and not force:
        return f"{site_id}: skipped (configuration v{row[1]} already holds the run-time setup)"
    store_site(conn, profile)                       # creates the sites row when missing (commits)
    snapshot = copy.deepcopy(row[2]) if row and row[2] else {}
    if not snapshot.get("draft"):
        snapshot["draft"] = _draft_from_file(path)
    snapshot["runtime"] = runtime
    rel = str(path.relative_to(ROOT)) if str(path).startswith(str(ROOT)) else str(path)
    snapshot["imported_from"] = rel
    snapshot["imported_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(version_no), 0) + 1 FROM config_versions WHERE site_id = %s",
                    (site_id,))
        version_no = int(cur.fetchone()[0])
        cur.execute("UPDATE config_versions SET status='retired', retired_at=now() "
                    "WHERE site_id=%s AND status='active'", (site_id,))
        cur.execute(
            """INSERT INTO config_versions (site_id, version_no, status, snapshot, notes, created_by, activated_at)
               VALUES (%s,%s,'active',%s::jsonb,%s,%s, now()) RETURNING id""",
            (site_id, version_no, json.dumps(snapshot, default=str),
             f"run-time setup imported from {rel}", "tools.import_sites"))
        version_id = cur.fetchone()[0]
        cur.execute("UPDATE sites SET active_config_version_id=%s WHERE site_id=%s", (version_id, site_id))
        # The DAS options in the device registry (written by onboarding since env-22)
        cur.execute(
            """UPDATE sources SET config = config || %s::jsonb, updated_at = now()
               WHERE site_id = %s AND code = %s""",
            (json.dumps({"das_type": profile.das_type, "period_minutes": profile.period_minutes or ""}),
             site_id, profile.device))
    conn.commit()
    return f"{site_id}: imported as configuration v{version_no} (DAS {profile.device}, {len(profile.channels)} channels)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Import YAML sites into the database (run-time setup)")
    ap.add_argument("--apply", action="store_true", help="write (default: only show)")
    ap.add_argument("--site", action="append", help="only this site_id (repeatable)")
    ap.add_argument("--force", action="store_true", help="import again even when already imported")
    args = ap.parse_args(argv)

    items, failed = [], []
    for path in list_site_paths():
        try:
            item = plan_import(path)
        except Exception as exc:
            failed.append(f"{path}: cannot be read ({exc})")
            continue
        if args.site and item["profile"].site_id not in args.site:
            continue
        items.append(item)
    for line in failed:
        print("  !", line)
    if not args.apply:
        for it in items:
            p = it["profile"]
            print(f"  would import {p.site_id} from {it['path'].relative_to(ROOT)}: DAS {p.device} "
                  f"({p.das_type}), {len(p.channels)} channels")
        print("nothing written; run with --apply to import")
        return 1 if failed else 0

    import psycopg
    from gateway.settings import Settings
    with psycopg.connect(Settings().db_dsn, connect_timeout=5) as conn:
        for it in items:
            try:
                print("  " + import_site(conn, it, force=args.force))
            except Exception as exc:
                conn.rollback()
                print(f"  ! {it['profile'].site_id}: not imported ({exc})")
                failed.append(it["profile"].site_id)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
