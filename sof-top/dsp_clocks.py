# SPDX-License-Identifier: BSD-3-Clause
"""
dsp_clocks.py — Maximum DSP core clock database for sof-top.

The SOF telemetry interface does not publish the DSP core clock, so the
frequency is looked up from the hardware identification instead. The values
are the Zephyr `CONFIG_XTENSA_CCOUNT_HZ` defaults of the matching SOF target
and are treated as the maximum (nominal) DSP clock.

Lookup order (first hit wins):
  1. User override (`set_override_hz()` / `SOF_TOP_DSP_CLOCK_HZ` env variable)
  2. PCI vendor:device ID
  3. Platform / driver name substring (non-PCI targets, or no DID available)
  4. DEFAULT_DSP_CLOCK_HZ (unverified)

To add a platform, add a PCI_DID_CLOCKS row (and/or a NAME_CLOCKS row) and
cite the Zephyr Kconfig symbol the value comes from.
"""

import os
import re
from typing import NamedTuple, Optional, Tuple

PCI_VENDOR_INTEL = 0x8086

DEFAULT_DSP_CLOCK_HZ = 400_000_000

ENV_OVERRIDE = "SOF_TOP_DSP_CLOCK_HZ"

# Confidence / source tags returned by lookup_dsp_clock_hz()
SRC_OVERRIDE = "override"
SRC_PCI_DID = "pci-did"
SRC_NAME = "name"
SRC_DEFAULT = "default"


class DspClock(NamedTuple):
    name: str
    hz: int
    kconfig: str  # where the value comes from in the Zephyr tree


_ACE15 = "soc/intel/intel_adsp/ace/Kconfig.defconfig.ace15_mtpm"
_ACE20 = "soc/intel/intel_adsp/ace/Kconfig.defconfig.ace20_lnl"
_ACE30 = "soc/intel/intel_adsp/ace/Kconfig.defconfig.ace30"
_ACE40 = "soc/intel/intel_adsp/ace/Kconfig.defconfig.ace40"
_CAVS25 = "soc/intel/intel_adsp/cavs/Kconfig.defconfig.series"

# (PCI vendor ID, PCI device ID) -> clock; DIDs from include/linux/pci_ids.h
PCI_DID_CLOCKS = {
    # ACE 4.0
    (PCI_VENDOR_INTEL, 0xD328): DspClock("NVL", 614_400_000, _ACE40),
    (PCI_VENDOR_INTEL, 0x6E50): DspClock("NVL-S", 438_857_000, _ACE40),
    # ACE 3.0
    (PCI_VENDOR_INTEL, 0xE428): DspClock("PTL", 442_368_000, _ACE30),
    (PCI_VENDOR_INTEL, 0xE328): DspClock("PTL-H", 442_368_000, _ACE30),
    (PCI_VENDOR_INTEL, 0x4D28): DspClock("WCL", 614_400_000, _ACE30),
    # ACE 2.0
    (PCI_VENDOR_INTEL, 0xA828): DspClock("LNL-P", 393_216_000, _ACE20),
    # ACE 1.5
    (PCI_VENDOR_INTEL, 0x7E28): DspClock("MTL", 393_216_000, _ACE15),
    (PCI_VENDOR_INTEL, 0x7728): DspClock("ARL", 393_216_000, _ACE15),
    (PCI_VENDOR_INTEL, 0x7F50): DspClock("ARL-S", 393_216_000, _ACE15),
    # cAVS 2.5
    (PCI_VENDOR_INTEL, 0xA0C8): DspClock("TGL-LP", 400_000_000, _CAVS25),
    (PCI_VENDOR_INTEL, 0x43C8): DspClock("TGL-H", 400_000_000, _CAVS25),
}

# Lower-case substring of platform/driver/firmware name -> clock. More specific
# keys must come first ("nvl-s" before "nvl").
NAME_CLOCKS = (
    ("nvl-s", DspClock("NVL-S", 438_857_000, _ACE40)),
    ("nvl_s", DspClock("NVL-S", 438_857_000, _ACE40)),
    ("nvls", DspClock("NVL-S", 438_857_000, _ACE40)),
    ("nvl", DspClock("NVL", 614_400_000, _ACE40)),
    ("ptl", DspClock("PTL", 442_368_000, _ACE30)),
    ("wcl", DspClock("WCL", 614_400_000, _ACE30)),
    ("lnl", DspClock("LNL", 393_216_000, _ACE20)),
    ("mtl", DspClock("MTL", 393_216_000, _ACE15)),
    ("arl", DspClock("ARL", 393_216_000, _ACE15)),
    ("tgl", DspClock("TGL", 400_000_000, _CAVS25)),
    # AMD ACP 6.0 / 7.0 / 7.x (acp_*.dtsi cpu@0 clock-frequency, acp_6_0 Kconfig)
    ("acp", DspClock("AMD ACP", 600_000_000, "soc/amd/acp_*/Kconfig.defconfig")),
    # MediaTek (soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig)
    ("mt8195", DspClock("MT8195", 720_000_000, "soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig")),
    ("mt8186", DspClock("MT8186", 400_000_000, "soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig")),
    ("mt8188", DspClock("MT8188", 800_000_000, "soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig")),
    ("mt8196", DspClock("MT8196", 800_000_000, "soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig")),
    ("mt8365", DspClock("MT8365", 600_000_000, "soc/mediatek/mt8xxx/common/adsp/Kconfig.defconfig")),
)


class DspClockInfo(NamedTuple):
    hz: int
    source: str  # SRC_*
    name: str


_override_hz = 0

# Wire suffix appended by sof_remote_server to the 31-char platform string:
# " #DDDD" (Intel) or " #VVVV:DDDD" (other vendors).
_DID_SUFFIX_RE = re.compile(r"\s*#(?:([0-9a-fA-F]{4}):)?([0-9a-fA-F]{4})$")


def set_override_hz(hz: int) -> None:
    """Force the DSP clock (0 clears the override)."""
    global _override_hz
    _override_hz = max(0, int(hz))


def _env_override_hz() -> int:
    val = os.environ.get(ENV_OVERRIDE, "").strip()
    if not val:
        return 0
    try:
        return max(0, int(val))
    except ValueError:
        return 0


def split_platform_did(platform: str) -> Tuple[str, Optional[Tuple[int, int]]]:
    """Split a trailing ' #[VVVV:]DDDD' PCI ID marker off a platform string."""
    m = _DID_SUFFIX_RE.search(platform)
    if not m:
        return platform, None
    vendor = int(m.group(1), 16) if m.group(1) else PCI_VENDOR_INTEL
    return platform[: m.start()], (vendor, int(m.group(2), 16))


def format_platform_did(vendor: int, device: int) -> str:
    """Inverse of split_platform_did(); Intel vendor ID is implied."""
    if vendor == PCI_VENDOR_INTEL:
        return f"#{device:04x}"
    return f"#{vendor:04x}:{device:04x}"


def append_platform_did(platform: str, vendor: int, device: int, maxlen: int = 31) -> str:
    """Append the PCI ID marker to a platform string, truncating the name to fit."""
    if not device:
        return platform[:maxlen]
    suffix = " " + format_platform_did(vendor, device)
    return platform[: maxlen - len(suffix)] + suffix


def lookup_dsp_clock_hz(
    pci_did: Optional[Tuple[int, int]] = None, platform_hint: str = ""
) -> DspClockInfo:
    """Resolve the maximum DSP clock from user override, PCI ID, then name."""
    ovr = _override_hz or _env_override_hz()
    if ovr:
        return DspClockInfo(ovr, SRC_OVERRIDE, "override")
    if pci_did is not None:
        ent = PCI_DID_CLOCKS.get((pci_did[0], pci_did[1]))
        if ent:
            return DspClockInfo(ent.hz, SRC_PCI_DID, ent.name)
    hint = (platform_hint or "").lower()
    if hint:
        for key, ent in NAME_CLOCKS:
            if key in hint:
                return DspClockInfo(ent.hz, SRC_NAME, ent.name)
    return DspClockInfo(DEFAULT_DSP_CLOCK_HZ, SRC_DEFAULT, "unknown")
