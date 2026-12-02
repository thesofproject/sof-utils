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
