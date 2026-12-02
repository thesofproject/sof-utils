# SPDX-License-Identifier: BSD-3-Clause
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import dsp_clocks as dc  # noqa: E402


class LookupTest(unittest.TestCase):
    def setUp(self):
        dc.set_override_hz(0)
        os.environ.pop(dc.ENV_OVERRIDE, None)

    def test_did_beats_name(self):
        r = dc.lookup_dsp_clock_hz((0x8086, 0xE428), "sof-nvl")
        self.assertEqual((r.hz, r.source, r.name), (442_368_000, dc.SRC_PCI_DID, "PTL"))

    def test_name_fallback_prefers_nvl_s(self):
        self.assertEqual(dc.lookup_dsp_clock_hz(None, "sof-nvl-s (0000:00:1f.3)").hz, 438_857_000)
        self.assertEqual(dc.lookup_dsp_clock_hz(None, "sof-nvl (0000:00:1f.3)").hz, 614_400_000)

    def test_unknown_defaults(self):
        r = dc.lookup_dsp_clock_hz((0x8086, 0xFFFF), "mystery")
        self.assertEqual((r.hz, r.source), (dc.DEFAULT_DSP_CLOCK_HZ, dc.SRC_DEFAULT))

    def test_override_and_env(self):
        os.environ[dc.ENV_OVERRIDE] = "40000000"
        self.assertEqual(dc.lookup_dsp_clock_hz((0x8086, 0xE428)).source, dc.SRC_OVERRIDE)
        dc.set_override_hz(1_000_000)
        self.assertEqual(dc.lookup_dsp_clock_hz().hz, 1_000_000)
        os.environ[dc.ENV_OVERRIDE] = "junk"
        dc.set_override_hz(0)
        self.assertEqual(dc.lookup_dsp_clock_hz().source, dc.SRC_DEFAULT)

    def test_platform_did_roundtrip(self):
        plat, did = dc.split_platform_did("sof-nvl-s (0000:00:1f.3) #6e50")
        self.assertEqual((plat, did), ("sof-nvl-s (0000:00:1f.3)", (0x8086, 0x6E50)))
        self.assertEqual(dc.split_platform_did("x #1022:15e2")[1], (0x1022, 0x15E2))
        self.assertEqual(dc.split_platform_did("sof-ptl (0000:00:1f.3)"), ("sof-ptl (0000:00:1f.3)", None))
        self.assertEqual(dc.format_platform_did(0x8086, 0xE428), "#e428")
        self.assertEqual(dc.format_platform_did(0x1022, 0x15E2), "#1022:15e2")


class ParseInfoTest(unittest.TestCase):
    """sof_cdev_info platform string -> snapshot clock, as sent by sof_remote_server."""

    def setUp(self):
        dc.set_override_hz(0)
        os.environ.pop(dc.ENV_OVERRIDE, None)

    @staticmethod
    def _parse(platform: bytes):
        import struct
        import backend

        raw = struct.pack("<IIIIIIIIHHHHI32s64s", 1, 1, 7, 1, 1, 5, 1, 4096,
                          2, 0, 0, 0, 6, platform, b"sof.ri")
        snap = backend.TelemetrySnapshot()
        backend.TelemetryParser().parse_cdev_info_into(raw, snap)
        return snap

    def test_did_suffix(self):
        snap = self._parse(b"sof-nvl-s (0000:00:1f.3) #6e50")
        self.assertEqual(snap.platform, "sof-nvl-s (0000:00:1f.3)")
        self.assertEqual((snap.pci_did, snap.dsp_clock_hz, snap.dsp_clock_source),
                         ("8086:6e50", 438_857_000, dc.SRC_PCI_DID))

    def test_name_fallback_without_did(self):
        snap = self._parse(b"sof-ptl (0000:00:1f.3)")
        self.assertEqual((snap.dsp_clock_hz, snap.dsp_clock_source), (442_368_000, dc.SRC_NAME))

    def test_unknown_is_default(self):
        snap = self._parse(b"local-sof")
        self.assertEqual((snap.dsp_clock_hz, snap.dsp_clock_source),
                         (dc.DEFAULT_DSP_CLOCK_HZ, dc.SRC_DEFAULT))

    def test_driver_name_reaches_lookup(self):
        # Local non-PCI fallback platform "<driver> (local)" must resolve by name
        snap = self._parse(b"sof-mt8195 (local)")
        self.assertEqual((snap.dsp_clock_hz, snap.dsp_clock_source), (720_000_000, dc.SRC_NAME))

    def test_append_truncates_name(self):
        out = dc.append_platform_did("sof-nvl-s (0000:00:1f.3) extra-long-name", 0x8086, 0x6E50)
        self.assertEqual(len(out), 31)
        self.assertTrue(out.endswith(" #6e50"))


class KconfigConsistencyTest(unittest.TestCase):
    """Compare the table against Zephyr Kconfig defaults (skipped w/o a tree)."""

    def test_values_match_kconfig(self):
        zbase = os.environ.get("ZEPHYR_BASE") or os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "zephyr"
        )
        checked = 0
        for clk in list(dc.PCI_DID_CLOCKS.values()):
            path = os.path.join(zbase, clk.kconfig)
            if not os.path.isfile(path):
                continue
            with open(path) as f:
                vals = {int(v) for v in re.findall(r"default\s+(\d{6,})", f.read())}
            self.assertIn(clk.hz, vals, f"{clk.name}: {clk.hz} not in {clk.kconfig}")
            checked += 1
        if not checked:
            self.skipTest("no Zephyr tree found (set ZEPHYR_BASE)")


if __name__ == "__main__":
    unittest.main()
