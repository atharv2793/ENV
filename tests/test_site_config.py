"""env-22: the database is the master configuration; any number of DAS per factory.

No database needed: profiles come from a tracked site file (the YAML loader is kept for
import / export only) and the database is replaced by a fake connection.
"""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from common.device_profile import load_site_profile
from core.profile_codec import profile_to_snapshot
from gateway.aggregator import channel_keys
from gateway.collector import device_buffer_path, device_profile
from onboarding.models import blank_device, next_simulator_port
from storage import site_config as sc
from tools.build_site_sim import sim_slots

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "config" / "sites" / "zz_sugar_two_stacks" / "site.yaml"


def _base():
    return load_site_profile(SITE)


def _two_das():
    """The test site split in two: stacks on DAS1 (5020), the ETP on DAS2 (5021, instant)."""
    p = _base()
    stacks = tuple(c for c in p.channels if c.station_id != "ETP_OUTLET")
    etp = tuple(c for c in p.channels if c.station_id == "ETP_OUTLET")
    das1 = replace(p, device="DAS1", channels=stacks)
    das2 = replace(p, device="DAS2", channels=etp, das_type="instant",
                   connection=replace(p.connection, port=5021))
    return das1, das2


class FakeCursor:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, rows):
        self.cur = FakeCursor(rows)

    def cursor(self):
        return self.cur


class RuntimeSectionTest(unittest.TestCase):
    def test_round_trip_one_das(self):
        p = _base()
        rt = sc.runtime_section([p], {"site_limits": []})
        cfg = sc.config_from_runtime(p.site_id, "x", 7, 2, json.loads(json.dumps(rt)))
        self.assertEqual(cfg.profile, p)                   # one DAS: exactly that profile
        self.assertEqual(cfg.device_names, [p.device])
        self.assertEqual(cfg.version_no, 2)

    def test_round_trip_two_das(self):
        d1, d2 = _two_das()
        rt = json.loads(json.dumps(sc.runtime_section([d1, d2], {})))
        cfg = sc.config_from_runtime(d1.site_id, "x", 1, 1, rt)
        self.assertEqual(cfg.devices, (d1, d2))
        self.assertEqual(cfg.device("DAS2").das_type, "instant")
        self.assertEqual(cfg.device_of("ETP_OUTLET", "pH").device, "DAS2")
        self.assertIsNone(cfg.device_of("NOPE", "pH"))
        with self.assertRaises(KeyError):
            cfg.device("DAS9")
        merged = cfg.profile
        self.assertEqual(len(merged.channels), len(d1.channels) + len(d2.channels))
        self.assertEqual(merged.connection, d1.connection)

    def test_three_das(self):
        p = _base()
        by_station = {}
        for c in p.channels:
            by_station.setdefault(c.station_id, []).append(c)
        devices = [replace(p, device=f"DAS{i + 1}", channels=tuple(chs),
                           connection=replace(p.connection, port=5020 + i))
                   for i, chs in enumerate(by_station.values())]
        self.assertEqual(len(devices), 3)
        cfg = sc.config_from_runtime(p.site_id, "n", 1, 1,
                                     json.loads(json.dumps(sc.runtime_section(devices, {}))))
        self.assertEqual(cfg.device_names, ["DAS1", "DAS2", "DAS3"])
        self.assertEqual(sorted((c.station_id, c.parameter) for c in cfg.profile.channels),
                         sorted((c.station_id, c.parameter) for c in p.channels))
        self.assertEqual(device_buffer_path(Path("b"), cfg, cfg.devices[2]).name, f"{p.site_id}__DAS3.jsonl")

    def test_no_devices_refused(self):
        with self.assertRaises(ValueError):
            sc.runtime_section([], {})

    def test_mixed_site_ids_refused(self):
        d1, d2 = _two_das()
        with self.assertRaises(ValueError):
            sc.runtime_section([d1, replace(d2, site_id="other")], {})

    def test_duplicate_name_refused(self):
        d1, d2 = _two_das()
        with self.assertRaisesRegex(ValueError, "name used twice"):
            sc.check_devices([d1, replace(d2, device="DAS1")])

    def test_duplicate_address_refused(self):
        d1, d2 = _two_das()
        with self.assertRaisesRegex(ValueError, "same address"):
            sc.check_devices([d1, replace(d2, connection=d1.connection)])

    def test_other_unit_id_same_port_allowed(self):
        d1, d2 = _two_das()
        sc.check_devices([d1, replace(d2, connection=replace(d1.connection, unit_id=2))])

    def test_same_channel_on_two_das_refused(self):
        d1, d2 = _two_das()
        with self.assertRaisesRegex(ValueError, "keep it on one DAS"):
            sc.check_devices([d1, replace(d2, channels=d2.channels + d1.channels[:1])])

    def test_no_runtime_is_not_ready(self):
        with self.assertRaises(sc.SiteNotReady):
            sc.config_from_runtime("s", "n", 1, 1, {})


class LoadTest(unittest.TestCase):
    def _row(self, p):
        return (p.site_id, "Name", 11, 3, sc.runtime_section([p], {}), {"site": {}})

    def test_load_from_connection_writes_cache(self):
        p = _base()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = sc.load_site_config_conn(FakeConn([self._row(p)]), p.site_id, tmp)
            self.assertEqual(cfg.profile, p)
            self.assertFalse(cfg.from_cache)
            self.assertTrue((Path(tmp) / f"{p.site_id}.json").exists())

    def test_unknown_and_never_activated(self):
        with self.assertRaises(KeyError):
            sc.load_site_config_conn(FakeConn([]), "nope")
        with self.assertRaises(sc.SiteNotReady):
            sc.load_site_config_conn(FakeConn([("s", "n", None, None, None, None)]), "s")

    def test_database_down_uses_cache(self):
        import psycopg
        p = _base()
        with tempfile.TemporaryDirectory() as tmp:
            sc.load_site_config_conn(FakeConn([self._row(p)]), p.site_id, tmp)
            with mock.patch("psycopg.connect", side_effect=psycopg.OperationalError("down")):
                cfg = sc.load_site_config(p.site_id, dsn="postgresql://x", cache_dir=tmp)
                self.assertTrue(cfg.from_cache)
                self.assertEqual(cfg.profile, p)
                self.assertEqual(cfg.version_no, 3)
                with self.assertRaises(psycopg.OperationalError):
                    sc.load_site_config(p.site_id, dsn="postgresql://x", use_cache=False, cache_dir=tmp)
                with self.assertRaises(psycopg.OperationalError):   # nothing cached for this site
                    sc.load_site_config("other", dsn="postgresql://x", cache_dir=tmp)

    def test_list_sites(self):
        rows = [("a", "A", 2, [{"device": "DAS1"}, {"device": "DAS2"}]),
                ("b", "B", 1, None),
                ("c", None, None, None)]
        out = {e.site_id: e for e in sc.list_sites(conn=FakeConn(rows))}
        self.assertTrue(out["a"].ready)
        self.assertEqual(out["a"].devices, ("DAS1", "DAS2"))
        self.assertEqual(out["b"].label, "b (setup incomplete)")
        self.assertEqual(out["c"].reason, "never activated")

    def test_active_version_id(self):
        self.assertEqual(sc.active_version_id(FakeConn([(5,)]), "s"), 5)
        self.assertIsNone(sc.active_version_id(FakeConn([(None,)]), "s"))
        self.assertIsNone(sc.active_version_id(FakeConn([]), "s"))


class CollectorTest(unittest.TestCase):
    def setUp(self):
        d1, d2 = _two_das()
        self.cfg = sc.config_from_runtime(d1.site_id, "n", 1, 1, sc.runtime_section([d1, d2], {}))

    def test_device_choice(self):
        self.assertEqual(device_profile(self.cfg, "DAS2").device, "DAS2")
        with self.assertRaises(SystemExit):          # several DAS: --device is required
            device_profile(self.cfg)
        one = sc.config_from_runtime("s", "n", 1, 1, sc.runtime_section([_base()], {}))
        self.assertEqual(device_profile(one), _base())

    def test_buffer_per_das(self):
        d1, d2 = self.cfg.devices
        site = d1.site_id
        self.assertEqual(device_buffer_path(Path("b"), self.cfg, d1).name, f"{site}.jsonl")
        self.assertEqual(device_buffer_path(Path("b"), self.cfg, d2).name, f"{site}__DAS2.jsonl")

    def test_reload_on_new_version_and_stop_when_das_removed(self):
        import gateway.collector as col
        d1, d2 = self.cfg.devices
        v2 = replace(self.cfg, config_version_id=2, version_no=2)
        v3 = sc.config_from_runtime(d1.site_id, "n", 3, 3, sc.runtime_section([d1], {}))   # DAS2 gone
        versions = iter([2, 3])

        class Loop:
            def __init__(self, *a):
                self.conn = mock.Mock(closed=False)

            def cycle(self):
                pass

            def close(self):
                pass

        with mock.patch("storage.site_config.load_site_config", side_effect=[self.cfg, v2, v3]) as load, \
                mock.patch("storage.site_config.active_version_id", side_effect=lambda *a: next(versions)), \
                mock.patch.object(col, "RELOAD_CHECK_S", 0), \
                mock.patch.object(col, "CollectorLoop", Loop), \
                mock.patch.object(col, "make_adapter", return_value=mock.Mock(kind="fake")), \
                mock.patch.object(col, "ReadingBuffer", mock.MagicMock()), \
                mock.patch.object(col.time, "sleep"), \
                self.assertLogs("collector", "INFO") as logs:
            col.run(d1.site_id, device="DAS2")
        self.assertEqual(load.call_count, 3)
        text = "\n".join(logs.output)
        self.assertIn("configuration v2 activated: reloading", text)
        self.assertIn("DAS DAS2 is no longer in configuration v3", text)

    def test_aggregator_keys_per_das(self):
        d1, d2 = self.cfg.devices
        self.assertTrue(all(not k.startswith("ETP_OUTLET|") for k in channel_keys(d1)))
        self.assertEqual(sorted(channel_keys(d2)),
                         sorted(f"ETP_OUTLET|{c.parameter}" for c in d2.channels))


class SimulatorAndOnboardingTest(unittest.TestCase):
    def test_sim_slots_follow_registers(self):
        p = _base()
        slots = sim_slots(p)
        self.assertEqual(sorted(slots.values()), list(range(len(p.channels))))

    def test_sim_slots_refuse_off_layout(self):
        p = _base()
        ch = p.channels[0]
        bad = replace(ch, minute=replace(ch.minute, address=ch.minute.address + 3))
        with self.assertRaises(ValueError):
            sim_slots(replace(p, channels=(bad,) + p.channels[1:]))

    def test_simulator_ports(self):
        self.assertEqual(next_simulator_port([]), 5020)
        self.assertEqual(next_simulator_port([{"port": 502}, {"port": 5020}]), 5021)
        self.assertEqual(blank_device()["port"], 502)              # first DAS: a real one
        first = blank_device()
        second = blank_device([first["device_id"]], [first])
        self.assertEqual(second["port"], 5020)
        self.assertNotEqual(second["device_id"], first["device_id"])

    def test_view_dict(self):
        from tools.onboarding_wizard import view_site_dict
        one = {"site": {"site_id": "s", "device": "DAS1"}, "channels": [{"station_id": "A"}]}
        self.assertIs(view_site_dict([("DAS1", {}, one, [])]), one)
        two = {"site": {"site_id": "s", "device": "DAS2"}, "channels": [{"station_id": "B"}]}
        view = view_site_dict([("DAS1", {}, one, []), ("DAS2", {}, two, [])])
        self.assertEqual(view["site"]["devices"], ["DAS1", "DAS2"])
        self.assertNotIn("device", view["site"])
        self.assertEqual([c["device"] for c in view["channels"]], ["DAS1", "DAS2"])
        self.assertEqual(one["site"]["device"], "DAS1")           # inputs untouched

    def test_activation_writes_no_site_file(self):
        from tools import onboarding_wizard as w
        site_id = "zz_test_no_files_written"
        draft = {"site": {"site_id": site_id}, "mappings": [], "devices": [], "status": "draft",
                 "review": {}, "history": [], "activated_files": {"site": "old"}}
        exports = [("DAS1", {}, {"onboarding": {}}, [])]
        stored = {"config_version": {"version_no": 1}}
        with mock.patch.object(w, "_persist", return_value=stored), \
                mock.patch.object(w, "save_draft") as save, \
                mock.patch("pathlib.Path.write_text", side_effect=AssertionError("file written")), \
                mock.patch("pathlib.Path.mkdir", side_effect=AssertionError("folder made")):
            result = w._activate(draft, None, None, [], exports, [_base()], [], False)
        self.assertEqual(result["version_no"], 1)
        self.assertNotIn("activated_files", draft)
        save.assert_called_once()
        self.assertFalse((ROOT / "config" / "sites" / site_id).exists())

    def test_config_changes(self):
        d1, d2 = _two_das()
        limits = {"site_limits": [{"monitoring_point_id": "STACK_1", "parameter": "PM", "max": 150, "unit": "mg/Nm3"},
                                  {"monitoring_point_id": "STACK_2", "parameter": "PM", "max": 150, "unit": "mg/Nm3"}]}
        old = sc.config_from_runtime(d1.site_id, "n", 1, 3, sc.runtime_section([d1, d2], limits))
        self.assertEqual(sc.config_changes(old, [d1, d2], limits), [])
        ch = d2.channels[0]
        moved = d1.channels[0]
        new1 = replace(d1, channels=d1.channels[1:])
        new2 = replace(d2, connection=replace(d2.connection, port=5022),
                       channels=(replace(ch, minute=replace(ch.minute, address=ch.minute.address + 10)),)
                       + d2.channels[1:] + (moved,))
        new3 = replace(d1, device="DAS3", connection=replace(d1.connection, port=5030), channels=())
        new_limits = {"site_limits": [{"monitoring_point_id": "STACK_1", "parameter": "PM", "max": 100,
                                       "unit": "mg/Nm3"}]}
        text = "\n".join(sc.config_changes(old, [new1, new2, new3], new_limits))
        self.assertIn("DAS DAS3 added", text)
        self.assertIn("DAS DAS2 connection: port 5021 -> 5022", text)
        self.assertIn(f"{moved.station_id} {moved.parameter} moved from DAS DAS1 to DAS DAS2", text)
        self.assertIn(f"{ch.station_id} {ch.parameter} registers changed (minute)", text)
        self.assertIn("Limit STACK_1 PM changed: max 150 mg/Nm3 -> max 100 mg/Nm3", text)
        self.assertIn("Limit STACK_2 PM removed", text)
        text = "\n".join(sc.config_changes(old, [d1], limits))
        self.assertIn("DAS DAS2 removed", text)
        self.assertIn("removed (was on DAS DAS2)", text)

    def test_das_rows_and_real_das_test(self):
        from tools import onboarding_wizard as w
        d1, d2 = _two_das()
        rows = w.das_rows([d1, d2], [{"device_id": "DAS1", "name": "Stacks", "simulated": True}])
        self.assertEqual([r["DAS"] for r in rows], ["DAS1", "DAS2"])
        self.assertEqual(rows[0]["Name"], "Stacks")
        self.assertEqual(rows[0]["DAS kind"], "simulated")
        self.assertEqual(rows[1]["DAS kind"], "real")
        self.assertIn(":5021 unit", rows[1]["Address"])
        self.assertEqual(rows[1]["Sends"], "live values (we average)")
        cfg = sc.SiteConfig(d1.site_id, "n", 0, 0, (d1, d2))
        with mock.patch("tools.validate_site.validate_live", side_effect=lambda p: p.device) as live:
            out = w.communication_test(cfg, ["DAS1", "DAS2"], temporary=False)
        self.assertEqual(live.call_count, 2)
        self.assertEqual(out["DAS2"], ("DAS2", d2))

    def test_collector_of_a_das(self):
        from tools import process_control as pc
        d1, d2 = _two_das()
        two = sc.SiteConfig(d1.site_id, "n", 1, 1, (d1, d2))
        one = sc.SiteConfig(d1.site_id, "n", 1, 1, (d1,))
        self.assertIsNone(pc.das_collector_device(one, "DAS1"))
        self.assertEqual(pc.das_collector_device(two, "DAS2"), "DAS2")
        running = set()
        with mock.patch.object(pc, "collector_status",
                               side_effect=lambda s, d=None: {"running": pc.collector_key(s, d) in running}), \
                mock.patch.object(pc, "start_collector") as start:
            # a collector started when the site had one DAS still reads DAS1
            running.add(pc.collector_key(d1.site_id))
            self.assertTrue(pc.das_collector_status(two, "DAS1")["running"])
            self.assertFalse(pc.das_collector_status(two, "DAS2")["running"])
            self.assertFalse(pc.start_das_collector(two, "DAS1", "dsn"))       # not started twice
            self.assertTrue(pc.start_das_collector(two, "DAS2", "dsn"))
            start.assert_called_once_with(d1.site_id, "dsn", "DAS2")

    def test_collector_page_header_follows_state(self):
        from tools.collector_ui import header_actions

        def s(dev, on):
            return {"device": dev, "collector": {"running": on}}
        none = header_actions([s("DAS1", False), s("DAS2", False)])
        self.assertEqual((none["start"], none["stop"]), ("Start all", False))
        some = header_actions([s("DAS1", True), s("DAS2", False)])
        self.assertEqual((some["start"], some["stop"]), ("Start the rest (DAS2)", True))
        self.assertIn("1 of 2", some["label"])
        every = header_actions([s("DAS1", True), s("DAS2", True)])
        self.assertEqual((every["start"], every["stop"]), (None, True))      # no Start when all run
        self.assertIn("2 of 2", every["label"])

    def test_collector_page_next_action(self):
        from tools import collector_ui as ui
        d1, d2 = _two_das()
        draft = {"devices": [{"device_id": "DAS1", "simulated": True}, {"device_id": "DAS2", "simulated": False}]}
        cfg = sc.SiteConfig(d1.site_id, "n", 1, 1, (d1, d2), {}, draft)

        def state(dev, collector, sim):
            with mock.patch.object(ui, "das_collector_status", return_value={"running": collector}), \
                    mock.patch.object(ui, "site_simulator_status", return_value={"running": sim}):
                return ui.das_state(cfg, cfg.device(dev))
        self.assertEqual(state("DAS1", False, False)["next"], "simulator")   # simulated: simulator first
        self.assertEqual(state("DAS1", False, True)["next"], "collector")
        self.assertIsNone(state("DAS1", True, True)["next"])                 # all running: nothing red
        real = state("DAS2", False, False)
        self.assertFalse(real["simulated"])                                  # real DAS: no simulator
        self.assertEqual(real["next"], "collector")

    def test_simulators_of_several_sites_only_port_clash_refused(self):
        from tools import process_control as pc
        p = _base()
        cfg = sc.SiteConfig(p.site_id, "n", 1, 1, (p,))
        other = {"simulator:general:other_site:DAS1": {"meta": {"site_id": "other_site", "device": "DAS1",
                                                                "port": p.connection.port}}}
        with mock.patch.object(pc, "general_simulators", return_value=other):
            self.assertEqual(pc.simulator_on_port(p.connection.port), ("other_site", "DAS1"))
            with self.assertRaisesRegex(RuntimeError, "used by the simulator of other_site DAS DAS1"):
                pc.start_site_simulator(cfg)
        moved = {"simulator:general:other_site:DAS1": {"meta": {"site_id": "other_site", "device": "DAS1",
                                                                "port": 5999}}}
        with mock.patch.object(pc, "general_simulators", return_value=moved), \
                mock.patch.object(pc, "_port_open", return_value=False), \
                mock.patch("tools.build_site_sim.write_site_sim", return_value={"config_dir": "x"}), \
                mock.patch.object(pc, "start_managed_process", return_value={"pid": 1}) as start:
            pc.start_site_simulator(cfg)                       # another site running is no reason to refuse
        start.assert_called_once()

    def test_draft_from_database(self):
        from onboarding import drafts
        p = _base()
        stored = {"site": {"site_id": p.site_id}, "status": "activated",
                  "review": {"approved": True, "approved_at": "2026-12-24"}, "history": []}
        cfg = sc.SiteConfig(p.site_id, "n", 1, 4, (p,), {}, stored)
        with mock.patch("storage.site_config.load_site_config", return_value=cfg):
            draft = drafts.draft_from_database(p.site_id)
        self.assertEqual(draft["status"], "draft")
        self.assertFalse(draft["review"]["approved"])
        self.assertIn("v4", draft["history"][-1]["note"])
        self.assertEqual(stored["status"], "activated")           # the stored copy is untouched

    def test_snapshot_survives_json(self):
        p = _base()
        snap = json.loads(json.dumps(profile_to_snapshot(p)))
        cfg = sc.config_from_runtime(p.site_id, "n", 1, 1, {"devices": [snap]})
        self.assertEqual(cfg.profile, p)


if __name__ == "__main__":
    unittest.main()
