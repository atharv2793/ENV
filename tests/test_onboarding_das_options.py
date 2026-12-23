"""Onboarding Step 7 device options (kind of DAS, status bits, time format): exported files
load into the expected profile, defaults write exactly the old files, validation explains."""
import tempfile
import unittest
from pathlib import Path

import yaml

from common.device_profile import load_site_profile
from onboarding.drafts import _das_options_of
from onboarding.legacy_config import build_configs, das_options, parse_status_bits
from onboarding.validation import validate_step7

SITE = {"site_id": "opt_site", "name": "Options site", "timezone": "Asia/Kolkata"}
CONN = {"type": "tcp", "host": "10.0.0.5", "port": 502}


def row(**addr):
    base = {"station": "STACK_1", "type": "STACK", "parameter": "PM", "unit": "mg/Nm3",
            "datatype": "float32", "word_order": "ABCD", "status_map": "0:U,1:C,3:F"}
    return {**base, **addr}


AVG = dict(minute_addr=0, minute_status_addr=2, minute_ts_addr=3, block_addr=5,
           block_status_addr=7, block_ts_addr=8)


def load(device, site):
    tmp = tempfile.mkdtemp()
    Path(tmp, "DEV.yaml").write_text(yaml.safe_dump(device), encoding="utf-8")
    site["site"]["device"] = "DEV"
    Path(tmp, "site.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
    return load_site_profile(Path(tmp, "site.yaml"))


class ExportTests(unittest.TestCase):
    def test_blank_options_write_exactly_the_old_files(self):
        old = build_configs([row(**AVG)], "DEV", SITE, CONN)
        blank = build_configs([row(**AVG)], "DEV", SITE,
                              {**CONN, "das_type": None, "status_type": "", "status_bits": None,
                               "ts_format": float("nan")})
        default = build_configs([row(**AVG)], "DEV", SITE,
                                {**CONN, "das_type": "das_averages", "status_type": "code",
                                 "ts_format": "unix"})
        self.assertEqual(old, blank)
        self.assertEqual(old, default)

    def test_hour_only_das_uses_the_block_columns_for_hour_registers(self):
        device, site = build_configs([row(block_addr=100, block_status_addr=102, block_ts_addr=103)],
                                     "DEV", SITE, {**CONN, "das_type": "period_1h"})
        p = load(device, site)
        ch = p.channels[0]
        self.assertEqual((p.das_type, ch.minute, ch.block, ch.hour.address, ch.hour_ts.address),
                         ("period_1h", None, None, 100, 103))
        self.assertEqual(ch.hour.status_map, {0: "U", 1: "C", 3: "F"})

    def test_status_bits_and_six_register_time(self):
        device, site = build_configs([row(**AVG)], "DEV", SITE,
                                     {**CONN, "status_type": "bits", "status_bits": "3:F,5:C,0:U",
                                      "ts_format": "datetime6"})
        ch = load(device, site).channels[0]
        self.assertEqual((ch.minute.status_type, ch.minute.status_bits),
                         ("bits", ((3, "F"), (5, "C"), (0, "U"))))
        self.assertEqual((ch.minute_ts.ts_format, ch.minute_ts.count), ("datetime6", 6))

    def test_instant_das_needs_no_time_register(self):
        device, site = build_configs([row(minute_addr=0, minute_status_addr=2)], "DEV", SITE,
                                     {**CONN, "das_type": "instant"})
        p = load(device, site)
        self.assertEqual((p.das_type, p.channels[0].minute.address, p.channels[0].minute_ts),
                         ("instant", 0, None))

    def test_no_time_register_dates_by_the_collector_clock(self):
        device, site = build_configs([row(block_addr=5, block_status_addr=7)], "DEV", SITE,
                                     {**CONN, "das_type": "period_15m", "ts_format": "none"})
        self.assertEqual(load(device, site).channels[0].clock, "collector")

    def test_missing_registers_for_the_kind_of_das_are_explained(self):
        with self.assertRaisesRegex(ValueError, "block_addr is required"):
            build_configs([row(minute_addr=0, minute_ts_addr=3)], "DEV", SITE,
                          {**CONN, "das_type": "period_15m"})
        with self.assertRaisesRegex(ValueError, "block_ts_addr is required"):
            build_configs([row(block_addr=5)], "DEV", SITE, {**CONN, "das_type": "period_1h"})

    def test_options_are_checked(self):
        with self.assertRaisesRegex(ValueError, "needs status_bits"):
            das_options({"status_type": "bits"})
        with self.assertRaisesRegex(ValueError, "das_type must be one of"):
            das_options({"das_type": "csv"})
        with self.assertRaisesRegex(ValueError, "listed twice"):
            parse_status_bits("3:F,3:C")

    def test_import_reads_the_options_back(self):
        device, site = build_configs([row(block_addr=100, block_status_addr=102, block_ts_addr=103)],
                                     "DEV", SITE, {**CONN, "das_type": "period_1h",
                                                   "status_type": "bits", "status_bits": "3:F,0:U",
                                                   "ts_format": "unix_ms"})
        self.assertEqual(_das_options_of(load(device, site)),
                         {"das_type": "period_1h", "status_type": "bits", "status_bits": "3:F,0:U",
                          "ts_format": "unix_ms", "period_minutes": ""})


class ValidationTests(unittest.TestCase):
    def draft(self, device_options, channel):
        device = {"device_id": "DAS1", "name": "DAS", "protocol": "tcp", "host": "10.0.0.5",
                  "port": 502, "register": "holding", **device_options}
        ch = {"device_id": "DAS1", "channel_id": "PM1", "datatype": "float32", "word_order": "ABCD",
              "status_map": "0:U", "address_source": "vendor_document", **channel}
        return {"devices": [device], "channels": [ch], "mappings": [], "monitoring_points": []}

    def errors(self, draft):
        return [i.message for i in validate_step7(draft, None, []) if i.severity == "error"]

    def test_hour_only_device_needs_block_columns_not_minute(self):
        errs = self.errors(self.draft({"das_type": "period_1h"}, {"block_addr": 5}))
        self.assertTrue(any("block_ts_addr is required" in e and "1-hour" in e for e in errs), errs)
        self.assertFalse(any("minute_addr" in e for e in errs), errs)

    def test_default_device_still_needs_minute_registers(self):
        errs = self.errors(self.draft({}, {"block_addr": 5}))
        self.assertTrue(any("minute_addr is required" in e for e in errs), errs)

    def test_bad_status_bits_are_reported_on_the_device(self):
        errs = self.errors(self.draft({"status_type": "bits", "status_bits": "3:X"},
                                      {"minute_addr": 0, "minute_ts_addr": 3}))
        self.assertTrue(any(e.startswith("Device DAS1") and "unknown flag" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
